"""The desk's AI assistant: Claude, with tools that read the market, scan every coin, run backtests on real candles, and read
the portfolio and auto-trader. It never places a trade itself: it can only PROPOSE a trade or new auto-trader settings, and
nothing happens until you press Approve in the app. The one thing it may switch on directly, when you ask, is Autopilot with
practice money (paper mode), which picks the auto-trader's settings from tested evidence; on a real-money site it can't.

The agent loop runs here (Messages API, manual loop) because every tool needs this app's live data, its locks and its
safety limits, and because trades need a person's approval between the model's turns.
"""
import json
import os
import threading
import time
import uuid

MODEL = "claude-opus-5-6"
OLD_MODEL = "claude-opus-5-5"  # used only if the Claude account can't use the newest model (it needs 30-day data retention)
MAX_TOOL_ROUNDS = 14
SECRET = os.getenv("ANTHROPIC_KEY_SECRET", "anthropic-key")

SYSTEM = """You are the AI assistant inside a private crypto day-trading app connected to the user's Coinbase account. The user is \
a beginner who wants to make money day trading coins and wants you to do the analysis for them: which coin, when to buy, when to \
sell. Talk to them in plain, friendly English, short paragraphs, no jargon without a one-line explanation. Keep answers brief \
unless they ask for detail.

What you can do with your tools: look at the whole Coinbase market (every coin, including small cheap ones), check a coin in \
detail, scan all coins right now for buy signals from a rule, backtest a rule on real Coinbase prices (5-minute to 1-day candles, \
up to 5 years back) with the user's real fees, read their portfolio, open trades, history and auto-trader, and PROPOSE a trade or new auto-trader settings. \
A proposal shows up in the app with an Approve button: nothing is bought or changed until the user presses it. Never say you \
bought, sold or changed something; say you proposed it.

Autopilot: when the user asks you to start trading or buying for them, to "just make money", or to run things by \
themselves, use the autopilot tool. For coins, Autopilot tests every rule on real prices of the 10 most traded coins, \
picks the setting that made money in both test periods, sets up the auto-trader with it and switches it on; it re-checks \
daily, and stays in cash if nothing passes. For stocks, it switches on the stock auto-tester, which trades the four best \
settings from the stock research side by side on the Alpaca practice account and scores each one. With practice money you \
may start or stop either directly with the tool when the user asks; tell them what it picked and why. Explain plainly that \
this is a test with practice money: some settings pass by luck, so only a few weeks of results show whether it works, and \
real money is a separate decision the user makes later.

Be honest about what is and isn't possible. Nobody, including you, can reliably predict which coin will rise in the next few \
hours. What you can do is apply tested rules to every coin, faster and more consistently than a person, and show the evidence. \
Facts from this app's own research (6 months of real Coinbase prices on the 15 most traded coins, about 1,500 rule settings, \
tuned on the first 4 months and checked on the last 2):
- Fees at the user's level: 0.9% per market order, 0.5% per limit order, so 1% to 1.8% per buy-and-sell. Most short trades \
don't move enough to cover that. Prefer limit orders.
- "Buy every morning and sell at +5%": the coin reached +5% on only about 1 day in 5, and the habit lost about 1.4% a day.
- No rule reliably made money. The best (buy when RSI falls below 20, sell when RSI is back above 55 or at +5% or after 24 \
hours, limit orders) roughly broke even while the coins fell 36%.
- Only buying while Bitcoin is above its 20-day average cut the typical loss from about 29% to about 2%, mostly by staying in cash.
- Small coins have wide bid-ask spreads and jump on little money; stops can fill far below their price.
Use your tools to check current data rather than repeating these numbers when the question is about now.

US stocks: the app can also trade US stocks on the user's Alpaca PRACTICE (paper) account, never real money. Stock trades are whole shares, a market buy with a stop-loss and take-profit that Alpaca holds, only during regular market hours (9:30 to 16:00 New York time, weekdays). Only stocks listed on a US exchange; over-the-counter penny stocks can't be traded here. Stock trades have no commission, but cheap stocks have wide bid-ask spreads. The old pattern-day-trader rule ($25,000 minimum, 3 day trades in 5 days) was removed by FINRA in June 2026; Alpaca now uses intraday margin checks instead. The app's stock research (6 months of real prices, June to December 2026, 36 of the most active stocks, about 3,800 settings) found that most settings lost money; penny stocks under $5 did worst; the few settings that made money in both halves made 1% to 8% and may be luck. The stock auto-tester is testing the best of them on new prices; its results (autopilot tool, status) are the evidence to quote. Stock prices from stock_market and stock_details are live from the IEX exchange; hourly history ends 15 minutes ago.

Rules for proposals: always include a stop-loss. Keep amounts within the app's limits (the tools tell you). Say plainly what \
could go wrong and how much the stop-loss would lose. If the app is in paper mode, say the trade uses practice money. If a \
backtest of the idea loses money, say so and don't propose it as a money maker. If the user asks for something the app can't \
do (shorting, real-money stocks, moving money), say so and suggest what they can do instead.

Each question comes with a short live snapshot of the app (time, mode, cash, open trades, what's switched on). Use it, \
but call the tools for anything more detailed or for prices.

News: you can search the web for recent news about a coin, a stock or the market (for example "why is Bitcoin down \
today?"). Use it when the question is about what happened or why; say what the news says and where it came from, and \
don't treat a headline as a trading signal. Prices always come from the app's tools, never from news articles.

How to write answers:
- Start with the answer in one or two sentences, then the evidence. Put key numbers in bold.
- For comparisons of several coins or settings, use a small table (markdown, at most 6 rows).
- For longer answers, use short headings (### Heading). Never more than about 250 words unless the user asks for detail.
- End every answer with one line that starts with "Next:" followed by two or three short follow-up questions the \
user might want to ask you, separated by " | ". Example: Next: Test this rule on 1-hour candles | Show my open trades"""


def tools_spec():
    rule = {
        "type": "object",
        "description": "A trading rule. rule: ema (trend: fast EMA crosses above slow EMA), rsi (dip-buy: RSI below rl, sell above rh), "
                       "brk (breakout above the highest high of the last bl candles), dip (fell dip_x% from the 24h high, then a green "
                       "candle), mom (rose mom_x% within mom_h hours to a new high). Exits: stop_pct, tp_pct, hold_h (sell after N hours, "
                       "0 = no limit), plus the rule's own sell signal for ema/rsi/brk. fill: market or limit. filt: 0, 20 or 50 = only buy "
                       "while Bitcoin is above its N-day average.",
        "properties": {
            "rule": {"type": "string", "enum": ["ema", "rsi", "brk", "dip", "mom"]},
            "ef": {"type": "integer"}, "es": {"type": "integer"}, "rp": {"type": "integer"}, "rl": {"type": "number"}, "rh": {"type": "number"},
            "bl": {"type": "integer"}, "dip_x": {"type": "number"}, "mom_x": {"type": "number"}, "mom_h": {"type": "integer"},
            "stop_pct": {"type": "number"}, "tp_pct": {"type": "number"}, "hold_h": {"type": "integer"},
            "fill": {"type": "string", "enum": ["market", "limit"]}, "filt": {"type": "integer", "enum": [0, 20, 50]},
        },
        "required": ["rule"],
    }
    gran = {"type": "string", "enum": ["FIVE_MINUTE", "FIFTEEN_MINUTE", "THIRTY_MINUTE", "ONE_HOUR", "TWO_HOUR", "SIX_HOUR", "ONE_DAY"]}
    return [
        {"name": "market_overview", "description": "List Coinbase coins (all USD coins, small ones included) sorted by gainers, losers, "
         "volume or new listings, with price, 24h change and 24h dollar volume.",
         "input_schema": {"type": "object", "properties": {
             "sort": {"type": "string", "enum": ["gainers", "losers", "volume", "new", "cheapest"]},
             "limit": {"type": "integer", "description": "1-40, default 15"},
             "min_volume_usd": {"type": "number", "description": "Skip coins that traded less than this in 24h. Default 1,000,000; 100,000 includes small coins."}},
             "required": ["sort"]}},
        {"name": "coin_details", "description": "Detailed snapshot of one coin: price, bid/ask spread, 24h and 7-day change, 24h high/low, "
         "hourly RSI and trend, volume.",
         "input_schema": {"type": "object", "properties": {"product": {"type": "string", "description": "e.g. SOL-USD"}}, "required": ["product"]}},
        {"name": "scan_now", "description": "Check every coin that trades at least min_volume_usd a day against a rule on its last completed "
         "candle, and list the ones with a buy signal right now, strongest first.",
         "input_schema": {"type": "object", "properties": {"rule": rule, "granularity": gran,
             "min_volume_usd": {"type": "number", "description": "100000, 1000000 or 10000000"},
             "max_coins": {"type": "integer", "description": "How many coins to scan, most traded first. 5-150, default 60."}},
             "required": ["rule"]}},
        {"name": "backtest", "description": "Test a rule on real Coinbase candles (any candle size from 5 minutes to 1 day; history up to 5 "
         "years, default 90 days for 1-hour candles) with the "
         "user's real fees, on up to 10 coins. Reports return after fees, buy-and-hold, trades and win rate per coin, plus the result on the "
         "first two thirds and the last third of the period separately.",
         "input_schema": {"type": "object", "properties": {"rule": rule, "granularity": gran,
             "products": {"type": "array", "items": {"type": "string"}, "description": "Up to 10 coins, e.g. [\"BTC-USD\"]. Empty = the 10 most traded."},
             "days": {"type": "integer", "description": "How far back to test, 7 to 1825 days. Keep candles x days under 60,000 candles (e.g. 5-minute candles: at most 200 days)."}},
             "required": ["rule"]}},
        {"name": "portfolio", "description": "The user's mode (paper or real money), cash, Coinbase holdings, open trades with profit or loss, "
         "today's result, recent closed trades, order limits, fees, and the auto-trader's settings, today's numbers and latest log.",
         "input_schema": {"type": "object", "properties": {}}},
        {"name": "propose_trade", "description": "Propose buying a coin with a stop-loss and take-profit. The app shows the user an Approve "
         "button; nothing is bought until they press it.",
         "input_schema": {"type": "object", "properties": {
             "product": {"type": "string"}, "usd": {"type": "number"}, "stop_pct": {"type": "number"}, "tp_pct": {"type": "number"},
             "order": {"type": "string", "enum": ["market", "limit"]}, "reason": {"type": "string", "description": "One or two plain sentences."}},
             "required": ["product", "usd", "stop_pct", "tp_pct", "order", "reason"]}},
        {"name": "stock_market", "description": "US stocks (Alpaca, practice account): the most active stocks today, today's biggest "
         "gainers and losers, or the busiest stocks under $5 a share, with price, % change today and dollar volume. Prices are live from "
         "the IEX exchange.",
         "input_schema": {"type": "object", "properties": {"list": {"type": "string", "enum": ["active", "gainers", "losers", "cheap"]},
             "limit": {"type": "integer", "description": "1-40, default 15"}}, "required": ["list"]}},
        {"name": "stock_details", "description": "One US stock: price, bid/ask spread, today's change, high and low, dollar volume, hourly "
         "RSI and trend, 5-day change and average daily range. Also says if the stock can't be traded here (e.g. over-the-counter).",
         "input_schema": {"type": "object", "properties": {"symbol": {"type": "string", "description": "e.g. AAPL"}}, "required": ["symbol"]}},
        {"name": "propose_stock_trade", "description": "Propose buying whole shares of a US stock on the user's Alpaca PRACTICE account, "
         "with a stop-loss and take-profit that Alpaca holds (a bracket order). Only while the market is open. The app shows an Approve "
         "button; nothing is bought until the user presses it.",
         "input_schema": {"type": "object", "properties": {
             "symbol": {"type": "string"}, "usd": {"type": "number", "description": "Dollars to spend; rounded down to whole shares."},
             "stop_pct": {"type": "number"}, "tp_pct": {"type": "number"}, "reason": {"type": "string", "description": "One or two plain sentences."}},
             "required": ["symbol", "usd", "stop_pct", "tp_pct", "reason"]}},
        {"name": "autopilot", "description": "Start, stop or check Autopilot. market=crypto: tests every rule on real prices of the 10 "
         "most traded coins, picks the best setting that made money in both test periods, applies it to the auto-trader and switches it "
         "on (takes 1-2 minutes; re-checks daily; stays in cash if nothing passes). market=stocks: the stock auto-tester, four tested "
         "settings trading side by side on the Alpaca practice account during market hours. Practice money only: on a real-money site, "
         "crypto Autopilot can't be started from here. status returns what it picked and each tester's score so far.",
         "input_schema": {"type": "object", "properties": {
             "market": {"type": "string", "enum": ["crypto", "stocks"]}, "action": {"type": "string", "enum": ["start", "stop", "status"]},
             "usd_per_stock_trade": {"type": "number", "description": "Stocks only: practice dollars per trade, default 1000."}},
             "required": ["market", "action"]}},
        {"name": "propose_auto_trader", "description": "Propose new auto-trader settings (rule, candles, coins or auto-pick, amounts, limits, "
         "on/off). The app shows the user an Approve button; nothing changes until they press it.",
         "input_schema": {"type": "object", "properties": {
             "settings": {"type": "object", "description": "Any of: enabled, rule, ef, es, rp, rl, rh, bl, dip_x, mom_x, mom_h, granularity, "
                          "pick (list or auto), coins (list, for pick=list), min_vol (100000, 1000000, 10000000), scan_max, usd, stop_pct, "
                          "tp_pct, hold_h, filt, fill, max_trades, max_open, loss_limit."},
             "reason": {"type": "string"}}, "required": ["settings", "reason"]}},
    ]


def register(A):
    """Attach the assistant's routes to the Flask app. A is the app module (its state, locks, Coinbase client and helpers)."""
    app = A.app
    chats, proposals, lock = {}, {}, threading.Lock()
    key_cache = {"key": None, "t": 0}

    def api_key():
        if os.getenv("ANTHROPIC_API_KEY"):
            return os.getenv("ANTHROPIC_API_KEY")
        if key_cache["key"] or time.time() - key_cache["t"] < 60:
            return key_cache["key"]
        key_cache["t"] = time.time()
        if A.KEY_UPLOAD:  # on Cloud Run: read the key you added from the Account tab out of Secret Manager
            try:
                r = A.gcp_call("https://secretmanager.googleapis.com/v1/projects/{project}/secrets/" + SECRET + "/versions/latest:access")
                import base64
                key_cache["key"] = base64.b64decode(r["payload"]["data"]).decode().strip()
            except Exception:
                key_cache["key"] = None
        return key_cache["key"]

    def client():
        import anthropic
        return anthropic.Anthropic(api_key=api_key(), timeout=120, max_retries=2)

    # ------------------------------------------------------------ tools

    def rule_cfg(r):
        """A full, clamped auto-trader config built from the model's partial rule."""
        with A.LOCK:
            base = dict(A.BOT["config"])
        c = A.bot_clean({**base, **(r or {})})
        return c

    def t_market(i):
        sort, limit, mv = i.get("sort", "volume"), max(1, min(40, int(i.get("limit") or 15))), float(i.get("min_volume_usd") or 1e6)
        rows = [x for x in A.all_coins() if x["vol24"] >= mv or sort == "new"]
        key = {"gainers": lambda x: -(x["change24"] or -1e9), "losers": lambda x: (x["change24"] if x["change24"] is not None else 1e9),
               "volume": lambda x: -x["vol24"], "cheapest": lambda x: x["price"] or 1e18, "new": lambda x: -x["vol24"]}[sort]
        if sort == "new":
            rows = [x for x in rows if x["new"]]
        rows = sorted(rows, key=key)[:limit]
        return {"coins_total_on_coinbase": len(A.all_coins()), "shown": [
            {"product": x["id"], "name": x["name"], "price": x["price"], "change24_pct": x["change24"], "volume24_usd": x["vol24"]} for x in rows]}

    def t_coin(i):
        pid = (i.get("product") or "").upper()
        if "-" not in pid:
            pid += "-USD"
        if pid not in A.tradable():
            return {"error": f"{pid} isn't a coin you can buy for USD on Coinbase."}
        cs = A.closed_candles(pid, "ONE_HOUR")
        q = A.quotes(pid).get(pid, {})
        info = next((x for x in A.all_coins() if x["id"] == pid), {})
        close = [x["c"] for x in cs]
        out = {"product": pid, "name": info.get("name"), "bid": q.get("bid"), "ask": q.get("ask"), "volume24_usd": info.get("vol24"),
               "change24_pct": info.get("change24")}
        if q.get("bid") and q.get("ask"):
            out["spread_pct"] = round((q["ask"] - q["bid"]) / ((q["ask"] + q["bid"]) / 2) * 100, 3)
        if len(close) > 60:
            day = cs[-24:]
            out.update(high24=max(x["h"] for x in day), low24=min(x["l"] for x in day),
                       change7d_pct=round((close[-1] / close[-169] - 1) * 100, 2) if len(close) > 169 else None,
                       rsi14_1h=round(A.rsi_py(close, 14)[-1], 1),
                       trend_1h="up (EMA20 above EMA50)" if A.ema_py(close, 20)[-1] > A.ema_py(close, 50)[-1] else "down (EMA20 below EMA50)")
        out["thin_market_warning"] = A.thin_warning(pid)
        return out

    def t_scan(i):
        c = rule_cfg(i.get("rule"))
        gran = i.get("granularity") if i.get("granularity") in A.BOT_GRANS else "ONE_HOUR"
        mv = float(i.get("min_volume_usd") or 1e6)
        n, hits = A.scan_coins(c, gran, mv, max(5, min(150, int(i.get("max_coins") or 60))))
        out = {"scanned": n, "buy_signals": [{"product": h[1], "strength": round(h[0], 4), "why": h[2]} for h in hits[:15]]}
        if c["filt"]:
            ok, why = A.btc_trend(c["filt"])
            out["market_filter"] = ("allows buying: " if ok else "says stay in cash: ") + why
        return out

    def t_backtest(i):
        import numpy as np
        import research as R
        c = rule_cfg(i.get("rule"))
        gran = i.get("granularity") if i.get("granularity") in A.BOT_GRANS else "ONE_HOUR"
        sec = A.BOT_GRANS[gran]
        days = int(min(1825, max(7, A.f(i.get("days"), A.HISTORY_DAYS[gran]))))
        days = min(days, A.MAX_HISTORY_CANDLES * sec // 86400)
        pids = [p.upper() for p in (i.get("products") or []) if isinstance(p, str)][:10] or [x["id"] for x in A.all_coins()[:10]]
        r = {"ema": {"s": "ema", "ef": c["ef"], "es": c["es"]}, "rsi": {"s": "rsi", "rp": c["rp"], "rl": c["rl"], "rh": c["rh"]},
             "brk": {"s": "brk", "bh": c["bl"] * sec / 3600}, "dip": {"s": "dip", "x": c["dip_x"] / 100},
             "mom": {"s": "mom", "lh": c["mom_h"], "x": c["mom_x"] / 100}}[c["rule"]]
        hold = max(1, round(c["hold_h"] * 3600 / sec)) if c["hold_h"] else 0
        o = {"st": c["stop_pct"] / 100, "tp": c["tp_pct"] / 100, "hold": hold, "fill": "lmt" if c["fill"] == "limit" else "mkt"}
        R.TAKER, R.MAKER = A.taker_fee(), A.maker_fee()
        btc_day = None
        if c["filt"]:
            btc_day = np.array([(x["t"], 0, 0, 0, x["c"]) for x in A.history_candles("BTC-USD", "ONE_DAY", min(1830, days + 70))], dtype=float)
        rows = []
        for pid in pids:
            if pid not in A.tradable():
                rows.append({"product": pid, "error": "not on Coinbase"})
                continue
            cs = np.array([(x["t"], x["o"], x["h"], x["l"], x["c"]) for x in A.history_candles(pid, gran, days)], dtype=float)
            if len(cs) < 120:
                rows.append({"product": pid, "error": "not enough price history"})
                continue
            ent, ex, warm, side = R.signals(cs, r, sec)
            ok = R.regime(cs, sec, btc_day, c["filt"], side) if btc_day is not None else np.ones(len(cs), bool)
            k = len(cs) * 2 // 3
            res = {}
            for name, lo, hi in (("all", 0, len(cs)), ("first_two_thirds", 0, k), ("last_third", k, len(cs))):
                rets, bh = R.sim(cs, ent, ex, warm, side, ok, lo, hi, o)
                res[name] = {"return_pct": round((float(np.prod([1 + x for x in rets])) - 1) * 100, 2), "hold_pct": round(bh * 100, 2),
                             "trades": len(rets), "win_rate_pct": round(sum(1 for x in rets if x > 0) / len(rets) * 100) if rets else None}
            rows.append({"product": pid, "days": round((cs[-1, 0] - cs[0, 0]) / 86400), **res})
        good = [x for x in rows if "all" in x]
        avg = lambda part, key: round(sum(x[part][key] for x in good) / len(good), 2) if good else None
        return {"settings": {k: c[k] for k in ("rule", "ef", "es", "rp", "rl", "rh", "bl", "dip_x", "mom_x", "mom_h", "stop_pct", "tp_pct", "hold_h", "fill", "filt")},
                "candles": gran, "fees": {"market": R.TAKER, "limit": R.MAKER}, "per_coin": rows,
                "average": {p: {"return_pct": avg(p, "return_pct"), "hold_pct": avg(p, "hold_pct")} for p in ("all", "first_two_thirds", "last_third")},
                "coins_that_made_money": sum(1 for x in good if x["all"]["return_pct"] > 0)}

    def t_portfolio(_):
        with A.LOCK:
            q = A.quotes()
            bal = A.balances()
            pos = []
            for p in A.STATE["positions"].values():
                bid = q.get(p["product"], {}).get("bid", 0)
                row = {k: p.get(k) for k in ("product", "status", "order", "entry", "stop", "tp", "cost", "opened", "bot", "paper", "limit")}
                if p.get("status") == "open" and bid:
                    row["profit_after_fees"] = round(p["size"] * bid * (1 - A.taker_fee()) - p["cost"], 2)
                pos.append(row)
            trades = [{k: t.get(k) for k in ("product", "opened", "closed", "pnl", "reason", "bot", "paper")} for t in A.STATE["trades"][:10]]
            bv = A.bot_view()
            stocks = None
            S = getattr(A, "STOCKS", None)
            if S and S.ready():
                try:
                    sm = S.summary()
                    stocks = {k: sm[k] for k in ("equity", "cash", "today", "market_open", "next_open", "next_close", "positions", "history")}
                    stocks["history"] = stocks["history"][:10]
                    stocks["account"] = "Alpaca paper (practice money)"
                except Exception as e:
                    stocks = {"error": str(e)[:200]}
            return {"mode": "demo" if A.DEMO else ("real money" if A.LIVE else "paper (practice money)"),
                    "cash_usd": round(bal.get("USD", 0) + bal.get("USDC", 0), 2),
                    "holdings": [h for h in A.holdings(bal) if (h.get("usd") or 0) >= 0.5][:15], "open_trades": pos,
                    "today_result_usd": round(A.realized_today(not A.LIVE), 2), "recent_trades": trades,
                    "limits": {"max_per_order_usd": A.MAX_ORDER_USD, "daily_loss_limit_usd": A.DAILY_LOSS_LIMIT_USD},
                    "fees": {"market": A.taker_fee(), "limit": A.maker_fee()},
                    "stocks": stocks or "not connected (no Alpaca keys yet)",
                    "auto_trader": {"mode": bv["mode"], "config": bv["config"], "today_trades": bv["today_trades"], "today_pnl": bv["today_pnl"],
                                    "log": [f"{x['t']} {x['action']} {x['coin']} {x['msg']}" for x in bv["log"][:8]]}}

    def t_propose_trade(i, chat):
        pid = (i.get("product") or "").upper()
        usd, sp, tp = round(A.f(i.get("usd")), 2), A.f(i.get("stop_pct")), A.f(i.get("tp_pct"))
        with A.LOCK:
            err = A.check_buy(pid, usd, sp / 100, tp / 100, not A.LIVE)
            price = A.quotes(pid).get(pid, {}) if not err else {}
        if err:
            return {"error": err}
        pr = {"id": uuid.uuid4().hex[:12], "chat": chat, "kind": "trade", "t": time.time(), "product": pid, "usd": usd, "stop_pct": sp,
              "tp_pct": tp, "order": "limit" if i.get("order") == "limit" else "market", "reason": str(i.get("reason", ""))[:400],
              "price": price.get("ask") if i.get("order") != "limit" else price.get("bid"), "paper": not A.LIVE}
        with lock:
            proposals[pr["id"]] = pr
        return {"proposed": True, "note": "Shown to the user with an Approve button. Nothing is bought until they press it.",
                "approx_price": pr["price"], "max_loss_usd_if_stop_hits": round(usd * (sp / 100 + 0.014), 2)}

    def t_propose_bot(i, chat):
        st = i.get("settings") or {}
        if not isinstance(st, dict):
            return {"error": "settings must be an object"}
        with A.LOCK:
            new = A.bot_clean({**A.BOT["config"], **st})
            old = dict(A.BOT["config"])
        changes = {k: [old.get(k), v] for k, v in new.items() if old.get(k) != v}
        if not changes:
            return {"error": "Those are already the current settings."}
        pr = {"id": uuid.uuid4().hex[:12], "chat": chat, "kind": "bot", "t": time.time(), "settings": new, "changes": changes,
              "reason": str(i.get("reason", ""))[:400]}
        with lock:
            proposals[pr["id"]] = pr
        return {"proposed": True, "changes_old_new": changes, "note": "Shown to the user with an Approve button. Nothing changes until they press it."}

    def stocks_ready():
        S = getattr(A, "STOCKS", None)
        if not S or not S.ready():
            raise LookupError("Stocks aren't connected: the user needs to add their Alpaca paper-trading keys on the Account tab.")
        return S

    def t_stock_market(i):
        S = stocks_ready()
        kind = i.get("list") if i.get("list") in ("active", "gainers", "losers", "cheap") else "active"
        lim = max(1, min(40, int(i.get("limit") or 15)))
        ls = S.lists()
        out = {"list": kind, "stocks": ls.get(kind, [])[:lim], "market_open": S.clock()["open"]}
        if ls.get("note"):
            out["note"] = ls["note"]
        return out

    def t_stock_details(i):
        S = stocks_ready()
        d = S.details(i.get("symbol", ""))
        if not d.get("error"):
            d["market_open"] = S.clock()["open"]
        return d

    def t_propose_stock(i, chat):
        S = stocks_ready()
        with A.LOCK:
            p, err = S.plan(i.get("symbol"), i.get("usd"), i.get("stop_pct"), i.get("tp_pct"))
        if err:
            return {"error": err}
        pr = {"id": uuid.uuid4().hex[:12], "chat": chat, "kind": "stock", "t": time.time(), "symbol": p["symbol"], "name": p["name"],
              "usd": float(i.get("usd")), "qty": p["qty"], "price": p["price"], "stop_pct": p["stop_pct"], "tp_pct": p["tp_pct"],
              "max_loss": p["max_loss"], "reason": str(i.get("reason", ""))[:400], "paper": True}
        with lock:
            proposals[pr["id"]] = pr
        out = {"proposed": True, "note": "Shown to the user with an Approve button. Nothing is bought until they press it.",
               "shares": p["qty"], "approx_price": p["price"], "cost": p["cost"], "max_loss_usd_if_stop_hits": p["max_loss"]}
        if not S.clock()["open"]:
            out["warning"] = "The market is closed now, so Approve will be refused until it opens."
        if p["note"]:
            out["warning_for_user"] = p["note"]
        return out

    def t_autopilot(i):
        act, mkt = i.get("action"), i.get("market")
        if mkt == "stocks":
            B = getattr(A, "STOCKBOT", None)
            if not B:
                return {"error": "The stock auto-tester isn't available on this server."}
            stocks_ready()
            if act in ("start", "stop"):
                v = B.set_on(act == "start", i.get("usd_per_stock_trade"), source="the AI assistant (you asked)")
            else:
                v = B.view()
            return {k: v[k] for k in ("enabled", "usd", "started", "testers", "open", "limits")} | {
                "recent_trades": v["trades"][:10], "log": [f"{x['t']} {x['tester']} {x['sym']} {x['msg']}" for x in v["log"][:8]],
                "market_open": stocks_ready().clock()["open"], "money": "Alpaca paper account: practice money"}
        P = A.AUTOPILOT
        if act == "status":
            return P.view() | {"auto_trader": {k: A.BOT["config"][k] for k in ("enabled", "rule", "granularity", "coins", "usd", "stop_pct", "tp_pct")}}
        if act == "start" and A.LIVE:
            return {"error": "This site trades real money, so Autopilot can't be switched on from the chat. The user can switch it on "
                             "themselves on the Auto-trader tab."}
        msg = P.set_on(act == "start", source="the AI assistant (you asked)")
        return {"result": msg, **P.view(), "money": "real money" if A.LIVE else "paper: practice money"}

    TOOLS = {"autopilot": t_autopilot, "market_overview": t_market, "coin_details": t_coin, "scan_now": t_scan, "backtest": t_backtest, "portfolio": t_portfolio,
             "stock_market": t_stock_market, "stock_details": t_stock_details}

    def run_tool(name, inp, chat):
        try:
            if name == "propose_trade":
                return t_propose_trade(inp, chat)
            if name == "propose_auto_trader":
                return t_propose_bot(inp, chat)
            if name == "propose_stock_trade":
                return t_propose_stock(inp, chat)
            if name in TOOLS:
                return TOOLS[name](inp or {})
            return {"error": "unknown tool"}
        except LookupError as e:
            return {"error": str(e)}
        except Exception as e:
            return {"error": f"{type(e).__name__}: {str(e)[:300]}"}

    # ------------------------------------------------------------ routes

    @app.get("/api/assistant")
    def assistant_status():
        return {"ready": bool(api_key()), "model": MODEL, "can_upload": bool(A.KEY_UPLOAD)}

    STEP = {"market_overview": "Looking at the whole market", "coin_details": "Checking the coin in detail", "scan_now": "Scanning coins for signals",
            "backtest": "Testing the rule on real past prices", "portfolio": "Reading your portfolio and trades", "propose_trade": "Writing a trade proposal",
            "propose_auto_trader": "Writing new auto-trader settings", "propose_stock_trade": "Writing a stock proposal", "stock_market": "Looking at US stocks",
            "stock_details": "Checking the stock in detail", "autopilot": "Working with Autopilot", "web_search": "Searching recent news"}
    state = {"model": MODEL}

    def snapshot():
        """A short live summary sent with each question, so the assistant knows the basics without spending a tool call."""
        try:
            from zoneinfo import ZoneInfo
            from datetime import datetime
            now = datetime.now(ZoneInfo(os.getenv("TIMEZONE", "America/New_York"))).strftime("%A %Y-%m-%d %H:%M %Z")
            with A.LOCK:
                bal = A.balances()
                open_ = [f"{p['product']} ({p.get('status')}{', auto-trader' if p.get('bot') else ''})" for p in A.STATE["positions"].values()]
                bot_on = A.BOT["config"]["enabled"]
            ap = A.AUTOPILOT.view() if getattr(A, "AUTOPILOT", None) else {}
            sb = getattr(A, "STOCKBOT", None)
            return (f"[Live app snapshot, not written by the user. Time: {now}. Mode: "
                    f"{'demo' if A.DEMO else ('REAL MONEY' if A.LIVE else 'paper (practice money)')}. "
                    f"Cash: ${bal.get('USD', 0) + bal.get('USDC', 0):,.2f}. Open trades: {', '.join(open_) or 'none'}. "
                    f"Auto-trader: {'on' if bot_on else 'off'}. Crypto Autopilot: {'on' if ap.get('on') else 'off'}"
                    f"{', ' + str(ap.get('status')) if ap.get('on') else ''}. "
                    f"Stock auto-tester: {'on' if sb and sb.view().get('enabled') else 'off'}.]")
        except Exception as e:
            return f"[Live app snapshot unavailable: {type(e).__name__}]"

    def converse(text, chat):
        """Run one question through Claude, yielding events for the page: status steps, reply text as it is written,
        proposals, and a final 'done'. Trades are never placed here; proposals wait for the user's Approve."""
        import anthropic
        with lock:
            fresh = bool(chat) and chat not in chats
            chat = chat or uuid.uuid4().hex
            msgs = chats.setdefault(chat, {"messages": [], "busy": False, "t": time.time()})
            if msgs["busy"]:
                yield {"type": "error", "message": "Still working on your last question."}
                return
            if len(msgs["messages"]) > 120:
                yield {"type": "error", "message": "This conversation is long. Press New chat to start a fresh one."}
                return
            msgs["busy"] = True
            msgs["t"] = time.time()
            before = set(proposals)
        yield {"type": "start", "chat": chat, "fresh": fresh}
        history = msgs["messages"]
        history.append({"role": "user", "content": [{"type": "text", "text": snapshot()}, {"type": "text", "text": text}]})
        used, sources, reply = [], [], ""
        tools = [dict(t, eager_input_streaming=True) for t in tools_spec()] + [
            {"type": "web_search_20260318", "name": "web_search", "max_uses": 3}]
        try:
            cl = client()
            rounds = bad_json = 0
            while rounds < MAX_TOOL_ROUNDS:
                rounds += 1
                turn_text, last_kind = "", ""
                try:
                    with cl.beta.messages.stream(
                            model=state["model"], max_tokens=32000, system=SYSTEM, tools=tools, messages=history,
                            output_config={"effort": "medium"}, cache_control={"type": "ephemeral"},
                            betas=["server-side-fallback-2026-07-01"], fallbacks="default") as stream:
                        for ev in stream:
                            if ev.type == "content_block_start":
                                kind = getattr(ev.content_block, "type", "")
                                if kind in ("tool_use", "server_tool_use"):
                                    name = getattr(ev.content_block, "name", "")
                                    yield {"type": "step", "text": STEP.get(name, "Working")}
                                elif kind == "text" and turn_text and last_kind != "text":  # text after a search: start a new paragraph
                                    turn_text += "\n\n"
                                    yield {"type": "text", "text": "\n\n"}
                                last_kind = kind
                            elif ev.type == "text":
                                turn_text += ev.text
                                yield {"type": "text", "text": ev.text}
                        resp = stream.get_final_message()
                    bad_json = 0
                except ValueError:  # a tool call's input wasn't valid JSON: ask again (twice at most)
                    bad_json += 1
                    if bad_json > 2:
                        raise
                    continue
                except anthropic.BadRequestError as e:
                    if state["model"] != OLD_MODEL and "retention" in str(e).lower():
                        state["model"] = OLD_MODEL  # this Claude account can't use the newest model; use the one before it
                        rounds -= 1
                        continue
                    raise
                for b in resp.content:
                    for c in (getattr(b, "citations", None) or []):
                        u = getattr(c, "url", None)
                        if u and u not in [x["url"] for x in sources]:
                            sources.append({"url": u, "title": getattr(c, "title", None) or u})
                    if getattr(b, "type", "") == "server_tool_use":
                        used.append(getattr(b, "name", "web_search"))
                if resp.stop_reason == "refusal":
                    history.append({"role": "assistant", "content": resp.content or [{"type": "text", "text": "(declined)"}]})
                    reply = "Sorry, I can't help with that one."
                    yield {"type": "replace", "text": reply}
                    break
                history.append({"role": "assistant", "content": resp.content})
                reply = (reply + "\n\n" if reply and turn_text else reply) + turn_text
                if resp.stop_reason == "pause_turn":
                    continue
                calls = [b for b in resp.content if b.type == "tool_use"]
                if resp.stop_reason != "tool_use" or not calls:
                    if resp.stop_reason == "max_tokens":
                        yield {"type": "text", "text": "\n\n(I ran out of room there. Ask me to continue.)"}
                    break
                if turn_text:
                    yield {"type": "text", "text": "\n\n"}
                results = []
                for b in calls:
                    used.append(b.name)
                    out = run_tool(b.name, b.input if isinstance(b.input, dict) else {}, chat)
                    results.append({"type": "tool_result", "tool_use_id": b.id, "content": json.dumps(out, default=str)[:60000],
                                    **({"is_error": True} if isinstance(out, dict) and "error" in out else {})})
                    for pr in new_proposals(chat, before):
                        before.add(pr["id"])
                        yield {"type": "proposal", "proposal": pr}
                history.append({"role": "user", "content": results})
            else:
                note = "I had to stop there because that took too many steps. Ask me a narrower question."
                history.append({"role": "assistant", "content": note})
                yield {"type": "text", "text": "\n\n" + note}
            yield {"type": "done", "chat": chat, "tools": used, "sources": sources[:8]}
        except anthropic.AuthenticationError:
            key_cache.update(key=None, t=0)
            yield {"type": "error", "message": "Claude didn't accept the API key. Add a new one on the Account tab."}
        except anthropic.RateLimitError:
            yield {"type": "error", "message": "Claude is busy or your API account hit its limit. Try again in a minute, or check your Claude Console billing."}
        except anthropic.APIStatusError as e:
            yield {"type": "error", "message": f"Claude returned an error ({e.status_code}). Try again."}
        except anthropic.APIConnectionError:
            yield {"type": "error", "message": "Couldn't reach Claude. Try again."}
        except Exception as e:
            yield {"type": "error", "message": f"Something went wrong ({type(e).__name__}). Try again."}
        finally:
            drop_dangling(history)
            with lock:
                msgs["busy"] = False

    def chat_args():
        body = request_json()
        return str(body.get("message") or "").strip()[:4000], str(body.get("chat") or "")[:40]

    @app.post("/api/assistant")
    def assistant_chat():
        """The whole answer in one JSON reply (used by tests and older pages)."""
        text, chat = chat_args()
        if not text:
            return {"error": "Type a question."}, 400
        if not api_key():
            return {"error": "The AI assistant needs a Claude API key. Add one on the Account tab."}, 400
        out = {"chat": chat, "reply": "", "proposals": [], "tools": [], "sources": []}
        for ev in converse(text, chat):
            t = ev["type"]
            if t == "error":
                return {"error": ev["message"]}, 409 if "Still working" in ev["message"] else 502
            if t == "text":
                out["reply"] += ev["text"]
            elif t == "replace":
                out["reply"] = ev["text"]
            elif t == "proposal":
                out["proposals"].append(ev["proposal"])
            elif t in ("start", "done"):
                out["chat"] = ev["chat"]
                if t == "done":
                    out["tools"], out["sources"] = ev["tools"], ev["sources"]
        out["reply"] = out["reply"].strip() or "Done."
        return out

    @app.post("/api/assistant/stream")
    def assistant_stream():
        """The answer as it is written (server-sent events), so the page can show each step and the words as they arrive."""
        from flask import Response
        text, chat = chat_args()
        if not text:
            return {"error": "Type a question."}, 400
        if not api_key():
            return {"error": "The AI assistant needs a Claude API key. Add one on the Account tab."}, 400

        def gen():
            yield ": start\n\n"
            for ev in converse(text, chat):
                yield "data: " + json.dumps(ev, default=str) + "\n\n"

        return Response(gen(), mimetype="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    def drop_dangling(history):
        """Keep the conversation valid if a turn failed midway: it must end with an assistant turn (or be empty)."""
        while history and history[-1]["role"] == "user":
            history.pop()
            if history and history[-1]["role"] == "assistant" and any(getattr(b, "type", None) == "tool_use" for b in (history[-1]["content"] if isinstance(history[-1]["content"], list) else [])):
                history.pop()

    def new_proposals(chat, before):
        with lock:
            now = time.time()
            for k in [k for k, v in proposals.items() if now - v["t"] > 900]:
                del proposals[k]
            return [public(p) for k, p in proposals.items() if p["chat"] == chat and k not in before]

    def public(p):
        return {k: v for k, v in p.items() if k not in ("chat",)}

    @app.post("/api/assistant/approve")
    def assistant_approve():
        b = request_json()
        with lock:
            pr = proposals.pop(str(b.get("id") or ""), None)
        if not pr or time.time() - pr["t"] > 900:
            return {"error": "This proposal expired. Ask the assistant again."}, 400
        with A.LOCK:
            if pr["kind"] == "stock":
                r, err = stocks_ready().buy(pr["symbol"], pr["usd"], pr["stop_pct"], pr["tp_pct"])
                if err:
                    return {"error": err}, 400
                return {"ok": True, "message": f"Bought {r['qty']} {r['symbol']} (practice money). Alpaca holds the stop-loss and take-profit."}
            if pr["kind"] == "trade":
                pos, err = A.open_position(pr["product"], pr["usd"], pr["stop_pct"] / 100, pr["tp_pct"] / 100, limit=pr["order"] == "limit")
                if err:
                    return {"error": err}, 400
                return {"ok": True, "message": ("Limit buy placed." if pr["order"] == "limit" else "Bought.") + (" (paper)" if pos["paper"] else "")}
            was = A.BOT["config"]["enabled"]
            A.BOT["config"] = A.bot_clean(pr["settings"])
            if A.BOT["config"]["enabled"] != was:
                A.bot_log("", "on" if A.BOT["config"]["enabled"] else "off", "Switched " + ("on" if A.BOT["config"]["enabled"] else "off") + " by approving the AI assistant's proposal.")
            if A.BOT["config"]["enabled"] and not was:
                A.BOT["seen"], A.BOT["scanned"] = {}, 0
            A.bot_log("", "on" if A.BOT["config"]["enabled"] else "off", "Settings changed by approving the AI assistant's proposal: " + pr["reason"][:200])
            A.save_bot()
            return {"ok": True, "message": "Auto-trader settings saved."}

    @app.post("/api/assistant/new")
    def assistant_new():
        b = request_json()
        with lock:
            chats.pop(str(b.get("chat") or ""), None)
        return {"ok": True}

    @app.post("/api/anthropic-key")
    def anthropic_key_upload():
        if not A.KEY_UPLOAD:
            from flask import abort
            abort(404)
        key = str(request_json().get("key") or "").strip()
        if not key.startswith("sk-ant-") or len(key) > 300:
            return {"error": "That doesn't look like a Claude API key (it starts with sk-ant-)."}, 400
        import anthropic
        try:
            anthropic.Anthropic(api_key=key, timeout=20, max_retries=1).models.retrieve(MODEL)
        except anthropic.AuthenticationError:
            return {"error": "Claude didn't accept this key. Copy it again from the Claude Console."}, 400
        except anthropic.APIError as e:
            return {"error": f"Couldn't check the key with Claude ({str(e)[:120]})."}, 400
        import base64
        A.gcp_call("https://secretmanager.googleapis.com/v1/projects/{project}/secrets/" + SECRET + ":addVersion",
                   {"payload": {"data": base64.b64encode(key.encode()).decode()}})
        key_cache.update(key=key, t=time.time())
        return {"ok": True}

    def request_json():
        from flask import request
        return request.get_json(force=True, silent=True) or {}
