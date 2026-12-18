"""Otter's leverage is a setting a simulation can vary, up or down.

A variant setting is a scalar, so it can never hold the `leverageTiers` list. `leverageScale` multiplies
every tier instead (rounded half-up, never under 1x) and `maxLeverage` caps the result. Shipped at 1
and the top tier, every signal carries its tier as written. These run the real scan() with the
account, universe, history, smart-money, OI-velocity and spread reads stubbed.

Run: python3 -m pytest strategies/otter/tests -q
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
CANDIDATE = {"asset": "ETH", "direction": "LONG", "oi_delta_1h_pct": 6.0, "price_delta_1h_pct": 0.8,
             "oi_usd": 5e6, "oi_delta_4h_pct": 9.0, "price_delta_4h_pct": 1.2, "spread_bps": 2.0,
             "sm_aligned": True, "sm_pct": 11.0, "mark_px": 3000.0, "samples": 40}
# (score, the tier as written, x2 under maxLeverage 20, x0.5 rounded half-up)
TIERS = [(9, 5, 10, 3), (11, 7, 14, 4), (13, 10, 20, 5)]
BAD = ["abc", 0, -1, float("nan"), float("inf"), None]


class _State:
    def __init__(self):
        self.rows = []

    def __len__(self):
        return len(self.rows)

    def last(self):
        return self.rows[-1] if self.rows else None

    def append(self, row):
        self.rows.append(row)


class _Ctx:
    def __init__(self):
        self.state = _State()
        self.wallet = "0x" + "ab" * 20


def _emit(monkeypatch, score, inputs=INPUTS, **over):
    """The leverage on the one signal scan() emits for a candidate scoring `score`, at `inputs` plus `over`."""
    monkeypatch.setattr(scan, "_get_account", lambda ctx: (1000.0, 0))
    monkeypatch.setattr(scan, "fetch_instruments", lambda ctx: [{"asset": "ETH", "oi": 5e6, "mark_px": 3000.0}])
    monkeypatch.setattr(scan, "_update_history", lambda history, instruments, now: {"ETH": [{"ts": now}] * 40})
    monkeypatch.setattr(scan, "fetch_sm_map", lambda ctx, inputs: {})
    monkeypatch.setattr(scoring, "evaluate_oi_velocity",
                        lambda *a, **k: dict(CANDIDATE, score=score, reasons=["test"]))
    monkeypatch.setattr(scan, "fetch_spread_bps", lambda ctx, asset: 2.0)
    monkeypatch.setattr(scoring, "apply_spread_bonus", lambda c, spread, mx: True)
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
    assert _emit(monkeypatch, 9, leverageScale=0.01) == 1                                   # never under 1x
