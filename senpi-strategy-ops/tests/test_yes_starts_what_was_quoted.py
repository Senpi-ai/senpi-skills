#!/usr/bin/env python3
# Copyright 2026 Senpi (https://senpi.ai) — Apache-2.0
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import _cli      # noqa: E402
import deploy    # noqa: E402

BATCH = "senpi.simulations.startBatch"
START = "senpi.deploy.startSimulation"
HEALTH = "senpi.getHealthStatus"
PARENT = "simulation-11111111-2222-4333-8444-555555555555"

RUNTIME_YAML = """name: {name}-main
strategy:
  wallet: "${{WALLET}}"
  default_leverage: {leverage}
scanners:
  - name: dips
    type: external_scanner
    path: ./scanners
    entrypoint: scan.py
    inputs:
      minScore: 5
exit:
  dsl_preset:
    phase1:
      max_loss_pct: 6
"""


def _answer(kind, payload=None, message=None):
    return {"kind": kind, "payload": payload, "message": message, "code": None, "rc": 0, "stderr": "",
            "argv": [], "elapsed": 0.1, "transport": None}


def _chat(wrote_s_ago):
    """One chat as `sessions.list` lists it, the user's last message `wrote_s_ago` seconds ago."""
    return {"key": "agent:main:dashboard:x", "lastInteractionAt": (time.time() - wrote_s_ago) * 1000}


def _write_pkg(root, name, leverage=3):
    pkg = root / name
    pkg.mkdir()
    (pkg / "strategy.yaml").write_text(f"id: {name}\nname: {name}\n")
    (pkg / "runtime.yaml").write_text(RUNTIME_YAML.format(name=name, leverage=leverage))
    return pkg


class Rig(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.root = Path(tmp)
        old = os.environ.get("SENPI_STRATEGIES_DIR")
        os.environ["SENPI_STRATEGIES_DIR"] = tmp
        self.addCleanup(lambda: os.environ.__setitem__("SENPI_STRATEGIES_DIR", old) if old is not None
                        else os.environ.pop("SENPI_STRATEGIES_DIR", None))
        self.calls, self.started = [], []
        names = ("run_deploy", "ensure_pkg", "_fork_for_deploy", "outside_durable_root", "full_validate",
                 "start_request_ids_supported", "_sleep")
        orig = {n: getattr(deploy, n) for n in names}
        orig_gw = _cli.gateway_call
        self.addCleanup(lambda: [setattr(deploy, n, f) for n, f in orig.items()])
        self.addCleanup(lambda: setattr(_cli, "gateway_call", orig_gw))
        self.dies_before_start, self.start_answer = False, _answer("ok", {"deployId": "d-1"})

        def _run_deploy(p, a, log):
            self.started.append((a.package, a.budget))
            if self.dies_before_start:
                raise SystemExit(deploy.EXIT_INTERNAL)
            deploy.start_deploy(p, a, log)
            return 0
        deploy.run_deploy = _run_deploy
        deploy.ensure_pkg = lambda ref, *a, **k: types.SimpleNamespace(
            id=Path(ref).name, dir=str(self.root / Path(ref).name), instances=["main"])
        deploy._fork_for_deploy = lambda p, a, log: p
        deploy.outside_durable_root = lambda p, cmd, simulation=False, **k: None
        deploy.full_validate = lambda p: []
        deploy.start_request_ids_supported = lambda log, as_json=False: True
        deploy._sleep = lambda s: None
        self.chats = None

        def _gateway(method, params=None, rpc_timeout_ms=None, timeout_s=None):
            params = dict(params or {})
            self.calls.append((method, params))
            if method == HEALTH:
                return _answer("ok", {"deploy": {"capabilities": {"simulationYesGate": True}}})
            if method == START and params.get("dryRun") is True:
                return _answer("ok", {"dryRun": True, "budgetUsd": params.get("budget"), "creditsPerHour": 20,
                                      "creditsPerDay": 480, "creditsPerHourAfter": 20})
            if method in (START, "senpi.deploy.start"):
                return self.start_answer
            if method == BATCH and params.get("dryRun"):
                return _answer("ok", {"requestId": params["requestId"], "dryRun": True, "rows": [
                    {"label": v["label"], "status": "would_start", "creditsPerHour": 20}
                    for v in params["variants"]], "creditsPerHourAfter": 20 * len(params["variants"])})
            if method == BATCH:
                return _answer("ok", {"requestId": params["requestId"], "dryRun": False, "rows": [
                    {"label": v["label"], "status": "starting"} for v in params["variants"]]})
            if method == "senpi.simulations.batchStatus":
                return _answer("ok", {"requestId": params["requestId"], "rows": []})
            if method == "sessions.list":
                return _answer("ok", {"sessions": [_chat(0)] if self.chats is None else self.chats})
            raise AssertionError(f"unexpected gateway call {method} {params}")
        _cli.gateway_call = _gateway

    def _main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                deploy._main(["deploy.py", *argv])
                code = 0
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def _plan(self, *argv):
        code, out, err = self._main("plan", *argv)
        self.assertEqual(code, 0, err)
        for rec in (self.root / deploy.PLAN_RECORD_DIR).glob("*.json"):
            data = json.loads(rec.read_text())
            data["at"] -= deploy.PLAN_MIN_GAP_S + 1
            rec.write_text(json.dumps(data))
        return out

    def _variation_start(self, pkg_dir, *extra):
        return self._main("create", str(pkg_dir), "--simulation", "--user-said-yes", "--variant-of", PARENT,
                          "--batch", "b-1", *extra)

    def _starts(self):
        return [p for m, p in self.calls if m == BATCH and not p.get("dryRun")]


class AVariationStartNeedsItsPlan(Rig):
    def test_a_variation_with_no_plan_starts_nothing_and_names_plan(self):
        fork = _write_pkg(self.root, "aggressive-5x", leverage=5)
        code, _out, err = self._variation_start(fork)
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_NO_PLAN]", err)
        self.assertIn(f"deploy.py plan {fork}", err)
        self.assertEqual(self.started, [])

    def test_its_own_plan_in_an_earlier_turn_starts_it(self):
        fork = _write_pkg(self.root, "aggressive-5x", leverage=5)
        self._plan(str(fork), "--budget", "500")
        code, _out, err = self._variation_start(fork, "--budget", "500")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.started, [(str(fork), 500.0)])

    def test_a_package_edited_after_its_plan_starts_nothing(self):
        fork = _write_pkg(self.root, "aggressive", leverage=10)
        self._plan(str(fork), "--budget", "500")
        (fork / "runtime.yaml").write_text(RUNTIME_YAML.format(name="aggressive", leverage=5))
        for start in (lambda: self._variation_start(fork, "--budget", "500"),
                      lambda: self._main("create", str(fork), "--simulation", "--user-said-yes", "--budget", "500")):
            code, _out, err = start()
            self.assertEqual(code, deploy.EXIT_CODES["refused"])
            self.assertIn("[E_NO_PLAN]", err)
            self.assertIn("is not the package its plan quoted", err)
        self.assertEqual(self.started, [])

    def test_a_variation_started_in_the_turn_that_planned_it_starts_nothing(self):
        fork = _write_pkg(self.root, "aggressive-5x", leverage=5)
        self.chats = [_chat(wrote_s_ago=60)]
        self._plan(str(fork), "--budget", "500")
        code, _out, err = self._variation_start(fork, "--budget", "500")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("still the turn that quoted it", err)
        self.assertEqual(self.started, [])

    def test_a_proof_written_after_the_plan_is_not_a_change(self):
        fork = _write_pkg(self.root, "aggressive-5x", leverage=5)
        self._plan(str(fork), "--budget", "500")
        (fork / ".senpi-proof.json").write_text("{}")
        code, _out, err = self._variation_start(fork, "--budget", "500")
        self.assertEqual(code, 0, err)

    def _local_plan(self):
        parent = _write_pkg(self.root, "churn", leverage=10)
        (parent / "scanners").mkdir()
        (parent / "scanners" / "scan.py").write_text("def scan(inputs, ctx):\n    return []\n")
        self._plan(str(parent), "--design", "d", "--trades", "t",
                   "--variant", "lev5|strategy.default_leverage=5|half the leverage",
                   "--variant", "lev20|strategy.default_leverage=20|double the leverage")
        return parent

    def _fork_of(self, parent, name, **edits):
        fork = self.root / name
        shutil.copytree(parent, fork)
        rt = (fork / "runtime.yaml").read_text().replace("name: churn-main", f"name: {name}-main")
        for old, new in edits.items():
            rt = rt.replace(old.replace("__", ": "), new)
        (fork / "runtime.yaml").write_text(rt)
        (fork / "strategy.yaml").write_text(f"id: {name}\nname: {name}\nforked_from:\n  id: churn\n")
        return fork

    def test_a_fork_of_the_planned_parent_with_a_rows_settings_starts(self):
        parent = self._local_plan()
        fork = self._fork_of(parent, "lev5", default_leverage__10="default_leverage: 5")
        code, _out, err = self._variation_start(fork)
        self.assertEqual(code, 0, err)

    def test_a_row_fork_under_a_name_cut_to_fit_still_starts(self):
        parent = self._local_plan()
        fork = self._fork_of(parent, "aggressive-10x-ti-859f8c", default_leverage__10="default_leverage: 20")
        code, _out, err = self._variation_start(fork)
        self.assertEqual(code, 0, err)

    def test_a_fork_whose_setting_moved_from_its_row_starts_nothing(self):
        parent = self._local_plan()
        fork = self._fork_of(parent, "lev5", default_leverage__10="default_leverage: 7")
        code, _out, err = self._variation_start(fork)
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_NO_PLAN]", err)
        self.assertEqual(self.started, [])

    def test_a_row_fork_with_another_change_starts_nothing(self):
        parent = self._local_plan()
        for name, edits, code_edit in (
                ("lev5", {"default_leverage__10": "default_leverage: 5", "minScore__5": "minScore: 1"}, False),
                ("lev5b", {"default_leverage__10": "default_leverage: 5"}, True)):
            fork = self._fork_of(parent, name, **edits)
            if code_edit:
                (fork / "scanners" / "scan.py").write_text("def scan(inputs, ctx):\n    return ['BTC']\n")
            code, _out, err = self._variation_start(fork)
            self.assertEqual(code, deploy.EXIT_CODES["refused"], name)
        self.assertEqual(self.started, [])

    def test_another_package_with_a_rows_value_starts_nothing(self):
        self._local_plan()
        other = _write_pkg(self.root, "lev5", leverage=5)
        code, _out, err = self._variation_start(other)
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertEqual(self.started, [])

    def test_a_row_of_a_parent_edited_after_its_plan_starts_nothing(self):
        parent = self._local_plan()
        fork = self._fork_of(parent, "lev5", default_leverage__10="default_leverage: 5")
        (parent / "runtime.yaml").write_text((parent / "runtime.yaml").read_text().replace("minScore: 5", "minScore: 2"))
        code, _out, err = self._variation_start(fork)
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertEqual(self.started, [])

    def test_runtime_starts_a_simulation_only_after_its_plan_too(self):
        pkg = _write_pkg(self.root, "churn")
        code, _out, err = self._main("runtime", str(pkg), "--simulation", "--user-said-yes")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_NO_PLAN]", err)
        self.assertEqual(self.started, [])

    def test_a_package_planned_by_its_id_then_edited_starts_nothing(self):
        pkg = _write_pkg(self.root, "aggressive", leverage=3)
        self._plan("aggressive", "--budget", "500")
        (pkg / "runtime.yaml").write_text(RUNTIME_YAML.format(name="aggressive", leverage=25))
        code, _out, err = self._main("create", "aggressive", "--simulation", "--user-said-yes", "--budget", "500")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("is not the package its plan quoted", err)

    def test_a_catalog_plan_does_not_start_another_package_of_that_name(self):
        _write_pkg(self.root, "barracuda", leverage=5)
        self._plan("barracuda", "--budget", "500")
        (self.root / "barracuda" / "runtime.yaml").write_text(RUNTIME_YAML.format(name="barracuda", leverage=50))
        code, _out, err = self._main("create", str(self.root / "barracuda"), "--simulation", "--user-said-yes",
                                     "--budget", "500")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertEqual(self.started, [])

    def test_one_create_after_a_plan_of_several_is_sent_to_start_plan(self):
        self._plan("barracuda", "--budget", "500", "--design", "d", "--trades", "t",
                   "--variant", "lev3|strategy.default_leverage=2|less",
                   "--variant", "lev10|strategy.default_leverage=10|more")
        code, _out, err = self._main("create", "barracuda", "--simulation", "--user-said-yes", "--budget", "500")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("deploy.py start-plan barracuda --budget 500 --user-said-yes", err)
        self.assertEqual(self.started, [])

    def test_a_catalog_plans_labels_never_start_a_fork(self):
        self._plan("barracuda", "--design", "d", "--trades", "t",
                   "--variant", "Cautious-3x|strategy.default_leverage=2|less",
                   "--variant", "Aggressive-10x|strategy.default_leverage=10|more")
        fork = _write_pkg(self.root, "aggressive-10x", leverage=10)
        code, _out, err = self._variation_start(fork)
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertEqual(self.started, [])


class TheQuoteIsThePlan(Rig):
    def test_a_simulation_dry_run_through_create_is_sent_to_plan(self):
        pkg = _write_pkg(self.root, "churn")
        for verb in ("create", "runtime"):
            code, _out, err = self._main(verb, str(pkg), "--simulation", "--dry-run", "--budget", "1000")
            self.assertEqual(code, deploy.EXIT_CODES["refused"], verb)
            self.assertIn(f"deploy.py plan {pkg} --budget 1000", err)
            self.assertIn("Nothing was quoted or started", err)
        code, _out, err = self._main("create", str(pkg), "--simulation", "--dry-run", "--variant-of", PARENT,
                                     "--batch", "b-1")
        self.assertIn(f"deploy.py plan {pkg}", err)
        self.assertIn(f"--variant-of {PARENT} --batch b-1", err)
        self.assertEqual(self.calls, [])

    def test_a_live_dry_run_is_untouched(self):
        pkg = _write_pkg(self.root, "churn")
        _code, _out, err = self._main("create", str(pkg), "--dry-run", "--budget", "50")
        self.assertNotIn("deploy.py plan", err)

    def test_a_catalog_dry_run_through_call_is_sent_to_plan(self):
        body = {"requestId": "q-1", "strategy": "barracuda", "budgetUsd": 500, "dryRun": True,
                "variants": [{"label": "lev3", "settings": {"strategy.default_leverage": 3}}]}
        code, _out, err = self._main("call", BATCH, "--params", json.dumps(body))
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("deploy.py plan barracuda --budget 500", err)
        self.assertEqual(self.calls, [])

    def test_a_call_start_after_a_plan_starts_only_a_batch_it_quoted(self):
        self._plan("barracuda", "--budget", "500", "--design", "d", "--trades", "t",
                   "--variant", "lev3|strategy.default_leverage=2|less",
                   "--variant", "lev10|strategy.default_leverage=10|more")
        body = {"requestId": "r-1", "strategy": "barracuda", "budgetUsd": 500, "dryRun": False, "userSaidYes": True,
                "variants": [{"label": "yolo", "settings": {"strategy.default_leverage": 40}}]}
        code, _out, err = self._main("call", BATCH, "--params", json.dumps(body))
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_NO_PLAN]", err)
        body["variants"] = [{"label": "as-designed", "settings": {}},
                            {"label": "lev3", "settings": {"strategy.default_leverage": 2}},
                            {"label": "lev10", "settings": {"strategy.default_leverage": 10}}]
        code, _out, err = self._main("call", BATCH, "--params", json.dumps(body))
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._starts()), 1)

    def test_one_budget_written_on_every_variant_is_sent_to_plan(self):
        body = {"requestId": "q-1", "strategy": "barracuda", "dryRun": True,
                "variants": [{"label": "a", "budgetUsd": 500, "settings": {"strategy.default_leverage": 3}},
                             {"label": "b", "budgetUsd": 500, "settings": {"strategy.default_leverage": 10}}]}
        code, _out, err = self._main("call", BATCH, "--params", json.dumps(body))
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("deploy.py plan barracuda --budget 500", err)

    def test_what_plan_cannot_quote_is_still_quoted_through_call(self):
        for body in ({"requestId": "q-2", "parentId": PARENT, "budgetUsd": 500, "dryRun": True,
                      "variants": [{"label": "lev5", "settings": {"strategy.default_leverage": 5}}]},
                     {"requestId": "q-3", "strategy": "barracuda", "budgetUsd": 500, "dryRun": True,
                      "variants": [{"label": "a", "budgetUsd": 60, "settings": {}},
                                   {"label": "b", "budgetUsd": 80, "settings": {"strategy.default_leverage": 5}}]}):
            code, _out, err = self._main("call", BATCH, "--params", json.dumps(body))
            self.assertEqual(code, 0, err)


class TheDesignRowIsTheUsersStandard(Rig):
    THREE = ("--design", "breakouts", "--trades", "a few a day",
             "--variant", "Cautious-3x|strategy.default_leverage=2|less leverage",
             "--variant", "Standard|-|the strategy as it is",
             "--variant", "Aggressive-10x|strategy.default_leverage=10|more leverage")

    def test_three_asked_with_standard_are_three_quoted_and_three_started(self):
        out = self._plan("barracuda", "--budget", "500", *self.THREE)
        self.assertIn("1. Standard (as designed)", out)
        self.assertIn("All 3:", out)
        self.assertNotIn("4.", out)
        code, _out, err = self._main("start-plan", "barracuda", "--budget", "500", "--user-said-yes")
        self.assertEqual(code, 0, err)
        [start] = self._starts()
        self.assertEqual([(v["label"], v["settings"]) for v in start["variants"]],
                         [("Standard", {}), ("Cautious-3x", {"strategy.default_leverage": 2}),
                          ("Aggressive-10x", {"strategy.default_leverage": 10})])

    def test_the_design_and_one_variation_are_a_plan_of_two(self):
        out = self._plan("barracuda", "--design", "d", "--trades", "t",
                         "--variant", "Standard|-|as it is", "--variant", "lev10|strategy.default_leverage=10|more")
        self.assertIn("1. Standard (as designed)", out)
        self.assertIn("2. lev10", out)
        self.assertIn("All 2:", out)

    def test_two_design_rows_are_refused(self):
        code, _out, err = self._main("plan", "barracuda", "--design", "d", "--trades", "t",
                                     "--variant", "Standard|-|as it is", "--variant", "base|-|as it is",
                                     "--variant", "lev10|strategy.default_leverage=10|more")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("one design row", err)
        self.assertEqual(self.calls, [])

    def test_a_setting_at_the_designs_value_points_at_the_design_row_not_another_change(self):
        pkg = _write_pkg(self.root, "barracuda", leverage=5)
        code, _out, err = self._main("plan", str(pkg), "--design", "d", "--trades", "t",
                                     "--variant", "Standard-5x|strategy.default_leverage=5|as it is",
                                     "--variant", "lev10|strategy.default_leverage=10|more")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("Standard-5x|-|the strategy as it is", err)
        self.assertIn("never change another setting", err)
        self.assertNotIn("vary it to something else", err)


class AFork(unittest.TestCase):
    def test_an_existing_copy_names_its_directory_start(self):
        import _fork
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "lev5").mkdir()
        pkg = types.SimpleNamespace(id="owner-churn", manifest={"forked_from": {"id": "churn", "version": "1"}},
                                    instances=[], catalog={}, dir=str(tmp / "owner-churn"))
        with self.assertRaises(_fork.ForkError) as e:
            _fork.fork(pkg, tmp, name="lev5")
        self.assertIn(f"create {tmp / 'lev5'} --simulation", str(e.exception))


class SkillText(unittest.TestCase):
    SKILL = " ".join((Path(__file__).resolve().parents[1] / "SKILL.md").read_text().split())

    def test_a_replacement_stops_only_the_named_simulation_after_the_yes(self):
        self.assertIn("which stops X once the new one runs; never `close.py` X yourself, before or after", self.SKILL)

    def test_the_cost_shown_is_the_plans(self):
        self.assertIn("never `create --dry-run` or a catalog `call` dry run", self.SKILL)

    def test_the_users_standard_is_the_design_row(self):
        self.assertIn('`--variant "<their word>|-|the strategy as it is"`', self.SKILL)

    def test_an_uploaded_package_never_sends_the_user_to_the_app(self):
        self.assertIn("never send the user to the Senpi app", self.SKILL)


if __name__ == "__main__":
    unittest.main()
