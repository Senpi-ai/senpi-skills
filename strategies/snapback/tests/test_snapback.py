"""Snapback: the volatility-regime fade, pinned.

1. The runtime inputs ARE the strategy: the universe with its leverage caps, the 2.5-ATR stretch from the
   4-bar VWAP, the 4h market-wide gate over 150 bars, 2x, 16.67% margin (1% of the account at the 6% stop).
2. The DSL decides every exit: no clock cut is enabled, the stop and the mean_reversion ladder are pinned.
3. The math reads CLOSED bars only: the forming bar is dropped, a gap or a split leaves no reading.
4. The scanner decides once per 1h close, fades the stretch only while the gate is on, skips what it holds,
   what it signalled or saw closed in the last 2 hours, caps one side at 3, and keeps going when a read fails.
   Without the account's current positions it sends nothing, and every tick ends inside its timeout.

Run: python3 -B -m pytest strategies/snapback/tests -q
"""
import math
import os
import sys
from unittest import mock

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "main", "scanners"))

import scan  # noqa: E402
import scoring  # noqa: E402

RUNTIME = yaml.safe_load(open(os.path.join(HERE, "..", "main", "runtime.yaml"), encoding="utf-8"))
MANIFEST = yaml.safe_load(open(os.path.join(HERE, "..", "strategy.yaml"), encoding="utf-8"))
SIGNALS = next(s for s in RUNTIME["scanners"] if s.get("type") == "external_scanner")
INPUTS = dict(SIGNALS["inputs"])
DSL = RUNTIME["exit"]["dsl_preset"]
H = 3600
H4 = 4 * H
NOW_CLOSE = 1796385600          # 2026-12-04 12:00 UTC: a 1h AND a 4h close


# ── 1. the inputs are the strategy ───────────────────────────────────────────────────────

def test_the_inputs():
    uni = INPUTS["universe"]
    assert len(uni) == len(set(uni)) == 81
    assert set(INPUTS["maxLev"]) == set(uni) and all(isinstance(v, int) and v >= 3 for v in INPUTS["maxLev"].values())
    assert all(":" not in u or u.startswith("xyz:") for u in uni)          # HIP-3 names carry the prefix
    assert (INPUTS["zThreshold"], INPUTS["vwapBars"], INPUTS["atrBars"], INPUTS["gateBars"]) == (2.5, 4, 14, 150)
    assert (INPUTS["leverage"], INPUTS["stopMode"], INPUTS["maxSameSide"], INPUTS["dedupHours"]) == (2, "fixed", 3, 2)
    assert RUNTIME["strategy"]["slots"] == 4 and RUNTIME["strategy"]["default_leverage"] == INPUTS["leverage"]


def test_equal_risk_one_percent_of_the_account_at_the_stop():
    assert INPUTS["maxLossRoe"] == DSL["phase1"]["max_loss_pct"] == 6
    assert abs(INPUTS["marginPct"] - 100.0 / INPUTS["maxLossRoe"]) < 0.01      # 16.67% x 6% = 1%
    assert INPUTS["maxLossRoe"] / INPUTS["leverage"] == 3.0                     # a 3% price stop at 2x


def test_the_per_asset_cooldown_matches_the_scanner_mirror_and_the_breaker():
    rails = RUNTIME["risk"]["guard_rails"]
    assert rails["per_asset_cooldown_seconds"] == INPUTS["dedupHours"] * 3600
    assert rails["drawdown_halt_pct"] == 25 and rails["drawdown_reset_on_day_rollover"] is False
    assert "daily_loss_limit_pct" not in rails and "max_entries_per_day" not in rails   # the replay had neither


def test_the_minimum_budget_opens_all_four_slots():
    """Each trade is marginPct of the FREE balance, so each later slot is smaller: the floor must let the
    fourth still clear the venue's $12 minimum notional at the fixed leverage."""
    cat = MANIFEST["catalog"]
    assert cat["max_slots"] == RUNTIME["strategy"]["slots"] == 4 and cat["leverage_max"] == INPUTS["leverage"]
    free = float(cat["min_budget_floor"])
    for slot in range(RUNTIME["strategy"]["slots"]):
        margin = free * INPUTS["marginPct"] / 100.0
        assert margin * INPUTS["leverage"] >= 12.0, f"slot {slot + 1} opens under the $12 minimum"
        free -= margin


def test_the_tick_budget():
    """The runtime discards a tick that outlives timeout_seconds, state and signals alike. A read starts only if
    it can finish, its retry included, with _AFTER_S to spare, so the worst tick ends by _TICK_S - _AFTER_S."""
    assert SIGNALS["interval_seconds"] == 300
    assert scan._TICK_S == SIGNALS["timeout_seconds"] == 270 < SIGNALS["interval_seconds"]
    assert "mcp_call_retries" not in SIGNALS                  # the scaffold default (1 retry) that _CALL_S assumes
    assert scan._CALL_S >= (1 + 1) * 30                       # (1 + retries) x the scaffold's 30 s call bound
    assert scan._AFTER_S >= 10
    assert SIGNALS["default_signal_validity_seconds"] >= SIGNALS["interval_seconds"]


# ── 2. the DSL decides every exit ────────────────────────────────────────────────────────

def test_no_clock_closes_anything_and_the_ladder_is_mean_reversion():
    for cut in ("hard_timeout", "weak_peak_cut", "dead_weight_cut"):
        assert DSL[cut]["enabled"] is False, f"{cut} must stay off: the DSL decides every exit"
    assert DSL["phase1"]["enabled"] is False and DSL["phase1"]["max_loss_pct"] == 6
    tiers = [(t["trigger_pct"], t["lock_hw_pct"]) for t in DSL["phase2"]["tiers"]]
    assert tiers == [(5, 30), (10, 50), (15, 65), (25, 80), (40, 90)]
    assert DSL["phase2"]["enabled"] is True


# ── 3. the math ──────────────────────────────────────────────────────────────────────────

def _row(t, h, l, c, v, iv="1h", o=None):
    return {"t": int(t * 1000), "T": int(t * 1000) + (H if iv == "1h" else H4) * 1000 - 1, "s": "X", "i": iv,
            "o": str(o if o is not None else c), "h": str(h), "l": str(l), "c": str(c), "v": str(v), "n": 1}


def test_closed_bars_drop_the_forming_bar_and_bad_rows():
    rows = [_row(NOW_CLOSE - 3 * H, 11, 9, 10, 5), _row(NOW_CLOSE - 2 * H, 11, 9, 10, 5),
            {"t": (NOW_CLOSE - H) * 1000, "h": "x", "l": "9", "c": "10", "v": "1"},   # malformed: dropped
            _row(NOW_CLOSE - H, 12, 9, 11, 5), _row(NOW_CLOSE, 50, 1, 40, 99)]          # the last one is forming
    bars = scoring.closed_bars(rows, H, NOW_CLOSE + 90)
    assert [b["t"] for b in bars] == [(NOW_CLOSE - 3 * H) * 1000, (NOW_CLOSE - 2 * H) * 1000, (NOW_CLOSE - H) * 1000]
    assert bars[-1]["c"] == 11.0                                                       # strings read as numbers
    assert scoring.last_closed_open_ms(NOW_CLOSE + 90, H) == (NOW_CLOSE - H) * 1000
    assert scoring.last_closed_open_ms(NOW_CLOSE + 90, H4) == (NOW_CLOSE - H4) * 1000


def _flat_then(last_close, n=20, last_v=1.0):
    """n-1 bars at 100 with a 2-point range, then one bar closing at last_close."""
    t0 = NOW_CLOSE - n * H
    bars = [{"t": (t0 + i * H) * 1000, "h": 101.0, "l": 99.0, "c": 100.0, "v": 1.0} for i in range(n - 1)]
    bars.append({"t": (t0 + (n - 1) * H) * 1000, "h": max(101.0, last_close), "l": min(99.0, last_close),
                 "c": last_close, "v": last_v})
    return bars


def test_stretch_z_by_hand():
    bars = _flat_then(108.0)
    end = bars[-1]["t"]
    # VWAP of the last 4: three bars at typical price 100 and one at (108 + 99 + 108) / 3 = 105, volume 1 each
    # ATR14: 13 true ranges of 2 and the last max(108 - 99, |108 - 100|, |99 - 100|) = 9 -> 35 / 14 = 2.5
    assert math.isclose(scoring.stretch_z(bars, end), (108.0 - 101.25) / 2.5, rel_tol=1e-12)    # 2.7
    assert math.isclose(scoring.stretch_z(_flat_then(106.0), end), (106.0 - (300 + 311 / 3) / 4) / (33 / 14), rel_tol=1e-12)


def test_no_reading_without_the_bars():
    bars = _flat_then(106.0)
    end = bars[-1]["t"]
    assert scoring.stretch_z(bars, end - H * 1000) is None              # stale: the newest bar is not the decided one
    gap = bars[:10] + bars[11:]
    assert scoring.stretch_z(gap, end) is None                         # a missing hour inside the window
    assert scoring.stretch_z(_flat_then(106.0, n=10), end) is None     # fewer than 15 bars
    zero = [dict(b, v=0.0) for b in bars]
    assert scoring.stretch_z(zero, end) is None                        # no volume, no VWAP
    split = [dict(b, h=b["h"] / 8, l=b["l"] / 8, c=b["c"] / 8) if i >= 17 else b for i, b in enumerate(bars)]
    assert scoring.stretch_z(split, end) is None                       # a 1:8 split inside the window


def _bars4(n, rng_of, t_last=NOW_CLOSE - H4, c=100.0):
    return [{"t": (t_last - (n - 1 - i) * H4) * 1000, "h": c + rng_of(i) / 2, "l": c - rng_of(i) / 2, "c": c, "v": 1.0}
            for i in range(n)]


def test_atr_pct_and_the_gate():
    calm = _bars4(179, lambda i: 1.0)
    hot = _bars4(179, lambda i: 3.0 if i >= 175 else 1.0)              # the last bars range wider
    t4 = calm[-1]["t"]
    a_calm, a_hot = scoring.atr_pct_by_time(calm), scoring.atr_pct_by_time(hot)
    assert math.isclose(a_calm[t4], 0.01) and a_hot[t4] > 0.01
    assert len(a_calm) == 179 - 14                                     # 14 true ranges inside the series
    on = scoring.market_gate([a_hot] * 6 + [a_calm] * 6, t4, 150)
    assert on[0] is True and on[3] == 12 and on[1] > on[2]
    off = scoring.market_gate([a_calm] * 12, t4, 150)
    assert off[0] is False                                             # equal to its median is not above it
    assert scoring.market_gate([a_hot] * 9, t4, 150) is None           # fewer than 10 markets: no reading
    short = {t: v for t, v in a_hot.items() if t >= t4 - 100 * H4 * 1000}
    assert scoring.market_gate([short] * 12, t4, 150) is None          # not 150 bars of history


def test_a_split_leaves_its_true_ranges_out():
    b = _bars4(60, lambda i: 1.0)
    for x in b[40:]:
        x.update(h=x["h"] / 8, l=x["l"] / 8, c=x["c"] / 8)            # a 1:8 split at bar 40
    a = scoring.atr_pct_by_time(b)
    assert b[40]["t"] not in a and b[53]["t"] not in a and b[54]["t"] in a


def test_leverage():
    assert scoring.leverage_for("fixed", 2, 6, None, 40) == 2
    assert scoring.leverage_for("fixed", 3, 10, None, 3) == 3
    assert scoring.leverage_for("fixed", 5, 6, None, 3) == 3           # never above the market's maximum
    assert scoring.leverage_for("vol", 2, 6, 0.03, 40) == 2           # 6% / 3% a day
    assert scoring.leverage_for("vol", 2, 6, 0.004, 40) == 15
    assert scoring.leverage_for("vol", 2, 6, 0.001, 50) == 50          # the cap it is given ...
    cfg = scan._config(dict(INPUTS))
    assert scan._cap(cfg, "xyz:EUR", {"live_max_lev": 50}) == 20       # ... is never above 20
    assert scan._cap(cfg, "VVV", {"live_max_lev": 3}) == 3             # and never above the market's own
    assert scoring.leverage_for("vol", 2, 6, 0.2, 40) == 1            # never under 1x
    assert scoring.leverage_for("vol", 2, 6, None, 40) is None


# ── 4. the scanner ───────────────────────────────────────────────────────────────────────

class _State:
    def __init__(self):
        self.rows = []

    def last(self):
        return self.rows[-1] if self.rows else None

    def recent(self, n):
        return self.rows[-n:]

    def append(self, d):
        assert isinstance(d, dict)
        import json
        self.rows.append(json.loads(json.dumps(d)))

    def __len__(self):
        return len(self.rows)


class _Ctx:
    def __init__(self, markets, held=None, fail=(), dry=False, state=None):
        self.markets, self.held, self.fail = markets, held or {}, set(fail)
        self.account_fails, self.clock, self.call_s, self.starts = False, 0.0, 0.0, []
        self.state = state if state is not None else _State()
        self.wallet = "0x" + "1" * 40
        self.scanner_name, self.interval_seconds, self.dry_run = "snapback_signals", 300, dry
        self.calls, self.summary, self.failures = [], None, 0
        self.senpi_mcp = self

    def set_summary(self, text):
        self.summary = text

    def call_tool(self, name, args):
        self.calls.append((name, args.get("asset")))
        self.starts.append(self.clock)
        self.clock += self.call_s                                        # how long this call takes
        if name == "strategy_get_clearinghouse_state":
            if self.account_fails:
                self.failures += 1
                raise RuntimeError("account read failed")
            aps = [{"type": "oneWay", "position": {"coin": c, "szi": "1" if s == "LONG" else "-1"}}
                   for c, s in self.held.items()]
            return {"success": True, "data": {"main": {"assetPositions": aps, "marginSummary": {}}, "xyz": {}}}
        assert name == "market_get_asset_data"
        assert args["candle_intervals"] == ["1h", "4h"] and args["candle_limit"] == 180
        if args["asset"] in self.fail:
            self.failures += 1
            raise RuntimeError("read failed")
        return {"success": True, "data": {"max_leverage": 10, "candles": self.markets[args["asset"]]}}


def _market(stretch=0.0, hot=True, now=NOW_CLOSE):
    """167 closed 1h bars and 179 closed 4h bars (plus the forming ones), as the tool sends them.
    stretch > 0 ends the last closed 1h bar `stretch`% above a flat 100; hot widens the last 4h ranges."""
    last1 = now - H
    rows1 = []
    for i in range(168):
        t = last1 - (167 - i) * H
        c = 100.0 * (1 + stretch / 100) if t == last1 else 100.0
        rows1.append(_row(t, max(c, 100.5), min(c, 99.5), c, 10.0))
    rows1.append(_row(now, 300.0, 1.0, 250.0, 999.0))                 # forming: wild, must be ignored
    last4 = now - H4
    rows4 = [_row(last4 - (178 - i) * H4, 101.0 if not (hot and i >= 175) else 103.0,
                  99.0 if not (hot and i >= 175) else 97.0, 100.0, 40.0, "4h") for i in range(179)]
    rows4.append(_row(now, 300.0, 1.0, 250.0, 999.0, "4h"))
    return {"1h": rows1, "4h": rows4}


UNI = ["BTC", "ETH", "SOL", "HYPE", "xyz:NVDA", "xyz:GOLD", "xyz:SP500", "XRP", "DOGE", "AVAX", "LINK", "SUI"]


def _inputs(**kw):
    d = dict(INPUTS, universe=list(UNI), maxLev={u: 10 for u in UNI})
    d.update(kw)
    return d


def _run(ctx, now, inputs=None):
    with mock.patch("time.time", return_value=now), mock.patch("time.monotonic", side_effect=lambda: ctx.clock):
        return scan.scan(inputs or _inputs(), ctx)


def _tick(ctx, now, inputs=None):
    """One tick as the runtime's scaffold runs it (senpi-trading-runtime feat/hypersims-prod,
    src/scanners/external/scaffold/scaffold.py, _classify_mcp_errors): a tick with a failed MCP call and no
    candidates is discarded, state included; a clean tick commits."""
    rows, ctx.failures = list(ctx.state.rows), 0
    out = _run(ctx, now, inputs)
    if ctx.failures and not out:
        ctx.state.rows = rows
    return out


def test_fades_a_stretch_while_the_gate_is_on():
    mk = {u: _market() for u in UNI}
    mk["SOL"] = _market(stretch=4.0)                                   # 4% over flat bars: z far above 2.5
    mk["xyz:NVDA"] = _market(stretch=-4.0)
    ctx = _Ctx(mk)
    out = _run(ctx, NOW_CLOSE + 90)
    assert [(s["asset"], s["direction"]) for s in out] == [("SOL", "SHORT"), ("xyz:NVDA", "LONG")]
    for s in out:
        assert set(s) == {"asset", "direction", "marginPct", "leverage", "data"}
        assert s["marginPct"] == 16.67 and s["leverage"] == 2 and isinstance(s["leverage"], int)
        assert set(s["data"]) == {"score", "direction", "reasons"} and s["data"]["score"] >= 2.5
    rec = ctx.state.last()
    assert rec["done"] is True and rec["gate"]["on"] is True and sorted(rec["lastSig"]) == ["SOL", "XYZ:NVDA"]


def test_the_forming_bar_never_counts():
    ctx = _Ctx({u: _market() for u in UNI})                            # every forming bar is wild
    assert _run(ctx, NOW_CLOSE + 90) == []


def test_gate_off_means_no_trade_and_no_reads_until_the_next_4h_close():
    mk = {u: _market(hot=False) for u in UNI}
    mk["SOL"] = _market(stretch=4.0, hot=False)
    ctx = _Ctx(mk)
    assert _run(ctx, NOW_CLOSE + 90) == []
    assert ctx.state.last()["gate"]["on"] is False
    n = len(ctx.calls)
    ctx.markets = {u: _market(stretch=4.0, hot=False, now=NOW_CLOSE + H) for u in UNI}
    assert _run(ctx, NOW_CLOSE + H + 90) == []                         # same 4h bar, gate still off
    assert [c for c in ctx.calls[n:] if c[0] == "market_get_asset_data"] == []


def test_once_per_bar_then_quiet():
    mk = {u: _market() for u in UNI}
    mk["SOL"] = _market(stretch=4.0)
    ctx = _Ctx(mk)
    assert len(_run(ctx, NOW_CLOSE + 90)) == 1
    n = len(ctx.calls)
    assert _run(ctx, NOW_CLOSE + 390) == [] and len(ctx.calls) == n   # same bar: no reads, no repeat


def test_late_ticks_wait_for_the_next_close():
    ctx = _Ctx({u: _market(stretch=4.0) for u in UNI})
    assert _run(ctx, NOW_CLOSE + 1300) == [] and ctx.calls == []


def test_skips_held_recent_and_closed_markets():
    mk = {u: _market() for u in UNI}
    mk["SOL"] = _market(stretch=4.0)
    ctx = _Ctx(mk, held={"SOL": "SHORT"})
    assert _run(ctx, NOW_CLOSE + 90) == []                              # held
    # next bar: SOL closed since the last decision, still stretched: no signal for this bar and the next
    ctx.held = {}
    for k in (1, 2):
        ctx.markets = dict(mk, SOL=_market(stretch=4.0, now=NOW_CLOSE + k * H))
        ctx.markets.update({u: _market(now=NOW_CLOSE + k * H) for u in UNI if u != "SOL"})
        assert _run(ctx, NOW_CLOSE + k * H + 90) == [], k
    ctx.markets = {u: _market(now=NOW_CLOSE + 3 * H) for u in UNI}
    ctx.markets["SOL"] = _market(stretch=4.0, now=NOW_CLOSE + 3 * H)
    assert [s["asset"] for s in _run(ctx, NOW_CLOSE + 3 * H + 90)] == ["SOL"]   # 2 hours after the close


def test_the_held_check_reads_xyz_names_with_or_without_the_prefix():
    for coin in ("NVDA", "xyz:NVDA"):
        mk = {u: _market() for u in UNI}
        mk["xyz:NVDA"] = _market(stretch=-4.0)
        ctx = _Ctx(mk)
        orig = ctx.call_tool
        acct = {"success": True, "data": {"main": {"assetPositions": []},
                                          "xyz": {"assetPositions": [{"position": {"coin": coin, "szi": "2"}}]}}}
        ctx.senpi_mcp = type("M", (), {"call_tool": staticmethod(
            lambda n, a: acct if n == "strategy_get_clearinghouse_state" else orig(n, a))})()
        assert _run(ctx, NOW_CLOSE + 90) == [], coin


def test_side_cap():
    mk = {u: _market() for u in UNI}
    mk["SOL"] = _market(stretch=-4.0)
    ctx = _Ctx(mk, held={"BTC": "LONG", "ETH": "LONG", "XRP": "LONG"})
    assert _run(ctx, NOW_CLOSE + 90) == []                              # a fourth long is refused
    ctx2 = _Ctx(mk, held={"BTC": "LONG", "ETH": "LONG", "XRP": "LONG"})
    assert len(_run(ctx2, NOW_CLOSE + 90, _inputs(maxSameSide=0))) == 1


def test_no_account_read_no_signals_and_the_next_tick_decides_the_bar():
    """maxSameSide lives in the scanner only (the runtime caps slots, not sides): without the current book it
    sends nothing and records nothing, so the next tick decides the same bar."""
    mk = {u: _market() for u in UNI}
    mk["SOL"] = _market(stretch=4.0)
    ctx = _Ctx(mk)
    ctx.account_fails = True
    assert _run(ctx, NOW_CLOSE + 90) == [] and ctx.state.last() is None
    assert [c for c in ctx.calls if c[0] == "market_get_asset_data"] == []
    ctx.account_fails = False
    assert [s["asset"] for s in _run(ctx, NOW_CLOSE + 390)] == ["SOL"]


def test_a_retry_pass_never_puts_a_fourth_position_on_one_side():
    """Ignas, 4 Dec (1243): three longs go out, a fourth long's read fails and is retried. On the retry the
    account read fails (the old fallback was the empty book from before those entries), or succeeds before the
    fills show. Either way the fourth long must not go out."""
    def first_pass():
        mk = {u: _market() for u in UNI}
        for u in ("SOL", "ETH", "XRP", "DOGE"):
            mk[u] = _market(stretch=-4.0)
        ctx = _Ctx(mk, fail={"DOGE"})
        assert [(s["asset"], s["direction"]) for s in _run(ctx, NOW_CLOSE + 90)] == [
            ("ETH", "LONG"), ("SOL", "LONG"), ("XRP", "LONG")]
        assert ctx.state.last()["retry"] == ["DOGE"]
        ctx.fail = set()
        return ctx

    ctx = first_pass()                                                  # the fills show; the account read fails
    ctx.held, ctx.account_fails = {"SOL": "LONG", "ETH": "LONG", "XRP": "LONG"}, True
    assert _run(ctx, NOW_CLOSE + 390) == [] and ctx.state.last()["retry"] == ["DOGE"]
    ctx.account_fails = False
    assert _run(ctx, NOW_CLOSE + 690) == []                             # the book is read: 3 longs, DOGE waits

    ctx = first_pass()                                                  # the account is read before the fills show
    assert _run(ctx, NOW_CLOSE + 390) == []
    assert ctx.state.last()["done"] is True


def test_every_read_at_its_worst_still_ends_inside_the_timeout():
    """Each call, the account read first, takes the scaffold's worst case. Reads stop starting in time, the tick
    ends with room to spare, and the markets it did not reach are saved for the next tick."""
    mk = {u: _market() for u in UNI}
    ctx = _Ctx(mk)
    assert _run(ctx, NOW_CLOSE + 90) == [] and ctx.state.last()["gate"]["on"] is True   # learns this 4h bar's gate
    ctx.markets = {u: _market(now=NOW_CLOSE + H) for u in UNI}
    ctx.call_s, ctx.starts, start = float(scan._CALL_S), [], ctx.clock
    assert _run(ctx, NOW_CLOSE + H + 90) == []
    assert ctx.clock - start <= scan._TICK_S - scan._AFTER_S
    assert max(ctx.starts) - start + scan._CALL_S + scan._AFTER_S <= scan._TICK_S
    read = [c[1] for c in ctx.calls if c[0] == "market_get_asset_data"][-3:]
    rec = ctx.state.last()
    assert len(ctx.starts) == 4 and rec["done"] is False and rec["retry"] == [u for u in UNI if u not in read]


def test_one_tick_with_three_signals_opens_each_on_what_is_left():
    """Ignas, 4 Dec: does the entry path size a tick's signals as one batch? No. On senpi-trading-runtime
    feat/hypersims-prod (01837b32) each accepted signal is its own single-signal ingest, serialized per scanner
    (runtime-api/intake/intake-mount.ts, ingestDispatchMutex); the one consumer runs one at a time
    (runtime/runtime.ts, runSignalConsumer); each open sizes from withdrawable minus the margin of earlier opens
    still pending (actions/open-position/open-position.action.ts, availableWithdrawable). So signal k takes
    marginPct of what signals 1..k-1 left, and every later same-tick trade is smaller, as the card says."""
    mk = {u: _market() for u in UNI}
    for u in ("SOL", "ETH", "XRP"):
        mk[u] = _market(stretch=-4.0)
    out = _run(_Ctx(mk), NOW_CLOSE + 90)
    assert [s["marginPct"] for s in out] == [16.67] * 3
    free, margins = 1000.0, []
    for s in out:                                                       # the runtime, one open at a time
        margins.append(free * s["marginPct"] / 100.0)
        free -= margins[-1]
    assert [round(m, 2) for m in margins] == [166.70, 138.91, 115.75]


def test_a_failed_read_does_not_stop_the_others_and_is_retried():
    mk = {u: _market() for u in UNI}
    mk["SOL"] = _market(stretch=4.0)
    mk["ETH"] = _market(stretch=4.0)
    ctx = _Ctx(mk, fail={"SOL"})
    out = _run(ctx, NOW_CLOSE + 90)
    assert [s["asset"] for s in out] == ["ETH"]
    rec = ctx.state.last()
    assert rec["done"] is False and rec["retry"] == ["SOL"]
    ctx.fail = set()
    n = len(ctx.calls)
    out = _run(ctx, NOW_CLOSE + 390)                                    # the next tick reads only SOL
    assert [s["asset"] for s in out] == ["SOL"]
    assert [c[1] for c in ctx.calls[n:] if c[0] == "market_get_asset_data"] == ["SOL"]
    assert ctx.state.last()["done"] is True


def test_too_many_failed_reads_leave_the_gate_unread():
    mk = {u: _market(stretch=4.0) for u in UNI}
    ctx = _Ctx(mk, fail={"BTC", "ETH"})                                # 2 of 12 > 10%
    assert _tick(ctx, NOW_CLOSE + 90) == [] and ctx.state.last() is None   # the runtime discards the tick
    ctx.fail = set()
    out = _tick(ctx, NOW_CLOSE + 390)                                   # the next tick reads them all
    assert [(s["asset"], s["direction"]) for s in out] == [("BTC", "SHORT"), ("ETH", "SHORT"), ("SOL", "SHORT")]


def test_a_cold_gate_on_slow_reads_keeps_its_progress():
    """Ignas, 4 Dec (1243, scan.py:224): at 2.7 s a read, a cold start on the 81 markets starts only 70
    market reads before the tick's deadline, and 11 unread is over the 10% the gate allows. Before this fix
    every tick dropped its readings and began again from the first market, so the scanner never traded. Now
    the tick keeps them, and the next one reads only the 11 and decides the bar."""
    uni = list(INPUTS["universe"])
    mk = {u: _market() for u in uni}
    mk[uni[0]] = _market(stretch=4.0)                                   # read on the first tick
    mk[uni[-1]] = _market(stretch=-4.0)                                 # reached only on the second
    ctx = _Ctx(mk)
    ctx.call_s = 2.7
    assert _tick(ctx, NOW_CLOSE + 37, dict(INPUTS)) == []
    rec = ctx.state.last()
    assert rec["gathering"] is True and len(rec["gatePart"]["seen"]) == 70 and len(rec["pending"]) == 70
    assert max(ctx.starts) + scan._CALL_S + scan._AFTER_S <= scan._TICK_S
    n, start = len(ctx.calls), ctx.clock
    out = _tick(ctx, NOW_CLOSE + 337, dict(INPUTS))
    assert [c[1] for c in ctx.calls[n:] if c[0] == "market_get_asset_data"] == uni[70:]
    assert [(s["asset"], s["direction"]) for s in out] == [(uni[0], "SHORT"), (uni[-1], "LONG")]
    rec = ctx.state.last()
    assert rec["done"] is True and rec["gate"]["on"] is True and rec["gate"]["n"] == 81 and "gatePart" not in rec
    assert _tick(ctx, NOW_CLOSE + 637, dict(INPUTS)) == []              # decided: quiet until the next close


def test_at_the_worst_read_time_the_gate_fills_in_over_the_window():
    """60 s a read (the scaffold's call bound and its retry): 3 market reads a tick. 12 markets need 11 read,
    so the fourth tick of the window completes the gate and decides the bar. Each tick ends inside its
    timeout, and no market is read twice."""
    mk = {u: _market() for u in UNI}
    mk["SOL"] = _market(stretch=4.0)                                    # read on the first tick
    ctx = _Ctx(mk)
    ctx.call_s = float(scan._CALL_S)
    read = []
    for k, at in enumerate((37, 337, 637, 937)):
        n, start, ctx.starts = len(ctx.calls), ctx.clock, []
        out = _tick(ctx, NOW_CLOSE + at)
        assert max(ctx.starts) - start + scan._CALL_S + scan._AFTER_S <= scan._TICK_S
        read += [c[1] for c in ctx.calls[n:] if c[0] == "market_get_asset_data"]
        if k < 3:
            assert out == [] and ctx.state.last()["gathering"] is True and len(ctx.state.last()["pending"]) == 3 * (k + 1)
    assert read == UNI                                                  # each market once, in order
    assert [(s["asset"], s["direction"]) for s in out] == [("SOL", "SHORT")]
    assert ctx.state.last()["done"] is True and ctx.state.last()["gate"]["n"] == 12


def test_a_market_without_the_new_4h_bar_is_read_again():
    """The gate takes a market once its reading holds the 4h bar that just closed; one that lags is read again."""
    mk = {u: _market() for u in UNI}
    lag = _market()
    lag["4h"] = lag["4h"][:-2] + lag["4h"][-1:]                         # the newest closed 4h bar is missing
    mk["ETH"] = lag
    ctx = _Ctx(mk)
    ctx.call_s = float(scan._CALL_S)                                    # 3 market reads a tick
    assert _tick(ctx, NOW_CLOSE + 37) == []
    assert ctx.state.last()["gatePart"]["seen"] == ["BTC", "SOL"] and "ETH" in ctx.state.last()["pending"]
    ctx.markets["ETH"] = _market()                                      # the bar has arrived
    n, ctx.starts = len(ctx.calls), []
    assert _tick(ctx, NOW_CLOSE + 337) == []
    assert [c[1] for c in ctx.calls[n:] if c[0] == "market_get_asset_data"] == ["ETH", "HYPE", "xyz:NVDA"]
    assert ctx.state.last()["gatePart"]["seen"] == sorted(["BTC", "SOL", "ETH", "HYPE", "xyz:NVDA"])


def test_gate_progress_carries_into_the_next_1h_close_of_the_same_4h_bar():
    """16 markets at 60 s a read: the window's four ticks read 12, short of the 15 the gate needs. The next
    1h close falls in the same 4h bar, so its first tick reads the missing ones first, completes the gate and
    decides what it read; the rest of that bar is read on the next ticks."""
    uni = UNI + ["ADA", "BNB", "LTC", "TRX"]
    inputs = _inputs(universe=uni, maxLev={u: 10 for u in uni})
    ctx = _Ctx({u: _market() for u in uni})
    ctx.call_s = float(scan._CALL_S)
    for at in (37, 337, 637, 937, 1237):
        assert _tick(ctx, NOW_CLOSE + at, inputs) == []
    assert len(ctx.state.last()["gatePart"]["seen"]) == 12
    base4 = {u: _market()["4h"] for u in uni}                           # the same 4h bars, an hour later
    ctx.markets = {u: dict(_market(now=NOW_CLOSE + H), **{"4h": base4[u]}) for u in uni}
    ctx.markets["LTC"] = dict(_market(stretch=-4.0, now=NOW_CLOSE + H), **{"4h": base4["LTC"]})
    n = len(ctx.calls)
    out = _tick(ctx, NOW_CLOSE + H + 37, inputs)
    assert [c[1] for c in ctx.calls[n:] if c[0] == "market_get_asset_data"] == ["ADA", "BNB", "LTC"]
    assert [(s["asset"], s["direction"]) for s in out] == [("LTC", "LONG")]
    rec = ctx.state.last()
    assert rec["gate"]["n"] == 15 and rec["done"] is False and len(rec["retry"]) == 13 and "TRX" in rec["retry"]


def test_an_answer_that_is_not_a_map_is_a_failed_read():
    mk = {u: _market() for u in UNI}
    ctx = _Ctx(mk)
    orig = ctx.call_tool
    ctx.senpi_mcp = type("M", (), {"call_tool": staticmethod(
        lambda n, a: "upstream busy" if a.get("asset") == "SOL" else orig(n, a))})()
    assert _run(ctx, NOW_CLOSE + 90) == []
    assert ctx.state.last()["retry"] == ["SOL"]


def test_dry_run_reads_everything_and_checks_the_signal_shape():
    for account_fails in (False, True):                                 # validation sends nothing either way
        ctx = _Ctx({u: _market() for u in UNI}, dry=True)
        ctx.account_fails = account_fails
        out = _run(ctx, NOW_CLOSE + 2000)                               # late: still reads in a dry run
        assert len([c for c in ctx.calls if c[0] == "market_get_asset_data"]) == len(UNI)
        assert len(out) == 1 and out[0]["data"]["reasons"][0] == "dry-run shape check"
        assert out[0]["marginPct"] == 16.67 and out[0]["leverage"] == 2


def test_vol_mode_sizes_leverage_from_one_days_sigma():
    mk = {u: _market() for u in UNI}
    mk["SOL"] = _market(stretch=4.0)
    out = _run(_Ctx(mk), NOW_CLOSE + 90, _inputs(stopMode="vol"))
    assert len(out) == 1 and isinstance(out[0]["leverage"], int) and 1 <= out[0]["leverage"] <= 10
