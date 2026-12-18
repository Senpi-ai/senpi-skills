"""Rotator's leverage is a setting a simulation can vary, up or down.

A variant setting is a scalar, so it can never hold the `leverageTiers` map. `leverageScale` multiplies
every band's leverage instead (rounded half-up, never under 1x) and `maxLeverage` caps the result.
Shipped at 1 and the top tier, every signal carries its band's leverage as written, and a band's
marginPct does not move with its leverage. These run the real scan() with the book, flow, regime,
events and blended score stubbed.

Run: python3 -m pytest strategies/rotator/tests -q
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
LAGGARD = {"coin": "SOL", "direction": "LONG", "gap": 1.2, "follow": 0.8, "conf": 0.7}
# (score, band, the band's leverage as written, x2 under maxLeverage 20, x0.5 rounded half-up)
BANDS = [(4.0, "base", 4, 8, 2), (5.5, "good", 5, 10, 3), (7.0, "apex", 5, 10, 3)]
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


def _signal(monkeypatch, score, inputs=INPUTS, **over):
    """The one signal scan() emits for a laggard scoring `score`, at `inputs` plus `over`."""
    monkeypatch.setattr(scan, "_held", lambda ctx: set())
    monkeypatch.setattr(scan, "_read", lambda *a, **k: {"regime": "NEUTRAL"})
    monkeypatch.setattr(scoring, "laggards", lambda flow, inputs: [dict(LAGGARD)])
    monkeypatch.setattr(scan, "_events", lambda ctx, inputs: [])
    monkeypatch.setattr(scoring, "blended_score",
                        lambda lg, regime, per, tot, inputs: dict(lg, score=score, reasons=["test"]))
    out = scan.scan(dict(inputs, **over), _Ctx())
    assert len(out) == 1
    return out[0]


def _emit(monkeypatch, score, inputs=INPUTS, **over):
    return _signal(monkeypatch, score, inputs, **over)["leverage"]


def test_the_leverage_inputs_ship_as_a_no_op(monkeypatch):
    """leverageScale 1 and maxLeverage at the top tier: every band comes out as written, as it did
    before the inputs existed, and a recipe without them reads the same."""
    assert (INPUTS["leverageScale"], INPUTS["maxLeverage"]) == (1, max(INPUTS["leverageTiers"].values()))
    without = {k: v for k, v in INPUTS.items() if k not in ("leverageScale", "maxLeverage")}
    for score, band, tier, _, _ in BANDS:
        assert _signal(monkeypatch, score)["data"]["band"] == band
        assert _emit(monkeypatch, score) == _emit(monkeypatch, score, without) == tier


def test_leverage_scale_and_max_leverage_move_every_band(monkeypatch):
    for score, _, tier, doubled, halved in BANDS:
        assert _emit(monkeypatch, score, leverageScale=2, maxLeverage=20) == doubled        # up
        assert _emit(monkeypatch, score, leverageScale=0.5) == halved                       # down
        assert _emit(monkeypatch, score, leverageScale=2) == INPUTS["maxLeverage"]          # maxLeverage still caps
        for bad in BAD:                                                                     # unreadable -> as shipped
            assert _emit(monkeypatch, score, leverageScale=bad) == tier
            assert _emit(monkeypatch, score, leverageScale=2, maxLeverage=bad) == INPUTS["maxLeverage"]
    assert _emit(monkeypatch, 4.0, leverageScale=0.01) == 1                                 # never under 1x


def test_the_band_margin_does_not_move_with_the_leverage(monkeypatch):
    for score, band, _, _, _ in BANDS:
        written = float(INPUTS["marginPctTiers"][band])
        assert _signal(monkeypatch, score)["marginPct"] == written
        assert _signal(monkeypatch, score, leverageScale=2, maxLeverage=20)["marginPct"] == written
        assert _signal(monkeypatch, score, leverageScale=0.5)["marginPct"] == written
