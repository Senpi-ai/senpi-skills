#!/usr/bin/env python3
"""`deploy.py call <method> --params '<json>'`: the simulation and package reads the skill text names,
through `openclaw gateway call`, which answers on a plugin-mode box as well as a daemon one. The
`senpi` command exists only where the runtime daemon is installed.

    python3 -m pytest senpi-strategy-ops/tests/test_deploy_call.py
"""
# Copyright 2026 Senpi (https://senpi.ai) — Apache-2.0
import contextlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

OPS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(OPS / "scripts"))

import _cli    # noqa: E402
import deploy  # noqa: E402

SKILL_TEXTS = [OPS / "SKILL.md", OPS.parent / "senpi-strategy-author" / "SKILL.md"]


def _gw(kind, payload=None, message=None, rc=0):
    return {"kind": kind, "payload": payload, "message": message, "code": None, "rc": rc, "stderr": "",
            "argv": [], "elapsed": 0.1, "transport": None}


class Call(unittest.TestCase):
    def setUp(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        old = os.environ.get("SENPI_STRATEGIES_DIR")
        os.environ["SENPI_STRATEGIES_DIR"] = root
        self.addCleanup(lambda: os.environ.__setitem__("SENPI_STRATEGIES_DIR", old) if old is not None
                        else os.environ.pop("SENPI_STRATEGIES_DIR", None))
        self._orig = _cli.gateway_call
        self.calls = []
        self.answer = _gw("ok", payload={"strategyId": "hawk", "settings": {"leverage": 3}})

        def _gateway(method, params=None, rpc_timeout_ms=None, timeout_s=None):
            self.calls.append((method, dict(params or {}), rpc_timeout_ms))
            return self.answer
        _cli.gateway_call = _gateway

    def tearDown(self):
        _cli.gateway_call = self._orig

    def _main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                deploy.main(["deploy.py", *argv])
                code = 0
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def test_a_package_read_goes_through_the_gateway_and_prints_its_answer(self):
        params = {"simulationId": "simulation-11111111-2222-4333-8444-555555555555"}
        code, out, _ = self._main("call", "senpi.packages.get", "--params", json.dumps(params))
        self.assertEqual(code, 0)
        self.assertEqual(self.calls[0][:2], ("senpi.packages.get", params))
        self.assertEqual(json.loads(out), {"strategyId": "hawk", "settings": {"leverage": 3}})

    def test_every_method_the_skill_names_is_callable(self):
        for method in ("senpi.packages.list", "senpi.packages.get", "senpi.simulations.startBatch",
                       "senpi.simulations.batchStatus"):
            params = '{"dryRun": true}' if method == "senpi.simulations.startBatch" else "{}"
            code, _, err = self._main("call", method, "--params", params)
            self.assertEqual(code, 0, (method, err))
        self.assertEqual([c[0] for c in self.calls], ["senpi.packages.list", "senpi.packages.get",
                                                      "senpi.simulations.startBatch",
                                                      "senpi.simulations.batchStatus"])

    def test_a_scanners_read_goes_through_the_gateway(self):
        params = {"runtimeId": "hawk-0ad6ed-1-main-simulation", "limit": 3}
        code, _, err = self._main("call", "senpi.getScanners", "--params", json.dumps(params))
        self.assertEqual(code, 0, err)
        self.assertEqual(self.calls[0][:2], ("senpi.getScanners", params))

    def _copies_of(self, label, *rows, dry=True):
        orig = deploy._simulation_label
        deploy._simulation_label = lambda sid: label
        try:
            params = {"parentId": "simulation-11111111-2222-4333-8444-555555555555", "requestId": "r1",
                      "variants": [{"label": r, "settings": {}} for r in rows]}
            params["dryRun" if dry else "userSaidYes"] = True
            return self._main("call", "senpi.simulations.startBatch", "--params", json.dumps(params))
        finally:
            deploy._simulation_label = orig

    def test_a_copy_whose_label_cuts_its_control_label_is_refused_with_nothing_sent(self):
        # On dev, with a 34-character control, and the agent labelled its copies with a cut label that
        # copy_spread never pairs with the control.
        control = "stag-as-it-is-with-the-default-set"
        code, _, err = self._copies_of(control, "score8-rerun", "stag-as-it-is-copy-2", "stag-as-it-is-copy-3")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertEqual(self.calls, [])
        self.assertIn("[E_COPY_LABEL_NOT_CONTROL]", err)
        self.assertIn("'stag-as-it-is-copy-2'", err)
        self.assertIn("34 characters", err)
        self.assertIn("'copy-2', 'copy-3'", err)
        self.assertIn("by the simulation ids", err)

    def test_a_copy_of_a_short_control_label_must_carry_it_whole(self):
        code, _, err = self._copies_of("as-is", "lev3-rerun", "asis-copy-2")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("Label it 'as-is-copy-2'", err)

    def test_copies_that_carry_the_control_label_or_none_are_sent(self):
        self.assertEqual(self._copies_of("As-Is", "lev3-rerun", "as-is-copy-2", "AS-IS-copy-3")[0], 0)
        self.assertEqual(self._copies_of("stag-as-it-is-with-the-default-set", "rerun", "copy-2", "copy-3")[0], 0)
        self.assertEqual(len(self.calls), 2)

    def test_an_unreadable_control_label_does_not_block_the_quote(self):
        self.assertEqual(self._copies_of(None, "lev3-rerun", "whatever-copy-2")[0], 0)

    def test_a_copy_label_is_checked_as_the_runtime_stores_it(self):
        # On dev (3.43.94) ' hawk-copy-2' was refused though the runtime stores 'hawk-copy-2', and
        # 'shrt-copy-2 ' was quoted as 'shrt-copy-2', a copy copy_spread never pairs with 'hawk'.
        self.assertEqual(self._copies_of("hawk", " hawk-copy-2", "hawk-copy-3\u00a0")[0], 0)
        code, _, err = self._copies_of("hawk", "shrt-copy-2 ")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("'shrt-copy-2 '", err)
        self.assertIn("Label it 'hawk-copy-2'", err)

    def test_only_ascii_digits_make_a_copy_label_as_the_spread_readers_count_it(self):
        code, _, err = self._copies_of("hawk", "hwk-copy-\u0662")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.calls), 1)

    def test_the_suggested_copy_label_fits_the_runtime_limit(self):
        # On dev a 33-character control and 'hawk-3x-copy-10' got 'hawk-3x-leverage-control-label-33-copy-10'
        # (41 characters), which the runtime quote then refused: label must be 1-40 characters.
        control = "hawk-3x-leverage-control-label-33"
        code, _, err = self._copies_of(control, "hawk-3x-copy-10", f"{control}-copy-2")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        suggested = re.search(r"Label it '([^']+)'", err).group(1)
        self.assertEqual(suggested, f"{control}-copy-3")
        self.assertLessEqual(len(suggested.encode("utf-16-le")) // 2, 40)

    def test_a_control_too_long_in_utf16_units_gets_the_id_comparison(self):
        control = "\U0001F680" * 5 + "a" * 25
        self.assertEqual(len(f"{control}-copy-2"), 37)
        code, _, err = self._copies_of(control, "rocket-copy-2")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertNotIn("Label it", err)
        self.assertIn("by the simulation ids", err)

    def test_variants_that_are_not_a_list_are_left_to_the_runtime(self):
        params = {"parentId": "simulation-11111111-2222-4333-8444-555555555555", "requestId": "r1",
                  "dryRun": True, "variants": 7}
        code, _, err = self._main("call", "senpi.simulations.startBatch", "--params", json.dumps(params))
        self.assertEqual(code, 0, err)
        self.assertEqual(self.calls[0][:2], ("senpi.simulations.startBatch", params))

    def test_a_batch_start_gets_the_start_timeout_not_the_read_one(self):
        self._main("call", "senpi.simulations.startBatch", "--params", '{"requestId": "r1", "userSaidYes": true}')
        self.assertEqual(self.calls[0][2], deploy.START_RPC_MS)

    def test_a_batch_quote_waits_longer_than_a_start(self):
        self._main("call", "senpi.simulations.startBatch", "--params", '{"requestId": "r1", "dryRun": true}')
        self.assertGreater(self.calls[0][2], deploy.START_RPC_MS)

    def test_a_deploy_start_is_refused_with_nothing_sent(self):
        for method in ("senpi.deploy.start", "senpi.deploy.startSimulation", "senpi.deleteRuntime"):
            code, _, err = self._main("call", method, "--params", "{}")
            self.assertEqual(code, deploy.EXIT_CODES["refused"], method)
            self.assertIn("Nothing was sent", err)
        self.assertEqual(self.calls, [])

    def test_params_that_are_not_a_json_object_are_refused_with_nothing_sent(self):
        for bad in ("[1]", "{nope", '"x"'):
            code, _, err = self._main("call", "senpi.packages.get", "--params", bad)
            self.assertEqual(code, deploy.EXIT_CODES["refused"], bad)
            self.assertIn("Nothing was sent", err)
        self.assertEqual(self.calls, [])

    def test_a_refusal_is_relayed_with_its_code(self):
        self.answer = _gw("refused", message="[E_NEEDS_USER_YES] Nothing was started.")
        code, _, err = self._main("call", "senpi.simulations.startBatch", "--params", '{"dryRun": true}')
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_NEEDS_USER_YES]", err)

    def test_a_runtime_without_the_method_says_so(self):
        self.answer = _gw("unknown_method", message="unknown method: senpi.simulations.startBatch")
        code, _, err = self._main("call", "senpi.simulations.startBatch", "--params", '{"dryRun": true}')
        self.assertEqual(code, deploy.EXIT_INTERNAL)
        self.assertIn("does not have", err)


class SkillText(unittest.TestCase):
    def test_no_skill_tells_the_agent_to_run_senpi_call(self):
        for path in SKILL_TEXTS:
            hits = re.findall(r"`senpi call senpi\.\w+\.\w+[^`]*`", path.read_text())
            self.assertEqual(hits, [], f"{path.parent.name}/SKILL.md: `senpi` exists only on daemon boxes")

    def test_the_ops_skill_names_the_call_verb_for_each_method(self):
        text = SKILL_TEXTS[0].read_text()
        for method in ("senpi.packages.list", "senpi.packages.get", "senpi.simulations.startBatch"):
            self.assertIn(f"deploy.py call {method}", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
