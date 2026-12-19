#!/usr/bin/env python3
"""Offline engine test — runs review.run() against a recorded MCP fixture (no network).

The fixture reproduces the core scenarios the skill must get right:
  - SOL long: price FELL after the exit → holding would have lost → the exit BEAT holding (and it was a
    real DSL exit: a SL_TRIGGERED ratchet record at tier 2).
  - ETH long: price ROSE after the exit → holding would have made more → the exit was WORSE.
  - BTC SHORT: price FELL after the exit → a short GAINS when price falls, so holding would have made
    more → WORSE. This guards the direction sign for a short.
  - HYPE: a big mover the book never held → a book-vs-market GAP.
  - fail-open: a missing source degrades a field, not the whole run.

    python3 -m pytest senpi-improve-trades/tests/   # or: python3 tests/test_review.py
"""
# Copyright 2026 Senpi (https://senpi.ai) — Apache-2.0
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "scripts"))

import review  # noqa: E402

FIXTURE = os.path.join(HERE, "fixtures", "review_fixture.json")
MIXED_FIXTURE = os.path.join(HERE, "fixtures", "review_mixed_status_fixture.json")
REGISTRY_DIR = os.path.join(HERE, "fixtures", "registry")   # holds installed_runtimes.json (kodiak)
KODIAK_WALLET = "0xKODIAK00000000000000000000000000000kdk"
# now just after the last fixture closeTime; a 30d window covers all three trades
NOW_MS = 1782800100000
WINDOW_DAYS = 30


def _run_with_registry(client, want_market=True, last_n=None):
    """Run the engine with the fixture registry dir pinned via SENPI_STATE_DIR (restored after)."""
    old = os.environ.get("SENPI_STATE_DIR")
    os.environ["SENPI_STATE_DIR"] = REGISTRY_DIR
    try:
        return review.run(client, window_days=WINDOW_DAYS, last_n=last_n,
                          want_market=want_market, now_ms=NOW_MS)
    finally:
        if old is None:
            os.environ.pop("SENPI_STATE_DIR", None)
        else:
            os.environ["SENPI_STATE_DIR"] = old


def _result(want_market=True, last_n=None):
    with open(FIXTURE) as f:
        client = review._FixtureClient(json.load(f))
    return _run_with_registry(client, want_market=want_market, last_n=last_n)


def _mixed_result(want_market=True, last_n=None):
    with open(MIXED_FIXTURE) as f:
        client = review._FixtureClient(json.load(f))
    return _run_with_registry(client, want_market=want_market, last_n=last_n)


def _by_asset(res):
    return {t["asset"]: t for t in res["trades"]}


def test_all_three_trades_collected_and_tagged_reconstructed():
    res = _result()
    assert res["meta"]["trade_count"] == 3
    assert all(t["source"] == "reconstructed" for t in res["trades"])   # source boundary tag


def test_if_held_and_since_exit_compute_for_a_long():
    """SOL long: exit 150, price now 130 → since_exit -13.33%; notional 3×150=450, long → if_held
    450×(130-150)/150 = -60. Holding would have LOST → the exit BEAT holding."""
    sol = _by_asset(_result())["SOL"]
    assert sol["price_since_exit_pct"] == -13.33
    assert sol["if_held_delta_usd"] == -60.0
    assert sol["exit_vs_hold"] == "exit_ahead"


def test_exit_worse_when_price_ran_after_a_long_exit():
    """ETH long: exit 2000, price now 2200 → +10%; notional 0.5×2000=1000, long → if_held +100.
    Holding would have made more → the exit was WORSE."""
    eth = _by_asset(_result())["ETH"]
    assert eth["price_since_exit_pct"] == 10.0
    assert eth["if_held_delta_usd"] == 100.0
    assert eth["exit_vs_hold"] == "held_higher"


def test_short_sign_is_direction_adjusted():
    """THE short-sign guard. BTC SHORT: exit 100000, price now 95000 → price fell 5%. A short GAINS when
    price falls, so the counterfactual FLIPS sign: notional 0.05×100000=5000, if_held = 5000×+0.05 =
    +250 (NOT -250). Holding would have made more → WORSE."""
    btc = _by_asset(_result())["BTC"]
    assert btc["direction"] == "short"
    assert btc["price_since_exit_pct"] == -5.0        # raw price move is down
    assert btc["if_held_delta_usd"] == 250.0          # but the SHORT counterfactual is POSITIVE
    assert btc["exit_vs_hold"] == "held_higher"


def test_a_closed_trade_reads_its_side_from_the_label_never_the_size_or_pnl():
    """The real discovery_get_trader_history row labels the side in `type` and carries an UNSIGNED at-close
    `szi`, positive on a closed short too. Only the label decides the side; an unlabelled row is unknown
    whatever it carries: a signed size, an unsigned size, PnL against the price move (this row's PnL and move
    disagree in sign, so an inference would call it a short), or a buy / sell side (on a closed row, possibly
    the closing fill). An unknown side gets no if-held dollar figure and no verdict."""
    assert review._direction({"szi": "0.05", "type": "Close Short"}) == "short"
    assert review._direction({"szi": "3.0", "type": "close LONG"}) == "long"
    for unlabelled in ({"szi": "-1"}, {"szi": "1"},
                       {"szi": "0", "entryPx": "100", "exitPx": "100.2", "realizedPnl": "-0.05"},
                       {"side": "sell"}):
        assert review._direction(unlabelled) is None, unlabelled
    assert review._if_held({"direction": None, "exit_px": 100.0, "size": 1.0}, 95.0) == (-5.0, None, "unknown")

def test_timing_summary_counts_beat_vs_worse():
    """PROCESS-framed aggregate: 1 exit beat holding (SOL), 2 were worse (ETH, BTC). Realized total 340;
    if_all_reclosed_now is the honest counterfactual aggregate (-60+100+250 = 290), CONTEXT not a
    projection."""
    ts = _result()["timing_summary"]
    assert ts["trade_count"] == 3
    assert ts["exits_ahead"] == 1
    assert ts["exits_held_higher"] == 2
    assert ts["exits_flat"] == 0
    assert ts["realized_pnl_total"] == 340.0
    assert ts["if_all_reclosed_now_total"] == 290.0


def test_no_forward_projection_fields_exist():
    """Guardrail 3 structural guard: the engine NEVER emits a $/week or forward-projection field. Only
    realized totals + engine counterfactuals are present."""
    ts = _result()["timing_summary"]
    keys = " ".join(ts.keys()).lower()
    for banned in ("per_week", "weekly", "projected", "forecast", "expected_gain", "per_day"):
        assert banned not in keys


def test_exit_reason_maps_sl_triggered_to_tier():
    """Authoritative exit attribution: SOL's SL_TRIGGERED ratchet record → terminal SL_TRIGGERED,
    tier_reached = currentTierIndex (2), high_water_roe (41.0). This tells the narrator WHICH DSL lever
    to tune."""
    sol = _by_asset(_result())["SOL"]
    er = sol["exit_reason"]
    assert er["terminal"] == "SL_TRIGGERED"
    assert er["tier_reached"] == 2
    assert er["high_water_roe"] == 41.0


def test_exit_reason_unknown_when_no_terminal_record():
    """Honest sourcing: BTC has no ratchet record → terminal UNKNOWN, never guessed. (ETH has an ACTIVE
    record, which is not a terminal exit for a closed trade → also UNKNOWN.)"""
    by = _by_asset(_result())
    assert by["BTC"]["exit_reason"]["terminal"] == "UNKNOWN"
    assert by["ETH"]["exit_reason"]["terminal"] == "UNKNOWN"


def test_book_vs_market_gap_surfaces_unheld_mover():
    """'What did I miss': HYPE is the biggest mover (+18% 4h) and the book never held it → it appears in
    gaps. SOL/ETH/BTC were held → NOT gaps. Dominant-direction dedup keeps ONE HYPE entry."""
    bvm = _result()["book_vs_market"]
    movers = {m["asset"]: m for m in bvm["top_movers"]}
    assert "HYPE" in movers and movers["HYPE"]["pct"] == 18.0     # dominant-direction entry, one per token
    gap_assets = {g["asset"] for g in bvm["gaps"]}
    assert "HYPE" in gap_assets
    assert "SOL" not in gap_assets and "ETH" not in gap_assets and "BTC" not in gap_assets
    assert bvm["window"] == "4h"


def test_book_vs_market_reads_the_live_envelope():
    """The live tool nests its payload under the same key: data.markets = {markets: [...], window, ...}.
    That envelope must yield the same movers, gaps and window as the bare payload the fixture records."""
    with open(FIXTURE) as f:
        recorded = json.load(f)
    recorded["leaderboard_get_markets"] = {"success": True, "data": {"markets": recorded["leaderboard_get_markets"]}}
    live = _run_with_registry(review._FixtureClient(recorded))["book_vs_market"]
    assert live["top_movers"] and live == _result()["book_vs_market"]


def test_participation_alignment_flags():
    """participation records whether the book was on the RIGHT side of a mover it held. ETH: held long,
    ETH moved +9% → aligned True. SOL: held long, SOL moved -8.5% → aligned False (wrong side)."""
    part = {p["asset"]: p for p in _result()["book_vs_market"]["participation"]}
    assert part["ETH"]["held"] is True and part["ETH"]["aligned"] is True
    assert part["SOL"]["held"] is True and part["SOL"]["aligned"] is False


def test_strategy_read_carries_mandate_and_dsl_lever():
    """Per-strategy read: mandate from the deployed runtime.yaml registry (kodiak), DSL ladder attached
    (the fix lever), realized PnL as evidence — 3 closed trades summing to 340."""
    strat = {s["label"]: s for s in _result()["strategies"]}["kodiak"]
    assert isinstance(strat["mandate"], str) and "KODIAK" in strat["mandate"]
    assert strat["dsl"]["hard_stop_roe_pct"] == -15.0      # the hard-stop lever
    assert strat["dsl"]["arm_at_roe_pct"] == 10            # the arm-at lever
    assert strat["closed_trade_count"] == 3
    assert strat["realized_pnl"] == 340.0


def test_open_book_unrealized_and_total_pnl():
    """WS1 total-ledger: kodiak holds an open SOL long (+$120 unrealized) → the strategy read carries
    unrealized_pnl + total_pnl (realized 340 + unrealized 120 = 460), and pnl_summary rolls up TOTAL with
    the current/closed realized split. A book riding an open winner is NOT judged on realized alone."""
    res = _result()
    strat = {s["label"]: s for s in res["strategies"]}["kodiak"]
    assert strat["realized_pnl"] == 340.0
    assert strat["unrealized_pnl"] == 120.0
    assert strat["total_pnl"] == 460.0
    assert strat["open_position_count"] == 1
    op = strat["open_positions"][0]
    assert op["asset"] == "SOL" and op["direction"] == "long"
    assert op["unrealized_pnl"] == 120.0 and op["return_on_equity_pct"] == 10.0
    ps = res["pnl_summary"]
    assert ps["realized"] == 340.0 and ps["unrealized"] == 120.0 and ps["total"] == 460.0
    assert ps["realized_by_book"] == {"current": 340.0, "closed": 0.0}


def test_open_book_unreadable_is_unknown_not_zero():
    """WS1 fail-open: when the clearinghouse can't be read, unrealized reads None (UNKNOWN) and total_pnl is
    None — NEVER a fabricated 0. Guards a realized-only headline from masquerading as total."""
    with open(FIXTURE) as f:
        raw = json.load(f)
    raw.pop("strategy_get_clearinghouse_state::0xkodiak00000000000000000000000000000kdk", None)
    old = os.environ.get("SENPI_STATE_DIR")
    os.environ["SENPI_STATE_DIR"] = REGISTRY_DIR
    try:
        res = review.run(review._FixtureClient(raw), window_days=WINDOW_DAYS, now_ms=NOW_MS)
    finally:
        if old is None:
            os.environ.pop("SENPI_STATE_DIR", None)
        else:
            os.environ["SENPI_STATE_DIR"] = old
    strat = {s["label"]: s for s in res["strategies"]}["kodiak"]
    assert strat["unrealized_pnl"] is None and strat["total_pnl"] is None   # UNKNOWN, not 0
    assert res["pnl_summary"]["unrealized"] is None and res["pnl_summary"]["total"] is None
    assert res["pnl_summary"]["realized"] == 340.0                          # realized still known


def test_pnl_summary_partial_coverage_is_flagged_floor_not_complete():
    """WS1 degraded-read honesty (Sarvesh review): when SOME current wallets read and some are UNKNOWN,
    unrealized/total sum only the readable ones — a FLOOR, not a complete total. The engine MUST flag that
    (`unrealized_partial`) with the coverage counts, so the narrator says 'at least $X (N of M readable)'
    and never presents a partial sum as complete. Same principle as all-fail→None and undetermined≠all-clear,
    for the PARTIALLY-known case."""
    strat_reads = [
        {"realized_pnl": 100.0, "unrealized_pnl": 500.0},   # wallet A: readable, +$500 open
        {"realized_pnl": 50.0, "unrealized_pnl": None},     # wallet B: read FAILED → UNKNOWN
    ]
    ps = review._pnl_summary(150.0, strat_reads)
    assert ps["unrealized"] == 500.0                         # only the readable wallet — a FLOOR
    assert ps["total"] == 650.0                              # 150 realized + 500 known unrealized (floor)
    assert ps["unrealized_partial"] is True                 # <-- flagged, not silent
    assert ps["unrealized_coverage"] == {"read": 1, "current_strategies": 2}


def test_pnl_summary_full_coverage_is_not_partial():
    """Control: every current wallet reads → unrealized_partial False (total is complete, not a floor)."""
    strat_reads = [{"realized_pnl": 100.0, "unrealized_pnl": 500.0},
                   {"realized_pnl": 50.0, "unrealized_pnl": -20.0}]
    ps = review._pnl_summary(150.0, strat_reads)
    assert ps["unrealized"] == 480.0 and ps["total"] == 630.0
    assert ps["unrealized_partial"] is False


def test_pnl_summary_all_unreadable_is_none_not_partial():
    """Control: 0 wallets readable is the all-UNKNOWN case (unrealized/total None), NOT a partial floor."""
    strat_reads = [{"realized_pnl": 100.0, "unrealized_pnl": None},
                   {"realized_pnl": 50.0, "unrealized_pnl": None}]
    ps = review._pnl_summary(150.0, strat_reads)
    assert ps["unrealized"] is None and ps["total"] is None
    assert ps["unrealized_partial"] is False                # None ≠ floor


def test_is_transient_classifies_retryable_vs_definitive():
    """Retry policy: transport blips + 5xx/429 retry; a definitive answer (4xx, {success:false}, JSON-RPC,
    tool error) does NOT — retrying a real 'no' just repeats it."""
    from mcp_client import MCPError
    assert review._is_transient(TimeoutError("timed out")) is True
    assert review._is_transient(ConnectionResetError()) is True
    assert review._is_transient(MCPError("strategy_get_clearinghouse_state HTTP 503")) is True
    assert review._is_transient(MCPError("x HTTP 429")) is True
    assert review._is_transient(MCPError("x HTTP 404")) is False
    assert review._is_transient(MCPError("tool failed: SERR001: no access")) is False
    assert review._is_transient(MCPError("JSON-RPC error -32601: method not found")) is False


def test_fetch_open_positions_retries_transient_then_succeeds():
    """A transient blip is retried; the second attempt's clean read is used — no fabricated None."""
    calls = {"n": 0}
    ok = {"main": {"assetPositions": [{"position": {"coin": "SOL", "szi": "1", "unrealizedPnl": "25.0"}}]}}

    class Flaky:
        def mcp_call(self, tool, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                raise TimeoutError("blip")
            return ok
    meta = {}
    unreal, positions = review.fetch_open_positions(Flaky(), "0xabc", meta)
    assert calls["n"] == 2                          # retried once
    assert unreal == 25.0 and len(positions) == 1
    assert not meta.get("warnings")                 # succeeded → no failure warning


def test_fetch_open_positions_does_not_retry_definitive_failure():
    """A definitive {success:false} is NOT retried (it's a real answer) → one call, unrealized UNKNOWN."""
    from mcp_client import MCPError
    calls = {"n": 0}

    class Denied:
        def mcp_call(self, tool, **kw):
            calls["n"] += 1
            raise MCPError("tool failed: SERR001: no access")
    meta = {}
    unreal, positions = review.fetch_open_positions(Denied(), "0xabc", meta)
    assert calls["n"] == 1                           # NOT retried
    assert unreal is None and positions == []        # UNKNOWN, never a fabricated 0
    assert meta["warnings"]                          # a warning was recorded


def test_last_n_caps_trade_count():
    """--last N keeps only the N most-recent closed trades (by close time). last_n=1 → only BTC (latest)."""
    res = _result(last_n=1)
    assert res["meta"]["trade_count"] == 1
    assert res["trades"][0]["asset"] == "BTC"             # the most recent close
    assert res["window"]["label"] == "last 1 closed trades"


def test_fails_open_when_market_source_missing():
    """want_market=False → no price pull: if_held is None, exits are 'unknown', book_vs_market is empty —
    but the run still returns valid JSON with the trades + realized PnL. A missing source degrades a
    field, not the whole review."""
    res = _result(want_market=False)
    assert res["meta"]["trade_count"] == 3                # trades still collected
    assert all(t["if_held_delta_usd"] is None for t in res["trades"])
    assert res["timing_summary"]["exits_unknown"] == 3
    assert res["book_vs_market"]["top_movers"] == []
    assert res["timing_summary"]["realized_pnl_total"] == 340.0   # realized PnL is source-independent


def test_fails_open_on_empty_everything():
    """No strategies at all → valid JSON + meta.degraded (points at the token scope), never a crash."""
    res = review.run(review._FixtureClient({}), window_days=WINDOW_DAYS, now_ms=NOW_MS)
    assert "trades" in res and res["trades"] == []
    assert res["meta"].get("degraded")


def test_fails_open_when_ratchet_source_missing():
    """No ratchet_stop_list data → exit_reason falls back to UNKNOWN for every trade, but the timing math
    (which only needs prices) still computes. Exit attribution degrades in isolation."""
    with open(FIXTURE) as f:
        raw = json.load(f)
    raw.pop("ratchet_stop_list::0xkodiak00000000000000000000000000000kdk", None)
    old = os.environ.get("SENPI_STATE_DIR")
    os.environ["SENPI_STATE_DIR"] = REGISTRY_DIR
    try:
        res = review.run(review._FixtureClient(raw), window_days=WINDOW_DAYS, now_ms=NOW_MS)
    finally:
        if old is None:
            os.environ.pop("SENPI_STATE_DIR", None)
        else:
            os.environ["SENPI_STATE_DIR"] = old
    assert all(t["exit_reason"]["terminal"] == "UNKNOWN" for t in res["trades"])
    # timing still works — SOL still beat holding
    assert {t["asset"]: t["exit_vs_hold"] for t in res["trades"]}["SOL"] == "exit_ahead"
    # WS3: telemetry down AND zero exits attributed → the telemetry-down case → status UNDETERMINED, not all-clear
    ta = res["telemetry_availability"]
    assert ta["status"] == "undetermined"
    assert ta["streams_computed"] is False
    assert ta["exit_attribution"]["attributed"] == 0


# ──────────────────────────────────────────────────────── current vs closed partition (the live-run fix)
# The mixed fixture: kodiak (ACTIVE) + grizzly (PAUSED) are the CURRENT book; a same-label kodiak (CLOSED)
# is a churned historical redeployment. Each has closed trades. The fix: closed strategies are HISTORY —
# their trades stay in trades[], but they NEVER get a per-strategy verdict and NEVER seed a "consolidate
# your N wallets" narrative out of what is really a redeployment.
CLOSED_WALLET = "0xKODIAKOLD00000000000000000000000000old"


def test_strategies_are_current_only():
    """strategies[] (the per-strategy VERDICT surface) contains ONLY the active/paused ones — the CLOSED
    kodiak redeployment is excluded. Two current strategies: kodiak (ACTIVE) + grizzly (PAUSED)."""
    res = _mixed_result()
    labels_status = {(s["label"], s["status"]) for s in res["strategies"]}
    assert labels_status == {("kodiak", "ACTIVE"), ("grizzly", "PAUSED")}
    wallets = {str(s["wallet"]).lower() for s in res["strategies"]}
    assert CLOSED_WALLET.lower() not in wallets       # the closed redeployment is NOT a live-book verdict


def test_closed_strategies_rollup_shape():
    """closed_strategies[] holds the CLOSED strategy as a minimal HISTORICAL rollup ONLY — exactly
    {label, wallet_short, status, trade_count, realized_pnl}. NO mandate/dsl/verdict/on_mandate fields
    (it's deregistered by design; never judged). Its 2 trades (BTC + DOGE) sum to 220."""
    res = _mixed_result()
    assert len(res["closed_strategies"]) == 1
    cs = res["closed_strategies"][0]
    assert cs["label"] == "kodiak" and cs["status"] == "CLOSED"
    assert cs["trade_count"] == 2                       # BTC + DOGE on the closed wallet
    assert cs["realized_pnl"] == 220.0                  # 200 + 20
    assert set(cs.keys()) == {"label", "wallet_short", "status", "trade_count", "realized_pnl"}
    # explicitly NO verdict/mandate leakage onto a closed strategy
    for banned in ("mandate", "dsl", "on_mandate_note", "verdict"):
        assert banned not in cs


def test_closed_strategy_trades_still_in_trades():
    """The closed strategy's trades STILL live in trades[] (the timing history is complete), attributed by
    label + status. BTC + DOGE (on the CLOSED kodiak) are present and tagged strategy_status CLOSED."""
    res = _mixed_result()
    by = {t["asset"]: t for t in res["trades"]}
    assert "BTC" in by and "DOGE" in by                 # closed-strategy trades kept in the timing set
    assert by["BTC"]["strategy_status"] == "CLOSED"
    assert by["DOGE"]["strategy_status"] == "CLOSED"
    assert by["DOGE"]["strategy_label"] == "kodiak"
    # current-book trades carry their live status
    assert by["SOL"]["strategy_status"] == "ACTIVE"
    assert by["ETH"]["strategy_status"] == "PAUSED"
    assert res["meta"]["trade_count"] == 4              # SOL + ETH + BTC + DOGE — all statuses in trades[]


def test_meta_current_and_closed_counts():
    """meta carries the split: 2 current (active+paused), 1 closed. strategy_count is still the total (3)."""
    meta = _mixed_result()["meta"]
    assert meta["current_strategy_count"] == 2
    assert meta["closed_strategy_count"] == 1
    assert meta["strategy_count"] == 3


def test_current_missing_mandate_is_not_a_bug():
    """A CURRENT strategy with no mandate on file (grizzly PAUSED — absent from the registry) → the note
    says look it up / check the registry and is explicitly NOT framed as a bug. (Guards Fix B's rule that
    an absent mandate on a live strategy is a lookup, on a closed one is silence.)"""
    strat = {s["label"]: s for s in _mixed_result()["strategies"]}
    griz = strat["grizzly"]
    assert griz["status"] == "PAUSED"
    assert griz["mandate"] is None
    note = griz["on_mandate_note"].lower()
    # framed as a lookup, NOT a defect: it explicitly disclaims "bug" and points at the registry
    assert "not a bug" in note
    assert "registry" in note or "look it up" in note


# ──────────────────────────────────────────── telemetry enrichment (event log ENRICHES discovery trades)
# The rule: onchain data → discovery (the trade list + all onchain facts); runtime events → telemetry.
# Telemetry fills each discovery trade's exit_reason and produces missed_signals[]; it NEVER reconstructs a
# trade or re-derives a price/PnL. Read offline via SENPI_EVENTS_FIXTURE keyed by runtime id (kodiak-main),
# so there is NO subprocess in tests.
EVENTS_FIXTURE = os.path.join(HERE, "fixtures", "events_fixture.json")


def _result_with_telemetry(want_market=True, last_n=None):
    """Run the engine with the registry dir AND the event-log fixture pinned (both restored after)."""
    old_ev = os.environ.get("SENPI_EVENTS_FIXTURE")
    os.environ["SENPI_EVENTS_FIXTURE"] = EVENTS_FIXTURE
    try:
        return _result(want_market=want_market, last_n=last_n)
    finally:
        if old_ev is None:
            os.environ.pop("SENPI_EVENTS_FIXTURE", None)
        else:
            os.environ["SENPI_EVENTS_FIXTURE"] = old_ev


def test_telemetry_dsl_closed_enriches_exit_reason_by_asset_time():
    """A discovery SOL trade + a matching telemetry `dsl.closed` (no order_id → matched by asset +
    close_time within ~2min): exit_reason.terminal == 'tier_breach', tier_index == 2, source ==
    'telemetry'. Telemetry writes exit_reason ONLY — the discovery px/pnl/direction are UNCHANGED."""
    sol = _by_asset(_result_with_telemetry())["SOL"]
    er = sol["exit_reason"]
    assert er["terminal"] == "tier_breach"          # native close_reason, not reconstructed
    assert er["tier_index"] == 2
    assert er["high_water_roe"] == 41.0
    assert er["source"] == "telemetry"
    assert sol["source"] == "telemetry"             # the trade row reflects telemetry enrichment
    # discovery still OWNS the onchain facts — telemetry did not touch them
    assert sol["entry_px"] == 120.0 and sol["exit_px"] == 150.0
    assert sol["realized_pnl"] == 90.0
    assert sol["direction"] == "long"
    assert sol["price_since_exit_pct"] == -13.33    # counterfactual math still discovery+market
    assert sol["if_held_delta_usd"] == -60.0


def test_telemetry_position_closed_matches_by_order_id():
    """ETH's `position.closed` carries senpi.order.id == the discovery closedOrderId (0xETH) → matched by
    the EXACT order-id lane (priority over asset+time). terminal 'max_retrace', source telemetry."""
    eth = _by_asset(_result_with_telemetry())["ETH"]
    assert eth["exit_reason"]["terminal"] == "max_retrace"
    assert eth["exit_reason"]["source"] == "telemetry"
    assert eth["exit_reason"]["high_water_roe"] == 5.2   # from senpi.position.roe


def test_telemetry_no_match_leaves_ratchet_or_unknown():
    """BTC has no telemetry exit event and no ratchet record → exit_reason stays honest UNKNOWN, never
    guessed. The discovery trade is untouched (still a short, pnl 200)."""
    btc = _by_asset(_result_with_telemetry())["BTC"]
    assert btc["exit_reason"]["terminal"] == "UNKNOWN"
    assert btc["source"] == "reconstructed"          # no telemetry enrichment for this row
    assert btc["direction"] == "short" and btc["realized_pnl"] == 200.0


def test_missed_signals_carry_rejected_and_blocked():
    """`missed_signals[]` = the telemetry-native 'what did I miss': signal.outcome with result
    rejected/blocked (accepted is EXCLUDED). HYPE rejected/no_slots + AVAX blocked/risk_gate present;
    the accepted SOL signal is NOT."""
    res = _result_with_telemetry()
    ms = {m["asset"]: m for m in res["missed_signals"]}
    assert "HYPE" in ms and ms["HYPE"]["result"] == "rejected"
    assert ms["HYPE"]["reason_code"] == "no_slots"
    assert ms["HYPE"]["direction"] == "long" and ms["HYPE"]["score"] == 12.5
    assert ms["HYPE"]["strategy_label"] == "kodiak"
    assert "AVAX" in ms and ms["AVAX"]["result"] == "blocked"
    assert ms["AVAX"]["reason_code"] == "risk_gate_max_drawdown"
    assert "SOL" not in ms                            # accepted signal is not a 'miss'
    assert res["meta"]["missed_signal_count"] == 2


def test_meta_telemetry_source_available_and_counts():
    """With telemetry present and landing on trades, meta.telemetry_source == 'available' and the
    exit_reason_source_counts split them: SOL + ETH telemetry, BTC unknown (no telemetry, no ratchet)."""
    meta = _result_with_telemetry()["meta"]
    assert meta["telemetry_source"] == "available"
    counts = meta["exit_reason_source_counts"]
    assert counts["telemetry"] == 2                  # SOL (dsl.closed) + ETH (position.closed)
    assert counts["unknown"] == 1                    # BTC — neither telemetry nor ratchet
    assert counts.get("ratchet", 0) == 0
    assert "_telemetry_warned" not in meta           # internal flag not leaked into the contract


def test_telemetry_unavailable_leaves_discovery_intact():
    """No event fixture (and no openclaw in tests) → telemetry FAILS OPEN: discovery trades intact,
    exit_reason falls back to ratchet/UNKNOWN, meta.telemetry_source == 'unavailable', missed_signals
    empty, NO crash. This is the older-build / closed-strategy-ring-gone path."""
    res = _result()                                  # base helper: no SENPI_EVENTS_FIXTURE
    assert res["meta"]["trade_count"] == 3           # discovery path fully intact
    assert res["meta"]["telemetry_source"] == "unavailable"
    assert res["missed_signals"] == []
    assert res["meta"]["missed_signal_count"] == 0
    by = _by_asset(res)
    # SOL still attributed by the ratchet SECONDARY fallback (SL_TRIGGERED), BTC honest UNKNOWN
    assert by["SOL"]["exit_reason"]["terminal"] == "SL_TRIGGERED"
    assert by["SOL"]["exit_reason"]["source"] == "ratchet"
    assert by["BTC"]["exit_reason"]["terminal"] == "UNKNOWN"
    # discovery facts untouched with zero telemetry
    assert by["SOL"]["realized_pnl"] == 90.0 and by["BTC"]["direction"] == "short"
    # WS3: telemetry down → the leak/blocked/fee streams are UNDETERMINED (not computed), never 'none'.
    ta = res["telemetry_availability"]
    assert ta["streams_computed"] is False
    assert ta["exit_attribution"]["attributed"] == 1     # SOL attributed via the ratchet fallback
    assert ta["status"] == "partial"


# ──────────────────────────────────── telemetry quick-action aggregations (reuse the fetched events/trades)
# All six telemetry quick actions read from aggregations computed off the SAME fetched events + trades[] —
# no re-fetch. These guard the four engine-side ones (dsl_close_reason_mix, blocked_summary, leaks,
# execution_quality) using the events fixture already in play.


def test_dsl_close_reason_mix_buckets_terminals_and_premature():
    """'Shaken out too early / how are my exits firing?' — dsl_close_reason_mix tallies trades by
    exit_reason.terminal OVERALL + by asset_class + by strategy_label, and flags the premature cohort.
    With telemetry: SOL tier_breach, ETH max_retrace (premature), BTC UNKNOWN → 1 premature exit."""
    res = _result_with_telemetry()
    mix = res["dsl_close_reason_mix"]
    assert mix["overall"]["trade_count"] == 3
    bt = mix["overall"]["by_terminal"]
    assert bt.get("tier_breach") == 1 and bt.get("max_retrace") == 1 and bt.get("UNKNOWN") == 1
    # ETH max_retrace is a premature terminal → exactly one premature exit
    assert mix["overall"]["premature_exits"] == 1
    # every bucket carries strategy_label as its key → per-strategy 'why is X losing' filter
    assert "kodiak" in mix["by_strategy"]
    assert mix["by_strategy"]["kodiak"]["by_terminal"].get("tier_breach") == 1
    assert "crypto" in mix["by_asset_class"]
    prem = {s["asset"] for s in mix["premature_exit_samples"]}
    assert "ETH" in prem


def test_a_take_profit_close_is_never_a_premature_exit():
    """A `take_profit` close is the strategy's take profit reaching its target, so it never joins the 'shaken
    out too early' cohort that points at the DSL tiers, even at a low tier with a small peak ROE. Negative
    control: the same tier and ROE under a premature terminal, or under tier_breach, stay premature."""
    tp = {"terminal": "take_profit", "tier_index": 0, "high_water_roe": 3.0}
    assert review._is_premature_exit(tp) is False
    assert review._is_premature_exit(dict(tp, terminal="max_retrace")) is True
    assert review._is_premature_exit(dict(tp, terminal="tier_breach")) is True
    mix = review._dsl_close_reason_mix([{"asset": "SOL", "exit_reason": tp}])
    assert mix["overall"]["premature_exits"] == 0 and mix["premature_exit_samples"] == []
    assert mix["overall"]["by_terminal"].get("take_profit") == 1


def test_premature_note_names_the_exchange_filled_take_profit():
    """A take-profit order that fills on the exchange closes as manual_close or closed_externally, and the
    exit record has no field that marks it, so the rule still counts a low-tier small-ROE one as premature.
    The note tells the reader which of those closes is likely the take profit."""
    fill = {"terminal": "manual_close", "tier_index": 0, "high_water_roe": 4.0}
    mix = review._dsl_close_reason_mix([{"asset": "SOL", "exit_reason": fill}])
    assert mix["overall"]["premature_exits"] == 1
    note = mix["premature_note"]
    assert "manual_close" in note and "closed_externally" in note and "take_profit_roe_pct" in note


def test_blocked_summary_tallies_reason_codes_by_strategy():
    """'What did my own limits block?' — blocked_summary tallies missed_signals by reason_code, overall +
    by strategy_label. HYPE/no_slots + AVAX/risk_gate_max_drawdown, both on kodiak."""
    res = _result_with_telemetry()
    bs = res["blocked_summary"]
    assert bs["total_blocked"] == 2
    assert bs["by_reason_code"].get("no_slots") == 1
    assert bs["by_reason_code"].get("risk_gate_max_drawdown") == 1
    assert bs["by_strategy"]["kodiak"].get("no_slots") == 1


def test_leaks_scan_failed_orders_protection_gaps_and_halts():
    """'Where am I leaking?' — leaks scans the SAME events for order.failed (reason), dsl.sl_sync_failed /
    dsl.handoff_failed (protection gaps), runtime.paused (risk halts). The fixture has one of each."""
    res = _result_with_telemetry()
    lk = res["leaks"]
    assert lk["order_failed"]["count"] == 1
    assert lk["order_failed"]["samples"][0]["reason"] == "insufficient_margin"
    assert lk["protection_gaps"]["count"] == 1
    assert lk["protection_gaps"]["samples"][0]["event"] == "dsl.sl_sync_failed"
    assert lk["risk_halts"]["count"] == 1
    assert lk["risk_halts"]["samples"][0]["reason"] == "max_drawdown_halt"
    assert res["meta"]["leak_counts"] == {"order_failed": 1, "protection_gaps": 1, "risk_halts": 1}


def test_execution_quality_maker_vs_taker_ratio():
    """'What am I paying in fees — maker vs taker?' — execution_quality tallies order.filled by
    senpi.order.execution_as_maker. Fixture: 2 maker (SOL entry, ETH exit) + 1 taker (SOL exit) → ratio
    2/3. The authoritative-fee ledger hook is documented, not called."""
    res = _result_with_telemetry()
    eq = res["execution_quality"]
    assert eq["maker_fills"] == 2
    assert eq["taker_fills"] == 1
    assert eq["maker_ratio"] == 0.6667
    assert "execution_get_closed_position_details" in eq["authoritative_fee_note"]


def test_aggregations_fail_open_when_telemetry_absent():
    """Fail-open: with NO event fixture (older build / closed ring), the leak + execution + blocked
    aggregations are empty/zeroed and dsl_close_reason_mix still tallies from the ratchet/UNKNOWN
    fallback — never a crash, valid structure throughout."""
    res = _result()                                  # no SENPI_EVENTS_FIXTURE
    assert res["leaks"]["order_failed"]["count"] == 0
    assert res["leaks"]["protection_gaps"]["count"] == 0
    assert res["leaks"]["risk_halts"]["count"] == 0
    assert res["execution_quality"]["maker_fills"] == 0
    assert res["execution_quality"]["maker_ratio"] is None
    assert res["blocked_summary"]["total_blocked"] == 0
    # dsl_close_reason_mix still runs off the ratchet/UNKNOWN fallback terminals
    mix = res["dsl_close_reason_mix"]
    assert mix["overall"]["trade_count"] == 3
    assert mix["overall"]["by_terminal"].get("SL_TRIGGERED") == 1   # SOL via ratchet fallback
    assert mix["overall"]["by_terminal"].get("UNKNOWN") == 2        # ETH (ACTIVE record) + BTC (no record)


# ──────────────────────────────────────────── resumable STEP subcommands (fast, standalone, state-shared)
# The engine also exposes the review as fast, resumable STEPS (timing → strategies → telemetry → market)
# over a shared state file, so a long review runs as short calls the agent narrates between (mirrors
# senpi-strategy-ops deploy.py) instead of one multi-minute call that trips the exec timeout. Each step is
# fail-open, idempotent, standalone (self-heals its prereqs), and prints only its own slice. A
# timing→strategies→telemetry sequence over a shared state must reproduce the SAME combined values as `all`.
import tempfile   # noqa: E402


def _fresh_client():
    with open(FIXTURE) as f:
        return review._FixtureClient(json.load(f))


def _with_env(fn, events=False):
    """Run fn() with the registry dir (and optionally the events fixture) pinned, all restored after."""
    old_sd = os.environ.get("SENPI_STATE_DIR")
    old_ev = os.environ.get("SENPI_EVENTS_FIXTURE")
    os.environ["SENPI_STATE_DIR"] = REGISTRY_DIR
    if events:
        os.environ["SENPI_EVENTS_FIXTURE"] = EVENTS_FIXTURE
    try:
        return fn()
    finally:
        for k, v in (("SENPI_STATE_DIR", old_sd), ("SENPI_EVENTS_FIXTURE", old_ev)):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_step_timing_slice_standalone():
    """`timing` prints ONLY its slice — trades (exit_reason UNKNOWN, telemetry not run yet) + timing_summary
    + window — and matches `all`'s timing_summary. Runs standalone (fresh state)."""
    sp = os.path.join(tempfile.mkdtemp(), "s.json")
    out = _with_env(lambda: review.step_timing(_fresh_client(), window_days=WINDOW_DAYS,
                                               want_market=True, state_path=sp, now_ms=NOW_MS))
    # ONLY the timing slice — saved wallets' closed trades are collected here, so their read rides it
    assert set(out) == {"window", "trades", "timing_summary", "external_wallets", "meta"}
    assert out["timing_summary"]["trade_count"] == 3
    assert out["timing_summary"]["exits_ahead"] == 1
    # exit_reason is the placeholder here — telemetry/ratchet has not run on the fast path
    assert all(t["exit_reason"]["terminal"] == "UNKNOWN" for t in out["trades"])
    # but the timing counterfactual (prices only) is already correct
    assert {t["asset"]: t["exit_vs_hold"] for t in out["trades"]}["SOL"] == "exit_ahead"
    all_ts = _result()["timing_summary"]
    assert out["timing_summary"] == all_ts               # timing slice == all's timing_summary


def test_step_strategies_slice_reads_state():
    """`strategies` (after `timing`) prints the per-strategy read + closed rollup + dsl_close_reason_mix,
    matching `all`. Reads the persisted state — no re-fetch needed."""
    sp = os.path.join(tempfile.mkdtemp(), "s.json")

    def _seq():
        review.step_timing(_fresh_client(), window_days=WINDOW_DAYS, want_market=True,
                           state_path=sp, now_ms=NOW_MS)
        return review.step_strategies(_fresh_client(), window_days=WINDOW_DAYS, want_market=True,
                                      state_path=sp, now_ms=NOW_MS)
    out = _with_env(_seq)
    assert set(out) == {"book", "strategies", "closed_strategies", "pnl_summary", "dsl_close_reason_mix", "meta"}
    strat = {s["label"]: s for s in out["strategies"]}["kodiak"]
    assert strat["dsl"]["hard_stop_roe_pct"] == -15.0    # mandate/DSL from the registry
    assert strat["realized_pnl"] == 340.0
    assert out["meta"]["current_strategy_count"] == 1
    assert out["strategies"] == _result()["strategies"]  # == all's per-strategy read


def test_step_market_slice_standalone():
    """`market` prints ONLY book_vs_market, matching `all` (self-heals the held set from state/refetch)."""
    sp = os.path.join(tempfile.mkdtemp(), "s.json")
    out = _with_env(lambda: review.step_market(_fresh_client(), window_days=WINDOW_DAYS,
                                              want_market=True, state_path=sp, now_ms=NOW_MS))
    assert set(out) == {"book_vs_market", "meta"}
    assert out["book_vs_market"] == _result()["book_vs_market"]
    gap_assets = {g["asset"] for g in out["book_vs_market"]["gaps"]}
    assert "HYPE" in gap_assets


def test_step_sequence_reproduces_all_combined():
    """THE core step contract: timing → strategies → telemetry over ONE shared state file reproduces the
    SAME combined values as `all` — including the fully telemetry-enriched trades, missed_signals, leaks,
    execution_quality, and the telemetry-REFRESHED dsl_close_reason_mix + meta rollup."""
    sp = os.path.join(tempfile.mkdtemp(), "s.json")

    def _seq():
        t = review.step_timing(_fresh_client(), window_days=WINDOW_DAYS, want_market=True,
                               state_path=sp, now_ms=NOW_MS)
        s = review.step_strategies(_fresh_client(), window_days=WINDOW_DAYS, want_market=True,
                                   state_path=sp, now_ms=NOW_MS)
        te = review.step_telemetry(_fresh_client(), window_days=WINDOW_DAYS, want_market=True,
                                   state_path=sp, now_ms=NOW_MS)
        m = review.step_market(_fresh_client(), window_days=WINDOW_DAYS, want_market=True,
                               state_path=sp, now_ms=NOW_MS)
        return t, s, te, m
    t, s, te, m = _with_env(_seq, events=True)

    old_ev = os.environ.get("SENPI_EVENTS_FIXTURE")
    os.environ["SENPI_EVENTS_FIXTURE"] = EVENTS_FIXTURE
    try:
        allr = _result()                                 # `all` with telemetry present
    finally:
        if old_ev is None:
            os.environ.pop("SENPI_EVENTS_FIXTURE", None)
        else:
            os.environ["SENPI_EVENTS_FIXTURE"] = old_ev

    assert te["trades"] == allr["trades"]                # trades fully enriched, byte-for-byte
    assert t["timing_summary"] == allr["timing_summary"]
    assert s["strategies"] == allr["strategies"]
    assert s["closed_strategies"] == allr["closed_strategies"]
    assert te["missed_signals"] == allr["missed_signals"]
    assert te["blocked_summary"] == allr["blocked_summary"]
    assert te["leaks"] == allr["leaks"]
    assert te["execution_quality"] == allr["execution_quality"]
    assert te["dsl_close_reason_mix"] == allr["dsl_close_reason_mix"]   # telemetry-refreshed mix
    assert m["book_vs_market"] == allr["book_vs_market"]
    assert s["pnl_summary"] == allr["pnl_summary"]                      # total-ledger rollup parity
    assert te["telemetry_availability"] == allr["telemetry_availability"]   # undetermined-signal parity
    # meta sub-fields each step owns line up with all
    assert te["meta"]["exit_reason_source_counts"] == allr["meta"]["exit_reason_source_counts"]
    assert te["meta"]["telemetry_source"] == allr["meta"]["telemetry_source"]
    assert s["meta"]["current_strategy_count"] == allr["meta"]["current_strategy_count"]


def test_step_telemetry_enriches_exit_reason_over_state():
    """`telemetry` fills the exit_reason the fast `timing` path left UNKNOWN: after timing→telemetry, SOL is
    tier_breach (telemetry) and ETH max_retrace (telemetry) — matching the composed run."""
    sp = os.path.join(tempfile.mkdtemp(), "s.json")

    def _seq():
        review.step_timing(_fresh_client(), window_days=WINDOW_DAYS, want_market=True,
                           state_path=sp, now_ms=NOW_MS)
        return review.step_telemetry(_fresh_client(), window_days=WINDOW_DAYS, want_market=True,
                                     state_path=sp, now_ms=NOW_MS)
    out = _with_env(_seq, events=True)
    by = {t["asset"]: t for t in out["trades"]}
    assert by["SOL"]["exit_reason"]["terminal"] == "tier_breach"
    assert by["SOL"]["exit_reason"]["source"] == "telemetry"
    assert by["ETH"]["exit_reason"]["terminal"] == "max_retrace"
    assert out["meta"]["telemetry_source"] == "available"
    assert out["meta"]["exit_reason_source_counts"]["telemetry"] == 2


def test_steps_self_heal_when_state_absent():
    """Every step works STANDALONE (no prior step): with a fresh state file each recomputes its prereqs.
    `strategies` and `telemetry` self-heal the trade fetch and still produce correct slices."""
    d = tempfile.mkdtemp()

    def _solo():
        s = review.step_strategies(_fresh_client(), window_days=WINDOW_DAYS, want_market=True,
                                   state_path=os.path.join(d, "a.json"), now_ms=NOW_MS)
        te = review.step_telemetry(_fresh_client(), window_days=WINDOW_DAYS, want_market=True,
                                   state_path=os.path.join(d, "b.json"), now_ms=NOW_MS)
        return s, te
    s, te = _with_env(_solo, events=True)
    assert {x["label"] for x in s["strategies"]} == {"kodiak"}
    assert s["strategies"][0]["realized_pnl"] == 340.0
    # telemetry self-healed the fetch, then enriched
    assert {t["asset"]: t["exit_reason"]["terminal"] for t in te["trades"]}["SOL"] == "tier_breach"


def test_step_fail_open_on_corrupt_state():
    """A corrupt/garbage state file never crashes a step — it fails open to a recompute. Guards the
    'never crash on a missing/corrupt state file' contract."""
    sp = os.path.join(tempfile.mkdtemp(), "corrupt.json")
    with open(sp, "w") as f:
        f.write("{ this is not::: valid json ][")
    out = _with_env(lambda: review.step_strategies(_fresh_client(), window_days=WINDOW_DAYS,
                                                   want_market=True, state_path=sp, now_ms=NOW_MS))
    assert len(out["strategies"]) == 1                   # recomputed, not crashed
    assert out["strategies"][0]["label"] == "kodiak"


def test_step_flags_window_last_nomarket_apply():
    """--last / --no-market apply per step. --last 1 → one trade in the timing slice; --no-market → prices
    null + empty book_vs_market."""
    d = tempfile.mkdtemp()

    def _run():
        t = review.step_timing(_fresh_client(), window_days=WINDOW_DAYS, last_n=1, want_market=True,
                               state_path=os.path.join(d, "l.json"), now_ms=NOW_MS)
        sp2 = os.path.join(d, "nm.json")
        tn = review.step_timing(_fresh_client(), window_days=WINDOW_DAYS, want_market=False,
                                state_path=sp2, now_ms=NOW_MS)
        mn = review.step_market(_fresh_client(), window_days=WINDOW_DAYS, want_market=False,
                                state_path=sp2, now_ms=NOW_MS)
        return t, tn, mn
    t, tn, mn = _with_env(_run)
    assert t["timing_summary"]["trade_count"] == 1 and t["window"]["label"] == "last 1 closed trades"
    assert all(x["price_now"] is None for x in tn["trades"])
    assert mn["book_vs_market"]["top_movers"] == []


def test_default_state_path_uses_tempdir_and_window_key():
    """The default state path lives under tempfile.gettempdir()/senpi-improve-trades and is KEYED by the
    window (and --last) so distinct reviews don't clobber each other. Never touches $HOME."""
    p = review._default_state_path(7, None)
    assert p.startswith(tempfile.gettempdir())
    assert os.path.join("senpi-improve-trades", "state-7d.json") in p
    assert review._default_state_path(30.0, 20).endswith("state-30d-last20.json")


# ── on-chain fill recovery (closed-strategy trap: discovery clears on close, HL fills persist) ──
def test_reconstruct_closed_from_fills_fifo_direction_pnl():
    base = 1784000000000
    fills = [
        {"coin": "HYPE", "dir": "Open Long",   "sz": "2",  "px": "100", "closedPnl": "0",   "fee": "0.1",  "time": base + 1000, "oid": 1},
        {"coin": "HYPE", "dir": "Open Long",   "sz": "1",  "px": "110", "closedPnl": "0",   "fee": "0.05", "time": base + 2000, "oid": 2},
        {"coin": "HYPE", "dir": "Close Long",  "sz": "2",  "px": "120", "closedPnl": "40",  "fee": "0.12", "time": base + 3000, "oid": 3},
        {"coin": "HYPE", "dir": "Close Long",  "sz": "1",  "px": "130", "closedPnl": "20",  "fee": "0.06", "time": base + 4000, "oid": 4},
        {"coin": "SOL",  "dir": "Open Short",  "sz": "10", "px": "200", "closedPnl": "0",   "fee": "0.2",  "time": base + 1500, "oid": 5},
        {"coin": "SOL",  "dir": "Close Short", "sz": "10", "px": "190", "closedPnl": "100", "fee": "0.19", "time": base + 9000, "oid": 6},
    ]
    tr = review._reconstruct_closed_from_fills(fills, None, None, None)
    assert len(tr) == 3
    by = {(t["asset"], t["exit_px"]): t for t in tr}
    # FIFO: first HYPE close (2) matches the 2@100 lot; the second (1) matches the 1@110 lot
    assert by[("HYPE", 120.0)]["entry_px"] == 100.0 and by[("HYPE", 120.0)]["direction"] == "long"
    assert by[("HYPE", 130.0)]["entry_px"] == 110.0
    assert by[("SOL", 190.0)]["direction"] == "short" and by[("SOL", 190.0)]["entry_px"] == 200.0
    assert round(sum(t["realized_pnl"] for t in tr), 2) == 160.0    # HL closedPnl — authoritative
    assert all(t["source"] == "onchain_fills" for t in tr)
    assert tr[0]["asset"] == "SOL"                                  # newest close first
    assert [t["asset"] for t in review._reconstruct_closed_from_fills(fills, base + 5000, None, None)] == ["SOL"]
    assert review._reconstruct_closed_from_fills(fills, None, None, 1)[0]["asset"] == "SOL"
    assert review._reconstruct_closed_from_fills(None, None, None, None) == []


def test_closed_strategy_falls_back_to_onchain_fills():
    """The bug this fixes: CLOSED strategy → discovery empty → recover REAL trades on-chain; never report
    'no trades', and realized PnL comes from HL closedPnl (the $0-after-close is a withdrawal, not a loss)."""
    w = "0xclosed00000000000000000000000000000closed"
    fills = [
        {"coin": "SMSN", "dir": "Open Long",  "sz": "1", "px": "180", "closedPnl": "0",  "time": 1784000001000, "oid": 11},
        {"coin": "SMSN", "dir": "Close Long", "sz": "1", "px": "188", "closedPnl": "8",  "time": 1784000002000, "oid": 12},
        {"coin": "SOL",  "dir": "Open Long",  "sz": "1", "px": "78",  "closedPnl": "0",  "time": 1784000003000, "oid": 13},
        {"coin": "SOL",  "dir": "Close Long", "sz": "1", "px": "77",  "closedPnl": "-1", "time": 1784000004000, "oid": 14},
    ]
    client = review._FixtureClient({
        f"discovery_get_trader_history::{w.lower()}": {"closedPositions": []},   # Senpi index cleared on close
        f"hl::userFills::{w.lower()}": fills,                                     # HL retains fills by address
    })
    meta = {}
    trades = review.fetch_closed_trades(client, w, None, None, None, meta)
    assert len(trades) == 2                                     # real trades recovered, not "zero"
    assert round(sum(t["realized_pnl"] for t in trades), 2) == 7.0
    assert meta.get("closed_trade_source") == "onchain_fills"
    assert w in meta.get("onchain_recovered_wallets", [])


def test_no_trades_when_both_sources_empty():
    """Empty discovery AND empty on-chain fills ⇒ genuinely no trades (a brand-new book) → []."""
    w = "0xbrandnew0000000000000000000000000000new"
    client = review._FixtureClient({
        f"discovery_get_trader_history::{w.lower()}": {"closedPositions": []},
        f"hl::userFills::{w.lower()}": [],
    })
    meta = {}
    assert review.fetch_closed_trades(client, w, None, None, None, meta) == []
    assert "closed_trade_source" not in meta


# ────────────────────────────── scope + fast-fail (the "telemetry unavailable" live-run fix) ──
# The failure: "improve my last 10 trades" fanned the event-log shell-out across a churned book of dozens of
# CLOSED runtimes. A closed runtime's on-disk ring is torn down, so each `openclaw senpi events` hung to its
# timeout; N hangs → the whole review reported "telemetry unavailable" (every exit_reason UNKNOWN) — even for
# the live strategies whose ring WAS readable. Fix: only current (active/paused) strategies are ever event-
# fetched, last_n is a GLOBAL bound, and repeated timeouts trip a breaker.
def _mixed_result_with_telemetry(last_n=None):
    """Mixed current/closed fixture WITH the event-log fixture pinned (both env vars restored after)."""
    old_ev = os.environ.get("SENPI_EVENTS_FIXTURE")
    os.environ["SENPI_EVENTS_FIXTURE"] = EVENTS_FIXTURE
    try:
        return _mixed_result(last_n=last_n)
    finally:
        if old_ev is None:
            os.environ.pop("SENPI_EVENTS_FIXTURE", None)
        else:
            os.environ["SENPI_EVENTS_FIXTURE"] = old_ev


def test_closed_strategy_is_never_event_fetched():
    """A CLOSED strategy's ring is gone — the engine must NEVER shell `openclaw senpi events` at it (that
    hang, fanned across a churned book, is what made a full review 'time out'). The mixed fixture has 3
    strategies (kodiak ACTIVE, grizzly PAUSED, kodiak CLOSED); only the 2 CURRENT ones are ever event-fetched
    — the closed redeployment is skipped, and its trades stay reconstructed (never telemetry-sourced)."""
    calls = []
    real = review._fetch_events
    def _spy(runtime_id, since_ms, meta):
        calls.append(runtime_id)
        return real(runtime_id, since_ms, meta)
    review._fetch_events = _spy
    try:
        res = _mixed_result_with_telemetry()
    finally:
        review._fetch_events = real
    assert len(calls) == 2                                   # only the 2 current strategies — never the closed one
    by = {t["asset"]: t for t in res["trades"]}
    assert by["BTC"]["source"] != "telemetry"                # closed-strategy trades: reconstructed, not enriched
    assert by["DOGE"]["source"] != "telemetry"


def test_last_n_is_global_not_per_strategy():
    """--last N is a GLOBAL bound across the whole book, not N-per-strategy. The mixed fixture has 4 trades
    across 2 wallets (current + closed); last_n=2 → the 2 most-recent overall (pre-fix: up to 2 per wallet =
    4). The two returned are exactly the two newest by close_time."""
    full = _mixed_result()
    assert full["meta"]["trade_count"] == 4
    top2 = [t["asset"] for t in full["trades"][:2]]         # the engine returns trades newest-first
    capped = _mixed_result(last_n=2)
    assert capped["meta"]["trade_count"] == 2                # GLOBAL cap — not 2 per wallet
    assert [t["asset"] for t in capped["trades"]] == top2


def test_event_timeout_fails_open_without_a_breaker():
    """A slow event fetch fails open for THAT strategy only (returns [] + a warning) — and there is NO
    count-based circuit breaker: the parallel fan-out gives each worker a private meta, so a cross-strategy
    timeout counter could never accumulate mid-fan-out (the real bound is the current-book-only guard, which
    never probes closed strategies). Guards against reintroducing the dead breaker Duncan flagged."""
    import subprocess as _sp
    old_ev = os.environ.pop("SENPI_EVENTS_FIXTURE", None)   # force the subprocess path, not the fixture
    def _raise_timeout(*a, **k):
        raise _sp.TimeoutExpired(cmd="openclaw", timeout=review.EVENTS_CALL_TIMEOUT_S)
    real_run = review._run_grouped
    review._run_grouped = _raise_timeout
    try:
        meta = {}
        assert review._fetch_events("rt-1", NOW_MS, meta) == []            # fail-open for this strategy
        assert any("timed out" in w for w in meta.get("warnings", []))     # a warning was recorded
        assert "_telemetry_dead" not in meta                               # ONE timeout is not terminal
        assert not hasattr(review, "EVENTS_TIMEOUT_BUDGET")                # the dead breaker constant is gone
    finally:
        review._run_grouped = real_run
        if old_ev is not None:
            os.environ["SENPI_EVENTS_FIXTURE"] = old_ev


def test_events_are_a_direct_gateway_call_reading_the_raw_answer():
    """`senpi.getEvents` with the numeric limit (10.x drops a string one) and the raw `{entries}` answer."""
    import subprocess as _sp
    seen = {}

    def _answer(cmd, timeout):
        seen.update(cmd=cmd, timeout=timeout)
        return _sp.CompletedProcess(cmd, 0, json.dumps({"entries": [{"name": "dsl.closed"}, "junk"], "address": "0x1"}), "")
    real_run = review._run_grouped
    review._run_grouped = _answer
    try:
        entries = review._fetch_events("rt-1", NOW_MS, {})
    finally:
        review._run_grouped = real_run
    assert entries == [{"name": "dsl.closed"}]
    assert seen["cmd"][:3] == ["senpi", "call", "senpi.getEvents"]
    assert seen["cmd"][seen["cmd"].index("--timeout") + 1] == str(review.EVENTS_RPC_MS)
    params = json.loads(seen["cmd"][-1])
    assert params["runtimeId"] == "rt-1" and params["limit"] == review.EVENTS_PULL and "since" in params


# ── a busy ring (2026-12-07): getEvents filters, THEN keeps the newest `limit` events, so 500
# mixed events covered ~2 days and the older closes were not in the pull → 18 of 100 exits read UNKNOWN.
# The fixture applies the runtime's filters, so these fail without the by-name read.
def _busy_events_fixture(tmp_path):
    """The kodiak ring plus EVENTS_PULL+1 signal.outcome events after its last close."""
    with open(EVENTS_FIXTURE) as f:
        ring = json.load(f)
    last = max(e["ts"] for e in ring["kodiak-main"])
    ring["kodiak-main"] += [{"name": "signal.outcome", "level": "info", "ts": last + 1 + i,
                             "attrs": {"senpi.outcome.result": "passed"}} for i in range(review.EVENTS_PULL + 1)]
    path = tmp_path / "busy_events.json"
    path.write_text(json.dumps(ring))
    return str(path)


def test_a_full_mixed_pull_holds_no_close_but_the_by_name_read_does(tmp_path, monkeypatch):
    monkeypatch.setenv("SENPI_EVENTS_FIXTURE", _busy_events_fixture(tmp_path))
    meta = {}
    mixed = review._fetch_events("kodiak-main", NOW_MS - WINDOW_DAYS * 86400000, meta)
    assert len(mixed) == review.EVENTS_PULL
    assert not [e for e in mixed if e["name"] in review._EXIT_EVENT_NAMES]      # the bug, as the runtime does it
    exits = review._exit_events("kodiak-main", NOW_MS - WINDOW_DAYS * 86400000, meta, mixed)
    assert {e["name"] for e in exits} >= set(review._EXIT_EVENT_NAMES)
    assert "warnings" not in meta


def test_a_busy_ring_still_labels_the_exits(tmp_path, monkeypatch):
    """Both paths that match exits: `all` (per-strategy collect) and the `telemetry` step (worker pool)."""
    monkeypatch.setenv("SENPI_EVENTS_FIXTURE", _busy_events_fixture(tmp_path))
    monkeypatch.setenv("SENPI_STATE_DIR", REGISTRY_DIR)
    sp = str(tmp_path / "s.json")
    review.step_timing(_fresh_client(), window_days=WINDOW_DAYS, want_market=True, state_path=sp, now_ms=NOW_MS)
    stepped = review.step_telemetry(_fresh_client(), window_days=WINDOW_DAYS, want_market=True,
                                    state_path=sp, now_ms=NOW_MS)
    for res in (_result(), stepped):
        by = {t["asset"]: t["exit_reason"] for t in res["trades"]}
        assert (by["SOL"]["terminal"], by["SOL"]["source"]) == ("tier_breach", "telemetry")   # dsl.closed
        assert (by["ETH"]["terminal"], by["ETH"]["source"]) == ("max_retrace", "telemetry")   # position.closed
        # the leak / blocked / fill counts came from the newest EVENTS_PULL only: a sample, said so
        assert res["meta"]["telemetry_source"] == "partial"
        assert any("leaks, blocked signals and fills count only" in w for w in res["meta"]["warnings"])
        assert "_telemetry_capped" not in res["meta"]


def test_a_short_pull_makes_no_by_name_read(monkeypatch):
    def _no_call(*a, **k):
        raise AssertionError("a short pull already holds every event since `since`")
    monkeypatch.setattr(review, "_fetch_events", _no_call)
    events = [{"name": "dsl.closed", "ts": NOW_MS}]
    assert review._exit_events("rt-1", NOW_MS, {}, events) is events


def test_the_by_name_read_is_one_get_events_call_per_exit_name(monkeypatch):
    import subprocess as _sp
    monkeypatch.delenv("SENPI_EVENTS_FIXTURE", raising=False)
    sent = []

    def _answer(cmd, timeout):
        sent.append(json.loads(cmd[-1]))
        return _sp.CompletedProcess(cmd, 0, json.dumps({"entries": []}), "")
    monkeypatch.setattr(review, "_run_grouped", _answer)
    review._exit_events("rt-1", NOW_MS, {}, [{"name": "signal.outcome"}] * review.EVENTS_PULL)
    assert [p.get("name") for p in sent] == list(review._EXIT_EVENT_NAMES)
    assert all(p["limit"] == review.EVENTS_PULL and "since" in p for p in sent)


def test_a_full_by_name_read_is_flagged(tmp_path, monkeypatch):
    ring = [{"name": "dsl.closed", "ts": NOW_MS - i, "attrs": {"senpi.asset": "BTC"}}
            for i in range(review.EVENTS_PULL + 1)]
    path = tmp_path / "closes.json"
    path.write_text(json.dumps({"rt-1": ring}))
    monkeypatch.setenv("SENPI_EVENTS_FIXTURE", str(path))
    meta = {}
    review._exit_events("rt-1", None, meta, review._fetch_events("rt-1", None, meta))
    assert any("dsl.closed hit the" in w for w in meta["warnings"])


def test_the_time_fallback_skips_another_closes_order_id():
    """Two ETH closes 60 s apart: trade B must not take trade A's position.closed (different order id)."""
    a = {"name": "position.closed", "ts": NOW_MS,
         "attrs": {"senpi.asset": "ETH", "senpi.order.id": "A", "senpi.position.close_reason": "max_retrace"}}
    by_oid, by_asset = review._index_exit_events([a])
    trade_b = {"asset": "ETH", "close_time": NOW_MS + 60_000, "closed_order_id": "B"}
    assert review._match_exit_event(trade_b, by_oid, by_asset) is None
    no_oid = {"asset": "ETH", "close_time": NOW_MS + 60_000, "closed_order_id": None}
    assert review._match_exit_event(no_oid, by_oid, by_asset) is a       # no id on the trade: time decides


def test_a_good_read_with_no_exit_match_still_computes_the_streams(tmp_path, monkeypatch):
    """The ring answered (one failed order, one close of ANOTHER ETH order) but no trade matched an exit:
    the leak stream is real, so it must not read as 'telemetry unavailable'."""
    ring = {"kodiak-main": [
        {"name": "order.failed", "ts": NOW_MS - 3_600_000, "attrs": {"senpi.asset": "BTC", "senpi.order.reason": "x"}},
        {"name": "position.closed", "ts": NOW_MS - 3_600_000,
         "attrs": {"senpi.asset": "ETH", "senpi.order.id": "not-a-trade", "senpi.position.close_reason": "x"}}]}
    path = tmp_path / "ring.json"
    path.write_text(json.dumps(ring))
    monkeypatch.setenv("SENPI_EVENTS_FIXTURE", str(path))
    res = _result()
    assert res["meta"]["exit_reason_source_counts"].get("telemetry", 0) == 0
    assert res["leaks"]["order_failed"]["count"] == 1
    assert res["meta"]["telemetry_source"] == "partial"
    assert res["telemetry_availability"]["streams_computed"] is True
    assert "_telemetry_read" not in res["meta"]


def test_only_an_entries_list_counts_as_a_good_read(monkeypatch):
    import subprocess as _sp
    monkeypatch.delenv("SENPI_EVENTS_FIXTURE", raising=False)
    for answer, good in (({"entries": []}, True), ({"ok": True}, False), ({"entries": "x"}, False)):
        monkeypatch.setattr(review, "_run_grouped",
                            lambda cmd, timeout, a=answer: _sp.CompletedProcess(cmd, 0, json.dumps(a), ""))
        meta = {}
        assert review._fetch_events("rt-1", NOW_MS, meta) == []
        assert meta.get("_telemetry_read", False) is good, answer
        assert bool(meta.get("warnings")) is not good, answer


def test_a_malformed_events_fixture_is_not_a_good_read(tmp_path, monkeypatch):
    path = tmp_path / "ring.json"
    for root, good in (({"rt-1": []}, True), ({}, True), ([], False), ({"rt-1": None}, False)):
        path.write_text(json.dumps(root))
        monkeypatch.setenv("SENPI_EVENTS_FIXTURE", str(path))
        meta = {}
        assert review._fetch_events("rt-1", NOW_MS, meta) == []
        assert meta.get("_telemetry_read", False) is good, root
        assert bool(meta.get("warnings")) is not good, root


def test_one_orderless_close_labels_one_trade():
    """Two ETH closes 60 s apart and ONE orderless dsl.closed at the first: only the nearer trade takes it, so
    the second keeps its exact ratchet match. An exact order-id claim beats a time claim."""
    dsl = {"name": "dsl.closed", "ts": NOW_MS, "attrs": {"senpi.asset": "ETH", "senpi.dsl.close_reason": "tier_breach"}}
    pos = {"name": "position.closed", "ts": NOW_MS + 30_000,
           "attrs": {"senpi.asset": "BTC", "senpi.order.id": "D", "senpi.position.close_reason": "max_retrace"}}
    by_oid, by_asset = review._index_exit_events([dsl, dict(dsl), pos])      # the same close read twice
    a = {"asset": "ETH", "close_time": NOW_MS + 5_000, "closed_order_id": "A"}
    b = {"asset": "ETH", "close_time": NOW_MS + 60_000, "closed_order_id": "B"}
    c = {"asset": "BTC", "close_time": NOW_MS + 30_000, "closed_order_id": None}
    d = {"asset": "BTC", "close_time": NOW_MS + 90_000, "closed_order_id": "D"}
    got = review._match_exit_events([b, a, c, d], by_oid, by_asset)
    assert [g is not None for g in got] == [False, True, False, True]
    assert got[1]["name"] == "dsl.closed" and got[3] is pos


def test_a_10x_unknown_method_on_stdout_stops_further_event_calls():
    import subprocess as _sp
    env = json.dumps({"ok": False, "error": {"type": "gateway_request_error", "message": "unknown method: senpi.getEvents"}})
    real_run = review._run_grouped
    review._run_grouped = lambda cmd, timeout: _sp.CompletedProcess(cmd, 1, env, "")
    meta = {}
    try:
        assert review._fetch_events("rt-1", NOW_MS, meta) == []
    finally:
        review._run_grouped = real_run
    assert meta.get("_telemetry_dead") is True


def test_an_event_read_timeout_kills_the_calls_whole_process_group(tmp_path):
    """On OpenClaw 10.x a timed-out `openclaw` left its worker running (it respawns detached). The
    event read runs the call in its own session and kills the whole group on timeout, so a child the
    call started does not outlive the read. Real processes: a sleeper that starts its own sleeper."""
    import subprocess as _sp
    import sys as _sys
    import time as _time
    pidf = tmp_path / "grandchild.pid"
    script = (f"import subprocess,time;p=subprocess.Popen(['sleep','60']);"
              f"open({str(pidf)!r},'w').write(str(p.pid));time.sleep(60)")
    t0 = _time.time()
    try:
        review._run_grouped([_sys.executable, "-c", script], 1.5)
        raise AssertionError("expected TimeoutExpired")
    except _sp.TimeoutExpired:
        pass
    assert _time.time() - t0 < 10
    gpid = int(pidf.read_text())
    deadline = _time.time() + 5
    def gone():
        st = _sp.run(["ps", "-o", "stat=", "-p", str(gpid)], capture_output=True, text=True).stdout.strip()
        return st == "" or st.startswith("Z")
    while not gone() and _time.time() < deadline:
        _time.sleep(0.1)
    assert gone(), "the event call's own child outlived the timeout"


def test_an_event_read_timeout_kills_a_sigterm_ignoring_member_when_the_leader_exits(tmp_path):
    """The leader exits on SIGTERM; its child ignores SIGTERM. The group SIGKILL must still follow."""
    import os as _os
    import subprocess as _sp
    import sys as _sys
    import time as _time
    pidf = tmp_path / "member.pid"
    leader = ("import subprocess,sys,time\n"
              "m=subprocess.Popen([sys.executable,'-c',"
              "'import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);time.sleep(60)'])\n"
              "open(sys.argv[1],'w').write(str(m.pid))\n"
              "time.sleep(60)\n")
    t0 = _time.time()
    try:
        review._run_grouped([_sys.executable, "-c", leader, str(pidf)], 1.5)
        raise AssertionError("expected TimeoutExpired")
    except _sp.TimeoutExpired:
        pass
    assert _time.time() - t0 < 6
    mpid = int(pidf.read_text())
    def gone():
        st = _sp.run(["ps", "-o", "stat=", "-p", str(mpid)], capture_output=True, text=True).stdout.strip()
        return st == "" or st.startswith("Z")
    deadline = _time.time() + 3
    while not gone() and _time.time() < deadline:
        _time.sleep(0.1)
    alive = not gone()
    if alive:
        _os.kill(mpid, 9)
    assert not alive, "a SIGTERM-ignoring group member outlived the event-read timeout"


def test_the_event_read_runs_one_process_with_stdin_closed():
    import sys as _sys
    p = review._run_grouped([_sys.executable, "-c",
                             "import os,sys;print(os.environ.get('OPENCLAW_NO_RESPAWN'),"
                             "os.getsid(0)==os.getpid(),sys.stdin.read()=='')"], 10)
    assert p.stdout.strip() == "1 True True"


# ─────────────────────── stdout context-cost slimming (the samurai-pro timeout fix) ───────────────
# review.py's stdout IS the model's context next turn. A 146-trade account dumped the full array (~29k
# tokens) into context → prefill blew the delivery timeout (samurai-pro >60s tail). The fix: stdout
# carries a top-N OUTLIER sample + counts; aggregates stay complete; the on-disk state keeps the full
# array; `--full` restores it.
def _big_result(n_trades=146, n_missed=40):
    def mk(i):
        return {"asset": f"A{i % 40}", "direction": "long" if i % 2 else "short",
                "realized_pnl": round((i - 73) * 3.14, 2), "if_held_delta_usd": round((73 - i) * 5.5, 2),
                "close_time": 1782500000000 + i * 60000, "exit_vs_hold": "held_higher",
                "price_since_exit_pct": round((i - 73) * 0.3, 2), "strategy_label": "lion",
                "strategy_wallet": f"0xwallet{i:036x}", "margin_used": 250.0, "leverage": 5,
                "mandate": "Long winners, short laggards — a deliberately verbose per-trade field.",
                "exit_reason": {"terminal": "SL_TRIGGERED", "tier_reached": 2, "high_water_roe": 41.0}}
    return {"trades": [mk(i) for i in range(n_trades)],
            "timing_summary": {"trade_count": n_trades, "exits_ahead": 124},
            "pnl_summary": {"total": 468.44, "realized": -239.44},
            "missed_signals": [{"asset": f"M{i}", "reason_code": "no_slots"} for i in range(n_missed)],
            "meta": {"trade_count": n_trades}}


def test_stdout_slim_samples_trades_and_keeps_aggregates():
    """STDOUT carries a top-N outlier SAMPLE (not the 146-row array that blew the delivery timeout); every
    aggregate stays intact; the payload shrinks >85%."""
    big = _big_result()
    slim = review._slim_for_context(big, full=False)
    assert len(slim["trades"]) == review.STDOUT_TRADES_SAMPLE                  # sampled, not all 146
    assert slim["trades_sample"]["total"] == 146                              # true count preserved
    assert slim["timing_summary"]["exits_ahead"] == 124                       # aggregate untouched
    assert slim["pnl_summary"]["total"] == 468.44
    assert len(slim["missed_signals"]) == review.STDOUT_MISSED_SAMPLE
    keys = set(slim["trades"][0].keys())                                      # per-trade fields trimmed
    assert "realized_pnl" in keys and "exit_reason" in keys
    assert not ({"strategy_wallet", "mandate", "margin_used"} & keys)         # verbose internals dropped
    assert len(json.dumps(slim)) < 0.15 * len(json.dumps(big))               # the whole point


def test_stdout_slim_samples_the_outliers():
    """The sample is the biggest-realized + biggest-hold-to-now moves — the trades a coach actually cites."""
    big = _big_result()
    slim = review._slim_for_context(big, full=False)
    biggest = max(big["trades"], key=lambda t: abs(t["realized_pnl"]))
    assert any(t["realized_pnl"] == biggest["realized_pnl"] for t in slim["trades"])


def test_stdout_slim_full_flag_restores_everything():
    big = _big_result()
    assert review._slim_for_context(big, full=True) is big                    # unchanged, complete


def test_stdout_slim_small_book_not_falsely_sampled():
    """A small book (<= sample size) is field-trimmed but NOT flagged as a 'sample' — nothing hidden, so
    the narrator must not imply trades were dropped."""
    small = {"trades": [{"asset": "BTC", "realized_pnl": 10.0, "strategy_wallet": "0xabc"}],
             "meta": {"trade_count": 1}}
    slim = review._slim_for_context(small, full=False)
    assert len(slim["trades"]) == 1
    assert "strategy_wallet" not in slim["trades"][0]                         # still field-trimmed
    assert "trades_sample" not in slim                                        # NOT flagged as truncated


# ──────────────────────────────────────────── the strategy LABEL (strategyName, MCP #190)
def test_label_prefers_the_strategys_own_name_over_the_package_id():
    """`strategyName` is the strategy's OWN name; `tradingStrategyName` is the PACKAGE id the backend
    reads off `strategyMetadata.skillName`. Labelling by the package id is what renders the long and
    short sleeves of one strategy as an ambiguous "cougar ×2"."""
    assert review._strategy_label(
        {"strategyName": "cougar-long", "tradingStrategyName": "cougar"}) == "cougar-long"


def test_a_present_but_empty_label_falls_through_to_the_package_id():
    """`strategyName` is nullable BY MECHANISM — `strategy_create` has no name input and it is optional
    on `strategy_create_custom_strategy` — and the MCP now selects it, so the key is present on EVERY
    row. Silence at that leg must not answer for the legs behind it."""
    for empty in (None, "", "  "):
        assert review._strategy_label(
            {"strategyName": empty, "tradingStrategyName": "kodiak"}) == "kodiak", repr(empty)
    assert review._strategy_label({}) == "strategy"


COUGAR_LONG = "0xCOUGARLONG000000000000000000000000000lng"
COUGAR_SHORT = "0xCOUGARSHORT00000000000000000000000000sht"

_SLEEVE_YAML = """name: {name}
group: cougar
description: >
  {desc}
exit:
  dsl_preset:
    phase1: {{hard_stop_roe_pct: -14}}
    phase2: {{arm_at_roe_pct: 8, tiers: [{{trigger_pct: 12, lock_hw_pct: 6}}]}}
"""


def _two_sleeve_fixture():
    """ONE package deployed as TWO sleeves, as the backend really returns it: a distinct `strategyName`
    per sleeve, the SAME `tradingStrategyName` (it is the package id), the `strategyMetadata.skillName`
    stamp it is derived from, and a DIFFERENT mandate per sleeve. Both sleeves close trades."""
    with open(FIXTURE) as f:
        base = json.load(f)
    hist = base["discovery_get_trader_history::0xkodiak00000000000000000000000000000kdk"]["closedPositions"]
    ch = base["strategy_get_clearinghouse_state::0xkodiak00000000000000000000000000000kdk"]
    fx = {k: v for k, v in base.items() if k.startswith(("market_get_asset_data::", "leaderboard_"))}
    fx["strategy_list"] = {"strategies": [
        {"strategyName": "cougar-long", "tradingStrategyName": "cougar",
         "strategyMetadata": {"skillName": "cougar", "skillVersion": "1.0.0"},
         "id": "strat-cougar-long", "strategyWalletAddress": COUGAR_LONG, "status": "ACTIVE"},
        {"strategyName": "cougar-short", "tradingStrategyName": "cougar",
         "strategyMetadata": {"skillName": "cougar", "skillVersion": "1.0.0"},
         "id": "strat-cougar-short", "strategyWalletAddress": COUGAR_SHORT, "status": "ACTIVE"}]}
    # long sleeve closes SOL+ETH, short sleeve closes BTC → both buckets non-empty, different terminals
    fx[f"discovery_get_trader_history::{COUGAR_LONG.lower()}"] = {"closedPositions": hist[:2]}
    fx[f"discovery_get_trader_history::{COUGAR_SHORT.lower()}"] = {"closedPositions": hist[2:]}
    # the MCP's real envelope; each row's life spans its own trade (created after the open, updated at the close)
    sol = dict(base["ratchet_stop_list::0xkodiak00000000000000000000000000000kdk"]["data"]["positions"][0],
               strategyId="strat-cougar-long", strategyWalletAddress=COUGAR_LONG.lower())
    btc = dict(sol, id="dsl-cougar-btc", strategyId="strat-cougar-short", strategyWalletAddress=COUGAR_SHORT.lower(),
               asset="BTC", direction="SHORT", entryPrice=104000.0, size=0.05, leverage=3, currentTierIndex=0,
               highWaterRoe=5.0, activeSLOrderId="910000000003", createdAt="2026-06-28T12:34:20.000000Z",
               updatedAt="2026-06-30T06:13:22.000000Z", lastEvaluatedAt="2026-06-30T06:13:22.000000Z")
    fx[f"ratchet_stop_list::{COUGAR_LONG.lower()}"] = {"success": True, "data": {"positions": [sol], "count": 1}}
    fx[f"ratchet_stop_list::{COUGAR_SHORT.lower()}"] = {"success": True, "data": {"positions": [btc], "count": 1}}
    fx[f"strategy_get_clearinghouse_state::{COUGAR_LONG.lower()}"] = ch
    fx[f"strategy_get_clearinghouse_state::{COUGAR_SHORT.lower()}"] = ch
    return fx


def _two_sleeve_registry():
    """A registry dir where BOTH sleeve wallets carry `group: cougar` — the runtime.yaml's own key, the
    authoritative "these are one strategy" field."""
    import tempfile
    d = tempfile.mkdtemp()
    doc = {"version": 1, "runtimes": [
        {"id": "cougar-long", "wallet": COUGAR_LONG,
         "runtimeYamlContent": _SLEEVE_YAML.format(name="cougar-long", desc="Long book of the pair.")},
        {"id": "cougar-short", "wallet": COUGAR_SHORT,
         "runtimeYamlContent": _SLEEVE_YAML.format(name="cougar-short", desc="Short book of the pair.")}]}
    with open(os.path.join(d, "installed_runtimes.json"), "w") as f:
        json.dump(doc, f)
    return d


def _run_two_sleeves():
    old = os.environ.get("SENPI_STATE_DIR")
    os.environ["SENPI_STATE_DIR"] = _two_sleeve_registry()
    try:
        return review.run(review._FixtureClient(_two_sleeve_fixture()), window_days=WINDOW_DAYS,
                          want_market=False, now_ms=NOW_MS)
    finally:
        if old is None:
            os.environ.pop("SENPI_STATE_DIR", None)
        else:
            os.environ["SENPI_STATE_DIR"] = old


def test_sleeves_of_one_package_bucket_apart_in_by_strategy():
    """THE behavioural change. `dsl_close_reason_mix.by_strategy` is keyed by label and routes a fix at a
    DSL preset — and the DSL ladder is PER INSTANCE, so a merged long+short bucket pointed one "fix" at
    two different ladders. Labelled by the package id both sleeves landed in a single `cougar` bucket."""
    res = _run_two_sleeves()
    mix = res["dsl_close_reason_mix"]
    assert set(mix["by_strategy"]) == {"cougar-long", "cougar-short"}
    assert mix["by_strategy"]["cougar-long"]["trade_count"] == 2
    assert mix["by_strategy"]["cougar-short"]["trade_count"] == 1
    assert mix["overall"]["trade_count"] == 3          # the split does not lose or duplicate a trade
    assert {t["strategy_label"] for t in res["trades"]} == {"cougar-long", "cougar-short"}


def test_sleeve_rows_carry_the_attribution_that_proves_they_are_one_strategy():
    """Naming the sleeves apart REMOVED the accidental detector behind "never merge two ACTIVE same-label
    wallets": they no longer share a label, and they never shared a mandate. `group` (the runtime.yaml key)
    and `skill_name` (the attribution stamp) are the only fields that say these two rows are one book —
    without them on the row the rule is unactionable and closing the losing sleeve looks reasonable."""
    res = _run_two_sleeves()
    rows = {s["label"]: s for s in res["strategies"]}
    assert set(rows) == {"cougar-long", "cougar-short"}
    assert [rows[k]["group"] for k in rows] == ["cougar", "cougar"]
    assert [rows[k]["skill_name"] for k in rows] == ["cougar", "cougar"]
    # nothing ELSE on the row links them — this is why the two fields have to be there
    assert rows["cougar-long"]["mandate"] != rows["cougar-short"]["mandate"]
    assert rows["cougar-long"]["wallet"] != rows["cougar-short"]["wallet"]


def test_the_shared_group_survives_an_unreadable_registry():
    """`group` comes from the runtime.yaml, so it is None exactly when the registry is unreadable — the
    degradation the rule already documents. `skill_name` is read from the strategy record itself, so it
    still proves the pairing on a host with no registry."""
    old = os.environ.get("SENPI_STATE_DIR")
    os.environ["SENPI_STATE_DIR"] = os.path.join(HERE, "fixtures", "no-such-registry")
    try:
        res = review.run(review._FixtureClient(_two_sleeve_fixture()), window_days=WINDOW_DAYS,
                         want_market=False, now_ms=NOW_MS)
    finally:
        if old is None:
            os.environ.pop("SENPI_STATE_DIR", None)
        else:
            os.environ["SENPI_STATE_DIR"] = old
    rows = {s["label"]: s for s in res["strategies"]}
    assert all(r["group"] is None for r in rows.values())          # registry gone → no group
    assert all(r["skill_name"] == "cougar" for r in rows.values())  # attribution still pairs them


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print(f"  ok {fn.__name__}")
    print(f"\n{len(fns)}/{len(fns)} passed")


# ── fees: the agent reported +$410.14 on a trade that netted +$310.23 ─────────────────────────────
# Three separate defects produced that, and only the third is the one that actually fired:
#   1. pnl_summary had no net at all, so the narrator had only a gross figure to lead with.
#   2. the on-chain path counted only the CLOSING fill's fee, dropping the open leg.
#   3. the PRIMARY (discovery) path carried no fee field whatsoever — and that is the path a
#      CURRENT strategy runs on, so the headline stayed gross no matter what else was fixed.
# NOT a defect: `fee` vs `builderFee`. HL's `fee` already INCLUDES the builder leg. Shown across two
# wallets on different builder legs, where subtracting the builder leg leaves the same exchange rate
# (4.32/1.44 bps) both times. Summing them overstates by the builder leg. Never a constant: read it
# from the fill.

def test_fee_is_inclusive_of_builder_and_counts_BOTH_legs():
    """`builderFee` is a breakdown of `fee`, never an addition — and a round trip pays on both legs."""
    fills = [{"coin": "AVAX", "dir": "Open Long", "px": "10.0", "sz": "100", "closedPnl": "0.0",
              "time": 1_000_000, "fee": "7.40", "builderFee": "3.50", "oid": 1},
             {"coin": "AVAX", "dir": "Close Long", "px": "11.0", "sz": "100", "closedPnl": "100.0",
              "time": 2_000_000, "fee": "7.40", "builderFee": "3.50", "oid": 2}]
    rows = review._reconstruct_closed_from_fills(fills, None, None, 50)
    fees = [r["fee"] for r in rows if r.get("fee") is not None]
    assert fees, "no trade row carried a fee"
    assert abs(fees[0] - 14.80) < 1e-6, (
        f"expected 7.40 open + 7.40 close = 14.80, got {fees[0]}. "
        "21.80 means builderFee was added (it is already inside fee); "
        "7.40 means the open leg was dropped.")


def test_the_PRIMARY_discovery_path_carries_fees():
    """The bug that actually fired. onmyoji-penguin is a CURRENT strategy, so the review ran on
    discovery — which had no fee field, so realized_net stayed None and the headline stayed gross."""
    class _C:
        def mcp_call(self, name, **kw):
            assert name == "discovery_get_trader_history"
            return {"closedPositions": [{
                "coin": "AVAX", "side": "long", "szi": 4713.68,
                "entryPx": 11.33099, "exitPx": 11.41791,
                "realizedPnl": 410.14, "totalFees": 99.92,
                "openTime": 1_790_706_133_000, "closeTime": 1_790_713_518_000,
                "leverage": {"value": 10}, "closedOrderId": "x1"}]}
    meta = {}
    trades = review.fetch_closed_trades(_C(), "0xaa9f", None, None, 50, meta)
    assert trades, "discovery returned no trades"
    t = trades[0]
    assert t["source"] == "discovery"
    assert t.get("fee") == 99.92, f"discovery row must carry totalFees, got {t.get('fee')!r}"
    # and it must reach the headline
    summ = review._pnl_summary(t["realized_pnl"], [{"realized_pnl": t["realized_pnl"],
                                                    "unrealized_pnl": 0.0}], t["fee"])
    assert summ["realized_net"] == 310.22, f"expected 410.14-99.92, got {summ['realized_net']}"
    assert "GROSS" in summ["note"]
    # and with no fee computed the net must be None, never gross silently passed off as net
    bare = review._pnl_summary(410.14, [{"realized_pnl": 410.14, "unrealized_pnl": 0.0}])
    assert bare["fees"] is None and bare["realized_net"] is None
    assert bare["total"] == 410.14, "gross total must still be present"


# ── guardrail 6b: the skill must TEACH how to tell whether the DSL closed a position ─────────────
# A live review answered "Exit mechanism: undetermined" because one telemetry path timed out, while the
# answer sat on chain in the fill shape. The engine's only fallback is ratchet_stop_list, which reads
# MCP-created ratchet stops — a runtime DSL ladder (penguin/pelican) may produce no such record, so the
# skill, not the engine, has to carry the procedure.

def test_skill_names_the_runtime_commands_that_ANSWER_why_it_closed():
    """The agent must be told to READ the runtime's close record, not deduce a mechanism.
    `senpi dsl closes` is purpose-built ("archived closes with reason and ROE") and an earlier
    version of this guardrail never mentioned it — it sent the agent down an inference ladder
    that ended in guessing from fill shapes."""
    raw = open(os.path.join(HERE, "..", "SKILL.md"), encoding="utf-8").read()
    skill = " ".join(raw.split())          # prose wraps; assert on meaning, not on line breaks
    assert "6b." in skill, "the exit-attribution guardrail is gone"
    for cmd in ("senpi dsl closes", "senpi dsl inspect", "senpi dsl positions"):
        assert cmd in skill, f"the skill no longer names `{cmd}`"
    # the fields that carry the answer
    for fld in ("closeReason", "currentTierIndex", "lockedProfitPct", "floorPrice", "highWaterRoe"):
        assert fld in skill, f"`{fld}` is not named — the agent has to compute what it could read"
    # every close reason must be translated, not left as an enum: the rule and the names stay in SKILL.md,
    # the translations live in references/exit-records.md (the file the Router sends exit questions to)
    assert "Translate `closeReason`, never paste the enum" in skill
    records = " ".join(open(os.path.join(HERE, "..", "references", "exit-records.md"), encoding="utf-8").read().split())
    for reason in ("exchange_sl_hit", "dsl_breach", "hard_timeout", "weak_peak_cut", "dead_weight_cut"):
        assert reason in skill, f"closeReason `{reason}` is not named"
        assert f"**`{reason}`** —" in records, f"closeReason `{reason}` is not explained in exit-records.md"
    assert "A **death** cut, not a profit cut" in records and "OFF on penguin / pelican" in records
    # the time cuts are timers — a review read `weak_peak_cut` correctly then invented a mechanism
    # for it ("detected the position rolling over"), on a position held 5.03h against a 300m timer
    assert "TIMERS" in skill or "timers" in skill, "the time cuts are not identified as timers"
    assert "interval" in skill and "actual hold" in skill, \
        "the skill must require stating the configured interval AND the elapsed hold"
    # inference is corroboration only, and CLOSED_OFF_LADDER is not an answer
    assert "corroborate" in skill and "never substitute" in skill, \
        "inference is no longer scoped as corroboration-only"
    assert "not who placed it" in skill, "the maker tell is overstated"
    k = skill.find("`CLOSED_OFF_LADDER` is not an answer")
    assert k > 0 and "UNKNOWN" in skill[k:k + 300], "CLOSED_OFF_LADDER must be treated as UNKNOWN"
    # an unreadable record is said, not papered over with a guess — the rule in SKILL.md, the dead-gateway
    # exit-code detail in exit-records.md
    assert "**If the record cannot be read, say so.**" in skill
    assert "openclaw gateway run" in records and "**Say that.**" in records, \
        "the reference must say what to do when the gateway is down"
    # the field-level reads moved to the reference; SKILL.md still names the fields that carry the answer
    for fld in ("`closeReason`", "`currentROE`", "`lockedProfitPct`", "`distanceToNextTierPct`",
                "`slOrderId`", "`elapsedMinutes`"):
        assert fld in records, f"exit-records.md no longer documents {fld}"


def test_skill_forbids_taking_leverage_from_the_config():
    """A review called PONS "10x" (the config's default_leverage) when the venue capped it at 3x, and
    then stated both "~15% ROE" and "~49% of margin" in one answer. ROE is price move x ACTUAL leverage."""
    raw = open(os.path.join(HERE, "..", "SKILL.md"), encoding="utf-8").read()
    skill = " ".join(raw.split())
    assert "0b." in skill, "the leverage rule is gone"
    assert "DslState.leverage" in skill or "strategy_get_asset_trading_limits" in skill, \
        "the skill must name where the REAL leverage is read from"
    assert "default_leverage" in skill, "it must name the config field NOT to use"
    i = skill.find("0b.")
    block = skill[i:i + 1400]
    assert "ACTUAL" in block.upper(), "the rule must say to use the actual leverage"
    assert "silently" in block or "DOES NOT ERROR" in block, \
        "the rule must explain that the venue clips without erroring"


def test_skill_states_no_builder_fee_on_a_paid_plan_and_no_nonzero_rate():
    """From 2026-10-26 Senpi charges no builder fee on a paid plan, and the skill quotes no nonzero
    Senpi rate anywhere. A fill keeps the fee it was signed with, so a review still meets older fills
    with a builder leg — read from the fill, never from memory. The skill must name where to read the
    user's own rate."""
    skill = " ".join(open(os.path.join(HERE, "..", "SKILL.md"), encoding="utf-8").read().split())
    assert "user_get_senpi_points" in skill, "the skill must name where to read the user's own fee"
    assert "not a constant" in skill.lower(), "the skill must say the rate is not a constant"
    assert "**no builder fee on a paid plan**" in skill, "the plan rule is not stated"
    assert "2026-10-26" not in skill, "a builder leg is not only on orders before a date"
    assert "Any order from an account with no plan and no credits carries the Senpi builder fee" in skill
    for rate in ("0.025%", "0.03%", "0.05%", "0.047% Silver"):
        assert rate not in skill, f"a nonzero Senpi rate is quoted: {rate}"
    assert "A fill keeps the fee it was signed with" in skill, "older fills with a builder leg go unexplained"


def test_the_raw_mcp_rule_does_not_contradict_the_6b_reads():
    """Guardrail 6b asks for targeted reads; line ~71 bars 'raw MCP'. The bar must be scoped or the
    skill tells the agent to do something it also forbids."""
    skill = " ".join(open(os.path.join(HERE, "..", "SKILL.md"), encoding="utf-8").read().split())
    i = skill.find("Use this skill FIRST")
    assert i > 0, "the raw-MCP rule moved"
    window = skill[i:i + 600]
    assert "6b" in window, "the raw-MCP rule does not carve out the 6b reads — contradiction"


def test_a_ratchet_sourced_exit_never_attributes_the_close_to_the_user():
    """2026-09-25: a user was told he had hand-closed nine positions his runtime closed. The DSL status
    `MANUALLY_CLOSED` is a LADDER status — it says the ladder ended for a reason that was not its own
    stop, and cannot distinguish the runtime, the agent, or the user. Mapping it to `MANUAL_CLOSE` made
    that ambiguity read as a statement about the trader. 173 runs / 20 users in the 7 days before."""
    import review
    assert review._TERMINAL_MAP["MANUALLY_CLOSED"] == "CLOSED_OFF_LADDER"
    # nothing on the ratchet path may imply the trader acted
    for value in review._TERMINAL_MAP.values():
        assert "MANUAL" not in value.upper(), f"{value} reads as an act by the user"
    # the contract and the skill must both carry the caveat, or the narrator re-invents the claim
    from pathlib import Path as _P
    root = _P(__file__).resolve().parents[2]
    shape = (root / "senpi-improve-trades/references/output-shape.md").read_text(encoding="utf-8")
    skill = (root / "senpi-improve-trades/SKILL.md").read_text(encoding="utf-8")
    assert "does NOT mean the user closed it" in shape
    assert "never closed by its stop" in skill or "not closed by its stop" in skill
    assert "CLOSED_OFF_LADDER" in shape and "CLOSED_OFF_LADDER" in skill


# ── runtime split: the event read goes through `senpi call`; the registry lives with the daemon ──
def _events_with(senpi, openclaw=None):
    import subprocess as _sp
    calls = []

    def _answer(cmd, timeout):
        calls.append((list(cmd), timeout))
        a = senpi if cmd[0] == "senpi" else openclaw
        if isinstance(a, BaseException):
            raise a
        return _sp.CompletedProcess(cmd, a[0], a[1], a[2])
    real_run = review._run_grouped
    review._run_grouped = _answer
    meta = {}
    try:
        return review._fetch_events("rt-1", NOW_MS, meta), calls, meta
    finally:
        review._run_grouped = real_run


_ENTRIES = (0, json.dumps({"entries": [{"name": "dsl.closed"}]}), "")


def test_events_fall_back_to_openclaw_only_when_senpi_sent_nothing():
    not_installed = (1, "", "senpi: the runtime daemon is not installed on this box yet\n")
    unreachable = (1, json.dumps({"ok": False, "error": {"type": "gateway_transport_error", "kind": "unreachable",
                                                         "message": "nothing was sent", "sent": "nothing"}}), "")
    for nothing in (not_installed, unreachable, FileNotFoundError()):
        entries, calls, _meta = _events_with(nothing, _ENTRIES)
        assert entries == [{"name": "dsl.closed"}], nothing
        assert [c[0][0] for c in calls] == ["senpi", "openclaw"], nothing
        assert calls[1][1] <= review.EVENTS_CALL_TIMEOUT_S            # what is left of the same clock


def test_events_never_fall_back_after_a_maybe_sent_answer():
    import subprocess as _sp
    maybe = (1, json.dumps({"ok": False, "error": {"type": "gateway_transport_error", "kind": "timeout",
                                                   "message": "gateway timeout", "sent": "maybe"}}), "")
    for answer in (maybe, _sp.TimeoutExpired("senpi", 8)):
        entries, calls, meta = _events_with(answer, _ENTRIES)
        assert entries == [] and [c[0][0] for c in calls] == ["senpi"], answer
        assert meta.get("warnings"), answer


def test_no_cli_at_all_marks_telemetry_dead():
    entries, _calls, meta = _events_with(FileNotFoundError(), FileNotFoundError())
    assert entries == [] and meta.get("_telemetry_dead") is True


def test_the_registry_is_read_from_the_daemons_state_dir_first(tmp_path, monkeypatch):
    daemon, openclaw = tmp_path / "runtime-state", tmp_path / "senpi-state"
    for d in (daemon, openclaw):
        d.mkdir()
    (openclaw / review.REGISTRY_FILENAME).write_text("{}")
    monkeypatch.setenv("SENPI_STATE_DIR", str(openclaw))
    monkeypatch.setenv(review.DAEMON_STATE_DIR_ENV, str(daemon))
    monkeypatch.setattr(review, "DAEMON_STATE_DIR", str(tmp_path / "absent"))
    # No registry in the daemon's folder (no daemon, or nothing deployed yet): today's path.
    assert review._resolve_state_dir() == str(openclaw)
    (daemon / review.REGISTRY_FILENAME).write_text("{}")
    assert review._resolve_state_dir() == str(daemon)
    # The launcher exports SENPI_DAEMON_STATE_DIR only to `senpi`; the agent finds the default folder.
    monkeypatch.delenv(review.DAEMON_STATE_DIR_ENV)
    monkeypatch.setattr(review, "DAEMON_STATE_DIR", str(daemon))
    assert review._resolve_state_dir() == str(daemon)
