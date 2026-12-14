"""Backtest day-trading rules on 6 months of real US stock prices (Alpaca, full-market SIP data). Same rules and the same
simulator as tools/research.py (the coins research), so results compare directly.

What it tests:
  stocks    today's 100 most active US stocks, split by share price: under $5, $5 to $50, over $50 (up to 12 each, busiest first;
            only stocks listed on a US exchange). Picking today's busiest stocks flatters the results a little: they are the
            ones that kept trading.
  hours     regular session only (9:30 to 16:00 New York time); 1-hour candles are built from 15-minute ones inside the session
  modes     "day": every position is sold at the session's last candle (a true day trade, nothing held overnight)
            "swing": positions may be held overnight (1-hour candles only)
  costs     no commission; half the bid-ask spread on every market fill, at least half a cent a share (0.05% minimum), which
            hurts cheap stocks most
  filter    none, or only buy while SPY's daily close is above its 20-day average (the stock-market version of the Bitcoin filter)
  split     tuned on the first 2/3 of the history, then the same settings reported on the last 1/3 (which the ranking never saw)

Keys: ALPACA_KEY='{"id": "...", "secret": "..."}' (as stored by the site) or ALPACA_KEY_ID and ALPACA_SECRET_KEY.
Env: DAYS (180), PER_GROUP (12), CACHE (pickle path to reuse downloaded prices), OUT (json results path).
Run on Google Cloud with ./research_stocks.sh, which reads your keys from Secret Manager.
"""
import json, os, pickle, sys, time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import research as R  # noqa: E402

NY = ZoneInfo("America/New_York")
EXCHANGES = {"NYSE", "NASDAQ", "ARCA", "AMEX", "BATS"}
GROUPS = (("under $5", 0, 5), ("$5 to $50", 5, 50), ("over $50", 50, 1e9))


def clients():
    k = os.getenv("ALPACA_KEY")
    kid, sec = (json.loads(k)["id"], json.loads(k)["secret"]) if k else (os.environ["ALPACA_KEY_ID"], os.environ["ALPACA_SECRET_KEY"])
    from alpaca.data.historical import StockHistoricalDataClient
    from alpaca.data.historical.screener import ScreenerClient
    from alpaca.trading.client import TradingClient
    return (TradingClient(kid, sec, paper=True, raw_data=True), StockHistoricalDataClient(kid, sec, raw_data=True),
            ScreenerClient(kid, sec, raw_data=True))


def universe(tc, dc, sc, per_group):
    from alpaca.data.enums import DataFeed
    from alpaca.data.requests import MostActivesRequest, StockSnapshotRequest
    act = [x["symbol"] for x in sc.get_most_actives(MostActivesRequest(top=100)).get("most_actives", [])]
    snaps = dc.get_stock_snapshot(StockSnapshotRequest(symbol_or_symbols=act, feed=DataFeed.IEX)) or {}
    out = {g[0]: [] for g in GROUPS}
    for s in act:
        snap = snaps.get(s) or {}
        px = ((snap.get("prevDailyBar") or {}).get("c")) or ((snap.get("latestTrade") or {}).get("p"))
        if not px:
            continue
        try:
            a = tc.get(f"/assets/{s}")
        except Exception:
            continue
        if a.get("exchange") not in EXCHANGES or not a.get("tradable") or a.get("class", "us_equity") != "us_equity":
            continue
        for name, lo, hi in GROUPS:
            if lo <= px < hi and len(out[name]) < per_group:
                out[name].append(s)
    return out


def fetch(dc, syms, tf, days):
    from alpaca.data.enums import Adjustment, DataFeed
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
    end = datetime.now(timezone.utc) - timedelta(minutes=16)  # the free plan allows SIP history older than 15 minutes
    t = TimeFrame(15, TimeFrameUnit.Minute) if tf == "15Min" else TimeFrame(1, TimeFrameUnit.Day)
    out = {}
    for i in range(0, len(syms), 10):
        raw = dc.get_stock_bars(StockBarsRequest(symbol_or_symbols=syms[i:i + 10], timeframe=t, start=end - timedelta(days=days), end=end,
                                                 feed=DataFeed.SIP, adjustment=Adjustment.ALL)) or {}
        for s, bars in raw.items():
            rows = []
            for b in bars:
                ts = b["t"]
                ts = datetime.fromisoformat(ts.replace("Z", "+00:00")) if isinstance(ts, str) else ts
                rows.append((ts.timestamp(), b["o"], b["h"], b["l"], b["c"], b.get("v", 0)))
            out[s] = np.array(rows, dtype=float)
        print(f"  loaded {tf} {min(i + 10, len(syms))}/{len(syms)}", flush=True)
    return out


def session(cs15):
    """Keep regular-session 15-minute bars. Returns (bars, session-day key per bar)."""
    keep, day = [], []
    for row in cs15:
        t = datetime.fromtimestamp(row[0], NY)
        m = t.hour * 60 + t.minute
        if 570 <= m < 960 and t.weekday() < 5:
            keep.append(row)
            day.append(t.year * 10000 + t.month * 100 + t.day)
    return np.array(keep), np.array(day)


def hourly(cs, day):
    """Session-aligned 1-hour bars (9:30, 10:30, ... 15:30 which is half an hour) from 15-minute bars."""
    out, days = [], []
    i = 0
    while i < len(cs):
        t = datetime.fromtimestamp(cs[i, 0], NY)
        slot = (t.hour * 60 + t.minute - 570) // 60
        j = i
        while j < len(cs) and day[j] == day[i] and (datetime.fromtimestamp(cs[j, 0], NY).hour * 60 + datetime.fromtimestamp(cs[j, 0], NY).minute - 570) // 60 == slot:
            j += 1
        g = cs[i:j]
        out.append((g[0, 0], g[0, 1], g[:, 2].max(), g[:, 3].min(), g[-1, 4], g[:, 5].sum()))
        days.append(day[i])
        i = j
    return np.array(out), np.array(days)


def run(series, spy_day, sec, mode):
    """Like research.run_grid, but long only, filter 0 or 20 (SPY), per-stock slippage, and in "day" mode a forced sell at each
    session's last bar (and no buying on it)."""
    hc = lambda h: max(1, round(h * 3600 / sec)) if h else 0
    pre = {}
    for p, (cs, day) in series.items():
        last = np.r_[day[1:] != day[:-1], True]
        for ri, r in enumerate(R.rules()):
            ent, ex, warm, side = R.signals(cs, r, sec)
            if mode == "day":
                ex = last if ex is None else (ex | last)
            pre[(p, ri)] = (ent, ex, warm, last)
    regimes = {(p, f): R.regime(cs, sec, spy_day, f, 1) for p, (cs, _) in series.items() for f in (0, 20)}
    slip = {p: max(0.0005, 0.005 / float(np.median(cs[:, 4]))) for p, (cs, _) in series.items()}
    res = []
    for ri, r in enumerate(R.rules()):
        for e in R.exits(r):
            if mode == "day" and e["hold_h"] >= 24:
                continue  # a day trade never lasts 24 hours
            for fill in ("mkt", "lmt"):
                for filt in (0, 20):
                    o = {"st": e["st"], "tp": e["tp"], "hold": hc(e["hold_h"]), "fill": fill}
                    tr_all, te_all, bh_tr, bh_te, n_te, w_te, d_te = [], [], [], [], [], [], []
                    for p, (cs, day) in series.items():
                        ent, ex, warm, last = pre[(p, ri)]
                        ok = regimes[(p, filt)] & (~last if mode == "day" else True)
                        R.SLIP = slip[p]
                        k = len(cs) * 2 // 3
                        tr, b1 = R.sim(cs, ent, ex, warm, 1, ok, 0, k, o) if warm < k - 1 else ([], cs[k - 1, 4] / cs[0, 4] - 1)
                        te, b2 = R.sim(cs, ent, ex, warm, 1, ok, k, len(cs), o) if warm < len(cs) - 1 else ([], cs[-1, 4] / cs[k, 4] - 1)
                        tr_all.append(float(np.prod([1 + x for x in tr]) - 1)); te_all.append(float(np.prod([1 + x for x in te]) - 1))
                        bh_tr.append(b1); bh_te.append(b2); n_te.append(len(te)); w_te.append(sum(1 for x in te if x > 0))
                        d_te.append(len(set(day[k:].tolist())))
                    n, nt = len(series), sum(n_te)
                    res.append({"rule": R.label(r, e, fill, filt).replace("BTC", "SPY").replace("Bitcoin", "SPY"), "kind": r["s"], "fill": fill,
                                "filt": filt, "r": r, "e": e, "train": sum(tr_all) / n, "test": sum(te_all) / n,
                                "hold_train": sum(bh_tr) / n, "hold_test": sum(bh_te) / n, "coins_up_test": sum(1 for x in te_all if x > 0),
                                "coins": n, "trades_test": nt, "trades_per_day": nt / sum(d_te) * n if nt else 0,
                                "win_rate_test": sum(w_te) / nt if nt else 0})
    return res


def main():
    days, per = int(os.getenv("DAYS", "180")), int(os.getenv("PER_GROUP", "12"))
    cache = os.getenv("CACHE")
    if cache and os.path.exists(cache):
        groups, data = pickle.load(open(cache, "rb"))
    else:
        tc, dc, sc = clients()
        groups = universe(tc, dc, sc, per)
        print("STOCKS", json.dumps(groups), flush=True)
        syms = sorted({s for g in groups.values() for s in g})
        data = {"15Min": fetch(dc, syms, "15Min", days), "SPY": fetch(dc, ["SPY"], "1Day", days + 120)["SPY"]}
        if cache:
            pickle.dump((groups, data), open(cache, "wb"))
    R.TAKER = R.MAKER = 0.0  # no commission; costs come from the spread (R.SLIP, set per stock)
    spy = data["SPY"]
    cut = spy[spy[:, 0] >= time.time() - days * 86400]
    if len(cut) > 1:
        print(f"SPY (the S&P 500) over these {days} days: {(cut[-1, 4] / cut[0, 4] - 1) * 100:+.1f}%")
    report = {}
    for gname, syms in groups.items():
        s15 = {}
        for s in syms:
            if s in data["15Min"] and len(data["15Min"][s]) > 500:
                cs, day = session(data["15Min"][s])
                if len(cs) > 400:
                    s15[s] = (cs, day)
        if not s15:
            continue
        s60 = {s: hourly(*v) for s, v in s15.items()}
        span = [datetime.fromtimestamp(min(v[0][0, 0] for v in s15.values()), NY).strftime("%Y-%m-%d"),
                datetime.fromtimestamp(max(v[0][-1, 0] for v in s15.values()), NY).strftime("%Y-%m-%d")]
        for label, series, sec, mode in (("15-minute candles, DAY trades (sold by the close)", s15, 900, "day"),
                                         ("1-hour candles, DAY trades (sold by the close)", s60, 3600, "day"),
                                         ("1-hour candles, SWING trades (may hold overnight)", s60, 3600, "swing")):
            t0 = time.time()
            res = run(series, spy, sec, mode)
            key = f"{gname} | {label}"
            report[key] = R.show(f"{key}: {len(series)} stocks ({', '.join(series)}), {span[0]} to {span[1]}", res)
            print(f"({time.time() - t0:.0f}s)", flush=True)
    out = os.getenv("OUT")
    if out:
        json.dump({k: sorted(v, key=lambda r: -r["train"])[:300] for k, v in report.items()}, open(out, "w"))
    print("SUMMARY (median TEST result over all settings; best setting that made money in BOTH periods):")
    for k, v in report.items():
        xs = [r["test"] for r in v if r["trades_test"]]
        both = [r for r in v if r["train"] > 0 and r["test"] > 0 and r["trades_test"] >= r["coins"]]
        best = max(both, key=lambda r: min(r["train"], r["test"])) if both else None
        print(f"  {k}: median {np.median(xs) * 100:+.1f}%, profitable in both {len(both)}/{len(v)}"
              + (f", best: {best['rule']} (train {best['train'] * 100:+.1f}%, test {best['test'] * 100:+.1f}%, hold {best['hold_test'] * 100:+.1f}%)" if best else ""))
    print("EXIT 0")


if __name__ == "__main__":
    main()
