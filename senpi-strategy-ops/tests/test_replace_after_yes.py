#!/usr/bin/env python3
"""A replacement stops the old simulation only once the new one runs, after the user's yes to its quote.
On dev an agent closed the running simulation in the same turn as the request, before any quote: the stop
was a separate `close.py` call that needs no plan. `plan --replaces` puts the stop inside the start.

    python3 -m pytest senpi-strategy-ops/tests/test_replace_after_yes.py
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

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import _cli      # noqa: E402
import close     # noqa: E402
import deploy    # noqa: E402

BATCH = "senpi.simulations.startBatch"
STATUS = "senpi.simulations.batchStatus"
OLD = "simulation-aaaaaaaa-1111-4222-8333-444444444444"
OLD_WALLET = "0x00000000000000001796068386251a4d6a472478"
REPLACE_LINE = "Replaces barracuda (Aggressive-10x): it stops only once this one is running."


def _answer(kind, payload=None, message=None):
    return {"kind": kind, "payload": payload, "message": message, "code": None, "rc": 0, "stderr": "",
            "argv": [], "elapsed": 0.1, "transport": None}


def _sim(sid=OLD, status="ACTIVE", label="Aggressive-10x"):
    return {"strategyId": sid, "strategyName": "barracuda", "status": status, "simulation": True,
            "strategyWalletAddress": OLD_WALLET, "identity": {"group": {"name": "barracuda"},
                                                              "variant": {"label": label}}}


class Rig(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.root = Path(tmp)
        old = os.environ.get("SENPI_STRATEGIES_DIR")
        os.environ["SENPI_STRATEGIES_DIR"] = tmp
        self.addCleanup(lambda: os.environ.__setitem__("SENPI_STRATEGIES_DIR", old) if old is not None
                        else os.environ.pop("SENPI_STRATEGIES_DIR", None))
        self.events, self.sims = [], [_sim()]
        self.phase = "live"
        self.rows = None
        self.start_answer = None
        self.close_fails = False
        saved = [(deploy, "MCPClient"), (close, "MCPClient"), (_cli, "gateway_call"), (_cli, "run_cli"),
                 (deploy, "_sleep")]
        orig = [(m, n, getattr(m, n)) for m, n in saved]
        self.addCleanup(lambda: [setattr(m, n, f) for m, n, f in orig])
        deploy._sleep = lambda s: None
        _cli.run_cli = lambda args, timeout=60: (0, "openclaw 10.10", "")
        outer = self

        class _FakeMCP:
            def list_tools(self, timeout=12):
                return ["strategy_list", "strategy_close", "strategy_create_simulation_strategy"]

            def mcp_call(self, name, timeout=None, **kw):
                outer.events.append((name, kw))
                if name == "strategy_list":
                    rows = outer.sims if kw.get("simulation") else []
                    return {"data": {"strategies": rows, "simulation_routing": bool(kw.get("simulation"))}}
                if name == "strategy_get":
                    return {"success": True, "data": {"strategy": {"strategyId": kw.get("strategy_id")}}}
                if name == "strategy_close":
                    if outer.close_fails:
                        raise close.MCPError("strategy_close: upstream timeout")
                    return {"success": True}
                raise AssertionError(f"unexpected mcp_call {name}")
        deploy.MCPClient = close.MCPClient = _FakeMCP

        def _gateway(method, params=None, rpc_timeout_ms=None, timeout_s=None):
            params = dict(params or {})
            self.events.append((method, params))
            if method == BATCH and params.get("dryRun"):
                return _answer("ok", {"requestId": params["requestId"], "dryRun": True, "rows": [
                    {"label": v["label"], "status": "would_start", "creditsPerHour": 20}
                    for v in params["variants"]], "creditsPerHourAfter": 20 * len(params["variants"])})
            if method == BATCH:
                return self.start_answer or _answer("ok", {"requestId": params["requestId"], "dryRun": False,
                                                           "rows": [{"label": v["label"], "status": "starting"}
                                                                    for v in params["variants"]]})
            if method == STATUS:
                rows = self.rows or [("Aggressive-5x", self.phase)]
                return _answer("ok", {"requestId": params["requestId"], "rows": [
                    {"label": label, "status": "started", "phase": phase, "simulationId": "simulation-new"}
                    for label, phase in rows]})
            if method == "senpi.listRuntimes":
                return _answer("ok", {"runtimes": []})
            if method == "sessions.list":
                return _answer("ok", {"sessions": [{"lastInteractionAt": time.time() * 1000}]})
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

    def _plan(self, *extra):
        code, out, err = self._main("plan", "barracuda", "--variant", "Aggressive-5x|leverage=5|5x leverage",
                                    "--budget", "500", "--replaces", OLD, *extra)
        if code == 0:
            for rec in (self.root / deploy.PLAN_RECORD_DIR).glob("*.json"):
                data = json.loads(rec.read_text())
                data["at"] -= 16
                rec.write_text(json.dumps(data))
        return code, out, err

    def _plan_two(self):
        code, _out, err = self._main("plan", "barracuda", "--design", "d", "--trades", "t", "--budget", "500",
                                     "--variant", "Aggressive-5x|leverage=5|5x", "--variant", "Aggressive-3x|leverage=3|3x",
                                     "--replaces", OLD)
        self.assertEqual(code, 0, err)

    def _start(self):
        return self._main("start-plan", "barracuda", "--budget", "500", "--user-said-yes")

    def _names(self):
        return [e[0] for e in self.events]

    def _closes(self):
        return [kw.get("strategyId") for name, kw in self.events if name == "strategy_close"]


class PlanRecordsTheReplacement(Rig):
    def test_the_plan_records_it_and_its_quote_says_the_old_one_stops_only_once_this_one_runs(self):
        code, out, err = self._plan()
        self.assertEqual(code, 0, err)
        self.assertIn(REPLACE_LINE, out)
        self.assertEqual(out.strip().splitlines()[-1], "Start it?")
        rec = json.loads((self.root / deploy.PLAN_RECORD_DIR / "barracuda.json").read_text())
        self.assertEqual(rec["replaces"]["id"], OLD)
        self.assertEqual([len(b["variants"]) for b in rec["batches"]], [1])
        self.assertEqual(self._closes(), [])

    def test_a_simulation_that_is_not_running_is_refused(self):
        self.sims = [_sim(status="CLOSED")]
        code, _out, err = self._plan()
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn(f"{OLD} is not running", err)
        self.assertFalse((self.root / deploy.PLAN_RECORD_DIR / "barracuda.json").exists())

    def test_a_simulation_that_is_not_the_users_is_refused(self):
        self.sims = [_sim(sid="simulation-bbbbbbbb-1111-4222-8333-444444444444")]
        code, _out, err = self._plan()
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn(f"{OLD} is not one of your simulations", err)
        self.assertNotIn(BATCH, self._names())


class StartPlanStopsTheOldOneAfterTheNewOneRuns(Rig):
    def test_the_close_follows_the_start_and_the_wait(self):
        self._plan()
        self.events.clear()
        code, out, err = self._start()
        self.assertEqual(code, 0, err)
        names = self._names()
        self.assertLess(names.index(BATCH), names.index(STATUS))
        self.assertLess(names.index(STATUS), names.index("strategy_close"))
        self.assertEqual(self._closes(), [OLD])
        self.assertIn("Aggressive-5x: live (simulation-new)", out)
        self.assertIn("closing", out)

    def test_a_refused_start_stops_nothing(self):
        self._plan()
        self.start_answer = _answer("refused", None, "[E_NO_QUOTE] Nothing was started.")
        code, out, err = self._start()
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertEqual(self._closes(), [])
        self.assertIn("Nothing was stopped: barracuda (Aggressive-10x) is still running", out + err)

    def test_a_start_still_validating_when_the_wait_ends_stops_nothing_and_says_so(self):
        self._plan()
        self.phase = "validating"
        clock = [0.0]
        orig_time = deploy.time
        self.addCleanup(lambda: setattr(deploy, "time", orig_time))
        deploy.time = types.SimpleNamespace(time=orig_time.time, monotonic=lambda: clock[0])
        deploy._sleep = lambda s: clock.__setitem__(0, clock[0] + s + 50)
        code, out, err = self._start()
        self.assertEqual(code, deploy.EXIT_PENDING)
        self.assertEqual(self._closes(), [])
        self.assertIn("Nothing was stopped: barracuda (Aggressive-10x) is still running", out + err)
        self.assertIn("deploy.py start-plan barracuda --budget 500 --user-said-yes", out + err)

    def test_the_start_waits_on_every_new_row_before_it_stops_the_old_one(self):
        self._plan_two()
        self.rows = [("Aggressive-5x", "live"), ("Aggressive-3x", "deploying")]
        clock = [0.0]
        orig_time = deploy.time
        self.addCleanup(lambda: setattr(deploy, "time", orig_time))
        deploy.time = types.SimpleNamespace(time=orig_time.time, monotonic=lambda: clock[0])
        deploy._sleep = lambda s: clock.__setitem__(0, clock[0] + s + 50)
        code, out, err = self._start()
        self.assertEqual(code, deploy.EXIT_PENDING)
        self.assertEqual(self._closes(), [])
        self.assertIn("Nothing was stopped", out + err)

    def test_a_rerun_after_a_pending_start_waits_on_that_batch_then_stops_the_old_one(self):
        self._plan()
        self.phase = "validating"
        clock = [0.0]
        orig_time = deploy.time
        self.addCleanup(lambda: setattr(deploy, "time", orig_time))
        deploy.time = types.SimpleNamespace(time=orig_time.time, monotonic=lambda: clock[0])
        deploy._sleep = lambda s: clock.__setitem__(0, clock[0] + s + 50)
        self.assertEqual(self._start()[0], deploy.EXIT_PENDING)
        [first] = [p["requestId"] for m, p in self.events if m == BATCH and not p.get("dryRun")]
        self.phase = "live"
        self.start_answer = _answer("refused", None, "[E_QUOTE_SPENT] This quote already started a batch.")
        self.events.clear()
        code, out, err = self._start()
        self.assertEqual(code, 0, err)
        self.assertEqual([p["requestId"] for m, p in self.events if m == STATUS][-1], first)
        self.assertEqual(self._closes(), [OLD])
        self.assertIn("closing", out)
        rec = json.loads((self.root / deploy.PLAN_RECORD_DIR / "barracuda.json").read_text())
        self.assertNotIn("replaces", rec)

    def test_a_failed_close_says_both_run_and_gives_the_retry(self):
        self._plan()
        self.close_fails = True
        code, out, err = self._start()
        self.assertEqual(self._closes(), [OLD])
        text = out + err
        self.assertEqual(code, deploy.REPLACED_STILL_RUNNING)
        self.assertNotEqual(code, deploy.BATCH_NOT_STARTED)
        self.assertIn("The new simulation is running, and barracuda (Aggressive-10x) is still running", text)
        self.assertIn(f"close.py --strategy-id {OLD} --simulation", text)


class ALocalPackageReplacement(Rig):
    def test_a_local_test_plan_cannot_replace(self):
        pkg = self.root / "my-barracuda"
        pkg.mkdir()
        (pkg / "strategy.yaml").write_text("id: my-barracuda\nname: my-barracuda\n")
        code, _out, err = self._main("plan", str(pkg), "--budget", "500", "--replaces", OLD, "--design", "d",
                                     "--trades", "t", "--variant", "a|x=1|a", "--variant", "b|x=2|b")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("a replacement is one simulation", err)
        self.assertNotIn(BATCH, self._names())
        self.assertEqual(self._closes(), [])


class PlainStopsAreUnchanged(Rig):
    def test_close_by_id_needs_no_plan(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as e:
            close.main(["close.py", "--strategy-id", OLD, "--simulation"])
        self.assertEqual(e.exception.code, 0)
        self.assertEqual(self._closes(), [OLD])


class SkillText(unittest.TestCase):
    SKILL = " ".join((Path(__file__).resolve().parents[1] / "SKILL.md").read_text().split())

    def test_a_replacement_is_one_plan_and_one_start(self):
        self.assertIn("`plan … --replaces simulation-<id>`", self.SKILL)
        self.assertIn("never `close.py` X yourself, before or after", self.SKILL)


if __name__ == "__main__":
    unittest.main()
