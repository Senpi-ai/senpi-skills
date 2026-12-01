#!/usr/bin/env python3
# Copyright 2026 Senpi (https://senpi.ai) — Apache-2.0
"""One quote the user saw starts what it quoted once, on every start path.

- `create`/`runtime --simulation --user-said-yes` spends the row of its plan it starts: the design, or a
  variation's fork. The rows not started yet still start on that plan.
- `start-plan` spends the whole plan at the budget it starts. Re-running it at that budget is its retry
  (the same request ids answer the batches that started); any other start of that plan needs a new one.
- A batch through `call` spends the plan row(s) or the dry run it stands on. A batch of any shape `plan`
  cannot quote needs a dry run of that exact batch, and a dry run answered without a quote records none.

    python3 -m pytest senpi-strategy-ops/tests/test_one_quote_starts_once.py -q
"""
import json
import shutil
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import _cli      # noqa: E402
import deploy    # noqa: E402
from test_yes_starts_what_was_quoted import BATCH, PARENT, Rig, _answer, _write_pkg  # noqa: E402

REFUSED = deploy.EXIT_CODES["refused"]
_Sim = type("_Sim", (), {"simulation": True})


class Base(Rig):
    def _create(self, pkg, *extra, cmd="create"):
        return self._main(cmd, str(pkg), "--simulation", "--user-said-yes", *extra)

    def _call(self, **params):
        body = {"requestId": "r-1", "strategy": "hawk", "budgetUsd": 1000, "dryRun": False, "userSaidYes": True,
                "variants": [{"label": "as-designed", "settings": {}}], **params}
        return self._main("call", "senpi.simulations.startBatch", "--params", json.dumps(body))

    def _age_records(self):
        for rec in (self.root / deploy.PLAN_RECORD_DIR).glob("*.json"):
            data = json.loads(rec.read_text())
            data["at"] -= deploy.PLAN_MIN_GAP_S + 1
            rec.write_text(json.dumps(data))

    def _refused(self, result):
        code, _out, err = result
        self.assertEqual(code, REFUSED, err)
        self.assertIn("[E_NO_PLAN]", err)
        return err


class ACreateStartsItsQuoteOnce(Base):
    def test_a_second_create_on_one_quote_starts_nothing(self):
        pkg = _write_pkg(self.root, "churn")
        self._plan(str(pkg), "--budget", "500")
        code, _out, err = self._create(pkg, "--budget", "500")
        self.assertEqual(code, 0, err)
        err = self._refused(self._create(pkg, "--budget", "500"))
        self.assertIn("already started", err)
        self.assertEqual(self.started, [(str(pkg), 500.0)])

    def test_a_start_that_dies_before_it_is_sent_keeps_its_quote(self):
        # the validate is killed and the deploy says "re-run this command": the re-run starts it, once
        pkg = _write_pkg(self.root, "churn")
        self._plan(str(pkg))
        self.dies_before_start = True
        self.assertEqual(self._create(pkg)[0], deploy.EXIT_INTERNAL)
        self.dies_before_start = False
        code, _out, err = self._create(pkg)
        self.assertEqual(code, 0, err)
        self._refused(self._create(pkg))
        self.assertEqual(len([c for c in self.calls if c[0] in (deploy._start_method(_Sim), "senpi.deploy.start")
                              and not c[1].get("dryRun")]), 1)

    def test_a_start_the_box_cannot_take_keeps_its_quote(self):
        pkg = _write_pkg(self.root, "churn")
        self._plan(str(pkg))
        self.start_answer = _answer("unknown_method", None, "unknown method")
        code, _out, err = self._create(pkg)
        self.assertEqual(code, deploy.EXIT_INTERNAL, err)
        self.assertIn("NOTHING WAS DISPATCHED", err)
        self.start_answer = _answer("ok", {"deployId": "d-1"})
        code, _out, err = self._create(pkg)
        self.assertEqual(code, 0, err)

    def test_runtime_after_create_on_one_quote_starts_nothing(self):
        pkg = _write_pkg(self.root, "churn")
        self._plan(str(pkg))
        self.assertEqual(self._create(pkg)[0], 0)
        self._refused(self._create(pkg, cmd="runtime"))
        self.assertEqual(len(self.started), 1)

    def test_a_new_plan_the_user_saw_starts_it_again(self):
        pkg = _write_pkg(self.root, "churn")
        self._plan(str(pkg))
        self.assertEqual(self._create(pkg)[0], 0)
        self._plan(str(pkg))
        code, _out, err = self._create(pkg)
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.started), 2)

    def test_a_variation_fork_starts_once_on_its_own_plan(self):
        fork = _write_pkg(self.root, "aggressive-5x", leverage=5)
        self._plan(str(fork))
        extra = ("--variant-of", PARENT, "--batch", "b-1")
        self.assertEqual(self._create(fork, *extra)[0], 0)
        self._refused(self._create(fork, *extra))
        self.assertEqual(len(self.started), 1)


class ATestPlansRowsStartOnceEach(Base):
    def _local_plan(self):
        parent = _write_pkg(self.root, "churn", leverage=10)
        self._plan(str(parent), "--design", "d", "--trades", "t",
                   "--variant", "lev5|strategy.default_leverage=5|half the leverage",
                   "--variant", "lev20|strategy.default_leverage=20|double the leverage")
        return parent

    def _fork(self, parent, name, leverage):
        fork = self.root / name
        shutil.copytree(parent, fork)
        rt = (fork / "runtime.yaml").read_text().replace("name: churn-main", f"name: {name}-main")
        (fork / "runtime.yaml").write_text(rt.replace("default_leverage: 10", f"default_leverage: {leverage}"))
        (fork / "strategy.yaml").write_text(f"id: {name}\nname: {name}\nforked_from:\n  id: churn\n")
        return fork

    def test_the_design_and_each_row_start_once(self):
        parent = self._local_plan()
        extra = ("--variant-of", PARENT, "--batch", "b-1")
        self.assertEqual(self._create(parent)[0], 0)
        lev5, lev20 = self._fork(parent, "lev5", 5), self._fork(parent, "lev20", 20)
        code, _out, err = self._create(lev5, *extra)
        self.assertEqual(code, 0, err)
        self._refused(self._create(lev5, *extra))
        code, _out, err = self._create(lev20, *extra)
        self.assertEqual(code, 0, err)
        self._refused(self._create(parent))
        self.assertEqual([p for p, _b in self.started], [str(parent), str(lev5), str(lev20)])

    def test_a_second_copy_of_a_started_row_starts_nothing(self):
        parent = self._local_plan()
        extra = ("--variant-of", PARENT, "--batch", "b-1")
        self.assertEqual(self._create(self._fork(parent, "lev5", 5), *extra)[0], 0)
        self._refused(self._create(self._fork(parent, "lev5-again", 5), *extra))
        self.assertEqual(len(self.started), 1)


class StartPlanSpendsItsPlan(Base):
    def setUp(self):
        super().setUp()
        _write_pkg(self.root, "hawk")

    def test_a_retry_at_its_budget_resends_the_same_requests(self):
        self._plan("hawk", "--budget-choices", "100,500")
        for _ in range(2):
            code, _out, err = self._main("start-plan", "hawk", "--budget", "500", "--user-said-yes")
            self.assertEqual(code, 0, err)
        first, again = self._starts()
        self.assertEqual(first["requestId"], again["requestId"])

    def test_another_budget_of_its_quote_starts_nothing(self):
        self._plan("hawk", "--budget-choices", "100,500")
        self.assertEqual(self._main("start-plan", "hawk", "--budget", "500", "--user-said-yes")[0], 0)
        self._refused(self._main("start-plan", "hawk", "--budget", "100", "--user-said-yes"))
        self.assertEqual(len(self._starts()), 1)

    def test_create_after_start_plan_starts_nothing(self):
        self._plan("hawk")
        self.assertEqual(self._main("start-plan", "hawk", "--user-said-yes")[0], 0)
        self._refused(self._create("hawk"))
        self.assertEqual(self.started, [])

    def test_start_plan_after_create_starts_nothing(self):
        self._plan("hawk")
        self.assertEqual(self._create("hawk")[0], 0)
        self._refused(self._main("start-plan", "hawk", "--user-said-yes"))
        self.assertEqual(self._starts(), [])


class ACallStartSpendsItsQuote(Base):
    def setUp(self):
        super().setUp()
        _write_pkg(self.root, "hawk")

    def test_a_catalog_batch_through_call_starts_once(self):
        self._plan("hawk")
        self.assertEqual(self._call()[0], 0)
        self._refused(self._call(requestId="r-2"))
        self._refused(self._main("start-plan", "hawk", "--user-said-yes"))
        self.assertEqual(len(self._starts()), 1)

    def test_a_dry_run_through_call_starts_its_batch_once(self):
        variation = {"parentId": "simulation-1", "variants": [{"label": "lev3", "settings": {"leverage": 3}}]}
        self.assertEqual(self._call(requestId="q-1", dryRun=True, **variation)[0], 0)
        self._age_records()
        self.assertEqual(self._call(**variation)[0], 0)
        self._refused(self._call(requestId="r-2", **variation))
        self.assertEqual(len(self._starts()), 1)

    def test_a_batch_of_any_other_shape_needs_its_exact_dry_run(self):
        self._refused(self._call(strategy=None, packageName="hawk"))
        self.assertEqual(self._starts(), [])

    def test_a_dry_run_answered_without_a_quote_records_none(self):
        variation = {"parentId": "simulation-1", "variants": [{"label": "lev3", "settings": {"leverage": 3}}]}
        orig = _cli.gateway_call
        _cli.gateway_call = lambda method, params=None, **kw: (
            _answer("ok", {"requestId": params["requestId"], "rows": []}) if method == BATCH
            else orig(method, params, **kw))
        self._call(requestId="q-1", dryRun=True, **variation)
        _cli.gateway_call = orig
        self._age_records()
        self._refused(self._call(**variation))
        self.assertEqual(self._starts(), [])


if __name__ == "__main__":
    unittest.main()
