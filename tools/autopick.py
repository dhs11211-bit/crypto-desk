"""Test an "auto-pick" day trader on EVERY Coinbase USD coin, small coins included.

Each hour it looks at all coins that traded at least FLOOR dollars in the previous 24 hours (measured at that hour, so no
peeking at the future), finds the coins where the rule says buy, ranks them by signal strength, and buys the strongest
ones until it holds MAX_OPEN coins. Exits: stop-loss, take-profit, time limit, or the rule's own sell signal.
Costs: maker/taker fees, plus half of each coin's current bid-ask spread on every market fill (small coins have wide
spreads, which candles don't show).

Train on the first 2/3 of the 180 days, report the last 1/3 (never used for choosing). Same signals as research.py.
Env: FLOOR_MIN (100000), CACHE, OUT, THREADS (4), TAKER (0.009), MAKER (0.005).
Known bias: only coins listed today are included (delisted coins, which mostly crashed, are missing), so results are
if anything too kind.
"""
import concurrent.futures as cf, json, os, pickle, time
import numpy as np
import research as R

TAKER, MAKER = R.TAKER, R.MAKER


def universe(floor):
    out = []
    for p in R.get(R.API + "/products?product_type=SPOT")["products"]:
        if p.get("quote_currency_id") != "USD" or not p["product_id"].endswith("-USD") or p.get("base_currency_id") in R.STABLES:
            continue
        if p.get("status") != "online" or any(p.get(k) for k in ("trading_disabled", "is_disabled", "cancel_only", "limit_only", "post_only", "view_only")):
            continue
        vol = float(p.get("approximate_quote_24h_volume") or 0) or float(p.get("volume_24h") or 0) * float(p.get("price") or 0)
        if vol >= floor:
            out.append(p["product_id"])
    return out


def candles_v(pid, days=180):
    """1-hour candles with volume: rows (t, o, h, l, c, v)."""
    sec = 3600; end = int(time.time()) // sec * sec; start = end - days * 86400; out = {}; t = end
    while t > start:
        s = max(start, t - 300 * sec)
        for c in R.get(f"{R.API}/products/{pid}/candles?start={s}&end={t}&granularity=ONE_HOUR").get("candles", []):
            out[int(c["start"])] = (int(c["start"]), float(c["open"]), float(c["high"]), float(c["low"]), float(c["close"]), float(c["volume"]))
        t = s; time.sleep(0.1)
    return np.array([out[k] for k in sorted(out) if k + sec <= end], dtype=float)


def spread(pid):
    try:
        r = R.get(f"{R.API}/products/{pid}/ticker?limit=1")
        b, a = float(r.get("best_bid") or 0), float(r.get("best_ask") or 0)
        return (a - b) / ((a + b) / 2) if a > 0 and b > 0 else 0.01
    except Exception:
        return 0.01


def load():
    cache = os.getenv("CACHE")
    if cache and os.path.exists(cache):
        return pickle.load(open(cache, "rb"))
    coins = universe(float(os.getenv("FLOOR_MIN", "100000")))
    print("coins to download:", len(coins), flush=True)
    data, spreads = {}, {}
    with cf.ThreadPoolExecutor(int(os.getenv("THREADS", "4"))) as ex:
        futs = {ex.submit(lambda p: (candles_v(p), spread(p)), p): p for p in coins}
        for i, fu in enumerate(cf.as_completed(futs)):
            p = futs[fu]
            try:
                cs, sp = fu.result()
                if len(cs) > 300:
                    data[p], spreads[p] = cs, sp
            except Exception as e:
                print("skip", p, e)
            if i % 25 == 0:
                print(f"  {i + 1}/{len(coins)}", flush=True)
    btc_day = R.candles("BTC-USD", "ONE_DAY", 330)
    out = (data, spreads, btc_day)
    if cache:
        pickle.dump(out, open(cache, "wb"))
    return out


def align(data):
    """Put every coin on one hourly timeline. Missing hours are NaN (coin not listed yet, or no trades)."""
    t0 = min(cs[0, 0] for cs in data.values()); t1 = max(cs[-1, 0] for cs in data.values())
    T = np.arange(t0, t1 + 1, 3600); coins = sorted(data); idx = {t: i for i, t in enumerate(T)}
    M = np.full((6, len(T), len(coins)), np.nan)
    for j, p in enumerate(coins):
        cs = data[p]; rows = [idx[t] for t in cs[:, 0]]
        for k in range(1, 6):
            M[k - 1, rows, j] = cs[:, k]
    M[5] = np.nan
    O, H, L, C, V = M[0], M[1], M[2], M[3], M[4]
    C = pd_ffill(C); O = np.where(np.isnan(O), C, O); H = np.where(np.isnan(H), C, H); L = np.where(np.isnan(L), C, L)
    V = np.nan_to_num(V)
    return T, coins, O, H, L, C, V


def pd_ffill(a):
    out = a.copy()
    for i in range(1, len(out)):
        m = np.isnan(out[i]); out[i, m] = out[i - 1, m]
    return out


def signals(T, coins, O, H, L, C, V, r):
    """Entry, exit and strength matrices (hours x coins) for a rule, computed coin by coin with research.py's signals."""
    n, m = C.shape
    ENT = np.zeros((n, m), bool); EX = np.zeros((n, m), bool); SC = np.zeros((n, m))
    for j in range(m):
        valid = ~np.isnan(C[:, j])
        if valid.sum() < 300:
            continue
        first = np.argmax(valid)
        cs = np.column_stack([T[first:], O[first:, j], H[first:, j], L[first:, j], C[first:, j]])
        ent, ex, warm, _ = R.signals(cs, r, 3600)
        ent[:warm] = False
        ENT[first:, j] = ent
        if ex is not None:
            EX[first:, j] = ex
        c = cs[:, 4]
        if r["s"] == "rsi":
            SC[first:, j] = -R.rsi(c, r["rp"])                       # most oversold first
        elif r["s"] == "dip":
            SC[first:, j] = 1 - c / np.fmax(R.prev_max(cs[:, 2], 24), 1e-12)  # deepest drop first
        elif r["s"] == "mom":
            n_ = r["lh"]; back = np.r_[np.full(n_, np.nan), c[:-n_]]; SC[first:, j] = c / back - 1  # biggest jump first
        elif r["s"] == "brk":
            SC[first:, j] = c / np.fmax(R.prev_max(cs[:, 2], r["bh"]), 1e-12)
        else:
            a, b = R.ema(c, r["ef"]), R.ema(c, r["es"]); SC[first:, j] = a / b - 1
    return ENT, EX, np.nan_to_num(SC, nan=-1e9)


def dollar_vol_24h(C, V):
    dv = np.nan_to_num(C) * V
    cs = np.cumsum(dv, axis=0); out = cs.copy(); out[24:] = cs[24:] - cs[:-24]
    return out


def sim(T, coins, O, H, L, C, DV24, ENT, EX, SC, ok, spreads, lo, hi, o):
    """Portfolio of up to max_open coins, equal slices of cash. Returns (return, trades, wins, days)."""
    st, tp, hold, mx, floor = o["st"], o["tp"], o["hold"], o["max_open"], o["floor"]
    slip = np.array([max(0.0005, spreads.get(p, 0.01) / 2) for p in coins])
    cash, pos, n_tr, wins = 1.0, {}, 0, 0
    eligible = DV24 >= floor
    for i in range(lo, hi):
        for j in list(pos):  # exits on this candle
            px, k, units, cost = pos[j]
            first = i == k; x = None
            if st and L[i, j] <= px * (1 - st):
                x, fee = (px * (1 - st) if first else min(O[i, j], px * (1 - st))) * (1 - slip[j]), TAKER
            elif not first:
                if tp and H[i, j] >= px * (1 + tp):
                    x, fee = max(O[i, j], px * (1 + tp)), MAKER
                elif EX[i, j] or (hold and i - k >= hold) or i == hi - 1:
                    x, fee = C[i, j] * (1 - slip[j]), TAKER
            if x is not None:
                proceeds = units * x * (1 - fee); cash += proceeds; n_tr += 1; wins += proceeds > cost; del pos[j]
        free = mx - len(pos)
        if free <= 0 or i >= hi - 2 or not ok[i]:
            continue
        cand = np.nonzero(ENT[i] & eligible[i])[0]
        cand = [j for j in cand[np.argsort(-SC[i, cand])] if j not in pos][:free]
        for j in cand:
            alloc = cash / (mx - len(pos))
            if alloc < 1e-6:
                break
            price = C[i, j]
            if L[i + 1, j] < price:  # limit buy at the signal close fills if the next hour trades below it
                units = alloc / (price * (1 + MAKER)); cash -= alloc; pos[j] = (price, i + 1, units, alloc)
    value = cash + sum(units * C[hi - 1, j] for j, (px, k, units, cost) in pos.items())
    return value - 1, n_tr, wins, (hi - lo) / 24


def main():
    data, spreads, btc_day = load()
    T, coins, O, H, L, C, V = align(data)
    DV24 = dollar_vol_24h(C, V)
    up20 = R.regime(np.column_stack([T, O[:, 0], H[:, 0], L[:, 0], C[:, 0]]), 3600, btc_day, 20, 1)
    allok = np.ones(len(T), bool)
    k = len(T) * 2 // 3
    print(f"{len(coins)} coins, {time.strftime('%Y-%m-%d', time.gmtime(T[0]))} to {time.strftime('%Y-%m-%d', time.gmtime(T[-1]))};"
          f" median spread {np.median(list(spreads.values()))*100:.2f}%; fees market {TAKER*100:.1f}% limit {MAKER*100:.1f}%")
    for fl in (1e5, 1e6, 1e7):
        n_el = (DV24[-1] >= fl).sum()
        print(f"   coins trading at least ${fl:,.0f}/day now: {n_el}")
    rule_list = [{"s": "rsi", "rp": 14, "rl": 20, "rh": 55}, {"s": "rsi", "rp": 14, "rl": 25, "rh": 55}, {"s": "rsi", "rp": 14, "rl": 30, "rh": 70},
                 {"s": "dip", "x": 0.05}, {"s": "dip", "x": 0.10}, {"s": "dip", "x": 0.15},
                 {"s": "mom", "lh": 4, "x": 0.03}, {"s": "mom", "lh": 4, "x": 0.06}, {"s": "mom", "lh": 24, "x": 0.10},
                 {"s": "brk", "bh": 24}, {"s": "brk", "bh": 72}, {"s": "ema", "ef": 20, "es": 50}]
    exits = [{"st": st, "tp": tp, "hold": h} for st in (0.05, 0.10) for tp in (0.03, 0.05, 0.10) for h in (6, 24)]
    res = []
    t0 = time.time()
    for r in rule_list:
        ENT, EX, SC = signals(T, coins, O, H, L, C, V, r)
        for e in exits:
            for filt, ok in ((0, allok), (20, up20)):
                for mx in (3, 5):
                    for fl in (1e5, 1e6, 1e7):
                        o = {**e, "max_open": mx, "floor": fl}
                        tr = sim(T, coins, O, H, L, C, DV24, ENT, EX, SC, ok, spreads, 300, k, o)
                        te = sim(T, coins, O, H, L, C, DV24, ENT, EX, SC, ok, spreads, k, len(T), o)
                        res.append({"rule": R.label(r, {"st": e["st"], "tp": e["tp"], "hold_h": e["hold"]}, "lmt", filt) + f" | top {mx} | coins >${fl:,.0f}/day",
                                    "r": r, "e": e, "filt": filt, "mx": mx, "floor": fl, "train": tr[0], "test": te[0], "trades_test": te[1],
                                    "win_test": te[2] / te[1] if te[1] else 0, "per_day_test": te[1] / te[3]})
        print(f"  done {R.label(r, {'st': 0, 'tp': 0, 'hold_h': 0}, 'lmt', 0).split(' |')[0]} ({time.time() - t0:.0f}s)", flush=True)
    hold = np.nanmean([C[-1, j] / C[k, j] - 1 for j in range(len(coins)) if not np.isnan(C[k, j]) and DV24[k, j] >= 1e6])
    btc = C[-1, coins.index("BTC-USD")] / C[k, coins.index("BTC-USD")] - 1
    res.sort(key=lambda x: -x["train"])
    print(f"\nTest period: holding Bitcoin {btc*100:+.1f}%, holding the average coin {hold*100:+.1f}%")
    print(f"{'setting (ranked by TRAIN)':120} {'train':>7} {'TEST':>7} {'trades/day':>10} {'win%':>5}")
    for x in res[:15]:
        print(f"{x['rule'][:120]:120} {x['train']*100:6.1f}% {x['test']*100:6.1f}% {x['per_day_test']:10.2f} {x['win_test']*100:4.0f}%")
    both = sorted([x for x in res if x["train"] > 0 and x["test"] > 0 and x["trades_test"] >= 10], key=lambda x: -min(x["train"], x["test"]))
    print(f"\nprofitable on BOTH train and test (10+ test trades): {len(both)} of {len(res)}")
    for x in both[:10]:
        print(f"   {x['rule'][:120]:120} train {x['train']*100:6.1f}%  test {x['test']*100:6.1f}%  {x['per_day_test']:.2f} trades/day  win {x['win_test']*100:.0f}%")
    print("\nmedian TEST result by choice:")
    for key, vals in (("floor", (1e5, 1e6, 1e7)), ("filt", (0, 20)), ("mx", (3, 5))):
        for v in vals:
            xs = [x["test"] for x in res if x[key] == v]
            print(f"   {key}={v:<10g} median {np.median(xs)*100:6.2f}%   made money {sum(1 for x in xs if x > 0)}/{len(xs)}")
    for s in sorted({x["r"]["s"] for x in res}):
        xs = [x["test"] for x in res if x["r"]["s"] == s]
        print(f"   rule={s:5}      median {np.median(xs)*100:6.2f}%   best {max(xs)*100:6.2f}%   made money {sum(1 for x in xs if x > 0)}/{len(xs)}")
    if os.getenv("OUT"):
        json.dump(res, open(os.getenv("OUT"), "w"))
    print("EXIT 0")


if __name__ == "__main__":
    main()
