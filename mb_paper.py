"""Forward test. Uses public market data and an independent virtual ledger."""
import json
import math
import os
import time
import threading
from pathlib import Path

PAIRS = ("BTC-BRL", "ETH-BRL", "LTC-BRL", "XRP-BRL", "ADA-BRL", "DOGE-BRL")
FEE = 0.007
FILE = Path("/data/dip-paper-v1.json")
ready = threading.Event()
public = {"status": "Iniciando", "simulated": True}


def signal(data, end):
    rows = (zip(data["t"], data["o"], data["c"]) if isinstance(data, dict)
            else ((r["t"], r["o"], r["c"]) for r in data))
    buckets = {}
    for t, opening, close in sorted(rows, key=lambda r: int(r[0])):
        slot = int(t) // 300 * 300
        if end - 3600 <= slot < end:
            values = buckets.setdefault(slot, [float(opening), float(close)])
            values[1] = float(close)
    if len(buckets) != 12:
        return False
    last = buckets[end - 300]
    mean = sum(v[1] for v in buckets.values()) / 12
    return last[1] <= mean * 0.98 and last[1] > last[0]


def prices(book):
    ask, ask_qty = min((float(p), float(q)) for p, q in book["asks"] if float(q) > 0)
    bid, bid_qty = max((float(p), float(q)) for p, q in book["bids"] if float(q) > 0)
    if not all(math.isfinite(v) and v > 0 for v in (ask, bid, ask_qty, bid_qty)) or bid > ask:
        raise ValueError("invalid book")
    return ask, ask_qty, bid, bid_qty


def step(ledger, market, now):
    end = now // 300 * 300
    position = ledger["position"]
    if position:
        _, _, bid, available = prices(market(position["pair"] + "/orderbook"))
        qty = position["qty"]
        net = qty * bid * (1 - FEE)
        if available < qty or qty * bid < position["minimum"]:
            return "Aguardando liquidez para saída"
        if net < 5 * 1.01 and bid > position["entry"] * 0.985:
            return "Posição virtual aberta"
        ledger["cash"] += net
        ledger["closed"] += 1
        ledger["realized"] += net - 5
        ledger["last"] = {"side":"Venda", "pair":position["pair"], "price":bid, "at":now}
        ledger.update(position=None, window=end)
        return "Venda simulada"
    if ledger["cash"] < 5 or ledger["window"] == end:
        return "Aguardando próximo período"
    rules = market("symbols")
    choices = []
    checked = []
    for pair in PAIRS:
        if pair not in rules["symbol"]:
            continue
        i = rules["symbol"].index(pair)
        minimum = float(rules["min-cost"][i])
        spend = 5 / (1 + FEE)
        if minimum > spend:
            continue
        try:
            time.sleep(1.1)
            candles = market("candles", symbol=pair, resolution="1m", to=end-1, countback=90)
            qualifies = signal(candles, end)
            if qualifies:
                ask, depth, bid, _ = prices(market(pair + "/orderbook"))
                qty = spend / ask
                if depth >= qty >= float(rules["min-volume"][i]) and qty * bid >= minimum:
                    choices.append(((ask-bid)/ask, pair, ask, qty, minimum))
            checked.append(pair)
        except (ValueError, KeyError, IndexError, TypeError, OSError):
            continue
    ledger["checked"] = checked
    if not checked:
        return "Dados de mercado indisponíveis"
    ledger["window"] = end
    if not choices:
        return "Aguardando queda e recuperação"
    _, pair, ask, qty, minimum = min(choices)
    ledger["cash"] -= 5
    ledger["position"] = dict(pair=pair, entry=ask, qty=qty, minimum=minimum)
    ledger["last"] = dict(side="Compra", pair=pair, price=ask, at=now)
    return "Compra simulada"


def run(market):
    global public
    while True:
        ready.wait()
        ready.clear()
        time.sleep(1.2)
        try:
            ledger = (json.loads(FILE.read_text()) if FILE.exists() else
                      dict(cash=20., realized=0., closed=0, position=None, last=None, window=0, checked=[]))
            now = int(time.time())
            status = step(ledger, market, now)
            tmp = FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(ledger))
            os.replace(tmp, FILE)
            public = dict(ledger, simulated=True, status=status, updated=now)
        except Exception as exc:
            public = dict(public, status="Falha na leitura ou gravação", error=type(exc).__name__)
