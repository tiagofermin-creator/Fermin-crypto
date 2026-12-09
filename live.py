"""Binance Spot worker. Each order intent is durable before transmission."""
import datetime
import fcntl
import hashlib
import hmac
import json
import os
import sqlite3
import threading
import time
import uuid
from decimal import Decimal as D, ROUND_DOWN
from urllib.parse import urlencode

import requests
from flask import Flask, jsonify

import bot

app = Flask(__name__)
PATH = os.path.join(os.path.dirname(os.path.abspath(bot.DB)), "live.sqlite")
ARMED = os.getenv("LIVE_TRADING_ENABLED") == "true"
KEY = os.getenv("BINANCE_API_KEY", "")
SECRET = os.getenv("BINANCE_API_SECRET", "")
status = "WAITING_FOR_ACTIVATION"


def signed(method, route, **params):
    params["timestamp"] = int(time.time() * 1000)
    query = urlencode(params)
    signature = hmac.new(SECRET.encode(), query.encode(), hashlib.sha256).hexdigest()
    response = requests.request(method, bot.BASE + route + "?" + query + "&signature=" + signature,
                                headers={"X-MBX-APIKEY": KEY}, timeout=12, allow_redirects=False)
    if response.status_code != 200:
        raise RuntimeError("BINANCE_HTTP_" + str(response.status_code))
    return response.json()


def read():
    with sqlite3.connect(PATH) as db:
        db.execute("CREATE TABLE IF NOT EXISTS ledger (id INTEGER PRIMARY KEY, state TEXT)")
        row = db.execute("SELECT state FROM ledger WHERE id=1").fetchone()
    return json.loads(row[0]) if row else dict(cash="100", position=None, pending=None,
                                                day=None, opening="100", halted=False)


def write(state):
    with sqlite3.connect(PATH) as db:
        db.execute("INSERT OR REPLACE INTO ledger VALUES(1, ?)", (json.dumps(state),))


def order(state, symbol, side, **size):
    client_id = "fermin" + uuid.uuid4().hex[:28]
    state["pending"] = dict(symbol=symbol, side=side, client_id=client_id)
    write(state)
    signed("POST", "/api/v3/order", symbol=symbol, side=side, type="MARKET",
           newClientOrderId=client_id, **size)


def reconcile(state):
    pending = state["pending"]
    symbol = pending["symbol"]
    result = signed("GET", "/api/v3/order", symbol=symbol, origClientOrderId=pending["client_id"])
    if result["status"] not in {"FILLED", "EXPIRED", "CANCELED", "EXPIRED_IN_MATCH", "REJECTED"}:
        return
    qty, quote = D(result["executedQty"]), D(result["cummulativeQuoteQty"])
    if qty:
        fills = signed("GET", "/api/v3/myTrades", symbol=symbol, orderId=result["orderId"], limit=1000)
        if sum(D(f["qty"]) for f in fills) != qty:
            raise RuntimeError("INCOMPLETE_FILLS")
        base = symbol[:-3]
        fees = {}
        for f in fills:
            asset = f["commissionAsset"]
            fees[asset] = fees.get(asset, D(0)) + D(f["commission"])
        fee_base, fee_brl = fees.pop(base, D(0)), fees.pop("BRL", D(0))
        if any(fees.values()):
            raise RuntimeError("REVIEW_EXTERNAL_FEE")
        cash = D(state["cash"])
        if pending["side"] == "BUY":
            state["cash"] = str(cash - quote - fee_brl)
            state["position"] = dict(symbol=symbol, qty=str(qty-fee_base), entry=str(quote/qty))
        else:
            state["cash"] = str(cash + quote - fee_brl)
            remaining = D(state["position"]["qty"]) - qty - fee_base
            if remaining > 0:
                state["position"]["qty"] = str(remaining)
                state["position"]["exit_started"] = True
            else:
                state["position"] = None
    state["pending"] = None
    write(state)


def metadata(symbol):
    return bot.api("/api/v3/exchangeInfo", symbol=symbol)["symbols"][0]


def sale_size(info, qty, price):
    filters = {f["filterType"]: f for f in info["filters"]}
    for name in ("LOT_SIZE", "MARKET_LOT_SIZE"):
        f = filters.get(name)
        if f:
            step = D(f["stepSize"])
            if step:
                qty = (qty / step).to_integral_value(rounding=ROUND_DOWN) * step
    minimum = max((D(filters[n]["minQty"]) for n in ("LOT_SIZE","MARKET_LOT_SIZE") if n in filters), default=D(0))
    notional = max((D(filters[n]["minNotional"]) for n in ("MIN_NOTIONAL","NOTIONAL") if n in filters), default=D(0))
    return qty if qty >= minimum and qty * price >= notional else D(0)


def cycle():
    state = read()
    if state["pending"]:
        reconcile(state)
        return
    pos = state["position"]
    price = D(str(bot.price(pos["symbol"]))) if pos else D(0)
    cash = D(state["cash"])
    equity = cash + (D(pos["qty"]) * price if pos else 0)
    today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    if state["day"] != today:
        state.update(day=today, opening=str(equity), halted=False)
    if equity <= D(state["opening"]) * D(".97"):
        state["halted"] = True
    write(state)
    if pos:
        qty = sale_size(metadata(pos["symbol"]), D(pos["qty"]), price)
        if not qty and pos.get("exit_started"):
            # Discard unsellable dust from the strategy ledger; it stays in the wallet.
            state["position"] = None
            write(state)
        elif qty and (pos.get("exit_started") or state["halted"] or price <= D(pos["entry"])*D(".985") or price >= D(pos["entry"])*D("1.03")):
            order(state, pos["symbol"], "SELL", quantity=format(qty, "f"))
        return
    if state["halted"]:
        return
    symbol = bot.strategy([bot.analyze(row["symbol"]) for row in bot.monitor()])
    if not symbol:
        return
    info = metadata(symbol)
    if not info.get("quoteOrderQtyMarketAllowed") or info["quoteAsset"] != "BRL":
        return
    account = signed("GET", "/api/v3/account")
    available = next((D(b["free"]) for b in account["balances"] if b["asset"]=="BRL"), D(0))
    budget = min(D("25"), equity/4, cash, available) * D(".998")
    budget = budget.quantize(D(".01"), rounding=ROUND_DOWN)
    minimum = max((D(f["minNotional"]) for f in info["filters"] if f["filterType"] in ("MIN_NOTIONAL","NOTIONAL")), default=D(0))
    if budget > 0 and budget >= minimum:
        order(state, symbol, "BUY", quoteOrderQty=format(budget, "f"))


def worker():
    global status
    if not (ARMED and KEY and SECRET):
        return
    with open(PATH + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        while True:
            try:
                cycle()
                status = "ORDER_PENDING" if read()["pending"] else "ACTIVE"
            except Exception as exc:
                status = str(exc) if type(exc) is RuntimeError and str(exc).startswith(("BINANCE_HTTP_", "INCOMPLETE_FILLS", "REVIEW_EXTERNAL_FEE")) else type(exc).__name__
            print("spot:", status, flush=True)
            time.sleep(5 if read()["position"] or read()["pending"] else bot.INTERVAL)


@app.get("/")
@app.get("/health")
def health():
    return jsonify(mode="SPOT", status=status)


if __name__ == "__main__":
    threading.Thread(target=worker, daemon=True).start()
    app.run(host="0.0.0.0", port=int(os.getenv("PORT","8080")), use_reloader=False)
