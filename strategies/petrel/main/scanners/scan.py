"""scan(inputs, ctx): Petrel, the storm-gated, self-calibrating failed-breakout fade.

Once per closed hourly bar, it reads the account, then every market in `universe` once (hourly and 4-hour
candles in one call) and, per market:
  - keeps only finished candles and checks the newest closed hour is there;
  - looks for the signal on that bar (scoring.candidate): a storm (VS >= vsMin) and a sweep of the 24-hour
    low (high) by pierceSigma daily sigmas that closes back inside -> LONG (SHORT);
  - keeps a ledger, in ctx.state, of every such signal as a hypothetical trade, one at a time per market,
    stepped bar by bar with the exit the live position gets at the leverage the signal carries (the
    switch's evidence);
Then the switch: the mean R of the hypothetical trades that closed in the last switchLookDays (opened in
the last switchSeenDays) must be above switchEdgeR over at least switchMinSamples trades. While it is on,
it emits this bar's signals (never on a market it already holds, and never past maxSameSide positions on
one side, counting what it sent earlier in the hour that the book does not show yet) at marginPct of the
free balance and the whole leverage, capped by the market, that puts the exit's maxLossRoe stop nearest
the signal's stop distance. Both checks need the book as it is now: when the account cannot be read (the
call raises, or answers success=false or without an account section), the tick sends nothing and records
nothing, so the next tick decides the hour. Signals go out only in the
first 20 minutes after the close, checked again after the reads, and each one expires when that window
ends.

An hour can take more than one tick. A read starts only if it can end inside the tick's timeout; the
markets a tick does not reach (or whose read failed once, or came back without the hour that just closed)
stay on the hour's list in ctx.state, and the next tick reads only those. The hour is done when the list
is empty or its 20-minute window has closed; after that, ticks read nothing until the next close. A new
hour reads the markets furthest behind first, so a market the window left unread is read first the hour
after.

The ledger is why the switch can be exact: each signal is judged on the bar it fired, with the full
hourly read of that moment, and its outcome is stepped on every later closed bar. A cold start (a new
simulation) begins with an empty ledger, so the switch stays off until enough hypothetical trades close.
The ledger also keeps the 4h closes that age out of the 30-day 4h read, so the VS baseline reaches its
full 180 returns after about three days (it starts with about 160).

Read-only and single-pass. The runtime sizes, opens and exits; the DSL is the only exit.
"""

import copy
import sys
import time

import scoring

_STATE_VERSION = 2                # 2: the ledger replays the capped-leverage exit; an hour keeps its unread markets
# The runtime discards a tick that outlives the scanner's timeout_seconds, its state and signals with it.
# One read can take (1 + mcp_call_retries) x the scaffold's 30 s call bound (defaults: 1 retry = 60 s).
# A read starts only if it can finish with _AFTER_S left; the markets it does not reach wait for the next tick.
_TICK_S = 240
_CALL_S = 60
_AFTER_S = 20
_MAX_DELAY_S = 1200               # signals only in the first 20 minutes after the close (4 ticks)
_LEV_CEILING = 20                 # default of the `maxLeverage` input: no signal carries more
_MAX_FAILS_PER_BAR = 2            # a market whose read failed twice for this bar is skipped until the next
_KEEP_4H_FROM_H = 800             # 4h closes kept from earlier reads: closes 680-800 hours before the
_KEEP_4H_TO_H = 680               # current 4h boundary (the baseline needs back to 792)

# Reads that failed for the current bar, kept across ticks in this process. The scaffold throws away a
# tick that returns [] after a failed read (state does not move), so without this one market that keeps
# failing would stop every other market's ledger from advancing.
_FAILED = {"bar": None, "n": {}}


def _say(ctx, text):
    try:
        ctx.set_summary(str(text)[:300])
    except Exception as exc:  # noqa: BLE001
        print(f"[petrel.scan] summary not set: {exc!r}", file=sys.stderr)


def _dex_for(asset):
    return "xyz" if str(asset).lower().startswith("xyz:") else ""


def _key(name, section=None):
    """(dex, TICKER): `xyz:NVDA` and an xyz-section `NVDA` are the same market; main `BTC` is ('main', 'BTC')."""
    s = str(name or "").strip()
    if s.lower().startswith("xyz:"):
        return ("xyz", s.split(":", 1)[1].upper())
    if ":" in s:
        dex, tick = s.split(":", 1)
        return (dex.lower(), tick.upper())
    return ("xyz" if section == "xyz" else "main", s.upper())


def _bool(v, default):
    if isinstance(v, bool):
        return v
    if v is None:
        return default
    return str(v).strip().lower() in ("true", "1", "yes", "on")


def _params(inputs):
    f = scoring._f
    return {
        "rangeBars": int(f(inputs.get("rangeBars"), 24)),
        "pierceSigma": f(inputs.get("pierceSigma"), 0.25),
        "bufferSigma": f(inputs.get("bufferSigma"), 0.25),
        "stopFloorSigma": f(inputs.get("stopFloorSigma"), 0.5),
        "vsMin": f(inputs.get("vsMin"), 1.3),
        "switchEnabled": _bool(inputs.get("switchEnabled"), True),
        "switchLookDays": f(inputs.get("switchLookDays"), 6.0),
        "switchSeenDays": f(inputs.get("switchSeenDays"), 6.5),
        "switchEdgeR": f(inputs.get("switchEdgeR"), 0.1),
        "switchMinSamples": int(f(inputs.get("switchMinSamples"), 5)),
        "maxLossRoe": f(inputs.get("maxLossRoe"), 20.0),
        "marginPct": min(max(f(inputs.get("marginPct"), 5.0), 0.1), 100.0),
        "maxSameSide": max(0, int(f(inputs.get("maxSameSide"), 3))),     # 0 = no limit
        "maxLeverage": _max_leverage(inputs),
    }


def _max_leverage(inputs):
    """The `maxLeverage` input, the most leverage any signal may carry: a whole number of at least
    1x. Missing, not a number, or below 1 -> _LEV_CEILING (20x)."""
    v = scoring._f(inputs.get("maxLeverage"), _LEV_CEILING)
    return int(v) if 1 <= v < float("inf") else _LEV_CEILING    # NaN fails both bounds


def _load(ctx):
    last = None
    if ctx.state is not None:
        try:
            last = ctx.state.last()
        except Exception as exc:  # noqa: BLE001
            print(f"[petrel.scan] state read failed: {exc!r}", file=sys.stderr)
    if not isinstance(last, dict) or last.get("v") != _STATE_VERSION:
        return {"v": _STATE_VERSION, "bar": None, "todo": [], "m": {}, "closed": [], "emitted": []}
    last = copy.deepcopy(last)                     # never step the stored record in place
    m = last.get("m") if isinstance(last.get("m"), dict) else {}
    closed = [r for r in (last.get("closed") or []) if isinstance(r, list) and len(r) >= 5]
    todo = [u for u in (last.get("todo") or []) if isinstance(u, str)]
    sent = [r for r in (last.get("emitted") or []) if isinstance(r, list) and len(r) == 2]
    return {"v": _STATE_VERSION, "bar": last.get("bar"), "todo": todo, "m": dict(m), "closed": closed,
            "emitted": sent}


def _behind(rec):
    """The last bar a market's ledger was stepped to (-1 when it never was): a new hour reads the oldest first."""
    t = rec.get("t") if isinstance(rec, dict) else None
    return t if isinstance(t, (int, float)) and not isinstance(t, bool) else -1


def _cap(asset, lev_map, d, ceiling=_LEV_CEILING):
    """The most leverage a signal on `asset` may carry: `ceiling` (the maxLeverage input, 20x as shipped),
    the recipe's maxLev, the venue's max_leverage."""
    venue = max(0.0, scoring._f(d.get("max_leverage"), 0.0))
    return min(ceiling, scoring._f(lev_map.get(asset), ceiling), venue or ceiling)


def _read(ctx, asset):
    """(data dict or None, failed). Hornet Turn's call and parsing; no candle_limit, so the 4h read is the
    full 30-day window (180 finished bars) and the hourly read the full 7 days (168 finished bars)."""
    try:
        md = ctx.senpi_mcp.call_tool("market_get_asset_data", {
            "asset": asset,
            "candle_intervals": ["1h", "4h"],
            "include_funding": False,
            "include_order_book": False,
            "dex": _dex_for(asset),
        })
    except Exception as exc:  # noqa: BLE001
        print(f"[petrel.scan] market_get_asset_data({asset}) read failed: {exc!r}", file=sys.stderr)
        return None, True
    if not isinstance(md, dict):
        print(f"[petrel.scan] market_get_asset_data({asset}): non-dict answer {str(md)[:120]!r}", file=sys.stderr)
        return None, True
    if md.get("success") is False:
        print(f"[petrel.scan] market_get_asset_data({asset}): success=false {str(md)[:160]!r}", file=sys.stderr)
        return None, True
    d = md.get("data", md)
    if not isinstance(d, dict):
        return None, True
    if d.get("is_delisted") is True:
        print(f"[petrel.scan] {asset} is delisted: skipped", file=sys.stderr)
        return None, False
    return d, False


def _held(ctx):
    """{_key() pair: "LONG" or "SHORT"} for every open position, or None when the account is not known: the
    call raised, answered success=false (a failed call carries an error and no account), or holds neither the
    main nor the xyz section. Never an empty book in place of one that could not be read."""
    try:
        ch = ctx.senpi_mcp.call_tool("strategy_get_clearinghouse_state", {"strategy_wallet": ctx.wallet})
    except Exception as exc:  # noqa: BLE001
        print(f"[petrel.scan] clearinghouse read failed: {exc!r}", file=sys.stderr)
        return None
    if not isinstance(ch, dict) or ch.get("success") is False:
        print(f"[petrel.scan] clearinghouse read gave no usable answer: {str(ch)[:160]!r}", file=sys.stderr)
        return None
    data = ch.get("data", ch)
    if not isinstance(data, dict):
        return None
    held, used, sections = {}, 0.0, 0
    for section in ("main", "xyz"):
        s = data.get(section)
        if not isinstance(s, dict):
            continue
        sections += 1
        ms = s.get("marginSummary", {}) if isinstance(s.get("marginSummary"), dict) else {}
        used = max(used, scoring._f(ms.get("totalMarginUsed", 0)), abs(scoring._f(ms.get("totalNtlPos", 0))))
        for ap in s.get("assetPositions", []) or []:
            if not isinstance(ap, dict):
                continue
            pos = ap.get("position", ap)
            szi = scoring._f(pos.get("szi", 0)) if isinstance(pos, dict) else 0.0
            if szi == 0:
                continue
            coin = str(pos.get("coin", "")).strip()
            if coin:
                held[_key(coin, section)] = "LONG" if szi > 0 else "SHORT"
    if sections == 0:
        print(f"[petrel.scan] clearinghouse answer holds no account section: {str(ch)[:160]!r}", file=sys.stderr)
        return None
    if used > 1.0 and not held:
        print("[petrel.scan] read-sanity guard: margin in use but no positions listed: account unknown",
              file=sys.stderr)
        return None
    return held


def _process(asset, d, rec, bar_t, now, p, ladder, cap):
    """Advance one market's ledger to bar_t. Returns (rec, closed rows, this bar's signal or None, note).
    cap: the most leverage a signal on this market may carry (_cap)."""
    candles = d.get("candles") if isinstance(d.get("candles"), dict) else {}
    h = scoring.contiguous_tail(scoring.finished_rows(candles.get("1h"), 3600, now), scoring.H_MS)
    if not h or h[-1]["t"] != bar_t:
        return rec, [], None, "stale"           # the hour that just closed is not in the read yet
    rows4 = scoring.finished_rows(candles.get("4h"), 14400, now)
    c4 = scoring.merge_4h((rec or {}).get("c4"), rows4)
    b4 = ((bar_t + scoring.H_MS) // scoring.H4_MS) * scoring.H4_MS
    keep4 = [[x, c] for x, c in c4 if b4 - _KEEP_4H_FROM_H * scoring.H_MS <= x <= b4 - _KEEP_4H_TO_H * scoring.H_MS]
    in_use4 = [c for x, c in c4 if x >= b4 - (scoring.BASE_RETURNS * 4 + 72) * scoring.H_MS]
    split = scoring.has_split([b["c"] for b in h]) or scoring.has_split(in_use4)

    rec = dict(rec or {})
    tr = rec.get("tr") if isinstance(rec.get("tr"), dict) else None
    last_t = rec.get("t")
    if not isinstance(last_t, (int, float)) or last_t < h[0]["t"] - scoring.H_MS:
        tr = None                                  # first look, or a gap longer than the read: start fresh
        new_idx = [len(h) - 1]
        note = "cold"
    else:
        new_idx = [k for k in range(len(h)) if h[k]["t"] > last_t]
        note = "ok" if len(new_idx) <= 1 else f"caught up {len(new_idx)} bars"

    crypto = scoring.is_crypto(asset)
    closed_rows, signal = [], None
    for k in new_idx:
        bar = h[k]
        if split:
            tr, note = None, "split in the read: skipped"
            continue
        if tr is not None:
            if tr.get("e") is None:
                scoring.open_trade(tr, bar["o"], p["maxLossRoe"])
            gross = scoring.step_trade(tr, bar, ladder)
            if gross is None:
                continue                           # still open: the market is busy
            closed_rows.append([tr["t0"], bar["t"], scoring.net_r(gross, tr["risk"], crypto), asset,
                                "L" if tr["d"] > 0 else "S"])
            tr = None
            continue                               # the bar it ended on is still busy
        base, n_base = scoring.base_sigma(c4, bar["t"] + scoring.H_MS)
        cand = scoring.candidate(h, k, base, p)
        if cand is None:
            continue
        # The leverage the signal carries (whole, capped); the hypothetical trade gets the exit it gives.
        cand["risk"] = scoring.risk_of(cand["close"], cand["d"], cand["ext"], cand["dsig"], p["bufferSigma"],
                                       p["stopFloorSigma"])
        cand["lev"] = scoring.leverage_for(cand["risk"], p["maxLossRoe"], cap)
        tr = {"t0": bar["t"], "d": cand["d"], "lev": cand["lev"], "e": None}
        if k == len(h) - 1:
            cand["n_base"] = n_base
            signal = cand
    rec["t"] = bar_t
    rec["c4"] = keep4
    rec["tr"] = tr
    return rec, closed_rows, signal, note


def scan(inputs, ctx):
    t0 = time.monotonic()
    now = time.time()
    p = _params(inputs)
    universe = []
    for u in inputs.get("universe") or []:
        s = str(u).strip()
        if s and s not in universe:
            universe.append(s)
    lev_map = inputs.get("maxLev") if isinstance(inputs.get("maxLev"), dict) else {}
    ladder = scoring.ladder_r(p["maxLossRoe"])
    bar_t = (int(now) // 3600) * scoring.H_MS - scoring.H_MS     # open time of the hour that last closed
    close_s = bar_t / 1000.0 + 3600

    ledger = _load(ctx)
    resume = ledger.get("bar") == bar_t            # an earlier tick started this hour
    if resume and not ledger["todo"] and not ctx.dry_run:
        return []                                  # this hour is done; the next close is the next decision
    tick_s = scoring._f(getattr(ctx, "interval_seconds", 300), 300.0)
    if ctx.state is None and not ctx.dry_run and now - close_s > tick_s:
        return []                                  # no memory between ticks: only the first tick decides
    if _FAILED["bar"] != bar_t:
        _FAILED["bar"], _FAILED["n"] = bar_t, {}

    # Signals go out only in the first _MAX_DELAY_S after the close (the replay enters at the next open);
    # a later tick still steps the ledger. Inside the window the account comes first: the held check and
    # the side cap need the book as it is now, so without it nothing is sent or recorded and the next
    # tick decides this hour again.
    late = now - close_s > _MAX_DELAY_S
    held = {}
    if not late:
        held = _held(ctx)
        if held is None:
            if not ctx.dry_run:
                _say(ctx, "Account not read; the hour that closed at %s is decided on the next check."
                     % time.strftime("%H:%M UTC", time.gmtime(bar_t / 1000 + 3600)))
                print("[petrel.scan] account not read: no new signals until it is", file=sys.stderr)
                return []
            held = {}                                  # dry run: validation only, nothing is sent

    markets = {u: ledger["m"].get(u) for u in universe}
    closed = list(ledger["closed"])
    sent = ledger["emitted"] if resume else []    # this hour's signals from earlier ticks
    order = {u: k for k, u in enumerate(universe)}
    if resume and not ctx.dry_run:
        todo = [u for u in ledger["todo"] if u in order]              # only what earlier ticks left
    else:
        todo = sorted(universe, key=lambda u: (_behind(markets.get(u)), order[u]))
    signals, notes, left, failed_now = [], {}, [], []
    read_ok = failed = stale = skipped = 0
    for asset in todo:
        if time.monotonic() - t0 + _CALL_S + _AFTER_S > _TICK_S:
            left.append(asset)                     # the next tick reads it
            notes[asset] = "out of time"
            continue
        if _FAILED["n"].get(asset, 0) >= _MAX_FAILS_PER_BAR:
            skipped += 1
            notes[asset] = "read failed twice this hour"
            continue
        d, bad = _read(ctx, asset)
        if d is None:
            if bad:
                failed += 1
                failed_now.append(asset)
                _FAILED["n"][asset] = _FAILED["n"].get(asset, 0) + 1
                left.append(asset)                 # tried again next tick, until it has failed twice
            continue
        read_ok += 1
        try:
            rec, rows, sig, note = _process(asset, d, markets.get(asset), bar_t, now, p, ladder,
                                            _cap(asset, lev_map, d, p["maxLeverage"]))
        except Exception as exc:  # noqa: BLE001 (one market's bad data must not stop the others)
            print(f"[petrel.scan] {asset}: skipped, {exc!r}", file=sys.stderr)
            notes[asset] = "error"
            continue
        notes[asset] = note
        if note == "stale":
            stale += 1
            left.append(asset)                     # read, without the new hour yet: the next tick reads it again
            continue
        markets[asset] = rec
        closed.extend(rows)
        if sig is not None:
            signals.append((asset, sig))

    if read_ok == 0 and len(failed_now) > 1:
        for asset in failed_now:                   # an outage, not one bad market: keep retrying them all
            _FAILED["n"][asset] = max(0, _FAILED["n"].get(asset, 1) - 1)
    keep_from = bar_t - (max(p["switchLookDays"], p["switchSeenDays"]) + 1.0) * scoring.DAY_MS
    closed = [r for r in closed if r[0] >= keep_from]
    closed.sort(key=lambda r: (r[1], r[0], str(r[3])))
    on, n, mean = scoring.switch_state(closed, bar_t, p["switchLookDays"], p["switchSeenDays"],
                                       p["switchEdgeR"], p["switchMinSamples"])
    trade = on or not p["switchEnabled"]
    sw_text = (f"switch {'ON' if on else 'OFF'}: {n} hypothetical trades closed in the last "
               f"{p['switchLookDays']:g}d (opened in the last {p['switchSeenDays']:g}d), mean {mean:+.2f}R, "
               f"needs {p['switchMinSamples']}+ and above {p['switchEdgeR']:+.2f}R")
    if not p["switchEnabled"]:
        sw_text += " (the switch is disabled in the settings: trades either way)"

    age = time.time() - close_s                    # the reads take time: check the window again
    late = late or age > _MAX_DELAY_S
    out, held_note = [], ""
    if trade and signals and late:
        held_note = f" past the {_MAX_DELAY_S // 60} minutes after the close: nothing sent"
    elif trade and signals:
        side_count = {"LONG": 0, "SHORT": 0}
        for side in held.values():
            side_count[side] += 1
        for asset, direction in sent:              # sent earlier this hour, not in the book yet: still coming
            if _key(asset) not in held and direction in side_count:
                side_count[direction] += 1
        for asset, c in sorted(signals, key=lambda s: order[s[0]]):
            direction = "LONG" if c["d"] > 0 else "SHORT"
            if _key(asset) in held:
                held_note += f" {asset} held: skipped"
                continue
            if p["maxSameSide"] and side_count[direction] >= p["maxSameSide"]:
                held_note += (f" {asset} {direction}: {side_count[direction]} {direction.lower()}s open or sent,"
                              f" skipped")
                continue
            risk, lev = c["risk"], c["lev"]
            side = "low" if c["d"] > 0 else "high"
            reasons = [
                f"{direction}: the hour swept the {p['rangeBars']}-hour {side} {c['level']:.6g} by "
                f"{c['score']:.2f} daily sigma and closed back inside at {c['close']:.6g}",
                f"storm: VS {c['vs']:.2f} (needs {p['vsMin']:g}+), one day's sigma {c['dsig'] * 100:.2f}%",
                f"stop {risk * 100:.2f}% of price: {lev}x puts the {p['maxLossRoe']:g}% ROE stop at "
                f"{p['maxLossRoe'] / lev:.2f}% of price",
                sw_text,
            ]
            out.append({
                "asset": asset,
                "direction": direction,
                "marginPct": p["marginPct"],
                "leverage": lev,
                # The signal expires when the hour's window does (relative, as the scan contract takes it).
                "valid_for_seconds": _MAX_DELAY_S if ctx.dry_run else max(1, int(_MAX_DELAY_S - age)),
                "data": {"score": round(float(c["score"]), 4), "direction": direction, "reasons": reasons},
            })
            side_count[direction] += 1

    took = time.monotonic() - t0
    cands = ", ".join(f"{a} {'LONG' if c['d'] > 0 else 'SHORT'}" for a, c in signals) or "none"
    line = (f"bar {time.strftime('%Y-%m-%d %H:%M', time.gmtime(bar_t / 1000))} UTC | read {read_ok}/{len(todo)}"
            f"{f' left by earlier ticks (of {len(universe)})' if resume else ''} (failed {failed}, stale {stale},"
            f" skipped {skipped}, {len(left)} for the next tick) in {took:.1f}s | signals {cands} | {sw_text}"
            f" | emitted {len(out)}{held_note}")
    print(f"[petrel.scan] {line}", file=sys.stderr)

    if not late and ((read_ok == 0 and left) or stale * 2 > read_ok):
        # Nothing (or mostly nothing) of what this tick read was usable: leave the hour as it was, so the next
        # tick reads these markets again. Past the window nothing can be sent, so the hour is recorded instead.
        _say(ctx, f"Waiting: {read_ok} of {len(todo)} markets read, {stale} without the new hour yet.")
        return _dry(ctx, out, universe, p) if ctx.dry_run else []

    # The hour is done once every market has been read or its window has closed; until then the next tick
    # reads what is left. A market the window left unread is the furthest behind, so the next hour reads it first.
    record = {"v": _STATE_VERSION, "bar": bar_t, "todo": [] if late else left,
              "m": {u: markets[u] for u in universe if markets.get(u)},
              "closed": closed, "sw": {"on": on, "n": n, "mean": round(mean, 4)},
              "emitted": sent + [[s["asset"], s["direction"]] for s in out]}
    if ctx.state is not None:
        try:
            ctx.state.append(record)
        except Exception as exc:  # noqa: BLE001
            print(f"[petrel.scan] WARNING: state append failed; the next tick redoes this hour: {exc!r}",
                  file=sys.stderr)
    rest = f", {len(left)} for the next tick" if left and not late else ""
    _say(ctx, f"{'ON' if on else 'OFF'} n={n} mean {mean:+.2f}R | signals {cands} | emitted {len(out)} | "
              f"read {read_ok}/{len(todo)}{rest} in {took:.0f}s")
    if ctx.dry_run:
        return _dry(ctx, out, universe, p)
    return out


def _dry(ctx, out, universe, p):
    """Validation only: with no live signal, one signal of the real shape so the live test checks it."""
    if out or not universe:
        return out
    return [{
        "asset": universe[0],
        "direction": "LONG",
        "marginPct": p["marginPct"],
        "leverage": 1,
        "valid_for_seconds": _MAX_DELAY_S,
        "data": {"score": 0.0, "direction": "LONG", "reasons": ["dry-run shape check"]},
    }]
