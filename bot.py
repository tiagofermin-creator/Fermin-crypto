import os, time, sqlite3, json, threading, datetime
import requests
from flask import Flask, jsonify
from openai import OpenAI

CAPITAL=float(os.getenv('CAPITAL_BRL','100'))
TP=float(os.getenv('TAKE_PROFIT_PCT','3'))/100
SL=float(os.getenv('STOP_LOSS_PCT','1.5'))/100
DAILY=float(os.getenv('DAILY_LOSS_PCT','3'))/100
FEE=0.001
INTERVAL=max(60,int(os.getenv('INTERVAL_SECONDS','120')))
DB=os.getenv('DB_PATH','/data/bot.sqlite')
os.makedirs(os.path.dirname(os.path.abspath(DB)),exist_ok=True)
app=Flask(__name__)
lock=threading.RLock()
error=None
BASE='https://api.binance.com'

def api(path, **params):
    response = requests.get(BASE + path, params=params, timeout=15)
    if not response.ok:
        print(f"Binance public GET {path}: HTTP {response.status_code}", flush=True)
        raise RuntimeError(f"BINANCE_HTTP_{response.status_code}")
    return response.json()

def load():
    with sqlite3.connect(DB) as c:
        c.execute('CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY, payload TEXT)')
        row=c.execute('SELECT payload FROM state WHERE id=1').fetchone()
        return json.loads(row[0]) if row else dict(cash=CAPITAL,position=None,trades=[],day='',day_start=CAPITAL,equity=CAPITAL,halt=False,updated=None)

def save(s):
    with sqlite3.connect(DB) as c:
        c.execute('INSERT OR REPLACE INTO state VALUES (1,?)',(json.dumps(s),))

# Agent 1: public market data, only active BRL spot pairs.
def monitor():
    info=api('/api/v3/exchangeInfo')
    allowed={x['symbol'] for x in info['symbols'] if x['status']=='TRADING' and x['quoteAsset']=='BRL' and x.get('isSpotTradingAllowed')}
    tickers=api('/api/v3/ticker/24hr')
    return sorted([x for x in tickers if x['symbol'] in allowed and float(x['quoteVolume'])>100000],key=lambda x:float(x['quoteVolume']),reverse=True)[:8]

# Agent 2: closed five-minute candles, momentum and trend.
def analyze(symbol):
    candles=api('/api/v3/klines',symbol=symbol,interval='5m',limit=32)[:-1]
    p=[float(x[4]) for x in candles]
    if len(p)<25:return None
    fast=sum(p[-5:])/5; slow=sum(p[-20:])/20
    momentum=p[-1]/p[-4]-1
    return dict(symbol=symbol,momentum=momentum,trend=fast/slow-1)

# Agent 3: deterministic candidate selection; optional AI veto, never execution.
def strategy(rows):
    candidates=[r for r in rows if r and r['trend']>0 and 0.002<r['momentum']<0.02]
    if not candidates:return None
    best=max(candidates,key=lambda r:r['trend']+r['momentum'])
    if os.getenv('OPENAI_API_KEY'):
        client=OpenAI(timeout=15,max_retries=0)
        result=client.chat.completions.create(model=os.getenv('OPENAI_MODEL','gpt-4.1-mini'),messages=[{'role':'system','content':'Evaluate this simulated momentum signal conservatively. Reply only APPROVE or REJECT. Reject if uncertain.'},{'role':'user','content':json.dumps(best)}],max_tokens=10)
        if result.choices[0].message.content.strip()!='APPROVE':return None
    return best['symbol']

def price(symbol):return float(api('/api/v3/ticker/price',symbol=symbol)['price'])

def stamp():return datetime.datetime.now(datetime.timezone.utc).isoformat()

# Agent 4: risk limits, mark to market, daily latch (UTC).
def risk(s,p):
    pos=s['position']; equity=s['cash']+(pos['qty']*p*(1-FEE) if pos else 0)
    day=stamp()[:10]
    if s['day']!=day:s.update(day=day,day_start=equity,halt=False)
    s['equity']=equity
    if equity<=s['day_start']*(1-DAILY):s['halt']=True
    if pos:
        change=p/pos['entry']-1
        if s['halt']:return 'DAILY_LIMIT'
        if change<=-SL:return 'STOP_LOSS'
        if change>=TP:return 'TAKE_PROFIT'
    return None

# Agent 5: paper ledger only. No signed endpoints or live order code.
def execute(s,side,symbol,p,reason):
    if side=='BUY':
        budget=min(s['cash'],s['equity']*0.25)
        if budget<10:return
        qty=budget*(1-FEE)/p
        s['cash']-=budget;s['position']=dict(symbol=symbol,qty=qty,entry=p,cost=budget)
        pnl=None
    else:
        pos=s['position']; proceeds=pos['qty']*p*(1-FEE);pnl=proceeds-pos['cost'];s['cash']+=proceeds;s['position']=None
    s['trades']=(s['trades']+[dict(time=stamp(),side=side,symbol=symbol,price=p,reason=reason,pnl=pnl)])[-200:]

def tick():
    s=load();pos=s['position'];p=price(pos['symbol']) if pos else 0
    reason=risk(s,p)
    if reason:execute(s,'SELL',pos['symbol'],p,reason)
    elif not pos and not s['halt']:
        symbol=strategy([analyze(x['symbol']) for x in monitor()])
        if symbol:
            p=price(symbol);execute(s,'BUY',symbol,p,'MOMENTUM')
    risk(s,p);s['updated']=stamp();save(s)

def loop():
    global error
    while True:
        try:
            with lock:tick()
            error=None
        except Exception as e:
            error=type(e).__name__;print('Cycle failed:',error,flush=True)
        time.sleep(INTERVAL)

@app.get('/health')
def health():return {'mode':'PAPER','error':error}

@app.get('/')
def dashboard():
    return '''<!doctype html><html lang="pt-BR"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Fermin Crypto Bot</title><style>body{font:16px system-ui;background:#111827;color:#f3f4f6;max-width:760px;margin:30px auto;padding:16px}h1{color:#fbbf24}pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#1f2937;padding:16px;border-radius:12px}</style><h1>Fermin Crypto Bot</h1><p>SIMULAÇÃO — nenhuma ordem real</p><pre id="out">Carregando...</pre><script>async function refresh(){try{let s=await(await fetch('/status')).json();document.getElementById('out').textContent=JSON.stringify(s,null,2)}catch(e){document.getElementById('out').textContent='Falha de conexão'}}refresh();setInterval(refresh,15000)</script></html>'''

@app.get('/status')
def status():
    with lock:s=load()
    return jsonify(mode='PAPER',error=error,**s)

if __name__=='__main__':
    threading.Thread(target=loop,daemon=True).start()
    app.run(host='0.0.0.0',port=int(os.getenv('PORT','8080')),debug=False,use_reloader=False)
