"""Monitor público BTC-BRL do Mercado Bitcoin, sem autenticação ou ordens."""
import base64
import hmac
import json
import sqlite3
from contextlib import closing
from decimal import Decimal
import math
import os
import threading
import time

import requests
import mb_paper
import mb_research
from mb_execution import BUY_LIMIT, CAPITAL
from flask import Flask, jsonify, request

app = Flask(__name__)
BASE = "https://api.mercadobitcoin.net/api/v4"
PAIRS = ("BTC-BRL", "ETH-BRL", "LTC-BRL")
BUDGET = float(BUY_LIMIT)
TAKER = 0.007
TARGET = 1.03
PERIODS = 20
state = {"status": "STARTING"}


def market(path, **params):
    response = requests.get(f"{BASE}/{path}", params=params, timeout=15)
    response.raise_for_status()
    return response.json()


def consecutive_closes(candles, boundary):
    rows = zip(candles["t"], candles["c"]) if isinstance(candles, dict) else (
        (bar["t"], bar["c"]) for bar in candles
    )
    minutes = {}
    for timestamp, value in rows:
        stamp, price = int(timestamp), float(value)
        if stamp % 60 == 0 and math.isfinite(price) and price > 0 and stamp < boundary:
            minutes[stamp] = price
    closes = []
    for distance in range(1, PERIODS + 1):
        start = boundary - 300 * distance
        observed = [minutes[t] for t in range(start, start + 300, 60) if t in minutes]
        if not observed:
            break
        closes.append(observed[-1])
    return list(reversed(closes))


def pair_snapshot(pair, now, ticker, rules):
    boundary = now // 300 * 300
    data = market("candles", symbol=pair, resolution="1m", to=boundary-1, countback=500)
    closes = consecutive_closes(data, boundary)
    index = rules["symbol"].index(pair)
    result = dict(status="WAITING_FOR_HISTORY", pair=pair, last_brl=ticker["last"],
                  quote_timestamp=ticker["date"], min_brl=rules["min-cost"][index],
                  min_quantity=rules["min-volume"][index], consecutive_5m=len(closes),
                  required_5m=PERIODS, window_end_utc=boundary, signal=None)
    if len(closes) == PERIODS:
        fast = sum(closes[-5:]) / 5
        slow = sum(closes[-20:]) / 20
        momentum = closes[-1] / closes[-4] - 1
        result.update(status="READY", trend=fast/slow-1, momentum=momentum,
                      signal="BUY_CANDIDATE" if fast > slow and 0.002 < momentum < 0.02 else "NO_SIGNAL")
    return result


def order_costs(book, min_brl, min_qty, budget=BUDGET):
    asks = sorted((float(p), float(q)) for p, q in book["asks"] if float(p)>0 and float(q)>0)
    bids = sorted(((float(p), float(q)) for p, q in book["bids"] if float(p)>0 and float(q)>0), reverse=True)
    if not asks or not bids or bids[0][0] > asks[0][0]:
        return {"status":"INVALID_BOOK"}
    spend = budget / (1 + TAKER)
    left, qty = spend, 0.0
    for price, volume in asks:
        amount = min(left, price * volume)
        qty += amount / price
        left -= amount
        if left < 1e-10:
            break
    if left > 1e-8 or qty < min_qty or spend < min_brl:
        return {"status":"BUY_UNAVAILABLE"}
    remaining, proceeds = qty, 0.0
    for price, volume in bids:
        fill = min(remaining, volume)
        proceeds += fill * price
        remaining -= fill
        if remaining < 1e-12:
            break
    if remaining > 1e-12 or proceeds * TARGET < min_brl:
        return {"status":"SELL_UNAVAILABLE"}
    after_fee = proceeds * (1 - TAKER)
    target_net = after_fee * TARGET - budget
    stop_net = after_fee * 0.985 - budget
    raw = os.getenv("OTHER_COST_PER_TRADE_BRL")
    allocated = float(raw) if raw else None
    if allocated is not None and (not math.isfinite(allocated) or allocated < 0):
        raise ValueError("invalid allocated cost")
    return {"status":"ESTIMATE", "fee_each_side_pct":TAKER*100,
            "spread_pct":100*(asks[0][0]/bids[0][0]-1),
            "net_target_before_overhead_brl":round(target_net,6),
            "net_stop_before_overhead_brl":round(stop_net,6),
            "allocated_other_cost_brl":allocated,
            "net_if_target_brl":None if allocated is None else round(target_net-allocated,6),
            "break_even_move_pct":None if allocated is None else round(100*((budget+allocated)/after_fee-1),4)}


def snapshot(now):
    symbols = ",".join(PAIRS)
    rules = market("symbols", symbols=symbols)
    tickers = {x["pair"]:x for x in market("tickers", symbols=symbols)}
    rows = []
    for pair in PAIRS:
        try:
            row = pair_snapshot(pair, now, tickers[pair], rules)
            book = market(pair + "/orderbook")
            row["costs"] = order_costs(book, float(row["min_brl"]), float(row["min_quantity"]))
        except (requests.RequestException, ValueError, KeyError, IndexError, TypeError) as exc:
            row = {"pair":pair,"status":"DATA_ERROR","error":type(exc).__name__}
        rows.append(row)
        time.sleep(1.1)
    candidates = [r for r in rows if r.get("signal")=="BUY_CANDIDATE"
                  and (r.get("costs",{}).get("net_if_target_brl") or 0)>0]
    best = max(candidates, key=lambda r:r["costs"]["net_if_target_brl"], default=None)
    # Preserve BTC monitoring fields used by existing clients.
    result = dict(rows[0])
    if "min_quantity" in result:
        result["min_btc"] = result["min_quantity"]
    result.update(markets=rows, simulated_trade_brl=BUDGET,
                  best_conditional_candidate=best["pair"] if best else None,
                  decision="PAPER_CANDIDATE" if best else "NO_TRADE",
                  cost_config="SET" if os.getenv("OTHER_COST_PER_TRADE_BRL") else "OTHER_COSTS_UNKNOWN")
    return result

def monitor():
    global state
    while True:
        now = int(time.time())
        try:
            result = snapshot(now)
        except Exception as exc:
            result = dict(status="DATA_ERROR", error=type(exc).__name__, signal=None)
            if isinstance(exc, requests.HTTPError) and exc.response is not None:
                result["http_status"] = exc.response.status_code
        state = dict(result, checked_at_utc=now)
        print("MB_MONITOR", state["status"], state.get("consecutive_5m"), flush=True)
        mb_paper.ready.set()
        time.sleep(60)


@app.get("/research")
def research():
    return jsonify(mb_research.report)


@app.get("/results")
def results():
    headers = {"Cache-Control": "private, no-store", "Vary": "Authorization"}
    password = os.getenv("DASHBOARD_PASSWORD", "")
    if len(password) < 16:
        return jsonify(error="locked"), 503, headers
    supplied = request.headers.get("Authorization", "").encode()
    if not hmac.compare_digest(supplied, b"Bearer " + base64.b64encode(password.encode())):
        return jsonify(error="denied"), 401, headers
    try:
        with closing(sqlite3.connect("file:/data/mb-live.sqlite?mode=ro", uri=True, timeout=1)) as db:
            row = db.execute("SELECT state FROM ledger WHERE id=1").fetchone()
        if not row:
            return jsonify(error="empty"), 503, headers
        ledger = json.loads(row[0])
        position = ledger["position"]
        total = Decimal(ledger["cash"]) - CAPITAL
        if position and "basis" in position:
            total += Decimal(position["basis"]) - Decimal(position["proceeds"])
        elif position:
            total = None
        if ledger["pending"]:
            total = None
        return jsonify(total=str(total) if total is not None else None,
                       stats=ledger.get("stats"), halted=ledger["halted"]), 200, headers
    except (sqlite3.Error, ValueError, KeyError, ArithmeticError):
        return jsonify(error="unavailable"), 503, headers


@app.get("/paper")
def paper():
    return jsonify(mb_paper.public)


@app.get("/")
@app.get("/health")
def health():
    return jsonify(exchange="Mercado Bitcoin", mode="LIVE" if os.getenv("MB_LIVE_ENABLED") == "true" else "READ_ONLY", execution_status=execution_report[0], last_check=last_check, **state)


CHECK_INTERVAL = 600
last_check = None
execution_report = ("DISABLED", 0)


def report_execution(value):
    global execution_report
    execution_report = (value, int(time.time()))


def assess(snapshot, report, live, now):
    status, reported_at = report
    issues = []
    if not live:
        issues.append("Modo real inativo")
    if now - reported_at > 90:
        issues.append("Execução sem atualização")
    if status not in {"POSITION_OPEN", "NO_TRADE", "WAITING_FOR_NEW_SIGNAL",
                      "RECONCILED", "ORDER_PENDING", "ACCOUNT_READ_VERIFIED"}:
        issues.append("Verificar execução")
    if now - snapshot.get("checked_at_utc", 0) > 150:
        issues.append("Leitura atrasada")
    rows = snapshot.get("markets", [])
    if {row["pair"] for row in rows if row.get("status") != "DATA_ERROR"} != set(PAIRS):
        issues.append("Dados incompletos")
    if snapshot.get("simulated_trade_brl") != BUDGET or BUDGET != 15:
        issues.append("Verificar limite por compra")
    return dict(at=now, execution=status, issues=issues)


def validate_periodically():
    global last_check
    time.sleep(30)
    while True:
        started = time.monotonic()
        try:
            check = assess(state, execution_report, os.getenv("MB_LIVE_ENABLED") == "true",
                           int(time.time()))
            if (last_check and check["execution"] == last_check["execution"] == "ORDER_PENDING"):
                check["issues"].append("Ordem pendente em duas leituras")
            last_check = check
            print("BOT_CHECK", check, flush=True)
        except Exception as exc:
            print("BOT_CHECK_FAILED", type(exc).__name__, flush=True)
        time.sleep(max(1, CHECK_INTERVAL - (time.monotonic() - started)))


if __name__ == "__main__":
    from mb_execution import run
    threading.Thread(target=run, args=(lambda: state, report_execution), daemon=True).start()
    threading.Thread(target=monitor, daemon=True).start()
    threading.Thread(target=mb_paper.run, args=(market,), daemon=True).start()
    threading.Thread(target=validate_periodically, daemon=True).start()
    threading.Thread(target=mb_research.run, args=(market,), daemon=True).start()
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "8080")), use_reloader=False)
