"""Read-only historical comparison. No access to the trading client or its ledger."""
import math
import time

from mb_paper import prices

PAIRS = ("BTC", "ETH", "LTC", "XRP", "ADA", "DOGE", "SOL", "LINK", "AVAX", "BCH", "DOT", "XLM",
         "BNB", "TRX", "UNI", "AAVE", "SHIB", "PEPE", "SUI", "NEAR", "POL", "ATOM", "FIL", "ETC",
         "ARB", "OP", "ALGO", "HBAR", "RENDER", "INJ", "APT", "ICP", "GRT", "CRV", "MKR", "LDO",
         "BONK", "WIF", "FLOKI", "SAND", "MANA", "AXS", "CHZ", "EOS", "XTZ", "ZEC", "BAT", "COMP")
AMOUNT = 15.0
MAKER = 0.003
TAKER = 0.007
STEP = 900
SCAN_INTERVAL = 600
report = {"state": "Coletando dados", "rows": []}


def bars(data, end):
    keys = ("t", "o", "h", "l", "c")
    rows = (zip(*(data[k] for k in keys)) if isinstance(data, dict)
            else ([bar[k] for k in keys] for bar in data))
    history = {}
    for stamp, opening, high, low, close in rows:
        stamp = int(stamp)
        o, h, low, c = map(float, (opening, high, low, close))
        if (end - 7 * 86400 <= stamp < end and stamp % STEP == 0
                and 0 < low <= min(o, c) <= max(o, c) <= h and math.isfinite(h)):
            history[stamp] = (stamp, o, h, low, c)
    return sorted(history.values())


def replay(history, spread, strategy, maker):
    target = 1.05 if strategy == "Impulso" else 1.03
    entry = None
    pnl = 0.0
    wins = closed = missed = 0
    fee = MAKER if maker else TAKER
    filtered = strategy == "Queda avaliada"
    trailing = filtered or strategy == "Saída móvel"
    rejected = 0
    direct = filtered or strategy in ("Queda direta", "Alvo 3% líquido", "Saída móvel")
    stop = None
    if direct:
        target = (1.03 if strategy == "Alvo 3% líquido" else 1.01) * (1 + fee) / ((1 - spread/2) * (1 - TAKER))
    lookback = 2 if direct else 4
    for i in range(lookback, len(history)):
        t, opening, high, low, close = history[i]
        just_filled = False
        if entry is None:
            if t - history[i-lookback][0] != lookback * STEP:
                continue
            prev = history[i-lookback:i]
            last = prev[-1][4]
            if direct:
                threshold = prev[-2][4] * 0.98
                signal = last <= threshold and opening <= threshold
            elif strategy == "Queda":
                signal = last <= sum(row[4] for row in prev) / 4 * 0.98 and last > prev[-1][1]
            else:
                signal = last > max(row[2] for row in prev[:-1])
            if not signal:
                continue
            if maker:
                limit = (min(last, opening) if direct else last) * (1 - spread/2)
                if filtered and (opening*(1+spread/2) > threshold or prev[-2][4] < limit*target):
                    rejected += 1
                    continue
                if opening <= limit or low >= limit:
                    missed += 1
                    continue
                entry = limit
                just_filled = True
            else:
                entry = opening * (1 + spread/2)
            stop = entry * 0.985
        # Stop first on ambiguous bars. A high may precede a limit fill.
        if low <= stop:
            exit_price = min(opening, stop)
        elif trailing:
            # A new stop can only be used on the next bar.
            if close >= entry * target:
                stop = max(stop, close * .99)
                if filtered:
                    stop = max(stop, entry * target * 1.005 / 1.01)
            continue
        elif not just_filled and high >= entry * target:
            exit_price = entry * target
        else:
            continue
        net_price = exit_price * (1 - spread/2) * (1 - TAKER)
        result = AMOUNT * (net_price / (entry * (1 + fee)) - 1)
        pnl += result
        closed += 1
        wins += int(result > 0)
        entry = None
    return dict(strategy=strategy, kind="Limitada" if maker else "Mercado",
                closed=closed, wins=wins, missed=missed, rejected=rejected, pnl=round(pnl, 5), open=entry is not None)


def scan(market):
    end = int(time.time()) // STEP * STEP
    rules = market("symbols")
    rows = []
    errors = []
    unavailable = []
    checked = 0
    for asset in PAIRS:
        pair = asset + "-BRL"
        if pair not in rules["symbol"]:
            continue
        try:
            checked += 1
            index = rules["symbol"].index(pair)
            if rules["exchange-traded"][index] is not True:
                unavailable.append(pair)
                continue
            minimum = float(rules["min-cost"][index])
            time.sleep(1.5)
            book = market(pair + "/orderbook")
            if not book["asks"] or not book["bids"]:
                unavailable.append(pair)
                continue
            ask, supply, bid, demand = prices(book)
            spread = ask / bid - 1
            qty = AMOUNT / (1 + TAKER) / ask
            if (spread > 0.01 + 1e-12 or qty > min(supply, demand)
                    or qty < float(rules["min-volume"][index]) or qty * bid * .985 < minimum):
                continue
            time.sleep(1.5)
            history = bars(market("candles", symbol=pair, resolution="15m",
                                  to=end - 1, countback=672), end)
            if len(history) < 96 or history[-1][0] < end - 2 * STEP:
                continue
            results = [replay(history, spread, rule, maker)
                       for rule in ("Queda direta", "Queda", "Rompimento", "Impulso") for maker in (True, False)]
            exits = [results[0]] + [replay(history, spread, rule, True)
                                  for rule in ("Alvo 3% líquido", "Saída móvel", "Queda avaliada")]
            print("FILTER_SIM", pair, "rejected", exits[-1]["rejected"], flush=True)
            print("EXIT_SIM", pair, "closed/net/open",
                  [(r["closed"], round(r["pnl"], 4), r["open"]) for r in exits], flush=True)
            print("HIST_SIM", pair, "spread_pct", round(spread*100, 3),
                  "closed/net", [(r["closed"], round(r["pnl"], 3)) for r in results], flush=True)
            rows.append(dict(pair=pair, spread=round(spread*100, 4), start=history[0][0],
                             count=len(history), results=results, exits=exits, ask=ask, bid=bid,
                             previous=history[-2][4], last=history[-1][4],
                             continuous=(history[-2][0] == end-2*STEP and history[-1][0] == end-STEP)))
        except (OSError, ValueError, TypeError, IndexError, KeyError, ArithmeticError) as exc:
            print("PAIR_READ", pair, type(exc).__name__,
                  getattr(getattr(exc, "response", None), "status_code", None), flush=True)
            errors.append(pair)
    print("NO_MARKET", len(unavailable), unavailable, flush=True)
    return dict(state="Concluído" if rows else "Sem amostra elegível", rows=rows,
                checked=checked, unavailable=unavailable, candidates=len(PAIRS), errors=errors, end=end, updated=int(time.time()))


def run(market):
    global report
    time.sleep(18)
    while True:
        started = time.monotonic()
        try:
            report = scan(market)
            print("RESEARCH", report["state"], len(report["rows"]), flush=True)
        except Exception as exc:
            report = dict(report, state="Falha na atualização")
            print("RESEARCH_ERROR", type(exc).__name__, flush=True)
        time.sleep(max(0, SCAN_INTERVAL - (time.monotonic() - started)))
