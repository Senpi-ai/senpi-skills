#!/usr/bin/env python3
"""Hermetic unit tests for `close.py`'s teardown primitive.

No MCP, no openclaw, no network — every input is a plain dict/stub. Run:
    python3 senpi-strategy-ops/tests/test_close.py

Rescued from `test_deploy_gates.py`, which was deleted when `deploy.py` became a thin wrapper over
`openclaw senpi deploy`: the gates it covered moved into the runtime verb, but THIS class never
tested a deploy gate — it tests `close.py::close_one`, which is untouched by that rewrite and is
still the only sanctioned teardown path. Deleting it with its old home would have left the money
path it guards with no coverage at all. (Same move as `18a72d34`, which kept the deleted suite's
`has_dsl` branch coverage by relocating it into `test_pkg.py`.)
"""
# Copyright 2026 Senpi (https://senpi.ai) — Apache-2.0
import contextlib
import io
import json
import os
import shlex
import shutil
import sys
import tempfile
import types
import time
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import _cli    # noqa: E402
import close   # noqa: E402
import _journal  # noqa: E402


def _gw(kind, payload=None, message=None):
    """A `_cli.gateway_call` result, as the real classifier returns it."""
    return {"kind": kind, "payload": payload, "message": message, "code": None, "rc": 0, "stderr": "",
            "argv": [], "elapsed": 0.1, "transport": None}


class CloseRuntimeDeleteConfirm(unittest.TestCase):
    """close_one must judge runtime-delete success by `senpi.listRuntimes` (reliable), NOT the
    delete's answer — which is an error both on a flaky gateway hiccup AND when the runtime is already
    gone (not found). Trusting it broke idempotent re-runs and false-aborted the money-critical
    strategy_close."""

    def setUp(self):
        self._orig = (_cli.gateway_call, _cli.list_runtimes_or_none, close.MCPClient)
        self.deletes = []          # every `senpi.deleteRuntime` call: (params, rpc ms, wall s)
        self.closed = []           # every strategy_close strategyId

        def fake_gateway(method, params=None, rpc_timeout_ms=None, timeout_s=None):
            assert method == "senpi.deleteRuntime", method
            self.deletes.append((params, rpc_timeout_ms, timeout_s))
            return _gw("error", message="No running runtime found for id pkg-main")
        _cli.gateway_call = fake_gateway
        outer = self

        class _FakeMCP:
            def mcp_call(self, name, timeout=None, **kw):
                if name == "strategy_close":
                    outer.closed.append(kw.get("strategyId"))
                return {"success": True}
        close.MCPClient = _FakeMCP

    def tearDown(self):
        _cli.gateway_call, _cli.list_runtimes_or_none, close.MCPClient = self._orig

    _STRAT = {"strategyId": "s1", "strategyWalletAddress": "0xabc", "status": "ACTIVE"}
    _RUNTIMES = [{"name": "pkg-main", "wallet": "0xabc"}]

    def test_gone_after_delete_is_success_and_triggers_close(self):
        # delete returns non-zero (banner noise), but the inventory reads cleanly and the runtime is gone
        _cli.list_runtimes_or_none = lambda why=None: []
        rec = close.close_one("main", self._STRAT, self._RUNTIMES, False, lambda m: None)
        self.assertEqual(rec["status"], "closing")   # NOT 'failed' despite rc=1
        self.assertEqual(self.closed, ["s1"])         # money-critical close DID fire
        self.assertEqual(len(self.deletes), 1)        # gone on first try → no retry

    def test_the_delete_is_a_direct_gateway_call_by_id_with_its_own_budget(self):
        _cli.list_runtimes_or_none = lambda why=None: []
        close.close_one("main", self._STRAT, self._RUNTIMES, False, lambda m: None)
        # `{id}` only: the handler ignores `address` when `id` is given. 90 s RPC / 100 s wall —
        # a DSL teardown with open positions makes MCP calls.
        self.assertEqual(self.deletes, [({"id": "pkg-main"}, 90000, 100)])

    def test_still_present_after_retry_fails_without_closing(self):
        # runtime never leaves `runtime list` → genuine failure: report it, do NOT strategy_close
        _cli.list_runtimes_or_none = lambda why=None: [{"name": "pkg-main", "wallet": "0xabc"}]
        rec = close.close_one("main", self._STRAT, self._RUNTIMES, False, lambda m: None)
        self.assertEqual(rec["status"], "failed")
        self.assertEqual(self.closed, [])             # never close while the runtime can re-enter
        self.assertEqual(len(self.deletes), 2)        # one retry before giving up
        self.assertNotIn("No running runtime", rec.get("error", ""))  # clean message, not the raw answer
        self.assertIn("senpi.deleteRuntime", rec["error"])      # names the direct call to retry with
        self.assertIn("strategy_close was NOT sent", rec["error"])

    def test_unreadable_inventory_fails_closed(self):
        # THE money-path guard: `runtime list` unreadable (None) must NOT read as 'gone' → no strategy_close
        _cli.list_runtimes_or_none = lambda why=None: None
        rec = close.close_one("main", self._STRAT, self._RUNTIMES, False, lambda m: None)
        self.assertEqual(rec["status"], "failed")
        self.assertEqual(self.closed, [])             # unreadable inventory ⇒ never flatten a maybe-live strategy
        self.assertEqual(len(self.deletes), 2)

    _SIM = {"strategyId": "simulation-0f31c14a-82e2-41a0-8cd9-246d4611b608",
            "strategyWalletAddress": "0x00000000000000001797993738220142c7a70f90", "status": "ACTIVE"}

    def _sim_steps(self, strat, delete=lambda: _gw("ok", payload={"ok": True}), refuse=None, stays=False):
        """Close one simulation whose runtime runs; the calls it made, in order, and its record."""
        steps = []

        def gateway(method, params=None, rpc_timeout_ms=None, timeout_s=None):
            steps.append((method, params))
            return delete()

        class Mcp:
            def mcp_call(self, name, timeout=None, **kw):
                steps.append((name, kw))
                if refuse:
                    raise refuse
                return {"success": True}
        _cli.gateway_call, close.MCPClient = gateway, Mcp
        runtimes = [{"name": "pkg-main-simulation", "wallet": strat["strategyWalletAddress"]}]
        _cli.list_runtimes_or_none = lambda why=None: runtimes if stays else []
        try:
            rec = close.close_one("main", strat, runtimes, False, lambda m: None)
        except KeyboardInterrupt:
            rec = None
        return steps, rec

    _SIM_CLOSE = ("strategy_close", {"strategyId": _SIM["strategyId"]})
    _SIM_DELETE = ("senpi.deleteRuntime", {"id": "pkg-main-simulation", "refuseOpenSimulation": True})

    def test_a_simulation_is_closed_before_its_runtime_is_deleted(self):
        steps, rec = self._sim_steps(self._SIM)
        self.assertEqual(steps, [self._SIM_CLOSE, self._SIM_DELETE])
        self.assertEqual((rec["status"], rec["runtime"]), ("closing", "stopped"))

    def test_a_run_cut_short_at_the_delete_has_already_closed_the_simulation(self):
        def cut():
            raise KeyboardInterrupt
        steps, _ = self._sim_steps(self._SIM, delete=cut)
        self.assertEqual(steps[0], self._SIM_CLOSE)

    def test_a_refused_simulation_close_leaves_its_runtime_running(self):
        steps, rec = self._sim_steps(self._SIM, refuse=close.MCPError("simulation service unavailable"))
        self.assertEqual(steps, [self._SIM_CLOSE])
        self.assertEqual(rec["status"], "failed")
        self.assertIn("simulation service unavailable", rec["error"])

    def test_a_simulation_whose_runtime_delete_fails_is_still_closing(self):
        steps, rec = self._sim_steps(self._SIM, delete=lambda: _gw("error", message="CONFLICT"), stays=True)
        self.assertEqual(steps, [self._SIM_CLOSE, self._SIM_DELETE])
        self.assertEqual((rec["status"], rec["runtime"]), ("closing", "left to the lifecycle reaper"))

    def test_a_simulation_delete_killed_for_memory_stops_and_says_it_is_closing(self):
        killed = lambda: dict(_gw("unreadable", message=_cli.killed_note(-9)), rc=-9)
        _, rec = self._sim_steps(self._SIM, delete=killed, stays=True)
        self.assertEqual((rec["status"], rec["oom"]), ("closing", True))
        self.assertIn("simulation is closing", rec["error"])

    def test_a_paused_simulation_is_closed_too(self):
        steps, rec = self._sim_steps({**self._SIM, "status": "PAUSED"})
        self.assertEqual(steps, [self._SIM_CLOSE, self._SIM_DELETE])
        self.assertEqual(rec["status"], "closing")

    def test_a_re_run_on_a_closing_simulation_only_deletes_the_runtime(self):
        steps, rec = self._sim_steps({**self._SIM, "status": "CLOSING_POSITIONS"})
        self.assertEqual(steps, [self._SIM_DELETE])
        self.assertEqual(rec["status"], "closing")

    def test_a_live_strategy_still_stops_its_runtime_first(self):
        steps, _ = self._sim_steps({"strategyId": "s1", "strategyWalletAddress": "0xabc", "status": "ACTIVE"})
        self.assertEqual([name for name, _ in steps], ["senpi.deleteRuntime", "strategy_close"])

    def _killed(self, rc, message=None):
        def fake_gateway(method, params=None, rpc_timeout_ms=None, timeout_s=None):
            self.deletes.append((params, rpc_timeout_ms, timeout_s))
            return dict(_gw("unreadable", message=message or _cli.killed_note(rc)), rc=rc)
        _cli.gateway_call = fake_gateway

    def test_a_killed_delete_is_not_retried_and_says_read_status_not_re_run(self):
        self._killed(-9)
        _cli.list_runtimes_or_none = lambda why=None: [{"name": "pkg-main", "wallet": "0xabc"}]
        rec = close.close_one("main", self._STRAT, self._RUNTIMES, False, lambda m: None)
        self.assertEqual(rec["status"], "failed")
        self.assertEqual(len(self.deletes), 1)        # no second delete into a box that killed the first
        self.assertEqual(self.closed, [])
        self.assertIn("killed by SIGKILL", rec["error"])
        self.assertIn("out of memory", rec["error"])
        self.assertIn(_cli.STATUS_PY, rec["error"])
        self.assertIn("Do not re-run this or any other command now", rec["error"])
        self.assertEqual((rec["oom"], rec["killed_rc"]), (True, -9))

    def test_a_retry_that_answered_gets_the_manual_delete_whatever_killed_the_first(self):
        # First delete SIGTERMed (a gateway restart), the retry ANSWERED, and the runtime is still
        # listed: a stuck runtime. The steer is the hand-run delete, not "killed … after the retry".
        answers = [dict(_gw("unreadable", message=_cli.killed_note(-15)), rc=-15),
                   _gw("error", message="still running")]

        def fake_gateway(method, params=None, rpc_timeout_ms=None, timeout_s=None):
            self.deletes.append((params, rpc_timeout_ms, timeout_s))
            return answers.pop(0)
        _cli.gateway_call = fake_gateway
        _cli.list_runtimes_or_none = lambda why=None: [{"name": "pkg-main", "wallet": "0xabc"}]
        rec = close.close_one("main", self._STRAT, self._RUNTIMES, False, lambda m: None)
        self.assertEqual(rec["status"], "failed")
        self.assertEqual(len(self.deletes), 2)
        self.assertEqual(self.closed, [])
        self.assertIn("openclaw gateway call senpi.deleteRuntime", rec["error"])
        self.assertNotIn("killed by SIGTERM", rec["error"])

    def test_a_sigkilled_delete_names_the_way_back_to_close(self):
        # Round 3: "do not re-run close" with no condition stranded a funded strategy. The stop now
        # says what is true, when close is safe again (a clean status.py read), and the exact command.
        self._killed(-9)
        _cli.list_runtimes_or_none = lambda why=None: [{"name": "pkg-main", "wallet": "0xabc"}]
        rerun = "python3 /x/close.py omega"
        rec = close.close_one("main", self._STRAT, self._RUNTIMES, False, lambda m: None, rerun)
        err = rec["error"]
        self.assertIn("NOT closed yet", err)
        self.assertIn("may still be trading", err)
        self.assertIn(f"`python3 {_cli.STATUS_PY}` exiting 0 is the sign", err)
        self.assertIn("it exits 0 only once it has read the runtime list;", err)
        self.assertIn(f"Then re-run: {rerun}", err)
        self.assertIn("Do not call strategy_close directly", err)

    def test_a_sigkilled_retry_gets_the_kill_steer_not_hand_run_the_delete(self):
        # First delete answers an error (runtime still listed), the retry is SIGKILLed: the steer is
        # the out-of-memory stop, never "hand-run senpi.deleteRuntime" into the box that just killed it.
        answers = iter([_gw("error", message="boom"), dict(_gw("unreadable", message=_cli.killed_note(-9)), rc=-9)])

        def fake_gateway(method, params=None, rpc_timeout_ms=None, timeout_s=None):
            self.deletes.append(params)
            return next(answers)
        _cli.gateway_call = fake_gateway
        _cli.list_runtimes_or_none = lambda why=None: [{"name": "pkg-main", "wallet": "0xabc"}]
        rec = close.close_one("main", self._STRAT, self._RUNTIMES, False, lambda m: None)
        self.assertEqual(len(self.deletes), 2)
        self.assertEqual(self.closed, [])
        self.assertIn("killed by SIGKILL", rec["error"])
        self.assertIn("NOT closed yet", rec["error"])
        self.assertNotIn("openclaw gateway call", rec["error"])

    def test_a_sigkilled_confirming_read_gets_the_kill_steer_too(self):
        def killed_read(why=None):
            why.append(_cli.Cause("senpi.listRuntimes: unreadable: " + _cli.killed_note(-9), -9))
            return None
        _cli.list_runtimes_or_none = killed_read
        rec = close.close_one("main", self._STRAT, self._RUNTIMES, False, lambda m: None)
        self.assertEqual(len(self.deletes), 1)
        self.assertEqual(self.closed, [])
        self.assertIn("the read that confirms the delete was killed by SIGKILL", rec["error"])
        self.assertIn("NOT closed yet", rec["error"])

    def test_a_delete_killed_by_another_signal_is_retried_and_not_called_out_of_memory(self):
        # Only SIGKILL skips the retry: a SIGTERM or a crash is not the box's memory, the delete is
        # idempotent, and the retry is what lets the teardown finish in the same run.
        self._killed(-15)
        _cli.list_runtimes_or_none = lambda why=None: None
        rec = close.close_one("main", self._STRAT, self._RUNTIMES, False, lambda m: None)
        self.assertEqual(len(self.deletes), 2)
        self.assertEqual(rec["status"], "failed")
        self.assertIn("killed by SIGTERM", rec["error"])
        self.assertNotIn("memory", rec["error"])
        self.assertIn(_cli.STATUS_PY, rec["error"])

    def test_a_sigterm_then_a_clean_retry_still_closes(self):
        answers = iter([dict(_gw("unreadable", message=_cli.killed_note(-15)), rc=-15), _gw("ok", payload={})])
        gone = iter([None, []])

        def fake_gateway(method, params=None, rpc_timeout_ms=None, timeout_s=None):
            self.deletes.append(params)
            return next(answers)
        _cli.gateway_call = fake_gateway
        _cli.list_runtimes_or_none = lambda why=None: next(gone)
        rec = close.close_one("main", self._STRAT, self._RUNTIMES, False, lambda m: None)
        self.assertEqual(rec["status"], "closing")
        self.assertEqual(self.closed, ["s1"])

    def test_a_killed_delete_that_did_stop_the_runtime_still_closes(self):
        self._killed(-9)
        _cli.list_runtimes_or_none = lambda why=None: []
        rec = close.close_one("main", self._STRAT, self._RUNTIMES, False, lambda m: None)
        self.assertEqual(rec["status"], "closing")
        self.assertEqual(self.closed, ["s1"])

    def test_the_log_clip_never_cuts_the_kill(self):
        kill = _cli.killed_note(-9)
        self._killed(-9, message="x" * 500 + "\n" + kill)
        _cli.list_runtimes_or_none = lambda why=None: []
        lines = []
        close.close_one("main", self._STRAT, self._RUNTIMES, False, lines.append)
        logged = next(m for m in lines if "deleteRuntime" in m)
        self.assertIn(kill, logged)

    def test_already_closed_is_idempotent_noop(self):
        _cli.list_runtimes_or_none = lambda why=None: []
        rec = close.close_one("main", dict(self._STRAT, status="CLOSED"), self._RUNTIMES, False, lambda m: None)
        self.assertEqual(rec["status"], "closed")
        self.assertEqual(self.deletes, [])            # nothing to stop
        self.assertEqual(self.closed, [])             # nothing to close

    def test_failed_status_is_idempotent_noop_not_closing(self):
        # FAILED is terminal (in `_cli.DEAD_STATUSES`) but was missing from close.py's OWN, separately
        # maintained `_CLOSED` tuple — a FAILED row matched neither the early-return NOR the ACTIVE
        # submit condition below, so it fell through to the final `rec["status"] = "closing"` having
        # done nothing: a terminal, already-dead strategy misreported as freshly triggered.
        _cli.list_runtimes_or_none = lambda why=None: []
        rec = close.close_one("main", dict(self._STRAT, status="FAILED"), self._RUNTIMES, False, lambda m: None)
        self.assertEqual(rec["status"], "closed")
        self.assertEqual(self.deletes, [])             # nothing to stop — terminal, return before step 1
        self.assertEqual(self.closed, [])              # nothing to submit — already terminal

    def test_dry_run_labels_failed_as_already_closed(self):
        rec = close.close_one("main", dict(self._STRAT, status="FAILED"), self._RUNTIMES, True, lambda m: None)
        self.assertIn("(already closed)", rec["plan"])


class CloseLastRuntimeOnTheBox(unittest.TestCase):
    """The teardown money path, driven through the REAL `list_runtimes_or_none` reader rather than a
    stub of it, because that reader is what decides empty-vs-unreadable here.

    Deleting the LAST runtime on a box leaves an inventory of `{"runtimes": []}`. Reading that as
    unreadable made `_runtime_gone` False, so `close_one` retried the delete and then reported
    `status: "failed"` on a teardown that had actually succeeded (seen with the old `runtime list`
    text parser, which missed the "No runtimes installed." line)."""

    def setUp(self):
        self._orig = (_cli.gateway_call, close.MCPClient)
        self.deletes, self.closed = [], []
        self.inventory = _gw("ok", {"runtimes": []})     # what a box with nothing installed answers
        outer = self

        def fake_gateway(method, params=None, **k):
            if method == "senpi.listRuntimes":
                return outer.inventory
            outer.deletes.append((method, params))
            return _gw("error", message="No running runtime found")   # delete answer is unreliable
        _cli.gateway_call = fake_gateway

        class _FakeMCP:
            def mcp_call(self, name, timeout=None, **kw):
                if name == "strategy_close":
                    outer.closed.append(kw.get("strategyId"))
                return {"success": True}
        close.MCPClient = _FakeMCP

    def tearDown(self):
        _cli.gateway_call, close.MCPClient = self._orig

    _STRAT = {"strategyId": "s1", "strategyWalletAddress": "0xabc", "status": "ACTIVE"}
    _RUNTIMES = [{"name": "pkg-main", "wallet": "0xabc"}]

    def test_the_empty_inventory_left_behind_reads_as_gone(self):
        self.assertEqual(_cli.list_runtimes_or_none(), [])
        self.assertTrue(close._runtime_gone("pkg-main"))

    def test_tearing_down_the_last_runtime_reports_success_not_failure(self):
        rec = close.close_one("main", self._STRAT, self._RUNTIMES, False, lambda m: None)
        self.assertEqual(rec["status"], "closing")     # was "failed" on a delete that worked
        self.assertEqual(rec["runtime"], "stopped")
        self.assertEqual(self.closed, ["s1"])
        self.assertEqual(len(self.deletes), 1)         # gone on the first read => no redundant retry

    def test_an_unreadable_inventory_on_the_same_path_still_fails_closed(self):
        # The guard must survive: an answer with no runtimes list, or no answer, is NOT an empty box.
        for inventory in (_gw("ok", {"garbled": True}), _gw("timeout")):
            self.deletes, self.closed = [], []
            self.inventory = inventory
            rec = close.close_one("main", self._STRAT, self._RUNTIMES, False, lambda m: None)
            self.assertEqual(rec["status"], "failed")
            self.assertEqual(self.closed, [])
            self.assertEqual(len(self.deletes), 2)


class SelectDirectTarget(unittest.TestCase):
    """`--strategy-id`/`--address` address ONE specific strategy directly — unlike `--all`/`<package>`,
    which answer a SET question ("what's open for X"), where an empty result is a legitimate true
    fact. Naming one target and getting zero rows back must refuse, not fall through to the generic
    "no OPEN strategies to close" + exit 0 all-clear — that would read as success on a typo'd id
    over a live, funded wallet. Matching more than one refuses rather than guessing which to close."""

    def test_no_match_refuses_rather_than_reporting_nothing_to_close(self):
        with self.assertRaises(SystemExit) as ctx:
            close._select_direct_target([], "ef758844-notreal")
        msg = str(ctx.exception)
        self.assertIn("no strategy found", msg)
        self.assertIn("ef758844-notreal", msg)

    def test_exactly_one_match_returns_it(self):
        row = {"strategyId": "s1"}
        self.assertIs(close._select_direct_target([row], "s1"), row)

    def test_multiple_matches_refuses_rather_than_guessing(self):
        rows = [{"strategyId": "s1"}, {"strategyId": "s2"}]
        with self.assertRaises(SystemExit) as ctx:
            close._select_direct_target(rows, "0xsamewallet")
        msg = str(ctx.exception)
        self.assertIn("2 strategies", msg)
        self.assertIn("s1", msg)
        self.assertIn("s2", msg)


class MainDirectAddressing(unittest.TestCase):
    """End-to-end wiring for `--strategy-id`/`--address` through `main()`: argparse mutual exclusion,
    the unfiltered `strategies_for_or_none` lookup, and that a single-target close reports its OWN
    strategy id — not the `--all` branch's `"ALL"` label, which `out["strategy"]` fell back to for
    every non-package close before this fix."""

    def setUp(self):
        self._orig = (close.MCPClient, _cli.strategies_for_or_none, _cli.list_runtimes,
                     _cli.list_runtimes_or_none, _cli.run_cli)
        self.closed = []
        self.rows = []
        outer = self

        class _FakeMCP:
            def mcp_call(self, name, timeout=None, **kw):
                if name == "strategy_close":
                    outer.closed.append(kw.get("strategyId"))
                    return {"success": True}
                raise AssertionError(f"unexpected mcp_call {name!r}")
        close.MCPClient = _FakeMCP

        def _fake_strategies_for(mcp, skill_name=None, strategy_id=None, wallet=None, timeout=15,
                                 statuses=None, why=None, simulation=False):
            return [s for s in outer.rows
                    if (strategy_id is None or _cli.strategy_id_of(s) == strategy_id)
                    and (wallet is None
                         or str(_cli.strategy_wallet(s) or "").lower() == str(wallet).lower())]
        _cli.strategies_for_or_none = _fake_strategies_for
        _cli.list_runtimes = lambda *a, **k: []
        _cli.list_runtimes_or_none = lambda *a, **k: []
        _cli.run_cli = lambda args, timeout=60: (0, "", "")

    def tearDown(self):
        (close.MCPClient, _cli.strategies_for_or_none, _cli.list_runtimes,
         _cli.list_runtimes_or_none, _cli.run_cli) = self._orig

    def _run(self, *args):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            with self.assertRaises(SystemExit) as ctx:
                close.main(["close.py", *args])
        return buf.getvalue(), ctx.exception.code

    def test_strategy_id_and_address_together_refuses(self):
        _out, code = self._run("--strategy-id", "s1", "--address", "0xabc")
        self.assertNotEqual(code, 0)

    def test_strategy_id_with_package_refuses(self):
        _out, code = self._run("spider", "--strategy-id", "s1")
        self.assertNotEqual(code, 0)

    def test_strategy_id_with_all_refuses(self):
        _out, code = self._run("--all", "--strategy-id", "s1")
        self.assertNotEqual(code, 0)

    def test_no_target_at_all_refuses(self):
        _out, code = self._run()
        self.assertNotEqual(code, 0)

    def test_unknown_strategy_id_refuses_not_the_all_clear(self):
        self.rows = []
        out, code = self._run("--strategy-id", "nope")
        self.assertNotEqual(code, 0)
        self.assertNotIn("no OPEN strategies to close", out)

    def test_direct_close_reports_its_own_id_not_all(self):
        self.rows = [{"strategyId": "s1", "strategyWalletAddress": "0xabc", "status": "ACTIVE"}]
        out, code = self._run("--strategy-id", "s1", "--json")
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["strategy"], "s1")
        self.assertEqual(payload["status"], "closing")
        self.assertEqual(self.closed, ["s1"])

    def test_unreadable_runtime_list_refuses_without_closing(self):
        self.rows = [{"strategyId": "s1", "strategyWalletAddress": "0xabc", "status": "ACTIVE"}]
        _cli.list_runtimes_or_none = lambda *a, **k: None   # openclaw is here, `senpi.listRuntimes` timed out
        _out, code = self._run("--strategy-id", "s1")
        self.assertNotEqual(code, 0)
        self.assertEqual(self.closed, [])

    def test_address_matches_case_insensitively(self):
        self.rows = [{"strategyId": "s1", "strategyWalletAddress": "0xABC", "status": "ACTIVE"}]
        out, code = self._run("--address", "0xabc", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(self.closed, ["s1"])

    def test_direct_close_poll_hint_names_the_target_not_all(self):
        self.rows = [{"strategyId": "s1", "strategyWalletAddress": "0xabc", "status": "ACTIVE"}]
        out, _code = self._run("--strategy-id", "s1")
        self.assertIn("close.py --strategy-id s1", out)
        self.assertNotIn("close.py --all", out)

    def test_an_unreadable_runtime_inventory_refuses_and_closes_nothing(self):
        # Was fail-open: `list_runtimes()` read a failed inventory as "no runtime", so every target
        # skipped the runtime delete and strategy_close fired while its runtime kept trading.
        self.rows = [{"strategyId": "s1", "strategyWalletAddress": "0xabc", "status": "ACTIVE"}]
        _cli.list_runtimes_or_none = lambda *a, **k: (k["why"].append("senpi.listRuntimes: timeout: x")
                                                      if k.get("why") is not None else None)
        with self.assertRaises(SystemExit) as ctx:
            close.main(["close.py", "--strategy-id", "s1"])
        msg = str(ctx.exception.code)
        self.assertIn("NOTHING WAS CLOSED", msg)
        self.assertIn("senpi.listRuntimes: timeout", msg)      # the cause reaches the operator
        self.assertIn("Do not call strategy_close directly", msg)
        self.assertEqual(self.closed, [])

    def test_no_openclaw_on_this_host_refuses_and_names_the_agent_box(self):
        self.rows = [{"strategyId": "s1", "strategyWalletAddress": "0xabc", "status": "ACTIVE"}]
        _cli.run_cli = lambda args, timeout=60: (-1, "", _cli.SPAWN_FAILED_PREFIX + "openclaw")
        _cli.list_runtimes_or_none = lambda *a, **k: None
        with self.assertRaises(SystemExit) as ctx:
            close.main(["close.py", "--strategy-id", "s1"])
        self.assertIn("Run this command on the agent's own box", str(ctx.exception.code))
        self.assertEqual(self.closed, [])

    def test_direct_dry_run_touches_no_mcp(self):
        self.rows = [{"strategyId": "s1", "strategyWalletAddress": "0xabc", "status": "ACTIVE"}]
        out, code = self._run("--address", "0xabc", "--dry-run", "--json")
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["instances"][0]["status"], "planned")
        self.assertEqual(self.closed, [])


class MainUploadedLiveByName(unittest.TestCase):
    """A strategy uploaded from an outside AI runs live from a frozen copy, attributed to its simulation
    copy's id `<strategy id>-<batch>-<n>`. No `strategy.yaml` for it is in the strategies root or the
    repo, so `close.py <name>` must find it by its attribution in `strategy_list` and close it."""

    _LIVE = {"strategyId": "s1", "strategyWalletAddress": "0xabc", "status": "ACTIVE",
             "strategyMetadata": {"skillName": "my-fader-b4513a-1"}}
    _OTHER = {"strategyId": "s2", "strategyWalletAddress": "0xdef", "status": "ACTIVE",
              "strategyMetadata": {"skillName": "my-fader-two-c0ffee-1"}}

    def setUp(self):
        self._orig = (close.MCPClient, _cli.list_strategies_or_none, _cli.list_runtimes_or_none,
                      _cli.run_cli, close._pkg.load, close._fetch.fetch_package)
        self.closed, self.rows, self.sims = [], [], []
        outer = self

        class _FakeMCP:
            def mcp_call(self, name, timeout=None, **kw):
                if name == "strategy_close":
                    outer.closed.append(kw.get("strategyId"))
                    for r in outer.rows:
                        if r["strategyId"] == kw.get("strategyId"):
                            r["status"] = "CLOSED"
                    return {"success": True}
                raise AssertionError(f"unexpected mcp_call {name!r}")
        close.MCPClient = _FakeMCP

        def _list(mcp, timeout=15, statuses=None, why=None, simulation=False):
            rows = outer.sims if simulation else outer.rows
            want = {str(x).upper() for x in statuses} if statuses else None
            return [dict(r) for r in rows if want is None or r["status"] in want]
        _cli.list_strategies_or_none = _list
        _cli.list_runtimes_or_none = lambda *a, **k: []
        _cli.run_cli = lambda args, timeout=60: (0, "", "")

        def _no_pkg(p):
            raise close._pkg.BadPackage(f"{p!r}: no strategy.yaml found")
        close._pkg.load = _no_pkg

        def _no_fetch(*a, **k):
            raise close._fetch.FetchError("not in the repo")
        close._fetch.fetch_package = _no_fetch

    def tearDown(self):
        (close.MCPClient, _cli.list_strategies_or_none, _cli.list_runtimes_or_none,
         _cli.run_cli, close._pkg.load, close._fetch.fetch_package) = self._orig

    def _run(self, *args):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            with self.assertRaises(SystemExit) as ctx:
                close.main(["close.py", *args])
        return buf.getvalue(), ctx.exception.code

    def test_the_uploaded_strategy_name_closes_its_live_run(self):
        self.rows = [dict(self._LIVE), dict(self._OTHER)]
        out, code = self._run("my-fader")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.closed, ["s1"])
        self.assertIn("close.py my-fader", out)

    def test_the_live_copy_id_closes_it_too(self):
        self.rows = [dict(self._LIVE)]
        _out, code = self._run("my-fader-b4513a-1")
        self.assertEqual(code, 0)
        self.assertEqual(self.closed, ["s1"])

    def test_the_poll_after_the_close_reports_closed(self):
        self.rows = [dict(self._LIVE, status="CLOSED")]
        out, code = self._run("my-fader")
        self.assertEqual(code, 0)
        self.assertIn("closed", out)
        self.assertEqual(self.closed, [])

    def test_an_unknown_name_still_refuses_and_names_strategy_id(self):
        self.rows = [dict(self._OTHER)]
        with self.assertRaises(SystemExit) as ctx:
            close.main(["close.py", "my-fader"])
        self.assertIn("--strategy-id", str(ctx.exception.code))
        self.assertEqual(self.closed, [])

    def test_a_simulation_of_the_same_upload_refuses_a_plain_close(self):
        self.rows = [dict(self._LIVE)]
        self.sims = [{"strategyId": "simulation-1", "strategyWalletAddress": "0x1", "status": "ACTIVE",
                      "strategyMetadata": {"skillName": "my-fader-b4513a-1"}}]
        with self.assertRaises(SystemExit) as ctx:
            close.main(["close.py", "my-fader"])
        self.assertIn("close.py my-fader --live", str(ctx.exception.code))
        self.assertEqual(self.closed, [])
        _out, code = self._run("my-fader", "--live")
        self.assertEqual(code, 0)
        self.assertEqual(self.closed, ["s1"])


class MainUploadedNameEndsInATemplateId(unittest.TestCase):
    """An upload named `btc-hawk` ends in the catalog id `hawk`, which the catalog fetch resolves by
    suffix. `close.py btc-hawk` must close the upload's live run, never the catalog `hawk` strategy."""

    _UPLOAD = {"strategyId": "upload", "strategyWalletAddress": "0xaaa", "status": "ACTIVE",
               "strategyMetadata": {"skillName": "btc-hawk-b4513a-1"}}
    _HAWK = {"strategyId": "catalog-hawk", "strategyWalletAddress": "0xbbb", "status": "ACTIVE",
             "strategyMetadata": {"skillName": "hawk"}}
    _LONG = {"strategyId": "long-upload", "strategyWalletAddress": "0xccc", "status": "ACTIVE",
             "strategyMetadata": {"skillName": "funding-spike-f-b4513a-1"}}

    def setUp(self):
        self._orig = (close.MCPClient, _cli.list_strategies_or_none, _cli.list_runtimes_or_none,
                      _cli.run_cli, close._fetch.fetch_package, os.environ.get("SENPI_STRATEGIES_DIR"))
        self.root = Path(tempfile.mkdtemp())
        os.environ["SENPI_STRATEGIES_DIR"] = str(self.root)
        self.state = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.state, True)
        for k, v in (("SENPI_STATE_DIR", self.state), ("OPENCLAW_STATE_DIR", self.state / "oc"),
                     ("HOME", self.state / "home")):
            old = os.environ.get(k)
            os.environ[k] = str(v)
            self.addCleanup(lambda k=k, old=old: os.environ.__setitem__(k, old) if old is not None
                            else os.environ.pop(k, None))
        self.closed, self.rows, self.sims, self.fetched = [], [], [], []
        outer = self
        # The box's job record: no deploy has run here (a close with no journal receipt reads it).
        self.addCleanup(setattr, _cli, "gateway_call", _cli.gateway_call)
        _cli.gateway_call = lambda method, params=None, **kw: _gw(
            "refused", message="[NOT_FOUND] No deploy has been started on this agent.")

        class _FakeMCP:
            def mcp_call(self, name, timeout=None, **kw):
                if name == "strategy_close":
                    outer.closed.append(kw.get("strategyId"))
                    return {"success": True}
                raise AssertionError(f"unexpected mcp_call {name!r}")
        close.MCPClient = _FakeMCP

        def _list(mcp, timeout=15, statuses=None, why=None, simulation=False):
            want = {str(x).upper() for x in statuses} if statuses else None
            return [dict(r) for r in (outer.sims if simulation else outer.rows) if want is None or r["status"] in want]
        _cli.list_strategies_or_none = _list
        _cli.list_runtimes_or_none = lambda *a, **k: []
        _cli.run_cli = lambda args, timeout=60: (0, "", "")

        def _fetch_by_suffix(sid, dest_root, ref=None, **k):
            outer.fetched.append(sid)
            template = Path(__file__).resolve().parents[2] / "strategies" / "hawk"
            if not sid.endswith("-hawk") and sid != "hawk":
                raise close._fetch.FetchError("not in the repo")
            shutil.copytree(template, Path(dest_root) / sid)
            return Path(dest_root) / sid
        close._fetch.fetch_package = _fetch_by_suffix

    def tearDown(self):
        (close.MCPClient, _cli.list_strategies_or_none, _cli.list_runtimes_or_none,
         _cli.run_cli, close._fetch.fetch_package, root) = self._orig
        if root is None:
            os.environ.pop("SENPI_STRATEGIES_DIR", None)
        else:
            os.environ["SENPI_STRATEGIES_DIR"] = root
        shutil.rmtree(self.root, ignore_errors=True)

    def _run(self, *args):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                close.main(["close.py", *args])
        return buf.getvalue(), ctx.exception.code

    def _store(self, *strategy_ids):
        """The box's upload store, as the runtime keeps it: `uploaded-packages/<id>/.package.json`."""
        for i, sid in enumerate(strategy_ids):
            d = self.state / "uploaded-packages" / sid
            d.mkdir(parents=True)
            (d / ".package.json").write_text(json.dumps({"packageId": f"pkg-{i:016x}", "strategyId": sid}))

    def test_the_upload_closes_and_nothing_is_fetched(self):
        self.rows = [dict(self._UPLOAD)]
        out, code = self._run("btc-hawk")
        self.assertEqual((code, self.closed, self.fetched), (0, ["upload"], []), out)
        self.assertFalse((self.root / "btc-hawk").exists())

    def test_a_live_catalog_hawk_keeps_running(self):
        self.rows = [dict(self._UPLOAD), dict(self._HAWK)]
        out, code = self._run("btc-hawk")
        self.assertEqual((code, self.closed), (0, ["upload"]), out)

    def test_a_template_copy_left_under_the_upload_name_is_not_its_close_target(self):
        shutil.copytree(Path(__file__).resolve().parents[2] / "strategies" / "hawk", self.root / "btc-hawk")
        self.rows = [dict(self._UPLOAD), dict(self._HAWK)]
        out, code = self._run("btc-hawk")
        self.assertEqual((code, self.closed), (0, ["upload"]), out)

    def test_the_catalog_hawk_still_closes_by_its_own_name(self):
        self.rows = [dict(self._UPLOAD), dict(self._HAWK)]
        out, code = self._run("hawk")
        self.assertEqual((code, self.closed), (0, ["catalog-hawk"]), out)

    def test_an_upload_id_the_runtime_cut_closes_by_its_full_name(self):
        self._store("funding-spike-fader")
        self.rows = [dict(self._LONG)]
        out, code = self._run("funding-spike-fader")
        self.assertEqual((code, self.closed), (0, ["long-upload"]), out)

    _BTC = {"strategyId": "s-btc", "strategyWalletAddress": "0xb7c", "status": "ACTIVE",
            "strategyMetadata": {"skillName": "momentum-breako-aaaaaa-1"}}
    _ETH = {"strategyId": "s-eth", "strategyWalletAddress": "0xe7h", "status": "ACTIVE",
            "strategyMetadata": {"skillName": "momentum-breako-bbbbbb-1"}}

    def test_two_uploads_that_share_the_cut_refuse_and_name_both(self):
        self._store("momentum-breakout-btc", "momentum-breakout-eth")
        self.rows = [dict(self._BTC), dict(self._ETH)]
        for args in (["momentum-breakout-btc"], ["momentum-breakout-btc", "--live"]):
            with self.assertRaises(SystemExit) as ctx:
                close.main(["close.py", *args])
            msg = str(ctx.exception.code)
            for want in ("--strategy-id", "s-btc", "s-eth", "momentum-breakout-eth"):
                self.assertIn(want, msg)
        self.assertEqual(self.closed, [])

    def test_a_cut_the_store_cannot_place_refuses(self):
        self.rows = [dict(self._LONG)]
        with self.assertRaises(SystemExit) as ctx:
            close.main(["close.py", "funding-spike-fader"])
        self.assertIn("--strategy-id", str(ctx.exception.code))
        self.assertEqual(self.closed, [])

    def test_a_copy_id_closes_only_its_own_run(self):
        self._store("momentum-breakout-btc", "momentum-breakout-eth")
        self.rows = [dict(self._BTC), dict(self._ETH)]
        out, code = self._run("momentum-breako-aaaaaa-1")
        self.assertEqual((code, self.closed), (0, ["s-btc"]), out)

    def test_an_upload_that_shares_no_cut_still_closes_beside_a_sharing_pair(self):
        self._store("momentum-breakout-btc", "momentum-breakout-eth", "funding-spike-fader")
        self.rows = [dict(self._BTC), dict(self._ETH), dict(self._LONG)]
        out, code = self._run("funding-spike-fader")
        self.assertEqual((code, self.closed), (0, ["long-upload"]), out)

    def test_a_package_and_an_upload_of_the_same_name_refuse(self):
        self.rows = [dict(self._UPLOAD), dict(self._HAWK, strategyId="fork", strategyWalletAddress="0xddd",
                                              strategyMetadata={"skillName": "btc-hawk"})]
        with self.assertRaises(SystemExit) as ctx:
            close.main(["close.py", "btc-hawk"])
        self.assertIn("--strategy-id", str(ctx.exception.code))
        self.assertEqual(self.closed, [])

    def test_an_upload_with_only_a_simulation_names_the_simulation_close_and_fetches_nothing(self):
        self.sims = [dict(self._UPLOAD, strategyId="simulation-upload")]
        for args in (["btc-hawk"], ["btc-hawk", "--live"]):
            with self.assertRaises(SystemExit) as ctx:
                close.main(["close.py", *args])
            self.assertIn("close.py btc-hawk --simulation", str(ctx.exception.code))
        self.assertEqual((self.closed, self.fetched), ([], []))
        self.assertFalse((self.root / "btc-hawk").exists())


class UploadedCopyIds(unittest.TestCase):
    """The runtime's variantPackageId: the strategy id cut to `SIMULATION_BASE_MAX - instance - suffix`."""

    def test_copy_ids_the_runtime_makes(self):
        cases = [("my-fader-b4513a-1", "my-fader", True),
                 ("funding-spike-f-b4513a-1", "funding-spike-fader", True),
                 ("funding-spike-b4513a-12", "funding-spike-fader", True),
                 ("my-b4513a-1", "my-fader", False),
                 ("btc-hawk-b4513a-1", "hawk", False),
                 ("hawk", "hawk", False)]
        for copy_id, name, want in cases:
            self.assertEqual(close._fork.is_copy_of(copy_id, name), want, (copy_id, name))

    def test_a_long_instance_name_cuts_harder(self):
        self.assertTrue(close._fork.is_copy_of("funding-s-b4513a-1", "funding-spike-fader", ["aggressive"]))
        self.assertFalse(close._fork.is_copy_of("funding-s-b4513a-1", "funding-spike-fader"))


class ReadOrRefuse(unittest.TestCase):
    """An unreadable `strategy_list` must not become "no OPEN strategies to close." + exit 0 — a
    positive all-clear on the one path where being wrong strands live, funded wallets."""

    def test_a_readable_answer_passes_through(self):
        self.assertEqual(close._read_or_refuse([], [], "spider"), [])
        self.assertEqual(close._read_or_refuse([{"id": "s1"}], [], "spider"), [{"id": "s1"}])

    def test_an_unreadable_list_refuses_instead_of_reporting_nothing_to_close(self):
        with self.assertRaises(SystemExit) as ctx:
            close._read_or_refuse(None, ["the MCP `strategy_list` call failed (no token)"], "spider")
        msg = str(ctx.exception)
        self.assertIn("NOTHING was closed", msg)
        self.assertIn("no token", msg)          # the cause reaches the operator
        self.assertNotIn("no OPEN strategies", msg)

    def test_the_refusal_is_not_exit_zero(self):
        with self.assertRaises(SystemExit) as ctx:
            close._read_or_refuse(None, [], "all open strategies")
        # SystemExit carrying a string exits 1 — the point is only that it is never 0.
        self.assertNotEqual(ctx.exception.code, 0)


class MainPackagePollReportsClosed(unittest.TestCase):
    """`close.py <pkg>` is the POLL the module docstring documents: "reports `closed` once the strategy
    leaves the active set".

    It could never print it. The package read is filtered server-side by `LIVE_STATUSES`, so the moment
    `strategy_close` settles the row becomes `CLOSED` (a `DEAD_STATUSES` member), the read returns zero
    rows, and `main` falls through to the generic `"no OPEN strategies to close."` + exit 0 — byte
    identical to "this package was never deployed here". An agent polling for `closed` reads that
    all-clear as completion and runs `deploy.py create`, which mints a fresh wallet. A close/redeploy
    loop therefore leaks one wallet per pass, each carrying whatever funding it was given.

    `--strategy-id`/`--address` was already fixed for exactly this (it reads UNFILTERED by status,
    because "a status-filtered read cannot tell 'no such id' from 'already closed'"). This is that same
    fix on the package path."""

    def setUp(self):
        self._orig = (close.MCPClient, _cli.strategies_for_or_none, _cli.list_runtimes,
                      _cli.list_runtimes_or_none, _cli.run_cli, close._pkg.load, _cli.gateway_call)
        self.closed = []
        self.rows = []
        self.sim_rows = []
        self.live_reads = 0
        self.on_live_read = None     # called with the count of each live-status inventory read
        self.rows_by_skill = {}      # rows of other package ids (a take-live variant's)
        self.unreadable = False
        # What `senpi.deploy.status` answers. Default: no deploy ever ran on this agent.
        self.job_status = _gw("refused", message="[NOT_FOUND] No deploy has been started on this agent.")
        self.status_reads = 0
        # Answers by job id (`senpi.deploy.status {deployId}`); a callable answer runs at read time.
        self.jobs = {}
        outer = self

        def _fake_gateway(method, params=None, rpc_timeout_ms=None, timeout_s=None):
            if method != "senpi.deploy.status":
                raise AssertionError(f"unexpected gateway call {method!r}")
            outer.status_reads += 1
            answer = outer.jobs.get((params or {}).get("deployId"), outer.job_status)
            return answer() if callable(answer) else answer
        _cli.gateway_call = _fake_gateway

        class _FakeMCP:
            def mcp_call(self, name, timeout=None, **kw):
                if name == "strategy_close":
                    outer.closed.append(kw.get("strategyId"))
                    return {"success": True}
                raise AssertionError(f"unexpected mcp_call {name!r}")
        close.MCPClient = _FakeMCP

        def _fake_strategies_for(mcp, skill_name=None, strategy_id=None, wallet=None, timeout=15,
                                 statuses=None, why=None, simulation=False):
            if simulation:
                return list(outer.sim_rows)      # none unless a test opens one
            # The point of the test: HONOUR `statuses`, the way the real server-side filter does.
            if statuses is None and outer.unreadable:
                return None                      # unreadable second read -> must fail closed
            if statuses is not None:
                outer.live_reads += 1
                if outer.on_live_read is not None:
                    outer.on_live_read(outer.live_reads)
            rows = list(outer.rows_by_skill.get(skill_name, outer.rows))
            if statuses is not None:
                want = {str(s).upper() for s in statuses}
                rows = [s for s in rows if str(_cli.strategy_status(s) or "").upper() in want]
            return rows
        _cli.strategies_for_or_none = _fake_strategies_for
        _cli.list_runtimes = lambda *a, **k: []
        _cli.list_runtimes_or_none = lambda *a, **k: []
        _cli.run_cli = lambda args, timeout=60: (0, "", "")

        class _FakeInst:
            name = "main"

        class _FakePkg:
            id = "omega"
            version = "1.0.0"
            instances = [_FakeInst()]
            dir = Path("/nonexistent-close-py-test-path")   # .deploy-state.json unlink is OSError-guarded
        close._pkg.load = lambda _p: _FakePkg()

    def tearDown(self):
        (close.MCPClient, _cli.strategies_for_or_none, _cli.list_runtimes,
         _cli.list_runtimes_or_none, _cli.run_cli, close._pkg.load, _cli.gateway_call) = self._orig

    def _run(self, *args):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            with self.assertRaises(SystemExit) as ctx:
                close.main(["close.py", *args])
        return buf.getvalue(), ctx.exception.code

    def _run_oom(self, *args):
        """The out-of-memory stop: exit `EXIT_OOM`, the stop on stderr. Returns the stderr text."""
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as ctx:
                close.main(["close.py", *args])
        self.assertEqual(ctx.exception.code, _cli.EXIT_OOM)
        return err.getvalue()

    _CLOSED_ROW = {"strategyId": "s1", "strategyWalletAddress": "0xabc", "status": "CLOSED"}
    _ACTIVE_ROW = {"strategyId": "s1", "strategyWalletAddress": "0xabc", "status": "ACTIVE"}

    def _seed_open_request(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        old = os.environ.get("SENPI_STRATEGIES_DIR")
        os.environ["SENPI_STRATEGIES_DIR"] = tmp
        self.addCleanup(lambda: os.environ.__setitem__("SENPI_STRATEGIES_DIR", old) if old is not None
                        else os.environ.pop("SENPI_STRATEGIES_DIR", None))
        rid = "dpl-req-20261028T000000Z-deadbeef"
        _journal.write("omega", {"packageId": "omega", "requestId": rid, "sentAt": "2026-10-28T00:00:00Z",
                                 "verb": "create", "paramsKey": {"packageDir": f"{tmp}/omega", "budget": 30.0},
                                 "resolved": None})
        return Path(tmp), rid

    def _next_create_request_id(self, root):
        import deploy
        _cli.gateway_call = self._orig[-1]      # the real classifier over the stubbed _spawn below
        real = _cli._spawn
        self.addCleanup(setattr, _cli, "_spawn", real)
        sent = []
        _cli._spawn = lambda argv, timeout=60: (sent.append(argv) or
                                                (0, json.dumps({"deployId": "dpl-new"}), "", False, None))
        pkg = types.SimpleNamespace(dir=str(root / "omega"), id="omega", version="1.0.0", instances=[])
        args = types.SimpleNamespace(budget=30.0, decision_model=None, tick_wait=None, max_wait=60,
                                     json=False, dry_run=False, request_ids=True, cmd="create")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(deploy.start_deploy(pkg, args, lambda m: None), "dpl-new")
        return json.loads(sent[0][sent[0].index("--params") + 1])["requestId"]

    def _seed_tagged_attempt_refused(self):
        _root, rid = self._seed_open_request()
        _journal.record_attempt("omega", rid, {"attemptId": "att-a", "sentAt": "2026-10-28T00:00:00.000Z", "byId": True})
        self.job_status = _gw("ok", payload={"requestId": rid, "start": {"requestId": rid, "outcome": "refused", "attemptId": "att-a",
                                                                        "code": "E_X", "message": "[E_X] no"}})

    def test_a_dry_run_reads_the_start_scan_but_writes_no_checkpoint(self):
        # Inline r4989267967: a dry run must leave the journal as it found it.
        self._seed_tagged_attempt_refused()
        self._run("omega", "--dry-run")
        self.assertGreaterEqual(self.status_reads, 1)
        self.assertNotIn("settled", _journal.read("omega")["attempts"][0])

    def test_a_real_close_checkpoints_what_the_same_scan_confirmed(self):
        self._seed_tagged_attempt_refused()
        self._run("omega")
        self.assertEqual(_journal.read("omega")["attempts"][0].get("settled"), "refused")

    def test_a_triggered_close_closes_the_packages_open_deploy_request(self):
        # START lost → recovery missed → the user closes → redeploys: the reused id would hand the next
        # create the OLD (now closed) job as `repeated`, and nothing would run.
        root, rid = self._seed_open_request()
        self.rows = [self._ACTIVE_ROW]
        _out, code = self._run("omega")
        self.assertEqual(code, 0)
        self.assertEqual(_journal.read("omega")["resolved"], "closed-by-close.py")
        self.assertNotEqual(self._next_create_request_id(root), rid)

    def test_a_killed_inventory_read_never_adds_a_re_run(self):
        # The cause already says stop (out of memory); a "Re-run this command" cure under it contradicts it.
        # The kill is read off the cause's rc, not its wording.
        def killed(why=None):
            why.append(_cli.Cause("senpi.listRuntimes: unreadable: " + _cli.killed_note(-9)
                                  + _cli.read_killed_hint(-9), -9))
            return None
        _cli.list_runtimes_or_none = killed
        self.rows = [self._ACTIVE_ROW]
        msg = self._run_oom("omega")
        self.assertIn("NOTHING WAS CLOSED", msg)
        self.assertIn("out of memory", msg)
        self.assertNotIn("Re-run this command", msg)
        self.assertEqual(self.closed, [])

    def test_a_killed_inventory_read_names_when_close_is_safe_again(self):
        def killed(why=None):
            why.append(_cli.Cause("senpi.listRuntimes: unreadable: reworded, no hint", -9))
            return None
        _cli.list_runtimes_or_none = killed
        self.rows = [self._ACTIVE_ROW]
        msg = self._run_oom("omega")
        self.assertIn("NOT closed yet", msg)
        self.assertIn("re-run: python3 ", msg)
        self.assertIn("close.py omega", msg)
        self.assertEqual(msg.count("Do not call strategy_close directly"), 1)

    def test_instance_close_off_an_unreadable_inventory_stops_and_never_says_close_all(self):
        # `--instance` maps the instance to its wallet through the inventory. An unreadable read used
        # to be "no runtime" and steered at "Omit --instance to close all", which tears down the
        # instances the user wanted kept.
        _cli.list_runtimes_or_none = lambda why=None: (
            why.append(_cli.Cause("senpi.listRuntimes: timeout: no answer within 25s", -1)), None)[1]
        self.rows = [self._ACTIVE_ROW]
        _out, code = self._run("omega", "--instance", "main")
        self.assertIn("NOTHING WAS CLOSED", str(code))
        self.assertNotIn("Omit --instance", str(code))
        self.assertNotIn("close all", str(code))
        self.assertEqual(self.closed, [])

    def test_a_killed_openclaw_version_is_not_openclaw_missing(self):
        _cli.run_cli = lambda args, timeout=60: (-9, "", _cli.killed_note(-9))   # tearDown restores it
        _cli.list_runtimes_or_none = lambda why=None: (why.append(_cli.Cause("senpi.listRuntimes: error: x", 1)), None)[1]
        self.rows = [self._ACTIVE_ROW]
        msg = self._run_oom("omega")
        self.assertNotIn("not available on this host", msg)
        self.assertIn("out of memory", msg)

    def test_box_p2_03_every_strategy_already_closed_closes_the_open_request(self):
        # Box A T7b (2026-10-29): a lost START left the entry open; `close.py <id>` found nothing live
        # ("closed — 4 strategies, all CLOSED.") and exited early, before the journal was touched, so
        # the next create reused dpl-req-…-cd383dba.
        root, rid = self._seed_open_request()
        self.rows = [dict(self._CLOSED_ROW, strategyId=f"s{i}") for i in range(4)]
        out, code = self._run("omega")
        self.assertEqual(code, 0)
        self.assertIn("closed — 4 strategies, all CLOSED.", out)
        self.assertEqual(_journal.read("omega")["resolved"], "closed-by-close.py")
        self.assertNotEqual(self._next_create_request_id(root), rid)

    def test_a_package_with_no_strategies_at_all_closes_the_open_request(self):
        # Only because the job record answers that no deploy is running (the gateway's [NOT_FOUND]).
        _root, _rid = self._seed_open_request()
        self.rows = []
        _out, code = self._run("omega")
        self.assertEqual(code, 0)
        self.assertEqual(self.status_reads, 1)
        self.assertEqual(_journal.read("omega")["resolved"], "closed-by-close.py")

    def _running_job(self, rid=None, pkg="omega"):
        return _gw("ok", payload={"state": {"status": "running"},
                                  "meta": {"deployId": "dpl-1", "packageId": pkg, "requestId": rid}})

    def test_review_4473504980_a_lost_starts_running_job_keeps_the_request_open(self):
        # START lost, recovery found nothing, the job is still before wallet creation: no strategy
        # yet. Closing the entry here would let the next create mint a fresh id and START again.
        _root, rid = self._seed_open_request()
        for rows in ([], [self._CLOSED_ROW]):          # the empty and the all-terminal branch
            self.rows = rows
            self.job_status = self._running_job(rid)
            out, code = self._run("omega")
            self.assertEqual(code, 2)
            self.assertIsNone(_journal.read("omega")["resolved"])
            self.assertIn("NOT torn down", out)
            self.assertIn(rid, out)
            self.assertIn("deploy.py status", out)
            self.assertNotIn("nothing to close", out)
            self.assertNotIn("closed —", out)

    def test_review_4482329029_a_triggered_close_over_a_running_job_keeps_the_request_open(self):
        # A lost START is still running (e.g. creating the next instance's wallet) while one wallet is
        # already ACTIVE. The triggered close must not resolve the entry: the poll after it finds
        # nothing live, and only the open entry makes it refuse instead of reporting `closed`.
        _root, rid = self._seed_open_request()
        self.rows = [self._ACTIVE_ROW]
        self.job_status = self._running_job(None, pkg="omega")
        out, code = self._run("omega")
        self.assertEqual(code, 2)
        self.assertEqual(self.closed, ["s1"])                  # the close itself was still triggered
        self.assertIsNone(_journal.read("omega")["resolved"])
        self.assertIn("NOT torn down", out)
        self.assertIn(rid, out)
        self.assertIn("deploy.py status", out)
        # Poll 2: the close settled, the job still runs → refuse, do not report closed.
        self.rows = [self._CLOSED_ROW]
        out, code = self._run("omega")
        self.assertEqual(code, 2)
        self.assertNotIn("closed —", out)
        self.assertIsNone(_journal.read("omega")["resolved"])
        # Poll 3: the job finished → closed, and the entry closes.
        self.job_status = _gw("ok", payload={"state": {"status": "done"},
                                             "meta": {"deployId": "dpl-1", "packageId": "omega"}})
        out, code = self._run("omega")
        self.assertEqual(code, 0)
        self.assertIn("closed — 1 strategy, all CLOSED.", out)
        self.assertEqual(_journal.read("omega")["resolved"], "closed-by-close.py")

    def test_an_unreadable_job_record_keeps_the_request_open(self):
        _root, _rid = self._seed_open_request()
        self.rows = []
        for answer in (_gw("timeout", message="x"), _gw("unknown_method", message="unknown method"),
                       _gw("ok", payload={"ok": False})):
            self.job_status = answer
            _out, code = self._run("omega")
            self.assertEqual(code, 2)
            self.assertIsNone(_journal.read("omega")["resolved"])

    def test_a_start_younger_than_its_wall_clock_keeps_the_request_open_without_a_read(self):
        _root, rid = self._seed_open_request()
        entry = _journal.read("omega")
        entry["sentAt"] = _journal.utc_stamp(time.time())
        _journal.write("omega", entry)
        self.rows = []
        out, code = self._run("omega")
        self.assertEqual(code, 2)
        self.assertEqual(self.status_reads, 0)
        self.assertIsNone(_journal.read("omega")["resolved"])
        self.assertIn("may not show yet", out)

    def test_a_finished_job_closes_the_request(self):
        _root, rid = self._seed_open_request()
        self.rows = [self._CLOSED_ROW]
        self.job_status = _gw("ok", payload={"state": {"status": "done"},
                                             "meta": {"deployId": "dpl-1", "packageId": "omega",
                                                      "requestId": rid}})
        out, code = self._run("omega")
        self.assertEqual(code, 0)
        self.assertIn("closed — 1 strategy, all CLOSED.", out)
        self.assertEqual(_journal.read("omega")["resolved"], "closed-by-close.py")

    def test_an_answered_start_with_no_running_job_closes_nothing_after_one_job_read(self):
        _root, rid = self._seed_open_request()
        _journal.resolve("omega", rid, "dpl-1")          # an answered START: nothing open
        self.job_status = _gw("ok", payload={"meta": {"deployId": "dpl-1", "packageId": "omega", "requestId": rid},
                                             "state": {"status": "done", "overall": "live"}})
        self.rows = []
        out, code = self._run("omega")
        self.assertEqual(code, 0)
        self.assertIn("nothing to close", out)
        self.assertEqual(self.status_reads, 1)

    def test_a_running_deploy_whose_start_status_already_settled_keeps_the_teardown_not_done(self):
        # Review 6425525023's question: exact status saw the running job (settling the request); the
        # close reads strategy_list before that job creates its strategy.
        _root, rid = self._seed_open_request()
        _journal.resolve("omega", rid, "dpl-run")
        self.job_status = _gw("ok", payload={"meta": {"deployId": "dpl-run", "packageId": "omega", "requestId": rid},
                                             "state": {"status": "running", "phase": "create"}})
        self.rows = []
        out, code = self._run("omega")
        self.assertEqual(code, 2)
        self.assertIn("NOT torn down", out)
        self.assertIn("dpl-run", out)
        self.assertNotIn("nothing to close", out)

    @staticmethod
    def _job(deploy_id, package, status, simulation=False):
        return _gw("ok", payload={"meta": {"deployId": deploy_id, "packageId": package, "requestId": "dpl-req-x",
                                           **({"simulation": True} if simulation else {})},
                                  "state": {"status": status, **({"overall": "live"} if status == "done" else {})}})

    def test_the_acknowledged_job_is_read_by_its_id_not_the_agents_last_job(self):
        # Review 6425670591's question: the last job is another package's, while this package's own
        # acknowledged deploy is still running.
        _root, rid = self._seed_open_request()
        _journal.resolve("omega", rid, "dpl-mine")
        self.job_status = self._job("dpl-other", "other", "running")
        self.jobs = {"dpl-mine": self._job("dpl-mine", "omega", "running")}
        self.rows = []
        out, code = self._run("omega")
        self.assertEqual(code, 2)
        self.assertIn("dpl-mine", out)
        self.assertIn("NOT torn down", out)

    def test_a_deploy_that_finishes_after_the_inventory_read_has_its_strategy_closed(self):
        # Inline r4989400138: the strategy appears between the inventory reads and the job read.
        _root, rid = self._seed_open_request()
        _journal.resolve("omega", rid, "dpl-done")

        def done_and_now_live():
            self.rows = [self._ACTIVE_ROW]
            return self._job("dpl-done", "omega", "done")

        self.jobs = {"dpl-done": done_and_now_live}
        out, code = self._run("omega")
        self.assertEqual(self.closed, ["s1"])
        self.assertNotIn("nothing to close", out)

    def test_an_unreadable_acknowledged_job_keeps_the_teardown_incomplete(self):
        # Inline r4989400143: a timeout is not "no job".
        _root, rid = self._seed_open_request()
        _journal.resolve("omega", rid, "dpl-run")
        self.jobs = {"dpl-run": _gw("transport", message="gateway timeout after 30000ms")}
        self.rows = []
        out, code = self._run("omega")
        self.assertEqual(code, 2)
        self.assertIn("dpl-run", out)
        self.assertNotIn("nothing to close", out)

    def test_a_killed_read_of_the_acknowledged_job_is_the_out_of_memory_stop(self):
        _root, rid = self._seed_open_request()
        _journal.resolve("omega", rid, "dpl-run")
        self.jobs = {"dpl-run": {**_gw("transport", message="killed"), "rc": -9}}
        self.rows = []
        err = self._run_oom("omega")
        self.assertIn("dpl-run", err)

    def test_a_start_that_named_no_job_reads_no_job_record(self):
        _root, rid = self._seed_open_request()
        _journal.resolve("omega", rid, "refused")
        self.rows = []
        _out, code = self._run("omega")
        self.assertEqual(code, 0)
        self.assertEqual(self.status_reads, 0)

    def _no_journal(self):
        self._seed_open_request()
        _journal.path_for("omega").unlink()

    def _live_appears_when(self, deploy_id, status="done"):
        def answer():
            self.rows = [self._ACTIVE_ROW]
            return self._job(deploy_id, "omega", status)
        return answer

    def test_a_strategy_found_on_the_reread_passes_the_world_check(self):
        # Inline r4989510149: an open simulation of the package refuses the plain close.
        _root, rid = self._seed_open_request()
        _journal.resolve("omega", rid, "dpl-done")
        self.jobs = {"dpl-done": self._live_appears_when("dpl-done")}
        self.sim_rows = [{"strategyId": "sim1", "strategyWalletAddress": "0xsim", "status": "ACTIVE"}]
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as ctx:
            close.main(["close.py", "omega"])
        self.assertIn("both live strategies and simulations", str(ctx.exception.code))
        self.assertEqual(self.closed, [])

    def test_an_explicit_live_close_takes_the_strategy_found_on_the_reread(self):
        _root, rid = self._seed_open_request()
        _journal.resolve("omega", rid, "dpl-done")
        self.jobs = {"dpl-done": self._live_appears_when("dpl-done")}
        self.sim_rows = [{"strategyId": "sim1", "strategyWalletAddress": "0xsim", "status": "ACTIVE"}]
        self._run("omega", "--live")
        self.assertEqual(self.closed, ["s1"])

    def test_with_no_journal_a_running_deploy_of_the_package_still_holds_the_teardown(self):
        # Inline r4989510153: no local receipt, the runtime still runs this package's deploy.
        self._no_journal()
        self.job_status = self._job("dpl-x", "omega", "running")
        out, code = self._run("omega")
        self.assertEqual(code, 2)
        self.assertIn("dpl-x", out)

    def test_with_no_journal_an_unreadable_job_record_is_not_a_confirmed_no_job(self):
        self._no_journal()
        self.job_status = _gw("transport", message="gateway timeout after 30000ms")
        out, code = self._run("omega")
        self.assertEqual(code, 2)
        self.assertNotIn("nothing to close", out)

    def test_with_no_journal_another_packages_running_job_does_not_hold(self):
        self._no_journal()
        self.job_status = self._job("dpl-x", "other", "running")
        _out, code = self._run("omega")
        self.assertEqual(code, 0)

    def test_a_lost_reply_whose_job_finished_after_the_inventory_read_has_its_strategy_closed(self):
        # Review 6425793734: the START reply was lost (request open, no deploy id); its job finishes and
        # creates the strategy between the inventory reads and the job check.
        self._seed_open_request()
        self.job_status = self._live_appears_when("dpl-lost")
        out, _code = self._run("omega")
        self.assertEqual(self.closed, ["s1"])
        self.assertNotIn("nothing to close", out)

    def test_a_held_close_points_at_repeating_the_same_check(self):
        # Inline r4989510155: bare `deploy.py status` can show another package's job.
        _root, rid = self._seed_open_request()
        _journal.resolve("omega", rid, "dpl-mine")
        self.job_status = self._job("dpl-other", "other", "done")
        self.jobs = {"dpl-mine": self._job("dpl-mine", "omega", "running")}
        out, code = self._run("omega")
        self.assertEqual(code, 2)
        self.assertRegex(out, r"re-run: python3 \S*close\.py omega ")
        self.assertNotIn("deploy.py status ", out)

    def test_a_held_preview_says_to_rerun_the_preview(self):
        # Inline r4989742481: the follow-up keeps --dry-run, so following it never closes anything.
        self._no_journal()
        self.job_status = self._job("dpl-x", "omega", "running")
        out, code = self._run("omega", "--dry-run")
        self.assertEqual(code, 2)
        nxt = [l for l in out.splitlines() if "Next:" in l]
        self.assertTrue(nxt and "--dry-run" in nxt[0], out)

    def test_a_take_live_variants_job_read_by_its_id_holds_the_base_packages_close(self):
        # Review 6426126150: the journal is the base package's; the job reports the variant's id.
        _root, rid = self._seed_open_request()
        _journal.resolve("omega", rid, "dpl-v")
        self.jobs = {"dpl-v": self._job("dpl-v", "omega-variant-1", "running")}
        out, code = self._run("omega")
        self.assertEqual(code, 2)
        self.assertIn("dpl-v", out)

    def test_a_newer_start_acknowledged_during_the_reread_keeps_the_close_from_claiming_teardown(self):
        # Review 6426126150: the job check saw dpl-j1 finished; while the inventory is read again a newer
        # START is acknowledged with dpl-j2, still running.
        _root, rid = self._seed_open_request()
        _journal.resolve("omega", rid, "dpl-j1")
        self.jobs = {"dpl-j1": self._job("dpl-j1", "omega", "done"), "dpl-j2": self._job("dpl-j2", "omega", "running")}

        def newer_start(n):
            if n == 2:
                _journal.write("omega", {"packageId": "omega", "requestId": "dpl-req-20261219T000000Z-0000beef",
                                         "sentAt": "2026-12-19T00:00:00Z", "resolved": "dpl-j2"})
        self.on_live_read = newer_start
        out, code = self._run("omega")
        self.assertEqual(code, 2)
        self.assertNotIn("nothing to close", out)

    def test_a_start_acknowledged_during_the_runtime_sweep_keeps_the_close_from_claiming_teardown(self):
        # Inline r4989855088: a historical closed strategy, nothing live; a newer START is recorded with
        # its job while the sweep reads the runtime inventory.
        _root, rid = self._seed_open_request()
        _journal.resolve("omega", rid, "dpl-1")
        self.jobs = {"dpl-1": self._job("dpl-1", "omega", "done"), "dpl-2": self._job("dpl-2", "omega", "running")}
        self.rows = [self._CLOSED_ROW]

        def sweep_inventory(*_a, **_k):
            _journal.write("omega", {"packageId": "omega", "requestId": "dpl-req-20261219T000000Z-0000beef",
                                     "sentAt": "2026-12-19T00:00:00Z", "resolved": "dpl-2"})
            return []
        _cli.list_runtimes_or_none = sweep_inventory
        out, code = self._run("omega")
        self.assertEqual(code, 2)
        self.assertNotIn("closed —", out)

    def test_a_finished_take_live_variant_job_with_its_strategy_live_names_the_variant(self):
        # Inline r4989855096: the job is done; only the variant's strategy is live.
        _root, rid = self._seed_open_request()
        _journal.resolve("omega", rid, "dpl-v")
        self.jobs = {"dpl-v": self._job("dpl-v", "omega-variant-1", "done")}
        self.rows_by_skill = {"omega-variant-1": [{"strategyId": "v1", "strategyWalletAddress": "0xv", "status": "ACTIVE"}]}
        out, code = self._run("omega")
        self.assertEqual(code, 2)
        self.assertIn("close.py omega-variant-1", out)
        self.assertEqual(self.closed, [])

    def test_a_running_take_live_variant_job_names_the_variant_in_its_hold(self):
        _root, rid = self._seed_open_request()
        _journal.resolve("omega", rid, "dpl-v")
        self.jobs = {"dpl-v": self._job("dpl-v", "omega-variant-1", "running")}
        out, code = self._run("omega")
        self.assertEqual(code, 2)
        self.assertIn("close.py omega-variant-1", out)

    def _variant_command(self, out, lead):
        line = next(l for l in out.splitlines() if lead in l)
        return shlex.split(line.split(lead, 1)[1].split(" (")[0].rstrip("."))

    def test_a_previews_running_variant_hold_keeps_the_preview_in_the_variant_command(self):
        # Inline r4989967953 (running job)
        _root, rid = self._seed_open_request()
        _journal.resolve("omega", rid, "dpl-v")
        self.jobs = {"dpl-v": self._job("dpl-v", "omega-variant-1", "running")}
        out, code = self._run("omega", "--dry-run")
        self.assertEqual(code, 2)
        argv = self._variant_command(out, "close that with: ")
        self.assertIn("omega-variant-1", argv)
        self.assertIn("--dry-run", argv)
        self.assertNotIn("omega", argv)

    def test_a_previews_finished_variant_hold_keeps_the_preview_in_the_variant_command(self):
        # Inline r4989967953 (finished job)
        _root, rid = self._seed_open_request()
        _journal.resolve("omega", rid, "dpl-v")
        self.jobs = {"dpl-v": self._job("dpl-v", "omega-variant-1", "done")}
        self.rows_by_skill = {"omega-variant-1": [{"strategyId": "v1", "strategyWalletAddress": "0xv", "status": "ACTIVE"}]}
        out, code = self._run("omega", "--dry-run")
        self.assertEqual(code, 2)
        argv = self._variant_command(out, "Next: ")
        self.assertIn("omega-variant-1", argv)
        self.assertIn("--dry-run", argv)

    def test_a_lost_reply_whose_job_took_a_variant_live_holds_with_the_variant(self):
        # Review 6426389379: the request is still open (reply lost); the exact read finds the variant's job done.
        _root, rid = self._seed_open_request()
        _journal.record_attempt("omega", rid, {"attemptId": "att-a", "sentAt": "2026-10-28T00:00:00.000Z", "byId": True})
        self.job_status = _gw("ok", payload={"meta": {"deployId": "dpl-v", "packageId": "omega-variant-1", "requestId": rid},
                                             "state": {"status": "done", "overall": "live"}})
        self.rows_by_skill = {"omega-variant-1": [{"strategyId": "v1", "strategyWalletAddress": "0xv", "status": "ACTIVE"}]}
        out, code = self._run("omega")
        self.assertEqual(code, 2)
        self.assertIn("close.py omega-variant-1", out)
        self.assertEqual(self.closed, [])

    def test_a_retry_after_a_failed_latest_job_read_keeps_the_settled_attempts_variant_job(self):
        # runtime#1240 review 6431464845: the exact read is checkpointed, the separate latest-job read fails;
        # the retry skips the settled attempt and the latest job is another request's. The variant must hold.
        _root, rid = self._seed_open_request()
        _journal.record_attempt("omega", rid, {"attemptId": "att-a", "sentAt": "2026-10-28T00:00:00.000Z", "byId": True})
        variant_job = _gw("ok", payload={"meta": {"deployId": "dpl-v", "packageId": "omega-variant-1", "requestId": rid},
                                         "state": {"status": "done", "overall": "live"}})
        latest = {"answer": _gw("error", message="journal dpl-deadbeef could not be read")}

        def _route(method, params=None, rpc_timeout_ms=None, timeout_s=None):
            p = params or {}
            if p.get("attemptId") == "att-a" or p.get("deployId") == "dpl-v":
                return variant_job
            return latest["answer"]
        _cli.gateway_call = _route
        self.rows_by_skill = {"omega-variant-1": [{"strategyId": "v1", "strategyWalletAddress": "0xv", "status": "ACTIVE"}]}
        _out, code = self._run("omega")
        self.assertNotEqual(code, 0)                              # the failed latest read holds the first close
        self.assertEqual(self.closed, [])
        attempt = next(a for a in (_journal.read("omega") or {}).get("attempts", []) if a.get("attemptId") == "att-a")
        self.assertEqual(attempt.get("settled"), "done")
        self.assertEqual(attempt.get("deployId"), "dpl-v")       # the attribution is kept with the checkpoint
        latest["answer"] = _gw("ok", payload={"meta": {"deployId": "dpl-x", "packageId": "omega", "requestId": "dpl-req-other"},
                                              "state": {"status": "done", "overall": "live"}})
        out, code = self._run("omega")                            # storage recovered; a newer, unrelated job is latest
        self.assertEqual(code, 2)
        self.assertIn("close.py omega-variant-1", out)
        self.assertEqual(self.closed, [])

    def _pruned_take_live_checkpoint(self, **checkpoint):
        """An open take-live request whose attempt an earlier close settled (`checkpoint`), the job's history
        since pruned, and an unrelated finished job latest."""
        _root, rid = self._seed_open_request()
        _journal.record_attempt("omega", rid, {"attemptId": "att-a", "sentAt": "2026-10-28T00:00:00.000Z", "byId": True,
                                               "fromSimulationId": "sim-1", "settled": "done", **checkpoint})
        gone = _gw("refused", message="[NOT_FOUND] No history is kept for deploy dpl-v on this agent: its journal was pruned or never written.")
        latest = _gw("ok", payload={"meta": {"deployId": "dpl-x", "packageId": "omega", "requestId": "dpl-req-other"},
                                    "state": {"status": "done", "overall": "live"}})
        _cli.gateway_call = lambda method, params=None, rpc_timeout_ms=None, timeout_s=None: \
            gone if (params or {}).get("deployId") == "dpl-v" else latest
        self.rows_by_skill = {"omega-variant-1": [{"strategyId": "v1", "strategyWalletAddress": "0xv", "status": "ACTIVE"}]}

    def test_a_variant_the_start_scan_first_discovers_is_checked_before_the_close_settles(self):
        # runtime#1240 review 6432275942: the take-live attempt is uncheckpointed; only the scan finds its variant job.
        _root, rid = self._seed_open_request()
        _journal.record_attempt("omega", rid, {"attemptId": "att-a", "sentAt": "2026-10-28T00:00:00.000Z", "byId": True,
                                               "fromSimulationId": "sim-1"})
        variant_job = _gw("ok", payload={"meta": {"deployId": "dpl-v", "packageId": "omega-variant-1", "requestId": rid},
                                         "state": {"status": "done", "overall": "live"}})
        latest = _gw("ok", payload={"meta": {"deployId": "dpl-x", "packageId": "omega", "requestId": "dpl-req-other"},
                                    "state": {"status": "done", "overall": "live"}})
        _cli.gateway_call = lambda method, params=None, rpc_timeout_ms=None, timeout_s=None: \
            variant_job if (params or {}).get("attemptId") == "att-a" or (params or {}).get("deployId") == "dpl-v" else latest
        self.rows = [{"strategyId": "s1", "strategyWalletAddress": "0xabc", "status": "ACTIVE"}]
        self.rows_by_skill = {"omega-variant-1": [{"strategyId": "v1", "strategyWalletAddress": "0xv", "status": "ACTIVE"}]}
        out, _code = self._run("omega")
        self.assertEqual(self.closed, ["s1"])
        self.assertIn("omega-variant-1", out)
        self.assertIsNone((_journal.read("omega") or {}).get("resolved"))

    def test_a_close_that_finds_the_named_package_live_does_not_settle_the_start_while_its_variant_is_live(self):
        # runtime#1240 review 6431998595: the dispatch path settled the START before checking the variant.
        self._pruned_take_live_checkpoint(deployId="dpl-v", jobPackageId="omega-variant-1")
        self.rows = [{"strategyId": "s1", "strategyWalletAddress": "0xabc", "status": "ACTIVE"}]
        out, _code = self._run("omega")
        self.assertEqual(self.closed, ["s1"])                     # the named package's own strategy is closed
        self.assertIn("omega-variant-1", out)
        self.assertIsNone((_journal.read("omega") or {}).get("resolved"))   # the START stays open

    def test_a_settled_take_live_whose_job_history_is_gone_still_holds_with_its_recorded_variant(self):
        # runtime#1240 r4994348626: the checkpoint keeps the variant's package id; the pruned job no longer names it.
        self._pruned_take_live_checkpoint(deployId="dpl-v", jobPackageId="omega-variant-1")
        out, code = self._run("omega")
        self.assertEqual(code, 2)
        self.assertIn("close.py omega-variant-1", out)
        self.assertEqual(self.closed, [])

    def test_a_settled_take_live_whose_job_and_variant_are_both_unknown_holds_until_it_can_be_checked(self):
        # runtime#1240 r4994348626: no package identity was kept (an older checkpoint): teardown stays open.
        self._pruned_take_live_checkpoint(deployId="dpl-v")
        out, code = self._run("omega")
        self.assertEqual(code, 2)
        self.assertIn("NOT torn down", out)
        self.assertIn("dpl-v", out)
        self.assertEqual(self.closed, [])

    def test_a_start_acknowledged_during_a_sweep_that_closes_a_stranded_runtime_holds_the_teardown(self):
        # Review 6426389379: the sweep finds a stranded runtime, so the close takes the dispatch path.
        _root, rid = self._seed_open_request()
        _journal.resolve("omega", rid, "dpl-1")
        self.jobs = {"dpl-1": self._job("dpl-1", "omega", "done"), "dpl-2": self._job("dpl-2", "omega", "done")}
        self.rows = [self._CLOSED_ROW]

        def sweep(*_a, **_k):
            _journal.write("omega", {"packageId": "omega", "requestId": "dpl-req-20261219T000000Z-0000beef",
                                     "sentAt": "2026-12-19T00:00:00Z", "resolved": "dpl-2"})
            return [("omega[1]", self._CLOSED_ROW)], []
        self.addCleanup(setattr, close, "_sweep_targets", close._sweep_targets)
        close._sweep_targets = sweep
        out, code = self._run("omega")
        self.assertEqual(code, 2)
        self.assertIn("pending", out)

    def _sweep_finds_a_stranded_runtime(self, during=None):
        def sweep(*_a, **_k):
            if during is not None:
                during()
            return [("omega[1]", self._CLOSED_ROW)], []
        self.addCleanup(setattr, close, "_sweep_targets", close._sweep_targets)
        close._sweep_targets = sweep

    def test_a_start_recorded_during_the_sweep_is_never_settled_by_its_close(self):
        # Inline 5004718533: the late START's job finishes before the settle; the sweep handled only the inventory.
        _root, rid = self._seed_open_request()
        self.rows = [self._CLOSED_ROW]
        self.job_status = _gw("ok", payload={"meta": {"deployId": "dpl-late", "packageId": "omega", "requestId": rid},
                                             "state": {"status": "done", "overall": "live"}})
        self._sweep_finds_a_stranded_runtime(lambda: _journal.record_attempt(
            "omega", rid, {"attemptId": "att-late", "sentAt": "2026-10-28T00:00:01.000Z"}))
        out, code = self._run("omega")
        self.assertEqual(code, 2)
        self.assertIn("pending", out)
        self.assertIsNone(_journal.read("omega")["resolved"])

    def test_a_sweeps_own_settlement_does_not_read_as_a_start_recorded_meanwhile(self):
        # Inline 5004718533: no competing process; the close's own settle changes `resolved`.
        _root, rid = self._seed_open_request()
        self.rows = [self._CLOSED_ROW]
        self.job_status = _gw("ok", payload={"meta": {"deployId": "dpl-1", "packageId": "omega", "requestId": rid},
                                             "state": {"status": "done", "overall": "live"}})
        self._sweep_finds_a_stranded_runtime()
        out, code = self._run("omega")
        self.assertEqual(code, 0, out)
        self.assertEqual(_journal.read("omega")["resolved"], "closed-by-close.py")

    def _take_live_open_request(self, settled=None):
        """An open take-live request whose one tagged attempt is checkpointed as `settled` (None: not yet)."""
        _root, rid = self._seed_open_request()
        _journal.record_attempt("omega", rid, {"attemptId": "att-a", "sentAt": "2026-10-28T00:00:00.000Z", "byId": True,
                                               "fromSimulationId": "sim-1", **({"settled": settled} if settled else {})})
        return rid

    def _route(self, by_attempt, by_deploy, latest):
        def route(method, params=None, rpc_timeout_ms=None, timeout_s=None):
            p = params or {}
            if p.get("attemptId") == "att-a":
                return by_attempt
            if p.get("deployId") == "dpl-v":
                return by_deploy
            return latest
        _cli.gateway_call = route

    _UNRELATED_LATEST = _gw("ok", payload={"meta": {"deployId": "dpl-x", "packageId": "omega", "requestId": "dpl-req-other"},
                                           "state": {"status": "done", "overall": "live"}})
    _VARIANT_LIVE = {"omega-variant-1": [{"strategyId": "v1", "strategyWalletAddress": "0xv", "status": "ACTIVE"}]}

    def test_a_checkpoint_settled_without_its_job_is_read_again_by_its_attempt(self):
        # Inline 5004718555: a predecessor wrote only `settled`; the job is still kept and runs under the variant.
        rid = self._take_live_open_request(settled="done")
        job = _gw("ok", payload={"meta": {"deployId": "dpl-v", "packageId": "omega-variant-1", "requestId": rid},
                                 "state": {"status": "done", "overall": "live"}})
        self._route(job, job, self._UNRELATED_LATEST)
        self.rows_by_skill = self._VARIANT_LIVE
        out, code = self._run("omega")
        self.assertEqual(code, 2)
        self.assertIn("close.py omega-variant-1", out)
        self.assertEqual(self.closed, [])
        self.assertIsNone(_journal.read("omega")["resolved"])

    def _unattributed_take_live_holds(self, settled):
        # The simulation record does not name the package either.
        gone = _gw("refused", message="[NOT_FOUND] No START with request id x (attempt att-a) is recorded on this agent.")
        self._take_live_open_request(settled=settled)
        self._route(gone, gone, self._UNRELATED_LATEST)
        out, code = self._run("omega")
        self.assertEqual(code, 2, out)
        self.assertIn("NOT torn down", out)
        self.assertIn("variant", out)
        self.assertIsNone(_journal.read("omega")["resolved"])

    def test_a_settled_only_checkpoint_whose_job_is_pruned_keeps_the_teardown_pending(self):
        # Inline 5004718555
        self._unattributed_take_live_holds("done")

    def test_a_take_live_whose_creator_job_is_pruned_without_a_checkpoint_keeps_the_teardown_pending(self):
        # Inline 5004718555
        self._unattributed_take_live_holds(None)

    def test_an_unknown_variant_hold_in_a_preview_offers_no_live_close(self):
        # Inline 5004718578
        self._pruned_take_live_checkpoint(deployId="dpl-v")
        out, code = self._run("omega", "--dry-run")
        self.assertEqual(code, 2)
        self.assertIn("NOT torn down", out)
        lines = [l for l in out.splitlines() if "close.py" in l]
        self.assertTrue(lines, out)
        for line in lines:
            for cmd in line.split("close.py")[1:]:
                self.assertIn("--dry-run", cmd.split(";")[0], line)

    def _acked_take_live(self, job):
        _root, rid = self._seed_open_request()
        entry = _journal.read("omega")
        entry["paramsKey"]["fromSimulationId"] = "sim-1"
        _journal.write("omega", entry)
        _journal.resolve("omega", rid, "dpl-v")
        self._route(job, job, self._UNRELATED_LATEST)
        return rid

    def test_an_older_receipt_clears_once_its_variant_is_confirmed_closed(self):
        # Inline 5004718590: an acknowledgement that kept no package, its job since pruned. The simulation
        # it took live names the package.
        gone = _gw("refused", message="[NOT_FOUND] No history is kept for deploy dpl-v on this agent.")
        self._acked_take_live(gone)
        self.sim_rows = [{"strategyId": "sim-1", "skillName": "omega-variant-1", "status": "CLOSED"}]
        self.rows_by_skill = self._VARIANT_LIVE
        out, code = self._run("omega")
        self.assertEqual(code, 2)
        self.assertIn("close.py omega-variant-1", out)
        self.rows_by_skill = {"omega-variant-1": [dict(self._VARIANT_LIVE["omega-variant-1"][0], status="CLOSED")]}
        out, code = self._run("omega")
        self.assertEqual(code, 0, out)

    def test_a_receipts_variant_read_while_its_job_is_kept_survives_the_prune(self):
        # Inline 5004718590: the close that reads the job keeps the package on the receipt.
        job = _gw("ok", payload={"meta": {"deployId": "dpl-v", "packageId": "omega-variant-1", "requestId": "r"},
                                 "state": {"status": "done", "overall": "live"}})
        self._acked_take_live(job)
        self.rows_by_skill = {"omega-variant-1": []}
        _out, code = self._run("omega")
        self.assertEqual(code, 0)
        self.assertEqual(_journal.read("omega").get("jobPackageId"), "omega-variant-1")
        gone = _gw("refused", message="[NOT_FOUND] No history is kept for deploy dpl-v on this agent.")
        self._route(gone, gone, self._UNRELATED_LATEST)
        self.rows_by_skill = self._VARIANT_LIVE
        out, code = self._run("omega")
        self.assertEqual(code, 2)
        self.assertIn("close.py omega-variant-1", out)

    _HELD = {"capabilities": {"deployStatusSettlement": True},
             "settlement": {"settleable": False, "why": "it recorded a LIVE strategy not confirmed closed: 7d3f (ACTIVE)"}}

    def test_the_runtimes_settlement_hold_keeps_an_acknowledged_jobs_teardown_pending(self):
        # Inline 5004718601: the acknowledged-job route.
        for held, want in ((self._HELD, 2), ({}, 0)):
            _root, rid = self._seed_open_request()
            _journal.resolve("omega", rid, "dpl-1")
            self.jobs = {"dpl-1": _gw("ok", payload={"meta": {"deployId": "dpl-1", "packageId": "omega", "requestId": rid},
                                                     "state": {"status": "done", "overall": "live"}, **held})}
            out, code = self._run("omega")
            self.assertEqual(code, want, out)
            if held:
                self.assertIn("7d3f", out)
                self.assertIn("NOT torn down", out)

    def test_the_runtimes_settlement_hold_keeps_a_legacy_latest_job_read_pending(self):
        # Inline 5004718601: an untagged receipt read through the agent's latest job, and no receipt at all.
        for held, want in ((self._HELD, None), ({}, "closed-by-close.py")):
            _root, rid = self._seed_open_request()
            self.job_status = _gw("ok", payload={"meta": {"deployId": "dpl-1", "packageId": "omega", "requestId": rid},
                                                 "state": {"status": "done", "overall": "live"}, **held})
            out, code = self._run("omega")
            self.assertEqual(_journal.read("omega")["resolved"], want, out)
            self.assertEqual(code, 2 if held else 0, out)
        for held, want in ((self._HELD, 2), ({}, 0)):
            self._no_journal()
            self.job_status = _gw("ok", payload={"meta": {"deployId": "dpl-1", "packageId": "omega", "requestId": "dpl-req-x"},
                                                 "state": {"status": "done", "overall": "live"}, **held})
            out, code = self._run("omega")
            self.assertEqual(code, want, out)

    def test_a_running_deploy_of_another_package_does_not_hold_this_close(self):
        _root, rid = self._seed_open_request()
        _journal.resolve("omega", rid, "dpl-1")
        self.job_status = _gw("ok", payload={"meta": {"deployId": "dpl-x", "packageId": "other", "requestId": "dpl-req-x"},
                                             "state": {"status": "running", "phase": "create"}})
        self.rows = []
        _out, code = self._run("omega")
        self.assertEqual(code, 0)

    def test_a_checkpointed_job_the_runtime_now_holds_keeps_the_teardown_pending(self):
        # Inline 5005670349: the attempt was checkpointed on an earlier close; by deploy id the job now withholds
        # settlement, while an unrelated latest job finishes the START scan. Older runtimes keep the fallback.
        for rows, held in (([], True), ([self._ACTIVE_ROW], True), ([], False)):
            _root, rid = self._seed_open_request()
            _journal.record_attempt("omega", rid, {"attemptId": "att-a", "sentAt": "2026-10-28T00:00:00.000Z", "byId": True,
                                                   "settled": "interrupted", "deployId": "dpl-c", "jobPackageId": "omega"})
            job = _gw("ok", payload={"meta": {"deployId": "dpl-c", "packageId": "omega", "requestId": rid},
                                     "state": {"status": "interrupted"},
                                     **(self._HELD if held else {})})
            self.jobs, self.job_status, self.rows = {"dpl-c": job}, self._UNRELATED_LATEST, rows
            out, code = self._run("omega")
            if held:
                self.assertEqual(code, 2, out)
                self.assertIn("7d3f", out)
                self.assertIsNone(_journal.read("omega")["resolved"], out)
            else:
                self.assertEqual(code, 0, out)
                self.assertEqual(_journal.read("omega")["resolved"], "closed-by-close.py")

    def test_a_variant_close_command_keeps_the_ref_whatever_its_spelling(self):
        # Inline 5005670369: a ref equal to the package id is not the package argument.
        for ref in (["--ref", "omega"], ["--ref=omega"]):
            _root, rid = self._seed_open_request()
            _journal.resolve("omega", rid, "dpl-v")
            self.jobs = {"dpl-v": self._job("dpl-v", "omega-variant-1", "done")}
            self.rows_by_skill = self._VARIANT_LIVE
            out, code = self._run("omega", *ref, "--dry-run")
            self.assertEqual(code, 2)
            argv = self._variant_command(out, "Next: ")
            self.assertEqual(argv[2:], ["omega-variant-1", *ref, "--dry-run"], out)

    def test_a_close_that_leaves_something_live_or_refuses_keeps_the_request_open(self):
        # strategy_close submit fails → the strategy stays live (exit 2, "failed").
        _root, _rid = self._seed_open_request()
        self.rows = [self._ACTIVE_ROW]

        class _FailingMCP:
            def mcp_call(self, name, timeout=None, **kw):
                raise close.MCPError("backend down")
        close.MCPClient = _FailingMCP          # tearDown restores MCPClient and the _cli stubs
        _out, code = self._run("omega")
        self.assertEqual(code, 2)
        self.assertIsNone(_journal.read("omega")["resolved"])
        # An unreadable runtime inventory refuses: nothing closed, the request stays open.
        _cli.list_runtimes_or_none = lambda *a, **k: None
        with self.assertRaises(SystemExit), contextlib.redirect_stdout(io.StringIO()):
            close.main(["close.py", "omega"])
        self.assertIsNone(_journal.read("omega")["resolved"])

    def test_closing_one_instance_keeps_the_request_open(self):
        _root, _rid = self._seed_open_request()
        self.rows = [self._ACTIVE_ROW]
        # `--instance` maps through the inventory read: the instance's runtime is on the open wallet,
        # so the instance close really triggers (not the "can't map" refusal) and the guard in
        # `_close_open_request` is what keeps the package's START request open.
        status_read = _cli.gateway_call
        _cli.gateway_call = lambda method, *a, **k: (
            {"kind": "ok", "payload": {}, "message": "", "rc": 0, "elapsed": 0}
            if method == "senpi.deleteRuntime" else status_read(method, *a, **k))
        gone = iter([[{"name": "omega-main", "wallet": "0xabc"}], []])   # listed, then gone
        _cli.list_runtimes_or_none = lambda *a, **k: next(gone, [])
        out, code = self._run("omega", "--instance", "main")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.closed, ["s1"])                  # the instance close went out
        self.assertIsNone(_journal.read("omega")["resolved"])

    def test_poll_after_a_completed_close_reports_closed(self):
        """THE defect: this is the terminal poll and it must say `closed`, not the all-clear."""
        self.rows = [self._CLOSED_ROW]
        out, code = self._run("omega")
        self.assertEqual(code, 0)
        self.assertIn("closed", out.lower())
        self.assertNotIn("no OPEN strategies to close", out)

    def test_a_package_never_deployed_here_does_not_claim_closed(self):
        """The other half of the ambiguity — absence must not render as a completed close."""
        self.rows = []
        out, code = self._run("omega")
        self.assertEqual(code, 0)
        self.assertNotIn("closed.", out)
        self.assertIn("no strategies", out.lower())

    def test_the_two_outcomes_do_not_print_the_same_thing(self):
        """Whatever the wording, a caller must be able to tell them apart — that is the whole bug."""
        self.rows = [self._CLOSED_ROW]
        closed_out, _ = self._run("omega")
        self.rows = []
        never_out, _ = self._run("omega")
        self.assertNotEqual(closed_out.strip(), never_out.strip())

    def test_a_live_strategy_still_closes_normally(self):
        """Regression guard: the fix must not touch the path that actually has work to do."""
        self.rows = [self._ACTIVE_ROW]
        out, code = self._run("omega")
        self.assertEqual(code, 0)
        self.assertEqual(self.closed, ["s1"])
        self.assertIn("closing", out.lower())

    def test_an_unreadable_second_read_refuses_rather_than_claiming_closed(self):
        """Money-path guard, same rule as `_read_or_refuse`: "couldn't read it" must never render as a
        finished close, or the agent redeploys over a strategy that may still be live and funded."""
        self.rows = [self._CLOSED_ROW]
        self.unreadable = True
        out, code = self._run("omega")
        self.assertNotEqual(code, 0)
        self.assertNotIn("closed.", out)

    def test_a_never_closed_dead_package_names_its_statuses(self):
        """Rows exist, none LIVE — but FAILED/TERMINATED means no close ever ran here.

        Printing a bare `closed.` would read as "the close you polled for just completed" to an
        agent that never issued one. Naming the terminal statuses keeps the two distinguishable.
        """
        self.rows = [{"strategyId": "s1", "strategyWalletAddress": "0xabc", "status": "FAILED"},
                     {"strategyId": "s2", "strategyWalletAddress": "0xdef", "status": "TERMINATED"}]
        out, code = self._run("omega")
        self.assertEqual(code, 0)
        self.assertIn("FAILED", out)
        self.assertIn("TERMINATED", out)
        self.assertNotIn("no strategies", out.lower())   # they DO exist — not the absent case

    def test_a_settled_close_says_so_without_inventing_a_status(self):
        self.rows = [self._CLOSED_ROW]
        out, code = self._run("omega")
        self.assertEqual(code, 0)
        self.assertIn("CLOSED", out)
        self.assertNotIn("FAILED", out)

    def test_dry_run_still_touches_no_mcp(self):
        self.rows = [self._CLOSED_ROW]
        self._run("omega", "--dry-run")
        self.assertEqual(self.closed, [])


class StrandedRuntimeSweep(unittest.TestCase):
    """A strategy closed outside close.py (the app, a raw strategy_close) is terminal, so the LIVE read
    misses it, but its runtime keeps ticking against the emptied wallet. Seen 2026-10-21: a strategy
    closed from the app kept its scanner emitting OPEN_POSITION against a $0 wallet until the runtime
    was deleted by hand. close.py now stops that runtime and never re-sends strategy_close."""

    setUp = MainPackagePollReportsClosed.setUp
    tearDown = MainPackagePollReportsClosed.tearDown
    _run = MainPackagePollReportsClosed._run
    _CLOSED_ROW = MainPackagePollReportsClosed._CLOSED_ROW

    def _box(self, runtimes, every):
        self.deletes = []
        self.inventory = list(runtimes)
        outer = self

        def _gateway(method, params=None, rpc_timeout_ms=None, timeout_s=None):
            if method == "senpi.deleteRuntime":
                outer.deletes.append(params["id"])
                outer.inventory = [r for r in outer.inventory if r["name"] != params["id"]]
                return _gw("ok", payload={"deleted": True})
            if method == "senpi.deploy.status":
                return outer.job_status
            raise AssertionError(f"unexpected gateway call {method!r}")
        _cli.gateway_call = _gateway
        _cli.list_runtimes_or_none = lambda *a, **k: list(outer.inventory)
        orig = _cli.list_strategies_or_none
        self.addCleanup(setattr, _cli, "list_strategies_or_none", orig)
        _cli.list_strategies_or_none = (lambda mcp, timeout=15, statuses=None, why=None, simulation=False:
                                         [] if simulation else list(every))

    def test_close_one_sweep_stops_the_runtime_of_a_closed_strategy_and_sends_nothing(self):
        self._box([{"name": "omega-main", "wallet": "0xabc"}], [])
        rec = close.close_one("omega[1]", self._CLOSED_ROW, [{"name": "omega-main", "wallet": "0xabc"}],
                              False, lambda m: None, sweep=True)
        self.assertEqual((rec["status"], rec["runtime"]), ("closed", "stopped"))
        self.assertEqual(self.deletes, ["omega-main"])
        self.assertEqual(self.closed, [])

    def test_package_poll_deletes_the_runtime_left_by_an_app_close(self):
        self.rows = [dict(self._CLOSED_ROW, skillName="omega")]
        self._box([{"name": "omega-main", "wallet": "0xabc"}], self.rows)
        out, code = self._run("omega")
        self.assertEqual(code, 0)
        self.assertEqual(self.deletes, ["omega-main"])
        self.assertEqual(self.closed, [])                     # strategy_close is never re-sent
        self.assertIn("omega v1.0.0: closed", out)

    def test_a_wallet_an_open_strategy_uses_keeps_its_runtime(self):
        """The runtime on a wallet that an open strategy now uses may belong to the live one."""
        self.rows = [dict(self._CLOSED_ROW, skillName="omega")]
        live = {"strategyId": "s9", "strategyWalletAddress": "0xABC", "status": "ACTIVE", "skillName": "other"}
        self._box([{"name": "other-main", "wallet": "0xabc"}], self.rows + [live])
        out, code = self._run("omega")
        self.assertEqual(code, 0)
        self.assertEqual(self.deletes, [])
        self.assertEqual(self.closed, [])

    def test_all_with_nothing_live_sweeps_closed_strategies_only(self):
        every = [dict(self._CLOSED_ROW, skillName="omega"),
                 {"strategyId": "s2", "strategyWalletAddress": "0xdef", "status": "FAILED", "skillName": "beta"}]
        self._box([{"name": "omega-main", "wallet": "0xabc"}, {"name": "beta-main", "wallet": "0xdef"}], every)
        out, code = self._run("--all")
        self.assertEqual(code, 0)
        self.assertEqual(self.deletes, ["omega-main"])     # FAILED may hold a position its DSL guards
        self.assertEqual(self.closed, [])

    def test_no_runtime_left_reads_nothing_more(self):
        self.rows = [dict(self._CLOSED_ROW, skillName="omega")]
        self._box([], self.rows)
        _cli.list_strategies_or_none = lambda *a, **k: self.fail("no inventory, no extra read")
        out, code = self._run("omega")
        self.assertEqual(code, 0)
        self.assertEqual(self.deletes, [])
        self.assertIn("closed", out)

    def test_unreadable_inventory_reports_closed_with_runtimes_not_checked(self):
        """The strategy is closed whatever the inventory read says: no 'NOTHING WAS CLOSED' refusal,
        no delete, and exit 2 so the poll re-runs until the runtimes were checked."""
        self.rows = [dict(self._CLOSED_ROW, skillName="omega")]
        self._box([], self.rows)
        _cli.list_runtimes_or_none = lambda *a, **k: None
        for argv in ("omega", "--all"):
            out, code = self._run(argv)
            self.assertEqual(code, 2, argv)
            self.assertIn("Runtimes not checked", out)
            self.assertNotIn("NOTHING WAS CLOSED", out)
            self.assertEqual(self.deletes, [])
        self.assertIn("omega v1.0.0: closed", self._run("omega")[0])

    def test_a_package_never_deployed_here_reads_no_inventory(self):
        self.rows = []
        self._box([], [])
        _cli.list_runtimes_or_none = lambda *a, **k: self.fail("nothing deployed, no inventory read")
        out, code = self._run("omega")
        self.assertEqual(code, 0)
        self.assertIn("nothing to close", out)



class CloseAllNeedsExpect(unittest.TestCase):
    """An agent asked to close 5 simulations of one batch ran `close.py --all --simulation` and closed
    all 23 on the account (2026-12-09); a closed simulation cannot be resumed. `--all` now closes
    nothing unless `--expect N` equals what it would close."""

    setUp = MainPackagePollReportsClosed.setUp
    tearDown = MainPackagePollReportsClosed.tearDown

    def _sims(self, n, closing=0):
        rows = [{"strategyId": f"simulation-{i:08d}-aaaa", "strategyWalletAddress": f"0x{i:040x}",
                 "status": "CLOSING_POSITIONS" if i < closing else "ACTIVE", "skillName": "dog-wide"}
                for i in range(n)]
        orig = _cli.list_strategies_or_none
        self.addCleanup(setattr, _cli, "list_strategies_or_none", orig)
        _cli.list_strategies_or_none = lambda mcp, timeout=15, statuses=None, why=None, simulation=False: (
            list(rows) if simulation else [])
        orig_blocked = close._simulation_close_blocked
        self.addCleanup(setattr, close, "_simulation_close_blocked", orig_blocked)
        close._simulation_close_blocked = lambda targets: None
        return rows

    def _run(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as ctx:
                close.main(["close.py", *args])
        code = ctx.exception.code
        return out.getvalue() + (code if isinstance(code, str) else ""), code

    def test_all_without_expect_closes_nothing_and_lists_every_target(self):
        rows = self._sims(23)
        out, code = self._run("--all", "--simulation")
        self.assertNotIn(code, (0, None))
        self.assertEqual(self.closed, [])
        self.assertIn("act on these 23 simulations, so NOTHING was closed", out)
        for r in rows:
            self.assertIn(f"close.py --strategy-id {r['strategyId']} --simulation", out)
        self.assertIn("--replaces", out)

    def test_a_wrong_expect_closes_nothing(self):
        self._sims(23)
        out, code = self._run("--all", "--simulation", "--expect", "5")
        self.assertEqual(self.closed, [])
        self.assertIn("--expect 5, but --all would act on these 23", out)

    def test_a_retry_after_a_partial_close_asks_for_the_new_count(self):
        """One of two already closing: the old `--expect 2` refuses and names the new count."""
        rows = self._sims(2, closing=1)
        out, code = self._run("--all", "--simulation", "--expect", "2")
        self.assertEqual(self.closed, [])
        self.assertIn("re-run with --expect 1", out)
        self._run("--all", "--simulation", "--expect", "1")
        self.assertEqual(self.closed, [rows[1]["strategyId"]])

    def test_a_retry_never_picks_up_a_strategy_started_since(self):
        """Confirmed 3; one closed, one still ACTIVE, one new: 2 rows, so `--expect 3` refuses."""
        self._sims(3, closing=1)
        out, code = self._run("--all", "--simulation", "--expect", "3")
        self.assertEqual(self.closed, [])
        self.assertIn("NOTHING was closed", out)

    def test_a_paused_row_counts_and_says_no_close_is_sent(self):
        """close_one stops a PAUSED row's runtime without strategy_close, so it needs the count too."""
        rows = self._sims(2)
        rows[0]["status"] = "PAUSED"
        out, code = self._run("--all", "--simulation")
        self.assertEqual(self.closed, [])
        self.assertIn("PAUSED: its runtime stops, no strategy_close is sent", out)

    def test_dry_run_prints_the_count(self):
        self._sims(2, closing=1)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit):
                close.main(["close.py", "--all", "--simulation", "--dry-run"])
        self.assertIn("needs --expect 1", err.getvalue())
        self.assertEqual(self.closed, [])

    def test_the_right_expect_closes_them_all(self):
        rows = self._sims(3)
        self._run("--all", "--simulation", "--expect", "3")
        self.assertEqual(sorted(self.closed), [r["strategyId"] for r in rows])

    def test_a_poll_rerun_on_closing_rows_needs_no_expect(self):
        self._sims(3, closing=3)
        out, code = self._run("--all", "--simulation")
        self.assertNotIn("NOTHING was closed", out)
        self.assertEqual(self.closed, [])

    def test_dry_run_needs_no_expect(self):
        self._sims(4)
        out, code = self._run("--all", "--simulation", "--dry-run")
        self.assertNotIn("NOTHING was closed", out)
        self.assertEqual(self.closed, [])

    def test_expect_without_all_is_refused(self):
        out, code = self._run("omega", "--expect", "1")
        self.assertIn("--expect goes with --all only", out)


class TheDocumentedDirectRunRunsEveryClass(unittest.TestCase):
    """Inline 5005670375: `python3 tests/test_close.py` (the module docstring) must reach the last classes too."""

    def test_running_the_file_directly_finds_the_last_class(self):
        import subprocess
        r = subprocess.run([sys.executable, str(Path(__file__).resolve()), "CloseSaysSubmittedOnlyAfterTheCallReturns"],
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        self.assertIn("Ran 2 tests", r.stderr)


class CloseOutputSurvivesTheExecDeadline(unittest.TestCase):
    """Review 6425138826's question: OpenClaw reads exec output through a pipe and, at its deadline,
    returns what it read plus "Command timed out". A line close.py printed before the kill must be in it."""

    def test_a_progress_line_printed_before_a_kill_reaches_the_pipe(self):
        import signal
        import subprocess
        scripts = Path(close.__file__).resolve().parent
        child = (
            "import os, runpy, signal, sys, time\n"
            f"sys.path.insert(0, {str(scripts)!r})\n"
            "import _pkg\n"
            "def load(_p):\n"
            "    print('  [main] strategy_close(s1) — submitted, not waiting')\n"
            "    os.kill(os.getpid(), signal.SIGTERM)\n"
            "    time.sleep(5)\n"
            "_pkg.load = load\n"
            "sys.argv = ['close.py', 'omega']\n"
            f"runpy.run_path({str(scripts / 'close.py')!r}, run_name='__main__')\n"
        )
        r = subprocess.run([sys.executable, "-c", child], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           timeout=30, env={**os.environ, "PYTHONUNBUFFERED": ""})
        self.assertEqual(r.returncode, -signal.SIGTERM)
        self.assertIn("strategy_close(s1) — submitted", r.stdout.decode())


class CloseSaysSubmittedOnlyAfterTheCallReturns(unittest.TestCase):
    """Inline r4989267973: with line-buffered output, a kill between the log line and the MCP call must
    not leave a close reported as submitted."""

    def setUp(self):
        self._orig = (close.MCPClient, _cli.list_runtimes_or_none)
        self.addCleanup(lambda: (setattr(close, "MCPClient", self._orig[0]), setattr(_cli, "list_runtimes_or_none", self._orig[1])))
        self.lines = []
        outer = self

        class _FakeMCP:
            def mcp_call(self, name, timeout=None, **kw):
                outer.lines.append(f"CALL {name}")
                if outer.refuse:
                    raise close.MCPError("strategy_close: upstream refused")
                return {"success": True}
        close.MCPClient = _FakeMCP
        self.refuse = False

    def _close(self):
        row = {"strategyId": "s1", "strategyWalletAddress": "0xabc", "status": "ACTIVE"}
        return close.close_one("main", row, [], False, self.lines.append)

    def test_submitting_is_said_before_the_call_and_submitted_after_it(self):
        rec = self._close()
        self.assertEqual(rec["status"], "closing")
        said = [i for i, l in enumerate(self.lines) if "strategy_close(s1)" in l]
        call = self.lines.index("CALL strategy_close")
        self.assertIn("submitting", self.lines[said[0]])
        self.assertLess(said[0], call)
        self.assertTrue(any(i > call and "submitted" in self.lines[i] for i in said))
        self.assertFalse(any("triggered" in l for l in self.lines))

    def test_a_failed_submit_never_says_submitted(self):
        self.refuse = True
        rec = self._close()
        self.assertEqual(rec["status"], "failed")
        self.assertFalse(any("submitted" in l for l in self.lines))


if __name__ == "__main__":
    unittest.main(verbosity=2)
