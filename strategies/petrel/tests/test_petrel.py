"""Petrel: the storm-gated, self-calibrating failed-breakout fade, pinned.

1. The runtime inputs ARE the strategy: the 81 markets with their max leverage, the rule's numbers, equal
   risk (5% margin x the 20% ROE stop = 1% of the account), and the numbers the scanner and the DSL must
   agree on.
2. The DSL decides every exit: no clock cut is enabled; the ladder only ever locks a gain.
3. The math on small synthetic candles: finished bars only, the UTC 4h baseline 72 hours back, the sweep
   both ways, the stop, the hypothetical trade's stop/ladder/gap at the leverage its signal carries (the
   capped, whole leverage's 20% ROE stop, not the rule's raw distance), the switch's windows, the leverage.
4. The scanner: one computation per closed hour (with no scanner memory, only the first tick after the
   close decides), a cold start sits out, a held market is never sent,
   never a fourth position on one side (signals sent earlier in the hour that the book does not show yet
   count), no signal without a fresh account read (an answer with success=false or no account section is
   no book, never an empty one), signals only in the
   first 20 minutes after the close (checked again after the reads, and each expires with the window),
   the worst-case tick ends inside the timeout and the markets it did not reach are read by the next tick
   (81 markets at 3 s a read all trade), a failed or stale read never stops the others, a read without the
   new hour is read again inside the window, a market the window left unread is read first the hour after,
   the ledger reaches a real exit, the dry run reads.

Run: python3 -B -m pytest strategies/petrel/tests -q
"""
import copy
import json
import math
import os
import random
import sys

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "main", "scanners"))

import scan  # noqa: E402
import scoring  # noqa: E402

RUNTIME = yaml.safe_load(open(os.path.join(HERE, "..", "main", "runtime.yaml"), encoding="utf-8"))
MANIFEST = yaml.safe_load(open(os.path.join(HERE, "..", "strategy.yaml"), encoding="utf-8"))
SIGNALS = next(s for s in RUNTIME["scanners"] if s["name"] == "petrel_main_signals")
INPUTS = dict(SIGNALS["inputs"])
DSL = RUNTIME["exit"]["dsl_preset"]
H = 3600000
H4 = 4 * H
# an hour that closes on a UTC 4h boundary: bar 2026-11-30 11:00, closing at 12:00
BAR = 1796036400000
assert (BAR + H) % H4 == 0


# ── 1. the inputs are the strategy ───────────────────────────────────────────────────────

def test_the_universe_and_its_leverage_caps():
    u = INPUTS["universe"]
    assert len(u) == len(set(u)) == 81
    assert set(INPUTS["maxLev"]) == set(u)
    assert all(isinstance(v, int) and v >= 1 for v in INPUTS["maxLev"].values())
    assert sum(1 for a in u if a.startswith("xyz:")) == 51                  # HIP-3 names carry the prefix
    assert MANIFEST["catalog"]["assets"] == u           # the catalog names the markets, so a named ask finds it
    assert MANIFEST["catalog"]["leverage_max"] == scan._LEV_CEILING == 20
    assert MANIFEST["catalog"]["max_slots"] == RUNTIME["strategy"]["slots"] == 4


def test_equal_risk_and_the_stop_the_scanner_sizes_is_the_stop_the_dsl_enforces():
    assert INPUTS["maxLossRoe"] == DSL["phase1"]["max_loss_pct"] == 20
    assert INPUTS["marginPct"] == RUNTIME["strategy"]["margin_pct"] == 100 / INPUTS["maxLossRoe"]   # 1% at the stop
    assert DSL["phase1"]["enabled"] is False


def test_the_rule_numbers():
    assert (INPUTS["rangeBars"], INPUTS["pierceSigma"], INPUTS["bufferSigma"], INPUTS["stopFloorSigma"],
            INPUTS["vsMin"]) == (24, 0.25, 0.25, 0.5, 1.3)
    assert (INPUTS["switchEnabled"], INPUTS["switchLookDays"], INPUTS["switchSeenDays"], INPUTS["switchEdgeR"],
            INPUTS["switchMinSamples"]) == (True, 6, 6.5, 0.1, 5)
    # every knob a variation needs is a plain value (simulation settings only take plain values)
    for k in ("switchEnabled", "switchLookDays", "switchSeenDays", "stopFloorSigma", "switchEdgeR", "vsMin"):
        assert isinstance(INPUTS[k], (bool, int, float))


# ── 2. the DSL decides every exit ────────────────────────────────────────────────────────

def test_no_clock_closes_anything():
    for cut in ("hard_timeout", "weak_peak_cut", "dead_weight_cut"):
        assert DSL[cut]["enabled"] is False, f"{cut} must stay off: the DSL decides every exit"


def test_the_ladder_and_the_switch_model_the_same_exit():
    tiers = [(t["trigger_pct"], t["lock_hw_pct"]) for t in DSL["phase2"]["tiers"]]
    assert tiers == [(20, 10), (40, 50), (60, 85)]
    assert [(a, b) for a, b in scoring.LADDER_ROE] == tiers                  # the switch replays this exit
    assert scoring.ladder_r(DSL["phase1"]["max_loss_pct"]) == ((1.0, 10.0), (2.0, 50.0), (3.0, 85.0))


def test_the_tick_budget_and_the_gates():
    # The runtime discards a tick that outlives timeout_seconds; one read is at most 2 x 30 s with the
    # scaffold's default single retry, which the recipe does not raise.
    assert scan._TICK_S == SIGNALS["timeout_seconds"] == 240 < SIGNALS["interval_seconds"]
    assert "mcp_call_retries" not in SIGNALS and scan._CALL_S >= 60 and scan._AFTER_S >= 10
    assert INPUTS["maxSameSide"] == 3                                       # as in the replay's book
    rails = RUNTIME["risk"]["guard_rails"]
    assert rails == {"per_asset_cooldown_seconds": 7200}                    # no halt that latches
    assert SIGNALS["state_history_max_count"] >= 1                          # the ledger lives in ctx.state


# ── 3. the math ──────────────────────────────────────────────────────────────────────────

def _series(end_bar, hours=800, calm=0.002, storm=0.008, storm_hours=72, seed=7):
    rnd = random.Random(seed)
    rows, px = [], 100.0
    for k in range(hours):
        sig = storm if k >= hours - storm_hours else calm
        c = px * math.exp(rnd.gauss(0.0, sig))
        rows.append({"t": end_bar - (hours - 1 - k) * H, "o": px, "h": max(px, c) * (1 + sig / 4),
                     "l": min(px, c) * (1 - sig / 4), "c": c})
        px = c
    return rows


def _sweep(rows, d=1, depth=0.05):
    win, last = rows[-25:-1], dict(rows[-1])
    if d > 0:
        lo_n = min(b["l"] for b in win)
        last.update(o=rows[-2]["c"], l=lo_n * (1 - depth), c=lo_n * 1.002)
        last["h"] = max(last["o"], last["c"]) * 1.001
    else:
        hi_n = max(b["h"] for b in win)
        last.update(o=rows[-2]["c"], h=hi_n * (1 + depth), c=hi_n * 0.998)
        last["l"] = min(last["o"], last["c"]) * 0.999
    return rows[:-1] + [last]


def _answer(rows, now_ms):
    """What market_get_asset_data answers at now_ms with no candle_limit: the candle holding now-7d
    (1h) / now-30d (4h) through the one forming, prices as strings."""
    lo1 = ((now_ms - 168 * H) // H) * H
    c1 = [{"t": r["t"], "T": r["t"] + H - 1, "o": repr(r["o"]), "h": repr(r["h"]), "l": repr(r["l"]),
           "c": repr(r["c"]), "v": "1", "n": 1} for r in rows if lo1 <= r["t"] <= now_ms]
    lo4, by = ((now_ms - 720 * H) // H4) * H4, {}
    for r in rows:
        b = (r["t"] // H4) * H4
        if lo4 <= b and r["t"] <= now_ms:
            by.setdefault(b, []).append(r)
    c4 = [{"t": b, "T": b + H4 - 1, "o": repr(g[0]["o"]), "h": repr(max(x["h"] for x in g)),
           "l": repr(min(x["l"] for x in g)), "c": repr(g[-1]["c"]), "v": "4", "n": 4}
          for b, g in sorted(by.items())]
    return {"1h": c1, "4h": c4}


def test_finished_rows_drop_the_bar_still_forming_and_read_strings():
    rows = _series(BAR + H, hours=5)                       # the last row opened at BAR + 1h: forming
    ans = _answer(rows, BAR + H + 60_000)
    fin = scoring.finished_rows(ans["1h"], 3600, (BAR + H) / 1000 + 60)
    assert fin[-1]["t"] == BAR and all(isinstance(r["c"], float) for r in fin)
    assert scoring.finished_rows([{"t": BAR, "o": "x", "h": "1", "l": "1", "c": "1"}, "junk"], 3600, 1e12) == []


def test_the_baseline_is_utc_4h_returns_ending_72_hours_before_the_bar():
    closes = [(BAR + H - k * H4, 100.0 * (1.01 if k % 2 else 0.99)) for k in range(200, -1, -1)]
    base, n = scoring.base_sigma(closes, BAR + H)
    end = BAR + H - 72 * H                                   # the bar closes on a boundary
    used = [c for x, c in closes if end - 180 * H4 <= x <= end]
    rets = [math.log(b / a) for a, b in zip(used, used[1:])]
    assert n == 180 and abs(base - scoring.pstdev(rets) / 2) < 1e-15
    # an hour closing between boundaries uses the boundary before it
    assert scoring.base_sigma(closes, BAR + 2 * H) == scoring.base_sigma(closes, BAR + H)
    # too little history is no reading at all
    assert scoring.base_sigma(closes[-120:], BAR + H)[0] is None


def test_the_sweep_both_ways_and_nothing_without_a_storm():
    p = scan._params(INPUTS)
    for d in (1, -1):
        h = scoring.contiguous_tail(_sweep(_series(BAR, hours=168), d=d), H)
        c = scoring.candidate(h, len(h) - 1, base=0.0025, p=p)
        assert c and c["d"] == d and c["vs"] >= p["vsMin"] and c["score"] > p["pierceSigma"]
        assert scoring.candidate(h, len(h) - 1, base=1.0, p=p) is None      # calm: VS far under 1.3
    calm = scoring.contiguous_tail(_series(BAR, hours=168), H)
    assert scoring.candidate(calm, len(calm) - 1, base=0.0025, p=p) is None   # a storm but no sweep


def test_the_stop_sits_beyond_the_extreme_and_at_least_half_a_day_away():
    r = scoring.risk_of(100.0, 1, 99.0, 0.02, 0.25, 0.5)
    assert abs(r - (100.0 / (99.0 * (1 - 0.25 * 0.02)) - 1)) < 1e-12
    assert scoring.risk_of(100.0, 1, 99.99, 0.02, 0.25, 0.5) == 0.5 * 0.02   # the floor binds


def test_the_hypothetical_trade_steps_like_the_exit():
    ladder = scoring.ladder_r(20)
    tr = scoring.open_trade({"t0": 0, "d": 1, "lev": 8}, 100.0, 20)
    risk = tr["risk"]
    assert risk == 0.025 and abs(tr["stop"] - 97.5) < 1e-9            # 20% ROE at 8x: 2.5% of price
    hi = 100 * (1 + 2.2 * risk)                              # reaches 2.2R: the 2R tier keeps 50%
    assert scoring.step_trade(tr, {"o": 100.0, "h": hi, "l": 99.9, "c": hi}, ladder) is None
    assert abs(tr["stop"] - 100 * (1 + 0.5 * 2.2 * risk)) < 1e-9
    g = scoring.step_trade(tr, {"o": hi, "h": hi, "l": 90.0, "c": 91.0}, ladder)
    assert abs(g - 0.5 * 2.2) < 1e-9                         # out at the floor: +1.1R
    tr2 = scoring.open_trade({"t0": 0, "d": -1, "lev": 5}, 100.0, 20)
    gap = 100 * (1 + 3 * tr2["risk"])                        # opens through the stop: filled at the open
    assert abs(scoring.step_trade(tr2, {"o": gap, "h": gap, "l": gap, "c": gap}, ladder) + 3.0) < 1e-9
    assert scoring.net_r(1.0, 0.02, True) == 1.0 - 0.0011 / 0.02


def test_the_switch_replays_the_exit_the_capped_leverage_can_realize():
    """Ignas's example on #1246: entry 100, the rule's stop 2% away, a market capped at 3x. The signal carries
    3x, so the live stop is 20% ROE = 6.667% of price and the first tier arms at +6.667%; a rise to 104 is
    +12% ROE and arms nothing. The hypothetical trade must replay that, not the 2% stop the rule asked for
    (98, with a +2R floor armed at 102 by the same rise): the switch's evidence is what live can realize."""
    ladder = scoring.ladder_r(20)
    lev = scoring.leverage_for(0.02, 20, 3)
    assert lev == 3                                          # 20% / 2% = 10x, capped at the market's 3x
    live = scoring.open_trade({"t0": 0, "d": 1, "lev": lev}, 100.0, 20)
    assert abs(live["stop"] - 93.3333333) < 1e-6
    rise = {"o": 100.0, "h": 104.0, "l": 99.5, "c": 103.5}
    assert scoring.step_trade(live, rise, ladder) is None
    assert abs(live["stop"] - 93.3333333) < 1e-6 and abs(live["hw"] - 0.6) < 1e-9     # +12% ROE: no tier
    # what the PR head replayed: the rule's 2% stop, where the same rise is +2R and arms a floor at 102
    raw = scoring.open_trade({"t0": 0, "d": 1, "lev": 10}, 100.0, 20)
    assert raw["risk"] == 0.02 and scoring.step_trade(raw, dict(rise), ladder) is None
    assert abs(raw["stop"] - 102.0) < 1e-9
    dip = {"o": 103.0, "h": 103.2, "l": 101.0, "c": 101.5}
    assert abs(scoring.step_trade(raw, dict(dip), ladder) - 1.0) < 1e-9    # the raw replay banks +1R here ...
    assert scoring.step_trade(live, dip, ladder) is None                 # ... the live position is still open
    fall = {"o": 101.5, "h": 101.6, "l": 93.0, "c": 93.5}
    assert abs(scoring.step_trade(live, fall, ladder) + 1.0) < 1e-9      # and its stop is the 20% ROE one: -1R


def test_the_switch_reads_only_trades_closed_before_the_bar_inside_its_windows():
    D = scoring.DAY_MS
    T = 100 * D
    rows = [[T - 2 * D, T - 1 * D, 0.5, "A", "L"]] * 5
    assert scoring.switch_state(rows, T, 6, 6.5, 0.1, 5) == (True, 5, 0.5)
    assert scoring.switch_state(rows[:4], T, 6, 6.5, 0.1, 5)[0] is False     # too few
    assert scoring.switch_state([[T - 2 * D, T, 9.0, "A", "L"]] + rows, T, 6, 6.5, 0.1, 5)[1] == 5  # closed AT the bar: not yet
    assert scoring.switch_state([[T - 7 * D, T - 1 * D, 9.0, "A", "L"]] + rows, T, 6, 6.5, 0.1, 5)[1] == 5  # opened too long ago
    assert scoring.switch_state([[T - 6.4 * D, T - 6.1 * D, 9.0, "A", "L"]] + rows, T, 6, 6.5, 0.1, 5)[1] == 5  # closed too long ago
    assert scoring.switch_state([[T - 2 * D, T - D, 0.1, "A", "L"]] * 5, T, 6, 6.5, 0.1, 5)[0] is False  # must be ABOVE the edge


def test_leverage_puts_the_stop_nearest_the_signal_distance():
    # whole leverage only (the venue's rule): of the two around 20% / risk, the nearer stop distance
    assert scoring.leverage_for(0.013, 20, 20) == 15         # 15.4 -> 15: stop 1.33% (2.6% wide) beats 1.25%
    assert scoring.leverage_for(0.07, 20, 20) == 3           # 2.86 -> 3: stop 6.67% (4.8% tight) beats 10%
    assert scoring.leverage_for(0.1723, 20, 20) == 1         # 1.16 -> 1: stop 20% (16% wide) beats 10%
    assert scoring.leverage_for(0.08, 20, 20) == 3           # 2.5 -> 3: stop 6.67% (17% tight) beats 10% (25% wide)
    assert scoring.leverage_for(0.002, 20, 10) == 10         # capped at the market's maximum
    assert scoring.leverage_for(0.002, 20, 50) == 50 and min(50, scan._LEV_CEILING) == 20
    assert scoring.leverage_for(0.4, 20, 10) == 1            # never under 1x
    assert scoring.has_split([100, 101, 12.6]) and not scoring.has_split([100, 130, 100])


def test_max_leverage_is_an_input_that_ships_as_the_old_ceiling():
    assert INPUTS["maxLeverage"] == scan._LEV_CEILING == MANIFEST["catalog"]["leverage_max"] == 20
    assert scan._params(INPUTS)["maxLeverage"] == scan._params({})["maxLeverage"] == 20
    for bad in (None, "", "abc", 0, -3, 0.5, float("nan"), float("inf"), True):   # unreadable -> 20
        assert scan._params({"maxLeverage": bad})["maxLeverage"] == 20, bad
    assert scan._params({"maxLeverage": 7.9})["maxLeverage"] == 7                   # whole leverage only


def test_max_leverage_moves_the_cap_and_the_recipe_and_venue_caps_still_hold():
    """A 0.2% stop wants 100x. The cap is maxLeverage, then the recipe's maxLev, then the venue's max_leverage."""
    def lev(asset, venue, max_leverage):
        ceiling = scan._params({"maxLeverage": max_leverage})["maxLeverage"]
        return scoring.leverage_for(0.002, 20, scan._cap(asset, INPUTS["maxLev"], {"max_leverage": venue}, ceiling))
    assert lev("BTC", 40, 20) == 20 == scoring.leverage_for(0.002, 20, scan._cap("BTC", INPUTS["maxLev"], {"max_leverage": 40}))
    assert lev("BTC", 40, 5) == 5
    assert lev("BTC", 40, 30) == 30
    assert lev("BTC", 40, 60) == 40                          # the recipe's maxLev (and the venue) still cap
    assert lev("xyz:GOLD", 25, 60) == 25
    assert lev("BTC", 10, 30) == 10                          # the venue's own max wins when it is lower


# ── 4. the scanner ───────────────────────────────────────────────────────────────────────

class _State:
    def __init__(self):
        self.log = []

    def last(self):
        return copy.deepcopy(self.log[-1]) if self.log else None

    def append(self, d):
        self.log.append(json.loads(json.dumps(d)))          # what a restart reads back

    def __len__(self):
        return len(self.log)


class _Ctx:
    def __init__(self, mcp, state, dry_run=False):
        self.senpi_mcp, self.state, self.dry_run, self.wallet = mcp, state, dry_run, "0xabc"
        self.summary = ""

    def set_summary(self, text):
        self.summary = text


class _MCP:
    """held = xyz shorts, longs = xyz longs; every call takes call_s on the clock the scanner's budget reads."""

    def __init__(self, series, held=(), fail=(), stale=(), longs=(), account_fails=False, call_s=0.0, account=None):
        self.series, self.held, self.fail, self.stale, self.calls, self.now_ms = series, held, fail, stale, [], 0
        self.longs, self.account_fails, self.call_s, self.clock = longs, account_fails, call_s, [0.0]
        self.failed, self.account = 0, account          # account: the account tool's answer as given, if set

    def call_tool(self, tool, args):
        self.calls.append((tool, args))
        self.clock[0] += self.call_s
        if tool == "strategy_get_clearinghouse_state":
            if self.account_fails:
                raise RuntimeError("upstream timeout")
            if self.account is not None:
                return copy.deepcopy(self.account)
            used = "50" if self.held or self.longs else "0"
            empty = {"marginSummary": {"accountValue": "1000", "totalMarginUsed": used, "totalNtlPos": "0"},
                     "withdrawable": "950", "assetPositions": []}
            xyz = dict(empty, assetPositions=[{"position": {"coin": c, "szi": "-2"}} for c in self.held]
                       + [{"position": {"coin": c, "szi": "2"}} for c in self.longs])
            return {"success": True, "data": {"main": empty, "xyz": xyz}}
        if tool == "market_get_asset_data":
            a = args["asset"]
            if a in self.fail:
                self.failed += 1
                raise RuntimeError("upstream timeout")
            rows = self.series.get(a)
            if rows is None:
                return {"success": True, "data": {"asset": a, "candles": {"1h": [], "4h": []}}}
            if a in self.stale:
                rows = [r for r in rows if r["t"] < BAR]
            return {"success": True, "data": {"asset": a, "max_leverage": 10, "candles": _answer(rows, self.now_ms)}}
        raise AssertionError(f"unexpected tool {tool}")


def _inputs(**over):
    d = dict(INPUTS, universe=["xyz:GOLD", "BTC"], maxLev={"xyz:GOLD": 25, "BTC": 40})
    d.update(over)
    return d


def _run(monkeypatch, mcp, state, at_ms, dry_run=False, **over):
    monkeypatch.setattr(scan.time, "time", lambda: at_ms / 1000.0)
    monkeypatch.setattr(scan.time, "monotonic", lambda: mcp.clock[0])
    mcp.now_ms = at_ms
    scan._FAILED["bar"], scan._FAILED["n"] = None, {}
    return scan.scan(_inputs(**over), _Ctx(mcp, state, dry_run))


def _storm_sweep(d=1):
    return _sweep(_series(BAR + H, hours=800)[:-1], d=d) + [_series(BAR + H, hours=800)[-1]]


def test_a_cold_start_sits_out_until_the_switch_has_evidence(monkeypatch):
    mcp = _MCP({"xyz:GOLD": _storm_sweep(1)})
    st = _State()
    assert _run(monkeypatch, mcp, st, BAR + H + 60_000) == []                 # a signal, but n = 0
    rec = st.log[-1]
    assert rec["bar"] == BAR and rec["sw"]["n"] == 0 and rec["m"]["xyz:GOLD"]["tr"]["t0"] == BAR
    out = _run(monkeypatch, _MCP({"xyz:GOLD": _storm_sweep(1)}), _State(), BAR + H + 60_000, switchEnabled=False)
    assert [(s["asset"], s["direction"]) for s in out] == [("xyz:GOLD", "LONG")]
    s = out[0]
    assert s["marginPct"] == 5 and 1 <= s["leverage"] <= 10 and isinstance(s["leverage"], int)
    assert set(s["data"]) <= set(SIGNALS["signal_data_schema"]) and "switch" in s["data"]["reasons"][-1]


def test_the_ledger_trade_carries_the_leverage_the_signal_carries(monkeypatch):
    """Every hypothetical trade gets the exit of the signal it stands for: the same whole, capped leverage,
    so its stop is maxLossRoe / leverage of price from the next open (the market's cap included)."""
    for cap, want in ((25, 3), (2, 2)):                      # the sweep asks for ~3.1x; a 2x market caps it
        st, mcp = _State(), _MCP({"xyz:GOLD": _storm_sweep(1)})
        lev_map = {"xyz:GOLD": cap, "BTC": 40}
        out = _run(monkeypatch, mcp, st, BAR + H + 60_000, switchEnabled=False, maxLev=lev_map)
        assert [s["leverage"] for s in out] == [want]
        tr = st.log[-1]["m"]["xyz:GOLD"]["tr"]
        assert tr["lev"] == want and tr["e"] is None          # filled at the next bar's open
        rows = _storm_sweep(1)                                 # the next hour closes; one more forms
        mcp.series["xyz:GOLD"] = rows + [dict(rows[-1], t=BAR + 2 * H)]
        _run(monkeypatch, mcp, st, BAR + 2 * H + 60_000, switchEnabled=False, maxLev=lev_map)
        tr = st.log[-1]["m"]["xyz:GOLD"]["tr"]
        assert tr["e"] == rows[-1]["o"] and tr["risk"] == 0.2 / want          # 20% ROE at the signal's leverage
        assert abs(tr["stop"] - tr["e"] * (1 - 0.2 / want)) < 1e-9


def test_a_lower_max_leverage_reaches_the_signal_and_its_ledger_trade(monkeypatch):
    """The sweep asks for ~3.1x on a 25x market (3x at the shipped 20); maxLeverage 2 sends, and replays, 2x."""
    lev_map = {"xyz:GOLD": 25, "BTC": 40}
    for max_leverage, want in ((20, 3), (2, 2)):
        st, mcp = _State(), _MCP({"xyz:GOLD": _storm_sweep(1)})
        out = _run(monkeypatch, mcp, st, BAR + H + 60_000, switchEnabled=False, maxLev=lev_map,
                   maxLeverage=max_leverage)
        assert [s["leverage"] for s in out] == [want]
        assert st.log[-1]["m"]["xyz:GOLD"]["tr"]["lev"] == want


def test_the_short_side_and_a_held_market_under_either_spelling(monkeypatch):
    out = _run(monkeypatch, _MCP({"xyz:GOLD": _storm_sweep(-1)}), _State(), BAR + H + 60_000, switchEnabled=False)
    assert [s["direction"] for s in out] == ["SHORT"]
    for spelling in ("xyz:GOLD", "GOLD"):
        mcp = _MCP({"xyz:GOLD": _storm_sweep(-1)}, held=(spelling,))
        assert _run(monkeypatch, mcp, _State(), BAR + H + 60_000, switchEnabled=False) == []


def test_one_computation_per_closed_hour(monkeypatch):
    st = _State()
    mcp = _MCP({"xyz:GOLD": _storm_sweep(1), "BTC": _series(BAR + H, seed=3)})   # both have the new hour
    _run(monkeypatch, mcp, st, BAR + H + 60_000, switchEnabled=False)
    n = len(mcp.calls)
    assert _run(monkeypatch, mcp, st, BAR + H + 900_000, switchEnabled=False) == []
    assert len(mcp.calls) == n                                                  # read nothing
    assert len(st.log) == 1


def test_without_scanner_memory_only_the_first_tick_decides(monkeypatch):
    """With no ctx.state the scanner cannot know an hour was decided, so only the first tick after the
    close decides it: an hour's signals never go out twice."""
    mcp = _MCP({"xyz:GOLD": _storm_sweep(1)})
    assert len(_run(monkeypatch, mcp, None, BAR + H + 60_000, switchEnabled=False)) == 1
    n = len(mcp.calls)
    assert _run(monkeypatch, mcp, None, BAR + H + 360_000, switchEnabled=False) == []
    assert len(mcp.calls) == n                                                  # read nothing


def test_the_bar_still_forming_is_never_read_as_closed(monkeypatch):
    rows = _storm_sweep(1)
    forming = dict(rows[-1], l=rows[-1]["l"] * 0.5)          # a wild forming bar must change nothing
    a = _run(monkeypatch, _MCP({"xyz:GOLD": rows}), _State(), BAR + H + 60_000, switchEnabled=False)
    b = _run(monkeypatch, _MCP({"xyz:GOLD": rows[:-1] + [forming]}), _State(), BAR + H + 60_000, switchEnabled=False)
    assert json.dumps(a) == json.dumps(b)


def test_a_failed_or_stale_read_never_stops_the_others(monkeypatch):
    series = {"xyz:GOLD": _storm_sweep(1), "BTC": _series(BAR + H, seed=3)}
    out = _run(monkeypatch, _MCP(series, fail=("BTC",)), _State(), BAR + H + 60_000, switchEnabled=False)
    assert [s["asset"] for s in out] == ["xyz:GOLD"]
    st = _State()
    assert _run(monkeypatch, _MCP(series, stale=("BTC",)), st, BAR + H + 60_000, switchEnabled=False)
    assert "BTC" not in st.log[-1]["m"] and st.log[-1]["todo"] == ["BTC"]   # a stale market: read again next tick
    # The scaffold throws away a tick that returns [] after a failed read, so the hour stays open. A market
    # that keeps failing is skipped after two tries this hour, so a later tick closes it for the others.
    st2, mcp = _State(), _MCP({"xyz:GOLD": _series(BAR + H), "BTC": _series(BAR + H, seed=3)}, fail=("BTC",))
    scan._FAILED["bar"], scan._FAILED["n"] = None, {}
    for k in range(4):
        at = BAR + H + 60_000 + k * 300_000
        monkeypatch.setattr(scan.time, "time", lambda at=at: at / 1000.0)
        mcp.now_ms, before, failed = at, list(st2.log), mcp.failed
        out = scan.scan(_inputs(), _Ctx(mcp, st2))
        if out == [] and mcp.failed > failed:
            st2.log = before                                   # the scaffold's rollback
    assert sum(1 for t, a in mcp.calls if t == "market_get_asset_data" and a["asset"] == "BTC") == 2
    assert len(st2.log) == 1 and st2.log[-1]["bar"] == BAR and "BTC" not in st2.log[-1]["m"]
    assert "xyz:GOLD" in st2.log[-1]["m"]


def test_the_ledger_steps_its_trade_to_an_exit_and_frees_the_market(monkeypatch):
    rows = _series(BAR + 30 * H, hours=830)
    k = len(rows) - 31                                       # the sweep bar = BAR
    rows = _sweep(rows[:k + 1], d=1) + rows[k + 1:]
    for j in range(k + 1, len(rows)):                        # then a straight fall through any stop
        o = rows[j - 1]["c"]
        c = o * 0.97
        rows[j] = {"t": rows[j]["t"], "o": o, "h": o * 1.001, "l": c * 0.999, "c": c}
    st, mcp = _State(), _MCP({"xyz:GOLD": rows})
    for step in range(0, 6):
        _run(monkeypatch, mcp, st, BAR + (step + 1) * H + 60_000)
    rec = st.log[-1]
    assert rec["m"]["xyz:GOLD"]["tr"] is None and len(rec["closed"]) == 1
    t0, t1, r, asset, side = rec["closed"][0]
    assert (t0, asset, side) == (BAR, "xyz:GOLD", "L") and t1 > t0 and r < -1.0   # stopped through: worse than 1R


def test_the_dry_run_reads_everything_and_shows_the_signal_shape(monkeypatch):
    mcp = _MCP({"xyz:GOLD": _series(BAR + H), "BTC": _series(BAR + H, seed=3)})
    st = _State()
    _run(monkeypatch, mcp, st, BAR + H + 60_000)
    out = _run(monkeypatch, mcp, st, BAR + H + 900_000, dry_run=True)      # an hour already decided
    assert sum(1 for t, _ in mcp.calls if t == "market_get_asset_data") == 4
    assert len(out) == 1 and out[0]["data"]["reasons"] == ["dry-run shape check"]
    assert set(out[0]["data"]) <= set(SIGNALS["signal_data_schema"])
    # an unreadable account does not stop the live test: nothing is sent from a dry run
    mcp = _MCP({"xyz:GOLD": _series(BAR + H), "BTC": _series(BAR + H, seed=3)}, account_fails=True)
    out = _run(monkeypatch, mcp, _State(), BAR + H + 60_000, dry_run=True)
    assert len(out) == 1 and out[0]["data"]["reasons"] == ["dry-run shape check"]


def test_reads_ask_for_both_intervals_on_the_right_dex_with_the_full_window(monkeypatch):
    mcp = _MCP({"xyz:GOLD": _series(BAR + H), "BTC": _series(BAR + H, seed=3)})
    _run(monkeypatch, mcp, _State(), BAR + H + 60_000)
    reads = {a["asset"]: a for t, a in mcp.calls if t == "market_get_asset_data"}
    assert reads["xyz:GOLD"]["dex"] == "xyz" and reads["BTC"]["dex"] == ""
    for a in reads.values():
        assert a["candle_intervals"] == ["1h", "4h"] and "candle_limit" not in a
        assert a["include_funding"] is False and a["include_order_book"] is False


def test_no_account_read_no_signals_and_the_next_tick_decides_the_hour(monkeypatch):
    st = _State()
    mcp = _MCP({"xyz:GOLD": _storm_sweep(1)}, account_fails=True)
    assert _run(monkeypatch, mcp, st, BAR + H + 60_000, switchEnabled=False) == []
    assert [t for t, _ in mcp.calls] == ["strategy_get_clearinghouse_state"]      # no market read without the book
    assert len(st.log) == 0                                                          # the hour stays open
    mcp.account_fails = False
    out = _run(monkeypatch, mcp, st, BAR + H + 360_000, switchEnabled=False)       # the next tick
    assert [(s["asset"], s["direction"]) for s in out] == [("xyz:GOLD", "LONG")]
    assert st.log[-1]["bar"] == BAR


def test_a_failed_account_answer_is_no_book(monkeypatch):
    """Ignas on #1248: a failed account call answers {"success": false, "error": {...}} with no account in it.
    Read as an empty book, three shorts held looked like none, and with a slot free a fourth short went out
    (the runtime's slot cap does not know maxSameSide). Such an answer is no book: nothing is read, sent or
    recorded, and the next tick decides the hour with the book it reads."""
    three = ("xyz:AAA", "xyz:BBB", "xyz:CCC")
    series = {"xyz:GOLD": _storm_sweep(-1), "BTC": _series(BAR + H, seed=3)}
    failed = {"success": False, "error": {"code": "UPSTREAM_ERROR", "message": "clearinghouse read timed out"}}
    st, mcp = _State(), _MCP(series, held=three, account=failed)
    assert _run(monkeypatch, mcp, st, BAR + H + 60_000, switchEnabled=False) == []     # a fresh short: not sent
    assert [t for t, _ in mcp.calls] == ["strategy_get_clearinghouse_state"]          # no market read without the book
    assert len(st.log) == 0                                                              # the hour is not decided
    ctx = _Ctx(mcp, st)
    for bad in ({"success": False}, {"success": False, "data": {"main": {}, "xyz": {}}},
                {"error": {"message": "x"}}, {"success": True, "data": {}}, {"success": True, "data": None},
                {"success": True, "data": {"error": "x"}}, "upstream error"):
        mcp.account = bad
        assert scan._held(ctx) is None, bad
    mcp.account = None                                                                   # the next tick reads the book
    assert _run(monkeypatch, mcp, st, BAR + H + 360_000, switchEnabled=False) == []     # three shorts: no fourth
    assert st.log[-1]["bar"] == BAR and st.log[-1]["todo"] == []
    # a valid empty account is an empty book, an occupied one reads as before, and one section is enough
    assert scan._held(_Ctx(_MCP({}), None)) == {}
    want = {("xyz", "AAA"): "SHORT", ("xyz", "BBB"): "SHORT", ("xyz", "CCC"): "SHORT"}
    assert scan._held(_Ctx(_MCP({}, held=three), None)) == want
    xyz_only = _MCP({}, held=three).call_tool("strategy_get_clearinghouse_state", {})
    del xyz_only["data"]["main"]
    mcp.account = xyz_only
    assert scan._held(ctx) == want


def test_never_a_fourth_position_on_one_side(monkeypatch):
    names = ["xyz:GOLD", "xyz:SILVER", "BTC"]
    lev = {"xyz:GOLD": 25, "xyz:SILVER": 25, "BTC": 40}
    shorts = {u: _storm_sweep(-1) for u in names}

    def run(series, **kw):
        over = {k: kw.pop(k) for k in list(kw) if k == "maxSameSide"}
        return _run(monkeypatch, _MCP(series, **kw), _State(), BAR + H + 60_000, switchEnabled=False,
                    universe=names, maxLev=lev, **over)

    three = ("xyz:AAA", "xyz:BBB", "xyz:CCC")
    assert run(shorts, held=three) == []                                         # three shorts open: no fourth
    out = run(dict(shorts, BTC=_storm_sweep(1)), held=three)
    assert [(s["asset"], s["direction"]) for s in out] == [("BTC", "LONG")]       # the other side still trades
    out = run(shorts, held=("xyz:AAA",))                                         # one open, three in one tick
    assert [s["asset"] for s in out] == ["xyz:GOLD", "xyz:SILVER"]
    out = run({u: _storm_sweep(1) for u in names}, longs=three[:2])
    assert [s["asset"] for s in out] == ["xyz:GOLD"]                              # longs count the same way
    assert len(run(shorts, held=("xyz:AAA",), maxSameSide=0)) == 3               # 0 = no limit


def test_signals_only_in_the_first_20_minutes_after_the_close(monkeypatch):
    st, mcp = _State(), _MCP({"xyz:GOLD": _storm_sweep(1)})
    assert _run(monkeypatch, mcp, st, BAR + H + 1_260_000, switchEnabled=False) == []     # 21 minutes in
    assert "strategy_get_clearinghouse_state" not in [t for t, _ in mcp.calls]
    rec = st.log[-1]
    assert rec["bar"] == BAR and rec["m"]["xyz:GOLD"]["tr"]["t0"] == BAR                 # the ledger still steps
    out = _run(monkeypatch, _MCP({"xyz:GOLD": _storm_sweep(1)}), _State(), BAR + H + 1_140_000, switchEnabled=False)
    assert [s["asset"] for s in out] == ["xyz:GOLD"]                                       # 19 minutes in


def test_the_window_is_checked_again_after_the_reads(monkeypatch):
    """The point Ignas raised on Volcano (#1239): a tick that starts inside the window can finish its reads
    after it. Nothing goes out past the window, the hour is still decided, and what goes out expires when
    the window does."""
    series = {"xyz:GOLD": _storm_sweep(1), "BTC": _series(BAR + H, seed=3)}
    at, mcp, st = BAR + H + 1_185_000, _MCP(series, call_s=10.0), _State()      # 19:45 in, 10 s a call
    monkeypatch.setattr(scan.time, "time", lambda: at / 1000.0 + mcp.clock[0])
    monkeypatch.setattr(scan.time, "monotonic", lambda: mcp.clock[0])
    mcp.now_ms = at
    scan._FAILED["bar"], scan._FAILED["n"] = None, {}
    assert scan.scan(_inputs(switchEnabled=False), _Ctx(mcp, st)) == []          # the reads end at 20:15
    assert mcp.calls[0][0] == "strategy_get_clearinghouse_state"                  # it started inside
    assert st.log[-1]["bar"] == BAR and st.log[-1]["m"]["xyz:GOLD"]["tr"]["t0"] == BAR   # the hour is decided
    out = _run(monkeypatch, _MCP(series), _State(), BAR + H + 37_000, switchEnabled=False)
    assert [s["valid_for_seconds"] for s in out] == [1163]                        # expires 20 minutes after the close


def test_every_read_at_its_worst_still_ends_inside_the_timeout(monkeypatch):
    names = ["xyz:GOLD", "BTC", "ETH", "SOL", "xyz:SILVER", "HYPE"]
    mcp = _MCP({u: _series(BAR + H, seed=k) for k, u in enumerate(names)}, call_s=60.0)
    st = _State()
    _run(monkeypatch, mcp, st, BAR + H + 60_000, universe=names, maxLev={u: 10 for u in names})
    # account 0-60 s, two markets 60-180 s; a third read could end at 240 s with nothing left after it
    assert [a["asset"] for t, a in mcp.calls if t == "market_get_asset_data"] == names[:2]
    assert mcp.clock[0] + scan._AFTER_S <= SIGNALS["timeout_seconds"]
    assert st.log[-1]["bar"] == BAR and set(st.log[-1]["m"]) == set(names[:2])
    assert st.log[-1]["todo"] == names[2:]                                               # the rest: the next tick
    start, n = mcp.clock[0], len(mcp.calls)
    _run(monkeypatch, mcp, st, BAR + H + 360_000, universe=names, maxLev={u: 10 for u in names})
    assert [a["asset"] for t, a in mcp.calls[n:] if t == "market_get_asset_data"] == names[2:4]
    assert mcp.clock[0] - start + scan._AFTER_S <= SIGNALS["timeout_seconds"]


def _universe_series(signal_at=None):
    """The real 81 markets, calm (no storm, so no signal) except `signal_at`, which sweeps in a storm."""
    u = list(INPUTS["universe"])
    series = {a: _series(BAR + H, hours=800, storm=0.002, seed=k) for k, a in enumerate(u)}
    if signal_at:
        series[signal_at] = _storm_sweep(1)
    return u, series


def test_three_second_reads_reach_every_market_inside_the_hour(monkeypatch):
    """Ignas's case on #1246: with 3-second reads the 160-second read-start bound admits 53 markets after the
    account read. The PR head then recorded the hour as decided, so the 28 markets after that prefix were
    never read and never traded. Now they stay on the hour's list and the next tick reads only them."""
    u, series = _universe_series(signal_at="ASTER")                       # the last market of the 81
    st, mcp = _State(), _MCP(series, call_s=3.0)
    kw = dict(switchEnabled=False, universe=u, maxLev=INPUTS["maxLev"])
    assert _run(monkeypatch, mcp, st, BAR + H + 60_000, **kw) == []       # 12:01: account + 53 markets
    read1 = [a["asset"] for t, a in mcp.calls if t == "market_get_asset_data"]
    assert read1 == u[:53] and st.log[-1]["bar"] == BAR and st.log[-1]["todo"] == u[53:]
    n = len(mcp.calls)
    out = _run(monkeypatch, mcp, st, BAR + H + 360_000, **kw)            # 12:06: the account + the other 28
    assert [t for t, _ in mcp.calls[n:]][0] == "strategy_get_clearinghouse_state"
    assert [a["asset"] for t, a in mcp.calls[n:] if t == "market_get_asset_data"] == u[53:]
    assert [(s["asset"], s["direction"]) for s in out] == [("ASTER", "LONG")]
    rec = st.log[-1]
    assert rec["todo"] == [] and all(rec["m"][a]["t"] == BAR for a in u)  # every market stepped to this hour
    n = len(mcp.calls)
    assert _run(monkeypatch, mcp, st, BAR + H + 660_000, **kw) == [] and len(mcp.calls) == n   # the hour is done


def test_signals_still_filling_count_against_the_side_cap(monkeypatch):
    """Ignas's question on #1246: can fills land after the account read? Not from an earlier hour (its signals
    expire 20 minutes after its close, 40 before the next one), but an hour that takes two ticks can read the
    book while the first tick's opens are still filling. Same wallet: one long open, two longs sent by the
    first tick that the book does not show yet, and a new long on the second tick: the cap of 3 holds."""
    names = ["xyz:GOLD", "xyz:SILVER", "BTC"]
    lev = {"xyz:GOLD": 25, "xyz:SILVER": 25, "BTC": 40}
    st, mcp = _State(), _MCP({u: _storm_sweep(1) for u in names}, longs=("xyz:AAA",), call_s=60.0)
    kw = dict(switchEnabled=False, universe=names, maxLev=lev)
    out = _run(monkeypatch, mcp, st, BAR + H + 60_000, **kw)              # account, GOLD, SILVER; BTC left
    assert [(s["asset"], s["direction"]) for s in out] == [("xyz:GOLD", "LONG"), ("xyz:SILVER", "LONG")]
    assert st.log[-1]["todo"] == ["BTC"]
    assert _run(monkeypatch, mcp, st, BAR + H + 360_000, **kw) == []      # the book still shows one long
    assert [a["asset"] for t, a in mcp.calls if t == "market_get_asset_data"][-1] == "BTC"
    assert st.log[-1]["todo"] == [] and st.log[-1]["emitted"] == [["xyz:GOLD", "LONG"], ["xyz:SILVER", "LONG"]]
    # a fill the book already shows is counted once: GOLD filled, SILVER had no signal -> BTC is the third long
    series = {"xyz:GOLD": _storm_sweep(1), "xyz:SILVER": _series(BAR + H, seed=5), "BTC": _storm_sweep(1)}
    st, mcp = _State(), _MCP(series, longs=("xyz:AAA",), call_s=60.0)
    assert [s["asset"] for s in _run(monkeypatch, mcp, st, BAR + H + 60_000, **kw)] == ["xyz:GOLD"]
    mcp.longs = ("xyz:AAA", "xyz:GOLD")
    assert [s["asset"] for s in _run(monkeypatch, mcp, st, BAR + H + 360_000, **kw)] == ["BTC"]
    # and with GOLD still filling, the same second tick may send BTC too: 1 open + 1 coming + BTC = 3
    st, mcp = _State(), _MCP(series, longs=("xyz:AAA",), call_s=60.0)
    _run(monkeypatch, mcp, st, BAR + H + 60_000, **kw)
    assert [s["asset"] for s in _run(monkeypatch, mcp, st, BAR + H + 360_000, **kw)] == ["BTC"]


def test_a_read_that_failed_once_is_tried_again_by_the_next_tick(monkeypatch):
    series = {"xyz:GOLD": _storm_sweep(1), "BTC": _series(BAR + H, seed=3)}
    st, mcp = _State(), _MCP(series, fail=("BTC",))
    out = _run(monkeypatch, mcp, st, BAR + H + 60_000, switchEnabled=False)   # a signal: the tick is kept
    assert [s["asset"] for s in out] == ["xyz:GOLD"] and st.log[-1]["todo"] == ["BTC"]
    mcp.fail, n = (), len(mcp.calls)
    assert _run(monkeypatch, mcp, st, BAR + H + 360_000, switchEnabled=False) == []
    assert [a["asset"] for t, a in mcp.calls[n:] if t == "market_get_asset_data"] == ["BTC"]
    assert st.log[-1]["todo"] == [] and st.log[-1]["m"]["BTC"]["t"] == BAR


def test_a_read_without_the_new_hour_is_read_again_inside_the_window(monkeypatch):
    """Ignas's question on #1248 (asked of Snapback; Petrel had the same gap): a successful read can come back
    without the hour that just closed. The hour then settled that market, so its setup was never sent. Now it
    stays on the hour's list and a later tick inside the 20 minutes reads it again; past them, nothing is sent
    and the ledger still steps."""
    series = {"xyz:GOLD": _storm_sweep(1), "BTC": _series(BAR + H, seed=3)}
    st, mcp = _State(), _MCP(series, stale=("xyz:GOLD",))
    assert _run(monkeypatch, mcp, st, BAR + H + 60_000, switchEnabled=False) == []        # 12:01: GOLD lacks 11:00
    assert st.log[-1]["bar"] == BAR and st.log[-1]["todo"] == ["xyz:GOLD"] and "xyz:GOLD" not in st.log[-1]["m"]
    mcp.stale, n = (), len(mcp.calls)
    out = _run(monkeypatch, mcp, st, BAR + H + 360_000, switchEnabled=False)               # 12:06: it is there now
    assert [a["asset"] for t, a in mcp.calls[n:] if t == "market_get_asset_data"] == ["xyz:GOLD"]
    assert [(s["asset"], s["direction"]) for s in out] == [("xyz:GOLD", "LONG")]
    assert st.log[-1]["todo"] == [] and st.log[-1]["m"]["xyz:GOLD"]["tr"]["t0"] == BAR
    # without the new hour all through the window: read again at every tick inside it, then nothing is sent
    st, mcp = _State(), _MCP(series, stale=("xyz:GOLD",))
    for k in range(4):                                                                     # 12:01, :06, :11, :16
        assert _run(monkeypatch, mcp, st, BAR + H + 60_000 + k * 300_000, switchEnabled=False) == []
    assert sum(1 for t, a in mcp.calls if t == "market_get_asset_data" and a["asset"] == "xyz:GOLD") == 4
    assert st.log[-1]["todo"] == ["xyz:GOLD"]
    mcp.stale = ()
    assert _run(monkeypatch, mcp, st, BAR + H + 1_260_000, switchEnabled=False) == []     # 12:21: past the window
    assert st.log[-1]["todo"] == [] and st.log[-1]["m"]["xyz:GOLD"]["tr"]["t0"] == BAR    # the ledger still steps
    n = len(mcp.calls)
    assert _run(monkeypatch, mcp, st, BAR + H + 1_560_000, switchEnabled=False) == [] and len(mcp.calls) == n


def test_a_market_the_window_left_unread_is_read_first_the_hour_after(monkeypatch):
    names = ["xyz:GOLD", "BTC", "ETH", "SOL", "xyz:SILVER", "HYPE"]
    series = {u: _series(BAR + 2 * H, hours=801, seed=k) for k, u in enumerate(names)}
    st, mcp = _State(), _MCP(series, call_s=60.0)
    kw = dict(universe=names, maxLev={u: 10 for u in names})
    _run(monkeypatch, mcp, st, BAR + H + 1_260_000, **kw)                   # 21 minutes in: no account read
    assert [a["asset"] for t, a in mcp.calls if t == "market_get_asset_data"] == names[:3]
    assert st.log[-1]["bar"] == BAR and st.log[-1]["todo"] == []            # the window closed: the hour is done
    n = len(mcp.calls)
    _run(monkeypatch, mcp, st, BAR + 2 * H + 60_000, **kw)                  # the next hour: account + 2 reads
    assert [a["asset"] for t, a in mcp.calls[n:] if t == "market_get_asset_data"] == names[3:5]
    assert st.log[-1]["todo"] == ["HYPE", "xyz:GOLD", "BTC", "ETH"]       # behind first, then the universe's order
    assert st.log[-1]["m"]["SOL"]["t"] == BAR + H                           # caught up both hours in one read
