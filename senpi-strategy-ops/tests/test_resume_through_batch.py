#!/usr/bin/env python3
"""A simulation whose start was interrupted restarts through the batch that started it: `deploy.py
runtime <package> --simulation` sends that batch's own start again (`senpi.simulations.startBatch
{requestId, userSaidYes}`), so its interrupted rows restart under the user's one yes to it. Nothing
goes through `senpi.deploy.startSimulation`, and nothing asks the user again.

    python3 -m pytest senpi-strategy-ops/tests/test_resume_through_batch.py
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

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import _cli      # noqa: E402
import deploy    # noqa: E402

BATCH = "senpi.simulations.startBatch"
STATUS = "senpi.simulations.batchStatus"
HEALTH = "senpi.getHealthStatus"
START_SIMULATION = "senpi.deploy.startSimulation"
CAPABILITIES = {"simulationYesGate": True, "simulationBatchPackageDir": True, "simulationBatchResume": True}

RUNTIME_YAML = """name: my-moose-main
strategy:
  wallet: "${W_MAIN}"
  default_leverage: 3
scanners:
  - name: signals
    type: external_scanner
    path: ./scanners
    entrypoint: scan.py
    inputs:
      minScore: 5
exit:
  dsl_preset: let_winners_run
"""


def _answer(kind, payload=None, message=None):
    return {"kind": kind, "payload": payload, "message": message, "code": None, "rc": 0, "stderr": "",
            "argv": [], "elapsed": 0.1, "transport": None}


class ResumeGoesThroughTheBatch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.root = Path(tmp)
        old = os.environ.get("SENPI_STRATEGIES_DIR")
        os.environ["SENPI_STRATEGIES_DIR"] = tmp
        self.addCleanup(lambda: os.environ.__setitem__("SENPI_STRATEGIES_DIR", old) if old is not None
                        else os.environ.pop("SENPI_STRATEGIES_DIR", None))
        self.pkg = self.root / "my-moose"
        self.pkg.mkdir()
        (self.pkg / "strategy.yaml").write_text("id: my-moose\nversion: \"1.0.0\"\n")
        (self.pkg / "runtime.yaml").write_text(RUNTIME_YAML)
        (self.pkg / "scanners").mkdir(exist_ok=True)
        (self.pkg / "scanners" / "scan.py").write_text("")
        self.calls = []
        self.capabilities = dict(CAPABILITIES)
        self.refuse_resume = None
        orig_gw, orig_sleep = _cli.gateway_call, deploy._sleep
        self.addCleanup(lambda: setattr(_cli, "gateway_call", orig_gw))
        self.addCleanup(lambda: setattr(deploy, "_sleep", orig_sleep))
        deploy._sleep = lambda s: None

        def _gateway(method, params=None, rpc_timeout_ms=None, timeout_s=None):
            params = json.loads(json.dumps(params or {}))
            self.calls.append((method, params))
            if method == HEALTH:
                return _answer("ok", {"deploy": {"capabilities": self.capabilities}})
            if method == BATCH and params.get("dryRun"):
                rows = [{"label": v["label"], "status": "would_start", "budgetUsd": params["budgetUsd"],
                         "creditsPerHour": 10} for v in params["variants"]]
                return _answer("ok", {"requestId": params["requestId"], "dryRun": True, "rows": rows,
                                      "creditsPerHourAfter": 10 * len(rows)})
            if method == BATCH and "variants" in params:
                return _answer("ok", {"requestId": params["requestId"], "dryRun": False, "rows": [
                    {"label": v["label"], "status": "started", "phase": "queued"} for v in params["variants"]]})
            if method == BATCH:
                if self.refuse_resume:
                    return _answer("refused", None, self.refuse_resume)
                return _answer("ok", {"requestId": params["requestId"], "repeated": True, "restarted": ["fast"],
                                      "rows": [{"label": "as-designed", "status": "started", "phase": "live"},
                                               {"label": "fast", "status": "started", "phase": "queued"}]})
            if method == STATUS:
                return _answer("ok", {"requestId": params["requestId"], "rows": [
                    {"label": "as-designed", "status": "started", "phase": "live", "simulationId": "simulation-1"},
                    {"label": "fast", "status": "started", "phase": "live", "simulationId": "simulation-2"}]})
            return _answer("error", None, f"{method} is not served here")
        _cli.gateway_call = _gateway

    def _main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                deploy.main(["deploy.py", *argv])
                code = 0
            except SystemExit as e:
                code = e.code
        return code, " ".join(out.getvalue().split()), " ".join(err.getvalue().split())

    def _started_plan(self):
        code, _out, err = self._main("plan", str(self.pkg))
        self.assertEqual(code, 0, err)
        code, _out, err = self._main("start-plan", str(self.pkg), "--user-said-yes")
        self.assertEqual(code, 0, err)
        [start] = [p for m, p in self.calls if m == BATCH and "variants" in p and not p.get("dryRun")]
        self.calls.clear()
        return start["requestId"]

    def _resumes(self):
        return [p for m, p in self.calls if m == BATCH]

    def test_a_resume_sends_the_batchs_own_start_again(self):
        request_id = self._started_plan()
        code, out, err = self._main("runtime", str(self.pkg), "--simulation", "--user-said-yes")
        self.assertEqual(code, 0, err)
        self.assertEqual(self._resumes(), [{"requestId": request_id, "userSaidYes": True}])
        self.assertNotIn(START_SIMULATION, [m for m, _ in self.calls])
        self.assertIn("Restarted: fast", out)
        self.assertIn("fast: running (simulation-2)", out)

    def test_a_resume_asks_for_no_new_yes(self):
        request_id = self._started_plan()
        code, _out, err = self._main("runtime", "my-moose", "--simulation")
        self.assertEqual(code, 0, err)
        self.assertNotIn("E_NEEDS_USER_YES", err)
        self.assertEqual(self._resumes(), [{"requestId": request_id, "userSaidYes": True}])

    def test_a_named_batch_is_the_one_restarted(self):
        code, _out, err = self._main("runtime", str(self.pkg), "--simulation", "--request-id", "r-parent-7")
        self.assertEqual(code, 0, err)
        self.assertEqual(self._resumes(), [{"requestId": "r-parent-7", "userSaidYes": True}])

    def test_no_started_batch_on_record_starts_nothing_and_says_where_the_id_is(self):
        code, _out, err = self._main("runtime", str(self.pkg), "--simulation", "--user-said-yes")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertEqual(self._resumes(), [])
        self.assertNotIn(START_SIMULATION, [m for m, _ in self.calls])
        self.assertIn("[E_NO_BATCH] Nothing was started", err)
        self.assertIn("--request-id <its requestId>", err)
        self.assertIn(f"deploy.py plan {self.pkg}", err)

    def test_a_runtime_that_cannot_restart_a_batch_is_sent_nothing(self):
        request_id = self._started_plan()
        del self.capabilities["simulationBatchResume"]
        code, _out, err = self._main("runtime", str(self.pkg), "--simulation")
        self.assertEqual(code, deploy.EXIT_INTERNAL)
        self.assertEqual(self._resumes(), [])
        self.assertIn("cannot restart a batch's rows", err)
        self.assertIn("Never reinstall the runtime yourself", err)
        self.assertNotIn("plugins install", err)
        self.assertIn(f"deploy.py batch-wait {request_id}", err)

    def test_a_refused_resume_is_relayed_and_never_started_another_way(self):
        self._started_plan()
        self.refuse_resume = "[E_SIM_LIMITS_UNREADABLE] could not read this box's limits."
        code, _out, err = self._main("runtime", str(self.pkg), "--simulation")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertEqual(len(self._resumes()), 1)
        self.assertIn("[E_SIM_LIMITS_UNREADABLE]", err)
        self.assertIn("never start it another way", err)
        self.assertNotIn(START_SIMULATION, [m for m, _ in self.calls])

    def test_a_dry_run_names_the_restart_and_sends_nothing(self):
        request_id = self._started_plan()
        code, out, err = self._main("runtime", str(self.pkg), "--simulation", "--dry-run")
        self.assertEqual(code, 0, err)
        self.assertEqual(self._resumes(), [])
        self.assertIn(BATCH, out)
        self.assertIn(request_id, out)


class TheSkillsResumeThroughTheBatch(unittest.TestCase):
    ROOT = Path(__file__).resolve().parents[2]

    def _text(self, rel):
        return " ".join((self.ROOT / rel).read_text().split())

    def test_no_skill_tells_the_agent_to_start_a_simulation_with_create(self):
        for rel in ("senpi-strategy-ops/SKILL.md", "senpi-strategy-author/SKILL.md"):
            text = self._text(rel)
            self.assertIsNone(re.search(r"deploy\.py create <[^>]+> --simulation", text), rel)

    def test_the_author_skill_hands_a_test_plan_to_one_plan_and_one_start(self):
        text = self._text("senpi-strategy-author/SKILL.md")
        self.assertIn("`deploy.py plan <dir>`", text)
        self.assertIn("`deploy.py start-plan <dir> --user-said-yes`", text)

    def test_the_ops_skill_resumes_an_interrupted_row_through_its_batch(self):
        text = self._text("senpi-strategy-ops/SKILL.md")
        self.assertIn("`deploy.py runtime <package> --simulation`", text)
        self.assertIn("never `senpi.deploy.startSimulation` or `openclaw senpi deploy -p … --simulation`", text)

    def test_the_ops_version_is_above_the_previous_one(self):
        version = re.search(r'version: "(\d+)\.(\d+)\.(\d+)"', self._text("senpi-strategy-ops/SKILL.md")).groups()
        self.assertGreater(tuple(int(p) for p in version), (3, 41, 8))


if __name__ == "__main__":
    unittest.main()
