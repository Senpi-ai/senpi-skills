"""Volcano: the 4-hour squeeze breakout, pinned.

1. The runtime inputs ARE the strategy: 61 markets, each with its venue maximum leverage; 3x;
   6.67% margin against a 15% ROE stop, so a full stop is about 1% of the account; four slots,
   at most three on one side.
2. The DSL decides every exit: no clock cut is enabled, the stop and the ladder are the shipped ones.
3. The math: a squeeze (Bollinger width near its low AND ATR under its median), then a 4h close
   outside the 6 bars before it, LONG or SHORT; nothing without a squeeze or without a break; only
   CLOSED bars; a window with a gap or a stock-perp split is not read.
4. The scanner decides each 4h bar once, reads HIP-3 markets on the xyz dex, never signals a market
   it holds (under either spelling), keeps a side to three positions and sends nothing when it cannot
   read the positions, retries a failed or stale read on the next tick (a tick the scaffold throws
   away keeps what it decided), ends every tick inside its timeout, sends nothing past 15 minutes
   after the close (judged on one clock after the last read) and lets each signal expire then, and a
   dry run reads everything.
5. The measured parameters are the shipped ones; see the last test's docstring.

All candles are small synthetic series built here; no fixtures.
Run: python3 -B -m pytest strategies/volcano/tests -q
"""
import json
import os
import sys

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "main", "scanners"))

import scan  # noqa: E402
import scoring  # noqa: E402

RUNTIME = yaml.safe_load(open(os.path.join(HERE, "..", "main", "runtime.yaml"), encoding="utf-8"))
MANIFEST = yaml.safe_load(open(os.path.join(HERE, "..", "strategy.yaml"), encoding="utf-8"))
SIGNALS = next(s for s in RUNTIME["scanners"] if s["name"] == "volcano_signals")
INPUTS = dict(SIGNALS["inputs"])
SCHEMA = SIGNALS["signal_data_schema"]
DSL = RUNTIME["exit"]["dsl_preset"]
P = scan._params(INPUTS)
B = 14400000                                      # one 4h bar, ms
T0 = 1794441600000                                # 2026-11-12 00:00 UTC, a 4h boundary


# ── synthetic candles ────────────────────────────────────────────────────────────────────────────

def _series(n=180, breakout=+1, squeeze=True):
    """n closed 4h bars: wide swings, a tight last stretch when `squeeze`, and on the last bar a
    close 1% above the prior 6 bars' high (breakout=+1), 1% below their low (-1), or inside (0)."""
    bars, px = [], 100.0
    for i in range(n):
        amp = 3.0 if (i < n - 25 or not squeeze) else 0.2
        o = px
        c = px + (amp if i % 2 == 0 else -amp) * 0.5
        bars.append({"t": T0 + i * B, "o": o, "h": max(o, c) + amp * 0.3, "l": min(o, c) - amp * 0.3, "c": c})
        px = c
    if breakout:
        last = bars[-1]
        hi = max(b["h"] for b in bars[-7:-1])
        lo = min(b["l"] for b in bars[-7:-1])
        last["c"] = hi * 1.01 if breakout > 0 else lo * 0.99
        last["h"] = max(last["h"], last["c"])
        last["l"] = min(last["l"], last["c"])
    return bars


def _rows(bars, strings=True):
    """Candles as market_get_asset_data returns them: o/h/l/c/v strings, t/T epoch ms."""
    f = (lambda v: repr(float(v))) if strings else float
    return [{"t": b["t"], "T": b["t"] + B - 1, "s": "X", "i": "4h", "o": f(b["o"]), "h": f(b["h"]),
             "l": f(b["l"]), "c": f(b["c"]), "v": f(1.0), "n": 1} for b in bars]


UP, DOWN, FLAT, NOISY = _series(breakout=+1), _series(breakout=-1), _series(breakout=0), _series(squeeze=False)
CLOSE_S = (UP[-1]["t"] + B) / 1000.0              # the close of the last bar, in seconds


def _decide(bars, now=None, guard=True):
    return scoring.decide(scoring.finished_bars(_rows(bars), now or CLOSE_S + 37), P, split_guard=guard)


# ── fakes ──────────────────────────────────────────────────────────────────────────────────────

class _State:
    def __init__(self):
        self.rows = []
        scan._DECIDED.update(key=None, done=[])          # a new scanner is a new process: nothing in memory

    def last(self):
        return json.loads(json.dumps(self.rows[-1])) if self.rows else None

    def recent(self, n):
        return self.rows[-n:]

    def __len__(self):
        return len(self.rows)

    def append(self, row):
        self.rows.append(json.loads(json.dumps(row)))         # a record must survive JSON


class _Ctx:
    def __init__(self, mcp, state, dry_run=False):
        self.senpi_mcp, self.state, self.dry_run = mcp, state, dry_run
        self.wallet, self.scanner_name, self.interval_seconds = "0xabc", "volcano_signals", 300
        self.summaries = []

    def set_summary(self, text):
        assert len(text) <= 300
        self.summaries.append(text)


class _MCP:
    """4h candles per market; `held` maps a coin (as the venue spells it) to LONG/SHORT."""

    def __init__(self, series, held=None, fail=(), answer=None, positions_down=False):
        self.series, self.held, self.fail = series, held or {}, set(fail)
        self.answer, self.positions_down, self.calls = answer or {}, positions_down, []

    def call_tool(self, tool, args):
        self.calls.append((tool, args))
        if tool == "market_get_asset_data":
            asset = args["asset"]
            if asset in self.fail:
                raise RuntimeError("upstream timeout")
            if asset in self.answer:
                return self.answer[asset]
            return {"success": True, "data": {"candles": {"4h": self.series[asset]}, "max_leverage": 10}}
        if tool == "strategy_get_clearinghouse_state":
            if self.positions_down:
                raise RuntimeError("upstream timeout")
            data = {k: {"assetPositions": [], "marginSummary": {"totalMarginUsed": "0", "totalNtlPos": "0"}}
                    for k in ("main", "xyz")}
            for coin, side in self.held.items():
                sec = "xyz" if (coin.startswith("xyz:") or coin.startswith("BBB")) else "main"
                data[sec]["assetPositions"].append({"position": {"coin": coin, "szi": "1" if side == "LONG" else "-1"}})
                data[sec]["marginSummary"]["totalMarginUsed"] = "50"
            return {"success": True, "data": data}
        raise AssertionError(f"unexpected tool {tool}")


TWO = dict(INPUTS, universe=["AAA", "xyz:BBB"], maxLev={"AAA": 10, "xyz:BBB": 3})
DATA = {"AAA": _rows(UP), "xyz:BBB": _rows(DOWN)}


def _run(monkeypatch, mcp, at=CLOSE_S + 37, state=None, dry_run=False, inputs=None):
    monkeypatch.setattr(scan.time, "time", lambda: at)
    ctx = _Ctx(mcp, state, dry_run)
    out = scan.scan(dict(inputs or TWO), ctx)
    for s in out:
        _check_signal(s)
    return out


def _check_signal(s):
    """The shape the runtime accepts: the sizing keys and the relative TTL at the top, data matching the schema."""
    assert set(s) == {"asset", "direction", "marginPct", "leverage", "valid_for_seconds", "data"}
    assert isinstance(s["valid_for_seconds"], int) and 1 <= s["valid_for_seconds"] <= INPUTS["maxSignalAgeSeconds"]
    assert s["direction"] in ("LONG", "SHORT") and s["data"]["direction"] == s["direction"]
    assert 0 < s["marginPct"] <= 100 and isinstance(s["leverage"], int) and s["leverage"] >= 1
    types = {"number": (int, float), "string": str, "array": list}
    for k, v in s["data"].items():
        assert k in SCHEMA and isinstance(v, types[SCHEMA[k]["type"]]) and not isinstance(v, bool)
    assert all(k in s["data"] for k, spec in SCHEMA.items() if spec.get("required", True))


# ── 1. the inputs are the strategy ─────────────────────────────────────────────────────────────

def test_the_universe_and_its_leverage_caps():
    uni = INPUTS["universe"]
    assert len(uni) == len(set(uni)) == 61
    assert uni == MANIFEST["catalog"]["assets"]
    assert set(INPUTS["maxLev"]) == set(uni)
    assert all(a == a.strip() and (":" not in a or a.startswith("xyz:")) for a in uni)
    assert INPUTS["leverage"] == RUNTIME["strategy"]["default_leverage"] == MANIFEST["catalog"]["leverage_max"] == 3
    assert min(INPUTS["maxLev"].values()) >= INPUTS["leverage"]      # no market runs below the authored 3x


def test_equal_risk_sizing_and_the_book():
    one_stop = INPUTS["marginPct"] * DSL["phase1"]["max_loss_pct"] / 100.0
    assert abs(one_stop - 1.0) < 0.01                                 # a full stop is ~1% of the account
    assert INPUTS["marginPct"] == RUNTIME["strategy"]["margin_pct"]
    assert RUNTIME["strategy"]["slots"] == MANIFEST["catalog"]["max_slots"] == 4
    assert INPUTS["maxSameSide"] == 3 < RUNTIME["strategy"]["slots"]
    assert MANIFEST["catalog"]["direction"] == "long_short"


def test_the_rule_parameters():
    assert (INPUTS["bbBars"], INPUTS["bbMinLookback"], INPUTS["bbTolerance"]) == (20, 42, 1.05)
    assert (INPUTS["atrBars"], INPUTS["atrBaselineBars"], INPUTS["atrCompression"]) == (14, 150, 0.8)
    assert (INPUTS["squeezeValidBars"], INPUTS["rangeBars4h"]) == (3, 6)
    assert scoring.need_bars(P) == 168 <= 179           # a 180-candle read leaves 179 closed bars mid-bar


# ── 2. the DSL decides every exit ──────────────────────────────────────────────────────────────

def test_no_clock_closes_anything_and_the_shipped_exit():
    for cut in ("hard_timeout", "weak_peak_cut", "dead_weight_cut"):
        assert DSL[cut]["enabled"] is False, f"{cut} must stay off — the DSL decides every exit"
    assert DSL["phase1"]["enabled"] is False and DSL["phase1"]["max_loss_pct"] == 15
    tiers = [(t["trigger_pct"], t["lock_hw_pct"]) for t in DSL["phase2"]["tiers"]]
    assert tiers == [(20, 25), (30, 40), (50, 60), (75, 75), (100, 85)]   # let_winners_run's ladder


def test_the_tick_budget():
    """The runtime discards a tick that outlives timeout_seconds, state and signals alike. A read starts only if
    it can finish, its retry included, with _AFTER_S to spare."""
    assert scan._TICK_S == SIGNALS["timeout_seconds"] == 240 < SIGNALS["interval_seconds"]
    assert "mcp_call_retries" not in SIGNALS                  # the scaffold default (1 retry) that _CALL_S assumes
    assert scan._CALL_S >= (1 + 1) * 30 and scan._AFTER_S >= 10
    assert INPUTS["maxSignalAgeSeconds"] >= 2 * SIGNALS["interval_seconds"]   # room for two retries
    assert RUNTIME["risk"]["guard_rails"]["per_asset_cooldown_seconds"] == 7200


# ── 3. the math ────────────────────────────────────────────────────────────────────────────────

def test_a_squeeze_then_a_break_up_is_long_and_down_is_short():
    up = _decide(UP)
    assert up["status"] == "ok" and up["direction"] == "LONG" and up["squeeze_age"] is not None
    assert up["score"] > 0
    assert _decide(DOWN)["direction"] == "SHORT"


def test_no_break_or_no_squeeze_is_no_signal():
    assert _decide(FLAT)["direction"] is None
    noisy = _decide(NOISY)
    assert noisy["squeeze_age"] is None and noisy["direction"] is None


def test_the_bar_in_progress_is_dropped_and_strings_read_as_numbers():
    forming = UP + [{"t": UP[-1]["t"] + B, "o": 1.0, "h": 1e9, "l": 1e-9, "c": 1.0}]
    closed = scoring.finished_bars(_rows(forming), CLOSE_S + 37)
    assert closed[-1]["t"] == UP[-1]["t"] and len(closed) == len(UP)
    assert closed == scoring.finished_bars(_rows(UP, strings=False), CLOSE_S + 37)
    assert _decide(forming)["direction"] == "LONG"


def test_too_little_history_a_gap_or_a_split_is_not_read():
    assert _decide(UP[-100:])["status"] == "history"
    gap = UP[:100] + [dict(b, t=b["t"] + B) for b in UP[100:]]
    assert _decide(gap, now=CLOSE_S + 14400 + 37)["status"] == "gap"
    split = [dict(b) for b in UP]
    for b in split[:60]:
        for k in "ohlc":
            b[k] *= 3.0                                  # a 3-for-1 split: the old prices were 3x higher
    assert _decide(split, guard=True)["status"] == "split"
    assert _decide(split, guard=False)["status"] == "ok"   # crypto perps are not split-guarded


# ── 4. the scanner ─────────────────────────────────────────────────────────────────────────────

def test_one_decision_per_bar(monkeypatch):
    state = _State()
    out = _run(monkeypatch, _MCP(DATA), state=state)
    assert [(s["asset"], s["direction"], s["leverage"], s["marginPct"]) for s in out] == [
        ("AAA", "LONG", 3, 6.67), ("xyz:BBB", "SHORT", 3, 6.67)]
    later = _MCP(DATA)
    assert _run(monkeypatch, later, at=CLOSE_S + 337, state=state) == []
    assert later.calls == []                                   # a decided bar reads nothing


def test_reads_ask_for_180_four_hour_candles_and_carry_the_xyz_dex(monkeypatch):
    mcp = _MCP(DATA)
    _run(monkeypatch, mcp, state=_State())
    reads = [a for t, a in mcp.calls if t == "market_get_asset_data"]
    assert [a["asset"] for a in reads] == ["AAA", "xyz:BBB"]
    assert all(a["candle_intervals"] == ["4h"] and a["candle_limit"] == 180 for a in reads)
    assert all(a["include_funding"] is False and a["include_order_book"] is False for a in reads)
    assert reads[1]["dex"] == "xyz" and "dex" not in reads[0]


def test_a_held_market_is_not_signalled_under_either_spelling(monkeypatch):
    assert [s["asset"] for s in _run(monkeypatch, _MCP(DATA, held={"AAA": "LONG"}), state=_State())] == ["xyz:BBB"]
    for spelling in ("xyz:BBB", "BBB"):
        out = _run(monkeypatch, _MCP(DATA, held={spelling: "SHORT"}), state=_State())
        assert [s["asset"] for s in out] == ["AAA"]


def test_a_side_holds_three_positions_at_most(monkeypatch):
    shorts = {"C1": "SHORT", "C2": "SHORT", "C3": "SHORT"}
    assert [s["asset"] for s in _run(monkeypatch, _MCP(DATA, held=shorts), state=_State())] == ["AAA"]
    off = dict(TWO, maxSameSide=0)
    assert len(_run(monkeypatch, _MCP(DATA, held=shorts), state=_State(), inputs=off)) == 2


def test_a_failed_read_is_retried_next_tick(monkeypatch):
    state = _State()
    assert [s["asset"] for s in _run(monkeypatch, _MCP(DATA, fail={"AAA"}), state=state)] == ["xyz:BBB"]
    assert state.last()["pending"] == ["AAA"]
    assert [s["asset"] for s in _run(monkeypatch, _MCP(DATA), at=CLOSE_S + 337, state=state)] == ["AAA"]


def test_an_unreadable_answer_skips_that_market_only(monkeypatch):
    for answer in ("upstream says no", {"success": False, "error": "x"}, ["not", "a", "map"]):
        out = _run(monkeypatch, _MCP(DATA, answer={"AAA": answer}), state=_State())
        assert [s["asset"] for s in out] == ["xyz:BBB"]


def test_a_stale_market_waits_for_its_new_bar(monkeypatch):
    state = _State()
    stale = {"AAA": _rows(UP[:-1]), "xyz:BBB": _rows(DOWN)}        # AAA's newest close is not in yet
    assert [s["asset"] for s in _run(monkeypatch, _MCP(stale), state=state)] == ["xyz:BBB"]
    assert [s["asset"] for s in _run(monkeypatch, _MCP(DATA), at=CLOSE_S + 337, state=state)] == ["AAA"]


def test_a_bar_is_given_up_fifteen_minutes_after_its_close(monkeypatch):
    state, mcp = _State(), _MCP(DATA)
    assert _run(monkeypatch, mcp, at=CLOSE_S + 901, state=state) == []
    assert mcp.calls == [] and state.last()["note"].startswith("late")


def test_unreadable_positions_never_fall_back_to_an_old_book(monkeypatch):
    """Ignas, 4 Dec (1239): the last record's book was saved before its three longs filled. When the positions
    could not be read on a bar's last tick, the old fallback used that empty book and sent a fourth long (the
    runtime caps slots, not sides). Now no tick decides without the current book, and the bar is given up."""
    state = _State()
    state.append({"bar": int(CLOSE_S * 1000) - 2 * B, "done": ["AAA", "xyz:BBB"],
                  "sent": [["C1", "LONG"], ["C2", "LONG"], ["C3", "LONG"]], "held": {}})
    three_longs = {"C1": "LONG", "C2": "LONG", "C3": "LONG"}
    for at in (CLOSE_S + 37, CLOSE_S + 337, CLOSE_S + 637):
        mcp = _MCP(DATA, held=three_longs, positions_down=True)
        assert _run(monkeypatch, mcp, at=at, state=state) == []
        assert [t for t, _ in mcp.calls] == ["strategy_get_clearinghouse_state"]   # no decision without a book
    assert _run(monkeypatch, _MCP(DATA, held=three_longs), at=CLOSE_S + 937, state=state) == []
    assert state.last()["note"].startswith("late")
    out = _run(monkeypatch, _MCP(DATA, held=three_longs), state=_State())          # with the book read
    assert [(s["asset"], s["direction"]) for s in out] == [("xyz:BBB", "SHORT")]   # AAA's long waits


class _Clock:
    """A fake clock for slow reads: every MCP call takes `call_s` seconds of both clocks (a list: one
    figure per call, in order)."""

    def __init__(self, monkeypatch, at, call_s):
        self.t, self.at, self.call_s, self.starts, self.failed = 0.0, at, call_s, [], 0
        monkeypatch.setattr(scan.time, "time", lambda: self.at + self.t)
        monkeypatch.setattr(scan.time, "monotonic", lambda: self.t)

    def slow(self, mcp):
        inner = mcp.call_tool

        def call_tool(tool, args):
            self.starts.append(self.t)
            self.t += self.call_s.pop(0) if isinstance(self.call_s, list) else self.call_s
            try:
                return inner(tool, args)
            except Exception:
                self.failed += 1                     # the scaffold's own tally sees every failed call
                raise
        mcp.call_tool = call_tool
        return mcp


class _TxState(_State):
    """ctx.state as the scaffold keeps it: a tick's appends are kept only when the tick is."""

    def __init__(self):
        super().__init__()
        self.staged = []

    def append(self, row):
        self.staged.append(json.loads(json.dumps(row)))

    def end_tick(self, keep):
        self.rows += self.staged if keep else []
        self.staged = []


def _tick(monkeypatch, state, at, inputs, series, fail=(), call_s=30.0, keep=None):
    """One tick as the scaffold runs it (scan-contract.md): one that returns [] after any failed MCP call is
    thrown away, state and all; `keep=False` throws away any tick (a timeout, a failed state write).
    Returns what scan() returned, whether the tick was kept, and the MCP fake."""
    clock = _Clock(monkeypatch, at, call_s)
    mcp = clock.slow(_MCP(series, fail=fail))
    out = scan.scan(dict(inputs), _Ctx(mcp, state))
    kept = (bool(out) or clock.failed == 0) if keep is None else keep
    state.end_tick(kept)
    for s in out:
        _check_signal(s)
        assert at + clock.t + s["valid_for_seconds"] <= CLOSE_S + INPUTS["maxSignalAgeSeconds"]
    return out, kept, mcp


FOUR = dict(TWO, universe=["AAA", "xyz:BBB", "CCC", "DDD"], maxLev={"AAA": 10, "xyz:BBB": 3, "CCC": 10, "DDD": 10})
DATA4 = dict(DATA, CCC=_rows(FLAT), DDD=_rows(FLAT))


def test_every_read_at_its_worst_still_ends_inside_the_timeout(monkeypatch):
    """Each call, the positions read first, takes the scaffold's worst case. Reads stop starting in time, the
    tick ends with room to spare, and the markets it did not reach are saved for the next tick."""
    clock, state = _Clock(monkeypatch, CLOSE_S + 37, float(scan._CALL_S)), _State()
    out = scan.scan(dict(FOUR), _Ctx(clock.slow(_MCP(DATA4)), state))
    assert clock.t <= scan._TICK_S - scan._AFTER_S
    assert max(clock.starts) + scan._CALL_S + scan._AFTER_S <= scan._TICK_S
    assert [s["asset"] for s in out] == ["AAA", "xyz:BBB"]
    assert state.last()["pending"] == ["CCC", "DDD"] and state.last()["done"] == ["AAA", "xyz:BBB"]


def test_the_window_is_checked_again_after_the_reads(monkeypatch):
    """Ignas, 4 Dec (1239): a tick that starts inside the 15-minute window can finish its reads after it.
    Nothing goes out past the window, and what goes out expires when the window does."""
    clock, state = _Clock(monkeypatch, CLOSE_S + 885, 10.0), _State()
    assert scan.scan(dict(TWO), _Ctx(clock.slow(_MCP(DATA)), state)) == []      # reads end at +905 and +915
    assert state.last()["done"] == ["AAA", "xyz:BBB"]                           # this bar is over for both
    out = _run(monkeypatch, _MCP(DATA), at=CLOSE_S + 37, state=_State())
    assert [s["valid_for_seconds"] for s in out] == [863, 863]                 # expires at the close + 900 s


def test_one_clock_for_the_whole_batch(monkeypatch):
    """Ignas, 4 Dec (1239): AAA's breakout is read at the close +870 s, 30 s before the window ends, and the
    next read takes 60 s, so the batch returns at +930. The runtime stamps a signal when scan() returns, so 30 s
    left, taken at AAA's own read, kept it open to +960. One clock after the last read decides now: past the
    window nothing goes out and the bar is over for both markets; inside it, a signal gets the time left on
    that clock and expires at +900, however long the reads after its own took."""
    two = dict(TWO, universe=["AAA", "CCC"])
    series = {"AAA": _rows(UP), "CCC": _rows(FLAT)}
    for start, sent in ((850, []), (700, [("AAA", 120)])):
        clock, state = _Clock(monkeypatch, CLOSE_S + start, [10.0, 10.0, 60.0]), _State()   # book, AAA, CCC
        out = scan.scan(dict(two), _Ctx(clock.slow(_MCP(series)), state))
        for s in out:
            _check_signal(s)
            assert clock.at + clock.t + s["valid_for_seconds"] <= CLOSE_S + 900          # stamped at return
        assert [(s["asset"], s["valid_for_seconds"]) for s in out] == sent
        assert state.last()["done"] == ["AAA", "CCC"] and state.last()["sent"] == [[a, "LONG"] for a, _ in sent]


SLOW = dict(TWO, universe=["AAA", "C1", "C2", "C3", "C4", "C5", "C6", "xyz:BBB"])
SLOW_DATA = dict(DATA, **{c: _rows(FLAT) for c in SLOW["universe"][1:-1]})


def test_a_thrown_away_tick_keeps_its_progress(monkeypatch):
    """Ignas, 4 Dec (1239): the scaffold throws away a tick that returns [] after a failed read, its state with
    it, so the saved progress never moved and every tick started again from the first market. With 30 s reads
    a tick reaches five markets; AAA fails on every tick and C1-C6 are quiet, so every tick read AAA and C1-C4
    and xyz:BBB's breakout sat the bar out. What a thrown-away tick decided now stays in the scanner process:
    the second tick goes on from C5 and sends xyz:BBB, expiring with the window as before."""
    state = _TxState()
    out, kept, _ = _tick(monkeypatch, state, CLOSE_S + 37, SLOW, SLOW_DATA, fail={"AAA"})
    assert out == [] and not kept and state.rows == []                   # thrown away: AAA failed, no signal
    out, kept, mcp = _tick(monkeypatch, state, CLOSE_S + 337, SLOW, SLOW_DATA, fail={"AAA"})
    assert [a["asset"] for t, a in mcp.calls if t == "market_get_asset_data"] == ["AAA", "C5", "C6", "xyz:BBB"]
    assert [(s["asset"], s["direction"], s["valid_for_seconds"]) for s in out] == [("xyz:BBB", "SHORT", 413)]
    assert kept and state.last()["done"] == sorted(SLOW["universe"][1:]) and state.last()["pending"] == ["AAA"]


def test_a_signal_in_a_thrown_away_tick_is_decided_again(monkeypatch):
    """The process keeps only markets decided without a signal. A tick that sent signals and was thrown away all
    the same (a timeout, a failed state write) never delivered them: the next tick decides those markets again,
    and only those."""
    state = _TxState()
    out, _, _ = _tick(monkeypatch, state, CLOSE_S + 37, FOUR, DATA4, keep=False)
    assert [s["asset"] for s in out] == ["AAA", "xyz:BBB"] and state.rows == []
    out, kept, mcp = _tick(monkeypatch, state, CLOSE_S + 337, FOUR, DATA4)
    assert [a["asset"] for t, a in mcp.calls if t == "market_get_asset_data"] == ["AAA", "xyz:BBB"]
    assert kept and [(s["asset"], s["direction"]) for s in out] == [("AAA", "LONG"), ("xyz:BBB", "SHORT")]


def test_a_squeeze_that_lasts_keeps_the_window_open():
    """Ignas, 4 Dec (1239): eligibility renews on every squeezed bar, as in the replay behind the numbers.
    Here the quiet began 25 bars before the break, and the break still counts."""
    res = _decide(UP)
    assert res["status"] == "ok" and res["direction"] == "LONG" and res["squeeze_age"] <= P["valid"]


def test_leverage_is_a_whole_number_capped_at_the_market_maximum(monkeypatch):
    out = _run(monkeypatch, _MCP(DATA), state=_State(), inputs=dict(TWO, leverage=4))
    assert [s["leverage"] for s in out] == [4, 3]                              # xyz:BBB tops out at 3x
    out = _run(monkeypatch, _MCP(DATA), state=_State(), inputs=dict(TWO, leverage=2.5))
    assert [s["leverage"] for s in out] == [2, 2]
    assert "not a whole number" in out[0]["data"]["reasons"][-1]


def test_the_20x_ceiling_is_the_maxLeverage_input_so_a_variant_can_raise_it(monkeypatch):
    """1.0.2: the 20x ceiling was a constant, so a simulation variant above 20x was refused outright. It is
    now the `maxLeverage` input (a number; maxLev stays the per-market map) with that 20 as its default:
    shipped or unset, every signal is what it was, and each market's maximum still applies."""
    assert INPUTS["maxLeverage"] == scan._MAX_LEVERAGE == 20
    wide = {"success": True, "data": {"candles": {"4h": DATA["AAA"]}, "max_leverage": 50}}   # AAA allows 50x
    unset = {k: v for k, v in TWO.items() if k != "maxLeverage"}

    def lev(base, **kw):
        inputs = dict(base, maxLev={"AAA": 50, "xyz:BBB": 3}, **kw)
        out = _run(monkeypatch, _MCP(DATA, answer={"AAA": wide}), state=_State(), inputs=inputs)
        return [s["leverage"] for s in out]

    assert lev(TWO) == lev(unset) == [3, 3]
    assert lev(TWO, leverage=25) == lev(unset, leverage=25) == [20, 3]      # the default ceiling; BBB's own 3x
    assert lev(TWO, leverage=25, maxLeverage=25) == [25, 3]                 # raised with the leverage
    assert lev(TWO, leverage=25, maxLeverage=0) == [20, 3]                  # not a usable cap: the default


def test_without_scanner_memory_only_the_first_tick_decides(monkeypatch):
    assert len(_run(monkeypatch, _MCP(DATA), state=None)) == 2
    mcp = _MCP(DATA)
    assert _run(monkeypatch, mcp, at=CLOSE_S + 337, state=None) == [] and mcp.calls == []


def test_a_dry_run_reads_every_market_and_shows_a_signal_shape(monkeypatch):
    state = _State()
    state.append({"bar": int(CLOSE_S * 1000) - B, "done": ["AAA", "xyz:BBB"], "sent": [], "held": {}})
    mcp = _MCP(DATA)
    assert len(_run(monkeypatch, mcp, at=CLOSE_S + 5000, state=state, dry_run=True)) == 2   # ignores the memory
    assert sum(1 for t, _ in mcp.calls if t == "market_get_asset_data") == 2
    quiet = _MCP({"AAA": _rows(FLAT), "xyz:BBB": _rows(FLAT)})
    out = _run(monkeypatch, quiet, at=CLOSE_S + 5000, state=_State(), dry_run=True)
    assert len(out) == 1 and out[0]["data"]["reasons"] == ["dry-run shape check, never sent in a real run"]


# ── 5. the measured parameters ─────────────────────────────────────────────────────────────────

def test_the_measured_parameters_are_the_shipped_ones():
    """Study replay (4 Dec 2026) on Hyperliquid hourly candles, May - 4 Dec 2026: entry at the next
    hour's open, stop and ladder on the hourly extremes, 0.11% (crypto) / 0.04% (xyz) a round trip,
    funding at each market's average rate; portfolio of 4 slots, 3 a side, 1% at risk a trade.

    The rule as studied (ATR baseline over 180 bars) at 3x with a 15% ROE stop: 112 trades,
    +0.30R, +36.4%, worst drawdown 6.0%. This package's rule (150-bar baseline, which a 180-candle
    read allows, and the squeeze read on every bar): 111 trades, +0.23R, +27.0%, worst drawdown 5.9%;
    its scan() reproduced all 613 replay signals (18 Jun - 4 Dec 2026) bar for bar on the same
    candles. The 5% stop was picked from a handful of stops on this one history: it is fitted.
    """
    assert (INPUTS["leverage"], DSL["phase1"]["max_loss_pct"], INPUTS["marginPct"]) == (3, 15, 6.67)
    assert INPUTS["atrBaselineBars"] == 150
