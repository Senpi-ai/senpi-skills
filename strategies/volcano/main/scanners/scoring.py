"""Volcano: pure math for the scanner. No reads and no clock.

A squeeze on 4h bar m: the Bollinger band width (4 population standard deviations of the last
`bbBars` closes over their mean) is at most `bbTolerance` times its lowest value over the
`bbMinLookback` bars before m, and the average true range of the last `atrBars` bars is at most
`atrCompression` times its median over the `atrBaselineBars` bars before m.

A signal on the newest closed bar n: a squeeze started on n or on one of the `squeezeValidBars`
bars before it, and n closed above the highest high (LONG) or below the lowest low (SHORT) of the
`rangeBars4h` bars before it.
"""
import statistics as st

BAR_MS = 14400000
SPLIT_LIMIT = 0.4


def _f(v, d=0.0):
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


def _ck(c, primary, alt=None, default=0.0):
    if not isinstance(c, dict):
        return default
    val = c.get(primary)
    if val is None and alt:
        val = c.get(alt)
    return _f(val if val is not None else default, default)


def finished_bars(rows, now, seconds=14400):
    """Closed candles, oldest first, as {t, o, h, l, c} numbers. A bar still forming, a malformed
    row and a repeated open time (the later row wins) are dropped."""
    if not isinstance(rows, list):
        return []
    keep = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        t = _f(r.get("t"), -1.0)
        o = _ck(r, "open", "o")
        h = _ck(r, "high", "h")
        low = _ck(r, "low", "l")
        c = _ck(r, "close", "c")
        if t < 0 or o <= 0 or h <= 0 or low <= 0 or c <= 0:
            continue
        if t / 1000.0 + seconds > now:
            continue
        keep[int(t)] = {"t": int(t), "o": o, "h": h, "l": low, "c": c}
    return [keep[k] for k in sorted(keep)]


def need_bars(p):
    """Closed bars one decision reads: the squeeze window, its ATR baseline, the ATR itself and
    one close before it; or the band-width window; or the breakout range."""
    v, w, look = p["valid"], p["bb_bars"], p["bb_look"]
    a, base, rng = p["atr_bars"], p["atr_base"], p["range"]
    return max(v + base + a + 1, v + look + w, rng + 1)


def contiguous(bars, step_ms=BAR_MS, tol_ms=1000):
    for i in range(1, len(bars)):
        if abs(bars[i]["t"] - bars[i - 1]["t"] - step_ms) > tol_ms:
            return False
    return True


def split_suspect(bars, limit=SPLIT_LIMIT):
    """A close more than `limit` away from the close before it: a split or a bad print."""
    for i in range(1, len(bars)):
        if abs(bars[i]["c"] / bars[i - 1]["c"] - 1.0) > limit:
            return True
    return False


def decide(bars, p, split_guard=True):
    """Decide the newest bar of `bars` (closed 4h bars, oldest first).

    status "history": too few bars; "gap": the bars read are not one period apart; "split": a
    one-bar move beyond 40% in the bars read (checked when split_guard is on: stock perps, which
    split; a crypto perp can genuinely move that much); "ok": read. With "ok", direction is None,
    "LONG" or "SHORT" and squeeze_age is how many bars ago the latest squeezed bar was (None: no
    squeezed bar in the last squeezeValidBars + 1 bars). A squeeze that holds keeps the window open.
    """
    need = need_bars(p)
    if len(bars) < need:
        return {"status": "history", "why": "%d closed 4h bars, %d needed" % (len(bars), need)}
    w = bars[-need:]
    if not contiguous(w):
        return {"status": "gap", "why": "the last %d 4h bars are not one period apart" % need}
    if split_guard and split_suspect(w):
        return {"status": "split", "why": "a one-bar move beyond 40%% in the last %d 4h bars" % need}

    nb, look, tol = p["bb_bars"], p["bb_look"], p["bb_tol"]
    na, base, comp = p["atr_bars"], p["atr_base"], p["atr_comp"]
    valid, rng = p["valid"], p["range"]
    n = len(w) - 1
    cl = [x["c"] for x in w]

    tr = [0.0] * len(w)
    for i in range(1, len(w)):
        h, lo, pc = w[i]["h"], w[i]["l"], cl[i - 1]
        tr[i] = max(h - lo, abs(h - pc), abs(lo - pc))
    atr = {}
    for i in range(n - valid - base, n + 1):
        atr[i] = st.fmean(tr[i - na + 1:i + 1])
    bbw = {}
    for i in range(n - valid - look, n + 1):
        win = cl[i - nb + 1:i + 1]
        bbw[i] = 4 * st.pstdev(win) / st.fmean(win)

    def squeeze(m):
        ref = min(bbw[j] for j in range(m - look, m))
        if not bbw[m] <= tol * ref:
            return None
        past = [atr[j] for j in range(m - base, m) if atr[j]]
        if not past:
            return None
        med = st.median(past)
        if not atr[m] <= comp * med:
            return None
        return {"bbw": bbw[m], "bbw_low": ref, "atr": atr[m], "atr_median": med}

    age, info = None, None
    for m in range(n, n - valid - 1, -1):
        info = squeeze(m)
        if info is not None:
            age = n - m
            break

    hi = max(x["h"] for x in w[n - rng:n])
    lo = min(x["l"] for x in w[n - rng:n])
    c = cl[n]
    direction, score = None, 0.0
    if age is not None:
        if c > hi:
            direction, score = "LONG", (c / hi - 1.0) * 100.0
        elif c < lo:
            direction, score = "SHORT", (1.0 - c / lo) * 100.0
    return {"status": "ok", "direction": direction, "score": score, "squeeze_age": age,
            "squeeze": info, "close": c, "high": hi, "low": lo, "bar_t": w[n]["t"]}


def reasons(res, p):
    """Plain-words record of why a signal fired."""
    sq = res["squeeze"] or {}
    age = res["squeeze_age"]
    when = "on this bar" if age == 0 else ("1 bar earlier" if age == 1 else "%d bars earlier" % age)
    out = ["4h squeeze %s: band width %.4f within %gx of its %d-bar low %.4f; ATR %.6g within %gx of "
           "its %d-bar median %.6g" % (when, sq.get("bbw", 0.0), p["bb_tol"], p["bb_look"],
                                       sq.get("bbw_low", 0.0), sq.get("atr", 0.0), p["atr_comp"],
                                       p["atr_base"], sq.get("atr_median", 0.0))]
    if res["direction"] == "LONG":
        out.append("4h close %.6g above the %d-bar high %.6g (+%.2f%%)"
                   % (res["close"], p["range"], res["high"], res["score"]))
    elif res["direction"] == "SHORT":
        out.append("4h close %.6g below the %d-bar low %.6g (-%.2f%%)"
                   % (res["close"], p["range"], res["low"], res["score"]))
    return out
