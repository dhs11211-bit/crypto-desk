"""US stocks through Alpaca, with PRACTICE money only (an Alpaca paper-trading account).

Every buy is a bracket order: Alpaca itself holds the stop-loss and the take-profit, so they work even when this site is
asleep. Buys are whole shares, during regular market hours (9:30 to 16:00 New York time), on stocks listed on a US exchange
(no over-the-counter penny stocks). This module never connects to a real-money Alpaca account: it always uses Alpaca's
paper endpoint, and live keys are rejected there.
"""
import base64
import json
import math
import os
import random
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

SECRET = os.getenv("ALPACA_KEY_SECRET", "alpaca-key")
EXCHANGES = {"NYSE", "NASDAQ", "ARCA", "AMEX", "BATS"}
STOCK_MAX_ORDER_USD = float(os.getenv("STOCK_MAX_ORDER_USD", "1000"))  # practice money; raise it in the deploy settings if you like
TF = {"5Min": (5, "Min", 300, 3), "15Min": (15, "Min", 900, 10), "1Hour": (1, "Hour", 3600, 45), "1Day": (1, "Day", 86400, 400)}  # bar seconds, days back


def tick_round(px):
    """Alpaca accepts whole cents for prices of $1 and up, and up to 4 decimals below $1."""
    return round(px, 2) if px >= 1 else round(px, 4)


def err_text(e):
    """A readable message out of an Alpaca API error."""
    raw = str(e)
    try:
        return json.loads(raw).get("message") or raw
    except ValueError:
        return raw[:200]


class Real:
    """Alpaca's REST APIs through the official alpaca-py SDK, returning plain JSON (dicts and lists)."""

    def __init__(self, key_id, secret):
        from alpaca.data.historical import StockHistoricalDataClient
        from alpaca.data.historical.screener import ScreenerClient
        from alpaca.trading.client import TradingClient
        self.t = TradingClient(key_id, secret, paper=True, raw_data=True)
        self.d = StockHistoricalDataClient(key_id, secret, raw_data=True)
        self.s = ScreenerClient(key_id, secret, raw_data=True)

    def account(self): return self.t.get("/account")
    def clock(self): return self.t.get("/clock")
    def asset(self, sym): return self.t.get(f"/assets/{sym}")
    def assets(self): return self.t.get("/assets", {"status": "active", "asset_class": "us_equity"})
    def positions(self): return self.t.get("/positions")
    def orders(self, status="open", limit=50): return self.t.get("/orders", {"status": status, "limit": limit, "nested": "true", "direction": "desc"})
    def submit(self, body): return self.t.post("/orders", body)
    def order(self, oid): return self.t.get(f"/orders/{oid}", {"nested": "true"})
    def cancel(self, oid): return self.t.delete(f"/orders/{oid}")
    def close(self, sym): return self.t.delete(f"/positions/{sym}")

    def snapshots(self, syms):
        from alpaca.data.enums import DataFeed
        from alpaca.data.requests import StockSnapshotRequest
        return self.d.get_stock_snapshot(StockSnapshotRequest(symbol_or_symbols=list(syms), feed=DataFeed.IEX)) or {}

    def bars(self, syms, tf, start, end, feed="sip"):
        from alpaca.data.enums import Adjustment, DataFeed
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
        n, unit = TF[tf][:2]
        req = StockBarsRequest(symbol_or_symbols=list(syms), timeframe=TimeFrame(n, TimeFrameUnit(unit)), start=start, end=end,
                               feed=DataFeed.IEX if feed == "iex" else DataFeed.SIP, adjustment=Adjustment.ALL)
        return self.d.get_stock_bars(req) or {}

    def most_actives(self, top):
        from alpaca.data.requests import MostActivesRequest
        return self.s.get_most_actives(MostActivesRequest(top=top)).get("most_actives", [])

    def movers(self, top):
        from alpaca.data.requests import MarketMoversRequest
        return self.s.get_market_movers(MarketMoversRequest(top=top))


class Fake:
    """A pretend Alpaca paper account for demo mode and tests: random-walk prices, instant market fills, bracket legs."""
    START = {"AAPL": 231.5, "NVDA": 181.2, "TSLA": 402.0, "PLTR": 118.4, "SOFI": 15.3, "F": 11.2, "MARA": 18.6, "NIO": 5.1,
             "GRAB": 4.9, "AMC": 3.2, "OPEN": 2.6, "LCID": 2.4, "SNDL": 2.1, "PLUG": 1.8, "BBAI": 6.3}

    def __init__(self):
        self.px = dict(self.START)
        self.prev = {s: p * random.uniform(0.9, 1.1) for s, p in self.px.items()}
        self.cash, self.pos, self.ords, self.open = 100000.0, {}, [], True
        self.lock = threading.Lock()

    def _move(self):
        for s in self.px:
            self.px[s] = max(0.05, self.px[s] * (1 + random.gauss(0, 0.0015)))
        for o in self.ords:
            if o["status"] != "held":
                continue
            p = self.px[o["symbol"]]
            hit = p >= float(o["limit_price"]) if o["type"] == "limit" else p <= float(o["stop_price"])
            if hit and o["symbol"] in self.pos:
                self._sell(o["symbol"], p, o)

    def _sell(self, sym, p, o=None):
        q = self.pos.pop(sym)["qty"]
        self.cash += q * p
        for x in self.ords:
            if x["symbol"] == sym and x["status"] == "held":
                x["status"] = "canceled"
        if o:
            o.update(status="filled", filled_avg_price=str(p), filled_qty=str(q))
        else:
            self.ords.insert(0, {"id": str(uuid.uuid4()), "symbol": sym, "side": "sell", "type": "market", "qty": str(q), "status": "filled",
                                 "filled_avg_price": str(p), "filled_qty": str(q), "submitted_at": datetime.now(timezone.utc).isoformat(), "legs": None})

    def account(self):
        with self.lock:
            self._move()
            eq = self.cash + sum(v["qty"] * self.px[s] for s, v in self.pos.items())
            return {"status": "ACTIVE", "cash": str(self.cash), "equity": str(eq), "last_equity": "100000", "buying_power": str(self.cash),
                    "trading_blocked": False, "account_blocked": False, "currency": "USD", "account_number": "PA0DEMO"}

    def clock(self):
        now = datetime.now(timezone.utc)
        return {"is_open": self.open, "timestamp": now.isoformat(), "next_open": (now + timedelta(hours=15)).isoformat(),
                "next_close": (now + timedelta(hours=3)).isoformat()}

    def asset(self, sym):
        if sym not in self.px:
            raise RuntimeError(json.dumps({"code": 40410000, "message": "asset not found: " + sym}))
        return {"symbol": sym, "name": sym + " Inc. (demo)", "exchange": "NASDAQ", "tradable": True, "status": "active", "fractionable": True}

    def assets(self): return [self.asset(s) for s in self.px]

    def positions(self):
        with self.lock:
            self._move()
            return [{"symbol": s, "qty": str(v["qty"]), "avg_entry_price": str(v["px"]), "current_price": str(self.px[s]),
                     "market_value": str(v["qty"] * self.px[s]), "cost_basis": str(v["qty"] * v["px"]),
                     "unrealized_pl": str(v["qty"] * (self.px[s] - v["px"])), "unrealized_plpc": str(self.px[s] / v["px"] - 1),
                     "change_today": str(self.px[s] / self.prev[s] - 1), "side": "long"} for s, v in self.pos.items()]

    def orders(self, status="open", limit=50):
        with self.lock:
            self._move()
            parents = [o for o in self.ords if not o.get("leg")]
            if status == "open":
                return [o for o in parents if any(l["status"] == "held" for l in o.get("legs") or [])]
            return [o for o in parents if o["status"] == "filled"][:limit]

    def order(self, oid):
        with self.lock:
            self._move()
            for o in self.ords:
                if o["id"] == oid:
                    return {**o, "legs": [x for x in self.ords if x["id"] in {l["id"] for l in o.get("legs") or []}] or o.get("legs")}
            raise RuntimeError(json.dumps({"code": 40410000, "message": "order not found"}))

    def submit(self, b):
        with self.lock:
            if not self.open:
                raise RuntimeError(json.dumps({"message": "market is closed"}))
            if b["side"] == "sell":
                s = b["symbol"]
                if s not in self.pos or any(o["symbol"] == s and o["status"] == "held" for o in self.ords):
                    raise RuntimeError(json.dumps({"code": 40310000, "message": "insufficient qty available for order"}))
                self._sell(s, self.px[s])
                self.ords[0]["client_order_id"] = b.get("client_order_id")
                return self.ords[0]
            s, q = b["symbol"], int(b["qty"])
            p = self.px[s]
            if q * p > self.cash:
                raise RuntimeError(json.dumps({"code": 40310000, "message": "insufficient buying power"}))
            if float(b["stop_loss"]["stop_price"]) >= p or float(b["take_profit"]["limit_price"]) <= p:
                raise RuntimeError(json.dumps({"code": 42210000, "message": "take_profit.limit_price must be > base_price + 0.01"}))
            self.cash -= q * p
            self.pos[s] = {"qty": q, "px": p}
            now = datetime.now(timezone.utc).isoformat()
            legs = [{"id": str(uuid.uuid4()), "symbol": s, "side": "sell", "type": "limit", "limit_price": b["take_profit"]["limit_price"],
                     "qty": str(q), "status": "held", "leg": True, "submitted_at": now},
                    {"id": str(uuid.uuid4()), "symbol": s, "side": "sell", "type": "stop", "stop_price": b["stop_loss"]["stop_price"],
                     "qty": str(q), "status": "held", "leg": True, "submitted_at": now}]
            o = {"id": str(uuid.uuid4()), "client_order_id": b.get("client_order_id"), "symbol": s, "side": "buy", "type": "market",
                 "qty": str(q), "status": "filled", "filled_avg_price": str(p), "filled_qty": str(q), "order_class": "bracket",
                 "submitted_at": now, "legs": legs}
            self.ords[:0] = [o] + legs
            return o

    def cancel(self, oid):
        with self.lock:
            for o in self.ords:
                if o["id"] == oid and o["status"] == "held":
                    o["status"] = "canceled"

    def close(self, sym):
        with self.lock:
            if sym not in self.pos:
                raise RuntimeError(json.dumps({"code": 40410000, "message": "position does not exist"}))
            if any(o["symbol"] == sym and o["status"] == "held" for o in self.ords):
                raise RuntimeError(json.dumps({"code": 40310000, "message": "insufficient qty available for order (requested: 1, available: 0)"}))
            self._sell(sym, self.px[sym])
            return {"symbol": sym}

    def snapshots(self, syms):
        with self.lock:
            self._move()
            out = {}
            for s in syms:
                if s in self.px:
                    p = self.px[s]
                    out[s] = {"latestTrade": {"p": p}, "latestQuote": {"bp": tick_round(p * 0.9995), "ap": tick_round(p * 1.0005)},
                              "dailyBar": {"o": self.prev[s], "h": max(p, self.prev[s]) * 1.01, "l": min(p, self.prev[s]) * 0.99, "c": p, "v": 2e7 / p},
                              "prevDailyBar": {"c": self.prev[s], "v": 1.8e7 / p}}
            return out

    def bars(self, syms, tf, start, end, feed="sip"):
        sec = TF[tf][2]
        out = {}
        for s in syms:
            if s not in self.px:
                continue
            rnd = random.Random(s + tf)
            t1, n = int(end.timestamp()) // sec * sec, int((end - start).total_seconds() // sec)
            n = min(n, 3000)
            p, rows = self.px[s], []
            for i in range(n):
                o = p
                p = max(0.05, p / (1 + rnd.gauss(0, 0.004 * math.sqrt(sec / 3600))))
                rows.append({"t": datetime.fromtimestamp(t1 - i * sec, timezone.utc).isoformat(), "o": p, "c": o,
                             "h": max(o, p) * (1 + abs(rnd.gauss(0, 0.002))), "l": min(o, p) * (1 - abs(rnd.gauss(0, 0.002))), "v": 1e5})
            out[s] = rows[::-1]
        return out

    def most_actives(self, top):
        return [{"symbol": s, "volume": 5e7 / p, "trade_count": 1e5} for s, p in sorted(self.px.items(), key=lambda x: x[1])][:top]

    def movers(self, top):
        ch = sorted(((self.px[s] / self.prev[s] - 1) * 100, s) for s in self.px)
        row = lambda c, s: {"symbol": s, "percent_change": c, "change": self.px[s] - self.prev[s], "price": self.px[s]}
        return {"gainers": [row(c, s) for c, s in ch[::-1][:top]], "losers": [row(c, s) for c, s in ch[:top]]}


def register(A):
    """Add the stock routes to the Flask app and return the helpers the AI assistant uses. A is the app module."""
    from types import SimpleNamespace

    from flask import abort, jsonify, request
    app = A.app
    keys = {"v": None, "t": 0}
    cache, clock_lock = {}, threading.Lock()
    fake = Fake() if A.DEMO else None

    def load_keys():
        if os.getenv("ALPACA_KEY_ID") and os.getenv("ALPACA_SECRET_KEY"):
            return os.getenv("ALPACA_KEY_ID"), os.getenv("ALPACA_SECRET_KEY")
        if keys["v"] or time.time() - keys["t"] < 60:
            return keys["v"]
        keys["t"] = time.time()
        if A.KEY_UPLOAD:  # on Cloud Run: the keys you added on the Account tab, from your Secret Manager
            try:
                r = A.gcp_call("https://secretmanager.googleapis.com/v1/projects/{project}/secrets/" + SECRET + "/versions/latest:access")
                k = json.loads(base64.b64decode(r["payload"]["data"]).decode())
                keys["v"] = (k["id"], k["secret"])
            except Exception:
                keys["v"] = None
        return keys["v"]

    def api():
        if fake:
            return fake
        k = load_keys()
        if not k:
            return None
        if cache.get("client_for") != k:
            cache.update(client=Real(*k), client_for=k)
        return cache["client"]

    def cached(name, ttl, fn):
        hit = cache.get(name)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        v = fn()
        cache[name] = (time.time(), v)
        return v

    def need():
        c = api()
        if not c:
            raise LookupError("Stocks need your Alpaca paper-trading keys. Add them on the Account tab.")
        return c

    # ---------------------------------------------------------------- reading the market

    def asset_info(sym):
        """(asset, error) for a stock this site will trade: active, tradable, listed on a US exchange."""
        sym = (sym or "").strip().upper()
        if not sym or len(sym) > 10 or not sym.replace(".", "").isalnum():
            return None, "Type a stock symbol, like AAPL."
        try:
            a = cached("asset:" + sym, 3600, lambda: need().asset(sym))
        except LookupError:
            raise
        except Exception:
            return None, f"{sym} isn't a stock Alpaca knows."
        if a.get("exchange") not in EXCHANGES:
            return None, f"{sym} trades over the counter ({a.get('exchange')}). This site only trades stocks listed on a US exchange."
        if not a.get("tradable") or a.get("status") != "active":
            return None, f"{sym} can't be traded on Alpaca right now."
        return a, None

    def quote_rows(syms):
        syms = [s for s in dict.fromkeys(syms) if s]
        snaps = {}
        for i in range(0, len(syms), 100):
            snaps.update(need().snapshots(syms[i:i + 100]))
        rows = []
        for s in syms:
            x = snaps.get(s)
            if not x:
                continue
            last = (x.get("latestTrade") or {}).get("p") or (x.get("dailyBar") or {}).get("c")
            prev = (x.get("prevDailyBar") or {}).get("c")
            q = x.get("latestQuote") or {}
            day = x.get("dailyBar") or {}
            if not last:
                continue
            rows.append({"symbol": s, "price": last, "change_pct": round((last / prev - 1) * 100, 2) if prev else None,
                         "bid": q.get("bp"), "ask": q.get("ap"), "high": day.get("h"), "low": day.get("l"),
                         "dollar_volume": round((day.get("v") or 0) * last)})
        return rows

    def lists():
        """Most active stocks, today's gainers and losers, and the busiest stocks under $5."""
        def get():
            c, out, note = need(), {}, []
            try:
                act = [x["symbol"] for x in c.most_actives(100)]
            except Exception as e:
                act, _ = [], note.append("most active list: " + err_text(e))
            try:
                mv = c.movers(25)
                gain, lose = [x["symbol"] for x in mv.get("gainers", [])], [x["symbol"] for x in mv.get("losers", [])]
            except Exception as e:
                gain, lose = [], []
                note.append("gainers/losers: " + err_text(e))
            rows = {r["symbol"]: r for r in quote_rows(act + gain + lose)}
            out["active"] = [rows[s] for s in act if s in rows][:40]
            out["gainers"] = [rows[s] for s in gain if s in rows]
            out["losers"] = [rows[s] for s in lose if s in rows]
            out["cheap"] = [rows[s] for s in act if s in rows and rows[s]["price"] < 5][:40]
            out["note"] = "; ".join(note)
            return out
        return cached("lists", 60, get)

    def bars(sym, tf="1Hour", days=None):
        """Completed bars, oldest first, as {t (unix seconds), o, h, l, c, v}. Ends 16 minutes ago: Alpaca's free plan only allows
        full-market (SIP) history older than 15 minutes."""
        n, unit, sec, back = TF[tf]
        end = datetime.now(timezone.utc) - timedelta(minutes=16)
        start = end - timedelta(days=days or back)

        def get():
            raw = need().bars([sym], tf, start, end).get(sym, [])
            out = []
            for b in raw:
                t = b["t"]
                t = int(datetime.fromisoformat(t.replace("Z", "+00:00")).timestamp()) if isinstance(t, str) else int(t.timestamp())
                out.append({"t": t, "o": b["o"], "h": b["h"], "l": b["l"], "c": b["c"], "v": b.get("v", 0)})
            return out
        return cached(f"bars:{sym}:{tf}:{days}", 60 if sec < 3600 else 300, get)

    def details(sym):
        a, err = asset_info(sym)
        if err:
            return {"error": err}
        sym = a["symbol"]
        rows = quote_rows([sym])
        if not rows:
            return {"error": f"No recent price for {sym}."}
        out = {"symbol": sym, "name": a.get("name"), "exchange": a.get("exchange"), **rows[0]}
        if out.get("bid") and out.get("ask") and out["ask"] > out["bid"]:
            out["spread_pct"] = round((out["ask"] - out["bid"]) / ((out["ask"] + out["bid"]) / 2) * 100, 3)
        try:
            cs = bars(sym, "1Hour")
            close = [x["c"] for x in cs]
            if len(close) > 60:
                out.update(rsi14_1h=round(A.rsi_py(close, 14)[-1], 1),
                           trend_1h="up (EMA20 above EMA50)" if A.ema_py(close, 20)[-1] > A.ema_py(close, 50)[-1] else "down (EMA20 below EMA50)",
                           change_5d_pct=round((close[-1] / close[-36] - 1) * 100, 2) if len(close) > 36 else None)
            day = bars(sym, "1Day")
            if len(day) > 20:
                out["avg_daily_range_pct"] = round(sum((d["h"] - d["l"]) / d["c"] for d in day[-20:]) / 20 * 100, 2)
        except Exception as e:
            out["history_note"] = err_text(e)
        return out

    def clock():
        def get():
            k = need().clock()
            return {"open": bool(k.get("is_open")), "next_open": k.get("next_open"), "next_close": k.get("next_close")}
        return cached("clock", 30, get)

    def when(iso):
        """An Alpaca timestamp as New York market time, e.g. 'Mon 9:30 AM ET'."""
        try:
            from zoneinfo import ZoneInfo
            t = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(ZoneInfo("America/New_York"))
            return t.strftime("%a %-I:%M %p ET")
        except Exception:
            return iso or ""

    def summary():
        c = need()
        acct, pos, opn = c.account(), c.positions(), c.orders("open")
        done = c.orders("closed", 30)
        k = clock()
        stop_for, tp_for = {}, {}
        for o in opn:
            for leg in [o] + list(o.get("legs") or []):
                if leg.get("side") != "sell":
                    continue
                if leg.get("type") in ("stop", "stop_limit"):
                    stop_for[o["symbol"]] = float(leg.get("stop_price") or 0)
                elif leg.get("type") == "limit":
                    tp_for[o["symbol"]] = float(leg.get("limit_price") or 0)
        positions = [{"symbol": p["symbol"], "qty": float(p["qty"]), "entry": float(p["avg_entry_price"]), "price": float(p["current_price"]),
                      "value": float(p["market_value"]), "pnl": float(p["unrealized_pl"]), "pnl_pct": float(p["unrealized_plpc"]) * 100,
                      "stop": stop_for.get(p["symbol"]), "tp": tp_for.get(p["symbol"])} for p in pos]
        hist = [{"symbol": o["symbol"], "side": o["side"], "qty": float(o.get("filled_qty") or o.get("qty") or 0),
                 "price": float(o.get("filled_avg_price") or 0), "time": (o.get("filled_at") or o.get("submitted_at") or "")[:16].replace("T", " ")}
                for o in done if o.get("status") == "filled"]
        for o in done:
            for leg in o.get("legs") or []:
                if leg.get("status") == "filled":
                    hist.append({"symbol": leg["symbol"], "side": leg["side"], "qty": float(leg.get("filled_qty") or 0),
                                 "price": float(leg.get("filled_avg_price") or 0),
                                 "time": (leg.get("filled_at") or leg.get("submitted_at") or "")[:16].replace("T", " "),
                                 "why": "Take-profit" if leg.get("type") == "limit" else "Stop-loss"})
        hist.sort(key=lambda x: x["time"], reverse=True)
        eq, last = float(acct.get("equity") or 0), float(acct.get("last_equity") or 0)
        return {"paper": True, "equity": eq, "cash": float(acct.get("cash") or 0), "buying_power": float(acct.get("buying_power") or 0),
                "today": round(eq - last, 2) if last else None, "blocked": bool(acct.get("trading_blocked") or acct.get("account_blocked")),
                "market_open": k["open"], "next_open": when(k["next_open"]), "next_close": when(k["next_close"]),
                "positions": positions, "history": hist[:30], "max_order_usd": STOCK_MAX_ORDER_USD}

    # ---------------------------------------------------------------- trading (practice money)

    def plan(sym, usd, stop_pct, tp_pct):
        """Work out a bracket buy: (plan, error). stop_pct and tp_pct are percents, e.g. 3 and 5."""
        a, err = asset_info(sym)
        if err:
            return None, err
        sym = a["symbol"]
        try:
            usd, stop_pct, tp_pct = float(usd), float(stop_pct), float(tp_pct)
        except (TypeError, ValueError):
            return None, "Amount, stop-loss and take-profit must be numbers."
        if not 0 < usd <= STOCK_MAX_ORDER_USD:
            return None, f"Amount must be above $0 and at most ${STOCK_MAX_ORDER_USD:,.0f} per trade."
        if not 0.5 <= stop_pct <= 30 or not 0.5 <= tp_pct <= 100:
            return None, "Stop-loss must be 0.5% to 30% and take-profit 0.5% to 100%."
        rows = quote_rows([sym])
        if not rows:
            return None, f"No recent price for {sym}."
        r = rows[0]
        px = r["ask"] if r.get("ask") and r["ask"] > 0 and abs(r["ask"] / r["price"] - 1) < 0.02 else r["price"]
        qty = int(usd // px)
        if qty < 1:
            return None, f"One share of {sym} costs about ${px:,.2f}, more than ${usd:,.2f}. Use a bigger amount or a cheaper stock."
        stop, tp = tick_round(px * (1 - stop_pct / 100)), tick_round(px * (1 + tp_pct / 100))
        if px < 1:
            note = "Under $1 a share, prices move in tiny steps and spreads are wide: expect the stop to fill below its price."
        elif r.get("dollar_volume", 0) < 5e6:
            note = "This stock trades little today: the stop-loss may fill well below its price."
        else:
            note = ""
        return {"symbol": sym, "name": a.get("name"), "qty": qty, "price": px, "cost": round(qty * px, 2), "stop": stop, "tp": tp,
                "stop_pct": stop_pct, "tp_pct": tp_pct, "max_loss": round(qty * (px - stop), 2), "gain_at_tp": round(qty * (tp - px), 2),
                "note": note, "paper": True}, None

    def buy(sym, usd, stop_pct, tp_pct, tag="desk"):
        p, err = plan(sym, usd, stop_pct, tp_pct)
        if err:
            return None, err
        k = clock()
        if not k["open"]:
            return None, f"The US stock market is closed. It opens {when(k['next_open'])} (New York time 9:30). Buys only go in while it's open."
        acct = need().account()
        if acct.get("trading_blocked") or acct.get("account_blocked"):
            return None, "Alpaca has blocked trading on this account. Check your Alpaca dashboard."
        if float(acct.get("buying_power") or 0) < p["cost"]:
            return None, "Not enough buying power in your Alpaca practice account."
        if any(x["symbol"] == p["symbol"] for x in need().positions()):
            return None, f"You already hold {p['symbol']}. Sell it first, or pick another stock."
        body = {"symbol": p["symbol"], "qty": str(p["qty"]), "side": "buy", "type": "market", "time_in_force": "gtc",
                "order_class": "bracket", "take_profit": {"limit_price": str(p["tp"])}, "stop_loss": {"stop_price": str(p["stop"])},
                "client_order_id": tag + "-" + uuid.uuid4().hex[:20]}
        try:
            o = need().submit(body)
        except Exception as e:
            msg = err_text(e)
            if "time_in_force" in msg:  # some accounts only take day brackets
                body.update(time_in_force="day", client_order_id=tag + "-" + uuid.uuid4().hex[:20])
                try:
                    o = need().submit(body)
                except Exception as e2:
                    return None, "Alpaca refused the order: " + err_text(e2)
            else:
                return None, "Alpaca refused the order: " + msg
        cache.pop("lists", None)
        return {**p, "order_id": o.get("id"), "status": o.get("status")}, None

    def sell(sym):
        sym = (sym or "").upper()
        c = need()
        if not any(x["symbol"] == sym for x in c.positions()):
            return None, f"You don't hold {sym}."
        for o in c.orders("open"):  # the bracket's stop-loss and take-profit hold the shares: cancel them first
            if o.get("symbol") != sym:
                continue
            for x in [o] + list(o.get("legs") or []):
                if x.get("status") not in ("filled", "canceled", "expired", "rejected"):
                    try:
                        c.cancel(x["id"])
                    except Exception:
                        pass
        last = None
        for _ in range(6):  # the stop and take-profit release their shares a moment after they're cancelled
            try:
                c.close(sym)
                return {"symbol": sym, "message": f"Sold {sym} at market (practice money)." if clock()["open"] else
                        f"Sell order for {sym} placed. The market is closed, so it sells when it opens."}, None
            except Exception as e:
                last = err_text(e)
                if "insufficient qty" not in last and "held for orders" not in last:
                    break
                time.sleep(0.5)
        return None, "Alpaca refused the sell: " + (last or "unknown error")

    # ---------------------------------------------------------------- routes

    def guard(fn):
        try:
            return fn()
        except LookupError as e:
            return jsonify(error=str(e), setup=True), 400
        except Exception as e:
            return jsonify(error="Alpaca: " + err_text(e)), 502

    @app.get("/api/stocks")
    def stocks_status():
        if not api():
            return jsonify(ready=False, can_upload=A.KEY_UPLOAD, paper=True)
        return guard(lambda: jsonify(ready=True, can_upload=A.KEY_UPLOAD, **summary()))

    @app.get("/api/stocks/lists")
    def stocks_lists():
        return guard(lambda: jsonify(lists()))

    @app.get("/api/stocks/quote")
    def stocks_quote():
        def go():
            d = details(request.args.get("symbol", ""))
            return (jsonify(d), 400) if d.get("error") else jsonify(d)
        return guard(go)

    @app.get("/api/stocks/bars")
    def stocks_bars():
        tf = request.args.get("tf", "5Min")
        if tf not in TF:
            abort(400)

        def go():
            a, err = asset_info(request.args.get("symbol", ""))
            if err:
                return jsonify(error=err), 400
            return jsonify(bars(a["symbol"], tf))
        return guard(go)

    @app.get("/api/stocks/search")
    def stocks_search():
        q = request.args.get("q", "").strip().upper()
        if not q:
            return jsonify([])

        def go():
            al = cached("assets", 86400, lambda: [(a["symbol"], a.get("name") or "") for a in need().assets()
                                                  if a.get("tradable") and a.get("exchange") in EXCHANGES])
            hits = [x for x in al if x[0] == q] + [x for x in al if x[0].startswith(q) and x[0] != q] + \
                   [x for x in al if q in x[1].upper() and not x[0].startswith(q)]
            return jsonify([{"symbol": s, "name": n} for s, n in hits[:12]])
        return guard(go)

    def body():
        return request.get_json(force=True, silent=True) or {}

    @app.post("/api/stocks/preview")
    def stocks_preview():
        b = body()

        def go():
            p, err = plan(b.get("symbol"), b.get("usd"), b.get("stop_pct"), b.get("tp_pct"))
            return (jsonify(error=err), 400) if err else jsonify(p)
        return guard(go)

    @app.post("/api/stocks/buy")
    def stocks_buy():
        b = body()

        def go():
            with A.LOCK:
                r, err = buy(b.get("symbol"), b.get("usd"), b.get("stop_pct"), b.get("tp_pct"))
            return (jsonify(error=err), 400) if err else jsonify(ok=True, order=r)
        return guard(go)

    @app.post("/api/stocks/sell")
    def stocks_sell():
        b = body()

        def go():
            with A.LOCK:
                r, err = sell(b.get("symbol"))
            return (jsonify(error=err), 400) if err else jsonify(ok=True, **r)
        return guard(go)

    @app.post("/api/alpaca-key")
    def alpaca_key_upload():
        if not A.KEY_UPLOAD:
            abort(404)
        b = body()
        kid, sec = str(b.get("id") or "").strip(), str(b.get("secret") or "").strip()
        if not kid or not sec or len(kid) > 100 or len(sec) > 200 or not kid.isalnum():
            return jsonify(error="Paste both the API Key ID and the Secret Key from your Alpaca paper account."), 400
        if kid.startswith("AK"):
            return jsonify(error="That's a real-money (live) Alpaca key. This site only uses PAPER keys: switch to your paper account "
                                 "on the Alpaca dashboard and generate keys there (paper key IDs start with PK)."), 400
        try:
            acct = Real(kid, sec).account()
        except Exception as e:
            return jsonify(error="Alpaca's paper-trading service didn't accept these keys (" + err_text(e)[:120] + "). Make sure you "
                                 "generated them on the paper account and copied both."), 400
        A.gcp_call("https://secretmanager.googleapis.com/v1/projects/{project}/secrets/" + SECRET + ":addVersion",
                   {"payload": {"data": base64.b64encode(json.dumps({"id": kid, "secret": sec}).encode()).decode()}})
        keys.update(v=(kid, sec), t=time.time())
        return jsonify(ok=True, equity=float(acct.get("equity") or 0))

    return SimpleNamespace(ready=lambda: bool(api()), lists=lists, details=details, plan=plan, buy=buy, sell=sell, summary=summary,
                           bars=bars, clock=clock, fake=fake, need=need, api=api, cached=cached, asset_info=asset_info,
                           quote_rows=quote_rows, when=when, cache=cache)
