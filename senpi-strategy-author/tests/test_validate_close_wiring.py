#!/usr/bin/env python3
"""A close is a scanner plus a CLOSE_POSITION action, never a direction. Two silent failures the lint
now refuses: an external scanner no action lists (its signals are dropped with no log line) and a
`direction` literal that names a close (the open action refuses it as `invalid_direction`). A user
built exactly this — force-flat signals with `direction: CLOSE` that nothing consumed — then ripped the
feature out by hand.

    python3 -m pytest senpi-strategy-author/tests/test_validate_close_wiring.py -q
"""
# Copyright 2026 Senpi (https://senpi.ai) — Apache-2.0
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "scripts"))

import validate_strategy as vs  # noqa: E402

_RUNTIME = """\
name: wired-main
group: wired
description: >
  A fixture recipe whose only variable is how its scanners are wired to actions, so the wiring
  rule is the one thing under test and nothing else colours the result.
strategy:
  wallet: "${WIRED_WALLET}"
  slots: 2
  margin_pct: 20
exit:
  dsl_preset: let_winners_run
scanners:
  - name: entry_signals
    type: external_scanner
    path: ./scanners
    entrypoint: scan.py
    interval_seconds: 900
    inputs: {}
    signal_data_schema:
      score: {type: number}
  - name: close_signals
    type: external_scanner
    path: ./scanners
    entrypoint: close.py
    interval_seconds: 900
    inputs: {}
    signal_data_schema:
      score: {type: number}
actions:
  - name: entry
    action_type: OPEN_POSITION
    decision_mode: rule
    scanners: [entry_signals]
    params: {order_type: FEE_OPTIMIZED_LIMIT, fee_optimized_limit_options: {ensure_execution_as_taker: true}}
    context: [{type: signal, scanner: entry_signals}]
__CLOSE_ACTION__"""

_CLOSE_ACTION = """\
  - name: close
    action_type: CLOSE_POSITION
    decision_mode: rule
    scanners: [close_signals]
    params: {order_type: MARKET}
    context: [{type: signal, scanner: close_signals}]
"""


def _package(tmp_path, close_action=_CLOSE_ACTION, close_src=None):
    d = tmp_path / "wired"
    (d / "main" / "scanners").mkdir(parents=True)
    (d / "strategy.yaml").write_text(
        'id: wired\nversion: "1.0.0"\ninstances:\n  - name: main\n    runtime: main/runtime.yaml\n'
        "    wallet_env: WIRED_WALLET\n    funding_share: 1.0\n")
    (d / "main" / "runtime.yaml").write_text(_RUNTIME.replace("__CLOSE_ACTION__", close_action))
    (d / "main" / "scanners" / "scoring.py").write_text("def score(x):\n    return 1.0\n")
    (d / "main" / "scanners" / "scan.py").write_text(
        "import scoring\n\ndef scan(inputs, ctx):\n"
        "    return [{'asset': 'BTC', 'direction': 'LONG', 'data': {'score': scoring.score(1)}}]\n")
    (d / "main" / "scanners" / "close.py").write_text(close_src or (
        "def scan(inputs, ctx):\n"
        "    return [{'asset': 'BTC', 'direction': 'LONG', 'data': {'score': 1.0}}]\n"))
    return d


def _hits(errs, needle):
    return [e for e in errs if needle in e]


def test_dedicated_close_scanner_wiring_passes(tmp_path):
    errs = vs.validate(_package(tmp_path))
    assert not _hits(errs, "feeds no action") and not _hits(errs, "emits `direction:"), errs


def test_scanner_no_action_lists_is_refused(tmp_path):
    errs = vs.validate(_package(tmp_path, close_action=""))
    hit = _hits(errs, "feeds no action")
    assert len(hit) == 1 and "'close_signals'" in hit[0] and "CLOSE_POSITION" in hit[0], errs


def test_direction_close_literal_is_refused(tmp_path):
    src = ("def scan(inputs, ctx):\n"
           "    return [{'asset': 'BTC', 'direction': 'CLOSE', 'data': {'score': 1.0}}]\n")
    errs = vs.validate(_package(tmp_path, close_src=src))
    hit = _hits(errs, "emits `direction:")
    assert len(hit) == 1 and "'CLOSE'" in hit[0] and "invalid_direction" in hit[0], errs


def test_helpers_are_pure():
    assert vs.unconsumed_scanners({"scanners": [{"name": "a", "type": "external_scanner"}], "actions": []}) == ["a"]
    assert vs.unconsumed_scanners({"scanners": [{"name": "a", "type": "external_scanner"}],
                                   "actions": [{"context": [{"type": "signal", "scanner": "a"}]}]}) == []
    assert vs.direction_literal_offenders('"direction": "FLAT"; "direction": "SHORT"; \'direction\': \'exit\'') == ["FLAT", "exit"]
    assert vs.direction_literal_offenders('{"direction": "NEUTRAL"}  # an analysis dict, not a signal') == []


def test_a_recipe_with_no_actions_orphans_every_scanner(tmp_path):
    # The worst case: nothing consumes any signal. The guard used to exempt it.
    d = _package(tmp_path)
    rt = (d / "main" / "runtime.yaml").read_text()
    head = rt.split("actions:", 1)[0]
    for variant in (head + "actions: []\n", head):
        (d / "main" / "runtime.yaml").write_text(variant)
        errs = vs.validate(d)
        assert len(_hits(errs, "feeds no action")) >= 1, (variant[-60:], errs)


def test_direction_close_assigned_after_the_literal_is_refused():
    src = ("def scan(inputs, ctx):\n"
           "    s = {'asset': 'BTC', 'data': {}}\n"
           "    s['direction'] = 'CLOSE'\n"
           "    return [s]\n")
    assert vs.direction_literal_offenders(src) == ["CLOSE"]
    assert vs.direction_literal_offenders("if s['direction'] == 'CLOSE':\n    pass\n") == []


# An add or a reduce is a signal with `intent: "add"` / `intent: "reduce"`, run only when the recipe turns it
# on under `risk.position_scaling`. Off, or with the block anywhere but under `risk:` (it loads and is
# ignored there), a rule-mode OPEN_POSITION action answers every such signal `add_not_enabled` /
# `reduce_not_enabled` and nothing changes.
_SCALING = {
    "add": "allow_add: {on}, max_adds_per_position: 2, max_asset_margin_pct: 30, "
           "min_liquidation_distance_pct: 10, min_seconds_between_adds: 300",
    "reduce": "allow_reduce: {on}",
}


def _scaling_package(tmp_path, intent, placement, on="true"):
    d = _package(tmp_path)
    extra = "'reducePct': 50" if intent == "reduce" else "'addMarginMultiple': 1"
    (d / "main" / "scanners" / "scan.py").write_text(
        "def scan(inputs, ctx):\n"
        f"    return [{{'asset': 'BTC', 'direction': 'LONG', 'intent': '{intent}', {extra}, 'data': {{'score': 1.0}}}}]\n")
    block = "position_scaling: {" + _SCALING[intent].format(on=on) + "}"
    risk = {
        "risk": f"risk:\n  {block}\n",
        "top": f"{block}\n",
        "guard_rails": f"risk:\n  guard_rails:\n    max_entries_per_day: 5\n    {block}\n",
        "absent": "",
    }[placement]
    rt = d / "main" / "runtime.yaml"
    rt.write_text(rt.read_text() + risk)
    return d


def test_add_and_reduce_signals_with_their_switch_on_pass(tmp_path):
    for intent in ("add", "reduce"):
        d = _scaling_package(tmp_path / intent, intent, "risk")
        assert vs.scaling_intents((d / "main" / "scanners" / "scan.py").read_text()) == [intent]
        errs = vs.validate(d)
        assert not _hits(errs, "risk.position_scaling.allow_"), (intent, errs)


def test_add_and_reduce_signals_with_their_switch_off_are_refused(tmp_path):
    for intent, switch in (("add", "allow_add"), ("reduce", "allow_reduce")):
        for placement, on in (("absent", "true"), ("risk", "false")):
            errs = vs.validate(_scaling_package(tmp_path / f"{intent}-{placement}", intent, placement, on))
            hit = _hits(errs, f"risk.position_scaling.{switch}")
            assert len(hit) == 1 and f"{intent}_not_enabled" in hit[0], (intent, placement, on, errs)


def test_a_misplaced_scaling_block_is_named(tmp_path):
    for intent, switch in (("add", "allow_add"), ("reduce", "allow_reduce")):
        for placement, where in (("top", "the top level"), ("guard_rails", "risk.guard_rails")):
            errs = vs.validate(_scaling_package(tmp_path / f"{intent}-{placement}", intent, placement))
            hit = _hits(errs, f"risk.position_scaling.{switch}")
            assert len(hit) == 1 and where in hit[0] and "move it under `risk:`" in hit[0], (intent, placement, errs)


def test_a_scanner_with_no_add_or_reduce_needs_no_scaling_block(tmp_path):
    errs = vs.validate(_package(tmp_path))
    assert not _hits(errs, "risk.position_scaling"), errs
    assert vs.scaling_intents("s = {'asset': 'BTC', 'intent': 'open'}\n") == []
    assert vs.scaling_intents("s = {'asset': 'BTC', 'kind': 'add'}\n") == []


def test_intent_in_a_comment_or_docstring_is_not_an_add_or_reduce():
    src = ('"""Emits {"intent": "add"} once the position is under water."""\n'
           "def scan(inputs, ctx):\n"
           "    # s['intent'] = 'reduce' would trim it\n"
           "    return []\n")
    assert vs.scaling_intents(src) == []
    assert vs.scaling_intents("def scan(:\n    {'intent': 'add'}\n") == []


def test_a_computed_intent_is_an_add_or_reduce():
    cases = {
        "s = dict(asset='BTC', intent='add')\n": ["add"],
        "s = {'intent': 'open' if fresh else 'reduce'}\n": ["reduce"],
        "kind = 'add' if held else 'open'\ns = {'intent': kind}\n": ["add"],
        "ADD = 'add'\ndef sig(a):\n    return {'asset': a, 'intent': ADD}\n": ["add"],
        "def sig(a, intent):\n    return {'asset': a, 'intent': intent}\nx = sig('BTC', 'reduce')\n": ["reduce"],
        "s = {'asset': 'BTC'}\ns.update(intent='add')\n": ["add"],
        "s = {'asset': 'BTC', 'reducePct': 25}\n": ["reduce"],
    }
    for src, want in cases.items():
        assert vs.scaling_intents(src) == want, src


def test_an_add_built_in_a_scanner_subfolder_needs_its_switch(tmp_path):
    d = _package(tmp_path)
    (d / "main" / "scanners" / "lib").mkdir()
    (d / "main" / "scanners" / "lib" / "build.py").write_text(
        "def add_signal(asset):\n    return {'asset': asset, 'direction': 'LONG', 'intent': 'add'}\n")
    hit = _hits(vs.validate(d), "risk.position_scaling.allow_add")
    assert len(hit) == 1, hit


def test_an_intent_split_across_scanner_modules_needs_its_switch(tmp_path):
    splits = {
        "kinds": ("ADD = 'add'\n", "from lib.kinds import ADD\n", "'intent': ADD"),
        "keys": ("INTENT = 'intent'\n", "from lib.keys import INTENT\n", "INTENT: 'add'"),
    }
    for name, (lib_src, imp, field) in splits.items():
        d = _package(tmp_path / name)
        scanners = d / "main" / "scanners"
        (scanners / "lib").mkdir()
        (scanners / "lib" / f"{name}.py").write_text(lib_src)
        scan_src = (f"{imp}def scan(inputs, ctx):\n"
                    f"    return [{{'asset': 'BTC', 'direction': 'LONG', {field}}}]\n")
        (scanners / "scan.py").write_text(scan_src)
        assert vs.scaling_intents(lib_src, scan_src) == ["add"], name
        hit = _hits(vs.validate(d), "risk.position_scaling.allow_add")
        assert len(hit) == 1, (name, hit)


# The runtime refuses `leverage` on an add or a reduce (the held position's leverage is used) and
# `marginPct` on a reduce, so a scanner that sets them there has every such signal rejected. The cold-start
# validate run emits only the open signal, so nothing short of this lint sees it before a live tick.
_OPEN_AND_ADD = (
    "def scan(inputs, ctx):\n"
    "    held = ctx.get('held')\n"
    "    if not held:\n"
    "        return [{'asset': 'BTC', 'direction': 'LONG', 'marginPct': 17, 'leverage': 3,\n"
    "                 'data': {'score': 1.0}}]\n"
    "    return [{'asset': 'BTC', 'direction': 'LONG', 'intent': 'add', 'addMarginMultiple': 1,\n"
    "             __ADD_EXTRA__'data': {'score': 1.0}}]\n")


def _refused_field_package(tmp_path, add_extra):
    d = _scaling_package(tmp_path, "add", "risk")
    (d / "main" / "scanners" / "scan.py").write_text(_OPEN_AND_ADD.replace("__ADD_EXTRA__", add_extra))
    return d


def test_leverage_on_an_add_signal_is_refused(tmp_path):
    errs = vs.validate(_refused_field_package(tmp_path, "'leverage': 3, "))
    hit = _hits(errs, "sets `leverage` on an `intent: \"add\"` signal")
    assert len(hit) == 1 and "scan.py:6" in hit[0], errs


def test_leverage_only_on_the_open_signal_passes(tmp_path):
    errs = vs.validate(_refused_field_package(tmp_path, ""))
    assert not _hits(errs, "sets `leverage`") and not _hits(errs, "sets `marginPct`"), errs


def test_refused_scaling_fields_by_shape():
    cases = {
        "s = {'intent': 'add', 'leverage': 3}\n": [(1, "add", "leverage")],
        "s = {'intent': 'reduce', 'reducePct': 50, 'leverage': lev}\n": [(1, "reduce", "leverage")],
        "s = {'intent': 'reduce', 'reducePct': 50, 'marginPct': 10}\n": [(1, "reduce", "marginPct")],
        "s = dict(asset='BTC', intent='add', leverage=3)\n": [(1, "add", "leverage")],
        "s = {'intent': 'add' if held else 'open', 'leverage': 3}\n": [(1, "add", "leverage")],
        "s = {'intent': 'add', 'marginPct': 10}\n": [],
        "s = {'intent': 'open', 'leverage': 3}\n": [],
        "s = {'leverage': 3}\nt = {'intent': 'add'}\n": [],
        "s = {'intent': 'add', 'leverage': None}\n": [],
        '"""{"intent": "add", "leverage": 3}"""\n': [],
        "def scan(:\n": [],
    }
    for src, want in cases.items():
        assert vs.scaling_refused_fields(src) == want, src
