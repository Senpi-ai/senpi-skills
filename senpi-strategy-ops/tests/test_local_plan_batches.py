#!/usr/bin/env python3
"""A strategy the agent built in chat goes through `plan` and `start-plan` like a catalog strategy when the
runtime advertises `deploy.capabilities.simulationBatchPackageDir`: one quote per batch of 5, one yes, every
batch started together. On dev its variations started one by one (7 minutes, 3 yeses for 5).

    python3 -m pytest senpi-strategy-ops/tests/test_local_plan_batches.py
"""
# Copyright 2026 Senpi (https://senpi.ai) — Apache-2.0
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import _cli      # noqa: E402
import deploy    # noqa: E402

BATCH = "senpi.simulations.startBatch"
STATUS = "senpi.simulations.batchStatus"
START = "senpi.deploy.startSimulation"
HEALTH = "senpi.getHealthStatus"
PARENT = "simulation-11111111-2222-4333-8444-555555555555"
QUESTION = "Simulate these first, or take it live as it is now?"

RUNTIME_YAML = """name: {name}-main
strategy:
  wallet: "${{WALLET}}"
  default_leverage: 3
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

TWO_BOOKS = """id: {name}
name: {name}
instances:
  - name: long
    runtime: long/runtime.yaml
    wallet_env: LONG_WALLET
    funding_share: 0.5
  - name: short
    runtime: short/runtime.yaml
    wallet_env: SHORT_WALLET
    funding_share: 0.5
"""

VARIANTS = ("--variant", "pickier|scanner.inputs.minScore=7|pickier entries",
            "--variant", "half-lev|strategy.default_leverage=1.5|half the leverage",
            "--variant", "tighter|exit.dsl_preset.phase1.max_loss_pct=4|a 4% stop")
FIVE = [x for i in range(1, 6) for x in ("--variant", f"v{i}|scanner.inputs.minScore={i + 10}|score {i + 10}")]


def _answer(kind, payload=None, message=None):
    return {"kind": kind, "payload": payload, "message": message, "code": None, "rc": 0, "stderr": "",
            "argv": [], "elapsed": 0.1, "transport": None}


def _write_pkg(root, name="steady-pullback", books=1):
    pkg = root / name
    pkg.mkdir()
    if books == 1:
        (pkg / "strategy.yaml").write_text(f"id: {name}\nname: {name}\n")
        (pkg / "runtime.yaml").write_text(RUNTIME_YAML.format(name=name))
        return pkg
    (pkg / "strategy.yaml").write_text(TWO_BOOKS.format(name=name))
    for book in ("long", "short"):
        (pkg / book).mkdir()
        (pkg / book / "runtime.yaml").write_text(RUNTIME_YAML.format(name=book))
    return pkg


class Rig(unittest.TestCase):
    caps = {"simulationYesGate": True, "simulationBatchPackageDir": True}

    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.root = Path(tmp).resolve()
        old = os.environ.get("SENPI_STRATEGIES_DIR")
        os.environ["SENPI_STRATEGIES_DIR"] = str(self.root)
        self.addCleanup(lambda: os.environ.__setitem__("SENPI_STRATEGIES_DIR", old) if old is not None
                        else os.environ.pop("SENPI_STRATEGIES_DIR", None))
        self.pkg = _write_pkg(self.root)
        self.calls, self.created = [], []
        names = ("run_deploy", "_fork_for_deploy", "outside_durable_root", "full_validate",
                 "start_request_ids_supported", "_sleep", "_open_simulations")
        orig = {n: getattr(deploy, n) for n in names}
        orig_gw = _cli.gateway_call
        self.addCleanup(lambda: [setattr(deploy, n, f) for n, f in orig.items()])
        self.addCleanup(lambda: setattr(_cli, "gateway_call", orig_gw))
        deploy.run_deploy = lambda p, a, log: self.created.append(a.package) or 0
        deploy._fork_for_deploy = lambda p, a, log: p
        deploy.outside_durable_root = lambda p, cmd, simulation=False, **k: None
        deploy.full_validate = lambda p: []
        deploy.start_request_ids_supported = lambda log, as_json=False: True
        deploy._sleep = lambda s: None
        self.open_simulations = []
        deploy._open_simulations = lambda: self.open_simulations

        def _gateway(method, params=None, rpc_timeout_ms=None, timeout_s=None):
            params = dict(params or {})
            self.calls.append((method, params))
            if method == "sessions.list":
                return _answer("ok", {"sessions": [{"lastInteractionAt": time.time() * 1000}]})
            if method == HEALTH:
                return _answer("ok", {"deploy": {"capabilities": dict(self.caps)}})
            if method == START and params.get("dryRun") is True:
                return _answer("ok", {"dryRun": True, "budgetUsd": params.get("budget"), "creditsPerHour": 10,
                                      "creditsPerDay": 240, "creditsPerHourAfter": 10})
            if method == BATCH and params.get("dryRun"):
                return _answer("ok", {"requestId": params["requestId"], "dryRun": True, "rows": [
                    {"label": v["label"], "status": "would_start", "creditsPerHour": 10}
                    for v in params["variants"]], "creditsPerHourAfter": 10 * len(params["variants"])})
            if method == BATCH:
                return _answer("ok", {"requestId": params["requestId"], "dryRun": False, "rows": [
                    {"label": v["label"], "status": "starting"} for v in params["variants"]]})
            if method == STATUS:
                return _answer("ok", {"requestId": params["requestId"], "rows": [
                    {"label": "as-designed", "status": "started", "phase": "live", "simulationId": "simulation-1"}]})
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

    def _plan(self, *argv, ref=None):
        code, out, err = self._main("plan", str(ref or self.pkg), "--design", "buys pullbacks", "--trades",
                                    "a few times a week", *argv)
        self.assertEqual(code, 0, err)
        for rec in (self.root / deploy.PLAN_RECORD_DIR).glob("*.json"):
            data = json.loads(rec.read_text())
            data["at"] -= deploy.PLAN_MIN_GAP_S + 1
            rec.write_text(json.dumps(data))
        return out, err

    def _quotes(self):
        return [p for m, p in self.calls if m == BATCH and p.get("dryRun") is True]

    def _starts(self):
        return [p for m, p in self.calls if m == BATCH and not p.get("dryRun")]

    def _record(self, key="steady-pullback"):
        return json.loads((self.root / deploy.PLAN_RECORD_DIR / f"{key}.json").read_text())


class ALocalPackageIsPlannedAsABatch(Rig):
    def test_its_plan_is_one_batch_dry_run_from_its_dir(self):
        out, err = self._plan(*VARIANTS)
        [quote] = self._quotes()
        self.assertEqual(quote["packageDir"], str(self.pkg))
        self.assertNotIn("strategy", quote)
        self.assertEqual([v["label"] for v in quote["variants"]], ["as-designed", "pickier", "half-lev", "tighter"])
        self.assertEqual([v["settings"] for v in quote["variants"]],
                         [{}, {"scanner.inputs.minScore": 7}, {"strategy.default_leverage": 1.5},
                          {"exit.dsl_preset.phase1.max_loss_pct": 4}])
        self.assertEqual([m for m, _p in self.calls if m == START], [])
        self.assertIn("All 4: 40 credits an hour (960 a day). Nothing has started.", out)
        self.assertEqual(out.strip().splitlines()[-1], QUESTION)
        self.assertIn(f"deploy.py start-plan {self.pkg} --user-said-yes", err)
        self.assertNotIn("deploy.py fork", err)

    def test_the_yes_starts_every_quoted_row_as_one_batch(self):
        self._plan(*VARIANTS)
        quoted = self._quotes()[0]
        code, out, err = self._main("start-plan", str(self.pkg), "--user-said-yes")
        self.assertEqual(code, 0, err)
        [start] = self._starts()
        at = int(self._record()["at"])
        self.assertEqual(start["requestId"], f"plan-steady-pullback-{at}-1000-1")
        self.assertEqual(start["packageDir"], quoted["packageDir"])
        self.assertNotIn("strategy", start)
        self.assertEqual(start["variants"], quoted["variants"])
        self.assertIs(start["userSaidYes"], True)
        self.assertEqual(start["budgetUsd"], 1000)
        self.assertEqual([p["requestId"] for m, p in self.calls if m == STATUS], [start["requestId"]])
        self.assertEqual(self.created, [])

    def test_start_plan_by_its_id_starts_it_too(self):
        self._plan(*VARIANTS)
        code, _out, err = self._main("start-plan", "steady-pullback", "--user-said-yes")
        self.assertEqual(code, 0, err)
        self.assertEqual(self._starts()[0]["packageDir"], str(self.pkg))

    def test_five_variations_are_quoted_and_started_in_two_batches(self):
        self._plan(*FIVE)
        self.assertEqual([[v["label"] for v in q["variants"]] for q in self._quotes()],
                         [["as-designed", "v1", "v2", "v3", "v4"], ["v5"]])
        code, _out, err = self._main("start-plan", str(self.pkg), "--user-said-yes")
        self.assertEqual(code, 0, err)
        self.assertEqual([len(s["variants"]) for s in self._starts()], [5, 1])

    def test_one_variation_of_its_own_package_is_quoted_with_that_setting(self):
        code, out, err = self._main("plan", str(self.pkg), "--variant", "pickier|minScore=7|pickier entries")
        self.assertEqual(code, 0, err)
        [quote] = self._quotes()
        self.assertEqual(quote["variants"], [{"label": "pickier", "settings": {"minScore": 7}}])

    def test_a_package_edited_after_its_plan_starts_nothing(self):
        self._plan(*VARIANTS)
        (self.pkg / "runtime.yaml").write_text(RUNTIME_YAML.format(name="edited"))
        code, _out, err = self._main("start-plan", str(self.pkg), "--user-said-yes")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_NO_PLAN]", err)
        self.assertIn("package changed", err)
        self.assertEqual(self._starts(), [])

    def test_create_after_a_batch_plan_of_several_starts_nothing_and_names_start_plan(self):
        self._plan(*VARIANTS)
        code, _out, err = self._main("create", str(self.pkg), "--simulation", "--user-said-yes")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("deploy.py start-plan steady-pullback --user-said-yes", err)
        self.assertEqual(self.created, [])

    def test_create_after_a_batch_plan_of_one_variation_starts_nothing_and_names_start_plan(self):
        self._plan(*VARIANTS[:2])
        code, _out, err = self._main("create", str(self.pkg), "--simulation", "--user-said-yes")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("deploy.py start-plan steady-pullback --user-said-yes", err)
        self.assertEqual(self.created, [])

    def test_a_settings_fork_is_not_a_row_of_a_batch_plan(self):
        self._plan(*VARIANTS)
        fork = self.root / "steady-pullback-pickier"
        shutil.copytree(self.pkg, fork)
        (fork / "runtime.yaml").write_text(RUNTIME_YAML.format(name="steady-pullback").replace("minScore: 5",
                                                                                                "minScore: 7"))
        code, _out, err = self._main("create", str(fork), "--simulation", "--user-said-yes", "--variant-of", PARENT,
                                     "--batch", "b-1")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_NO_PLAN]", err)
        self.assertEqual(self.created, [])


class WhatStartsIsWhatWasQuoted(Rig):
    def test_a_same_named_copy_does_not_vouch_for_an_edited_package(self):
        copy = self.root / "elsewhere"
        copy.mkdir()
        shutil.copytree(self.pkg, copy / "steady-pullback")
        self._plan(*VARIANTS)
        (self.pkg / "runtime.yaml").write_text(RUNTIME_YAML.format(name="edited"))
        code, _out, err = self._main("start-plan", str(copy / "steady-pullback"), "--user-said-yes")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("package changed", err)
        self.assertEqual(self._starts(), [])

    def test_a_dir_name_the_runtime_would_refuse_still_gives_valid_request_ids(self):
        pkg = _write_pkg(self.root, "my steady pullback " + "x" * 120)
        self._plan(*VARIANTS, ref=pkg)
        code, _out, err = self._main("start-plan", str(pkg), "--user-said-yes")
        self.assertEqual(code, 0, err)
        ids = [p["requestId"] for m, p in self.calls if m == BATCH]
        self.assertEqual(len(ids), 2)
        for rid in ids:
            self.assertRegex(rid, r"^[A-Za-z0-9._:-]{1,128}\Z")

    def test_an_unreadable_capability_quotes_nothing_and_says_to_run_plan_again(self):
        orig = _cli.gateway_call
        _cli.gateway_call = lambda method, params=None, **kw: (
            self.calls.append((method, dict(params or {}))) or _answer("timeout", None, "no answer in 10s")
            if method == HEALTH else orig(method, params, **kw))
        code, out, err = self._main("plan", str(self.pkg), "--design", "d", "--trades", "t", *FIVE)
        self.assertEqual(code, deploy.EXIT_INTERNAL)
        self.assertEqual(out, "")
        self.assertIn("could not be read", err)
        self.assertIn("Run the same `deploy.py plan` once more", err)
        self.assertNotIn("two to four variations", err)
        self.assertEqual([m for m, _p in self.calls if m != HEALTH], [])

    def test_a_plan_with_no_variation_still_starts_with_create(self):
        _out, err = self._plan()
        self.assertEqual(self._quotes(), [])
        self.assertNotIn("start-plan", err)
        code, _out, err = self._main("create", str(self.pkg), "--simulation", "--user-said-yes")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.created, [str(self.pkg)])


class TodaysPathStays(Rig):
    def test_a_runtime_without_the_capability_quotes_and_starts_as_today(self):
        self.caps = {"simulationYesGate": True}
        _out, err = self._plan(*VARIANTS)
        self.assertEqual(self._quotes(), [])
        self.assertEqual(len([p for m, p in self.calls if m == START and p.get("dryRun")]), 1)
        self.assertIn("deploy.py fork", err)
        code, _out, err = self._main("start-plan", str(self.pkg), "--user-said-yes")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn(f"deploy.py create {self.pkg} --simulation --user-said-yes", err)
        self.assertEqual(self._starts(), [])

    def test_a_runtime_without_the_capability_keeps_the_four_variation_limit(self):
        self.caps = {"simulationYesGate": True}
        code, _out, err = self._main("plan", str(self.pkg), "--design", "d", "--trades", "t", *FIVE)
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("two to four variations", err)
        self.assertEqual(self._quotes(), [])

    def test_a_package_of_two_books_quotes_and_starts_as_today(self):
        pkg = _write_pkg(self.root, "two-books", books=2)
        _out, err = self._plan(*VARIANTS, ref=pkg)
        self.assertEqual(self._quotes(), [])
        self.assertIn("deploy.py fork", err)


class VariationsOfARunningDesign(Rig):
    def test_they_are_quoted_and_started_as_variations_of_it_without_the_design_row(self):
        out, err = self._plan("--parent", PARENT, *VARIANTS)
        [quote] = self._quotes()
        self.assertEqual(quote["parentId"], PARENT)
        self.assertNotIn("packageDir", quote)
        self.assertEqual([v["label"] for v in quote["variants"]], ["pickier", "half-lev", "tighter"])
        lines = out.strip().splitlines()
        self.assertIn("3 variations of your running steady-pullback simulation, which keeps running as it is",
                      lines[0])
        self.assertNotIn("As designed", out)
        self.assertTrue(lines[1].startswith("1. pickier: pickier entries"))
        self.assertTrue(lines[1].endswith("· $1,000 · 10 credits an hour"))
        self.assertEqual(lines[4], "All 3: 30 credits an hour (720 a day). Nothing has started.")
        self.assertIn(f"deploy.py start-plan {self.pkg} --user-said-yes", err)
        code, _out, err = self._main("start-plan", str(self.pkg), "--user-said-yes")
        self.assertEqual(code, 0, err)
        [start] = self._starts()
        self.assertEqual(start["parentId"], PARENT)
        self.assertEqual(start["variants"], quote["variants"])

    def test_a_design_found_running_by_its_wallet_name_is_its_variations_parent(self):
        self.open_simulations = [{"strategyName": "steady-pullback", "strategyId": PARENT, "status": "ACTIVE"}]
        out, err = self._plan(*VARIANTS)
        [quote] = self._quotes()
        self.assertEqual(quote["parentId"], PARENT)
        self.assertNotIn("packageDir", quote)
        self.assertEqual([v["label"] for v in quote["variants"]], ["pickier", "half-lev", "tighter"])
        self.assertNotIn("As designed", out)
        self.assertIn(f"deploy.py start-plan {self.pkg} --user-said-yes", err)

    def test_five_variations_of_a_running_design_go_four_to_a_batch(self):
        self._plan("--parent", PARENT, *FIVE)
        self.assertEqual([len(q["variants"]) for q in self._quotes()], [4, 1])

    def test_create_of_the_design_after_its_variations_plan_starts_nothing(self):
        self._plan("--parent", PARENT, "--variant", "pickier|minScore=7|pickier entries")
        code, _out, err = self._main("create", str(self.pkg), "--simulation", "--user-said-yes")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("deploy.py start-plan steady-pullback --user-said-yes", err)
        self.assertEqual(self.created, [])

    def test_a_variation_at_the_designs_value_is_refused_without_naming_a_design_row(self):
        code, _out, err = self._main("plan", str(self.pkg), "--parent", PARENT, "--design", "d", "--trades", "t",
                                     "--variant", "lev3|strategy.default_leverage=3|3x", *VARIANTS[:2])
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("is already the design's own value", err)
        self.assertNotIn("|-|", err)

    def test_a_design_row_or_a_bad_id_beside_a_parent_is_refused_before_any_quote(self):
        for argv in (("--parent", PARENT, "--variant", "as-is|-|the strategy as it is", *VARIANTS),
                     ("--parent", "sim-1", *VARIANTS)):
            self.calls.clear()
            code, out, err = self._main("plan", str(self.pkg), "--design", "d", "--trades", "t", *argv)
            self.assertEqual(code, deploy.EXIT_CODES["refused"], argv)
            self.assertIn("[INVALID_REQUEST]", err)
            self.assertEqual(self.calls, [], argv)


class ALocalBatchThroughCall(Rig):
    def _call(self, **params):
        body = {"requestId": "r-1", "packageDir": str(self.pkg), "budgetUsd": 1000, "dryRun": False,
                "userSaidYes": True, "variants": [{"label": "as-designed", "settings": {}}], **params}
        return self._main("call", BATCH, "--params", json.dumps(body))

    def test_a_start_with_no_plan_is_refused_and_names_plan(self):
        code, _out, err = self._call()
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_NO_PLAN]", err)
        self.assertIn(f"deploy.py plan {self.pkg}", err)
        self.assertEqual(self.calls, [])

    def test_a_dry_run_is_sent_to_plan(self):
        code, _out, err = self._call(dryRun=True)
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_QUOTE_WITH_PLAN]", err)
        self.assertIn(f"deploy.py plan {self.pkg} --budget 1000", err)
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
