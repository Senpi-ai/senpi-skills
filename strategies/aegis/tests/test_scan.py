"""The scanner against a fake MCP: a full book emits nothing, a partly full one fills only the free
slots (positions on either dex count), and the funding rate is read from asset_context.
Run: python3 -m pytest strategies/aegis/tests -q"""

import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "main", "scanners"))

import scan  # noqa: E402

_FALLING = [{"h": str(120 - 2 * i), "l": str(110 - 2 * i)} for i in range(6)]   # lower highs on every market


class _State:
    def __init__(self):
        self.rows = []

    def last(self):
        return self.rows[-1] if self.rows else None

    def append(self, row):
        self.rows.append(row)


class _MCP:
    """Long-crowded funding and every market falling: risk-off, and positive funding pays shorts."""

    def __init__(self, held, equity="1000"):
        self.held = held
        self.equity = equity

    def call_tool(self, name, args):
        if name == "strategy_get_clearinghouse_state":
            def section(coins):
                return {"marginSummary": {"accountValue": self.equity, "totalMarginUsed": str(10 * len(coins))},
                        "assetPositions": [{"position": {"coin": c, "szi": "-1"}} for c in coins]}
            return {"data": {"main": section([c for c in self.held if not c.startswith("xyz:")]),
                             "xyz": section([c for c in self.held if c.startswith("xyz:")])}}
        if name == "market_get_funding_regime":
            return {"data": {"regime": "LONG_CROWDED"}}
        if name == "market_get_asset_data":
            return {"data": {"candles": {"4h": _FALLING}, "asset_context": {"funding": "0.0000125"},
                             "oi_velocity": {"oi_trend": "BUILDING", "oi_acceleration": "INCREASING"}}}
        raise AssertionError(f"unexpected tool {name}")


def _run(held, equity="1000"):
    ctx = SimpleNamespace(senpi_mcp=_MCP(held, equity), state=_State(), wallet="0x0")
    return scan.scan({"maxSlots": 4, "minScore": 25}, ctx)


def test_an_empty_book_fills_every_slot_and_reads_funding():
    out = _run([])
    assert len(out) == 4
    assert all(o["direction"] == "SHORT" and "funding collecting" in o["data"]["reasons"] for o in out)


def test_slots_count_positions_on_both_dexes():
    assert _run(["BTC", "ETH", "xyz:SP500", "xyz:XYZ100"]) == []
    out = _run(["BTC", "ETH", "xyz:SP500"])
    assert [o["asset"] for o in out] == ["SOL"]


def _pct(o):
    return float(o["data"].get("marginPct", o.get("marginPct")))


def _lev(o):
    return float(o["data"].get("leverage", o.get("leverage", 3)))


def test_a_small_wallet_is_sized_to_the_smallest_order_the_venue_fills():
    # the regime scaling may size well under the $10 minimum on a small wallet; the emit is raised to the
    # smallest notional the engine fills ($12) and never past the per-position cap
    for equity in ("30", "40", "60"):
        out = _run([], equity)
        assert out, equity
        for o in out:
            notional = _pct(o) / 100.0 * float(equity) * _lev(o)
            assert notional >= 12.0 - 1e-6, (equity, _pct(o))
            assert _pct(o) <= 15.0 + 1e-9, (equity, _pct(o))


def test_a_wallet_too_small_for_the_cap_emits_nothing_and_says_why(capsys):
    # 12 / (20 * 3) = 20% of equity, over the 15% cap: no order, and the log says the wallet is too small
    assert _run([], "20") == []
    assert "wallet too small" in capsys.readouterr().err


def test_the_leverage_ceiling_is_the_maxLeverage_input_with_the_old_5_as_its_default():
    """The clamp was a fixed _MAX_LEVERAGE = 5. It is the `maxLeverage` input now, defaulting to 5, so
    the shipped config opens exactly as before and a simulation variant can raise both together."""
    import yaml
    rt = yaml.safe_load(open(os.path.join(os.path.dirname(__file__), "..", "main", "runtime.yaml"),
                             encoding="utf-8"))
    shipped = next(s for s in rt["scanners"] if s.get("type") == "external_scanner")["inputs"]

    def lev(**inputs):
        ctx = SimpleNamespace(senpi_mcp=_MCP([]), state=_State(), wallet="0x0")
        out = scan.scan({"maxSlots": 4, "minScore": 25, **inputs}, ctx)
        assert out, inputs
        return {o["leverage"] for o in out}

    assert lev(**shipped) == {3}
    assert lev(leverageDefault=8) == {5}                         # above the default ceiling: still 5x
    assert lev(leverageDefault=8, maxLeverage=8) == {8}          # raised together: 8x
    assert lev(leverageDefault=2, maxLeverage=8) == {2}          # lowering the leverage lowers it
    assert lev(leverageDefault=8, maxLeverage=0) == lev(leverageDefault=8, maxLeverage="x") == {5}


def test_the_aegis_copies_stay_identical():
    """aegis/main and athena-x/aegis run the same engine, so a fix applied to one and not the other
    is the worst outcome here. athena/aegis runs it too, plus a 1h momentum gate (Athena 2.0.0):
    athena/tests/test_legs_verbatim.py fails on any difference from aegis/main beyond that gate."""
    import hashlib, pathlib
    root = pathlib.Path(__file__).resolve().parents[2]
    for fname in ("scan.py", "scoring.py"):
        digests = {p: hashlib.sha256((root / p / "scanners" / fname).read_bytes()).hexdigest()
                   for p in ("aegis/main", "athena-x/aegis")}
        assert len(set(digests.values())) == 1, (fname, digests)
    print("✓ aegis copies identical")
