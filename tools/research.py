"""Backtest day-trading rules on real Coinbase candles. Same rules as the site's Lab and auto-trader.

What it tests, on the top coins by volume:
  rules     trend (EMA cross), dip-buy (RSI), breakout, dip-and-bounce (fell X% from the 24h high, then a green candle),
            momentum (up X% in the last few hours)
  exits     stop-loss, take-profit, a time limit (sell after 24h whatever happens), and the rule's own exit signal
  orders    "market" (instant, taker fee on every fill) or "limit" (buy at the signal price if the market trades down to it within
            one candle, maker fee; the take-profit is a resting limit too, so maker; stops and time exits stay taker)
  filter    none, or only buy while Bitcoin's daily close is above its 20-day or 50-day average
  shorts    the mirror-image rules (profit when the price falls), for information: a Coinbase spot account can't short

Train on the first 2/3 of the history, then report the same settings on the last 1/3 (which the ranking never saw).
Env: COINS (15), TAKER (0.009), MAKER (0.005), CACHE (pickle path to reuse downloaded candles), OUT (json results path).
"""
import bisect, json, os, pickle, time, urllib.error, urllib.request

import numpy as np

API = "https://api.coinbase.com/api/v3/brokerage/market"
STABLES = {"USDT", "USDC", "DAI", "PYUSD", "EURC", "GUSD", "USDS", "FDUSD", "TUSD", "PAX", "RLUSD", "USD1", "EUR", "GBP"}
SEC = {"ONE_HOUR": 3600, "FIFTEEN_MINUTE": 900, "ONE_DAY": 86400}
TAKER, MAKER, SLIP = float(os.getenv("TAKER", "0.009")), float(os.getenv("MAKER", "0.005")), 0.0005


def get(url, tries=5):
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "desk-research"}), timeout=20) as r:
                return json.loads(r.read())
        except (urllib.error.URLError, TimeoutError):
            time.sleep(1.5 * (i + 1))
    raise RuntimeError("failed " + url)


def top_coins(n):
    rows = []
    for p in get(API + "/products?product_type=SPOT")["products"]:
        if p.get("quote_currency_id") != "USD" or not p["product_id"].endswith("-USD") or p.get("base_currency_id") in STABLES:
            continue
        if p.get("status") != "online" or any(p.get(k) for k in ("trading_disabled", "is_disabled", "cancel_only", "limit_only", "post_only", "view_only")):
            continue
        vol = float(p.get("approximate_quote_24h_volume") or 0) or float(p.get("volume_24h") or 0) * float(p.get("price") or 0)
        rows.append((vol, p["product_id"]))
    rows.sort(reverse=True)
    return [pid for _, pid in rows[:n]]


def candles(pid, gran, days):
    sec = SEC[gran]; end = int(time.time()) // sec * sec; start = end - days * 86400; out = {}; t = end
    while t > start:
        s = max(start, t - 300 * sec)
        for c in get(f"{API}/products/{pid}/candles?start={s}&end={t}&granularity={gran}").get("candles", []):
            out[int(c["start"])] = (int(c["start"]), float(c["open"]), float(c["high"]), float(c["low"]), float(c["close"]))
        t = s; time.sleep(0.12)
    done = [out[k] for k in sorted(out) if k + sec <= end]  # completed candles only
    return np.array(done, dtype=float)


def ema(a, n):
    k, o, e = 2 / (n + 1), np.empty(len(a)), a[0]
    for i, v in enumerate(a):
        e = v * k + e * (1 - k); o[i] = e
    return o


def rsi(a, n):
    o, g, l = np.full(len(a), 50.0), 0.0, 0.0
    for i in range(1, len(a)):
        d = a[i] - a[i - 1]; up, dn = max(d, 0), max(-d, 0)
        if i <= n: g += up / n; l += dn / n
        else: g = (g * (n - 1) + up) / n; l = (l * (n - 1) + dn) / n
        if i >= n: o[i] = 100.0 if l == 0 else 100 - 100 / (1 + g / l)
    return o


def prev_max(a, n):  # max of a[i-n:i] at each i (nan before n)
    o = np.full(len(a), np.nan)
    if len(a) > n:
        o[n:] = np.lib.stride_tricks.sliding_window_view(a[:-1], n).max(axis=1)
    return o


def prev_min(a, n):
    return -prev_max(-a, n)


def signals(cs, r, sec):
    """Entry and exit signal arrays for rule r (decided on each candle's close), the warm-up length, and the side (1 long, -1 short)."""
    O, H, L, C = cs[:, 1], cs[:, 2], cs[:, 3], cs[:, 4]
    hc = lambda h: max(1, round(h * 3600 / sec))
    s, side, ex = r["s"], -1 if r["s"].startswith("short") else 1, None
    with np.errstate(invalid="ignore"):
        if s in ("ema", "short_ema"):
            a, b = ema(C, r["ef"]), ema(C, r["es"]); warm = r["es"]
            up, upp = a > b, np.r_[False, a[:-1] > b[:-1]]
            ent, ex = (up & ~upp, ~up) if side == 1 else (~up & upp, up)
        elif s == "rsi":
            x = rsi(C, r["rp"]); warm = r["rp"] + 1; ent, ex = x < r["rl"], x > r["rh"]
        elif s == "brk":
            n = hc(r["bh"]); m = max(2, n // 2); warm = n + 1
            ent, ex = C > prev_max(H, n), C < prev_min(L, m)
        elif s == "dip":
            n = hc(24); warm = n + 1
            ent = (C <= prev_max(H, n) * (1 - r["x"])) & (C > O)
        elif s in ("mom", "short_mom"):
            n = hc(r["lh"]); warm = n + 1
            back = np.r_[np.full(n, np.nan), C[:-n]]
            ent = (C >= back * (1 + r["x"])) & (C >= prev_max(C, n)) if side == 1 else (C <= back * (1 - r["x"])) & (C <= prev_min(C, n))
    ent = np.nan_to_num(ent).astype(bool)
    return ent, (None if ex is None else np.nan_to_num(ex).astype(bool)), warm, side


def regime(cs, sec, btc_day, days, side):
    """True where Bitcoin's last completed daily close is above (long) or below (short) its `days`-day average."""
    if not days:
        return np.ones(len(cs), dtype=bool)
    ends = btc_day[:, 0] + 86400
    up = btc_day[:, 4] > ema(btc_day[:, 4], days)
    idx = np.searchsorted(ends, cs[:, 0] + sec, side="right") - 1
    ok = np.where(idx >= days, up[np.clip(idx, 0, None)], False)
    return ok if side == 1 else np.where(idx >= days, ~ok, False)


def sim(cs, ent, ex, warm, side, ok, lo, hi, o):
    """Trade candles lo..hi-1 with one position at a time. Returns per-trade returns (after fees) and the buy-and-hold return."""
    O, H, L, C = cs[:, 1].tolist(), cs[:, 2].tolist(), cs[:, 3].tolist(), cs[:, 4].tolist()
    ent, ok = ent.tolist(), ok.tolist(); ex = ex.tolist() if ex is not None else None
    st, tp, hold, lmt = o["st"], o["tp"], o["hold"], o["fill"] == "lmt"
    fe, ftp = (MAKER, MAKER) if lmt else (TAKER, TAKER)
    rets, i, start = [], max(lo, warm), max(lo, warm)
    pos, px, k = False, 0.0, 0

    def close(x, fx):
        r = (x * (1 - fx)) / (px * (1 + fe)) - 1 if side == 1 else (px * (1 - fe) - x * (1 + fx)) / px
        rets.append(r)

    while i < hi:
        if pos:
            first = i == k  # the candle a limit buy filled on: only a stop can be assumed (worst case)
            if side == 1:
                sp, tq = px * (1 - st), px * (1 + tp)
                if st and L[i] <= sp: close((sp if first else min(O[i], sp)) * (1 - SLIP), TAKER); pos = False
                elif first: pass
                elif tp and H[i] >= tq: close(max(O[i], tq), ftp); pos = False
                elif ex is not None and ex[i]: close(C[i] * (1 - SLIP), TAKER); pos = False
                elif hold and i - k >= hold: close(C[i] * (1 - SLIP), TAKER); pos = False
            else:
                sp, tq = px * (1 + st), px * (1 - tp)
                if st and H[i] >= sp: close((sp if first else max(O[i], sp)) * (1 + SLIP), TAKER); pos = False
                elif first: pass
                elif tp and L[i] <= tq: close(min(O[i], tq), ftp); pos = False
                elif ex is not None and ex[i]: close(C[i] * (1 + SLIP), TAKER); pos = False
                elif hold and i - k >= hold: close(C[i] * (1 + SLIP), TAKER); pos = False
            i += 1
            continue
        if ent[i] and ok[i] and i < hi - 1:
            if not lmt:
                pos, px, k = True, C[i] * (1 + SLIP * side), i  # exits checked from the next candle
                i += 1
                continue
            j = i + 1
            if (L[j] < C[i]) if side == 1 else (H[j] > C[i]):  # the market traded through our limit price
                pos, px, k, i = True, C[i], j, j
                continue  # re-enter the loop on candle j for the worst-case stop check
        i += 1
    if pos:
        close(C[hi - 1] * (1 - SLIP * side), TAKER)
    return rets, C[hi - 1] / C[start] - 1


def rules():
    out = [{"s": "ema", "ef": a, "es": b} for a, b in ((9, 21), (20, 50), (50, 200))]
    out += [{"s": "rsi", "rp": 14, "rl": a, "rh": b} for a in (20, 30) for b in (55, 70)]
    out += [{"s": "brk", "bh": h} for h in (24, 72)]
    out += [{"s": "dip", "x": x} for x in (0.03, 0.05, 0.08)]
    out += [{"s": "mom", "lh": 4, "x": 0.02}, {"s": "mom", "lh": 4, "x": 0.04}, {"s": "mom", "lh": 24, "x": 0.05}]
    return out


def short_rules():
    return [{"s": "short_ema", "ef": a, "es": b} for a, b in ((9, 21), (20, 50), (50, 200))] + \
           [{"s": "short_mom", "lh": 4, "x": 0.02}, {"s": "short_mom", "lh": 4, "x": 0.04}, {"s": "short_mom", "lh": 24, "x": 0.05}]


def exits(r):
    for st in (0.02, 0.04, 0.0):
        for tp in (0.02, 0.05, 0.0):
            for hold in (24, 0):
                if r["s"] in ("dip", "mom", "short_mom") and not (tp or hold):
                    continue  # these rules have no exit signal of their own
                yield {"st": st, "tp": tp, "hold_h": hold}


def label(r, e, fill, filt):
    s = r["s"]
    name = {"ema": f"Trend EMA {r.get('ef')}/{r.get('es')}", "short_ema": f"SHORT trend EMA {r.get('ef')}/{r.get('es')}",
            "rsi": f"Dip-buy RSI<{r.get('rl')} sell>{r.get('rh')}", "brk": f"Breakout {r.get('bh')}h high",
            "dip": f"Dip {r.get('x', 0)*100:g}% off 24h high + green candle", "mom": f"Momentum +{r.get('x', 0)*100:g}% in {r.get('lh')}h",
            "short_mom": f"SHORT drop -{r.get('x', 0)*100:g}% in {r.get('lh')}h"}[s]
    ex = f"stop {e['st']*100:g}% target {e['tp']*100:g}% max {e['hold_h']}h".replace("stop 0%", "no stop").replace("target 0%", "no target").replace("max 0h", "no time limit")
    return f"{name} | {ex} | {'limit' if fill == 'lmt' else 'market'} | {'BTC>' + str(filt) + 'd avg' if filt else 'no filter'}"


def run_grid(series, btc_day, sec, rule_list):
    hc = lambda h: max(1, round(h * 3600 / sec)) if h else 0
    pre = {}
    for p, cs in series.items():
        for ri, r in enumerate(rule_list):
            pre[(p, ri)] = signals(cs, r, sec)
    regimes = {(p, f, side): regime(cs, sec, btc_day, f, side) for p, cs in series.items() for f in (0, 20, 50) for side in (1, -1)}
    res = []
    for ri, r in enumerate(rule_list):
        for e in exits(r):
            for fill in ("mkt", "lmt"):
                for filt in (0, 20, 50):
                    o = {"st": e["st"], "tp": e["tp"], "hold": hc(e["hold_h"]), "fill": fill}
                    agg = {"train": [], "test": [], "hold_train": [], "hold_test": [], "n_test": [], "wins_test": [], "days_test": []}
                    for p, cs in series.items():
                        ent, ex, warm, side = pre[(p, ri)]
                        ok = regimes[(p, filt, side)]
                        k = len(cs) * 2 // 3
                        tr, bh_tr = sim(cs, ent, ex, warm, side, ok, 0, k, o)
                        te, bh_te = sim(cs, ent, ex, warm, side, ok, k, len(cs), o)
                        agg["train"].append(float(np.prod([1 + x for x in tr]) - 1)); agg["test"].append(float(np.prod([1 + x for x in te]) - 1))
                        agg["hold_train"].append(bh_tr); agg["hold_test"].append(bh_te)
                        agg["n_test"].append(len(te)); agg["wins_test"].append(sum(1 for x in te if x > 0))
                        agg["days_test"].append((len(cs) - k) * sec / 86400)
                    n = len(series); nt = sum(agg["n_test"])
                    res.append({"rule": label(r, e, fill, filt), "kind": r["s"], "fill": fill, "filt": filt, "r": r, "e": e,
                                "train": sum(agg["train"]) / n, "test": sum(agg["test"]) / n,
                                "hold_train": sum(agg["hold_train"]) / n, "hold_test": sum(agg["hold_test"]) / n,
                                "coins_up_test": sum(1 for x in agg["test"] if x > 0), "coins": n,
                                "trades_test": nt, "trades_per_day": nt / sum(agg["days_test"]) * n if nt else 0,
                                "win_rate_test": sum(agg["wins_test"]) / nt if nt else 0})
    return res


def show(title, res, top=12):
    print(f"\n===== {title} =====")
    res = sorted(res, key=lambda r: -r["train"])
    print(f"{'rule (ranked by TRAIN result)':96} {'train':>7} {'TEST':>7} {'hold':>7} {'up':>5} {'tr/day':>6} {'win%':>5}")
    for r in res[:top]:
        print(f"{r['rule'][:96]:96} {r['train']*100:6.1f}% {r['test']*100:6.1f}% {r['hold_test']*100:6.1f}% {r['coins_up_test']:2}/{r['coins']:<2} {r['trades_per_day']:6.2f} {r['win_rate_test']*100:4.0f}%")
    both = sorted([r for r in res if r["train"] > 0 and r["test"] > 0 and r["trades_test"] >= r["coins"]], key=lambda r: -min(r["train"], r["test"]))
    print(f"profitable on BOTH train and test (with at least ~1 test trade per coin): {len(both)} of {len(res)}")
    for r in both[:8]:
        print(f"   {r['rule'][:96]:96} train {r['train']*100:6.1f}%  test {r['test']*100:6.1f}%  hold {r['hold_test']*100:6.1f}%  up {r['coins_up_test']}/{r['coins']}  {r['trades_per_day']:.2f}/day")
    print("effect of each choice (median TEST result over all settings with that choice; share of them that made money on test):")
    for key, vals in (("fill", ("mkt", "lmt")), ("filt", (0, 20, 50))):
        for v in vals:
            xs = [r["test"] for r in res if r[key] == v and r["trades_test"]]
            if xs:
                print(f"   {key}={v!s:4}  median {np.median(xs)*100:6.2f}%   made money {sum(1 for x in xs if x > 0)}/{len(xs)}")
    kinds = sorted({r["kind"] for r in res})
    for kd in kinds:
        xs = [r["test"] for r in res if r["kind"] == kd and r["trades_test"]]
        if xs:
            print(f"   rule={kd:9}  median {np.median(xs)*100:6.2f}%   best {max(xs)*100:6.2f}%   made money {sum(1 for x in xs if x > 0)}/{len(xs)}")
    return res


def main():
    cache = os.getenv("CACHE")
    if cache and os.path.exists(cache):
        coins, data = pickle.load(open(cache, "rb"))
    else:
        coins = top_coins(int(os.getenv("COINS", "15"))); data = {}
        print("COINS", coins, flush=True)
        data[("ONE_DAY", "BTC-USD")] = candles("BTC-USD", "ONE_DAY", 330)
        for g, days in (("ONE_HOUR", 180), ("FIFTEEN_MINUTE", 60)):
            for p in coins:
                cs = candles(p, g, days)
                if len(cs) > 400: data[(g, p)] = cs
            print("loaded", g, sum(1 for k in data if k[0] == g), "coins", flush=True)
        if cache:
            pickle.dump((coins, data), open(cache, "wb"))
    btc_day = data[("ONE_DAY", "BTC-USD")]
    print(f"fees: market (taker) {TAKER*100:.2f}%, limit (maker) {MAKER*100:.2f}% per fill; slippage {SLIP*100:.2f}% on market fills")
    report = {}
    for g in ("ONE_HOUR", "FIFTEEN_MINUTE"):
        series = {p: data[(g, p)] for p in coins if (g, p) in data}
        span = [time.strftime("%Y-%m-%d", time.gmtime(min(cs[0, 0] for cs in series.values()))),
                time.strftime("%Y-%m-%d", time.gmtime(max(cs[-1, 0] for cs in series.values())))]
        t0 = time.time()
        longs = run_grid(series, btc_day, SEC[g], rules())
        report[g] = show(f"{g} LONG (buy then sell), {len(series)} coins, {span[0]} to {span[1]}", longs)
        shorts = run_grid(series, btc_day, SEC[g], short_rules())
        report[g + " SHORT"] = show(f"{g} SHORT (sell first, buy back lower; NOT possible on a Coinbase spot account)", shorts, 8)
        print(f"({time.time() - t0:.0f}s)", flush=True)
    out = os.getenv("OUT")
    if out:
        json.dump({k: sorted(v, key=lambda r: -r["train"]) for k, v in report.items()}, open(out, "w"))
    print("EXIT 0")


if __name__ == "__main__":
    main()
