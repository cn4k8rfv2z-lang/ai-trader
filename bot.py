#!/usr/bin/env python3
"""AI Trader: paper trading (WIRTUALNE pieniądze), bez prawdziwych zleceń.

Każde uruchomienie: pobiera świece, nadrabia przerwy, pilnuje SL/TP, ocenia setupy 0-100,
raz na tydzień robi backtest i zapisuje stronę do public/index.html.
Wyłącznik awaryjny: utwórz w repozytorium plik STOP (usuń go, żeby wznowić).
"""
import bisect, calendar, html, json, os, random, time, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor

VERSION = "8.2"
SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "BNBUSDT", "ADAUSDT", "DOGEUSDT"]
FOREX = ["EURUSD=X", "GBPUSD=X", "AUDUSD=X", "NZDUSD=X"]   # tylko pary kwotowane w USD
OTHER = ["GC=F", "^GSPC", "^NDX", "^DJI", "HE=F"]           # złoto, S&P 500, Nasdaq 100, Dow, lean hogs
MARKETS = SYMBOLS + FOREX + OTHER
NAMES = {"GC=F": "ZŁOTO", "^GSPC": "S&P500", "^NDX": "NASDAQ100", "^DJI": "DOW JONES", "HE=F": "LEAN HOGS"}
START = 10_000.0
RISK = 0.005            # 0,5% kapitału na transakcję
DAY_LOSS = 0.02         # po -2% w ciągu dnia brak nowych pozycji
MAX_OPEN = 3
MAX_SAME_SIDE = 2       # krypto są mocno skorelowane
MIN_SCORE = 80
MIN_RR = 2.0
FEE, SLIP = 0.001, 0.0005
BACKTEST_DAYS = 365
BACKTEST_EVERY = 7 * 86400   # rok świec 5M liczy się kilka minut, więc raz na tydzień
PORTFOLIO_RISK = 0.015       # łączne otwarte ryzyko maks. 1,5%
COOLDOWN = 3600              # po zamknięciu godzina przerwy na tym rynku
LOSS_STREAK, STREAK_PAUSE = 3, 12 * 3600    # po 3 stratach z rzędu 12 h przerwy
KILL_DD = 0.10                             # spadek 10% od szczytu blokuje nowe pozycje
# zmienność (ATR 1H / cena): poniżej pierwszej za mało ruchu, powyżej drugiej zbyt dziko
VOL = {"crypto": (0.0025, 0.03), "forex": (0.0003, 0.006), "other": (0.0008, 0.015)}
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


def kind(sym):
    return "forex" if sym in FOREX else "other" if sym in OTHER else "crypto"


# ---------- dane ----------
def http_json(url, body=None, headers=None):
    req = urllib.request.Request(url, json.dumps(body).encode() if body else None, headers or {})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def costs(sym):
    """(prowizja, poślizg) dla danego rynku."""
    if sym in FOREX:
        return 0.00002, 0.00005
    if sym == "HE=F":                  # szerszy spread niż na złocie i indeksach
        return 0.0001, 0.0007
    if sym in OTHER:
        return 0.0001, 0.0001
    return FEE, SLIP


HOG_MONTHS = ((2, "G"), (4, "J"), (5, "K"), (6, "M"), (7, "N"), (8, "Q"), (10, "V"), (12, "Z"))
HOG_SRC = {}                # skąd wzięły się świece świń, osobno dla każdego interwału


def hog_contract(t=None):
    """Najbliższy kontrakt na świnie; od 6. dnia miesiąca wygaśnięcia bierzemy następny."""
    g = time.gmtime(time.time() if t is None else t)
    for year in (g.tm_year, g.tm_year + 1):
        for month, code in HOG_MONTHS:
            if (year, month, 5) >= (g.tm_year, g.tm_mon, g.tm_mday):
                return f"HE{code}{year % 100:02d}.CME"


def yahoo_chart(sym, interval, spans):
    """Świece z Yahoo. Dla świń najpierw jeden kontrakt, bo seria HE=F miesza dwa."""
    if sym != "HE=F":
        return yahoo_raw(sym, interval, spans)
    contract = hog_contract()
    try:
        r = yahoo_raw(contract, interval, spans)
        if sum(x is not None for x in r["indicators"]["quote"][0]["close"]) >= 100:
            HOG_SRC[interval] = contract
            return r
    except Exception:
        pass
    r = yahoo_raw(sym, interval, spans)
    HOG_SRC[interval] = sym
    return r


def yahoo_raw(sym, interval, spans):
    """Pierwsza odpowiedź Yahoo, w której są świece."""
    problem = "brak świec"
    for span in spans:
        for host in ("query1", "query2"):
            try:
                r = http_json(f"https://{host}.finance.yahoo.com/v8/finance/chart/"
                              f"{urllib.parse.quote(sym)}?interval={interval}&range={span}",
                              headers={"User-Agent": "Mozilla/5.0"})["chart"]["result"][0]
                if r.get("timestamp"):
                    return r
            except Exception as e:
                problem = type(e).__name__
    raise ValueError(f"Yahoo {interval}: {problem}")


def yahoo(sym, tf, count):
    """Forex, złoto i indeksy (nieoficjalne API Yahoo, bywa opóźnione)."""
    interval, spans = {"5m": ("5m", ("5d", "1mo", "60d")), "1h": ("60m", ("6mo", "1y")),
                       "4h": ("60m", ("6mo", "1y")), "1d": ("1d", ("5y", "2y"))}[tf]
    r = yahoo_chart(sym, interval, spans)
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


def context(d1, h4, h1, sym="BTCUSDT"):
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
    low, high = {"crypto": (0.002, 0.03), "forex": (0.0003, 0.006), "other": (0.0008, 0.015)}[kind(sym)]
    regime = ("chaotyczny" if ratio > high else "niska zmienność" if ratio < low
              else "trend" if adx >= 25 else "konsolidacja")
    return {"d1": trend(d1), "h4": trend(h4), "h1": trend(h1), "struct": structure(h1),
            "atr": atr, "adx": adx, "rsi": rsi(closes), "hist": macd[-1] - ema(macd, 9)[-1],
            "highs": hi[-6:] + extra + equal_h, "lows": lo[-6:] + extra + equal_l, "regime": regime,
            "bos": bos(h1), "zones": zones(h1[-80:], atr), "poc": poc(h1[-120:]), "fib": fib,
            "div": divergence(h1), "obv": obv_slope(h1), "boll": boll, "levels": levels,
            "equal_highs": equal_h, "equal_lows": equal_l}


# ---------- ocena setupu ----------
def far_target(rr, regime):
    """Dynamiczny TP3 w R: do najbliższego poziomu, w trendzie dalej (2R-5R)."""
    return min(max(rr, MIN_RR), 5.0 if regime == "trend" else 3.0)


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
        low, high = VOL[kind(sym)]
        if not low <= atr / c <= high:
            veto.append("zmienność " + ("za mała" if atr / c < low else "ekstremalna"))
        total = sum(points.values())
        if not any(x[5] for x in m5[-21:]):       # brak wolumenu (forex, indeksy): skala bez niego
            total = round((total - points["wolumen"]) * 100 / 90)
        sig = {"side": side, "score": total, "points": points, "stop": stop,
               "tp1": c + d * risk, "tp2": c + d * max(MIN_RR, min(rr, 3.0)) * risk,
               "tp3": c + d * far_target(rr, ctx["regime"]) * risk, "rr": rr, "veto": veto, "price": c,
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
    if day > (b["day"] or ""):     # tylko w przód: zamknięte rynki mają stare świece
        b["day"], b["day_start"] = day, equity(b)


def open_position(b, sym, sig, price, t, min_score=MIN_SCORE):
    d = 1 if sig["side"] == "LONG" else -1
    fee, slip = costs(sym)
    entry = price * (1 + d * slip)
    risk = d * (entry - sig["stop"])
    legacy = sig.get("legacy")          # wariant porównawczy bez nowych reguł
    veto = [v for v in sig["veto"] if not (legacy and v.startswith("zmienność"))]
    if b.get("halt"):
        return b["halt"]
    if b.get("record") and b["peak"] and 1 - equity(b) / b["peak"] >= KILL_DD:
        b["dd_lock"] = True
    if b.get("dd_lock"):                # blokada zostaje, dopóki nie pojawi się plik RESUME
        return "kill switch: spadek 10% od szczytu"
    last = b["closed"][-LOSS_STREAK:]
    if (not legacy and len(last) == LOSS_STREAK and all(x["pnl"] < 0 for x in last)
            and t - last[-1]["t_close"] < STREAK_PAUSE):
        return "przerwa po serii strat"
    if veto or sig["score"] < min_score or risk <= 0:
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
    far = 3.0 if legacy else far_target(sig.get("rr", 3.0), sig.get("regime"))
    notify(b, f"Otwarto {sig['side']} {NAMES.get(sym, sym)} po {num(entry)}, SL {num(sig['stop'])}, "
              f"{sig['score']} pkt ({when(t)})")
    b["open"][sym] = {"regime": sig.get("regime"), "chart": list(sig.get("pre") or []), "fills": [],
                      "eq0": eq, "no_tp1": sig.get("no_tp1", False), "d": d, "side": sig["side"], "entry": entry, "qty": qty, "stop": sig["stop"],
                      "tp1": entry + d * risk, "tp2": entry + d * 2 * risk, "tp3": entry + d * far * risk,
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
    p.setdefault("fills", []).append([t, num(price), why])
    notify(b, f"{why} {NAMES.get(sym, sym)} po {num(price)}: {pnl:+.2f} $ ({when(t)})")
    if p["qty"] <= 1e-12:
        del b["open"][sym]
        b.setdefault("cool", {})[sym] = t
        b["closed"].append({"regime": p.get("regime"), "chart": p.get("chart"), "fills": p.get("fills"),
                            "sl": p.get("stop0"), "tp1": p["tp1"], "tp3": p.get("tp3"), "points": p["points"],
                            "sym": sym, "side": p["side"], "t_open": p["t"], "t_close": t,
                            "entry": p["entry"], "exit": price, "why": why, "pnl": p["pnl"],
                            "r": p["pnl"] / p["risk_usd"], "score": p["score"],
                            "ret": p["pnl"] / p["eq0"] if p.get("eq0") else None,
                            "mfe_r": p["mfe"], "mae_r": p["mae"], "version": p["version"]})


def manage(b, sym, candle):
    t, o, h, l, c = candle[:5]
    b["marks"][sym] = c
    p = b["open"].get(sym)
    if not p or t <= p["t"]:
        return
    d, r = p["d"], p["r"]
    if p.get("chart") and t > p["chart"][-1][0]:
        p["chart"].append([t, o, h, l, c])
        if len(p["chart"]) > 300:             # zostaje okolica wejścia i najnowsze świece
            del p["chart"][60]
    worst, best = (l, h) if d == 1 else (h, l)
    p["mfe"] = max(p["mfe"], d * (best - p["entry"]) / r)
    p["mae"] = max(p["mae"], d * (p["entry"] - worst) / r)
    if d * (worst - p["stop"]) <= 0:            # gdy w świecy był i SL i TP, zakładamy SL
        fill = o if d * (o - p["stop"]) < 0 else p["stop"]
        close_part(b, sym, p["qty"], fill, ["SL", "BE", "trailing"][p["hit"]], t)
        return
    if p["hit"] == 0 and d * (best - p["tp1"]) >= 0:
        p["hit"], p["stop"] = 1, p["entry"]
        if not p.get("no_tp1"):              # wariant testowy: na TP1 tylko SL na wejście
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
    if b.get("record") and 1 - eq / b["peak"] >= KILL_DD and not b.get("dd_lock"):
        b["dd_lock"] = True
        notify(b, "Kill switch: spadek 10% od szczytu, nowe pozycje zablokowane.")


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


def range_only(sig):
    return sig if sig["regime"] == "konsolidacja" else {**sig, "veto": sig["veto"] + ["rynek nie jest boczny"]}


def compare(new, old):
    """Które warianty są lepsze od obecnej strategii w OBU latach."""
    before = {x["wariant"]: x for x in old or []}
    now = {x["wariant"]: x for x in new or []}
    if LIVE not in now or LIVE not in before:
        return "Porównanie pojawi się po policzeniu backtestu."
    out = []
    for name, x in now.items():
        y = before.get(name)
        if name in (LIVE, "próg 70") or not y:
            continue
        if x["wynik %"] > now[LIVE]["wynik %"] and y["wynik %"] > before[LIVE]["wynik %"]:
            note = "zarabia w obu latach" if min(x["wynik %"], y["wynik %"]) > 0 else "nadal nie zarabia w obu latach"
            if min(x["transakcje"], y["transakcje"]) < 30:
                note += ", mało transakcji"
            out.append(f"{name} ({note})")
    return ("Lepsze od obecnej w obu latach: " + "; ".join(out) + "." if out
            else "Żadna poprawka nie jest lepsza od obecnej w obu latach.")


LIVE = "na żywo (80)"
VARIANTS = {   # nazwa: (próg, zmiana sygnału)
    LIVE: (MIN_SCORE, lambda g: g),
    "próg 70": (70, lambda g: g),
    "szerszy SL": (MIN_SCORE, widen),
    "bez nowych reguł": (MIN_SCORE, lambda g: {**g, "legacy": True}),
    # poprawki obecnej strategii do sprawdzenia (handel na żywo ich jeszcze nie używa)
    "tylko rynek boczny": (MIN_SCORE, lambda g: range_only(g)),
    "bez zamykania na TP1": (MIN_SCORE, lambda g: {**g, "no_tp1": True}),
    "boczny + szerszy SL": (MIN_SCORE, lambda g: range_only(widen(g))),
}


def group(rows):
    r = [x["r"] for x in rows]
    return {"n": len(r), "win %": round(100 * sum(v > 0 for v in r) / len(r)) if r else None,
            "śr. R": round(sum(r) / len(r), 2) if r else None}


def backtest(days_ago=0, detail=True):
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
                                           for tf in ("1d", "4h", "1h")), s))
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
    result = {"table": table, "periods": periods, "elements": elements, "calib": calib}
    if detail:
        rows = books[LIVE]["closed"]
        result.update(mc=monte_carlo([x["ret"] for x in rows]), heat=heat(rows), found=analyze(rows, 10),
                      assets=breakdown(rows, lambda x: x["sym"], "rynek"),
                      regimes=breakdown(rows, lambda x: x.get("regime") or "?", "stan rynku"))
        result["ai_note"] = ai_note({k: result[k] for k in ("table", "found", "assets", "regimes")})
    return result


# ---------- świnie: osobny backtest ----------
HOG = "HE=F"


HOG_BARS = {}               # świece do wykresu w zakładce Świnie


def hog_rows(interval, spans, sec):
    r = yahoo_chart(HOG, interval, spans)
    q = r["indicators"]["quote"][0]
    return [(t + sec, o, h, l, c, v or 0, (v or 0) / 2) for t, o, h, l, c, v in
            zip(r["timestamp"], q["open"], q["high"], q["low"], q["close"], q["volume"])
            if None not in (o, h, l, c) and t + sec <= time.time()]


HOG_SIM = {}                # wyniki strategii świń z tego uruchomienia
HOG_BARS_IN_TRADE = 50      # po tylu świecach zamykamy, nawet bez celu


def hog_indicators(bars):
    """Dla każdej świecy: wstęgi (20, 2), RSI 14, ATR 14. Tylko z danych do tej świecy."""
    out, up, dn, atr = [], 0.0, 0.0, 0.0
    for i, (_, o, h, l, c, *_rest) in enumerate(bars):
        prev = bars[i - 1][4] if i else c
        up = (up * 13 + max(c - prev, 0)) / 14
        dn = (dn * 13 + max(prev - c, 0)) / 14
        atr = (atr * 13 + max(h - l, abs(h - prev), abs(l - prev))) / 14
        w = [x[4] for x in bars[max(0, i - 19):i + 1]]
        mid = sum(w) / len(w)
        dev = (sum((v - mid) ** 2 for v in w) / len(w)) ** 0.5
        rsi = 100 - 100 / (1 + up / dn) if dn else (100 if up else 50)
        out.append({"lo": mid - 2 * dev, "mid": mid, "hi": mid + 2 * dev, "rsi": rsi, "atr": atr})
    return out


def hog_signal(bars, ind, i):
    """LONG: dołek pod wstęgą z niskim RSI i świeca zawracająca w górę. SHORT odwrotnie."""
    if i < 30:
        return None
    _, o, h, l, c, *_rest = bars[i]
    last = range(i - 2, i + 1)
    if (any(bars[k][3] < ind[k]["lo"] for k in last) and min(ind[k]["rsi"] for k in last) < 30
            and c > o and c > bars[i - 1][4] and c < ind[i]["mid"]):
        return 1, min(bars[k][3] for k in last) - 0.5 * ind[i]["atr"]
    if (any(bars[k][2] > ind[k]["hi"] for k in last) and max(ind[k]["rsi"] for k in last) > 70
            and c < o and c < bars[i - 1][4] and c > ind[i]["mid"]):
        return -1, max(bars[k][2] for k in last) + 0.5 * ind[i]["atr"]
    return None


HOG_JUMP = 0.03             # zmiana zamknięcia o ponad 3% w jednej świecy
HOG_RANGE = 0.04            # albo zasięg świecy ponad 4%


def hog_jumps(bars):
    """Numery świec z nienaturalnym skokiem (błąd danych, zmiana kontraktu albo prawdziwy szok)."""
    return {i for i in range(1, len(bars))
            if abs(bars[i][4] / bars[i - 1][4] - 1) > HOG_JUMP
            or (bars[i][2] - bars[i][3]) / bars[i - 1][4] > HOG_RANGE}


def hog_sim(bars, start):
    """Osobny wirtualny portfel świń. Sygnał na zamkniętej świecy, wejście na otwarciu następnej."""
    fee, slip = costs(HOG)
    ind = hog_indicators(bars)
    jumps = hog_jumps(bars)
    eq, peak, dd, pos, pending, trades = START, START, 0.0, None, None, []

    def close(price, t, why):
        nonlocal eq, peak, dd, pos
        price *= 1 - pos["d"] * slip
        pnl = pos["d"] * (price - pos["entry"]) * pos["qty"] - fee * pos["qty"] * (price + pos["entry"])
        eq += pnl
        peak = max(peak, eq)
        dd = max(dd, 1 - eq / peak)
        trades.append({"d": pos["d"], "t_open": pos["t"], "t_close": t, "entry": pos["entry"], "exit": price,
                       "pnl": pnl, "r": pnl / pos["risk"], "why": why,
                       "jump": any(k in jumps for k in range(pos["i"] - 3, i + 1))})
        pos = None

    for i in range(30, len(bars)):
        t, o, h, l, c, *_rest = bars[i]
        if pending and t > start:
            d, stop = pending
            if pos and pos["d"] != d:
                close(o, t, "sygnał w drugą stronę")
            entry = o * (1 + d * slip)
            if not pos and d * (entry - stop) > 0:
                risk = eq * RISK
                qty = min(risk / abs(entry - stop), eq / entry)
                pos = {"d": d, "entry": entry, "stop": stop, "qty": qty, "risk": abs(entry - stop) * qty,
                       "t": t, "i": i}
        if pos:
            d, stop, goal = pos["d"], pos["stop"], ind[i - 1]["hi" if pos["d"] == 1 else "lo"]
            bad, good = (l, h) if d == 1 else (h, l)
            if d * (bad - stop) <= 0:               # gdy w jednej świecy oba poziomy, liczymy stop
                close(o if d * (o - stop) <= 0 else stop, t, "stop")
            elif d * (good - goal) >= 0 and d * (goal - pos["entry"]) > 0:
                close(o if d * (o - goal) >= 0 else goal, t, "górka" if d == 1 else "dołek")
            elif i - pos["i"] >= HOG_BARS_IN_TRADE:
                close(c, t, "limit czasu")
        pending = hog_signal(bars, ind, i)

    wins = sum(x["pnl"] for x in trades if x["pnl"] > 0)
    losses = -sum(x["pnl"] for x in trades if x["pnl"] <= 0)
    ranges = sorted(x[2] - x[3] for x in bars)
    typical = ranges[len(ranges) // 2]
    return {"trades": trades, "open": pos, "eq": eq, "dd": dd, "signal": pending,
            "n": len(trades), "pnl": eq - START,
            "win": round(100 * sum(x["pnl"] > 0 for x in trades) / len(trades)) if trades else None,
            "pf": round(wins / losses, 2) if losses else None,
            "rsi": ind[-1]["rsi"], "lo": ind[-1]["lo"], "hi": ind[-1]["hi"], "price": bars[-1][4],
            "spikes": sum(x[2] - x[3] > 5 * typical for x in bars) if typical else 0, "bars": len(bars),
            "jumps": [(bars[k][0], bars[k - 1][4], bars[k][4], bars[k][2], bars[k][3]) for k in sorted(jumps) if bars[k][0] > start]}


def update_hog(s):
    """Liczy strategię świń; błąd nie może zatrzymać robota."""
    hog = s.setdefault("hog", {})
    for old in ("daily", "res", "t"):
        hog.pop(old, None)
    hog.setdefault("start", time.time())
    for tf, interval, spans, sec in (("15m", "15m", ("60d", "1mo"), 900), ("1h", "60m", ("2y", "1y"), 3600),
                                     ("1d", "1d", ("5y", "2y"), 86400)):
        try:
            rows = hog_rows(interval, spans, sec)
        except Exception as e:
            hog["error"] = f"{type(e).__name__}: {e}"
            continue
        HOG_BARS[tf] = [list(x[:6]) for x in rows][-1200:]
        if tf == "1d":
            continue
        hog["error"] = ""
        HOG_SIM[tf] = hog_sim(rows, 0)
        HOG_SIM[tf]["source"] = (HOG_SRC.get(interval), rows[0][0], rows[-1][0])
        if tf == "1h":
            year = [x for x in rows if x[0] > time.time() - 365 * 86400 - 40 * 86400]
            HOG_SIM["year"] = hog_sim(year, time.time() - 365 * 86400)
            HOG_SIM["year"]["source"] = HOG_SIM[tf]["source"]
            if HOG_SRC.get(interval) != HOG:           # na mieszanych danych nie gramy
                HOG_SIM["live"] = hog_sim(rows, hog["start"])


INTERVALS = (("15m", "15 minut"), ("30m", "30 minut"), ("1h", "1 godzina"), ("2h", "2 godziny"),
             ("4h", "4 godziny"), ("1d", "1 dzień"), ("1w", "1 tydzień"), ("1M", "1 miesiąc"))


def hog_trades(trades):
    return table([{"wejście": when(x["t_open"]), "kierunek": "LONG" if x["d"] == 1 else "SHORT",
                   "cena wej.": num(x["entry"]), "cena wyj.": num(x["exit"]), "wyjście": x["why"],
                   "wynik $": round(x["pnl"], 2), "R": round(x["r"], 2)} for x in trades[-20:][::-1]])


def hog_data_check(res):
    """Ile z wyniku zależy od podejrzanych świec i od pojedynczych trafień."""
    trades = res["trades"]
    clean = [x for x in trades if not x["jump"]]
    total, kept = sum(x["pnl"] for x in trades), sum(x["pnl"] for x in clean)
    rest = total - sum(sorted((x["pnl"] for x in trades if x["pnl"] > 0), reverse=True)[:2])
    if not res["jumps"]:
        verdict = "Nie znalazłem nienaturalnych skoków w tych danych."
    elif total <= 0:
        verdict = "Strategia nie zarabia nawet z uwzględnieniem skoków."
    elif kept <= 0:
        verdict = "Zysk znika bez transakcji przy skokach. Nie można mu ufać."
    else:
        verdict = "Zysk zostaje także bez transakcji przy skokach."
    if total > 0 and rest <= 0:
        verdict += " Bez 2 najlepszych trafień zysku nie ma."
    rows = [{"kiedy": when(t), "z": num(a), "na": num(b), "zmiana %": round(100 * (b / a - 1), 1),
             "maks.": num(h), "min.": num(low)} for t, a, b, h, low in res["jumps"][-15:][::-1]]
    return (f"<h3>Sprawdzenie danych</h3><div class=card><b>{e(verdict)}</b></div>"
            + tiles([("skoki w danych", len(res["jumps"])),
                     ("wszystkie transakcje", f"{total:+.0f} $ ({len(trades)})"),
                     ("bez tych przy skokach", f"{kept:+.0f} $ ({len(clean)})"),
                     ("bez 2 najlepszych", f"{rest:+.0f} $")])
            + (f"<h3>Ostatnie skoki</h3>{table(rows)}" if rows else ""))


def hog_test(res, title, note):
    if not res:
        return f"<h3>{title}</h3><p class=dim>Brak danych.</p>"
    if not res["n"]:
        return f"<h3>{title}</h3><div class=card><b>Zero transakcji.</b></div><p class=dim>{note}</p>"
    verdict = f"{'Zysk' if res['pnl'] > 0 else 'Strata'} {res['pnl']:+.2f} $ na {res['n']} transakcjach."
    if res["n"] < 30:
        verdict += " To za mało, żeby wyciągać wnioski."
    months, half = {}, res["trades"][len(res["trades"]) // 2]["t_open"]
    for x in res["trades"]:
        months.setdefault(time.strftime("%Y-%m", time.gmtime(x["t_open"])), []).append(x["pnl"])
    first = sum(x["pnl"] for x in res["trades"] if x["t_open"] < half)
    second = sum(x["pnl"] for x in res["trades"] if x["t_open"] >= half)
    return (f"<h3>{title}</h3><div class=card><b>{e(verdict)}</b></div><p class=dim>{note}</p>"
            + tiles([("trafione", f"{res['win']}%"), ("profit factor", res["pf"] or "–"),
                     ("najgorszy spadek", f"{100 * res['dd']:.2f}%"),
                     ("1. / 2. połowa", f"{first:+.0f} $ / {second:+.0f} $")])
            + hog_data_check(res)
            + "<h3>Po miesiącach</h3>"
            + table([{"miesiąc": m, "transakcje": len(v), "wynik $": round(sum(v), 2)} for m, v in sorted(months.items())])
            + "<h3>Ostatnie transakcje</h3>" + hog_trades(res["trades"]))


def hog_source(res):
    """Opis danych pod testem: który kontrakt i z jakich dni."""
    src, first, last = (res or {}).get("source") or (None, 0, 0)
    if not src:
        return ""
    name = "mieszana seria HE=F (niewiarygodna)" if src == HOG else f"jeden kontrakt {src.split('.')[0]}"
    day = lambda t: time.strftime("%d.%m.%Y", time.gmtime(t))
    return f" Dane: {name}, od {day(first)} do {day(last)}."


def hog_page(s):
    hog = s.get("hog") or {}
    options = "".join(f"<option value={v}{' selected' if v == '1h' else ''}>{n}</option>" for v, n in INTERVALS)
    marks = []
    for x in (HOG_SIM.get("1h") or {}).get("trades", [])[-60:]:
        marks.append([x["t_open"], x["d"], "LONG" if x["d"] == 1 else "SHORT"])
        marks.append([x["t_close"], 0, f"{x['pnl']:+.0f}$"])
    chart = (f"<label>Interwał <select id=hsel>{options}</select></label><p id=hinfo class=dim></p>"
             "<div id=hchart class=chart></div>"
             "<p class=dim>Na 1 godzinie strzałki pokazują wejścia strategii, kółka wyjścia. Słupki na dole to wolumen.</p>"
             f"<script type=\"application/json\" id=hogbars>{json.dumps(HOG_BARS)}</script>"
             f"<script type=\"application/json\" id=hogmarks>{json.dumps(marks)}</script>") if HOG_BARS else \
        "<p class=dim>Brak danych do wykresu.</p>"
    live, now = HOG_SIM.get("live"), ""
    if live:
        pos = live["open"]
        state = (f"Otwarta pozycja {'LONG' if pos['d'] == 1 else 'SHORT'} po {num(pos['entry'])}, stop {num(pos['stop'])}."
                 if pos else
                 f"Sygnał {'LONG' if live['signal'][0] == 1 else 'SHORT'}: wejście na następnej świecy."
                 if live["signal"] else "Czeka na sygnał.")
        now = (f"<div class=card><b>{e(state)}</b><br><span class=dim>cena {num(live['price'])} · RSI {live['rsi']:.0f} · "
               f"wstęgi {num(live['lo'])} – {num(live['hi'])}</span></div>"
               + tiles([("portfel świń", f"${live['eq']:.2f}"), ("zamknięte", live["n"])])
               + (hog_trades(live["trades"]) if live["n"] else "<p class=dim>Od włączenia nie ma jeszcze zamkniętych transakcji.</p>"))
    warn = ""
    h1 = HOG_SIM.get("1h")
    if h1 and (h1.get("source") or ("",))[0] == HOG:
        warn = (f"<p class=warn>Yahoo nie dało kontraktu {hog_contract().split('.')[0]}. Pokazuję starą, mieszaną serię. "
                "Wynikom nie ufaj, handel na żywo jest wstrzymany.</p>")
    if h1 and h1["spikes"] > h1["bars"] * 0.01:
        warn += (f"<p class=warn>Uwaga: {h1['spikes']} z {h1['bars']} świec godzinowych ma zasięg ponad 5 razy większy od typowego. "
                "To mogą być błędy danych, a wtedy wynik testu jest zawyżony albo zaniżony.</p>")
    return (f"<h3>Lean hogs: gra na dołkach i górkach</h3><p class=dim>Osobna strategia i osobny wirtualny portfel, tylko na świniach. "
            f"LONG, gdy cena spadnie pod dolną wstęgę, RSI jest poniżej 30 i świeca zawraca w górę. SHORT odwrotnie. "
            f"Wyjście na przeciwnej wstędze, na stopie albo po {HOG_BARS_IN_TRADE} świecach.</p>"
            f"<p class=warn>{e(hog.get('error', ''))}</p>{warn}{chart}<h3>Teraz</h3>{now}"
            + hog_test(HOG_SIM.get("year"), "Backtest: do roku wstecz (1H)", "Z prowizją i poślizgiem." + hog_source(HOG_SIM.get("year")))
            + hog_test(HOG_SIM.get("15m"), "Dla porównania: 15 minut (ok. 60 dni)", "Ta sama strategia na krótszych świecach." + hog_source(HOG_SIM.get("15m")))
            + "<p class=dim>Wynik z przeszłości nie gwarantuje zysku.</p>")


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


# ---------- analiza ----------
def heat(rows):
    """Średni wynik (R) według dnia tygodnia i 4-godzinnych bloków UTC."""
    cells = [[[] for _ in range(6)] for _ in range(7)]
    for x in rows:
        g = time.gmtime(x["t_open"])
        cells[g.tm_wday][g.tm_hour // 4].append(x["r"])
    return [[[len(c), round(sum(c) / len(c), 2) if c else None] for c in row] for row in cells]


def breakdown(rows, key, label):
    groups = {}
    for x in rows:
        groups.setdefault(key(x), []).append(x)
    out = []
    for k, g in sorted(groups.items(), key=lambda kv: str(kv[0])):
        out.append({label: NAMES.get(k, k), "transakcje": len(g),
                    "win %": round(100 * sum(x["pnl"] > 0 for x in g) / len(g)),
                    "śr. R": round(sum(x["r"] for x in g) / len(g), 2),
                    "wynik $": round(sum(x["pnl"] for x in g), 2)})
    return out


DAYS = ["pon", "wt", "śr", "czw", "pt", "sob", "ndz"]


def analyze(rows, min_n):
    """Szuka warunków z najlepszym i najgorszym średnim R. Niczego w strategii nie zmienia."""
    dims = {"rynek": lambda x: NAMES.get(x["sym"], x["sym"]), "kierunek": lambda x: x["side"],
            "stan rynku": lambda x: x.get("regime") or "?",
            "godziny UTC": lambda x: "%02d-%02d" % ((h := time.gmtime(x["t_open"]).tm_hour // 4 * 4), h + 4),
            "dzień": lambda x: DAYS[time.gmtime(x["t_open"]).tm_wday],
            "punkty": lambda x: "90+" if x["score"] >= 90 else "80-89" if x["score"] >= 80 else "70-79"}
    found = []
    for name, key in dims.items():
        for g in breakdown(rows, key, "v"):
            if g["transakcje"] >= min_n:
                found.append({"warunek": f"{name}: {g['v']}", "transakcje": g["transakcje"], "śr. R": g["śr. R"]})
    found.sort(key=lambda g: g["śr. R"], reverse=True)
    n = min(5, len(found) // 2)
    return {"best": found[:n], "worst": found[::-1][:n]}


def monte_carlo(rs, sims=2000):
    """rs: zwroty kapitału z transakcji (np. -0.004 = -0,4%)."""
    # losuje transakcje (ze zwracaniem): jak bardzo wynik zależy od szczęścia
    if len(rs) < 10:
        return None
    rng = random.Random(1)
    finals, dds, streaks = [], [], []
    for _ in range(sims):
        eq = peak = 1.0
        dd = run = worst = 0
        for r in rng.choices(rs, k=len(rs)):
            eq *= 1 + r
            peak = max(peak, eq)
            dd = max(dd, 1 - eq / peak)
            run = run + 1 if r < 0 else 0
            worst = max(worst, run)
        finals.append(100 * (eq - 1))
        dds.append(100 * dd)
        streaks.append(worst)
    for x in (finals, dds, streaks):
        x.sort()
    q = lambda x, p: round(x[min(len(x) - 1, int(p * len(x)))], 2)
    return {"rows": [
        {"scenariusz": "pechowy (5%)", "wynik %": q(finals, .05), "max spadek %": q(dds, .95), "strat z rzędu": q(streaks, .95)},
        {"scenariusz": "typowy (50%)", "wynik %": q(finals, .5), "max spadek %": q(dds, .5), "strat z rzędu": q(streaks, .5)},
        {"scenariusz": "szczęśliwy (95%)", "wynik %": q(finals, .95), "max spadek %": q(dds, .05), "strat z rzędu": q(streaks, .05)}],
        "loss_chance": round(100 * sum(f < 0 for f in finals) / sims, 1), "trades": len(rs)}


def ai_note(summary):
    """Opcjonalny komentarz AI do statystyk (tylko opis, bez zmian w strategii)."""
    if not API_KEY:
        return None
    try:
        r = http_json("https://api.anthropic.com/v1/messages",
                      {"model": MODEL, "max_tokens": 2000, "messages": [{"role": "user", "content":
                       "To statystyki backtestu bota (paper trading). Napisz po polsku maks. 5 zdań: gdzie radzi sobie "
                       "najlepiej i najgorzej i czy próbka wystarcza do wniosków. Nie obiecuj zysków. "
                       + json.dumps(summary, ensure_ascii=False)}]},
                      {"x-api-key": API_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"})
        return "".join(x.get("text", "") for x in r["content"] if x["type"] == "text")[:1500]
    except Exception:
        return None


# ---------- alerty ----------
def notify(b, text):
    if b.get("record"):
        b.setdefault("events", []).append(text)


def send_telegram(messages):
    token, chat = os.environ.get("TELEGRAM_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not (token and chat and messages):
        return False
    try:
        http_json(f"https://api.telegram.org/bot{token}/sendMessage",
                  {"chat_id": chat, "text": "AI Trader (wirtualne $)\n" + "\n".join(messages)[-3500:]},
                  {"content-type": "application/json"})
        return True
    except Exception as e:                      # nie wypisujemy adresu, bo zawiera token
        print("Telegram: błąd wysyłki", type(e).__name__)
        return False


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
        if sym not in SYMBOLS:              # dłuższa historia dla wykresów
            counts.update({"5m": 900, "1h": 1000, "1d": 1250})
        return {tf: get(sym, tf, counts[tf]) for tf in TF}
    except Exception as e:
        return e


def context_at(data, t, sym):
    """Kontekst tylko ze świec zamkniętych do chwili t (bez podglądania przyszłości)."""
    cut = {tf: data[tf][:bisect.bisect_right([x[0] for x in data[tf]], t)][-200:] for tf in ("1d", "4h", "1h")}
    if min(len(v) for v in cut.values()) < 55:
        return None
    return context(cut["1d"], cut["4h"], cut["1h"], sym)


def add_log(s, t, sym, status, score, why):
    late = " (nadrobione)" if time.time() - t > 900 else ""
    s["log"] = (s.get("log", []) + [{"czas": time.strftime("%d.%m %H:%M", time.gmtime(t)), "para": sym,
                                     "status": status, "punkty": score, "powód": why + late}])[-50:]


def try_entry(s, sym, ctx, sig, t):
    """Wejście po zamknięciu świecy z chwili t."""
    b = s["book"]
    if sym == HOG:
        return "WAIT", "świnie gra osobna strategia (zakładka Świnie)"
    if sym in b["open"]:
        return "WAIT", "pozycja już otwarta"
    event = blackout(t)
    ai_sig = {k: v for k, v in sig.items() if k != "_candles"}
    ok, why = (False, f"kalendarz: {event}") if event else ai_check(sym, ctx, ai_sig)
    if not ok:
        return "REJECTED", why
    data5 = sig.pop("_candles", [])
    pre = [list(x[:5]) for x in data5 if x[0] <= t][-60:]
    refusal = open_position(b, sym, {**sig, "pre": pre}, sig["price"], t)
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
            cache[key] = context_at(data, t, sym)
        ctx = cache[key]
        if not ctx or i < 60:
            continue
        reversal(b, sym, ctx, candle[4], t)
        sig = evaluate(ctx, data["5m"][max(0, i - 99):i + 1], sym)
        if sig and not sig["veto"] and sig["score"] >= MIN_SCORE:
            sig["_candles"] = data["5m"][max(0, i - 70):i + 1]
            status, why = try_entry(s, sym, ctx, sig, t)
            if status != "WAIT":
                add_log(s, t, sym, status, sig["score"], why)
        track_dd(b)


CHARTS = {}                 # świece rynków spoza Binance, dla zakładki Wykresy


CHART_BARS = (("5m", 900), ("1h", 1000), ("1d", 1250))


def chart_only(sym):
    """Świece do samego wykresu: bierze te interwały, które się pobiorą."""
    out = {}
    for tf, n in CHART_BARS:
        try:
            out[tf] = [list(x[:6]) for x in yahoo(sym, tf, n)]
        except Exception:
            pass
    return out


def step(s):
    b, errors, ready = s["book"], [], {}
    b["record"] = True
    stop = os.path.exists("STOP")
    b["halt"] = "kill switch: plik STOP" if stop else None
    if os.path.exists("RESUME") and b.get("dd_lock"):
        b["dd_lock"], b["peak"] = False, equity(b)
    with ThreadPoolExecutor(max_workers=len(MARKETS)) as pool:
        fetched = dict(zip(MARKETS, pool.map(fetch, MARKETS)))
    for sym, data in fetched.items():
        if isinstance(data, Exception):
            errors.append(f"{sym}: {data}" if isinstance(data, ValueError) else f"{sym}: {type(data).__name__}")
            if sym not in SYMBOLS:
                CHARTS[sym] = chart_only(sym)
        elif min(len(data[tf]) for tf in TF) < 55:
            errors.append(f"{sym}: za mało danych")
        else:
            ready[sym] = data
            if sym not in SYMBOLS:
                CHARTS[sym] = {tf: [list(x[:6]) for x in data[tf][-n:]] for tf, n in CHART_BARS}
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
        ctx = context_at(data, m5[-1][0], sym)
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
                sig["_candles"] = m5[-70:]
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
    if stop:
        for sym in list(b["open"]):
            close_part(b, sym, b["open"][sym]["qty"], b["marks"].get(sym, b["open"][sym]["entry"]),
                       "kill switch", time.time())
    s["error"] = "Brak danych: " + ", ".join(errors) if errors else ""
    if s["error"] and s["error"] != s.get("last_error"):
        notify(b, "Błąd: " + s["error"])
    s["last_error"] = s["error"]
    for x in b["closed"][:-10]:                # wykresy trzymamy tylko dla 10 ostatnich
        x.pop("chart", None)
    track_dd(b)
    s["history"] = (s["history"] + [[time.time(), equity(b)]])[-5000:]
    versions = s.setdefault("versions", {})
    old = s.get("version")
    if old and old not in versions and s.get("backtest") and s["backtest"].get("table"):
        versions[old] = {"row": s["backtest"]["table"][0], "t": s["backtest_t"]}
    if time.time() - s["backtest_t"] > BACKTEST_EVERY or s.get("version") != VERSION:
        result = backtest()
        older = backtest(BACKTEST_DAYS, False)
        result["older"] = older["table"]       # poprzedni rok, kontrola
        s["backtest"], s["backtest_t"], s["version"] = result, time.time(), VERSION
        versions[VERSION] = {"row": result["table"][0] if result["table"] else {}, "t": time.time()}
    today = time.strftime("%Y-%m-%d", time.gmtime())
    if s.get("summary_day") != today:
        s["summary_day"] = today
        notify(b, f"Podsumowanie: {equity(b):.2f} $ ({100 * (equity(b) / START - 1):+.2f}%), "
                  f"zamknięte w 24 h: {sum(x['t_close'] > time.time() - 86400 for x in b['closed'])}, "
                  f"otwarte: {len(b['open'])}")


# ---------- strona ----------
PAGE_CSS = """
body{font:15px system-ui;background:#160b24;color:#f3e8ff;max-width:860px;margin:auto;padding:12px}
.dim{color:#b9a5d0}.big{font-size:34px;font-weight:700;color:#c084fc}h3{color:#d8b4fe;margin-bottom:6px}
.card{background:#241238;border:1px solid #48216b;border-radius:12px;padding:12px;margin:8px 0}
nav{display:flex;gap:6px;overflow-x:auto;position:sticky;top:0;background:#160b24;padding:8px 0;z-index:9}
button,select{background:#241238;color:#f3e8ff;border:1px solid #48216b;border-radius:10px;padding:8px 12px;font:inherit;white-space:nowrap}
button.on{background:#7c3aed}.tab{display:none}.tab.on{display:block}
.scroll{overflow-x:auto}table{border-collapse:collapse}td,th{padding:5px 8px;text-align:left;white-space:nowrap;border-bottom:1px solid #35204d}
.heat td{text-align:center;min-width:44px}
pre{overflow-x:auto;font-size:12px}svg{width:100%;background:#241238;border-radius:12px}
.chart{height:420px}.wrap{position:relative}#profile{position:absolute;left:0;top:0;width:100%;height:100%;pointer-events:none;z-index:3}
label{margin-right:10px;white-space:nowrap}.warn{color:#fca5a5}a,summary{color:#c084fc}
.bar{display:inline-block;height:8px;background:#7c3aed;border-radius:4px;vertical-align:middle}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:8px}
.tiles .card{margin:0}.tiles b{display:block;font-size:20px;color:#c084fc}
"""

PAGE_JS = """
let px={}, tab=sessionStorage.getItem('tab')||'pulpit', live, replayChart, socket, lines=[], gen=0;
const $=id=>document.getElementById(id), read=id=>JSON.parse($(id).textContent), data=()=>read('book');
const fmt=v=>v==null?'-':v>=100?v.toFixed(2):v.toPrecision(5);
function show(){
 const b=data();
 document.querySelectorAll('.px').forEach(n=>n.textContent=fmt(px[n.dataset.s]??b.marks[n.dataset.s]));
 let eq=b.cash; for(const [k,p] of Object.entries(b.open)) eq+=p.d*((px[k]??b.marks[k]??p.entry)-p.entry)*p.qty;
 $('eq').textContent='$'+eq.toFixed(2);
 const age=Math.round((Date.now()/1000-b.run)/60);
 $('warn').textContent=age>30?`Ostatnie uruchomienie ${age} min temu. Robot nadrobi przerwę przy następnym.`:'';
 document.querySelectorAll('.tab').forEach(n=>n.classList.toggle('on',n.dataset.tab===tab));
 document.querySelectorAll('nav button').forEach(n=>n.classList.toggle('on',n.dataset.go===tab));
}
async function prices(){
 try{
  const q=encodeURIComponent(JSON.stringify(data().symbols));
  const rows=await (await fetch('https://data-api.binance.vision/api/v3/ticker/price?symbols='+q)).json();
  rows.forEach(r=>px[r.symbol]=+r.price); show();
  $('live').textContent='ceny krypto na żywo: '+new Date().toLocaleTimeString('pl');
 }catch(e){$('live').textContent='brak połączenia z Binance'}
 setTimeout(prices,2000);
}
const local=t=>Math.floor(t)-new Date().getTimezoneOffset()*60;
const bar=(t,o,h,l,c)=>({time:local(t),open:+o,high:+h,low:+l,close:+c});
const SEC={'5m':300,'15m':900,'30m':1800,'1h':3600,'2h':7200,'4h':14400,'1d':86400,'1w':604800,'1M':2592000};
// źródło: lista [czas zamknięcia, o, h, l, c, v]; `span` to długość świecy źródłowej
function regroup(src,iv,span){
 const groups=new Map();
 src.forEach(k=>{
  const start=k[0]-span; let t=Math.floor(start/SEC[iv])*SEC[iv];
  if(iv==='1w'){const day=Math.floor(start/86400);t=(day-(day+3)%7)*86400}
  if(iv==='1M'){const d=new Date(start*1000);t=Date.UTC(d.getUTCFullYear(),d.getUTCMonth(),1)/1000}
  const g=groups.get(t);
  if(!g) groups.set(t,{t,o:k[1],h:k[2],l:k[3],c:k[4],v:k[5]});
  else{g.h=Math.max(g.h,k[2]);g.l=Math.min(g.l,k[3]);g.c=k[4];g.v+=k[5]}
 });
 return [...groups.values()].sort((a,b)=>a.t-b.t).map(g=>({...bar(g.t,g.o,g.h,g.l,g.c),volume:g.v}));
}
const pick=(all,iv)=>{const s=SEC[iv]<900?['5m']:SEC[iv]<3600?['15m','5m']:SEC[iv]<86400?['1h']:['1d'];const f=s.find(x=>(all[x]||[]).length);return f?[all[f],SEC[f]]:null};
function makeChart(el){
 const chart=LightweightCharts.createChart(el,{autoSize:true,layout:{background:{color:'#241238'},textColor:'#e9d5ff'},
  grid:{vertLines:{color:'#35204d'},horzLines:{color:'#35204d'}},timeScale:{timeVisible:true}});
 const series=chart.addCandlestickSeries({upColor:'#4ade80',downColor:'#f87171',borderVisible:false,wickUpColor:'#4ade80',wickDownColor:'#f87171'});
 return {chart,series};
}
const addLines=(series,list)=>list.filter(x=>x[1]!=null).map(([title,price,color])=>series.createPriceLine({title,price,color}));
const isCrypto=s=>data().symbols.includes(s);
let candles=[], extra=[], sym0='', tick=null, noIntraday=false;
const precision=p=>p>=100?2:p>=1?4:5;
function setPrecision(series,p){const n=precision(p);series.applyOptions({priceFormat:{type:'price',precision:n,minMove:Math.pow(10,-n)}})}
function emaList(v,n){const k=2/(n+1);let e=v[0];return v.map(x=>e=x*k+e*(1-k))}
function rsiValue(v,n=14){let up=0,dn=0;for(let i=1;i<v.length;i++){const d=v[i]-v[i-1];up=(up*(n-1)+Math.max(d,0))/n;dn=(dn*(n-1)+Math.max(-d,0))/n}return dn?100-100/(1+up/dn):100}
function structure(c,w=3){
 const highs=[],lows=[],events=[];let hi=null,lo=null,dir=0;
 for(let i=0;i<c.length;i++){
  const j=i-w;
  if(j>=w){const near=c.slice(j-w,j+w+1);
   if(c[j].high===Math.max(...near.map(x=>x.high))){hi={i:j,p:c[j].high};highs.push(hi)}
   if(c[j].low===Math.min(...near.map(x=>x.low))){lo={i:j,p:c[j].low};lows.push(lo)}}
  if(hi&&c[i].close>hi.p){events.push({from:hi.i,to:i,p:hi.p,d:1,name:dir===-1?'CHoCH':'BOS'});dir=1;hi=null}
  if(lo&&c[i].close<lo.p){events.push({from:lo.i,to:i,p:lo.p,d:-1,name:dir===1?'CHoCH':'BOS'});dir=-1;lo=null}
 }
 return {highs,lows,events,dir};
}
function profile(c,bins=24){
 const top=Math.max(...c.map(x=>x.high)),bottom=Math.min(...c.map(x=>x.low)),step=(top-bottom)/bins||1;
 const up=Array(bins).fill(0),dn=Array(bins).fill(0);
 c.forEach(x=>{const k=Math.min(bins-1,Math.floor(((x.high+x.low+x.close)/3-bottom)/step));(x.close>=x.open?up:dn)[k]+=x.volume||0});
 const total=up.map((v,i)=>v+dn[i]),max=Math.max(...total);
 return {bottom,step,up,dn,total,max,poc:max?bottom+(total.indexOf(max)+.5)*step:null};
}
function line(points,color,width=1,style=0){
 const s=live.chart.addLineSeries({color,lineWidth:width,lineStyle:style,priceLineVisible:false,lastValueVisible:false,crosshairMarkerVisible:false,autoscaleInfoProvider:()=>null});
 s.setData(points);extra.push(s);
}
function clearOverlays(){extra.forEach(s=>live.chart.removeSeries(s));extra=[];live.series.setMarkers([])}
function overlays(){
 if(!live||candles.length<30) return;
 clearOverlays();
 const c=candles.slice(-500),n=c.length,st=structure(c),close=c[n-1].close;
 const marks=[];
 if($('ovS').checked) st.events.slice(-8).forEach(e=>{
  const color=e.d===1?'#4ade80':'#f87171';
  line([{time:c[e.from].time,value:e.p},{time:c[e.to].time,value:e.p}],color);
  marks.push({time:c[e.to].time,position:e.d===1?'aboveBar':'belowBar',shape:e.d===1?'arrowUp':'arrowDown',color,text:e.name});
 });
 live.series.setMarkers(marks);
 if($('ovT').checked) [st.highs,st.lows].forEach(list=>{
  const big=list.filter((p,k)=>p.i>=n-200);
  if(big.length<2) return;
  const b=big[big.length-1];
  const a=[...big].reverse().find(p=>b.i-p.i>=20)||big[0];
  if(a.i===b.i) return;
  const end=a.p+(b.p-a.p)*(n-1-a.i)/(b.i-a.i);
  line([{time:c[a.i].time,value:a.p},{time:c[n-1].time,value:end}],'#e9d5ff',2);
 });
 verdict(c,st);
}
function verdict(c,st){
 const v=c.map(x=>x.close),close=v[v.length-1],fast=emaList(v,50),slow=emaList(v,200),r=rsiValue(v);
 const view=(data().views||{})[$('sym').value]||{};
 const res=st.highs.map(x=>x.p).filter(p=>p>close).sort((a,b)=>a-b)[0];
 const sup=st.lows.map(x=>x.p).filter(p=>p<close).sort((a,b)=>b-a)[0];
 const word=x=>x>0?'w górę':x<0?'w dół':'neutralnie';
 const items=[['ostatnie wybicie struktury',st.dir],
  ['średnie 50 i 200',Math.sign(fast[fast.length-1]-slow[slow.length-1])],
  ['cena wobec średniej 50',Math.sign(close-fast[fast.length-1])],
  ['RSI '+r.toFixed(0),r>55?1:r<45?-1:0],
  ['trend 4H według robota',view.h4==='UP'?1:view.h4==='DOWN'?-1:0]];
 const sum=items.reduce((a,x)=>a+x[1],0),up=items.filter(x=>x[1]>0).length,down=items.filter(x=>x[1]<0).length;
 const head=sum>=3?'▲ Przewaga w górę':sum<=-3?'▼ Przewaga w dół':'◆ Brak wyraźnego kierunku';
 const prof=profile(c);
 const out=$('verdict');out.replaceChildren();
 const add=(tag,text,cls)=>{const el=document.createElement(tag);el.textContent=text;if(cls)el.className=cls;out.appendChild(el)};
 add('b',head+' ('+up+' za wzrostem, '+down+' za spadkiem z '+items.length+')');
 items.forEach(x=>add('div',x[0]+': '+word(x[1]),'dim'));
 if(res) add('div','Scenariusz w górę: zamknięcie powyżej '+fmt(res)+'.');
 if(sup) add('div','Scenariusz w dół: zamknięcie poniżej '+fmt(sup)+'.');
 if(prof.poc) add('div','Najwięcej obrotu przy '+fmt(prof.poc)+'.');
 if(view.score!=null) add('div','Ocena setupu robota: '+view.score+'/100'+(view.side?' ('+view.side+')':'')+'. '+view.reason,'dim');
 add('div','To opis wykresu, nie przepowiednia. Robot nie otwiera pozycji na podstawie tej ramki.','dim');
}
function drawProfile(){
 const cv=$('profile');
 if(!live||tab!=='wykresy') return;
 const box=$('chart'),ratio=window.devicePixelRatio||1,w=box.clientWidth,h=box.clientHeight;
 if(cv.width!==Math.round(w*ratio)||cv.height!==Math.round(h*ratio)){cv.width=Math.round(w*ratio);cv.height=Math.round(h*ratio)}
 const g=cv.getContext('2d');g.setTransform(ratio,0,0,ratio,0,0);g.clearRect(0,0,w,h);
 if(!$('ovP').checked||candles.length<30) return;
 const p=profile(candles.slice(-500));if(!p.max) return;
 const right=live.chart.timeScale().width();
 p.total.forEach((total,i)=>{
  const a=live.series.priceToCoordinate(p.bottom+(i+1)*p.step),b=live.series.priceToCoordinate(p.bottom+i*p.step);
  if(a==null||b==null||!total) return;
  const len=total/p.max*right*0.3,green=len*p.up[i]/total,height=Math.max(1,b-a-1);
  g.fillStyle='rgba(74,222,128,.28)';g.fillRect(right-len,a,green,height);
  g.fillStyle='rgba(192,132,252,.28)';g.fillRect(right-len+green,a,len-green,height);
 });
}
async function loadCandles(sym,iv){
 if(isCrypto(sym)){
  const rows=await (await fetch(`https://data-api.binance.vision/api/v3/klines?symbol=${sym}&interval=${iv}&limit=500`)).json();
  return rows.map(k=>({...bar(k[0]/1000,k[1],k[2],k[3],k[4]),volume:+k[5]}));
 }
 const all=await (await fetch('charts.json?t='+Date.now(),{cache:'no-store'})).json();
 const own=all[sym]||{};
 let use=pick(own,iv); noIntraday=!use&&(own['1d']||[]).length>0;
 if(noIntraday) return regroup(own['1d'],'1d',86400);
 return use?regroup(use[0],iv,use[1]):[];
}
async function draw(){
 if(!window.LightweightCharts){$('chartmsg').textContent='Nie udało się załadować biblioteki wykresów.';return}
 const sym=$('sym').value, crypto=isCrypto(sym), mine=++gen;
 $('iv').options[0].disabled=!crypto;
 if(!crypto&&$('iv').value==='1m') $('iv').value='5m';
 const iv=$('iv').value, key=sym+iv;
 if(socket) socket.close();
 live=live||makeChart($('chart'));
 try{
  const rows=await loadCandles(sym,iv);
  if(mine!==gen) return;
  if(!rows.length) throw new Error('empty');
  candles=rows;
  clearOverlays();
  setPrecision(live.series,rows[rows.length-1].close);
  live.series.setData(rows);
  if(key!==sym0){live.chart.timeScale().setVisibleLogicalRange({from:rows.length-110,to:rows.length+6});sym0=key}
  lines.forEach(l=>live.series.removePriceLine(l));
  const p=data().open[sym];
  lines=p?addLines(live.series,[['wejście',p.entry,'#c084fc'],['SL',p.stop,'#f87171'],['TP1',p.tp1,'#4ade80'],['TP2',p.tp2,'#4ade80'],['TP3',p.tp3,'#4ade80']]):[];
  overlays();
  $('chartmsg').textContent=crypto?'':(noIntraday?'Brak świec śróddziennych, pokazuję dzienne. ':'')+'Dane z ostatniego uruchomienia robota (bez ruchu na żywo).';
  if(!tick) tick=setInterval(drawProfile,300);
  if(!crypto) return;
  socket=new WebSocket(`wss://data-stream.binance.vision/ws/${sym.toLowerCase()}@kline_${iv}`);
  socket.onmessage=e=>{
   const k=JSON.parse(e.data).k; if(mine!==gen) return;
   const x={...bar(k.t/1000,k.o,k.h,k.l,k.c),volume:+k.v};
   if(candles.length&&candles[candles.length-1].time===x.time) candles[candles.length-1]=x; else candles.push(x);
   live.series.update(x);
   if(k.x) overlays();
  };
  socket.onclose=()=>setTimeout(()=>{if(mine===gen) draw()},3000);
 }catch(e){
  if(mine!==gen) return;
  console.log('chart',e.message);candles=[];clearOverlays();live.series.setData([]);$('verdict').replaceChildren();
  $('chartmsg').textContent='Nie udało się pobrać wykresu.';
 }
}
function fillTrades(){
 const list=read('trades'), sel=$('trade'), keep=sel.value;
 sel.replaceChildren(...list.map(t=>{const o=document.createElement('option');o.value=t.id;o.textContent=t.title;return o}));
 if(list.some(t=>t.id===keep)) sel.value=keep;
}
function replay(){
 const t=read('trades').find(x=>x.id===$('trade').value);
 $('why').textContent=t?t.why:'Jeszcze nie ma transakcji z zapisanym wykresem. Pojawi się po pierwszym wejściu.';
 if(!t||!window.LightweightCharts) return;
 if(replayChart) replayChart.chart.remove();
 replayChart=makeChart($('rchart'));
 setPrecision(replayChart.series,t.entry);
 const seen=new Set(), bars=t.chart.map(c=>bar(...c)).filter(b=>!seen.has(b.time)&&seen.add(b.time)).sort((a,b)=>a.time-b.time);
 replayChart.series.setData(bars);
 const up=t.side==='LONG';
 const marks=[{time:local(t.t),position:up?'belowBar':'aboveBar',shape:up?'arrowUp':'arrowDown',color:'#c084fc',text:t.side}];
 t.fills.forEach(f=>marks.push({time:local(f[0]),position:up?'aboveBar':'belowBar',shape:'circle',color:'#fbbf24',text:f[2]}));
 replayChart.series.setMarkers(marks.filter(m=>seen.has(m.time)).sort((a,b)=>a.time-b.time));
 addLines(replayChart.series,[['wejście',t.entry,'#c084fc'],['SL',t.sl,'#f87171'],['TP1',t.tp1,'#4ade80'],['TP3',t.tp3,'#4ade80']]);
 replayChart.chart.timeScale().fitContent();
}
let hogChart=null, hogIv='1h';
function hogDraw(){
 const el=$('hchart'); if(!el||!window.LightweightCharts) return;
 const sel=$('hsel'); sel.value=hogIv; sel.onchange=()=>{hogIv=sel.value;hogDraw()};
 if(hogChart) hogChart.remove();
 const made=makeChart(el); hogChart=made.chart;
 const use=pick(read('hogbars'),hogIv), c=use?regroup(use[0],hogIv,use[1]):[];
 if(!c.length){$('hinfo').textContent='Brak świec dla tego interwału.';return}
 made.series.setData(c);
 made.series.priceScale().applyOptions({scaleMargins:{top:.05,bottom:.28}});
 const vol=hogChart.addHistogramSeries({priceScaleId:'vol',priceFormat:{type:'volume'},priceLineVisible:false});
 hogChart.priceScale('vol').applyOptions({scaleMargins:{top:.76,bottom:0}});
 vol.setData(c.map(x=>({time:x.time,value:x.volume,color:x.close>=x.open?'rgba(74,222,128,.7)':'rgba(248,113,113,.7)'})));
 for(const [n,color] of [[20,'#fbbf24'],[50,'#60a5fa']]){
  const avg=emaList(c.map(x=>x.close),n);
  hogChart.addLineSeries({color,lineWidth:2,priceLineVisible:false,lastValueVisible:false}).setData(c.map((x,i)=>({time:x.time,value:avg[i]})));
 }
 const byTime=new Map(c.map(x=>[x.time,x]));
 if(hogIv==='1h') made.series.setMarkers(read('hogmarks').map(([t,d,text])=>({time:local(Math.floor((t-3600)/3600)*3600),
  position:d===1?'belowBar':'aboveBar',shape:d===1?'arrowUp':d===-1?'arrowDown':'circle',color:d===1?'#4ade80':d===-1?'#f87171':'#fbbf24',text}))
  .filter(m=>byTime.has(m.time)).sort((a,b)=>a.time-b.time));
 const info=x=>{if(x)$('hinfo').textContent=new Date(x.time*1000).toISOString().slice(0,SEC[hogIv]<86400?16:10).replace('T',' ')+' · otw. '+fmt(x.open)+' · maks. '+fmt(x.high)+' · min. '+fmt(x.low)+' · zamk. '+fmt(x.close)+' · wolumen '+Math.round(x.volume)};
 info(c[c.length-1]);
 hogChart.subscribeCrosshairMove(m=>info(byTime.get(m.time)||c[c.length-1]));
 hogChart.timeScale().setVisibleLogicalRange({from:c.length-Math.min(c.length,70),to:c.length+3});
}
function go(name){tab=name;sessionStorage.setItem('tab',name);show();
 if(name==='wykresy')draw(); if(name==='swinie')hogDraw(); if(name==='replay'){fillTrades();replay()}}
async function reload(){
 try{
  const t=await (await fetch(location.pathname+'?t='+Date.now(),{cache:'no-store'})).text();
  const doc=new DOMParser().parseFromString(t,'text/html');
  if(!doc.getElementById('pages')||doc.getElementById('book').textContent===$('book').textContent) return;
  const opened=[...document.querySelectorAll('details[open]')].map(d=>d.id);
  for(const id of ['top','pages']) $(id).replaceWith(doc.getElementById(id));
  opened.forEach(id=>{if($(id))$(id).open=true});
  fillTrades(); show(); if(tab==='swinie')hogDraw();
  if(tab==='wykresy'){ if(!isCrypto($('sym').value)) draw(); else overlays() }
 }catch(e){}
}
document.querySelectorAll('nav button').forEach(n=>n.onclick=()=>go(n.dataset.go));
$('sym').onchange=$('iv').onchange=draw; $('ovS').onchange=$('ovT').onchange=$('ovP').onchange=overlays; $('trade').onchange=replay;
show(); go(tab); prices(); setInterval(reload,60000);
"""

e = html.escape


def when(t):
    return time.strftime("%d.%m %H:%M UTC", time.gmtime(t))


def table(rows):
    if not rows:
        return "<p class=dim>brak danych</p>"
    head = "".join(f"<th>{e(str(k))}" for k in rows[0])
    body = "".join("<tr>" + "".join(f"<td>{e('–' if v is None else str(v))}" for v in r.values()) for r in rows)
    return f"<div class=scroll><table><tr>{head}{body}</table></div>"


def heat_table(cells):
    if not cells:
        return "<p class=dim>brak danych</p>"
    head = "<tr><th>UTC" + "".join(f"<th>{h:02d}-{h + 4:02d}" for h in range(0, 24, 4))
    body = ""
    for day, row in zip(DAYS, cells):
        body += f"<tr><th>{day}"
        for n, r in row:
            if not n:
                body += "<td class=dim>–"
                continue
            alpha = min(abs(r), 1) * 0.8 + 0.1 if n >= 5 else 0.1
            color = "74,222,128" if r > 0 else "248,113,113"
            body += f'<td style="background:rgba({color},{alpha:.2f})">{r:+.2f}<br><span class=dim>{n}</span>'
    return f"<div class=scroll><table class=heat>{head}{body}</table></div>"


def tiles(items):
    return "<div class=tiles>" + "".join(
        f"<div class=card><span class=dim>{e(k)}</span><b>{e(str(v))}</b></div>" for k, v in items) + "</div>"


def render(s):
    b = s["book"]
    name = lambda k: NAMES.get(k, k)
    res = s.get("backtest") or {}
    eq = equity(b)
    analysis = list(s["analysis"].values())

    cards = "".join(
        f"<div class=card><b>{e(name(a['symbol']))}</b> · {e(a['decision_status'])} · {a['score']}/100 · "
        f"<b class=px data-s=\"{e(a['symbol'])}\">–</b><br>"
        f"<span class=dim>1D {a['trend_1d']} · 4H {a['trend_4h']} · 1H {a['trend_1h']}</span><br>{e(a['reason'])}"
        f"<details id=\"d-{e(a['symbol'])}\"><summary>pełna analiza</summary>"
        f"<pre>{e(json.dumps(a, ensure_ascii=False, indent=1))}</pre></details></div>"
        for a in analysis)
    scanner = "".join(
        f"<tr><td><b>{e(name(a['symbol']))}</b><td class=px data-s=\"{e(a['symbol'])}\">–"
        f"<td>{e(a.get('kierunek') or '–')}<td><span class=bar style=width:{a['score'] * 0.6:.0f}px></span> {a['score']}"
        f"<td>{e(a.get('market_regime') or '-')}<td>{e(a['reason'])}"
        for a in sorted(analysis, key=lambda a: -a["score"]))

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
        f"<span class=dim>{when(x['t_open'])} → {when(x['t_close'])} · v{e(str(x.get('version', '?')))}</span><br>"
        f"wejście {num(x['entry'])} · SL {num(x.get('sl')) or '–'} · TP1 {num(x.get('tp1')) or '–'} · TP3 {num(x.get('tp3')) or '–'}<br>"
        f"wyjście: {e(x['why'])} po {num(x['exit'])}<br>"
        f"<span class=dim>za wejściem ({x['score']} pkt): "
        f"{e(', '.join(f'{k} {v}' for k, v in (x.get('points') or {}).items() if v) or 'brak zapisu')}</span></div>"
        for x in b["closed"][-30:][::-1]) or "<p class=dim>Jeszcze nie ma zamkniętych pozycji.</p>"

    # odtwarzanie transakcji
    trades = []
    items = [(k, p, p["t"], True) for k, p in b["open"].items()]
    items += [(x["sym"], x, x["t_open"], False) for x in b["closed"][-10:][::-1]]
    for sym, x, t, is_open in items:
        if not x.get("chart"):
            continue
        reasons = ", ".join(f"{k} {v}" for k, v in (x.get("points") or {}).items() if v)
        trades.append({"id": f"{sym}-{int(t)}", "side": x["side"], "t": t, "chart": x["chart"],
                       "title": f"{name(sym)} {x['side']} {when(t)}" + (" (otwarta)" if is_open else f" {x['pnl']:+.2f} $"),
                       "why": f"{x['score']} pkt: {reasons}. Stan rynku: {x.get('regime') or '?'}.",
                       "entry": x["entry"], "sl": x.get("stop0", x.get("sl")), "tp1": x["tp1"], "tp3": x.get("tp3"),
                       "fills": x.get("fills") or []})

    # ryzyko
    exposure = sum(p["qty"] * b["marks"].get(k, p["entry"]) for k, p in b["open"].items())
    at_risk = sum(max(0, p["d"] * (p["entry"] - p["stop"])) * p["qty"] for p in b["open"].values())
    drawdown = 1 - eq / b["peak"] if b["peak"] else 0
    streak = 0
    for x in reversed(b["closed"]):
        if x["pnl"] >= 0:
            break
        streak += 1
    paused = streak >= LOSS_STREAK and time.time() - b["closed"][-1]["t_close"] < STREAK_PAUSE
    status = (b.get("halt") or ("zablokowany: spadek 10%" if b.get("dd_lock") else
              "przerwa po serii strat" if paused else "aktywny"))
    risk_tiles = tiles([
        ("stan robota", status), ("ekspozycja", f"${exposure:.0f} ({100 * exposure / eq:.0f}%)"),
        ("ryzyko otwarte", f"{100 * at_risk / eq:.2f}% / {100 * PORTFOLIO_RISK:.1f}%"),
        ("dzisiaj", f"{100 * (eq / b['day_start'] - 1):+.2f}% (limit -{100 * DAY_LOSS:.0f}%)"),
        ("spadek od szczytu", f"{100 * drawdown:.2f}% (stop {100 * KILL_DD:.0f}%)"),
        ("najgorszy spadek", f"{100 * b['max_dd']:.2f}%"),
        ("straty z rzędu", f"{streak} (przerwa od {LOSS_STREAK})"),
        ("pozycje", f"{len(b['open'])} / {MAX_OPEN}")])
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    switch = (f'<p><a href="https://github.com/{e(repo)}/new/main?filename=STOP">Włącz wyłącznik (utwórz plik STOP)</a> · '
              f'<a href="https://github.com/{e(repo)}/delete/main/STOP">Wyłącz (usuń STOP)</a></p>') if repo else ""

    mc = res.get("mc")
    mc_html = (table(mc["rows"]) + f"<p class=dim>Na podstawie {mc['trades']} transakcji z ostatniego roku. "
               f"Szansa na wynik poniżej zera: {mc['loss_chance']}%. Losowanie nie przewiduje zmian rynku.</p>") if mc else table(None)
    found = res.get("found") or {}
    closed = b["closed"]
    live_found = analyze(closed, 5)
    note = f"<div class=card>{e(res['ai_note'])}</div>" if res.get("ai_note") else ""

    versions = []
    for v, info in sorted(s.get("versions", {}).items()):
        live_rows = [x for x in closed if x.get("version") == v]
        row = info.get("row") or {}
        versions.append({"wersja": v, "backtest %": row.get("wynik %"), "profit factor": row.get("profit factor"),
                         "transakcje": row.get("transakcje"), "na żywo szt.": len(live_rows),
                         "na żywo $": round(sum(x["pnl"] for x in live_rows), 2)})

    upcoming = [{"kiedy": when(t), "wydarzenie": n} for t, n in events() if t > time.time() - 3600][:12]
    soon = next(((t, n) for t, n in events() if 0 < t - time.time() < 86400), None)
    banner = f"<p class=warn>W ciągu 24 h: {e(soon[1])} ({when(soon[0])}). Uwaga na gwałtowne ruchy.</p>" if soon else ""

    def blob(obj):
        return json.dumps(obj).replace("<", "\\u003c")

    book = blob({"cash": b["cash"], "open": {k: {x: p[x] for x in ("d", "entry", "qty", "stop", "tp1", "tp2", "tp3") if x in p}
                                             for k, p in b["open"].items()},
                 "marks": b["marks"], "symbols": SYMBOLS, "run": time.time(),
                 "views": {a["symbol"]: {"h4": a.get("trend_4h"), "score": a.get("score"), "side": a.get("kierunek"),
                                         "reason": a.get("reason")} for a in analysis}})
    buttons = "".join(f"<button data-go={k}>{v}</button>" for k, v in (
        ("pulpit", "Pulpit"), ("swinie", "Świnie"), ("skaner", "Skaner"), ("wykresy", "Wykresy"), ("replay", "Replay"),
        ("dziennik", "Dziennik"), ("wyniki", "Wyniki"), ("ryzyko", "Ryzyko"), ("backtest", "Backtest"),
        ("kalendarz", "Kalendarz")))
    options = "".join(f'<optgroup label="{g}">' + "".join(f'<option value="{e(x)}">{e(name(x))}</option>' for x in group_) + "</optgroup>"
                      for g, group_ in (("Krypto (na żywo)", SYMBOLS), ("Forex", FOREX), ("Złoto, indeksy, surowce", OTHER)))
    return f"""<!doctype html><html lang=pl><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>AI Trader</title>
<style>{PAGE_CSS}</style>
<div id=top><div class=dim>AI Trader · wirtualne $ · v{VERSION}</div><div class=big id=eq>${eq:.2f}</div>
<div class=dim>{(eq / START - 1) * 100:+.2f}% · ostatnia analiza {when(time.time())}</div></div>
<div class=dim id=live></div><div id=warn class=warn></div><nav>{buttons}</nav>
<section class=tab data-tab=wykresy><select id=sym>{options}</select>
<select id=iv><option value=1m>1 minuta</option><option value=5m selected>5 minut</option><option value=15m>15 minut</option>
<option value=30m>30 minut</option><option value=1h>1 godzina</option><option value=2h>2 godziny</option><option value=4h>4 godziny</option>
<option value=1d>1 dzień</option><option value=1w>1 tydzień</option><option value=1M>1 miesiąc</option></select>
<p><label><input type=checkbox id=ovS checked> BOS/CHoCH</label><label><input type=checkbox id=ovT checked> linie trendu</label>
<label><input type=checkbox id=ovP checked> wolumen</label></p>
<p id=chartmsg class=dim></p><div class=wrap><div id=chart class=chart></div><canvas id=profile></canvas></div>
<div class=card id=verdict></div>
<p class=dim>Białe linie to kanał trendu, zielone i czerwone to wybicia (BOS) i zmiany charakteru (CHoCH),
słupki po prawej to wolumen według ceny (forex i indeksy go nie mają). Poziome linie z opisem: otwarta pozycja.</p></section>
<section class=tab data-tab=replay><select id=trade style=max-width:100%></select><p id=why></p>
<div id=rchart class=chart></div></section>
<div id=pages>
<section class=tab data-tab=pulpit>{banner}<p class=warn>{e(s['error'])}</p>
<svg viewBox="0 0 600 150"><polyline fill=none stroke="#c084fc" stroke-width=2 points="{line}"/></svg>
<h3>Otwarte pozycje</h3>{table(opened)}<h3>Analiza rynków</h3>{cards}</section>
<section class=tab data-tab=swinie>{hog_page(s)}</section>
<section class=tab data-tab=skaner><h3>Skaner rynków</h3><div class=scroll><table>
<tr><th>rynek<th>cena<th>kierunek<th>ocena<th>stan<th>powód{scanner}</table></div></section>
<section class=tab data-tab=dziennik><h3>Pozycje</h3>{journal}
<h3>Sygnały i odmowy</h3>{table(s.get('log', [])[-20:][::-1])}</section>
<section class=tab data-tab=wyniki><h3>Na żywo</h3>{table([stats(b)])}
<h3>Na żywo według rynku</h3>{table(breakdown(closed, lambda x: x['sym'], 'rynek'))}
<h3>Na żywo według stanu rynku</h3>{table(breakdown(closed, lambda x: x.get('regime') or '?', 'stan rynku'))}
<h3>Na żywo: najlepsze warunki (min. 5 transakcji)</h3>{table(live_found['best'])}
<h3>Na żywo: najgorsze warunki</h3>{table(live_found['worst'])}
<h3>Backtest według rynku</h3>{table(res.get('assets'))}<h3>Backtest według stanu rynku</h3>{table(res.get('regimes'))}
<h3>Analizator: najlepsze warunki</h3>{table(found.get('best'))}<h3>Najgorsze warunki</h3>{table(found.get('worst'))}{note}
<p class=dim>Analizator niczego sam nie zmienia. Przy wielu porównaniach część „dobrych” warunków to przypadek.</p>
<h3>Heatmapa (średnie R, pod spodem liczba transakcji)</h3>{heat_table(res.get('heat'))}
<p class=dim>Z backtestu (tylko krypto). Komórki z mniej niż 5 transakcjami są wyblakłe. Forex i indeksy są tylko w wynikach na żywo.</p></section>
<section class=tab data-tab=ryzyko><h3>Ryzyko</h3>{risk_tiles}{switch}
<p class=dim>Po utworzeniu pliku STOP robot uruchamia się sam, zamyka pozycje i nie otwiera nowych. Trwa to zwykle kilka minut
(dłużej, jeśli właśnie liczy backtest).
Blokadę po spadku 10% zdejmuje plik RESUME (potem go usuń).</p></section>
<section class=tab data-tab=backtest><p class=dim>{BACKTEST_DAYS} dni, 7 krypto, świece 5M, po prowizji i poślizgu.
Policzony: {when(s['backtest_t']) if res else 'jeszcze nie'}. Bez kalendarza, AI, spreadu, fundingu i blokady po spadku 10%.</p>
<p><b>{e(compare(res.get('table'), res.get('older')))}</b></p><h3>Ostatni rok</h3>{table(res.get('table'))}<h3>Rok wcześniej (kontrola)</h3>{table(res.get('older'))}
<h3>Czy wynik się powtarza?</h3>{table(res.get('periods'))}<h3>Monte Carlo</h3>{mc_html}
<h3>Które elementy działają (wariant próg 70)</h3>{table(res.get('elements'))}
<h3>Kalibracja punktów</h3>{table(res.get('calib'))}<h3>Wersje strategii</h3>{table(versions)}
<p class=dim>Wynik z przeszłości nie gwarantuje zysku.</p></section>
<section class=tab data-tab=kalendarz><h3>Nadchodzące (USA)</h3>{table(upcoming)}
<p class=dim>Od 30 min przed do 60 min po wydarzeniu robot nie otwiera nowych pozycji. Daty z bls.gov i federalreserve.gov,
tylko 2027. Wydarzenia krypto dodasz w EXTRA_EVENTS w bot.py.</p></section>
<script type="application/json" id=book>{book}</script><script type="application/json" id=trades>{blob(trades)}</script></div>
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
    update_hog(s)
    messages = s["book"].pop("events", [])
    if s["error"] and s["error"] != s.get("last_error"):
        messages.append("Błąd robota: " + s["error"])
        s["last_error"] = s["error"]
    hello = not s.get("tg_ok") and os.environ.get("TELEGRAM_TOKEN")
    if hello:
        messages.insert(0, "Alerty Telegram działają.")
    if send_telegram(messages) and hello:
        s["tg_ok"] = True
    with open("state.json", "w", encoding="utf-8") as f:
        json.dump(s, f)
    os.makedirs("public", exist_ok=True)
    with open("public/charts.json", "w", encoding="utf-8") as f:
        json.dump(CHARTS, f, separators=(",", ":"))
    with open("public/index.html", "w", encoding="utf-8") as f:
        f.write(render(s))


if __name__ == "__main__":
    main()
