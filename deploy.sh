#!/usr/bin/env bash
# Deploys the crypto day-trade desk to Google Cloud Run as a private website.
# Run it in Google Cloud Shell, from this folder:   bash deploy.sh
# Options (put before the command), e.g.:   REGION=europe-west1 TIMEZONE=Europe/London bash deploy.sh
#   LIVE_TRADING=true      real orders (default false = paper trading with real prices)
#   BOT_LIVE=true          also let the auto-trader use real money (needs LIVE_TRADING=true; default: auto-trader paper only)
#   bash deploy.sh --reset-login     new password + authenticator key, signs everyone out
set -euo pipefail
cd "$(dirname "$0")"

PROJECT="${PROJECT:-$(gcloud config get-value project 2>/dev/null || true)}"
REGION="${REGION:-us-central1}"
SERVICE="${SERVICE:-crypto-desk}"
TIMEZONE="${TIMEZONE:-America/New_York}"
LIVE_TRADING="${LIVE_TRADING:-false}"
BOT_LIVE="${BOT_LIVE:-false}"
MAX_ORDER_USD="${MAX_ORDER_USD:-50}"
DAILY_LOSS_LIMIT_USD="${DAILY_LOSS_LIMIT_USD:-25}"
ALLOWED_PRODUCTS="${ALLOWED_PRODUCTS:-top}"   # "top" = Coinbase's 25 most traded USD coins; or a list like BTC-USD,ETH-USD
RESET_LOGIN=false
[[ "${1:-}" == "--reset-login" ]] && RESET_LOGIN=true

say() { printf '\n== %s\n' "$*"; }

if [[ -z "$PROJECT" || "$PROJECT" == "(unset)" ]]; then
  echo "Choose your Google Cloud project first:  gcloud config set project YOUR_PROJECT_ID"
  exit 1
fi
gcloud config set project "$PROJECT" >/dev/null
PN=$(gcloud projects describe "$PROJECT" --format='value(projectNumber)')
echo "Project: $PROJECT   Region: $REGION   Service: $SERVICE   Live trading: $LIVE_TRADING"

say "Turning on the Google Cloud services this app uses (needs billing enabled on the project)"
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com \
  firestore.googleapis.com secretmanager.googleapis.com iam.googleapis.com cloudscheduler.googleapis.com

say "Firestore database (keeps your positions and trade journal)"
if ! gcloud firestore databases describe --database='(default)' >/dev/null 2>&1; then
  gcloud firestore databases create --database='(default)' --location="$REGION" --type=firestore-native
fi

secret_exists() { gcloud secrets describe "$1" >/dev/null 2>&1; }
put_secret() {  # usage: put_secret NAME < value
  if secret_exists "$1"; then
    gcloud secrets versions add "$1" --data-file=- >/dev/null
  else
    gcloud secrets create "$1" --replication-policy=automatic --data-file=- >/dev/null
  fi
}

say "Login secrets (stored in Secret Manager)"
if $RESET_LOGIN || ! secret_exists desk-session-secret; then
  python3 -c 'import secrets; print(secrets.token_urlsafe(48), end="")' | put_secret desk-session-secret
fi
NEW_LOGIN=""
if $RESET_LOGIN || ! secret_exists desk-password-hash || ! secret_exists desk-totp-secret; then
  read -r PW TOTP HASH < <(python3 - <<'PY'
import base64, hashlib, secrets
pw = secrets.token_urlsafe(18)
salt = secrets.token_hex(16)
h = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1).hex()
print(pw, base64.b32encode(secrets.token_bytes(20)).decode(), f"scrypt${salt}${h}")
PY
)
  printf '%s' "$HASH" | put_secret desk-password-hash
  printf '%s' "$TOTP" | put_secret desk-totp-secret
  NEW_LOGIN=1
fi
if ! secret_exists desk-bot-key; then  # the auto-trader's scheduler proves itself with this
  python3 -c 'import secrets; print(secrets.token_urlsafe(32), end="")' | put_secret desk-bot-key
fi
SECRETS="SESSION_SECRET=desk-session-secret:latest,LOGIN_PASSWORD_HASH=desk-password-hash:latest,TOTP_SECRET=desk-totp-secret:latest,BOT_KEY=desk-bot-key:latest"

say "Coinbase API key"
DEMO=false
if [[ -f cdp_api_key.json ]]; then
  put_secret coinbase-key < cdp_api_key.json
  shred -u cdp_api_key.json 2>/dev/null || rm -f cdp_api_key.json
  echo "Saved to Secret Manager as 'coinbase-key' and deleted the uploaded copy from Cloud Shell."
fi
has_version() { [[ -n "$(gcloud secrets versions list "$1" --filter=state=enabled --limit=1 --format='value(name)' 2>/dev/null)" ]]; }
if ! secret_exists coinbase-key; then  # an empty slot the site can save your key into (Account tab > Connect Coinbase)
  gcloud secrets create coinbase-key --replication-policy=automatic >/dev/null
fi
if ! secret_exists anthropic-key; then  # an empty slot for the AI assistant's Claude API key (Account tab > Connect AI assistant)
  gcloud secrets create anthropic-key --replication-policy=automatic >/dev/null
fi
if ! secret_exists alpaca-key; then  # an empty slot for your Alpaca PAPER trading keys (Account tab > Stocks)
  gcloud secrets create alpaca-key --replication-policy=automatic >/dev/null
fi
if has_version coinbase-key; then
  SECRETS="$SECRETS,COINBASE_KEY_JSON=coinbase-key:latest"
else
  DEMO=true
  echo "No Coinbase key yet, so the site will run in DEMO mode (simulated exchange)."
  echo "Add one on the site: Account tab > Connect Coinbase API key. Then run this script again."
fi

say "Service account with only the access the app needs"
SA="crypto-desk-run@$PROJECT.iam.gserviceaccount.com"
if ! gcloud iam service-accounts describe "$SA" >/dev/null 2>&1; then
  gcloud iam service-accounts create crypto-desk-run --display-name="Crypto day-trade desk (Cloud Run)"
  sleep 10  # let the new account propagate
fi
gcloud projects add-iam-policy-binding "$PROJECT" --member="serviceAccount:$SA" --role=roles/datastore.user --condition=None >/dev/null
for s in desk-session-secret desk-password-hash desk-totp-secret desk-bot-key coinbase-key anthropic-key alpaca-key; do
  if secret_exists "$s"; then
    gcloud secrets add-iam-policy-binding "$s" --member="serviceAccount:$SA" --role=roles/secretmanager.secretAccessor --condition=None >/dev/null
  fi
done
# Lets the site save a key you upload in the Account tab. It can add a new key version, but not list or delete others.
for s in coinbase-key anthropic-key alpaca-key; do
  gcloud secrets add-iam-policy-binding "$s" --member="serviceAccount:$SA" --role=roles/secretmanager.secretVersionAdder --condition=None >/dev/null
done
# Newer projects build source deploys with the default compute service account, which needs this role.
gcloud projects add-iam-policy-binding "$PROJECT" --member="serviceAccount:$PN-compute@developer.gserviceaccount.com" \
  --role=roles/run.builder --condition=None >/dev/null 2>&1 || true

say "Building and deploying (a few minutes the first time)"
gcloud run deploy "$SERVICE" --source . --region "$REGION" --service-account "$SA" \
  --allow-unauthenticated --max-instances 1 --min-instances 0 --cpu 1 --memory 1Gi --timeout 900 \
  --set-secrets "$SECRETS" \
  --set-env-vars "^@^AUTH=on@STORE=firestore@DEMO=$DEMO@LIVE_TRADING=$LIVE_TRADING@MAX_ORDER_USD=$MAX_ORDER_USD@DAILY_LOSS_LIMIT_USD=$DAILY_LOSS_LIMIT_USD@ALLOWED_PRODUCTS=$ALLOWED_PRODUCTS@TIMEZONE=$TIMEZONE@KEY_UPLOAD=on@BOT_LIVE=$BOT_LIVE" \
  --quiet

URL=$(gcloud run services describe "$SERVICE" --region "$REGION" --format='value(status.url)')

say "Auto-trader schedule (wakes the site every 5 minutes; the bot does nothing until you switch it on)"
BOT_ARGS=(--location "$REGION" --schedule "*/5 * * * *" --time-zone "Etc/UTC" --uri "$URL/bot/tick" --http-method POST
  --update-headers "X-Bot-Key=$(gcloud secrets versions access latest --secret desk-bot-key)" --attempt-deadline 600s)
if gcloud scheduler jobs describe crypto-desk-bot --location "$REGION" >/dev/null 2>&1; then
  gcloud scheduler jobs update http crypto-desk-bot "${BOT_ARGS[@]}" >/dev/null
else
  gcloud scheduler jobs create http crypto-desk-bot "${BOT_ARGS[@]/--update-headers/--headers}" >/dev/null
fi
echo "Scheduler job crypto-desk-bot is set."

say "Price alert schedule (checks your price alerts every minute; does nothing when you have none)"
ALERT_ARGS=(--location "$REGION" --schedule "* * * * *" --time-zone "Etc/UTC" --uri "$URL/alerts/tick" --http-method POST
  --update-headers "X-Bot-Key=$(gcloud secrets versions access latest --secret desk-bot-key)" --attempt-deadline 60s)
if gcloud scheduler jobs describe crypto-desk-alerts --location "$REGION" >/dev/null 2>&1; then
  gcloud scheduler jobs update http crypto-desk-alerts "${ALERT_ARGS[@]}" >/dev/null
else
  gcloud scheduler jobs create http crypto-desk-alerts "${ALERT_ARGS[@]/--update-headers/--headers}" >/dev/null
fi
echo "Scheduler job crypto-desk-alerts is set."
MODE="paper trading (real prices, no real orders)"
$DEMO && MODE="DEMO (simulated exchange)"
[[ "$DEMO" == false && "$LIVE_TRADING" == true ]] && MODE="LIVE - REAL MONEY"
printf '\nDone. Your site: %s\nMode: %s\n' "$URL" "$MODE"
if [[ -n "$NEW_LOGIN" ]]; then
  cat <<EOF

=====================  SAVE THESE NOW - they are shown only once  =====================
Password:                 $PW
Authenticator setup key:  $TOTP

Add it to Google Authenticator, Microsoft Authenticator, Authy or 1Password:
  Add account > Enter a setup key > account name "Crypto desk" > paste the key > Time based.
(Apps that accept a link: otpauth://totp/Crypto%20desk?secret=$TOTP&issuer=Crypto%20desk)

Lost them? Run:  bash deploy.sh --reset-login
========================================================================================
EOF
fi
