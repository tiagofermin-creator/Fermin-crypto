"""Private Spot adapter for Mercado Bitcoin. No credentials in public responses."""
import fcntl
import json
import os
import sqlite3
import time
import uuid
from decimal import Decimal as D, ROUND_DOWN
from pathlib import Path

import requests

BASE = "https://api.mercadobitcoin.net/api/v4"
from mb_research import PAIRS as ASSETS
PAIRS = frozenset(asset+"-BRL" for asset in ASSETS)
CENT = D(".01")
FEE = D(".007")
BUY_LIMIT = D("15.00")
CAPITAL = D("20.00")
BUYS_ENABLED = os.getenv("MB_NEW_BUYS_ENABLED", "false") == "true"


class Review(Exception):
    pass


class Client:
    def __init__(self):
        self.token = None
        self.account = None

    def call(self, method, path, body=None):
        headers = {"Authorization": "Bearer " + self.token} if self.token else {}
        response = requests.request(method, BASE + path, json=body, headers=headers,
                                    timeout=10, allow_redirects=False)
        if response.status_code == 401:
            self.token = None
        if not 200 <= response.status_code < 300:
            raise Review("MB_HTTP_" + str(response.status_code))
        if method == "DELETE":
            return None  # Only a subsequent GET can confirm cancellation.
        return response.json(parse_float=D)

    def connect(self):
        if self.token and self.account:
            return
        response = requests.post(BASE + "/oauth2/token", data={
            "grant_type": "client_credentials", "scope": "global",
            "client_id": os.environ["MB_API_ID"], "client_secret": os.environ["MB_API_SECRET"],
        }, timeout=10, allow_redirects=False)
        if response.status_code != 200:
            raise Review("MB_TOKEN_HTTP_" + str(response.status_code))
        self.token = response.json()["access_token"]
        accounts = self.call("GET", "/accounts")
        selected = os.getenv("MB_ACCOUNT_ID")
        ids = [row["id"] for row in accounts]
        if selected in ids:
            self.account = selected
        elif not selected and len(ids) == 1:
            self.account = ids[0]
        else:
            raise Review("SELECT_MB_ACCOUNT_ID")

    def balances(self):
        rows = self.call("GET", f"/accounts/{self.account}/balances")
        return {r["symbol"]: (D(r["available"]), D(r["total"])) for r in rows}


def save(db, s):
    with db:
        db.execute("INSERT OR REPLACE INTO ledger VALUES(1,?)", (json.dumps(s),))


def submit(db, s, api, symbol, side, balances, amount, overhead, price, expiry):
    if side == "buy" and not BUYS_ENABLED:
        raise Review("BUYS_PAUSED")
    if symbol not in PAIRS or side not in ("buy", "sell") or not (price > 0 and amount > 0):
        raise Review("INVALID_LIMIT")
    if s.get("pending") or D(str(float(price))) != price:
        raise Review("CHECK_LIMIT")
    if side == "buy" and (s["position"] or amount*price*(1+FEE) > BUY_LIMIT):
        raise Review("CHECK_BUY_BUDGET")
    client_id = str(uuid.uuid4())
    asset = symbol.split("-")[0]
    s["pending"] = dict(symbol=symbol, side=side, client_id=client_id,
                        before_cash=str(balances["BRL"][1]),
                        before_qty=str(balances.get(asset,(0,0))[1]), amount=str(amount),
                        overhead=str(overhead), expiry=expiry, price=str(price))
    save(db, s)
    body = {"externalId": client_id, "type": "post-only" if side == "buy" else "limit",
            "side": side, "qty": format(amount, "f"), "limitPrice": float(price)}
    response = api.call("POST", f"/accounts/{api.account}/{symbol}/orders", body)
    s["pending"]["id"] = response["orderId"]
    save(db, s)


def reconcile(db, s, api):
    p = s["pending"]
    if not p.get("id"):
        raise Review("CHECK_ORDER_RECEIPT")  # Never resubmit an ambiguous POST.
    path = f"/accounts/{api.account}/{p['symbol']}/orders/{p['id']}"
    order = api.call("GET", path)
    if order["externalId"] != p["client_id"] or order["side"] != p["side"]:
        raise Review("ORDER_ID_MISMATCH")
    if order["status"] not in ("filled", "cancelled"):
        if "expiry" in p and (time.time() >= p["expiry"] or D(order["filledQty"]) > 0):
            if time.time() >= p.get("cancel_after", 0):
                p["cancel_after"] = time.time()+20
                save(db,s)
                api.call("DELETE", path)
        return "ORDER_PENDING"
    filled = D(order["filledQty"])
    if filled and "price" in p:
        average = D(str(order["avgPrice"]))
        if (filled > D(p["amount"]) or
                (p["side"] == "buy" and average > D(p["price"])) or
                (p["side"] == "sell" and average < D(p["price"]))):
            raise Review("CHECK_LIMIT_FILL")
    if filled:
        balances = api.balances()
        base = p["symbol"].split("-")[0]
        cash_delta = balances["BRL"][1] - D(p["before_cash"])
        qty_delta = balances.get(base,(0,D(0)))[1] - D(p["before_qty"])
        direction = 1 if p["side"] == "buy" else -1
        gross = filled * D(str(order["avgPrice"]))
        cash_move = -direction * cash_delta
        qty_move = direction * qty_delta
        if not (gross > 0 and cash_move > 0 and qty_move > 0
                and abs(qty_move/filled-1) <= D(".01")
                and abs(cash_move-gross) <= gross*D(".01")+CENT):
            raise Review("CHECK_FILL_AND_BALANCES")
        # Fee equivalents in BRL from the reconciled cash and asset movements.
        avg = gross / filled
        fee_brl = max(D(0), direction * (cash_move - qty_move * avg))
        stats = s.setdefault("stats", dict(since=int(time.time()), fees="0",
                             gains="0", losses="0", wins=0, closed=0))
        stats["fees"] = str(D(stats["fees"]) + fee_brl)
        if direction == 1:
            if cash_move > BUY_LIMIT or cash_move > D(s["cash"]) or s["position"]:
                raise Review("CHECK_BUY_BUDGET")
            s["position"] = dict(symbol=p["symbol"], qty=str(qty_move),
                                 entry=str(gross/filled), basis=str(cash_move + D(p["overhead"])),
                                 proceeds="0")
        else:
            left = D(s["position"]["qty"]) - qty_move
            if left < 0:
                raise Review("CHECK_SELL_QUANTITY")
            pos = s["position"]
            pos["proceeds"] = str(D(pos.get("proceeds", "0")) + cash_move)
            if left:
                s["position"].update(qty=str(left), exiting=True)
            else:
                # A position opened by an older version lacks an exact cost basis.
                if "basis" in pos:
                    pnl = D(pos["proceeds"]) - D(pos["basis"])
                    key = "gains" if pnl >= 0 else "losses"
                    stats[key] = str(D(stats[key]) + pnl)
                    stats["wins"] += int(pnl > 0)
                    stats["closed"] += 1
                s["position"] = None
        s["cash"] = str(D(s["cash"]) + cash_delta - (D(p["overhead"]) if direction==1 else 0))
    s["pending"] = None
    save(db,s)
    return "RECONCILED"


def cycle(db, api, snapshot, now):
    api.connect()
    row = db.execute("SELECT state FROM ledger WHERE id=1").fetchone()
    s = json.loads(row[0]) if row else dict(account=api.account,cash=str(CAPITAL),position=None,
            pending=None,day=None,opening=str(CAPITAL),halted=False,last_window=None)
    if s["account"] != api.account:
        raise Review("ACCOUNT_CHANGED")
    if s["pending"]:
        return reconcile(db,s,api)
    pos = s["position"]
    if not pos and not BUYS_ENABLED:
        return "BUYS_PAUSED"
    if not pos and (snapshot.get("strategy") != "DIRECT_LIMIT"
                    or not 0 <= now - snapshot.get("checked_at_utc",0) < 780):
        return "WAITING_FOR_DATA"
    market = {r["pair"]:r for r in snapshot.get("markets",[])}
    cash = D(s["cash"])
    bid = D(0)
    if pos:
        if pos["symbol"] not in PAIRS:
            raise Review("CHECK_SYMBOL")
        book = api.call("GET", f"/{pos['symbol']}/orderbook")
        bid = max(D(p) for p,q in book["bids"] if D(q)>0)
    equity = cash + (D(pos["qty"])*bid*(1-FEE) if pos else 0)
    day = now//86400
    if day != s["day"]:
        s.update(day=day,opening=str(equity),halted=False)
    if equity <= D(s["opening"])*D(".97"):
        s["halted"] = True
    save(db,s)
    if pos:
        entry, qty = D(pos["entry"]), D(pos["qty"])
        if "basis" not in pos:
            raise Review("CHECK_COST_BASIS")
        proceeds = D(pos.get("proceeds", "0"))
        target = D(pos["basis"])*D("1.01")
        stop = s["halted"] or bid <= entry*D(".985") or pos.get("stopping")
        if not stop and proceeds + bid*qty*(1-FEE) < target:
            return "POSITION_OPEN"
        symbol = pos["symbol"]
        rule = constraints(api, symbol)
        amount = floor_step(qty, rule["round-lot"])
        if not valid(rule, amount, bid):
            return "RESIDUAL_REVIEW"
        if not stop and proceeds + bid*amount*(1-FEE) < target:
            return "POSITION_OPEN"
        balances = api.balances()
        if balances[symbol.split("-")[0]][0] < amount:
            raise Review("CHECK_AVAILABLE_ASSET")
        pos["stopping"] = bool(stop)
        submit(db,s,api,symbol,"sell",balances,amount,0,bid,now+20)
        return "ORDER_PENDING"
    symbol = snapshot.get("best_conditional_candidate")
    if s["halted"] or symbol not in PAIRS:
        return "NO_TRADE"
    item = market[symbol]
    window = item["window_end_utc"]
    if s["last_window"] == window or not 0 <= now-window < 880:
        return "WAITING_FOR_NEW_SIGNAL"
    overhead = D(os.environ["OTHER_COST_PER_TRADE_BRL"])
    if not overhead.is_finite() or overhead < 0:
        return "NO_TRADE"
    balances = api.balances()
    budget = min(BUY_LIMIT, min(CAPITAL, cash) - overhead, balances["BRL"][0])
    rule = constraints(api, symbol)
    book = api.call("GET", f"/{symbol}/orderbook")
    ask, supply = min((D(p), D(q)) for p,q in book["asks"] if D(q)>0)
    bid, demand = max((D(p), D(q)) for p,q in book["bids"] if D(q)>0)
    last = D(str(item["last_brl"]))
    threshold = D(str(item["previous"]))*D(".98")
    if not (0 < bid < ask <= bid*D("1.01") and max(ask,last) <= threshold):
        return "NO_TRADE"
    price = floor_step(min(bid,last), rule["minmovement"])
    if price <= 0 or price < bid*D(".985"):
        return "NO_TRADE"
    qty = floor_step(budget/(1+FEE)/price, rule["round-lot"])
    if (not valid(rule,qty,price) or qty > min(supply,demand)
            or qty*price*D(".985") < rule["min-cost"]):
        return "BELOW_MINIMUM"
    if not 0 <= time.time()-window < 880:
        return "WAITING_FOR_NEW_SIGNAL"
    s["last_window"] = window
    submit(db,s,api,symbol,"buy",balances,qty,overhead,price,window+900)
    return "ORDER_PENDING"


def constraints(api, symbol):
    if symbol not in PAIRS:
        raise Review("CHECK_SYMBOL")
    data = api.call("GET", "/symbols?symbols="+symbol)
    i = data["symbol"].index(symbol)
    if data["exchange-traded"][i] is not True:
        raise Review("NOT_TRADABLE")
    return {k:D(str(data[k][i])) for k in ("min-cost","max-cost","min-volume","max-volume",
                                          "round-lot","minmovement","min-price","max-price")}


def floor_step(value, step):
    return (value/step).to_integral_value(rounding=ROUND_DOWN)*step


def valid(rule, qty, price):
    return (qty > 0 and price > 0 and rule["min-volume"] <= qty <= rule["max-volume"]
            and rule["min-price"] <= price <= rule["max-price"]
            and rule["min-cost"] <= qty*price <= rule["max-cost"]
            and price % rule["minmovement"] == 0 and qty % rule["round-lot"] == 0)


def run(get_snapshot, report):
    live = os.getenv("MB_LIVE_ENABLED") == "true"
    if not live and os.getenv("MB_CHECK_ACCOUNT") != "true":
        report("DISABLED")
        return
    if not (os.getenv("MB_API_ID") and os.getenv("MB_API_SECRET")):
        report("WAITING_FOR_CREDENTIALS")
        return
    api = Client()
    if not live:
        try:
            api.connect()
            api.balances()
            report("ACCOUNT_READ_VERIFIED")
        except Exception as exc:
            report(str(exc) if isinstance(exc,Review) else type(exc).__name__)
        return
    path = Path("/data")
    with (path/"mb-live.lock").open("a") as lock, sqlite3.connect(path/"mb-live.sqlite") as db:
        fcntl.flock(lock,fcntl.LOCK_EX)
        db.execute("CREATE TABLE IF NOT EXISTS ledger (id INTEGER PRIMARY KEY,state TEXT NOT NULL)")
        previous = None
        while True:
            try:
                status = cycle(db,api,get_snapshot(),int(time.time()))
                if status != previous:
                    print("LIMIT_ENGINE",status,flush=True)
                    previous = status
                report(status)
            except Exception as exc:
                report(str(exc) if isinstance(exc,Review) else type(exc).__name__)
            time.sleep(8)
