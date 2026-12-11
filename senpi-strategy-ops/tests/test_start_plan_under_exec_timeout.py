#!/usr/bin/env python3
"""`deploy.py start-plan` must hand the agent its batch before the agent's own exec limit ends it.

On dev an agent ran `start-plan` for 3 variations of a template with exec `timeoutSeconds: 180`. The batch
took about 5 minutes to validate and start all three, and start-plan waited up to 280 s, so OpenClaw sent
SIGTERM (`overall-timeout`) at 181 s. Its stdout was block-buffered into the pipe, so even the line
naming the request was lost. The agent could not read the batch, told the user the third simulation
needed another yes, and tried to start it again, while the runtime started it on its own.

    python3 -m unittest senpi-strategy-ops/tests/test_start_plan_under_exec_timeout.py
"""
# Copyright 2026 Senpi (https://senpi.ai) — Apache-2.0
import contextlib
import io
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

TESTS = Path(__file__).resolve().parent
SCRIPTS = TESTS.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(TESTS))

import _cli      # noqa: E402
import deploy    # noqa: E402
import mcp_client  # noqa: E402
from test_deploy_plan import BATCH, _answer, _batch_quote  # noqa: E402

SIMULATIONS_ON = ["strategy_list", "strategy_create_custom_strategy", "strategy_create_simulation_strategy"]

# The shortest exec limit an agent put on start-plan on dev killed it 113 s after it began.
SHORTEST_AGENT_LIMIT_S = 113


def _gateway(calls):
    def call(method, params=None, rpc_timeout_ms=None, timeout_s=None):
        params = dict(params or {})
        calls.append(method)
        if method == BATCH:
            if params.get("dryRun"):
                return _batch_quote(params)
            return _answer("ok", {"requestId": params["requestId"], "dryRun": False, "rows": [
                {"label": v["label"], "status": "started", "phase": "validating"} for v in params["variants"]]})
        if method == "senpi.simulations.batchStatus":
            return _answer("ok", {"requestId": params["requestId"], "rows": [
                {"label": "as-designed", "status": "started", "phase": "validating"}]})
        if method == "sessions.list":
            return _answer("ok", {"sessions": [{"key": "agent:main:dashboard:x", "lastInteractionAt": time.time() * 1000}]})
        if method == "senpi.getHealthStatus":
            return _answer("ok", {"deploy": {"capabilities": {}}})
        raise AssertionError(f"unexpected gateway call {method}")
    return call


class AStartPlanReturnsInsideTheAgentsExecLimit(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.root = Path(tmp)
        patches = [mock.patch.dict(os.environ, {"SENPI_STRATEGIES_DIR": tmp}),
                   mock.patch.object(_cli, "gateway_call", _gateway([])),
                   mock.patch.object(mcp_client.MCPClient, "list_tools", lambda self, *a, **k: list(SIMULATIONS_ON),
                                     create=True)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                deploy._main(["deploy.py", *argv])
                code = 0
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def test_a_batch_still_starting_returns_pending_well_before_the_limit(self):
        code, _out, err = self._main("plan", "hawk", "--design", "d", "--trades", "t",
                                     "--variant", "lev3|leverage=3|less")
        self.assertEqual(code, 0, err)
        for rec in (self.root / deploy.PLAN_RECORD_DIR).glob("*.json"):
            data = json.loads(rec.read_text())
            data["at"] -= getattr(deploy, "PLAN_MIN_GAP_S", 0) + 1
            rec.write_text(json.dumps(data))

        clock = [1000.0]
        with mock.patch.object(deploy.time, "monotonic", lambda: clock[0]), \
                mock.patch.object(deploy.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s)):
            code, out, err = self._main("start-plan", "hawk", "--user-said-yes")
        self.assertEqual(code, deploy.EXIT_PENDING, out + err)
        self.assertLessEqual(clock[0] - 1000.0, SHORTEST_AGENT_LIMIT_S - 20)
        request = out.split("Started the plan as request ", 1)[1].split(".", 1)[0]
        self.assertIn(f"deploy.py batch-wait {request}", out)


CHILD = textwrap.dedent("""
    import json, os, runpy, sys, time
    sys.path[:0] = [{scripts!r}, {tests!r}]
    import _cli, deploy
    import mcp_client
    from test_start_plan_under_exec_timeout import SIMULATIONS_ON, _gateway
    _cli.gateway_call = _gateway([])
    mcp_client.MCPClient.list_tools = lambda self, *a, **k: list(SIMULATIONS_ON)
    with open(os.devnull, "w") as quiet:
        out, sys.stdout = sys.stdout, quiet
        try:
            deploy.main(["deploy.py", "plan", "hawk", "--design", "d", "--trades", "t"])
        except SystemExit:
            pass
        sys.stdout = out
    for rec in (deploy.Path(os.environ["SENPI_STRATEGIES_DIR"]) / deploy.PLAN_RECORD_DIR).glob("*.json"):
        data = json.loads(rec.read_text()); data["at"] -= getattr(deploy, "PLAN_MIN_GAP_S", 0) + 1
        rec.write_text(json.dumps(data))
    _cli.gateway_call, _sleep = _gateway([]), time.sleep
    time.sleep = lambda s: _sleep(min(s, 0.2))
    sys.argv = [deploy.__file__, "start-plan", "hawk", "--user-said-yes"]
    runpy.run_path(deploy.__file__, run_name="__main__")
""")


class ItsRequestLineSurvivesASigterm(unittest.TestCase):
    """OpenClaw reads exec output through a pipe and ends an over-limit exec with SIGTERM."""

    def test_the_request_line_is_in_the_pipe_before_the_kill(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        script = Path(tmp) / "child.py"
        script.write_text(CHILD.format(scripts=str(SCRIPTS), tests=str(TESTS)))
        child = subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 env={**os.environ, "SENPI_STRATEGIES_DIR": tmp})
        self.addCleanup(child.wait)
        self.addCleanup(lambda: child.poll() is None and child.kill())
        seen, deadline = b"", time.monotonic() + 15
        while b"Started the plan" not in seen and time.monotonic() < deadline and child.poll() is None:
            if select.select([child.stdout], [], [], 0.5)[0]:
                seen += os.read(child.stdout.fileno(), 4096)
        self.assertIsNone(child.poll(), "start-plan should still be waiting on the batch")
        child.send_signal(signal.SIGTERM)
        child.wait(10)
        self.assertIn("Started the plan as request plan-hawk-", seen.decode(),
                      "the request line had not reached the pipe while start-plan waited")


if __name__ == "__main__":
    unittest.main()
