"""The loss-only cooldown snippet in risk-gates.md is copied into users' live scanners, so run it."""
import os
import re

REF = os.path.join(os.path.dirname(__file__), "..", "references", "risk-gates.md")
NOW, HOUR, WINDOW = 1_800_000_000, 3600, 12 * 3600


def _run(rows, held=(), saved=None, now=NOW):
    with open(REF, encoding="utf-8") as f:
        code = re.search(r"```python\n(def loss_cooldown\(.*?)```", f.read(), re.S).group(1)
    ns = {}
    exec(code, ns)
    return ns["loss_cooldown"](rows, list(held), saved or {}, WINDOW, now)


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


def test_a_full_page_inside_the_window_blocks_coins_it_does_not_show():
    blocked, _ = _run([_row("BTC", HOUR, 1)] * 50)
    assert blocked("SOL") and not blocked("BTC")
    blocked, _ = _run([_row("BTC", HOUR, 1)] * 49 + [_row("BTC", 13 * HOUR, 1)])
    assert not blocked("SOL")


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


def test_a_wait_that_is_never_matched_expires():
    blocked, _ = _run([], saved={"held": ["ETH"], "waiting": {}, "ts": NOW - WINDOW})
    assert not blocked("ETH")
