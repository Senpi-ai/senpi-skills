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


def test_a_constant_counts_only_where_it_reaches_an_intent():
    cases = {
        # a reducePct inside `data` is signal data; the runtime reads resize fields off the candidate
        "s = {'asset': 'BTC', 'intent': 'open', 'data': {'reducePct': 25}}\n": [],
        "d = {'reducePct': 25}\ns = {'asset': 'BTC', 'intent': 'open', 'data': d}\n": [],
        # "add" as the value of another key, next to a documented default intent
        "s = {'asset': 'BTC', 'intent': 'open', 'data': {'kind': 'add' if held else 'entry'}}\n": [],
        "s = {'asset': 'BTC', 'intent': 'open', 'data': sig(th, 'add' if is_add else 'entry')}\n": [],
        # an `intent` variable that never reaches a signal, next to an "add" comparison
        "intent = classify(ev)\nif ev.get('action') == 'add':\n    pass\ns = {'asset': 'BTC', 'intent': 'open'}\n": [],
        # a `reduce` key is not a reduce intent
        "s = {'asset': 'BTC', 'intent': 'open', 'reduce': {'pct': 25}}\n": [],
        # positive controls
        "s = {'asset': 'BTC'}\ns['intent'] = 'add'\n": ["add"],
        "s = dict(asset='BTC', reducePct=25)\n": ["reduce"],
        "s = {'asset': 'BTC'}\ns['reducePct'] = 25\n": ["reduce"],
        "def sig(a, intent='open'):\n    return {'asset': a, 'intent': intent}\nx = sig('BTC', intent='add')\n": ["add"],
    }
    for src, want in cases.items():
        assert vs.scaling_intents(src) == want, src


def test_a_manatee_fork_that_writes_the_default_intent_needs_no_add_switch(tmp_path):
    import shutil
    from pathlib import Path
    src = Path(HERE).parents[1] / "strategies" / "manatee"
    d = tmp_path / "manatee"
    shutil.copytree(src, d)
    scan = d / "main" / "scanners" / "scan.py"
    text = scan.read_text()
    assert '"asset": name, "direction"' in text
    scan.write_text(text.replace('"asset": name, "direction"', '"asset": name, "intent": "open", "direction"', 1))
    assert not _hits(vs.validate(d), "risk.position_scaling.allow_"), "manatee fork refused"


def test_an_intent_read_from_inputs_is_a_warning_not_an_error(tmp_path):
    d = _package(tmp_path)
    (d / "main" / "scanners" / "scan.py").write_text(
        "def scan(inputs, ctx):\n"
        "    return [{'asset': 'BTC', 'direction': 'LONG', 'intent': inputs['scaleMode'],"
        " 'addMarginMultiple': 1, 'data': {'score': 1.0}}]\n")
    assert not _hits(vs.validate(d), "risk.position_scaling.allow_")
    hit = _hits(vs.warnings(d), "intent")
    assert len(hit) == 1 and "scan.py" in hit[0] and "allow_add" in hit[0], vs.warnings(d)
    # the switches on: nothing to warn about
    rt = d / "main" / "runtime.yaml"
    rt.write_text(rt.read_text() + "risk:\n  position_scaling: {" + _SCALING["add"].format(on="true")
                  + ", allow_reduce: true}\n")
    assert not _hits(vs.warnings(d), "can not tell"), vs.warnings(d)


def test_a_scanner_path_outside_the_package_is_not_read_for_intents(tmp_path):
    d = _package(tmp_path / "pkg")
    other = tmp_path / "elsewhere"
    other.mkdir()
    (other / "scan.py").write_text("def scan(inputs, ctx):\n    return [{'asset': 'BTC', 'intent': 'add'}]\n")
    (other / "blob.py").write_bytes(b"\xff\xfe\x00 not utf-8")
    rt = d / "main" / "runtime.yaml"
    rt.write_text(rt.read_text().replace("path: ./scanners\n    entrypoint: close.py", f"path: {other}\n    entrypoint: close.py"))
    errs = vs.validate(d)
    assert _hits(errs, "resolves outside the package"), errs
    assert not _hits(errs, "risk.position_scaling.allow_"), errs


def test_a_reduce_with_no_state_record_is_a_warning(tmp_path):
    d = _scaling_package(tmp_path / "bare", "reduce", "risk")
    hit = _hits(vs.warnings(d), "ctx.state.append")
    assert len(hit) == 1 and "every tick" in hit[0], vs.warnings(d)
    d = _scaling_package(tmp_path / "kept", "reduce", "risk")
    scan = d / "main" / "scanners" / "scan.py"
    scan.write_text(scan.read_text().replace("    return", "    ctx.state.append({'BTC': 1})\n    return"))
    assert not _hits(vs.warnings(d), "ctx.state.append"), vs.warnings(d)
    assert not _hits(vs.warnings(_scaling_package(tmp_path / "add", "add", "risk")), "ctx.state.append")


def test_a_name_resolves_in_its_own_scope_and_data_is_never_an_intent():
    cases = {
        # a same-named local of another function
        "def _log():\n    kind = 'add'\n    return kind\n"
        "def _sig(a):\n    kind = 'open'\n    return {'asset': a, 'intent': kind}\n": [],
        # a module constant shadowed by a local
        "kind = 'add'\ndef _sig(a):\n    kind = 'open'\n    return {'asset': a, 'intent': kind}\n": [],
        # a same-named parameter of another helper
        "def _label(asset, kind):\n    return f'{asset}:{kind}'\n"
        "def _sig(asset, kind):\n    return {'asset': asset, 'intent': kind}\n"
        "x = _label('BTC', 'add')\ny = _sig('BTC', 'open')\n": [],
        # an `intent` key inside `data`
        "s = {'asset': 'BTC', 'direction': 'LONG', 'data': {'score': 1.0, 'intent': 'add'}}\n": [],
        # a `reducePct` inside data a helper builds, called plainly or through a module
        "def signal_data(x):\n    return {'score': 1.0, 'reducePct': x}\n"
        "s = {'asset': 'BTC', 'direction': 'LONG', 'data': signal_data(25)}\n": [],
        "def signal_data(x):\n    d = {'score': 1.0}\n    d['reducePct'] = x\n    return d\n"
        "s = {'asset': 'BTC', 'direction': 'LONG', 'data': scoring.signal_data(25)}\n": [],
        # positive controls
        "def _sig(a):\n    kind = 'add'\n    return {'asset': a, 'intent': kind}\n": ["add"],
        "KIND = 'reduce'\ndef _sig(a):\n    return {'asset': a, 'intent': KIND}\n": ["reduce"],
        "def _label(asset, kind):\n    return kind\n"
        "def _sig(asset, kind):\n    return {'asset': asset, 'intent': kind}\n"
        "x = _label('BTC', 'open')\ny = _sig('BTC', 'add')\n": ["add"],
        "def build(a, kind):\n    def inner():\n        return {'asset': a, 'intent': kind}\n    return inner()\n"
        "x = build('BTC', 'add')\n": ["add"],
        "def signal_data(x):\n    return {'score': 1.0}\n"
        "def sig(a):\n    return {'asset': a, 'reducePct': 25, 'data': signal_data(1)}\n": ["reduce"],
        "def signal_data(x):\n    return {'score': 1.0, 'reducePct': x}\n"
        "s = {'asset': 'BTC', 'intent': 'add', 'data': signal_data(25)}\n": ["add"],
    }
    for src, want in cases.items():
        assert vs.scaling_intents(src) == want, src
