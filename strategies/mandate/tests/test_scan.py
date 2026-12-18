"""Mandate never traded: scan.py passed four defaults to scoring._f by position (`_f(inputs.get("maxSlots"), 8)`),
and `_f(x, *keys, default=0.0)` reads a positional argument as a dict KEY, so maxSlots, maxPerClass, the
anti-re-add TTL and atrBars all came out 0 and every tick logged "no add: held=0/0". The defaults are keywords
now. These run the real scan() on an empty book with every market passing quality and the fee hurdle.
Run: python3 -m pytest strategies/mandate/tests -q"""

import os
import sys
from collections import Counter

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "main", "scanners"))

import scan  # noqa: E402
import scoring  # noqa: E402

RUNTIME = yaml.safe_load(open(os.path.join(HERE, "..", "main", "runtime.yaml"), encoding="utf-8"))
INPUTS = next(s for s in RUNTIME["scanners"] if s.get("type") == "external_scanner")["inputs"]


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
        self.dry_run = False
        self.wallet = "0x" + "ab" * 20


def _scan(monkeypatch, **over):
    monkeypatch.setattr(scan, "_held", lambda ctx: set())
    monkeypatch.setattr(scan, "_asset_data", lambda ctx, name: {"candles": {"4h": [], "1d": []}})
    monkeypatch.setattr(scoring, "quality", lambda c4, c1d, inputs: (True, 8, 0.9, ["q"]))
    monkeypatch.setattr(scoring, "atr_pct", lambda candles, bars: 5.0)
    monkeypatch.setattr(scoring, "passes_fee_hurdle", lambda edge, inputs: True)
    return scan.scan(dict(INPUTS, **over), _Ctx())


def test_a_fresh_book_fills_within_the_slot_and_class_limits(monkeypatch):
    out = _scan(monkeypatch)
    assert out, "an empty book with every market passing emitted nothing"
    assert len(out) <= INPUTS["maxSlots"]
    per_class = Counter(s["data"]["assetClass"] for s in out)
    assert max(per_class.values()) <= INPUTS["maxPerClass"]
    assert {s["leverage"] for s in out} == {INPUTS["leverage"]} == {1}    # NO leverage as shipped


def test_the_slot_and_class_inputs_are_read(monkeypatch):
    assert len(_scan(monkeypatch, maxSlots=2)) == 2
    out = _scan(monkeypatch, maxPerClass=1)
    assert max(Counter(s["data"]["assetClass"] for s in out).values()) == 1


def test_a_leverage_setting_is_traded_as_given(monkeypatch):
    assert {s["leverage"] for s in _scan(monkeypatch, leverage=3)} == {3}
