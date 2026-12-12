"""Exit tiers written in R (`trigger_r` / `lock_r`, 1R = `max_loss_pct` ROE): the validator mirrors the
runtime's refusals and reports the ROE tiers the runtime will load."""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import validate_strategy as vs  # noqa: E402


def _package(tmp_path, tiers, preset_extra="", phase1="      enabled: false\n      max_loss_pct: 10\n"):
    pkg = Path(tmp_path) / "rk"
    (pkg / "scanners").mkdir(parents=True)
    (pkg / "strategy.yaml").write_text('schema_version: 1\nid: rk\nversion: "1.0.0"\ncatalog:\n  name: "Rk"\n')
    ladder = "".join(f"        - {t}\n" for t in tiers)
    (pkg / "runtime.yaml").write_text(
        "name: rk-main\ngroup: rk\nversion: 1.0.0\n"
        "description: Trades a test thesis and exits on an R ladder so the exits keep their meaning.\n"
        "strategy:\n  wallet: \"${RK_WALLET}\"\n  slots: 1\n  margin_pct: 10\n  default_leverage: 2\n"
        "scanners:\n  - name: s\n    type: external_scanner\n    path: ./scanners\n    entrypoint: scan.py\n    interval_seconds: 600\n    inputs: {}\n"
        "actions:\n  - name: open\n    action_type: OPEN_POSITION\n    decision_mode: rule\n    scanners: [s]\n"
        "    params:\n      order_type: MARKET\n"
        "exit:\n  engine: dsl\n  dsl_preset:\n" + preset_extra +
        ("    phase1:\n" + phase1 if phase1 else "") +
        "    phase2:\n      enabled: true\n      tiers:\n" + ladder +
        "risk:\n  guard_rails:\n    drawdown_halt_pct: 20\n")
    (pkg / "scanners" / "scan.py").write_text("def scan(inputs, ctx):\n    return []\n")
    return pkg


def _tier_errors(pkg):
    return [e for e in vs.validate(pkg) if "[tiers]" in e]


GOOD = ["{ trigger_r: 1, lock_r: 0 }", "{ trigger_r: 2, lock_r: 1 }", "{ trigger_r: 4, lock_r: 3 }"]


def test_an_r_ladder_with_an_explicit_stop_passes(tmp_path):
    pkg = _package(tmp_path, GOOD)
    assert _tier_errors(pkg) == []


def test_the_converted_tiers_equal_the_hand_values(tmp_path):
    pkg = _package(tmp_path, ["{ trigger_r: 2, lock_r: 1 }", "{ trigger_r: 4, lock_r: 3 }"])
    doc = vs.yaml.safe_load((pkg / "runtime.yaml").read_text())
    errs, converted = vs.r_ladder_check(doc)
    assert errs == []
    assert converted == [("exit.dsl_preset.phase2.tiers", [(20.0, 50.0), (40.0, 75.0)])]
    assert vs.r_ladder_check(vs.yaml.safe_load(
        (_package(tmp_path / "b", GOOD) / "runtime.yaml").read_text()))[1][0][1][:1] == [(10.0, 0.0)]


def test_an_r_ladder_prints_its_roe_tiers_as_a_note(tmp_path):
    notes = vs.r_ladder_notes(_package(tmp_path, ["{ trigger_r: 2, lock_r: 1 }"]))
    assert len(notes) == 1 and "1R = 10% ROE" in notes[0]
    assert "trigger_pct 20 / lock_hw_pct 50" in notes[0]


def test_an_r_tier_may_use_lock_hw_pct(tmp_path):
    pkg = _package(tmp_path, ["{ trigger_r: 2, lock_hw_pct: 60 }"])
    assert _tier_errors(pkg) == []
    assert vs.r_ladder_check(vs.yaml.safe_load((pkg / "runtime.yaml").read_text()))[1][0][1] == [(20.0, 60.0)]


def test_a_pct_ladder_is_untouched(tmp_path):
    pkg = _package(tmp_path, ["{ trigger_pct: 20, lock_hw_pct: 50 }"])
    assert _tier_errors(pkg) == [] and vs.r_ladder_notes(pkg) == []


def test_a_named_preset_is_skipped(tmp_path):
    assert vs.r_ladder_check({"exit": {"dsl_preset": "balanced"}}) == ([], [])


def test_mixing_trigger_pct_and_trigger_r_is_refused(tmp_path):
    errs = _tier_errors(_package(tmp_path, ["{ trigger_r: 2, lock_r: 1 }", "{ trigger_pct: 50, lock_hw_pct: 80 }"]))
    assert any("mixes `trigger_pct` and `trigger_r`" in e for e in errs)


def test_both_trigger_keys_on_one_tier_is_refused(tmp_path):
    errs = _tier_errors(_package(tmp_path, ["{ trigger_r: 2, trigger_pct: 20, lock_r: 1 }"]))
    assert any("both `trigger_pct` and `trigger_r`" in e for e in errs)


def test_lock_r_above_trigger_r_is_refused(tmp_path):
    errs = _tier_errors(_package(tmp_path, ["{ trigger_r: 2, lock_r: 3 }"]))
    assert any("`lock_r` 3 is above `trigger_r` 2" in e for e in errs)


def test_lock_r_on_a_trigger_pct_tier_is_refused(tmp_path):
    errs = _tier_errors(_package(tmp_path, ["{ trigger_pct: 20, lock_r: 1 }"]))
    assert any("`lock_r` on a `trigger_pct` tier" in e for e in errs)


@pytest.mark.parametrize("tier", ["{ trigger_r: 0, lock_r: 0 }", "{ trigger_r: 2, lock_r: -1 }"])
def test_out_of_range_r_values_are_refused(tmp_path, tier):
    assert _tier_errors(_package(tmp_path, [tier]))


def test_r_tiers_without_an_explicit_max_loss_pct_are_refused(tmp_path):
    pkg = _package(tmp_path, GOOD, phase1="")
    errs = _tier_errors(pkg)
    assert any("trigger_r/lock_r need an initial stop: set max_loss_pct (1R = max_loss_pct ROE)" in e
               for e in errs)
    assert vs.r_ladder_notes(pkg) == []


def test_max_loss_pct_on_the_preset_counts_beside_a_phase1_block(tmp_path):
    pkg = _package(tmp_path, GOOD, preset_extra="    max_loss_pct: 8\n", phase1="      enabled: false\n")
    assert _tier_errors(pkg) == []
    assert "1R = 8% ROE" in vs.r_ladder_notes(pkg)[0]


def test_an_r_package_with_no_phase1_block_is_refused(tmp_path):
    pkg = _package(tmp_path, GOOD, preset_extra="    max_loss_pct: 8\n", phase1="")
    assert any("phase1" in e and "INVALID_PRESET_CONFIG" in e for e in _tier_errors(pkg))
    assert vs.r_ladder_notes(pkg) == []


def _doc(tiers, phase1=None, root=None, exit_extra=None, p2=True):
    pre = {"phase2": {"enabled": True, "tiers": tiers}} if p2 else {"tiers": tiers}
    if phase1 is not None:
        pre["phase1"] = phase1
    pre.update(root or {})
    return {"exit": {"engine": "dsl", "dsl_preset": pre, **(exit_extra or {})}}


P1 = {"enabled": False, "max_loss_pct": 10}


def test_phase1_max_loss_wins_over_the_preset_root():
    doc = _doc([{"trigger_r": 2, "lock_r": 1}], phase1={"enabled": False, "max_loss_pct": 10}, root={"max_loss_pct": 8})
    assert vs.resolved_max_loss_pct(doc) == 10
    assert vs.r_ladder_check(doc) == ([], [("exit.dsl_preset.phase2.tiers", [(20.0, 50.0)])])


@pytest.mark.parametrize("tiers", [
    [{"trigger_r": 2}],
    [{"trigger_r": 2, "lock_r": 1, "lock_hw_pct": 90}],
    [{"trigger_r": 2, "lock_hw_pct": 150}],
    [{"trigger_r": 4, "lock_r": 3}, {"trigger_r": 2, "lock_r": 1}],
    [{"trigger_r": 2, "lock_r": 1}, {"triggerPct": 50, "lockHwPct": 80}],
    [{"trigger_r": 2, "triggerPct": 20, "lock_r": 1}],
])
def test_ladders_the_runtime_refuses_are_refused(tiers):
    errs, converted = vs.r_ladder_check(_doc(tiers, phase1=P1))
    assert errs and converted == []


def test_exit_level_dsl_keys_are_refused_and_not_read():
    doc = {"exit": {"engine": "dsl", "max_loss_pct": 10,
                    "dsl_preset": {"phase1": {"enabled": False}, "phase2": {"tiers": [{"trigger_r": 2, "lock_r": 1}]}}}}
    assert vs.resolved_max_loss_pct(doc) is None
    assert any("exit.max_loss_pct" in e and "UNKNOWN_DSL_CONFIG_KEY" in e for e in vs.r_ladder_check(doc)[0])


def test_a_root_tiers_leftover_is_ignored_when_phase2_tiers_are_set():
    doc = _doc([{"trigger_r": 2, "lock_r": 1}], phase1=P1, root={"tiers": [{"trigger_r": 2, "lock_r": 3}]})
    assert vs.r_ladder_check(doc) == ([], [("exit.dsl_preset.phase2.tiers", [(20.0, 50.0)])])


def test_numeric_strings_load_like_the_runtime_reads_them():
    doc = _doc([{"trigger_r": "2", "lock_r": "1"}], phase1={"enabled": False, "max_loss_pct": "10"})
    assert vs.r_ladder_check(doc) == ([], [("exit.dsl_preset.phase2.tiers", [(20.0, 50.0)])])
