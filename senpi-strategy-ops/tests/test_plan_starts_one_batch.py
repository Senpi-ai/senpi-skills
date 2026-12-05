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
            if method == deploy.SETTINGS_METHOD:  # a runtime without the settings list
                return {"kind": "unknown_method", "payload": None, "message": "unknown method", "code": None,
                        "rc": 0, "stderr": "", "argv": [], "elapsed": 0.1, "transport": None}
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
        return self._main("plan", ref, *extra)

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

    def test_a_package_of_several_wallets_whose_quote_times_out_says_the_cost_could_not_be_read(self):
        pkg = _write_package(self.root, "two-books", books=("long", "short"))
        orig = _cli.gateway_call

        def _gateway(method, params=None, rpc_timeout_ms=None, timeout_s=None):
            if method == BATCH and (params or {}).get("dryRun"):
                self.calls.append((method, json.loads(json.dumps(params))))
                return _answer("timeout", None, "the gateway gave up after 30s")
            return orig(method, params, rpc_timeout_ms, timeout_s)
        _cli.gateway_call = _gateway
        code, out, err = self._plan(str(pkg))
        self.assertEqual(code, deploy.EXIT_INTERNAL, err)
        self.assertEqual(out, "")
        self.assertIn("The cost could not be quoted (the gateway gave up after 30s)", err)
        self.assertNotIn("cannot be simulated", err)
        self.assertEqual(self._starts(), [])

    def test_a_package_of_several_wallets_starts_as_its_quote_once_the_runtime_takes_it(self):
        self.one_instance_only = False
        pkg = _write_package(self.root, "two-books", books=("long", "short"))
        code, _out, err = self._plan(str(pkg))
        self.assertEqual(code, 0, err)
        self._assert_the_start_is_the_quote(("start-plan", str(pkg), "--user-said-yes"))

    def _legs_answer(self, refuse=None):
        """The runtime's answer for a package of several wallets: one row a leg, `<row>:<leg>`."""
        self.one_instance_only = False
        orig = _cli.gateway_call

        def _gateway(method, params=None, rpc_timeout_ms=None, timeout_s=None):
            if method == BATCH and (params or {}).get("dryRun") and params.get("packageDir"):
                legs = [i.name for i in deploy._pkg.load(params["packageDir"]).instances]
                self.calls.append((method, json.loads(json.dumps(params))))
                rows = [{"label": f"{v['label']}:{leg}", "row": v["label"], "leg": leg,
                         "status": "would_refuse" if (v["label"], leg) == refuse else "would_start",
                         "detail": "too small for this leg" if (v["label"], leg) == refuse else None,
                         "creditsPerHour": 10} for v in params["variants"] for leg in legs]
                return _answer("ok", {"requestId": params["requestId"], "dryRun": True, "rows": rows,
                                      "creditsPerHourAfter": 10 * len(rows)})
            return orig(method, params, rpc_timeout_ms, timeout_s)
        _cli.gateway_call = _gateway

    def test_a_package_of_several_wallets_quotes_each_row_at_the_credits_of_all_its_legs(self):
        pkg = _write_package(self.root, "two-books", books=("long", "short"))
        self._legs_answer()
        code, out, err = self._plan(str(pkg), "--budget", "200", *self.VARIATIONS)
        self.assertEqual(code, 0, err)
        self.assertNotIn("several wallets", err)
        self.assertIn("$200 · 20 credits an hour", out)
        self.assertIn("It has 2 books (long, short), so each version below starts 2 simulations.", out)
        self.assertIn("All 3 versions × 2 books = 6 simulations: 60 credits an hour", out)
        self._assert_the_start_is_the_quote(("start-plan", str(pkg), "--user-said-yes"))

    def test_a_row_with_a_leg_the_quote_would_refuse_is_named_and_nothing_starts(self):
        pkg = _write_package(self.root, "two-books", books=("long", "short"))
        self._legs_answer(refuse=("6pct-stop", "short"))
        code, _out, err = self._plan(str(pkg), "--budget", "200", *self.VARIATIONS)
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("6pct-stop: short: too small for this leg", err)
        self.assertEqual(self._starts(), [])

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
        code, _out, err = self._main("start-plan", "condor", "--user-said-yes")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("a later quote", err)
        self.assertIn("deploy.py call senpi.simulations.startBatch", err)
        self.assertEqual(self._starts(), [])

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
