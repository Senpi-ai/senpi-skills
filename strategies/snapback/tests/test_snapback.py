"""Snapback: the volatility-regime fade, pinned.

1. The runtime inputs ARE the strategy: the universe with its leverage caps, the 2.5-ATR stretch from the
   4-bar VWAP, the 4h market-wide gate over 150 bars, 2x, 16.67% margin (1% of the account at the 6% stop).
2. The DSL decides every exit: no clock cut is enabled, the stop and the mean_reversion ladder are pinned.
3. The math reads CLOSED bars only: the forming bar is dropped, a gap or a split leaves no reading.
4. The scanner decides once per 1h close, fades the stretch only while the gate is on, skips what it holds,
   what it signalled or saw closed in the last 2 hours, caps one side at 3, and keeps going when a read fails.
   A read that fails, or comes back without the 1h bar that just closed, is read again inside the window.
   Without the account's current positions it sends nothing, and every tick ends inside its timeout.
   Every 4h bar the gate compares needs a reading from 90% of the universe, and a series without the bar
   that just closed counts as missing. Signals go out only inside the 20 minutes after the close, checked
   again after the reads, and each one expires when that window ends. The gate's reads span the 4h bar's
   ticks (past the window: gate reads only), go round the universe, re-read only what is missing, and
   survive the ticks the runtime discards.

Run: python3 -B -m pytest strategies/snapback/tests -q
"""
import itertools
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
    assert uni == MANIFEST["catalog"]["assets"]          # the catalog names every market, so a named ask finds it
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


def _gate(maps, t4, need=10):
    """The gate on whole ATR maps, as the scanner folds them: a map counts only if it holds t4."""
    sums = {}
    for m in maps:
        if t4 in m:
            scoring.gate_fold(sums, m, t4, range(151))
    return scoring.gate_from_sums(sums, 150, need)


def test_atr_pct_and_the_gate():
    calm = _bars4(179, lambda i: 1.0)
    hot = _bars4(179, lambda i: 3.0 if i >= 175 else 1.0)              # the last bars range wider
    t4 = calm[-1]["t"]
    a_calm, a_hot = scoring.atr_pct_by_time(calm), scoring.atr_pct_by_time(hot)
    assert math.isclose(a_calm[t4], 0.01) and a_hot[t4] > 0.01
    assert len(a_calm) == 179 - 14                                     # 14 true ranges inside the series
    on = _gate([a_hot] * 6 + [a_calm] * 6, t4)
    assert on[0] is True and on[3] == 12 and on[1] > on[2]
    off = _gate([a_calm] * 12, t4)
    assert off[0] is False                                             # equal to its median is not above it
    assert _gate([a_hot] * 9, t4) is None                              # fewer than 10 markets: no reading
    short = {t: v for t, v in a_hot.items() if t >= t4 - 100 * H4 * 1000}
    assert _gate([short] * 12, t4) is None                             # not 150 bars of history


def test_every_bar_the_gate_compares_needs_its_share_of_the_markets():
    """Ignas, 4 Dec (1243, scan.py:239): a series without the bar that just closed is stale and counts as
    missing, and every bar compared, that one and the 150 before it, needs `need` markets (the scanner asks
    90% of its universe). Before, the bar that just closed needed 10 markets and a bar before it one."""
    calm = scoring.atr_pct_by_time(_bars4(179, lambda i: 1.0))
    hot = scoring.atr_pct_by_time(_bars4(179, lambda i: 3.0 if i >= 175 else 1.0))
    t4 = max(calm)
    stale = {t: v for t, v in calm.items() if t < t4}                  # the candles end one 4h bar early
    young = {t: v for t, v in calm.items() if t >= t4 - 100 * H4 * 1000}   # listed 100 4h bars ago
    assert _gate([hot] * 10 + [stale] * 2, t4, need=11) is None        # 10 of 12 hold the bar, 11 needed
    assert _gate([hot] * 11 + [stale], t4, need=11)[3] == 11
    assert _gate([hot] * 10 + [young] * 2, t4, need=11) is None        # the oldest 50 bars are in 10 markets
    on = _gate([hot] * 11 + [young], t4, need=11)
    assert on[0] is True and on[3] == 12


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
    assert scan._cap(cfg, "xyz:EUR", {"live_max_lev": 50}) == 20       # ... is never above maxLeverage (20)
    assert scan._cap(cfg, "VVV", {"live_max_lev": 3}) == 3             # and never above the market's own
    assert scoring.leverage_for("vol", 2, 6, 0.2, 40) == 1            # never under 1x
    assert scoring.leverage_for("vol", 2, 6, None, 40) is None


def test_the_20x_ceiling_is_the_maxLeverage_input_so_a_variant_can_raise_it():
    """1.0.2: the 20x ceiling in _cap was a constant, so a simulation variant above 20x was refused outright.
    It is now the `maxLeverage` input (a number; maxLev stays the per-market map) with that 20 as its
    default: shipped or unset, every signal is what it was, and each market's maximum still applies."""
    assert INPUTS["maxLeverage"] == scan._MAX_LEVERAGE == 20
    unset = {k: v for k, v in INPUTS.items() if k != "maxLeverage"}
    for bad in (0, -5, "x", None):                                      # not a usable cap: the default
        assert scan._config(dict(INPUTS, maxLeverage=bad))["lev_cap"] == 20
    eur = {"live_max_lev": 50}                                          # xyz:EUR: 50x in maxLev and live
    assert scan._cap(scan._config(unset), "xyz:EUR", eur) == 20
    assert scan._cap(scan._config(dict(INPUTS, maxLeverage=30)), "xyz:EUR", eur) == 30
    assert scan._cap(scan._config(dict(INPUTS, maxLeverage=30)), "SOL", {"live_max_lev": 20}) == 20   # SOL's own

    def lev(**kw):
        """The leverage of one tick's signals, on a desk that lists every market at 50x."""
        mk = {u: _market() for u in UNI}
        mk["SOL"] = _market(stretch=4.0)
        ctx = _Ctx(mk)
        desk = ctx.call_tool

        def call_tool(name, args):
            resp = desk(name, args)
            if name == "market_get_asset_data":
                resp["data"]["max_leverage"] = 50
            return resp
        ctx.senpi_mcp = mock.Mock(call_tool=call_tool)
        return [s["leverage"] for s in _run(ctx, NOW_CLOSE + 90, _inputs(maxLev={u: 50 for u in UNI}, **kw))]

    assert lev() == [2]
    assert lev(leverage=25) == [20]                                     # the default ceiling holds it
    assert lev(leverage=25, maxLeverage=25) == [25]                     # raised with the leverage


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


_WALLETS = itertools.count(1)


class _Ctx:
    """One strategy's scanner: its own wallet, so its own entry in the process memory (scan._MEM)."""
    def __init__(self, markets, held=None, fail=(), dry=False, state=None):
        self.markets, self.held, self.fail = markets, held or {}, set(fail)
        self.account_fails, self.clock, self.call_s, self.starts = False, 0.0, 0.0, []
        self.state = state if state is not None else _State()
        self.wallet = "0x%040x" % next(_WALLETS)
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


def _with_4h(m, ranges, now=NOW_CLOSE):
    """m with its 179 closed 4h bars ranging ranges[i] around a flat 100 (the forming bar kept)."""
    last4 = now - H4
    rows4 = [_row(last4 - (178 - i) * H4, 100 + ranges[i] / 2, 100 - ranges[i] / 2, 100.0, 40.0, "4h") for i in range(179)]
    return dict(m, **{"4h": rows4 + m["4h"][-1:]})


def _stale(m):
    """m as a stale feed sends it: the 4h candles end before the bar that just closed."""
    return dict(m, **{"4h": m["4h"][:-2]})


def _run(ctx, now, inputs=None):
    """One scan at `now`; the clocks move with the calls (ctx.call_s each)."""
    c0 = ctx.clock
    with mock.patch("time.time", side_effect=lambda: now + ctx.clock - c0), \
            mock.patch("time.monotonic", side_effect=lambda: ctx.clock):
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
        assert set(s) == {"asset", "direction", "marginPct", "leverage", "data", "valid_for_seconds"}
        assert s["marginPct"] == 16.67 and s["leverage"] == 2 and isinstance(s["leverage"], int)
        assert set(s["data"]) == {"score", "direction", "reasons"} and s["data"]["score"] >= 2.5
        assert s["valid_for_seconds"] == scan._MAX_DELAY_S - 90                 # the rest of the 20 minutes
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


def test_past_the_window_a_tick_reads_for_the_gate_only():
    """Ignas, 4 Dec (1243, 1b): a 4h bar's gate reads span its ticks, not only the 20 minutes after each 1h
    close. Past them nothing is sent, so a tick reads no account and, while this 4h bar's gate is unknown, reads
    for the gate only. Once it is known the ticks wait, and the next 1h close of that 4h bar decides with it."""
    ctx = _Ctx({u: _market(stretch=4.0) for u in UNI})
    assert _tick(ctx, NOW_CLOSE + 1300) == []
    assert ctx.calls == [("market_get_asset_data", u) for u in UNI]   # no account read, nothing sent
    assert ctx.summary.startswith("Gate read for the 4h bar closing 04 Dec 12:00 UTC: ON")
    g = ctx.state.last()["gate"]
    n = len(ctx.calls)
    assert _tick(ctx, NOW_CLOSE + 1600) == [] and len(ctx.calls) == n   # known: wait for the next close
    base4 = {u: _market()["4h"] for u in UNI}                           # the same 4h bars, an hour later
    ctx.markets = {u: dict(_market(stretch=4.0, now=NOW_CLOSE + H), **{"4h": base4[u]}) for u in UNI}
    out = _tick(ctx, NOW_CLOSE + H + 90)
    assert [(s["asset"], s["direction"]) for s in out] == [("BTC", "SHORT"), ("ETH", "SHORT"), ("SOL", "SHORT")]
    assert ctx.state.last()["gate"] == g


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


def test_an_error_envelope_from_the_account_read_is_not_an_empty_book():
    """Ignas, 4 Dec (#1248, a major in Petrel): {"success": false, "error": {...}} read as an empty book let a
    fourth same-side position through. Snapback takes a book only from a main or xyz section, so that envelope
    is no book: the tick sends nothing and records nothing, and the next tick decides on the real book."""
    mk = {u: _market() for u in UNI}
    mk["SOL"] = _market(stretch=-4.0)                                   # a fourth long if the book read empty
    ctx = _Ctx(mk, held={"BTC": "LONG", "ETH": "LONG", "XRP": "LONG"})
    orig = ctx.call_tool
    env = {"success": False, "error": {"code": "UPSTREAM_ERROR", "message": "clearinghouse unavailable"}}
    ctx.senpi_mcp = type("M", (), {"call_tool": staticmethod(
        lambda n, a: env if n == "strategy_get_clearinghouse_state" else orig(n, a))})()
    assert scan._account(ctx) is None
    assert _run(ctx, NOW_CLOSE + 90) == [] and ctx.state.last() is None
    assert ctx.summary.startswith("Account not read")
    assert [c for c in ctx.calls if c[0] == "market_get_asset_data"] == []
    ctx.senpi_mcp = ctx                                                 # the book reads: three longs, SOL waits
    assert _run(ctx, NOW_CLOSE + 390) == [] and ctx.state.last()["held"] == {"BTC": "LONG", "ETH": "LONG", "XRP": "LONG"}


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
    n = len(ctx.calls)
    out = _tick(ctx, NOW_CLOSE + 390)                                   # this process kept the other ten
    assert [c[1] for c in ctx.calls[n:] if c[0] == "market_get_asset_data"] == ["BTC", "ETH"]
    assert [(s["asset"], s["direction"]) for s in out] == [("BTC", "SHORT"), ("ETH", "SHORT"), ("SOL", "SHORT")]


def test_progress_survives_the_ticks_the_runtime_discards():
    """Ignas, 4 Dec (1243, 1a): the runtime discards a tick, its state with it, when an MCP read in it failed and
    it sent no signal (scan-contract.md). With one market that always fails, every tick still reading for the
    gate fails a read and sends nothing, so progress kept only in ctx.state is never kept. The scanner keeps it
    in its process too (scan.py stays loaded between ticks): at 2.7 s a read the second tick reads only the 11
    markets the first did not reach and the failing one, and reads the gate; the next ticks read only the
    failing market; the next close decides with that gate, and its signal commits the tick."""
    uni = list(INPUTS["universe"])
    bad = uni[3]
    ctx = _Ctx({u: _market() for u in uni}, fail={bad})
    ctx.call_s = 2.7
    assert _tick(ctx, NOW_CLOSE + 37, dict(INPUTS)) == [] and ctx.state.last() is None     # discarded
    n = len(ctx.calls)
    assert _tick(ctx, NOW_CLOSE + 337, dict(INPUTS)) == [] and ctx.state.last() is None    # discarded too ...
    assert [c[1] for c in ctx.calls[n:] if c[0] == "market_get_asset_data"] == uni[70:] + [bad]
    assert ctx.summary.startswith("Decided 1h close 04 Dec 12:00 UTC: gate ON") and "(80 mkts)" in ctx.summary
    for at in (637, 937):                                               # ... but the gate and readings are kept
        n = len(ctx.calls)
        assert _tick(ctx, NOW_CLOSE + at, dict(INPUTS)) == []
        assert [c[1] for c in ctx.calls[n:] if c[0] == "market_get_asset_data"] == [bad]
    n = len(ctx.calls)
    assert _tick(ctx, NOW_CLOSE + 1237, dict(INPUTS)) == [] and len(ctx.calls) == n     # past the window: waits
    base4 = {u: _market()["4h"] for u in uni}                           # the next close, same 4h bar
    ctx.markets = {u: dict(_market(now=NOW_CLOSE + H), **{"4h": base4[u]}) for u in uni}
    ctx.markets[uni[0]] = dict(_market(stretch=4.0, now=NOW_CLOSE + H), **{"4h": base4[uni[0]]})
    n = len(ctx.calls)
    out = _tick(ctx, NOW_CLOSE + H + 37, dict(INPUTS))
    reads = [c[1] for c in ctx.calls[n:] if c[0] == "market_get_asset_data"]
    assert ctx.calls[n][0] == "strategy_get_clearinghouse_state"       # the account first, no gate reads
    assert reads == uni[:70] and [(s["asset"], s["direction"]) for s in out] == [(uni[0], "SHORT")]
    rec = ctx.state.last()
    assert rec["gate"]["n"] == 80 and rec["retry"] == [bad] + uni[70:] and rec["lastSig"] == {uni[0].upper(): (NOW_CLOSE) * 1000}


def test_a_close_seen_only_on_discarded_ticks_still_counts():
    """The fake box's stuck run (one market always failing): every decided tick without a signal was discarded,
    so the book holding SOL never reached ctx.state, its close went unseen, and SOL went out again inside the
    2 hours the runtime refuses it. The scanner starts from its own last record, so the close counts."""
    base4 = {u: _market()["4h"] for u in UNI}

    def hour(k):
        m = {u: dict(_market(now=NOW_CLOSE + k * H), **{"4h": base4[u]}) for u in UNI}
        m["SOL"] = dict(_market(stretch=4.0, now=NOW_CLOSE + k * H), **{"4h": base4["SOL"]})
        return m

    ctx = _Ctx(hour(0), held={"SOL": "SHORT"}, fail={"DOGE"})
    assert _tick(ctx, NOW_CLOSE + 90) == [] and ctx.state.last() is None    # SOL held; DOGE failed: discarded
    ctx.held = {}                                                       # SOL closes in the next hour
    for k in (1, 2):
        ctx.markets = hour(k)
        assert _tick(ctx, NOW_CLOSE + k * H + 90) == [] and ctx.state.last() is None, k
    ctx.markets = hour(3)
    assert [s["asset"] for s in _tick(ctx, NOW_CLOSE + 3 * H + 90)] == ["SOL"]   # 2 hours after the close
    assert ctx.state.last()["closed"] == {"SOL": NOW_CLOSE * 1000}


def test_at_58_s_a_read_the_gate_is_read_within_two_hours_of_the_4h_close():
    """Ignas, 4 Dec (1243, 1b): at 58 s a read a tick starts 3 market reads after its account read, so the four
    ticks inside the window read 12 of the 73 markets the gate needs (of 81), and before this fix the gate was
    never read. Gate reads now go on past the window, 4 a tick with no account read and nothing sent: the gate
    is read 1 h 40 min after the 4h close, and the bar's third 1h close decides with it. Every tick ends inside
    its timeout."""
    uni = list(INPUTS["universe"])
    ctx = _Ctx({u: _market() for u in uni})
    ctx.call_s = 58.0
    t4, known = (NOW_CLOSE - H4) * 1000, None
    for at in range(37, 2 * H, 300):
        n, start, ctx.starts = len(ctx.calls), ctx.clock, []
        assert _tick(ctx, NOW_CLOSE + at, dict(INPUTS)) == []
        assert not ctx.starts or max(ctx.starts) - start + scan._CALL_S + scan._AFTER_S <= scan._TICK_S
        if known is None:
            kinds = [c[0] for c in ctx.calls[n:]]
            inside = at % H <= scan._MAX_DELAY_S
            assert kinds == (["strategy_get_clearinghouse_state"] + ["market_get_asset_data"] * 3 if inside
                             else ["market_get_asset_data"] * 4), at
            if (ctx.state.last() or {}).get("gate", {}).get("t4") == t4:
                known = at
    assert known == H + 2437                                            # 1 h 40 min 37 s after the 4h close
    base4 = {u: _market()["4h"] for u in uni}
    ctx.markets = {u: dict(_market(now=NOW_CLOSE + 2 * H), **{"4h": base4[u]}) for u in uni}
    ctx.markets[uni[0]] = dict(_market(stretch=4.0, now=NOW_CLOSE + 2 * H), **{"4h": base4[uni[0]]})
    out = _tick(ctx, NOW_CLOSE + 2 * H + 37, dict(INPUTS))
    assert [(s["asset"], s["direction"]) for s in out] == [(uni[0], "SHORT")]
    assert ctx.state.last()["gate"]["n"] == 76 and ctx.state.last()["gate"]["t4"] == t4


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


def test_a_market_without_the_new_4h_bar_is_read_again_after_the_rest():
    """The gate takes a market once its reading holds the 4h bar that just closed. One that lags is read again,
    after every market not tried yet: at 60 s a read (3 reads a tick inside the window, 4 past it) the window
    reads each market once, 10 of 12 hold the bar, 11 are needed, and the first tick past it reads the two."""
    mk = {u: _market() for u in UNI}
    mk["ETH"], mk["XRP"] = _stale(mk["ETH"]), _stale(mk["XRP"])
    ctx = _Ctx(mk)
    ctx.call_s = float(scan._CALL_S)
    read = []
    for at in (37, 337, 637, 937):
        n = len(ctx.calls)
        assert _tick(ctx, NOW_CLOSE + at) == []
        read += [c[1] for c in ctx.calls[n:] if c[0] == "market_get_asset_data"]
        if at == 37:
            assert ctx.state.last()["gatePart"]["seen"] == ["BTC", "SOL"] and "ETH" in ctx.state.last()["pending"]
            ctx.markets["ETH"] = _market()                              # its bar arrives; read again after the rest
    assert read == UNI and len(ctx.state.last()["gatePart"]["seen"]) == 10
    ctx.markets["XRP"] = _market()
    n = len(ctx.calls)
    assert _tick(ctx, NOW_CLOSE + 1237) == []
    assert ctx.calls[n:] == [("market_get_asset_data", "ETH"), ("market_get_asset_data", "XRP")]
    assert ctx.state.last()["gate"]["n"] == 12


def test_gate_progress_carries_past_the_window_into_the_next_1h_close():
    """16 markets at 60 s a read: the window's four ticks read 3 each after the account read, 12, short of the
    15 the gate needs. The first tick past the window reads the other 4 with no account read and reads the gate;
    the next 1h close of the same 4h bar decides with it from its first tick."""
    uni = UNI + ["ADA", "BNB", "LTC", "TRX"]
    inputs = _inputs(universe=uni, maxLev={u: 10 for u in uni})
    ctx = _Ctx({u: _market() for u in uni})
    ctx.call_s = float(scan._CALL_S)
    for at in (37, 337, 637, 937):
        assert _tick(ctx, NOW_CLOSE + at, inputs) == []
    assert len(ctx.state.last()["gatePart"]["seen"]) == 12
    n, start, ctx.starts = len(ctx.calls), ctx.clock, []
    assert _tick(ctx, NOW_CLOSE + 1237, inputs) == []
    assert ctx.calls[n:] == [("market_get_asset_data", u) for u in ("ADA", "BNB", "LTC", "TRX")]
    assert max(ctx.starts) - start + scan._CALL_S + scan._AFTER_S <= scan._TICK_S
    g = ctx.state.last()["gate"]
    assert g["on"] is True and g["n"] == 16
    base4 = {u: _market()["4h"] for u in uni}                           # the same 4h bars, an hour later
    ctx.markets = {u: dict(_market(now=NOW_CLOSE + H), **{"4h": base4[u]}) for u in uni}
    ctx.markets["SOL"] = dict(_market(stretch=-4.0, now=NOW_CLOSE + H), **{"4h": base4["SOL"]})
    n = len(ctx.calls)
    out = _tick(ctx, NOW_CLOSE + H + 37, inputs)
    assert [c[1] for c in ctx.calls[n:] if c[0] == "market_get_asset_data"] == ["BTC", "ETH", "SOL"]
    assert [(s["asset"], s["direction"]) for s in out] == [("SOL", "LONG")]
    rec = ctx.state.last()
    assert rec["gate"] == g and rec["done"] is False and len(rec["retry"]) == 13


def test_a_stale_series_counts_as_missing_in_one_tick():
    """Ignas, 4 Dec (1243, scan.py:239), with his numbers: all 81 reads succeed, but 71 markets send 4h candles
    that end before the bar that just closed. The ten current ones read .02 against a .01 median, and counting
    the stale 71 as read let those ten turn the gate ON for the whole 4h bar. With their current bars (.001) the
    universe reads .00335: OFF. A stale series now counts as missing, so there is no gate until 90% of the
    universe holds the bar; the next tick reads only the markets that did not."""
    uni = list(INPUTS["universe"])
    hot, calm = uni[:10], uni[10:]
    mk = {u: _with_4h(_market(stretch=4.0 if u == "SOL" else 0.0), [1.0] * 178 + [15.0]) for u in hot}
    full = {u: _with_4h(_market(), [1.0] * 165 + [0.1] * 14) for u in calm}
    mk.update({u: _stale(full[u]) for u in calm})
    ctx = _Ctx(mk)
    assert _tick(ctx, NOW_CLOSE + 90, dict(INPUTS)) == []               # SOL's stretch is not faded on ten markets
    rec = ctx.state.last()
    assert rec["gathering"] is True and rec["gate"] == {} and sorted(rec["gatePart"]["seen"]) == sorted(hot)
    assert ctx.summary.startswith("Gate not read yet: 10 of 81 markets hold the 4h bar")
    ctx.markets.update(full)                                            # the 71 send the bar
    n = len(ctx.calls)
    assert _tick(ctx, NOW_CLOSE + 390, dict(INPUTS)) == []
    assert [c[1] for c in ctx.calls[n:] if c[0] == "market_get_asset_data"] == calm
    g = ctx.state.last()["gate"]
    assert g["on"] is False and g["n"] == 81 and math.isclose(g["med"], .01, rel_tol=1e-9)
    assert math.isclose(g["avg"], (10 * .02 + 71 * .001) / 81, rel_tol=1e-6)


def test_a_stale_series_counts_as_missing_when_the_gate_is_read_over_ticks():
    """The same rule when the gate's reads span ticks (a cold start at 2.7 s a read: 70 market reads a tick).
    Nine markets keep sending 4h candles without the bar that just closed: they are read again and never
    counted, so 72 of 81 hold the bar, 73 are needed, and nothing is sent although the current markets alone
    read the gate ON. Once the nine send the bar, the next tick reads only them and decides."""
    uni = list(INPUTS["universe"])
    lag = uni[60:69]                                                    # read on the first tick
    mk = {u: _market() for u in uni}
    mk[uni[0]] = _market(stretch=4.0)
    fixed = {u: mk[u] for u in lag}
    mk.update({u: _stale(mk[u]) for u in lag})
    ctx = _Ctx(mk)
    ctx.call_s = 2.7
    for k, at in enumerate((37, 337, 637)):
        assert _tick(ctx, NOW_CLOSE + at, dict(INPUTS)) == []
        rec = ctx.state.last()
        assert rec["gathering"] is True and not set(lag) & set(rec["gatePart"]["seen"])
        assert len(rec["gatePart"]["seen"]) == (61 if k == 0 else 72)
    assert ctx.summary.startswith("Gate not read yet: 72 of 81 markets hold the 4h bar") and "73 needed" in ctx.summary
    ctx.markets.update(fixed)
    n = len(ctx.calls)
    out = _tick(ctx, NOW_CLOSE + 937, dict(INPUTS))
    assert [c[1] for c in ctx.calls[n:] if c[0] == "market_get_asset_data"] == lag
    assert [(s["asset"], s["direction"]) for s in out] == [(uni[0], "SHORT")]
    assert ctx.state.last()["gate"]["n"] == 81 and ctx.state.last()["done"] is True


def test_a_market_missing_older_bars_is_read_again_for_those_bars_only():
    """Ignas, 4 Dec (1243, scan.py:259): a market already in the gate's totals was never read again, so a hole
    in its older 4h bars could not fill. The median uses only 4h bars that 90% of the universe holds: two of
    twelve markets sending 115 4h bars leave the oldest 50 of the 150 in ten markets (eleven needed), so there
    is no gate. The scanner keeps which bars each market lacks and reads only those markets again, adding the
    bars they lacked and nothing twice: the gate equals one read of the final candles."""
    mk = {u: _market() for u in UNI}
    mk["SOL"] = _market(stretch=4.0)
    for u in ("ETH", "XRP"):
        mk[u] = dict(mk[u], **{"4h": mk[u]["4h"][-116:]})              # 115 closed 4h bars and the forming one
    ctx = _Ctx(mk)
    assert _tick(ctx, NOW_CLOSE + 90) == []
    rec = ctx.state.last()
    assert rec["gathering"] is True and len(rec["gatePart"]["seen"]) == 12
    assert {u: (min(v), max(v), len(v)) for u, v in rec["gatePart"]["gaps"].items()} == {
        "ETH": (101, 150, 50), "XRP": (101, 150, 50)}
    assert ctx.summary.startswith("Gate not read yet: 50 of the 150 4h bars before the one closing")
    ctx.markets["XRP"] = _market()                                      # XRP's full history arrives
    n = len(ctx.calls)
    assert [s["asset"] for s in _tick(ctx, NOW_CLOSE + 390)] == ["SOL"]
    assert [c[1] for c in ctx.calls[n:] if c[0] == "market_get_asset_data"] == ["ETH", "XRP"]
    g = ctx.state.last()["gate"]
    once = _Ctx(dict(ctx.markets))                                      # one read of the same candles
    _tick(once, NOW_CLOSE + 90)
    g1 = once.state.last()["gate"]
    assert g["n"] == g1["n"] == 12 and g["on"] is g1["on"] is True
    assert math.isclose(g["avg"], g1["avg"], rel_tol=1e-12) and math.isclose(g["med"], g1["med"], rel_tol=1e-12)


def test_the_window_is_checked_again_after_the_reads():
    """Ignas, 4 Dec (1243, scan.py:289): a tick that starts inside the 20 minutes after the close can finish its
    reads after them, and the runtime then gave each signal another 600 s (default_signal_validity_seconds).
    The clock is read again once the whole batch is built: past the window nothing is sent and the bar is still
    decided; inside it every signal carries valid_for_seconds, the time left, so it expires with the window."""
    mk = {u: _market() for u in UNI}
    mk["SOL"] = _market(stretch=4.0)
    mk["xyz:NVDA"] = _market(stretch=-4.0)
    ctx = _Ctx(mk)
    ctx.call_s = 2.0                                                    # 13 calls: the reads take 26 s
    assert _run(ctx, NOW_CLOSE + 1185) == []                            # starts 19:45 after the close, ends 20:11
    rec = ctx.state.last()
    assert rec["done"] is True and rec["signals"] == [] and rec["lastSig"] == {} and rec["gate"]["on"] is True
    assert "not sent" in ctx.summary
    n = len(ctx.calls)
    assert _run(ctx, NOW_CLOSE + 1190) == [] and len(ctx.calls) == n    # the bar is decided: no reads again
    early = _Ctx(mk)
    early.call_s = 2.0
    out = _run(early, NOW_CLOSE + 1160)                                 # ends 19:46 after the close
    assert [(s["asset"], s["valid_for_seconds"]) for s in out] == [("SOL", 14), ("xyz:NVDA", 14)]
    assert all(type(s["valid_for_seconds"]) is int for s in out)       # the scaffold rejects anything but an int
    ctx.markets = {u: _market(now=NOW_CLOSE + H) for u in UNI}          # the next close, SOL still stretched:
    ctx.markets["SOL"] = _market(stretch=4.0, now=NOW_CLOSE + H)        # what was not sent never counted
    assert [s["asset"] for s in _run(ctx, NOW_CLOSE + H + 90)] == ["SOL"]


def _late_1h(m):
    """m as a feed that has not sent the newest hourly candle yet: the 1h bar that just closed is missing."""
    return dict(m, **{"1h": m["1h"][:-2] + m["1h"][-1:]})


def _next_close_with_sol_late(ctx):
    """A cached ON gate from NOW_CLOSE's 1h close, then the next close (same 4h bar): SOL's newest 1h candle,
    a 4% stretch, is not in its successful read at +37 s. Returns SOL's full markets for when it arrives."""
    base4 = {u: _market()["4h"] for u in UNI}
    assert _tick(ctx, NOW_CLOSE + 90) == [] and ctx.state.last()["gate"]["on"] is True
    ctx.markets = {u: dict(_market(now=NOW_CLOSE + H), **{"4h": base4[u]}) for u in UNI}
    sol = dict(_market(stretch=4.0, now=NOW_CLOSE + H), **{"4h": base4["SOL"]})
    ctx.markets["SOL"] = _late_1h(sol)
    assert _tick(ctx, NOW_CLOSE + H + 37) == []
    return sol


def test_a_read_without_the_newest_1h_close_is_read_again_inside_the_window():
    """Ignas, 4 Dec (#1248): "Can Snapback retry a successful SOL read missing the newest hourly candle?" With a
    cached ON gate, SOL's read at +37 s succeeds without the 1h close it would fade, and the candle arrives by
    +337 s. The read stays on the hour's list, so the next tick reads SOL again and the setup goes out."""
    ctx = _Ctx({u: _market() for u in UNI})
    sol = _next_close_with_sol_late(ctx)
    assert ctx.state.last()["retry"] == ["SOL"] and ctx.state.last()["done"] is False
    ctx.markets["SOL"] = sol                                            # the candle arrives
    n = len(ctx.calls)
    out = _tick(ctx, NOW_CLOSE + H + 337)
    assert [c[1] for c in ctx.calls[n:] if c[0] == "market_get_asset_data"] == ["SOL"]
    assert [(s["asset"], s["direction"]) for s in out] == [("SOL", "SHORT")]
    assert ctx.state.last()["done"] is True


def test_a_newest_1h_close_that_never_arrives_ends_with_the_window():
    """The same read, and the candle never arrives: SOL is read again on each tick inside the 20 minutes, nothing
    is sent, and past them the hour is over (no more reads until the next close)."""
    ctx = _Ctx({u: _market() for u in UNI})
    _next_close_with_sol_late(ctx)
    for at in (337, 637, 937):
        n = len(ctx.calls)
        assert _tick(ctx, NOW_CLOSE + H + at) == []
        assert [c[1] for c in ctx.calls[n:] if c[0] == "market_get_asset_data"] == ["SOL"], at
    n = len(ctx.calls)
    assert _tick(ctx, NOW_CLOSE + H + 1237) == [] and len(ctx.calls) == n
    assert ctx.summary.startswith("Waiting for the next 1h close")


def test_a_read_without_the_newest_1h_close_is_read_again_while_the_gate_is_read():
    """The same on a cold gate read over two ticks (2.7 s a read): SOL's reading without the newest 1h close is
    not kept for the decision, so the second tick reads it again after the 11 markets the first did not reach."""
    uni = list(INPUTS["universe"])
    mk = {u: _market() for u in uni}
    sol = _market(stretch=4.0)
    mk["SOL"] = _late_1h(sol)
    ctx = _Ctx(mk)
    ctx.call_s = 2.7
    assert _tick(ctx, NOW_CLOSE + 37, dict(INPUTS)) == []
    assert ctx.state.last()["gathering"] is True and ctx.state.last()["pending"]["SOL"]["has1"] is False
    ctx.markets["SOL"] = sol
    n = len(ctx.calls)
    out = _tick(ctx, NOW_CLOSE + 337, dict(INPUTS))
    assert [c[1] for c in ctx.calls[n:] if c[0] == "market_get_asset_data"] == uni[70:] + ["SOL"]
    assert [(s["asset"], s["direction"]) for s in out] == [("SOL", "SHORT")]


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
        assert out[0]["valid_for_seconds"] == scan._MAX_DELAY_S


def test_vol_mode_sizes_leverage_from_one_days_sigma():
    mk = {u: _market() for u in UNI}
    mk["SOL"] = _market(stretch=4.0)
    out = _run(_Ctx(mk), NOW_CLOSE + 90, _inputs(stopMode="vol"))
    assert len(out) == 1 and isinstance(out[0]["leverage"], int) and 1 <= out[0]["leverage"] <= 10
