#!/usr/bin/env python3
"""AI trader na WIRTUALNE pieniądze. Uruchom: python bot.py  ->  http://localhost:8000

Ceny: publiczne API Binance. Decyzje: Claude (gdy ustawisz ANTHROPIC_API_KEY),
w przeciwnym razie prosta reguła ze średnich kroczących. Żadnych prawdziwych zleceń.
"""
import json, os, sys, threading, time, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
START_CASH = 10_000.0
DECIDE_EVERY = 14 * 60   # sekundy między decyzjami AI
CHECK_EVERY = 30         # sekundy między sprawdzeniem cen i stop-lossów
FEE = 0.001              # prowizja 0,1%
SLIPPAGE = 0.0005        # poślizg 0,05%
STOP_LOSS = 0.03         # sprzedaj przy -3% od średniej ceny zakupu
MAX_POSITION = 0.30      # maks. 30% portfela w jednej walucie
MIN_ORDER = 10.0
API_KEY = os.environ.get("ANTHROPIC_API_KEY")
MODEL = os.environ.get("MODEL", "claude-haiku-5-5")
STATE_FILE = "state.json"

lock = threading.Lock()


def new_state():
    return {"cash": START_CASH, "positions": {}, "trades": [], "history": [],
            "thoughts": [], "bench": None, "prices": {}, "error": "", "last_decision": 0}


def load():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    return new_state()


def save(s):
    with open(STATE_FILE + ".tmp", "w", encoding="utf-8") as f:
        json.dump(s, f)
    os.replace(STATE_FILE + ".tmp", STATE_FILE)


def http_json(url, body=None, headers=None):
    req = urllib.request.Request(url, json.dumps(body).encode() if body else None, headers or {})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def get_closes(symbol):
    url = f"https://data-api.binance.vision/api/v3/klines?symbol={symbol}&interval=5m&limit=48"
    return [float(k[4]) for k in http_json(url)]


def equity(s):
    return s["cash"] + sum(p["qty"] * s["prices"][sym] for sym, p in s["positions"].items())


def buy(s, sym, usd, why):
    price = s["prices"][sym] * (1 + SLIPPAGE)
    held = s["positions"].get(sym, {"qty": 0.0, "avg": 0.0})
    room = MAX_POSITION * equity(s) - held["qty"] * s["prices"][sym]
    usd = min(usd, room, s["cash"] / (1 + FEE))
    if not usd >= MIN_ORDER:
        return False
    qty = usd / price
    total = held["qty"] + qty
    s["positions"][sym] = {"qty": total, "avg": (held["qty"] * held["avg"] + usd) / total}
    s["cash"] -= usd * (1 + FEE)
    log_trade(s, "KUP", sym, qty, price, why)
    return True


def sell(s, sym, fraction, why):
    held = s["positions"].get(sym)
    if not held or not fraction > 0:
        return False
    price = s["prices"][sym] * (1 - SLIPPAGE)
    qty = held["qty"] * min(fraction, 1.0)
    s["cash"] += qty * price * (1 - FEE)
    held["qty"] -= qty
    if held["qty"] * price < 1:
        del s["positions"][sym]
    log_trade(s, "SPRZEDAJ", sym, qty, price, why)
    return True


def log_trade(s, side, sym, qty, price, why):
    s["trades"] = (s["trades"] + [{"t": time.time(), "side": side, "sym": sym,
                                   "qty": qty, "price": price, "why": why}])[-200:]


def stop_losses(s):
    for sym, p in list(s["positions"].items()):
        if s["prices"][sym] <= p["avg"] * (1 - STOP_LOSS):
            sell(s, sym, 1.0, "stop-loss")


def rule_decision(closes, s):
    orders = []
    for sym, c in closes.items():
        fast, slow = sum(c[-6:]) / 6, sum(c[-24:]) / 24
        if fast > slow * 1.002 and sym not in s["positions"]:
            orders.append({"symbol": sym, "action": "buy", "usd": 1500})
        elif fast < slow * 0.998 and sym in s["positions"]:
            orders.append({"symbol": sym, "action": "sell", "fraction": 1})
    return {"comment": "Reguła średnich (brak klucza API).", "orders": orders}


def ai_decision(closes, s):
    data = {"cash_usd": round(s["cash"], 2), "equity_usd": round(equity(s), 2),
            "positions": s["positions"], "closes_5m_oldest_first": closes}
    prompt = (
        "Zarządzasz wirtualnym portfelem krypto (tylko long, bez dźwigni). "
        f"Koszt jednej transakcji to ok. {100 * (FEE + SLIPPAGE):.2f}% w każdą stronę, "
        "więc handluj tylko przy wyraźnym powodzie; czekanie jest w porządku.\n"
        f"Dane: {json.dumps(data)}\n"
        'Odpowiedz wyłącznie JSON-em: {"comment": "krótko po polsku", "orders": '
        '[{"symbol": "BTCUSDT", "action": "buy", "usd": 500}, '
        '{"symbol": "ETHUSDT", "action": "sell", "fraction": 0.5}]}')
    r = http_json("https://api.anthropic.com/v1/messages",
                  {"model": MODEL, "max_tokens": 2000,
                   "messages": [{"role": "user", "content": prompt}]},
                  {"x-api-key": API_KEY, "anthropic-version": "2023-06-01",
                   "content-type": "application/json"})
    text = "".join(b.get("text", "") for b in r["content"] if b["type"] == "text")
    return json.loads(text[text.index("{"):text.rindex("}") + 1])


def apply_decision(s, decision):
    comment = str(decision.get("comment", ""))[:500]
    s["thoughts"] = (s["thoughts"] + [{"t": time.time(), "text": comment}])[-50:]
    for o in decision.get("orders", []):
        try:
            sym = o["symbol"]
            if sym not in SYMBOLS:
                continue
            if o["action"] == "buy":
                buy(s, sym, float(o["usd"]), comment)
            elif o["action"] == "sell":
                sell(s, sym, float(o["fraction"]), comment)
        except (KeyError, TypeError, ValueError):
            continue  # błędne zlecenie od modelu pomijamy


def tick(s):
    closes = {sym: get_closes(sym) for sym in SYMBOLS}
    with lock:
        s["prices"] = {sym: c[-1] for sym, c in closes.items()}
        s["error"] = ""
        if not s["bench"]:  # punkt odniesienia: kup po równo i trzymaj
            s["bench"] = {sym: START_CASH / len(SYMBOLS) / (s["prices"][sym] * (1 + FEE + SLIPPAGE))
                          for sym in SYMBOLS}
        stop_losses(s)
        due = time.time() - s["last_decision"] >= DECIDE_EVERY
        if due:
            s["last_decision"] = time.time()
    if due:
        # tylko ten wątek zmienia portfel, więc na odpowiedź AI czekamy bez blokady
        decision = ai_decision(closes, s) if API_KEY else rule_decision(closes, s)
        with lock:
            apply_decision(s, decision)
    with lock:
        bench = sum(q * s["prices"][sym] for sym, q in s["bench"].items())
        s["history"] = (s["history"] + [[time.time(), equity(s), bench]])[-20000:]
        save(s)


def loop(s):
    while True:
        try:
            tick(s)
        except Exception as e:  # błąd sieci lub API nie może zatrzymać bota
            with lock:
                s["error"] = f"{type(e).__name__}: {e}"
            print(s["error"])
        time.sleep(CHECK_EVERY)


PAGE = """<!doctype html><html lang="pl"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>AI Trader</title>
<style>
body{font:15px system-ui;background:#0f1115;color:#e8e8e8;max-width:720px;margin:auto;padding:16px}
.big{font-size:34px;font-weight:700}.dim{color:#999}svg{width:100%;height:200px;background:#171a21}
li{margin:6px 0}#err{color:#f77}
</style>
<h1>AI Trader <span class="dim">(wirtualne $)</span></h1>
<div class="big" id="eq">…</div><div id="sum" class="dim"></div><div id="err"></div>
<svg viewBox="0 0 600 200" preserveAspectRatio="none">
<polyline id="b" fill="none" stroke="#888" stroke-width="2"/>
<polyline id="a" fill="none" stroke="#4ade80" stroke-width="2"/></svg>
<div class="dim">zielony: bot · szary: kup i trzymaj</div>
<h3>Pozycje</h3><ul id="pos"></ul><h3>Myśli AI</h3><ul id="th"></ul><h3>Transakcje</h3><ul id="tr"></ul>
<script>
const $=id=>document.getElementById(id), f=n=>n.toFixed(2), when=t=>new Date(t*1000).toLocaleString('pl');
function list(id,rows){$(id).replaceChildren(...(rows.length?rows:['brak']).map(x=>{const l=document.createElement('li');l.textContent=x;return l}))}
async function refresh(){
 const s=await (await fetch('state')).json(); $('err').textContent=s.error;
 const h=s.history; if(!h.length)return;
 const [,eq,bench]=h[h.length-1];
 $('eq').textContent='$'+f(eq);
 $('sum').textContent=`wynik ${f((eq/s.start-1)*100)}% · kup i trzymaj ${f((bench/s.start-1)*100)}% · gotówka $${f(s.cash)}`;
 const all=h.flatMap(p=>[p[1],p[2]]), lo=Math.min(...all), hi=Math.max(...all), step=Math.ceil(h.length/600);
 const pts=h.filter((_,i)=>i%step==0);
 for(const [id,k] of [['a',1],['b',2]]) $(id).setAttribute('points',pts.map((p,i)=>`${i*600/Math.max(pts.length-1,1)},${190-(p[k]-lo)/(hi-lo||1)*180}`).join(' '));
 list('pos',Object.entries(s.positions).map(([k,p])=>`${k}: ${p.qty.toFixed(5)} (śr. $${f(p.avg)}, teraz $${f(s.prices[k])})`));
 list('th',s.thoughts.slice(-10).reverse().map(t=>`${when(t.t)}: ${t.text}`));
 list('tr',s.trades.slice(-20).reverse().map(t=>`${when(t.t)} ${t.side} ${t.sym} ${t.qty.toFixed(5)} po $${f(t.price)}`));
}
refresh(); setInterval(refresh,10000);
</script></html>"""


def run_once():
    """Jeden krok i zapis strony do public/ (dla GitHub Actions)."""
    s = load()
    try:
        tick(s)
    except Exception as e:
        s["error"] = f"{type(e).__name__}: {e}"
        print(s["error"])
        save(s)
    os.makedirs("public", exist_ok=True)
    with open("public/index.html", "w", encoding="utf-8") as f:
        f.write(PAGE)
    with open("public/state", "w", encoding="utf-8") as f:
        json.dump({**s, "start": START_CASH}, f)


def serve(s):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/state":
                with lock:
                    body, kind = json.dumps({**s, "start": START_CASH}), "application/json"
            elif self.path == "/":
                body, kind = PAGE, "text/html; charset=utf-8"
            else:
                return self.send_error(404)
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *args):
            pass

    print("Otwórz http://localhost:8000")
    ThreadingHTTPServer(("127.0.0.1", 8000), Handler).serve_forever()


if __name__ == "__main__":
    if "--once" in sys.argv:
        run_once()
        sys.exit()
    state = load()
    threading.Thread(target=loop, args=(state,), daemon=True).start()
    serve(state)
