"""Snapback: pure math for the scanner. No reads and no clock: scan.py passes every value in."""
import math
import statistics

H_MS = 3600 * 1000
H4_MS = 4 * H_MS
# A close more than 2.5x or less than 0.4x the bar before it is a split or a bad print, not a move
# (the largest real one-bar moves in this universe, May to Dec 2026, were 0.56x and 1.47x on 4h bars).
SPLIT_LO = 0.4
SPLIT_HI = 2.5


def _f(v, d=0.0):
    """Defensive numeric read: d for None, booleans, empty strings and anything that is not a number."""
    if v is None or isinstance(v, bool):
        return d
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        t = v.strip()
        if not t:
            return d
        try:
            return float(t)
        except ValueError:
            return d
    return d


def closed_bars(rows, seconds, now):
    """Finished candles, oldest first, as {t, h, l, c, v} numbers (t in ms). A candle whose close time
    (open + length) is still ahead of `now` is dropped, and so is a malformed row."""
    out = []
    if not isinstance(rows, list):
        return out
    for r in rows:
        if not isinstance(r, dict):
            continue
        t = _f(r.get("t"), -1.0)
        h = _f(r.get("h"))
        lo = _f(r.get("l"))
        c = _f(r.get("c"))
        v = _f(r.get("v"), -1.0)
        if t < 0 or h <= 0 or lo <= 0 or c <= 0 or v < 0:
            continue
        if t / 1000.0 + seconds > now:
            continue
        out.append({"t": int(t), "h": h, "l": lo, "c": c, "v": v})
    out.sort(key=lambda b: b["t"])
    return out


def last_closed_open_ms(now, seconds):
    """Open time (ms) of the newest candle of length `seconds` that has closed at `now` (UTC-aligned)."""
    return (int(now) // seconds - 1) * seconds * 1000


def true_range(bar, prev, step_ms):
    """Wilder's true range, or None when `prev` is not the bar one step earlier or the close jumped
    like a split."""
    if prev is None or bar["t"] - prev["t"] != step_ms:
        return None
    p = prev["c"]
    if not SPLIT_LO <= bar["c"] / p <= SPLIT_HI:
        return None
    return max(bar["h"] - bar["l"], abs(bar["h"] - p), abs(bar["l"] - p))


def atr_pct_by_time(bars4, atr_bars=14):
    """{4h open time ms: ATR(atr_bars)/close} for each bar whose atr_bars true ranges are all in the series."""
    tr = [None] + [true_range(bars4[i], bars4[i - 1], H4_MS) for i in range(1, len(bars4))]
    out = {}
    for n in range(atr_bars, len(bars4)):
        w = tr[n - atr_bars + 1:n + 1]
        if None in w:
            continue
        out[bars4[n]["t"]] = (sum(w) / atr_bars) / bars4[n]["c"]
    return out


def market_gate(atr_maps, t4_ms, gate_bars=150, min_markets=10):
    """The market-wide volatility gate at the 4h bar opening at t4_ms.

    avg(T) = mean over markets of ATR/close at T. On when avg(t4) > the median of avg over the
    `gate_bars` 4h bars before it. Returns (on, avg, median, markets at t4), or None when there is no
    reading: fewer than `min_markets` markets at t4, or a prior bar with no market at all.
    """
    def avg_at(t):
        xs = [m[t] for m in atr_maps if t in m]
        return (statistics.fmean(xs), len(xs)) if xs else (None, 0)

    now_avg, n_now = avg_at(t4_ms)
    if now_avg is None or n_now < min_markets:
        return None
    prior = []
    for i in range(1, gate_bars + 1):
        a, _ = avg_at(t4_ms - i * H4_MS)
        if a is None:
            return None
        prior.append(a)
    med = statistics.median(prior)
    return (now_avg > med, now_avg, med, n_now)


def gate_sums_add(sums, atr_map, t4_ms, gate_bars=150):
    """Fold one market's ATR/close at t4_ms and the gate_bars 4h bars before it into running totals.

    sums is {"i": [sum, count]} for the 4h bar i bars before t4_ms, small enough to keep in ctx.state
    while a cold gate is read over several ticks."""
    for i in range(gate_bars + 1):
        v = atr_map.get(t4_ms - i * H4_MS)
        if v is not None:
            s = sums.setdefault(str(i), [0.0, 0])
            s[0] += v
            s[1] += 1
    return sums


def gate_from_sums(sums, gate_bars=150, min_markets=10):
    """market_gate's rule on running totals: each bar's average is sum / count."""
    now = sums.get("0")
    if not now or now[1] < min_markets:
        return None
    prior = []
    for i in range(1, gate_bars + 1):
        s = sums.get(str(i))
        if not s or not s[1]:
            return None
        prior.append(s[0] / s[1])
    med = statistics.median(prior)
    now_avg = now[0] / now[1]
    return (now_avg > med, now_avg, med, int(now[1]))


def window_ok(bars, end_t, count, step_ms):
    """The last `count` bars end at end_t and open exactly one step apart, with no split between them."""
    if len(bars) < count or bars[-1]["t"] != end_t:
        return False
    w = bars[-count:]
    for i in range(1, count):
        if w[i]["t"] - w[i - 1]["t"] != step_ms:
            return False
        r = w[i]["c"] / w[i - 1]["c"]
        if not SPLIT_LO <= r <= SPLIT_HI:
            return False
    return True


def stretch_z(bars1, end_t, vwap_bars=4, atr_bars=14):
    """(close - VWAP of the last vwap_bars bars) / ATR(atr_bars) on the 1h bar opening at end_t.

    VWAP weights each bar's typical price (h + l + c) / 3 by its volume. None when the bars are not all
    there, there was no volume, or the ATR is zero."""
    need = max(vwap_bars, atr_bars + 1)
    if not window_ok(bars1, end_t, need, H_MS):
        return None
    g = bars1[-vwap_bars:]
    vw = sum((y["h"] + y["l"] + y["c"]) / 3 * y["v"] for y in g)
    vv = sum(y["v"] for y in g)
    if vv <= 0:
        return None
    trs = [true_range(bars1[i], bars1[i - 1], H_MS) for i in range(len(bars1) - atr_bars, len(bars1))]
    atr = sum(trs) / atr_bars
    if atr <= 0:
        return None
    return (bars1[-1]["c"] - vw / vv) / atr


def daily_sigma(bars1, end_t, hours=160):
    """Population stdev of the last `hours` hourly log returns, times sqrt(24). None without the bars."""
    if not window_ok(bars1, end_t, hours + 1, H_MS):
        return None
    w = bars1[-(hours + 1):]
    r = [math.log(w[i]["c"] / w[i - 1]["c"]) for i in range(1, len(w))]
    m = sum(r) / len(r)
    return math.sqrt(sum((x - m) ** 2 for x in r) / len(r)) * math.sqrt(24)


def leverage_for(mode, fixed_lev, max_loss_roe, sigma, cap):
    """Whole-number leverage. fixed: the fixed leverage. vol: the leverage that puts the max-loss stop
    (max_loss_roe % of margin) one day's sigma from entry. Clamped to [1, cap]. None in vol mode
    without a sigma."""
    cap = max(1, int(cap))
    if mode == "vol":
        if not sigma or sigma <= 0:
            return None
        lev = int(max_loss_roe / 100.0 / sigma + 0.5)
    else:
        lev = int(fixed_lev)
    return max(1, min(lev, cap))
