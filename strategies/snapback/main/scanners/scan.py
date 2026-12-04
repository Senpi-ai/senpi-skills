"""scan(inputs, ctx): Snapback, a volatility-regime fade.

While the whole market is more volatile than usual (the universe's average 4h ATR as a share of price,
on the last closed 4h bar, above its median of the 150 4h bars before), it fades any market whose last
closed 1h bar finished at least `zThreshold` 1h ATRs away from the volume-weighted average price of the
last `vwapBars` 1h bars: short above it, long below it.

The scanner runs every 300 s but reads and decides once per closed 1h bar, on the first tick after the
close (retrying a market whose read failed on the next ticks, up to 20 minutes after the close). Signals
go out only inside those 20 minutes, checked again after the reads, and each one expires when they end.
It skips a market it holds, one it signalled less than `dedupHours` ago, and one closed less than
`dedupHours` ago (the runtime's per-asset cooldown, mirrored so a signal it would refuse is never
sent). `maxSameSide` (0 = off) caps how many positions it holds on one side; the runtime does not
enforce it, so a tick that cannot read the account's positions sends nothing and the next tick
decides that bar again.

Every 4h bar the gate compares, the one that just closed and the 150 before it, needs a reading from at
least 90% of the universe. A market counts once its candles hold the bar that just closed; a stale
series, one without it, counts as missing like a failed read. When one tick cannot get there inside its
timeout (slow reads on a cold start, or stale candles), it keeps what it read: running totals for that
4h bar and this 1h bar's readings, so the next tick reads only what is still missing.
"""
import sys
import time

import scoring

_TAG = "[snapback]"
_MAX_DELAY_S = 1200          # a closed 1h bar is acted on only within 20 minutes of its close
# The runtime discards a tick that outlives the scanner's timeout_seconds, its state and signals with it.
# One read can take (1 + mcp_call_retries) x the scaffold's 30 s call bound (defaults: 1 retry = 60 s).
# A read starts only if it can finish with _AFTER_S left; markets it does not reach retry next tick.
_TICK_S = 270                # runtime.yaml timeout_seconds for this scanner (a test pins it)
_CALL_S = 60                 # the longest one read can take, its retry included
_AFTER_S = 20                # the rest of the tick after the last read, with room to spare
_MAX_MISSING_SHARE = 0.10    # each 4h bar the gate compares needs a reading from 90% of the universe
_KEEP_MS = 48 * 3600 * 1000  # how long signal and close times are remembered


def _say(ctx, text):
    try:
        ctx.set_summary(str(text)[:300])
    except Exception as exc:  # a summary must never stop a tick
        print(f"{_TAG} summary not set: {exc!r}", file=sys.stderr)


def _hhmm(ms):
    return time.strftime("%d %b %H:%M UTC", time.gmtime(ms / 1000.0))


def _need(n_uni):
    """Markets each 4h bar the gate compares must be in: 90% of the universe, and never fewer than 10."""
    return max(10, n_uni - int(n_uni * _MAX_MISSING_SHARE))


def _config(inputs):
    uni = inputs.get("universe")
    if isinstance(uni, str):
        uni = [a.strip() for a in uni.split(",")]
    uni = [str(a).strip() for a in (uni if isinstance(uni, list) else []) if str(a).strip()]
    max_lev = inputs.get("maxLev")
    mode = str(inputs.get("stopMode", "fixed")).strip().lower()
    return {
        "universe": uni,
        "max_lev": max_lev if isinstance(max_lev, dict) else {},
        "z_min": scoring._f(inputs.get("zThreshold"), 2.5),
        "vwap_bars": max(1, int(scoring._f(inputs.get("vwapBars"), 4))),
        "atr_bars": max(2, int(scoring._f(inputs.get("atrBars"), 14))),
        "gate_bars": max(10, int(scoring._f(inputs.get("gateBars"), 150))),
        "dedup_ms": int(scoring._f(inputs.get("dedupHours"), 2) * 3600 * 1000),
        "leverage": max(1, int(scoring._f(inputs.get("leverage"), 2))),
        "margin_pct": max(0.5, min(scoring._f(inputs.get("marginPct"), 16.67), 100.0)),
        "mode": "vol" if mode == "vol" else "fixed",
        "max_loss_roe": scoring._f(inputs.get("maxLossRoe"), 6.0),
        "sigma_hours": max(24, int(scoring._f(inputs.get("sigmaHours"), 160))),
        "max_same_side": max(0, int(scoring._f(inputs.get("maxSameSide"), 3))),
    }


def _account(ctx):
    """{market: "LONG"|"SHORT"} of open positions, or None when the read failed or looks corrupt."""
    try:
        resp = ctx.senpi_mcp.call_tool("strategy_get_clearinghouse_state", {"strategy_wallet": ctx.wallet})
    except Exception as exc:
        print(f"{_TAG} clearinghouse read failed: {exc!r}", file=sys.stderr)
        return None
    if not isinstance(resp, dict):
        print(f"{_TAG} clearinghouse answer is not a map: {str(resp)[:120]!r}", file=sys.stderr)
        return None
    data = resp.get("data", resp)
    if not isinstance(data, dict):
        return None
    held, in_use, seen = {}, 0.0, False
    for section in ("main", "xyz"):
        s = data.get(section)
        if not isinstance(s, dict):
            continue
        seen = True
        ms = s.get("marginSummary")
        if isinstance(ms, dict):
            in_use = max(in_use, scoring._f(ms.get("totalMarginUsed")), abs(scoring._f(ms.get("totalNtlPos"))))
        aps = s.get("assetPositions")
        for ap in aps if isinstance(aps, list) else []:
            pos = ap.get("position", ap) if isinstance(ap, dict) else None
            if not isinstance(pos, dict):
                continue
            szi = scoring._f(pos.get("szi"))
            coin = str(pos.get("coin") or "").strip()
            if szi == 0 or not coin:
                continue
            if section == "xyz" and not coin.lower().startswith("xyz:"):
                coin = "xyz:" + coin
            held[coin.upper()] = "LONG" if szi > 0 else "SHORT"
    if not seen:
        return None
    if in_use > 1.0 and not held:
        print(f"{_TAG} read-sanity guard: margin in use but no positions listed", file=sys.stderr)
        return None
    return held


def _market(ctx, asset, now, cfg, t1, need_4h):
    """One market's compact reading, or None when the read failed."""
    try:
        resp = ctx.senpi_mcp.call_tool("market_get_asset_data", {
            "asset": asset,
            "candle_intervals": ["1h", "4h"],
            "candle_limit": 180,
            "include_funding": False,
            "include_order_book": False,
        })
    except Exception as exc:
        print(f"{_TAG} market_get_asset_data({asset}) read failed: {exc!r}", file=sys.stderr)
        return None
    if not isinstance(resp, dict):
        print(f"{_TAG} {asset}: answer is not a map: {str(resp)[:120]!r}", file=sys.stderr)
        return None
    d = resp.get("data", resp)
    if not isinstance(d, dict):
        return None
    candles = d.get("candles")
    if not isinstance(candles, dict):
        candles = {}
    b1 = scoring.closed_bars(candles.get("1h"), 3600, now)
    b4 = scoring.closed_bars(candles.get("4h"), 14400, now)
    z = scoring.stretch_z(b1, t1, cfg["vwap_bars"], cfg["atr_bars"])
    sigma = scoring.daily_sigma(b1, t1, cfg["sigma_hours"]) if cfg["mode"] == "vol" and z is not None else None
    return {
        "z": z,
        "sigma": sigma,
        "close": b1[-1]["c"] if b1 else None,
        "atr4": scoring.atr_pct_by_time(b4, cfg["atr_bars"]) if need_4h else None,
        "n1": len(b1),
        "n4": len(b4),
        "live_max_lev": scoring._f(d.get("max_leverage"), 0.0),
    }


def _cap(cfg, asset, reading):
    cap = 20
    m = cfg["max_lev"].get(asset)
    if m is not None and scoring._f(m) >= 1:
        cap = min(cap, int(scoring._f(m)))
    live = reading.get("live_max_lev") if reading else 0
    if live and live >= 1:
        cap = min(cap, int(live))
    return cap


def scan(inputs, ctx):
    t0 = time.monotonic()
    now = time.time()
    cfg = _config(inputs)
    dry = bool(ctx.dry_run)
    t1 = scoring.last_closed_open_ms(now, 3600)        # the 1h bar being decided
    t4 = scoring.last_closed_open_ms(now, 14400)       # the last closed 4h bar
    close_s = t1 / 1000.0 + 3600

    last = ctx.state.last() if ctx.state is not None else None
    last = last if isinstance(last, dict) else {}
    same_bar = scoring._f(last.get("bar"), -1) == t1
    gathering = same_bar and bool(last.get("gathering")) and not dry   # this bar waits for its gate's reads
    retry_pass = same_bar and not gathering and not last.get("done", True) and not dry

    if not dry:
        if same_bar and not retry_pass and not gathering:
            _say(ctx, "Already decided the 1h close %s." % _hhmm(t1 + 3600000))
            return []
        if now - close_s > _MAX_DELAY_S:
            _say(ctx, "Waiting for the next 1h close (the last one closed %d minutes ago)." % ((now - close_s) // 60))
            return []
    if not cfg["universe"]:
        _say(ctx, "No markets in the universe setting.")
        return []

    # Memory carried from the last decided bar.
    held_prev = last.get("held") if isinstance(last.get("held"), dict) else {}
    last_sig = {k: int(v) for k, v in (last.get("lastSig") or {}).items() if t1 - scoring._f(v) < _KEEP_MS}
    closed = {k: int(v) for k, v in (last.get("closed") or {}).items() if t1 - scoring._f(v) < _KEEP_MS}
    gate_mem = last.get("gate") if isinstance(last.get("gate"), dict) else {}

    held = _account(ctx)
    held_ok = held is not None
    if not held_ok:
        if not dry:
            # The side cap and the held check need the book as it is now; an older one can let a fourth
            # position onto a side. Nothing is recorded, so the next tick decides this bar again.
            _say(ctx, "Account not read; the 1h close %s is decided on the next check." % _hhmm(t1 + 3600000))
            print(f"{_TAG} account not read: no new signals until it is", file=sys.stderr)
            return []
        held = dict(held_prev)                        # dry run: validation only, nothing is sent

    # Closes since the last decision mirror the runtime's per-asset cooldown (dedupHours after a close).
    if held_ok and not retry_pass:
        for u in held_prev:
            if u not in held:
                closed[u] = t1
        for u, ts in last_sig.items():
            if ts == t1 - scoring.H_MS and u.upper() not in held:
                closed[u.upper()] = t1        # signalled last bar, not held now: opened and closed, or never opened

    # The gate is fixed for a 4h bar: reuse it when this 4h bar's reading is already known.
    gate = None
    if not dry and scoring._f(gate_mem.get("t4"), -1) == t4 and isinstance(gate_mem.get("on"), bool):
        gate = (gate_mem["on"], scoring._f(gate_mem.get("avg")), scoring._f(gate_mem.get("med")),
                int(scoring._f(gate_mem.get("n"))))
    # The gate's reads so far when they span ticks: this 4h bar's running totals and the markets already in
    # them (gatePart), and this 1h bar's readings (pending).
    part = last.get("gatePart") if isinstance(last.get("gatePart"), dict) else {}
    if dry or gate is not None or scoring._f(part.get("t4"), -1) != t4:
        part = {}
    seen = set(part.get("seen") or [])
    sums = {str(k): [scoring._f(v[0]), int(scoring._f(v[1]))] for k, v in (part.get("sums") or {}).items()
            if isinstance(v, (list, tuple)) and len(v) == 2}
    pend = last.get("pending") if gathering and isinstance(last.get("pending"), dict) else {}
    if retry_pass:
        targets = [u for u in cfg["universe"] if u in set(last.get("retry") or [])]
    elif gate is not None and not gate[0]:
        targets = []                                  # gate off for this whole 4h bar: no market reads needed
    else:
        todo = [u for u in cfg["universe"] if u not in pend or u not in seen]
        targets = [u for u in todo if u not in seen] + [u for u in todo if u in seen]   # the gate's gaps first
    need_4h = gate is None

    readings, failed = {}, []
    for u in targets:
        if time.monotonic() - t0 + _CALL_S + _AFTER_S > _TICK_S:
            failed.append(u)                          # no time left to finish this read: next tick
            continue
        r = _market(ctx, u, now, cfg, t1, need_4h)
        if r is None:
            failed.append(u)
        else:
            readings[u] = r
    fresh = dict(readings)                            # this tick's reads
    for u, r in pend.items():                         # earlier ticks of this bar, while the gate was read
        if u not in readings and isinstance(r, dict):
            readings[u] = dict(r, atr4=None)

    if need_4h:
        # One rule whether the reads take one tick or several: a market counts once, when its reading holds
        # the 4h bar that just closed. A stale series (one without it) counts as missing, like a failed read,
        # and is read again; the markets that do hold it are compared with themselves across every bar.
        n_uni, need = len(cfg["universe"]), _need(len(cfg["universe"]))
        stale = 0
        for u, r in fresh.items():
            if u in seen:
                continue
            if r["atr4"] and t4 in r["atr4"]:
                scoring.gate_sums_add(sums, r["atr4"], t4, cfg["gate_bars"])
                seen.add(u)
            else:
                stale += 1
        holding = len(seen & set(cfg["universe"]))
        if holding < need:
            _say(ctx, "Gate not read yet: %d of %d markets hold the 4h bar closing %s (%d needed); the next "
                 "check reads the rest." % (holding, n_uni, _hhmm(t4 + 4 * 3600000), need))
            print(f"{_TAG} gate not read yet: {holding} of {n_uni} markets hold the 4h bar, {need} needed; this "
                  f"tick {len(failed)} not read, {stale} without the bar", file=sys.stderr)
            if not dry and ctx.state is not None:
                try:
                    ctx.state.append({
                        "bar": t1,
                        "gathering": True,
                        "done": False,
                        "retry": [],
                        "gate": gate_mem,
                        "gatePart": {"t4": t4, "seen": sorted(seen), "sums": sums},
                        "pending": {u: {k: r.get(k) for k in ("z", "sigma", "close", "n1", "n4", "live_max_lev")}
                                    for u, r in readings.items()},
                        "held": dict(held_prev),
                        "lastSig": last_sig,
                        "closed": closed,
                        "signals": [],
                    })
                except Exception as exc:
                    print(f"{_TAG} WARNING: state append failed: {exc!r}", file=sys.stderr)
            return []
        gate = scoring.gate_from_sums(sums, cfg["gate_bars"], need)
        if gate is None:
            # Every bar in the median needs the same share: thin history (new listings, gaps) leaves no reading.
            _say(ctx, "Gate not read: a 4h bar of the %d before the one closing %s is in fewer than %d of %d "
                 "markets; retrying." % (cfg["gate_bars"], _hhmm(t4 + 4 * 3600000), need, n_uni))
            print(f"{_TAG} gate not read for 4h bar {_hhmm(t4)}: a bar in its median is in fewer than {need} "
                  f"markets", file=sys.stderr)
            return []
        gate_mem = {"t4": t4, "on": gate[0], "avg": gate[1], "med": gate[2], "n": gate[3]}
    on, g_avg, g_med, g_n = gate

    # On a retry pass, this bar's earlier signals may not show in the book yet: count them as held.
    book = {k.upper(): v for k, v in held.items()}
    if retry_pass:
        for pair in last.get("signals") or []:
            if isinstance(pair, (list, tuple)) and len(pair) == 2:
                book.setdefault(str(pair[0]).upper(), pair[1])
    side_count = {"LONG": 0, "SHORT": 0}
    for side in book.values():
        if side in side_count:
            side_count[side] += 1
    held_up = set(book)

    out, notes = [], []
    for u in cfg["universe"]:
        r = readings.get(u)
        if r is None or not on:
            continue
        key = u.upper()
        if key in held_up:
            continue
        if t1 - last_sig.get(key, -10 ** 15) < cfg["dedup_ms"] or t1 - closed.get(key, -10 ** 15) < cfg["dedup_ms"]:
            continue
        z = r["z"]
        if z is None or abs(z) < cfg["z_min"]:
            continue
        direction = "SHORT" if z > 0 else "LONG"
        if cfg["max_same_side"] and side_count[direction] >= cfg["max_same_side"]:
            notes.append("%s %s skipped: %d %s positions already" % (u, direction, side_count[direction], direction.lower()))
            continue
        lev = scoring.leverage_for(cfg["mode"], cfg["leverage"], cfg["max_loss_roe"], r["sigma"], _cap(cfg, u, r))
        if lev is None:
            notes.append("%s: no daily sigma for the vol stop" % u)
            continue
        stop_pct = cfg["max_loss_roe"] / lev
        reasons = [
            "1h close %s is %.2f ATR %s the %d-bar VWAP" % (r["close"], abs(z), "above" if z > 0 else "below", cfg["vwap_bars"]),
            "market-wide 4h ATR %.3f%% vs median %.3f%% (%d markets): gate on" % (g_avg * 100, g_med * 100, g_n),
            "stop %.2f%% of price at %dx" % (stop_pct, lev),
        ]
        if r["sigma"]:
            reasons.append("daily sigma %.2f%%" % (r["sigma"] * 100))
        out.append({
            "asset": u,
            "direction": direction,
            "marginPct": round(cfg["margin_pct"], 2),
            "leverage": lev,
            "data": {"score": round(abs(z), 4), "direction": direction, "reasons": reasons},
        })
        side_count[direction] += 1

    # The reads take time, so the 20-minute window is checked again, once, after the whole batch. Past it
    # nothing is sent and the bar is still decided. Inside it every signal expires when the window does:
    # valid_for_seconds is the scan contract's relative TTL; default_signal_validity_seconds is only a fallback.
    age = time.time() - close_s
    late = not dry and age > _MAX_DELAY_S
    unsent = len(out) if late else 0
    if unsent:
        notes.append("past the %d minutes after the close, not sent: %s" % (
            _MAX_DELAY_S // 60, ", ".join("%s %s" % (s["asset"], s["direction"]) for s in out)))
        out = []
    for s in out:
        s["valid_for_seconds"] = _MAX_DELAY_S if dry else max(1, int(_MAX_DELAY_S - age))
        last_sig[s["asset"].upper()] = t1

    retry = [u for u in failed if u not in readings] if (on and not dry and not late) else []
    record = {
        "bar": t1,
        "done": not retry,
        "retry": retry,
        "gate": gate_mem,
        # A retry keeps the first pass's view, so a close after it is still seen at the next bar.
        "held": dict(held_prev) if retry_pass else {k.upper(): v for k, v in held.items()},
        "lastSig": last_sig,
        "closed": closed,
        "signals": [[s["asset"], s["direction"]] for s in out],
    }
    if retry_pass:
        record["signals"] = (last.get("signals") or []) + record["signals"]

    sizes = [r["n1"] for r in readings.values()]
    sizes4 = [r["n4"] for r in readings.values()]
    read_txt = ("%d/%d read%s" % (len(fresh), len(targets), ", %d earlier this bar" % len(pend) if pend else "")
                if targets else "no market reads")
    bars_txt = (" (1h bars %d-%d, 4h bars %d-%d, %.0fs)" % (min(sizes), max(sizes), min(sizes4), max(sizes4),
                                                         time.monotonic() - t0)) if sizes else ""
    head = "%s 1h close %s: gate %s, 4h ATR %.3f%% vs median %.3f%% (%d mkts); %s%s; held %d" % (
        "Dry run," if dry else "Decided", _hhmm(t1 + 3600000), "ON" if on else "off", g_avg * 100, g_med * 100,
        g_n, read_txt, bars_txt, len(held))
    print(f"{_TAG} {head}; signals {[(s['asset'], s['direction'], s['data']['score'], s['leverage']) for s in out]}"
          f"{'; ' + '; '.join(notes) if notes else ''}{'; retry ' + str(retry) if retry else ''}", file=sys.stderr)

    if dry and not out:
        # Validation only: one labelled signal so the live test checks the signal's shape. Never sent in a real run.
        u = ([x for x in cfg["universe"] if x in readings] or cfg["universe"])[0]
        r = readings.get(u) or {}
        lev = scoring.leverage_for(cfg["mode"], cfg["leverage"], cfg["max_loss_roe"], r.get("sigma"), _cap(cfg, u, r)) or 1
        z = r.get("z")
        side = "SHORT" if (z or 0) > 0 else "LONG"
        out = [{
            "asset": u,
            "direction": side,
            "marginPct": round(cfg["margin_pct"], 2),
            "leverage": lev,
            "valid_for_seconds": _MAX_DELAY_S,
            "data": {"score": round(abs(z or 0.0), 4), "direction": side,
                     "reasons": ["dry-run shape check", "z %s" % ("n/a" if z is None else "%.2f" % z)]},
        }]
        _say(ctx, head + "; no setup now, one labelled shape-check signal")
    else:
        sig_txt = ", ".join("%s %s z=%+.2f %dx" % (s["asset"], s["direction"], s["data"]["score"] if s["direction"] == "SHORT" else -s["data"]["score"], s["leverage"]) for s in out)
        if out:
            tail = "; signals: " + sig_txt
        elif unsent:
            tail = "; %d signal%s past the %d minutes after the close: not sent" % (
                unsent, "" if unsent == 1 else "s", _MAX_DELAY_S // 60)
        else:
            tail = "; no signal"
        _say(ctx, head + tail)

    if ctx.state is not None:
        try:
            ctx.state.append(record)
        except Exception as exc:
            print(f"{_TAG} WARNING: state append failed: {exc!r}", file=sys.stderr)
    return out
