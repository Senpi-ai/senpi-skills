"""The loss-only cooldown snippet in risk-gates.md is copied into users' live scanners, so run it."""
import os
import re
import sys

REF = os.path.join(os.path.dirname(__file__), "..", "references", "risk-gates.md")
NOW, HOUR, WINDOW = 1_800_000_000, 3600, 12 * 3600


def _snippet():
    with open(REF, encoding="utf-8") as f:
        code = re.search(r"```python\n(def loss_cooldown\(.*?)```", f.read(), re.S).group(1)
    ns = {}
    exec(code, ns)
    return ns


def _run(rows, held=(), saved=None, now=NOW, **page_info):
    ns = _snippet()
    history = rows if rows is None else {"closed_positions": rows, "page_info": page_info}
    return ns["loss_cooldown"](history, list(held), saved or {}, WINDOW, now)


def _row(coin, ago_s, pnl):
    return {"coin": coin, "closeTime": NOW - ago_s, "realizedPnl": str(pnl)}


def test_only_a_recent_latest_loss_blocks():
    rows = [_row("ETH", HOUR, 5), _row("xyz:RIVN", 2 * HOUR, -1), _row("ETH", 3 * HOUR, -9),
            _row("SOL", 13 * HOUR, -4)]
    blocked, _ = _run(rows)
    assert blocked("xyz:RIVN")
    assert not blocked("ETH")       # its latest close won
    assert not blocked("SOL")       # its loss has expired
    assert not blocked("BTC")       # never traded


def test_unread_pages_inside_the_window_block_coins_this_page_does_not_show():
    wins = [_row("BTC", HOUR, 1)] * 50
    for info in ({"hasNextPage": True}, {}):        # no flag: a full page may have more behind it
        blocked, _ = _run(wins, **info)
        assert blocked("SOL") and not blocked("BTC")
    assert not _run(wins, hasNextPage=False)[0]("SOL")
    assert not _run(wins[:1])[0]("SOL")           # no flag, short page: nothing is hidden
    assert not _run(wins[:49] + [_row("BTC", 13 * HOUR, 1)], hasNextPage=True)[0]("SOL")


def test_a_vanished_position_waits_across_ticks_until_its_close_shows():
    _, saved = _run([], held=["ETH"], now=NOW - 600.5)
    old_win = _row("ETH", 2 * HOUR, 3)
    blocked, saved = _run([old_win], saved=saved, now=NOW - 300)
    assert blocked("ETH")           # gone from the book, its close is not in history yet
    blocked, saved = _run([old_win], saved=saved)
    assert blocked("ETH")           # still waiting on the second flat tick
    won, after = _run([_row("ETH", 500, 2), old_win], saved=saved)
    assert not won("ETH") and after["waiting"] == {}
    lost, _ = _run([_row("ETH", 500, -2), old_win], saved=saved)
    assert lost("ETH")


def test_a_close_in_the_same_second_as_the_last_tick_still_matches():
    _, saved = _run([], held=["ETH"], now=NOW - 300 + 0.7)
    blocked, _ = _run([_row("ETH", 300, 2)], saved=saved)
    assert not blocked("ETH")


def test_an_unmatched_wait_runs_from_the_first_tick_the_coin_was_gone():
    gone = NOW - WINDOW + 60
    _, saved = _run([], saved={"held": ["ETH"], "waiting": {}, "ts": gone - 300}, now=gone)
    blocked, saved = _run([], saved=saved)
    assert blocked("ETH")           # a full window since it was last held, but not since it closed
    assert not _run([], saved=saved, now=NOW + 61)[0]("ETH")


def test_a_failed_read_blocks_every_coin_and_keeps_the_saved_state():
    saved = {"held": ["ETH"], "waiting": {}, "ts": NOW - 300}
    blocked, after = _run(None, saved=saved)
    assert blocked("SOL") and after == saved


def test_only_a_later_win_on_the_same_side_clears_a_timer():
    drop = _snippet()["drop_won_timers"]
    keys = ["ETH_LONG", "ETH_SHORT", "XYZ:RIVN_SHORT", "SOL_LONG", "BTC_LONG"]
    timers = dict.fromkeys(keys, NOW - 2 * HOUR)
    rows = [dict(_row("ETH", HOUR, 5), type="Close Long"), dict(_row("xyz:RIVN", HOUR, 1), type="Close Short"),
            dict(_row("SOL", HOUR, -5), type="Close Long"), dict(_row("BTC", 3 * HOUR, 5), type="Close Long")]
    assert set(drop({"closed_positions": rows}, timers)) == {"ETH_SHORT", "SOL_LONG", "BTC_LONG"}
    assert drop(None, timers) == timers


def test_coin_case_does_not_matter():
    blocked, _ = _run([_row("xyz:BRENTOIL", HOUR, -5)])
    assert blocked("XYZ:BRENTOIL") and blocked("xyz:BRENTOIL")
    _, saved = _run([], held=["xyz:RIVN"], now=NOW - 300)
    assert _run([], held=["XYZ:RIVN"], saved=saved)[1]["waiting"] == {}
    old = {"held": ["xyz:RIVN"], "waiting": {"xyz:BRENTOIL": [NOW - 600, NOW - 300]}, "ts": NOW - 300}
    blocked, after = _run([], held=["xyz:RIVN"], saved=old)
    assert blocked("xyz:BRENTOIL") and list(after["waiting"]) == ["XYZ:BRENTOIL"]


class _Ctx:
    wallet = "wallet"

    def __init__(self, rows, fail_at=None, flag=True):
        self.rows, self.fail_at, self.flag, self.calls, self.senpi_mcp = rows, fail_at, flag, 0, self

    def call_tool(self, name, args):
        assert name == "discovery_get_trader_history" and args["trader_address"] == "wallet"
        self.calls += 1
        if self.calls == self.fail_at:
            raise RuntimeError("read failed")
        o = args["offset"]
        info = {"hasNextPage": o + 50 < len(self.rows)} if self.flag else None
        return {"success": True, "data": {"closed_positions": self.rows[o:o + 50], "page_info": info}}


def _read_then_block(ctx):
    with open(REF, encoding="utf-8") as f:
        code = re.search(r"```python\n(def read_closes\(.*?)```", f.read(), re.S).group(1)
    ns = {"sys": sys}
    exec(code, ns)
    return _snippet()["loss_cooldown"](ns["read_closes"](ctx, WINDOW, NOW), [], {}, WINDOW, NOW)[0]


def test_a_busy_strategy_can_still_enter_a_coin_it_never_traded():
    for flag in (True, False):
        ctx = _Ctx([_row("BTC", HOUR, 1)] * 70 + [_row("SOL", 2 * HOUR, -4), _row("ETH", 13 * HOUR, -4)], flag=flag)
        blocked = _read_then_block(ctx)
        assert not blocked("AVAX") and blocked("SOL") and ctx.calls == 2


def test_reading_stops_at_the_window_and_at_the_page_cap():
    old = _Ctx([_row("BTC", HOUR, 1)] * 49 + [_row("BTC", 13 * HOUR, 1)] * 100)
    assert not _read_then_block(old)("AVAX") and old.calls == 1
    busy = _Ctx([_row("BTC", HOUR, 1)] * 400)
    assert _read_then_block(busy)("AVAX") and busy.calls == 5      # still unknown after the cap: block
    assert not _read_then_block(_Ctx([]))("AVAX")


def test_a_failed_read_on_any_page_blocks_every_coin():
    for page in (1, 2):
        assert _read_then_block(_Ctx([_row("BTC", HOUR, 1)] * 70, fail_at=page))("AVAX")
