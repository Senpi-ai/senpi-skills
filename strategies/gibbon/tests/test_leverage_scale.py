"""The regime allocator's leverage is a setting a simulation can vary, up or down.

Chimp, Gibbon, Gorilla and Orangutan carry this same file; each reads its own package. A variant
setting is a scalar, so it can never hold the `leverageTiers` map. `leverageScale` multiplies every
band's leverage instead (rounded half-up, never under 1x), `maxLeverage` caps the result, and the
asset's venue max still clamps last. Shipped at 1 and the top tier, every signal carries its band's
leverage as written, and a band's marginPct does not move with its leverage. These run the real
scan() with the posture, book, board, asset data and candidate score stubbed.

Run: python3 -m pytest strategies/<id>/tests/test_leverage_scale.py -q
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
POSTURE = {"stance": "RISK_ON", "mode": "trend", "narrative": "test posture", "regime": "LONG_CROWDED",
           "size_scale": 1.0, "longs": ["BTC"], "shorts": [], "cohort": {"available": False}}
# (score, band, the band's leverage as written, x2 under maxLeverage 20, x0.5 rounded half-up)
BANDS = [(float(INPUTS["minScore"]), "base", 3, 6, 2), (float(INPUTS["goodScore"]), "good", 4, 8, 2),
         (float(INPUTS["apexScore"]), "apex", 5, 10, 3)]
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


def _signal(monkeypatch, score, inputs=INPUTS, venue=40, **over):
    """The one signal scan() emits for a candidate scoring `score` on a venue whose max is `venue`."""
    monkeypatch.setattr(scan, "_rebuild_posture", lambda ctx, inputs, now: dict(POSTURE))
    monkeypatch.setattr(scan, "_held", lambda ctx: set())
    monkeypatch.setattr(scan, "_board", lambda ctx: {})
    monkeypatch.setattr(scan, "_asset_data", lambda ctx, name: {"candles": {"1h": [], "4h": []},
                                                                "asset_context": {"max_leverage": venue}})
    monkeypatch.setattr(scoring, "score_candidate", lambda name, side, c1, c4, cohort, board, inputs:
                        {"asset": name, "score": score, "trend4h": "up", "mom24h": 2.0, "lean": 0.5,
                         "reasons": ["test"]})
    out = scan.scan(dict(inputs, **over), _Ctx())
    assert len(out) == 1 and out[0]["data"]["leverage"] == out[0]["leverage"]
    return out[0]


def _emit(monkeypatch, score, inputs=INPUTS, **over):
    return _signal(monkeypatch, score, inputs, **over)["leverage"]


def test_the_leverage_inputs_ship_as_a_no_op(monkeypatch):
    """leverageScale 1 and maxLeverage at the top tier: every band comes out as written, as it did
    before the inputs existed, and a recipe without them reads the same."""
    assert (INPUTS["leverageScale"], INPUTS["maxLeverage"]) == (1, max(INPUTS["leverageTiers"].values()))
    assert {band: INPUTS["leverageTiers"][band] for _, band, _, _, _ in BANDS} == {"base": 3, "good": 4, "apex": 5}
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
    assert _emit(monkeypatch, BANDS[0][0], leverageScale=0.01) == 1                         # never under 1x


def test_the_venue_max_still_clamps_last(monkeypatch):
    apex = BANDS[-1][0]
    assert _emit(monkeypatch, apex, venue=3) == 3                                           # as shipped
    assert _emit(monkeypatch, apex, venue=7, leverageScale=2, maxLeverage=20) == 7


def test_the_band_margin_does_not_move_with_the_leverage(monkeypatch):
    for score, band, _, _, _ in BANDS:
        written = float(INPUTS["marginPctTiers"][band])
        assert _signal(monkeypatch, score)["marginPct"] == written
        assert _signal(monkeypatch, score, leverageScale=2, maxLeverage=20)["marginPct"] == written
        assert _signal(monkeypatch, score, leverageScale=0.5)["marginPct"] == written
