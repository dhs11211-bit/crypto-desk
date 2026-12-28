# Crypto day-trade desk, Coinbase edition

A small app that trades on Coinbase Advanced Trade. Run it on your own computer, or put it online as a
private website on Google Cloud (see that section). Your API key is never sent anywhere except Coinbase.

## 1. Install (once)

You need Python 3.10 or newer (python.org). Then, in a terminal inside this folder:

    python3 -m venv .venv
    source .venv/bin/activate        # Windows: .venv\Scripts\activate
    pip install -r requirements.txt
    cp .env.example .env             # Windows: copy .env.example .env

## 2. Try it in demo mode (no Coinbase account needed)

`.env` starts with `DEMO=true`. Run:

    python app.py

Open http://127.0.0.1:8787. Click around: preview, buy, sell, watch a stop trigger.

## 3. Create a Coinbase API key

1. Sign in to the Coinbase Developer Platform (portal.cdp.coinbase.com) with your Coinbase account.
2. Create a secret API key for Advanced Trade.
3. Give it **View** and **Trade** permissions only. **Do not enable Transfer or Withdraw.**
   Then even if the key leaked, nobody could move money out of your account with it.
4. If Coinbase offers an IP allowlist, add your home IP address.
5. Download the key file and save it in this folder as `cdp_api_key.json`.

Never paste the key into a chat, email, website or code you share. If you think it leaked, delete it on Coinbase right away.

## 4. Paper trade with real prices

In `.env` set `DEMO=false` and leave `LIVE_TRADING=false`. Restart the app (Ctrl+C, then `python app.py`).
You'll see your real balances, real prices and **your real fee rate**, but no real orders are sent.
Do this for a few weeks. The journal shows whether you're making money after fees.

## 5. Trade real money

When the paper journal is positive after fees, set `LIVE_TRADING=true` and restart. The banner turns red.

Every real trade works like this:
- **Preview** shows Coinbase's own fee quote, how much you lose if the stop hits, and what you make if the target hits.
- **Place real order** sends a market buy, then immediately places a stop-loss + take-profit order on Coinbase.
  These sit on Coinbase, so they work even if your computer is off.
- **Sell now** cancels that protective order and sells at market.
- If the protective order can't be placed or gets cancelled, a red warning appears with Sell now and Protect again buttons.

Safety limits (in `.env`): orders above `MAX_ORDER_USD` are refused, and buying stops for the day once
realised losses reach `DAILY_LOSS_LIMIT_USD`. Start small and only raise them if the journal earns it.

## Put it online on Google Cloud (your own private website)

This turns the app into a website at an address like `https://crypto-desk-xxxx.us-central1.run.app`
that you can open from your phone or any computer. It runs on **Cloud Run** in your Google Cloud project.
Nobody can use it without your password **and** a 6-digit code from an authenticator app on your phone.

What gets set up:
- **Cloud Run** runs the app (at most one copy, so trades are never handled twice).
- **Firestore** keeps your open positions and trade journal.
- **Secret Manager** keeps your Coinbase key and login secrets. They are never in the code or the upload.
- Cost is usually small for one person (Cloud Run scales to zero when you aren't using it). Check the
  Billing page in the Google Cloud Console.

Steps:
1. In the Google Cloud Console (console.cloud.google.com), create or pick a project and make sure **billing is enabled** for it.
2. Open **Cloud Shell** (the `>_` button at the top right).
3. Upload `crypto-desk-coinbase.zip` (Cloud Shell's ⋮ menu > Upload), then run:

       unzip crypto-desk-coinbase.zip && cd live
       gcloud config set project YOUR_PROJECT_ID

4. Optional now, or later: upload your Coinbase key file the same way, then move it into the folder:
   `mv ~/cdp_api_key.json ~/live/` (rename it to `cdp_api_key.json` if Coinbase named it differently).
   The script moves it into Secret Manager and deletes the uploaded copy. Without it the site runs in demo mode.
   Easier: skip this step, and after deploying open the site's **Account** tab > **Connect Coinbase API key** and pick
   the file. The site checks the key with Coinbase (View and Trade on, Transfer off), saves it in Secret Manager,
   and you run `bash deploy.sh` once more to switch from demo to paper mode.
5. Deploy. Use your own time zone; it decides when the daily loss limit resets:

       TIMEZONE=America/New_York bash deploy.sh

6. At the end it prints your site address, your **password** and an **authenticator setup key**, once.
   Save the password in a password manager and add the key to Google Authenticator (Add > Enter a setup key).

Changing things later: run `bash deploy.sh` again with the settings you want, for example
`LIVE_TRADING=true MAX_ORDER_USD=50 TIMEZONE=America/New_York bash deploy.sh`.
Every run keeps your login, key and trades. Lost your login? `bash deploy.sh --reset-login`.

**Put it on your iPhone:** open your site in Safari, tap the Share button, then **Add to Home Screen**. It gets its own icon
and opens full screen like an app. (On Mac: Safari > File > Add to Dock.)

Good to know for the cloud version:
- **Don't** turn on an IP allowlist for the Coinbase key: Cloud Run's outgoing address changes.
  The key's protection is View + Trade only, with Transfer off.
- Your real stop-loss and take-profit orders sit on Coinbase, so they work even when the site is asleep.
  Paper-trade stops are only checked while the site is open in a browser.
- To take the site down: Cloud Console > Cloud Run > crypto-desk > Delete. To revoke the key, delete it on Coinbase.

## What's in the app

- **Trade.** Coinbase's most traded coins with live prices and 24-hour change. Search finds every coin Coinbase sells.
  On a wide screen the order ticket sits to the right of the chart; on a phone it opens as a sheet.
  The chart shows 30 minutes to 5 years (30m, 1H, 3H, 1D, 1W, 1M, 3M, 1Y, 5Y) or a **Custom** period with your choice
  of candle size (1 minute to 1 day, up to 3,000 candles), as a line or candles, with optional 20- and 50-candle
  moving averages and volume bars.
  Two order types: **Market** buys instantly at the asking price (Coinbase's higher "taker" fee). **Limit** waits at the
  best bid for up to 15 minutes and pays the lower "maker" fee; if the price doesn't come down to it, nothing is bought.
  The take-profit is a resting limit order, so it pays the maker fee too.
- **Discover.** New listings, today's biggest gainers and losers, and the most traded coins. Gainers and losers only count
  coins with at least $1M traded in 24 hours, because tiny coins jump on very little money.
- **Portfolio.** Everything in your Coinbase account with its dollar value, your open trades and your trade history.
  "Add money" opens Coinbase: the app's key has no Transfer permission, so it can never move money in or out.
- **Autopilot.** One switch on the Auto-trader tab (or ask the AI assistant to "start buying"): it tests about 3,000
  settings on the 10 most traded coins, keeps those that made money both on older prices and on the unseen last third, sets
  up the auto-trader with the best one and switches it on. It re-checks daily and stays in cash when nothing passes.
- **Stock auto-tester.** On the Stocks tab: the four best settings from the stock research trade side by side on the Alpaca
  paper account (practice money only), each with its own score, so they prove themselves on new prices.
- **Auto-trader.** Runs one rule from the Lab by itself (candles from 5 minutes to 1 day). Google Cloud Scheduler wakes the site every 5 minutes; the bot
  looks at each coin once per completed candle (15 minutes or 1 hour), buys on the rule's signal with your stop-loss
  and take-profit, and sells on its exit signal or when the time limit ("Sell after, hours") is up. Options: market or
  limit buys (a limit buy waits one candle), and a market filter that only buys while Bitcoin's daily close is above its
  20- or 50-day average. Limits: amount per trade, trades per day, positions at once and a daily loss stop, all inside
  the site's own limits. It logs every decision and never touches trades you made yourself.
  It paper trades unless the site is deployed with both `LIVE_TRADING=true` and `BOT_LIVE=true`.
  **Which coins:** your own list, or **auto-pick**, which scans every coin trading at least $10M, $1M or $100K a day once
  per candle, ranks the buy signals by strength and buys the strongest, up to "Most open at once".
- **Lab.** Tests a rule on real Coinbase prices, including fees: any coin (most traded, all, small or penny coins), candles
  from 1 minute to 1 day, from the last week up to 5 years (at most 60,000 candles), on one coin or 10 of a group. Rules:
  trend (EMA crossover), dip-buy (RSI), breakout, dip-and-bounce (fell X% from the 24-hour high, then a green candle) and
  momentum (up X% within a few hours, at a new high), with the same stop, target, time limit, order type and market
  filter options as the auto-trader. If a rule loses money there, it will almost certainly lose money live.
- **Research tool.** `python tools/research.py` downloads 6 months of real candles for the top 15 coins and tests about
  1,500 combinations of the rules above, tuning on the first 4 months and reporting the last 2 (which the tuning never
  saw). It uses exactly the same calculation as the Lab. Needs `numpy`.

- **Stocks (practice money).** US stocks on a free Alpaca paper-trading account: today's most active stocks, gainers,
  losers and the busiest stocks under $5, search, a 3-day chart, and buying with a stop-loss and take-profit that Alpaca
  itself holds (a bracket order). Whole shares only, during regular market hours, and only stocks listed on a US exchange
  (no over-the-counter penny stocks). It always uses Alpaca's paper service: real-money keys are refused. To connect it,
  sign up at alpaca.markets, switch to your Paper account, generate API keys and paste both on the Account tab (they're
  stored in your Google Cloud Secret Manager). On your computer, set `ALPACA_KEY_ID` and `ALPACA_SECRET_KEY` in `.env`.
  Since June 2026 FINRA no longer has the $25,000 pattern-day-trader minimum; Alpaca checks intraday margin instead.
- **Stock research.** `bash research_stocks.sh` (in Cloud Shell, after adding your Alpaca keys) runs
  `tools/stock_research.py` as a one-off Cloud Run job: the same rules as the coin research on 6 months of real prices for
  today's most active stocks, in three price groups, as day trades (sold by the close) and as swing trades.
- **Results.** How trading has actually gone, after fees: total profit or loss, win rate, fees, the worst drop from a
  high point, a chart over time, and a breakdown by who traded (you, the auto-trader, Autopilot), by rule and by coin,
  next to what Bitcoin did over the same time. Practice and real money are kept apart. A six-point checklist (at least
  14 days and 20 trades, profit after fees, wins clearly bigger than losses, worst drop within the daily loss limit,
  Autopilot's rule passing on unseen prices) shows whether practice results justify real money. It's a checklist, not a
  promise.
- **Alerts.** Price alerts for any Coinbase coin or US stock ("rises to" or "falls to" a price), plus a message when the
  auto-trader, Autopilot or the stock auto-tester buys or sells. Prices are checked every minute by a second Cloud
  Scheduler job (`crypto-desk-alerts`) and on every page refresh. Notifications reach your phone or computer even when
  the site is closed (Web Push, signed with a key the site makes for itself; on iPhone, add the site to the Home Screen
  first). The bell next to a coin's name starts an alert for it.
- **AI assistant.** A chat with Claude (Anthropic's AI) that can look at live prices, scan every coin, look up stocks, check one coin's
  trend and RSI, run a backtest on real prices with your fees, and read your portfolio. It can *propose* a trade or new
  auto-trader settings, shown as a card with an Approve button: it never trades by itself, and every proposal stays
  inside the site's limits. It needs your own Claude API key from console.anthropic.com (billed by Anthropic,
  separately from a Claude.ai subscription; usually a few cents per question). Online, add the key on the Account tab:
  it's stored in your Google Cloud Secret Manager. On your computer, set `ANTHROPIC_API_KEY` in `.env`.
  Answers appear as they are written, with each step shown (checking the market, testing a rule, searching news).
  It can search the web for recent news (Anthropic charges about $10 per 1,000 searches, on top of the usual cost),
  sees a short live summary of your account with every question, and suggests follow-up questions you can tap.
  It uses Claude Opus 5.6, which needs your Claude account's standard 30-day data retention; if your account can't
  use it, the app falls back to Claude Opus 5.5 by itself.
- **All-coin research.** `python tools/autopick.py` tests auto-pick on 6 months of real prices for every coin trading
  over $100K a day, with fees and the bid/ask spread. In the test period (coins down about 40%) none of 1,728 settings
  made money; the typical result was -9% for coins over $10M a day, -28% over $1M and -38% down to $100K. Small coins
  made things worse, not better, and the market filter mattered more than anything else.

## Things to know

- **Fees.** On Coinbase's lowest tier (under $10,000 traded a month) a market order costs 0.9% each way and a limit order
  0.5%, so a round trip costs 1% to 1.8%. The app reads your actual rates from Coinbase. A trade has to move more than
  that just to break even, which is why buying and selling many times a day loses money at this tier.
- Stops can fill below the stop price when the market moves fast.
- Only coins this app bought are tracked. It never sells coins you already held.
- Every closed trade is kept for your records and taxes. Use the CSV download link under the trade journal.
- Run on your computer, the app only accepts connections from that computer. Online, it requires your password and authenticator code.
- This is software, not financial advice. You are responsible for the trades it places.
