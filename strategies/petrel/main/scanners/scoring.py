"""Petrel: the pure math. No reads and no clock; scan.py passes the time and the candles in.

The rule, on the last closed hourly bar k of one market:
  dsig  = population stdev of the last 168 hourly log returns x sqrt(24)          (one day's sigma)
  VS    = stdev of the last 72 hourly log returns / (stdev of up to 180 UTC 4h log returns ending at the
          last 4h boundary at or before 72 hours before bar k's close, / 2)      (the storm gate)
  LONG  when bar k's low sweeps the low of the 24 bars before it by pierceSigma x dsig and it closes
        back above that low; SHORT is the mirror at the 24-bar high.
  risk  = max(|entry / (extreme x (1 - d x bufferSigma x dsig)) - 1|, stopFloorSigma x dsig)

The switch replays every such signal as a hypothetical trade (one at a time per market), entered at the
next bar's open, with the exit the live position gets at the leverage the signal carries: that whole,
capped leverage puts the maxLossRoe stop at maxLossRoe / leverage of price (1R) and each ROE tier at the
same multiple of it, so a capped or rounded leverage replays the wider or tighter stop it really gets.
Once the best gain reaches a tier, a floor keeps that tier's share of the best gain. A trade's result is
in R of that stop, after the round-trip cost.
"""

import math

H_MS = 3600000
H4_MS = 4 * H_MS
DAY_MS = 86400000

# The exit's ladder, as runtime.yaml writes it: (trigger, lock) in ROE %, lock = % of the best gain kept.
# The stop sits at maxLossRoe ROE = 1R, so a trigger of T ROE is T / maxLossRoe in R.
LADDER_ROE = ((20.0, 10.0), (40.0, 50.0), (60.0, 85.0))
COST = {True: 0.0011, False: 0.0004}     # round trip as a fraction of price: crypto, xyz
MAX_BARS = 240                           # a hypothetical trade still open after 240 hours ends at that close
SPLIT_MOVE = 0.4                         # a one-bar close-to-close move beyond 40%: a split or a bad print
DSIG_RETURNS = 168
DSIG_MIN_RETURNS = 145                   # only a catch-up bar after missed hours reads fewer than 168
VS_RETURNS = 72
BASE_RETURNS = 180
BASE_MIN_RETURNS = 150
BASE_SHIFT_MS = 72 * H_MS


def _f(v, d=0.0):
    """Defensive numeric read: d on None, bools, blanks and anything that is not a number."""
    if v is None or isinstance(v, bool):
        return d
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    if not s:
        return d
    try:
        return float(s)
    except (TypeError, ValueError):
        return d


def is_crypto(name):
    return not str(name).lower().startswith("xyz:")


def finished_rows(candles, seconds, now):
    """Candles that have closed by `now` (seconds), oldest first, as {t, o, h, l, c} floats.
    Malformed rows are dropped; a repeated open time keeps the last row."""
    by_t = {}
    if not isinstance(candles, list):
        return []
    for c in candles:
        if not isinstance(c, dict):
            continue
        t = _f(c.get("t"), -1.0)
        o, h, low, cl = _f(c.get("o")), _f(c.get("h")), _f(c.get("l")), _f(c.get("c"))
        if t < 0 or o <= 0 or h <= 0 or low <= 0 or cl <= 0:
            continue
        if t / 1000.0 + seconds <= now:
            by_t[int(t)] = {"t": int(t), "o": o, "h": h, "l": low, "c": cl}
    return [by_t[t] for t in sorted(by_t)]


def contiguous_tail(rows, step_ms):
    """The rows at the end that open exactly step_ms apart (a dropped row ends the run)."""
    k = len(rows) - 1
    while k > 0 and rows[k]["t"] - rows[k - 1]["t"] == step_ms:
        k -= 1
    return rows[k:] if rows else []


def pstdev(xs):
    n = len(xs)
    if n == 0:
        return 0.0
    m = sum(xs) / n
    return math.sqrt(sum((x - m) * (x - m) for x in xs) / n)


def hourly_returns(h, k, n):
    """The last n hourly log returns ending at bar k: close over the previous close. The oldest bar of the
    read has no previous close in the read; its own open stands in (Hyperliquid opens an hour within a
    few basis points of the previous close). Fewer than n when the read is shorter."""
    out = []
    for j in range(max(0, k - n + 1), k + 1):
        prev = h[j - 1]["c"] if j > 0 else h[j]["o"]
        out.append(math.log(h[j]["c"] / prev))
    return out


def has_split(closes, limit=SPLIT_MOVE):
    for a, b in zip(closes, closes[1:]):
        if a > 0 and abs(b / a - 1.0) > limit:
            return True
    return False


def merge_4h(stored, rows4):
    """Contiguous 4h closes [(close_time_ms, close)], oldest first: the closes kept from earlier reads plus
    this read's finished 4h bars (close time = open time + 4h). Ends at the newest close."""
    by_x = {}
    for item in stored or []:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            x, c = int(_f(item[0], -1)), _f(item[1])
            if x > 0 and c > 0:
                by_x[x] = c
    for r in rows4:
        by_x[int(r["t"]) + H4_MS] = r["c"]
    xs = sorted(by_x)
    series = [(x, by_x[x]) for x in xs]
    k = len(series) - 1
    while k > 0 and series[k][0] - series[k - 1][0] == H4_MS:
        k -= 1
    return series[k:] if series else []


def base_sigma(c4, close_ms, max_n=BASE_RETURNS, min_n=BASE_MIN_RETURNS):
    """Up to max_n 4h log returns ending at the last UTC 4h boundary at or before close_ms - 72h:
    their population stdev / 2 (a 4h stdev in 1h terms). None when fewer than min_n are readable."""
    boundary = (int(close_ms) // H4_MS) * H4_MS - BASE_SHIFT_MS
    idx = None
    for j in range(len(c4) - 1, -1, -1):
        if c4[j][0] == boundary:
            idx = j
            break
        if c4[j][0] < boundary:
            break
    if idx is None:
        return None, 0
    closes = [c for _, c in c4[max(0, idx - max_n):idx + 1]]
    rets = [math.log(b / a) for a, b in zip(closes, closes[1:])]
    if len(rets) < min_n:
        return None, len(rets)
    s = pstdev(rets)
    return (s / 2.0 if s > 0 else None), len(rets)


def candidate(h, k, base, p):
    """The signal rule on bar k of contiguous hourly bars h, given the bar's VS denominator `base`.
    Returns {"d", "ext", "dsig", "vs", "score", ...} or None. p: vsMin, rangeBars, pierceSigma."""
    n_range = int(p["rangeBars"])
    if base is None or base <= 0 or k < n_range:
        return None
    r168 = hourly_returns(h, k, DSIG_RETURNS)
    r72 = hourly_returns(h, k, VS_RETURNS)
    if len(r168) < DSIG_MIN_RETURNS or len(r72) < VS_RETURNS:
        return None
    vs = pstdev(r72) / base
    if vs < p["vsMin"]:
        return None
    dsig = pstdev(r168) * math.sqrt(24)
    win = h[k - n_range:k]
    hi_n = max(b["h"] for b in win)
    lo_n = min(b["l"] for b in win)
    bar = h[k]
    pierce = p["pierceSigma"]
    if bar["l"] < lo_n * (1 - pierce * dsig) and bar["c"] > lo_n:
        d, ext, level = 1, bar["l"], lo_n
    elif bar["h"] > hi_n * (1 + pierce * dsig) and bar["c"] < hi_n:
        d, ext, level = -1, bar["h"], hi_n
    else:
        return None
    depth = abs(ext / level - 1.0) / dsig if dsig > 0 else 0.0
    return {"d": d, "ext": ext, "dsig": dsig, "vs": vs, "level": level, "close": bar["c"], "score": depth}


def risk_of(entry, d, ext, dsig, buf, floor):
    """The stop distance as a fraction of price: beyond the sweep's extreme by buf x dsig, at least floor x dsig."""
    return max(abs(entry / (ext * (1 - d * buf * dsig)) - 1.0), floor * dsig)


def ladder_r(max_loss_roe):
    return tuple((trig / max_loss_roe, lock) for trig, lock in LADDER_ROE)


def exit_risk(lev, max_loss_roe):
    """Where the exit's max-loss stop (max_loss_roe ROE) sits at leverage lev, as a fraction of price: 1R."""
    return (max_loss_roe / 100.0) / max(1, int(_f(lev, 1.0)))


def open_trade(trade, entry, max_loss_roe):
    """Fill a pending hypothetical trade at the open of the bar after its signal bar, with the stop the live
    position gets at the leverage its signal carries (trade["lev"]), not the stop distance the rule asked for."""
    risk = exit_risk(trade.get("lev"), max_loss_roe)
    trade.update({"e": entry, "risk": risk, "stop": entry * (1 - trade["d"] * risk), "hw": 0.0, "n": 0})
    return trade


def step_trade(trade, bar, ladder):
    """Apply one closed hourly bar to an open hypothetical trade. Returns the gross R if it ends on this bar.
    Stop first (filled at the stop, or at the open when the bar opened through it), then the best gain and
    the floors; a floor only moves in the trade's favour. Ends at the close of its 240th bar otherwise."""
    d, e, risk, stop = trade["d"], trade["e"], trade["risk"], trade["stop"]
    if (d > 0 and bar["l"] <= stop) or (d < 0 and bar["h"] >= stop):
        gapped = (d > 0 and bar["o"] < stop) or (d < 0 and bar["o"] > stop)
        px = bar["o"] if gapped else stop
        return d * (px / e - 1.0) / risk
    hw = max(trade["hw"], d * ((bar["h"] if d > 0 else bar["l"]) / e - 1.0) / risk)
    for trig, lock in ladder:
        if hw >= trig:
            fl = e * (1 + d * (lock / 100.0) * hw * risk)
            if (d > 0 and fl > stop) or (d < 0 and fl < stop):
                stop = fl
    trade["hw"], trade["stop"] = hw, stop
    trade["n"] = trade.get("n", 0) + 1
    if trade["n"] >= MAX_BARS:
        return d * (bar["c"] / e - 1.0) / risk
    return None


def net_r(gross, risk, crypto):
    return gross - COST[bool(crypto)] / risk


def switch_state(closed, now_bar_ms, look_days, seen_days, edge, min_n):
    """Mean R of the hypothetical trades that closed before this bar, closed within look_days and opened
    within seen_days. closed: [t0, t1, R, ...] rows (bar open times, ms). Returns (on, n, mean)."""
    lo_seen = now_bar_ms - seen_days * DAY_MS
    lo_look = now_bar_ms - look_days * DAY_MS
    xs = [row[2] for row in closed if row[1] < now_bar_ms and row[0] >= lo_seen and row[1] >= lo_look]
    n = len(xs)
    mean = sum(xs) / n if n else 0.0
    return (n >= min_n and mean > edge), n, mean


def leverage_for(risk, max_loss_roe, cap):
    """The leverage that puts the max-loss stop (max_loss_roe ROE) closest to `risk` of price. The venue
    takes whole numbers, so of the two around (max_loss_roe / 100) / risk it takes the one whose stop
    distance is nearer in relative terms (a tie takes the lower, wider one). At least 1x, at most cap."""
    cap = max(1, int(cap))
    if risk <= 0:
        return 1
    q = (max_loss_roe / 100.0) / risk
    lo = max(1, int(math.floor(q)))
    hi = max(1, int(math.ceil(q)))
    lev = lo if abs(q / lo - 1.0) <= abs(q / hi - 1.0) else hi
    return max(1, min(cap, lev))
