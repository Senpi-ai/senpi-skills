"""Kodiak's leverage is a setting a simulation can vary, up or down.

A variant setting is a scalar, so it can never hold the `leverageTiers` list. `leverageScale` multiplies
every tier instead (rounded half-up, never under 1x) and `maxLeverage` caps the result. Shipped at 1
and the top tier, every signal carries its tier as written. These run the real scan() with the
market reads and the thesis stubbed.

Run: python3 -m pytest strategies/kodiak/tests -q
"""
import os
import sys

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "main", "scanners"))

import scan  # noqa: E402
import scoring  # noqa: E402

_RT = yaml.safe_load(open(os.path.join(HERE, "..", "main", "runtime.yaml"), encoding="utf-8"))
INPUTS = next(s for s in _RT["scanners"] if s.get("type") == "external_scanner")["inputs"]
THESIS = {"direction": "LONG", "trend_4h": "BULLISH", "trend_strength_4h": 0.8, "trend_1h": "BULLISH",
          "mom_15m": 0.2, "mom_1h": 0.6, "mom_4h": 1.4, "funding": 0.0001, "oi": 1.0, "btc_mom_1h": 0.3,
          "rsi": 58.0, "sm_pct": 12.0, "sm_traders": 30, "sm_cc15m": 0.4, "sm_aligned": True,
          "reasons": ["test"]}
# (score, the tier as written, x2 under maxLeverage 20, x0.5 rounded half-up)
TIERS = [(10, 5, 10, 3), (11, 6, 12, 3), (13, 7, 14, 4)]
BAD = ["abc", 0, -1, float("nan"), float("inf"), None]


class _State:
    def __init__(self):
        self.rows = []

    def last(self):
        return self.rows[-1] if self.rows else None

    def append(self, row):
        self.rows.append(row)


class _Ctx:
    def __init__(self):
        self.state = _State()
        self.wallet = "0x" + "ab" * 20


def _emit(monkeypatch, score, inputs=INPUTS, **over):
    """The leverage on the one signal scan() emits for a thesis scoring `score`, at `inputs` plus `over`."""
    monkeypatch.setattr(scan, "_asset_data", lambda *a, **k: {"candles": {}, "asset_context": {}})
    monkeypatch.setattr(scan, "_sm_for_asset", lambda *a, **k: {})
    monkeypatch.setattr(scoring, "build_thesis", lambda *a, **k: dict(THESIS, score=score))
    out = scan.scan(dict(inputs, **over), _Ctx())
    assert len(out) == 1 and out[0]["data"]["leverage"] == out[0]["leverage"]
    return out[0]["leverage"]


def test_the_leverage_inputs_ship_as_a_no_op(monkeypatch):
    """leverageScale 1 and maxLeverage at the top tier: every tier comes out as written, as it did
    before the inputs existed, and a recipe without them reads the same."""
    assert (INPUTS["leverageScale"], INPUTS["maxLeverage"]) == (1, max(t[1] for t in INPUTS["leverageTiers"]))
    without = {k: v for k, v in INPUTS.items() if k not in ("leverageScale", "maxLeverage")}
    for score, tier, _, _ in TIERS:
        assert _emit(monkeypatch, score) == _emit(monkeypatch, score, without) == tier


def test_leverage_scale_and_max_leverage_move_every_tier(monkeypatch):
    for score, tier, doubled, halved in TIERS:
        assert _emit(monkeypatch, score, leverageScale=2, maxLeverage=20) == doubled        # up
        assert _emit(monkeypatch, score, leverageScale=0.5) == halved                       # down
        assert _emit(monkeypatch, score, leverageScale=2) == INPUTS["maxLeverage"]          # maxLeverage still caps
        for bad in BAD:                                                                     # unreadable -> as shipped
            assert _emit(monkeypatch, score, leverageScale=bad) == tier
            assert _emit(monkeypatch, score, leverageScale=2, maxLeverage=bad) == INPUTS["maxLeverage"]
    assert _emit(monkeypatch, 10, leverageScale=0.01) == 1                                  # never under 1x
