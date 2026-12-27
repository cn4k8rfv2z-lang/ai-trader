#!/usr/bin/env python3
"""AI Trader v2: paper trading (WIRTUALNE pieniądze), bez prawdziwych zleceń.

Każde uruchomienie: pobiera świece z Binance, pilnuje SL/TP, ocenia setupy 0-100,
raz na dobę robi backtest i zapisuje stronę do public/index.html.
"""
import bisect, html, json, os, time, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor

VERSION = "5.1"
SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
FOREX = ["EURUSD=X", "GBPUSD=X", "AUDUSD=X", "NZDUSD=X"]   # tylko pary kwotowane w USD
OTHER = ["GC=F", "^GSPC", "^NDX", "^DJI"]                   # złoto, S&P 500, Nasdaq 100, Dow
MARKETS = SYMBOLS + FOREX + OTHER
NAMES = {"GC=F": "ZŁOTO", "^GSPC": "S&P500", "^NDX": "NASDAQ100", "^DJI": "DOW JONES"}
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


def costs(sym):
    """(prowizja, poślizg) dla danego rynku."""
    if sym in FOREX:
        return 0.00002, 0.00005
    if sym in OTHER:
        return 0.0001, 0.0001
    return FEE, SLIP


def yahoo(sym, tf, count):
    """Forex, złoto i indeksy (nieoficjalne API Yahoo, bywa opóźnione)."""
    interval, span = {"15m": ("15m", "1mo"), "1h": ("60m", "6mo"), "4h": ("60m", "6mo"),
                      "1d": ("1d", "2y")}[tf]
    r = http_json("https://query1.finance.yahoo.com/v8/finance/chart/"
                  f"{urllib.parse.quote(sym)}?interval={interval}&range={span}",
                  headers={"User-Agent": "Mozilla/5.0"})["chart"]["result"][0]
    q, step_s, rows = r["indicators"]["quote"][0], TF["1h" if tf == "4h" else tf], []
    for t, o, h, l, c, v in zip(r["timestamp"], q["open"], q["high"], q["low"], q["close"], q["volume"]):
        if None not in (o, h, l, c) and t + step_s <= time.time():
            rows.append((t + step_s, o, h, l, c, v or 0, (v or 0) / 2))
    if tf == "4h":
        groups = {}
        for x in rows:
            groups.setdefault(int((x[0] - 1) // 14400), []).append(x)
        rows = [(g[-1][0], g[0][1], max(x[2] for x in g), min(x[3] for x in g), g[-1][4],
                 sum(x[5] for x in g), sum(x[6] for x in g))
                for k, g in sorted(groups.items()) if (k + 1) * 14400 <= time.time()]
    return rows[-count:]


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
                out[k[0]] = (k[6] / 1000,) + tuple(float(x) for x in k[1:6]) + (float(k[9]),)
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


def stdev(x):
    m = sum(x) / len(x)
    return (sum((v - m) ** 2 for v in x) / len(x)) ** 0.5


def bos(c):
    """BOS = wybicie zgodne ze strukturą, CHoCH/MSS = wybicie przeciw niej."""
    hi, lo = swings(c[:-1])
    if not hi or not lo:
        return 0, "brak"
    st, close = structure(c[:-1]), c[-1][4]
    if close > hi[-1]:
        return 1, "CHoCH/MSS w górę" if st == "LH/LL" else "BOS w górę"
    if close < lo[-1]:
        return -1, "CHoCH/MSS w dół" if st == "HH/HL" else "BOS w dół"
    return 0, "brak"


def zones(c, atr):
    """Niewypełnione FVG i nienaruszone Order Blocki: (kierunek, dół, góra, typ)."""
    out = []
    for i in range(2, len(c)):
        a, m, b = c[i - 2], c[i - 1], c[i]
        later = c[i + 1:]
        if b[3] > a[2] and all(x[3] > a[2] for x in later):
            out.append((1, a[2], b[3], "FVG"))
        if b[2] < a[3] and all(x[2] < a[3] for x in later):
            out.append((-1, b[2], a[3], "FVG"))
        move = b[4] - m[1]
        if abs(move) > 1.5 * atr:                    # ostatnia przeciwna świeca przed impulsem
            d = 1 if move > 0 else -1
            if d * (a[4] - a[1]) < 0 and all(d * (x[4] - (a[3] if d == 1 else a[2])) > 0 for x in later):
                out.append((d, a[3], a[2], "OB"))
    return out[-12:]


def poc(c, bins=24):
    lo, hi = min(x[3] for x in c), max(x[2] for x in c)
    width = (hi - lo) / bins or 1
    vol = [0.0] * bins
    for x in c:
        vol[min(bins - 1, int(((x[2] + x[3] + x[4]) / 3 - lo) / width))] += x[5]
    return lo + (vol.index(max(vol)) + 0.5) * width


def obv_slope(c, n=20):
    return sum(x[5] if x[4] > p[4] else -x[5] if x[4] < p[4] else 0 for p, x in zip(c[-n - 1:-1], c[-n:]))


def divergence(c):
    """+1 bycza, -1 niedźwiedzia: cena robi nowe ekstremum, a RSI nie."""
    closes = [x[4] for x in c]
    old = range(len(c) - 30, len(c) - 5)
    i, j = min(old, key=closes.__getitem__), max(old, key=closes.__getitem__)
    now = rsi(closes)
    if closes[-1] < closes[i] and now > rsi(closes[:i + 1]):
        return 1
    if closes[-1] > closes[j] and now < rsi(closes[:j + 1]):
        return -1
    return 0


def key_levels(d1):
    """Poprzedni dzień i tydzień, pivoty."""
    y = d1[-1]
    pivot = (y[2] + y[3] + y[4]) / 3
    weeks = {}
    for x in d1[-21:]:
        weeks.setdefault(time.strftime("%G-%V", time.gmtime(x[0])), []).append(x)
    wk = [weeks[k] for k in sorted(weeks)]
    prev = wk[-1] if time.gmtime(y[0]).tm_wday == 6 or len(wk) < 2 else wk[-2]
    return {"PDH": y[2], "PDL": y[3], "PWH": max(x[2] for x in prev), "PWL": min(x[3] for x in prev),
            "pivot": pivot, "R1": 2 * pivot - y[3], "S1": 2 * pivot - y[2]}


def context(d1, h4, h1):
    atr, adx = atr_adx(h1)
    closes = [x[4] for x in h1]
    macd = [a - b for a, b in zip(ema(closes, 12), ema(closes, 26))]
    hi, lo = swings(h1)
    ratio = atr / closes[-1]
    levels = key_levels(d1)
    top, bottom = (max(hi[-3:]), min(lo[-3:])) if hi and lo else (closes[-1], closes[-1])
    fib = [bottom + k * (top - bottom) for k in (0.382, 0.5, 0.618)]
    mid = sum(closes[-20:]) / 20
    boll = 4 * stdev(closes[-20:]) / mid
    equal_h = [b for a, b in zip(hi[-6:], hi[-5:]) if abs(a - b) < 0.15 * atr]
    equal_l = [b for a, b in zip(lo[-6:], lo[-5:]) if abs(a - b) < 0.15 * atr]
    extra = list(levels.values())
    regime = ("chaotyczny" if ratio > 0.03 else "niska zmienność" if ratio < 0.002
              else "trend" if adx >= 25 else "konsolidacja")
    return {"d1": trend(d1), "h4": trend(h4), "h1": trend(h1), "struct": structure(h1),
            "atr": atr, "adx": adx, "rsi": rsi(closes), "hist": macd[-1] - ema(macd, 9)[-1],
            "highs": hi[-6:] + extra + equal_h, "lows": lo[-6:] + extra + equal_l, "regime": regime,
            "bos": bos(h1), "zones": zones(h1[-80:], atr), "poc": poc(h1[-120:]), "fib": fib,
            "div": divergence(h1), "obv": obv_slope(h1), "boll": boll, "levels": levels,
            "equal_highs": equal_h, "equal_lows": equal_l}


# ---------- ocena setupu ----------
def evaluate(ctx, m15, sym="BTCUSDT"):
    """Zwraca najlepszy z LONG/SHORT: punktacja, SL, cele i powody."""
    last, prev = m15[-1], m15[-2]
    _, o, h, l, c, v = last[:6]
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
        inzone = [z[3] for z in ctx["zones"] if z[0] == d and z[1] - 0.3 * atr <= extreme <= z[2] + 0.3 * atr]
        near = sum([any(abs(extreme - x) <= 0.5 * atr for x in levels_stop),
                    any(abs(extreme - x) <= 0.5 * atr for x in ctx["fib"] + [ctx["poc"]]),
                    bool(inzone)])
        delta = d * sum(2 * x[6] - x[5] for x in m15[-4:])      # przewaga kupujących/sprzedających
        pin = wick > 0.6
        inside_break = prev[2] <= m15[-3][2] and prev[3] >= m15[-3][3] and d * (c - (prev[2] if d == 1 else prev[3])) > 0
        breakout = strong and d * (c - (max(x[2] for x in m15[-21:-1]) if d == 1 else min(x[3] for x in m15[-21:-1]))) > 0
        cost_r = 2 * sum(costs(sym)) * c / risk    # koszty jako część ryzyka
        points = {
            "trend 1D/4H": 15 if ctx["d1"] == ctx["h4"] == want else 7 if ctx["h4"] == want else 0,
            "struktura": (10 if ctx["struct"] == ("HH/HL" if d == 1 else "LH/LL") else 0) + (5 if ctx["bos"][0] == d else 0),
            "strefa": min(10, 5 * near),
            "sweep": 10 if sweep else 0,
            "wolumen": (7 if v > 1.2 * avg_vol else 4 if v > avg_vol else 0) + (3 if delta > 0 else 0),
            "momentum": (4 if d * ctx["hist"] > 0 else 0) + (3 if 0 < d * (ctx["rsi"] - 50) < 22 else 0)
                        + (3 if d * ctx["obv"] > 0 or ctx["div"] == d else 0),
            "świeca": 10 if engulf or pin or inside_break or breakout else 7 if strong or wick > 0.5 else 0,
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
        if ctx["div"] == -d:
            veto.append("dywergencja przeciwko")
        total = sum(points.values())
        if not any(x[5] for x in m15[-21:]):       # brak wolumenu (forex, indeksy): skala bez niego
            total = round((total - points["wolumen"]) * 100 / 90)
        sig = {"side": side, "score": total, "points": points, "stop": stop,
               "tp1": c + d * risk, "tp2": c + d * max(MIN_RR, min(rr, 3.0)) * risk,
               "tp3": c + d * 3 * risk, "rr": rr, "veto": veto, "price": c,
               "atr": atr, "sweep": sweep, "vol_ok": v > avg_vol, "zones": inzone,
               "trend_15m": t15, "regime": ctx["regime"]}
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
    fee, slip = costs(sym)
    entry = price * (1 + d * slip)
    risk = d * (entry - sig["stop"])
    if sig["veto"] or sig["score"] < min_score or risk <= 0:
        return "warunki wejścia niespełnione"
    if sym in b["open"] or len(b["open"]) >= MAX_OPEN:
        return "limit pozycji"
    group = next((g for g in (FOREX, OTHER) if sym in g), SYMBOLS)
    if sum(p["d"] == d for k, p in b["open"].items() if k in group) >= MAX_SAME_SIDE:
        return "filtr korelacji"
    eq = equity(b)
    # limit dzienny liczony razem z ryzykiem otwartych pozycji
    at_risk = sum(max(0, p["d"] * (p["entry"] - p["stop"])) * p["qty"] for p in b["open"].values())
    if b["day_start"] - eq + at_risk + eq * RISK > b["day_start"] * DAY_LOSS:
        return "limit dziennej straty"
    free = eq - sum(p["entry"] * p["qty"] for p in b["open"].values())   # bez dźwigni
    qty = min(eq * RISK / (risk + 2 * (fee + slip) * entry), max(free, 0) / entry)
    if qty * entry < 10:
        return "pozycja zbyt mała"
    b["cash"] -= qty * entry * fee
    b["open"][sym] = {"d": d, "side": sig["side"], "entry": entry, "qty": qty, "stop": sig["stop"],
                      "tp1": entry + d * risk, "tp2": entry + d * 2 * risk, "tp3": entry + d * 3 * risk,
                      "r": risk, "q0": qty, "hit": 0, "risk_usd": qty * risk, "t": t,
                      "pnl": -qty * entry * fee, "score": sig["score"],
                      "mfe": 0.0, "mae": 0.0, "points": sig["points"], "version": VERSION}
    return None


def close_part(b, sym, qty, level, why, t):
    p = b["open"][sym]
    fee, slip = costs(sym)
    price = level * (1 - p["d"] * slip)
    pnl = p["d"] * (price - p["entry"]) * qty - price * qty * fee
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
    t, o, h, l, c = candle[:5]
    b["marks"][sym] = c
    p = b["open"].get(sym)
    if not p or t <= p["t"]:
        return
    d, r = p["d"], p["r"]
    worst, best = (l, h) if d == 1 else (h, l)
    p["mfe"] = max(p["mfe"], d * (best - p["entry"]) / r)
    p["mae"] = max(p["mae"], d * (p["entry"] - worst) / r)
    if d * (worst - p["stop"]) <= 0:            # gdy w świecy był i SL i TP, zakładamy SL
        fill = o if d * (o - p["stop"]) < 0 else p["stop"]
        close_part(b, sym, p["qty"], fill, ["SL", "BE", "trailing"][p["hit"]], t)
        return
    if p["hit"] == 0 and d * (best - p["tp1"]) >= 0:
        p["hit"], p["stop"] = 1, p["entry"]
        close_part(b, sym, p["q0"] / 3, p["tp1"], "TP1", t)
    if p["hit"] == 1 and d * (best - p["tp2"]) >= 0:
        p["hit"], p["stop"] = 2, p["tp1"]
        close_part(b, sym, p["q0"] / 3, p["tp2"], "TP2", t)
    if p["hit"] == 2:
        if d * (best - p["tp3"]) >= 0:
            close_part(b, sym, p["qty"], p["tp3"], "TP3", t)
        else:                                   # trailing działa od następnej świecy
            p["stop"] = max(p["stop"] * d, (best - d * 1.5 * r) * d) * d


def track_dd(b):
    eq = equity(b)
    b["peak"] = max(b["peak"], eq)
    b["max_dd"] = max(b["max_dd"], 1 - eq / b["peak"])


def ratio(r, downside):
    if len(r) < 2:
        return None
    mean = sum(r) / len(r)
    dev = (sum(min(x, 0) ** 2 for x in r) / len(r)) ** 0.5 if downside else stdev(r)
    return round(mean / dev, 2) if dev else None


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
            "Sharpe (na transakcję)": ratio([x["r"] for x in b["closed"]], False),
            "Sortino (na transakcję)": ratio([x["r"] for x in b["closed"]], True),
            "wynik %": round(100 * (equity(b) / START - 1), 2)}


# ---------- backtest ----------
def widen(sig):
    d = 1 if sig["side"] == "LONG" else -1
    return {**sig, "stop": sig["price"] - d * 1.8 * abs(sig["price"] - sig["stop"])}


VARIANTS = {   # nazwa: (próg, filtr/zmiana sygnału)
    "bazowy 80": (MIN_SCORE, lambda g: g),
    "próg 70": (70, lambda g: g),
    "szerszy SL": (MIN_SCORE, widen),
    "tylko trend": (MIN_SCORE, lambda g: g if g["regime"] == "trend" else None),
    "trend + szerszy SL": (70, lambda g: widen(g) if g["regime"] == "trend" else None),
}


def backtest():
    need = BACKTEST_DAYS * 96
    data = {s: {tf: candles(s, tf, need * 900 // sec + 200) for tf, sec in TF.items()} for s in SYMBOLS}
    times = {s: {tf: [x[0] for x in data[s][tf]] for tf in TF} for s in SYMBOLS}
    index = {s: {x[0]: i for i, x in enumerate(data[s]["15m"])} for s in SYMBOLS}
    timeline = sorted({t for s in SYMBOLS for t in times[s]["15m"][-need:]})
    books = {name: new_book() for name in VARIANTS}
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
            key = (ends["1h"], ends["4h"], ends["1d"])
            if cache.get(s, (None,))[0] != key:
                cache[s] = (key, context(*(data[s][tf][max(0, ends[tf] - 200):ends[tf]]
                                           for tf in ("1d", "4h", "1h"))))
            sig = evaluate(cache[s][1], data[s]["15m"][max(0, i - 99):i + 1])
            if sig:
                for name, (threshold, change) in VARIANTS.items():
                    g = change(sig)
                    if g:
                        open_position(books[name], s, g, g["price"], t, threshold)
        for b in books.values():
            track_dd(b)
    cut = timeline[len(timeline) * 2 // 3]
    table, periods = {}, {}
    for name, b in books.items():
        table[name] = stats(b)
        periods[name] = {
            "pierwsze 60 dni $": round(sum(x["pnl"] for x in b["closed"] if x["t_open"] < cut), 2),
            "ostatnie 30 dni $": round(sum(x["pnl"] for x in b["closed"] if x["t_open"] >= cut), 2)}
    calib = []                                   # czy wyższa punktacja = lepsze transakcje?
    for lo, hi in ((70, 79), (80, 89), (90, 100)):
        r = [x["r"] for x in books["próg 70"]["closed"] if lo <= x["score"] <= hi]
        calib.append({"punkty": f"{lo}-{hi}", "transakcje": len(r),
                      "win rate %": round(100 * sum(x > 0 for x in r) / len(r), 1) if r else None,
                      "średnie R": round(sum(r) / len(r), 2) if r else None})
    return {"table": table, "periods": periods, "calib": calib}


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
    return {"v": 2, "book": new_book(), "last": {}, "last_analysis": {}, "analysis": {}, "history": [],
            "backtest": None, "backtest_t": 0, "error": ""}


def fetch(sym):
    """Jeden "agent" na rynek: sam pobiera swoje dane."""
    try:
        get = candles if sym in SYMBOLS else yahoo
        data = {tf: get(sym, tf, 200) for tf in TF}
        # Dodatkowe świece 5M tylko dla krypto z Binance; reszta rynków
        # nadal korzysta z istniejących interwałów Yahoo.
        if sym in SYMBOLS:
            data["5m"] = candles(sym, "5m", 200)
        return data
    except Exception as e:
        return e


def step(s):
    b, errors = s["book"], []
    with ThreadPoolExecutor(max_workers=len(MARKETS)) as pool:
        fetched = dict(zip(MARKETS, pool.map(fetch, MARKETS)))
    for sym, data in fetched.items():
        if isinstance(data, Exception):
            errors.append(f"{sym}: {type(data).__name__}")
            continue
        if min(len(data[tf]) for tf in TF) < 60:
            errors.append(f"{sym}: za mało danych")
            continue
        m15 = data["15m"]
        m5 = data.get("5m", m15)
        seen = s["last"].get(sym)
        seen_analysis = s.setdefault("last_analysis", {}).get(sym)
        analysis_candle = m5[-1][0]
        roll_day(b, time.time())
        for x in m15:
            if seen and x[0] > seen:
                manage(b, sym, x)
        b["marks"][sym] = m15[-1][4]
        s["last"][sym] = m15[-1][0]
        p = b["open"].get(sym)
        if p and not p["points"]:              # pozycje z dawnego trybu aktywnego
            close_part(b, sym, p["qty"], m15[-1][4], "zmiana trybu", time.time())
        if time.time() - m15[-1][0] > 3600:
            s["analysis"][sym] = {"symbol": sym, "decision": "NO TRADE", "score": 0, "trend_1d": "-",
                                  "trend_4h": "-", "trend_1h": "-", "market_structure": "-",
                                  "market_regime": "-", "reason": "rynek zamknięty lub stare dane",
                                  "decision_status": "WAIT"}
            continue
        # Analizę setupu aktualizujemy tylko raz na nową zamkniętą świecę 5M.
        # Yahoo/Forex/złoto/indeksy zachowują dotychczasowe 15M.
        if seen_analysis == analysis_candle:
            continue
        s["last_analysis"][sym] = analysis_candle
        ctx = context(data["1d"], data["4h"], data["1h"])
        signal_candles = m5 if sym in SYMBOLS else m15
        sig = evaluate(ctx, signal_candles[-100:], sym)
        status, why = "WAIT", "brak setupu"
        if sig:
            if sig["veto"]:
                status, why = "REJECTED", ", ".join(sig["veto"])
            elif sig["score"] < MIN_SCORE:
                why = f"punktacja {sig['score']} < {MIN_SCORE}"
            elif seen_analysis != analysis_candle and sym not in b["open"]:
                ok, why = ai_check(sym, ctx, sig)
                if ok:
                    entry_candle = signal_candles[-1]
                    refusal = open_position(b, sym, sig, entry_candle[4], entry_candle[0])
                    status, why = ("REJECTED", refusal) if refusal else ("READY", why)
                else:
                    status = "REJECTED"
        if status != "WAIT":
            s["log"] = (s.get("log", []) + [{"czas": time.strftime("%d.%m %H:%M", time.gmtime()),
                        "para": sym, "status": status, "punkty": sig["score"], "powód": why}])[-50:]
        s["analysis"][sym] = {
            "symbol": sym, "decision": sig["side"] if status == "READY" else "NO TRADE",
            "score": sig["score"] if sig else 0, "kierunek": sig["side"] if sig else None,
            "trend_1d": ctx["d1"], "trend_4h": ctx["h4"], "trend_1h": ctx["h1"],
            "trend_15m": sig["trend_15m"] if sig else None, "bos": ctx["bos"][1],
            "liquidity_sweep": sig["sweep"] if sig else False,
            "volume_confirmation": sig["vol_ok"] if sig else False,
            "momentum": f"RSI {ctx['rsi']:.0f}, ADX {ctx['adx']:.0f}, MACD {'+' if ctx['hist'] > 0 else '-'}",
            "dywergencja": ctx["div"], "bollinger_szerokość_%": round(100 * ctx["boll"], 2),
            "poc": round(ctx["poc"], 2), "poziomy": {k: round(v, 2) for k, v in ctx["levels"].items()},
            "fibonacci": [round(x, 2) for x in ctx["fib"]],
            "order_blocks_i_fvg": [[z[3], "long" if z[0] == 1 else "short", round(z[1], 2), round(z[2], 2)]
                                   for z in ctx["zones"][-4:]],
            "entry_price": round(sig["price"], 2) if sig else None,
            "stop_loss": round(sig["stop"], 2) if sig else None,
            "take_profit_1": round(sig["tp1"], 2) if sig else None,
            "take_profit_2": round(sig["tp2"], 2) if sig else None,
            "take_profit_3": round(sig["tp3"], 2) if sig else None,
            "risk_reward": round(sig["rr"], 2) if sig else None, "risk_percent": 100 * RISK,
            "punkty": sig["points"] if sig else {},
            "warnings": sig["veto"] if sig else [],
            "market_structure": ctx["struct"], "market_regime": ctx["regime"],
            "reason": why, "decision_status": status}
    s["error"] = "Brak danych: " + ", ".join(errors) if errors else ""
    track_dd(b)
    s["history"] = (s["history"] + [[time.time(), equity(b)]])[-5000:]
    if time.time() - s["backtest_t"] > 86400 or s.get("version") != VERSION:
        s["backtest"], s["backtest_t"], s["version"] = backtest(), time.time(), VERSION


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
        f"<div class=card><b>{e(NAMES.get(a['symbol'], a['symbol']))}</b> · {e(a['decision_status'])} · {a['score']}/100<br>"
        f"<span class=dim>1D {a['trend_1d']} · 4H {a['trend_4h']} · 1H {a['trend_1h']} · "
        f"{e(a['market_structure'])} · {e(a.get('bos', ''))} · {e(a['market_regime'])}</span><br>{e(a['reason'])}"
        f"<br>cena: <b class=px data-s={a['symbol']}>…</b>"
        f"<details><summary>pełna analiza</summary><pre>{e(json.dumps(a, ensure_ascii=False, indent=1))}</pre></details></div>"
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
    res = s["backtest"] if s["backtest"] and "table" in s["backtest"] else {"table": {}, "periods": {}, "calib": []}
    bt = [{"wariant": k, **v} for k, v in res["table"].items()]
    per = [{"wariant": k, **v} for k, v in res["periods"].items()]
    live = json.dumps({"cash": b["cash"], "open": b["open"], "marks": b["marks"], "symbols": SYMBOLS})
    eq = equity(b)
    return f"""<!doctype html><html lang=pl><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>AI Trader</title><style>
body{{font:15px system-ui;background:#160B24;color:#F3E8FF;max-width:760px;margin:auto;padding:14px}}
.dim{{color:#B9A5D0}}.card{{background:#241238;border:1px solid #48216B;border-radius:12px;padding:12px;margin:8px 0}}
h2,h3{{color:#D8B4FE}}.scroll{{overflow-x:auto}}td,th{{padding:4px 8px;text-align:left;white-space:nowrap}}
pre{{overflow-x:auto;font-size:12px;color:#E9D5FF}}svg{{width:100%;background:#241238;border-radius:12px}}.big{{font-size:34px;font-weight:700;color:#C084FC}}
summary{{color:#C084FC;cursor:pointer}}a{{color:#C084FC}}</style>
<div id=app><h2>AI Trader <span class=dim>(wirtualne $)</span></h2>
<div class=big id=eq>${eq:.2f}</div><div class=dim id=live></div><div class=dim>{(eq / START - 1) * 100:+.2f}% · ostatnia analiza {when(time.time())}</div>
<p style=color:#f77>{e(s['error'])}</p>
<svg viewBox="0 0 600 150"><polyline fill=none stroke="#4ade80" stroke-width=2 points="{line}"/></svg>
<h3>Analiza</h3>{cards}<h3>Otwarte pozycje</h3>{table(opened)}<h3>Dziennik</h3>{table(closed)}
<h3>Sygnały i odmowy</h3>{table(s.get("log", [])[-15:][::-1])}
<h3>Wyniki na żywo</h3>{table([stats(b)])}
<h3>Backtest {BACKTEST_DAYS} dni</h3>{table(bt)}
<h3>Czy wynik się powtarza?</h3>{table(per)}<h3>Kalibracja punktów</h3>{table(res["calib"])}
<p class=dim>Wejścia tylko od 80 punktów. Krypto na żywo; forex, złoto i indeksy z ostatniej analizy. Backtest dotyczy tylko krypto. Wynik z przeszłości nie gwarantuje zysku.</p>
<script type="application/json" id=book>{live}</script></div>
<script>
let px={{}};
function show(){{
 const b=JSON.parse(document.getElementById('book').textContent);
 document.querySelectorAll('.px').forEach(n=>{{const v=px[n.dataset.s]??b.marks[n.dataset.s];n.textContent=v??'-'}});
 let eq=b.cash; for(const [k,p] of Object.entries(b.open)) eq+=p.d*((px[k]??b.marks[k]??p.entry)-p.entry)*p.qty;
 document.getElementById('eq').textContent='$'+eq.toFixed(2);
 document.getElementById('live').textContent='na żywo: '+new Date().toLocaleTimeString('pl');
}}
async function prices(){{
 try{{
  const list=JSON.parse(document.getElementById('book').textContent).symbols;
  const rows=await (await fetch('https://data-api.binance.vision/api/v3/ticker/price?symbols='+encodeURIComponent(JSON.stringify(list)))).json();
  rows.forEach(r=>px[r.symbol]=+r.price); show();
 }}catch(e){{document.getElementById('live').textContent='brak połączenia z cenami'}}
 setTimeout(prices,2000);
}}
async function reload(){{
 try{{
  const t=await (await fetch(location.pathname+'?t='+Date.now(),{{cache:'no-store'}})).text();
  const fresh=new DOMParser().parseFromString(t,'text/html').getElementById('app');
  if(fresh){{document.getElementById('app').replaceWith(fresh); show()}}
 }}catch(e){{}}
}}
prices(); setInterval(reload,60000);
</script></html>"""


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
