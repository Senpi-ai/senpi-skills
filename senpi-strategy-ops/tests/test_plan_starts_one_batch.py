#!/usr/bin/env python3
"""A local plan quotes one `senpi.simulations.startBatch {packageDir, budgetUsd, variants}` and the yes
sends exactly those params: on dev a trader asked for their own package plus 2 variations and said yes
once; the design started, and the variations, each started as a fork naming the design's new
simulation, matched no quote and asked for "go" three more times.

    python3 -m pytest senpi-strategy-ops/tests/test_plan_starts_one_batch.py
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
START = "senpi.deploy.startSimulation"
HEALTH = "senpi.getHealthStatus"
ONE_INSTANCE = ("[INVALID_REQUEST] a batch takes a strategy with one instance; two-books has 2 (long, short).")

RUNTIME = """name: {name}
strategy:
  wallet: "${{{env}}}"
  default_leverage: 3
  margin_pct: 20
scanners:
  - name: signals
    type: external_scanner
    path: ./scanners
    entrypoint: scan.py
    inputs:
      minScore: 5
    signal_data_schema:
      score:
        type: float
exit:
  dsl_preset: let_winners_run
"""

TEMPLATE = """id: {id}
version: "1.0.0"
catalog:
  name: "{id}"
  tier: core
instances:
{books}"""

BOOK = """  - name: {book}
    runtime: {book}/runtime.yaml
    wallet_env: W_{upper}
    funding_share: {share}
"""


def _answer(kind, payload=None, message=None):
    return {"kind": kind, "payload": payload, "message": message, "code": None, "rc": 0, "stderr": "",
            "argv": [], "elapsed": 0.1, "transport": None}


def _write_package(root, pkg_id, books=("main",), template=False):
    pkg = root / pkg_id
    pkg.mkdir()
    share = round(1 / len(books), 2)
    manifest = "".join(BOOK.format(book=b, upper=b.upper(), share=share) for b in books)
    if template:
        (pkg / "strategy.yaml").write_text(TEMPLATE.format(id=pkg_id, books=manifest))
    else:
        (pkg / "strategy.yaml").write_text(f"id: {pkg_id}\nversion: \"1.0.0\"\ninstances:\n{manifest}")
    for b in books:
        (pkg / b / "scanners").mkdir(parents=True)
        (pkg / b / "runtime.yaml").write_text(RUNTIME.format(name=f"{pkg_id}-{b}", env=f"W_{b.upper()}"))
        (pkg / b / "scanners" / "scan.py").write_text("def scan(inputs, ctx):\n    return []\n")
    return pkg


def _without(params, *keys):
    return {k: v for k, v in params.items() if k not in keys}


class APlanStartsAsOneBatch(unittest.TestCase):
    OWNER = "TopCharcoalVest"

    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.root = Path(tmp)
        old = os.environ.get("SENPI_STRATEGIES_DIR")
        os.environ["SENPI_STRATEGIES_DIR"] = tmp
        self.addCleanup(lambda: os.environ.__setitem__("SENPI_STRATEGIES_DIR", old) if old is not None
                        else os.environ.pop("SENPI_STRATEGIES_DIR", None))
        self.calls = []
        self.one_instance_only = True
        self.user_wrote_at = None
        self.caps = {"simulationYesGate": True, "simulationBatchPackageDir": True}
        orig = {n: getattr(deploy, n) for n in ("_username", "_sleep")}
        orig_gw = _cli.gateway_call
        self.addCleanup(lambda: [setattr(deploy, n, f) for n, f in orig.items()])
        self.addCleanup(lambda: setattr(_cli, "gateway_call", orig_gw))
        deploy._username = lambda: self.OWNER
        deploy._sleep = lambda s: None

        def _gateway(method, params=None, rpc_timeout_ms=None, timeout_s=None):
            params = json.loads(json.dumps(params or {}))
            self.calls.append((method, params))
            if method == HEALTH:
                return _answer("ok", {"deploy": {"capabilities": self.caps}})
            if method == BATCH and params.get("dryRun"):
                if (self.one_instance_only and params.get("packageDir")
                        and len(deploy._pkg.load(params["packageDir"]).instances) > 1):
                    return _answer("refused", None, ONE_INSTANCE)
                rows = [{"label": v["label"], "status": "would_start", "budgetUsd": params["budgetUsd"],
                         "creditsPerHour": 10} for v in params["variants"]]
                return _answer("ok", {"requestId": params["requestId"], "dryRun": True, "rows": rows,
                                      "creditsPerHourAfter": 10 * len(rows)})
            if method == BATCH:
                return _answer("ok", {"requestId": params["requestId"], "dryRun": False, "rows": [
                    {"label": v["label"], "status": "started", "phase": "queued"} for v in params["variants"]]})
            if method == "senpi.simulations.batchStatus":
                return _answer("ok", {"requestId": params["requestId"], "rows": [
                    {"label": "as-designed", "status": "started", "phase": "live", "simulationId": "simulation-1"}]})
            if method == "sessions.list":
                wrote = self.user_wrote_at if self.user_wrote_at is not None else time.time()
                return _answer("ok", {"sessions": [{"key": "agent:main:x", "lastInteractionAt": wrote * 1000}]})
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

    def _plan(self, ref, *extra):
        code, out, err = self._main("plan", ref, *extra)
        for rec in (self.root / deploy.PLAN_RECORD_DIR).glob("*.json"):
            data = json.loads(rec.read_text())
            data["at"] -= deploy.PLAN_MIN_GAP_S + 1
            rec.write_text(json.dumps(data))
        return code, out, err

    def _quotes(self):
        return [p for m, p in self.calls if m == BATCH and p.get("dryRun")]

    def _starts(self):
        return [p for m, p in self.calls if m == BATCH and not p.get("dryRun")]

    def _assert_the_start_is_the_quote(self, start_cmd):
        [quote] = self._quotes()
        code, _out, err = self._main(*start_cmd)
        self.assertEqual(code, 0, err)
        [start] = self._starts()
        self.assertIs(start["userSaidYes"], True)
        self.assertEqual(_without(start, "dryRun", "userSaidYes", "requestId"),
                         _without(quote, "dryRun", "requestId"))
        self.assertEqual([m for m, _p in self.calls if m == START], [])
        return quote

    VARIATIONS = ("--design", "my moose as built", "--trades", "a few times a week",
                  "--variant", "6pct-stop|strategy.margin_pct=6|a 6% margin",
                  "--variant", "max-lev-2x|strategy.default_leverage=2|half the leverage")

    def test_the_design_alone_is_one_batch_of_one(self):
        pkg = _write_package(self.root, "my-moose")
        code, _out, err = self._plan(str(pkg), "--budget", "500")
        self.assertEqual(code, 0, err)
        quote = self._assert_the_start_is_the_quote(("start-plan", str(pkg), "--user-said-yes"))
        self.assertEqual(quote["packageDir"], str(pkg))
        self.assertEqual(quote["budgetUsd"], 500)
        self.assertEqual(quote["variants"], [{"label": "as-designed", "settings": {}}])

    def test_the_design_and_two_variations_are_one_call_and_one_start(self):
        pkg = _write_package(self.root, "my-moose")
        code, out, err = self._plan(str(pkg), "--budget", "500", *self.VARIATIONS)
        self.assertEqual(code, 0, err)
        self.assertIn("All 3: 30 credits an hour", out)
        quote = self._assert_the_start_is_the_quote(("start-plan", str(pkg), "--user-said-yes"))
        self.assertEqual(quote["variants"], [{"label": "as-designed", "settings": {}},
                                             {"label": "6pct-stop", "settings": {"strategy.margin_pct": 6}},
                                             {"label": "max-lev-2x", "settings": {"strategy.default_leverage": 2}}])

    def test_create_on_the_yes_sends_the_quoted_batch_at_the_quoted_budget(self):
        pkg = _write_package(self.root, "my-moose")
        code, _out, err = self._plan(str(pkg), "--budget", "500", *self.VARIATIONS)
        self.assertEqual(code, 0, err)
        quote = self._assert_the_start_is_the_quote(("create", str(pkg), "--simulation", "--user-said-yes"))
        self.assertEqual(quote["budgetUsd"], 500)

    def test_the_package_by_its_id_is_the_same_plan(self):
        pkg = _write_package(self.root, "my-moose")
        code, _out, err = self._plan("my-moose")
        self.assertEqual(code, 0, err)
        quote = self._assert_the_start_is_the_quote(("create", "my-moose", "--simulation", "--user-said-yes"))
        self.assertEqual(Path(quote["packageDir"]).resolve(), pkg.resolve())

    def test_a_package_of_several_wallets_is_quoted_as_one_batch_and_its_refusal_says_why(self):
        pkg = _write_package(self.root, "two-books", books=("long", "short"))
        code, out, err = self._plan(str(pkg))
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertEqual(out, "")
        [quote] = self._quotes()
        self.assertEqual(quote["packageDir"], str(pkg))
        self.assertIn("several wallets", err)
        self.assertIn("cannot be simulated on their agent yet", err)
        self.assertEqual(self._starts(), [])

    def test_a_package_of_several_wallets_starts_as_its_quote_once_the_runtime_takes_it(self):
        self.one_instance_only = False
        pkg = _write_package(self.root, "two-books", books=("long", "short"))
        code, _out, err = self._plan(str(pkg))
        self.assertEqual(code, 0, err)
        self._assert_the_start_is_the_quote(("start-plan", str(pkg), "--user-said-yes"))

    def test_a_template_of_several_wallets_with_a_fork_quotes_and_starts_that_fork(self):
        self.one_instance_only = False
        template = _write_package(self.root, "spider", books=("long", "short"), template=True)
        fork, _info = deploy._fork.fork(deploy._pkg.load(template), self.root, owner=self.OWNER, simulation=True)
        code, out, err = self._plan("spider", "--budget", "1000")
        self.assertEqual(code, 0, err)
        self.assertIn(fork.name, out)
        quote = self._assert_the_start_is_the_quote(("create", "spider", "--simulation", "--user-said-yes"))
        self.assertEqual(quote["packageDir"], str(fork))

    def test_a_template_of_several_wallets_with_no_fork_quotes_the_copy_the_start_runs(self):
        self.one_instance_only = False
        _write_package(self.root, "spider", books=("long", "short"), template=True)
        code, _out, err = self._plan("spider", "--budget", "1000")
        self.assertEqual(code, 0, err)
        quote = self._assert_the_start_is_the_quote(("create", "spider", "--simulation", "--user-said-yes"))
        self.assertEqual(Path(quote["packageDir"]).name, "topcharcoalvest-spider")
        self.assertTrue((Path(quote["packageDir"]) / "strategy.yaml").is_file())

    def test_a_one_wallet_template_with_a_fork_starts_its_plan_without_looping(self):
        template = _write_package(self.root, "hawk", template=True)
        deploy._fork.fork(deploy._pkg.load(template), self.root, owner=self.OWNER, simulation=True)
        code, _out, err = self._plan("hawk", "--budget", "1000")
        self.assertEqual(code, 0, err)
        quote = self._assert_the_start_is_the_quote(("create", "hawk", "--simulation", "--user-said-yes",
                                                     "--budget", "1000"))
        self.assertEqual(quote["strategy"], "hawk")

    def test_a_package_changed_after_its_quote_starts_nothing(self):
        pkg = _write_package(self.root, "my-moose")
        code, _out, err = self._plan(str(pkg))
        self.assertEqual(code, 0, err)
        (pkg / "main" / "runtime.yaml").write_text(RUNTIME.format(name="my-moose-main", env="W_MAIN")
                                                   .replace("default_leverage: 3", "default_leverage: 40"))
        code, _out, err = self._main("start-plan", str(pkg), "--user-said-yes")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_NO_PLAN]", err)
        self.assertEqual(self._starts(), [])

    def test_a_yes_sooner_than_the_quotes_minimum_age_starts_it_without_asking_again(self):
        """On dev a "yes" 16 s after the quote was refused E_QUOTE_TOO_FRESH and the agent asked for a
        second yes. The user did reply after the plan, so start-plan waits out the rest of the minimum
        age and sends the same start once more."""
        pkg = _write_package(self.root, "my-moose")
        self.assertEqual(self._plan(str(pkg))[0], 0)
        self.user_wrote_at = time.time()
        slept, answers = [], [{"kind": "refused", "code": "E_QUOTE_TOO_FRESH", "message":
                               "[E_QUOTE_TOO_FRESH] Nothing was started: this exact batch was quoted 16 seconds ago. "
                               "Show the user the quote, ask whether to start it, and end your turn."}]
        deploy._sleep = slept.append
        gateway = _cli.gateway_call

        def _fresh_once(method, params=None, rpc_timeout_ms=None, timeout_s=None):
            if method == BATCH and not (params or {}).get("dryRun") and answers:
                self.calls.append((method, json.loads(json.dumps(params))))
                return {**_answer("refused"), **answers.pop()}
            return gateway(method, params, rpc_timeout_ms, timeout_s)
        _cli.gateway_call = _fresh_once
        code, _out, err = self._main("start-plan", str(pkg), "--user-said-yes")
        self.assertEqual(code, 0, err)
        starts = self._starts()
        self.assertEqual(len(starts), 2)
        self.assertEqual(starts[0], starts[1])
        self.assertEqual(slept, [15])
        self.assertNotIn("end your turn", err)

    def _fresh_once(self):
        slept, answers = [], [{"kind": "refused", "code": "E_QUOTE_TOO_FRESH", "message":
                               "[E_QUOTE_TOO_FRESH] Nothing was started: this exact batch was quoted 16 seconds ago. "
                               "Show the user the quote, ask whether to start it, and end your turn."}]
        deploy._sleep = slept.append
        gateway = _cli.gateway_call

        def _gw(method, params=None, rpc_timeout_ms=None, timeout_s=None):
            if method == BATCH and not (params or {}).get("dryRun") and answers:
                self.calls.append((method, json.loads(json.dumps(params))))
                return {**_answer("refused"), **answers.pop()}
            return gateway(method, params, rpc_timeout_ms, timeout_s)
        _cli.gateway_call = _gw
        return slept

    def _call_dry_run_shown(self):
        batch = {"parentId": "simulation-11111111-2222-4333-8444-555555555555", "budgetUsd": 100,
                 "variants": [{"label": "a", "settings": {"strategy.default_leverage": 6}}]}
        code, _out, err = self._main("call", "senpi.simulations.startBatch", "--params",
                                     json.dumps({"requestId": "quote-v-2", "dryRun": True, **batch}))
        self.assertEqual(code, 0, err)
        for rec in (self.root / deploy.PLAN_RECORD_DIR).glob("call-*.json"):
            rec.write_text(json.dumps({"at": json.loads(rec.read_text())["at"] - deploy.PLAN_MIN_GAP_S - 1}))
        return {"requestId": "start-v-2", "dryRun": False, "userSaidYes": True, **batch}

    def test_a_quick_yes_to_a_call_dry_run_starts_it_without_asking_again(self):
        start = self._call_dry_run_shown()
        self.user_wrote_at = time.time()
        slept = self._fresh_once()
        code, _out, err = self._main("call", "senpi.simulations.startBatch", "--params", json.dumps(start))
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._starts()), 2)
        self.assertEqual(slept, [15])

    def test_a_too_fresh_call_start_with_no_reply_since_its_dry_run_waits_for_nothing(self):
        start = self._call_dry_run_shown()
        self.user_wrote_at = time.time() - 3600
        slept = self._fresh_once()
        code, _out, err = self._main("call", "senpi.simulations.startBatch", "--params", json.dumps(start))
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertEqual(slept, [])
        self.assertLessEqual(len(self._starts()), 1)

    def test_a_quote_too_fresh_with_no_reply_since_the_plan_is_still_refused(self):
        pkg = _write_package(self.root, "my-moose")
        self.assertEqual(self._plan(str(pkg))[0], 0)
        self.user_wrote_at = time.time() - 3600
        code, _out, err = self._main("start-plan", str(pkg), "--user-said-yes")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertEqual(self._starts(), [])

    def test_a_plan_a_later_dry_run_replaced_starts_nothing(self):
        """On dev the agent ran `plan condor` with 2 variations, then showed the user a `call` dry run of the
        same 2 variations of their running simulation; on the yes, start-plan started the plan: an
        as-designed row the user never saw. The quote shown last is the one the yes answers."""
        self.assertEqual(self._plan("condor", "--design", "d", "--trades", "t",
                                    "--variant", "a|strategy.default_leverage=6|six",
                                    "--variant", "b|strategy.default_leverage=8|eight")[0], 0)
        later = {"requestId": "quote-v-1", "parentId": "simulation-11111111-2222-4333-8444-555555555555",
                 "budgetUsd": 100, "dryRun": True,
                 "variants": [{"label": "a", "settings": {"strategy.default_leverage": 6}},
                              {"label": "b", "settings": {"strategy.default_leverage": 8}}]}
        code, _out, err = self._main("call", "senpi.simulations.startBatch", "--params", json.dumps(later))
        self.assertEqual(code, 0, err)
        self.user_wrote_at = time.time()
        code, _out, err = self._main("start-plan", "condor", "--user-said-yes")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("a later quote", err)
        self.assertIn("deploy.py call senpi.simulations.startBatch", err)
        self.assertEqual(self._starts(), [])

    def test_one_yes_starts_the_plan_once(self):
        """A second start-plan on one yes resends the same request, which the runtime answers as the batch
        already started; a re-plan in the same turn starts nothing."""
        pkg = _write_package(self.root, "my-moose")
        code, _out, err = self._plan(str(pkg))
        self.assertEqual(code, 0, err)
        self.user_wrote_at = time.time()
        code, _out, err = self._main("start-plan", str(pkg), "--user-said-yes")
        self.assertEqual(code, 0, err)
        self._main("start-plan", str(pkg), "--user-said-yes")
        self.assertEqual(len({p["requestId"] for p in self._starts()}), 1)
        code, _out, err = self._main("plan", str(pkg))
        self.assertEqual(code, 0, err)
        code, _out, err = self._main("start-plan", str(pkg), "--user-said-yes")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("end your turn", err)
        self.assertEqual(len({p["requestId"] for p in self._starts()}), 1)

    def test_a_plan_of_budget_choices_needs_the_one_they_picked(self):
        pkg = _write_package(self.root, "my-moose")
        code, _out, err = self._plan(str(pkg), "--budget-choices", "100,500")
        self.assertEqual(code, 0, err)
        code, _out, err = self._main("start-plan", str(pkg), "--user-said-yes")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("--budget", err)
        self.assertEqual(self._starts(), [])
        code, _out, err = self._main("start-plan", str(pkg), "--user-said-yes", "--budget", "100")
        self.assertEqual(code, 0, err)
        [start] = self._starts()
        self.assertEqual(start["budgetUsd"], 100)

    def test_the_after_yes_text_names_one_start_plan(self):
        pkg = _write_package(self.root, "my-moose")
        _code, _out, err = self._plan(str(pkg), *self.VARIATIONS)
        self.assertIn(f"deploy.py start-plan {pkg} --user-said-yes", err)
        self.assertNotIn("--variant-of", err)
        self.assertNotIn("deploy.py fork", err)

    def test_a_runtime_without_package_batches_cannot_quote_it(self):
        self.caps = {"simulationYesGate": True}
        pkg = _write_package(self.root, "my-moose")
        code, out, err = self._plan(str(pkg))
        self.assertEqual(code, deploy.EXIT_INTERNAL)
        self.assertEqual(out, "")
        self.assertEqual(self._quotes(), [])

    def test_a_package_batch_through_call_needs_its_quote(self):
        pkg = _write_package(self.root, "my-moose")
        body = {"requestId": "r-1", "packageDir": str(pkg), "budgetUsd": 1000, "userSaidYes": True,
                "variants": [{"label": "as-designed", "settings": {}}]}
        code, _out, err = self._main("call", BATCH, "--params", json.dumps(body))
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_NO_PLAN]", err)
        self.assertIn(f"deploy.py plan {pkg}", err)
        self.assertEqual(self.calls, [])

    def test_the_fork_per_variation_flags_are_gone(self):
        pkg = _write_package(self.root, "my-moose")
        code, _out, err = self._main("create", str(pkg), "--simulation", "--user-said-yes",
                                     "--variant-of", "simulation-11111111-2222-4333-8444-555555555555",
                                     "--batch", "b-1")
        self.assertEqual(code, 2)
        self.assertIn("unrecognized arguments", err)
        self.assertEqual(self.calls, [])


class SkillTextSaysOnePlanOneYesOneStart(unittest.TestCase):
    SKILL = " ".join((Path(__file__).resolve().parents[1] / "SKILL.md").read_text().split())

    def test_a_local_plan_starts_once_on_the_yes(self):
        self.assertIn("one plan, one yes, one `start-plan`", self.SKILL)
        self.assertIn("`deploy.py start-plan <dir> --user-said-yes`", self.SKILL)

    def test_no_start_per_variation_is_left(self):
        self.assertNotIn("--variant-of", self.SKILL)
        self.assertNotIn("--batch <id>", self.SKILL)

    def test_a_package_of_several_wallets_starts_with_start_plan_and_may_be_refused(self):
        self.assertIn("on the yes, `start-plan <id> --user-said-yes`", self.SKILL)
        self.assertIn("cannot be simulated on their agent yet", self.SKILL)


if __name__ == "__main__":
    unittest.main()
