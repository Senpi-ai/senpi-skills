"""Whether an instance ships a DSL exit is read from the PARSED recipe, the way the runtime reads it.

The runtime's `hasDslExitBlock` accepts an `exit:` map with a truthy `dsl_preset` or `engine: dsl`, and
refuses a top-level `dsl_preset:` outright (the DSL plugin reads only `exit.dsl_preset`). A text search
for `exit:` / `dsl_preset:` passed recipes the runtime refuses: an empty `exit:`, a non-dsl engine, a
top-level `dsl_preset:`, and a `dsl_preset:` nested under some other block. author-green must stay
deploy-green, so each of those is refused here too.

    python3 -m pytest senpi-strategy-author/tests/
"""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import validate_strategy as vs  # noqa: E402


def _package(tmp_path, exit_yaml):
    """A flat package whose only variable is the exit block (plus whatever `exit_yaml` puts at top level)."""
    pkg = Path(tmp_path) / "dx"
    (pkg / "scanners").mkdir(parents=True)
    (pkg / "strategy.yaml").write_text('schema_version: 1\nid: dx\nversion: "1.0.0"\ncatalog:\n  name: "Dx"\n')
    (pkg / "runtime.yaml").write_text(
        "name: dx-main\ngroup: dx\nversion: 1.0.0\n"
        "description: Trades a test thesis so the exit block is the one thing under test in this file.\n"
        "strategy:\n  wallet: \"${DX_WALLET}\"\n  slots: 1\n  margin_pct: 10\n  default_leverage: 2\n"
        "scanners:\n  - name: s\n    type: external_scanner\n    path: ./scanners\n    entrypoint: scan.py\n"
        "    interval_seconds: 600\n    inputs: {}\n"
        "actions:\n  - name: open\n    action_type: OPEN_POSITION\n    decision_mode: rule\n    scanners: [s]\n"
        "    params:\n      order_type: MARKET\n"
        + exit_yaml)
    (pkg / "scanners" / "scan.py").write_text("def scan(inputs, ctx):\n    return []\n")
    return pkg


def _exit_errors(pkg):
    return [e for e in vs.validate(pkg) if "DSL exit block" in e or "top level" in e]


# ── the predicate, one shape at a time (the runtime's hasDslExitBlock / isTruthyPreset) ──

@pytest.mark.parametrize(
    "doc, protected",
    [
        ({"exit": {"dsl_preset": "let_winners_run"}}, True),                  # named preset
        ({"exit": {"dsl_preset": {"phase1": {"max_loss_pct": 10}}}}, True),   # inline preset
        ({"exit": {"dsl_preset": True}}, True),                               # `true` is a preset
        ({"exit": {"engine": "dsl"}}, True),                                  # engine alone
        ({"exit": {"engine": "DSL"}}, True),                                  # case-folded
        ({"exit": {"engine": "dsl", "dsl_preset": {"phase1": {}}}}, True),
        ({"exit": {}}, False),                                                # empty exit
        ({"exit": None}, False),                                              # `exit:` with no body
        ({"exit": {"engine": "exchange_stop"}}, False),                       # a non-dsl engine
        ({"exit": {"engine": 1}}, False),                                     # engine must be a string
        ({"exit": {"dsl_preset": ""}}, False),
        ({"exit": {"dsl_preset": "   "}}, False),                             # blank string
        ({"exit": {"dsl_preset": {}}}, False),
        ({"exit": {"dsl_preset": []}}, False),
        ({"exit": {"dsl_preset": False}}, False),
        ({"exit": {"dsl_preset": 0}}, False),
        ({"exit": ["dsl_preset"]}, False),                                    # exit must be a map
        ({"dsl_preset": "let_winners_run"}, False),                           # top level: not read
        ({"risk": {"dsl_preset": "let_winners_run"}}, False),                 # under another block
        ({}, False),
        (None, False),                                                        # unparseable recipe
    ],
)
def test_only_a_real_dsl_exit_counts_as_protected(doc, protected):
    assert vs.has_dsl_exit_block(doc) is protected


# ── the validator: the cases the regex passed and the runtime refuses ──

def test_an_empty_exit_block_is_refused(tmp_path):
    errs = _exit_errors(_package(tmp_path, "exit:\n"))
    assert len(errs) == 1 and "has no DSL exit block" in errs[0], errs


def test_a_non_dsl_engine_is_refused(tmp_path):
    errs = _exit_errors(_package(tmp_path, "exit:\n  engine: exchange_stop\n"))
    assert len(errs) == 1 and "has no DSL exit block" in errs[0], errs


def test_a_dsl_preset_under_another_block_is_refused(tmp_path):
    errs = _exit_errors(_package(tmp_path, "risk:\n  dsl_preset: let_winners_run\n"))
    assert len(errs) == 1 and "has no DSL exit block" in errs[0], errs


def test_a_top_level_dsl_preset_gets_its_own_message(tmp_path):
    """The author did write a preset, one level too high: say where it goes, not just that it is missing."""
    errs = _exit_errors(_package(tmp_path, "dsl_preset: let_winners_run\n"))
    assert len(errs) == 1, errs
    assert "`dsl_preset:` at the top level" in errs[0] and "nest it under `exit:`" in errs[0]


def test_a_top_level_dsl_preset_is_refused_even_beside_a_nested_one(tmp_path):
    """The runtime refuses the top-level key whether or not `exit.dsl_preset` is also set."""
    errs = _exit_errors(_package(tmp_path, "dsl_preset: tight\nexit:\n  dsl_preset: let_winners_run\n"))
    assert len(errs) == 1 and "at the top level" in errs[0], errs


def test_an_unparseable_recipe_says_so(tmp_path):
    pkg = _package(tmp_path, "exit:\n  dsl_preset: let_winners_run\n")
    (pkg / "runtime.yaml").write_text((pkg / "runtime.yaml").read_text() + "exit: [unclosed\n")
    errs = _exit_errors(pkg)
    assert len(errs) == 1 and "does not parse as YAML" in errs[0], errs


# ── the guard against over-refusing: every shape the shipped packages use still passes ──

@pytest.mark.parametrize(
    "exit_yaml",
    [
        "exit:\n  dsl_preset: let_winners_run\n",
        "exit:\n  engine: dsl\n",
        "exit:\n  engine: dsl\n  dsl_preset:\n    phase1:\n      enabled: false\n      max_loss_pct: 10\n",
    ],
)
def test_a_real_dsl_exit_passes(tmp_path, exit_yaml):
    assert _exit_errors(_package(tmp_path, exit_yaml)) == []


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
