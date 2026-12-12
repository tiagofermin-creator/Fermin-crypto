"""Monitor público dos pares em reais do Mercado Bitcoin, sem autenticação ou ordens."""
import base64
import hmac
import json
import sqlite3
from contextlib import closing
from decimal import Decimal
import os
import threading
import time

import requests
import mb_paper
import mb_research
from mb_execution import BUY_LIMIT, CAPITAL, PAIRS, BUYS_ENABLED
from flask import Flask, jsonify, request

app = Flask(__name__)
BASE = "https://api.mercadobitcoin.net/api/v4"

BUDGET = float(BUY_LIMIT)

state = {"status": "STARTING"}


_locks = {name:threading.Lock() for name in ("orderbook","candles","symbols")}
_next = {name:0 for name in _locks}


def market(path, **params):
    resource = path.split("/")[-1]
    with _locks[resource]:
        time.sleep(max(0, _next[resource]-time.monotonic()))
        _next[resource] = time.monotonic()+1.1
    response = requests.get(f"{BASE}/{path}", params=params, timeout=12)
    if response.status_code == 429:
        time.sleep(min(30, max(3, int(response.headers.get("Retry-After","5")))))
        response = requests.get(f"{BASE}/{path}", params=params, timeout=12)
    response.raise_for_status()
    return response.json()


def snapshot(now):
    raw = mb_research.report
    stamp = raw.get("updated", 0)
    end = raw.get("end", 0)
    if (raw["state"] not in ("Concluído", "Sem amostra elegível")
            or not 0 <= now-stamp < 780 or not 0 <= now-end < 1680):
        return dict(status="WAITING_FOR_DATA", markets=[], checked_at_utc=stamp,
                    simulated_trade_brl=BUDGET)
    rows = []
    for r in raw["rows"]:
        if r["pair"] not in PAIRS or not r["continuous"]:
            continue
        threshold = r["previous"] * .98
        signal = now-end < 880 and r["last"] <= threshold and r["ask"] <= threshold
        rows.append(dict(pair=r["pair"], last_brl=r["last"], window_end_utc=end,
                         change=100*(r["last"]/r["previous"]-1), previous=r["previous"],
                         signal="BUY_CANDIDATE" if signal else "NO_SIGNAL",
                         costs=dict(spread_pct=r["spread"])))
    best = min((r for r in rows if r["signal"]=="BUY_CANDIDATE"),
               key=lambda r:r["costs"]["spread_pct"], default=None)
    return dict(status="READY", strategy="DIRECT_LIMIT", checked_at_utc=stamp,
                markets=rows, universe=len(PAIRS), listed=raw["checked"], errors=raw["errors"],
                best_conditional_candidate=best["pair"] if best else None,
                decision="CANDIDATE" if best else "NO_TRADE", simulated_trade_brl=BUDGET)


def monitor():
    global state
    next_paper = 0
    last = None
    while True:
        try:
            if time.monotonic() >= next_paper:
                mb_paper.ready.set()
                next_paper = time.monotonic()+75
            state = snapshot(int(time.time()))
            key = (state["status"], state["checked_at_utc"])
            if key != last:
                print("DIRECT_LIMIT", state["status"], len(PAIRS), state.get("listed"),
                      len(state["markets"]), state.get("errors"), flush=True)
                last = key
        except Exception as exc:
            state = dict(status="DATA_ERROR", error=type(exc).__name__)
        time.sleep(5)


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
    return jsonify(exchange="Mercado Bitcoin", buys_enabled=BUYS_ENABLED, mode="LIVE" if os.getenv("MB_LIVE_ENABLED") == "true" else "READ_ONLY", execution_status=execution_report[0], last_check=last_check, **state)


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
    if status not in {"BUYS_PAUSED", "POSITION_OPEN", "NO_TRADE", "WAITING_FOR_NEW_SIGNAL",
                      "RECONCILED", "ORDER_PENDING", "ACCOUNT_READ_VERIFIED"}:
        issues.append("Verificar execução")
    if now - snapshot.get("checked_at_utc", 0) > 780:
        issues.append("Leitura atrasada")
    rows = snapshot.get("markets", [])
    if snapshot.get("status") != "READY" or snapshot.get("errors"):
        issues.append("Dados incompletos")
    if snapshot.get("simulated_trade_brl") != BUDGET or BUDGET != 15:
        issues.append("Verificar limite por compra")
    return dict(at=now, execution=status, issues=issues)


def validate_periodically():
    global last_check
    time.sleep(125)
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
