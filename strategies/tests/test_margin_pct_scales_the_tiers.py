"""A size variation has to change what opens.

Ten packages size by conviction: the scanner takes each signal's margin from a score tier. The
flat `marginPct` beside the tiers (`marginPctBase` on raptor) reached no signal, yet it is the
one size setting a variation can change (a variation changes plain values, never a list or a
map). Two runs at marginPct 18 and 25 opened the same position.

Each runtime.yaml now records the value of that setting its tiers are written for
(`tiersWrittenFor`), and the scanner emits every tier times (the setting / that value), capped at
100. Shipped, the two are equal, so each tier is emitted as written; a variation that moves the
setting moves them all.

The recorded value is a map, so no variation can move it along with the setting and cancel the
change. It lives in runtime.yaml and not in the scanner, so a fork that changes only its
runtime.yaml (wild-condor is condor's scanner byte for byte) still sizes as it reads. And the
scanner never reads the tier list to find its scale, so editing the tiers rescales nothing.

Run: python3 -m pytest strategies/tests/test_margin_pct_scales_the_tiers.py -q
"""
import math
import os

import pytest
import yaml

from test_scanner_leverage_floor import ROOT, _load

PACKAGES = ["cheetah", "wild-cheetah", "jaguar", "owl", "pangolin",
            "condor", "condor-concentrated", "wild-condor", "dire", "raptor"]
# The size setting each package's tiers are written for.
SETTING = {"raptor": "marginPctBase"}

# Size settings that are not a percent in (0, 100]. None of them may change a size.
BAD_SETTINGS = ["nan", float("nan"), "inf", float("inf"), -5, 0, 100.01, 500, 1e9, None, "abc",
                [25], {"marginPct": 25}, 10 ** 400]


def _bad_records(key):
    """Recorded values the scanner must not scale by."""
    return [None, 18, "x", [18], {}, *({key: bad} for bad in (None, 0, "nan", -18, 0.18, 500))]


def _inputs(pkg):
    with open(os.path.join(ROOT, "strategies", pkg, "main", "runtime.yaml"), encoding="utf-8") as fh:
        scanners = yaml.safe_load(fh)["scanners"]
    return next(s for s in scanners if s.get("type") == "external_scanner")["inputs"]


def _tier_margins(inputs):
    """Every tier's margin as a PERCENT. dire's rows carry a fraction; the rest a third element."""
    if "sizingTiers" in inputs:
        return [round(float(t["marginPct"]) * 100, 2) for t in inputs["sizingTiers"]]
    return [float(t[2]) for t in inputs["leverageTiers"]]


def _resized(inputs, key="marginPct"):
    """The shipped inputs at half the shipped size: a valid setting that is not the shipped one."""
    return {**inputs, key: inputs[key] / 2}


@pytest.mark.parametrize("pkg", PACKAGES)
def test_the_shipped_setting_is_the_recorded_one_so_nothing_shipped_changes_size(pkg):
    scan, inputs, key = _load(pkg), _inputs(pkg), SETTING.get(pkg, "marginPct")
    assert inputs["tiersWrittenFor"] == {key: inputs[key]}, (
        f"{pkg}: {key} {inputs[key]} is not the value its tiers are written for, so "
        "every position opens at a different size than the tier list says. Change both together.")
    for tier in _tier_margins(inputs):
        assert scan._scaled_margin(tier, inputs) == tier


@pytest.mark.parametrize("pkg", PACKAGES)
def test_a_size_variation_moves_every_tier_by_the_same_ratio(pkg):
    scan, inputs, key = _load(pkg), _inputs(pkg), SETTING.get(pkg, "marginPct")
    shipped = inputs[key]
    for tier in _tier_margins(inputs):
        for setting in (shipped / 2, min(100.0, shipped * 1.5), 100):
            sized = scan._scaled_margin(tier, {**inputs, key: setting})
            assert sized == round(min(100.0, tier * setting / shipped), 4)
            assert sized <= 100.0


def test_cheetah_by_the_numbers():
    """Tiers 48 / 42 / 30 / 18 are written for marginPct 18."""
    scan, inputs = _load("cheetah"), _inputs("cheetah")
    sized = lambda setting: [scan._scaled_margin(t, {**inputs, "marginPct": setting})  # noqa: E731
                             for t in (48.0, 42.0, 30.0, 18.0)]
    assert sized(18) == [48.0, 42.0, 30.0, 18.0]
    assert sized(27) == [72.0, 63.0, 45.0, 27.0]
    assert sized(9) == [24.0, 21.0, 15.0, 9.0]
    # A size under 1% is still a size, and exactly 1 is 1%: never ignored, never read as a fraction.
    assert sized(1) == [2.6667, 2.3333, 1.6667, 1.0]
    assert sized(0.5) == [1.3333, 1.1667, 0.8333, 0.5]
    assert sized(100) == [100.0, 100.0, 100.0, 100.0]


@pytest.mark.parametrize("pkg", PACKAGES)
def test_a_setting_that_is_not_a_percent_changes_no_size(pkg):
    """A quoted "nan" used to pass the cap as a full-size signal: min(100.0, NaN) is 100.0."""
    scan, inputs, key = _load(pkg), _inputs(pkg), SETTING.get(pkg, "marginPct")
    without = {k: v for k, v in inputs.items() if k != key}
    for tier in _tier_margins(inputs):
        assert scan._scaled_margin(tier, without) == tier
        for bad in BAD_SETTINGS:
            assert scan._scaled_margin(tier, {**inputs, key: bad}) == tier, (pkg, bad)


@pytest.mark.parametrize("pkg", PACKAGES)
def test_a_recorded_value_that_is_not_a_percent_changes_no_size(pkg):
    """A recipe from before this rule has no `tiersWrittenFor`: its tiers open as written."""
    key = SETTING.get(pkg, "marginPct")
    scan, inputs = _load(pkg), _resized(_inputs(pkg), key)
    without = {k: v for k, v in inputs.items() if k != "tiersWrittenFor"}
    for tier in _tier_margins(inputs):
        assert scan._scaled_margin(tier, without) == tier
        for bad in _bad_records(key):
            assert scan._scaled_margin(tier, {**inputs, "tiersWrittenFor": bad}) == tier, (pkg, bad)


@pytest.mark.parametrize("pkg", PACKAGES)
def test_a_tier_that_is_not_a_finite_number_is_never_sized(pkg):
    scan, inputs = _load(pkg), _resized(_inputs(pkg), SETTING.get(pkg, "marginPct"))
    assert math.isnan(scan._scaled_margin(float("nan"), inputs))
    assert scan._scaled_margin(float("inf"), inputs) == float("inf")
    assert scan._scaled_margin("30", inputs) == "30"


@pytest.mark.parametrize("pkg", PACKAGES)
def test_the_recorded_value_is_a_map_so_no_variation_can_move_it(pkg):
    """A variation changes plain values only. Were this a plain number, a variation that set it
    along with the size setting would open the same size again."""
    assert isinstance(_inputs(pkg)["tiersWrittenFor"], dict)


@pytest.mark.parametrize("pkg", PACKAGES)
def test_scan_takes_its_tier_margin_through_the_setting(pkg):
    """The helper is no use unless scan() calls it. condor's emit-path test runs it end to end."""
    with open(os.path.join(ROOT, "strategies", pkg, "main", "scanners", "scan.py"), encoding="utf-8") as fh:
        body = fh.read().split("def scan(inputs, ctx):", 1)[1]
    assert "_scaled_margin(" in body, f"{pkg}: scan() emits the tier margin as written; its size setting is dead again"


def test_an_empty_margin_in_a_row_no_signal_uses_still_sizes_the_row_that_matched():
    scan, inputs = _load("cheetah"), _inputs("cheetah")
    tiers = [[14, 5, 48], [12, 5, 42], [11, 5, 30], [10, 5, None]]
    _, margin = scan.scoring.get_sizing_for_score(11, tiers)
    assert scan._scaled_margin(margin, {**inputs, "leverageTiers": tiers}) == 30.0
    assert scan._scaled_margin(margin, _resized({**inputs, "leverageTiers": tiers})) == 15.0


def test_adding_a_small_tier_rescales_nothing():
    scan, inputs = _load("cheetah"), _inputs("cheetah")
    tiers = [*inputs["leverageTiers"], [9, 5, 5]]
    _, margin = scan.scoring.get_sizing_for_score(11, tiers)
    assert scan._scaled_margin(margin, {**inputs, "leverageTiers": tiers}) == 30.0


def test_list_rows_and_map_rows_scale_by_one_ratio():
    scan, inputs = _load("owl"), _resized(_inputs("owl"))
    tiers = scan._coerce_tiers([[14, 8, 31.2], {"min_score": 12, "leverage": 8, "marginPct": 25.0}])
    sized = [scan._scaled_margin(scan.scoring.get_sizing_for_score(score, tiers)[1], inputs)
             for score in (14, 12)]
    assert sized == [15.6, 12.5]


def test_built_in_tiers_scale_when_a_fork_leaves_the_list_out():
    scan, inputs = _load("dire"), _resized(_inputs("dire"))
    inputs = {k: v for k, v in inputs.items() if k != "sizingTiers"}
    tier = scan.scoring.resolve_sizing_tier(11, None)
    assert scan._scaled_margin(round(float(tier["marginPct"]) * 100, 2), inputs) == 15.0
