#!/usr/bin/env python3
"""AI Trader v2: paper trading (WIRTUALNE pieniądze), bez prawdziwych zleceń.

Każde uruchomienie: pobiera świece z Binance, pilnuje SL/TP, ocenia setupy 0-100,
raz na dobę robi backtest i zapisuje stronę do public/index.html.
"""
import bisect, calendar, html, json, os, time, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor

VERSION = "7.0"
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
BACKTEST_DAYS = 365
BACKTEST_EVERY = 7 * 86400   # rok świec 5M liczy się kilka minut, więc raz na tydzień
PORTFOLIO_RISK = 0.015       # łączne otwarte ryzyko maks. 1,5%
COOLDOWN = 3600              # po zamknięciu godzina przerwy na tym rynku
EXTRA_EVENTS = []            # własne wydarzenia (czas UTC), np. ("2027-02-01 14:00", "Ważne dla BTC")
TF = {"5m": 300, "1h": 3600, "4h": 14400, "1d": 86400}
API_KEY = os.environ.get("ANTHROPIC_API_KEY")
MODEL = os.environ.get("MODEL", "claude-haiku-5-5")


# ---------- kalendarz makro ----------
def events():
    def et(month, day, hour, minute, name):
        offset = 4 if (3, 14) <= (month, day) < (11, 7) else 5     # czas letni w USA w 2027
        return calendar.timegm((2027, month, day, hour + offset, minute, 0)), name
    nfp = [(1, 8), (2, 5), (3, 5), (4, 2), (5, 7), (6, 4), (7, 2), (8, 6), (9, 3), (10, 8), (11, 5), (12, 3)]
    cpi = [(1, 13), (2, 11), (3, 10), (4, 13), (5, 12), (6, 10), (7, 14), (8, 11), (9, 14), (10, 14), (11, 10), (12, 10)]
    fed = [(1, 27), (3, 17), (4, 28), (6, 9), (7, 28), (9, 15), (11, 17)]
    out = ([et(m, d, 8, 30, "NFP (praca w USA)") for m, d in nfp]
           + [et(m, d, 8, 30, "CPI (inflacja USA)") for m, d in cpi]
           + [et(m, d, 14, 0, "Decyzja Fed") for m, d in fed]
           + [(calendar.timegm(time.strptime(t, "%Y-%m-%d %H:%M")), n) for t, n in EXTRA_EVENTS])
    return sorted(out)


def blackout(t):
    """Nazwa wydarzenia, jeśli jesteśmy od 30 min przed do 60 min po."""
    return next((n for e, n in events() if e - 1800 <= t <= e + 3600), None)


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
    interval, span = {"5m": ("5m", "5d"), "1h": ("60m", "6mo"), "4h": ("60m", "6mo"),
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


def candles(sym, tf, count, until=None):
    """Ostatnie `count` ZAMKNIĘTYCH świec: (czas_zamknięcia, o, h, l, c, v)."""
    out, end = {}, int((until or time.time()) * 1000)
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
def evaluate(ctx, m5, sym="BTCUSDT"):
    """Zwraca najlepszy z LONG/SHORT: punktacja, SL, cele i powody."""
    last, prev = m5[-1], m5[-2]
    _, o, h, l, c, v = last[:6]
    atr, rng = ctx["atr"], (h - l) or 1e-9
    avg_vol = sum(x[5] for x in m5[-21:-1]) / 20
    t5 = trend(m5)
    best = None
    for side, d in (("LONG", 1), ("SHORT", -1)):
        want = "UP" if d == 1 else "DOWN"
        levels_stop = ctx["lows"] if d == 1 else ctx["highs"]
        levels_tp = ctx["highs"] if d == 1 else ctx["lows"]
        recent, before = m5[-8:], m5[-40:-8]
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
        stop = extreme - d * atr                # SL za ekstremum + ATR z 1H (węższy zjadłyby koszty)
        risk = d * (c - stop)
        if risk <= 0:
            continue
        ahead = sorted((x for x in levels_tp if d * (x - c) > 0.5 * atr), key=lambda x: d * x)
        rr = d * (ahead[0] - c) / risk if ahead else 0.0   # brak celu = brak R/R
        inzone = [z[3] for z in ctx["zones"] if z[0] == d and z[1] - 0.3 * atr <= extreme <= z[2] + 0.3 * atr]
        near = sum([any(abs(extreme - x) <= 0.5 * atr for x in levels_stop),
                    any(abs(extreme - x) <= 0.5 * atr for x in ctx["fib"] + [ctx["poc"]]),
                    bool(inzone)])
        delta = d * sum(2 * x[6] - x[5] for x in m5[-4:])      # przewaga kupujących/sprzedających
        pin = wick > 0.6
        inside_break = prev[2] <= m5[-3][2] and prev[3] >= m5[-3][3] and d * (c - (prev[2] if d == 1 else prev[3])) > 0
        breakout = strong and d * (c - (max(x[2] for x in m5[-21:-1]) if d == 1 else min(x[3] for x in m5[-21:-1]))) > 0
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
            "trend 5M": 5 if t5 == want else 0,
            "koszty/rynek": 5 if cost_r < 0.25 and ctx["regime"] in ("trend", "konsolidacja") else 0,
        }
        veto = []
        if rr < MIN_RR:
            veto.append(f"R/R {rr:.1f} < {MIN_RR:.0f}" if ahead else "brak poziomu docelowego")
        if ctx["h1"] != want:
            veto.append("1H nie potwierdza")
        if ctx["h4"] != want:
            veto.append("4H nie wspiera")
        if cost_r > 0.4:
            veto.append("koszty zbyt duże wobec SL")
        if ctx["regime"] == "chaotyczny":
            veto.append("rynek chaotyczny")
        if ctx["div"] == -d:
            veto.append("dywergencja przeciwko")
        total = sum(points.values())
        if not any(x[5] for x in m5[-21:]):       # brak wolumenu (forex, indeksy): skala bez niego
            total = round((total - points["wolumen"]) * 100 / 90)
        sig = {"side": side, "score": total, "points": points, "stop": stop,
               "tp1": c + d * risk, "tp2": c + d * max(MIN_RR, min(rr, 3.0)) * risk,
               "tp3": c + d * 3 * risk, "rr": rr, "veto": veto, "price": c,
               "atr": atr, "sweep": sweep, "vol_ok": v > avg_vol, "zones": inzone,
               "trend_5m": t5, "regime": ctx["regime"]}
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
    if t - b.setdefault("cool", {}).get(sym, 0) < COOLDOWN:
        return "przerwa po poprzedniej pozycji"
    eq = equity(b)
    # limit dzienny liczony razem z ryzykiem otwartych pozycji
    at_risk = sum(max(0, p["d"] * (p["entry"] - p["stop"])) * p["qty"] for p in b["open"].values())
    if b["day_start"] - eq + at_risk + eq * RISK > b["day_start"] * DAY_LOSS:
        return "limit dziennej straty"
    if at_risk + eq * RISK > eq * PORTFOLIO_RISK * 1.001:
        return "limit ryzyka portfela"
    free = eq - sum(p["entry"] * p["qty"] for p in b["open"].values())   # bez dźwigni
    qty = min(eq * RISK / (risk + 2 * (fee + slip) * entry), max(free, 0) / entry)
    if qty * entry < 10:
        return "pozycja zbyt mała"
    b["cash"] -= qty * entry * fee
    b["open"][sym] = {"d": d, "side": sig["side"], "entry": entry, "qty": qty, "stop": sig["stop"],
                      "tp1": entry + d * risk, "tp2": entry + d * 2 * risk, "tp3": entry + d * 3 * risk,
                      "stop0": sig["stop"], "r": risk, "q0": qty, "hit": 0, "risk_usd": qty * risk, "t": t,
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
        b.setdefault("cool", {})[sym] = t
        b["closed"].append({"sl": p.get("stop0"), "tp1": p["tp1"], "tp3": p.get("tp3"), "points": p["points"],
                            "sym": sym, "side": p["side"], "t_open": p["t"], "t_close": t,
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


def reversal(b, sym, ctx, price, t):
    """Zamyka pozycję, gdy trend 1H odwraca się przeciwko niej."""
    p = b["open"].get(sym)
    if p and ctx["h1"] == ("DOWN" if p["d"] == 1 else "UP"):
        close_part(b, sym, p["qty"], price, "odwrócenie trendu", t)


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


VARIANTS = {   # nazwa: (próg, zmiana sygnału)
    "bazowy 80": (MIN_SCORE, lambda g: g),
    "próg 70": (70, lambda g: g),
    "szerszy SL": (MIN_SCORE, widen),
}


def group(rows):
    r = [x["r"] for x in rows]
    return {"n": len(r), "win %": round(100 * sum(v > 0 for v in r) / len(r)) if r else None,
            "śr. R": round(sum(r) / len(r), 2) if r else None}


def backtest(days_ago=0):
    """Rok kończący się `days_ago` dni temu."""
    until = time.time() - days_ago * 86400
    need = BACKTEST_DAYS * 288
    data = {s: {tf: candles(s, tf, need * 300 // sec + 200, until) for tf, sec in TF.items()} for s in SYMBOLS}
    times = {s: {tf: [x[0] for x in data[s][tf]] for tf in TF} for s in SYMBOLS}
    index = {s: {x[0]: i for i, x in enumerate(data[s]["5m"])} for s in SYMBOLS}
    timeline = sorted({t for s in SYMBOLS for t in times[s]["5m"][-need:]})
    books = {name: new_book() for name in VARIANTS}
    cache = {}
    for t in timeline:
        for s in SYMBOLS:
            i = index[s].get(t)
            if i is None or i < 60:
                continue
            candle = data[s]["5m"][i]
            for b in books.values():
                roll_day(b, t)
                manage(b, s, candle)
            # tylko świece zamknięte do chwili t (bez podglądania przyszłości)
            ends = {tf: bisect.bisect_right(times[s][tf], t) for tf in ("1d", "4h", "1h")}
            if min(ends.values()) < 60:
                continue
            key = (ends["1h"], ends["4h"], ends["1d"])
            if cache.get(s, (None,))[0] != key:
                cache[s] = (key, context(*(data[s][tf][max(0, ends[tf] - 200):ends[tf]]
                                           for tf in ("1d", "4h", "1h"))))
            ctx = cache[s][1]
            for b in books.values():
                reversal(b, s, ctx, candle[4], t)
            if ctx["h1"] != ctx["h4"] or ctx["h1"] == "RANGE":
                continue                                  # bez zgodności 1H i 4H i tak nie ma wejścia
            sig = evaluate(ctx, data[s]["5m"][max(0, i - 99):i + 1], s)
            if sig:
                for name, (threshold, change) in VARIANTS.items():
                    open_position(books[name], s, change(sig), sig["price"], t, threshold)
        for b in books.values():
            track_dd(b)
    cut = timeline[len(timeline) * 2 // 3]
    table = [{"wariant": n, **stats(b)} for n, b in books.items()]
    periods = [{"wariant": n,
                "pierwsze 8 mies. $": round(sum(x["pnl"] for x in b["closed"] if x["t_open"] < cut), 2),
                "ostatnie 4 mies. $": round(sum(x["pnl"] for x in b["closed"] if x["t_open"] >= cut), 2)}
               for n, b in books.items()]
    wide = books["próg 70"]["closed"]
    elements = []
    for k in (wide[0]["points"] if wide else {}):
        yes, no = group([x for x in wide if x["points"][k]]), group([x for x in wide if not x["points"][k]])
        elements.append({"element": k, **{f"z: {a}": v for a, v in yes.items()},
                         **{f"bez: {a}": v for a, v in no.items()}})
    calib = [{"punkty": f"{lo}-{hi}", **group([x for x in wide if lo <= x["score"] <= hi])}
             for lo, hi in ((70, 79), (80, 89), (90, 100))]
    return {"table": table, "periods": periods, "elements": elements, "calib": calib}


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


def num(x):
    return None if x is None else round(x, 2 if abs(x) >= 100 else 5)


def fetch(sym):
    """Jeden "agent" na rynek: sam pobiera swoje dane."""
    try:
        get = candles if sym in SYMBOLS else yahoo
        # zapas świec, żeby po przerwie odtworzyć do 48 h
        counts = {"5m": 700, "1h": 260, "4h": 215, "1d": 205}
        return {tf: get(sym, tf, counts[tf]) for tf in TF}
    except Exception as e:
        return e


def context_at(data, t):
    """Kontekst tylko ze świec zamkniętych do chwili t (bez podglądania przyszłości)."""
    cut = {tf: data[tf][:bisect.bisect_right([x[0] for x in data[tf]], t)][-200:] for tf in ("1d", "4h", "1h")}
    if min(len(v) for v in cut.values()) < 55:
        return None
    return context(cut["1d"], cut["4h"], cut["1h"])


def add_log(s, t, sym, status, score, why):
    late = " (nadrobione)" if time.time() - t > 900 else ""
    s["log"] = (s.get("log", []) + [{"czas": time.strftime("%d.%m %H:%M", time.gmtime(t)), "para": sym,
                                     "status": status, "punkty": score, "powód": why + late}])[-50:]


def try_entry(s, sym, ctx, sig, t):
    """Wejście po zamknięciu świecy z chwili t."""
    b = s["book"]
    if sym in b["open"]:
        return "WAIT", "pozycja już otwarta"
    event = blackout(t)
    ok, why = (False, f"kalendarz: {event}") if event else ai_check(sym, ctx, sig)
    if not ok:
        return "REJECTED", why
    refusal = open_position(b, sym, sig, sig["price"], t)
    return ("REJECTED", refusal) if refusal else ("READY", why)


def replay(s, ready):
    """Przechodzi po kolei, czasowo, przez wszystkie świece 5M opuszczone od ostatniego uruchomienia."""
    b, missed, cache = s["book"], [], {}
    for sym, data in ready.items():
        seen, m5 = s["last"].get(sym), data["5m"]
        missed += [(x[0], sym, i) for i, x in enumerate(m5[:-1]) if seen and x[0] > seen]
    for t, sym, i in sorted(missed):
        data = ready[sym]
        candle = data["5m"][i]
        roll_day(b, t)
        manage(b, sym, candle)
        key = (sym,) + tuple(bisect.bisect_right([x[0] for x in data[tf]], t) for tf in ("1d", "4h", "1h"))
        if key not in cache:
            cache[key] = context_at(data, t)
        ctx = cache[key]
        if not ctx or i < 60:
            continue
        reversal(b, sym, ctx, candle[4], t)
        sig = evaluate(ctx, data["5m"][max(0, i - 99):i + 1], sym)
        if sig and not sig["veto"] and sig["score"] >= MIN_SCORE:
            status, why = try_entry(s, sym, ctx, sig, t)
            if status != "WAIT":
                add_log(s, t, sym, status, sig["score"], why)
        track_dd(b)


def step(s):
    b, errors, ready = s["book"], [], {}
    with ThreadPoolExecutor(max_workers=len(MARKETS)) as pool:
        fetched = dict(zip(MARKETS, pool.map(fetch, MARKETS)))
    for sym, data in fetched.items():
        if isinstance(data, Exception):
            errors.append(f"{sym}: {type(data).__name__}")
        elif min(len(data[tf]) for tf in TF) < 55:
            errors.append(f"{sym}: za mało danych")
        else:
            ready[sym] = data
    replay(s, ready)
    for sym, data in ready.items():
        m5 = data["5m"]
        seen = s["last"].get(sym)
        fresh = seen != m5[-1][0]
        roll_day(b, m5[-1][0])
        if seen and m5[-1][0] > seen:
            manage(b, sym, m5[-1])
        b["marks"][sym] = m5[-1][4]
        s["last"][sym] = m5[-1][0]
        p = b["open"].get(sym)
        if p and not p["points"]:              # pozycje z dawnego trybu aktywnego
            close_part(b, sym, p["qty"], m5[-1][4], "zmiana trybu", time.time())
        if time.time() - m5[-1][0] > 3600:
            s["analysis"][sym] = {"symbol": sym, "decision": "NO TRADE", "score": 0, "trend_1d": "-",
                                  "trend_4h": "-", "trend_1h": "-", "market_structure": "-",
                                  "market_regime": "-", "reason": "rynek zamknięty lub stare dane",
                                  "decision_status": "WAIT"}
            continue
        ctx = context_at(data, m5[-1][0])
        if not ctx:
            errors.append(f"{sym}: za mało danych")
            continue
        reversal(b, sym, ctx, m5[-1][4], m5[-1][0])
        sig = evaluate(ctx, m5[-100:], sym)
        status, why = "WAIT", "brak setupu"
        if sig:
            if sig["veto"]:
                status, why = "REJECTED", ", ".join(sig["veto"])
            elif sig["score"] < MIN_SCORE:
                why = f"punktacja {sig['score']} < {MIN_SCORE}"
            elif fresh:
                status, why = try_entry(s, sym, ctx, sig, m5[-1][0])
        if status != "WAIT":
            add_log(s, m5[-1][0], sym, status, sig["score"], why)
        s["analysis"][sym] = {
            "symbol": sym, "decision": sig["side"] if status == "READY" else "NO TRADE",
            "score": sig["score"] if sig else 0, "kierunek": sig["side"] if sig else None,
            "trend_1d": ctx["d1"], "trend_4h": ctx["h4"], "trend_1h": ctx["h1"],
            "trend_5m": sig["trend_5m"] if sig else None, "bos": ctx["bos"][1],
            "liquidity_sweep": sig["sweep"] if sig else False,
            "volume_confirmation": sig["vol_ok"] if sig else False,
            "momentum": f"RSI {ctx['rsi']:.0f}, ADX {ctx['adx']:.0f}, MACD {'+' if ctx['hist'] > 0 else '-'}",
            "dywergencja": ctx["div"], "bollinger_szerokość_%": round(100 * ctx["boll"], 2),
            "poc": num(ctx["poc"]), "poziomy": {k: num(v) for k, v in ctx["levels"].items()},
            "fibonacci": [num(x) for x in ctx["fib"]],
            "order_blocks_i_fvg": [[z[3], "long" if z[0] == 1 else "short", num(z[1]), num(z[2])]
                                   for z in ctx["zones"][-4:]],
            "entry_price": num(sig["price"]) if sig else None,
            "stop_loss": num(sig["stop"]) if sig else None,
            "take_profit_1": num(sig["tp1"]) if sig else None,
            "take_profit_2": num(sig["tp2"]) if sig else None,
            "take_profit_3": num(sig["tp3"]) if sig else None,
            "risk_reward": round(sig["rr"], 2) if sig else None, "risk_percent": 100 * RISK,
            "punkty": sig["points"] if sig else {},
            "warnings": sig["veto"] if sig else [],
            "market_structure": ctx["struct"], "market_regime": ctx["regime"],
            "reason": why, "decision_status": status}
    s["error"] = "Brak danych: " + ", ".join(errors) if errors else ""
    track_dd(b)
    s["history"] = (s["history"] + [[time.time(), equity(b)]])[-5000:]
    if time.time() - s["backtest_t"] > BACKTEST_EVERY or s.get("version") != VERSION:
        result = backtest()
        result["older"] = backtest(BACKTEST_DAYS)["table"]     # poprzedni rok, kontrola
        s["backtest"], s["backtest_t"], s["version"] = result, time.time(), VERSION


# ---------- strona ----------
PAGE_CSS = """
body{font:15px system-ui;background:#160b24;color:#f3e8ff;max-width:820px;margin:auto;padding:12px}
.dim{color:#b9a5d0}.big{font-size:34px;font-weight:700;color:#c084fc}h3{color:#d8b4fe}
.card{background:#241238;border:1px solid #48216b;border-radius:12px;padding:12px;margin:8px 0}
nav{display:flex;gap:6px;overflow-x:auto;position:sticky;top:0;background:#160b24;padding:8px 0;z-index:9}
button,select{background:#241238;color:#f3e8ff;border:1px solid #48216b;border-radius:10px;padding:8px 12px;font:inherit}
button.on{background:#7c3aed}.tab{display:none}.tab.on{display:block}
.scroll{overflow-x:auto}td,th{padding:4px 8px;text-align:left;white-space:nowrap}
pre{overflow-x:auto;font-size:12px}svg{width:100%;background:#241238;border-radius:12px}
#chart{height:420px}#warn{color:#fca5a5}summary{color:#c084fc}
"""

PAGE_JS = """
let px={}, tab=sessionStorage.getItem('tab')||'pulpit', chart, series, socket, lines=[], gen=0;
const $=id=>document.getElementById(id), data=()=>JSON.parse($('book').textContent);
const fmt=v=>v==null?'-':v>=100?v.toFixed(2):v.toPrecision(5);
function show(){
 const b=data();
 document.querySelectorAll('.px').forEach(n=>n.textContent=fmt(px[n.dataset.s]??b.marks[n.dataset.s]));
 let eq=b.cash; for(const [k,p] of Object.entries(b.open)) eq+=p.d*((px[k]??b.marks[k]??p.entry)-p.entry)*p.qty;
 $('eq').textContent='$'+eq.toFixed(2);
 const age=Math.round((Date.now()/1000-b.run)/60);
 $('warn').textContent=age>20?`Uwaga: robot nie działał od ${age} min. Sprawdź zakładkę Actions na GitHubie.`:'';
 document.querySelectorAll('.tab').forEach(n=>n.classList.toggle('on',n.dataset.tab===tab));
 document.querySelectorAll('nav button').forEach(n=>n.classList.toggle('on',n.dataset.go===tab));
}
async function prices(){
 try{
  const q=encodeURIComponent(JSON.stringify(data().symbols));
  const rows=await (await fetch('https://data-api.binance.vision/api/v3/ticker/price?symbols='+q)).json();
  rows.forEach(r=>px[r.symbol]=+r.price); show();
  $('live').textContent='na żywo: '+new Date().toLocaleTimeString('pl');
 }catch(e){$('live').textContent='brak połączenia z Binance'}
 setTimeout(prices,2000);
}
const bar=(t,o,h,l,c)=>({time:t/1000-new Date().getTimezoneOffset()*60,open:+o,high:+h,low:+l,close:+c});
async function draw(){
 if(!window.LightweightCharts){$('chartmsg').textContent='Nie udało się załadować biblioteki wykresów.';return}
 const sym=$('sym').value, iv=$('iv').value, mine=++gen;
 if(socket) socket.close();
 if(!chart){
  chart=LightweightCharts.createChart($('chart'),{autoSize:true,layout:{background:{color:'#241238'},textColor:'#e9d5ff'},
   grid:{vertLines:{color:'#35204d'},horzLines:{color:'#35204d'}},timeScale:{timeVisible:true}});
  series=chart.addCandlestickSeries({upColor:'#4ade80',downColor:'#f87171',borderVisible:false,wickUpColor:'#4ade80',wickDownColor:'#f87171'});
 }
 try{
  const rows=await (await fetch(`https://data-api.binance.vision/api/v3/klines?symbol=${sym}&interval=${iv}&limit=500`)).json();
  if(mine!==gen) return;
  series.setData(rows.map(k=>bar(k[0],k[1],k[2],k[3],k[4]))); chart.timeScale().scrollToRealTime();
  lines.forEach(l=>series.removePriceLine(l)); lines=[];
  const p=data().open[sym];
  if(p) for(const [title,price,color] of [['wejście',p.entry,'#c084fc'],['SL',p.stop,'#f87171'],['TP1',p.tp1,'#4ade80'],['TP2',p.tp2,'#4ade80'],['TP3',p.tp3,'#4ade80']])
   lines.push(series.createPriceLine({title,price,color}));
  $('chartmsg').textContent='';
  const open=()=>{
   if(mine!==gen) return;
   socket=new WebSocket(`wss://data-stream.binance.vision/ws/${sym.toLowerCase()}@kline_${iv}`);
   socket.onmessage=e=>{const k=JSON.parse(e.data).k; if(mine===gen) series.update(bar(k.t,k.o,k.h,k.l,k.c))};
   socket.onclose=()=>setTimeout(()=>{if(mine===gen) draw()},3000);
  };
  open();
 }catch(e){$('chartmsg').textContent='Nie udało się pobrać wykresu.'}
}
function go(name){tab=name;sessionStorage.setItem('tab',name);show();if(name==='wykresy')draw()}
async function reload(){
 try{
  const t=await (await fetch(location.pathname+'?t='+Date.now(),{cache:'no-store'})).text();
  const doc=new DOMParser().parseFromString(t,'text/html');
  for(const id of ['top','pages']){const n=doc.getElementById(id); if(n) $(id).replaceWith(n)}
  show();
 }catch(e){}
}
document.querySelectorAll('nav button').forEach(n=>n.onclick=()=>go(n.dataset.go));
$('sym').onchange=$('iv').onchange=draw;
show(); go(tab); prices(); setInterval(reload,60000);
"""


def render(s):
    b, e = s["book"], html.escape
    when = lambda t: time.strftime("%d.%m %H:%M UTC", time.gmtime(t))
    name = lambda k: NAMES.get(k, k)

    def table(rows):
        if not rows:
            return "<p class=dim>brak danych</p>"
        head = "".join(f"<th>{e(str(k))}" for k in rows[0])
        body = "".join("<tr>" + "".join(f"<td>{e('–' if v is None else str(v))}" for v in r.values())
                       for r in rows)
        return f"<div class=scroll><table><tr>{head}{body}</table></div>"

    cards = "".join(
        f"<div class=card><b>{e(name(a['symbol']))}</b> · {e(a['decision_status'])} · {a['score']}/100 · "
        f"<b class=px data-s=\"{e(a['symbol'])}\">–</b><br>"
        f"<span class=dim>1D {a['trend_1d']} · 4H {a['trend_4h']} · 1H {a['trend_1h']}</span><br>{e(a['reason'])}"
        f"<details><summary>pełna analiza</summary><pre>{e(json.dumps(a, ensure_ascii=False, indent=1))}</pre></details></div>"
        for a in s["analysis"].values())
    ys = [y for _, y in s["history"]]
    line = ""
    if len(ys) > 1:
        lo, hi = min(ys), max(ys)
        line = " ".join(f"{i * 600 / (len(ys) - 1):.1f},{140 - (y - lo) / ((hi - lo) or 1) * 130:.1f}"
                        for i, y in enumerate(ys))
    opened = [{"rynek": name(k), "kierunek": p["side"], "wejście": num(p["entry"]), "SL": num(p["stop"]),
               "TP1": num(p["tp1"]), "TP2": num(p["tp2"]), "TP3": num(p.get("tp3")), "punkty": p["score"]}
              for k, p in b["open"].items()]
    journal = "".join(
        f"<div class=card><b>{e(name(x['sym']))} {x['side']}</b> · {x['pnl']:+.2f} $ ({x['r']:+.2f} R)<br>"
        f"<span class=dim>{when(x['t_open'])} → {when(x['t_close'])}</span><br>"
        f"wejście {num(x['entry'])} · SL {num(x.get('sl')) or '–'} · TP1 {num(x.get('tp1')) or '–'} · TP3 {num(x.get('tp3')) or '–'}<br>"
        f"wyjście: {e(x['why'])} po {num(x['exit'])}<br>"
        f"<span class=dim>za wejściem ({x['score']} pkt): "
        f"{e(', '.join(f'{k} {v}' for k, v in (x.get('points') or {}).items() if v) or 'brak zapisu')}</span></div>"
        for x in b["closed"][-30:][::-1]) or "<p class=dim>Jeszcze nie ma zamkniętych pozycji.</p>"
    res = s["backtest"] if s["backtest"] and "elements" in s["backtest"] else {}
    upcoming = [{"kiedy": when(t), "wydarzenie": n} for t, n in events() if t > time.time() - 3600][:12]
    book = json.dumps({"cash": b["cash"], "open": b["open"], "marks": b["marks"], "symbols": SYMBOLS,
                       "run": time.time()}).replace("<", "\\u003c")
    eq = equity(b)
    buttons = "".join(f"<button data-go={k}>{v}</button>" for k, v in
                      (("pulpit", "Pulpit"), ("wykresy", "Wykresy"), ("dziennik", "Dziennik"),
                       ("backtest", "Backtest"), ("kalendarz", "Kalendarz")))
    options = "".join(f"<option>{x}</option>" for x in SYMBOLS)
    return f"""<!doctype html><html lang=pl><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>AI Trader</title>
<style>{PAGE_CSS}</style>
<div id=top><div class=dim>AI Trader · wirtualne $</div><div class=big id=eq>${eq:.2f}</div>
<div class=dim>{(eq / START - 1) * 100:+.2f}% · ostatnia analiza {when(time.time())}</div></div>
<div class=dim id=live></div><div id=warn></div><nav>{buttons}</nav>
<section class=tab data-tab=wykresy><select id=sym>{options}</select>
<select id=iv><option>1m</option><option selected>5m</option><option>15m</option><option>1h</option></select>
<p id=chartmsg class=dim></p><div id=chart></div>
<p class=dim>Świece na żywo z Binance (tylko krypto). Linie: wejście, SL i TP otwartej pozycji.</p></section>
<div id=pages>
<section class=tab data-tab=pulpit><p style=color:#fca5a5>{e(s['error'])}</p>
<svg viewBox="0 0 600 150"><polyline fill=none stroke="#c084fc" stroke-width=2 points="{line}"/></svg>
<h3>Otwarte pozycje</h3>{table(opened)}<h3>Analiza rynków</h3>{cards}</section>
<section class=tab data-tab=dziennik><h3>Wyniki na żywo</h3>{table([stats(b)])}<h3>Pozycje</h3>{journal}
<h3>Sygnały i odmowy</h3>{table(s.get('log', [])[-20:][::-1])}</section>
<section class=tab data-tab=backtest><p class=dim>{BACKTEST_DAYS} dni, BTC/ETH/SOL, świece 5M, po prowizji i poślizgu.
Policzony: {when(s['backtest_t']) if res else 'jeszcze nie'}. Bez kalendarza i AI.</p>
<h3>Ostatni rok</h3>{table(res.get('table'))}<h3>Rok wcześniej (kontrola)</h3>{table(res.get('older'))}<h3>Czy wynik się powtarza?</h3>{table(res.get('periods'))}
<h3>Które elementy działają (wariant próg 70)</h3>{table(res.get('elements'))}
<h3>Kalibracja punktów</h3>{table(res.get('calib'))}
<p class=dim>Wynik z przeszłości nie gwarantuje zysku.</p></section>
<section class=tab data-tab=kalendarz><h3>Nadchodzące (USA)</h3>{table(upcoming)}
<p class=dim>Od 30 min przed do 60 min po wydarzeniu robot nie otwiera nowych pozycji. Daty z bls.gov i federalreserve.gov,
tylko 2027. Wydarzenia krypto dodasz w EXTRA_EVENTS w bot.py.</p></section>
<script type="application/json" id=book>{book}</script></div>
<script src="https://cdn.jsdelivr.net/npm/lightweight-charts@4.2.0/dist/lightweight-charts.standalone.production.js"></script>
<script>{PAGE_JS}</script></html>"""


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
