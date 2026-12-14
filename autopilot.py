"""Autopilot for the coin auto-trader: it picks the auto-trader's settings by itself, from evidence.

When you switch it on (or ask the AI assistant to start it), it downloads real Coinbase prices for the 10 most traded coins
(1-hour candles for the last 120 days and 15-minute candles for the last 45 days), tests every rule in tools/research.py
with your real fees, and keeps only settings that made money both on the first two thirds of that history and on the last
third, which the choice never saw, on at least half the coins. The best of those becomes the auto-trader's setting, and the
auto-trader is switched on. If nothing passes, the auto-trader stays in cash and says so. It checks again every day.

It changes settings only: every buy still goes through the auto-trader with its stop-loss, its limits and the site's mode.
On a paper site that is practice money. On a real-money site the auto-trader stays paused unless BOT_LIVE is set.

Many settings are tested, so some pass by luck. Passing is a reason to paper trade a setting, not proof it will make money.
"""
import threading
import time

COINS = 10
GRANS = (("ONE_HOUR", 120), ("FIFTEEN_MINUTE", 45))  # candles, days of history
RECHECK_S = 24 * 3600


def register(A):
    from flask import jsonify, request
    app = A.app
    run_lock = threading.Lock()
    A.BOT.setdefault("autopilot", {})
    ap = A.BOT["autopilot"]
    ap.setdefault("on", False)
    ap.setdefault("last", 0)
    ap.setdefault("status", "off")
    ap.setdefault("msg", "")
    ap.setdefault("pick", None)
    ap.setdefault("standby", False)

    def bot_cfg(r, e, fill, filt, gran):
        """The auto-trader's config for a research setting."""
        sec = A.BOT_GRANS[gran]
        c = {"granularity": gran, "fill": "limit" if fill == "lmt" else "market", "filt": filt,
             "stop_pct": e["st"] * 100 or 10.0,  # the research's "no stop" still gets a wide safety stop here
             "tp_pct": e["tp"] * 100 or 50.0, "hold_h": e["hold_h"]}
        s = r["s"]
        c["rule"] = s
        if s == "ema":
            c.update(ef=r["ef"], es=r["es"])
        elif s == "rsi":
            c.update(rp=r["rp"], rl=r["rl"], rh=r["rh"])
        elif s == "brk":
            c["bl"] = max(3, round(r["bh"] * 3600 / sec))
        elif s == "dip":
            c["dip_x"] = r["x"] * 100
        elif s == "mom":
            c.update(mom_h=r["lh"], mom_x=r["x"] * 100)
        return c

    def research(pids):
        import numpy as np
        import research as R
        R.TAKER, R.MAKER = A.taker_fee(), A.maker_fee()
        R.SLIP = 0.0005
        btc = np.array([(x["t"], x["o"], x["h"], x["l"], x["c"]) for x in A.history_candles("BTC-USD", "ONE_DAY", 300)], dtype=float)
        rows = []
        for gran, days in GRANS:
            sec = A.BOT_GRANS[gran]
            series = {}
            for p in pids:
                try:
                    cs = A.history_candles(p, gran, days)
                except Exception:
                    continue
                cs = [x for x in cs if x["t"] + sec <= time.time()]
                if len(cs) > 400:
                    series[p] = np.array([(x["t"], x["o"], x["h"], x["l"], x["c"]) for x in cs], dtype=float)
            if len(series) < 3:
                continue
            for x in R.run_grid(series, btc, sec, R.rules()):
                x["gran"] = gran
                rows.append(x)
        return rows

    def choose(rows):
        """Settings that made money in both periods, on at least half the coins, with about a trade per coin in the last third."""
        ok = [x for x in rows if x["train"] > 0 and x["test"] > 0 and x["coins_up_test"] * 2 >= x["coins"] and x["trades_test"] >= x["coins"]]
        ok.sort(key=lambda x: -min(x["train"], x["test"]))
        return ok, len(rows)

    def run(source="you"):
        """Test, choose and apply. Returns a short message. Runs outside the app lock (it takes a minute or two)."""
        if not run_lock.acquire(blocking=False):
            return "Autopilot is already testing. Give it a minute."
        try:
            with A.LOCK:
                ap.update(status="testing", msg="Testing every rule on real prices…", started=time.time())
                A.save_bot()
            pids = [c["id"] for c in A.all_coins() if c["vol24"] >= 10_000_000][:COINS] or list(A.PRODUCTS)[:COINS]
            try:
                rows = research(pids)
            except Exception as e:
                with A.LOCK:
                    ap.update(status="error", msg="Couldn't download prices to test (" + str(e)[:120] + "). It tries again on the next check.",
                              last=time.time() - RECHECK_S + 3600)
                    A.save_bot()
                return ap["msg"]
            good, total = choose(rows)
            with A.LOCK:
                ap["last"] = time.time()
                if not ap["on"]:  # switched off while it was testing
                    ap.update(status="off", msg="")
                    A.save_bot()
                    return "Autopilot was switched off."
                if not good:
                    ap.update(status="cash", standby=True, pick=None,
                              msg=f"Tested {total:,} settings on {len(pids)} coins. None made money in both periods on at least half the "
                                  "coins, so the auto-trader stays in cash. Autopilot checks again tomorrow.")
                    A.BOT["config"] = A.bot_clean({**A.BOT["config"], "enabled": True})
                    A.bot_log("", "stop", "Autopilot: " + ap["msg"])
                    A.save_bot()
                    return ap["msg"]
                b = good[0]
                cfg = bot_cfg(b["r"], b["e"], b["fill"], b["filt"], b["gran"])
                was = dict(A.BOT["config"])
                new = A.bot_clean({**was, **cfg, "pick": "list", "coins": pids, "enabled": True,
                                   "max_open": max(was["max_open"], 2), "max_trades": max(was["max_trades"], 5)})
                A.BOT["config"] = new
                if not was["enabled"] or any(was.get(k) != new.get(k) for k in ("rule", "granularity")):
                    A.BOT["seen"], A.BOT["scanned"] = {}, 0
                gname = "1-hour" if b["gran"] == "ONE_HOUR" else "15-minute"
                ap.update(status="trading", standby=False, msg="",
                          pick={"label": b["rule"], "candles": gname, "train_pct": round(b["train"] * 100, 2), "test_pct": round(b["test"] * 100, 2),
                                "hold_test_pct": round(b["hold_test"] * 100, 2), "coins_up": b["coins_up_test"], "coins": b["coins"],
                                "trades_per_day": round(b["trades_per_day"], 2), "passed": len(good), "tested": total, "t": A.now_str()})
                ap["msg"] = (f"Picked “{b['rule']}” on {gname} candles: +{b['train'] * 100:.1f}% on the first part and "
                             f"{b['test'] * 100:+.1f}% on the unseen last part (holding: {b['hold_test'] * 100:+.1f}%), made money on "
                             f"{b['coins_up_test']} of {b['coins']} coins. {len(good)} of {total:,} settings passed; some pass by luck.")
                A.bot_log("", "on", f"Autopilot ({source}): " + ap["msg"])
                A.save_bot()
                return ap["msg"]
        finally:
            run_lock.release()

    def set_on(on, source="you"):
        with A.LOCK:
            ap["on"] = bool(on)
            if not on:
                ap.update(status="off", standby=False, msg="")
                A.bot_log("", "off", f"Autopilot switched off by {source}. The auto-trader keeps its current settings"
                          + (" and stays on." if A.BOT["config"]["enabled"] else "."))
                A.save_bot()
                return "Autopilot is off. The auto-trader keeps its current settings."
        return run(source)

    def due():
        return ap["on"] and time.time() - ap.get("last", 0) >= RECHECK_S and not run_lock.locked()

    def view():
        return {k: ap.get(k) for k in ("on", "status", "msg", "pick", "standby")} | {
            "next_check": A.datetime.fromtimestamp(ap["last"] + RECHECK_S).strftime("%Y-%m-%d %H:%M") if ap.get("last") else None}

    @app.get("/api/autopilot")
    def autopilot_get():
        return jsonify(view())

    @app.post("/api/autopilot")
    def autopilot_set():
        b = request.get_json(force=True, silent=True) or {}
        if "on" in b:
            msg = set_on(bool(b["on"]))
        else:
            msg = run() if ap["on"] else "Switch Autopilot on first."
        return jsonify({**view(), "result": msg})

    from types import SimpleNamespace
    return SimpleNamespace(run=run, set_on=set_on, due=due, view=view, state=ap)
