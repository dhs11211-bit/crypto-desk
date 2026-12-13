"""Crypto day-trade desk, live edition: a small local web app that trades on Coinbase Advanced Trade.

Runs on your own computer (http://127.0.0.1:8787), or as a website on Google Cloud Run with a
password + authenticator-code login (see deploy.sh). Your API key is only ever sent to Coinbase.

Three modes, chosen in .env:
  DEMO=true            fake exchange with simulated prices, no keys needed
  LIVE_TRADING=false   real Coinbase prices, balances and fees; trades are paper only (default)
  LIVE_TRADING=true    real orders with real money, inside the limits set in .env
"""
import base64
import csv
import hashlib
import hmac
import io
import json
import math
import os
import random
import secrets
import struct
import threading
import time
import uuid
from datetime import datetime, timedelta
from decimal import ROUND_DOWN, Decimal
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask, Response, abort, jsonify, redirect, request, session

HERE = Path(__file__).resolve().parent
load_dotenv(HERE / ".env")


def env_bool(name, default=False):
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


def env_float(name, default):
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return float(default)


DEMO = env_bool("DEMO")
LIVE = env_bool("LIVE_TRADING") and not DEMO
MAX_ORDER_USD = env_float("MAX_ORDER_USD", 50)
DAILY_LOSS_LIMIT_USD = env_float("DAILY_LOSS_LIMIT_USD", 25)
_ALLOWED = os.getenv("ALLOWED_PRODUCTS", "BTC-USD,ETH-USD,SOL-USD").strip()
TOP = _ALLOWED.lower() == "top"  # ALLOWED_PRODUCTS=top: Coinbase's most traded USD coins, refreshed every few minutes
PRODUCTS = [p.strip().upper() for p in ("BTC-USD,ETH-USD,SOL-USD" if TOP else _ALLOWED).replace(";", ",").split(",") if p.strip()]
MARKET_SIZE = int(env_float("MARKET_SIZE", 25))
MIN_VOLUME_USD = env_float("MIN_VOLUME_USD", 2_000_000)  # skip thinly traded coins: wide spreads eat small trades
STABLES = {"USDT", "USDC", "DAI", "PYUSD", "EURC", "GUSD", "USDS", "FDUSD", "TUSD", "PAX", "RLUSD", "USD1", "EUR", "GBP"}
PORT = int(os.getenv("PORT", "8787"))
STATE_FILE = HERE / ("state-demo.json" if DEMO else "state.json")
TRADES_CSV = HERE / ("trades-demo.csv" if DEMO else "trades.csv")
TOKEN = secrets.token_urlsafe(24)  # required on every POST, so other websites can't place orders
LOCK = threading.RLock()
AUTH = env_bool("AUTH")              # login required (always on in the cloud)
CLOUD = bool(os.getenv("K_SERVICE"))  # set by Cloud Run
STORE = os.getenv("STORE", "file")    # "file" or "firestore"
TIMEZONE = os.getenv("TIMEZONE", "")


def d(x):
    """SDK responses -> plain dicts."""
    return x.to_dict() if hasattr(x, "to_dict") else x


def f(x, default=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def floor_to(value, increment):
    inc = Decimal(str(increment))
    return str((Decimal(str(value)) / inc).to_integral_value(rounding=ROUND_DOWN) * inc)


def round_to(value, increment):
    inc = Decimal(str(increment))
    return str((Decimal(str(value)) / inc).to_integral_value() * inc)


def now():
    if TIMEZONE:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(TIMEZONE))
    return datetime.now()


def today():
    return now().strftime("%Y-%m-%d")


def now_str():
    return now().strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------- exchange clients

class FakeExchange:
    """Simulated exchange with the same method names as coinbase.rest.RESTClient. For DEMO mode and tests."""

    START = {"BTC": 94000.0, "ETH": 3400.0, "SOL": 180.0}

    def __init__(self):
        self.px = {p: self.START.get(p.split("-")[0], 100.0) for p in PRODUCTS}
        self.bal = {"USD": 1000.0}
        self.orders = {}
        self.t = time.time()

    def _tick(self):
        steps = int((time.time() - self.t) / 0.5)
        if steps <= 0:
            return
        self.t += steps * 0.5
        for p in self.px:
            for _ in range(min(steps, 500)):
                self.px[p] *= math.exp(random.gauss(0, 0.0006))
        for o in self.orders.values():  # resting brackets
            if o["status"] == "OPEN":
                px = self.px[o["product_id"]]
                if px >= o["tp"] or px <= o["sl"]:
                    self._fill_sell(o, px)

    def _fill_sell(self, o, px):
        base = o["product_id"].split("-")[0]
        size = min(float(o["size"]), self.bal.get(base, 0))
        value = size * px
        fee = value * 0.006
        self.bal[base] = self.bal.get(base, 0) - size
        self.bal["USD"] += value - fee
        o.update(status="FILLED", filled_size=str(size), average_filled_price=str(px), filled_value=str(value), total_fees=str(fee))

    def _new(self, **kw):
        oid = str(uuid.uuid4())
        self.orders[oid] = dict(order_id=oid, status="OPEN", filled_size="0", average_filled_price="0", filled_value="0", total_fees="0", **kw)
        return oid

    def get_accounts(self, limit=None, cursor=None):
        self._tick()
        return {"accounts": [{"currency": c, "available_balance": {"value": str(v), "currency": c}} for c, v in self.bal.items()], "has_next": False}

    def get_product(self, product_id):
        self._tick()
        return {"product_id": product_id, "price": str(self.px[product_id]), "base_increment": "0.00000001", "quote_increment": "0.01", "price_increment": "0.01", "quote_min_size": "1", "base_min_size": "0.00000001"}

    def get_best_bid_ask(self, product_ids):
        self._tick()
        return {"pricebooks": [{"product_id": p, "bids": [{"price": str(self.px[p] * 0.9999)}], "asks": [{"price": str(self.px[p] * 1.0001)}]} for p in product_ids]}

    def get_transaction_summary(self):
        return {"fee_tier": {"pricing_tier": "Demo", "taker_fee_rate": "0.006", "maker_fee_rate": "0.004"}}

    def get_public_candles(self, product_id, start, end, granularity):
        self._tick()
        step = {"ONE_MINUTE": 60, "FIVE_MINUTE": 300, "FIFTEEN_MINUTE": 900, "ONE_HOUR": 3600}.get(granularity, 60)
        n = max(1, min(350, (int(end) - int(start)) // step))
        k = math.sqrt(step / 60)
        r, p, out = random.Random(product_id + str(int(end) // 3600)), self.px[product_id], []
        for i in range(n):  # walk backwards from the current price
            c = p
            o = c / math.exp(r.gauss(0, 0.002 * k))
            out.append({"start": str(int(end) - step * (i + 1)), "open": str(o), "close": str(c), "high": str(max(o, c) * (1 + abs(r.gauss(0, 0.0008 * k)))), "low": str(min(o, c) * (1 - abs(r.gauss(0, 0.0008 * k))))})
            p = o
        return {"candles": out}

    def preview_market_order_buy(self, product_id, quote_size):
        q = float(quote_size)
        return {"order_total": str(q), "commission_total": str(q * 0.006), "base_size": str(q * 0.994 / self.px[product_id]), "errs": [], "warning": []}

    def market_order_buy(self, client_order_id, product_id, quote_size):
        self._tick()
        q, px = float(quote_size), self.px[product_id] * 1.0001
        if q > self.bal["USD"]:
            return {"success": False, "error_response": {"message": "Insufficient balance"}}
        fee = q * 0.006
        size = (q - fee) / px
        base = product_id.split("-")[0]
        self.bal["USD"] -= q
        self.bal[base] = self.bal.get(base, 0) + size
        oid = self._new(product_id=product_id, side="BUY")
        self.orders[oid].update(status="FILLED", filled_size=str(size), average_filled_price=str(px), filled_value=str(q - fee), total_fees=str(fee))
        return {"success": True, "success_response": {"order_id": oid}}

    def market_order_sell(self, client_order_id, product_id, base_size):
        self._tick()
        oid = self._new(product_id=product_id, side="SELL", size=base_size)
        self._fill_sell(self.orders[oid], self.px[product_id] * 0.9999)
        return {"success": True, "success_response": {"order_id": oid}}

    def trigger_bracket_order_gtc_sell(self, client_order_id, product_id, base_size, limit_price, stop_trigger_price):
        oid = self._new(product_id=product_id, side="SELL", size=base_size, tp=float(limit_price), sl=float(stop_trigger_price))
        return {"success": True, "success_response": {"order_id": oid}}

    def get_order(self, order_id):
        self._tick()
        return {"order": dict(self.orders[order_id])}

    def cancel_orders(self, order_ids):
        res = []
        for oid in order_ids:
            o = self.orders.get(oid)
            ok = bool(o and o["status"] == "OPEN")
            if ok:
                o["status"] = "CANCELLED"
            res.append({"success": ok, "order_id": oid})
        return {"results": res}


def make_client():
    if DEMO:
        return FakeExchange()
    from coinbase.rest import RESTClient

    if os.getenv("COINBASE_KEY_JSON"):  # Cloud Run: key JSON from Secret Manager
        return RESTClient(key_file=io.StringIO(os.environ["COINBASE_KEY_JSON"]), timeout=10)
    key_file = HERE / os.getenv("COINBASE_KEY_FILE", "cdp_api_key.json")
    if key_file.exists():
        return RESTClient(key_file=str(key_file), timeout=10)
    key, secret = os.getenv("COINBASE_API_KEY"), os.getenv("COINBASE_API_SECRET")
    if not key or not secret:
        raise SystemExit("No Coinbase key found. Put cdp_api_key.json in this folder, or set COINBASE_API_KEY and COINBASE_API_SECRET in .env. To try the app without a key, set DEMO=true.")
    return RESTClient(api_key=key, api_secret=secret.replace("\\n", "\n"), timeout=10)


client = make_client()

# ---------------------------------------------------------------- storage

TRADE_FIELDS = ["opened", "closed", "product", "size", "entry", "exit", "cost", "proceeds", "fees", "pnl", "reason", "paper"]


class FileStore:
    """state.json + trades.csv next to the app (running on your own computer)."""

    def load(self):
        try:
            s = json.loads(STATE_FILE.read_text())
            return s.get("positions", {}), s.get("trades", [])
        except (FileNotFoundError, json.JSONDecodeError):
            return {}, []

    def save(self, positions, trades):
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps({"positions": positions, "trades": trades}, indent=2))
        tmp.replace(STATE_FILE)

    def add_trade(self, t):
        new = not TRADES_CSV.exists()
        with TRADES_CSV.open("a", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=TRADE_FIELDS)
            if new:
                w.writeheader()
            w.writerow(t)

    def all_trades(self):
        if not TRADES_CSV.exists():
            return []
        with TRADES_CSV.open(newline="") as fh:
            return list(csv.DictReader(fh))


class FirestoreStore:
    """Google Cloud Firestore (Cloud Run has no lasting disk). Positions in one document, one document per trade."""

    def __init__(self, db=None):
        if db is None:
            from google.cloud import firestore
            db = firestore.Client()
        self.db = db
        self.pre = "demo-" if DEMO else ""

    def _pos(self):
        return self.db.collection("desk").document(self.pre + "positions")

    def _trades(self):
        return self.db.collection(self.pre + "trades")

    def load(self):
        doc = self._pos().get()
        positions = json.loads(doc.to_dict()["json"]) if doc.exists else {}
        trades = [x.to_dict() for x in self._trades().order_by("closed", direction="DESCENDING").limit(500).stream()]
        return positions, trades

    def save(self, positions, trades):
        self._pos().set({"json": json.dumps(positions), "updated": now_str()})

    def add_trade(self, t):
        self._trades().document().set(t)

    def all_trades(self):
        return [x.to_dict() for x in self._trades().order_by("closed", direction="ASCENDING").stream()]


store = FirestoreStore() if STORE == "firestore" else FileStore()
_p, _t = store.load()
STATE = {"positions": _p, "trades": _t}


def save_state():
    store.save(STATE["positions"], STATE["trades"])


def record_trade(pos, exit_price, proceeds, exit_fees, reason):
    pnl = proceeds - pos["cost"]
    t = {"opened": pos["opened"], "closed": now_str(), "product": pos["product"], "size": pos["size"], "entry": pos["entry"],
         "exit": exit_price, "cost": round(pos["cost"], 2), "proceeds": round(proceeds, 2), "fees": round(pos["fees"] + exit_fees, 2),
         "pnl": round(pnl, 2), "reason": reason, "paper": pos["paper"]}
    STATE["trades"].insert(0, t)
    del STATE["trades"][500:]
    STATE["positions"].pop(pos["product"], None)
    store.add_trade(t)
    save_state()
    return t


def realized_today(paper):
    return sum(t["pnl"] for t in STATE["trades"] if t["closed"].startswith(today()) and t["paper"] == paper)


# ---------------------------------------------------------------- cached exchange info

_cache = {}


def cached(key, ttl, fn):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    val = fn()
    _cache[key] = (time.time(), val)
    return val


def all_coins():
    """Every coin you can buy for USD on Coinbase, most traded first. In demo mode, the simulated coins."""
    if DEMO:
        q = {}
        try:
            for b in d(client.get_best_bid_ask(product_ids=PRODUCTS)).get("pricebooks", []):
                q[b["product_id"]] = f(b["bids"][0]["price"]) if b.get("bids") else 0
        except Exception:
            pass
        return [{"id": p, "name": "", "price": q.get(p, 0), "change24": None, "vol24": 0, "new": False} for p in PRODUCTS]
    if not TOP:
        return [{"id": p, "name": "", "price": 0, "change24": None, "vol24": 0, "new": False} for p in PRODUCTS]

    def get():
        rows = []
        for p in d(client.get_products(product_type="SPOT")).get("products", []):
            pid, base = p.get("product_id", ""), p.get("base_currency_id", "")
            if p.get("quote_currency_id") != "USD" or not pid.endswith("-USD") or base in STABLES or p.get("status") != "online":
                continue
            if any(p.get(k) for k in ("trading_disabled", "is_disabled", "cancel_only", "limit_only", "post_only", "view_only", "auction_mode")):
                continue
            price = f(p.get("price"))
            vol = f(p.get("approximate_quote_24h_volume")) or f(p.get("volume_24h")) * price
            rows.append({"id": pid, "name": p.get("base_name", ""), "price": price, "change24": f(p.get("price_percentage_change_24h"), None),
                         "vol24": round(vol), "new": bool(p.get("new"))})
        rows.sort(key=lambda x: -x["vol24"])
        return rows

    hit = _cache.get("coins")
    try:
        return cached("coins", 300, get) or (hit[1] if hit else [])
    except Exception:  # Coinbase hiccup: keep the last good list
        return hit[1] if hit else [{"id": p, "name": "", "price": 0, "change24": None, "vol24": 0, "new": False} for p in PRODUCTS]


def market():
    """The coins on the Markets screen: ALLOWED_PRODUCTS, or with ALLOWED_PRODUCTS=top the most traded Coinbase USD coins."""
    coins = all_coins()
    if not TOP or DEMO:
        return coins
    return [c for c in coins if c["vol24"] >= MIN_VOLUME_USD][:MARKET_SIZE] or coins[:MARKET_SIZE]


def coin(pid):
    return next((c for c in all_coins() if c["id"] == pid), None)


def tradable():
    return [c["id"] for c in all_coins()]


def visible(extra=None):
    """Coins to price: the market list, any coin you hold through this app (so you can always sell it), and the one on screen."""
    ids = [m["id"] for m in market()]
    more = list(STATE["positions"]) + ([extra] if extra and extra in tradable() else [])
    return ids + [p for p in dict.fromkeys(more) if p not in ids]


def holdings(bal):
    """Your Coinbase balances with today's dollar value, biggest first."""
    px = {c["id"].split("-")[0]: c for c in all_coins()}
    out = []
    for cur, amt in bal.items():
        if cur in ("USD", "USDC"):
            out.append({"cur": cur, "amount": amt, "usd": round(amt, 2), "price": 1, "change24": None})
        elif cur in px and px[cur]["price"]:
            out.append({"cur": cur, "amount": amt, "usd": round(amt * px[cur]["price"], 2), "price": px[cur]["price"], "change24": px[cur]["change24"],
                        "name": px[cur]["name"]})
        else:
            out.append({"cur": cur, "amount": amt, "usd": None, "price": None, "change24": None})
    out.sort(key=lambda h: -(h["usd"] or 0))
    return out


def product(pid):
    return cached("p:" + pid, 3600, lambda: d(client.get_product(product_id=pid)))


def taker_fee():
    def get():
        try:
            return f(d(client.get_transaction_summary()).get("fee_tier", {}).get("taker_fee_rate"), 0.006)
        except Exception:
            return 0.006
    return cached("fee", 600, get)


def fee_tier():
    try:
        return cached("tier", 600, lambda: d(client.get_transaction_summary()).get("fee_tier", {}))
    except Exception:
        return {}


def balances():
    out, cursor = {}, None
    for _ in range(10):
        r = d(client.get_accounts(limit=250, cursor=cursor))
        for a in r.get("accounts", []):
            v = f(a.get("available_balance", {}).get("value"))
            if v:
                out[a["currency"]] = out.get(a["currency"], 0) + v
        if not r.get("has_next"):
            break
        cursor = r.get("cursor")
    return out


def quotes(extra=None):
    r = d(client.get_best_bid_ask(product_ids=visible(extra)))
    q = {}
    for b in r.get("pricebooks", []):
        bid = f(b["bids"][0]["price"]) if b.get("bids") else 0
        ask = f(b["asks"][0]["price"]) if b.get("asks") else 0
        q[b["product_id"]] = {"bid": bid, "ask": ask}
    return q


def get_order(oid):
    return d(client.get_order(order_id=oid)).get("order", {})


def wait_order(oid, seconds=8):
    o = {}
    end = time.time() + seconds
    while time.time() < end:
        o = get_order(oid)
        if o.get("status") in ("FILLED", "CANCELLED", "EXPIRED", "FAILED"):
            break
        time.sleep(0.5)
    return o


def order_error(r):
    e = r.get("error_response") or {}
    return e.get("message") or e.get("preview_failure_reason") or e.get("error") or "Coinbase rejected the order"


# ---------------------------------------------------------------- trading logic

def protect(pos):
    """Place the take-profit / stop-loss bracket on Coinbase for a filled live position."""
    pos["protect_tried"] = time.time()
    try:
        p = product(pos["product"])
        size = floor_to(pos["size"], p["base_increment"])
        tick = p.get("price_increment") or p["quote_increment"]
        r = d(client.trigger_bracket_order_gtc_sell(client_order_id=str(uuid.uuid4()), product_id=pos["product"], base_size=size,
                                                    limit_price=round_to(pos["tp"], tick), stop_trigger_price=round_to(pos["stop"], tick)))
    except Exception as e:
        r = {"success": False, "error_response": {"message": str(e)[:200]}}
    if r.get("success"):
        pos["bracket_id"] = r["success_response"]["order_id"]
        pos.pop("warning", None)
    else:
        pos["warning"] = "Stop-loss and take-profit order was NOT placed: " + order_error(r) + ". Sell now or fix it on Coinbase."
    save_state()


def finalize_buy(pos):
    o = get_order(pos["buy_id"])
    st = o.get("status")
    if st not in ("FILLED", "CANCELLED", "EXPIRED", "FAILED"):
        return
    size = f(o.get("filled_size"))
    if size <= 0:
        STATE["positions"].pop(pos["product"], None)
        save_state()
        return
    entry = f(o.get("average_filled_price"))
    fees = f(o.get("total_fees"))
    pos.update(size=size, entry=entry, cost=f(o.get("filled_value")) + fees, fees=fees, status="open",
               stop=entry * (1 - pos["stop_pct"]), tp=entry * (1 + pos["tp_pct"]))
    save_state()
    protect(pos)


def sync_positions(q):
    """Pick up fills that happened on Coinbase: buys confirming, brackets hitting stop or target."""
    for pos in list(STATE["positions"].values()):
        try:
            if pos["paper"]:
                bid = q.get(pos["product"], {}).get("bid")
                if bid and (bid <= pos["stop"] or bid >= pos["tp"]):
                    value = pos["size"] * bid
                    fee = value * taker_fee()
                    record_trade(pos, bid, value - fee, fee, "Stop-loss" if bid <= pos["stop"] else "Take-profit")
                continue
            if pos.get("status") == "pending":
                finalize_buy(pos)
                continue
            if pos.get("bracket_id"):
                o = get_order(pos["bracket_id"])
                st = o.get("status")
                if st == "FILLED":
                    px = f(o.get("average_filled_price"))
                    record_trade(pos, px, f(o.get("filled_value")) - f(o.get("total_fees")), f(o.get("total_fees")),
                                 "Take-profit" if px >= pos["tp"] * 0.995 else "Stop-loss")
                elif st in ("CANCELLED", "EXPIRED", "FAILED"):
                    pos["bracket_id"] = None
                    pos["warning"] = "The stop-loss order was cancelled on Coinbase, so this position is unprotected. Sell now, or press Protect again."
                    save_state()
            elif time.time() - pos.get("protect_tried", 0) > 30 and not pos.get("warning", "").startswith("The stop-loss order was cancelled"):
                protect(pos)  # retry a bracket that failed to place
        except Exception as e:  # keep the app running if one call fails
            pos["sync_error"] = str(e)[:200]


def check_buy(pid, usd, stop_pct, tp_pct, paper):
    if pid not in tradable():
        return "That coin can't be bought on Coinbase right now."
    if pid in STATE["positions"]:
        return "You already have a position in this coin. Close it first."
    if not (0.003 <= stop_pct <= 0.2):
        return "Stop-loss must be between 0.3% and 20%."
    if not (0.005 <= tp_pct <= 0.5):
        return "Take-profit must be between 0.5% and 50%."
    if usd <= 0 or usd > MAX_ORDER_USD:
        return f"Order size must be above $0 and at most ${MAX_ORDER_USD:,.2f} (MAX_ORDER_USD in .env)."
    if usd < f(product(pid).get("quote_min_size"), 1):
        return "Order is below Coinbase's minimum for this coin."
    if realized_today(paper) <= -DAILY_LOSS_LIMIT_USD:
        return f"Daily loss limit of ${DAILY_LOSS_LIMIT_USD:,.2f} reached. Trading reopens tomorrow."
    return None


# ---------------------------------------------------------------- login (password + authenticator code)

def hash_password(pw, salt=None):
    salt = salt or secrets.token_hex(16)
    h = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=2 ** 14, r=8, p=1).hex()
    return f"scrypt${salt}${h}"


def check_password(pw, stored):
    try:
        _, salt, h = stored.strip().split("$")
        return hmac.compare_digest(hash_password(pw, salt).split("$")[2], h)
    except ValueError:
        return False


def totp(secret, step):
    key = base64.b32decode(secret.strip().upper() + "=" * (-len(secret.strip()) % 8))
    mac = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    o = mac[-1] & 15
    return f"{(struct.unpack('>I', mac[o:o + 4])[0] & 0x7FFFFFFF) % 1000000:06d}"


LOGIN = {"fails": 0, "locked_until": 0.0, "last_step": 0}


def check_code(code):
    secret = os.getenv("TOTP_SECRET", "")
    step = int(time.time() // 30)
    for s in (step - 1, step, step + 1):
        if s > LOGIN["last_step"] and hmac.compare_digest(totp(secret, s), code.strip()):
            LOGIN["last_step"] = s  # a code can't be reused
            return True
    return False


PUBLIC_PATHS = ("/login", "/healthz", "/manifest.webmanifest", "/icon-180.png", "/icon-512.png")

LOGIN_HTML = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>Sign in · Daytrade</title><meta name="apple-mobile-web-app-capable" content="yes"><meta name="apple-mobile-web-app-title" content="Daytrade">
<link rel="apple-touch-icon" href="/icon-180.png"><link rel="manifest" href="/manifest.webmanifest">
<style>:root{color-scheme:light dark;--bg:light-dark(#f2f2f7,#000);--card:light-dark(#fff,#1c1c1e);--ink2:light-dark(rgba(60,60,67,.62),rgba(235,235,245,.62));--sep:light-dark(rgba(60,60,67,.16),rgba(84,84,88,.55))}
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;padding:24px 16px;background:var(--bg);font:17px/1.35 -apple-system,BlinkMacSystemFont,"SF Pro Text",system-ui,sans-serif;-webkit-font-smoothing:antialiased}
form{width:min(380px,100%);text-align:center}.logo{width:76px;height:76px;border-radius:18px;margin:0 auto 18px;display:block}
h1{font:700 28px/1.1 -apple-system,BlinkMacSystemFont,"SF Pro Display",system-ui,sans-serif;margin:0 0 6px}p.s{color:var(--ink2);margin:0 0 24px;font-size:15px}
.g{background:var(--card);border-radius:12px;overflow:hidden;text-align:left}.g label{display:block;padding:0 16px;position:relative}.g label+label::before{content:"";position:absolute;top:0;left:16px;right:0;border-top:.5px solid var(--sep)}
input{font:inherit;width:100%;min-height:50px;border:0;background:transparent;color:inherit;outline:none}
button{margin-top:22px;width:100%;min-height:52px;border:0;border-radius:14px;background:light-dark(#007aff,#0a84ff);color:#fff;font:600 17px -apple-system,BlinkMacSystemFont,system-ui,sans-serif;cursor:pointer}
p.e{color:light-dark(#d92d20,#ff453a);font-weight:600;margin:16px 0 0;font-size:15px}</style></head>
<body><form method="post" action="/login"><img class="logo" src="/icon-180.png" alt=""><h1>Daytrade</h1><p class="s">Sign in to your trading desk</p>
<div class="g"><label><input name="password" type="password" placeholder="Password" autocomplete="current-password" required autofocus aria-label="Password"></label>
<label><input name="code" inputmode="numeric" placeholder="6-digit code from your authenticator" autocomplete="one-time-code" pattern="[0-9]{6}" maxlength="6" required aria-label="6-digit code"></label></div>
<button>Sign in</button>__MSG__</form></body></html>"""


# ---------------------------------------------------------------- web app

app = Flask(__name__, static_folder=None)
if AUTH:
    if not (os.getenv("SESSION_SECRET") and os.getenv("LOGIN_PASSWORD_HASH") and os.getenv("TOTP_SECRET")):
        raise SystemExit("AUTH=on needs SESSION_SECRET, LOGIN_PASSWORD_HASH and TOTP_SECRET (deploy.sh creates them).")
    app.config.update(SECRET_KEY=os.environ["SESSION_SECRET"], SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Strict",
                      SESSION_COOKIE_SECURE=CLOUD, PERMANENT_SESSION_LIFETIME=timedelta(hours=12))


@app.before_request
def guard():
    if AUTH:
        if request.path in PUBLIC_PATHS:
            return None
        if not session.get("ok"):
            if request.path.startswith("/api/") or request.method == "POST":
                abort(401)
            return redirect("/login")
        if request.method == "POST" and not hmac.compare_digest(request.headers.get("X-Token", ""), session.get("csrf", "")):
            abort(403)
        return None
    host = request.host.split(":")[0]
    if host not in ("127.0.0.1", "localhost"):
        abort(403)
    if request.method == "POST":
        origin = request.headers.get("Origin", "")
        if request.headers.get("X-Token") != TOKEN or (origin and not origin.startswith(("http://127.0.0.1", "http://localhost"))):
            abort(403)


@app.after_request
def headers(resp):
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Content-Security-Policy"] = "default-src 'self'; img-src 'self' data:; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'"
    resp.headers.setdefault("Cache-Control", "no-store")
    if CLOUD:
        resp.headers["Strict-Transport-Security"] = "max-age=31536000"
    return resp


@app.get("/healthz")
def healthz():
    return "ok"


@app.get("/manifest.webmanifest")
def manifest():
    return jsonify(name="Daytrade", short_name="Daytrade", start_url="/", display="standalone", background_color="#f2f2f7",
                   theme_color="#f2f2f7", icons=[{"src": "/icon-180.png", "sizes": "180x180", "type": "image/png"},
                                                 {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"}])


@app.get("/icon-<int:size>.png")
def icon(size):
    path = HERE / "static" / f"icon-{size}.png"
    if size not in (180, 512) or not path.exists():
        abort(404)
    return Response(path.read_bytes(), mimetype="image/png", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/login")
def login_page():
    return LOGIN_HTML.replace("__MSG__", "")


@app.post("/login")
def login():
    with LOCK:
        if time.time() < LOGIN["locked_until"]:
            return LOGIN_HTML.replace("__MSG__", '<p class="e">Too many failed attempts. Try again in 15 minutes.</p>'), 429
        ok_pw = check_password(request.form.get("password", ""), os.getenv("LOGIN_PASSWORD_HASH", ""))
        ok = check_code(request.form.get("code", "")) and ok_pw
        if not ok:
            LOGIN["fails"] += 1
            if LOGIN["fails"] >= 5:
                LOGIN["fails"], LOGIN["locked_until"] = 0, time.time() + 900
            time.sleep(1)
            return LOGIN_HTML.replace("__MSG__", '<p class="e">Wrong password or code.</p>'), 401
        LOGIN["fails"] = 0
    session.clear()
    session.permanent = True
    session.update(ok=True, csrf=secrets.token_urlsafe(24))
    return redirect("/")


@app.post("/logout")
def logout():
    session.clear()
    return jsonify(ok=True)


@app.get("/trades.csv")
def trades_csv():
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=TRADE_FIELDS, extrasaction="ignore")
    w.writeheader()
    for t in store.all_trades():
        w.writerow(t)
    return Response(buf.getvalue(), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=trades.csv"})


@app.errorhandler(Exception)
def oops(e):
    code = getattr(e, "code", 500)
    if not isinstance(code, int):
        code = 500
    msg = str(e)
    if hasattr(e, "response") and getattr(e, "response", None) is not None:
        try:
            msg = e.response.json().get("message") or e.response.text[:300]
        except Exception:
            msg = e.response.text[:300]
    return jsonify(error=msg[:400]), code


@app.get("/")
def index():
    html = (HERE / "static" / "index.html").read_text()
    return html.replace("__TOKEN__", session["csrf"] if AUTH else TOKEN).replace("__AUTH__", "on" if AUTH else "off")


@app.get("/api/status")
def status():
    with LOCK:
        q = quotes(request.args.get("also"))
        sync_positions(q)
        fee = taker_fee()
        bal = balances()
        positions = []
        for pos in STATE["positions"].values():
            p = dict(pos)
            bid = q.get(pos["product"], {}).get("bid", 0)
            if pos.get("status") != "pending" and bid:
                p["unrealized"] = round(pos["size"] * bid * (1 - fee) - pos["cost"], 2)
            positions.append(p)
        paper = not LIVE
        return jsonify(mode="demo" if DEMO else ("live" if LIVE else "paper"), quotes=q, balances=bal, fee_tier=fee_tier(), taker_fee=fee,
                       positions=positions, trades=STATE["trades"][:50], products=visible(request.args.get("also")),
                       market={m["id"]: m for m in market()}, holdings=holdings(bal),
                       limits={"max_order_usd": MAX_ORDER_USD, "daily_loss_limit_usd": DAILY_LOSS_LIMIT_USD},
                       realized_today=round(realized_today(paper), 2), time=now_str(), key_upload=KEY_UPLOAD)


KEY_UPLOAD = env_bool("KEY_UPLOAD")  # deploy.sh turns this on: lets you add your Coinbase key from the Account tab
KEY_SECRET = os.getenv("KEY_SECRET", "coinbase-key")


def http_json(url, headers, body=None):
    import urllib.request

    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers=headers, method="GET" if data is None else "POST")
    with urllib.request.urlopen(req, timeout=10) as r:
        raw = r.read().decode()
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def gcp_post(url, body):
    """POST to a Google API as this Cloud Run service's own service account (token from the metadata server)."""
    meta, mh = "http://metadata.google.internal/computeMetadata/v1/", {"Metadata-Flavor": "Google"}
    tok = http_json(meta + "instance/service-accounts/default/token", mh)["access_token"]
    project = os.getenv("GOOGLE_CLOUD_PROJECT") or str(http_json(meta + "project/project-id", mh))
    return http_json(url.format(project=project), {"Authorization": "Bearer " + tok, "Content-Type": "application/json"}, body)


def check_key(text):
    """Make sure an uploaded cdp_api_key.json is a real key with View + Trade and without Transfer. Returns (summary, error)."""
    try:
        k = json.loads(text)
        if not isinstance(k, dict) or not (k.get("name") or k.get("id")) or not k.get("privateKey"):
            raise ValueError
    except ValueError:
        return None, "That isn't a Coinbase API key file. Pick the cdp_api_key.json file Coinbase gave you."
    from coinbase.rest import RESTClient

    try:
        c = RESTClient(key_file=io.StringIO(text), timeout=10)
        perm = d(c.get_api_key_permissions())
    except Exception as e:
        msg = getattr(getattr(e, "response", None), "text", "") or str(e)
        return None, "Coinbase didn't accept this key (" + msg[:160] + "). Check it has View and Trade, and allows any IP address."
    if perm.get("can_transfer"):
        return None, "This key has Transfer turned on. For safety, make a new key with only View and Trade, and upload that one."
    if not perm.get("can_view") or not perm.get("can_trade"):
        return None, "This key needs both View and Trade permissions. Make a new key with those two turned on."
    usd = 0.0
    try:
        for a in d(c.get_accounts(limit=250)).get("accounts", []):
            if a.get("currency") == "USD":
                usd += f(a.get("available_balance", {}).get("value"))
    except Exception:
        pass
    return {"usd": round(usd, 2), "portfolio": perm.get("portfolio_type", "")}, None


@app.post("/api/coinbase-key")
def upload_key():
    if not KEY_UPLOAD:
        abort(404)
    text = ((request.get_json(force=True) or {}).get("key") or "").strip()
    if not text or len(text) > 8000:
        return jsonify(error="Pick the cdp_api_key.json file Coinbase gave you."), 400
    info, err = check_key(text)
    if err:
        return jsonify(error=err), 400
    gcp_post("https://secretmanager.googleapis.com/v1/projects/{project}/secrets/" + KEY_SECRET + ":addVersion",
        {"payload": {"data": base64.b64encode(text.encode()).decode()}})
    return jsonify(ok=True, **info)


@app.get("/api/candles")
def candles():
    pid = request.args.get("product", PRODUCTS[0])
    if pid not in visible(pid):
        abort(400)
    end = int(time.time())
    r = d(client.get_public_candles(product_id=pid, start=str(end - 180 * 60), end=str(end), granularity="ONE_MINUTE"))
    cs = [{"t": int(c["start"]), "o": f(c["open"]), "h": f(c["high"]), "l": f(c["low"]), "c": f(c["close"])} for c in r.get("candles", [])]
    return jsonify(sorted(cs, key=lambda c: c["t"]))


HISTORY = {"FIVE_MINUTE": (300, 14), "FIFTEEN_MINUTE": (900, 30), "ONE_HOUR": (3600, 90)}  # candle seconds, days of history


@app.get("/api/history")
def history():
    """Real Coinbase candles for the Strategy Lab: up to 90 days, fetched 300 at a time and cached for 10 minutes."""
    pid, gran = request.args.get("product", ""), request.args.get("granularity", "ONE_HOUR")
    if pid not in tradable() or gran not in HISTORY:
        abort(400)
    sec, days = HISTORY[gran]

    def get():
        end = int(time.time()) // sec * sec
        start, out, t = end - days * 86400, {}, end
        while t > start:
            s = max(start, t - 300 * sec)
            for c in d(client.get_public_candles(product_id=pid, start=str(s), end=str(t), granularity=gran)).get("candles", []):
                out[int(c["start"])] = {"t": int(c["start"]), "o": f(c["open"]), "h": f(c["high"]), "l": f(c["low"]), "c": f(c["close"])}
            t = s
        return sorted(out.values(), key=lambda c: c["t"])

    return jsonify(cached(f"h:{pid}:{gran}", 600, get))


def read_order_args():
    b = request.get_json(force=True) or {}
    return b.get("product", ""), round(f(b.get("usd")), 2), f(b.get("stop_pct")) / 100, f(b.get("tp_pct")) / 100


def thin_warning(pid):
    c = coin(pid)
    if TOP and not DEMO and c and c["vol24"] < MIN_VOLUME_USD:
        return [f"Thinly traded: only ${c['vol24']:,.0f} changed hands in 24 hours. The price can jump and your stop can fill far below its level."]
    return []


@app.get("/api/coins")
def coins():
    """Every Coinbase USD coin, for search and the Discover tab."""
    return jsonify(coins=all_coins(), min_volume=MIN_VOLUME_USD, top=TOP and not DEMO)


@app.post("/api/preview")
def preview():
    pid, usd, stop_pct, tp_pct = read_order_args()
    with LOCK:
        err = check_buy(pid, usd, stop_pct, tp_pct, not LIVE)
        if err:
            return jsonify(error=err), 400
        r = d(client.preview_market_order_buy(product_id=pid, quote_size=round_to(usd, product(pid)["quote_increment"])))
        if r.get("errs"):
            return jsonify(error="Coinbase says: " + ", ".join(map(str, r["errs"]))), 400
        ask = quotes(pid)[pid]["ask"]
        fee = f(r.get("commission_total"))
        size = f(r.get("base_size")) or (usd - fee) / ask
        stop, tp = ask * (1 - stop_pct), ask * (1 + tp_pct)
        loss = usd - size * stop * (1 - taker_fee())
        gain = size * tp * (1 - taker_fee()) - usd
        return jsonify(usd=usd, fee=fee, size=size, price=ask, stop=stop, tp=tp, max_loss=round(loss, 2), target_gain=round(gain, 2),
                       breakeven=round(usd / (size * (1 - taker_fee())), 2), live=LIVE, warnings=(r.get("warning") or []) + thin_warning(pid))


@app.post("/api/buy")
def buy():
    pid, usd, stop_pct, tp_pct = read_order_args()
    with LOCK:
        paper = not LIVE
        err = check_buy(pid, usd, stop_pct, tp_pct, paper)
        if err:
            return jsonify(error=err), 400
        pos = {"product": pid, "paper": paper, "opened": now_str(), "stop_pct": stop_pct, "tp_pct": tp_pct}
        if paper:
            ask = quotes(pid)[pid]["ask"]
            fee = usd * taker_fee()
            pos.update(size=(usd - fee) / ask, entry=ask, cost=usd, fees=fee, status="open", stop=ask * (1 - stop_pct), tp=ask * (1 + tp_pct))
            STATE["positions"][pid] = pos
            save_state()
            return jsonify(ok=True, position=pos)
        if usd > balances().get(pid.split("-")[1], 0):
            return jsonify(error="Not enough cash in your Coinbase account for this order."), 400
        r = d(client.market_order_buy(client_order_id=str(uuid.uuid4()), product_id=pid, quote_size=round_to(usd, product(pid)["quote_increment"])))
        if not r.get("success"):
            return jsonify(error=order_error(r)), 400
        pos.update(buy_id=r["success_response"]["order_id"], status="pending", size=0, entry=0, cost=usd, fees=0, stop=0, tp=0)
        STATE["positions"][pid] = pos
        save_state()
        wait_order(pos["buy_id"])
        finalize_buy(pos)
        return jsonify(ok=True, position=STATE["positions"].get(pid))


@app.post("/api/protect")
def protect_again():
    pid = (request.get_json(force=True) or {}).get("product")
    with LOCK:
        pos = STATE["positions"].get(pid)
        if not pos or pos["paper"] or pos.get("status") != "open" or pos.get("bracket_id"):
            return jsonify(error="Nothing to protect."), 400
        pos.pop("warning", None)
        protect(pos)
        return jsonify(ok=not pos.get("warning"), error=pos.get("warning"))


@app.post("/api/close")
def close():
    pid = (request.get_json(force=True) or {}).get("product")
    with LOCK:
        pos = STATE["positions"].get(pid)
        if not pos:
            return jsonify(error="No open position in that coin."), 400
        if pos.get("status") == "pending":
            return jsonify(error="The buy hasn't confirmed yet. Try again in a few seconds."), 400
        if pos["paper"]:
            bid = quotes(pid)[pid]["bid"]
            value = pos["size"] * bid
            fee = value * taker_fee()
            return jsonify(ok=True, trade=record_trade(pos, bid, value - fee, fee, "Manual"))
        if pos.get("bracket_id"):
            o = get_order(pos["bracket_id"])
            if o.get("status") == "FILLED":
                sync_positions(quotes())
                return jsonify(ok=True, note="Your stop or target had already filled.")
            client.cancel_orders(order_ids=[pos["bracket_id"]])
            o = wait_order(pos["bracket_id"], 5)
            if o.get("status") == "FILLED":
                sync_positions(quotes())
                return jsonify(ok=True, note="Your stop or target filled just before the cancel.")
            if o.get("status") != "CANCELLED":
                return jsonify(error="Couldn't cancel the stop-loss order on Coinbase, so nothing was sold. Try again."), 502
            pos["bracket_id"] = None
            save_state()
        p = product(pid)
        held = balances().get(pid.split("-")[0], 0)
        size = floor_to(min(pos["size"], held), p["base_increment"])
        if f(size) <= 0:
            return jsonify(error="No coins available to sell. Check your Coinbase account."), 400
        r = d(client.market_order_sell(client_order_id=str(uuid.uuid4()), product_id=pid, base_size=size))
        if not r.get("success"):
            pos["warning"] = "Sell failed: " + order_error(r) + ". The position is unprotected. Press Protect or sell on Coinbase."
            save_state()
            return jsonify(error=pos["warning"]), 400
        o = wait_order(r["success_response"]["order_id"])
        fees = f(o.get("total_fees"))
        t = record_trade(pos, f(o.get("average_filled_price")), f(o.get("filled_value")) - fees, fees, "Manual")
        return jsonify(ok=True, trade=t)


if __name__ == "__main__":
    mode = "DEMO (simulated exchange)" if DEMO else ("LIVE - REAL MONEY" if LIVE else "PAPER (real prices, no real orders)")
    print(f"\n  Crypto day-trade desk, {mode}\n  Open http://127.0.0.1:{PORT} in your browser. Press Ctrl+C to stop.\n")
    app.run(host="127.0.0.1", port=PORT, debug=False, threaded=True)
