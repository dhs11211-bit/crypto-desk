"""Backtest the desk's three rules on real Coinbase candles. Same logic as the site's Lab (JS) and auto-trader.
Train on the first 2/3 of the history, pick the best settings there, then report them on the last 1/3 (unseen)."""
import json, math, os, sys, time, urllib.request, urllib.error

API = "https://api.coinbase.com/api/v3/brokerage/market"
STABLES = {"USDT", "USDC", "DAI", "PYUSD", "EURC", "GUSD", "USDS", "FDUSD", "TUSD", "PAX", "RLUSD", "USD1", "EUR", "GBP"}
SEC = {"ONE_HOUR": 3600, "FIFTEEN_MINUTE": 900}

def get(url, tries=5):
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "desk-research"}), timeout=20) as r:
                return json.loads(r.read())
        except (urllib.error.URLError, TimeoutError) as e:
            time.sleep(1.5 * (i + 1))
    raise RuntimeError("failed " + url)

def top_coins(n):
    ps = get(API + "/products?product_type=SPOT")["products"]
    rows = []
    for p in ps:
        if p.get("quote_currency_id") != "USD" or not p["product_id"].endswith("-USD") or p.get("base_currency_id") in STABLES: continue
        if p.get("status") != "online" or any(p.get(k) for k in ("trading_disabled", "is_disabled", "cancel_only", "limit_only", "post_only", "view_only")): continue
        vol = float(p.get("approximate_quote_24h_volume") or 0) or float(p.get("volume_24h") or 0) * float(p.get("price") or 0)
        rows.append((vol, p["product_id"]))
    rows.sort(reverse=True)
    return [pid for _, pid in rows[:n]]

def candles(pid, gran, days):
    sec = SEC[gran]; end = int(time.time()) // sec * sec; start = end - days * 86400; out = {}; t = end
    while t > start:
        s = max(start, t - 300 * sec)
        for c in get(f"{API}/products/{pid}/candles?start={s}&end={t}&granularity={gran}").get("candles", []):
            out[int(c["start"])] = {"t": int(c["start"]), "o": float(c["open"]), "h": float(c["high"]), "l": float(c["low"]), "c": float(c["close"])}
        t = s; time.sleep(0.12)
    return [out[k] for k in sorted(out)]

def ema(a, n):
    k, o, e = 2 / (n + 1), [], a[0]
    for v in a: e = v * k + e * (1 - k); o.append(e)
    return o

def rsi(a, n):
    o, g, l = [50.0] * len(a), 0.0, 0.0
    for i in range(1, len(a)):
        d = a[i] - a[i - 1]; up, dn = max(d, 0), max(-d, 0)
        if i <= n: g += up / n; l += dn / n
        else: g = (g * (n - 1) + up) / n; l = (l * (n - 1) + dn) / n
        if i >= n: o[i] = 100.0 if l == 0 else 100 - 100 / (1 + g / l)
    return o

def backtest(cs, o):
    C = [c["c"] for c in cs]; H = [c["h"] for c in cs]; L = [c["l"] for c in cs]; N = len(C)
    if o["s"] == "ema":
        a, b = ema(C, o["ef"]), ema(C, o["es"]); warm = o["es"]
        ent = lambda i: a[i] > b[i] and a[i - 1] <= b[i - 1]; ex = lambda i: a[i] < b[i]
    elif o["s"] == "rsi":
        r = rsi(C, o["rp"]); warm = o["rp"] + 1
        ent = lambda i: r[i] < o["rl"]; ex = lambda i: r[i] > o["rh"]
    else:
        n = o["bl"]; m = max(2, n >> 1); warm = n + 1
        ent = lambda i: C[i] > max(H[i - n:i]); ex = lambda i: C[i] < min(L[i - m:i])
    cash, qty, entry, cost, fees, n_tr, wins = 1.0, 0.0, 0.0, 0.0, 0.0, 0, 0
    fee, slip, st, tp = o["fee"], o["slip"], o["st"], o["tp"]
    def sell(x):
        nonlocal cash, qty, fees, n_tr, wins
        x *= 1 - slip; g = qty * x; f = g * fee; cash += g - f; fees += f; n_tr += 1
        if g - f > cost: wins += 1
        qty = 0.0
    for i in range(warm, N):
        if qty:
            sp, tpp = entry * (1 - st), entry * (1 + tp)
            if st and L[i] <= sp: sell(min(cs[i]["o"], sp))
            elif tp and H[i] >= tpp: sell(max(cs[i]["o"], tpp))
            elif ex(i): sell(C[i])
        elif ent(i) and i < N - 1:
            x = C[i] * (1 + slip); qty = cash / (x * (1 + fee)); fees += qty * x * fee; cost = cash; cash = 0.0; entry = x
    if qty: sell(C[-1])
    return {"ret": cash - 1, "bh": C[-1] / C[warm] - 1, "n": n_tr, "win": wins / n_tr if n_tr else 0, "fees": fees}

def grid():
    base = [{"s": "ema", "ef": f, "es": s} for f, s in ((9, 21), (12, 26), (20, 50), (50, 200))]
    base += [{"s": "rsi", "rp": 14, "rl": rl, "rh": rh} for rl in (20, 25, 30) for rh in (55, 70)]
    base += [{"s": "brk", "bl": bl} for bl in (20, 50, 100)]
    out = []
    for b in base:
        for st in (0.03, 0.05, 0.0):
            for tp in (0.10, 0.0):
                out.append({**b, "st": st, "tp": tp, "slip": 0.0005})
    return out

def label(o):
    r = {"ema": f"Trend EMA {o.get('ef')}/{o.get('es')}", "rsi": f"Dip-buy RSI<{o.get('rl')} sell>{o.get('rh')}", "brk": f"Breakout {o.get('bl')}"}[o["s"]]
    return f"{r}, stop {o['st']*100:g}%, target {o['tp']*100:g}%".replace("stop 0%", "no stop").replace("target 0%", "no target")

def main():
    n = int(os.getenv("COINS", "15"))
    coins = top_coins(n); print("COINS", coins, flush=True)
    data = {}
    cache = os.getenv("CACHE")
    if cache and os.path.exists(cache):
        import pickle; coins, data = pickle.load(open(cache, "rb"))
    for g, days in (("ONE_HOUR", 180), ("FIFTEEN_MINUTE", 60)):
        if data: break
        for p in coins:
            cs = candles(p, g, days)
            if len(cs) > 300: data[(g, p)] = cs
        print("loaded", g, sum(1 for k in data if k[0] == g), "coins", flush=True)
    if cache and not os.path.exists(cache):
        import pickle; pickle.dump((coins, data), open(cache, "wb"))
    report = {}
    for g in ("ONE_HOUR", "FIFTEEN_MINUTE"):
        series = {p: data[(g, p)] for p in coins if (g, p) in data}
        for fee in [float(x) for x in os.getenv("FEES", "0.006,0.004").split(",")]:
            res = []
            for o in grid():
                o = {**o, "fee": fee}
                tr, te = [], []
                for p, cs in series.items():
                    k = len(cs) * 2 // 3
                    tr.append(backtest(cs[:k], o)); te.append(backtest(cs[k - 250:], o))  # 250-candle warm-up overlap
                avg = lambda xs, key: sum(x[key] for x in xs) / len(xs)
                res.append({"rule": label(o), "o": o, "train": avg(tr, "ret"), "test": avg(te, "ret"), "test_bh": avg(te, "bh"), "train_bh": avg(tr, "bh"),
                            "test_win_coins": sum(1 for x in te if x["ret"] > 0), "test_beat_hold": sum(1 for x in te if x["ret"] > x["bh"]),
                            "test_trades": avg(te, "n"), "coins": len(te)})
            res.sort(key=lambda r: -r["train"])
            report[f"{g} fee {fee*100:.1f}%"] = res
            print(f"\n===== {g}, fee {fee*100:.1f}% per fill, {len(series)} coins. Ranked by TRAIN result; TEST is the unseen last third =====")
            print(f"{'rule':58} {'train':>8} {'TEST':>8} {'hold':>8} {'made $':>7} {'beat hold':>9} {'trades':>6}")
            for r in res[:12]:
                print(f"{r['rule']:58} {r['train']*100:7.1f}% {r['test']*100:7.1f}% {r['test_bh']*100:7.1f}% {r['test_win_coins']:3}/{r['coins']:<3} {r['test_beat_hold']:5}/{r['coins']:<3} {r['test_trades']:6.1f}")
            best_test = max(res, key=lambda r: r["test"])
            print(f"best on TEST (hindsight, not a fair pick): {best_test['rule']}  {best_test['test']*100:.1f}%  hold {best_test['test_bh']*100:.1f}%")
            pos_both = [r for r in res if r["train"] > 0 and r["test"] > 0]
            print(f"settings profitable on BOTH train and test: {len(pos_both)} of {len(res)}")
            for r in sorted(pos_both, key=lambda r: -min(r['train'], r['test']))[:5]:
                print(f"   {r['rule']:58} train {r['train']*100:6.1f}%  test {r['test']*100:6.1f}%  hold {r['test_bh']*100:6.1f}%  made money {r['test_win_coins']}/{r['coins']}")
    span = {g: (min(cs[0]["t"] for (gg, _), cs in data.items() if gg == g), max(cs[-1]["t"] for (gg, _), cs in data.items() if gg == g)) for g in ("ONE_HOUR", "FIFTEEN_MINUTE")}
    print("\nSPAN", {g: [time.strftime('%Y-%m-%d', time.gmtime(a)), time.strftime('%Y-%m-%d', time.gmtime(b))] for g, (a, b) in span.items()})
    print("RESULT_JSON " + json.dumps({k: [{kk: v for kk, v in r.items() if kk != "o"} | {"o": r["o"]} for r in vs[:40]] for k, vs in report.items()}))

if __name__ == "__main__":
    main()
