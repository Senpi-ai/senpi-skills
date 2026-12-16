"""The loss-only cooldown snippet in risk-gates.md is copied into users' live scanners, so run it."""
import os
import re

REF = os.path.join(os.path.dirname(__file__), "..", "references", "risk-gates.md")
NOW, HOUR = 1_800_000_000, 3600


def _fn():
    with open(REF, encoding="utf-8") as f:
        code = re.search(r"```python\n(def loss_cooldown\(.*?)```", f.read(), re.S).group(1)
    ns = {}
    exec(code, ns)
    return ns["loss_cooldown"]


class _Ctx:
    wallet = "wallet"

    def __init__(self, rows):
        self.rows, self.senpi_mcp = rows, self

    def call_tool(self, name, args):
        assert name == "discovery_get_trader_history"
        if self.rows is None:
            raise RuntimeError("read failed")
        page = self.rows[args["offset"]:args["offset"] + args["limit"]]
        return {"success": True, "data": {"closed_positions": page}}


def _row(coin, hours_ago, pnl):
    return {"coin": coin, "closeTime": NOW - hours_ago * HOUR, "realizedPnl": str(pnl)}


def test_only_a_recent_latest_loss_blocks():
    rows = [_row("ETH", 1, 5), _row("xyz:RIVN", 2, -1), _row("ETH", 3, -9), _row("SOL", 13, -4)]
    blocked, latest = _fn()(_Ctx(rows), 12 * HOUR, NOW)
    assert blocked == {"xyz:RIVN"}          # ETH's latest close won; SOL's loss has expired
    assert latest["ETH"] == (NOW - HOUR, 5.0)


def test_reads_past_the_first_page():
    rows = [_row("BTC", 1, 1)] * 50 + [_row("SOL", 2, -4)]
    assert _fn()(_Ctx(rows), 12 * HOUR, NOW)[0] == {"SOL"}


def test_empty_history_blocks_nothing_and_a_failed_read_is_none():
    assert _fn()(_Ctx([]), 12 * HOUR, NOW) == (set(), {})
    assert _fn()(_Ctx(None), 12 * HOUR, NOW) is None
