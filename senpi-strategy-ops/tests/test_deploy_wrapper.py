#!/usr/bin/env python3
"""Hermetic unit tests for the deploy.py wrapper's drive-the-verb loop.

No openclaw, no MCP, no network — `_cli._spawn` (the process spawn under both `run_cli` and
`gateway_call`) is stubbed, so every gateway answer goes through the REAL classifier, and every input
is a plain dict. The loop these tests pin is the one that broke in review: the wrapper polls
`senpi.deploy.status` with the EXPLICIT deployId, so a controller that answers an id-addressed running job with `interrupted`
would make every wrapper-driven deploy exit within seconds of starting. Run:

    python3 senpi-strategy-ops/tests/test_deploy_wrapper.py
"""
# Copyright 2026 Senpi (https://senpi.ai) — Apache-2.0
import contextlib
import io
import json
import re
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import _cli    # noqa: E402
import deploy  # noqa: E402


def _args(**kw):
    base = dict(budget=None, decision_model=None, tick_wait=None, max_wait=60,
                json=False, dry_run=False)
    base.update(kw)
    return types.SimpleNamespace(**base)


def _pkg(dir_="/pkg/spider", pid="spider", instances=()):
    return types.SimpleNamespace(dir=dir_, id=pid, version="1.0.0", instances=list(instances))


def _inst(name="main", runtime_name=None, pid="spider"):
    """A package instance as `verify` reads it: its name, and the runtime id its runtime.yaml declares."""
    return types.SimpleNamespace(name=name, runtime_name=runtime_name or f"{pid}-{name}")


# What a box that cannot run `senpi deploy …` ACTUALLY prints on stderr, keyed by the invocation
# that produces it. NOT hand-written: reproduced against Commander 14.0.3 — the version the runtime
# runs — with a program shaped like `registerSenpiCli` (senpi-trading-runtime
# `src/cli/senpi-commands.ts`: `program.command("senpi")` + `--cheatsheet` option + a root
# `.action()` + the pre-verb subcommands). `CommanderRejectionShapes` below regenerates them
# whenever node and a commander install are available, and holds this table to what it gets.
#
# The root `.action()` (the `--cheatsheet` handler, e8e9661e, every runtime since 2026-03-27) is why
# the first three look nothing like "unknown command": Commander dispatches `deploy status` INTO the
# root action instead of raising unknownCommand.
COMMANDER_REJECTIONS = {
    # `deploy status --json` — the read `verify` makes on every run.
    ("senpi", "deploy", "status", "--json"): "error: unknown option '--json'",
    # `deploy status` — the same read without --json (what `print_status` runs).
    ("senpi", "deploy", "status"):
        "error: too many arguments for 'senpi'. Expected 0 arguments but got 2.",
    # `deploy -p <dir> --budget …` — the START call.
    ("senpi", "deploy", "-p", "/pkg/spider", "--budget", "300", "--json"):
        "error: unknown option '-p'",
}
# The same program WITHOUT a root action — runtimes older than 2026-03-27 — answers all three with
# this, and it is the only shape the pre-round detector could see.
COMMANDER_REJECTION_NO_ROOT_ACTION = "error: unknown command 'deploy'"

# What a plugin-newer-than-openclaw box answers the same read with: the verb RAN, shelled out to
# `openclaw gateway call … --params …` with stderr inherited, and THAT parser rejected a flag the
# plugin passed. Same grammar, same stream, different parser — and here the verb exists, so a job
# may be running. Shape taken from the runtime's `callGatewayJson` + `reportUnreadableGateway`
# (senpi-trading-runtime `src/cli/senpi-commands.ts`).
INNER_GATEWAY_PARSE_ERROR = (
    "error: unknown option '--params'\n"
    "senpi deploy status: the `gateway call` subprocess failed, so nothing was read back — exit 1 "
    "(transport/internal). This says nothing about the deploy itself — if the gateway is up, ask "
    "`senpi deploy status` for the job's real state.")


_COMMANDER_PROBE = r"""
// A program shaped like registerSenpiCli (senpi-trading-runtime src/cli/senpi-commands.ts) with no
// `deploy` command: `senpi` carries --cheatsheet, a root .action(), and the pre-verb subcommands.
const { Command } = require("commander");
const [, , mode, ...args] = process.argv;
const program = new Command();
program.name("openclaw");
const senpi = program.command("senpi");
senpi.description("Senpi runtime");
senpi.option("--cheatsheet", "Print plugin commands cheatsheet");
if (mode === "with-action") senpi.action(() => {});
senpi.command("status").option("-r, --runtime-id <id>").option("--json").action(() => {});
senpi.command("runtime").command("list").action(() => {});
senpi.command("scanner").option("-r, --runtime-id <id>").action(() => {});
// Commander writes the parse error to stderr and exits 1 — read it off the process, exactly as
// `run_cli` does on a real box.
program.parse(["node", "openclaw", ...args]);
"""


def _commander_node_modules():
    """A node_modules carrying commander, or None. The runtime's own install is preferred — these
    strings are only evidence if they come from the version the fleet runs.

    `SENPI_COMMANDER_NODE_MODULES` is how CI points at a fixture it installed itself
    (`npm i commander@14` into any directory, then name that directory's node_modules)."""
    here = Path(__file__).resolve()
    env = os.environ.get("SENPI_COMMANDER_NODE_MODULES")
    for cand in ((Path(env),) if env else ()) + (
            here.parents[3] / "senpi-trading-runtime" / "node_modules",
            here.parents[2] / "node_modules"):
        if (Path(cand) / "commander" / "package.json").is_file():
            return Path(cand)
    return None


class CommanderRejectionShapes(unittest.TestCase):
    """The strings a pre-verb box really prints, and the detector that has to recognise them.

    Since deploy start/status became direct gateway calls, only `update` (`senpi update`, still a
    CLI verb) runs this detector; a missing gateway method answers `unknown method: …` instead.

    The regression: the detector keyed on `unknown command` + the word "deploy", which the fleet
    stopped emitting on 2026-03-27 when `senpi` grew a root `.action()`. Every current box answers
    the deploy-status read with `error: unknown option '--json'` instead — no "deploy" in it at all —
    so the no-verb path was dead code and `verify` rendered COULD NOT CHECK over live packages. The
    test that "covered" it fed a hand-written string no runtime produces, which is why it passed."""

    def test_every_real_rejection_reads_as_the_cli_refusing_the_command(self):
        for argv, text in COMMANDER_REJECTIONS.items():
            self.assertTrue(deploy._cli_rejected_the_command(text), f"{argv}: {text}")
        self.assertTrue(deploy._cli_rejected_the_command(COMMANDER_REJECTION_NO_ROOT_ACTION))

    def test_it_never_swallows_an_answer_that_is_not_a_parser_rejection(self):
        for text in ("[NOT_FOUND] No deploy has been started on this agent.",
                     "[INVALID_REQUEST] unknown option --bogus for deploy",  # the VERB speaking
                     "timed out after 30s: openclaw senpi deploy status",
                     _cli.SPAWN_FAILED_PREFIX + "openclaw",
                     "senpi deploy status: the gateway answered but its response could not be read",
                     '{"deploy": "unknown command in a log payload"}'):   # payload text, not a verdict
            self.assertFalse(deploy._cli_rejected_the_command(text), text)

    def test_the_pinned_strings_are_what_commander_still_prints(self):
        """Regenerates COMMANDER_REJECTIONS from the real library rather than trusting a comment.

        What it pins is COMMANDER's grammar for a `registerSenpiCli`-shaped program — not openclaw's
        actual program configuration, which is not observable from this repo (`showHelpAfterError`,
        `exitOverride` and friends could add lines around the error). The classifier's match is
        line-anchored (`re.M`), so extra lines around it are tolerated; the residual is that these
        are "what such a program prints", not "what openclaw prints".

        The skip is the rot risk: pins that nobody regenerates are how the yargs strings survived.
        Set SENPI_REQUIRE_COMMANDER_PROBE=1 (CI) and a missing toolchain FAILS instead."""
        node_modules = _commander_node_modules()
        if not (shutil.which("node") and node_modules):
            missing = ("the pinned Commander strings were NOT regenerated here: this needs `node` "
                       "and a commander install (a sibling senpi-trading-runtime/node_modules, a "
                       "repo-root one, or SENPI_COMMANDER_NODE_MODULES=<dir>/node_modules after "
                       "`npm i commander@14`). Until then they rest on a comment — which is exactly "
                       "how the previous, fabricated pins survived.")
            if os.environ.get("SENPI_REQUIRE_COMMANDER_PROBE") == "1":
                self.fail(missing)
            self.skipTest(missing)
        root = Path(tempfile.mkdtemp(prefix="commander-probe-"))
        self.addCleanup(shutil.rmtree, root, True)
        (root / "probe.cjs").write_text(_COMMANDER_PROBE)
        env = dict(os.environ, NODE_PATH=str(node_modules))

        def run(mode, argv):
            r = subprocess.run(["node", str(root / "probe.cjs"), mode, *argv],
                               capture_output=True, text=True, env=env, timeout=60)
            return r.stderr.strip()

        for argv, pinned in COMMANDER_REJECTIONS.items():
            self.assertEqual(run("with-action", argv), pinned, argv)
        for argv in COMMANDER_REJECTIONS:
            self.assertEqual(run("no-action", argv), COMMANDER_REJECTION_NO_ROOT_ACTION, argv)


class FakeCli:
    """Stubs `_cli._spawn`: records every argv and replays queued answers.

    `_spawn` is the bottom of BOTH `run_cli` (what still runs a CLI verb: `senpi validate`, `senpi
    update`) and `gateway_call` (deploy start/status, runtime list, health), so a gateway answer here
    goes through the real `gateway_call` classifier. An answer is `(rc, stdout, stderr)` or the full
    `(rc, stdout, stderr, timed_out, spawn_error)`; see TIMEOUT and SPAWN_FAILED."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.timeouts = []

    def __call__(self, args, timeout=60):
        self.calls.append(list(args))
        self.timeouts.append(timeout)
        r = self.responses.pop(0) if self.responses else (0, "", "")
        return tuple(r) if len(r) == 5 else (*r, False, None)

    def argv_for(self, method):
        return [c for c in self.calls if method in c]

    def gateway(self, method=None):
        """`(method, params)` for every runtime call (`senpi call`, or the `openclaw gateway call`
        fallback), optionally only one method's."""
        return [(_gw_method(c), _gw_params(c)) for c in self.calls
                if _gw_method(c) and (method is None or _gw_method(c) == method)]


class AttemptCli(FakeCli):
    """A FakeCli whose queued answer may be a callable `(request id, attempt id) -> answer`, given the
    `requestId` and `attemptId` of the last `senpi.deploy.start` it saw (the runtime echoes them)."""

    rid = att = None

    def __call__(self, args, timeout=60):
        if _gw_method(args) == "senpi.deploy.start":
            p = _gw_params(args)
            self.rid, self.att = p.get("requestId"), p.get("attemptId")
        if self.responses and callable(self.responses[0]):
            self.responses[0] = self.responses[0](self.rid, self.att)
        return super().__call__(args, timeout)


def _gw_method(argv):
    if list(argv[:2]) == ["senpi", "call"]:
        return argv[2]
    return argv[3] if list(argv[:3]) == ["openclaw", "gateway", "call"] else None


def _gw_params(argv):
    return json.loads(argv[argv.index("--params") + 1])


# Our wall clock fired: `_spawn` killed the process group. The request MAY have been sent.
TIMEOUT = (-1, "", "", True, None)
# The CLI never ran. `senpi` not running sent nothing, so the call goes on to `openclaw gateway call`:
# a box with neither answers SPAWN_FAILED twice.
SPAWN_FAILED = (-1, "", "", False, FileNotFoundError())
# The box launcher on a box without the runtime daemon (senpi-agent `scripts/senpi-launcher.sh`).
SENPI_NOT_INSTALLED = (1, "", "senpi: the runtime daemon is not installed on this box yet (it is "
                              "installed on a box running RUNTIME_MODE=daemon)\n")


def _iso(offset_s=0.0):
    """An ISO instant `offset_s` seconds from now, as the runtime writes one (ms, `Z`)."""
    t = time.time() + offset_s
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + f".{int(t % 1 * 1000):03d}Z"


def _ok(payload):
    """A gateway (or CLI) answer: rc 0, the handler's raw payload on stdout."""
    return (0, json.dumps(payload), "")


def _status(snap):
    """A `senpi.deploy.status` answer as the gateway REALLY gives it: rc 0 and the raw snapshot, on
    every job outcome. (The old `openclaw senpi deploy status` CLI exited with the JOB's D-12 code;
    `gateway call` exits 0 for any answered call, so a refused/failed/pending job is still a read.)"""
    return (0, json.dumps(snap), "")


def _refused(message):
    """A gateway `respond(false, …)` as 5.x `gateway call` prints it: rc 1, the message on stderr."""
    return (1, "", f"Gateway call failed: GatewayClientRequestError: {message}\n")


def _refused_10x(message, code="INVALID_REQUEST"):
    """The same answer on OpenClaw 10.x: rc 1, a JSON envelope on STDOUT, nothing on stderr."""
    return (1, json.dumps({"ok": False, "error": {"type": "gateway_request_error", "code": code,
                                                  "message": message}}), "")


def _transport(kind="timeout"):
    """No answer came back (5.x shape): the request MAY have been sent."""
    return (1, "", f"Gateway call failed: GatewayTransportError: gateway {kind} after 30000ms\n"
                   "Gateway target: ws://127.0.0.1:18789\n")


NOT_FOUND = "[NOT_FOUND] No deploy has been started on this agent. Start one with `openclaw senpi deploy -p <dir>`."


class StartDeploy(unittest.TestCase):
    """START is one direct `senpi.deploy.start` gateway call (`_cli.gateway_call`), never the
    `openclaw senpi deploy` CLI verb, whose plugin load costs 30-160 s per call on OpenClaw 10.x."""

    def setUp(self):
        self._real, self._sleep = _cli._spawn, deploy.time.sleep
        self.slept = []
        deploy.time.sleep = self.slept.append

    def tearDown(self):
        _cli._spawn, deploy.time.sleep = self._real, self._sleep

    def _start(self, answers, **kw):
        fake = FakeCli(answers)
        _cli._spawn = fake
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            try:
                out = deploy.start_deploy(_pkg(), _args(**kw), lambda m: None)
            except SystemExit as e:
                out = ("exit", e.code)
        return out, fake, err.getvalue()

    def test_deploy_start_goes_through_openclaw_gateway_call_with_typed_params(self):
        did, fake, _ = self._start([_ok({"deployId": "dpl-a1b2c3d4", "phase": "reconcile"})],
                                   budget=500.0, decision_model="samurai-light", tick_wait=0)
        self.assertEqual(did, "dpl-a1b2c3d4")
        argv = fake.calls[0]
        self.assertEqual(argv[:4], ["senpi", "call", "senpi.deploy.start", "--json"])
        self.assertEqual(argv[argv.index("--timeout") + 1], str(deploy.DEPLOY_START_RPC_MS))
        self.assertEqual(len(fake.calls), 1)                 # answered: no openclaw fallback
        # JSON numbers, never strings: the handler's `readNumber` drops a string and silently runs
        # its default budget. `--max-wait` is the JOB's wallet-ACTIVE budget as well as this
        # script's poll budget, so it is forwarded too.
        self.assertEqual(fake.gateway("senpi.deploy.start"), [("senpi.deploy.start", {
            "packageDir": "/pkg/spider", "budget": 500.0, "decisionModel": "samurai-light",
            "tickWaitSec": 0, "maxWaitSec": 60})])
        self.assertEqual(fake.timeouts, [deploy.DEPLOY_START_WALL_S])

    def test_the_budget_is_rounded_to_cents_and_stays_a_number(self):
        _, fake, _ = self._start([_ok({"deployId": "dpl-1"})], budget=298.504)
        self.assertEqual(fake.gateway()[0][1]["budget"], 298.5)
        self.assertIsInstance(fake.gateway()[0][1]["budget"], float)

    def test_max_wait_reaches_the_job_not_just_the_poll_loop(self):
        _, fake, _ = self._start([_ok({"deployId": "dpl-a1b2c3d4"})], budget=500.0, max_wait=900)
        self.assertEqual(fake.gateway()[0][1]["maxWaitSec"], 900)

    def test_a_non_finite_budget_is_refused_locally_and_nothing_is_sent(self):
        for bad in (float("nan"), float("inf")):
            out, fake, err = self._start([], budget=bad)
            self.assertEqual(out, ("exit", 2))
            self.assertIn("[INVALID_REQUEST] --budget must be a number", err)
            self.assertEqual(fake.calls, [])

    def test_a_relative_package_dir_is_refused_because_the_gateway_would_resolve_it_elsewhere(self):
        fake = FakeCli([])
        _cli._spawn = fake
        with self.assertRaises(SystemExit) as ctx, contextlib.redirect_stderr(io.StringIO()):
            deploy.start_deploy(_pkg(dir_="pkg/spider"), _args(budget=500.0), lambda m: None)
        self.assertEqual(ctx.exception.code, 2)
        self.assertEqual(fake.calls, [])

    def test_a_refused_start_relays_the_gateways_own_text_and_exits_two(self):
        # Both error contracts: 5.x prints the refusal on stderr, 10.x as a JSON envelope on stdout.
        for answer in (_refused("[E_FUNDS_BELOW_FLOOR] Requested $500.00 …"),
                       _refused_10x("[E_FUNDS_BELOW_FLOOR] Requested $500.00 …")):
            out, fake, err = self._start([answer], budget=500.0)
            self.assertEqual(out, ("exit", 2))
            self.assertIn("[E_FUNDS_BELOW_FLOOR] Requested $500.00", err)
            self.assertEqual(len(fake.calls), 1)             # a refusal is final: no status reads

    def test_a_warning_code_or_a_non_taxonomy_error_is_never_a_refusal(self):
        # Only an `[E_…]`-style code that does not start with W_ is a gate saying no. Anything else
        # may have been raised after the job started, so it goes through lost-reply recovery.
        for message in ("[W_SOFT_BUDGET] the budget is below the soft tier", "INTERNAL_ERROR: boom"):
            out, fake, err = self._start([_refused(message)] + [_refused(NOT_FOUND)] * 3, budget=500.0)
            self.assertEqual(out, ("exit", 1))
            self.assertIn("MAY BE RUNNING", err)

    def test_a_spawn_failure_dispatched_nothing_and_does_not_claim_a_job_may_be_running(self):
        out, fake, err = self._start([SPAWN_FAILED, SPAWN_FAILED], budget=500.0)
        self.assertEqual(out, ("exit", 1))
        self.assertIn("NOTHING WAS DISPATCHED", err)
        self.assertNotIn("may be running", err.lower())
        self.assertEqual([c[0] for c in fake.calls], ["senpi", "openclaw"])   # no recovery reads

    def test_a_runtime_without_the_deploy_method_teaches_the_plugin_update(self):
        # `unknown method` means no handler ran: nothing was dispatched. 1, never 2 — no gate said no.
        for answer in (_refused("unknown method: senpi.deploy.start"),
                       _refused_10x("unknown method: senpi.deploy.start")):
            out, fake, err = self._start([answer], budget=500.0)
            self.assertEqual(out, ("exit", 1))
            self.assertIn("NOTHING WAS DISPATCHED", err)
            self.assertIn("Never reinstall the runtime yourself", err)
            self.assertNotIn("plugins install", err)
            self.assertNotIn("may be running", err.lower())
            self.assertEqual(len(fake.calls), 1)

    def test_an_openclaw_that_rejects_the_command_line_dispatched_nothing(self):
        out, fake, err = self._start([SENPI_NOT_INSTALLED, (1, "", "error: unknown option '--params'\n")],
                                     budget=500.0)
        self.assertEqual(out, ("exit", 1))
        self.assertIn("NOTHING WAS DISPATCHED", err)
        self.assertIn("openclaw --version", err)
        self.assertNotIn("plugins install", err)
        self.assertEqual([c[0] for c in fake.calls], ["senpi", "openclaw"])

    def test_a_start_with_no_deploy_id_exits_one_and_says_the_job_may_be_running(self):
        # The gateway ACCEPTED the start but named no deployId, so this wrapper cannot follow it.
        out, _fake, err = self._start([_ok({"state": "running"})], budget=500.0)
        self.assertEqual(out, ("exit", 1))
        self.assertIn("python3 deploy.py status", err)
        self.assertIn("may be running", err.lower())
        self.assertIn("Do not re-run create", err)
        self.assertIn("unknown", err.lower())
        self.assertNotIn("refused", err.lower())          # never "a gate said no"
        self.assertNotIn("nothing was created", err.lower())

    def test_dry_run_prints_the_gateway_command_and_never_calls_anything(self):
        fake = FakeCli([])
        _cli._spawn = fake
        out = io.StringIO()
        with self.assertRaises(SystemExit) as ctx, contextlib.redirect_stdout(out):
            deploy.start_deploy(_pkg(), _args(budget=500.0, dry_run=True), lambda m: None)
        self.assertEqual(ctx.exception.code, 0)
        self.assertEqual(fake.calls, [])
        line = out.getvalue().strip()
        self.assertTrue(line.startswith("planned: senpi call senpi.deploy.start --json "
                                        f"--timeout {deploy.DEPLOY_START_RPC_MS} --params "), line)
        argv = shlex.split(line[len("planned: "):])
        self.assertEqual(_gw_params(argv), {"packageDir": "/pkg/spider", "budget": 500.0,
                                            "maxWaitSec": 60})


class LostStartReply(unittest.TestCase):
    """A START that got no answer (our wall clock, a transport failure, an unreadable or a non-refusal
    error answer) may still have been taken: killing our client does not take back a request the
    gateway already read (RT566-08: a timed-out START funded a wallet after the script exited 1). So
    the script reads `senpi.deploy.status {}` up to 3 times, 3 s apart, and adopts only a job of THIS
    package started after the call; otherwise it says a job MAY BE RUNNING and never re-sends."""

    def setUp(self):
        self._real, self._sleep = _cli._spawn, deploy.time.sleep
        self.slept = []
        deploy.time.sleep = self.slept.append

    def tearDown(self):
        _cli._spawn, deploy.time.sleep = self._real, self._sleep

    @staticmethod
    def _job(package_id="spider", started_offset=1.0, deploy_id="dpl-0000beef"):
        started = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() + started_offset))
        return {"meta": {"deployId": deploy_id, "packageId": package_id, "startedAt": started},
                "state": {"status": "running", "phase": "reconcile"}}

    def _start(self, answers):
        fake = FakeCli(answers)
        _cli._spawn = fake
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            try:
                out = deploy.start_deploy(_pkg(), _args(budget=500.0), lambda m: None)
            except SystemExit as e:
                out = ("exit", e.code)
        return out, fake, err.getvalue()

    def test_a_start_timeout_finds_the_job_started_after_the_call_and_reports_it(self):
        out, fake, err = self._start([TIMEOUT, _status(self._job())])
        self.assertEqual(out, "dpl-0000beef")
        self.assertIn("the START reply was lost, but the gateway took job dpl-0000beef", err)
        self.assertEqual([m for m, _ in fake.gateway()], ["senpi.deploy.start", "senpi.deploy.status"])
        self.assertEqual(fake.gateway("senpi.deploy.status")[0][1], {})   # the agent's last job
        self.assertEqual(self.slept[0], 2)                   # settle after the kill

    def test_a_sigkilled_start_says_out_of_memory_and_when_to_poll_not_poll_now(self):
        kill = (-9, "", _cli.killed_note(-9))
        out, fake, err = self._start([kill, kill, kill, kill])
        self.assertEqual(out, ("exit", _cli.EXIT_OOM))
        self.assertEqual(len(fake.gateway("senpi.deploy.status")), 1)   # a SIGKILLed read ends the reads
        self.assertIn("out of memory", err)
        self.assertIn("do not poll", err)
        self.assertIn("after the box restarts or memory frees", err)
        self.assertIn("Do not re-run create", err)
        self.assertNotIn("  Next: python3", err)

    def test_a_sigkilled_start_whose_reads_answer_is_not_out_of_memory(self):
        # The START's own kill is not "every read is killed too": the recovery reads answered, so the
        # box can read, and the step is the ordinary poll (a job may be funding a wallet right now).
        other = _status(self._job(package_id="polar"))
        out, fake, err = self._start([(-9, "", _cli.killed_note(-9))] + [other] * deploy.RECOVER_READS)
        self.assertEqual(out, ("exit", deploy.EXIT_INTERNAL))
        self.assertEqual(len(fake.gateway("senpi.deploy.status")), deploy.RECOVER_READS)
        self.assertIn("  Next: python3 deploy.py status", err)
        self.assertIn("a job MAY BE RUNNING", err)
        self.assertNotIn("out of memory", err)
        self.assertNotIn("do not poll", err)

    def test_a_start_killed_by_another_signal_keeps_the_ordinary_poll_steer(self):
        out, fake, err = self._start([(-15, "", _cli.killed_note(-15))])
        self.assertEqual(out, ("exit", deploy.EXIT_INTERNAL))
        self.assertEqual(len(fake.gateway("senpi.deploy.status")), deploy.RECOVER_READS)
        self.assertIn("  Next: python3 deploy.py status", err)
        self.assertNotIn("memory", err)

    def test_an_unclassified_10x_cli_error_goes_through_recovery_not_nothing_dispatched(self):
        # 10.x `cli_error` is the catch-all for ANY unclassified failure during the call (OpenClaw
        # `formatCliJsonFailure`), not only a rejected command line, so the START may have been sent.
        envelope = json.dumps({"ok": False, "error": {"type": "cli_error",
                                                      "message": "socket hang up while awaiting reply"}})
        out, fake, err = self._start([(1, envelope, "", False, None), _status(self._job())])
        self.assertEqual(out, "dpl-0000beef")
        self.assertNotIn("NOTHING WAS DISPATCHED", err)
        self.assertEqual(len(fake.gateway("senpi.deploy.status")), 1)
        # …and when recovery finds nothing, the answer is MAY BE RUNNING, never nothing-dispatched.
        out, fake, err = self._start([(1, envelope, "", False, None)] + [_refused(NOT_FOUND)] * 3)
        self.assertEqual(out, ("exit", 1))
        self.assertIn("a job MAY BE RUNNING", err)
        self.assertNotIn("NOTHING WAS DISPATCHED", err)

    def test_a_10x_cli_error_that_is_a_command_line_rejection_dispatched_nothing(self):
        envelope = json.dumps({"ok": False, "error": {"type": "cli_error",
                                                      "message": "error: unknown option '--params'"}})
        out, fake, err = self._start([(1, envelope, "", False, None)])
        self.assertEqual(out, ("exit", 1))
        self.assertIn("NOTHING WAS DISPATCHED", err)
        self.assertEqual(fake.gateway("senpi.deploy.status"), [])

    def test_every_no_answer_outcome_goes_through_recovery(self):
        for first in (TIMEOUT, _transport("timeout"), _transport("closed"),
                      (1, "", "something nobody has seen before\n"), _refused("INTERNAL_ERROR"),
                      (0, "not json", "")):
            out, _fake, _err = self._start([first, _status(self._job())])
            self.assertEqual(out, "dpl-0000beef", first)

    def test_no_adoption_of_an_older_job_or_another_packages_job(self):
        for job in (self._job(started_offset=-3600, deploy_id="dpl-old"),
                    self._job(package_id="polar", deploy_id="dpl-polar")):
            out, fake, err = self._start([TIMEOUT] + [_status(job)] * 3)
            self.assertEqual(out, ("exit", 1))
            self.assertNotIn("following that job", err)
            self.assertIn("a job MAY BE RUNNING (a wallet may already be funded)", err)
            # Never a second START: that is the double dispatch this recovery exists to prevent.
            self.assertEqual([m for m, _ in fake.gateway()],
                             ["senpi.deploy.start"] + ["senpi.deploy.status"] * 3)

    def test_three_reads_three_seconds_apart_then_may_be_running_never_nothing_started(self):
        out, fake, err = self._start([TIMEOUT] + [_refused(NOT_FOUND)] * 3)
        self.assertEqual(out, ("exit", 1))
        self.assertEqual(len(fake.gateway("senpi.deploy.status")), 3)
        self.assertEqual(self.slept, [2, 3, 3])
        self.assertIn("a job MAY BE RUNNING (a wallet may already be funded)", err)
        self.assertNotIn("nothing was dispatched", err.lower())
        self.assertNotIn("no job started", err.lower())

    def test_a_gateway_that_stays_unreadable_still_answers_may_be_running(self):
        out, fake, err = self._start([TIMEOUT, TIMEOUT, _transport(), (0, "", "")])
        self.assertEqual(out, ("exit", 1))
        self.assertIn("MAY BE RUNNING", err)

    def test_timeout_text_tells_the_agent_to_poll_status_never_to_re_run_create(self):
        out, _fake, err = self._start([TIMEOUT] + [_refused(NOT_FOUND)] * 3)
        self.assertEqual(out, ("exit", 1))
        self.assertIn("python3 deploy.py status", err)
        # No request id (not advertised): the job to look for is named by package and START time.
        self.assertRegex(err, r"read it until it shows a job for spider started after "
                              r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
        self.assertIn("Do not re-run create:", err)
        self.assertNotIn("re-run create until", err)          # K2: no conditional retry advice
        self.assertNotIn("request id", err)
        self.assertNotIn("openclaw senpi deploy status", err)

    def test_a_job_that_started_within_the_clock_skew_window_is_still_adopted(self):
        out, _fake, _err = self._start([TIMEOUT, _status(self._job(started_offset=-3))])
        self.assertEqual(out, "dpl-0000beef")


# ---------- K2: a request id on START, one budget per command, polling text ----------

# `senpi.getHealthStatus` as a runtime that supports `requestId` answers it (runtime
# `src/index.ts`: `deploy: { capabilities: DEPLOY_CAPABILITIES }`), and as an older one does.
HEALTH_ADVERTISED = _ok({"statuses": [], "deploy": {"capabilities": {"deployStartRequestId": True}}})
HEALTH_PLAIN = _ok({"statuses": []})
REQUEST_ID = r"dpl-req-\d{8}T\d{6}Z-[0-9a-f]{8}"


class _JournalDir:
    """Points the durable strategies root (and so the request journal) at a temp dir."""

    def _use_temp_root(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        old = os.environ.get("SENPI_STRATEGIES_DIR")
        os.environ["SENPI_STRATEGIES_DIR"] = tmp
        self.addCleanup(lambda: os.environ.__setitem__("SENPI_STRATEGIES_DIR", old) if old is not None
                        else os.environ.pop("SENPI_STRATEGIES_DIR", None))
        self.root = Path(tmp)
        self.pkg = _pkg(dir_=str(self.root / "spider"))
        return self.pkg

    def _main_create(self, spawn, *extra):
        self.addCleanup(setattr, deploy, "ensure_pkg", deploy.ensure_pkg)
        self.addCleanup(setattr, deploy, "full_validate", deploy.full_validate)
        deploy.ensure_pkg = lambda arg, ref, log: self.pkg
        deploy.full_validate = lambda pkg: []
        _cli._spawn = spawn
        out, err = io.StringIO(), io.StringIO()
        with self.assertRaises(SystemExit) as ctx, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            deploy.main(["deploy.py", "create", "spider", "--budget", "30", *extra])
        return ctx.exception.code, out.getvalue(), err.getvalue()


class FakeRuntime:
    """A gateway that keeps jobs by `requestId` the way the runtime's deploy controller does (K2):
    a START with an id it has seen returns that job with `repeated: true` and funds nothing; a new
    one starts (and funds) a job. `lose_replies` START replies are lost after the job started (the
    RT566-08 shape), and the first `unreadable_status` status reads get no answer."""

    def __init__(self, lose_replies=1, unreadable_status=3, advertise=True):
        self.lose_replies, self.unreadable_status, self.advertise = (
            lose_replies, unreadable_status, advertise)
        self.jobs, self.starts, self.fundings, self.calls = {}, [], 0, []

    def __call__(self, args, timeout=60):
        self.calls.append(list(args))
        method, params = _gw_method(args), _gw_params(args)
        r = self._answer(method, params)
        return tuple(r) if len(r) == 5 else (*r, False, None)

    def _answer(self, method, params):
        if method == "senpi.getHealthStatus":
            return HEALTH_ADVERTISED if self.advertise else HEALTH_PLAIN
        if method == "senpi.deploy.start":
            self.starts.append(params)
            rid = params.get("requestId")
            if rid is not None and rid in self.jobs:
                return _ok({"deployId": self.jobs[rid], "state": "running", "phase": "create",
                            "monitor": "…", "requestId": rid, "repeated": True})
            did = f"dpl-{len(self.starts):08x}"
            self.jobs[rid if rid is not None else did] = did
            self.fundings += 1
            if self.lose_replies:
                self.lose_replies -= 1
                return TIMEOUT
            return _ok({"deployId": did, "state": "running", "phase": "reconcile", "monitor": "…",
                        **({"requestId": rid} if rid else {})})
        if method == "senpi.deploy.status":
            if self.unreadable_status:
                self.unreadable_status -= 1
                return _transport("closed")
            did = params.get("deployId")
            rid = next((r for r, d in self.jobs.items() if d == did), None)
            return _status({"meta": {"deployId": did, "packageId": "spider", "requestId": rid},
                            "state": {"status": "done", "overall": "live"},
                            "capabilities": {"deployStartRequestId": True}})
        return (0, "", "")


class RequestIdRetry(_JournalDir, unittest.TestCase):
    """RT566-08: a START that timed out still funded a wallet after deploy.py exited, and an agent
    retrying `create` could fund a second. With a runtime that advertises `deployStartRequestId`,
    each `create` sends one request id, journaled BEFORE the call, and a retry of a START that never
    resolved sends the SAME id, which the runtime answers with the existing job."""

    def setUp(self):
        self._real, self._sleep = _cli._spawn, deploy.time.sleep
        deploy.time.sleep = lambda _s: None
        self._use_temp_root()

    def tearDown(self):
        _cli._spawn, deploy.time.sleep = self._real, self._sleep

    def test_a_retry_with_the_journals_request_id_funds_once(self):
        gw = FakeRuntime(lose_replies=1, unreadable_status=3)
        code, _out, err = self._main_create(gw)
        self.assertEqual(code, 1)                                   # MAY BE RUNNING
        self.assertIn("MAY BE RUNNING", err)
        self.assertEqual(gw.fundings, 1)
        # The agent retries anyway (the RT566-08 risk). The journal hands the retry the same id.
        code, out, err = self._main_create(gw)
        self.assertEqual(code, 0, err)
        self.assertEqual(gw.fundings, 1)                            # funded ONCE
        self.assertEqual(len(gw.starts), 2)
        self.assertRegex(gw.starts[0]["requestId"], "^" + REQUEST_ID + "$")
        self.assertEqual(gw.starts[1]["requestId"], gw.starts[0]["requestId"])
        self.assertIn(f"request id {gw.starts[0]['requestId']} already started job dpl-00000001", err)
        self.assertIn("nothing new was started or funded", err)
        self.assertIn("live", out)

    def test_a_resolved_start_never_hands_its_id_to_the_next_create(self):
        gw = FakeRuntime(lose_replies=0, unreadable_status=0)
        self.assertEqual(self._main_create(gw)[0], 0)
        self.assertEqual(self._main_create(gw)[0], 0)
        self.assertNotEqual(gw.starts[0]["requestId"], gw.starts[1]["requestId"])

    def test_the_id_is_journaled_before_the_start_is_sent(self):
        seen = {}

        class Spy(FakeRuntime):
            def _answer(inner, method, params):
                if method == "senpi.deploy.start":
                    seen["journal"] = json.loads(next((self.root / ".deploy-requests").glob("*.json"))
                                                 .read_text())
                return super()._answer(method, params)

        gw = Spy(lose_replies=0, unreadable_status=0)
        self._main_create(gw)
        self.assertEqual(seen["journal"]["requestId"], gw.starts[0]["requestId"])
        self.assertEqual(seen["journal"]["packageId"], "spider")
        self.assertIsNone(seen["journal"]["resolved"])

    def test_a_repeated_interrupted_job_is_followed_and_its_resume_line_relayed(self):
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid)
        fake = FakeCli([HEALTH_ADVERTISED,
                        _ok({"deployId": "dpl-old", "state": "interrupted", "monitor": "…",
                             "requestId": rid, "repeated": True,
                             "next": "resume: python3 deploy.py create spider (needs a new requestId)"}),
                        _status({"meta": {"deployId": "dpl-old", "packageId": "spider", "requestId": rid},
                                 "state": {"status": "interrupted"}})])
        code, _out, err = self._main_create(fake)
        self.assertEqual(code, 5)
        self.assertEqual(_gw_params(fake.argv_for("senpi.deploy.start")[0])["requestId"], rid)
        self.assertIn("resume: python3 deploy.py create spider", err)
        # Resolved: the resume a user asks for next must get a NEW id, or it would get this job back.
        self.assertIsNotNone(self._journal()["resolved"])

    def test_a_lost_reply_is_adopted_by_its_request_id_even_when_the_job_started_before_this_call(self):
        # A retry's START can time out too; the job it names was started by the FIRST attempt, so
        # the start-time window cannot match it, but the id does, exactly.
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid)
        old = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - 600))
        fake = FakeCli([TIMEOUT, _status({"meta": {"deployId": "dpl-first", "packageId": "spider",
                                                    "startedAt": old, "requestId": rid},
                                           "state": {"status": "running", "phase": "create"}})])
        out, err = self._start(fake)
        self.assertEqual(out, "dpl-first")
        self.assertIn(f"request id {rid}", err)

    def test_a_refusal_that_came_after_the_start_timed_out_is_read_back_by_its_request_id(self):
        # CoS 2137: the approval gate refused 41 s after send, the client had given up at 30 s, and a
        # refusal makes no job, so the agent told the trader "unknown". The runtime keeps it by id.
        self.addCleanup(setattr, deploy, "_START_OUTCOME_BY_ID", False)
        msg = ("[E_UPLOADED_PACKAGE_NOT_LIVE] spider is code an outside agent uploaded. Nothing was deployed. "
               "Ask the trader to approve it: call the senpi_approve_live_code tool with packageDir \"/x\".")
        health = _ok({"statuses": [], "deploy": {"capabilities": {"deployStartRequestId": True,
                                                                   "deployStartOutcomeById": True}}})
        fake = AttemptCli([health, TIMEOUT, lambda rid, att: self._refusal(rid, att, msg=msg)])
        code, _out, err = self._main_create(fake)
        start = fake.gateway("senpi.deploy.start")[0][1]
        rid = start["requestId"]
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        # Review r4987438685: the read names this START's attempt, so another START's job cannot hide it.
        self.assertEqual(fake.gateway("senpi.deploy.status")[0][1], {"requestId": rid, "attemptId": start["attemptId"]})
        self.assertIn(f"request id {rid}: it was REFUSED (E_UPLOADED_PACKAGE_NOT_LIVE)", err)
        self.assertIn(msg, err)
        self.assertIn("Nothing was started", err)
        self.assertNotIn("MAY BE RUNNING", err)
        self.assertIsNone(self._journal()["resolved"])          # the retry after approval reuses this id

    def test_a_start_still_running_its_checks_is_waited_for_by_its_request_id(self):
        self._by_id()
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid)
        pending = lambda r, att: self._pending(r, [att])
        job = _status({"meta": {"deployId": "dpl-late", "packageId": "spider", "requestId": rid},
                       "state": {"status": "running", "phase": "create"}})
        fake = AttemptCli([TIMEOUT] + [pending] * 5 + [job])
        out, _err = self._start(fake)
        self.assertEqual(out, "dpl-late")
        self.assertEqual(len(fake.gateway("senpi.deploy.status")), 6)

    # ---- reviews r4986859466 / 6422938737: a record counts only when it carries THIS START's attempt id ----
    def _by_id(self):
        self.addCleanup(setattr, deploy, "_START_OUTCOME_BY_ID", False)
        deploy._START_OUTCOME_BY_ID = True

    @staticmethod
    def _refusal(rid, attempt_id, msg="[E_UPLOADED_PACKAGE_NOT_LIVE] approve it first."):
        return _ok({"requestId": rid, "start": {
            "requestId": rid, "outcome": "refused", "simulation": False, "code": "E_UPLOADED_PACKAGE_NOT_LIVE",
            "message": msg, "at": _iso(1), "startedAt": _iso(0),
            **({"attemptId": attempt_id} if attempt_id else {})}})

    @staticmethod
    def _pending(rid, attempt_ids):
        return _ok({"requestId": rid, "start": {"requestId": rid, "outcome": "pending", "simulation": False,
                                                "startedAt": _iso(0), "attemptIds": attempt_ids}})

    def test_each_start_sends_its_own_attempt_id(self):
        self._by_id()
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid)
        fake = AttemptCli([TIMEOUT] + [_transport("closed")] * 3)
        self._start(fake)
        self._start(AttemptCli([TIMEOUT] + [_transport("closed")] * 3))
        att = fake.gateway("senpi.deploy.start")[0][1]["attemptId"]
        self.assertRegex(att, r"^att-\d{8}T\d{6}Z-[0-9a-f]{8}$")
        attempts = [x["attemptId"] for x in self._journal()["attempts"]]
        self.assertEqual(len(set(attempts)), 2)
        self.assertEqual(attempts[0], att)

    def test_another_starts_refusal_under_a_reused_id_is_not_this_starts_answer(self):
        # Two STARTs share the id; the record carries the other one's attempt id, whatever its time.
        self._by_id()
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid)
        out, err = self._start(AttemptCli([TIMEOUT] + [self._refusal(rid, "att-20261219T000000Z-0000aaaa")] * 3))
        self.assertEqual(out, ("exit", 1))
        self.assertIn("MAY BE RUNNING", err)
        self.assertNotIn("REFUSED", err)
        self.assertIn("another START with this id", err)
        self.assertRegex(err, rf"Next: python3 deploy\.py status --request-id {rid} --attempt att-\S+")
        self.assertIsNone(self._journal()["resolved"])

    def test_a_refusal_carrying_this_starts_attempt_id_is_its_answer(self):
        self._by_id()
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid)
        out, err = self._start(AttemptCli([TIMEOUT, lambda r, att: self._refusal(r, att)]))
        self.assertEqual(out, ("exit", 2))
        self.assertIn("it was REFUSED (E_UPLOADED_PACKAGE_NOT_LIVE)", err)

    def test_a_refusal_with_no_attempt_id_is_not_attributable(self):
        self._by_id()
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid)
        out, err = self._start(AttemptCli([TIMEOUT] + [self._refusal(rid, None)] * 3))
        self.assertEqual(out, ("exit", 1))
        self.assertNotIn("REFUSED", err)

    def test_a_pending_record_without_this_attempt_is_not_waited_for(self):
        self._by_id()
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid)
        fake = AttemptCli([TIMEOUT] + [self._pending(rid, ["att-20261219T000000Z-0000aaaa"])] * 10)
        out, _err = self._start(fake)
        self.assertEqual(out, ("exit", 1))
        self.assertEqual(len(fake.gateway("senpi.deploy.status")), deploy.RECOVER_READS)

    def test_a_start_whose_attempt_cannot_be_journaled_is_not_sent(self):
        # Review 6424627441 (prior r4988504952): an unjournaled START could outlive a close that settled
        # the request, so it never goes out.
        self._by_id()
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid)
        self.addCleanup(setattr, deploy._journal, "record_attempt", deploy._journal.record_attempt)
        deploy._journal.record_attempt = lambda *a, **k: False
        fake = AttemptCli([TIMEOUT])
        out, err = self._start(fake)
        self.assertEqual(out, ("exit", 1))
        self.assertEqual(fake.gateway("senpi.deploy.start"), [])
        self.assertIn("NOTHING WAS DISPATCHED", err)
        self.assertIn("could not record this START", err)
        self.assertNotIn("if this command is cut off", err)

    def test_a_retry_whose_repeated_reply_was_lost_follows_the_job_it_was_answered_with(self):
        # Review r4987538921, paired with runtime#1240's replay record: A made J and lost its reply; this
        # retry reused the id, was answered `repeated` with J, and lost that reply too.
        self._by_id()
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid)
        replay = lambda r, att: _status({"meta": {"deployId": "dpl-0000beef", "packageId": "spider", "requestId": r,
                                                  "attemptId": "att-20261219T000000Z-0000aaaa", "startedAt": _iso(-600),
                                                  "budget": 30.0, "packageDir": str(self.pkg.dir)},
                                         "state": {"status": "running", "phase": "create"},
                                         "replay": {"requestId": r, "attemptId": att}})
        fake = AttemptCli([TIMEOUT, replay])
        out, err = self._start(fake)
        self.assertEqual(out, "dpl-0000beef")
        self.assertEqual(fake.gateway("senpi.deploy.status")[0][1], {"requestId": rid, "attemptId": fake.att})
        self.assertIn(f"attempt {fake.att} was answered with job dpl-0000beef", err)
        self.assertIn("nothing new was started", err)

    def test_a_start_the_budget_never_sent_is_left_out_of_the_close_wait(self):
        # Review r4987538928: its attempt is journaled before the budget check; it is marked unsent.
        self._by_id()
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid, age_s=600)
        self.addCleanup(setattr, deploy, "_BUDGET", None)
        deploy._BUDGET = (time.monotonic(), 8)
        out, err = self._start(AttemptCli([]))
        self.assertEqual(out, ("exit", 1))
        self.assertIn("NOTHING WAS DISPATCHED", err)
        entry = self._journal()
        # Review 6423318481: the budget is checked before the attempt is journaled, so no marker can fail.
        self.assertEqual(entry.get("attempts") or [], [])
        self.assertNotIn("if this command is cut off", err)
        self.assertIsNone(entry["resolved"])                     # the original unanswered START stays open
        deploy._BUDGET = None
        _cli._spawn = FakeCli([_refused("[NOT_FOUND] No deploy job has run on this agent.")] * 2)
        self.assertIsNone(deploy._why_a_job_may_be_running(entry))   # not held for the unsent retry

    def test_a_start_never_dispatched_whose_unsent_mark_cannot_be_written_says_so(self):
        self._by_id()
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid)
        self.addCleanup(setattr, deploy._journal, "mark_attempt", deploy._journal.mark_attempt)
        deploy._journal.mark_attempt = lambda *a, **k: False
        out, err = self._start(AttemptCli([_refused("unknown method: senpi.deploy.start")] * 2))
        self.assertEqual(out, ("exit", 1))
        self.assertIn("NOTHING WAS DISPATCHED", err)
        self.assertIn("could not be marked unsent", err)

    def test_a_close_holds_for_a_running_simulation_start_whatever_the_last_job_says(self):
        # Review 6423318481's question: request-specific status shows a simulation START still checking,
        # the agent's last job is a finished live deploy. The request stays open.
        rid = "dpl-req-20261028T000000Z-deadbeef"
        entry = {"packageId": "spider", "requestId": rid, "sentAt": "2026-12-01T00:00:00Z", "resolved": None,
                 "simulation": True,
                 "attempts": [{"attemptId": "att-20261201T000000Z-0000aaaa", "sentAt": "2026-12-01T00:00:00.000Z", "byId": True}]}
        _cli._spawn = FakeCli([
            _ok({"requestId": rid, "start": {"requestId": rid, "outcome": "pending", "simulation": True,
                                             "startedAt": _iso(-30), "attemptIds": ["att-20261201T000000Z-0000aaaa"]}}),
            _status({"meta": {"deployId": "dpl-live", "packageId": "other"}, "state": {"status": "done", "overall": "live"}})])
        why = deploy._why_a_job_may_be_running(entry)
        self.assertIn("still running its checks", str(why))

    def test_a_simulation_close_holds_for_its_exact_starts_running_job_whatever_the_last_job_says(self):
        # Review 6426389379's question: the exact read returns the START's job running; the last job is done.
        rid = "dpl-req-20261028T000000Z-deadbeef"
        entry = {"packageId": "spider", "requestId": rid, "sentAt": "2026-12-01T00:00:00Z", "resolved": None,
                 "simulation": True,
                 "attempts": [{"attemptId": "att-20261201T000000Z-0000aaaa", "sentAt": "2026-12-01T00:00:00.000Z", "byId": True}]}
        _cli._spawn = FakeCli([
            _status({"meta": {"deployId": "dpl-sim", "packageId": "spider", "requestId": rid, "simulation": True},
                     "state": {"status": "running", "phase": "create"}}),
            _status({"meta": {"deployId": "dpl-live", "packageId": "other"}, "state": {"status": "done", "overall": "live"}})])
        why = deploy._why_a_job_may_be_running(entry)
        self.assertIsNotNone(why)
        self.assertIn("dpl-sim", str(why))

    def test_a_close_keeps_the_request_open_when_its_own_record_cannot_be_read(self):
        # Review 6423160577's question: a by-id read that times out never falls through to the last job.
        rid = "dpl-req-20261028T000000Z-deadbeef"
        entry = {"packageId": "spider", "requestId": rid, "sentAt": "2026-12-01T00:00:00Z", "resolved": None,
                 "attempts": [{"attemptId": "att-20261201T000000Z-0000aaaa", "sentAt": "2026-12-01T00:00:00.000Z", "byId": True}]}
        _cli._spawn = FakeCli([_transport("timeout"),
                               _status({"meta": {"deployId": "dpl-other"}, "state": {"status": "done", "overall": "live"}})])
        why = deploy._why_a_job_may_be_running(entry)
        self.assertIsNotNone(why)
        self.assertIn(f"request id {rid}", str(why))

    def test_the_attempt_is_reserved_with_the_request_id(self):
        # Review 6424132004: the id and this START's attempt land in one locked step, before START.
        reserve = {"attemptId": "att-20261219T000000Z-0000aaaa", "sentAt": _iso(0), "budget": 30.0}
        params = {"packageDir": str(self.pkg.dir), "budget": 30.0}
        rid, reused, _entry, _changed, reserved = deploy._request_id_for(self.pkg, params, lambda m: None, True,
                                                                        reserve=reserve)
        self.assertFalse(reused)
        self.assertTrue(reserved)
        self.assertEqual(self._journal()["attempts"], [reserve])
        retry = {**reserve, "attemptId": "att-20261219T000001Z-0000bbbb"}
        rid2, reused, _entry, _changed, reserved = deploy._request_id_for(self.pkg, params, lambda m: None, True,
                                                                         reserve=retry)
        self.assertEqual((rid2, reused, reserved), (rid, True, True))
        self.assertEqual([x["attemptId"] for x in self._journal()["attempts"]], [reserve["attemptId"], retry["attemptId"]])

    def test_a_close_never_resolves_a_request_a_retry_reserved_after_its_check(self):
        # Review 6424132004: every resolution is fenced by the newest attempt the closer saw.
        import close
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid, age_s=600)
        deploy._journal.record_attempt("spider", rid, {"attemptId": "att-20261201T000000Z-0000aaaa",
                                                       "sentAt": "2026-12-01T00:00:00.000Z"})
        real_why = deploy._why_a_job_may_be_running

        def why_then_a_retry_reserves(entry, **_kw):
            deploy._journal.record_attempt("spider", rid, {"attemptId": "att-20261219T000000Z-0000bbbb", "sentAt": _iso(0)})
            return None                         # the closer's check found nothing running

        self.addCleanup(setattr, deploy, "_why_a_job_may_be_running", real_why)
        deploy._why_a_job_may_be_running = why_then_a_retry_reserves
        a = types.SimpleNamespace(dry_run=False, instance=None, simulation=False)
        pending = close._close_open_request(self.pkg, a)
        self.assertIsNone(self._journal()["resolved"])
        # Review 6424279868: a fence conflict is reported as pending, never as a completed close.
        self.assertIsNotNone(pending)
        self.assertIn("reserved its attempt after", pending[1])

    def test_a_pre_checked_close_whose_fence_was_overtaken_reports_pending(self):
        import close
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid, age_s=600)
        deploy._journal.record_attempt("spider", rid, {"attemptId": "att-20261219T000000Z-0000bbbb", "sentAt": _iso(0)})
        a = types.SimpleNamespace(dry_run=False, instance=None, simulation=False,
                                  _journal_fence="att-20261201T000000Z-0000aaaa")
        pending = close._close_open_request(self.pkg, a, checked=True)
        self.assertIsNotNone(pending)
        self.assertIsNone(self._journal()["resolved"])

    def test_a_close_guard_holds_for_an_older_start_still_in_its_checks_behind_a_refused_newer_one(self):
        # Inline r4988504952: the newest attempt was refused; an older one with the same id still checks.
        rid = "dpl-req-20261028T000000Z-deadbeef"
        older, newest = "att-20261130T000000Z-0000aaaa", "att-20261201T000000Z-0000bbbb"
        entry = {"packageId": "spider", "requestId": rid, "sentAt": "2026-11-30T00:00:00Z", "resolved": None,
                 "attempts": [{"attemptId": older, "sentAt": "2026-11-30T00:00:00.000Z", "byId": True},
                              {"attemptId": newest, "sentAt": "2026-12-01T00:00:00.000Z", "byId": True}]}
        fake = FakeCli([
            _ok({"requestId": rid, "start": {"requestId": rid, "outcome": "refused", "attemptId": newest,
                                             "code": "E_X", "message": "[E_X] no", "startedAt": "2026-12-01T00:00:00.100Z"}}),
            _ok({"requestId": rid, "start": {"requestId": rid, "outcome": "pending", "simulation": False,
                                             "startedAt": "2026-11-30T00:00:00.100Z", "attemptIds": [older]}})])
        _cli._spawn = fake
        why = deploy._why_a_job_may_be_running(entry)
        self.assertEqual([p for _m, p in fake.gateway()], [{"requestId": rid, "attemptId": newest},
                                                           {"requestId": rid, "attemptId": older}])
        self.assertIn("still running its checks", str(why))

    def test_a_close_whose_journal_write_fails_says_so_and_stays_pending(self):
        # Inline r4988504954: a failed write is not a newer reservation.
        import close
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid, age_s=600)
        self.addCleanup(setattr, deploy._journal, "write", deploy._journal.write)
        deploy._journal.write = lambda *a, **k: False
        a = types.SimpleNamespace(dry_run=False, instance=None, simulation=False, _journal_fence="")
        pending = close._close_open_request(self.pkg, a, checked=True)
        self.assertIsNotNone(pending)
        self.assertIn("could not be written", pending[1])
        self.assertNotIn("reserved its attempt", pending[1])

    def test_a_package_whose_request_stays_open_is_pending_not_closed(self):
        # Inline r4988504956: instances may be closed; the package teardown is not done.
        import close
        self.assertEqual(close._package_status("closed", ("entry", "why")), "pending")
        self.assertEqual(close._package_status("closed", None), "closed")
        self.assertEqual(close._package_status("closing", ("entry", "why")), "closing")

    def test_plain_status_of_an_untagged_job_never_settles_a_request_a_tagged_retry_reserved(self):
        # Review 6424429705's question: across an upgrade, the retained job predates attempts.
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid)
        deploy._journal.record_attempt("spider", rid, {"attemptId": "att-20261219T000000Z-0000bbbb",
                                                       "sentAt": _iso(0), "byId": True})
        self._status_cmd({"meta": {"deployId": "dpl-old", "packageId": "spider", "requestId": rid},
                          "state": {"status": "done", "overall": "live"}})
        self.assertIsNone(self._journal()["resolved"])

    def test_plain_status_of_an_untagged_job_settles_a_request_whose_attempts_were_sent_untagged(self):
        # Inline r4988612618: a runtime with request ids but no attempt outcomes; the attempt is journaled
        # locally, never put on the wire, so the job it made carries no attempt id.
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid)
        deploy._journal.record_attempt("spider", rid, {"attemptId": "att-20261219T000000Z-0000aaaa", "sentAt": _iso(0)})
        self._status_cmd({"meta": {"deployId": "dpl-old", "packageId": "spider", "requestId": rid},
                          "state": {"status": "done", "overall": "live"}})
        self.assertEqual(self._journal()["resolved"], "dpl-old")

    def test_a_close_retry_skips_the_attempts_an_earlier_scan_confirmed_terminal(self):
        # Inline r4989014856: three slow terminal reads; the second close must get past them.
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid, age_s=600)
        atts = [f"att-20261201T00000{i}Z-0000aaaa" for i in range(3)]
        for x in atts:
            deploy._journal.record_attempt("spider", rid, {"attemptId": x, "sentAt": "2026-12-01T00:00:00.000Z", "byId": True})
        clock = Clock(self)

        class SlowCli(FakeCli):
            def __call__(self, args, timeout=60):
                if timeout < 15:
                    self.calls.append(list(args))
                    clock.advance(timeout)
                    return TIMEOUT
                r = super().__call__(args, timeout)
                clock.advance(15)
                return r

        refused = lambda x: _ok({"requestId": rid, "start": {"requestId": rid, "outcome": "refused", "attemptId": x,
                                                             "code": "E_X", "message": "[E_X] no"}})
        _cli._spawn = SlowCli([refused(atts[2]), refused(atts[1])])
        self.assertIsNotNone(deploy._why_a_job_may_be_running(self._journal()))
        second = SlowCli([refused(atts[0]), _refused("[NOT_FOUND] No deploy job has run on this agent.")])
        _cli._spawn = second
        self.assertIsNone(deploy._why_a_job_may_be_running(self._journal()))
        self.assertEqual([p.get("attemptId") for _m, p in second.gateway()], [atts[0], None])

    def test_a_close_retry_skips_replays_whose_job_report_was_pruned(self):
        # Inline r4989267976: the runtime answers a replay with no job snapshot once the job is pruned.
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid, age_s=600)
        atts = [f"att-20261201T00000{i}Z-0000aaaa" for i in range(3)]
        for x in atts:
            deploy._journal.record_attempt("spider", rid, {"attemptId": x, "sentAt": "2026-12-01T00:00:00.000Z", "byId": True})
        clock = Clock(self)

        class SlowCli(FakeCli):
            def __call__(self, args, timeout=60):
                if timeout < 15:
                    self.calls.append(list(args))
                    clock.advance(timeout)
                    return TIMEOUT
                r = super().__call__(args, timeout)
                clock.advance(15)
                return r

        replay = lambda x: _ok({"requestId": rid, "start": {"requestId": rid, "outcome": "repeated", "attemptId": x,
                                                            "deployId": "dpl-gone", "simulation": False}})
        _cli._spawn = SlowCli([replay(atts[2]), replay(atts[1])])
        self.assertIsNotNone(deploy._why_a_job_may_be_running(self._journal()))
        second = SlowCli([replay(atts[0]), _refused("[NOT_FOUND] No deploy job has run on this agent.")])
        _cli._spawn = second
        self.assertIsNone(deploy._why_a_job_may_be_running(self._journal()))
        self.assertEqual([p.get("attemptId") for _m, p in second.gateway()], [atts[0], None])
        self.assertEqual([x.get("settled") for x in self._journal()["attempts"]], ["replayed"] * 3)

    def test_plain_status_of_an_older_untagged_job_never_settles_a_newer_untagged_start(self):
        # Inline r4989014861: an id-only runtime; A's reply was lost, B reserved under the same id.
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid)
        deploy._journal.record_attempt("spider", rid, {"attemptId": "att-a", "sentAt": _iso(-120)})
        deploy._journal.record_attempt("spider", rid, {"attemptId": "att-b", "sentAt": _iso(-10)})
        self._status_cmd({"meta": {"deployId": "dpl-a", "packageId": "spider", "requestId": rid, "startedAt": _iso(-119)},
                          "state": {"status": "done", "overall": "live"}})
        self.assertIsNone(self._journal()["resolved"])
        self._status_cmd({"meta": {"deployId": "dpl-b", "packageId": "spider", "requestId": rid, "startedAt": _iso(-9)},
                          "state": {"status": "done", "overall": "live"}})
        self.assertEqual(self._journal()["resolved"], "dpl-b")

    def test_a_journal_write_failure_warns_about_storage_only_and_the_start_says_it_was_not_sent(self):
        # Inline r4989014863: one dispatch outcome, said by the caller that decides it.
        self._by_id()
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid)
        d = self.root / ".deploy-requests"
        os.chmod(d, 0o500)
        self.addCleanup(os.chmod, d, 0o700)
        fake = AttemptCli([TIMEOUT])
        out, err = self._start(fake)
        self.assertEqual(out, ("exit", 1))
        self.assertEqual(fake.gateway("senpi.deploy.start"), [])
        self.assertIn("could not write the deploy request journal", err)
        self.assertNotIn("still goes on this START", err)
        self.assertIn("NOTHING WAS DISPATCHED", err)

    def test_a_close_whose_settlement_fails_reports_the_request_it_settled_even_when_a_reread_finds_none(self):
        # Inline r4988612629: the entry is gone by the time the result is rendered.
        import close
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid, age_s=600)
        path = deploy._journal.path_for("spider")

        def write_fails_and_the_entry_goes(*a, **k):
            path.unlink()
            return False

        self.addCleanup(setattr, deploy._journal, "write", deploy._journal.write)
        deploy._journal.write = write_fails_and_the_entry_goes
        a = types.SimpleNamespace(dry_run=False, instance=None, simulation=False, _journal_fence="")
        pending = close._close_open_request(self.pkg, a, checked=True)
        self.assertEqual(pending[0]["requestId"], rid)
        self.assertIn(rid, pending[1])

    def test_a_journal_upgrade_keeps_the_dirs_of_its_retained_attempts(self):
        # Inline r4988612635: B asked under the id before packageDirs existed; C's retries push it out of
        # the 20-attempt window, and a replay of B's job must still find this entry.
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid)
        entry = self._journal()
        entry["attempts"] = [{"attemptId": "att-b", "sentAt": "x", "packageDir": "/pkgs/B"}] + \
                            [{"attemptId": f"att-c{i}", "sentAt": "x", "packageDir": "/pkgs/C"}
                             for i in range(deploy._journal.ATTEMPTS_KEEP - 1)]
        deploy._journal.write("spider", entry)
        deploy._journal.record_attempt("spider", rid, {"attemptId": "att-c-new", "sentAt": "x", "packageDir": "/pkgs/C"})
        after = self._journal()
        self.assertNotIn("att-b", [x["attemptId"] for x in after["attempts"]])
        self.assertEqual(after["packageDirs"], [str(self.pkg.dir), "/pkgs/B", "/pkgs/C"])

    def test_the_close_scan_of_every_attempt_shares_one_deadline(self):
        # Inline r4988612612: 20 retained attempts, each read answering slowly.
        rid = "dpl-req-20261028T000000Z-deadbeef"
        atts = [f"att-20261201T0000{i:02d}Z-0000aaaa" for i in range(deploy._journal.ATTEMPTS_KEEP)]
        entry = {"packageId": "spider", "requestId": rid, "sentAt": "2026-12-01T00:00:00Z", "resolved": None,
                 "attempts": [{"attemptId": x, "sentAt": "2026-12-01T00:00:00.000Z", "byId": True} for x in atts]}
        clock = Clock(self)

        class SlowCli(FakeCli):
            def __call__(self, args, timeout=60):
                r = super().__call__(args, timeout)
                clock.advance(min(timeout, 15))
                return r

        fake = SlowCli([_ok({"requestId": rid, "start": {"requestId": rid, "outcome": "refused", "attemptId": x,
                                                         "code": "E_X", "message": "[E_X] no"}})
                        for x in reversed(atts)])
        _cli._spawn = fake
        t0 = clock.now
        why = deploy._why_a_job_may_be_running(entry)
        self.assertLessEqual(clock.now - t0, deploy.JOB_SCAN_WALL_S)
        self.assertLess(len(fake.calls), len(atts))
        self.assertIn(f"{deploy.JOB_SCAN_WALL_S}s", str(why))
        self.assertIn(f"request id {rid}", str(why))

    def test_an_older_starts_reply_never_resolves_a_request_a_newer_start_reserved(self):
        # Review 6424279868: this START's settlement is fenced by its own attempt.
        self._by_id()
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid)

        class NewerStartMeanwhile(AttemptCli):
            def __call__(inner, args, timeout=60):
                if _gw_method(args) == "senpi.deploy.start":
                    deploy._journal.record_attempt("spider", rid, {"attemptId": "att-20261219T235959Z-0000ffff",
                                                                   "sentAt": _iso(0)})
                return super().__call__(args, timeout)

        out, _err = self._start(NewerStartMeanwhile([_ok({"deployId": "dpl-0000beef", "state": "running", "phase": "create",
                                                          "monitor": "…", "requestId": rid})]))
        self.assertEqual(out, "dpl-0000beef")
        self.assertIsNone(self._journal()["resolved"])

    def test_the_close_guard_reads_the_newest_attempt_not_the_request_alone(self):
        # Review 6424279868's question: a request-only read is job-first, so an older terminal job hid a
        # newer START still in its checks after 100 s.
        rid = "dpl-req-20261028T000000Z-deadbeef"
        newest = "att-20261201T000000Z-0000bbbb"
        entry = {"packageId": "spider", "requestId": rid, "sentAt": "2026-12-01T00:00:00Z", "resolved": None,
                 "attempts": [{"attemptId": "att-20261130T000000Z-0000aaaa", "sentAt": "2026-11-30T00:00:00.000Z", "byId": True},
                              {"attemptId": newest, "sentAt": "2026-12-01T00:00:00.000Z", "byId": True}]}
        fake = FakeCli([_ok({"requestId": rid, "start": {"requestId": rid, "outcome": "pending", "simulation": False,
                                                         "startedAt": "2026-12-01T00:00:00.100Z", "attemptIds": [newest]}})])
        _cli._spawn = fake
        why = deploy._why_a_job_may_be_running(entry)
        self.assertEqual(fake.gateway()[0], ("senpi.deploy.status", {"requestId": rid, "attemptId": newest}))
        self.assertIn("still running its checks", str(why))

    def test_concurrent_journal_updates_of_one_entry_both_land(self):
        # Inline r4987347184: append, resolve and mint each read-update-write the whole entry.
        import threading
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid)
        real_read = deploy._journal.read
        gate = threading.Barrier(2, timeout=5)

        def slow_read(key):
            entry = real_read(key)
            try:
                gate.wait(0.5)          # both writers have read before either writes, unless serialized
            except threading.BrokenBarrierError:
                pass
            return entry

        self.addCleanup(setattr, deploy._journal, "read", real_read)
        deploy._journal.read = slow_read
        t1 = threading.Thread(target=deploy._journal.record_attempt,
                              args=("spider", rid, {"attemptId": "att-20261219T000000Z-0000aaaa", "sentAt": _iso(0)}))
        t2 = threading.Thread(target=deploy._journal.resolve, args=("spider", rid, "dpl-0000beef"))
        t1.start(); t2.start(); t1.join(); t2.join()
        entry = real_read("spider")
        self.assertEqual(entry["resolved"], "dpl-0000beef")
        self.assertEqual([x["attemptId"] for x in entry["attempts"]], ["att-20261219T000000Z-0000aaaa"])

    def test_a_reused_start_still_in_its_gates_keeps_the_request_open_for_close(self):
        # Review 6422938737's question: close.py asks `_why_a_job_may_be_running` before it resolves.
        rid = "dpl-req-20261028T000000Z-deadbeef"
        entry = {"packageId": "spider", "requestId": rid, "sentAt": "2026-12-01T00:00:00Z", "resolved": None,
                 "attempts": [{"attemptId": "att-20261201T000000Z-0000aaaa", "sentAt": "2026-12-01T00:00:00.000Z"},
                              {"attemptId": "att-20261219T000000Z-0000bbbb", "sentAt": _iso(-5), "byId": True}]}
        _cli._spawn = FakeCli([])
        why = deploy._why_a_job_may_be_running(entry)
        self.assertIn("under 100s ago", str(why))                # the newest attempt, not the first send
        entry["attempts"][-1]["sentAt"] = _iso(-600)
        _cli._spawn = FakeCli([self._pending(rid, ["att-20261219T000000Z-0000bbbb"])])
        why = deploy._why_a_job_may_be_running(entry)
        self.assertIn("still running its checks", str(why))

    # ---- review 6422610572: replay classification of a job recovered by id ----
    def _replay(self, meta, params, entry_params=None, t0=None, status="done", ended=None, attempt_id=None):
        t0 = time.time() if t0 is None else t0
        a = _args()
        a.repeated_changed = a.repeated_terminal = a.repeated_unconfirmed = None
        snap = {"meta": {"deployId": "dpl-0000beef", "packageId": "spider", **meta}, "state": {"status": status},
                **({"endedAt": ended} if ended else {})}
        entry = {"sentAt": "2026-12-19T08:00:00Z", "paramsKey": entry_params or params}
        changed = entry_params is not None and entry_params != params
        with contextlib.redirect_stderr(io.StringIO()):
            deploy._note_recovered_replay(a, snap, params, entry, changed, t0, True, attempt_id)
        return a

    def test_a_recovered_job_from_another_source_simulation_is_not_this_commands(self):
        sim_a, sim_b = "simulation-" + "a" * 8 + "-0000-0000-0000-" + "0" * 12, "simulation-" + "b" * 8 + "-0000-0000-0000-" + "0" * 12
        params = {"packageDir": str(self.pkg.dir), "budget": 30.0, "fromSimulationId": sim_b}
        a = self._replay({"startedAt": _iso(5), "budget": 30.0, "packageDir": str(self.pkg.dir),
                          "fromSimulationId": sim_a}, params, entry_params={**params, "fromSimulationId": sim_a})
        self.assertIsNotNone(a.repeated_changed)

    def test_a_take_live_job_at_another_dir_for_the_same_simulation_is_unconfirmed_never_not_applied(self):
        # The runtime may have deployed the simulation's own package (a variant) or fallen back to the
        # named dir of another START. It records neither, so the outcome is unconfirmed, not "NOT applied".
        sim = "simulation-" + "a" * 8 + "-0000-0000-0000-" + "0" * 12
        params = {"packageDir": "/data/workspace/strategies/spider", "budget": 30.0, "fromSimulationId": sim}
        a = self._replay({"startedAt": _iso(5), "budget": 30.0, "fromSimulationId": sim,
                          "packageDir": "/data/runtime/state/sim-packages/spider-v2"}, params)
        self.assertIsNone(a.repeated_changed)
        self.assertIsNotNone(a.repeated_unconfirmed)
        self.assertIsNone(a.repeated_terminal)

    def test_a_job_carrying_this_starts_attempt_id_is_this_commands_whatever_dir_it_runs(self):
        # Review 6422938737: the runtime substituted the simulation's own package for this very START.
        sim = "simulation-" + "a" * 8 + "-0000-0000-0000-" + "0" * 12
        params = {"packageDir": "/data/workspace/strategies/spider", "budget": 30.0, "fromSimulationId": sim}
        a = self._replay({"startedAt": _iso(5), "budget": 30.0, "fromSimulationId": sim, "attemptId": "att-mine",
                          "packageDir": "/data/runtime/state/sim-packages/spider-v2",
                          "requestedPackageDir": "/data/workspace/strategies/spider"}, params, attempt_id="att-mine")
        self.assertIsNone(a.repeated_changed)
        self.assertIsNone(a.repeated_unconfirmed)
        self.assertIsNone(a.repeated_terminal)

    def test_another_starts_substituted_take_live_at_this_commands_named_dir_is_the_same_terms(self):
        sim = "simulation-" + "a" * 8 + "-0000-0000-0000-" + "0" * 12
        params = {"packageDir": "/data/workspace/strategies/spider", "budget": 30.0, "fromSimulationId": sim}
        a = self._replay({"startedAt": _iso(-2), "budget": 30.0, "fromSimulationId": sim, "attemptId": "att-other",
                          "packageDir": "/data/runtime/state/sim-packages/spider-v2",
                          "requestedPackageDir": "/data/workspace/strategies/spider"}, params,
                         attempt_id="att-mine", status="running")
        self.assertIsNone(a.repeated_changed)
        self.assertIsNone(a.repeated_unconfirmed)

    def test_another_starts_job_at_another_named_dir_is_not_applied(self):
        sim = "simulation-" + "a" * 8 + "-0000-0000-0000-" + "0" * 12
        params = {"packageDir": "/data/workspace/strategies/spider", "budget": 30.0, "fromSimulationId": sim}
        a = self._replay({"startedAt": _iso(-2), "budget": 30.0, "fromSimulationId": sim, "attemptId": "att-other",
                          "packageDir": "/data/workspace/strategies/spider-copy"}, params,
                         attempt_id="att-mine", status="running")
        self.assertIsNotNone(a.repeated_changed)

    def test_a_take_live_job_at_this_dir_for_the_same_simulation_is_this_commands(self):
        sim = "simulation-" + "a" * 8 + "-0000-0000-0000-" + "0" * 12
        params = {"packageDir": str(self.pkg.dir), "budget": 30.0, "fromSimulationId": sim}
        a = self._replay({"startedAt": _iso(5), "budget": 30.0, "fromSimulationId": sim,
                          "packageDir": str(self.pkg.dir)}, params)
        self.assertIsNone(a.repeated_changed)
        self.assertIsNone(a.repeated_unconfirmed)

    def test_a_job_that_ended_before_this_start_was_sent_is_the_earlier_starts(self):
        params = {"packageDir": str(self.pkg.dir), "budget": 30.0}
        a = self._replay({"startedAt": _iso(-2), "budget": 30.0, "packageDir": str(self.pkg.dir)}, params,
                         ended=_iso(-1))
        self.assertIsNotNone(a.repeated_terminal)

    def test_a_job_that_began_before_this_start_and_ended_during_it_is_followed_not_called_earlier(self):
        # Inline r4987160676: its end time, not its start time, says whether it ended before this command.
        params = {"packageDir": str(self.pkg.dir), "budget": 30.0}
        a = self._replay({"startedAt": _iso(-2), "budget": 30.0, "packageDir": str(self.pkg.dir)}, params,
                         ended=_iso(1))
        self.assertIsNone(a.repeated_terminal)
        self.assertIsNone(a.repeated_changed)

    def test_the_recovered_jobs_own_budget_wins_over_the_journals(self):
        # Inline r4987160680: $100 first START (no job), $200 START made the job, a $200 retry recovers it.
        params = {"packageDir": str(self.pkg.dir), "budget": 200.0}
        a = self._replay({"startedAt": _iso(-2), "budget": 200.0, "packageDir": str(self.pkg.dir)}, params,
                         entry_params={**params, "budget": 100.0}, status="running")
        self.assertIsNone(a.repeated_changed)

    def test_a_budgetless_job_from_an_attempt_tagging_runtime_is_not_this_budgeted_commands(self):
        # Inline r4987658914: a live START without a budget, then a same-id retry with $30.
        params = {"packageDir": str(self.pkg.dir), "budget": 30.0}
        a = self._replay({"startedAt": _iso(-2), "packageDir": str(self.pkg.dir), "attemptId": "att-other"},
                         params, status="running", attempt_id="att-mine")
        self.assertIsNotNone(a.repeated_changed)
        a = self._replay({"startedAt": _iso(-2), "budget": 30.0, "packageDir": str(self.pkg.dir), "attemptId": "att-other"},
                         {**params, "budget": None}, status="running", attempt_id="att-mine")
        self.assertIsNotNone(a.repeated_changed)

    def test_the_not_applied_message_reports_the_tagged_jobs_own_terms(self):
        # Inline r4987767072: the first START asked $100 and was refused; a budgetless resume made the job.
        a = _args()
        a.repeated_changed = a.repeated_terminal = a.repeated_unconfirmed = None
        snap = {"meta": {"deployId": "dpl-0000beef", "packageId": "spider", "startedAt": "2026-12-19T08:00:05.000Z",
                         "packageDir": str(self.pkg.dir), "attemptId": "att-20261219T080005Z-0000bbbb"},
                "state": {"status": "running"}}
        entry = {"sentAt": "2026-12-19T07:59:00Z", "paramsKey": {"packageDir": str(self.pkg.dir), "budget": 100.0}}
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            deploy._note_recovered_replay(a, snap, {"packageDir": str(self.pkg.dir), "budget": 30.0}, entry, True,
                                          time.time(), True, "att-mine")
        self.assertIsNone(a.repeated_changed["oldBudget"])
        self.assertEqual(a.repeated_changed["sentAt"], "2026-12-19T08:00:05.000Z")
        self.assertIn("no budget", err.getvalue())
        self.assertNotIn("$100.00", err.getvalue())
        self.assertIn("att-20261219T080005Z-0000bbbb", err.getvalue())

    def test_recovery_reports_a_replay_whose_job_record_is_gone_as_that_replay(self):
        # Review 6423452856: explicit status showed it, automatic recovery said unknown.
        self._by_id()
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid)
        bare = lambda r, att: _ok({"requestId": r, "start": {"requestId": r, "outcome": "repeated", "simulation": False,
                                                             "deployId": "dpl-0000beef", "attemptId": att,
                                                             "startedAt": _iso(0), "at": _iso(0)}})
        out, err = self._start(AttemptCli([TIMEOUT, bare]))
        self.assertEqual(out, ("exit", 1))
        self.assertIn("was answered with job dpl-0000beef", err)
        self.assertIn("final report is no longer kept", err)
        self.assertNotIn("the reads of the job record found no job", err)
        # Inline r4987890763: a replay record is keyed by attempt; the request may still have a START pending.
        self.assertIsNone(self._journal()["resolved"])

    def test_the_steer_after_an_unreadable_poll_of_a_recovered_job_keeps_request_and_attempt(self):
        # Inline r4987890767
        self._by_id()
        att = "att-20261219T000000Z-0000aaaa"
        steer = deploy._poll_steer("spider", "dpl-req-20261028T000000Z-deadbeef", "dpl-0000beef", attempt=att)
        self.assertIn(f"status --request-id dpl-req-20261028T000000Z-deadbeef --attempt {att}", steer)
        self.assertIn("until job dpl-0000beef", steer)
        out = io.StringIO()
        with contextlib.redirect_stderr(out):
            deploy._unreadable_job(self.pkg, "dpl-0000beef", "dpl-req-20261028T000000Z-deadbeef", attempt=att)
        self.assertIn(f"--attempt {att}", out.getvalue())

    def _direct_replay(self, job_budget):
        # Review 6423611671's question: first START $100 refused; a later START made the job at
        # `job_budget`; this $30 retry gets the direct `repeated` reply.
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid, params={"packageDir": str(self.pkg.dir), "budget": 100.0})
        health = _ok({"statuses": [], "deploy": {"capabilities": {"deployStartRequestId": True, "deployStartOutcomeById": True}}})
        job = _status({"meta": {"deployId": "dpl-0000beef", "packageId": "spider", "requestId": rid, "budget": job_budget,
                                "packageDir": str(self.pkg.dir), "startedAt": _iso(-60),
                                "attemptId": "att-20261219T000000Z-0000bbbb"},
                       "state": {"status": "done", "overall": "live"}})
        self.addCleanup(setattr, deploy, "_START_OUTCOME_BY_ID", False)
        return self._main_create(FakeCli([health, _ok({"deployId": "dpl-0000beef", "state": "running", "phase": "create",
                                                       "monitor": "…", "requestId": rid, "repeated": True})] + [job] * 6))

    def test_a_direct_replay_matching_the_first_journal_entry_is_still_held_to_the_jobs_terms(self):
        # Review 6423810017's question: a $100 retry (as the journal's first START) replays a $50 job.
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid, params={"packageDir": str(self.pkg.dir), "budget": 100.0})
        health = _ok({"statuses": [], "deploy": {"capabilities": {"deployStartRequestId": True, "deployStartOutcomeById": True}}})
        job = _status({"meta": {"deployId": "dpl-0000beef", "packageId": "spider", "requestId": rid, "budget": 50.0,
                                "packageDir": str(self.pkg.dir), "startedAt": _iso(-60),
                                "attemptId": "att-20261219T000000Z-0000bbbb"},
                       "state": {"status": "done", "overall": "live"}})
        self.addCleanup(setattr, deploy, "_START_OUTCOME_BY_ID", False)
        code, _out, err = self._main_create(FakeCli([health, _ok({"deployId": "dpl-0000beef", "state": "running", "phase": "create",
                                                                  "monitor": "…", "requestId": rid, "repeated": True})] + [job] * 6),
                                            "--budget", "100")
        self.assertEqual(code, 1, err)
        self.assertIn("$50.00", err)

    def test_the_steer_after_a_named_job_carries_its_deploy_id_for_a_fallback_read(self):
        # Inline r4988004919
        self._by_id()
        att = "att-20261219T000000Z-0000aaaa"
        steer = deploy._poll_steer("spider", "dpl-req-20261028T000000Z-deadbeef", "dpl-0000beef", attempt=att)
        self.assertIn(f"status --request-id dpl-req-20261028T000000Z-deadbeef --attempt {att} --deploy-id dpl-0000beef", steer)

    def test_a_direct_replay_of_an_untagged_job_with_a_recorded_budget_is_held_to_it(self):
        # Review 6424279868's question: a pre-attempt client left the journal open and an untagged job running.
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid, params={"packageDir": str(self.pkg.dir), "budget": 100.0})
        health = _ok({"statuses": [], "deploy": {"capabilities": {"deployStartRequestId": True, "deployStartOutcomeById": True}}})
        job = _status({"meta": {"deployId": "dpl-0000beef", "packageId": "spider", "requestId": rid, "budget": 50.0,
                                "packageDir": str(self.pkg.dir), "startedAt": _iso(-60)},
                       "state": {"status": "done", "overall": "live"}})
        self.addCleanup(setattr, deploy, "_START_OUTCOME_BY_ID", False)
        code, _out, err = self._main_create(FakeCli([health, _ok({"deployId": "dpl-0000beef", "state": "running", "phase": "create",
                                                                  "monitor": "…", "requestId": rid, "repeated": True})] + [job] * 6),
                                            "--budget", "100")
        self.assertEqual(code, 1, err)
        self.assertIn("$50.00", err)

    def test_a_direct_replay_of_a_job_at_this_commands_terms_is_not_called_not_applied(self):
        code, _out, err = self._direct_replay(30.0)
        self.assertEqual(code, 0, err)
        self.assertNotIn("NOT applied", err)

    def test_a_direct_replay_of_a_job_at_other_terms_names_the_jobs_own_budget(self):
        code, _out, err = self._direct_replay(50.0)
        self.assertEqual(code, 1, err)
        self.assertIn("$50.00", err)
        self.assertNotIn("budget $100.00, and that is what deployed", err)

    def test_a_simulation_job_at_the_default_budget_is_a_budgetless_retrys(self):
        params = {"packageDir": str(self.pkg.dir), "budget": None}
        a = self._replay({"startedAt": _iso(-2), "budget": 1000.0, "packageDir": str(self.pkg.dir), "attemptId": "att-other",
                          "simulation": True}, params, status="running", attempt_id="att-mine")
        self.assertIsNone(a.repeated_changed)

    def test_the_journal_decides_only_when_the_job_records_no_budget(self):
        params = {"packageDir": str(self.pkg.dir), "budget": 200.0}
        a = self._replay({"startedAt": _iso(-2), "packageDir": str(self.pkg.dir)}, params,
                         entry_params={**params, "budget": 100.0}, status="running")
        self.assertIsNotNone(a.repeated_changed)

    def test_the_exact_follow_up_is_printed_and_journaled_before_start_is_sent(self):
        # Inline r4987160677: an outer exec deadline can kill this command during the START wait.
        self._by_id()
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid)
        fake = AttemptCli([TIMEOUT] + [_transport("closed")] * 3)
        out, err = self._start(fake)
        self.assertEqual(out, ("exit", 1))
        m = re.search(rf"status --request-id {rid} --attempt (\S+)", err)
        self.assertIsNotNone(m, err)
        self.assertLess(err.index(m.group(0)), err.index("senpi.deploy.start: timeout"))
        self.assertEqual(fake.att, m.group(1))
        attempt = self._journal()["attempts"][-1]
        self.assertEqual(attempt["attemptId"], m.group(1))
        self.assertEqual(attempt["budget"], 30.0)

    # ---- review r4986859468: a job recovered by id keeps the replay checks ----
    def _job(self, rid, started_s_ago, budget, overall="live"):
        return _status({"meta": {"deployId": "dpl-0000beef", "packageId": "spider", "requestId": rid,
                                 "startedAt": _iso(-started_s_ago), "budget": budget,
                                 "packageDir": str(self.pkg.dir)},
                        "state": {"status": "done", "overall": overall}})

    def test_a_changed_budget_retry_that_recovers_the_earlier_job_by_id_never_exits_0(self):
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid, params={"packageDir": str(self.pkg.dir), "budget": 50.0})
        code, _out, err = self._main_create(FakeCli([HEALTH_ADVERTISED, TIMEOUT] + [self._job(rid, 600, 50.0)] * 6))
        self.assertEqual(code, 1, err)
        self.assertIn("were NOT applied", err)

    def test_a_job_an_earlier_start_made_and_ended_never_exits_0_when_recovered_by_id(self):
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid)
        code, _out, err = self._main_create(FakeCli([HEALTH_ADVERTISED, TIMEOUT] + [self._job(rid, 600, 30.0)] * 6))
        self.assertEqual(code, 1, err)
        self.assertIn("this command started no deploy", err)

    def test_a_fresh_job_on_a_reused_id_after_an_earlier_refusal_still_exits_0(self):
        # The earlier START (budget 50) was refused and made no job; this one, at 30, made a fresh job.
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid, params={"packageDir": str(self.pkg.dir), "budget": 50.0})
        code, _out, err = self._main_create(FakeCli([HEALTH_ADVERTISED, TIMEOUT] + [self._job(rid, -1, 30.0)] * 6))
        self.assertEqual(code, 0, err)
        self.assertNotIn("NOT applied", err)

    def test_a_job_started_after_this_start_at_other_parameters_never_exits_0(self):
        # An earlier START still running its gates made the job after this one was sent: its own
        # budget says whose it is.
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid, params={"packageDir": str(self.pkg.dir), "budget": 50.0})
        code, _out, err = self._main_create(FakeCli([HEALTH_ADVERTISED, TIMEOUT] + [self._job(rid, -1, 50.0)] * 6))
        self.assertEqual(code, 1, err)
        self.assertIn("were NOT applied", err)

    def test_with_ids_advertised_a_job_with_another_request_id_is_never_adopted(self):
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid)
        fresh = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() + 1))
        other = _status({"meta": {"deployId": "dpl-other", "packageId": "spider", "startedAt": fresh,
                                  "requestId": "dpl-req-20261028T000001Z-0badf00d"},
                         "state": {"status": "running", "phase": "create"}})
        fake = FakeCli([TIMEOUT, other, other, other])
        out, err = self._start(fake)
        self.assertEqual(out, ("exit", 1))
        self.assertIn("MAY BE RUNNING", err)
        self.assertIsNone(self._journal()["resolved"])          # a retry must reuse this id

    def test_an_open_entry_is_reused_however_old_it_is(self):
        # A fresh id over an open entry is RT566-08's second funding, a day later as much as a minute
        # later: the first START may have been taken. Reuse is safe both ways (repeated, or a normal
        # start on a runtime that never saw the id).
        rid = "dpl-req-20261020T000000Z-deadbeef"
        self._seed_journal(rid, age_s=8 * 24 * 3600)
        fake = FakeCli([_ok({"deployId": "dpl-old", "state": "done", "requestId": rid, "repeated": True})])
        self.assertEqual(self._start(fake)[0], "dpl-old")
        self.assertEqual(_gw_params(fake.argv_for("senpi.deploy.start")[0])["requestId"], rid)

    def test_a_reused_id_stays_open_when_the_budget_is_spent_before_start(self):
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid)
        deploy.begin_command_budget(1)
        self.addCleanup(deploy.end_command_budget)
        fake = FakeCli([])
        out, err = self._start(fake)
        self.assertEqual(out, ("exit", 1))
        self.assertIn("NOTHING WAS DISPATCHED", err)
        self.assertEqual(fake.calls, [])
        deploy.end_command_budget()
        self.assertIsNone(self._journal()["resolved"])
        fake = FakeCli([_ok({"deployId": "dpl-old", "state": "running", "requestId": rid,
                             "repeated": True})])
        self.assertEqual(self._start(fake)[0], "dpl-old")
        self.assertEqual(_gw_params(fake.argv_for("senpi.deploy.start")[0])["requestId"], rid)

    def test_a_reused_id_stays_open_when_the_start_was_not_dispatched_or_refused(self):
        rid = "dpl-req-20261028T000000Z-deadbeef"
        for answer in (SPAWN_FAILED, _refused("unknown method: senpi.deploy.start"),
                       _refused("[E_DEPLOY_IN_PROGRESS] a deploy is already running")):
            self._seed_journal(rid)
            out, _err = self._start(FakeCli([answer]))
            self.assertEqual(out[0], "exit", answer)
            self.assertIsNone(self._journal()["resolved"], answer)

    def test_a_minted_id_is_closed_when_the_start_was_not_dispatched(self):
        out, _err = self._start(FakeCli([SPAWN_FAILED, SPAWN_FAILED]))
        self.assertEqual(out, ("exit", 1))
        self.assertEqual(self._journal()["resolved"], "not-dispatched")

    def test_advertised_an_open_id_goes_out_with_new_parameters_and_they_are_not_applied(self):
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid, params={"packageDir": str(self.pkg.dir), "budget": 50.0})
        fake = FakeCli([_ok({"deployId": "dpl-old", "state": "running", "requestId": rid,
                             "repeated": True})])
        out, err = self._start(fake)                          # this run asks for budget 30
        self.assertEqual(out, "dpl-old")
        params = _gw_params(fake.argv_for("senpi.deploy.start")[0])
        self.assertEqual((params["requestId"], params["budget"]), (rid, 30.0))
        self.assertIn("nothing new was started or funded", err)
        self.assertIn("budget $50.00", err)
        self.assertIn("(budget $30.00", err)
        self.assertIn("were NOT applied", err)
        self.assertEqual(self._journal()["resolved"], "dpl-old")   # closed

    def test_advertised_an_open_id_with_new_parameters_may_start_fresh(self):
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid, params={"packageDir": str(self.pkg.dir), "budget": 50.0})
        fake = FakeCli([_ok({"deployId": "dpl-new", "state": "running", "requestId": rid})])
        out, err = self._start(fake)
        self.assertEqual(out, "dpl-new")
        self.assertNotIn("NOT applied", err)
        self.assertEqual(self._journal()["resolved"], "dpl-new")

    def test_unconfirmed_support_refuses_an_open_id_with_other_parameters(self):
        rid = "dpl-req-20261028T000000Z-deadbeef"
        for caps in (None,):
            self._seed_journal(rid, params={"packageDir": str(self.pkg.dir), "budget": 50.0}, verb="runtime")
            fake = FakeCli([])
            out, err = self._start(fake, request_ids=caps)    # this run asks for budget 30
            self.assertEqual(out, ("exit", 2), caps)
            self.assertEqual(fake.calls, [])                  # nothing sent
            self.assertIn("[E_OPEN_DEPLOY_REQUEST]", err)
            self.assertIn(f"request id {rid}", err)
            self.assertIn("$50.00", err)
            self.assertIn("python3 deploy.py status", err)
            self.assertIn("Nothing was started", err)
            self.assertIsNone(self._journal()["resolved"])    # still open
            # The way out is CONDITIONAL on what status shows, and names the verb.
            self.assertIn("An earlier `runtime` START for spider", err)
            self.assertIn(f"It shows a job with request id {rid}: that START is accounted for", err)
            self.assertIn(f"It shows no job with request id {rid}: do not re-run anything", err)
            self.assertIn("A re-run of the earlier `runtime` would start a NEW deploy at $50.00", err)
            self.assertIn("ask what they want", err)
            self.assertNotIn("funds nothing twice", err)
            self.assertNotIn(".deploy-requests", err)
        # The same parameters reuse it.
        self._seed_journal(rid, params={"packageDir": str(self.pkg.dir), "budget": 30.0})
        fake = FakeCli([_ok({"deployId": "dpl-old", "state": "running", "requestId": rid,
                             "repeated": True})])
        self.assertEqual(self._start(fake, request_ids=None)[0], "dpl-old")

    # caps False: a runtime with no request ids can never show a job carrying this id, so the open
    # entry closes on what this command can read: a reply naming a job, or no job running.
    def _old_budget_entry(self, rid="dpl-req-20261028T000000Z-deadbeef", age_s=deploy.DEPLOY_START_WALL_S + 20):
        self._seed_journal(rid, age_s=age_s, params={"packageDir": str(self.pkg.dir), "budget": 50.0})

    def test_no_id_support_a_reply_naming_a_job_closes_the_open_entry(self):
        self._seed_journal("dpl-req-20261028T000000Z-deadbeef")         # same parameters
        fake = FakeCli([_ok({"deployId": "dpl-new", "state": "running"})])
        out, _err = self._start(fake, request_ids=False)
        self.assertEqual(out, "dpl-new")
        self.assertNotIn("requestId", _gw_params(fake.argv_for("senpi.deploy.start")[0]))
        self.assertEqual(self._journal()["resolved"], "dpl-new")

    def test_no_id_support_an_adopted_job_closes_the_open_entry(self):
        self._seed_journal("dpl-req-20261028T000000Z-deadbeef")
        fresh = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() + 1))
        fake = FakeCli([TIMEOUT, _status({"meta": {"deployId": "dpl-new", "packageId": "spider",
                                                   "startedAt": fresh},
                                          "state": {"status": "running"}})])
        out, _err = self._start(fake, request_ids=False)
        self.assertEqual(out, "dpl-new")
        self.assertEqual(self._journal()["resolved"], "dpl-new")

    def test_no_id_support_a_refused_start_leaves_the_open_entry(self):
        self._seed_journal("dpl-req-20261028T000000Z-deadbeef")
        out, _err = self._start(FakeCli([_refused("[E_DEPLOY_IN_PROGRESS] a deploy is running")]),
                                request_ids=False)
        self.assertEqual(out, ("exit", 2))
        self.assertIsNone(self._journal()["resolved"])

    def test_no_id_support_other_parameters_go_out_once_no_job_is_running(self):
        ended = {"meta": {"deployId": "dpl-old", "packageId": "spider"},
                 "state": {"status": "done", "overall": "failed"}}
        interrupted = {"meta": {"deployId": "dpl-old", "packageId": "spider"},
                       "state": {"status": "interrupted"}}
        for read in (_status(ended), _status(interrupted), _refused(NOT_FOUND)):
            self._old_budget_entry()
            fake = FakeCli([read, _ok({"deployId": "dpl-new", "state": "running"})])
            out, err = self._start(fake, request_ids=False)           # this run asks for budget 30
            self.assertEqual(out, "dpl-new", err)
            self.assertEqual([m for m, _ in fake.gateway()], ["senpi.deploy.status", "senpi.deploy.start"])
            params = _gw_params(fake.argv_for("senpi.deploy.start")[0])
            self.assertEqual(params["budget"], 30.0)
            self.assertNotIn("requestId", params)
            self.assertEqual(self._journal()["resolved"], "no-running-job")
            self.assertIn("no job is running", err)

    def test_no_id_support_other_parameters_stay_refused_while_it_cannot_say_no_job_is_running(self):
        rid = "dpl-req-20261028T000000Z-deadbeef"
        running = _status({"meta": {"deployId": "dpl-old", "packageId": "spider"},
                           "state": {"status": "running"}})
        other = _status({"meta": {"deployId": "dpl-o", "packageId": "other"},
                         "state": {"status": "running"}})
        broken = _status({"meta": {"deployId": "dpl-old"}})
        for read in (running, other, broken, TIMEOUT, SPAWN_FAILED, _refused("nope")):
            self._old_budget_entry(rid)
            fake = FakeCli([read])
            out, err = self._start(fake, request_ids=False)
            self.assertEqual(out, ("exit", 2), read)
            self.assertEqual(fake.argv_for("senpi.deploy.start"), [])
            self.assertIsNone(self._journal()["resolved"])
            self.assertIn("[E_OPEN_DEPLOY_REQUEST]", err)
            self.assertIn("Nothing was started", err)
            # The way out is one this runtime can reach: no job carries a request id here.
            self.assertIn("python3 deploy.py status", err)
            self.assertIn("re-run this command", err)
            self.assertNotIn(f"It shows a job with request id {rid}", err)

    def test_no_id_support_a_start_this_young_is_refused_without_a_read(self):
        self._old_budget_entry(age_s=5)
        fake = FakeCli([])
        out, err = self._start(fake, request_ids=False)
        self.assertEqual(out, ("exit", 2))
        self.assertEqual(fake.calls, [])
        self.assertIsNone(self._journal()["resolved"])
        self.assertIn("re-run this command", err)

    def test_no_id_support_an_unreadable_sent_time_is_refused_as_too_young(self):
        self._old_budget_entry()
        entry = self._journal()
        entry["sentAt"] = "?"
        (self.root / ".deploy-requests" / "spider.json").write_text(json.dumps(entry))
        fake = FakeCli([])
        self.assertEqual(self._start(fake, request_ids=False)[0], ("exit", 2))
        self.assertEqual(fake.calls, [])

    def test_no_id_support_a_budget_change_end_to_end(self):
        self._old_budget_entry()
        job = _status({"meta": {"deployId": "dpl-new", "packageId": "spider"},
                       "state": {"status": "done", "overall": "live"}})
        ended = _status({"meta": {"deployId": "dpl-old", "packageId": "spider"},
                         "state": {"status": "done", "overall": "failed"}})
        code, _out, err = self._main_create(FakeCli([HEALTH_PLAIN, ended,
                                                     _ok({"deployId": "dpl-new", "state": "running"}), job]))
        self.assertEqual(code, 0, err)
        self.assertEqual(self._journal()["resolved"], "no-running-job")

    def test_a_repeated_job_with_other_parameters_never_exits_zero(self):
        rid = "dpl-req-20261028T000000Z-deadbeef"
        ends = {"live": 1, "failed": 3, "refused": 2}
        for overall, want in ends.items():
            self._old_budget_entry(rid)
            fake = FakeCli([HEALTH_ADVERTISED,
                            _ok({"deployId": "dpl-old", "state": "running", "requestId": rid,
                                 "repeated": True}),
                            _status({"meta": {"deployId": "dpl-old", "packageId": "spider", "requestId": rid},
                                     "state": {"status": "done", "overall": overall}})])
            code, out, err = self._main_create(fake, "--json")        # asks for budget 30, job is 50
            self.assertEqual(code, want, overall)
            json.loads(out)                                           # stdout stays the snapshot
            if overall == "live":
                self.assertIn("Exit 1", err)
                self.assertIn("parameters were NOT applied", err)
                self.assertIn("$50.00", err)
                self.assertIn("python3 status.py spider", err)

    def test_a_repeated_job_with_other_parameters_that_had_ended_live_says_so_once(self):
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._old_budget_entry(rid)
        fake = FakeCli([HEALTH_ADVERTISED,
                        _ok({"deployId": "dpl-old", "state": "done", "requestId": rid, "repeated": True}),
                        _status({"meta": {"deployId": "dpl-old", "packageId": "spider", "requestId": rid},
                                 "state": {"status": "done", "overall": "live"}})])
        code, _out, err = self._main_create(fake)
        self.assertEqual(code, 1)
        self.assertEqual(err.count("\nExit 1:"), 1)
        self.assertIn("parameters were NOT applied", err)

    def test_a_repeated_job_with_the_same_parameters_still_exits_by_its_outcome(self):
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid)
        fake = FakeCli([HEALTH_ADVERTISED,
                        _ok({"deployId": "dpl-old", "state": "running", "requestId": rid, "repeated": True}),
                        _status({"meta": {"deployId": "dpl-old", "packageId": "spider", "requestId": rid},
                                 "state": {"status": "done", "overall": "live"}})])
        self.assertEqual(self._main_create(fake)[0], 0)

    def test_a_repeated_job_that_had_already_ended_live_never_exits_zero(self):
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid)
        fake = FakeCli([HEALTH_ADVERTISED,
                        _ok({"deployId": "dpl-old", "state": "done", "monitor": "…", "requestId": rid,
                             "repeated": True}),
                        _status({"meta": {"deployId": "dpl-old", "packageId": "spider", "requestId": rid},
                                 "state": {"status": "done", "overall": "live"}})])
        code, _out, err = self._main_create(fake)
        self.assertEqual(code, 1)
        self.assertIn("outcome of the earlier START sent at", err)
        self.assertIn("not a new deploy", err)
        self.assertIn("this command started no deploy", err)
        self.assertIn("python3 status.py spider", err)

    def test_start_is_not_sent_with_under_the_minimum_wall_clock_left(self):
        deploy.begin_command_budget(deploy.KILL_RESERVE_S + 2)   # 2 s of wall clock for START
        self.addCleanup(deploy.end_command_budget)
        fake = FakeCli([])
        out, err = self._start(fake)
        self.assertEqual(out, ("exit", 1))
        self.assertEqual(fake.calls, [])
        self.assertIn("NOTHING WAS DISPATCHED", err)
        self.assertEqual(self._journal()["resolved"], "not-sent")  # the minted id is closed

    def _status_cmd(self, snap):
        _cli._spawn = FakeCli([_status(snap)])
        err = io.StringIO()
        with self.assertRaises(SystemExit), contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(err):
            deploy.main(["deploy.py", "status"])
        return err.getvalue()

    def test_a_withheld_settlement_says_this_read_did_not_settle_not_that_the_request_is_open(self):
        # Inline 5004718622: the START reply may already have settled the receipt, or there is none.
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid)
        deploy._journal.resolve("spider", rid, "dpl-first")
        err = self._status_cmd({"meta": {"deployId": "dpl-first", "packageId": "spider", "requestId": rid},
                                "state": {"status": "interrupted"}, "capabilities": {"deployStatusSettlement": True},
                                "settlement": {"settleable": False, "why": "deploys/unexpected-live.json cannot be read"}})
        self.assertNotIn("stays open", err)
        self.assertIn("did not settle", err)
        self.assertIn("unexpected-live.json cannot be read", err)
        self.assertEqual(self._journal()["resolved"], "dpl-first")

    def test_status_never_settles_a_request_without_the_runtimes_positive_settlement_signal(self):
        # runtime#1240 r4999210467: a runtime that publishes `settlement` settles a START only on `settleable: true`.
        rid = "dpl-req-20261028T000000Z-deadbeef"
        caps = {"deployStatusSettlement": True}
        for withheld in ({"settleable": False, "why": "it recorded a LIVE strategy not confirmed closed: 7d3f (ACTIVE)"}, None):
            self._seed_journal(rid)
            self._status_cmd({"meta": {"deployId": "dpl-first", "packageId": "spider", "requestId": rid},
                              "state": {"status": "interrupted"}, "capabilities": caps,
                              **({"settlement": withheld} if withheld is not None else {})})
            self.assertIsNone(self._journal()["resolved"], withheld)
        self._status_cmd({"meta": {"deployId": "dpl-first", "packageId": "spider", "requestId": rid},
                          "state": {"status": "interrupted"}, "capabilities": caps, "settlement": {"settleable": True}})
        self.assertEqual(self._journal()["resolved"], "dpl-first")

    def test_status_closes_an_open_entry_whose_request_id_it_sees(self):
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_journal(rid)
        self._status_cmd({"meta": {"deployId": "dpl-first", "packageId": "spider", "requestId": rid},
                          "state": {"status": "done", "overall": "live"}})
        self.assertEqual(self._journal()["resolved"], "dpl-first")
        # …so a deliberate redeploy with other parameters is no longer blocked.
        fake = FakeCli([_ok({"deployId": "dpl-new"})])
        _cli._spawn = fake
        with contextlib.redirect_stderr(io.StringIO()):
            did = deploy.start_deploy(self.pkg, _args(budget=99.0, request_ids=True), lambda m: None)
        self.assertEqual(did, "dpl-new")
        self.assertNotEqual(_gw_params(fake.argv_for("senpi.deploy.start")[0])["requestId"], rid)

    def test_status_leaves_the_entry_open_when_it_sees_another_id_or_none(self):
        rid = "dpl-req-20261028T000000Z-deadbeef"
        for meta in ({"deployId": "dpl-x", "packageId": "spider",
                      "requestId": "dpl-req-20261028T000001Z-0badf00d"},
                     {"deployId": "dpl-y", "packageId": "spider"},
                     {"deployId": "dpl-z", "packageId": "polar", "requestId": rid}):
            self._seed_journal(rid)
            self._status_cmd({"meta": meta, "state": {"status": "done", "overall": "live"}})
            self.assertIsNone(self._journal()["resolved"], meta)

    def test_a_minted_entry_records_its_verb(self):
        self._start(FakeCli([TIMEOUT] + [_refused(NOT_FOUND)] * 3), cmd="runtime")
        self.assertEqual(self._journal()["verb"], "runtime")

    def test_the_status_summary_line_names_the_request_id(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            deploy.print_status("dpl-1", False, {"meta": {"deployId": "dpl-1", "packageId": "spider",
                                                          "requestId": "dpl-req-20261028T000000Z-deadbeef"},
                                                 "state": {"status": "running"}})
        self.assertIn("deploy dpl-1 (request id dpl-req-20261028T000000Z-deadbeef) — package spider",
                      out.getvalue().splitlines()[0])

    def test_the_journal_is_written_through_a_per_process_temp_file(self):
        names = []
        real = deploy.os.replace
        self.addCleanup(setattr, deploy.os, "replace", real)
        deploy.os.replace = lambda src, dst: names.append(Path(src).name) or real(src, dst)
        self._start(FakeCli([_ok({"deployId": "dpl-1"})]))
        self.assertTrue(names)
        self.assertTrue(all(n == f"spider.json.{os.getpid()}.tmp" for n in names), names)

    # helpers
    def _journal(self):
        return json.loads((self.root / ".deploy-requests" / "spider.json").read_text())

    def _seed_journal(self, rid, age_s=60, params=None, verb=None):
        d = self.root / ".deploy-requests"
        d.mkdir(parents=True, exist_ok=True)
        sent = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - age_s))
        (d / "spider.json").write_text(json.dumps({
            "packageId": "spider", "requestId": rid, "sentAt": sent, "resolved": None,
            **({"verb": verb} if verb else {}),
            "paramsKey": params or {"packageDir": str(self.pkg.dir), "budget": 30.0}}))

    def _start(self, fake, **kw):
        _cli._spawn = fake
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            try:
                kw.setdefault("request_ids", True)
                out = deploy.start_deploy(self.pkg, _args(budget=30.0, **kw), lambda m: None)
            except SystemExit as e:
                out = ("exit", e.code)
        return out, err.getvalue()


class RequestIdNotAdvertised(_JournalDir, unittest.TestCase):
    """An older runtime ignores an unknown param, so an id sent to it would be silently dropped and
    a retry could still fund twice. Without the advertisement nothing relies on an id: none is sent,
    none is journaled, and lost-reply recovery stays K1's package + start-time match."""

    def setUp(self):
        self._real, self._sleep = _cli._spawn, deploy.time.sleep
        deploy.time.sleep = lambda _s: None
        self._use_temp_root()

    def tearDown(self):
        _cli._spawn, deploy.time.sleep = self._real, self._sleep

    def test_not_advertised_no_request_id_is_sent_or_relied_on(self):
        fresh = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() + 1))
        job = {"meta": {"deployId": "dpl-0000beef", "packageId": "spider", "startedAt": fresh},
               "state": {"status": "done", "overall": "live"}}
        fake = FakeCli([HEALTH_PLAIN, TIMEOUT, _status(job), _status(job)])
        code, _out, err = self._main_create(fake)
        self.assertEqual(code, 0, err)
        self.assertEqual(fake.gateway()[0][0], "senpi.getHealthStatus")
        self.assertNotIn("requestId", _gw_params(fake.argv_for("senpi.deploy.start")[0]))
        self.assertFalse((self.root / ".deploy-requests").exists())
        self.assertIn("the gateway took job dpl-0000beef", err)    # K1's match, unchanged
        self.assertNotIn("request id", err)

    def test_an_unreadable_health_read_still_mints_an_id_but_matches_nothing_by_it(self):
        # Minting under an unknown capability is harmless (an older runtime ignores the param) and is
        # what lets a retry of THIS start be idempotent; matching a job by the id still needs True.
        fresh = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() + 1))
        other = {"meta": {"deployId": "dpl-x", "packageId": "spider", "startedAt": fresh,
                          "requestId": "dpl-req-20261028T000001Z-0badf00d"},
                 "state": {"status": "done", "overall": "live"}}
        fake = FakeCli([TIMEOUT, TIMEOUT, _status(other), _status(other)])
        code, _out, err = self._main_create(fake)
        sent = _gw_params(fake.argv_for("senpi.deploy.start")[0])["requestId"]
        self.assertRegex(sent, "^" + REQUEST_ID + "$")
        entry = json.loads((self.root / ".deploy-requests" / "spider.json").read_text())
        self.assertEqual(entry["requestId"], sent)
        # Not advertised: K1's package + start-time match adopts, the id is not consulted.
        self.assertEqual(code, 0, err)
        self.assertIn("the gateway took job dpl-x", err)

    def _seed_open(self, rid):
        RequestIdRetry._seed_journal(self, rid)

    def test_an_unreadable_capability_read_still_sends_the_open_journal_id(self):
        # The retry is exactly when the gateway is sick. An older runtime ignores the param, so
        # sending the open id is harmless, and a runtime that honours it returns the first job.
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_open(rid)
        fake = FakeCli([TIMEOUT,
                        _ok({"deployId": "dpl-first", "state": "running", "requestId": rid,
                             "repeated": True}),
                        _status({"meta": {"deployId": "dpl-first", "packageId": "spider"},
                                 "state": {"status": "done", "overall": "live"}})])
        code, _out, err = self._main_create(fake)
        self.assertEqual(code, 0, err)
        self.assertEqual(_gw_params(fake.argv_for("senpi.deploy.start")[0])["requestId"], rid)
        self.assertIn(f"request id {rid} already started job dpl-first", err)   # `repeated` is trusted

    def test_unreadable_capability_and_a_plain_start_reply_is_a_new_job(self):
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_open(rid)
        fake = FakeCli([TIMEOUT, _ok({"deployId": "dpl-new", "state": "running", "requestId": rid}),
                        _status({"meta": {"deployId": "dpl-new", "packageId": "spider"},
                                 "state": {"status": "done", "overall": "live"}})])
        code, _out, err = self._main_create(fake)
        self.assertEqual(code, 0, err)
        self.assertNotIn("already started", err)

    def test_unreadable_capability_never_adopts_by_request_id(self):
        # Adoption by id needs the advertisement: the lost-reply match stays package + start time,
        # so a job that started before this call is not adopted on its id alone.
        rid = "dpl-req-20261028T000000Z-deadbeef"
        self._seed_open(rid)
        old = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - 600))
        job = _status({"meta": {"deployId": "dpl-first", "packageId": "spider", "startedAt": old,
                                "requestId": rid}, "state": {"status": "running"}})
        fake = FakeCli([TIMEOUT, TIMEOUT, job, job, job])
        code, _out, err = self._main_create(fake)
        self.assertEqual(code, 1)
        self.assertIn("MAY BE RUNNING", err)
        self.assertEqual(_gw_params(fake.argv_for("senpi.deploy.start")[0])["requestId"], rid)
        self.assertIsNone(json.loads((self.root / ".deploy-requests" / "spider.json").read_text())["resolved"])

    def test_a_definite_answer_without_the_capability_sends_no_id_even_with_an_open_entry(self):
        self._seed_open("dpl-req-20261028T000000Z-deadbeef")
        fake = FakeCli([HEALTH_PLAIN, _ok({"deployId": "dpl-1"}),
                        _status({"state": {"status": "done", "overall": "live"}})])
        code, _out, _err = self._main_create(fake)
        self.assertEqual(code, 0)
        self.assertNotIn("requestId", _gw_params(fake.argv_for("senpi.deploy.start")[0]))

    def test_dry_run_makes_no_capability_read(self):
        fake = FakeCli([])
        code, out, _err = self._main_create(fake, "--dry-run")
        self.assertEqual(code, 0)
        self.assertEqual(fake.calls, [])
        self.assertIn("planned: senpi call senpi.deploy.start", out)


class Clock:
    """A fake clock for `time.time`, `time.monotonic` and `time.sleep`."""

    def __init__(self, test):
        self.now = 1_800_000_000.0
        for name in ("time", "monotonic", "sleep"):
            test.addCleanup(setattr, deploy.time, name, getattr(deploy.time, name))
        deploy.time.time = deploy.time.monotonic = lambda: self.now
        deploy.time.sleep = self.advance

    def advance(self, s):
        self.now += max(0.0, float(s))


class ClockedCli(FakeCli):
    """FakeCli on a fake clock: a TIMEOUT costs its whole wall budget plus the 2 s SIGTERM grace of
    `_kill_tree`; any other answer costs one second."""

    def __init__(self, clock, responses):
        super().__init__(responses)
        self.clock = clock

    def __call__(self, args, timeout=60):
        r = super().__call__(args, timeout)
        self.clock.advance(timeout + 2 if r[3] else 1)
        return r


class OneCommandBudget(_JournalDir, unittest.TestCase):
    """One deadline for the whole command: every gateway call (and the validate of the stale-proof
    repair) gets what is left of it, never more, so START + recovery reads + polls cannot add up past
    it. The terminal line states the budget and the time used."""

    def setUp(self):
        self._real = _cli._spawn
        self.clock = Clock(self)
        self._use_temp_root()

    def tearDown(self):
        _cli._spawn = self._real

    def test_the_whole_command_stays_inside_one_budget(self):
        # --max-wait 30 → budget 30 + START_RESERVE_S. Unclipped, START (40 s + kill) and three
        # recovery reads (40 s + kill each) would take ~180 s.
        budget = 30 + deploy.START_RESERVE_S
        t0 = self.clock.now
        fake = ClockedCli(self.clock, [HEALTH_ADVERTISED] + [TIMEOUT] * 10)
        code, _out, err = self._main_create(fake, "--max-wait", "30")
        used = self.clock.now - t0
        self.assertEqual(code, 1)
        self.assertLessEqual(used, budget)
        self.assertIn("MAY BE RUNNING", err)
        self.assertRegex(err, rf"command budget {budget}s, used \d+s")

    def test_the_stale_proof_repair_stays_inside_the_same_budget(self):
        budget = 30 + deploy.START_RESERVE_S
        t0 = self.clock.now
        fake = ClockedCli(self.clock, [HEALTH_PLAIN, _ok({"deployId": "dpl-a1b2c3d4"}),
                                       _status(_proof_refused("runtime_version_changed")),
                                       TIMEOUT,                    # a validate that never finishes
                                       _ok({"deployId": "dpl-e5f6a7b8"})]
                          + [_status({"state": {"status": "running", "phase": "create"}})] * 50)
        code, _out, _err = self._main_create(fake, "--max-wait", "30")
        self.assertLessEqual(self.clock.now - t0, budget)
        self.assertIn(code, (1, 2, 6))
        # validate's own timeout was clipped to what was left, not its 180 s, and the text says the
        # budget ran out rather than "validate did not PASS … fix what validate reported".
        self.assertLess(max(fake.timeouts), budget)
        self.assertIn("budget ran out before `senpi validate` finished", _err)
        self.assertNotIn("did not PASS", _err)

    def test_a_poll_that_outlives_the_budget_says_so_on_its_last_line(self):
        budget = 30 + deploy.START_RESERVE_S
        fake = ClockedCli(self.clock, [HEALTH_ADVERTISED, _ok({"deployId": "dpl-a1b2c3d4"})]
                          + [_status({"state": {"status": "running", "phase": "create"}})] * 200)
        code, out, err = self._main_create(fake, "--max-wait", "30")
        self.assertEqual(code, 6)
        self.assertIn("python3 deploy.py status", out + err)
        self.assertRegex(out + err, rf"command budget {budget}s, used \d+s")


class PollingText(_JournalDir, unittest.TestCase):
    """Every timeout / "may be running" line names ONE next step — `python3 deploy.py status` — says
    never to re-run create, and carries the request id the job will show (`meta.requestId`)."""

    def setUp(self):
        self._real, self._sleep = _cli._spawn, deploy.time.sleep
        deploy.time.sleep = lambda _s: None
        self._use_temp_root()

    def tearDown(self):
        _cli._spawn, deploy.time.sleep = self._real, self._sleep

    def _assert_polling_text(self, err, rid):
        self.assertIn("python3 deploy.py status", err)
        self.assertIn("Do not re-run create", err)
        self.assertIn(f"request id {rid}", err)
        self.assertNotIn("re-run create until", err)          # no conditional retry advice
        self.assertNotIn("retry", err.lower())
        self.assertNotIn("openclaw senpi deploy", err)

    def test_timeout_text_tells_the_agent_to_poll_status_never_to_re_run_create(self):
        gw = FakeRuntime(lose_replies=1, unreadable_status=3)
        code, _out, err = self._main_create(gw)
        self.assertEqual(code, 1)
        self._assert_polling_text(err, gw.starts[0]["requestId"])

    def test_a_start_with_no_deploy_id_carries_the_request_id(self):
        fake = FakeCli([HEALTH_ADVERTISED, _ok({"state": "running"})])
        code, _out, err = self._main_create(fake)
        self.assertEqual(code, 1)
        self._assert_polling_text(err, _gw_params(fake.argv_for("senpi.deploy.start")[0])["requestId"])

    def test_an_unreadable_job_carries_the_request_id(self):
        fake = FakeCli([HEALTH_ADVERTISED, _ok({"deployId": "dpl-1"})] + [_transport("closed")] * 200)
        code, _out, err = self._main_create(fake, "--max-wait", "0")
        self.assertEqual(code, 1)
        self._assert_polling_text(err, _gw_params(fake.argv_for("senpi.deploy.start")[0])["requestId"])

    def test_still_running_carries_the_request_id(self):
        fake = FakeCli([HEALTH_ADVERTISED, _ok({"deployId": "dpl-1"})]
                       + [_status({"state": {"status": "running", "phase": "create"}})] * 5)
        code, out, err = self._main_create(fake, "--max-wait", "0")
        self.assertEqual(code, 6)
        rid = _gw_params(fake.argv_for("senpi.deploy.start")[0])["requestId"]
        self.assertIn(f"request id {rid}", out + err)
        self.assertIn("Do not re-run create", out + err)


class ForwardedMaxWaitDefault(unittest.TestCase):
    """One flag, one meaning, one clock each: the number we FORWARD is the verb's wallet-ACTIVE budget
    (and it also sizes the job's wall-clock watchdog), while how long this script polls is its own
    budget. Defaulting the forwarded flag to 600 silently tripled the job cap on a multi-instance
    package. The poll budget stays short on purpose: a 600s foreground poll kept the agent polling the
    exec for ten minutes, and a killed or abandoned exec lost the report AND the exit code while the
    detached job ran on."""

    # Not an OpenClaw limit (exec yields at 10s, `process poll` ≤30s each, hard kill 1800s): the
    # ceiling this repo keeps the default poll budget under.
    POLL_CEILING = 180

    def setUp(self):
        self._cli_real = _cli._spawn
        self._ensure, self._validate, self._wait = (
            deploy.ensure_pkg, deploy.full_validate, deploy.wait_for_terminal)
        deploy.ensure_pkg = lambda arg, ref, log: _pkg()
        deploy.full_validate = lambda pkg: []
        self.waited = []
        deploy.wait_for_terminal = lambda did, budget, log, why=None: (
            self.waited.append(budget) or {"state": {"status": "done", "overall": "live"}})

    def tearDown(self):
        _cli._spawn = self._cli_real
        (deploy.ensure_pkg, deploy.full_validate,
         deploy.wait_for_terminal) = (self._ensure, self._validate, self._wait)

    def _create(self, *extra):
        # `main` reads `senpi.getHealthStatus` first (K2: does this runtime honour a request id?).
        fake = FakeCli([HEALTH_PLAIN, _ok({"deployId": "dpl-a1b2c3d4"}), (0, "done — live", "")])
        _cli._spawn = fake
        with self.assertRaises(SystemExit) as ctx:
            deploy.main(["deploy.py", "create", "spider", "--budget", "300", *extra])
        return _gw_params(fake.argv_for("senpi.deploy.start")[0]), ctx.exception.code

    def test_the_forwarded_default_is_the_verbs_own_150(self):
        params, code = self._create()
        self.assertEqual(params["maxWaitSec"], 150)
        self.assertEqual(code, 0)

    def test_an_explicit_value_is_forwarded_verbatim(self):
        params, _code = self._create("--max-wait", "900")
        self.assertEqual(params["maxWaitSec"], 900)

    def test_the_default_poll_budget_stays_short(self):
        # A job still running at the lapse is the PENDING path — exit 6, snapshot printed, "watch it
        # with deploy status" — which is the honest outcome. A long foreground poll is not: a killed
        # or abandoned exec gives the agent neither the report nor a code.
        self.assertLess(deploy.POLL_BUDGET, self.POLL_CEILING)
        self._create()
        self.assertEqual(self.waited, [deploy.POLL_BUDGET])

    def test_a_longer_explicit_max_wait_widens_the_poll_budget_too(self):
        self._create("--max-wait", "900")
        self.assertEqual(self.waited, [900])

    def test_a_shorter_explicit_max_wait_shortens_the_poll_budget_too(self):
        # Explicit wins in BOTH directions: a caller asking for a fast return must get one, not a
        # 600s floor they have no flag to lower.
        params, _code = self._create("--max-wait", "30")
        self.assertEqual(params["maxWaitSec"], 30)
        self.assertEqual(self.waited, [30])


class WaitForTerminal(unittest.TestCase):
    """The poll loop always passes the explicit deployId — the shape the C1/C2 bug broke."""

    def setUp(self):
        self._real_cli, self._real_sleep = _cli._spawn, deploy.time.sleep
        deploy.time.sleep = lambda _s: None

    def tearDown(self):
        _cli._spawn, deploy.time.sleep = self._real_cli, self._real_sleep

    def test_polls_with_the_explicit_id_until_the_job_is_terminal(self):
        fake = FakeCli([
            _status({"state": {"status": "running", "phase": "create"}}),
            _status({"state": {"status": "running", "phase": "install"}}),
            _status({"state": {"status": "done", "overall": "live"}}),
        ])
        _cli._spawn = fake
        snap = deploy.wait_for_terminal("dpl-a1b2c3d4", 600, lambda m: None)

        self.assertEqual(snap["state"], {"status": "done", "overall": "live"})
        # Every poll is an id-addressed `senpi.deploy.status` gateway call, 30 s RPC / 40 s wall.
        self.assertEqual(fake.gateway(), [("senpi.deploy.status", {"deployId": "dpl-a1b2c3d4"})] * 3)
        self.assertEqual(fake.timeouts, [40] * 3)
        for argv in fake.calls:
            self.assertEqual(argv[argv.index("--timeout") + 1], "30000")

    def test_a_running_job_is_never_treated_as_terminal(self):
        # If the gateway answered an id-addressed running job with `interrupted`, this loop would
        # return on the first poll and the wrapper would report a finished deploy seconds in.
        fake = FakeCli([_status({"state": {"status": "running", "phase": "create"}})] * 40)
        _cli._spawn = fake
        snap = deploy.wait_for_terminal("dpl-a1b2c3d4", 0, lambda m: None)
        self.assertEqual(snap["state"]["status"], "running")

    def test_an_interrupted_snapshot_is_terminal(self):
        _cli._spawn = FakeCli([_status({"state": {"status": "interrupted"}})])
        snap = deploy.wait_for_terminal("dpl-a1b2c3d4", 600, lambda m: None)
        self.assertEqual(snap["state"], {"status": "interrupted"})

    def test_unreadable_status_never_crashes_the_loop(self):
        _cli._spawn = FakeCli([_transport("closed"), TIMEOUT,
                               _status({"state": {"status": "done", "overall": "live"}})])
        snap = deploy.wait_for_terminal("dpl-a1b2c3d4", 600, lambda m: None)
        self.assertEqual(snap["state"]["overall"], "live")


class JsonModeStdout(unittest.TestCase):
    """In `--json` mode stdout is a MACHINE surface: exactly one parseable JSON document, on every
    path. The still-running trailer was printed to the same stdout right after the snapshot, so
    `json.loads` broke on precisely the outcome an agent has to parse to decide whether to keep
    watching. Prose belongs on stderr there."""

    def setUp(self):
        self._real_cli, self._real_sleep = _cli._spawn, deploy.time.sleep
        deploy.time.sleep = lambda _s: None

    def tearDown(self):
        _cli._spawn, deploy.time.sleep = self._real_cli, self._real_sleep

    def _run_json(self, snap):
        self.addCleanup(setattr, deploy, "POLL_BUDGET", deploy.POLL_BUDGET)
        deploy.POLL_BUDGET = 0          # one poll, then report whatever the job is doing
        _cli._spawn = FakeCli([_ok({"deployId": "dpl-a1b2c3d4"}), _status(snap)])
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = deploy.run_deploy(_pkg(), _args(budget=500.0, max_wait=0, json=True),
                                     lambda m: None)
        return code, out.getvalue(), err.getvalue()

    def test_a_still_running_job_leaves_stdout_parseable(self):
        code, out, err = self._run_json({"state": {"status": "running", "phase": "create"}})
        self.assertEqual(code, 6)
        self.assertEqual(json.loads(out)["state"]["status"], "running")   # ONE document, nothing after
        self.assertIn("Still running", err)                                # the steer is still said
        self.assertIn("python3 deploy.py status", err)

    def test_a_terminal_job_leaves_stdout_parseable(self):
        code, out, _err = self._run_json({"state": {"status": "done", "overall": "live"}})
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["state"]["overall"], "live")


class StatusIsAVerdictNotATransport(unittest.TestCase):
    """A snapshot is the answer whatever the job's outcome. (The old `deploy status` CLI verb exited
    with the JOB's D-12 code while printing the snapshot; reading that code as a health signal made `status_snapshot` discard every non-live snapshot: a refused deploy then
    polled as unreadable for the whole budget and reported a transport error (exit 1) instead of the
    refusal, and `deploy.py status` after one printed "No deploy job recorded — start one: create
    <id> --budget <usd>", steering at a FUNDED deploy over a job that had just been refused."""

    def setUp(self):
        self._real_cli, self._real_sleep = _cli._spawn, deploy.time.sleep
        deploy.time.sleep = lambda _s: None

    def tearDown(self):
        _cli._spawn, deploy.time.sleep = self._real_cli, self._real_sleep

    def test_a_snapshot_is_read_whatever_exit_code_status_carries(self):
        for snap in ({"state": {"status": "done", "overall": "refused"}},
                     {"state": {"status": "done", "overall": "failed"}},
                     {"state": {"status": "interrupted"}},
                     {"state": {"status": "running", "phase": "create"}}):
            _cli._spawn = FakeCli([_status(snap)])
            self.assertEqual(deploy.status_snapshot("dpl-a1b2c3d4"), snap)

    def test_only_a_call_that_produced_no_snapshot_is_unreadable(self):
        for response in (SPAWN_FAILED, TIMEOUT, _transport(), _refused(NOT_FOUND),
                         _refused("unknown method: senpi.deploy.status")):
            _cli._spawn = FakeCli([response])
            self.assertIsNone(deploy.status_snapshot(None))

    def test_a_refused_job_is_relayed_with_its_own_exit_code_not_polled_to_a_transport_error(self):
        rendered = "[E_FUNDS_BELOW_FLOOR] no budget is valid — nothing was created"
        refused = {"meta": {"deployId": "dpl-a1b2c3d4", "packageId": "spider"},
                   "state": {"status": "done", "overall": "refused"},
                   "report": {"overall": "refused", "steps": [{"step": "preflight", "detail": rendered}]}}
        fake = FakeCli([_ok({"deployId": "dpl-a1b2c3d4"}), _status(refused)])
        _cli._spawn = fake
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = deploy.run_deploy(_pkg(), _args(budget=500.0), lambda m: None)
        self.assertEqual(code, 2)
        self.assertIn(rendered, out.getvalue())
        self.assertNotIn("could not read", (out.getvalue() + err.getvalue()).lower())
        # One poll: the job was terminal on the first read, not re-read for the whole budget.
        self.assertEqual(len(fake.gateway("senpi.deploy.status")), 1)
        self.assertEqual(len(fake.calls), 2)        # the human form is rendered from that read


class RunDeployExitCodes(unittest.TestCase):
    def setUp(self):
        self._real_cli, self._real_sleep = _cli._spawn, deploy.time.sleep
        deploy.time.sleep = lambda _s: None

    def tearDown(self):
        _cli._spawn, deploy.time.sleep = self._real_cli, self._real_sleep

    def _run(self, overall):
        snap = {"state": {"status": "done", "overall": overall}}
        _cli._spawn = FakeCli([
            _ok({"deployId": "dpl-a1b2c3d4", "phase": "reconcile"}),
            _status(snap),
        ])
        return deploy.run_deploy(_pkg(), _args(budget=500.0), lambda m: None)

    # D-12: one exit code per terminal status, so a caller can branch without parsing the report.
    # 1 stays reserved for internal/transport errors, which is also the unknown-status fallback —
    # a status this wrapper has never heard of must never read as success.

    def test_live_exits_zero(self):
        self.assertEqual(self._run("live"), 0)

    def test_installed_unobserved_exits_four(self):
        self.assertEqual(self._run("installed-unobserved"), 4)

    def test_refused_exits_two(self):
        self.assertEqual(self._run("refused"), 2)

    def test_failed_exits_three(self):
        self.assertEqual(self._run("failed"), 3)

    def test_pending_exits_six(self):
        self.assertEqual(self._run("pending"), 6)

    def test_an_unknown_overall_exits_one_never_zero(self):
        self.assertEqual(self._run("something-new"), 1)

    def test_a_snapshot_with_no_state_exits_one_not_pending(self):
        # A broken gateway contract is an internal error, not "still running".
        self.assertEqual(deploy.exit_code_for({}), 1)
        self.assertEqual(deploy.exit_code_for({"state": {}}), 1)
        self.assertEqual(deploy.exit_code_for(None), 1)

    def test_an_interrupted_job_exits_five(self):
        _cli._spawn = FakeCli([
            _ok({"deployId": "dpl-a1b2c3d4", "phase": "reconcile"}),
            _status({"state": {"status": "interrupted"}}),
        ])
        self.assertEqual(deploy.run_deploy(_pkg(), _args(budget=500.0), lambda m: None), 5)

    def test_a_job_still_running_when_the_wrapper_gives_up_exits_six(self):
        # The job continues in the background — "not finished" is the honest answer, not success.
        self.addCleanup(setattr, deploy, "POLL_BUDGET", deploy.POLL_BUDGET)
        deploy.POLL_BUDGET = 0
        _cli._spawn = FakeCli([
            _ok({"deployId": "dpl-a1b2c3d4", "phase": "reconcile"}),
            _status({"state": {"status": "running", "phase": "create"}}),
        ])
        self.assertEqual(deploy.run_deploy(_pkg(), _args(budget=500.0, max_wait=0), lambda m: None), 6)


class StructuralGateRefusal(unittest.TestCase):
    """The wrapper's own pre-deploy pass is a GATE: a `full_validate` failure on create/runtime is
    deterministic, nothing was created, and re-running refuses identically — D-12's `2`. It exited
    `1`, whose taught meaning is the opposite ("the question could not be answered; the job may well
    be running: read `deploy status`"), which invites a blind retry of a refusal. (`verify` is not in
    this set: it deploys nothing, so there is no money for a pre-deploy gate to stand in front of.)"""

    def setUp(self):
        self._cli_real = _cli._spawn
        self._ensure, self._validate = deploy.ensure_pkg, deploy.full_validate
        self._universe = deploy.universe_report        # hermetic: `validate` would hit the network
        deploy.ensure_pkg = lambda arg, ref, log: _pkg()
        deploy.full_validate = lambda pkg: ["instance main: set runtime name: spider-main"]
        deploy.universe_report = lambda pkg: ([], None)

    def tearDown(self):
        _cli._spawn = self._cli_real
        deploy.ensure_pkg, deploy.full_validate = self._ensure, self._validate
        deploy.universe_report = self._universe

    def test_a_structural_refusal_exits_two_and_starts_nothing(self):
        for cmd in ("create", "runtime"):
            fake = FakeCli([])
            _cli._spawn = fake
            err = io.StringIO()
            with self.assertRaises(SystemExit) as ctx, contextlib.redirect_stderr(err):
                deploy.main(["deploy.py", cmd, "spider", "--budget", "300"])
            self.assertEqual(ctx.exception.code, 2, cmd)
            self.assertIn("to fix before deploy", err.getvalue())
            self.assertEqual(fake.calls, [], cmd)   # nothing dispatched, so nothing to go read

    def test_validate_keeps_the_same_refusal_code(self):
        # One gate, one code: the standalone preflight and the pre-deploy pass are the same check.
        _cli._spawn = FakeCli([])
        with self.assertRaises(SystemExit) as ctx, contextlib.redirect_stderr(io.StringIO()):
            deploy.main(["deploy.py", "validate", "spider"])
        self.assertEqual(ctx.exception.code, 2)


class StatusSubcommand(unittest.TestCase):
    """`status` reads the agent's LAST deploy job — there is one record per agent and it is not
    package-addressed. So a named package must be held against the snapshot, never decorated with it."""

    def setUp(self):
        self._real = _cli._spawn

    def tearDown(self):
        _cli._spawn = self._real

    @staticmethod
    def _snap(package_id="polar", overall="live"):
        return {"meta": {"deployId": "dpl-a1b2c3d4", "packageId": package_id},
                "state": {"status": "done", "overall": overall}}

    def _run(self, argv, responses):
        _cli._spawn = FakeCli(responses)
        err, out = io.StringIO(), io.StringIO()
        with self.assertRaises(SystemExit) as ctx, \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            deploy.main(argv)
        return ctx.exception.code, out.getvalue(), err.getvalue()

    def test_a_package_that_is_not_the_last_jobs_package_is_refused(self):
        # `deploy.py status spider` right after a polar deploy used to print polar's report and polar's
        # exit code under a spider prompt — an invitation to bind the wrong package's verdict.
        code, out, err = self._run(["deploy.py", "status", "spider"], [_status(self._snap("polar"))])
        # 1, not 2: 2 is "the deploy was refused, nothing created", which is false here — polar's
        # deploy may be live. This is "could not answer the question you asked".
        self.assertEqual(code, 1)
        self.assertIn("polar", err)
        self.assertIn("spider", err)
        self.assertNotIn("live", out)
        # 1 is also the retry class, so the refusal must say retrying is pointless and that it is
        # reporting no deploy state at all.
        self.assertIn("no deploy state", err.lower())
        self.assertIn("will refuse again", err.lower())

    def test_the_named_package_matching_the_job_reports_the_jobs_code(self):
        code, _out, _err = self._run(
            ["deploy.py", "status", "spider"],
            [_status(self._snap("spider"))])
        self.assertEqual(code, 0)

    def test_a_package_dir_path_matches_on_its_basename(self):
        code, _out, _err = self._run(
            ["deploy.py", "status", "/data/workspace/strategies/spider"],
            [_status(self._snap("spider"))])
        self.assertEqual(code, 0)

    def test_status_takes_no_package_at_all(self):
        code, _out, _err = self._run(
            ["deploy.py", "status"],
            [_status(self._snap("polar"))])
        self.assertEqual(code, 0)

    def test_an_argument_that_names_no_package_id_never_refuses_against_an_empty_name(self):
        # `Path(".").name` is "" — comparing that to the job's packageId refused naming '' as the
        # package the caller asked for, which is a refusal built out of nothing.
        for arg in (".", "/", "./"):
            code, _out, err = self._run(
                ["deploy.py", "status", arg],
                [_status(self._snap("polar"))])
            self.assertEqual(code, 0, f"{arg!r} must not refuse")
            self.assertNotIn("refusing", err.lower())
            self.assertIn("names no package", err.lower())   # said out loud, not silently accepted

    def test_ref_on_status_is_a_legible_refusal_not_an_argparse_usage_error(self):
        # argparse's own usage error exits 2 — "the deploy was refused" in the taught map. `status`
        # resolves no package, so --ref is meaningless here and must say so at exit 1 instead.
        fake = FakeCli([])
        _cli._spawn = fake
        err = io.StringIO()
        with self.assertRaises(SystemExit) as ctx, contextlib.redirect_stderr(err):
            deploy.main(["deploy.py", "status", "spider", "--ref", "some-branch"])
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("--ref", err.getvalue())
        self.assertEqual(fake.calls, [])

    def test_a_snapshot_that_names_no_package_is_flagged_never_silently_bound(self):
        snap = {"meta": {"deployId": "dpl-a1b2c3d4"}, "state": {"status": "done", "overall": "live"}}
        code, _out, err = self._run(
            ["deploy.py", "status", "spider"], [_status(snap)])
        self.assertEqual(code, 0)
        self.assertIn("spider", err)  # says out loud that it could not be confirmed

    def test_a_non_live_job_is_reported_never_read_as_no_job_recorded(self):
        # `status` after a refused (or failed, or still-running) job used to print "No deploy job
        # recorded on this agent. Start one: create <id> --budget <usd>" — a fabricated absence, and
        # a steer at a FUNDED deploy over a job that had just been refused.
        for overall, want_code in (("refused", 2), ("failed", 3)):
            code, out, err = self._run(["deploy.py", "status"], [_status(self._snap("polar", overall))])
            self.assertEqual(code, want_code)
            self.assertIn(f"dpl-a1b2c3d4 — package polar v?: done / {overall}", out)
            self.assertNotIn("no deploy job", err.lower())

    def test_a_still_running_job_reports_pending_not_an_absent_job(self):
        snap = {"meta": {"deployId": "dpl-a1b2c3d4", "packageId": "polar"},
                "state": {"status": "running", "phase": "create"}}
        code, out, err = self._run(
            ["deploy.py", "status"], [_status(snap)])
        self.assertEqual(code, 6)
        self.assertIn("running", out)
        self.assertNotIn("no deploy job", err.lower())

    def test_a_status_call_that_produced_no_snapshot_relays_the_gateways_own_words(self):
        # The one real absence: the gateway answers `[NOT_FOUND]` (carrying its own start command)
        # and no snapshot. Relay THAT — never a locally-composed absence, and never a `create
        # <id> --budget <usd>` this wrapper invented on top of it. Same on both error contracts.
        for answer in (_refused(NOT_FOUND), _refused_10x(NOT_FOUND, code="NOT_FOUND")):
            code, _out, err = self._run(["deploy.py", "status"], [answer])
            self.assertEqual(code, 1)
            self.assertIn("[NOT_FOUND] No deploy has been started", err)
            self.assertIn("no deploy job has ever run on this agent", err)
            self.assertNotIn("--budget", err)

    def test_an_unreadable_status_call_never_claims_there_is_no_job(self):
        for answer in (SPAWN_FAILED, TIMEOUT, _transport(),
                       _refused("unknown method: senpi.deploy.status")):
            code, _out, err = self._run(["deploy.py", "status"], [answer])
            self.assertEqual(code, 1)
            self.assertIn("senpi.deploy.status:", err)          # what the read answered
            self.assertNotIn("no deploy job has ever run", err.lower())
        for answer in (TIMEOUT, _transport()):
            _code, _out, err = self._run(["deploy.py", "status"], [answer])
            self.assertIn("a job may still be running", err)

    def test_a_plugin_without_the_status_method_is_steered_to_the_plugin_update(self):
        # The gateway answered `unknown method`: re-running cannot change that, so the steer is the
        # plugin update, never "the gateway is not answering".
        for answer in (_refused("unknown method: senpi.deploy.status"),
                       _refused_10x("unknown method: senpi.deploy.status")):
            code, _out, err = self._run(["deploy.py", "status"], [answer])
            self.assertEqual(code, 1)
            self.assertIn("Never reinstall the runtime yourself", err)
            self.assertNotIn("plugins install", err)
            self.assertIn("NOT known", err)
            self.assertNotIn("gateway is not answering", err)
            self.assertNotIn("no deploy job has ever run", err)

    def test_a_sigkilled_status_read_says_stop_and_when_not_re_run(self):
        # Every START/poll steer sends the agent here; "Re-run this command" here is the loop.
        code, _out, err = self._run(["deploy.py", "status"], [(-9, "", _cli.killed_note(-9))])
        self.assertEqual(code, _cli.EXIT_OOM)
        self.assertIn("killed by SIGKILL", err)
        self.assertIn("out of memory", err)
        self.assertIn("after the box restarts or memory frees", err)
        self.assertIn("a job may still be running", err)
        self.assertNotIn("Re-run this command", err)

    def test_a_status_read_killed_by_another_signal_keeps_the_re_run(self):
        code, _out, err = self._run(["deploy.py", "status"], [(-15, "", _cli.killed_note(-15))])
        self.assertEqual(code, 1)
        self.assertIn("Re-run this command", err)
        self.assertNotIn("memory", err)

    def test_no_openclaw_on_this_host_names_the_agent_box(self):
        code, _out, err = self._run(["deploy.py", "status"], [SPAWN_FAILED, SPAWN_FAILED])
        self.assertEqual(code, 1)
        self.assertIn("agent's own box", err)

    @staticmethod
    def _job(overall, simulation):
        """A terminal snapshot as the runtime's `senpi.deploy.status` returns it: the job meta (with
        `simulation: true` on a simulation job), its done state, and the report's own `overall`."""
        return {"meta": {"deployId": "dpl-a1b2c3d4", "packageId": "polar", "version": "1.0.0",
                         **({"simulation": True} if simulation else {})},
                "state": {"status": "done", "overall": overall},
                "report": {"packageId": "polar", "version": "1.0.0", "overall": overall, "instances": []}}

    def test_a_simulation_job_that_is_live_reads_running(self):
        code, out, _err = self._run(["deploy.py", "status"], [_status(self._job("live", simulation=True))])
        self.assertEqual(code, 0)
        summary, dumped = out.split("\n", 1)
        self.assertEqual(summary, "deploy dpl-a1b2c3d4 — package polar v1.0.0: done / running")
        doc = json.loads(dumped)
        self.assertEqual((doc["state"]["overall"], doc["report"]["overall"]), ("running", "running"))
        self.assertTrue(doc["meta"]["simulation"])
        self.assertNotRegex(out, r"\blive\b")

    def test_a_simulation_jobs_json_stays_as_the_runtime_sent_it(self):
        snap = self._job("live", simulation=True)
        code, out, _err = self._run(["deploy.py", "status", "--json"], [_status(snap)])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), snap)

    def test_a_live_job_and_a_simulation_not_live_keep_their_overall(self):
        for overall, simulation, want_code in (("live", False, 0), ("refused", True, 2), ("failed", True, 3)):
            code, out, _err = self._run(["deploy.py", "status"], [_status(self._job(overall, simulation))])
            self.assertEqual(code, want_code)
            summary, dumped = out.split("\n", 1)
            self.assertEqual(summary, f"deploy dpl-a1b2c3d4 — package polar v1.0.0: done / {overall}")
            self.assertEqual(json.loads(dumped), self._job(overall, simulation))
            self.assertNotIn("running", out)

    def test_status_is_one_gateway_read_and_no_cli_verb(self):
        fake = FakeCli([_status(self._snap("polar"))])
        _cli._spawn = fake
        with self.assertRaises(SystemExit), contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            deploy.main(["deploy.py", "status", "--json"])
        self.assertEqual(fake.gateway(), [("senpi.deploy.status", {})])
        self.assertEqual(len(fake.calls), 1)


class StatusByRequestIdJournal(_JournalDir, unittest.TestCase):
    """Review 6423810017: an exact status read resolves the shared request only for the newest attempt,
    and falls back to the job id this START already knows."""

    RID = "dpl-req-20261218T040257Z-793668ca"
    A = "att-20261218T040257Z-0000aaaa"
    B = "att-20261218T050000Z-0000bbbb"

    def setUp(self):
        self._real = _cli._spawn
        self._use_temp_root()

    def tearDown(self):
        _cli._spawn = self._real

    def _entry(self, attempts):
        d = self.root / ".deploy-requests"
        d.mkdir(parents=True, exist_ok=True)
        (d / "spider.json").write_text(json.dumps({
            "packageId": "spider", "requestId": self.RID, "sentAt": "2026-12-18T04:02:57Z", "resolved": None,
            "paramsKey": {"packageDir": "/pkg/spider", "budget": 30.0},
            "attempts": [{"attemptId": a, "sentAt": "2026-12-18T04:02:57.000Z"} for a in attempts]}))

    def _journal(self):
        return json.loads((self.root / ".deploy-requests" / "spider.json").read_text())

    def _run(self, responses, *extra):
        fake = FakeCli(responses)
        _cli._spawn = fake
        err, out = io.StringIO(), io.StringIO()
        with self.assertRaises(SystemExit) as ctx, contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            deploy.main(["deploy.py", "status", "--request-id", self.RID, *extra])
        return ctx.exception.code, out.getvalue(), err.getvalue(), fake

    def _replayed_job(self):
        return _status({"meta": {"deployId": "dpl-a1b2c3d4", "packageId": "spider", "requestId": self.RID,
                                 "startedAt": "2026-12-18T04:00:00.000Z", "budget": 30.0, "attemptId": "att-creator"},
                        "state": {"status": "done", "overall": "live"}, "replay": {"requestId": self.RID, "attemptId": self.A}})

    def test_an_older_attempts_report_never_resolves_a_request_a_newer_start_appended_to(self):
        # Inline r4988004914
        self._entry([self.A, self.B])
        code, _out, _err, _fake = self._run([self._replayed_job()], "--attempt", self.A)
        self.assertEqual(code, 0)
        self.assertIsNone(self._journal()["resolved"])

    def test_a_request_id_read_held_by_the_runtime_leaves_the_request_open(self):
        # runtime#1240 r4999210467: the request-only read answers the job for display, `settleable: false`.
        self._entry([self.A])
        job = _status({"meta": {"deployId": "dpl-a1b2c3d4", "packageId": "spider", "requestId": self.RID,
                                "startedAt": "2026-12-18T04:00:00.000Z", "attemptId": self.A},
                       "state": {"status": "interrupted"}, "capabilities": {"deployStatusSettlement": True},
                       "settlement": {"settleable": False, "why": "deploys/unexpected-live.json cannot be read"}})
        code, _out, err, _fake = self._run([job])
        self.assertIsNone(self._journal()["resolved"])
        self.assertIn("unexpected-live.json cannot be read", err)

    def test_the_newest_attempts_report_resolves_the_request(self):
        self._entry([self.A])
        code, _out, _err, _fake = self._run([self._replayed_job()], "--attempt", self.A)
        self.assertEqual(code, 0)
        self.assertIsNotNone(self._journal()["resolved"])

    def test_an_attempt_not_on_record_falls_back_to_the_known_job_id(self):
        # Inline r4988004919: the runtime sent the repeated reply but could not keep the replay record.
        self._entry([self.A])
        job = _status({"meta": {"deployId": "dpl-a1b2c3d4", "packageId": "spider", "requestId": self.RID,
                                "startedAt": "2026-12-18T04:00:00.000Z", "attemptId": "att-creator"},
                       "state": {"status": "done", "overall": "live"}})
        code, out, err, fake = self._run([_refused(f"[NOT_FOUND] No outcome is available for attempt {self.A} of request id {self.RID}."),
                                          job], "--attempt", self.A, "--deploy-id", "dpl-a1b2c3d4")
        self.assertEqual(code, 0, err)
        self.assertEqual(fake.gateway(), [("senpi.deploy.status", {"requestId": self.RID, "attemptId": self.A}),
                                          ("senpi.deploy.status", {"deployId": "dpl-a1b2c3d4"})])
        self.assertIn("dpl-a1b2c3d4", out)
        self.assertIn("not on record", err)
        self.assertIsNone(self._journal()["resolved"])              # read-only: it cannot be attributed

    def test_an_oom_killed_fallback_read_is_the_oom_stop(self):
        # Inline r4988249931
        self._entry([self.A])
        code, _out, _err, _fake = self._run([_refused(f"[NOT_FOUND] No outcome is available for attempt {self.A}."),
                                             (-9, "", _cli.killed_note(-9))],
                                            "--attempt", self.A, "--deploy-id", "dpl-a1b2c3d4")
        self.assertEqual(code, _cli.EXIT_OOM)

    def test_a_variant_job_resolves_the_request_of_the_package_it_was_named_with(self):
        # Review 6424132004's question: the runtime took the simulation's variant (another package id).
        self._entry([self.A])
        job = _status({"meta": {"deployId": "dpl-a1b2c3d4", "packageId": "spider-v2", "requestId": self.RID,
                                "startedAt": "2026-12-18T04:03:00.000Z", "attemptId": self.A,
                                "requestedPackageDir": "/pkg/spider"},
                       "state": {"status": "done", "overall": "live"}})
        code, _out, _err, _fake = self._run([job], "--attempt", self.A)
        self.assertEqual(code, 0)
        self.assertIsNotNone(self._journal()["resolved"])

    def _variant_entry(self, attempt_dirs):
        d = self.root / ".deploy-requests"
        d.mkdir(parents=True, exist_ok=True)
        (d / "spider.json").write_text(json.dumps({
            "packageId": "spider", "requestId": self.RID, "sentAt": "2026-12-18T04:02:57Z", "resolved": None,
            "paramsKey": {"packageDir": "/pkg/spider", "budget": 30.0},
            "attempts": [{"attemptId": a, "sentAt": "2026-12-18T04:02:57.000Z", "packageDir": d_} for a, d_ in attempt_dirs]}))

    def _variant_job(self, attempt, requested):
        return _status({"meta": {"deployId": "dpl-a1b2c3d4", "packageId": "spider-v2", "requestId": self.RID,
                                 "startedAt": "2026-12-18T04:03:00.000Z", "attemptId": attempt,
                                 "requestedPackageDir": requested},
                        "state": {"status": "done", "overall": "live"}})

    def test_a_variant_retry_from_another_dir_resolves_by_its_creating_attempts_dir(self):
        # Inline r4988373378: the first START came from /pkg/spider, the creating retry from /pkg2/spider.
        self._variant_entry([(self.A, "/pkg/spider"), (self.B, "/pkg2/spider")])
        code, _out, _err, _fake = self._run([self._variant_job(self.B, "/pkg2/spider")], "--attempt", self.B)
        self.assertEqual(code, 0)
        self.assertIsNotNone(self._journal()["resolved"])

    def test_a_variant_whose_creating_attempt_fell_out_of_the_journal_still_resolves(self):
        # Review 6424429705: the attempt list keeps 20; the dirs that asked under the id are kept apart.
        d = self.root / ".deploy-requests"
        d.mkdir(parents=True, exist_ok=True)
        (d / "spider.json").write_text(json.dumps({
            "packageId": "spider", "requestId": self.RID, "sentAt": "2026-12-18T04:02:57Z", "resolved": None,
            "paramsKey": {"packageDir": "/pkg/spider", "budget": 30.0},
            "packageDirs": ["/pkg/spider", "/pkg2/spider"],
            "attempts": [{"attemptId": self.A, "sentAt": "2026-12-18T04:02:57.000Z", "packageDir": "/pkg/spider"}]}))
        code, _out, _err, _fake = self._run([self._variant_job("att-20261218T040000Z-0000cccc", "/pkg2/spider")])
        self.assertEqual(code, 0)
        self.assertIsNone(self._journal()["resolved"])        # fenced: the creator is not the newest attempt
        self._variant_entry([(self.B, "/pkg2/spider")])
        entry = self._journal()
        entry["attempts"] = []                                  # the creator fell out
        entry["packageDirs"] = ["/pkg/spider", "/pkg2/spider"]
        (d / "spider.json").write_text(json.dumps(entry))
        code, _out, _err, _fake = self._run([self._variant_job(self.B, "/pkg2/spider")], "--attempt", self.B)
        self.assertEqual(code, 0)
        self.assertIsNotNone(self._journal()["resolved"])

    def test_reserving_an_attempt_keeps_the_dirs_that_asked_under_the_id(self):
        d = self.root / ".deploy-requests"
        self._variant_entry([])
        for i in range(25):
            deploy._journal.record_attempt("spider", self.RID, {"attemptId": f"att-{i}", "sentAt": "x",
                                                                "packageDir": f"/pkg{i % 3}/spider"})
        entry = self._journal()
        self.assertEqual(len(entry["attempts"]), deploy._journal.ATTEMPTS_KEEP)
        self.assertEqual(sorted(entry["packageDirs"]), ["/pkg/spider", "/pkg0/spider", "/pkg1/spider", "/pkg2/spider"])

    def test_a_variant_job_named_with_another_dir_than_its_creating_attempt_stays_open(self):
        self._variant_entry([(self.A, "/pkg/spider"), (self.B, "/pkg2/spider")])
        code, _out, _err, _fake = self._run([self._variant_job(self.B, "/pkg3/spider")], "--attempt", self.B)
        self.assertEqual(code, 0)
        self.assertIsNone(self._journal()["resolved"])

    def _writes(self):
        writes = []
        real = deploy._journal.write
        self.addCleanup(setattr, deploy._journal, "write", real)
        deploy._journal.write = lambda key, entry: (writes.append((key, dict(entry))), real(key, entry))[1]
        return writes

    def test_exact_status_keeps_the_effective_package_in_the_settlement_it_writes(self):
        # Inline 5005670358: the settle and the package are one fenced write.
        self._entry([self.A])
        writes = self._writes()
        job = _status({"meta": {"deployId": "dpl-a1b2c3d4", "packageId": "spider-v2", "requestId": self.RID,
                                "startedAt": "2026-12-18T04:03:00.000Z", "attemptId": self.A,
                                "requestedPackageDir": "/pkg/spider", "fromSimulationId": "simulation-x"},
                       "state": {"status": "done", "overall": "live"}})
        code, _out, _err, _fake = self._run([job], "--attempt", self.A)
        self.assertEqual(code, 0)
        self.assertEqual(self._journal()["resolved"], "dpl-a1b2c3d4")
        self.assertEqual(self._journal().get("jobPackageId"), "spider-v2")
        self.assertEqual([(k, e.get("resolved"), e.get("jobPackageId")) for k, e in writes],
                         [("spider", "dpl-a1b2c3d4", "spider-v2")])

    def test_status_enriches_a_take_live_receipt_settled_before_its_poll(self):
        # Inline 5005670358: the fresh acknowledgement settled the receipt; the command was cut off before its poll.
        self._entry([self.A])
        deploy._journal.resolve("spider", self.RID, "dpl-a1b2c3d4", self.A)
        code, _out, _err, _fake = self._run([self._variant_job(self.A, "/pkg/spider")], "--attempt", self.A)
        self.assertEqual(code, 0)
        self.assertEqual(self._journal().get("jobPackageId"), "spider-v2")

    def _main(self, *argv):
        fake = FakeCli(list(argv[-1]))
        _cli._spawn = fake
        err = io.StringIO()
        with self.assertRaises(SystemExit) as ctx, contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            deploy.main(["deploy.py", "status", *argv[:-1]])
        return ctx.exception.code, err.getvalue()

    def _advice(self, err):
        line = next(l for l in err.splitlines() if "job's report:" in l)
        return shlex.split(line.split("job's report:", 1)[1])

    def test_a_package_mismatch_on_exact_status_keeps_the_exact_lookup_in_its_advice(self):
        # Inline 5005670362: bare `status spider-v2` reads the agent's latest job, maybe another one.
        self._entry([self.A])
        code, err = self._main("spider", "--request-id", self.RID, "--attempt", self.A,
                               [self._variant_job(self.A, "/pkg/spider")])
        self.assertEqual(code, deploy.EXIT_INTERNAL)
        self.assertEqual(self._advice(err)[2:], ["status", "spider-v2", "--request-id", self.RID, "--attempt", self.A])

    def test_a_package_mismatch_on_the_fallback_history_read_keeps_the_deploy_id_in_its_advice(self):
        # Inline 5005670362
        self._entry([self.A])
        job = _status({"meta": {"deployId": "dpl-a1b2c3d4", "packageId": "spider-v2", "requestId": self.RID},
                       "state": {"status": "done", "overall": "live"}})
        code, err = self._main("spider", "--request-id", self.RID, "--attempt", self.A, "--deploy-id", "dpl-a1b2c3d4",
                               [_refused("[NOT_FOUND] No outcome is available for attempt x."), job])
        self.assertEqual(code, deploy.EXIT_INTERNAL)
        self.assertEqual(self._advice(err)[2:], ["status", "spider-v2", "--request-id", self.RID, "--attempt", self.A,
                                                 "--deploy-id", "dpl-a1b2c3d4"])

    def test_a_fallback_job_under_another_request_id_is_not_reported(self):
        self._entry([self.A])
        job = _status({"meta": {"deployId": "dpl-a1b2c3d4", "packageId": "spider", "requestId": "dpl-req-other"},
                       "state": {"status": "done", "overall": "live"}})
        code, out, _err, _fake = self._run([_refused("[NOT_FOUND] No outcome is available for attempt x."), job],
                                           "--attempt", self.A, "--deploy-id", "dpl-a1b2c3d4")
        self.assertEqual(code, 1)
        self.assertNotIn("live", out)


class StatusByRequestId(unittest.TestCase):
    """Review r4986859469: a refusal makes no job, so `status` (the latest job) can never show one
    that came after the START's recovery reads. `status --request-id R` reads that START itself, and
    with `--attempt A` holds the answer to the one START that sent A (review 6422938737)."""

    RID = "dpl-req-20261218T040257Z-793668ca"
    A = "att-20261218T040257Z-0000aaaa"
    OTHER = "att-20261218T040300Z-0000bbbb"

    def setUp(self):
        self._real = _cli._spawn

    def tearDown(self):
        _cli._spawn = self._real

    def _run(self, responses, *extra):
        fake = FakeCli(responses)
        _cli._spawn = fake
        err, out = io.StringIO(), io.StringIO()
        with self.assertRaises(SystemExit) as ctx, \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            deploy.main(["deploy.py", "status", "--request-id", self.RID, *extra])
        return ctx.exception.code, out.getvalue(), err.getvalue(), fake

    def _start(self, **start):
        return _ok({"requestId": self.RID, "start": {"requestId": self.RID, "simulation": False, **start},
                    "capabilities": {"deployStartOutcomeById": True}})

    def _refused(self, attempt_id):
        return self._start(outcome="refused", code="E_UPLOADED_PACKAGE_NOT_LIVE",
                           message="[E_UPLOADED_PACKAGE_NOT_LIVE] approve it.", at="2026-12-18T04:03:37.960Z",
                           startedAt="2026-12-18T04:02:57.100Z", **({"attemptId": attempt_id} if attempt_id else {}))

    def _pending(self, attempt_ids):
        return self._start(outcome="pending", startedAt="2026-12-18T04:02:57.100Z", attemptIds=attempt_ids)

    def _job(self, attempt_id, overall="live"):
        return _status({"meta": {"deployId": "dpl-a1b2c3d4", "packageId": "spider", "requestId": self.RID,
                                 "startedAt": "2026-12-18T04:02:58.000Z", "budget": 30.0,
                                 **({"attemptId": attempt_id} if attempt_id else {})},
                        "state": {"status": "done", "overall": overall}})

    def test_a_refusal_carrying_the_attempt_is_read_back_and_exits_2(self):
        code, _out, err, fake = self._run([self._refused(self.A)], "--attempt", self.A)
        self.assertEqual(code, 2)
        self.assertEqual(fake.gateway(), [("senpi.deploy.status", {"requestId": self.RID, "attemptId": self.A})])
        self.assertIn("[E_UPLOADED_PACKAGE_NOT_LIVE] approve it.", err)
        self.assertIn("Nothing was started", err)

    def test_another_starts_refusal_is_not_this_starts_answer(self):
        for att in (self.OTHER, None):
            code, _out, err, _fake = self._run([self._refused(att)], "--attempt", self.A)
            self.assertEqual(code, 1, att)
            self.assertIn("another START with this id", err)
            self.assertNotIn("Nothing was started", err)

    def test_a_refusal_without_the_attempt_is_not_a_verdict(self):
        code, _out, err, fake = self._run([self._refused(self.A)])
        self.assertEqual(fake.gateway(), [("senpi.deploy.status", {"requestId": self.RID})])   # job-first read
        self.assertEqual(code, 1)
        self.assertIn("[E_UPLOADED_PACKAGE_NOT_LIVE] approve it.", err)
        self.assertNotIn("Nothing was started", err)

    def test_a_start_still_running_its_checks_is_pending(self):
        for extra in ((), ("--attempt", self.A)):
            code, _out, err, _fake = self._run([self._pending([self.A])], *extra)
            self.assertEqual(code, deploy.EXIT_PENDING, extra)
            self.assertIn("still running its checks", err)

    def test_a_pending_record_without_the_attempt_is_not_this_start(self):
        code, _out, err, _fake = self._run([self._pending([self.OTHER])], "--attempt", self.A)
        self.assertEqual(code, 1)
        self.assertIn("unknown", err)

    def test_a_named_package_cannot_be_held_to_a_record_with_no_job(self):
        # Inline r4987070233: a refusal or pending record names no package.
        for answer in (self._refused(self.A), self._pending([self.A])):
            code, _out, err, _fake = self._run([answer], "spider", "--attempt", self.A)
            self.assertEqual(code, 1)
            self.assertIn("names no package", err)
            self.assertNotIn("Nothing was started", err)

    def test_the_job_this_attempt_made_is_reported_like_status(self):
        code, out, _err, _fake = self._run([self._job(self.A)], "--attempt", self.A)
        self.assertEqual(code, 0)
        self.assertIn("dpl-a1b2c3d4", out)

    def test_a_job_another_start_made_is_history_and_this_start_unknown(self):
        # Inline r4987160675: a $50 job an earlier START made must not answer a $30 retry.
        for att in (self.OTHER, None):
            code, out, err, _fake = self._run([self._job(att)], "--attempt", self.A)
            self.assertEqual(code, 1, att)
            self.assertIn("history", err.lower())
            self.assertNotIn("live", out)

    def test_a_job_that_carries_the_id_is_reported_like_status_without_an_attempt(self):
        code, out, _err, _fake = self._run([self._job(None)])
        self.assertEqual(code, 0)
        self.assertIn("dpl-a1b2c3d4", out)

    def test_a_job_without_the_id_means_this_runtime_cannot_read_by_id(self):
        snap = {"meta": {"deployId": "dpl-a1b2c3d4", "packageId": "spider", "requestId": "dpl-req-other"},
                "state": {"status": "done", "overall": "live"}}
        code, out, err, _fake = self._run([_status(snap)])
        self.assertEqual(code, 1)
        self.assertNotIn("live", out)
        self.assertIn("unknown", err)

    def test_no_record_under_the_id_is_unknown_never_nothing_started(self):
        code, _out, err, _fake = self._run([_refused(
            f"[NOT_FOUND] No outcome is available for request id {self.RID} on this agent.")])
        self.assertEqual(code, 1)
        self.assertIn("No outcome is available", err)
        self.assertIn("unknown", err)
        # runtime#1240 review r4988129530: refusals and replays share the retained records.
        self.assertIn("refusals and replays share the newest 50 records", err)

    def test_an_unreadable_record_is_unknown(self):
        code, _out, err, _fake = self._run([_transport("closed")])
        self.assertEqual(code, 1)
        self.assertIn("unknown", err)

    def test_a_retry_answered_with_the_existing_job_reads_it_back(self):
        # Review r4987538921: the job keeps its creator's attempt; the replay names this one.
        snap = {"meta": {"deployId": "dpl-a1b2c3d4", "packageId": "spider", "requestId": self.RID,
                         "startedAt": "2026-12-18T04:00:00.000Z", "budget": 30.0, "attemptId": self.OTHER},
                "state": {"status": "done", "overall": "live"}, "replay": {"requestId": self.RID, "attemptId": self.A}}
        code, out, err, _fake = self._run([_status(snap)], "--attempt", self.A)
        self.assertEqual(code, 0)
        self.assertIn("dpl-a1b2c3d4", out)
        self.assertIn(f"attempt {self.A} was answered with job dpl-a1b2c3d4", err)

    def test_a_replay_whose_job_journal_is_gone_names_the_job_and_stays_unknown(self):
        # Inline r4987658916: the runtime still holds the replay record, not the job's report.
        code, _out, err, _fake = self._run([self._start(outcome="repeated", deployId="dpl-a1b2c3d4", attemptId=self.A,
                                                        startedAt="2026-12-18T04:02:57.100Z", at="2026-12-18T04:02:58.000Z")],
                                           "--attempt", self.A)
        self.assertEqual(code, 1)
        self.assertIn(f"attempt {self.A} was answered with job dpl-a1b2c3d4", err)
        self.assertIn("its final report is no longer kept", err)
        self.assertNotIn("cannot read a START by its request id", err)

    def test_a_pruned_replay_under_a_named_package_says_the_package_is_unverified(self):
        # Inline r4987767075: the bare record names no package; the follow-up is that world's inventory.
        for sim, flag in ((False, ""), (True, " --simulation")):
            code, _out, err, _fake = self._run([self._start(outcome="repeated", deployId="dpl-a1b2c3d4", attemptId=self.A,
                                                            simulation=sim, startedAt="2026-12-18T04:02:57.100Z",
                                                            at="2026-12-18T04:02:58.000Z")],
                                               "spider", "--attempt", self.A)
            self.assertEqual(code, 1)
            self.assertIn(f"attempt {self.A} was answered with job dpl-a1b2c3d4", err)
            self.assertIn("The package spider is not verified", err)
            self.assertIn(f"status.py spider{flag}   ", err)
            self.assertIn("Current inventory in the", err)

    def test_a_pruned_replay_that_names_its_package_scopes_the_follow_up_to_that_package(self):
        # runtime#1240 review 6431998595: the replay record names the variant its job ran under.
        code, _out, err, _fake = self._run([self._start(outcome="repeated", deployId="dpl-a1b2c3d4", attemptId=self.A,
                                                        packageId="spider-variant-1", startedAt="2026-12-18T04:02:57.100Z",
                                                        at="2026-12-18T04:02:58.000Z")],
                                           "spider", "--attempt", self.A)
        self.assertEqual(code, 1)
        self.assertIn("status.py spider-variant-1   ", err)
        self.assertNotIn("status.py spider   ", err)
        self.assertNotIn("is not verified", err)
        self.assertIn("ran under spider-variant-1", err)

    def test_a_pruned_replay_follow_up_passes_a_package_dir_as_one_quoted_id(self):
        # Inline r4987890764: status.py filters by package id.
        code, _out, err, _fake = self._run([self._start(outcome="repeated", deployId="dpl-a1b2c3d4", attemptId=self.A,
                                                        simulation=True, startedAt="2026-12-18T04:02:57.100Z",
                                                        at="2026-12-18T04:02:58.000Z")],
                                           "/data/workspace/strategies/my pkg", "--attempt", self.A)
        self.assertEqual(code, 1)
        self.assertIn("status.py 'my pkg' --simulation   ", err)
        self.assertNotIn("/data/workspace/strategies", err.split("Current inventory")[-1])

    def test_a_deploy_id_without_request_id_and_attempt_is_refused_before_any_read(self):
        # Inline r4988249925: a bare --deploy-id would read the last job and could resolve its entry.
        for argv in (["--deploy-id", "dpl-a1b2c3d4"], ["--request-id", self.RID, "--deploy-id", "dpl-a1b2c3d4"]):
            fake = FakeCli([])
            _cli._spawn = fake
            with self.assertRaises(SystemExit) as ctx, contextlib.redirect_stderr(io.StringIO()), \
                    contextlib.redirect_stdout(io.StringIO()):
                deploy.main(["deploy.py", "status", *argv])
            self.assertEqual(ctx.exception.code, 1, argv)
            self.assertEqual(fake.calls, [])

    def test_an_attempt_without_a_request_id_is_refused_before_any_read(self):
        # Review r4987538924: it would read the agent's last job and could resolve an unrelated entry.
        fake = FakeCli([])
        _cli._spawn = fake
        err = io.StringIO()
        with self.assertRaises(SystemExit) as ctx, contextlib.redirect_stderr(err), \
                contextlib.redirect_stdout(io.StringIO()):
            deploy.main(["deploy.py", "status", "--attempt", self.A])
        self.assertEqual(ctx.exception.code, 1)
        self.assertEqual(fake.calls, [])
        self.assertIn("--request-id", err.getvalue())

    def test_a_missing_attempt_keeps_the_runtimes_attempt_scoped_words(self):
        # Review r4987538925: another START's job may still hold the id.
        code, _out, err, _fake = self._run([_refused(
            f"[NOT_FOUND] No outcome is available for attempt {self.A} of request id {self.RID} on this agent.")],
            "--attempt", self.A)
        self.assertEqual(code, 1)
        self.assertIn(f"attempt {self.A} of request id", err)
        self.assertNotIn("no job carries it", err)

    def test_a_malformed_id_or_attempt_is_refused_before_any_read(self):
        for argv in (["--request-id", "not an id"], ["--request-id", self.RID, "--attempt", "not an attempt"]):
            fake = FakeCli([])
            _cli._spawn = fake
            with self.assertRaises(SystemExit) as ctx, contextlib.redirect_stderr(io.StringIO()), \
                    contextlib.redirect_stdout(io.StringIO()):
                deploy.main(["deploy.py", "status", *argv])
            self.assertEqual(ctx.exception.code, 1, argv)
            self.assertEqual(fake.calls, [])

class UniverseGateOwnership(unittest.TestCase):
    """The live-universe invariant belongs to the VERB now (`[E_UNIVERSE_NOT_LIVE]`, pre-money,
    fail-closed on an unreadable instrument list). This wrapper's own fail-open preflight is gone:
    keeping a gate that proceeds when the list is unreachable in FRONT of one that refuses is the
    two-producer drift the move exists to end."""

    def setUp(self):
        self._real_cli, self._real_sleep = _cli._spawn, deploy.time.sleep
        deploy.time.sleep = lambda _s: None

    def tearDown(self):
        _cli._spawn, deploy.time.sleep = self._real_cli, self._real_sleep

    def test_action_subcommands_have_no_local_universe_gate(self):
        self.assertFalse(hasattr(deploy, "universe_preflight"))

    def test_universe_refusal_relays_verbatim_with_exit_2(self):
        # The verb's refusal reaches the wrapper through the ordinary status relay: no local
        # re-derivation, no second wording — the report is printed exactly as the job recorded it.
        rendered = ("[E_UNIVERSE_NOT_LIVE] 1 hardcoded instrument(s) in this package are not live "
                    "on Hyperliquid. Nothing was created — xyz:NASDAQ")
        _cli._spawn = FakeCli([
            _ok({"deployId": "dpl-a1b2c3d4", "phase": "reconcile"}),
            _status({"state": {"status": "done", "overall": "refused"},
                     "report": {"overall": "refused", "instances": [
                         {"instance": "main", "steps": {"reconcile": {"status": "refused",
                                                                      "detail": rendered}}}]}}),
        ])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = deploy.run_deploy(_pkg(), _args(budget=500.0), lambda m: None)
        self.assertEqual(code, 2)
        self.assertIn(rendered, out.getvalue())


def _proof_refused(reason, instance_dir=None, detail=None, instances=("main",), other=None):
    """A terminal snapshot for a deploy the PROOF GATE refused, shaped as the verb really writes it.

    The gate records the same package-wide refusal on every instance not already recorded, with a
    small machine-readable bag beside the prose: `reason` (which of the three proof states this is),
    `instance_dir` (the failing instance's directory RELATIVE to the package root — the key is not
    `instance`, which the emitted event already uses for the MANIFEST name), and `code`. Runtime:
    `src/deploy/orchestrator.ts` (the `deploy.proof` span) + `src/deploy/proof-gate.ts`.
    """
    codes = {"runtime_version_changed": "E_VALIDATE_RUNTIME_VERSION_CHANGED",
             "content_changed": "E_VALIDATE_CONTENT_CHANGED",
             "no_proof": "E_VALIDATE_NO_PROOF"}
    evidence = {"reason": reason, "code": codes.get(reason, "E_VALIDATE_NO_PROOF")}
    if instance_dir is not None:
        evidence["instance_dir"] = instance_dir
    rows = []
    for name in instances:
        rows.append({"instance": name,
                     "steps": {"reconcile": {"status": "refused",
                                             "detail": detail if detail is not None else
                                             f"[{evidence['code']}] the proof for {name} …",
                                             "evidence": evidence},
                               "preflight": {"status": "pending", "detail": "not reached"},
                               "create": {"status": "pending", "detail": "not reached"},
                               "install": {"status": "pending", "detail": "not reached"},
                               "observe": {"status": "pending", "detail": "not reached"}}})
    if other is not None:
        rows.append(other)
    return {"meta": {"deployId": "dpl-a1b2c3d4", "packageId": "spider"},
            "state": {"status": "done", "overall": "refused"},
            "report": {"packageId": "spider", "version": "1.0.0", "overall": "refused",
                       "instances": rows}}


def _verbs(fake):
    """Every call as what it ran: `senpi deploy` (the `senpi.deploy.start` gateway call) ·
    `senpi deploy status` (`senpi.deploy.status`) · `senpi validate` (still a CLI verb)."""
    out = []
    for c in fake.calls:
        method = _gw_method(c)
        if method == "senpi.deploy.start":
            out.append("senpi deploy")
        elif method == "senpi.deploy.status":
            out.append("senpi deploy status")
        elif method:
            out.append(method)
        else:   # a CLI verb: `senpi validate …`, or `openclaw senpi validate …` without the daemon
            out.append(" ".join(c[1:3] if c[0] == "openclaw" else c[0:2]))
    return out


class StaleProofRepair(unittest.TestCase):
    """The fleet updates the runtime IN PLACE, hourly, and every update invalidates every
    `.senpi-proof.json` on the box by the `runtime_version_changed` reason. Relaying that refusal
    would turn our own release cadence into a fleet-wide deploy outage, so this wrapper re-proves
    the package and re-runs the deploy ONCE for that reason — and for no other.

    `no_proof` and `content_changed` are NOT repaired: both mean a human or an agent changed
    something (or never proved it), and that has to reach them."""

    def setUp(self):
        self._real_cli, self._real_sleep = _cli._spawn, deploy.time.sleep
        deploy.time.sleep = lambda _s: None

    def tearDown(self):
        _cli._spawn, deploy.time.sleep = self._real_cli, self._real_sleep

    def _run(self, responses, pkg=None, **kw):
        # `poll_budget=0`: every snapshot here is terminal on the first read, so the loop must not
        # spend a real 150s re-reading a fake CLI that has run out of answers.
        kw.setdefault("poll_budget", 0)
        fake = FakeCli(responses)
        _cli._spawn = fake
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = deploy.run_deploy(pkg or _pkg(), _args(budget=100.0, **kw), lambda m: None)
        return code, fake, out.getvalue(), err.getvalue()

    @staticmethod
    def _repaired(reason="runtime_version_changed", instance_dir=None, validate=(0, "PASS", "")):
        live = {"state": {"status": "done", "overall": "live"}}
        return [_ok({"deployId": "dpl-a1b2c3d4"}),
                _status(_proof_refused(reason, instance_dir)),
                validate,
                _ok({"deployId": "dpl-e5f6a7b8"}),
                _status(live),
                (0, "deploy dpl-e5f6a7b8 — done — live", "")]

    def test_a_proof_that_predates_the_runtime_is_re_proven_and_the_deploy_re_run_once(self):
        code, fake, out, _err = self._run(self._repaired())
        self.assertEqual(code, 0)
        # No trailing status call: the report is rendered from the snapshot the poll already read.
        self.assertEqual(_verbs(fake), ["senpi deploy", "senpi deploy status", "senpi validate",
                                        "senpi deploy", "senpi deploy status"])
        # The re-proof targets the DIRECTORY the gate names — never the manifest instance name.
        self.assertEqual(fake.argv_for("validate")[0],
                         ["senpi", "validate", "/pkg/spider", "--stage", "live"])
        self.assertIn("live", out)

    def test_a_killed_re_proof_is_not_a_validate_fail(self):
        # A SIGKILLed validate never finished: no verdict on the package, and never "fix what validate
        # reported" (there is nothing to fix) or a re-run into the box that killed it.
        code, fake, out, err = self._run(self._repaired(validate=(-9, "", _cli.killed_note(-9)))[:3])
        # The same exit as the same kill on the fork path, never the refusal's 2 (whose playbook step,
        # "create repairs it", is a re-run into the box that killed validate).
        self.assertEqual(code, _cli.EXIT_OOM)
        self.assertEqual(out, "")                          # no refused snapshot on stdout
        self.assertEqual(len(fake.argv_for("validate")), 1)
        self.assertEqual(len(fake.gateway("senpi.deploy.start")), 1)   # the deploy was NOT re-run
        self.assertIn("killed by SIGKILL", err)
        self.assertIn("NOT a verdict on the package", err)
        self.assertIn("out of memory", err)
        self.assertIn("after the box restarts or memory frees", err)
        self.assertNotIn("did not PASS", err)
        self.assertNotIn("Fix what validate reported", err)

    def test_a_re_proof_killed_by_another_signal_is_no_verdict_and_not_out_of_memory(self):
        code, _fake, _out, err = self._run(self._repaired(validate=(-15, "", _cli.killed_note(-15)))[:3])
        self.assertEqual(code, deploy.EXIT_INTERNAL)       # as on the fork path: no verdict, not refused
        self.assertIn("NOT a verdict on the package", err)
        self.assertIn("Re-run this command", err)
        self.assertNotIn("memory", err)
        self.assertNotIn("did not PASS", err)

    def test_the_re_proof_asks_for_the_depth_that_records_a_proof_rather_than_defaulting_to_it(self):
        # A proof is written only when the run is proof-ELIGIBLE: PASS **and** `depth === "live"`
        # **and** unscoped **and** not `--no-attest` (runtime `src/validate/run.ts`,
        # `proof_eligible`). Two of those arrive from CLI DEFAULTS, and a default that moves would
        # leave this re-running the deploy after a validation that recorded nothing. The one we can
        # state, we state — the flag is `--stage`, not `--depth`.
        _code, fake, _out, _err = self._run(self._repaired())
        argv = fake.argv_for("validate")[0]
        self.assertEqual(argv[argv.index("--stage") + 1], "live")
        # …and never the two flags that make a passing run record nothing.
        self.assertNotIn("--scanner", argv)
        self.assertNotIn("--no-attest", argv)

    def test_the_reason_is_read_from_the_structured_evidence_not_the_refusal_prose(self):
        # The three proof reasons are ONE code family whose wording the runtime owns and rewords.
        # A wrapper keyed on the words repairs the wrong one the day the sentence changes: here the
        # prose says "predates the running runtime" while the evidence says the CONTENT moved.
        code, fake, _out, _err = self._run([
            _ok({"deployId": "dpl-a1b2c3d4"}),
            _status(_proof_refused("content_changed",
                                   detail="[E_VALIDATE_CONTENT_CHANGED] the proof predates the "
                                          "running runtime"))])
        self.assertEqual(code, 2)
        self.assertEqual(fake.argv_for("validate"), [])

    def test_a_version_reason_with_no_such_words_in_the_prose_is_still_repaired(self):
        # The converse: the structured field alone decides, so a reworded (or empty) detail repairs.
        code, fake, _out, _err = self._run([
            _ok({"deployId": "dpl-a1b2c3d4"}),
            _status(_proof_refused("runtime_version_changed", detail="[E_VALIDATE_RUNTIME_VERSION_CHANGED] .")),
            (0, "PASS", ""),
            _ok({"deployId": "dpl-e5f6a7b8"}),
            _status({"state": {"status": "done", "overall": "live"}}),
            (0, "deploy dpl-e5f6a7b8 — done — live", "")])
        self.assertEqual(code, 0)
        self.assertEqual(len(fake.argv_for("validate")), 1)

    def test_the_failing_instances_own_directory_is_what_gets_re_proven(self):
        # A proof lives beside the recipe it is about, so a multi-instance package is re-proven per
        # INSTANCE dir. `instance_dir` is relative to the package root (the verb computes it as
        # `relative(pkg.dir, inst.runtimeYamlDir)`), and validate takes a path, never a name.
        code, fake, _out, _err = self._run(self._repaired(instance_dir="swing"))
        self.assertEqual(code, 0)
        self.assertEqual(fake.argv_for("validate")[0],
                         ["senpi", "validate", "/pkg/spider/swing", "--stage", "live"])

    def test_a_failed_re_validation_surfaces_its_findings_and_never_re_runs_the_deploy(self):
        findings = "FAIL  1 error\n  [E_VALIDATE_SCANNER_CRASHED] scan.py raised ZeroDivisionError"
        code, fake, out, err = self._run(
            [_ok({"deployId": "dpl-a1b2c3d4"}),
             _status(_proof_refused("runtime_version_changed")),
             (1, "", findings)])
        # The deploy's own refusal code, not validate's: the deploy WAS refused, and nothing past
        # that gate ran either time.
        self.assertEqual(code, 2)
        self.assertEqual(_verbs(fake), ["senpi deploy", "senpi deploy status", "senpi validate"])
        self.assertIn("[E_VALIDATE_SCANNER_CRASHED]", err)      # validate's own words, relayed
        self.assertIn("refused", out)                           # …and the deploy's report below it

    def test_an_unproven_or_uninvocable_validate_is_a_failed_re_validation_too(self):
        # validate's codes: 0 PASS · 1 FAIL · 2 UNPROVEN · 3 invocation error. ONLY 0 records a
        # proof, so only 0 is a repair — an UNPROVEN re-run that re-triggered the deploy would fund
        # a package whose proof was never written, and be refused identically for its trouble.
        for rc in (1, 2, 3, -1):
            code, fake, _out, _err = self._run(
                [_ok({"deployId": "dpl-a1b2c3d4"}),
                 _status(_proof_refused("runtime_version_changed")),
                 (rc, "", "UNPROVEN")])
            self.assertEqual(code, 2, rc)
            self.assertEqual(len([c for c in _verbs(fake) if c == "senpi deploy"]), 1, rc)

    def test_no_proof_and_content_changed_are_relayed_never_repaired(self):
        # Both mean an author changed something (or never proved it). Repairing them would record a
        # proof over an edit nobody has looked at, which is the whole point of the gate.
        for reason in ("no_proof", "content_changed"):
            code, fake, out, _err = self._run(
                [_ok({"deployId": "dpl-a1b2c3d4"}),
                 _status(_proof_refused(reason))])
            self.assertEqual(code, 2, reason)
            self.assertEqual(fake.argv_for("validate"), [], reason)
            self.assertIn(reason, out)

    def test_a_refusal_from_any_other_gate_is_never_repaired(self):
        # The universe gate, the install gate, the funds preflight: none of them is a proof state,
        # and re-proving the package answers none of them.
        snap = {"meta": {"deployId": "dpl-a1b2c3d4", "packageId": "spider"},
                "state": {"status": "done", "overall": "refused"},
                "report": {"packageId": "spider", "overall": "refused", "instances": [
                    {"instance": "main", "steps": {
                        "reconcile": {"status": "refused",
                                      "detail": "[E_UNIVERSE_NOT_LIVE] xyz:NASDAQ is not live",
                                      "evidence": {"dead": ["xyz:NASDAQ"], "liveCount": 412}},
                        "preflight": {"status": "pending", "detail": "not reached"}}}]}}
        code, fake, _out, _err = self._run(
            [_ok({"deployId": "dpl-a1b2c3d4"}), _status(snap)])
        self.assertEqual(code, 2)
        self.assertEqual(fake.argv_for("validate"), [])

    def test_a_stale_proof_beside_another_gates_refusal_is_surfaced_not_repaired(self):
        # Fail-closed: if anything else refused in the same job, the repair is not the whole answer,
        # and re-running the deploy would just be refused again by that other gate.
        other = {"instance": "scalp", "steps": {
            "reconcile": {"status": "refused",
                          "detail": "[INVALID_REQUEST] instances share a runtime directory",
                          "evidence": {"shared_dirs": ["/pkg/spider"]}}}}
        code, fake, _out, _err = self._run(
            [_ok({"deployId": "dpl-a1b2c3d4"}),
             _status(_proof_refused("runtime_version_changed", other=other))])
        self.assertEqual(code, 2)
        self.assertEqual(fake.argv_for("validate"), [])

    def test_a_report_the_wrapper_cannot_read_is_relayed_untouched(self):
        # An older runtime whose snapshot carries no report, or a refusal with no evidence at all:
        # nothing here is a proof verdict this wrapper may act on.
        for snap in ({"state": {"status": "done", "overall": "refused"}},
                     {"state": {"status": "done", "overall": "refused"}, "report": {"instances": []}},
                     {"state": {"status": "done", "overall": "refused"}, "report": {"instances": [
                         {"instance": "main",
                          "steps": {"reconcile": {"status": "refused", "detail": "[E_FUNDS] no"}}}]}}):
            code, fake, _out, _err = self._run(
                [_ok({"deployId": "dpl-a1b2c3d4"}), _status(snap)])
            self.assertEqual(code, 2)
            self.assertEqual(fake.argv_for("validate"), [])

    def test_a_report_shaped_unlike_the_contract_degrades_instead_of_crashing(self):
        # This runs on the MONEY path: a snapshot that is not shaped as documented must read as
        # "nothing to repair" (and be relayed) rather than escape as a traceback.
        for report in ([], "refused", {"instances": {"main": "refused"}},
                       {"instances": ["main"]},
                       {"instances": [{"steps": [{"status": "refused"}]}]},
                       {"instances": [{"steps": {"reconcile": {"status": "refused",
                                                               "evidence": "runtime_version_changed"}}}]}):
            snap = {"state": {"status": "done", "overall": "refused"}, "report": report}
            code, fake, _out, _err = self._run(
                [_ok({"deployId": "dpl-a1b2c3d4"}), _status(snap)])
            self.assertEqual(code, 2, report)
            self.assertEqual(fake.argv_for("validate"), [], report)

    def test_a_deploy_that_was_not_refused_is_never_re_proven(self):
        # Only a REFUSED terminal job can be a proof refusal. A live/failed/pending job carrying a
        # stray evidence bag must not trigger a second, unasked-for deploy.
        for state in ({"status": "done", "overall": "live"},
                      {"status": "done", "overall": "failed"},
                      {"status": "running", "phase": "create"}):
            snap = _proof_refused("runtime_version_changed")
            snap["state"] = state
            code, fake, _out, _err = self._run(
                [_ok({"deployId": "dpl-a1b2c3d4"}), _status(snap)],
                max_wait=0)
            self.assertEqual(fake.argv_for("validate"), [], state)
            self.assertEqual(code, deploy.exit_code_for(snap), state)

    def test_the_repair_is_once_a_second_stale_refusal_is_relayed(self):
        # Bounded by construction: one re-proof, one re-run. A package still refusing afterwards is
        # reported with its own refusal, which names the next instance and its validate command.
        code, fake, out, _err = self._run(
            [_ok({"deployId": "dpl-a1b2c3d4"}),
             _status(_proof_refused("runtime_version_changed", instance_dir="swing")),
             (0, "PASS", ""),
             _ok({"deployId": "dpl-e5f6a7b8"}),
             _status(_proof_refused("runtime_version_changed", instance_dir="scalp")),
             (2, "deploy dpl-e5f6a7b8 — done — refused", "")])
        self.assertEqual(code, 2)
        self.assertEqual(len(fake.argv_for("validate")), 1)
        self.assertEqual(len([c for c in _verbs(fake) if c == "senpi deploy"]), 2)
        self.assertIn("refused", out)

    def test_the_repaired_run_reports_the_second_report_not_the_stale_refusal(self):
        # An agent relays what this prints. Printing the refused report beside the live one would
        # have it tell the user the deploy was refused when it is funded and running.
        code, _fake, out, err = self._run(self._repaired())
        self.assertEqual(code, 0)
        self.assertNotIn("refused", out)
        # …and the repair itself is said out loud, on stderr, where it cannot corrupt --json stdout.
        self.assertIn("runtime", err.lower())
        self.assertIn("nothing was created", err.lower())

    def test_json_stdout_is_still_exactly_one_document_after_a_repair(self):
        live = {"state": {"status": "done", "overall": "live"}}
        code, _fake, out, _err = self._run(
            [_ok({"deployId": "dpl-a1b2c3d4"}),
             _status(_proof_refused("runtime_version_changed")),
             (0, "PASS", ""),
             _ok({"deployId": "dpl-e5f6a7b8"}),
             _status(live)],
            json=True)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["state"]["overall"], "live")

    def test_the_instance_dirs_come_from_the_package_when_the_refusal_names_none(self):
        # The verb's own fallback (`failingTarget`): no instance identity → every instance dir,
        # which on a flat package IS the package root. Mirrored here so the two cannot disagree.
        inst = types.SimpleNamespace(name="swing", runtime_path=Path("/pkg/spider/swing/runtime.yaml"))
        pkg = _pkg(instances=[inst])
        code, fake, _out, _err = self._run(self._repaired(), pkg=pkg)
        self.assertEqual(code, 0)
        self.assertEqual(fake.argv_for("validate")[0],
                         ["senpi", "validate", "/pkg/spider/swing", "--stage", "live"])

    def test_a_take_live_re_proves_the_simulation_copy_the_job_deployed(self):
        # A take-live of uploaded code loads the stored package here, but the runtime deploys the
        # simulation's copy (`meta.packageDir`), and the copy holds the proof.
        copy = "/data/runtime/state/simulation-batches/batch-0123456789abcdef/spider-012345-1"
        refused = _proof_refused("runtime_version_changed")
        refused["meta"]["packageDir"] = copy
        responses = self._repaired()
        responses[1] = _status(refused)
        code, fake, _out, _err = self._run(responses)
        self.assertEqual(code, 0)
        self.assertEqual(fake.argv_for("validate")[0],
                         ["senpi", "validate", copy, "--stage", "live"])

    def test_an_instance_dir_that_escapes_the_package_is_never_validated(self):
        # The path is joined onto the package root, so an absolute or `..` value would send a live
        # validation at a directory outside the package. Unrecognised shape → relay, never act.
        for escape in ("/etc", "../elsewhere", "swing/../../elsewhere"):
            code, fake, _out, _err = self._run(
                [_ok({"deployId": "dpl-a1b2c3d4"}),
                 _status(_proof_refused("runtime_version_changed", instance_dir=escape))])
            self.assertEqual(code, 2, escape)
            self.assertEqual(fake.argv_for("validate"), [], escape)

    def test_the_money_path_repairs_end_to_end_through_main(self):
        # The repair has to ride the real `create` path, not just `run_deploy` — that is where the
        # fleet meets it.
        self.addCleanup(setattr, deploy, "ensure_pkg", deploy.ensure_pkg)
        self.addCleanup(setattr, deploy, "full_validate", deploy.full_validate)
        deploy.ensure_pkg = lambda arg, ref, log: _pkg()
        deploy.full_validate = lambda pkg: []
        fake = FakeCli([HEALTH_PLAIN] + self._repaired())
        _cli._spawn = fake
        out, err = io.StringIO(), io.StringIO()
        with self.assertRaises(SystemExit) as ctx, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            deploy.main(["deploy.py", "create", "spider", "--budget", "100"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertEqual(len(fake.argv_for("validate")), 1)
        self.assertEqual(len([c for c in _verbs(fake) if c == "senpi deploy"]), 2)


class ValidateUniverseHook(unittest.TestCase):
    """`validate` is the taught step-0 preflight, so it reports a dead universe locally — using the
    SAME `validate_universe` predicates the verb ports, so the two cannot disagree on one live list.
    It is a report, never the invariant: the verb enforces before money moves, so an unreachable
    instrument list here is a LOUD note, never a silent pass and never a blocked deploy."""

    def setUp(self):
        self._real_cli = _cli._spawn
        self._ensure, self._full_validate = deploy.ensure_pkg, deploy.full_validate
        deploy.ensure_pkg = lambda arg, ref, log: _pkg()
        deploy.full_validate = lambda pkg: []
        self._saved_vu = sys.modules.get("validate_universe")

    def tearDown(self):
        _cli._spawn = self._real_cli
        deploy.ensure_pkg, deploy.full_validate = self._ensure, self._full_validate
        if self._saved_vu is None:
            sys.modules.pop("validate_universe", None)
        else:
            sys.modules["validate_universe"] = self._saved_vu

    def _install_vu(self, *, unknown=(), raises=None, scan_raises=None):
        module = types.ModuleType("validate_universe")

        def package_tickers(pkg_dir):
            if scan_raises is not None:
                raise scan_raises
            return {"BTC", "xyz:NASDAQ"}

        module.package_tickers = package_tickers
        module.unknown_tickers = lambda tickers, live: list(unknown)

        def live_instruments():
            if raises is not None:
                raise raises
            return {"BTC"}

        module.live_instruments = live_instruments
        sys.modules["validate_universe"] = module

    def _run_validate(self, *extra):
        _cli._spawn = FakeCli([])
        out, err = io.StringIO(), io.StringIO()
        with self.assertRaises(SystemExit) as ctx, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            deploy.main(["deploy.py", "validate", "spider", *extra])
        return ctx.exception.code, out.getvalue(), err.getvalue()

    def test_a_dead_name_is_a_validate_error_at_exit_2(self):
        self._install_vu(unknown=["xyz:NASDAQ"])
        code, out, err = self._run_validate()
        self.assertEqual(code, 2)
        self.assertIn("xyz:NASDAQ", err)
        self.assertIn("E_UNIVERSE_NOT_LIVE", err)   # names the refusal the deploy verb will raise
        self.assertNotIn("deploy-ready", out)

    def test_an_unreachable_instrument_list_is_a_loud_note_never_a_silent_pass(self):
        self._install_vu(raises=RuntimeError("no SENPI_AUTH_TOKEN"))
        code, out, err = self._run_validate()
        self.assertEqual(code, 0)          # it never blocks: the verb owns the money-path gate
        self.assertIn("no SENPI_AUTH_TOKEN", err)
        self.assertIn("instrument list", err)          # names WHAT could not be read
        self.assertIn("nothing about the universe", err.lower())
        self.assertIn("senpi deploy", err)  # …and says who does enforce it
        self.assertIn("deploy-ready", out)  # the structural verdict still stands, with the note beside it

    def test_a_package_scan_failure_reads_as_a_package_problem_not_a_network_one(self):
        # The try used to wrap the package read too, so malformed YAML in the user's own package was
        # reported as "the live list could not be read" — pointing at the network and at the verb for
        # a problem sitting in a file they own.
        self._install_vu(scan_raises=ValueError("while scanning runtime.yaml: bad indent"))
        code, out, err = self._run_validate()
        self.assertEqual(code, 0)
        self.assertIn("bad indent", err)
        self.assertIn("scan this package", err)
        self.assertNotIn("instrument list", err)
        # A PyYAML error raised from a string carries no path, so the note must not promise a
        # filename it cannot produce — it points at the directory it DOES know instead.
        self.assertNotIn("the file it names", err)
        self.assertIn("/pkg/spider", err)
        self.assertIn("deploy-ready", out)

    def test_a_live_universe_leaves_the_clean_output_unchanged(self):
        self._install_vu(unknown=[])
        code, out, err = self._run_validate()
        self.assertEqual(code, 0)
        self.assertIn("deploy-ready", out)
        self.assertEqual(err, "")

    def test_a_clean_validate_names_the_test_plan_as_the_next_step(self):
        self._install_vu(unknown=[])
        _code, out, _err = self._run_validate()
        self.assertIn("next: unless they asked for live, propose the test plan: `deploy.py plan", out)
        self.assertIn("No deposit is needed to simulate.", out)

    def test_json_carries_the_universe_error_and_the_note(self):
        self._install_vu(unknown=["xyz:NASDAQ"])
        code, out, _err = self._run_validate("--json")
        payload = json.loads(out)
        self.assertEqual(code, 2)
        self.assertEqual(payload["status"], "invalid")
        self.assertTrue(any("xyz:NASDAQ" in e for e in payload["errors"]))

        self._install_vu(raises=RuntimeError("no SENPI_AUTH_TOKEN"))
        code, out, _err = self._run_validate("--json")
        payload = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(payload["status"], "valid")
        self.assertIn("no SENPI_AUTH_TOKEN", payload["note"])


WALLET = "0x1234567890abcdef1234567890abcdef12345678"
OTHER_WALLET = "0xfeedfacefeedfacefeedfacefeedfacefeedface"


def _strategy(name="spider-main", wallet=WALLET, status="ACTIVE", skill="spider", funded=300,
              initial_budget=None):
    """One `strategy_list` record.

    `skill=None` drops `strategyMetadata` entirely — the real shape of a wallet the backend never
    attributed, where `strategy_skill` falls back to the strategy NAME. `funded=None` drops
    `totalFunded`, so only `initialBudget` (the REQUESTED figure) is left to read."""
    s = {"strategyId": "str-1234abcd", "strategyName": name, "status": status,
         "strategyWalletAddress": wallet}
    if funded is not None:
        s["totalFunded"] = funded
    if initial_budget is not None:
        s["initialBudget"] = initial_budget
    if skill is not None:
        s["strategyMetadata"] = {"skillName": skill}
    return s


def _runtime_table(*rows):
    """`senpi.listRuntimes` as the gateway really answers it: `{"runtimes": [{id, wallet, source,
    status}]}` (full wallet addresses; status strings as the old `runtime list` table printed)."""
    return json.dumps({"runtimes": [{"id": name, "wallet": wallet, "source": "(inline)", "status": status}
                                    for name, wallet, status in rows]})


class RouterCli:
    """Routes a stubbed `_spawn` by gateway method rather than a queue: `verify` composes several
    different read-only surfaces and their ORDER is an implementation detail — what is never an
    implementation detail is that none of them is `senpi.deploy.start` (or the old CLI verb)."""

    NO_DEPLOY_JOB = _refused(NOT_FOUND)

    def __init__(self, runtime_list=None, status_json=None, deploy_status=None):
        self.calls = []
        self.runtime_list = runtime_list if runtime_list is not None else (
            0, _runtime_table(("spider-main", WALLET, "running")), "")
        self.status_json = status_json if status_json is not None else _ok(
            {"statuses": [{"name": "spider-main", "overallHealth": "healthy"}]})
        self.deploy_status = deploy_status if deploy_status is not None else self.NO_DEPLOY_JOB

    def __call__(self, args, timeout=60):
        self.calls.append(list(args))
        method = _gw_method(args)
        answer = {"senpi.listRuntimes": self.runtime_list,
                  "senpi.deploy.status": self.deploy_status,
                  "senpi.getHealthStatus": self.status_json}.get(method)
        if answer is None:
            raise AssertionError(f"verify made an unexpected call: {args}")
        return tuple(answer) if len(answer) == 5 else (*answer, False, None)

    @property
    def deploy_dispatches(self):
        """Every call that STARTS a deploy (`senpi.deploy.start`, or the old `senpi deploy -p <pkg>`
        verb) — must always be empty."""
        return [c for c in self.calls if _gw_method(c) == "senpi.deploy.start"
                or (c[:3] == ["openclaw", "senpi", "deploy"] and "-p" in c)]


_UNSET = object()


class FakeMCP:
    def __init__(self, strategies=(), raises=None, payload=_UNSET):
        self.strategies, self.raises, self.payload = list(strategies), raises, payload

    def mcp_call(self, tool, timeout=15, **kw):
        if self.raises is not None:
            raise self.raises
        assert tool == "strategy_list", tool
        if self.payload is not _UNSET:
            return self.payload          # a shape the extractor may not recognise
        return {"strategies": self.strategies}


class VerifyHarness:
    """Drives `deploy.py verify spider` against stubbed read-only surfaces (mixed into a TestCase)."""

    def setUp(self):
        self._cli_real, self._ensure = _cli._spawn, deploy.ensure_pkg
        self._local = deploy.local_pkg
        self._mcp = getattr(deploy, "MCPClient", None)
        # `verify` resolves LOCALLY (it fetches nothing) — `ensure_pkg` stays stubbed to a raiser so a
        # regression that routes verify back through the fetching resolver fails here, loudly.
        deploy.ensure_pkg = lambda arg, ref, log: self.fail("verify resolved through the FETCH path")
        deploy.local_pkg = lambda arg: self.pkg
        self.pkg = _pkg(instances=[_inst("main")])

    def tearDown(self):
        _cli._spawn, deploy.ensure_pkg = self._cli_real, self._ensure
        deploy.local_pkg = self._local
        if self._mcp is not None:
            deploy.MCPClient = self._mcp

    def _verify(self, *extra, strategies=(_strategy(),), mcp_raises=None, mcp_payload=_UNSET,
                **router_kw):
        router = RouterCli(**router_kw)
        _cli._spawn = router
        deploy.MCPClient = lambda *a, **k: FakeMCP(strategies, mcp_raises, mcp_payload)
        out, err = io.StringIO(), io.StringIO()
        with self.assertRaises(SystemExit) as ctx, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            deploy.main(["deploy.py", "verify", "spider", *extra])
        return ctx.exception.code, out.getvalue(), err.getvalue(), router


class VerifyIsAReadOnlyCheck(VerifyHarness, unittest.TestCase):
    """`deploy.py verify <id>` NEVER starts the deploy verb.

    The regression this pins: verify was converged onto the money-moving verb, so an agent following
    an older transcript or habit ("just re-check it: deploy.py verify spider") against a package whose
    funded wallet was deliberately left runtime-less mid-triage got the runtime installed and the
    wallet opening real positions — from a command documented for years as a pure check. Verify is a
    composite of read-only surfaces (`strategy_list` + `runtime list` + `senpi status --json`, plus a
    verbatim relay of the last deploy job's warns) that only ever QUOTES what it read, and it fails
    CLOSED: a read it could not make is `could-not-check` (1), never a verdict."""

    # ---- (a) the clean case: verified, and NOTHING was dispatched ----

    def test_a_live_healthy_package_verifies_and_starts_no_deploy(self):
        code, out, _err, router = self._verify()
        self.assertEqual(code, 0)
        self.assertIn("VERIFIED", out)
        self.assertEqual(router.deploy_dispatches, [])      # the core pin

    def test_the_json_verdict_is_one_parseable_document_on_stdout(self):
        code, out, _err, router = self._verify("--json")
        payload = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(payload["verdict"], "verified")
        self.assertEqual(payload["id"], "spider")
        self.assertEqual(router.deploy_dispatches, [])

    # ---- (b) funded wallet, no runtime: the resume is NAMED, never RUN ----

    def test_a_funded_wallet_with_no_runtime_is_not_verified_and_names_the_resume(self):
        code, out, err, router = self._verify(
            runtime_list=(0, _runtime_table(), ""),
            status_json=_ok({"statuses": []}))
        text = out + err
        self.assertEqual(code, 3)
        self.assertIn("NOT VERIFIED", text)
        self.assertIn("deploy.py runtime spider", text)
        # The step it names moves money — say so where it is named, not in a doc the agent never reads.
        self.assertIn("installs", text.lower())
        self.assertIn("starts trading", text.lower())
        self.assertEqual(router.deploy_dispatches, [])      # named, not run
        self.assertNotIn("close.py", text)                  # never a teardown command

    # ---- (c) no wallet at all: create is named (with a budget), still nothing dispatched ----

    def test_no_live_wallet_is_not_verified_and_names_create(self):
        code, out, err, router = self._verify(
            strategies=(), runtime_list=(0, _runtime_table(), ""), status_json=_ok({"statuses": []}))
        text = out + err
        self.assertEqual(code, 3)
        self.assertIn("NOT VERIFIED", text)
        self.assertIn("deploy.py create spider --budget", text)
        self.assertEqual(router.deploy_dispatches, [])

    def test_an_unnamed_package_wallet_never_steers_at_create(self):
        # Wallets for this package EXIST but none carries this instance's name (a create-time
        # name-rejection fallback). Steering at `create` there funds a SECOND wallet beside a
        # possibly-live funded one — the refusal `_recover_wallet` existed to make. (A
        # single-instance package has no such ambiguity: its lone live wallet IS the instance.)
        self.pkg = _pkg(instances=[_inst("swing"), _inst("scalp")])
        code, out, err, router = self._verify(
            strategies=(_strategy(name="unnamed-fallback"),),
            runtime_list=(0, _runtime_table(), ""), status_json=_ok({"statuses": []}))
        text = out + err
        self.assertEqual(code, 3)
        self.assertNotIn("--budget", text)
        self.assertIn("status.py spider", text)
        self.assertEqual(router.deploy_dispatches, [])

    # ---- (d) a read that failed is COULD NOT CHECK, never a verdict ----

    def test_an_unreadable_status_call_is_could_not_check_not_a_verdict(self):
        code, out, err, router = self._verify(status_json=(1, "", "gateway error"))
        text = out + err
        self.assertEqual(code, 1)
        self.assertIn("COULD NOT CHECK", text)
        self.assertNotIn("NOT VERIFIED", text)
        self.assertNotIn("✓", text)
        self.assertIn("senpi.getHealthStatus", text)        # names the read that failed
        self.assertEqual(router.deploy_dispatches, [])

    def test_an_unreadable_runtime_list_is_could_not_check(self):
        code, out, err, router = self._verify(runtime_list=(1, "", "openclaw: gateway not reachable"))
        self.assertEqual(code, 1)
        self.assertIn("COULD NOT CHECK", out + err)
        self.assertEqual(router.deploy_dispatches, [])

    def test_an_unreadable_strategy_list_is_could_not_check(self):
        code, out, err, router = self._verify(mcp_raises=RuntimeError("no SENPI_AUTH_TOKEN"))
        text = out + err
        self.assertEqual(code, 1)
        self.assertIn("COULD NOT CHECK", text)
        self.assertIn("strategy_list", text)
        self.assertIn("no SENPI_AUTH_TOKEN", text)
        self.assertEqual(router.deploy_dispatches, [])

    def test_could_not_check_says_so_in_json_too(self):
        code, out, _err, _router = self._verify("--json", status_json=(1, "", "gateway error"))
        payload = json.loads(out)
        self.assertEqual(code, 1)
        self.assertEqual(payload["verdict"], "could-not-check")
        self.assertTrue(payload["unreadable"])

    # ---- (e) health is QUOTED, never re-derived ----

    def test_a_degraded_runtime_is_not_verified_and_quotes_the_health_string(self):
        code, out, err, router = self._verify(
            status_json=_ok({"statuses": [{"name": "spider-main", "overallHealth": "degraded"}]}))
        text = out + err
        self.assertEqual(code, 3)
        self.assertIn("NOT VERIFIED", text)
        self.assertIn("degraded", text)
        self.assertIn("status.py spider", text)             # triage, not a resume
        self.assertNotIn("deploy.py runtime spider", text)
        self.assertEqual(router.deploy_dispatches, [])

    def test_an_unproven_runtime_is_not_verified(self):
        # The runtime's own fail-closed `unknown` (no tick has proven the scanner yet) is not health.
        code, out, err, _router = self._verify(
            status_json=_ok({"statuses": [{"name": "spider-main", "overallHealth": "unknown"}]}))
        self.assertEqual(code, 3)
        self.assertIn("unknown", (out + err))

    def test_a_stopped_runtime_is_not_verified_and_quotes_its_listed_status(self):
        code, out, err, router = self._verify(
            runtime_list=(0, _runtime_table(("spider-main", WALLET, "stopped")), ""),
            status_json=_ok({"statuses": []}))
        text = out + err
        self.assertEqual(code, 3)
        self.assertIn("stopped", text)
        self.assertEqual(router.deploy_dispatches, [])

    # ---- (f) the last deploy job's warns are relayed verbatim; no job is not a failure ----

    def test_a_deploy_snapshot_warn_is_relayed_verbatim(self):
        warn = ("[W_BUDGET_PARTIAL_FUND] main (0x1234…5678) funded $60.00 of requested $500.00 (12%)")
        snap = {"meta": {"deployId": "dpl-a1b2c3d4", "packageId": "spider"},
                "state": {"status": "done", "overall": "live"}, "partialFundNote": warn}
        code, out, err, _router = self._verify(deploy_status=_status(snap))
        self.assertEqual(code, 0)
        self.assertIn(warn, out + err)

    def test_a_warn_is_read_off_a_snapshot_however_deploy_status_exited(self):
        # `deploy status` sets the JOB's D-12 code before printing the snapshot, on --json too.
        warn = "[W_BUDGET_BELOW_STRATEGY_MIN] scalp $12.00 (needs $13.50)"
        snap = {"meta": {"packageId": "spider"}, "state": {"status": "done", "overall": "failed"},
                "minBudgetNote": warn}
        code, out, err, _router = self._verify(deploy_status=_status(snap))
        self.assertEqual(code, 0)          # the JOB's verdict is not this check's verdict
        self.assertIn(warn, out + err)

    def test_no_deploy_snapshot_is_not_a_failure(self):
        code, out, _err, _router = self._verify(deploy_status=RouterCli.NO_DEPLOY_JOB)
        self.assertEqual(code, 0)
        self.assertIn("VERIFIED", out)

    def test_an_unreadable_job_read_is_could_not_check_never_a_money_steer(self):
        # `read_status(None)` answers None for a spawn failure, the STATUS_TIMEOUT AND the verb's own
        # `[NOT_FOUND]`, and `deploy_job_facts` mapped all three to "no job". Every money steer this
        # check emits is conditioned on that bit, so an unreadable read let verify name `runtime
        # spider` — a SECOND deploy — while a job may have been funding the wallet right then.
        code, out, err, router = self._verify(
            deploy_status=SPAWN_FAILED,
            runtime_list=(0, _runtime_table(), ""), status_json=_ok({"statuses": []}))
        text = out + err
        self.assertEqual(code, 1)
        self.assertIn("COULD NOT CHECK", text)
        self.assertNotIn("NOT VERIFIED", text)
        self.assertIn("senpi.deploy.status", text)          # names the read that failed
        self.assertNotIn("deploy.py runtime spider", text)  # the money steer it used to reach
        self.assertEqual(router.deploy_dispatches, [])

    def test_a_status_timeout_on_the_job_read_is_could_not_check_too(self):
        code, out, err, _router = self._verify(deploy_status=TIMEOUT)
        self.assertEqual(code, 1)
        self.assertIn("COULD NOT CHECK", out + err)

    def test_the_verbs_own_no_job_answer_still_verifies(self):
        # The one no-snapshot case that IS an answer: `[NOT_FOUND]`, no deploy has ever run here.
        code, out, _err, _router = self._verify(deploy_status=RouterCli.NO_DEPLOY_JOB)
        self.assertEqual(code, 0)
        self.assertIn("VERIFIED", out)

    def test_a_runtime_without_the_status_method_is_could_not_check_never_no_job(self):
        # A plugin without `senpi.deploy.status` answers `unknown method`. It cannot prove that no job
        # is running, so it is a read that did not answer — never the no-job answer that lets a row
        # name `create`/`runtime`. Only the gateway's own `[NOT_FOUND]` is that. (Through the CLI verb
        # this was read as no-job; with a direct call there is no CLI parser between us and the
        # gateway, so a missing verb no longer looks like a parse error.)
        for answer in (_refused("unknown method: senpi.deploy.status"),
                       _refused_10x("unknown method: senpi.deploy.status")):
            for label, kw, steer in (
                    ("nothing funded", {"strategies": ()}, "deploy.py create spider --budget"),
                    ("funded, no runtime",
                     {"runtime_list": (0, _runtime_table(), ""), "status_json": _ok({"statuses": []})},
                     "deploy.py runtime spider")):
                code, out, err, router = self._verify(deploy_status=answer, **kw)
                text = out + err
                self.assertEqual(code, 1, f"{label}: {text}")
                self.assertIn("COULD NOT CHECK", text, label)
                self.assertIn("unknown_method", text, label)      # what the read answered
                self.assertNotIn(steer, text, label)
                self.assertEqual(router.deploy_dispatches, [], label)

    def test_a_command_line_openclaw_rejected_is_could_not_check_not_no_job(self):
        # `gateway call` rejected by an older openclaw (a flag it does not know): nothing was read,
        # so whether a job is funding a wallet right now is unknown — never "no job ever ran".
        for label, kw, steer in (
                ("nothing funded", {"strategies": ()}, "deploy.py create spider --budget"),
                ("funded, no runtime",
                 {"runtime_list": (0, _runtime_table(), ""), "status_json": _ok({"statuses": []})},
                 "deploy.py runtime spider")):
            code, out, err, router = self._verify(
                deploy_status=(1, "", "error: unknown option '--params'\n"), **kw)
            text = out + err
            self.assertEqual(code, 1, f"{label}: {text}")
            self.assertIn("COULD NOT CHECK", text, label)
            self.assertNotIn(steer, text, label)
            self.assertEqual(router.deploy_dispatches, [], label)

    def test_the_verbs_no_job_answer_on_stderr_survives_a_json_log_line_on_stdout(self):
        # `read_status` used to hand back the call's own words ONLY when stdout carried no JSON at
        # all. One stray JSON log line on stdout was enough to bury the verb's real `[NOT_FOUND]` on
        # stderr, and the read then classified as unreadable — permanent could-not-check, the same
        # failure by another door.
        code, out, err, router = self._verify(
            deploy_status=(1, '{"level":"info","msg":"gateway ready"}', _refused(NOT_FOUND)[2]))
        self.assertEqual(code, 0, out + err)
        self.assertIn("VERIFIED", out)
        self.assertEqual(router.deploy_dispatches, [])

    def test_a_quoted_not_found_in_a_failed_read_is_never_read_as_no_job(self):
        # The no-job answer is the gateway's own refusal, whose message OPENS with the code. A failed
        # read whose text merely CONTAINS `[NOT_FOUND]` — a gateway wrapper, an interleaved log line —
        # said "no job ever ran" while a job could be funding a wallet, and the row below would then
        # name the money steer.
        for answer in ((1, "", "gateway proxy: upstream answered [NOT_FOUND] for trace 7f3a"),
                       _refused("upstream answered [NOT_FOUND] for trace 7f3a")):
            code, out, err, router = self._verify(
                deploy_status=answer,
                runtime_list=(0, _runtime_table(), ""), status_json=_ok({"statuses": []}))
            text = out + err
            self.assertEqual(code, 1)
            self.assertIn("COULD NOT CHECK", text)
            self.assertNotIn("deploy.py runtime spider", text)
            self.assertEqual(router.deploy_dispatches, [])

    def test_a_dict_that_is_not_a_job_snapshot_is_could_not_check(self):
        # `_extract_json` recovers ANY JSON object from stdout, so an error envelope (or one complete
        # JSON log line in a timed-out call's partial output) used to reach the packageId comparison,
        # fail it, and report "no job running" — fail-open on the one bit the money steers hang off.
        envelope = {"ok": False, "error": {"code": "UPSTREAM", "message": "gateway unavailable"}}
        code, out, err, router = self._verify(
            deploy_status=_status(envelope),
            runtime_list=(0, _runtime_table(), ""), status_json=_ok({"statuses": []}))
        text = out + err
        self.assertEqual(code, 1)
        self.assertIn("COULD NOT CHECK", text)
        self.assertIn("UPSTREAM", text)                     # quotes what it actually read
        self.assertNotIn("deploy.py runtime spider", text)
        self.assertEqual(router.deploy_dispatches, [])

    def test_a_running_job_whose_snapshot_names_no_package_is_could_not_check(self):
        # Running, and unattributable: whether it is spider's job cannot be told from here, and that
        # is exactly the bit that decides whether this row may name a second dispatch.
        snap = {"state": {"status": "running", "phase": "create"}}
        code, out, err, router = self._verify(
            deploy_status=_status(snap),
            runtime_list=(0, _runtime_table(), ""), status_json=_ok({"statuses": []}))
        text = out + err
        self.assertEqual(code, 1)
        self.assertIn("COULD NOT CHECK", text)
        self.assertNotIn("deploy.py runtime spider", text)
        self.assertEqual(router.deploy_dispatches, [])

    def test_a_finished_job_that_names_no_package_is_not_a_failed_read(self):
        # Nothing is running, so no steer depends on whose job it was — and its warns stay unrelayed
        # (they cannot be attributed to this package).
        snap = {"state": {"status": "done", "overall": "live"},
                "partialFundNote": "[W_BUDGET_PARTIAL_FUND] main (0x…) funded $60.00 of $500.00"}
        code, out, err, _router = self._verify(deploy_status=_status(snap))
        self.assertEqual(code, 0, out + err)
        self.assertIn("VERIFIED", out)
        self.assertNotIn("W_BUDGET_PARTIAL_FUND", out + err)

    def test_another_packages_deploy_job_is_never_relayed_under_this_package(self):
        # One deploy-job record per agent, not package-addressed: polar's warn under a `verify spider`
        # prompt invites binding the wrong package's facts.
        warn = "[W_BUDGET_PARTIAL_FUND] main (0x…) funded $60.00 of requested $500.00 (12%)"
        snap = {"meta": {"packageId": "polar"}, "state": {"status": "done", "overall": "live"},
                "partialFundNote": warn}
        code, out, err, _router = self._verify(deploy_status=_status(snap))
        self.assertEqual(code, 0)
        self.assertNotIn("W_BUDGET_PARTIAL_FUND", out + err)

    # ---- (g) the argument surface: a read-only check HONOURS no money flag ----
    #
    # It used to REJECT them, and that rejection is what `VerifyIgnoresTheFlagsItNoLongerHas` below
    # replaced: argparse's usage error exits 2, the code D-12 teaches as "refused". The invariant the
    # rejection was protecting — a `--budget` on a check never funds anything — is pinned there by the
    # same `deploy_dispatches == []` assertion every case in this class makes.

    # ---- multi-instance: every instance must be live, and each names its own next step ----

    def test_a_multi_instance_package_names_the_instance_that_is_missing(self):
        self.pkg = _pkg(instances=[_inst("swing"), _inst("scalp")])
        code, out, err, router = self._verify(
            strategies=(_strategy(name="spider-swing"),),
            runtime_list=(0, _runtime_table(("spider-swing", WALLET, "running")), ""),
            status_json=_ok({"statuses": [{"name": "spider-swing", "overallHealth": "healthy"}]}))
        text = out + err
        self.assertEqual(code, 3)
        self.assertIn("scalp", text)
        self.assertEqual(router.deploy_dispatches, [])

    # ---- (h) the steer is chosen against the STATUS actually read ----

    def test_a_closing_wallet_with_no_runtime_never_steers_at_the_resume(self):
        # The exact window close.py's doctrine path opens: positions closing, runtime already gone.
        # The verb adopts CLOSING_POSITIONS as live (only CLOSING_DONE is dead), so an obedient agent
        # following a `runtime <id>` steer here reinstalls a runtime on a strategy being torn down.
        for status in ("CLOSING_POSITIONS", "PAUSED"):
            code, out, err, router = self._verify(
                strategies=(_strategy(status=status),),
                runtime_list=(0, _runtime_table(), ""), status_json=_ok({"statuses": []}))
            text = out + err
            self.assertEqual(code, 3, status)
            self.assertNotIn("deploy.py runtime spider", text)
            self.assertIn(status, text)                     # the status is QUOTED, not paraphrased
            self.assertIn("status.py spider", text)         # read-only triage
            self.assertEqual(router.deploy_dispatches, [])

    def test_a_closing_wallet_with_a_healthy_runtime_is_never_live_and_healthy(self):
        # Same root: a teardown-state strategy whose runtime is still registered and healthy used to
        # exit 0 "VERIFIED — live and healthy".
        code, out, err, router = self._verify(strategies=(_strategy(status="CLOSING_POSITIONS"),))
        text = out + err
        self.assertEqual(code, 3)
        self.assertNotIn("live and healthy", text)
        self.assertIn("CLOSING_POSITIONS", text)

    def test_an_active_wallet_still_verifies(self):
        # The guard above must not swallow the happy path.
        code, out, _err, _router = self._verify(strategies=(_strategy(status="ACTIVE"),))
        self.assertEqual(code, 0)

    # ---- (i) a deploy job already running is never answered with a second dispatch ----

    @staticmethod
    def _running_job():
        snap = {"meta": {"packageId": "spider"}, "state": {"status": "running", "phase": "fund"}}
        return _status(snap)

    def test_a_running_job_replaces_the_create_steer_with_deploy_status(self):
        code, out, err, router = self._verify(
            strategies=(), runtime_list=(0, _runtime_table(), ""),
            status_json=_ok({"statuses": []}), deploy_status=self._running_job())
        text = out + err
        self.assertEqual(code, 3)
        self.assertNotIn("deploy.py create spider --budget", text)
        self.assertIn("python3 deploy.py status", text)
        self.assertIn("do not re-run create", text)
        self.assertNotIn("openclaw senpi deploy status", text)
        self.assertIn("RUNNING", text)
        self.assertEqual(router.deploy_dispatches, [])

    def test_a_running_job_replaces_the_resume_steer_with_deploy_status(self):
        code, out, err, router = self._verify(
            runtime_list=(0, _runtime_table(), ""), status_json=_ok({"statuses": []}),
            deploy_status=self._running_job())
        text = out + err
        self.assertEqual(code, 3)
        self.assertNotIn("deploy.py runtime spider", text)
        self.assertIn("python3 deploy.py status", text)
        self.assertEqual(router.deploy_dispatches, [])

    def test_a_running_job_is_reported_in_json_too(self):
        code, out, _err, _router = self._verify(
            "--json", strategies=(), runtime_list=(0, _runtime_table(), ""),
            status_json=_ok({"statuses": []}), deploy_status=self._running_job())
        payload = json.loads(out)
        self.assertEqual(code, 3)
        self.assertTrue(payload["deploy_job_running"])

    def test_another_packages_running_job_never_changes_this_packages_steer(self):
        snap = {"meta": {"packageId": "polar"}, "state": {"status": "running", "phase": "fund"}}
        code, out, err, _router = self._verify(
            strategies=(), runtime_list=(0, _runtime_table(), ""),
            status_json=_ok({"statuses": []}),
            deploy_status=_status(snap))
        self.assertEqual(code, 3)
        self.assertIn("deploy.py create spider --budget", out + err)

    # ---- (j) attribution WIDENS the candidate set; it never shrinks it ----

    def test_an_unattributed_wallet_is_matched_by_its_derived_name(self):
        # `strategy_skill` falls back to tradingStrategyName, which for a multi-instance package can
        # never equal the package id ("spider-swing" != "spider") — so an attribution-GATED match
        # dropped a live funded wallet out of the check and reported "nothing is funded here".
        self.pkg = _pkg(instances=[_inst("swing"), _inst("scalp")])
        code, out, err, _router = self._verify(
            strategies=(_strategy(name="spider-swing", skill=None),
                        _strategy(name="spider-scalp", skill=None, wallet=OTHER_WALLET)),
            runtime_list=(0, _runtime_table(("spider-swing", WALLET, "running"),
                                            ("spider-scalp", OTHER_WALLET, "running")), ""),
            status_json=_ok({"statuses": [{"name": "spider-swing", "overallHealth": "healthy"},
                                          {"name": "spider-scalp", "overallHealth": "healthy"}]}))
        text = out + err
        self.assertEqual(code, 0)
        self.assertNotIn("nothing is funded here", text)

    def test_a_name_the_backend_lowercased_still_matches_its_instance(self):
        # The backend case-normalizes what it stores ("WARPATH" in, "warpath" back) while
        # `_sanitize_strategy_name` deliberately preserves capitals — so for a package id with a
        # capital in it, a case-SENSITIVE compare misses exactly the wallets the backend stored for
        # us, and verify reports a live funded package as nothing-deployed and steers at
        # `create --budget`, which funds a SECOND wallet beside each live one. Latent today (all
        # shipped package ids are lowercase); the runtime's deploy verb already folds case here, and
        # two consumers of one field disagreeing about casing is the drift this pins shut.
        self.pkg = _pkg(pid="Spider",
                        instances=[_inst("swing", pid="Spider"), _inst("scalp", pid="Spider")])
        code, out, err, router = self._verify(
            strategies=(_strategy(name="spider-swing", skill=None),
                        _strategy(name="spider-scalp", skill=None, wallet=OTHER_WALLET)),
            runtime_list=(0, _runtime_table(("Spider-swing", WALLET, "running"),
                                            ("Spider-scalp", OTHER_WALLET, "running")), ""),
            status_json=_ok({"statuses": [{"name": "Spider-swing", "overallHealth": "healthy"},
                                          {"name": "Spider-scalp", "overallHealth": "healthy"}]}))
        self.assertEqual(code, 0, out + err)
        self.assertNotIn("nothing is funded here", out + err)
        self.assertEqual(router.deploy_dispatches, [])

    def test_an_unattributed_funded_wallet_is_never_reported_as_nothing_funded(self):
        # swing IS funded, just unattributed. Reporting it as "nothing is funded here" is a false
        # quoted fact — and the steer that follows it (`create --budget`) funds a SECOND wallet
        # beside the live one.
        self.pkg = _pkg(instances=[_inst("swing"), _inst("scalp")])
        code, out, err, router = self._verify(
            strategies=(_strategy(name="spider-swing", skill=None),),
            runtime_list=(0, _runtime_table(), ""), status_json=_ok({"statuses": []}))
        text = out + err
        self.assertEqual(code, 3)
        self.assertNotIn("no live strategy named 'spider-swing'", text)
        self.assertIn("funded and not trading", text)        # swing was matched to its wallet
        self.assertEqual(router.deploy_dispatches, [])

    # ---- (k) an unreadable strategy_list SHAPE is not an empty backend ----

    def test_a_strategy_list_shape_it_cannot_navigate_is_could_not_check(self):
        code, out, err, router = self._verify(
            mcp_payload={"ok": True, "records": {"count": 0}},
            runtime_list=(0, _runtime_table(), ""), status_json=_ok({"statuses": []}))
        text = out + err
        self.assertEqual(code, 1)
        self.assertIn("COULD NOT CHECK", text)
        self.assertIn("strategy_list", text)
        self.assertNotIn("nothing is funded here", text)
        self.assertEqual(router.deploy_dispatches, [])

    def test_a_genuinely_empty_strategy_list_is_still_a_verdict(self):
        # [] is an ANSWER — only an unnavigable shape is a failed read.
        code, out, err, _router = self._verify(
            mcp_payload={"strategies": []},
            runtime_list=(0, _runtime_table(), ""), status_json=_ok({"statuses": []}))
        text = out + err
        self.assertEqual(code, 3)
        self.assertIn("nothing is funded here", text)

    # ---- (l) health is only what the runtime published AS health ----

    def test_a_bare_run_state_entry_is_not_proof_of_health(self):
        # A `status --json` entry carrying {name, status: "running"} and no health field used to
        # render VERIFIED for a runtime no tick has ever proven.
        code, out, err, router = self._verify(
            status_json=_ok({"statuses": [{"name": "spider-main", "status": "running"}]}))
        text = out + err
        self.assertEqual(code, 1)
        self.assertIn("COULD NOT CHECK", text)
        self.assertNotIn("VERIFIED", text)
        self.assertEqual(router.deploy_dispatches, [])

    def test_a_broken_run_state_downgrades_even_when_no_health_field_was_published(self):
        # The other side of the same rule: a run state can never PROMOTE, but positive broken
        # evidence is believed wherever it is found. `_raw_health` declared the row unreadable before
        # `health_verdict` ever ran, so `{name, status: "failed"}` — a runtime the box says is
        # broken — rendered "COULD NOT CHECK — retry" instead of NOT VERIFIED with the evidence.
        code, out, err, router = self._verify(
            status_json=_ok({"statuses": [{"name": "spider-main", "status": "failed"}]}))
        text = out + err
        self.assertEqual(code, 3)
        self.assertIn("NOT VERIFIED", text)
        self.assertNotIn("COULD NOT CHECK", text)
        self.assertIn("failed", text)                        # the evidence, quoted
        self.assertIn("status.py spider", text)              # triage, never a redeploy
        self.assertEqual(router.deploy_dispatches, [])

    def test_an_entry_with_neither_health_nor_classifiable_evidence_stays_unreadable(self):
        code, out, err, _router = self._verify(
            status_json=_ok({"statuses": [{"name": "spider-main"}]}))
        text = out + err
        self.assertEqual(code, 1)
        self.assertIn("COULD NOT CHECK", text)

    # ---- (m1) the could-not-check document is the same schema as the other two ----

    def test_the_could_not_check_document_carries_deploy_job_running(self):
        # exit 0 / 3 / 1 must be ONE total schema — a key that appears only on the happy paths makes
        # a caller's `payload["deploy_job_running"]` a KeyError exactly when the answer is "unknown".
        code, out, _err, _router = self._verify("--json", status_json=(1, "", "gateway error"))
        payload = json.loads(out)
        self.assertEqual(code, 1)
        self.assertIn("deploy_job_running", payload)
        self.assertIsNone(payload["deploy_job_running"])     # the job state was never read

    def test_every_verdict_carries_the_same_keys_next_included(self):
        # One schema across 0 / 3 / 1, so a caller reads `next` unconditionally: null on a rendered
        # verdict (its next steps are per-instance), the failed read's own step on could-not-check.
        keys = None
        for kw in ({}, {"strategies": ()}, {"status_json": (1, "", "gateway error")}):
            _code, out, _err, _router = self._verify("--json", **kw)
            payload = json.loads(out)
            self.assertIn("next", payload)
            keys = keys or sorted(payload)
            self.assertEqual(sorted(payload), keys)
        # …and a rendered verdict states no package-level step of its own.
        _code, out, _err, _router = self._verify("--json")
        self.assertIsNone(json.loads(out)["next"])

    def test_a_sigkilled_read_never_says_retry_in_next(self):
        # The reason says stop (out of memory); a `next` of "Retry" right under it is the loop.
        for kw in ({"runtime_list": (-9, "", _cli.killed_note(-9))},
                   {"status_json": (-9, "", _cli.killed_note(-9))},
                   {"deploy_status": (-9, "", _cli.killed_note(-9))}):
            code, out, _err, _router = self._verify("--json", **kw)
            payload = json.loads(out)
            self.assertEqual(code, _cli.EXIT_OOM, kw)
            self.assertEqual((payload["oom"], payload["killed_rc"]), (True, -9), kw)
            self.assertNotIn("Retry", payload["next"], kw)
            self.assertIn("out of memory", payload["next"], kw)
            self.assertIn("after the box restarts or memory frees", payload["next"], kw)

    def test_a_read_killed_by_another_signal_still_says_retry(self):
        code, out, _err, _router = self._verify("--json", runtime_list=(-15, "", _cli.killed_note(-15)))
        self.assertEqual(code, 1)
        self.assertIn("Retry", json.loads(out)["next"])

    def test_a_could_not_check_after_the_job_read_reports_what_it_read(self):
        snap = {"meta": {"packageId": "spider"}, "state": {"status": "running"}}
        code, out, _err, _router = self._verify(
            "--json", deploy_status=_status(snap),
            status_json=_ok({"statuses": [{"name": "spider-main"}]}))
        payload = json.loads(out)
        self.assertEqual(code, 1)
        self.assertEqual(payload["verdict"], "could-not-check")
        self.assertTrue(payload["deploy_job_running"])

    # ---- (m) the funded figure is the BACKEND's, or it is UNKNOWN ----

    def test_a_requested_budget_is_never_printed_as_funded(self):
        code, out, err, _router = self._verify(
            strategies=(_strategy(funded=None, initial_budget=500),),
            runtime_list=(0, _runtime_table(), ""), status_json=_ok({"statuses": []}))
        text = out + err
        self.assertEqual(code, 3)
        self.assertNotIn("$500", text)                       # the REQUESTED figure
        self.assertIn("UNKNOWN", text)
        self.assertIn("status.py spider", text)              # how to read the real one


def _row_text(text, instance):
    """One instance's block of verify's prose report: its `- <name>:` line plus its `Next:` line."""
    lines = text.splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.strip().startswith(f"- {instance}:"))
    end = next((i for i in range(start + 1, len(lines)) if lines[i].strip().startswith("- ")),
               len(lines))
    return "\n".join(lines[start:end])


# A DIFFERENT package, single-instance, whose own id is exactly the name `spider`'s `swing` sleeve
# derives — the collision this class is about.
FOREIGN_PKG = "spider-swing"


class VerifyAttributionDisambiguatesButNeverShrinks(VerifyHarness, unittest.TestCase):
    """Attribution decides BETWEEN same-named candidates; it never removes the only one.

    Two opposite regressions meet here. Gating the match BEHIND attribution dropped an unattributed
    funded wallet out of the check entirely and printed "nothing is funded here" over it, steered at
    `create --budget` (a double-fund). Removing the gate adopted ANOTHER package's identically-named
    wallet: single-instance package `spider-swing` is live and healthy, `spider` (never deployed
    here) declares an instance `swing` and derives the SAME wallet name — and verify rendered
    `swing: OK — live and healthy` against that package's wallet, runtime and health, double-booking
    one pot of money as two packages' sleeve."""

    # A third wallet, so the disambiguation case can tell WHICH candidate was adopted.
    THIRD_WALLET = "0xabcdefabcdefabcdefabcdefabcdefabcdefabcd"

    def setUp(self):
        super().setUp()
        # Two instances: only a multi-instance package derives `<id>-<instance>` names at all.
        self.pkg = _pkg(instances=[_inst("swing"), _inst("scalp")])

    @staticmethod
    def _scalp():
        """scalp is genuinely deployed in every case here, so the row under test is always swing."""
        return _strategy(name="spider-scalp", wallet=OTHER_WALLET)

    @staticmethod
    def _running(*rows):
        """`runtime list` + `status --json` for the given (runtime name, wallet) pairs, all healthy."""
        return {"runtime_list": (0, _runtime_table(*[(n, w, "running") for n, w in rows]), ""),
                "status_json": _ok({"statuses": [{"name": n, "overallHealth": "healthy"}
                                                 for n, _w in rows]})}

    def _swing_row(self, payload):
        return next(r for r in payload["instances"] if r["instance"] == "swing")

    # ---- (a) a foreign-attributed same-named wallet is NOT this instance's ----

    def test_another_packages_identically_named_wallet_is_never_adopted(self):
        code, out, err, router = self._verify(
            strategies=(_strategy(name="spider-swing", skill=FOREIGN_PKG, wallet=WALLET),
                        self._scalp()),
            **self._running(("spider-swing", WALLET), ("spider-scalp", OTHER_WALLET)))
        text = out + err
        self.assertEqual(code, 3)                            # not verified — and not could-not-check
        self.assertIn("NOT VERIFIED", text)
        swing = _row_text(text, "swing")
        self.assertIn(repr("spider-swing"), swing)           # the name this sleeve wanted…
        self.assertIn(FOREIGN_PKG, swing)                    # …and the stamp the record carries
        self.assertIn("spider", swing)
        # The stamp is QUOTED, never asserted as who created the wallet: all this read is a
        # skillName field, and any caller of the wallet-creation tool can write any value into it.
        self.assertIn("not proof of who created it", swing)
        self.assertNotIn("it was created by", swing.lower())
        # Nothing of the foreign wallet's is rendered as this sleeve's.
        self.assertNotIn("swing: OK", text)
        self.assertNotIn("live and healthy", text)
        self.assertNotIn("healthy", swing)
        self.assertNotIn(WALLET[:10], swing)
        self.assertNotIn("$300", swing)
        # Read-only triage — never a create on a taken name, never a teardown. And it asks by the
        # STAMP: `status.py <id>` filters on that same field, so the package-filtered read is the one
        # answer guaranteed NOT to contain the wallet being triaged.
        self.assertIn(f"status.py {FOREIGN_PKG!r}", swing)
        self.assertIn("status.py   # read-only", swing)      # the unfiltered fleet read
        self.assertNotIn("--budget", text)
        self.assertNotIn("close.py", text)
        # The route that DOES exist is named (operate the wallet under its own stamp's package,
        # read-only), and the one that does not is stated as absent rather than invented.
        self.assertIn(f"deploy.py verify {FOREIGN_PKG!r}", swing)
        self.assertIn("rewrites a strategy's skillName", swing)
        self.assertEqual(router.deploy_dispatches, [])

    def test_a_single_instance_packages_taken_name_is_a_collision_too(self):
        # want == the bare package id here, and no wallet is attributed to `spider` at all.
        self.pkg = _pkg(instances=[_inst("main")])
        code, out, err, router = self._verify(
            strategies=(_strategy(name="spider", skill="polar"),))
        text = out + err
        self.assertEqual(code, 3)
        self.assertIn("polar", text)
        self.assertIn("status.py 'polar'", text)             # triage by the stamp that holds the name
        self.assertNotIn("--budget", text)
        self.assertEqual(router.deploy_dispatches, [])

    # ---- (b) an unattributed same-named wallet is STILL this instance's (round-1, pinned) ----

    def test_an_unattributed_same_named_wallet_is_still_adopted(self):
        code, out, err, router = self._verify(
            strategies=(_strategy(name="spider-swing", skill=None, wallet=WALLET), self._scalp()),
            **self._running(("spider-swing", WALLET), ("spider-scalp", OTHER_WALLET)))
        self.assertEqual(code, 0, out + err)
        self.assertIn("VERIFIED", out)
        self.assertEqual(router.deploy_dispatches, [])

    def test_every_command_the_collision_row_emits_is_runnable(self):
        # Two colliding stamps used to render as ONE line — `status.py 'arctic' / 'spider-swing'` —
        # which argparse answers with exit 2, `unrecognized arguments`. An emitted command that
        # cannot run is a mis-steer at the exact moment the reader is told not to deploy.
        code, out, _err, _router = self._verify(
            "--json",
            strategies=(_strategy(name="spider-swing", skill=FOREIGN_PKG, wallet=WALLET),
                        _strategy(name="spider-swing", skill="arctic", wallet=self.THIRD_WALLET),
                        self._scalp()),
            **self._running(("spider-scalp", OTHER_WALLET)))
        swing = self._swing_row(json.loads(out))
        self.assertEqual(code, 3)
        self.assertEqual(swing["collision"]["attributed_to"], sorted(["arctic", FOREIGN_PKG]))
        emitted = [shlex.split(ln.split("#")[0].strip())
                   for ln in swing["next"].splitlines() if "status.py" in ln]
        self.assertEqual(len(emitted), 3)                    # one per stamp + the fleet read
        for argv in emitted:
            # `status.py` takes at most ONE positional (the package filter) — see the ground-truth
            # test below for what a second one does.
            self.assertLessEqual(len(argv[2:]), 1, argv)
        self.assertIn(["python3", "status.py", "arctic"], emitted)
        self.assertIn(["python3", "status.py", FOREIGN_PKG], emitted)
        # Both stamps are named in the prose too, and the plural reads as a plural.
        self.assertIn("stamps", swing["issue"])
        self.assertIn("2 live strategies match", swing["issue"])
        self.assertIn("wallets those are", swing["next"])
        self.assertIn("wallets go on running", swing["next"])
        # The other route is a TEMPLATE when several stamps collide — never one of them picked
        # arbitrarily, which would answer for a wallet the reader did not ask about.
        self.assertIn("verify <that stamp>", swing["next"])
        self.assertNotIn(f"verify {FOREIGN_PKG!r}", swing["next"])

    def test_status_py_really_rejects_a_second_positional(self):
        # The ground truth the assertion above encodes: argparse exits 2 before any MCP call, so a
        # joined-stamp line answers the reader with a usage error instead of the wallet.
        r = subprocess.run([sys.executable, str(SCRIPTS / "status.py"), "arctic", "spider-swing"],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 2)
        self.assertIn("unrecognized arguments", r.stderr)

    def test_an_empty_stamp_is_silence_and_the_wallet_is_still_adopted(self):
        # `skillName: ""` is effectively-silent attribution. Read verbatim it is not `spider`, so the
        # user's OWN live funded wallet was dropped from the match and rendered as a collision
        # "attributed to ''" — told they must not deploy their own live strategy. The metadata leg
        # already guarded falsy; the TOP-LEVEL fallback returned the empty stamp verbatim.
        strat = _strategy(name="spider-swing", skill=None, wallet=WALLET)
        strat["skillName"] = ""
        code, out, err, router = self._verify(
            strategies=(strat, self._scalp()),
            **self._running(("spider-swing", WALLET), ("spider-scalp", OTHER_WALLET)))
        self.assertEqual(code, 0, out + err)
        self.assertIn("VERIFIED", out)
        self.assertNotIn("attributed", out + err)
        self.assertEqual(router.deploy_dispatches, [])

    def test_a_json_encoded_metadata_payload_still_names_the_foreign_owner(self):
        # Same collision as (a), with strategyMetadata arriving as a JSON string. Skipped rather than
        # parsed, the foreign wallet reads as unattributed → adopted, and this sleeve renders "OK —
        # live and healthy" against another package's wallet and money.
        strat = _strategy(name="spider-swing", skill=None, wallet=WALLET)
        strat["strategyMetadata"] = json.dumps({"skillName": FOREIGN_PKG, "skillVersion": "1.0.0"})
        code, out, err, router = self._verify(
            strategies=(strat, self._scalp()),
            **self._running(("spider-swing", WALLET), ("spider-scalp", OTHER_WALLET)))
        text = out + err
        self.assertEqual(code, 3)
        self.assertIn(FOREIGN_PKG, _row_text(text, "swing"))
        self.assertNotIn("swing: OK", text)
        self.assertEqual(router.deploy_dispatches, [])

    # ---- (c) a wallet attributed to THIS package is adopted ----

    def test_a_same_attributed_wallet_is_adopted(self):
        code, out, err, _router = self._verify(
            strategies=(_strategy(name="spider-swing", skill="spider", wallet=WALLET),
                        self._scalp()),
            **self._running(("spider-swing", WALLET), ("spider-scalp", OTHER_WALLET)))
        self.assertEqual(code, 0, out + err)
        self.assertIn("VERIFIED", out)

    # ---- (d) the disambiguation payoff: the foreign one is excluded, the other one is adopted ----

    def test_a_foreign_candidate_beside_an_unattributed_one_leaves_the_unattributed_one(self):
        code, out, _err, _router = self._verify(
            "--json",
            strategies=(_strategy(name="spider-swing", skill=FOREIGN_PKG, wallet=WALLET),
                        _strategy(name="spider-swing", skill=None, wallet=self.THIRD_WALLET),
                        self._scalp()),
            **self._running(("spider-swing", self.THIRD_WALLET), ("spider-scalp", OTHER_WALLET)))
        payload = json.loads(out)
        swing = self._swing_row(payload)
        self.assertEqual(code, 0)                            # not the "2 live strategies match" tie
        self.assertTrue(swing["ok"])
        self.assertEqual(swing["wallet"], self.THIRD_WALLET)  # the one that could be this sleeve's
        self.assertIsNone(swing["collision"])

    # ---- (e) --json says the same thing, and borrows nothing from the foreign record ----

    def test_the_json_document_carries_the_collision_and_borrows_nothing(self):
        code, out, _err, _router = self._verify(
            "--json",
            strategies=(_strategy(name="spider-swing", skill=FOREIGN_PKG, wallet=WALLET),
                        self._scalp()),
            **self._running(("spider-swing", WALLET), ("spider-scalp", OTHER_WALLET)))
        payload = json.loads(out)
        swing = self._swing_row(payload)
        self.assertEqual(code, 3)
        self.assertEqual(payload["verdict"], "not-verified")
        self.assertFalse(swing["ok"])
        self.assertEqual(swing["collision"],
                         {"name": "spider-swing", "attributed_to": [FOREIGN_PKG]})
        for borrowed in ("wallet", "status", "funded", "health", "runtime"):
            self.assertIsNone(swing[borrowed], borrowed)
        self.assertIsNone(swing["unreadable"])               # a collision is a VERDICT, not a failed read


class VerifyIgnoresTheFlagsItNoLongerHas(VerifyHarness, unittest.TestCase):
    """A stale-transcript invocation (`verify spider --max-wait 300`) still gets the CHECK.

    The regression this pins: when `verify` stopped taking the deploy flags, argparse answered every
    pre-3.1.0 transcript with `unrecognized arguments` and exit **2** — the one code D-12 defines as
    "refused: a gate said no, nothing was created, retrying refuses identically". An agent branching
    on that map reports "the deploy was refused" about a package that may be perfectly live, and
    never re-runs without the stale flag — on exactly the stale-transcript path this rewrite exists
    to protect. So the five removed flags are ACCEPTED and IGNORED: the verdict, the reads and the
    exit code are the ones the flagless command renders, and stderr says which flag was dropped and
    where the current contract is written down."""

    STALE = (("--budget", "500"), ("--max-wait", "300"), ("--tick-wait", "0"),
             ("--decision-model", "samurai-light"), ("--dry-run",))

    def _clean(self):
        return self._verify()

    def test_every_removed_flag_is_accepted_and_changes_nothing(self):
        base_code, base_out, _base_err, base_router = self._clean()
        for stale in self.STALE:
            code, out, err, router = self._verify(*stale)
            self.assertEqual(code, base_code, stale)            # never argparse's 2
            self.assertEqual(out, base_out, stale)              # same verdict, verbatim
            self.assertEqual(router.calls, base_router.calls, stale)   # the same reads, no more
            self.assertEqual(router.deploy_dispatches, [], stale)
            self.assertIn(stale[0], err, stale)                 # the flag is NAMED
            self.assertIn("ignored", err.lower(), stale)

    def test_the_warning_points_at_where_the_current_contract_lives(self):
        _code, _out, err, _router = self._verify("--max-wait", "300")
        self.assertIn("verify --help", err)
        self.assertIn("SKILL.md", err)
        self.assertIn("lifecycle.md", err)

    def test_a_clean_invocation_warns_about_nothing(self):
        _code, _out, err, _router = self._clean()
        self.assertNotIn("obsolete", err.lower())
        self.assertNotIn("ignored", err.lower())

    def test_a_valued_flag_consumes_its_value_and_leaves_the_package_intact(self):
        # `--budget 500` must not leave `500` to be read as the package (or as a second positional).
        seen = []
        deploy.local_pkg = lambda arg: seen.append(arg) or self.pkg
        for argv in (("--budget", "500"), ("--max-wait", "300")):
            seen.clear()
            code, out, _err, _router = self._verify(*argv)
            self.assertEqual(code, 0, argv)
            self.assertEqual(seen, ["spider"], argv)
            self.assertIn("VERIFIED", out, argv)

    def test_all_five_together_are_ignored_in_one_warning(self):
        flat = [tok for stale in self.STALE for tok in stale]
        code, out, err, router = self._verify(*flat)
        self.assertEqual(code, 0)
        self.assertIn("VERIFIED", out)
        self.assertEqual(router.deploy_dispatches, [])
        for flag, *_ in self.STALE:
            self.assertIn(flag, err)

    def test_json_stdout_is_still_exactly_one_document(self):
        code, out, err, _router = self._verify("--json", "--budget", "500")
        payload = json.loads(out)                               # the pin: stdout stays clean
        self.assertEqual(code, 0)
        self.assertEqual(payload["verdict"], "verified")
        self.assertIn("--budget", err)                          # the warning went to stderr

    def test_dry_run_with_json_renders_the_verdict_instead_of_refusing_the_pair(self):
        # `--dry-run --json` is refused on the money path (there is no JSON rendering of a plan).
        # On `verify` both are ignorable/real: there is no plan, so the read-only verdict is the
        # honest answer — and the refusal must not fire off a flag this command already dropped.
        code, out, err, _router = self._verify("--dry-run", "--json")
        payload = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(payload["verdict"], "verified")
        self.assertIn("--dry-run", err)

    def test_a_typo_is_still_an_error_and_never_a_verdict(self):
        # Only the five NAMED flags are accepted-and-ignored. A mistyped one is a command that does
        # not mean what its author thought — swallowing it would render a verdict over a typo.
        code, out, err, router = self._verify("--bugdet", "500")
        self.assertNotEqual(code, 0)
        self.assertNotIn("VERIFIED", out + err)
        self.assertEqual(router.calls, [])                      # nothing was read
        self.assertIn("--bugdet", err)


class VerifyResolvesTheLocalPackageOnly(unittest.TestCase):
    """`verify` promises "read-only / nothing was changed", so it must not download and WRITE a
    package under the durable strategies root just to have an instance list to check."""

    def setUp(self):
        self._resolve, self._fetch = deploy._pkg.resolve_pkg_dir, deploy._fetch.fetch_package
        self._cli_real = _cli._spawn

    def tearDown(self):
        deploy._pkg.resolve_pkg_dir, deploy._fetch.fetch_package = self._resolve, self._fetch
        _cli._spawn = self._cli_real

    def test_a_missing_local_package_fetches_nothing_and_renders_no_verdict(self):
        fetched = []
        deploy._pkg.resolve_pkg_dir = lambda arg: Path("/nonexistent-root") / str(arg)
        deploy._fetch.fetch_package = lambda *a, **k: fetched.append(a)
        fake = FakeCli([])
        _cli._spawn = fake
        out, err = io.StringIO(), io.StringIO()
        with self.assertRaises(SystemExit) as ctx, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            deploy.main(["deploy.py", "verify", "spider"])
        text = out.getvalue() + err.getvalue()
        self.assertEqual(ctx.exception.code, 1)
        self.assertEqual(fetched, [])                        # the core pin: no network, no disk write
        self.assertEqual(fake.calls, [])
        self.assertIn("COULD NOT CHECK", text)
        self.assertIn("not on disk", text)

    def _malformed_pkg(self):
        """A package dir that EXISTS with a strategy.yaml `_pkg.load` cannot model."""
        root = Path(tempfile.mkdtemp(prefix="verify-badpkg-"))
        self.addCleanup(shutil.rmtree, root, True)
        (root / "spider").mkdir()
        (root / "spider" / "strategy.yaml").write_text("id: spider\ninstances: [\n")  # unclosed flow seq
        deploy._pkg.resolve_pkg_dir = lambda arg: root / Path(str(arg)).name
        return root / "spider"

    def _run_verify(self, *extra):
        out, err = io.StringIO(), io.StringIO()
        with self.assertRaises(SystemExit) as ctx, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            deploy.main(["deploy.py", "verify", "spider", *extra])
        return ctx.exception.code, out.getvalue(), err.getvalue()

    def test_a_malformed_package_is_could_not_check_not_a_traceback(self):
        # Reproduced in review: `local_pkg` -> `_pkg.load` raises BadPackage straight through
        # `main`, so `verify <dir>` on a broken strategy.yaml exited 1 with a raw traceback and an
        # EMPTY stdout — no verdict, no teaching, and nothing a caller could parse.
        pkg_dir = self._malformed_pkg()
        _cli._spawn = FakeCli([])
        code, out, err = self._run_verify()
        text = out + err
        self.assertEqual(code, 1)
        self.assertIn("COULD NOT CHECK", text)
        self.assertIn("strategy.yaml", text)                 # names the file
        self.assertIn(str(pkg_dir), text)                    # …and where it is
        self.assertNotIn("Traceback", text)

    def test_a_malformed_package_still_emits_the_json_document(self):
        self._malformed_pkg()
        _cli._spawn = FakeCli([])
        code, out, _err = self._run_verify("--json")
        payload = json.loads(out)                            # stdout used to be empty
        self.assertEqual(code, 1)
        self.assertEqual(payload["verdict"], "could-not-check")
        self.assertEqual(payload["id"], "spider")
        self.assertTrue(payload["unreadable"])
        self.assertIn("deploy_job_running", payload)

    def test_the_json_document_carries_the_retrying_answers_nothing_steer(self):
        # The exit-1 doctrine is "re-read" — and a package that does not parse is the ONE
        # could-not-check subclass where re-reading can never succeed. That teaching printed only on
        # the human path, so a --json caller looped re-running verify against a file that will never
        # parse. stdout still carries exactly one document: the steer rides IN it.
        self._malformed_pkg()
        _cli._spawn = FakeCli([])
        code, out, _err = self._run_verify("--json")
        payload = json.loads(out)
        self.assertEqual(code, 1)
        self.assertIn("Retrying answers nothing", payload["next"])
        self.assertIn("strategy.yaml", payload["next"])

    def test_the_missing_package_json_document_says_retrying_answers_nothing_too(self):
        deploy._pkg.resolve_pkg_dir = lambda arg: Path("/nonexistent-root") / str(arg)
        deploy._fetch.fetch_package = lambda *a, **k: self.fail("a read-only check fetched a package")
        _cli._spawn = FakeCli([])
        code, out, _err = self._run_verify("--json")
        payload = json.loads(out)
        self.assertEqual(code, 1)
        self.assertIn("Retrying answers nothing", payload["next"])

    def test_the_package_dir_argument_form_shares_the_same_handling(self):
        pkg_dir = self._malformed_pkg()
        _cli._spawn = FakeCli([])
        out, err = io.StringIO(), io.StringIO()
        with self.assertRaises(SystemExit) as ctx, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            deploy.main(["deploy.py", "verify", str(pkg_dir)])
        text = out.getvalue() + err.getvalue()
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("COULD NOT CHECK", text)
        self.assertNotIn("Traceback", text)


class DryRunHasNoJsonRendering(unittest.TestCase):
    """`--dry-run --json` printed the prose plan and no JSON at all, so a JSON caller parsed
    nothing. Refuse the combination instead of emitting a document that isn't the plan."""

    def setUp(self):
        self._cli_real, self._ensure = _cli._spawn, deploy.ensure_pkg
        deploy.ensure_pkg = lambda arg, ref, log: self.fail("the package was resolved (or FETCHED)")

    def tearDown(self):
        _cli._spawn, deploy.ensure_pkg = self._cli_real, self._ensure

    def test_the_combination_is_refused_before_anything_is_resolved(self):
        for cmd in ("create", "runtime"):
            fake = FakeCli([])
            _cli._spawn = fake
            out, err = io.StringIO(), io.StringIO()
            with self.assertRaises(SystemExit) as ctx, \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                deploy.main(["deploy.py", cmd, "spider", "--budget", "300", "--dry-run", "--json"])
            self.assertEqual(ctx.exception.code, 1, cmd)
            self.assertEqual(fake.calls, [], cmd)
            self.assertEqual(out.getvalue(), "", cmd)        # never a fake/empty JSON document
            self.assertIn("--dry-run", err.getvalue())
            self.assertIn("JSON", err.getvalue())


class WalletNameMatchesTheVerbsSanitizer(unittest.TestCase):
    """`_sanitize_strategy_name` must be the verb's `sanitizeStrategyName`
    (senpi-trading-runtime `src/deploy/package.ts`) in Python. A name verify derives differently
    from the one the deploy CREATED reports a live deploy as NOT VERIFIED."""

    def test_edge_underscores_survive_exactly_as_the_verb_keeps_them(self):
        # The verb trims `/^-+|-+$/` — hyphens ONLY. This used to `.strip("-_")`.
        self.assertEqual(deploy._sanitize_strategy_name("_spider_"), "_spider_")
        self.assertEqual(deploy._sanitize_strategy_name("__spider__main"), "__spider__main")

    def test_edge_hyphens_are_trimmed(self):
        self.assertEqual(deploy._sanitize_strategy_name("--spider--"), "spider")
        self.assertEqual(deploy._sanitize_strategy_name("-_spider_-"), "_spider_")

    def test_whitespace_becomes_hyphens_and_junk_is_dropped(self):
        self.assertEqual(deploy._sanitize_strategy_name("my spider  v2!"), "my-spider-v2")

    def test_the_cap_is_forty_chars_applied_last(self):
        self.assertEqual(deploy._sanitize_strategy_name("a" * 50), "a" * 40)


# ---------- `validate`'s proof-state report (real files, real subprocess) ----------

DEPLOY_PY = SCRIPTS / "deploy.py"

_FIXTURE_RUNTIME = """\
name: {name}
group: {group}
strategy:
  wallet: "${{{wallet_env}}}"
  slots: 1
  margin_pct: 20
exit:
  dsl_preset: let_winners_run
scanners:
  - type: external_scanner
    path: ./scanners
    entrypoint: scan.py
    interval_seconds: 900
    inputs: {{}}
    signal_data_schema:
      score:
        type: float
"""


def _fixture_package(instances, proven=(), pkg_id="spider"):
    """A real, structurally-clean package on disk — one `<instance>/runtime.yaml` +
    `<instance>/scanners/scan.py` per name in `instances`, satisfying every prescriptive check
    `_pkg.validate` runs (group/name linkage, a bound wallet_env, a DSL exit block, a non-empty
    `signal_data_schema`, `funding_share` summing to 1.0) so `validate`'s structural verdict is
    clean and proof state is the only thing left to report.

    `.senpi-proof.json` is written only for the instances named in `proven` — presence is all
    `proof_state` reads, so an empty placeholder is enough. Returns the package directory."""
    root = Path(tempfile.mkdtemp())
    pkg_dir = root / pkg_id
    share = 1.0 / len(instances)
    lines = [f"id: {pkg_id}\nversion: \"1.0.0\"\ninstances:\n"]
    for name in instances:
        wallet_env = f"{pkg_id.upper()}_{name.upper()}_WALLET"
        lines.append(f"  - name: {name}\n    runtime: {name}/runtime.yaml\n"
                     f"    wallet_env: {wallet_env}\n    funding_share: {share}\n")
        inst_dir = pkg_dir / name
        (inst_dir / "scanners").mkdir(parents=True)
        (inst_dir / "runtime.yaml").write_text(_FIXTURE_RUNTIME.format(
            name=f"{pkg_id}-{name}", group=pkg_id, wallet_env=wallet_env))
        (inst_dir / "scanners" / "scan.py").write_text("def scan(inputs, ctx):\n    return []\n")
        if name in proven:
            (inst_dir / ".senpi-proof.json").write_text("{}")
    (pkg_dir / "strategy.yaml").write_text("".join(lines))
    return pkg_dir


def _run_validate(pkg_dir, json_mode=False):
    """Run the REAL `deploy.py validate <dir>` in a subprocess — no stubs, the same argparse +
    `_pkg` + `full_validate` + `universe_report` path an agent invokes. `SENPI_MCP_URL` points at
    a closed local port so the network universe check fails instantly and deterministically
    (connection refused) instead of depending on prod reachability or a token; it surfaces only as
    a note (never an error — see `ValidateUniverseHook`), so it cannot affect the proof-state
    verdict under test. JSON mode returns stdout alone (the one parseable line); text mode returns
    stdout+stderr, since the proof-state lines this test class is about are printed on stderr."""
    env = dict(os.environ, SENPI_MCP_URL="http://127.0.0.1:1/mcp")
    args = [sys.executable, str(DEPLOY_PY), "validate", str(pkg_dir)]
    if json_mode:
        args.append("--json")
    proc = subprocess.run(args, capture_output=True, text=True, timeout=60, env=env)
    return proc.stdout if json_mode else proc.stdout + proc.stderr


class ValidateReportsProofState(unittest.TestCase):
    """`validate` printed `deploy-ready` over a package the very next command refuses.

    No catalog package ships a `.senpi-proof.json`, and `senpi deploy` refuses pre-money without one
    (`[E_VALIDATE_NO_PROOF]`, runtime src/deploy/proof-gate.ts). A preflight that promises "every
    issue in ONE pass, before you fund anything" and cannot see the gate that actually stops the
    deploy is claiming more than it read."""

    def test_unproven_instance_is_named_with_its_validate_command(self):
        pkg = _fixture_package(instances=["swing", "scalp"], proven=["swing"])
        out = _run_validate(pkg)
        self.assertIn("scalp", out)
        self.assertIn("NO PROOF", out)
        self.assertIn("senpi validate", out)
        self.assertIn("swing", out)

    def test_fully_proven_package_says_so(self):
        pkg = _fixture_package(instances=["main"], proven=["main"])
        out = _run_validate(pkg)
        self.assertIn("proven", out)
        self.assertNotIn("NO PROOF", out)

    def test_json_carries_proof_state_per_instance(self):
        pkg = _fixture_package(instances=["swing", "scalp"], proven=["swing"])
        doc = json.loads(_run_validate(pkg, json_mode=True))
        self.assertEqual(doc["proof"], {"swing": "proven", "scalp": "no_proof"})


if __name__ == "__main__":
    unittest.main()
