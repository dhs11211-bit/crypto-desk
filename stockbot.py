"""Stock auto-tester: trades the best settings from the stock research, side by side, on the Alpaca PAPER account (practice
money only), and keeps a separate score for each. This is how a setting proves itself on prices it has never seen.

Each tester takes today's most active US stocks in its price band (up to 12, listed on a US exchange), checks its rule on every
completed candle during market hours, and buys with a bracket order (Alpaca holds the stop-loss and take-profit). Day testers
sell everything about 10 minutes before the close; the swing tester may hold overnight, up to its time limit.

Prices: Alpaca's free plan gives full-market (SIP) candles only once they are 15 minutes old, so the newest candles come from
the IEX exchange (live, but a small share of all trading). The research filled at limit prices; here buys are market orders.
"""
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
PER_TESTER = 12
MAX_OPEN = 3            # per tester
MAX_TRADES_DAY = 6      # new trades per tester per day
SAFETY_STOP = 10.0      # % stop where the research used none (a bracket order needs one)

TESTERS = [
    {"id": "A", "name": "Momentum, $5–$50 stocks", "band": (5, 50), "tf": "15Min", "mode": "day",
     "rule": {"s": "mom", "lh": 24, "x": 0.05}, "st": 0.02, "tp": 0.02, "hold_h": 0, "filt": 0,
     "desc": "Buys when a stock is up 5% over the last 24 market hours and at a new high. Stop-loss 2%, take-profit 2%. Day trades.",
     "research": "+2.3% on the first 4 months, +2.4% on the last 2 (holding these stocks: −20%)"},
    {"id": "B", "name": "Momentum, stocks over $50", "band": (50, 1e9), "tf": "15Min", "mode": "day",
     "rule": {"s": "mom", "lh": 24, "x": 0.05}, "st": 0.0, "tp": 0.02, "hold_h": 0, "filt": 0,
     "desc": "Same momentum signal on bigger stocks. Take-profit 2%, a wide 10% safety stop. Day trades.",
     "research": "+1.9% on the first 4 months, +2.5% on the last 2 (holding: −17%)"},
    {"id": "C", "name": "RSI dip-buy, $5–$50 stocks", "band": (5, 50), "tf": "1Hour", "mode": "swing",
     "rule": {"s": "rsi", "rp": 14, "rl": 30, "rh": 70}, "st": 0.0, "tp": 0.05, "hold_h": 24, "filt": 0,
     "desc": "Buys when hourly RSI falls below 30, sells when it rises above 70, at +5%, or after 24 market hours. May hold overnight.",
     "research": "+7.8% on the first 4 months, +8.5% on the last 2 (holding: −20%)"},
    {"id": "D", "name": "Breakout, penny stocks under $5", "band": (0, 5), "tf": "15Min", "mode": "day",
     "rule": {"s": "brk", "bh": 24}, "st": 0.0, "tp": 0.05, "hold_h": 0, "filt": 20,
     "desc": "Buys a break above the 24-market-hour high, only while SPY is above its 20-day average. Take-profit 5%. Day trades.",
     "research": "+1.1% on the first 4 months, +1.3% on the last 2 (holding: −5%)"},
]


def register(A, S):
    if S is None:
        return None
    import numpy as np
    import research as R
    import stock_research as SR
    from flask import jsonify, request
    from stocks import STOCK_MAX_ORDER_USD, err_text

    app = A.app
    ST = {"config": {"enabled": False, "usd": 1000.0}, "seen": {}, "open": {}, "trades": [], "log": [], "started": "", "checks": {}}
    ST.update({k: v for k, v in A.store.load_doc("stockbot").items() if k in ST})
    lock = threading.Lock()

    def save():
        A.store.save_doc("stockbot", ST)

    def log(tid, sym, action, msg):
        ST["log"].insert(0, {"t": A.now_str(), "tester": tid, "sym": sym, "action": action, "msg": msg})
        del ST["log"][250:]
        if action in ("buy", "sell"):
            name = next((t["name"] for t in TESTERS if t["id"] == tid), "Stock auto-tester")
            A.notify(f"{sym} {'bought' if action == 'buy' else 'sold'}", f"Stock auto-tester, {name}: {msg}")

    def ny_str(ts):
        return datetime.fromtimestamp(ts, NY).strftime("%a %-I:%M %p")

    def money(x):
        return f"${x:,.2f}" if x >= 1 else f"${x:.4f}"

    # ------------------------------------------------------------ data

    def universe():
        def get():
            act = [x["symbol"] for x in S.need().most_actives(100)]
            rows = {r["symbol"]: r for r in S.quote_rows(act)}
            out = {t["id"]: [] for t in TESTERS}
            for s in act:
                r = rows.get(s)
                if not r:
                    continue
                for t in TESTERS:
                    lo, hi = t["band"]
                    if lo <= r["price"] < hi and len(out[t["id"]]) < PER_TESTER:
                        try:
                            _, err = S.asset_info(s)
                        except Exception:
                            err = "?"
                        if not err:
                            out[t["id"]].append(s)
            return out
        return S.cached("auto-universe", 1800, get)

    def rows_of(raw):
        out = {}
        for s, bars in (raw or {}).items():
            rows = []
            for b in bars:
                t = b["t"]
                t = datetime.fromisoformat(t.replace("Z", "+00:00")).timestamp() if isinstance(t, str) else t.timestamp()
                rows.append((t, b["o"], b["h"], b["l"], b["c"], b.get("v", 0)))
            out[s] = rows
        return out

    def bars15(syms):
        """{symbol: (bars, session day)}: completed regular-session 15-minute candles for about 10 days."""
        syms = sorted(set(syms))
        if not syms:
            return {}
        key = ",".join(syms)

        def sip():
            end = datetime.now(timezone.utc) - timedelta(minutes=16)
            out = {}
            for i in range(0, len(syms), 20):
                out.update(rows_of(S.need().bars(syms[i:i + 20], "15Min", end - timedelta(days=10), end)))
            return end.timestamp(), out

        def iex():
            now = datetime.now(timezone.utc)
            out = {}
            for i in range(0, len(syms), 20):
                out.update(rows_of(S.need().bars(syms[i:i + 20], "15Min", now - timedelta(hours=3), now, feed="iex")))
            return out
        end_ts, hist = S.cached("auto-sip:" + key, 240, sip)
        new = S.cached("auto-iex:" + key, 50, iex)
        out, now = {}, time.time()
        for s in syms:
            rows = [r for r in hist.get(s, []) if r[0] + 900 <= end_ts]  # whole candles only
            last = rows[-1][0] if rows else 0
            rows += [r for r in new.get(s, []) if r[0] > last]
            rows = [r for r in rows if r[0] + 900 <= now]
            if len(rows) < 30:
                continue
            cs, day = SR.session(np.array(rows, dtype=float))
            if len(cs) >= 30:
                out[s] = (cs, day)
        return out

    def hourly(cs, day):
        h, hd = SR.hourly(cs, day)
        if len(h):
            t = datetime.fromtimestamp(h[-1, 0], NY)
            end = min(t + timedelta(hours=1), t.replace(hour=16, minute=0, second=0))
            if time.time() < end.timestamp():  # this hour isn't over yet
                h, hd = h[:-1], hd[:-1]
        return h, hd

    def spy_day():
        def get():
            end = datetime.now(timezone.utc) - timedelta(minutes=16)
            r = rows_of(S.need().bars(["SPY"], "1Day", end - timedelta(days=70), end)).get("SPY", [])
            return np.array(r, dtype=float)
        return S.cached("auto-spy", 3600, get)

    def evaluate(t, data):
        sec = 900 if t["tf"] == "15Min" else 3600
        hc = lambda h: max(1, round(h * 3600 / sec))
        spy = spy_day() if t["filt"] else None
        out = {}
        for s, (cs, day) in data.items():
            if t["tf"] == "1Hour":
                cs, day = hourly(cs, day)
            if len(cs) < 30:
                continue
            ent, ex, warm, _ = R.signals(cs, t["rule"], sec)
            if len(cs) <= warm + 1:
                continue
            C, H = cs[:, 4], cs[:, 2]
            r = t["rule"]
            if r["s"] == "mom":
                n = hc(r["lh"])
                score, why = C[-1] / C[-1 - n] - 1, f"Up {(C[-1] / C[-1 - n] - 1) * 100:.1f}% over the last {r['lh']} market hours, at a new high"
            elif r["s"] == "rsi":
                x = float(R.rsi(C, r["rp"])[-1])
                score, why = -x, f"Hourly RSI {x:.0f} (buy below {r['rl']}, sell above {r['rh']})"
            else:
                n = hc(r["bh"])
                hi = float(H[-1 - n:-1].max())
                score, why = C[-1] / hi - 1, f"Price {money(float(C[-1]))} broke the {r['bh']}-market-hour high of {money(hi)}"
            ok = True
            if t["filt"]:
                ok = bool(R.regime(cs, sec, spy, t["filt"], 1)[-1]) if spy is not None and len(spy) > t["filt"] + 2 else True
            out[s] = {"t": float(cs[-1, 0]), "buy": bool(ent[-1]), "sell": bool(ex[-1]) if ex is not None else False, "ok": ok,
                      "px": float(C[-1]), "score": float(score), "why": why, "times": cs[:, 0]}
        return out, sec

    # ------------------------------------------------------------ trading

    def finish(sym, px, why):
        rec = ST["open"].pop(sym)
        entry = rec.get("entry") or rec.get("est") or 0
        pnl = round((px - entry) * rec["qty"], 2) if px and entry else 0.0
        ST["trades"].insert(0, {"tester": rec["tester"], "symbol": sym, "qty": rec["qty"], "entry": entry, "exit": px, "pnl": pnl,
                                "pnl_pct": round((px / entry - 1) * 100, 2) if px and entry else None, "opened": rec["opened"],
                                "closed": A.now_str(), "why": why})
        del ST["trades"][500:]
        log(rec["tester"], sym, "sell", f"{why}. Sold {rec['qty']:g} shares" + (f" at {money(px)}: {'+' if pnl >= 0 else '−'}${abs(pnl):,.2f}" if px else "")
            + " (practice money).")

    def sell_now(sym, why):
        rec, c = ST["open"][sym], S.need()
        try:
            o = c.order(rec["order_id"])
            for x in o.get("legs") or []:
                if x.get("status") not in ("filled", "canceled", "expired", "rejected"):
                    try:
                        c.cancel(x["id"])
                    except Exception:
                        pass
        except Exception:
            pass
        last = None
        for _ in range(6):  # the stop and take-profit release their shares a moment after they're cancelled
            try:
                so = c.submit({"symbol": sym, "qty": str(int(rec["qty"])), "side": "sell", "type": "market", "time_in_force": "day",
                               "client_order_id": f"auto{rec['tester'].lower()}x-" + uuid.uuid4().hex[:16]})
                rec.update(sell_id=so["id"], sell_why=why)
                break
            except Exception as e:
                last = err_text(e)
                if "insufficient qty" not in last and "held for orders" not in last:
                    break
                time.sleep(0.5)
        if not rec.get("sell_id"):
            log(rec["tester"], sym, "error", f"Wanted to sell ({why}), but Alpaca said: {last}. It tries again on the next check.")
            return
        for _ in range(4):
            try:
                o = c.order(rec["sell_id"])
                if o.get("status") == "filled":
                    finish(sym, float(o["filled_avg_price"]), why)
                    return
            except Exception:
                pass
            time.sleep(0.5)

    def sync():
        """Catch up with Alpaca: buy fills, stop-loss and take-profit fills, our own sells, and sells done by hand."""
        c = S.need()
        held = {p["symbol"] for p in c.positions()}
        for sym, rec in list(ST["open"].items()):
            try:
                if rec.get("sell_id"):
                    o = c.order(rec["sell_id"])
                    if o.get("status") == "filled":
                        finish(sym, float(o["filled_avg_price"]), rec["sell_why"])
                    elif o.get("status") in ("canceled", "expired", "rejected"):
                        rec.pop("sell_id", None)
                        log(rec["tester"], sym, "error", f"The sell order was {o['status']}; it tries again.")
                        if sym in held:
                            sell_now(sym, rec.get("sell_why") or "Retry")
                    continue
                if rec.get("entry") is None:
                    o = c.order(rec["order_id"])
                    if o.get("status") == "filled":
                        rec.update(entry=float(o["filled_avg_price"]), qty=float(o["filled_qty"]))
                    elif o.get("status") in ("canceled", "expired", "rejected"):
                        ST["open"].pop(sym)
                        log(rec["tester"], sym, "error", f"Alpaca {o['status']} the buy order.")
                        continue
                    else:
                        continue
                if sym not in held:
                    o = c.order(rec["order_id"])
                    leg = next((x for x in o.get("legs") or [] if x.get("status") == "filled"), None)
                    if leg:
                        finish(sym, float(leg["filled_avg_price"]), "Take-profit hit" if leg.get("type") == "limit" else "Stop-loss hit")
                    else:
                        px = next((float(x["filled_avg_price"]) for x in c.orders("closed", 50)
                                   if x.get("symbol") == sym and x.get("side") == "sell" and x.get("status") == "filled"), None)
                        finish(sym, px, "Sold outside the auto-tester")
            except Exception as e:
                log(rec["tester"], sym, "error", "Couldn't check this trade: " + err_text(e)[:160])

    def run_tester(t, syms, data, mins_left, held):
        tid = t["id"]
        mine = [s for s, r in ST["open"].items() if r["tester"] == tid]
        ev, sec = evaluate(t, {s: data[s] for s in set(syms) | set(mine) if s in data})
        if not ev:
            return
        newest = max(v["t"] for v in ev.values())
        if ST["seen"].get(tid, 0) >= newest:
            return
        fresh = {s: v for s, v in ev.items() if v["t"] == newest}
        if len(fresh) * 2 < len(ev) and time.time() - (newest + sec) < 240:
            return  # the IEX candles for this time are still arriving: look again on the next check
        ST["seen"][tid] = newest
        ST["checks"][tid] = {"t": A.now_str(), "candle": ny_str(newest), "stocks": len(ev)}
        for s in mine:  # exits on the new candle (stop-loss and take-profit are already at Alpaca)
            rec, v = ST["open"].get(s), fresh.get(s)
            if not rec or not v or rec.get("sell_id") or rec.get("entry") is None or v["t"] <= rec["bar_t"]:
                continue
            if v["sell"]:
                sell_now(s, "Sell signal: " + v["why"])
            elif t["hold_h"] and int(np.sum(v["times"] > rec["bar_t"])) >= max(1, round(t["hold_h"] * 3600 / sec)):
                sell_now(s, f"Time limit of {t['hold_h']} market hours")
        hits = sorted(((v["score"], s) for s, v in fresh.items() if v["buy"] and s in syms and s not in held and s not in ST["open"]), reverse=True)
        if not hits:
            return
        names = ", ".join(s for _, s in hits[:5])
        if t["mode"] == "day" and mins_left * 60 <= sec + 120:
            log(tid, "", "skip", f"Buy signal on {names}, but the market closes soon, and day trades don't start this late.")
            return
        if not all(fresh[s]["ok"] for _, s in hits):
            log(tid, "", "skip", f"Buy signal on {names}, but the market filter says stay in cash: SPY is below its {t['filt']}-day average.")
            return
        today = datetime.now(NY).date().isoformat()
        n_open = len([1 for r in ST["open"].values() if r["tester"] == tid])
        n_today = len([1 for r in ST["open"].values() if r["tester"] == tid and r.get("day") == today]) + \
            len([1 for x in ST["trades"] if x["tester"] == tid and str(x["opened"])[:10] == A.today()])
        for _, s in hits:
            if n_open >= MAX_OPEN or n_today >= MAX_TRADES_DAY:
                log(tid, s, "skip", fresh[s]["why"] + f". Buy signal, but this tester already has {n_open} open "
                    f"(limit {MAX_OPEN}) and {n_today} today (limit {MAX_TRADES_DAY}).")
                break
            stop, tp = t["st"] * 100 or SAFETY_STOP, t["tp"] * 100 or 50.0
            r, err = S.buy(s, ST["config"]["usd"], stop, tp, tag="auto" + tid.lower())
            if err:
                log(tid, s, "error", fresh[s]["why"] + ". Buy signal, but: " + err)
                continue
            ST["open"][s] = {"tester": tid, "order_id": r["order_id"], "qty": r["qty"], "entry": None, "est": r["price"],
                             "opened": A.now_str(), "day": today, "bar_t": fresh[s]["t"], "mode": t["mode"], "stop": r["stop"], "tp": r["tp"]}
            held.add(s)
            n_open, n_today = n_open + 1, n_today + 1
            log(tid, s, "buy", fresh[s]["why"] + f". Bought {r['qty']} shares at about {money(r['price'])} (practice money), "
                f"stop-loss {money(r['stop'])}, take-profit {money(r['tp'])}.")

    def tick(source="schedule"):
        if not ST["config"]["enabled"] or not S.ready():
            return "off"
        if not lock.acquire(blocking=False):
            return "busy"
        try:
            c = S.need()
            k = c.clock()
            if ST["open"]:
                sync()
            if not k.get("is_open"):
                return "market closed"
            close_ts = datetime.fromisoformat(str(k["next_close"]).replace("Z", "+00:00")).timestamp()
            mins_left = (close_ts - time.time()) / 60
            today = datetime.now(NY).date().isoformat()
            for sym, rec in list(ST["open"].items()):
                if rec["mode"] == "day" and not rec.get("sell_id") and rec.get("entry") is not None:
                    if mins_left <= 10:
                        sell_now(sym, "End of day: day trades are sold before the close")
                    elif rec.get("day") != today:
                        sell_now(sym, "A day trade left over from an earlier day")
            uni = universe()
            data = bars15({s for v in uni.values() for s in v} | set(ST["open"]))
            held = {p["symbol"] for p in c.positions()}
            for t in TESTERS:
                try:
                    run_tester(t, uni.get(t["id"], []), data, mins_left, held)
                except Exception as e:
                    log(t["id"], "", "error", "Check failed: " + err_text(e)[:200])
            return "ran"
        finally:
            save()
            lock.release()

    def view():
        out = []
        for t in TESTERS:
            tr = [x for x in ST["trades"] if x["tester"] == t["id"]]
            out.append({k: t[k] for k in ("id", "name", "desc", "research", "mode", "tf")} | {
                "trades": len(tr), "wins": sum(1 for x in tr if x["pnl"] > 0), "pnl": round(sum(x["pnl"] for x in tr), 2),
                "open": [s for s, r in ST["open"].items() if r["tester"] == t["id"]], "last_check": ST["checks"].get(t["id"])})
        opens = []
        try:
            pos = {p["symbol"]: p for p in S.need().positions()} if ST["open"] else {}
        except Exception:
            pos = {}
        for s, r in ST["open"].items():
            p = pos.get(s) or {}
            opens.append({"symbol": s, "tester": r["tester"], "qty": r["qty"], "entry": r.get("entry") or r.get("est"), "stop": r.get("stop"),
                          "tp": r.get("tp"), "opened": r["opened"], "price": float(p["current_price"]) if p.get("current_price") else None,
                          "pnl": float(p["unrealized_pl"]) if p.get("unrealized_pl") else None, "selling": bool(r.get("sell_id"))})
        return {"enabled": ST["config"]["enabled"], "usd": ST["config"]["usd"], "started": ST["started"], "testers": out, "open": opens,
                "trades": ST["trades"][:40], "log": ST["log"][:80], "paper": True, "ready": S.ready(),
                "limits": {"max_open": MAX_OPEN, "max_trades_day": MAX_TRADES_DAY, "max_usd": STOCK_MAX_ORDER_USD}}

    def set_on(on, usd=None, source="you"):
        with lock:
            if usd is not None:
                ST["config"]["usd"] = round(max(50.0, min(STOCK_MAX_ORDER_USD, float(usd))), 2)
            if bool(on) != ST["config"]["enabled"]:
                ST["config"]["enabled"] = bool(on)
                if on and not ST["started"]:
                    ST["started"] = A.now_str()
                log("", "", "on" if on else "off", f"Stock auto-tester switched {'on' if on else 'off'} by {source}."
                    + (" It checks every 5 minutes while the market is open." if on else " Open trades keep their stop-loss and take-profit at Alpaca."))
            save()
        return view()

    @app.get("/api/stocks/auto")
    def stockbot_get():
        try:
            return jsonify(view())
        except LookupError as e:
            return jsonify(error=str(e), setup=True), 400

    @app.post("/api/stocks/auto")
    def stockbot_set():
        b = request.get_json(force=True, silent=True) or {}
        if not S.ready():
            return jsonify(error="Stocks need your Alpaca paper-trading keys. Add them on the Account tab."), 400
        try:
            usd = float(b["usd"]) if b.get("usd") not in (None, "") else None
        except (TypeError, ValueError):
            return jsonify(error="Amount per trade must be a number."), 400
        return jsonify(set_on(b.get("enabled", ST["config"]["enabled"]), usd))

    @app.post("/api/stocks/auto/run")
    def stockbot_run():
        try:
            r = tick("manual")
        except Exception as e:
            r = "error: " + err_text(e)[:200]
        v = view()
        v["result"] = r
        return jsonify(v)

    return SimpleNamespace(tick=tick, view=view, set_on=set_on, state=ST)
