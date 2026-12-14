#!/usr/bin/env bash
# Run the stock research (tools/stock_research.py) on Google Cloud, with the Alpaca paper keys you added on the site's Account tab.
# It runs as a one-off Cloud Run job using the site's own image, so the keys never leave your Secret Manager.
# Usage (in Cloud Shell, in this folder, after deploy.sh):   bash research_stocks.sh
set -euo pipefail
PROJECT="${PROJECT:-$(gcloud config get-value project 2>/dev/null || true)}"
REGION="${REGION:-us-central1}"
SERVICE="${SERVICE:-crypto-desk}"
JOB=stock-research
SA="crypto-desk-run@$PROJECT.iam.gserviceaccount.com"
gcloud config set project "$PROJECT" >/dev/null
gcloud services enable logging.googleapis.com >/dev/null
if [[ -z "$(gcloud secrets versions list alpaca-key --filter=state=enabled --limit=1 --format='value(name)' 2>/dev/null)" ]]; then
  echo "No Alpaca keys yet. Add your paper-trading keys on the site (Account tab > Stocks), then run this again."; exit 1
fi
IMAGE=$(gcloud run services describe "$SERVICE" --region "$REGION" --format='value(spec.template.spec.containers[0].image)')
echo "== Research job (about 5 to 15 minutes)"
gcloud run jobs deploy "$JOB" --image "$IMAGE" --region "$REGION" --service-account "$SA" \
  --command python --args tools/stock_research.py --set-secrets ALPACA_KEY=alpaca-key:latest \
  --set-env-vars "DAYS=${DAYS:-180},PER_GROUP=${PER_GROUP:-12}" --cpu 2 --memory 2Gi --task-timeout 3600 --max-retries 0 --quiet >/dev/null
START=$(date -u +%Y-%m-%dT%H:%M:%SZ)
gcloud run jobs execute "$JOB" --region "$REGION" --wait --quiet || echo "The job reported an error; its log follows."
sleep 20  # let the last log lines arrive
gcloud logging read "resource.type=\"cloud_run_job\" AND resource.labels.job_name=\"$JOB\" AND timestamp>=\"$START\"" \
  --order asc --limit 5000 --format='value(textPayload)' | tee stock_research.log
echo "Saved to stock_research.log"
