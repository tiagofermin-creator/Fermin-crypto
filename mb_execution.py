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
PAIRS = {"BTC-BRL", "ETH-BRL", "LTC-BRL"}
CENT = D(".01")
FEE = D(".007")
BUY_LIMIT = D("15.00")
CAPITAL = D("20.00")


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


def submit(db, s, api, symbol, side, balances, amount, overhead):
    client_id = str(uuid.uuid4())
    asset = symbol.split("-")[0]
    s["pending"] = dict(symbol=symbol, side=side, client_id=client_id,
                        before_cash=str(balances["BRL"][1]),
                        before_qty=str(balances.get(asset,(0,0))[1]), amount=str(amount),
                        overhead=str(overhead))
    save(db, s)
    body = {"externalId": client_id, "type": "market", "side": side}
    if side == "buy":
        body["cost"] = float(amount)
    else:
        body["qty"] = format(amount, "f")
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
        return "ORDER_PENDING"
    filled = D(order["filledQty"])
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
    if not pos and (now - snapshot.get("checked_at_utc",0) > 90 or not snapshot.get("markets")):
        return "WAITING_FOR_DATA"
    market = {r["pair"]:r for r in snapshot.get("markets",[])}
    cash = D(s["cash"])
    bid = D(0)
    if pos:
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
        entry = D(pos["entry"])
        if pos.get("exiting") or s["halted"] or bid >= entry*D("1.03") or bid <= entry*D(".985"):
            qty = D(pos["qty"])
            info = market.get(pos["symbol"], {})
            if "min_quantity" not in info or "min_brl" not in info:
                rules = api.call("GET", "/symbols?symbols="+pos["symbol"])
                idx = rules["symbol"].index(pos["symbol"])
                info = {"min_quantity":rules["min-volume"][idx],"min_brl":rules["min-cost"][idx]}
            if qty < D(info["min_quantity"]) or qty*bid < D(info["min_brl"]):
                return "RESIDUAL_REVIEW"
            balances = api.balances()
            if balances[pos["symbol"].split("-")[0]][0] < qty:
                raise Review("CHECK_AVAILABLE_ASSET")
            submit(db,s,api,pos["symbol"],"sell",balances,qty,0)
            return "ORDER_PENDING"
        return "POSITION_OPEN"
    symbol = snapshot.get("best_conditional_candidate")
    if s["halted"] or symbol not in PAIRS:
        return "NO_TRADE"
    item = market[symbol]
    window = item["window_end_utc"]
    if s["last_window"] == window or now-window >= 300:
        return "WAITING_FOR_NEW_SIGNAL"
    overhead = D(os.environ["OTHER_COST_PER_TRADE_BRL"])
    if not overhead.is_finite() or overhead < 0 or D(str(item["costs"]["net_if_target_brl"])) <= 0:
        return "NO_TRADE"
    balances = api.balances()
    budget = min(BUY_LIMIT, min(CAPITAL, cash) - overhead, balances["BRL"][0])
    amount = (budget/(1+FEE)).quantize(CENT, rounding=ROUND_DOWN)
    if amount < D(item["min_brl"]) or amount <= 0:
        return "BELOW_MINIMUM"
    # Recheck actual budget, live book, min quantity and net scenario just before entry.
    from mb_monitor import order_costs
    estimate = order_costs(api.call("GET",f"/{symbol}/orderbook"),float(item["min_brl"]),
                           float(item["min_quantity"]),budget=float(amount*(1+FEE)))
    if (estimate.get("net_if_target_brl") or 0)<=0:
        return "NO_TRADE"
    s["last_window"] = window
    submit(db,s,api,symbol,"buy",balances,amount,overhead)
    return "ORDER_PENDING"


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
        while True:
            try:
                report(cycle(db,api,get_snapshot(),int(time.time())))
            except Exception as exc:
                report(str(exc) if isinstance(exc,Review) else type(exc).__name__)
            time.sleep(8)
