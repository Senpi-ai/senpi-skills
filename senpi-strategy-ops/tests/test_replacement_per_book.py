#!/usr/bin/env python3
"""A change to a running simulation is one quote, one yes and a clean swap, also for both books at once.

On dev "bump my lion 7x simulation, both books, down to 4x" was quoted as two plans run at the same moment
(one per book), so the check for one plan per request saw neither. The re-quote after the yes took both
books with the long's id as the one --replaces, so the yes started two long books (one labelled short) and
the short kept trading at 7x. That start timed out first, and the long it replaced kept running once the
new ones ran: the stop lived only in a start-plan that saw them run. After the agent edited a package,
plan answered "this exact plan is on record" while the start answered that the package had changed.

    python3 -m pytest senpi-strategy-ops/tests/test_replacement_per_book.py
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
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import _cli      # noqa: E402
import _fetch    # noqa: E402
import close     # noqa: E402
import deploy    # noqa: E402

BATCH = "senpi.simulations.startBatch"
STATUS = "senpi.simulations.batchStatus"
LONG = "simulation-6a1b47e5-4fac-418f-ad32-81ba8165b329"
SHORT = "simulation-db3d3f0b-ef07-47fe-a2cf-fb1d728b8ba7"
OLD = "simulation-aaaaaaaa-1111-4222-8333-444444444444"
CHAT = "agent:main:dashboard:chat-1"
REF = "kshaped"   # a catalog id with no package on this box, as lion was on the dev box
TO_4X_LONG = ("--variant", "Lev-4x:long|scanner.inputs.maxLeverage=4|long book down to 4x leverage")
TO_4X_SHORT = ("--variant", "Lev-4x:short|scanner.inputs.maxLeverage=4|short book down to 4x leverage")
DESIGN = ("--design", "lion, long the winners and short the laggards", "--trades", "every few hours")


def _answer(kind, payload=None, message=None):
    return {"kind": kind, "payload": payload, "message": message, "code": None, "rc": 0, "stderr": "",
            "argv": [], "elapsed": 0.1, "transport": None}


def _sim(sid, label, budget, name="lion", catalog=REF):
    """A running simulation; `catalog` is the catalog id it runs unchanged, as the runtime records it at start."""
    sim = {"strategyId": sid, "strategyName": name, "status": "ACTIVE", "simulation": True,
           "initialBudget": budget, "identity": {"group": {"name": name}, "variant": {"label": label}}}
    if catalog:
        sim["strategyMetadata"] = {"source": {"catalogId": catalog, "catalogVersion": "1.0.0", "modified": False}}
    return sim


def _catalog_json(host, path, accept, timeout):
    """strategies/catalog.json on raw lists REF: the leverage check reads its cap from there."""
    if path.endswith("/strategies/catalog.json"):
        return 200, json.dumps({"skills": [{"id": REF, "version": "1.0.0", "leverage_max": 7,
                                            "assets": ["BTC", "ETH"]}]}).encode(), {}
    raise OSError("no network in tests")


class Rig(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.root = Path(tmp)
        for p in (mock.patch.dict(os.environ, {"SENPI_STRATEGIES_DIR": tmp, _cli.CHAT_SESSION_ENV: CHAT}),
                  mock.patch.object(deploy, "_sleep", lambda s: None),
                  mock.patch.object(deploy, "_open_simulations", lambda: []),
                  mock.patch.object(_cli, "gateway_call", self._gateway),
                  mock.patch.object(_cli, "run_cli", lambda args, timeout=60: (0, "openclaw 10.10", "")),
                  mock.patch.object(_fetch, "_get", _catalog_json),
                  mock.patch.object(deploy, "MCPClient", self._mcp()),
                  mock.patch.object(close, "MCPClient", self._mcp())):
            p.start()
            self.addCleanup(p.stop)
        self.sims = [_sim(LONG, "Lev-7x:long", 600), _sim(SHORT, "Lev-7x:short", 400)]
        self.events = []
        self.start_kind = "ok"
        self.phase = "live"
        self.during_quote = None

    def _mcp(self):
        outer = self

        class _FakeMCP:
            def list_tools(self, timeout=12):
                return ["strategy_list", "strategy_close", "strategy_create_simulation_strategy"]

            def mcp_call(self, name, timeout=None, **kw):
                outer.events.append((name, kw))
                if name == "strategy_list":
                    return {"data": {"strategies": outer.sims if kw.get("simulation") else [],
                                     "simulation_routing": bool(kw.get("simulation"))}}
                if name == "strategy_get":
                    return {"success": True, "data": {"strategy": {"strategyId": kw.get("strategy_id")}}}
                if name == "market_list_instruments":
                    return {"data": {"truncated": False, "instruments": [
                        {"name": c, "max_leverage": 50} for c in ("BTC", "ETH")]}}
                if name == "strategy_close":
                    outer.sims = [s for s in outer.sims if s["strategyId"] != kw.get("strategyId")]
                    return {"success": True}
                raise AssertionError(f"unexpected mcp_call {name}")
        return _FakeMCP

    def _gateway(self, method, params=None, rpc_timeout_ms=None, timeout_s=None):
        params = json.loads(json.dumps(params or {}))
        self.events.append((method, params))
        if method == BATCH and params.get("dryRun"):
            if self.during_quote:
                hook, self.during_quote = self.during_quote, None
                hook()
            return _answer("ok", {"requestId": params["requestId"], "dryRun": True, "rows": [
                {"label": v["label"], "status": "would_start", "creditsPerHour": 10} for v in params["variants"]],
                "creditsPerHourAfter": 60 + 10 * len(params["variants"])})
        if method == BATCH:
            if self.start_kind != "ok":
                return _answer(self.start_kind, None, "gateway timeout after 30000ms")
            return _answer("ok", {"requestId": params["requestId"], "dryRun": False, "rows": [
                {"label": v["label"], "status": "starting"} for v in params["variants"]]})
        if method == STATUS:
            starts = [p for m, p in self.events if m == BATCH and not p.get("dryRun")
                      and p["requestId"] == params["requestId"]]
            labels = [v["label"] for v in starts[-1]["variants"]] if starts else ["row"]
            return _answer("ok", {"requestId": params["requestId"], "rows": [
                {"label": label, "status": "started", "phase": self.phase,
                 "simulationId": f"simulation-new-{params['requestId']}-{n}"} for n, label in enumerate(labels)]})
        if method == deploy.SETTINGS_METHOD:
            return _answer("unknown_method", None, "unknown method")
        if method == "senpi.listRuntimes":
            return _answer("ok", {"runtimes": []})
        if method == "sessions.list":
            return _answer("ok", {"sessions": [{"lastInteractionAt": time.time() * 1000}]})
        raise AssertionError(f"unexpected gateway call {method} {params}")

    def _main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                deploy._main(["deploy.py", *argv])
                code = 0
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def _quotes(self):
        return [p for m, p in self.events if m == BATCH and p.get("dryRun")]

    def _starts(self):
        return [p for m, p in self.events if m == BATCH and not p.get("dryRun")]

    def _closes(self):
        return [kw.get("strategyId") for name, kw in self.events if name == "strategy_close"]

    def _running(self):
        return [s["strategyId"] for s in self.sims]


class BothBooksAreOneQuote(Rig):
    def _both(self, *extra):
        return self._main("plan", REF, *DESIGN, "--replaces", LONG, *TO_4X_LONG,
                          "--replaces", SHORT, *TO_4X_SHORT, *extra)

    def test_each_book_is_quoted_from_its_own_simulation_at_its_own_budget(self):
        code, out, err = self._both()
        self.assertEqual(code, 0, err)
        by_parent = {q["parentId"]: q for q in self._quotes()}
        self.assertEqual(set(by_parent), {LONG, SHORT})
        self.assertEqual(by_parent[LONG]["variants"], [{"label": "Lev-7x:long", "budgetUsd": 600,
                                                        "settings": {"scanner.inputs.maxLeverage": 4}}])
        self.assertEqual(by_parent[SHORT]["variants"], [{"label": "Lev-7x:short", "budgetUsd": 400,
                                                         "settings": {"scanner.inputs.maxLeverage": 4}}])
        self.assertIn("$600", out)
        self.assertIn("$400", out)
        self.assertIn("Replaces lion (Lev-7x:long) and lion (Lev-7x:short): each stops only once its "
                      "replacement is running.", out)

    def test_one_yes_starts_each_book_from_its_own_simulation_and_stops_both_old_ones(self):
        self._both()
        quotes = {q["parentId"]: q["variants"] for q in self._quotes()}
        code, out, err = self._main("start-plan", REF, "--user-said-yes")
        self.assertEqual(code, 0, err)
        self.assertEqual({s["parentId"]: s["variants"] for s in self._starts()}, quotes)
        self.assertEqual(sorted(self._closes()), sorted([LONG, SHORT]))
        self.assertEqual(self._running(), [])

    def test_each_books_leverage_is_checked_by_the_simulation_it_starts_from(self):
        self.sims[1]["strategyMetadata"]["source"]["modified"] = True
        code, out, err = self._both()
        self.assertEqual(code, deploy.EXIT_CODES["refused"], out)
        self.assertIn(f"{SHORT} does not run a catalog strategy's code unchanged", err)
        self.assertEqual(self._quotes(), [])

    def test_a_replaces_for_some_books_but_not_all_is_refused(self):
        code, _out, err = self._main("plan", REF, *DESIGN, "--replaces", LONG, "--replaces", SHORT,
                                     *TO_4X_LONG, *TO_4X_SHORT,
                                     "--variant", "Lev-3x:long|scanner.inputs.maxLeverage=3|3x")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("one --replaces per --variant", err)
        self.assertEqual(self._quotes(), [])

    def test_both_books_with_one_books_replaces_is_refused(self):
        code, out, err = self._main("plan", REF, "--new-request", *DESIGN, "--replaces", LONG,
                                    *TO_4X_LONG, *TO_4X_SHORT)
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertEqual(out, "")
        self.assertIn("one --replaces per --variant", err)
        self.assertEqual(self._quotes(), [])

    def test_a_re_quote_of_both_books_never_keeps_one_books_id_for_both(self):
        self._main("plan", REF, "--replaces", LONG, *TO_4X_LONG)
        code, out, err = self._main("plan", REF, *DESIGN, *TO_4X_LONG, *TO_4X_SHORT)
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertEqual(out, "")
        self.assertIn(f"re-run it with --replaces {LONG}", err)
        self.assertIn("one --replaces per --variant", err)
        code, out, err = self._main("plan", REF, "--new-request", *DESIGN, *TO_4X_LONG, *TO_4X_SHORT)
        self.assertEqual(code, 0, err)
        self.assertNotIn("Replaces", out)
        self.assertEqual([q.get("parentId") for q in self._quotes()], [LONG, None])

    def test_a_second_plan_of_the_same_strategy_while_one_is_being_quoted_is_refused(self):
        second = {}

        def _second_plan_now():
            second["result"] = self._main("plan", REF, "--replaces", SHORT, *TO_4X_SHORT)
        self.during_quote = _second_plan_now
        code, _out, err = self._main("plan", REF, "--replaces", LONG, *TO_4X_LONG)
        self.assertEqual(code, 0, err)
        code2, out2, err2 = second["result"]
        self.assertEqual(code2, deploy.EXIT_CODES["refused"], out2 + err2)
        self.assertIn("[E_ONE_PLAN]", err2)
        self.assertEqual(out2, "")
        self.assertEqual([q["parentId"] for q in self._quotes()], [LONG])


class TwoReplacementsInOneChat(Rig):
    def test_a_second_replacement_is_told_to_join_the_first_and_then_both_are_one_plan(self):
        self._main("plan", REF, "--replaces", LONG, *TO_4X_LONG)
        code, _out, err = self._main("plan", REF, "--replaces", SHORT, *TO_4X_SHORT)
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_ONE_PLAN]", err)
        self.assertIn("each replacement with its own --replaces in the same order", err)
        code, _out, err = self._main("plan", REF, *DESIGN, "--replaces", LONG, *TO_4X_LONG,
                                     "--replaces", SHORT, *TO_4X_SHORT)
        self.assertEqual(code, 0, err)
        self.assertEqual([q["parentId"] for q in self._quotes()], [LONG, LONG, SHORT])


class TheOldOneStopsOnceItsReplacementRuns(Rig):
    def _plan(self):
        code, _out, err = self._main("plan", REF, "--replaces", LONG, *TO_4X_LONG)
        self.assertEqual(code, 0, err)

    def test_a_start_that_timed_out_stops_the_old_one_when_batch_wait_sees_the_new_one_run(self):
        self._plan()
        self.start_kind = "timeout"
        code, out, err = self._main("start-plan", REF, "--user-said-yes")
        self.assertNotEqual(code, 0)
        self.assertEqual(self._closes(), [])
        rid = self._starts()[0]["requestId"]
        self.assertIn(f"deploy.py batch-wait {rid}", out + err)
        self.events.clear()
        code, out, err = self._main("batch-wait", rid)
        self.assertEqual(code, 0, err)
        self.assertEqual(self._closes(), [LONG])
        self.assertIn("lion (Lev-7x:long) stops now", out)
        self.assertNotIn(LONG, self._running())
        self.events.clear()
        code, _out, err = self._main("batch-wait", rid)
        self.assertEqual(code, 0, err)
        self.assertEqual(self._closes(), [])

    def test_a_batch_still_starting_stops_nothing(self):
        self._plan()
        self.start_kind = "timeout"
        self._main("start-plan", REF, "--user-said-yes")
        rid = self._starts()[0]["requestId"]
        self.phase = "validating"
        clock = [0.0]
        orig_time = deploy.time
        self.addCleanup(lambda: setattr(deploy, "time", orig_time))
        deploy.time = types.SimpleNamespace(time=orig_time.time, monotonic=lambda: clock[0])
        deploy._sleep = lambda s: clock.__setitem__(0, clock[0] + s + 50)
        code, _out, _err = self._main("batch-wait", rid)
        self.assertEqual(code, deploy.EXIT_PENDING)
        self.assertEqual(self._closes(), [])


PACKAGE = """id: my-lion
version: "1.0.0"
instances:
  - name: main
    runtime: main/runtime.yaml
    wallet_env: W_MAIN
    funding_share: 1
"""
RUNTIME = """name: my-lion-main
strategy:
  wallet: "${{W_MAIN}}"
  default_leverage: {lev}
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


class AnEditedPackageIsQuotedAgain(Rig):
    def setUp(self):
        super().setUp()
        self.sims = [_sim(OLD, "my-lion", 500, name="my-lion", catalog=None)]
        pkg = self.root / "my-lion"
        (pkg / "main" / "scanners").mkdir(parents=True)
        (pkg / "strategy.yaml").write_text(PACKAGE)
        (pkg / "main" / "runtime.yaml").write_text(RUNTIME.format(lev=5))
        (pkg / "main" / "scanners" / "scan.py").write_text("def scan(inputs, ctx):\n    return []\n")
        self.pkg = pkg
        for p in (mock.patch.object(deploy, "_deploy_capabilities", lambda as_json=False: (
                      "ok", {"simulationYesGate": True, "simulationBatchPackageDir": True})),
                  mock.patch.object(deploy, "_username", lambda: "TopCharcoalVest")):
            p.start()
            self.addCleanup(p.stop)

    def _plan(self):
        return self._main("plan", str(self.pkg), "--replaces", OLD)

    def test_the_same_package_again_is_still_on_record(self):
        self.assertEqual(self._plan()[0], 0)
        code, _out, err = self._plan()
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_PLAN_ON_RECORD]", err)

    def test_an_edit_after_the_quote_is_quoted_again_and_its_yes_replaces_the_old_one(self):
        code, _out, err = self._plan()
        self.assertEqual(code, 0, err)
        (self.pkg / "main" / "runtime.yaml").write_text(RUNTIME.format(lev=2))
        code, out, err = self._plan()
        self.assertEqual(code, 0, err)
        self.assertNotIn("[E_PLAN_ON_RECORD]", err)
        self.assertIn("Replaces my-lion (my-lion)", out)
        self.assertEqual(len(self._quotes()), 2)
        code, _out, err = self._main("start-plan", str(self.pkg), "--user-said-yes")
        self.assertEqual(code, 0, err)
        [start] = self._starts()
        self.assertEqual(start["packageDir"], str(self.pkg))
        self.assertEqual(self._closes(), [OLD])


if __name__ == "__main__":
    unittest.main()
