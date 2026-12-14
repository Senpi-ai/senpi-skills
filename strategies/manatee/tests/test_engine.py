"""Manatee engine tests. Pure math + scan() smoke runs against a fake ctx (no network).
Run: python3 -m pytest strategies/manatee/tests -q"""
import os
import sys
import time
import types

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "main", "scanners"))
import scan     # noqa: E402
import scoring  # noqa: E402

_RT = yaml.safe_load(open(os.path.join(HERE, "..", "main", "runtime.yaml"), encoding="utf-8"))
INPUTS = _RT["scanners"][1]["inputs"]
SCHEMA = _RT["scanners"][1]["signal_data_schema"]
CLIP = float(INPUTS["marginPct"])
LEV = int(INPUTS["leverage"])


def _bar(t, px):
    return {"t": t, "o": str(px), "h": str(px), "l": str(px), "c": str(px), "v": "1000.0"}


def _flat(n=70, px=100.0):
    return [_bar(i, px) for i in range(n)]


def _closed(px, n=70):
    """n flat closed bars at 100 then one closed bar at px. n clears minHistoryBars (60): a name
    with less history than that is not judged at all."""
    return _flat(n) + [_bar(n, px)]


def _pos(px, clips=1.0, short=False, account=10_000.0):
    """A held (szi, entry) whose cost basis (size x entry / leverage) is `clips` entry clips."""
    sz = clips * CLIP / 100.0 * account * LEV / px
    return (-sz if short else sz, px)


def _seed(st, entries, **extra):
    """State a 3.0 scanner wrote, so its add counts are FILLS (see scan.STATE_VERSION)."""
    st.append({"v": scan.STATE_VERSION, "acted": {}, "entries": entries, **extra})


# ── the stretch picks the side; nothing fires inside the band ──

def test_below_the_mean_is_long_above_is_short_inside_is_nothing():
    lo = scoring.build_thesis("DOT", _closed(94.0), INPUTS)
    hi = scoring.build_thesis("DOT", _closed(106.0), INPUTS)
    assert lo and lo["direction"] == "LONG" and lo["dev_pct"] < -5
    assert hi and hi["direction"] == "SHORT" and hi["dev_pct"] > 5
    assert scoring.build_thesis("DOT", _closed(97.0), INPUTS) is None
    assert scoring.build_thesis("DOT", _closed(103.0), INPUTS) is None


def test_too_little_history_is_nothing():
    assert scoring.build_thesis("DOT", _closed(94.0, n=6), INPUTS) is None
    assert scoring.build_thesis("DOT", _closed(94.0, n=8), INPUTS) is not None


def test_the_mean_excludes_the_bar_being_judged():
    """A 7-day mean of the seven bars BEFORE the close: the stretch is measured against them."""
    th = scoring.build_thesis("DOT", _closed(94.0), INPUTS)
    assert th["dev_pct"] == -6.0


def test_bands_follow_depth():
    assert scoring.build_thesis("DOT", _closed(94.0), INPUTS)["band"] == "base"
    assert scoring.build_thesis("DOT", _closed(92.0), INPUTS)["band"] == "deep"
    assert scoring.build_thesis("DOT", _closed(89.0), INPUTS)["band"] == "extreme"


def test_string_candle_values_are_read():
    th = scoring.build_thesis("DOT", _closed(94.0), INPUTS)
    assert th and th["ret_pct"] == -6.0


# ── marginPct is a PERCENT; a clip is never rescaled ──

def test_sizing_is_a_percent_and_an_add_is_the_entry_clip_again():
    assert scoring.sizing_for(INPUTS) == (LEV, CLIP)
    assert "addMarginPct" not in INPUTS                    # an add carries no size of its own since 3.0:
    assert float(INPUTS["addMarginMultiple"]) == 1.0       #   1.0 = one entry clip per add: three equal clips
    assert CLIP > 1.0   # min_budget resolves a slot only above 1; a sub-1 value reads as a pasted
                        # fraction and validate_strategy REFUSES it. This is why 2.0.0 carries the
                        # leverage change in SLOTS (19 -> 10) rather than in the clip (1.5 -> 0.75):
                        # the "same notional on half the margin" version cannot be expressed here.


# ── the emitted data{} never carries a null and only declared keys ──

def test_signal_data_has_no_nulls_and_only_declared_keys():
    th = scoring.build_thesis("DOT", _closed(94.0), INPUTS)
    th["ret_pct"] = None
    data = scoring.signal_data(th, 1, "entry", 0)
    assert "retPct" not in data
    assert all(v is not None for v in data.values())
    assert set(data) <= set(SCHEMA)
    assert {"score", "direction", "leverage"} <= set(data)


# ── scan(): a fake MCP whose candles end with an IN-PROGRESS bar back at 100 ──

class _State:
    def __init__(self):
        self.h = []

    def last(self):
        return self.h[-1] if self.h else None

    def append(self, x):
        self.h.append(x)


class _Mcp:
    def __init__(self, held, px, listed=("BTC", "DOT", "UNI", "SOL"), account=10_000.0, bar_t=70,
                 margin_used=None, oi=None, xyz=()):
        self.held, self.px, self.listed, self.account, self.bar_t = held, px, listed, account, bar_t
        self.xyz = tuple(xyz)                  # the equities board, served only for dex="xyz"
        # OI per name, descending in the order given, so derive_universe's ranking is deterministic
        self.oi = oi or {n: 9e8 - i for i, n in enumerate(tuple(listed) + self.xyz)}
        self.margin_used = margin_used or {}   # name -> marginUsed, so a position can be shown at a
                                               # size this scanner never emitted (a double fill)
        self.dex_seen = {}                     # asset -> the dex the candle read carried
        self.inst_calls = []                   # the dex of each market_list_instruments read

    def call_tool(self, name, args):
        if name == "strategy_get_clearinghouse_state":
            used = 100.0 * len(self.held)
            return {"data": {"main": {
                "marginSummary": {"accountValue": str(self.account), "totalMarginUsed": str(used)},
                "withdrawable": str(self.account - used),
                "assetPositions": [{"position": {"coin": c, "szi": str(sz), "entryPx": str(e),
                                                 "marginUsed": str(self.margin_used.get(c, 100.0))}}
                                   for c, (sz, e) in self.held.items()]}}}
        if name == "market_list_instruments":
            # production: `dex` is a FILTER — no dex returns BOTH boards (verified 2026-10-16)
            self.inst_calls.append(args.get("dex") or "")
            board = self.xyz if args.get("dex") == "xyz" else tuple(self.listed) + self.xyz
            rows = [{"name": n, "is_delisted": False,
                     "context": {"openInterest": str(self.oi.get(n, 9e8)), "markPx": "1.0"}}
                    for n in board]
            if args.get("dex") != "xyz":
                rows.append({"name": "XRP", "is_delisted": True,
                             "context": {"openInterest": "9e8", "markPx": "1.0"}})
            return {"data": {"instruments": rows}}
        if name == "market_get_asset_data":
            self.dex_seen[args["asset"]] = args.get("dex")
            px = self.px.get(args["asset"], 100.0)
            closed = _flat(70) + [_bar(self.bar_t, px)]   # 71 closed bars clears minHistoryBars
            return {"data": {"candles": {args["candle_intervals"][0]: closed + [_bar(self.bar_t + 1, 100.0)]}}}   # last = in progress
        return None


def _ctx(held, px, state=None, listed=("BTC", "DOT", "UNI", "SOL"), account=10_000.0, bar_t=70,
         margin_used=None, oi=None, xyz=()):
    return types.SimpleNamespace(senpi_mcp=_Mcp(held, px, listed, account, bar_t, margin_used, oi, xyz),
                                 state=state or _State(), wallet="0xwallet")


def test_scan_opens_both_sides_on_the_closed_bar_and_skips_the_band_and_delisted_names():
    out = scan.scan(INPUTS, _ctx({}, {"DOT": 94.0, "UNI": 106.5, "BTC": 98.0, "SOL": 93.0, "XRP": 90.0},
                                listed=("BTC", "DOT", "UNI", "SOL")))
    got = {o["asset"]: (o["direction"], o["marginPct"], o["leverage"], o["data"]["kind"]) for o in out}
    assert got == {"DOT": ("LONG", CLIP, LEV, "entry"), "UNI": ("SHORT", CLIP, LEV, "entry"), "SOL": ("LONG", CLIP, LEV, "entry")}
    for o in out:
        assert all(v is not None for v in o["data"].values()) and set(o["data"]) <= set(SCHEMA)


def test_scan_acts_once_per_closed_bar():
    """Once per bar for a name that actually TRADED. The book is shown held from the second tick on:
    with an empty book the emit would read as never-opened and earn its one retry (see
    test_an_emit_the_action_layer_never_opened_is_retried_once_in_the_same_bar)."""
    st = _State()
    assert len(scan.scan(INPUTS, _ctx({}, {"DOT": 94.0}, st))) == 1
    assert st.last()["entries"]["DOT"]["clip"] == 150.0                              # the clip it asked for, for its adds
    held = {"DOT": _pos(94.0)}                                                       # the emit filled
    assert scan.scan(INPUTS, _ctx(held, {"DOT": 94.0}, st)) == []                    # same closed bar: already acted
    assert len(scan.scan(INPUTS, _ctx(held, {"DOT": 91.0}, st, bar_t=21))) == 1      # a new closed bar: judged again


def test_an_emit_the_action_layer_never_opened_is_retried_once_in_the_same_bar():
    """`acted` is marked on EMIT, not on fill. A clearinghouse blip between emit and open would
    otherwise cost the whole daily bar (the WLD miss, 2026-10-20)."""
    st = _State()
    assert len(scan.scan(INPUTS, _ctx({}, {"DOT": 94.0}, st))) == 1    # emitted
    assert st.last()["acted"].get("DOT") is not None
    # the open never happened: DOT is still absent from the book on the next tick
    assert len(scan.scan(INPUTS, _ctx({}, {"DOT": 94.0}, st))) == 1    # one more attempt
    assert scan.scan(INPUTS, _ctx({}, {"DOT": 94.0}, st)) == []        # and only one
    assert st.last()["retried"].get("DOT") == st.last()["acted"].get("DOT")


def test_a_name_that_filled_and_was_harvested_is_not_re_entered_in_the_same_bar():
    """The retry must never fire for a position that actually traded: re-entering inside one daily
    bar is the 4h-sampled behaviour the replay showed loses money after fees."""
    st = _State()
    assert len(scan.scan(INPUTS, _ctx({}, {"DOT": 94.0}, st))) == 1          # emitted
    assert scan.scan(INPUTS, _ctx({"DOT": _pos(94.0)}, {"DOT": 94.0}, st)) == []   # filled: on the book
    assert st.last()["entries"]["DOT"]["filled"] is True
    # the DSL harvests it and DOT leaves the book, still inside the same closed bar
    assert scan.scan(INPUTS, _ctx({}, {"DOT": 94.0}, st)) == []
    assert st.last()["acted"].get("DOT") is not None                         # the bar stays spent


def test_scan_adds_once_per_bar_only_while_the_move_deepens_against_an_under_water_position():
    st = _State()
    _seed(st, {"DOT": {"px": 94.0, "adds": 0, "side": "LONG", "t": 0},
               "UNI": {"px": 106.5, "adds": 0, "side": "SHORT", "t": 0}})
    held = {"DOT": _pos(94.0), "UNI": _pos(106.5, short=True), "SOL": _pos(93.0)}
    out = scan.scan(INPUTS, _ctx(held, {"DOT": 91.0, "UNI": 110.0, "SOL": 92.0}, st))
    got = {o["asset"]: (o["direction"], o["data"]["kind"], o["data"]["addIndex"]) for o in out}
    assert got == {"DOT": ("LONG", "add", 1), "UNI": ("SHORT", "add", 1)}           # SOL moved only 1%: no add
    assert scan.scan(INPUTS, _ctx(held, {"DOT": 88.0, "UNI": 114.0}, st)) == []    # same bar: no second add
    for rec in st.last()["entries"].values():
        rec["pending"]["t"] = 0                                                    # sent a day ago: past the spacing
    filled = {"DOT": _pos(92.5, 2), "UNI": _pos(108.2, 2, short=True)}             # both adds landed
    out = scan.scan(INPUTS, _ctx(filled, {"DOT": 94.5, "UNI": 100.0}, st, bar_t=21))
    assert out == []                                                               # DOT above its cost, UNI back at the mean


def test_an_add_is_an_intent_signal_the_runtime_sizes_at_the_positions_own_leverage():
    """2.x sent an add like an open (marginPct + leverage, no intent) and the runtime skipped every
    one as position_already_exists. A 3.0 add asks for the add and carries no size of its own: the
    envelope refuses leverage on an add and marginPct beside addMarginMultiple."""
    st = _State()
    _seed(st, {"DOT": {"px": 94.0, "adds": 0, "side": "LONG", "t": 0}})
    (o,) = scan.scan(INPUTS, _ctx({"DOT": _pos(94.0)}, {"DOT": 91.0}, st))
    assert o["intent"] == "add" and o["addMarginMultiple"] == float(INPUTS["addMarginMultiple"])
    assert "marginPct" not in o and "leverage" not in o
    assert o["direction"] == "LONG" and set(o["data"]) <= set(SCHEMA)


def test_an_add_counts_only_once_the_book_shows_the_position_grew():
    """The runtime's docs: count an add only when it executed. A risk gate, the spacing limit or free
    margin can refuse one, and a refused add moved nothing, so neither the count nor the rung moves
    until the book shows the position bigger than it was when the add was sent."""
    st = _State()
    _seed(st, {"DOT": {"px": 94.0, "adds": 0, "side": "LONG", "t": 0}})
    one = {"DOT": _pos(94.0)}
    assert len(scan.scan(INPUTS, _ctx(one, {"DOT": 91.0}, st))) == 1
    assert scan.scan(INPUTS, _ctx(one, {"DOT": 91.0}, st)) == []                  # settling: nothing more
    rec = st.last()["entries"]["DOT"]
    assert rec["adds"] == 0 and rec["px"] == 94.0 and rec["pending"]["px"] == 91.0   # sent, not counted
    sent = rec["pending"]["t"]
    scan.scan(INPUTS, _ctx({"DOT": _pos(92.5, 2)}, {"DOT": 91.0}, st))            # the book grew
    rec = st.last()["entries"]["DOT"]
    assert rec["adds"] == 1 and rec["px"] == 91.0 and "pending" not in rec       # now it counts
    assert rec["ta"] == sent                                                       # and the runtime's spacing runs from it


def test_an_add_the_book_never_shows_is_retried_once_in_the_bar_from_the_last_filled_rung():
    """A refused add did not happen: the ladder stays on its last FILLED rung, and the name gets one
    more attempt inside the bar, as an unopened entry does — and only one."""
    one = {"DOT": _pos(94.0)}
    st = _State()
    st.append({"v": scan.STATE_VERSION, "acted": {"DOT": "70"}, "retried": {},
               "entries": {"DOT": {"px": 94.0, "adds": 0, "side": "LONG", "t": 0, "filled": True,
                                   "pending": {"px": 91.0, "sz": one["DOT"][0], "t": 0}}}})   # sent long ago
    out = scan.scan(INPUTS, _ctx(one, {"DOT": 91.0}, st))
    assert [o.get("intent") for o in out] == ["add"]                               # one more attempt
    rec = st.last()["entries"]["DOT"]
    assert rec["adds"] == 0 and rec["px"] == 94.0                                  # the rung did not move
    rec["pending"]["t"] = 0                                                        # and that one never fills either
    assert scan.scan(INPUTS, _ctx(one, {"DOT": 91.0}, st)) == []                   # one retry per bar


def test_a_new_close_waits_for_an_add_still_settling():
    """An add sent just before 00:00 UTC is still settling when the next close is judged: the name
    waits for the book rather than sending a second add on top of one in flight."""
    one = {"DOT": _pos(94.0)}
    st = _State()
    st.append({"v": scan.STATE_VERSION, "acted": {"DOT": "69"}, "retried": {},     # the PREVIOUS bar
               "entries": {"DOT": {"px": 94.0, "adds": 0, "side": "LONG", "t": 0, "filled": True,
                                   "pending": {"px": 91.0, "sz": one["DOT"][0], "t": time.time()}}}})
    assert scan.scan(INPUTS, _ctx(one, {"DOT": 88.0}, st)) == []


def test_a_position_first_seen_at_its_add_is_never_reopened_in_the_same_bar():
    """A held position the scanner has no record of (a fresh state over a held book) is marked as
    traded when its first add is written. If the DSL closes it before the next tick, the bar stays
    spent: the one retry is for an entry that never opened, not for a position that traded."""
    st = _State()
    out = scan.scan(INPUTS, _ctx({"DOT": _pos(94.0)}, {"DOT": 91.0}, st))
    assert [o.get("intent") for o in out] == ["add"]
    assert scan.scan(INPUTS, _ctx({}, {"DOT": 91.0}, st)) == []          # closed before the next tick
    assert st.last()["acted"].get("DOT") is not None


def test_a_late_add_keeps_the_next_bar_open_until_the_runtimes_spacing_clears():
    """The runtime refuses an add within min_seconds_between_adds (12h) of the last one. An add that
    filled late in a day would meet the next close inside that window: refused, retried 15 minutes
    later, refused again, and the bar lost. The scanner waits the spacing out without spending the bar."""
    st = _State()
    _seed(st, {"DOT": {"px": 91.0, "adds": 1, "side": "LONG", "t": 0, "filled": True,
                       "clip": 150.0, "base": 150.0, "ta": time.time() - 6 * 3600}})   # filled 6h ago
    two = {"DOT": _pos(92.5, 2)}
    assert scan.scan(INPUTS, _ctx(two, {"DOT": 85.0}, st)) == []          # inside the spacing: wait
    assert st.last()["acted"].get("DOT") is None                          # and the bar is not spent
    st.last()["entries"]["DOT"]["ta"] = time.time() - 13 * 3600            # the spacing has cleared
    assert [o.get("intent") for o in scan.scan(INPUTS, _ctx(two, {"DOT": 85.0}, st))] == ["add"]


def test_an_open_under_the_venue_minimum_does_not_stop_a_deeper_add():
    """Opens in one tick share one clip size, so an open under the minimum means every open is. An
    add is its own position's clip and may still clear it."""
    st = _State()
    _seed(st, {"DOT": {"px": 94.0, "adds": 0, "side": "LONG", "t": 0, "filled": True, "clip": 200.0}})
    inputs = {**INPUTS, "venueMinNotionalUsd": 350.0}      # an open is $297 notional, DOT's add $400
    out = scan.scan(inputs, _ctx({"DOT": _pos(94.0, 200 / 150)}, {"DOT": 91.0, "SOL": 85.0}, st))   # SOL is deeper
    assert [(o["asset"], o.get("intent")) for o in out] == [("DOT", "add")]


def test_an_add_that_does_not_fit_does_not_stop_an_open_that_does():
    st = _State()
    _seed(st, {"DOT": {"px": 94.0, "adds": 0, "side": "LONG", "t": 0, "filled": True, "clip": 200.0}})
    inputs = {**INPUTS, "freeMarginHeadroom": 180.0 / 9_900.0}   # $180 to spend: DOT's add is $200, an open $148.50
    out = scan.scan(inputs, _ctx({"DOT": _pos(94.0, 200 / 150)}, {"DOT": 85.0, "SOL": 93.0}, st))   # DOT is deeper
    assert [(o["asset"], o["data"]["kind"]) for o in out] == [("SOL", "entry")]


def test_a_2x_state_is_read_without_its_add_tallies():
    """2.x counted an add when it was EMITTED, and the runtime skipped every one. A position carried
    over from 2.x holds one clip whatever the old tally says, so its ladder starts from its own
    average entry with no adds — not stuck at 'two adds taken' on adds that never happened."""
    st = _State()
    st.append({"acted": {}, "entries": {"DOT": {"px": 88.0, "adds": 2, "side": "LONG", "t": 0, "filled": True}}})
    out = scan.scan(INPUTS, _ctx({"DOT": _pos(94.0)}, {"DOT": 91.0}, st))
    assert [(o["asset"], o["data"]["addIndex"]) for o in out] == [("DOT", 1)]
    assert st.last()["v"] == scan.STATE_VERSION


def test_an_add_under_the_venue_minimum_skips_that_add_not_the_tick():
    """Opens in one tick share one clip size, so one open under the minimum means all are; adds are
    each their own position's size. A dust position's add is skipped, and the open behind it still goes."""
    st = _State()
    _seed(st, {"DOT": {"px": 94.0, "adds": 0, "side": "LONG", "t": 0}})
    out = scan.scan(INPUTS, _ctx({"DOT": _pos(94.0, 0.01)}, {"DOT": 85.0, "SOL": 93.0}, st))   # DOT is the deeper stretch
    assert [(o["asset"], o["data"]["kind"]) for o in out] == [("SOL", "entry")]


def test_scan_never_adds_past_the_per_name_count():
    """Same book both times, under the cap either way: only the count of FILLED adds differs."""
    def _try(adds):
        st = _State()
        _seed(st, {"DOT": {"px": 94.0, "adds": adds, "side": "LONG", "t": 0}})
        return scan.scan(INPUTS, _ctx({"DOT": _pos(92.5, 2)}, {"DOT": 85.0}, st))

    assert len(_try(int(INPUTS["maxAddsPerAsset"]) - 1)) == 1
    assert _try(int(INPUTS["maxAddsPerAsset"])) == []


def test_the_per_name_cap_is_read_from_the_book_not_from_what_the_scanner_emitted():
    """The cap bounds a book that adds into losers, so it must see the position that EXISTS. A tally
    of emitted signals cannot: FEE_OPTIMIZED_LIMIT occasionally double-fills, and a name carrying more
    clips than the tally says would keep collecting adds on top.

    Same state both times — one add recorded. Only the book differs."""
    def _try(clips):
        st = _State()
        _seed(st, {"DOT": {"px": 94.0, "adds": 1, "side": "LONG", "t": 0}})
        return scan.scan(INPUTS, _ctx({"DOT": _pos(92.5, clips)}, {"DOT": 88.0}, st))

    assert [o["asset"] for o in _try(2)] == ["DOT"]   # 3.0% of account + a 1.5% add <= the 5.0% cap
    assert _try(2.5) == []                            # 3.75% + a 1.5% clip > 5.0%: no add


def test_an_add_buys_the_clip_the_entry_asked_for_not_the_size_it_filled_at():
    """FEE_OPTIMIZED_LIMIT occasionally double-fills an entry. The runtime sizes an add as a multiple
    of the position's cost basis at its first add, so a multiple of 1.0 would double every add too,
    and a small clip (sized off free margin) leaves room under the cap for it. The scanner remembers
    the clip it asked for and sends the multiple that buys that clip; the ladder stops at three clips'
    worth, so a double-filled entry takes one add, not two doubled ones. (Ignas's case: $120 asked,
    $240 filled.)"""
    st = _State()
    _seed(st, {"DOT": {"px": 94.0, "adds": 0, "side": "LONG", "t": 0, "filled": True, "clip": 120.0}})
    (o,) = scan.scan(INPUTS, _ctx({"DOT": _pos(94.0, 1.6)}, {"DOT": 91.0}, st))     # $240 for a $120 clip
    assert o["intent"] == "add" and o["addMarginMultiple"] == 0.5                    # 0.5 x $240 = $120
    rec = st.last()["entries"]["DOT"]
    assert abs(rec["base"] - 240.0) < 1e-6 and rec["clip"] == 120.0                  # what later adds price off
    three = {"DOT": _pos(92.5, 2.4)}                                                  # it filled: $360 on the book
    scan.scan(INPUTS, _ctx(three, {"DOT": 91.0}, st))                                 # settled
    st.last()["entries"]["DOT"]["ta"] = 0                                             # long past the spacing
    # a further 3% lower, under the 5% cap ($360 + $120 = 4.8%), but a fourth clip's worth
    assert scan.scan(INPUTS, _ctx(three, {"DOT": 85.0}, st, bar_t=71)) == []


def test_an_entry_of_unknown_clip_is_never_added_to_at_more_than_a_fresh_clip():
    """With no record of the clip (a fresh state over a held book, or a position carried over from
    2.x) the entry may have been oversized, and nothing says by how much. No entry is ever asked for
    at more than marginPct of the account, so no add is sized above that: one clip, not $300."""
    st = _State()
    (o,) = scan.scan(INPUTS, _ctx({"DOT": _pos(94.0, 2)}, {"DOT": 91.0}, st))
    assert o["intent"] == "add" and o["addMarginMultiple"] == 0.5
    assert st.last()["entries"]["DOT"]["clip"] == 150.0                              # kept, so the next add buys the same


def test_every_add_is_priced_off_the_first_adds_basis_as_the_runtime_prices_it():
    """The runtime freezes the cost basis it sized the first add from and sizes every later add off it.
    After a first add that filled only in part, today's basis divided by the clip count prices the next
    add too small, and the cap would pass an add the runtime then sends larger. (Ignas's case: a $150
    clip, a first add that filled $120, an account of $8,250.)"""
    def _try(account):
        st = _State()
        _seed(st, {"DOT": {"px": 91.0, "adds": 1, "side": "LONG", "t": 0, "filled": True,
                           "clip": 150.0, "base": 150.0}})
        return scan.scan(INPUTS, _ctx({"DOT": _pos(92.5, 1.8)}, {"DOT": 85.0}, st, account=account))

    assert _try(8_250.0) == []                  # $270 + the runtime's $150 = $420, over 5% of $8,250
    (o,) = _try(10_000.0)                       # $420 is 4.2% of $10,000
    assert o["intent"] == "add" and o["addMarginMultiple"] == 1.0


def test_the_cap_is_cost_basis_so_a_deepening_loss_does_not_make_room_for_adds():
    """marginUsed is marked to market and, on an isolated position, carries the unrealised PnL: it
    SHRINKS as a long loses, exactly when this book adds. The cap reads size x entry, which does not.
    The account is 10% below where the $150 clip was sized, so the cap, not the ladder, binds."""
    def _try(clips):
        st = _State()
        _seed(st, {"DOT": {"px": 94.0, "adds": 0, "side": "LONG", "t": 0, "filled": True, "clip": 150.0}})
        return scan.scan(INPUTS, _ctx({"DOT": _pos(92.5, clips)}, {"DOT": 88.0}, st, account=9_000.0,
                                      margin_used={"DOT": 10.0}))

    assert [o["asset"] for o in _try(1.9)] == ["DOT"]     # $285 + $150 = 4.83% of $9,000
    assert _try(2.1) == []                                 # $315 + $150 = 5.17%, though marginUsed is $10


def test_the_recipe_lets_the_runtime_run_the_ladder_and_backs_every_scanner_limit():
    """Without risk.position_scaling the runtime skips every add, which is what 2.x did."""
    ps = _RT["risk"]["position_scaling"]
    assert ps["allow_add"] is True and not ps.get("allow_reduce")
    assert ps["max_adds_per_position"] == int(INPUTS["maxAddsPerAsset"])
    cap = float(INPUTS["maxMarginPctPerAsset"])
    assert 3 * CLIP <= cap <= ps["max_asset_margin_pct"] < 4 * CLIP   # the full ladder fits; four clips' worth
                                                                       #   (a doubled entry plus a doubled add) does not
    assert 3600 <= ps["min_seconds_between_adds"] <= 86400 - 3600      # no two adds from one close; a daily ladder clears it
    assert ps["min_seconds_between_adds"] == int(INPUTS["minSecondsBetweenAdds"])   # the wait the scanner sits out
    assert ps["min_liquidation_distance_pct"] >= 8
    opens = [a for a in _RT["actions"] if a["action_type"] == "OPEN_POSITION"]
    assert opens and all(a["decision_mode"] == "rule" and "manatee_scanner" in a["scanners"] for a in opens)
    dsl = _RT["exit"]["dsl_preset"]
    # the runtime's ladder rules: the max-loss floor from the average entry sits beyond the last
    # planned add, no trailing floor from the high water to clear (an add keeps the high water), no
    # dead_weight_cut
    assert float(dsl["phase1"]["max_loss_pct"]) / LEV > float(INPUTS["addStepPct"]) * int(INPUTS["maxAddsPerAsset"])
    assert dsl["phase1"]["enabled"] is False and "dead_weight_cut" not in dsl


def test_scan_never_adds_against_a_flipped_signal():
    st = _State()
    _seed(st, {"DOT": {"px": 94.0, "adds": 0, "side": "LONG", "t": 0}})
    assert scan.scan(INPUTS, _ctx({"DOT": _pos(94.0)}, {"DOT": 107.0}, st)) == []   # DOT held long, now 7% ABOVE the mean: the DSL owns it


def test_scan_stands_down_when_the_clearinghouse_is_unreadable():
    ctx = _ctx({}, {"DOT": 94.0})
    ctx.senpi_mcp.call_tool = lambda name, args: (_ for _ in ()).throw(RuntimeError("boom")) if name == "strategy_get_clearinghouse_state" else None
    assert scan.scan(INPUTS, ctx) == []


def test_scan_stands_down_on_a_corrupt_clearinghouse_read():
    ctx = _ctx({}, {"DOT": 94.0})
    ctx.senpi_mcp.call_tool = lambda name, args: ({"data": {"main": {"marginSummary": {"accountValue": "1000", "totalMarginUsed": "400"},
                                                                     "withdrawable": "600", "assetPositions": []}}}
                                                  if name == "strategy_get_clearinghouse_state" else None)
    assert scan.scan(INPUTS, ctx) == []


def test_scan_stands_down_when_a_clip_is_under_the_venue_minimum():
    """Free margin x the clip under the $12 minimum: the order would fail, so nothing is emitted."""
    tiny = 12.0 / (CLIP / 100.0 * LEV) * 0.5   # the gate is on NOTIONAL: margin x leverage
    assert scan.scan(INPUTS, _ctx({}, {"DOT": 94.0, "UNI": 106.5}, account=tiny)) == []
    assert len(scan.scan(INPUTS, _ctx({}, {"DOT": 94.0, "UNI": 106.5}, account=tiny * 4)) ) == 2


def test_scan_stops_when_free_margin_is_exhausted_and_serves_the_deepest_stretch_first():
    """Serving `universe` in order meant the names typed first were funded on every tight day and
    the tail never was — a fixed bias, not a tie-break. SOL is 7% from its mean, DOT 6%, UNI 6.5%:
    one clip of budget buys SOL."""
    inputs = {**INPUTS, "freeMarginHeadroom": 1.2 * CLIP / 100.0}
    out = scan.scan(inputs, _ctx({}, {"DOT": 94.0, "UNI": 106.5, "SOL": 93.0}, listed=("DOT", "UNI", "SOL")))
    assert [o["asset"] for o in out] == ["SOL"]


def test_the_last_slot_goes_to_the_deepest_stretch_not_the_first_in_the_list():
    """Same ordering guarantee on slots rather than margin."""
    inputs = {**INPUTS, "maxSlots": 1}
    out = scan.scan(inputs, _ctx({}, {"DOT": 94.0, "UNI": 106.5, "SOL": 93.0}, listed=("DOT", "UNI", "SOL")))
    assert [o["asset"] for o in out] == ["SOL"]


def test_a_name_skipped_for_margin_is_retried_rather_than_marked_judged():
    inputs = {**INPUTS, "freeMarginHeadroom": 1.2 * CLIP / 100.0}
    st = _State()
    assert [o["asset"] for o in scan.scan(inputs, _ctx({}, {"DOT": 94.0, "SOL": 93.0}, st, listed=("DOT", "SOL")))] == ["SOL"]
    assert "DOT" not in st.last()["acted"]          # not judged — it never got a decision
    assert "DOT" in [o["asset"] for o in scan.scan(INPUTS, _ctx({"SOL": _pos(93.0)}, {"DOT": 94.0}, st, listed=("DOT", "SOL")))]


def test_a_round_trip_counts_the_venue_base_rates_and_no_senpi_fee():
    """The fee inputs are a CEILING for an inert gate, never a quote: the venue's base rates, which the
    account's HL volume tier only lowers. Senpi adds no fee on a paid plan, so none is assumed; an
    account can still count another fee on both legs through `builderFeeBps`."""
    assert "builderFeeBps" not in INPUTS
    assert scoring.roundtrip_fee_pct(INPUTS) == (1.5 + 4.5) / 100.0
    own = {**INPUTS, "builderFeeBps": 2.0}
    assert scoring.roundtrip_fee_pct(own) == (1.5 + 2.0 + 4.5 + 2.0) / 100.0
    # inert at the shipped harvest, by design
    assert float(INPUTS["expectedCapturePct"]) > scoring.roundtrip_fee_pct(INPUTS) * float(INPUTS["feeCoverMultiple"])


def test_the_drawdown_halt_sits_beyond_the_worst_replayed_drawdown():
    """-26.1% (Jul 2024 - Jun 2025, 4h-close arming) is the worst the replay produced. The halt is
    LATCHED, so one set inside that range does not shade the result — it ends the run."""
    assert float(_RT["risk"]["guard_rails"]["drawdown_halt_pct"]) > 26.1


# ── the universe is read off the venue, not typed ──

def test_derive_universe_ranks_by_open_interest_and_applies_the_floor():
    insts = {"BTC": {"venue_name": "BTC", "oi_usd": 3.2e9, "delisted": False},
             "DOT": {"venue_name": "DOT", "oi_usd": 5e6, "delisted": False},     # under the floor
             "SOL": {"venue_name": "SOL", "oi_usd": 5.9e8, "delisted": False},
             "DEAD": {"venue_name": "DEAD", "oi_usd": 9e9, "delisted": True}}
    assert scan.derive_universe(insts, 5e7, 24) == ["BTC", "SOL"]
    assert scan.derive_universe(insts, 5e7, 1) == ["BTC"]
    assert scan.derive_universe(insts, 0, 24) == ["BTC", "SOL", "DOT"]           # no floor: all live


def test_derive_universe_returns_the_venues_own_spelling():
    """kSHIB does not survive upper(), and `asset` is what the order carries — returning the KEY
    would emit KSHIB and be refused as an unknown asset."""
    insts = {"KSHIB": {"venue_name": "kSHIB", "oi_usd": 9e8, "delisted": False}}
    assert scan.derive_universe(insts, 5e7, 24) == ["kSHIB"]


def test_derive_universe_spans_both_boards_and_ranks_them_together():
    """Replayed 2026-06-19..10-16 the equities board carried this rule (+1.005% net per clip)
    while the perp board did not pay its own fees (+0.02%). One ranking over both."""
    insts = {"BTC": {"venue_name": "BTC", "oi_usd": 3e9, "delisted": False},
             "XYZ:NVDA": {"venue_name": "xyz:NVDA", "oi_usd": 9e9, "delisted": False}}
    assert scan.derive_universe(insts, 5e7, 24) == ["xyz:NVDA", "BTC"]
    assert scan.derive_universe(insts, 5e9, 24) == ["xyz:NVDA"]     # the floor still bites
    assert scan.derive_universe(insts, 5e7, 1) == ["xyz:NVDA"]      # so does the cap


def test_one_ticker_on_two_boards_is_served_from_the_deeper_one_only():
    """held/acted/entries are keyed by the BARE name, so serving both halves of a ticker would
    merge two positions under one key and let the per-name cap count one of them twice."""
    insts = {"HOOD": {"venue_name": "HOOD", "oi_usd": 2e8, "delisted": False},
             "XYZ:HOOD": {"venue_name": "xyz:HOOD", "oi_usd": 7e8, "delisted": False}}
    assert scan.derive_universe(insts, 5e7, 24) == ["xyz:HOOD"]
    insts["HOOD"]["oi_usd"] = 9e8
    assert scan.derive_universe(insts, 5e7, 24) == ["HOOD"]


def test_a_held_name_is_judged_and_added_to_on_the_board_it_was_opened_on():
    """One ticker can name a market on each board. derive_universe serves the deeper of the two,
    and depth can change hands while a position is held: read off the other board, the add would be
    judged on another market's candles and sent where nothing is held."""
    st = _State()
    deep_perp = {"STX": 9e8, "xyz:STX": 5e8}
    out = scan.scan(INPUTS, _ctx({}, {"STX": 94.0}, st, listed=("STX",), xyz=("xyz:STX",), oi=deep_perp))
    assert [o["asset"] for o in out] == ["STX"]                                  # opened on the perp board
    assert st.last()["entries"]["STX"]["venue"] == "STX"
    deep_xyz = {"STX": 5e8, "xyz:STX": 9e8}                                      # the equity is deeper now
    ctx = _ctx({"STX": _pos(94.0)}, {"STX": 91.0, "xyz:STX": 100.0}, st, listed=("STX",), xyz=("xyz:STX",),
               oi=deep_xyz, bar_t=71)
    out = scan.scan(INPUTS, ctx)
    assert [(o["asset"], o.get("intent")) for o in out] == [("STX", "add")]
    assert "xyz:STX" not in ctx.senpi_mcp.dex_seen                              # the other board is never read


def test_a_held_name_under_the_floor_stays_on_the_board_it_was_opened_on():
    """Same rule for a held name re-added below the OI floor: it returns as the market it was opened
    on, not whichever board's book of that ticker happens to be deeper."""
    st = _State()
    _seed(st, {"STX": {"px": 94.0, "adds": 0, "side": "LONG", "t": 0, "filled": True, "clip": 150.0, "venue": "STX"}})
    thin = {"DOT": 9e8, "STX": 1e6, "xyz:STX": 2e6}        # both STX books under the floor; the equity is deeper
    ctx = _ctx({"STX": _pos(94.0)}, {"STX": 91.0, "xyz:STX": 100.0}, st, listed=("DOT", "STX"), xyz=("xyz:STX",), oi=thin)
    assert [(o["asset"], o.get("intent")) for o in scan.scan(INPUTS, ctx)] == [("STX", "add")]


def test_dex_is_sent_on_every_equities_market_read():
    """xyz (HIP-3) names resolve only with dex='xyz'; sending none reads an empty board and the
    name is silently never judged."""
    ctx = _ctx({}, {"xyz:NVDA": 94.0, "DOT": 94.0}, listed=("DOT",), xyz=("xyz:NVDA",))
    assert sorted(o["asset"] for o in scan.scan(INPUTS, ctx)) == ["DOT", "xyz:NVDA"]
    assert ctx.senpi_mcp.dex_seen == {"DOT": "", "xyz:NVDA": "xyz"}


def test_a_held_equity_below_the_floor_stays_in_scope_under_its_venue_spelling():
    """The clearinghouse reports the BARE name. Re-adding that bare name would send the candle
    read to the main board, find nothing, and quietly stop the position being added to."""
    st = _State()
    _seed(st, {"NVDA": {"px": 94.0, "adds": 0, "side": "LONG", "t": 0}})
    ctx = _ctx({"NVDA": _pos(94.0)}, {"xyz:NVDA": 91.0}, st, listed=("DOT",), xyz=("xyz:NVDA",),
               oi={"DOT": 9e8, "xyz:NVDA": 5e6})          # the held name is under the floor now
    out = scan.scan(INPUTS, ctx)
    assert [(o["asset"], o["data"]["kind"]) for o in out] == [("xyz:NVDA", "add")]
    assert ctx.senpi_mcp.dex_seen["xyz:NVDA"] == "xyz"


def test_one_instrument_read_serves_both_boards():
    """`dex` is a FILTER: the no-dex read already carries the xyz board, so asking for it again
    every tick is a wasted call and an extra way to fail."""
    ctx = _ctx({}, {"DOT": 94.0, "xyz:NVDA": 94.0}, listed=("DOT",), xyz=("xyz:NVDA",))
    assert sorted(o["asset"] for o in scan.scan(INPUTS, ctx)) == ["DOT", "xyz:NVDA"]
    assert ctx.senpi_mcp.inst_calls == [""]


def test_the_equities_board_is_asked_for_by_name_when_the_merged_read_lacks_it():
    """If the venue ever stops folding xyz into the default read, the half of this universe
    that carries the strategy must not vanish in silence."""
    ctx = _ctx({}, {"DOT": 94.0, "xyz:NVDA": 94.0}, listed=("DOT",), xyz=("xyz:NVDA",))
    real = ctx.senpi_mcp.call_tool
    def only_perps(n, a):
        r = real(n, a)
        if n == "market_list_instruments" and not a.get("dex"):
            r["data"]["instruments"] = [i for i in r["data"]["instruments"]
                                        if not str(i["name"]).startswith("xyz:")]
        return r
    ctx.senpi_mcp.call_tool = only_perps
    assert sorted(o["asset"] for o in scan.scan(INPUTS, ctx)) == ["DOT", "xyz:NVDA"]
    assert ctx.senpi_mcp.inst_calls == ["", "xyz"]


def test_an_unreadable_equities_fallback_trades_nothing_rather_than_half_a_universe():
    """A half-read universe is not a smaller universe — it is a different strategy, aimed at
    whichever board happened to answer."""
    ctx = _ctx({}, {"DOT": 94.0}, listed=("DOT",), xyz=("xyz:NVDA",))
    real = ctx.senpi_mcp.call_tool
    def no_xyz_anywhere(n, a):
        if n == "market_list_instruments":
            if a.get("dex") == "xyz":
                real(n, a)          # still record the call
                return None
            r = real(n, a)
            r["data"]["instruments"] = [i for i in r["data"]["instruments"]
                                        if not str(i["name"]).startswith("xyz:")]
            return r
        return real(n, a)
    ctx.senpi_mcp.call_tool = no_xyz_anywhere
    assert scan.scan(INPUTS, ctx) == []


def test_an_unreadable_instrument_list_trades_nothing_rather_than_an_unvetted_board():
    """None and {} are opposite facts once the universe is derived from the read."""
    ctx = _ctx({}, {"DOT": 94.0})
    real = ctx.senpi_mcp.call_tool
    ctx.senpi_mcp.call_tool = lambda n, a: (None if n == "market_list_instruments" else real(n, a))
    assert scan.scan(INPUTS, ctx) == []


def test_a_name_under_the_floor_is_not_opened_but_a_held_one_is_still_managed():
    """The floor selects what to START. A position already on keeps its adds — the DSL owns its
    exit, and dropping it from scope would only stop it being scaled."""
    thin = {"DOT": 5e6, "SOL": 9e8}
    assert [o["asset"] for o in scan.scan(INPUTS, _ctx({}, {"DOT": 94.0, "SOL": 93.0},
                                                       listed=("DOT", "SOL"), oi=thin))] == ["SOL"]
    st = _State()
    _seed(st, {"DOT": {"px": 94.0, "adds": 0, "side": "LONG", "t": 0}})
    out = scan.scan(INPUTS, _ctx({"DOT": _pos(94.0)}, {"DOT": 91.0}, st, listed=("DOT", "SOL"), oi=thin))
    assert [o["asset"] for o in out] == ["DOT"] and out[0]["data"]["kind"] == "add"


def test_a_freshly_listed_name_is_not_judged_until_it_has_history():
    """minHistoryBars: the venue-wide measurement behind the OI floor excluded late listings, and
    they underperformed by about 17% — so a name the measurement never saw is not traded."""
    short = _ctx({}, {"DOT": 94.0}, listed=("DOT",))
    short.senpi_mcp.bar_t = 20
    real = short.senpi_mcp.call_tool

    def few(n, a):
        if n == "market_get_asset_data":
            return {"data": {"candles": {a["candle_intervals"][0]: _flat(20) + [_bar(20, 94.0), _bar(21, 100.0)]}}}
        return real(n, a)
    short.senpi_mcp.call_tool = few
    assert scan.scan(INPUTS, short) == []
