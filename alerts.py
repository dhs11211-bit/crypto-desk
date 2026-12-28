"""Price alerts and notifications.

- Price alerts: "tell me when BTC rises to $100,000" or "when PLUG falls to $1.50", for any Coinbase coin or US stock.
  Each alert fires once, then shows as triggered.
- Trade notifications: a message when the auto-trader, Autopilot or the stock auto-tester buys or sells, and when a
  trade closes (stop-loss, take-profit, sold).

Notifications reach the user's phone or computer even when the site is closed, through Web Push: the browser gives the
site a subscription (an address at Google, Mozilla, Microsoft or Apple's push service), and the site sends encrypted
messages to it, signed with the site's own VAPID key. The page also shows each one while it is open.

Prices are checked every minute by Cloud Scheduler (/alerts/tick) and every few seconds while the site is open.
"""
import base64
import hmac
import json
import threading
import time
import uuid

MAX_ACTIVE = 50
MAX_SUBS = 10


def b64url(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def register(A):
    app = A.app
    from flask import abort, jsonify, request, Response
    lock = threading.Lock()
    ST = A.store.load_doc("alerts") or {}
    ST.setdefault("alerts", [])
    ST.setdefault("events", [])
    ST.setdefault("subs", [])
    ST.setdefault("prefs", {"trades": True})
    ST.setdefault("seq", 0)

    def save():
        A.store.save_doc("alerts", ST)

    def vapid():
        """The site's own signing key for Web Push, made once and kept with the alerts."""
        if not ST.get("vapid"):
            from cryptography.hazmat.primitives.asymmetric import ec
            from cryptography.hazmat.primitives import serialization
            k = ec.generate_private_key(ec.SECP256R1())
            ST["vapid"] = {"priv": b64url(k.private_numbers().private_value.to_bytes(32, "big")),
                           "pub": b64url(k.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint))}
            save()
        return ST["vapid"]

    def push_all(payload):
        subs = list(ST["subs"])
        if not subs:
            return
        try:
            from pywebpush import webpush, WebPushException
        except ImportError:
            return
        v, dead = vapid(), []
        for s in subs:
            try:
                webpush(s["sub"], json.dumps(payload), vapid_private_key=v["priv"],
                        vapid_claims={"sub": ST["origin"] if str(ST.get("origin", "")).startswith("https://") else "https://localhost"}, ttl=3600, timeout=10)
                s["fails"] = 0
            except WebPushException as e:
                code = getattr(getattr(e, "response", None), "status_code", None)
                if code in (404, 410):  # the browser dropped this subscription
                    dead.append(s["sub"]["endpoint"])
                else:
                    s["fails"] = s.get("fails", 0) + 1
                    if s["fails"] >= 20:
                        dead.append(s["sub"]["endpoint"])
            except Exception:
                s["fails"] = s.get("fails", 0) + 1
        if dead:
            with lock:
                ST["subs"] = [s for s in ST["subs"] if s["sub"]["endpoint"] not in dead]
                save()

    def notify(title, body, kind="info", url="/#alerts", wait=False):
        with lock:
            ST["seq"] += 1
            ev = {"id": ST["seq"], "t": A.now_str(), "title": title[:120], "body": body[:300], "kind": kind}
            ST["events"].insert(0, ev)
            del ST["events"][100:]
            save()
        payload = {"title": title, "body": body, "url": url, "tag": f"{kind}-{ev['id']}"}
        if wait:
            push_all(payload)
        else:
            threading.Thread(target=push_all, args=(payload,), daemon=True).start()
        return ev

    def trade_note(title, body):
        """Called by the auto-trader, Autopilot and the stock auto-tester when they buy or sell."""
        if ST["prefs"].get("trades", True):
            notify(title, body, kind="trade", url="/#results")

    A.NOTIFY = trade_note

    # ------------------------------------------------------------ price checks

    def prices(alerts, crypto_q=None):
        out = {}
        coins = {a["symbol"] for a in alerts if a["market"] == "crypto"}
        stocks_ = {a["symbol"] for a in alerts if a["market"] == "stocks"}
        qs = dict(crypto_q or {})
        if crypto_q is None and coins:
            try:
                qs = A.quotes()
            except Exception:
                qs = {}
        for pid in coins:
            q = qs.get(pid)
            if q is None:
                if crypto_q is not None:
                    continue  # page check: only coins already priced for the page
                try:
                    q = A.quotes(pid).get(pid) or {}
                except Exception:
                    continue
            px = (q["bid"] + q["ask"]) / 2 if q.get("bid") and q.get("ask") else q.get("ask") or q.get("bid")
            if px:
                out[("crypto", pid)] = px
        S = getattr(A, "STOCKS", None)
        if stocks_ and crypto_q is None and S and S.ready():
            try:
                for r in S.quote_rows(sorted(stocks_)):
                    if r.get("price"):
                        out[("stocks", r["symbol"])] = r["price"]
            except Exception:
                pass
        return out

    def check(crypto_q=None):
        with lock:
            live = [a for a in ST["alerts"] if not a.get("fired")]
        if not live:
            return "no alerts"
        px = prices(live, crypto_q)
        fired = []
        with lock:
            for a in ST["alerts"]:
                p = px.get((a["market"], a["symbol"]))
                if a.get("fired") or not p:
                    continue
                a["last"] = p
                if (a["op"] == "above" and p >= a["price"]) or (a["op"] == "below" and p <= a["price"]):
                    a["fired"], a["fired_price"] = A.now_str(), p
                    fired.append(a)
            if px:
                save()
        for a in fired:
            nm = a["symbol"].replace("-USD", "")
            notify(f"{nm} {'rose to' if a['op'] == 'above' else 'fell to'} {money(a['fired_price'])}",
                   f"Your alert at {money(a['price'])} was reached." + (f" Note: {a['note']}" if a.get("note") else ""),
                   kind="price", url=("/#trade" if a["market"] == "crypto" else "/#stocks"))
        return f"{len(fired)} fired of {len(live)}"

    def money(x):
        return "$" + (f"{x:,.2f}" if x >= 1 else f"{x:,.6g}")

    A.ALERTS_CHECK = check

    # ------------------------------------------------------------ routes

    def body():
        return request.get_json(force=True, silent=True) or {}

    def view():
        with lock:
            return {"alerts": ST["alerts"][:200], "events": ST["events"][:40], "prefs": ST["prefs"], "seq": ST["seq"],
                    "push_key": vapid()["pub"], "devices": len(ST["subs"])}

    @app.get("/api/alerts")
    def alerts_get():
        return jsonify(view())

    @app.post("/api/alerts")
    def alerts_add():
        b = body()
        market = "stocks" if b.get("market") == "stocks" else "crypto"
        sym = str(b.get("symbol") or "").strip().upper()[:20]
        op = b.get("op") if b.get("op") in ("above", "below") else None
        price = A.f(b.get("price"))
        if market == "crypto":
            if "-" not in sym:
                sym += "-USD"
            if sym not in A.tradable():
                return {"error": f"{sym} isn't a coin Coinbase sells."}, 400
        elif not sym.isalnum() and "." not in sym:
            return {"error": "Type a stock symbol, like AAPL."}, 400
        if not op or not price or price <= 0:
            return {"error": "Choose rises to or falls to, and a price above 0."}, 400
        with lock:
            if sum(1 for a in ST["alerts"] if not a.get("fired")) >= MAX_ACTIVE:
                return {"error": f"You have {MAX_ACTIVE} alerts waiting. Delete some first."}, 400
            a = {"id": uuid.uuid4().hex[:10], "market": market, "symbol": sym, "op": op, "price": price,
                 "note": str(b.get("note") or "").strip()[:140], "created": A.now_str(), "fired": None}
            ST["alerts"].insert(0, a)
            del ST["alerts"][300:]
            save()
        return {"ok": True, "alert": a, **view()}

    @app.post("/api/alerts/delete")
    def alerts_delete():
        i = str(body().get("id") or "")
        with lock:
            ST["alerts"] = [a for a in ST["alerts"] if a["id"] != i] if i != "fired" else [a for a in ST["alerts"] if not a.get("fired")]
            save()
        return view()

    @app.post("/api/alerts/prefs")
    def alerts_prefs():
        with lock:
            ST["prefs"]["trades"] = bool(body().get("trades"))
            save()
        return view()

    @app.post("/api/alerts/subscribe")
    def alerts_subscribe():
        s = body().get("subscription") or {}
        ep, keys = str(s.get("endpoint") or ""), s.get("keys") or {}
        if not ep.startswith("https://") or len(ep) > 1000 or not keys.get("p256dh") or not keys.get("auth"):
            return {"error": "The browser sent an unusable subscription."}, 400
        with lock:
            ST["origin"] = request.host_url.rstrip("/")
            ST["subs"] = [x for x in ST["subs"] if x["sub"]["endpoint"] != ep]
            ST["subs"].append({"sub": {"endpoint": ep, "keys": {"p256dh": str(keys["p256dh"]), "auth": str(keys["auth"])}},
                               "added": A.now_str(), "device": str(body().get("device") or "")[:80]})
            del ST["subs"][:-MAX_SUBS]
            save()
        return view()

    @app.post("/api/alerts/unsubscribe")
    def alerts_unsubscribe():
        ep = str(body().get("endpoint") or "")
        with lock:
            ST["subs"] = [x for x in ST["subs"] if x["sub"]["endpoint"] != ep]
            save()
        return view()

    @app.post("/api/alerts/test")
    def alerts_test():
        notify("Test notification", "Notifications from your trading desk work on this device.", kind="test", wait=True)
        return view()

    @app.post("/alerts/tick")
    def alerts_tick():
        if not A.BOT_KEY or not hmac.compare_digest(request.headers.get("X-Bot-Key", ""), A.BOT_KEY):
            abort(404)
        return {"result": check()}

    @app.get("/sw.js")
    def service_worker():
        js = (A.HERE / "static" / "sw.js").read_text()
        return Response(js, mimetype="text/javascript", headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})

    return {"check": check, "notify": notify, "seq": lambda: ST["seq"]}
