"""Volcano scanner: a 4-hour Bollinger squeeze, then a 4-hour close outside the bars before it.

Every tick it works out which 4h bar closed last (00, 04, 08, 12, 16 and 20 UTC). The first tick
after a close reads the last 180 4h candles of every market in `universe` and decides that bar
for each one; later ticks in the same bar read nothing and send nothing. A market whose read
fails, or whose newest closed candle is not the bar that just closed, is tried again on the next
tick, until `maxSignalAgeSeconds` after the close. A tick the scaffold throws away (a failed read
and no signal) keeps its progress in this process, so the next tick goes on where it stopped. The
math is in scoring.py.

It never signals a market this strategy already holds. With `maxSameSide` above 0 it sends no
more signals on a side that already holds that many positions; the runtime caps slots, not sides,
so a tick that cannot read the strategy's positions sends nothing. A signal goes out only inside
the `maxSignalAgeSeconds` window: once every read of the tick is done, one clock decides whether
the window is still open and how long each signal has left, so every signal expires when the
window ends. Leverage is `leverage`, capped at the market's maximum (`maxLev`, and the venue's own
figure) and at `maxLeverage` (default 20), as a whole number.
"""
import sys
import time

import scoring

_BAR_S = 14400
_CANDLE_LIMIT = 180
# The runtime discards a tick that outlives the scanner's timeout_seconds, its state and signals with it.
# One read can take (1 + mcp_call_retries) x the scaffold's 30 s call bound (defaults: 1 retry = 60 s).
# A read starts only if it can finish with _AFTER_S left; markets it does not reach retry next tick.
_TICK_S = 240                # runtime.yaml timeout_seconds for this scanner (a test pins it)
_CALL_S = 60                 # the longest one read can take, its retry included
_AFTER_S = 20                # the rest of the tick after the last read, with room to spare
_MAX_LEVERAGE = 20           # default of the `maxLeverage` input, the ceiling _leverage starts from
_TAG = "[volcano.scan]"

# Markets this process decided without a signal, for the bar in progress. The scaffold throws away
# a tick that returns [] after any failed MCP call, its state append included (scan-contract.md), so
# on a bar where each tick has a failed read and no signal the saved progress never moves: every
# tick would start again from the first market, and with slow reads the last ones could stay unread
# until the window ends. This memory survives that, in this process only (a restart falls back to
# the saved state). A market whose signal was in a tick that was thrown away is not in it, so that
# market is decided again.
_DECIDED = {"key": None, "done": []}


def _say(ctx, text):
    try:
        ctx.set_summary(text[:300])
    except Exception as exc:
        print(f"{_TAG} summary not set: {exc!r}", file=sys.stderr)


def _names(value):
    if isinstance(value, str):
        items = value.split(",")
    elif isinstance(value, (list, tuple)):
        items = value
    else:
        return []
    out = []
    for item in items:
        name = str(item).strip()
        if name and name not in out:
            out.append(name)
    return out


def _params(inputs):
    g = lambda key, d: scoring._f(inputs.get(key), d)
    return {
        "bb_bars": max(int(g("bbBars", 20)), 2),
        "bb_look": max(int(g("bbMinLookback", 42)), 1),
        "bb_tol": g("bbTolerance", 1.05),
        "atr_bars": max(int(g("atrBars", 14)), 1),
        "atr_base": max(int(g("atrBaselineBars", 150)), 1),
        "atr_comp": g("atrCompression", 0.8),
        "valid": max(int(g("squeezeValidBars", 3)), 0),
        "range": max(int(g("rangeBars4h", 6)), 1),
    }


def _persist(ctx, record):
    if ctx.state is None:
        return
    try:
        ctx.state.append(record)
    except Exception as exc:
        print(f"{_TAG} WARNING: state append failed; the next tick may decide this bar again: "
              f"{exc!r}", file=sys.stderr)


def _read_bars(ctx, asset, now):
    """(closed 4h bars, the venue's max leverage) for one market, or (None, 0) when the read fails."""
    args = {
        "asset": asset,
        "candle_intervals": ["4h"],
        "candle_limit": _CANDLE_LIMIT,
        "include_funding": False,
        "include_order_book": False,
    }
    if asset.lower().startswith("xyz:"):
        args["dex"] = "xyz"
    try:
        md = ctx.senpi_mcp.call_tool("market_get_asset_data", args)
    except Exception as exc:
        print(f"{_TAG} market_get_asset_data({asset}) read failed: {exc!r}", file=sys.stderr)
        return None, 0.0
    if not isinstance(md, dict):
        print(f"{_TAG} market_get_asset_data({asset}): answer is not a map: {str(md)[:120]!r}",
              file=sys.stderr)
        return None, 0.0
    if md.get("success") is False:
        print(f"{_TAG} market_get_asset_data({asset}) answered success=false: {str(md)[:160]!r}",
              file=sys.stderr)
        return None, 0.0
    d = md.get("data", md)
    if not isinstance(d, dict):
        return None, 0.0
    candles = d.get("candles", {}) or {}
    if not isinstance(candles, dict):
        return None, 0.0
    rows = candles.get("4h", []) or []
    return scoring.finished_bars(rows, now, _BAR_S), scoring._f(d.get("max_leverage"), 0.0)


def _held(ctx):
    """{COIN: "LONG"|"SHORT"} for this strategy's open positions, or None when it cannot be read."""
    try:
        ch = ctx.senpi_mcp.call_tool("strategy_get_clearinghouse_state",
                                     {"strategy_wallet": ctx.wallet})
    except Exception as exc:
        print(f"{_TAG} clearinghouse read failed: {exc!r}", file=sys.stderr)
        return None
    if not isinstance(ch, dict) or ch.get("success") is False:
        print(f"{_TAG} clearinghouse read gave no usable answer: {str(ch)[:120]!r}", file=sys.stderr)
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
        ms = s.get("marginSummary", {}) or {}
        if isinstance(ms, dict):
            used = max(used, scoring._f(ms.get("totalMarginUsed")),
                       abs(scoring._f(ms.get("totalNtlPos"))))
        for ap in s.get("assetPositions", []) or []:
            pos = ap.get("position", ap) if isinstance(ap, dict) else {}
            if not isinstance(pos, dict):
                continue
            szi = scoring._f(pos.get("szi"))
            coin = str(pos.get("coin", "") or "").strip()
            if szi == 0 or not coin:
                continue
            if section == "xyz" and ":" not in coin:
                coin = "xyz:" + coin
            held[coin.upper()] = "LONG" if szi > 0 else "SHORT"
    if sections == 0:
        return None
    if used > 1.0 and not held:
        print(f"{_TAG} read-sanity guard: margin in use but no positions read", file=sys.stderr)
        return None
    return held


def _leverage(asset, lev_cfg, lev_map, venue_max, max_lev=_MAX_LEVERAGE):
    """Whole-number leverage: `leverage` capped at the market's maximum and at `max_lev` (the
    `maxLeverage` input, default 20), never below 1. Also says whether a fractional setting was
    rounded down."""
    caps = [float(max_lev)]
    listed = scoring._f(lev_map.get(asset), 0.0) if isinstance(lev_map, dict) else 0.0
    if listed >= 1:
        caps.append(listed)
    if venue_max >= 1:
        caps.append(venue_max)
    lev = min([lev_cfg] + caps)
    whole = int(lev)
    return max(1, whole), whole != lev and lev == lev_cfg


def scan(inputs, ctx):
    t0 = time.monotonic()
    now = time.time()
    universe = _names(inputs.get("universe"))
    lev_map = inputs.get("maxLev") if isinstance(inputs.get("maxLev"), dict) else {}
    p = _params(inputs)
    lev_cfg = scoring._f(inputs.get("leverage"), 3.0)
    # maxLeverage (a number; maxLev is the per-market map): the ceiling every signal's leverage is
    # clamped to before the market maximums. An INPUT whose default is the old fixed 20 (also used
    # when it is missing, not a number or below 1), so a simulation variant can raise it.
    max_lev = scoring._f(inputs.get("maxLeverage"), _MAX_LEVERAGE)
    max_lev = int(max_lev) if 1 <= max_lev < float("inf") else _MAX_LEVERAGE
    margin_pct = scoring._f(inputs.get("marginPct"), 6.67)
    if margin_pct <= 0:
        margin_pct = 6.67
    margin_pct = min(margin_pct, 100.0)
    side_cap = int(scoring._f(inputs.get("maxSameSide"), 3))
    max_age = scoring._f(inputs.get("maxSignalAgeSeconds"), 900.0)

    bar_ms = (int(now // _BAR_S) - 1) * _BAR_S * 1000
    close_s = bar_ms / 1000.0 + _BAR_S
    label = "4h bar closing %02d:00 UTC" % int((close_s % 86400) // 3600)

    last = ctx.state.last() if ctx.state is not None else None
    if not isinstance(last, dict):
        last = {}
    mine = (not ctx.dry_run) and int(scoring._f(last.get("bar"), -1.0)) == bar_ms
    done = set(_names(last.get("done"))) if mine else set()
    sent = [s for s in (last.get("sent") or []) if isinstance(s, list) and len(s) == 2] if mine else []
    book = last.get("held") if isinstance(last.get("held"), dict) else {}
    key = (ctx.wallet, bar_ms)
    if not ctx.dry_run and ctx.state is not None and _DECIDED["key"] == key:
        done.update(_DECIDED["done"])                 # decided in a tick the scaffold threw away

    if not universe:
        _say(ctx, "No markets in the universe setting.")
        return []
    tick_s = scoring._f(getattr(ctx, "interval_seconds", 300), 300.0)
    if not ctx.dry_run:
        if ctx.state is None and now - close_s > tick_s:
            # No memory between ticks: decide only on the first tick after a close, so a bar is
            # never decided twice.
            _say(ctx, "%s: waiting for the next close (no scanner memory configured)." % label)
            return []
        if all(u in done for u in universe):
            _say(ctx, "%s: decided, %d signal(s); waiting for the next close." % (label, len(sent)))
            return []
        if now - close_s > max_age:
            left = [u for u in universe if u not in done]
            print(f"{_TAG} {label}: {len(left)} market(s) not decided within {max_age:.0f} s of the "
                  f"close, skipped: {left[:10]}", file=sys.stderr)
            _persist(ctx, {"bar": bar_ms, "done": universe, "sent": sent, "held": book,
                           "note": "late: %d market(s) skipped" % len(left)})
            _say(ctx, "%s: %d market(s) not decided within %d s of the close; they sit this bar out."
                 % (label, len(left), int(max_age)))
            return []

    held = _held(ctx)
    if held is None:
        if not ctx.dry_run:
            # The side cap and the held check need the book as it is now. The last record's book was
            # saved before its signals filled, so using it can put a fourth position on a side. Nothing
            # is recorded: the next tick tries again, and maxSignalAgeSeconds ends the bar.
            _say(ctx, "%s: positions could not be read; trying again next tick." % label)
            return []
        held = {str(k).upper(): v for k, v in book.items() if v in ("LONG", "SHORT")}   # dry run: nothing is sent
    count = {"LONG": 0, "SHORT": 0}
    for side in held.values():
        count[side] = count.get(side, 0) + 1
    for asset, side in sent:
        if str(asset).upper() not in held and side in count:
            count[side] += 1

    out, cands, pending, skipped, squeezes = [], [], [], [], []
    read_ok, first = 0, None
    for asset in universe:
        if asset in done:
            continue
        if time.monotonic() - t0 + _CALL_S + _AFTER_S > _TICK_S:
            pending.append(asset)                     # no time left to finish this read: next tick
            continue
        bars, venue_max = _read_bars(ctx, asset, now)
        if bars is None:
            pending.append(asset)
            continue
        read_ok += 1
        if not ctx.dry_run and (not bars or bars[-1]["t"] != bar_ms):
            print(f"{_TAG} {asset}: newest closed 4h candle is not the {label} yet; trying again "
                  f"next tick", file=sys.stderr)
            pending.append(asset)
            continue
        res = scoring.decide(bars, p, split_guard=asset.lower().startswith("xyz:"))
        if res["status"] == "gap" and not ctx.dry_run:
            print(f"{_TAG} {asset}: {res['why']}; trying again next tick", file=sys.stderr)
            pending.append(asset)
            continue
        done.add(asset)
        lev, rounded = _leverage(asset, lev_cfg, lev_map, venue_max, max_lev)
        if first is None:
            first = (asset, lev)
        if res["status"] != "ok":
            if res["status"] == "split":
                print(f"{_TAG} {asset}: {res['why']}; not traded this bar", file=sys.stderr)
            continue
        if res["squeeze_age"] is not None:
            squeezes.append("%s (%d)" % (asset, res["squeeze_age"]))
        d = res["direction"]
        if d is None:
            continue
        if asset.upper() in held:
            skipped.append("%s %s: already held" % (asset, d))
            continue
        if side_cap > 0 and count.get(d, 0) >= side_cap:
            skipped.append("%s %s: %d %s positions already" % (asset, d, side_cap, d.lower()))
            continue
        why = scoring.reasons(res, p)
        why.append("%dx, %g%% of the free balance" % (lev, margin_pct))
        if rounded:
            why.append("leverage %g is not a whole number: sent %dx" % (lev_cfg, lev))
        cands.append({
            "asset": asset,
            "direction": d,
            "marginPct": margin_pct,
            "leverage": lev,
            "data": {"score": float(res["score"]), "direction": d, "reasons": why},
        })
        count[d] = count.get(d, 0) + 1

    # One clock for the whole batch, read after the last read: the runtime stamps every signal when
    # scan() returns, so the window is checked, and each signal's time left measured, from here.
    age = time.time() - close_s
    left = int(max_age) if ctx.dry_run else int(max_age - age)
    if left < 1:
        skipped += ["%s %s: the reads ended %d s after the close, past the %d s window"
                    % (c["asset"], c["direction"], age, max_age) for c in cands]
    else:
        # Each signal expires when the bar's window does (relative, as the scan contract takes it).
        out = [dict(c, valid_for_seconds=left) for c in cands]
        sent += [[c["asset"], c["direction"]] for c in cands]

    if ctx.dry_run:
        n_real = len(out)
        if not out and first is not None:
            # Validation only: lets the live test check the signal's shape. Never sent in a real run.
            out = [{
                "asset": first[0],
                "direction": "LONG",
                "marginPct": margin_pct,
                "leverage": first[1],
                "valid_for_seconds": int(max_age),
                "data": {"score": 0.0, "direction": "LONG",
                         "reasons": ["dry-run shape check, never sent in a real run"]},
            }]
        _say(ctx, "Dry run: %d of %d markets read, %d in a squeeze, %d real signal(s)."
             % (read_ok, len(universe), len(squeezes), n_real))
        print(f"{_TAG} dry run: read {read_ok}/{len(universe)} squeezes={squeezes} "
              f"signals={[(s['asset'], s['direction']) for s in out]}", file=sys.stderr)
        return out

    _persist(ctx, {"bar": bar_ms, "done": sorted(done), "sent": sent, "held": held,
                   "pending": pending})
    if ctx.state is not None:
        _DECIDED["key"], _DECIDED["done"] = key, sorted(done - {s["asset"] for s in out})
    emitted = ["%s %s" % (s["asset"], s["direction"]) for s in out]
    print(f"{_TAG} {label}: decided {len(done)}/{len(universe)} pending={pending[:10]} "
          f"squeezes={squeezes} signals={emitted} skipped={skipped} held={sorted(held)}",
          file=sys.stderr)
    text = "%s: %d of %d markets decided" % (label, len(done), len(universe))
    if pending:
        text += ", %d to retry" % len(pending)
    text += ". Squeeze: %s." % (", ".join(squeezes[:6]) if squeezes else "none")
    text += " Signals: %s." % (", ".join(emitted) if emitted else "none")
    if skipped:
        text += " Held back: %s." % "; ".join(skipped[:3])
    _say(ctx, text)
    return out
