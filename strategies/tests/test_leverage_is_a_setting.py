"""A simulation can test any catalog template at more or less leverage, with settings alone.

An agent building a HyperSim test moves a template's leverage with scalar settings of keys its
runtime.yaml already has (`strategy.default_leverage`, `scanner.inputs.<name>`). A template's
`leverage_max` is the leverage that version was built at, not a limit on a test. Two package shapes
blocked that, and both are guarded here:

  * `catalog.leverage_ceiling`. The runtime refuses any variant above it ("... the leverage ceiling
    this package's manifest declares"), and only a code change lifts it. 39 templates declared one
    for a cap their scanner held in a constant (senpi-skills #1336). A template that caps leverage in
    code reads the cap from a scanner input instead (`maxLeverage`, the constant as its default, as
    hornet does), so a variant raises it with the leverage: the runtime's refusal of a leverage above
    `maxLeverage` names that input.
  * A scanner that puts its own `leverage` on every signal with no leverage-named input. A signal's
    leverage wins over `strategy.default_leverage`, so a leverage variant was accepted and ran the
    template's own leverage, with nothing said (beaver, dog, mandate, petrel, python and scorpion did,
    before this guard). With a leverage-named input the runtime links the setting to it, or refuses
    it and names the inputs to vary.
"""
import glob
import os
import re

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
STRATEGIES = os.path.join(ROOT, "strategies")

# A signal dict's leverage key, as the scanners write it: "leverage": ... or 'leverage': ...
EMITS_LEVERAGE = re.compile(r"""["']leverage["']\s*:""")


def _manifests():
    for path in sorted(glob.glob(os.path.join(STRATEGIES, "*", "strategy.yaml"))):
        with open(path, encoding="utf-8") as fh:
            yield os.path.basename(os.path.dirname(path)), yaml.safe_load(fh) or {}


def _instances():
    paths = glob.glob(os.path.join(STRATEGIES, "*", "runtime.yaml")) + glob.glob(os.path.join(STRATEGIES, "*", "*", "runtime.yaml"))
    for path in sorted(paths):
        with open(path, encoding="utf-8") as fh:
            yield path, yaml.safe_load(fh) or {}


def test_no_template_declares_a_leverage_ceiling():
    declared = [name for name, manifest in _manifests() if "leverage_ceiling" in (manifest.get("catalog") or {})]
    assert not declared, (
        f"{declared} declare catalog.leverage_ceiling: the runtime refuses every simulation variant above it "
        "and only a code change lifts it. Read the cap from a scanner input instead "
        '(inputs.get("maxLeverage", <the constant>), and maxLeverage: <the constant> in runtime.yaml).'
    )


def test_a_scanner_that_sets_each_signals_leverage_has_a_leverage_input():
    silent = []
    for path, recipe in _instances():
        names = [k for s in recipe.get("scanners") or [] for k in (s.get("inputs") or {}) if re.search("leverage", k, re.I)]
        if names:
            continue
        sources = glob.glob(os.path.join(os.path.dirname(path), "scanners", "*.py"))
        if any(EMITS_LEVERAGE.search(open(src, encoding="utf-8").read()) for src in sources):
            silent.append(os.path.relpath(os.path.dirname(path), STRATEGIES))
    assert not silent, (
        f"{silent}: the scanner puts its own leverage on every signal, and no scanner input names leverage, so a "
        "strategy.default_leverage variant runs the template's own leverage with nothing said. Read the leverage "
        'from an input (inputs.get("leverage", <the constant>), and leverage: <the constant> in runtime.yaml).'
    )
