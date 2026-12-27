#!/usr/bin/env python3
"""AI Trader v2: paper trading (WIRTUALNE pieniądze), bez prawdziwych zleceń.

Każde uruchomienie: pobiera świece z Binance, pilnuje SL/TP, ocenia setupy 0-100,
raz na dobę robi backtest i zapisuje stronę do public/index.html.
"""
import bisect, html, json, os, time, urllib.request

VERSION = "2.0"
SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
START = 10_000.0
RISK = 0.005            # 0,5% kapitału na transakcję
DAY_LOSS = 0.02         # po -2% w ciągu dnia brak nowych pozycji
MAX_OPEN = 3
MAX_SAME_SIDE = 2       # BTC, ETH i SOL są mocno skorelowane
MIN_SCORE = 80
MIN_RR = 2.0
FEE, SLIP = 0.001, 0.0005
BACKTEST_DAYS = 90
TF = {"15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}
API_KEY = os.environ.get("ANTHROPIC_API_KEY")
MODEL = os.environ.get("MODEL", "claude-haiku-5-5")


# ---------- dane ----------
def http_json(url, body=None, headers=None):
    req = urllib.request.Request(url, json.dumps(body).encode() if body else None, headers or {})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def candles(sym, tf, count):
    """Ostatnie `count` ZAMKNIĘTYCH świec: (czas_zamknięcia, o, h, l, c, v)."""
    out, end = {}, int(time.time() * 1000)
    while len(out) < count:
        rows = http_json("https://data-api.binance.vision/api/v3/klines?"
                         f"symbol={sym}&interval={tf}&limit=1000&endTime={end}")
        if not rows:
            break
        for k in rows:
            if k[6] < time.time() * 1000:
                out[k[0]] = (k[6] / 1000,) + tuple(float(x) for x in k[1:6])
        end = rows[0][0] - 1
        if len(rows) < 1000:
            break
    return [out[k] for k in sorted(out)][-count:]


# ---------- wskaźniki ----------
def ema(x, n):
    out, k = [x[0]], 2 / (n + 1)
    for v in x[1:]:
        out.append(out[-1] + k * (v - out[-1]))
    return out


def rsi(c, n=14):
    d = [b - a for a, b in zip(c[-n - 1:-1], c[-n:])]
    up, down = sum(x for x in d if x > 0), -sum(x for x in d if x < 0)
    return 50.0 if up + down == 0 else 100 * up / (up + down)


def atr_adx(c, n=14):
    tr, pdm, mdm = [], [], []
    for p, x in zip(c, c[1:]):
        up, dn = x[2] - p[2], p[3] - x[3]
        tr.append(max(x[2] - x[3], abs(x[2] - p[4]), abs(x[3] - p[4])))
        pdm.append(up if up > dn and up > 0 else 0)
        mdm.append(dn if dn > up and dn > 0 else 0)
    st, sp, sm, sa = [ema(s, 2 * n - 1) for s in (tr, pdm, mdm, tr)]
    dx = [100 * abs(p - m) / (p + m) if p + m else 0 for p, m in zip(sp, sm)]
    return sa[-1], ema(dx, 2 * n - 1)[-1]


def swings(c, w=3):
    """Potwierdzone szczyty i dołki (potrzebują `w` świec po prawej)."""
    hi, lo = [], []
    for i in range(w, len(c) - w):
        part = c[i - w:i + w + 1]
        if c[i][2] == max(x[2] for x in part):
            hi.append(c[i][2])
        if c[i][3] == min(x[3] for x in part):
            lo.append(c[i][3])
    return hi, lo


def trend(c):
    closes = [x[4] for x in c]
    fast, slow = ema(closes, 20), ema(closes, 50)
    if closes[-1] > slow[-1] and fast[-1] > slow[-1]:
        return "UP"
    if closes[-1] < slow[-1] and fast[-1] < slow[-1]:
        return "DOWN"
    return "RANGE"


def structure(c):
    hi, lo = swings(c)
    if len(hi) < 2 or len(lo) < 2:
        return "brak"
    if hi[-1] > hi[-2] and lo[-1] > lo[-2]:
        return "HH/HL"
    if hi[-1] < hi[-2] and lo[-1] < lo[-2]:
        return "LH/LL"
    return "mieszana"


def context(d1, h4, h1):
    atr, adx = atr_adx(h1)
    closes = [x[4] for x in h1]
    macd = [a - b for a, b in zip(ema(closes, 12), ema(closes, 26))]
    hi, lo = swings(h1)
    ratio = atr / closes[-1]
    regime = ("chaotyczny" if ratio > 0.03 else "niska zmienność" if ratio < 0.002
              else "trend" if adx >= 25 else "konsolidacja")
    return {"d1": trend(d1), "h4": trend(h4), "h1": trend(h1), "struct": structure(h1),
            "atr": atr, "adx": adx, "rsi": rsi(closes), "hist": macd[-1] - ema(macd, 9)[-1],
            "highs": hi[-6:] + [d1[-1][2], max(x[2] for x in d1[-7:])],
            "lows": lo[-6:] + [d1[-1][3], min(x[3] for x in d1[-7:])], "regime": regime}


# ---------- ocena setupu ----------
def evaluate(ctx, m15):
    """Zwraca najlepszy z LONG/SHORT: punktacja, SL, cele i powody."""
    last, prev = m15[-1], m15[-2]
    _, o, h, l, c, v = last
    atr, rng = ctx["atr"], (h - l) or 1e-9
    avg_vol = sum(x[5] for x in m15[-21:-1]) / 20
    t15 = trend(m15)
    best = None
    for side, d in (("LONG", 1), ("SHORT", -1)):
        want = "UP" if d == 1 else "DOWN"
        levels_stop = ctx["lows"] if d == 1 else ctx["highs"]
        levels_tp = ctx["highs"] if d == 1 else ctx["lows"]
        recent, before = m15[-8:], m15[-40:-8]
        if d == 1:
            extreme = min(x[3] for x in recent)
            sweep = extreme < min(x[3] for x in before) < c
            wick = (min(o, c) - l) / rng
            engulf = c > o and prev[4] < prev[1] and c > prev[1]
            strong = c > o and (c - l) / rng > 0.75
        else:
            extreme = max(x[2] for x in recent)
            sweep = extreme > max(x[2] for x in before) > c
            wick = (h - max(o, c)) / rng
            engulf = c < o and prev[4] > prev[1] and c < prev[1]
            strong = c < o and (h - c) / rng > 0.75
        stop = extreme - d * 0.5 * atr          # SL za ostatnim ekstremum + bufor ATR
        risk = d * (c - stop)
        if risk <= 0:
            continue
        ahead = sorted((x for x in levels_tp if d * (x - c) > 0.5 * atr), key=lambda x: d * x)
        rr = d * (ahead[0] - c) / risk if ahead else 3.0
        near = any(abs(extreme - x) <= atr for x in levels_stop)
        cost_r = 2 * (FEE + SLIP) * c / risk    # koszty jako część ryzyka
        points = {
            "trend 1D/4H": 15 if ctx["d1"] == ctx["h4"] == want else 7 if ctx["h4"] == want else 0,
            "struktura": 15 if ctx["struct"] == ("HH/HL" if d == 1 else "LH/LL") else 0,
            "strefa": 10 if near else 0,
            "sweep": 10 if sweep else 0,
            "wolumen": 10 if v > 1.2 * avg_vol else 5 if v > avg_vol else 0,
            "momentum": (5 if d * ctx["hist"] > 0 else 0) + (5 if 0 < d * (ctx["rsi"] - 50) < 22 else 0),
            "świeca": 10 if engulf or wick > 0.5 else 7 if strong else 0,
            "R/R": 10 if rr >= MIN_RR else 0,
            "niższe TF": 5 if t15 == want else 0,
            "koszty/rynek": 5 if cost_r < 0.25 and ctx["regime"] in ("trend", "konsolidacja") else 0,
        }
        veto = []
        if rr < MIN_RR:
            veto.append(f"R/R {rr:.1f} < {MIN_RR:.0f}")
        if ctx["h4"] != want:
            veto.append("4H nie wspiera")
        if cost_r > 0.4:
            veto.append("koszty zbyt duże wobec SL")
        if ctx["regime"] == "chaotyczny":
            veto.append("rynek chaotyczny")
        sig = {"side": side, "score": sum(points.values()), "points": points, "stop": stop,
               "tp1": c + d * risk, "tp2": c + d * max(MIN_RR, min(rr, 3.0)) * risk,
               "rr": rr, "veto": veto, "price": c}
        if best is None or (not sig["veto"], sig["score"]) > (not best["veto"], best["score"]):
            best = sig
    return best


# ---------- portfel i ryzyko (wspólne dla paper tradingu i backtestu) ----------
def new_book():
    return {"cash": START, "open": {}, "closed": [], "day": "", "day_start": START,
            "peak": START, "max_dd": 0.0, "marks": {}}


def equity(b):
    return b["cash"] + sum(p["d"] * (b["marks"].get(s, p["entry"]) - p["entry"]) * p["qty"]
                           for s, p in b["open"].items())


def roll_day(b, t):
    day = time.strftime("%Y-%m-%d", time.gmtime(t))
    if day != b["day"]:
        b["day"], b["day_start"] = day, equity(b)


def open_position(b, sym, sig, price, t, min_score=MIN_SCORE):
    d = 1 if sig["side"] == "LONG" else -1
    entry = price * (1 + d * SLIP)
    risk = d * (entry - sig["stop"])
    if sig["veto"] or sig["score"] < min_score or risk <= 0:
        return "warunki wejścia niespełnione"
    if sym in b["open"] or len(b["open"]) >= MAX_OPEN:
        return "limit pozycji"
    if sum(p["d"] == d for p in b["open"].values()) >= MAX_SAME_SIDE:
        return "filtr korelacji"
    eq = equity(b)
    # limit dzienny liczony razem z ryzykiem otwartych pozycji
    at_risk = sum(max(0, p["d"] * (p["entry"] - p["stop"])) * p["qty"] for p in b["open"].values())
    if b["day_start"] - eq + at_risk + eq * RISK > b["day_start"] * DAY_LOSS:
        return "limit dziennej straty"
    free = eq - sum(p["entry"] * p["qty"] for p in b["open"].values())   # bez dźwigni
    qty = min(eq * RISK / (risk + 2 * (FEE + SLIP) * entry), max(free, 0) / entry)
    if qty * entry < 10:
        return "pozycja zbyt mała"
    b["cash"] -= qty * entry * FEE
    b["open"][sym] = {"d": d, "side": sig["side"], "entry": entry, "qty": qty, "stop": sig["stop"],
                      "tp1": sig["tp1"], "tp2": sig["tp2"], "risk_usd": qty * risk, "t": t,
                      "pnl": -qty * entry * FEE, "score": sig["score"], "half": False,
                      "mfe": 0.0, "mae": 0.0, "points": sig["points"], "version": VERSION}
    return None


def close_part(b, sym, qty, level, why, t):
    p = b["open"][sym]
    price = level * (1 - p["d"] * SLIP)
    pnl = p["d"] * (price - p["entry"]) * qty - price * qty * FEE
    b["cash"] += pnl
    p["pnl"] += pnl
    p["qty"] -= qty
    if p["qty"] <= 1e-12:
        del b["open"][sym]
        b["closed"].append({"sym": sym, "side": p["side"], "t_open": p["t"], "t_close": t,
                            "entry": p["entry"], "exit": price, "why": why, "pnl": p["pnl"],
                            "r": p["pnl"] / p["risk_usd"], "score": p["score"],
                            "mfe_r": p["mfe"], "mae_r": p["mae"], "version": p["version"]})


def manage(b, sym, candle):
    t, o, h, l, c, _ = candle
    b["marks"][sym] = c
    p = b["open"].get(sym)
    if not p or t <= p["t"]:
        return
    d = p["d"]
    worst, best = (l, h) if d == 1 else (h, l)
    r = p["risk_usd"] / (p["qty"] * (2 if p["half"] else 1))
    p["mfe"] = max(p["mfe"], d * (best - p["entry"]) / r)
    p["mae"] = max(p["mae"], d * (p["entry"] - worst) / r)
    if d * (worst - p["stop"]) <= 0:            # gdy w świecy był i SL i TP, zakładamy SL
        fill = o if d * (o - p["stop"]) < 0 else p["stop"]
        close_part(b, sym, p["qty"], fill, "BE" if p["half"] else "SL", t)
        return
    if not p["half"] and d * (best - p["tp1"]) >= 0:
        close_part(b, sym, p["qty"] / 2, p["tp1"], "TP1", t)
        p["half"], p["stop"] = True, p["entry"]
    if d * (best - p["tp2"]) >= 0:
        close_part(b, sym, p["qty"], p["tp2"], "TP2", t)


def track_dd(b):
    eq = equity(b)
    b["peak"] = max(b["peak"], eq)
    b["max_dd"] = max(b["max_dd"], 1 - eq / b["peak"])


def stats(b):
    r = [x["pnl"] for x in b["closed"]]
    wins, losses = [x for x in r if x > 0], [x for x in r if x <= 0]
    return {"transakcje": len(r),
            "win rate %": round(100 * len(wins) / len(r), 1) if r else None,
            "profit factor": round(sum(wins) / -sum(losses), 2) if sum(losses) else None,
            "średnio na transakcję $": round(sum(r) / len(r), 2) if r else None,
            "średni zysk $": round(sum(wins) / len(wins), 2) if wins else None,
            "średnia strata $": round(sum(losses) / len(losses), 2) if losses else None,
            "max spadek %": round(100 * b["max_dd"], 2),
            "wynik %": round(100 * (equity(b) / START - 1), 2)}


# ---------- backtest ----------
def backtest():
    need = BACKTEST_DAYS * 96
    data = {s: {tf: candles(s, tf, need * 900 // sec + 200) for tf, sec in TF.items()} for s in SYMBOLS}
    times = {s: {tf: [x[0] for x in data[s][tf]] for tf in TF} for s in SYMBOLS}
    index = {s: {x[0]: i for i, x in enumerate(data[s]["15m"])} for s in SYMBOLS}
    timeline = sorted({t for s in SYMBOLS for t in times[s]["15m"][-need:]})
    books = {m: new_book() for m in (70, MIN_SCORE)}   # 70 tylko dla porównania
    cache = {}
    for t in timeline:
        for s in SYMBOLS:
            i = index[s].get(t)
            if i is None or i < 60:
                continue
            for b in books.values():
                roll_day(b, t)
                manage(b, s, data[s]["15m"][i])
            # tylko świece zamknięte do chwili t (bez podglądania przyszłości)
            ends = {tf: bisect.bisect_right(times[s][tf], t) for tf in ("1d", "4h", "1h")}
            if min(ends.values()) < 60:
                continue
            key = (s, ends["1h"], ends["4h"], ends["1d"])
            if cache.get(s, (None,))[0] != key:
                cache[s] = (key, context(*(data[s][tf][ends[tf] - 200 if ends[tf] > 200 else 0:ends[tf]]
                                           for tf in ("1d", "4h", "1h"))))
            sig = evaluate(cache[s][1], data[s]["15m"][max(0, i - 99):i + 1])
            if sig:
                for m, b in books.items():
                    open_position(b, s, sig, sig["price"], t, m)
        for b in books.values():
            track_dd(b)
    return {f"próg {m}": stats(b) for m, b in books.items()}


# ---------- AI (może tylko ZAWETOWAĆ, nie omija zasad ryzyka) ----------
def ai_check(sym, ctx, sig):
    if not API_KEY:
        return True, "reguły punktowe (bez AI)"
    try:
        prompt = ("Oceń setup z paper tradingu. Możesz go tylko odrzucić lub przepuścić. "
                  f"{json.dumps({'symbol': sym, 'context': ctx, 'signal': sig}, ensure_ascii=False)}\n"
                  'Odpowiedz tylko JSON: {"approve": true, "reason": "krótko po polsku"}')
        r = http_json("https://api.anthropic.com/v1/messages",
                      {"model": MODEL, "max_tokens": 2000,
                       "messages": [{"role": "user", "content": prompt}]},
                      {"x-api-key": API_KEY, "anthropic-version": "2023-06-01",
                       "content-type": "application/json"})
        text = "".join(x.get("text", "") for x in r["content"] if x["type"] == "text")
        j = json.loads(text[text.index("{"):text.rindex("}") + 1])
        return j.get("approve") is True, str(j.get("reason", ""))[:300]
    except Exception as e:                      # brak odpowiedzi AI = brak wejścia
        return False, f"błąd AI: {type(e).__name__}"


# ---------- jeden przebieg ----------
def load():
    try:
        with open("state.json", encoding="utf-8") as f:
            s = json.load(f)
        if s.get("v") == 2:
            return s
    except FileNotFoundError:
        pass
    return {"v": 2, "book": new_book(), "last": {}, "analysis": {}, "history": [],
            "backtest": None, "backtest_t": 0, "error": ""}


def step(s):
    b = s["book"]
    for sym in SYMBOLS:
        data = {tf: candles(sym, tf, 200) for tf in TF}
        m15 = data["15m"]
        seen = s["last"].get(sym)
        roll_day(b, time.time())
        for x in m15:
            if seen and x[0] > seen:
                manage(b, sym, x)
        b["marks"][sym] = m15[-1][4]
        s["last"][sym] = m15[-1][0]
        if time.time() - m15[-1][0] > 3600:
            raise RuntimeError(f"nieaktualne dane {sym}")
        ctx = context(data["1d"], data["4h"], data["1h"])
        sig = evaluate(ctx, m15[-100:])
        status, why = "WAIT", "brak setupu"
        if sig:
            if sig["veto"]:
                status, why = "REJECTED", ", ".join(sig["veto"])
            elif sig["score"] < MIN_SCORE:
                why = f"punktacja {sig['score']} < {MIN_SCORE}"
            elif seen != m15[-1][0] and sym not in b["open"]:
                ok, why = ai_check(sym, ctx, sig)
                if ok:
                    refusal = open_position(b, sym, sig, m15[-1][4], m15[-1][0])
                    status, why = ("REJECTED", refusal) if refusal else ("READY", why)
                else:
                    status = "REJECTED"
        s["analysis"][sym] = {
            "symbol": sym, "decision": sig["side"] if status == "READY" else "NO TRADE",
            "score": sig["score"] if sig else 0, "kierunek": sig["side"] if sig else None,
            "trend_1d": ctx["d1"], "trend_4h": ctx["h4"], "trend_1h": ctx["h1"],
            "market_structure": ctx["struct"], "market_regime": ctx["regime"],
            "reason": why, "decision_status": status}
    track_dd(b)
    s["history"] = (s["history"] + [[time.time(), equity(b)]])[-5000:]
    if time.time() - s["backtest_t"] > 86400:
        s["backtest"], s["backtest_t"] = backtest(), time.time()


# ---------- strona ----------
def render(s):
    b, e = s["book"], html.escape
    when = lambda t: time.strftime("%d.%m %H:%M UTC", time.gmtime(t))

    def table(rows):
        if not rows:
            return "<p class=dim>brak</p>"
        head = "".join(f"<th>{e(str(k))}" for k in rows[0])
        body = "".join("<tr>" + "".join(f"<td>{e('–' if v is None else str(v))}" for v in r.values())
                       for r in rows)
        return f"<div class=scroll><table><tr>{head}{body}</table></div>"

    cards = "".join(
        f"<div class=card><b>{e(a['symbol'])}</b> · {e(a['decision_status'])} · {a['score']}/100<br>"
        f"<span class=dim>1D {a['trend_1d']} · 4H {a['trend_4h']} · 1H {a['trend_1h']} · "
        f"{e(a['market_structure'])} · {e(a['market_regime'])}</span><br>{e(a['reason'])}</div>"
        for a in s["analysis"].values())
    ys = [y for _, y in s["history"]]
    line = ""
    if len(ys) > 1:
        lo, hi = min(ys), max(ys)
        line = " ".join(f"{i * 600 / (len(ys) - 1):.1f},{140 - (y - lo) / ((hi - lo) or 1) * 130:.1f}"
                        for i, y in enumerate(ys))
    opened = [{"para": k, "kierunek": p["side"], "wejście": round(p["entry"], 2),
               "SL": round(p["stop"], 2), "TP2": round(p["tp2"], 2), "punkty": p["score"]}
              for k, p in b["open"].items()]
    closed = [{"zamknięto": when(x["t_close"]), "para": x["sym"], "kierunek": x["side"],
               "powód": x["why"], "wynik $": round(x["pnl"], 2), "R": round(x["r"], 2)}
              for x in b["closed"][-20:][::-1]]
    bt = [{"wariant": k, **v} for k, v in (s["backtest"] or {}).items()]
    eq = equity(b)
    return f"""<!doctype html><html lang=pl><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><meta http-equiv=refresh content=300>
<title>AI Trader</title><style>
body{{font:15px system-ui;background:#0f1115;color:#e8e8e8;max-width:760px;margin:auto;padding:14px}}
.dim{{color:#999}}.card{{background:#171a21;border-radius:10px;padding:10px;margin:8px 0}}
.scroll{{overflow-x:auto}}td,th{{padding:4px 8px;text-align:left;white-space:nowrap}}
svg{{width:100%;background:#171a21}}.big{{font-size:34px;font-weight:700}}</style>
<h2>AI Trader v2 <span class=dim>(wirtualne $)</span></h2>
<div class=big>${eq:.2f}</div><div class=dim>{(eq / START - 1) * 100:+.2f}% · aktualizacja {when(time.time())}</div>
<p style=color:#f77>{e(s['error'])}</p>
<svg viewBox="0 0 600 150"><polyline fill=none stroke="#4ade80" stroke-width=2 points="{line}"/></svg>
<h3>Analiza</h3>{cards}<h3>Otwarte pozycje</h3>{table(opened)}<h3>Dziennik</h3>{table(closed)}
<h3>Wyniki na żywo</h3>{table([stats(b)])}
<h3>Backtest {BACKTEST_DAYS} dni</h3>{table(bt)}
<p class=dim>Próg 70 jest tylko do porównania. Wynik z przeszłości nie gwarantuje zysku.</p></html>"""


def main():
    s = load()
    s["error"] = ""
    try:
        step(s)
    except Exception as e:
        s["error"] = f"{type(e).__name__}: {e}"
        print(s["error"])
    with open("state.json", "w", encoding="utf-8") as f:
        json.dump(s, f)
    os.makedirs("public", exist_ok=True)
    with open("public/index.html", "w", encoding="utf-8") as f:
        f.write(render(s))


if __name__ == "__main__":
    main()
