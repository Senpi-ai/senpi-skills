"""A size variation has to change what opens.

Nine packages size by conviction: the scanner takes each signal's margin from a score tier. The
flat `marginPct` beside the tiers reached no signal, yet it is the one size setting a variation
can change (a variation changes plain values, never a list). Two runs at marginPct 18 and 25
opened the same position.

`marginPct` is now the SMALLEST tier's margin and every tier keeps its ratio to it. Shipped, the
two are equal, so each tier is emitted as written; a variation that moves marginPct moves them all.
The reference is the tier list beside it and not a number in the scanner, so a fork that changes
only its runtime.yaml (wild-condor is condor's scanner byte for byte) still sizes as it reads.

Run: python3 -m pytest strategies/tests/test_margin_pct_scales_the_tiers.py -q
"""
import os

import pytest
import yaml

from test_scanner_leverage_floor import ROOT, _load

PACKAGES = ["cheetah", "wild-cheetah", "jaguar", "owl", "pangolin",
            "condor", "condor-concentrated", "wild-condor", "dire"]


def _inputs(pkg):
    with open(os.path.join(ROOT, "strategies", pkg, "main", "runtime.yaml"), encoding="utf-8") as fh:
        scanners = yaml.safe_load(fh)["scanners"]
    return next(s for s in scanners if s.get("type") == "external_scanner")["inputs"]


def _tier_margins(inputs):
    """Every tier's margin as a PERCENT. dire's rows carry a fraction; the rest a third element."""
    if "sizingTiers" in inputs:
        return [round(float(t["marginPct"]) * 100, 2) for t in inputs["sizingTiers"]]
    return [float(t[2]) for t in inputs["leverageTiers"]]


@pytest.mark.parametrize("pkg", PACKAGES)
def test_the_shipped_margin_pct_is_the_smallest_tier_so_nothing_shipped_changes_size(pkg):
    scan, inputs = _load(pkg), _inputs(pkg)
    tiers = _tier_margins(inputs)
    assert inputs["marginPct"] == min(tiers), (
        f"{pkg}: marginPct {inputs['marginPct']} is not its smallest tier {min(tiers)}, so every "
        "position opens at a different size than the tier list says. Change both together.")
    for tier in tiers:
        assert scan._scaled_margin(tier, inputs) == tier
        assert scan._scaled_margin(tier, {**inputs, "marginPct": None}) == tier


@pytest.mark.parametrize("pkg", PACKAGES)
def test_a_size_variation_moves_every_tier_by_the_same_ratio(pkg):
    scan, inputs = _load(pkg), _inputs(pkg)
    for tier in _tier_margins(inputs):
        for ratio in (0.5, 1.5):
            sized = scan._scaled_margin(tier, {**inputs, "marginPct": inputs["marginPct"] * ratio})
            assert sized == round(min(100.0, tier * ratio), 4)
        assert scan._scaled_margin(tier, {**inputs, "marginPct": 1000}) == 100.0


@pytest.mark.parametrize("pkg", PACKAGES)
def test_scan_takes_its_tier_margin_through_the_setting(pkg):
    """The helper is no use unless scan() calls it. condor's emit-path test runs it end to end."""
    with open(os.path.join(ROOT, "strategies", pkg, "main", "scanners", "scan.py"), encoding="utf-8") as fh:
        body = fh.read().split("def scan(inputs, ctx):", 1)[1]
    assert "_scaled_margin(" in body, f"{pkg}: scan() emits the tier margin as written; marginPct is dead again"
