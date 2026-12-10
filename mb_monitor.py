"""Monitor público BTC-BRL do Mercado Bitcoin, sem autenticação ou ordens."""
import math
import os
import threading
import time

import requests
from flask import Flask, jsonify

app = Flask(__name__)
BASE = "https://api.mercadobitcoin.net/api/v4"
PAIR = "BTC-BRL"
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


def snapshot(now):
    boundary = now // 300 * 300
    data = market("candles", symbol=PAIR, resolution="1m", to=boundary-1, countback=500)
    closes = consecutive_closes(data, boundary)
    rules = market("symbols", symbols=PAIR)
    index = rules["symbol"].index(PAIR)
    ticker = next(row for row in market("tickers", symbols=PAIR) if row["pair"] == PAIR)
    result = dict(status="WAITING_FOR_HISTORY", pair=PAIR, last_brl=ticker["last"],
                  quote_timestamp=ticker["date"], min_brl=rules["min-cost"][index],
                  min_btc=rules["min-volume"][index], consecutive_5m=len(closes),
                  required_5m=PERIODS, window_end_utc=boundary, signal=None)
    if len(closes) == PERIODS:
        fast = sum(closes[-5:]) / 5
        slow = sum(closes[-20:]) / 20
        momentum = closes[-1] / closes[-4] - 1
        result.update(status="READY", trend=fast/slow-1, momentum=momentum,
                      signal="BUY_CANDIDATE" if fast > slow and 0.002 < momentum < 0.02 else "NO_SIGNAL")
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
        time.sleep(60)


@app.get("/")
@app.get("/health")
def health():
    return jsonify(exchange="Mercado Bitcoin", mode="READ_ONLY", **state)


if __name__ == "__main__":
    threading.Thread(target=monitor, daemon=True).start()
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "8080")), use_reloader=False)
