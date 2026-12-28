"""The Results page: how practice (or real) trading has actually gone, after fees.

Everything here comes from trades that really closed on this site: profit or loss over time, by who traded (you,
the auto-trader, Autopilot), by rule and by coin, the worst drop from a high point, what Bitcoin did over the same
time, the stock auto-tester's practice trades, and a checklist to read before using real money.
"""
from collections import defaultdict
from datetime import datetime

CHECK_DAYS = 14
CHECK_TRADES = 20


def register(A):
    app = A.app
    from flask import jsonify, request

    def num(x):
        try:
            return float(x)
        except (TypeError, ValueError):
            return 0.0

    def norm(t):
        """Trades from the local CSV file come back as text; make every trade look the same."""
        t = dict(t)
        for k in ("size", "entry", "exit", "cost", "proceeds", "fees", "pnl"):
            t[k] = num(t.get(k))
        for k in ("paper", "bot"):
            v = t.get(k)
            t[k] = v if isinstance(v, bool) else str(v).lower() == "true"
        t["source"] = t.get("source") or ("Auto-trader" if t["bot"] else "Manual")
        t["rule"] = t.get("rule") or ("" if not t["bot"] else "Earlier setting")
        return t

    def nowl():
        return A.now().replace(tzinfo=None)  # trade times are saved in the site's own time zone

    def stamp(d):
        return d.replace(tzinfo=A.now().tzinfo).timestamp()

    def when(s):
        try:
            return datetime.strptime(str(s)[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None

    def group(trades, key):
        g = defaultdict(list)
        for t in trades:
            g[key(t)].append(t)
        rows = []
        for k, ts in g.items():
            wins = [t for t in ts if t["pnl"] > 0]
            rows.append({"name": k or "Other", "trades": len(ts), "wins": len(wins), "win_rate": round(len(wins) / len(ts) * 100),
                         "pnl": round(sum(t["pnl"] for t in ts), 2), "fees": round(sum(t["fees"] for t in ts), 2),
                         "avg": round(sum(t["pnl"] for t in ts) / len(ts), 2)})
        return sorted(rows, key=lambda r: -r["pnl"])

    def stats(trades):
        n = len(trades)
        wins = [t["pnl"] for t in trades if t["pnl"] > 0]
        losses = [t["pnl"] for t in trades if t["pnl"] <= 0]
        gross_win, gross_loss = sum(wins), -sum(losses)
        curve, peak, dd, run = [], 0.0, 0.0, 0.0
        for t in trades:
            run += t["pnl"]
            peak = max(peak, run)
            dd = max(dd, peak - run)
        holds = [(when(t["closed"]) - when(t["opened"])).total_seconds() / 3600 for t in trades if when(t["closed"]) and when(t["opened"])]
        cost = sum(t["cost"] for t in trades)
        return {"trades": n, "wins": len(wins), "losses": len(losses), "win_rate": round(len(wins) / n * 100, 1) if n else None,
                "pnl": round(sum(t["pnl"] for t in trades), 2), "fees": round(sum(t["fees"] for t in trades), 2),
                "avg_win": round(gross_win / len(wins), 2) if wins else None, "avg_loss": round(-gross_loss / len(losses), 2) if losses else None,
                "best": round(max(wins), 2) if wins else None, "worst": round(min(losses), 2) if losses else None,
                "profit_factor": round(gross_win / gross_loss, 2) if gross_loss > 0 else (None if not wins else "all wins"),
                "max_drawdown": round(dd, 2), "avg_hold_h": round(sum(holds) / len(holds), 1) if holds else None,
                "return_pct": round(sum(t["pnl"] for t in trades) / cost * 100, 2) if cost else None,
                "invested": round(cost, 2)}

    def daily(trades):
        by = defaultdict(lambda: [0.0, 0])
        for t in trades:
            d = str(t["closed"])[:10]
            by[d][0] += t["pnl"]
            by[d][1] += 1
        out, run = [], 0.0
        for d in sorted(by):
            run += by[d][0]
            out.append({"day": d, "pnl": round(by[d][0], 2), "trades": by[d][1], "total": round(run, 2)})
        return out

    def btc_change(since):
        """What simply holding Bitcoin did over the same time, for comparison."""
        try:
            days = max(1, (nowl() - since).total_seconds() / 86400)
            cs = A.history_candles("BTC-USD", "ONE_HOUR" if days <= 12 else "ONE_DAY", round(days + 1, 2))
            start = stamp(since)
            first = next((c for c in cs if c["t"] >= start - 3600), None) or (cs[0] if cs else None)
            if not first or not cs:
                return None
            return {"from": first["c"], "to": cs[-1]["c"], "pct": round((cs[-1]["c"] / first["c"] - 1) * 100, 2)}
        except Exception:
            return None

    def checklist(trades, st, days_traded, mode):
        ap = (A.BOT.get("autopilot") or {})
        pick = ap.get("pick") or {}
        items = [
            {"ok": days_traded >= CHECK_DAYS, "name": f"At least {CHECK_DAYS} days of practice trading",
             "detail": f"{days_traded} day{'s' if days_traded != 1 else ''} so far."},
            {"ok": st["trades"] >= CHECK_TRADES, "name": f"At least {CHECK_TRADES} closed trades",
             "detail": f"{st['trades']} so far. Fewer trades than this can be luck either way."},
            {"ok": st["trades"] > 0 and st["pnl"] > 0, "name": "Made money after fees",
             "detail": (f"{'+' if st['pnl'] >= 0 else '−'}${abs(st['pnl']):,.2f} after ${st['fees']:,.2f} in fees." if st["trades"] else "No closed trades yet.")},
            {"ok": isinstance(st["profit_factor"], str) or (st["profit_factor"] or 0) >= 1.2, "name": "Wins clearly bigger than losses",
             "detail": ("Profit factor " + (str(st["profit_factor"]) if st["profit_factor"] is not None else "n/a")
                        + ": dollars won for each dollar lost. 1.2 or more leaves room for bad luck.")},
            {"ok": st["trades"] > 0 and st["max_drawdown"] <= A.DAILY_LOSS_LIMIT_USD, "name": "Worst drop smaller than your daily loss limit",
             "detail": f"Worst drop from a high point: ${st['max_drawdown']:,.2f}. Daily loss limit: ${A.DAILY_LOSS_LIMIT_USD:,.2f}."},
            {"ok": bool(pick) and (pick.get("test_pct") or 0) > 0, "name": "Autopilot's rule also passed on prices it never saw",
             "detail": (f"Its rule made {pick['test_pct']:+.1f}% on the unseen part of the test." if pick.get("test_pct") is not None
                        else "Autopilot hasn't picked a rule." if not pick else "No test result recorded for its rule.")},
        ]
        return {"items": items, "passed": sum(1 for i in items if i["ok"]), "total": len(items), "mode": mode}

    def stock_part():
        sb = getattr(A, "STOCKBOT", None)
        if not sb:
            return None
        tr = list(sb.state.get("trades") or [])[::-1]
        if not tr:
            return {"stats": None, "testers": [], "daily": []}
        names = {}
        try:
            import stockbot
            names = {t["id"]: t["name"] for t in stockbot.TESTERS}
        except Exception:
            pass
        ts = [{"pnl": num(t.get("pnl")), "fees": 0.0, "cost": num(t.get("entry")) * num(t.get("qty")), "opened": t.get("opened"),
               "closed": t.get("closed"), "tester": names.get(t.get("tester"), t.get("tester"))} for t in tr]
        return {"stats": stats(ts), "testers": group(ts, lambda t: t["tester"]), "daily": daily(ts)}

    @app.get("/api/results")
    def results_get():
        mode = request.args.get("mode") or ("paper" if not A.LIVE else "live")
        paper = mode != "live"
        rng = request.args.get("range", "all")
        try:
            allt = [norm(t) for t in A.store.all_trades()]
        except Exception:
            allt = [norm(t) for t in A.STATE["trades"]][::-1]
        trades = sorted([t for t in allt if t["paper"] == paper], key=lambda t: str(t["closed"]))
        if rng in ("7", "30", "90"):
            cut = stamp(nowl()) - int(rng) * 86400
            trades = [t for t in trades if stamp(when(t["closed"]) or nowl()) >= cut]
        st = stats(trades)
        first = when(trades[0]["opened"]) if trades else None
        days_traded = len({str(t["closed"])[:10] for t in trades})
        if first:
            days_traded = max(days_traded, (nowl() - first).days)
        open_pos = []
        unreal = 0.0
        try:
            with A.LOCK:
                q = A.quotes()
                fee = A.taker_fee()
                for p in A.STATE["positions"].values():
                    if p["paper"] != paper or p.get("status") == "pending":
                        continue
                    bid = q.get(p["product"], {}).get("bid") or 0
                    u = round(p["size"] * bid * (1 - fee) - p["cost"], 2) if bid else None
                    unreal += u or 0
                    open_pos.append({"product": p["product"], "cost": round(p["cost"], 2), "unrealized": u,
                                     "source": p.get("source") or ("Auto-trader" if p.get("bot") else "Manual"), "opened": p["opened"]})
        except Exception:
            pass
        recent = [{k: t.get(k) for k in ("closed", "product", "pnl", "fees", "cost", "reason", "source", "rule")} for t in trades[::-1][:60]]
        return jsonify({
            "mode": mode, "range": rng, "stats": st, "daily": daily(trades),
            "by_source": group(trades, lambda t: t["source"]), "by_rule": group([t for t in trades if t["bot"]], lambda t: t["rule"]),
            "by_coin": group(trades, lambda t: t["product"].replace("-USD", "")), "open": open_pos, "unrealized": round(unreal, 2),
            "btc": btc_change(first) if first else None, "since": trades[0]["opened"] if trades else None,
            "checklist": checklist(trades, st, days_traded, mode), "recent": recent, "stocks": stock_part(),
        })
