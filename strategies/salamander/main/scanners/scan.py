"""SALAMANDER — supervised scanner (Runtime 3.0 port of the v2 Salamander pullback producer).

Multi-asset, basket-gated (BTC/ETH/SOL by default). Per tick it:
  - reads account state + held positions (dual-DEX equity via max(), never sum()),
  - reads the 4h leaderboard ONCE (it is not per-coin; 1.2.x re-read it for every
    candidate). An unreadable board HOLDS the tick and is logged as an OUTAGE
    (`gate: board_unreadable`), not reported as "no pullback": the market said
    nothing, the read did,
  - iterates the basket universe (XYZ banned; held + recently-signaled filtered
    BEFORE the per-asset MCP fetch, as in v2 main()),
  - for each candidate fetches 1h+4h candles, takes the smart-money lean off the
    board rows and scores a pullback thesis via the pure `scoring.build_thesis`
    (4h-trend non-neutral, pullback in the 3-7% band, and SM-direction agreement
    are ALL HARD GATES; the midpoint and strong-SM bonuses are score contributors),
  - emits the SINGLE highest-scoring candidate at/above `minScore` (v2 main()
    emitted only `best`), sized by a flat margin PERCENT + clamped leverage.

Read-only + single-pass — emits a `marginPct` intent (PERCENT) plus `leverage`;
the runtime sizes the dollars, owns cooldowns/risk gates, and trails the DSL exit.
No daemon, no push_signal, no create_position.

FIDELITY NOTES vs the v2 producer (salamander-producer.py VERSION 1.0.1; the file
header label is "v1.0.0" and SKILL.md is v1.0.0 — the VERSION constant 1.0.1 is
cited as authoritative):
  - v2 sized margin as marginPct=0.20 (a FRACTION) * account_value -> marginUsd.
    This port emits a `marginPct` PERCENT (default 40 since 1.3.0; v2 and 1.x
    shipped 20) and the runtime sizes (marginPct/100)*withdrawable. The defensive
    "<1.0 means a pasted fraction, x100" guard converts a config that still
    carries a fraction (0.40 -> 40). Flat sizing (no conviction tiers) is
    preserved verbatim.
  - v2 leverage = min(config.leverage(5), MAX_LEVERAGE(5)). Preserved: clamp the
    input leverage to the `maxLeverage` input, default 5 (_MAX_LEVERAGE), which a
    variant can raise.
  - v2 emitted exactly one signal (best, highest score). Preserved: scan() emits
    <= 1 signal/tick.
  - v2 recent-signals JSON cache (RECENT_SIGNAL_TTL_SEC=240) -> ctx.state dedup
    map (same TTL + 4x-TTL prune semantics).
  - v2 smart-money lean (fetch_sm_direction) thresholds reproduced VERBATIM in
    _sm_direction (long_ratio >= 50 -> LONG else SHORT; token compared UPPER;
    total<=0 -> NEUTRAL/50; not found -> (None, 0.0)). NOT bison's 58/42 band.
    1.3.0 split the board READ (_read_board, once per tick) from the per-coin
    lean (_sm_direction, pure on the rows); the math is unchanged.
  - v2 build_thesis short-circuited on data.get("success") False; the read-guard
    here treats success:false as "skip asset" (None), same effect.
  - v2's salamander_config.py docstring AND runtime.yaml description called
    Salamander a "single-asset BTC" trend follower; the producer (DEFAULT_UNIVERSE
    + per-asset universe loop in main()), config/salamander-config.json
    ("universe": ["BTC","ETH","SOL"]) and SKILL.md ("Universe: BTC, ETH, SOL") all
    define a 3-asset BTC/ETH/SOL PULLBACK basket. The producer/config/SKILL are
    source-of-truth — this port is a 3-asset basket pullback catcher. (Mismatch
    FLAGGED.) The v2 runtime.yaml's SALAMANDER_BTC_TREND signal_type, the BTC-only
    LLM decision_prompt, and the "is BTC trending?" description are stale-template
    residue and were NOT ported.
  - DSL: 1.0.0 ported the v2 runtime.yaml exit block verbatim (the producer
    docstring and the runtime.yaml disagreed on the clock cap and the first rung;
    runtime.yaml owned the DSL and won — FLAGGED then). 1.3.0 re-tuned it from the
    live record and the runtime.yaml is the only source now: the stop is 12% ROE
    (2.4% of price at 5x), no clock cuts, first lock +20% ROE keeping 40% of the
    high-water.
  - The v2 producer has NO order-lifecycle management (no cancel_order /
    has_resting_orders / stale-order purge), so nothing of that kind was dropped.
"""

import sys
import time

import scoring

def _sm_row_matches(row, token, target):
    """True if leaderboard row `row` is the market for `target`.

    `leaderboard_get_markets` returns BARE tickers (`NVDA`) plus a separate `dex`
    field, while our universe carries the qualified name (`xyz:NVDA`). A raw
    `token != target` compare therefore NEVER matches an xyz name, so every xyz
    instrument reads as "no smart-money data" and a hard SM gate blocks it
    permanently. Compare bare tickers, and require the dex to agree so a main-DEX
    name cannot cross-match its xyz twin (e.g. main `GOLD` vs `xyz:GOLD`)."""
    tok = str(token or "").upper()
    want = str(target or "").upper()
    if tok.split(":", 1)[-1] != want.split(":", 1)[-1]:
        return False
    row_xyz = (str((row or {}).get("dex", "")).strip().lower() == "xyz"
               or tok.startswith("XYZ:"))
    return row_xyz == want.startswith("XYZ:")



# v1.0.1 defaults (salamander-producer.py / salamander-config.json)
_UNIVERSE_DEFAULT = ["BTC", "ETH", "SOL"]
_DEFAULT_MIN_SCORE = 5            # v1 DEFAULT_MIN_SCORE / config.minScore
_DEFAULT_MARGIN_PCT = 40         # PERCENT; runtime.yaml ships 40 (1.3.0; v2 config.marginPct=0.20 fraction -> 20%)
_DEFAULT_LEVERAGE = 5            # v1 DEFAULT_LEVERAGE / config.leverage
_MAX_LEVERAGE = 5               # v1 MAX_LEVERAGE; the default of the `maxLeverage` input (the clamp)
_DEFAULT_RECENT_TTL = 240        # v1 RECENT_SIGNAL_TTL_SEC — race-window dedup


def _dex_for(asset):
    """XYZ (HIP-3) assets must pass dex='xyz'; main-DEX assets pass ''.
    Salamander's basket is liquid crypto majors, so this only ever returns '' in
    practice (XYZ is also banned at scan level below)."""
    return "xyz" if asset.lower().startswith("xyz:") else ""


def _get_account(ctx):
    """(account_value, [position_dicts]) from strategy_get_clearinghouse_state.

    READ-GUARDED. Dual-DEX equity collapse: account_value via max() across
    main/xyz (two views of ONE cross-margined wallet — summing double-counts the
    shared free balance -> 2x sizing). assetPositions are per-sub-DEX so they are
    enumerated across both sections. Ported verbatim from v2 cfg.get_positions,
    including the read-sanity guard (margin in use + empty positions -> skip tick)."""
    try:
        ch = ctx.senpi_mcp.call_tool("strategy_get_clearinghouse_state",
                                     {"strategy_wallet": ctx.wallet})
    except Exception as exc:  # noqa: BLE001 — a read error must not roll back the whole tick
        print(f"[salamander.scan] clearinghouse read failed: {exc!r}", file=sys.stderr)
        return 0.0, []
    if not ch:
        return 0.0, []
    data = ch.get("data", ch) if isinstance(ch, dict) else ch
    if not isinstance(data, dict):
        return 0.0, []

    positions, account_value = [], 0.0
    for section in ("main", "xyz"):
        s = data.get(section, {})
        if not isinstance(s, dict):
            continue
        ms = s.get("marginSummary", {})
        account_value = max(account_value, scoring._f(ms.get("accountValue", 0)))
        for ap in s.get("assetPositions", []):
            pos = ap.get("position", ap)
            szi = scoring._f(pos.get("szi", 0))
            if szi == 0:
                continue
            positions.append({"coin": pos.get("coin", ""),
                              "margin": scoring._f(pos.get("marginUsed", 0))})

    # read-sanity guard (funding/$0 glitch 2026-06, ported verbatim from v2): a
    # corrupt clearinghouse read can report margin/notional IN USE while returning
    # an EMPTY positions list; sizing or running the held-asset dedup off that
    # re-enters held names (pyramiding) and mis-sizes. Skip the tick.
    _use = 0.0
    for _sec in ("main", "xyz"):
        _s = data.get(_sec, {}) if isinstance(data, dict) else {}
        _ms = _s.get("marginSummary", {}) if isinstance(_s, dict) else {}
        _use = max(_use, scoring._f(_ms.get("totalMarginUsed", 0)),
                   abs(scoring._f(_ms.get("totalNtlPos", 0))))
    if _use > 1.0 and not positions:
        print("[salamander.scan] read-sanity guard: margin in use but empty positions — skipping tick",
              file=sys.stderr)
        return 0.0, []
    return account_value, positions


def _read_board(ctx):
    """The 4h leaderboard (`leaderboard_get_markets`) as a list of market rows, or
    None when it could not be read. READ-GUARDED. Read ONCE per tick: the board is
    not per-coin, and 1.2.x re-read it for every candidate (three identical reads
    a tick on the default basket). None is an OUTAGE — the caller holds the tick
    and logs it as one, never as "no pullback"."""
    try:
        raw = ctx.senpi_mcp.call_tool("leaderboard_get_markets", {})
    except Exception as exc:  # noqa: BLE001 — smart-money is the entry GATE; an unreadable board holds the tick
        print(f"[salamander.scan] leaderboard_get_markets read failed: {exc!r}", file=sys.stderr)
        return None
    if not raw or (isinstance(raw, dict) and raw.get("success") is False):
        return None
    markets = raw.get("data", raw) if isinstance(raw, dict) else raw
    if isinstance(markets, dict):
        markets = markets.get("markets", markets.get("leaderboard", markets))
    if isinstance(markets, dict):
        markets = markets.get("markets", [])
    if not isinstance(markets, list):
        return None
    return markets


def _sm_direction(markets, coin, min_traders=10):
    """Net smart-money lean for `coin` off the board rows from _read_board. Pure.
    Returns (direction, tilt_pct) or (None, 0.0).

    Ported VERBATIM from v2 fetch_sm_direction (NOT bison's 58/42 band):
      - token compared UPPER-cased against coin (assumed upper),
      - long_ratio = long_pct/(long+short)*100,
      - long_ratio >= 50 -> ("LONG", long_ratio), else ("SHORT", 100 - long_ratio),
      - total <= 0 -> ("NEUTRAL", 50.0); coin not found -> (None, 0.0)."""
    long_pct = 0.0
    short_pct = 0.0
    found = False
    side_n = {}                                    # per-side headcount of the 4h leaders
    for m in markets:
        if not isinstance(m, dict):
            continue
        token = str(m.get("token", m.get("coin", m.get("asset", "")))).upper()
        if not _sm_row_matches(m, token, coin):
            continue
        found = True
        d = str(m.get("direction", "")).upper()
        side_n[d] = int(m.get("trader_count", 0) or 0)
        pct = scoring._f(m.get("pct_of_top_traders_gain", m.get("longPct", 0)))
        if d == "LONG":
            long_pct = pct
        elif d == "SHORT":
            short_pct = pct
    if not found:
        return None, 0.0
    total = long_pct + short_pct
    if total <= 0:
        return "NEUTRAL", 50.0
    long_ratio = (long_pct / total) * 100
    if side_n.get("LONG" if long_ratio >= 50 else "SHORT", 0) < min_traders:
        return None, 0.0   # the leading side is too thin (< minTraderCount of the 4h leaders) to call a lean
    if long_ratio >= 50:
        return "LONG", long_ratio
    return "SHORT", 100 - long_ratio


def _asset_data(ctx, coin):
    """{candles_1h, candles_4h} for `coin` or None. READ-GUARDED.
    Ported from v2 fetch_market_data (1h/4h, no funding, no order book)."""
    try:
        md = ctx.senpi_mcp.call_tool("market_get_asset_data", {
            "asset": coin,
            "candle_intervals": ["1h", "4h"],
            "include_funding": False,
            "include_order_book": False,
            "dex": _dex_for(coin),
        })
    except Exception as exc:  # noqa: BLE001
        print(f"[salamander.scan] market_get_asset_data({coin}) read failed: {exc!r}", file=sys.stderr)
        return None
    if not md:
        return None
    if isinstance(md, dict) and md.get("success") is False:
        return None
    d = md.get("data", md) if isinstance(md, dict) else md
    if not isinstance(d, dict):
        return None
    candles = d.get("candles", {}) or {}
    if not isinstance(candles, dict):
        return None
    return {"candles_1h": candles.get("1h", []) or [],
            "candles_4h": candles.get("4h", []) or []}


# ── ctx.state: recent-signal dedup (port of v1 recent-signals.json) ──

def _load_signaled(ctx):
    if ctx.state is None or len(ctx.state) == 0:
        return {}
    last = ctx.state.last() or {}
    sig = last.get("signaled", {})
    return dict(sig) if isinstance(sig, dict) else {}


def _prune_signaled(signaled, ttl, now):
    """Drop entries older than 4x TTL (verbatim from v2 _prune_recent_signals)."""
    cutoff = now - (ttl * 4)
    return {k: v for k, v in signaled.items() if v >= cutoff}


def _was_recently_signaled(signaled, coin, ttl, now):
    last = signaled.get(coin.upper())
    if last is None:
        return False
    return (now - last) < ttl


def scan(inputs, ctx):
    now = time.time()
    universe = [str(a).upper() for a in inputs.get("universe", _UNIVERSE_DEFAULT)]
    min_score = float(inputs.get("minScore", _DEFAULT_MIN_SCORE))
    min_traders = int(inputs.get("minTraderCount", 10))   # 4h-board headcount floor
    base_margin_pct = float(inputs.get("marginPct", _DEFAULT_MARGIN_PCT))   # PERCENT in (0,100]
    # defensive: a config that still stores margin as a FRACTION (e.g. 0.20) -> x100
    if 0 < base_margin_pct < 1.0:
        print(f"[salamander.scan] marginPct={base_margin_pct} looks like a v2 fraction; "
              f"converting to PERCENT ({base_margin_pct * 100})", file=sys.stderr)
        base_margin_pct *= 100
    lev_default = int(inputs.get("leverage", _DEFAULT_LEVERAGE))
    ttl = float(inputs.get("recentSignalTtlSeconds", _DEFAULT_RECENT_TTL))

    account_value, positions = _get_account(ctx)
    if account_value <= 0:
        return []
    held_assets = [p["coin"] for p in positions if p.get("coin")]
    held_set = {h.upper() for h in held_assets}

    signaled = _prune_signaled(_load_signaled(ctx), ttl, now)

    # ── the 4h board is read ONCE per tick (it is not per-coin). It is the SM gate
    #    for every candidate, so an unreadable board holds the whole tick — no
    #    candle reads, logged as an OUTAGE rather than as a quiet market. ──
    board = _read_board(ctx)

    # ── score every eligible basket candidate (XYZ banned; held + recently
    #    signaled filtered BEFORE the per-asset MCP fetch, as in v2 main()) ──
    candidates = []
    scanned = 0
    for coin in (universe if board is not None else []):
        if not coin or coin.lower().startswith("xyz:"):   # XYZ banned (liquid-crypto basket)
            continue
        cu = coin.upper()
        if cu in held_set:
            continue
        if _was_recently_signaled(signaled, coin, ttl, now):
            continue
        scanned += 1
        md = _asset_data(ctx, coin)
        if not md:
            continue
        sm = _sm_direction(board, cu, min_traders)
        th = scoring.build_thesis(coin, md["candles_1h"], md["candles_4h"], sm, inputs)
        if th and th["score"] >= min_score:
            candidates.append(th)

    out = []
    if board is None:
        result = {"ts": now, "scanned": scanned, "emitted": False, "gate": "board_unreadable",
                  "held": held_assets,
                  "note": "HOLD — 4h leaderboard unreadable (the smart-money gate has no data); retry next tick"}
        print(f"[salamander.scan] HOLD — 4h leaderboard unreadable (the smart-money gate has no data); "
              f"held={held_assets}", file=sys.stderr)
    elif not candidates:
        result = {"ts": now, "scanned": scanned, "emitted": False, "gate": "waiting",
                  "held": held_assets,
                  "note": f"WAITING — no pullback in trend with SM agreement (min score {min_score:.0f})"}
        print(f"[salamander.scan] WAITING — no pullback in trend with SM agreement "
              f"(min score {min_score:.0f}); scanned={scanned} held={held_assets}", file=sys.stderr)
    else:
        # v2 emitted exactly the single best (highest score).
        candidates.sort(key=lambda x: x["score"], reverse=True)
        best = candidates[0]

        # flat margin PERCENT (v2 had no conviction tiers); leverage clamped to the cap = the
        # `maxLeverage` input, default _MAX_LEVERAGE (missing, not a number or below 1 -> the
        # default), so a simulation variant can raise it along with `leverage`.
        margin_pct = base_margin_pct
        max_lev = scoring._f(inputs.get("maxLeverage"), _MAX_LEVERAGE)
        max_lev = int(max_lev) if 1 <= max_lev < float("inf") else _MAX_LEVERAGE
        leverage = min(lev_default, max_lev)

        signaled[best["coin"].upper()] = now
        result = {"ts": now, "scanned": scanned, "emitted": True, "gate": "emit",
                  "coin": best["coin"], "direction": best["direction"],
                  "score": best["score"], "leverage": leverage,
                  "marginPct": round(margin_pct, 4), "held": held_assets,
                  "reasons": best["reasons"]}
        print(f"[salamander.scan] EMIT {best['coin']} {best['direction']} score={best['score']} "
              f"{leverage}x marginPct={margin_pct:.2f}% | {best['reasons'][:6]}", file=sys.stderr)
        out = [{
            "asset": best["coin"],
            "direction": best["direction"],
            "marginPct": margin_pct,          # PERCENT in (0,100] — runtime sizes the dollars
            "leverage": leverage,             # clamped to maxLeverage (default 5); runtime applies it
            "data": {
                "score": best["score"],
                "leverage": leverage,
                "direction": best["direction"],
                "reasons": best["reasons"],
                "trend4h": best["trend_4h"],
                "pullbackPct": best["pullback_pct"],
                "smDirection": best["sm_direction"] or "NEUTRAL",
                "smTiltPct": best["sm_tilt_pct"],
                "heldAssets": held_assets,
            },
        }]

    # ── persist dedup map + this tick's result every tick; bounded by
    #    state_history_max_count. Read back via ctx.state.recent(n). ──
    if ctx.state is not None:
        try:
            ctx.state.append({"signaled": signaled, "result": result})
        except Exception as exc:  # noqa: BLE001
            print(f"[salamander.scan] WARNING: state append failed; next tick may re-emit "
                  f"a suppressed signal: {exc!r}", file=sys.stderr)
    return out
