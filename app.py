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
MIN_VOLUME_USD = env_float("MIN_VOLUME_USD", 1_000_000)  # skip thinly traded coins: wide spreads eat small trades
STABLES = {"USDT", "USDC", "DAI", "PYUSD", "EURC", "GUSD", "USDS", "FDUSD", "TUSD", "PAX", "RLUSD", "USD1", "EUR", "GBP"}
PORT = int(os.getenv("PORT", "8787"))
STATE_FILE = HERE / ("state-demo.json" if DEMO else "state.json")
TRADES_CSV = HERE / ("trades-demo.csv" if DEMO else "trades.csv")
BOT_FILE = HERE / ("bot-demo.json" if DEMO else "bot.json")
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
        for o in self.orders.values():  # resting brackets and limit buys
            if o["status"] != "OPEN":
                continue
            px = self.px[o["product_id"]]
            if o["side"] == "BUY" and px < o["limit"]:
                self._fill_buy(o, o["limit"])
            elif o["side"] == "SELL" and (px >= o["tp"] or px <= o["sl"]):
                self._fill_sell(o, px)

    def _fill_buy(self, o, px):
        size = float(o["size"])
        value = size * px
        fee = value * 0.004
        if value + fee > self.bal["USD"]:
            o["status"] = "CANCELLED"
            return
        base = o["product_id"].split("-")[0]
        self.bal["USD"] -= value + fee
        self.bal[base] = self.bal.get(base, 0) + size
        o.update(status="FILLED", filled_size=str(size), average_filled_price=str(px), filled_value=str(value), total_fees=str(fee))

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
        step = {"ONE_MINUTE": 60, "FIVE_MINUTE": 300, "FIFTEEN_MINUTE": 900, "THIRTY_MINUTE": 1800, "ONE_HOUR": 3600, "TWO_HOUR": 7200,
                "SIX_HOUR": 21600, "ONE_DAY": 86400}.get(granularity, 60)
        n = max(1, min(350, (int(end) - int(start)) // step))
        k = math.sqrt(step / 60)
        r, p, out = random.Random(product_id + str(int(end) // 3600)), self.px[product_id], []
        for i in range(n):  # walk backwards from the current price
            c = p
            o = c / math.exp(r.gauss(0, 0.002 * k))
            out.append({"start": str(int(end) - step * (i + 1)), "open": str(o), "close": str(c), "high": str(max(o, c) * (1 + abs(r.gauss(0, 0.0008 * k)))), "low": str(min(o, c) * (1 - abs(r.gauss(0, 0.0008 * k)))), "volume": str(abs(r.gauss(10, 4)) * step / 60)})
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

    def limit_order_gtc_buy(self, client_order_id, product_id, base_size, limit_price, post_only=False):
        self._tick()
        if post_only and float(limit_price) >= self.px[product_id] * 1.0001:
            return {"success": False, "error_response": {"message": "Post-only order would cross the book"}}
        oid = self._new(product_id=product_id, side="BUY", size=base_size, limit=float(limit_price))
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

TRADE_FIELDS = ["opened", "closed", "product", "size", "entry", "exit", "cost", "proceeds", "fees", "pnl", "reason", "paper", "bot"]
EXPORT_FIELDS = TRADE_FIELDS + ["source", "rule"]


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
        fields = EXPORT_FIELDS
        if not new:  # keep an older file's columns so its rows stay lined up
            with TRADES_CSV.open(newline="") as fh:
                fields = next(csv.reader(fh), None) or TRADE_FIELDS
        with TRADES_CSV.open("a", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
            if new:
                w.writeheader()
            w.writerow(t)

    def load_bot(self):
        try:
            return json.loads(BOT_FILE.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def save_bot(self, bot):
        tmp = BOT_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(bot, indent=2))
        tmp.replace(BOT_FILE)

    def load_doc(self, name):
        try:
            return json.loads((HERE / f"{name}{'-demo' if DEMO else ''}.json").read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def save_doc(self, name, obj):
        f = HERE / f"{name}{'-demo' if DEMO else ''}.json"
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(obj, indent=1))
        tmp.replace(f)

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

    def load_bot(self):
        doc = self.db.collection("desk").document(self.pre + "bot").get()
        return json.loads(doc.to_dict()["json"]) if doc.exists else {}

    def save_bot(self, bot):
        self.db.collection("desk").document(self.pre + "bot").set({"json": json.dumps(bot), "updated": now_str()})

    def load_doc(self, name):
        doc = self.db.collection("desk").document(self.pre + name).get()
        return json.loads(doc.to_dict()["json"]) if doc.exists else {}

    def save_doc(self, name, obj):
        self.db.collection("desk").document(self.pre + name).set({"json": json.dumps(obj), "updated": now_str()})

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
         "pnl": round(pnl, 2), "reason": reason, "paper": pos["paper"], "bot": bool(pos.get("bot")),
         "source": pos.get("source") or ("Auto-trader" if pos.get("bot") else "Manual"), "rule": pos.get("rule") or ""}
    STATE["trades"].insert(0, t)
    del STATE["trades"][500:]
    STATE["positions"].pop(pos["product"], None)
    store.add_trade(t)
    save_state()
    coin = t["product"].replace("-USD", "")
    notify(f"{coin} sold: {'+' if pnl >= 0 else '−'}${abs(pnl):,.2f}",
           f"{reason}. {t['source']} trade{' (practice money)' if t['paper'] else ''}: bought for ${t['cost']:,.2f}, sold for ${t['proceeds']:,.2f} after fees.")
    return t


NOTIFY = None  # set by alerts.py


def notify(title, body):
    """Send a trade notification to the user's devices (if alerts are set up). Never lets a failure stop trading."""
    try:
        if NOTIFY:
            NOTIFY(title, body)
    except Exception:
        pass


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


def maker_fee():
    def get():
        try:
            return f(d(client.get_transaction_summary()).get("fee_tier", {}).get("maker_fee_rate"), 0.004)
        except Exception:
            return 0.004
    return cached("mfee", 600, get)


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
        if pos.get("bot"):
            bot_log(pos["product"], "skip", f"Limit buy at {pos.get('limit', 0):,.6g} didn't fill in time, so it was cancelled. No money was spent.")
        return
    entry = f(o.get("average_filled_price"))
    fees = f(o.get("total_fees"))
    pos.update(size=size, entry=entry, cost=f(o.get("filled_value")) + fees, fees=fees, status="open",
               stop=entry * (1 - pos["stop_pct"]), tp=entry * (1 + pos["tp_pct"]))
    save_state()
    protect(pos)
    if pos.get("bot"):
        notify(f"{pos['product'].replace('-USD', '')} bought", f"{pos.get('source', 'Auto-trader')}: limit buy filled at {entry:,.6g}"
               f"{' (practice money)' if pos['paper'] else ''}. Stop {pos['stop']:,.6g}, target {pos['tp']:,.6g}.")


def sync_positions(q):
    """Pick up fills that happened on Coinbase: buys confirming, brackets hitting stop or target."""
    for pos in list(STATE["positions"].values()):
        try:
            if pos["paper"]:
                if pos.get("status") == "pending":
                    paper_limit_check(pos, q)
                    continue
                bid = q.get(pos["product"], {}).get("bid")
                if bid and bid <= pos["stop"]:
                    value = pos["size"] * bid
                    fee = value * taker_fee()
                    record_trade(pos, bid, value - fee, fee, "Stop-loss")
                elif bid and bid >= pos["tp"]:  # the take-profit is a resting limit order, so it pays the lower maker fee
                    value = pos["size"] * pos["tp"]
                    fee = value * maker_fee()
                    record_trade(pos, pos["tp"], value - fee, fee, "Take-profit")
                continue
            if pos.get("status") == "pending":
                if pos.get("order") == "limit" and time.time() > pos.get("expires", 0) and not pos.get("cancel_sent"):
                    client.cancel_orders(order_ids=[pos["buy_id"]])
                    pos["cancel_sent"] = True
                    save_state()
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


def paper_fill(pos, price, fee_rate):
    usd = pos["cost"]
    fee = usd * fee_rate
    pos.update(size=(usd - fee) / price, entry=price, fees=fee, status="open", stop=price * (1 - pos["stop_pct"]), tp=price * (1 + pos["tp_pct"]))


def paper_limit_check(pos, q):
    """A paper limit buy fills once the market trades below its price (1-minute lows since it was placed), else expires."""
    pid, now_t = pos["product"], time.time()
    ask = q.get(pid, {}).get("ask") or 0
    filled = 0 < ask < pos["limit"]
    if not filled and now_t - pos.get("checked", 0) >= 20:
        pos["checked"] = now_t
        try:
            raw = d(client.get_public_candles(product_id=pid, start=str(int(pos["placed"])), end=str(int(now_t)), granularity="ONE_MINUTE")).get("candles", [])
            filled = any(int(c["start"]) >= pos["placed"] and f(c["low"]) < pos["limit"] for c in raw)
        except Exception:
            pass
    if filled:
        paper_fill(pos, pos["limit"], maker_fee())
        save_state()
        if pos.get("bot"):
            bot_log(pid, "buy", f"Limit buy filled at {pos['entry']:,.6g} (paper). Stop {pos['stop']:,.6g}, target {pos['tp']:,.6g}.")
    elif now_t > pos["expires"]:
        STATE["positions"].pop(pid, None)
        save_state()
        if pos.get("bot"):
            bot_log(pid, "skip", f"Limit buy at {pos['limit']:,.6g} didn't fill in time, so it was cancelled. No money was spent.")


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


PUBLIC_PATHS = ("/login", "/health", "/healthz", "/manifest.webmanifest", "/icon-180.png", "/icon-512.png", "/inter.woff2", "/bot/tick", "/alerts/tick", "/sw.js")  # /bot/tick checks its own key

LOGIN_HTML = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>Sign in · Daytrade</title><meta name="apple-mobile-web-app-capable" content="yes"><meta name="apple-mobile-web-app-title" content="Daytrade">
<link rel="apple-touch-icon" href="/icon-180.png"><link rel="manifest" href="/manifest.webmanifest">
<style>@font-face{font-family:Inter;font-weight:400 700;font-display:swap;src:url(/inter.woff2) format("woff2")}
:root{color-scheme:light dark;--bg:light-dark(#f4f5f7,#0a0c10);--card:light-dark(#fff,#12151b);--line:light-dark(#e4e7ec,rgba(255,255,255,.08));--ink2:light-dark(#5b6472,rgba(233,236,241,.6));--blue:light-dark(#2563eb,#3d7bfd)}
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;padding:24px 16px;background:var(--bg);color:light-dark(#0f1419,#e9ecf1);font:15px/1.45 Inter,-apple-system,BlinkMacSystemFont,"Segoe UI",system-ui,sans-serif;-webkit-font-smoothing:antialiased}
form{width:min(380px,100%);background:var(--card);border:1px solid var(--line);border-radius:16px;padding:32px 28px;box-shadow:0 10px 40px light-dark(rgba(16,24,40,.08),rgba(0,0,0,.4))}.logo{width:52px;height:52px;border-radius:13px;margin:0 0 18px;display:block}
h1{font-size:22px;font-weight:700;letter-spacing:-.02em;margin:0 0 4px}p.s{color:var(--ink2);margin:0 0 22px;font-size:14px}
.g label{display:block;margin-bottom:10px}
input{font:inherit;width:100%;min-height:46px;border:1px solid var(--line);border-radius:10px;padding:0 14px;background:light-dark(#f8f9fb,#0d1015);color:inherit;outline:none}input:focus{border-color:var(--blue);box-shadow:0 0 0 3px light-dark(rgba(37,99,235,.15),rgba(61,123,253,.25))}
button{margin-top:8px;width:100%;min-height:46px;border:0;border-radius:10px;background:var(--blue);color:#fff;font:600 15px Inter,system-ui,sans-serif;cursor:pointer}button:hover{filter:brightness(1.08)}
p.e{color:light-dark(#dc2626,#f87171);font-weight:600;margin:14px 0 0;font-size:14px}</style></head>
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
    if request.path in ("/bot/tick", "/alerts/tick"):  # the scheduler: checked against BOT_KEY in the route itself
        return None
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


@app.get("/health")
@app.get("/healthz")  # Cloud Run reserves paths ending in "z", so use /health there
def healthz():
    return "ok"


@app.get("/manifest.webmanifest")
def manifest():
    return jsonify(name="Daytrade", short_name="Daytrade", start_url="/", display="standalone", background_color="#0a0c10",
                   theme_color="#0a0c10", icons=[{"src": "/icon-180.png", "sizes": "180x180", "type": "image/png"},
                                                 {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"}])


@app.get("/inter.woff2")
def font():
    """Inter (SIL Open Font License), served from this site so the page needs no outside font service."""
    return Response((HERE / "static" / "inter.woff2").read_bytes(), mimetype="font/woff2", headers={"Cache-Control": "public, max-age=2592000"})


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
    w = csv.DictWriter(buf, fieldnames=EXPORT_FIELDS, extrasaction="ignore")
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
        try:
            ALERTS["check"](q)  # price alerts on coins already priced for this page
        except Exception:
            pass
        return jsonify(mode="demo" if DEMO else ("live" if LIVE else "paper"), alert_seq=ALERTS["seq"](), quotes=q, balances=bal, fee_tier=fee_tier(), taker_fee=fee, maker_fee=maker_fee(),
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
    return gcp_call(url, body)


def gcp_call(url, body=None):
    """GET (no body) or POST to a Google API as this Cloud Run service's own service account (token from the metadata server)."""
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
    try:
        r = d(client.get_public_candles(product_id=pid, start=str(end - 180 * 60), end=str(end), granularity="ONE_MINUTE"))
    except Exception:  # usually Coinbase limiting how fast the page loads many small charts at once; the page tries again
        return jsonify(error="Coinbase is busy; the chart will load on the next refresh."), 503
    cs = [candle(c) for c in r.get("candles", [])]
    return jsonify(sorted(cs, key=lambda c: c["t"]))


HISTORY = {"ONE_MINUTE": 60, "FIVE_MINUTE": 300, "FIFTEEN_MINUTE": 900, "THIRTY_MINUTE": 1800, "ONE_HOUR": 3600, "TWO_HOUR": 7200,
           "SIX_HOUR": 21600, "ONE_DAY": 86400}  # candle sizes Coinbase offers, in seconds
HISTORY_DAYS = {"ONE_MINUTE": 7, "FIVE_MINUTE": 14, "FIFTEEN_MINUTE": 30, "THIRTY_MINUTE": 60, "ONE_HOUR": 90, "TWO_HOUR": 180,
                "SIX_HOUR": 365, "ONE_DAY": 300}  # default history when the page doesn't ask for a length
MAX_HISTORY_CANDLES = 60000  # e.g. 5 years of 1-hour candles is 43,800; more than this would make the page slow


@app.get("/api/history")
def history():
    """Real Coinbase candles for the Strategy Lab: any coin, any candle size, up to 5 years. Cached for 10 minutes."""
    pid, gran = request.args.get("product", ""), request.args.get("granularity", "ONE_HOUR")
    if pid not in tradable() or gran not in HISTORY:
        abort(400)
    days = int(min(1830, max(1, f(request.args.get("days"), HISTORY_DAYS[gran]))))
    if days * 86400 // HISTORY[gran] > MAX_HISTORY_CANDLES:
        most = MAX_HISTORY_CANDLES * HISTORY[gran] // 86400
        return jsonify(error=f"That's more than {MAX_HISTORY_CANDLES:,} candles. With these candles, test at most {most:,} days, "
                             "or pick bigger candles for a longer period."), 400
    try:
        return jsonify(history_candles(pid, gran, days))
    except Exception as e:
        return jsonify(error="Coinbase didn't send the price history (" + str(e)[:120] + "). Try again in a minute."), 502


def candle(c):
    return {"t": int(c["start"]), "o": f(c["open"]), "h": f(c["high"]), "l": f(c["low"]), "c": f(c["close"]), "v": f(c.get("volume"))}


CHART_MAX_CANDLES = 3000  # more than this makes the chart slow to draw


@app.get("/api/chart")
def chart():
    """Candles for the Trade chart over any period from 10 minutes to 5 years. With granularity=auto it picks the smallest
    candle size that keeps the chart under about 400 candles."""
    pid = request.args.get("product", "")
    if pid not in tradable():
        abort(400)
    minutes = int(min(1830 * 1440, max(10, f(request.args.get("minutes"), 60))))
    gran = request.args.get("granularity", "auto")
    if gran == "auto":
        gran = next((g for g, sec in HISTORY.items() if minutes * 60 / sec <= 400), "ONE_DAY")
    elif gran not in HISTORY:
        abort(400)
    sec = HISTORY[gran]
    if minutes * 60 // sec > CHART_MAX_CANDLES:
        most = CHART_MAX_CANDLES * sec // 60
        return jsonify(error=f"That's more than {CHART_MAX_CANDLES:,} candles. Pick bigger candles, or at most "
                             f"{most // 1440:,} days with these." if most >= 2880 else f"That's more than {CHART_MAX_CANDLES:,} candles. "
                             f"Pick bigger candles, or at most {most // 60:,} hours with these."), 400
    try:
        cs = history_candles(pid, gran, round((minutes * 60 + 2 * sec) / 86400, 4), ttl=min(600, max(30, sec)))
    except Exception as e:
        return jsonify(error="Coinbase didn't send the prices (" + str(e)[:100] + "). Try again in a minute."), 502
    since = time.time() - minutes * 60 - sec
    return jsonify(granularity=gran, seconds=sec, candles=[c for c in cs if c["t"] >= since])


def history_candles(pid, gran, days=None, ttl=600):
    """Completed and current candles, oldest first. Fetched 300 at a time (Coinbase's limit), 6 requests in parallel, going back
    until `days` or until the coin's first day on Coinbase."""
    import concurrent.futures as cf
    sec = HISTORY[gran]
    days = days or HISTORY_DAYS[gran]

    def chunk(s, t):
        for attempt in range(4):
            try:
                return d(client.get_public_candles(product_id=pid, start=str(s), end=str(t), granularity=gran)).get("candles", [])
            except Exception:
                if attempt == 3:
                    raise
                time.sleep(0.6 * (attempt + 1))  # Coinbase limits how fast public prices can be read

    def get():
        end = int(time.time()) // sec * sec
        start, out, t = end - int(days * 86400), {}, end
        with cf.ThreadPoolExecutor(6) as ex:
            while t > start:
                spans = []
                for _ in range(6):
                    if t <= start:
                        break
                    s = max(start, t - 300 * sec)
                    spans.append((s, t))
                    t = s
                got = list(ex.map(lambda st: chunk(*st), spans))
                for cs in got:
                    for c in cs:
                        out[int(c["start"])] = candle(c)
                if not any(got):  # before the coin was listed: nothing older exists
                    break
        return sorted(out.values(), key=lambda c: c["t"])

    return cached(f"h:{pid}:{gran}:{days}:{ttl}", ttl, get)


def read_order_args():
    b = request.get_json(force=True) or {}
    return b.get("product", ""), round(f(b.get("usd")), 2), f(b.get("stop_pct")) / 100, f(b.get("tp_pct")) / 100, b.get("kind") == "limit"


LIMIT_WAIT = 15 * 60  # a manual limit buy waits this long for the price, then is cancelled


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
    pid, usd, stop_pct, tp_pct, limit = read_order_args()
    with LOCK:
        err = check_buy(pid, usd, stop_pct, tp_pct, not LIVE)
        if err:
            return jsonify(error=err), 400
        q = quotes(pid)[pid]
        if limit:  # waits at today's best bid; pays the maker fee if it fills
            if LIVE and usd > balances().get(pid.split("-")[1], 0):
                return jsonify(error="Not enough cash in your Coinbase account for this order. Add money on Coinbase first."), 400
            px, mk, tk = q["bid"], maker_fee(), taker_fee()
            fee, size = usd * mk, usd * (1 - mk) / q["bid"]
            stop, tp = px * (1 - stop_pct), px * (1 + tp_pct)
            return jsonify(usd=usd, fee=fee, size=size, price=px, stop=stop, tp=tp, max_loss=round(usd - size * stop * (1 - tk), 2),
                           target_gain=round(size * tp * (1 - mk) - usd, 2), breakeven=usd / (size * (1 - mk)), live=LIVE, kind="limit",
                           fee_rate=mk, wait_min=LIMIT_WAIT // 60, warnings=thin_warning(pid))
        ask = q["ask"]
        if LIVE:  # Coinbase's own quote: exact fee, and it checks your balance
            r = d(client.preview_market_order_buy(product_id=pid, quote_size=round_to(usd, product(pid)["quote_increment"])))
            errs = [str(x) for x in r.get("errs") or []]
            if any("INSUFFICIENT_FUND" in x for x in errs):
                return jsonify(error="Not enough cash in your Coinbase account for this order. Add money on Coinbase first."), 400
            if errs:
                return jsonify(error="Coinbase says: " + ", ".join(errs)), 400
            fee = f(r.get("commission_total"))
            size = f(r.get("base_size")) or (usd - fee) / ask
        else:  # paper: same maths as a paper fill (Coinbase's preview would refuse an empty account)
            r, fee = {}, usd * taker_fee()
            size = (usd - fee) / ask
        stop, tp = ask * (1 - stop_pct), ask * (1 + tp_pct)
        loss = usd - size * stop * (1 - taker_fee())
        gain = size * tp * (1 - maker_fee()) - usd
        return jsonify(usd=usd, fee=fee, size=size, price=ask, stop=stop, tp=tp, max_loss=round(loss, 2), target_gain=round(gain, 2),
                       breakeven=usd / (size * (1 - taker_fee())), live=LIVE, kind="market", fee_rate=taker_fee(),
                       warnings=(r.get("warning") or []) + thin_warning(pid))


def open_position(pid, usd, stop_pct, tp_pct, bot=False, limit=False, wait_s=LIMIT_WAIT):
    """Buy, then protect with a stop-loss and take-profit. Returns (position, None) or (None, error). Hold LOCK.
    Market: fills now at the ask (taker fee). Limit: waits at the best bid for up to wait_s seconds (maker fee), then is cancelled."""
    paper = not LIVE
    err = check_buy(pid, usd, stop_pct, tp_pct, paper)
    if err:
        return None, err
    pos = {"product": pid, "paper": paper, "opened": now_str(), "opened_ts": time.time(), "stop_pct": stop_pct, "tp_pct": tp_pct, "bot": bot,
           "order": "limit" if limit else "market", "cost": usd}
    q = quotes(pid)[pid]
    if paper:
        if limit:
            pos.update(status="pending", limit=q["bid"], placed=time.time(), expires=time.time() + wait_s, size=0, entry=0, fees=0, stop=0, tp=0)
        else:
            paper_fill(pos, q["ask"], taker_fee())
        STATE["positions"][pid] = pos
        save_state()
        return pos, None
    if usd > balances().get(pid.split("-")[1], 0):
        return None, "Not enough cash in your Coinbase account for this order."
    if limit:
        p = product(pid)
        price = floor_to(q["bid"], p.get("price_increment") or p["quote_increment"])
        size = floor_to(usd / (1 + maker_fee()) / f(price), p["base_increment"])
        r = d(client.limit_order_gtc_buy(client_order_id=str(uuid.uuid4()), product_id=pid, base_size=size, limit_price=price, post_only=True))
        if not r.get("success"):
            return None, order_error(r)
        pos.update(buy_id=r["success_response"]["order_id"], status="pending", limit=f(price), placed=time.time(), expires=time.time() + wait_s,
                   size=0, entry=0, fees=0, stop=0, tp=0)
        STATE["positions"][pid] = pos
        save_state()
        return pos, None
    r = d(client.market_order_buy(client_order_id=str(uuid.uuid4()), product_id=pid, quote_size=round_to(usd, product(pid)["quote_increment"])))
    if not r.get("success"):
        return None, order_error(r)
    pos.update(buy_id=r["success_response"]["order_id"], status="pending", size=0, entry=0, cost=usd, fees=0, stop=0, tp=0)
    STATE["positions"][pid] = pos
    save_state()
    wait_order(pos["buy_id"])
    finalize_buy(pos)
    return STATE["positions"].get(pid), None


@app.post("/api/buy")
def buy():
    pid, usd, stop_pct, tp_pct, limit = read_order_args()
    with LOCK:
        pos, err = open_position(pid, usd, stop_pct, tp_pct, limit=limit)
        if err:
            return jsonify(error=err), 400
        return jsonify(ok=True, position=pos)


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


def close_position(pid, reason="Manual"):
    """Sell a position at market (cancelling its Coinbase stop first). Returns (result, None) or (None, (error, http code)). Hold LOCK."""
    pos = STATE["positions"].get(pid)
    if not pos:
        return None, ("No open position in that coin.", 400)
    if pos.get("status") == "pending":
        if pos.get("order") != "limit":
            return None, ("The buy hasn't confirmed yet. Try again in a few seconds.", 400)
        if pos["paper"]:
            STATE["positions"].pop(pid, None)
            save_state()
            return {"ok": True, "note": "Limit buy cancelled. No money was spent."}, None
        client.cancel_orders(order_ids=[pos["buy_id"]])
        pos["cancel_sent"] = True
        wait_order(pos["buy_id"], 5)
        finalize_buy(pos)
        if pid in STATE["positions"]:
            return {"ok": True, "note": "Part of the limit buy filled before the cancel. That part is now an open position with its stop-loss."}, None
        return {"ok": True, "note": "Limit buy cancelled. No money was spent."}, None
    if pos["paper"]:
        bid = quotes(pid)[pid]["bid"]
        value = pos["size"] * bid
        fee = value * taker_fee()
        return {"ok": True, "trade": record_trade(pos, bid, value - fee, fee, reason)}, None
    if pos.get("bracket_id"):
        o = get_order(pos["bracket_id"])
        if o.get("status") == "FILLED":
            sync_positions(quotes())
            return {"ok": True, "note": "Your stop or target had already filled."}, None
        client.cancel_orders(order_ids=[pos["bracket_id"]])
        o = wait_order(pos["bracket_id"], 5)
        if o.get("status") == "FILLED":
            sync_positions(quotes())
            return {"ok": True, "note": "Your stop or target filled just before the cancel."}, None
        if o.get("status") != "CANCELLED":
            return None, ("Couldn't cancel the stop-loss order on Coinbase, so nothing was sold. Try again.", 502)
        pos["bracket_id"] = None
        save_state()
    p = product(pid)
    held = balances().get(pid.split("-")[0], 0)
    size = floor_to(min(pos["size"], held), p["base_increment"])
    if f(size) <= 0:
        return None, ("No coins available to sell. Check your Coinbase account.", 400)
    r = d(client.market_order_sell(client_order_id=str(uuid.uuid4()), product_id=pid, base_size=size))
    if not r.get("success"):
        pos["warning"] = "Sell failed: " + order_error(r) + ". The position is unprotected. Press Protect or sell on Coinbase."
        save_state()
        return None, (pos["warning"], 400)
    o = wait_order(r["success_response"]["order_id"])
    fees = f(o.get("total_fees"))
    return {"ok": True, "trade": record_trade(pos, f(o.get("average_filled_price")), f(o.get("filled_value")) - fees, fees, reason)}, None


@app.post("/api/close")
def close():
    pid = (request.get_json(force=True) or {}).get("product")
    with LOCK:
        res, err = close_position(pid)
        if err:
            return jsonify(error=err[0]), err[1]
        return jsonify(res)


# ---------------------------------------------------------------- auto-trader
# A Cloud Scheduler job POSTs /bot/tick every few minutes. Each completed candle is looked at once per coin, with the same
# rules as the Lab: buy on the rule's entry signal (with a stop-loss and take-profit), sell on its exit signal.

BOT_LIVE = env_bool("BOT_LIVE")      # the bot only uses real money if this AND LIVE_TRADING are on
BOT_KEY = os.getenv("BOT_KEY", "")   # shared secret the scheduler sends in X-Bot-Key
BOT_GRANS = {"FIVE_MINUTE": 300, "FIFTEEN_MINUTE": 900, "THIRTY_MINUTE": 1800, "ONE_HOUR": 3600, "TWO_HOUR": 7200, "SIX_HOUR": 21600,
             "ONE_DAY": 86400}
BOT_RULES = ("ema", "rsi", "brk", "dip", "mom")
BOT_DEFAULTS = {"enabled": False, "rule": "ema", "ef": 9, "es": 21, "rp": 14, "rl": 30, "rh": 70, "bl": 30, "dip_x": 5, "mom_x": 2, "mom_h": 4,
                "granularity": "ONE_HOUR", "coins": ["BTC-USD", "ETH-USD", "SOL-USD"], "usd": 20, "stop_pct": 3, "tp_pct": 10, "hold_h": 0,
                "filt": 0, "fill": "market", "max_trades": 3, "max_open": 1, "loss_limit": 10, "pick": "list", "min_vol": 10000000, "scan_max": 60}
BOT_MIN_VOLS = (100000, 1000000, 10000000)
BOT = {"config": dict(BOT_DEFAULTS), "seen": {}, "log": [], "last_run": "", "stopped_day": "", "scanned": 0, "autopilot": {}}
BOT.update({k: v for k, v in store.load_bot().items() if k in BOT})
BOT["config"] = {**BOT_DEFAULTS, **BOT["config"]}


def bot_clean(c):
    """Clamp settings to safe ranges, whatever the browser sent."""
    out = dict(BOT["config"])
    num = lambda k, lo, hi, cast=float: cast(min(hi, max(lo, f(c.get(k, out[k]), out[k]))))
    out.update(rule=c.get("rule") if c.get("rule") in BOT_RULES else out["rule"],
               granularity=c.get("granularity") if c.get("granularity") in BOT_GRANS else out["granularity"],
               fill=c.get("fill") if c.get("fill") in ("market", "limit") else out["fill"],
               pick=c.get("pick") if c.get("pick") in ("list", "auto") else out["pick"],
               min_vol=int(f(c.get("min_vol", out["min_vol"]))) if int(f(c.get("min_vol", out["min_vol"]))) in BOT_MIN_VOLS else out["min_vol"],
               scan_max=num("scan_max", 5, 150, int),
               filt=int(f(c.get("filt", out["filt"]))) if int(f(c.get("filt", out["filt"]))) in (0, 20, 50) else out["filt"],
               dip_x=num("dip_x", 1, 30), mom_x=num("mom_x", 0.5, 30), mom_h=num("mom_h", 1, 48, int), hold_h=num("hold_h", 0, 168, int),
               ef=num("ef", 2, 200, int), es=num("es", 3, 400, int), rp=num("rp", 2, 100, int), rl=num("rl", 1, 50), rh=num("rh", 50, 99),
               bl=num("bl", 3, 400, int), usd=round(num("usd", 1, MAX_ORDER_USD), 2), stop_pct=num("stop_pct", 0.5, 20), tp_pct=num("tp_pct", 0.5, 50),
               max_trades=num("max_trades", 1, 20, int), max_open=num("max_open", 1, 5, int), loss_limit=round(num("loss_limit", 1, DAILY_LOSS_LIMIT_USD), 2))
    if out["ef"] >= out["es"]:
        out["ef"] = max(2, out["es"] - 1)
    if isinstance(c.get("coins"), list):
        ok = set(tradable())
        out["coins"] = [p for p in dict.fromkeys(c["coins"]) if p in ok][:10]
    if "enabled" in c:
        out["enabled"] = bool(c["enabled"])
    return out


def save_bot():
    store.save_bot(BOT)


def bot_log(coin, action, msg):
    BOT["log"].insert(0, {"t": now_str(), "coin": coin, "action": action, "msg": msg})
    del BOT["log"][150:]


def ema_py(a, n):
    k, out, e = 2 / (n + 1), [], a[0]
    for v in a:
        e = v * k + e * (1 - k)
        out.append(e)
    return out


def rsi_py(a, n):
    out, g, l = [50.0] * len(a), 0.0, 0.0
    for i in range(1, len(a)):
        dlt = a[i] - a[i - 1]
        up, dn = max(dlt, 0), max(-dlt, 0)
        if i <= n:
            g += up / n
            l += dn / n
        else:
            g = (g * (n - 1) + up) / n
            l = (l * (n - 1) + dn) / n
        if i >= n:
            out[i] = 100.0 if l == 0 else 100 - 100 / (1 + g / l)
    return out


def closed_candles(pid, gran):
    sec, end = BOT_GRANS[gran], int(time.time())
    raw = d(client.get_public_candles(product_id=pid, start=str(end - 300 * sec), end=str(end), granularity=gran)).get("candles", [])
    cs = sorted(({"t": int(c["start"]), "o": f(c["open"]), "h": f(c["high"]), "l": f(c["low"]), "c": f(c["close"])} for c in raw), key=lambda c: c["t"])
    return [c for c in cs if c["t"] + sec <= end]  # drop the candle that is still forming


def btc_trend(days):
    """(ok to buy?, why): Bitcoin's last completed daily close against its `days`-day average. Cached for 10 minutes."""
    def get():
        end = int(time.time())
        raw = d(client.get_public_candles(product_id="BTC-USD", start=str(end - 300 * 86400), end=str(end), granularity="ONE_DAY")).get("candles", [])
        cs = sorted(((int(x["start"]), f(x["close"])) for x in raw))
        return [c for t, c in cs if t + 86400 <= end]
    closes = cached("btcday", 600, get)
    if len(closes) < days + 2:
        return True, "Not enough Bitcoin history for the market filter, so it was skipped"
    avg = ema_py(closes, days)[-1]
    up = closes[-1] > avg
    return up, f"Bitcoin {closes[-1]:,.0f} is {'above' if up else 'below'} its {days}-day average of {avg:,.0f}"


def bot_signals(cs, c, gran="ONE_HOUR"):
    """(buy?, sell?, why) on the last completed candle, exactly as the Lab's backtest decides."""
    close = [x["c"] for x in cs]
    per_h = 3600 / BOT_GRANS[gran]
    n24, nm = max(1, round(24 * per_h)), max(1, round(c["mom_h"] * per_h))
    warm = {"ema": c["es"], "rsi": c["rp"] + 1, "brk": c["bl"] + 1, "dip": n24 + 1, "mom": nm + 1}[c["rule"]]
    if len(close) < warm + 2:
        return False, False, "Not enough price history yet."
    px = close[-1]
    if c["rule"] == "dip":
        hi = max(x["h"] for x in cs[-1 - n24:-1])
        drop = 1 - px / hi
        green = px > cs[-1]["o"]
        return drop >= c["dip_x"] / 100 and green, False, \
            f"Price {px:,.6g} is {drop * 100:.1f}% below the 24h high of {hi:,.6g} (buy at {c['dip_x']:g}% down on a green candle; last candle {'green' if green else 'red'})"
    if c["rule"] == "mom":
        back, top = close[-1 - nm], max(close[-1 - nm:-1])
        rise = px / back - 1
        return rise >= c["mom_x"] / 100 and px >= top, False, f"Price {px:,.6g} is {rise * 100:+.1f}% over {c['mom_h']}h (buy at +{c['mom_x']:g}% and a new high)"
    if c["rule"] == "ema":
        a, b = ema_py(close, c["ef"]), ema_py(close, c["es"])
        return a[-1] > b[-1] and a[-2] <= b[-2], a[-1] < b[-1], f"Price {px:,.6g}; fast EMA {'above' if a[-1] > b[-1] else 'below'} slow EMA"
    if c["rule"] == "rsi":
        r = rsi_py(close, c["rp"])[-1]
        return r < c["rl"], r > c["rh"], f"Price {px:,.6g}; RSI {r:.0f} (buy below {c['rl']:g}, sell above {c['rh']:g})"
    n, m = c["bl"], max(2, c["bl"] // 2)
    hi, lo = max(x["h"] for x in cs[-1 - n:-1]), min(x["l"] for x in cs[-1 - m:-1])
    return px > hi, px < lo, f"Price {px:,.6g}; breakout level {hi:,.6g}, exit below {lo:,.6g}"


def signal_score(cs, c, gran="ONE_HOUR"):
    """How strong the rule's buy signal is on the last candle, so the best of many coins can be bought first. Higher is stronger.
    Same ranking as tools/autopick.py."""
    close = [x["c"] for x in cs]
    per_h = 3600 / BOT_GRANS[gran]
    if c["rule"] == "rsi":
        return -rsi_py(close, c["rp"])[-1]  # most oversold first
    if c["rule"] == "dip":
        n = max(1, round(24 * per_h))
        return 1 - close[-1] / max(x["h"] for x in cs[-1 - n:-1])  # deepest drop first
    if c["rule"] == "mom":
        n = max(1, round(c["mom_h"] * per_h))
        return close[-1] / close[-1 - n] - 1  # biggest jump first
    if c["rule"] == "brk":
        return close[-1] / max(x["h"] for x in cs[-1 - c["bl"]:-1]) - 1
    return ema_py(close, c["ef"])[-1] / ema_py(close, c["es"])[-1] - 1


def fetch_many(pids, gran, workers=8):
    """Completed candles for many coins at once: {pid: candles}. Coins that fail are left out."""
    import concurrent.futures as cf
    out = {}
    with cf.ThreadPoolExecutor(workers) as ex:
        futs = {ex.submit(closed_candles, p, gran): p for p in pids}
        for fu in cf.as_completed(futs):
            try:
                out[futs[fu]] = fu.result()
            except Exception:
                pass
    return out


def scan_coins(c, gran, min_vol, limit, skip=()):
    """Every coin trading at least min_vol a day (most traded first, up to `limit`), checked against the rule on its last
    completed candle. Returns (number scanned, [(score, pid, why), ...] strongest buy signal first)."""
    pids = [x["id"] for x in all_coins() if x["vol24"] >= min_vol and x["id"] not in skip][:limit]
    hits = []
    for pid, cs in fetch_many(pids, gran).items():
        try:
            buy, _, why = bot_signals(cs, c, gran)
            if buy:
                hits.append((signal_score(cs, c, gran), pid, why))
        except Exception:
            pass
    hits.sort(key=lambda h: -h[0])
    return len(pids), hits


GRAN_SHORT = {"ONE_MINUTE": "1m", "FIVE_MINUTE": "5m", "FIFTEEN_MINUTE": "15m", "THIRTY_MINUTE": "30m", "ONE_HOUR": "1h",
              "TWO_HOUR": "2h", "SIX_HOUR": "6h", "ONE_DAY": "1d"}


def bot_source():
    return "Autopilot" if (BOT.get("autopilot") or {}).get("on") else "Auto-trader"


def bot_rule_text(c, gran):
    """A short name for the rule the auto-trader is using, kept with each trade for the Results page."""
    pick = (BOT.get("autopilot") or {}).get("pick") if bot_source() == "Autopilot" else None
    if pick and pick.get("label"):
        return f"{pick['label'].split(' | ')[0]} · {GRAN_SHORT.get(gran, gran)}"
    r = c["rule"]
    txt = {"ema": f"Trend EMA {c['ef']}/{c['es']}", "rsi": f"RSI {c['rp']} buy<{c['rl']:g} sell>{c['rh']:g}",
           "brk": f"Breakout {c['bl']}", "dip": f"Dip {c['dip_x']:g}%", "mom": f"Momentum {c['mom_x']:g}% in {c['mom_h']}h"}.get(r, r)
    return f"{txt} · {GRAN_SHORT.get(gran, gran)}"


def bot_today():
    paper, day = not LIVE, today()
    trades = [t for t in STATE["trades"] if t.get("bot") and t["paper"] == paper]
    opened = sum(1 for t in trades if str(t["opened"]).startswith(day)) + \
        sum(1 for p in STATE["positions"].values() if p.get("bot") and str(p["opened"]).startswith(day))
    pnl = sum(t["pnl"] for t in trades if str(t["closed"]).startswith(day))
    return opened, round(pnl, 2)


def bot_tick(source="schedule"):
    c = BOT["config"]
    BOT["last_run"] = now_str()
    if not c["enabled"]:
        return "off"
    if LIVE and not BOT_LIVE:
        if BOT["stopped_day"] != today() + "live":
            BOT["stopped_day"] = today() + "live"
            bot_log("", "paused", "The site is set to real money, but the auto-trader is only allowed to paper trade. Nothing was done.")
        return "paused"
    sync_positions(quotes())  # stops and targets that filled since the last check
    gran = c["granularity"]
    sold_now = set()  # no buying back a coin on the same check it was sold on (the Lab and research do the same)
    for pid, pos in list(STATE["positions"].items()):  # exits for the bot's own positions
        if not pos.get("bot") or pos.get("status") != "open":
            continue
        try:
            if c["hold_h"] and pos.get("opened_ts") and time.time() - pos["opened_ts"] >= c["hold_h"] * 3600:
                res, err = close_position(pid, "Time limit")
                sold_now.add(pid)
                t = (res or {}).get("trade") or {}
                bot_log(pid, "error" if err else "sell", ("Time limit reached, but couldn't sell: " + err[0]) if err else
                        f"Held for {c['hold_h']}h, the time limit. Sold: {'+' if t.get('pnl', 0) >= 0 else '−'}${abs(t.get('pnl', 0)):,.2f} after fees.")
                continue
            cs = closed_candles(pid, gran)
            if not cs or BOT["seen"].get(pid) == cs[-1]["t"]:
                continue
            BOT["seen"][pid] = cs[-1]["t"]
            _, sell, why = bot_signals(cs, c, gran)
            if not sell:
                bot_log(pid, "hold", why + ". Holding; the stop-loss and target stay in place" + (f", and it sells after {c['hold_h']}h at the latest." if c["hold_h"] else "."))
                continue
            res, err = close_position(pid, "Auto-trader")
            if err:
                bot_log(pid, "error", "Wanted to sell, but: " + err[0])
            else:
                t = res.get("trade") or {}
                bot_log(pid, "sell", why + f". Sold: {'+' if t.get('pnl', 0) >= 0 else '−'}${abs(t.get('pnl', 0)):,.2f} after fees." if t else why + ". " + res.get("note", "Sold."))
        except Exception as e:
            bot_log(pid, "error", "Couldn't check this coin: " + str(e)[:160])
    opened, pnl = bot_today()
    open_now = sum(1 for p in STATE["positions"].values() if p.get("bot"))
    if pnl <= -c["loss_limit"] and BOT["stopped_day"] != today():
        BOT["stopped_day"] = today()
        bot_log("", "stop", f"Lost ${-pnl:,.2f} today, which reaches the auto-trader's ${c['loss_limit']:,.2f} daily limit. No more buys until tomorrow.")
    ap = BOT.get("autopilot") or {}
    if ap.get("on") and ap.get("standby"):  # Autopilot found no setting worth trading: manage open trades, buy nothing
        if ap.get("day") != today():
            ap["day"] = today()
            bot_log("", "skip", "Autopilot: staying in cash today, because no tested setting made money in both test periods.")
        return "ran"
    trend = None
    lim = c["fill"] == "limit"

    def try_buy(pid, why):
        nonlocal trend, opened, open_now
        if c["filt"]:
            trend = trend or btc_trend(c["filt"])
            if not trend[0]:
                bot_log(pid, "skip", why + f". Buy signal, but the market filter says stay in cash: {trend[1]}.")
                return
        if open_now >= c["max_open"]:
            bot_log(pid, "skip", why + f". Buy signal, but {open_now} auto-trade{'s are' if open_now != 1 else ' is'} already open (limit {c['max_open']}).")
        elif opened >= c["max_trades"]:
            bot_log(pid, "skip", why + f". Buy signal, but today's limit of {c['max_trades']} trades is used up.")
        elif pnl <= -c["loss_limit"]:
            bot_log(pid, "skip", why + ". Buy signal, but the daily loss limit was reached.")
        else:
            pos, err = open_position(pid, c["usd"], c["stop_pct"] / 100, c["tp_pct"] / 100, bot=True, limit=lim, wait_s=min(3600, BOT_GRANS[gran]))
            if err:
                bot_log(pid, "error", why + ". Buy signal, but: " + err)
                return
            pos.update(source=bot_source(), rule=bot_rule_text(c, gran))
            save_state()
            opened, open_now = opened + 1, open_now + 1
            if not lim:
                notify(f"{pid.replace('-USD', '')} bought", f"{pos['source']}: bought ${c['usd']:,.2f}{' (practice money)' if pos['paper'] else ''}"
                       + (f" at {pos['entry']:,.6g}. Stop {pos['stop']:,.6g}, target {pos['tp']:,.6g}." if pos.get("entry") else "."))
            if lim:
                bot_log(pid, "wait", why + f". Buy signal: placed a limit buy for ${c['usd']:,.2f}{' (paper)' if pos['paper'] else ''} at {pos['limit']:,.6g}."
                        f" It waits up to {min(3600, BOT_GRANS[gran]) // 60} minutes for the price, then cancels.")
            else:
                bot_log(pid, "buy", why + f". Bought ${c['usd']:,.2f}{' (paper)' if pos['paper'] else ''}"
                        + (f" at {pos['entry']:,.6g}, stop {pos['stop']:,.6g}, target {pos['tp']:,.6g}." if pos.get("entry") else "."))

    if c["pick"] == "auto":  # scan every coin above the volume floor once per completed candle and buy the strongest signals
        sec = BOT_GRANS[gran]
        last_closed = (int(time.time()) // sec - 1) * sec
        if BOT.get("scanned") != last_closed:
            BOT["scanned"] = last_closed
            n, hits = scan_coins(c, gran, c["min_vol"], c["scan_max"], skip=set(STATE["positions"]) | sold_now)
            top = ", ".join(f"{h[1].split('-')[0]}" for h in hits[:5])
            bot_log("", "scan", f"Scanned {n} coins trading at least ${c['min_vol']:,.0f} a day: {len(hits)} buy signal{'s' if len(hits) != 1 else ''}"
                    + (f", strongest first: {top}." if hits else ". Nothing to buy this hour."))
            for _, pid, why in hits[:max(0, c["max_open"] - open_now)]:
                try:
                    try_buy(pid, why)
                except Exception as e:
                    bot_log(pid, "error", "Couldn't buy: " + str(e)[:160])
        return "ran"
    for pid in c["coins"]:
        if pid in STATE["positions"] or pid in sold_now:
            continue
        try:
            cs = closed_candles(pid, gran)
            if not cs or BOT["seen"].get(pid) == cs[-1]["t"]:
                continue
            BOT["seen"][pid] = cs[-1]["t"]
            buy, _, why = bot_signals(cs, c, gran)
            if not buy:
                bot_log(pid, "wait", why + ". No buy signal.")
            else:
                try_buy(pid, why)
        except Exception as e:
            bot_log(pid, "error", "Couldn't check this coin: " + str(e)[:160])
    return "ran"


def bot_view():
    opened, pnl = bot_today()
    return {"config": BOT["config"], "log": BOT["log"][:80], "last_run": BOT["last_run"], "today_trades": opened, "today_pnl": pnl,
            "open": [p for p in STATE["positions"].values() if p.get("bot")], "scheduled": bool(BOT_KEY),
            "mode": "paused" if LIVE and not BOT_LIVE else ("live" if LIVE else "paper"), "max_order_usd": MAX_ORDER_USD,
            "daily_loss_limit_usd": DAILY_LOSS_LIMIT_USD, "grans": list(BOT_GRANS), "taker_fee": taker_fee(), "maker_fee": maker_fee(),
            "autopilot": AUTOPILOT.view() if "AUTOPILOT" in globals() else None}


@app.post("/bot/tick")
def bot_tick_route():
    if not BOT_KEY or not hmac.compare_digest(request.headers.get("X-Bot-Key", ""), BOT_KEY):
        abort(404)
    with LOCK:
        try:
            res = {"result": bot_tick()}
        finally:
            save_bot()
    try:  # the daily Autopilot check takes a minute or two, so it runs outside the lock
        if AUTOPILOT.due():
            res["autopilot"] = AUTOPILOT.run("daily check")
    except Exception as e:
        res["autopilot"] = "error: " + str(e)[:200]
    try:
        if STOCKBOT:
            res["stocks"] = STOCKBOT.tick()
    except Exception as e:
        res["stocks"] = "error: " + str(e)[:200]
    return jsonify(res)


@app.get("/api/bot")
def bot_get():
    with LOCK:
        return jsonify(bot_view())


@app.post("/api/bot")
def bot_set():
    with LOCK:
        was = BOT["config"]["enabled"]
        BOT["config"] = bot_clean(request.get_json(force=True) or {})
        now_on = BOT["config"]["enabled"]
        if now_on != was:
            bot_log("", "on" if now_on else "off", "Auto-trader switched on. It checks every 5 minutes and acts once per new candle." if now_on
                    else "Auto-trader switched off. Open auto-trades keep their stop-loss and target.")
        if now_on and not was:
            BOT["seen"], BOT["scanned"] = {}, 0  # look at the latest candle right away
        save_bot()
        return jsonify(bot_view())


@app.post("/api/bot/run")
def bot_run_now():
    with LOCK:
        try:
            r = bot_tick("manual")
        finally:
            save_bot()
        v = bot_view()
        v["result"] = r
        return jsonify(v)


@app.post("/api/bot/closeall")
def bot_close_all():
    with LOCK:
        msgs = []
        for pid, pos in list(STATE["positions"].items()):
            if pos.get("bot"):
                res, err = close_position(pid, "Auto-trader closed")
                msgs.append(f"{pid}: " + (err[0] if err else "sold"))
                bot_log(pid, "error" if err else "sell", ("Couldn't close: " + err[0]) if err else "Closed by you from the Auto-trader screen.")
        save_bot()
        v = bot_view()
        v["result"] = msgs or ["No open auto-trades."]
        return jsonify(v)


# ---------------------------------------------------------------- AI assistant (assistant.py)
import sys as _sys  # noqa: E402

_sys.path.insert(0, str(HERE / "tools"))  # research.py: the backtest the assistant runs (same maths as the Lab)
import stocks  # noqa: E402
STOCKS = stocks.register(_sys.modules[__name__])
import autopilot  # noqa: E402
AUTOPILOT = autopilot.register(_sys.modules[__name__])
import stockbot  # noqa: E402
STOCKBOT = stockbot.register(_sys.modules[__name__], STOCKS)  # US stocks on an Alpaca paper (practice) account
import probe  # noqa: E402
probe.register(_sys.modules[__name__])  # /probe: finds replies a content filter blocks
import alerts  # noqa: E402
ALERTS = alerts.register(_sys.modules[__name__])  # price alerts and trade notifications
import results  # noqa: E402
results.register(_sys.modules[__name__])  # the Results page
import assistant  # noqa: E402

assistant.register(_sys.modules[__name__])


if __name__ == "__main__":
    mode = "DEMO (simulated exchange)" if DEMO else ("LIVE - REAL MONEY" if LIVE else "PAPER (real prices, no real orders)")
    print(f"\n  Crypto day-trade desk, {mode}\n  Open http://127.0.0.1:{PORT} in your browser. Press Ctrl+C to stop.\n")
    app.run(host="127.0.0.1", port=PORT, debug=False, threaded=True)
