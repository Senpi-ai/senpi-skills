#!/usr/bin/env python3
"""The runtime holds the yes now: it starts a batch only on the trader's reply in the chat that showed
its quote, spends that yes once, and refuses a source that changed after the quote. `deploy.py` sends
the quoted batch and relays the runtime's refusal with the one next step that does not ask the trader
twice for one batch.

    python3 -m pytest senpi-strategy-ops/tests/test_start_refusals_next_step.py
"""
# Copyright 2026 Senpi (https://senpi.ai) — Apache-2.0
import contextlib
import io
import json
import os
import re
import shlex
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
HEALTH = "senpi.getHealthStatus"
CAPABILITIES = {"simulationYesGate": True, "simulationBatchPackageDir": True}

NOT_ANSWERED = ("[E_QUOTE_NOT_ANSWERED] Nothing was started: the user has not replied in this chat since this exact "
                "quote was shown to them. Show the user the quote, end your turn, and start exactly what was quoted "
                "only after they reply yes.")
SPENT = ("[E_QUOTE_SPENT] Nothing was started: the user's yes to this quote already started this batch, and one yes "
         "starts it once. If the user wants it started again, quote it again with \"dryRun\": true, show them, end "
         "your turn, and start it only after their new yes.")
SOURCE_CHANGED = ("[E_QUOTE_SOURCE_CHANGED] Nothing was started: what this batch runs changed after it was quoted "
                  "(the package's files, the catalog's version of it, or the settings and budget of the simulation "
                  "it forks), so the user's yes does not cover it. Quote it again with \"dryRun\": true, show the "
                  "user the new quote, end your turn, and start it only after their yes.")
NOT_QUOTED = ("[E_START_NOT_QUOTED] Nothing was started: Senpi holds no quote of this exact batch for the user, so "
              "their reply does not cover it. Quote this exact batch with \"dryRun\": true and the same params, show "
              "the user that quote, end your turn, and after their yes start exactly what was quoted.")
UNAVAILABLE = ("[E_YES_CHECK_UNAVAILABLE] Nothing was started: Senpi could not confirm the user's reply to the quote "
               "just now. Running simulations and live strategies are not affected. Tell the user and try again in "
               "a minute.")

QUOTE_NOT_REGISTERED = ("[E_YES_CHECK_UNAVAILABLE] Nothing was quoted: Senpi could not register this quote just now, "
                        "so a yes to it could not start it. Do not show it to the user. Quote it again in a minute; "
                        "running simulations and live strategies are not affected.")

RUNTIME_YAML = """name: my-moose-main
strategy:
  wallet: "${W_MAIN}"
  default_leverage: 3
scanners:
  - name: signals
    type: external_scanner
    path: ./scanners
    entrypoint: scan.py
    inputs:
      minScore: 5
exit:
  dsl_preset: let_winners_run
"""


def _answer(kind, payload=None, message=None):
    return {"kind": kind, "payload": payload, "message": message, "code": None, "rc": 0, "stderr": "",
            "argv": [], "elapsed": 0.1, "transport": None}


class _Box(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.root = Path(tmp)
        old = os.environ.get("SENPI_STRATEGIES_DIR")
        os.environ["SENPI_STRATEGIES_DIR"] = tmp
        self.addCleanup(lambda: os.environ.__setitem__("SENPI_STRATEGIES_DIR", old) if old is not None
                        else os.environ.pop("SENPI_STRATEGIES_DIR", None))
        self.pkg = self.root / "my-moose"
        self.pkg.mkdir()
        (self.pkg / "strategy.yaml").write_text("id: my-moose\nversion: \"1.0.0\"\n")
        (self.pkg / "runtime.yaml").write_text(RUNTIME_YAML)
        (self.pkg / "scanners").mkdir(exist_ok=True)
        (self.pkg / "scanners" / "scan.py").write_text("")
        self.calls = []
        self.refuse_start = None
        self.refuse_quote = None
        self.held = set()
        self.status_answer = None
        orig_gw, orig_sleep = _cli.gateway_call, deploy._sleep
        self.addCleanup(lambda: setattr(_cli, "gateway_call", orig_gw))
        self.addCleanup(lambda: setattr(deploy, "_sleep", orig_sleep))
        deploy._sleep = lambda s: None

        def _gateway(method, params=None, rpc_timeout_ms=None, timeout_s=None):
            params = json.loads(json.dumps(params or {}))
            self.calls.append((method, params))
            if method == HEALTH:
                return _answer("ok", {"deploy": {"capabilities": CAPABILITIES}})
            if method == BATCH and params.get("dryRun"):
                if self.refuse_quote:
                    return _answer("refused", None, self.refuse_quote)
                rows = [{"label": v["label"], "status": "would_start", "budgetUsd": params["budgetUsd"],
                         "creditsPerHour": 10} for v in params["variants"]]
                return _answer("ok", {"requestId": params["requestId"], "dryRun": True, "rows": rows,
                                      "creditsPerHourAfter": 10 * len(rows)})
            if method == BATCH:
                refuse = self.refuse_start(params) if callable(self.refuse_start) else self.refuse_start
                if isinstance(refuse, dict):
                    return refuse
                if refuse:
                    return _answer("refused", None, refuse)
                self.held.add(params["requestId"])
                return _answer("ok", {"requestId": params["requestId"], "dryRun": False, "rows": [
                    {"label": v["label"], "status": "started", "phase": "queued"} for v in params["variants"]]})
            if method == "senpi.simulations.batchStatus":
                if self.status_answer is not None:
                    return self.status_answer
                if params["requestId"] not in self.held:
                    return {**_answer("refused", None, f"[NOT_FOUND] no batch was started on this box with "
                                                       f"requestId {params['requestId']}."), "code": "NOT_FOUND"}
                return _answer("ok", {"requestId": params["requestId"], "rows": [
                    {"label": "as-designed", "status": "started", "phase": "live", "simulationId": "simulation-1"}]})
            return _answer("error", None, f"{method} is not served here")
        _cli.gateway_call = _gateway

    def _main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                deploy._main(["deploy.py", *argv])
                code = 0
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), " ".join(err.getvalue().split())

    def _starts(self):
        return [p for m, p in self.calls if m == BATCH and not p.get("dryRun")]

    def _plan_then_start(self, *plan_extra):
        code, _out, err = self._main("plan", str(self.pkg), *plan_extra)
        self.assertEqual(code, 0, err)
        return self._main("start-plan", str(self.pkg), "--user-said-yes")

    def _call(self, **params):
        body = {"requestId": "r-1", "parentId": "simulation-1", "budgetUsd": 1000, "dryRun": False,
                "userSaidYes": True, "variants": [{"label": "lev3", "settings": {"leverage": 3}}], **params}
        return self._main("call", BATCH, "--params", json.dumps(body))


class TheRuntimeHoldsTheYes(_Box):
    def test_a_start_right_after_its_plan_goes_to_the_runtime(self):
        code, _out, err = self._plan_then_start()
        self.assertEqual(code, 0, err)
        [quote] = [p for m, p in self.calls if m == BATCH and p.get("dryRun")]
        [start] = self._starts()
        self.assertEqual({k: v for k, v in start.items() if k not in ("requestId", "dryRun", "userSaidYes")},
                         {k: v for k, v in quote.items() if k not in ("requestId", "dryRun")})

    def test_a_second_start_of_one_plan_reads_the_batch_it_started_and_sends_nothing(self):
        code, _out, err = self._plan_then_start()
        self.assertEqual(code, 0, err)
        first = self._starts()[0]["requestId"]
        code, out, err = self._main("start-plan", str(self.pkg), "--user-said-yes")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._starts()), 1)
        self.assertIn(f"The plan started earlier as request {first}.", out)

    def test_a_spent_quote_with_no_batch_on_record_reads_the_simulations(self):
        self.refuse_start = SPENT
        code, _out, err = self._plan_then_start()
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("Next: Their yes already started this batch: read what it started with "
                      "`strategy_list {simulation: true}` and report it; never ask the user again for this batch.", err)

    def test_a_package_edited_after_its_quote_is_sent_and_the_runtime_refusal_asks_for_a_new_plan(self):
        code, _out, err = self._main("plan", str(self.pkg))
        self.assertEqual(code, 0, err)
        (self.pkg / "runtime.yaml").write_text(RUNTIME_YAML.replace("default_leverage: 3", "default_leverage: 40"))
        (self.pkg / "scanners").mkdir(exist_ok=True)
        (self.pkg / "scanners" / "scan.py").write_text("")
        self.refuse_start = SOURCE_CHANGED
        code, _out, err = self._main("start-plan", str(self.pkg), "--user-said-yes")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertEqual(len(self._starts()), 1)
        self.assertIn("[E_QUOTE_SOURCE_CHANGED]", err)
        self.assertIn(f"Next: Run `deploy.py plan {self.pkg}` again", err)
        self.assertIn("say what changed", err)

    def test_a_quote_not_answered_yet_is_not_quoted_again(self):
        self.refuse_start = NOT_ANSWERED
        code, _out, err = self._plan_then_start()
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_QUOTE_NOT_ANSWERED]", err)
        self.assertNotIn("deploy.py plan", err)
        self.assertIn("the plan already shown is the one to answer", err)
        self.assertIn(f"re-run `deploy.py start-plan {self.pkg} --user-said-yes` unchanged", err)

    def test_a_reply_that_could_not_be_confirmed_is_retried_not_asked_again(self):
        self.refuse_start = UNAVAILABLE
        code, _out, err = self._plan_then_start()
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertNotIn("deploy.py plan", err)
        self.assertIn(f"in a minute re-run `deploy.py start-plan {self.pkg} --user-said-yes` unchanged", err)

    def test_a_batch_the_runtime_holds_no_quote_of_is_planned_again(self):
        self.refuse_start = NOT_QUOTED
        code, _out, err = self._plan_then_start("--budget", "500")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn(f"Next: Run `deploy.py plan {self.pkg} --budget 500` again", err)
        self.assertIn("end your turn", err)

    def test_a_quote_senpi_could_not_register_is_quoted_again_not_called_unsimulable(self):
        books = self.root / "two-books"
        books.mkdir()
        (books / "strategy.yaml").write_text("id: two-books\ninstances:\n  - name: long\n    runtime: long/runtime.yaml\n"
                                             "  - name: short\n    runtime: short/runtime.yaml\n")
        for book in ("long", "short"):
            (books / book).mkdir()
            (books / book / "runtime.yaml").write_text(RUNTIME_YAML)
            (books / book / "scanners").mkdir(exist_ok=True)
            (books / book / "scanners" / "scan.py").write_text("")
        self.refuse_quote = QUOTE_NOT_REGISTERED
        code, out, err = self._main("plan", str(books))
        self.assertEqual(code, deploy.EXIT_INTERNAL)
        self.assertEqual(out, "")
        self.assertIn("[E_YES_CHECK_UNAVAILABLE]", err)
        self.assertNotIn("cannot be simulated", err)
        self.assertIn(f"in a minute run `deploy.py plan {books}` again", err)
        self.assertEqual(self._starts(), [])

    def test_a_start_through_call_right_after_its_dry_run_goes_to_the_runtime(self):
        code, _out, err = self._call(requestId="q-1", dryRun=True)
        self.assertEqual(code, 0, err)
        code, _out, err = self._call()
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._starts()), 1)

    def test_a_start_through_call_relays_the_next_step(self):
        self.refuse_start = NOT_ANSWERED
        code, _out, err = self._call()
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_QUOTE_NOT_ANSWERED]", err)
        self.assertIn("send the same call again unchanged", err)
        self.assertNotIn('"dryRun": true', err)


PLAN_REFUSED = ("[E_SIM_NOT_IN_PLAN] Nothing was started: simulations are not part of the user's plan.")


class _OneReply(_Box):
    def setUp(self):
        super().setUp()
        old = os.environ.get(deploy.CHAT_RUN_ENV)
        self.addCleanup(lambda: os.environ.__setitem__(deploy.CHAT_RUN_ENV, old) if old is not None
                        else os.environ.pop(deploy.CHAT_RUN_ENV, None))
        os.environ[deploy.CHAT_RUN_ENV] = "run-1"


class OneReplyTriesAStartThreeTimes(_OneReply):

    def test_the_third_refused_start_says_stop_and_a_fourth_is_not_sent(self):
        self.refuse_start = NOT_QUOTED
        for _ in range(2):
            code, _out, err = self._plan_then_start()
            self.assertEqual(code, deploy.EXIT_CODES["refused"])
            self.assertIn(f"Run `deploy.py plan {self.pkg}` again", err)
        code, _out, err = self._plan_then_start()
        self.assertIn("[E_START_NOT_QUOTED]", err)
        self.assertIn("That was try 3 of 3 in this reply", err)
        self.assertNotIn(f"Run `deploy.py plan {self.pkg}` again", err)
        code, _out, err = self._plan_then_start()
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_START_TRIES_SPENT] Nothing was sent", err)
        self.assertEqual(len(self._starts()), 3)
        code, _out, err = self._call()
        self.assertIn("[E_START_TRIES_SPENT]", err)
        self.assertEqual(len(self._starts()), 3)

    def test_the_next_reply_gets_its_own_tries(self):
        self.refuse_start = UNAVAILABLE
        for _ in range(3):
            self._plan_then_start()
        os.environ[deploy.CHAT_RUN_ENV] = "run-2"
        self.refuse_start = None
        code, _out, err = self._plan_then_start()
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._starts()), 4)

    def test_a_plan_refusal_is_not_quoted_or_started_again(self):
        self.refuse_start = PLAN_REFUSED
        code, _out, err = self._plan_then_start()
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("Do not quote it or start it again", err)
        self.assertNotIn("deploy.py plan", err.split("Next:")[1])


class AStartNobodyRefusedCountsNoTry(_OneReply):
    def test_a_start_that_goes_through_gives_its_slot_back(self):
        code, _out, err = self._plan_then_start()
        self.assertEqual(code, 0, err)
        self.assertEqual(deploy._start_tries(), [])

    def test_reading_the_tries_writes_no_file(self):
        self.assertEqual(deploy._start_tries(), [])
        self.assertEqual(list(self.root.rglob("retry-state")), [])


class OneReplyTriesASplitPlanThreeTimes(_OneReply):
    """A plan of two batches: every refused batch is a try, counted before the next one is sent."""

    def setUp(self):
        super().setUp()
        for name, value in (("PLAN_MAX_SIMULATIONS", 2), ("_simulations_off", lambda ref: None)):
            self.addCleanup(setattr, deploy, name, getattr(deploy, name))
            setattr(deploy, name, value)

    def _plan_then_start(self):
        return super()._plan_then_start("--design", "d", "--trades", "t", "--variant",
                                        "lev5|default_leverage=5|5x", "--variant", "lev7|default_leverage=7|7x")

    def _starts_of(self, *labels):
        return [p for p in self._starts() if [v["label"] for v in p["variants"]] == list(labels)]

    def test_a_fully_refused_split_plan_sends_three_starts_not_six(self):
        self.refuse_start = NOT_QUOTED
        code, _out, err = self._plan_then_start()
        self.assertEqual(len(self._starts()), 2, err)
        code, _out, err = self._plan_then_start()
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertEqual(len(self._starts()), 3)
        self.assertIn("That was try 3 of 3 in this reply", err)
        self.assertIn("Batch 2 of 2 (lev7) was not sent", err)
        code, _out, err = self._plan_then_start()
        self.assertIn("[E_START_TRIES_SPENT] Nothing was sent", err)
        self.assertEqual(len(self._starts()), 3)

    def test_a_split_plan_with_one_batch_started_counts_the_refused_one(self):
        self.refuse_start = lambda params: NOT_QUOTED if params["variants"][0]["label"] == "lev7" else None
        for _ in range(2):
            code, _out, err = self._main("start-plan", str(self.pkg), "--user-said-yes") if self._starts() \
                else self._plan_then_start()
            self.assertIn("re-run this same `deploy.py start-plan", err)
        code, _out, err = self._main("start-plan", str(self.pkg), "--user-said-yes")
        self.assertIn("That was try 3 of 3 in this reply", err)
        self.assertNotIn("re-run this same `deploy.py start-plan", err)
        self._main("start-plan", str(self.pkg), "--user-said-yes")
        self.assertEqual(len(self._starts_of("lev7")), 3)
        [first] = {p["requestId"] for p in self._starts_of("as-designed", "lev5")}
        self.assertIn(first, json.loads(deploy._plan_record_path(str(self.pkg)).read_text())["startedBatches"])


class TheTriesCountIsNotAPlan(_OneReply):
    def test_a_package_named_start_tries_keeps_its_plan_through_a_refusal(self):
        other = self.root / "start-tries"
        shutil.copytree(self.pkg, other)
        code, _out, err = self._main("plan", str(other))
        self.assertEqual(code, 0, err)
        self.refuse_start = NOT_QUOTED
        self._plan_then_start()
        self.refuse_start = None
        code, _out, err = self._main("start-plan", str(other), "--user-said-yes")
        self.assertEqual(code, 0, err)
        self.assertNotIn("E_NO_PLAN", err)

    def test_quoting_a_package_named_start_tries_does_not_reset_the_tries(self):
        self.refuse_start = NOT_QUOTED
        for _ in range(3):
            self._plan_then_start()
        other = self.root / "start-tries"
        shutil.copytree(self.pkg, other)
        self._main("plan", str(other))
        code, _out, err = self._main("start-plan", str(self.pkg), "--user-said-yes")
        self.assertIn("[E_START_TRIES_SPENT]", err)


class ARuntimeWithNoReplyId(_Box):
    """Without SENPI_CHAT_RUN the tries are the chat's over START_TRIES_WINDOW_S: a later message does not
    reset them, so the refusal names when they do."""

    def setUp(self):
        super().setUp()
        for env, value in ((deploy.CHAT_RUN_ENV, None), (_cli.CHAT_SESSION_ENV, "agent:main:chat-1")):
            old = os.environ.get(env)
            self.addCleanup(lambda e=env, o=old: os.environ.__setitem__(e, o) if o is not None
                            else os.environ.pop(e, None))
            os.environ.pop(env, None) if value is None else os.environ.__setitem__(env, value)

    def test_the_stop_names_when_a_start_can_be_tried_again(self):
        self.refuse_start = UNAVAILABLE
        code, _out, err = self._plan_then_start()
        for _ in range(2):
            code, _out, err = self._main("start-plan", str(self.pkg), "--user-said-yes")
        self.assertIn("That was try 3 of 3", err)
        self.assertNotIn("in a later message", err)
        self.assertRegex(err, r"after \d\d:\d\d UTC")
        code, _out, err = self._main("start-plan", str(self.pkg), "--user-said-yes")
        self.assertIn("[E_START_TRIES_SPENT]", err)
        self.assertNotIn("in a later message", err)
        self.assertRegex(err, r"after \d\d:\d\d UTC")


class ConcurrentStartsTakeDistinctSlots(_OneReply):
    def test_eight_starts_at_once_get_three_slots(self):
        import multiprocessing
        ctx = multiprocessing.get_context("fork")
        go = ctx.Barrier(8)

        def take():
            go.wait()
            os._exit(0 if deploy._take_start_try()[0] is not None else 1)
        procs = [ctx.Process(target=take) for _ in range(8)]
        for p in procs:
            p.start()
        for p in procs:
            p.join(30)
        self.assertEqual(sum(p.exitcode == 0 for p in procs), deploy.START_TRIES)
        self.assertEqual(len(deploy._start_tries()), deploy.START_TRIES)


class ASpentQuoteAtTheCapIsStillRead(_OneReply):
    def test_the_third_try_answered_spent_reads_what_it_started(self):
        self.refuse_start = NOT_QUOTED
        for _ in range(2):
            self._plan_then_start()
        self.refuse_start = SPENT
        code, _out, err = self._plan_then_start()
        self.assertIn("[E_QUOTE_SPENT]", err)
        nxt = err.split("Next:")[1]
        self.assertIn("read what it started with `strategy_list {simulation: true}` and report it", nxt)
        self.assertNotIn("no simulation was started", nxt)
        self.assertNotIn("deploy.py plan", nxt)


class _ThreeBatches(_OneReply):
    """A plan of five rows in batches of two: (as-designed, lev5), (lev7, lev9), (lev11)."""

    def setUp(self):
        super().setUp()
        for name, value in (("PLAN_MAX_SIMULATIONS", 2), ("_simulations_off", lambda ref: None)):
            self.addCleanup(setattr, deploy, name, getattr(deploy, name))
            setattr(deploy, name, value)

    def _plan(self):
        code, _out, err = self._main("plan", str(self.pkg), "--design", "d", "--trades", "t",
                                     *[x for n in (5, 7, 9, 11) for x in ("--variant",
                                                                          f"lev{n}|default_leverage={n}|{n}x")])
        self.assertEqual(code, 0, err)

    def _start(self):
        return self._main("start-plan", str(self.pkg), "--user-said-yes")

    def _rid(self, first_label):
        return next(p["requestId"] for p in self._starts() if p["variants"][0]["label"] == first_label)

    def _refused_calls(self, n):
        refuse, self.refuse_start = self.refuse_start, NOT_QUOTED
        for i in range(n):
            self._call(requestId=f"c-{i}")
        self.refuse_start = refuse


class ACappedRetryKeepsEveryStartedBatch(_ThreeBatches):
    def test_a_retry_that_reaches_the_cap_keeps_the_batch_it_did_not_send(self):
        self._plan()
        self.refuse_start = lambda p: NOT_QUOTED if p["variants"][0]["label"] == "lev7" else None
        self._start()
        last = self._rid("lev11")
        self._refused_calls(1)
        code, out, err = self._start()
        self.assertEqual([p["requestId"] for p in self._starts()].count(last), 1)
        self.assertIn(f"Batch 3 of 3 (lev11), request {last}, started earlier:", out)
        rec = json.loads(deploy._plan_record_path(str(self.pkg)).read_text())
        self.assertIn(last, rec["startedBatches"])
        code, out, err = self._main("runtime", str(self.pkg), "--simulation", "--dry-run")
        self.assertEqual(code, 0, err)
        self.assertIn(last, out)

    def test_a_rerun_at_the_cap_still_reads_the_batch_that_started(self):
        self._plan()
        self.refuse_start = lambda p: NOT_QUOTED if p["variants"][0]["label"] != "as-designed" else None
        self._start()
        first = self._rid("as-designed")
        self._refused_calls(1)
        n = len(self._starts())
        code, out, err = self._start()
        self.assertEqual(len(self._starts()), n)
        self.assertIn(f"Batch 1 of 3 (as-designed, lev5), request {first}, started earlier:", out)
        self.assertIn("Batch 2 of 3 (lev7, lev9) was not sent", err)
        self.assertEqual(code, deploy.EXIT_CODES["refused"], err)


class OverlappingStartsShareNoSlot(_ThreeBatches):
    def test_a_start_sent_while_another_holds_the_last_slot_is_not_sent(self):
        self._refused_calls(2)
        self._plan()
        inner = []

        def refuse(params):
            if not inner:
                inner.append(None)
                inner[0] = self._call(requestId="overlap")
            return NOT_QUOTED
        self.refuse_start = refuse
        self._start()
        self.assertNotIn("overlap", [p["requestId"] for p in self._starts()])
        self.assertIn("[E_START_TRIES_SPENT]", inner[0][2])

    def test_a_refusal_recorded_by_another_command_after_the_gate_is_never_a_silent_exit(self):
        self._plan()
        orig, raced = deploy._start_tries, []

        def racing(change=None):
            out = orig(change)
            if change is None and not raced:
                raced.append(1)
                orig(lambda mine: mine.extend([deploy.time.time()] * deploy.START_TRIES))
            return out
        self.addCleanup(setattr, deploy, "_start_tries", orig)
        deploy._start_tries = racing
        code, _out, err = self._start()
        if not self._starts():
            self.assertEqual(code, deploy.EXIT_CODES["refused"], err)
            self.assertIn("Next:", err)


class AnUnconfirmedBatchAtTheCapIsStillRead(_ThreeBatches):
    def test_the_stop_names_the_read_of_a_batch_that_timed_out(self):
        self._refused_calls(2)
        self._plan()
        self.refuse_start = lambda p: {"as-designed": _answer("timeout", None, "no answer in 120s"),
                                       "lev7": NOT_QUOTED}.get(p["variants"][0]["label"])
        code, _out, err = self._start()
        nxt = err.split("Next:")[-1]
        self.assertIn(f"`deploy.py batch-wait {self._rid('as-designed')}`", nxt)
        self.assertIn("Batch 3 of 3 (lev11) was not sent", err)
        self.assertIn("may still be starting", nxt)


class ASpentQuoteInASplitPlanIsReadFirst(_ThreeBatches):
    def test_a_spent_batch_after_another_refusal_is_read(self):
        self._refused_calls(1)
        self._plan()
        self.refuse_start = lambda p: {"as-designed": NOT_QUOTED, "lev7": SPENT,
                                       "lev11": NOT_QUOTED}.get(p["variants"][0]["label"])
        code, _out, err = self._start()
        self.assertIn("Their yes already started this batch", err.split("Next:")[-1])

    def test_below_the_cap_too(self):
        self._plan()
        self.refuse_start = lambda p: {"as-designed": NOT_QUOTED, "lev7": SPENT}.get(p["variants"][0]["label"])
        code, _out, err = self._start()
        self.assertIn("Their yes already started this batch", err.split("Next:")[-1])


class TheStopSaysWhatATryCosts(_OneReply):
    def test_the_stop_does_not_say_a_refused_start_spends_credits(self):
        self.refuse_start = NOT_QUOTED
        for _ in range(3):
            code, _out, err = self._plan_then_start()
        self.assertIn("That was try 3 of 3", err)
        self.assertNotIn("spends the user's credits", err)


class ManyRecordedTriesNameTheRightTime(ARuntimeWithNoReplyId):
    def test_the_time_is_when_fewer_than_three_are_left(self):
        import time as _time
        now = _time.time()
        at = [now - 1500, now - 1400, now - 1300, now - 1200, now - 1100]
        path = deploy._start_tries_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({deploy._start_tries_key(): at}))
        self._main("plan", str(self.pkg))
        code, _out, err = self._main("start-plan", str(self.pkg), "--user-said-yes")
        self.assertIn("[E_START_TRIES_SPENT]", err)
        want = _time.strftime("%H:%M", _time.gmtime(at[2] + deploy.START_TRIES_WINDOW_S + 60))
        self.assertIn(f"after {want} UTC", err)


class ARetryKeepsABatchTheRuntimeRefused(_ThreeBatches):
    def test_a_batch_refused_on_retry_stays_on_record(self):
        self._plan()
        self.refuse_start = lambda p: (_answer("timeout", None, "no answer in 40s")
                                       if p["variants"][0]["label"] == "as-designed" else None)
        self._start()
        first, second, third = self._rid("as-designed"), self._rid("lev7"), self._rid("lev11")
        self.refuse_start = lambda p: NOT_QUOTED if p["requestId"] == first else None
        self._start()
        rec = json.loads(deploy._plan_record_path(str(self.pkg)).read_text())
        self.assertEqual(rec["startedBatches"], [first, second, third])

    def test_a_spent_batch_on_retry_stays_on_record(self):
        self._plan()
        self._start()
        first = self._rid("as-designed")
        self.refuse_start = lambda p: SPENT if p["requestId"] == first else None
        self._start()
        rec = json.loads(deploy._plan_record_path(str(self.pkg)).read_text())
        self.assertIn(first, rec["startedBatches"])


class AResumeGoesPastARefusedSibling(_ThreeBatches):
    def test_the_batches_after_a_refused_one_are_restarted(self):
        CAPABILITIES["simulationBatchResume"] = True
        self.addCleanup(CAPABILITIES.pop, "simulationBatchResume", None)
        self._plan()
        self._start()
        rids = [self._rid(x) for x in ("as-designed", "lev7", "lev11")]
        self.calls.clear()
        self.refuse_start = lambda p: (NOT_QUOTED if p["requestId"] == rids[0]
                                       else _answer("ok", {"restarted": []}))
        code, _out, err = self._main("runtime", str(self.pkg), "--simulation")
        self.assertEqual([p["requestId"] for p in self._starts()], rids)
        self.assertEqual(code, deploy.EXIT_CODES["refused"], err)


class AWithheldBatchIsNeverASilentSuccess(_ThreeBatches):
    def test_a_batch_held_back_by_the_cap_after_one_started_exits_nonzero_with_next(self):
        self._refused_calls(2)
        self._plan()
        orig = deploy._end_start_try

        def end(slot, refused):
            orig(slot, refused)
            deploy._start_tries(lambda mine: mine.append(deploy.time.time()))
        self.addCleanup(setattr, deploy, "_end_start_try", orig)
        deploy._end_start_try = end
        code, _out, err = self._start()
        self.assertEqual([p["variants"][0]["label"] for p in self._starts() if p["requestId"].startswith("plan-")],
                         ["as-designed"])
        self.assertIn("Batch 2 of 3 (lev7, lev9) was not sent", err)
        self.assertEqual(code, deploy.EXIT_CODES["refused"], err)
        nxt = err.split("Next:")[-1]
        self.assertIn(f"`deploy.py start-plan {shlex.quote(str(self.pkg))} --user-said-yes`", nxt)
        self.assertIn("in a later message", nxt)


class _Later:
    """The time module, `shift` seconds ahead."""

    def __init__(self, real):
        self.real, self.shift = real, 0

    def __getattr__(self, name):
        return getattr(self.real, name)

    def time(self):
        return self.real.time() + self.shift


class AnAbandonedSlotIsFreedSoon(ARuntimeWithNoReplyId):
    def setUp(self):
        super().setUp()
        self.clock = _Later(deploy.time)
        self.addCleanup(setattr, deploy, "time", deploy.time)
        deploy.time = self.clock

    def test_a_slot_whose_command_died_before_it_answered_stops_counting(self):
        self._refused_calls = _ThreeBatches._refused_calls.__get__(self)
        self._refused_calls(2)
        slot, _tries = deploy._take_start_try()
        self.assertIsNotNone(slot)
        code, _out, err = self._call(requestId="blocked")
        self.assertIn("[E_START_TRIES_SPENT]", err)
        self.clock.shift = deploy.START_WALL_S * 3
        code, _out, err = self._call(requestId="after")
        self.assertEqual(code, 0, err)
        self.refuse_start = NOT_QUOTED
        code, _out, err = self._call(requestId="refused-after")
        self.assertIn("That was try 3 of 3", err)


class HeldSlotsAreNotCalledRefusals(_OneReply):
    def test_starts_still_being_sent_are_not_reported_as_refused(self):
        for _ in range(deploy.START_TRIES):
            self.assertIsNotNone(deploy._take_start_try()[0])
        code, _out, err = self._call()
        self.assertEqual(code, deploy.EXIT_CODES["refused"], err)
        self.assertIn("[E_START_TRIES_SPENT] Nothing was sent", err)
        self.assertIn("3 other starts of this reply are being sent right now", err)
        self.assertNotIn("the last refusal", err)
        self.assertEqual(self._starts(), [])


BATCH_NOT_SAVED = ("[E_BATCH_NOT_SAVED] the batch record could not be written (EACCES). Nothing was restarted; "
                   "try again.")


class TheRecordFollowsTheRuntime(_ThreeBatches):
    """The plan record keeps a request id while the runtime holds that batch, and a re-run only reads it."""

    def _record(self):
        return json.loads(deploy._plan_record_path(str(self.pkg)).read_text()).get("startedBatches", [])

    def test_a_held_batch_is_kept_when_any_send_of_it_would_be_refused(self):
        self._plan()
        self._start()
        first = self._rid("as-designed")
        self.refuse_start = BATCH_NOT_SAVED
        self._start()
        self.assertIn(first, self._record())
        code, out, err = self._main("runtime", str(self.pkg), "--simulation", "--dry-run")
        self.assertEqual(code, 0, err)
        self.assertIn(first, out)

    def test_a_rerun_after_a_withheld_batch_sends_only_the_rest(self):
        self._plan()
        self.refuse_start = lambda p: NOT_QUOTED if p["variants"][0]["label"] == "lev7" else None
        self._start()
        sent = [p["requestId"] for p in self._starts()]
        self.refuse_start = None
        code, _out, err = self._start()
        self.assertEqual(code, 0, err)
        again = [p["requestId"] for p in self._starts()][len(sent):]
        self.assertEqual(again, [self._rid("lev7")])

    def test_an_id_read_as_not_found_is_sent_again_and_stays_on_record_when_refused(self):
        self._plan()
        self.refuse_start = lambda p: (_answer("timeout", None, "no answer in 40s")
                                       if p["variants"][0]["label"] == "lev7" else None)
        self._start()
        lost = self._rid("lev7")
        self.assertIn(lost, self._record())
        self.refuse_start = NOT_QUOTED
        self._start()
        self.assertIn(lost, self._record())
        self.assertEqual(len([p for p in self._starts() if p["requestId"] == lost]), 2)
        code, out, err = self._main("runtime", str(self.pkg), "--simulation", "--dry-run")
        self.assertEqual(code, 0, err)
        self.assertIn(lost, out)

    def test_an_unreadable_batch_is_kept_and_not_sent_again(self):
        self._plan()
        self._start()
        n = len(self._starts())
        self.status_answer = _answer("transport", None, "gateway closed")
        code, _out, err = self._start()
        self.assertEqual(len(self._starts()), n)
        self.assertEqual(len(self._record()), 3)
        self.assertNotEqual(code, 0)
        self.assertIn(f"`deploy.py batch-wait {self._rid('as-designed')}`", err)

    def test_each_batch_is_on_record_before_the_next_is_sent(self):
        self._plan()

        def killed_at_lev7(p):
            if p["variants"][0]["label"] == "lev7":
                raise KeyboardInterrupt
        self.refuse_start = killed_at_lev7
        with self.assertRaises(KeyboardInterrupt):
            self._start()
        self.assertEqual(self._record(), [self._rid("as-designed")])

    def test_overlapping_starts_keep_each_others_ids(self):
        self._plan()
        rec = deploy._plan_record(str(self.pkg))
        deploy._note_started(str(self.pkg), rec, ["a-1"])
        deploy._note_started(str(self.pkg), rec, ["b-1"])
        self.assertEqual(self._record(), ["a-1", "b-1"])

    def test_a_held_batch_retry_keeps_a_newer_plan_and_still_records_its_stop(self):
        self._plan()
        old = deploy._plan_record(str(self.pkg))
        code, _out, err = self._main("plan", str(self.pkg), "--design", "d", "--trades", "t", "--new-request",
                                     *[x for n in (6, 8) for x in ("--variant",
                                                                    f"lev{n}|default_leverage={n}|{n}x")])
        self.assertEqual(code, 0, err)
        newer = deploy._plan_record(str(self.pkg))
        rows = [{"label": "lev5", "settings": {"strategy.default_leverage": 5}}]
        stop = {"rep": {"id": "sim-replaced"}, "requests": ["a-1"]}
        deploy._note_started(str(self.pkg), old, ["a-1"], {"a-1": rows}, [stop])
        self.assertEqual(deploy._plan_record(str(self.pkg)), newer)
        started = [json.loads(p.read_text()) for p in
                   deploy._batch_records_dir().glob(f"{deploy.BATCH_RECORD_PREFIX}*.json")]
        self.assertIn(stop, [s for r in started if "a-1" in r["batches"] for s in r["stops"]])

    def test_two_starts_writing_at_once_keep_both_ids(self):
        import threading
        import types
        self._plan()
        rec = deploy._plan_record(str(self.pkg))
        real = deploy.json

        def slow_loads(s):
            out = real.loads(s)
            deploy.time.sleep(0.05)
            return out
        deploy.json = types.SimpleNamespace(loads=slow_loads, dumps=real.dumps)
        self.addCleanup(setattr, deploy, "json", real)
        threads = [threading.Thread(target=deploy._note_started, args=(str(self.pkg), rec, [rid]))
                   for rid in ("a-1", "b-1")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(self._record()), ["a-1", "b-1"])

    def test_a_spent_batch_is_read_by_its_own_rows_never_a_sibling(self):
        self._plan()
        self.refuse_start = lambda p: NOT_QUOTED if p["variants"][0]["label"] == "lev7" else None
        self._start()
        self.refuse_start = lambda p: SPENT if p["variants"][0]["label"] == "lev7" else None
        code, _out, err = self._start()
        nxt = err.split("Next:")[-1]
        self.assertIn("Their yes already started this batch", nxt)
        for sibling in (self._rid("as-designed"), self._rid("lev11")):
            self.assertNotIn(f"batch-wait {sibling}", nxt.split("Their yes")[1])

    def test_a_spent_batch_names_the_batch_of_the_same_rows_that_started(self):
        code, _out, err = self._call(requestId="c-same", parentId=None, packageDir=str(self.pkg),
                                     variants=[{"label": "lev7", "settings": {"strategy.default_leverage": 7}},
                                               {"label": "lev9", "settings": {"strategy.default_leverage": 9}}])
        self._plan()
        self.refuse_start = lambda p: SPENT if p["variants"][0]["label"] == "lev7" else None
        code, _out, err = self._start()
        self.assertIn("read what it started with `deploy.py batch-wait c-same`", err)


class AKilledResumeStopsThere(_ThreeBatches):
    def test_a_sigkilled_restart_is_the_out_of_memory_stop_and_sends_no_more(self):
        CAPABILITIES["simulationBatchResume"] = True
        self.addCleanup(CAPABILITIES.pop, "simulationBatchResume", None)
        self._plan()
        self._start()
        self.calls.clear()
        self.refuse_start = {**_answer("transport", None, "killed"), "rc": -9}
        code, _out, err = self._main("runtime", str(self.pkg), "--simulation")
        self.assertEqual(code, _cli.EXIT_OOM, err)
        self.assertEqual(len(self._starts()), 1)


class AContinuationQuotesItsPackage(AWithheldBatchIsNeverASilentSuccess):
    def setUp(self):
        super().setUp()
        spaced = self.root / "my folder" / "my-moose"
        shutil.copytree(self.pkg, spaced)
        self.pkg = spaced


class AHeldSlotFreesBeforeTheWindow(ARuntimeWithNoReplyId):
    def test_the_time_counts_a_slot_being_sent_by_its_lease(self):
        import time as _time
        now = _time.time()
        tries = [{"sending": now - 10}, now - 1500, now - 1400]
        path = deploy._start_tries_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({deploy._start_tries_key(): tries}))
        self._main("plan", str(self.pkg))
        code, _out, err = self._main("start-plan", str(self.pkg), "--user-said-yes")
        self.assertIn("[E_START_TRIES_SPENT]", err)
        want = _time.strftime("%H:%M", _time.gmtime(now - 10 + deploy.START_TRY_LEASE_S + 60))
        self.assertIn(f"after {want} UTC", err)


class NoBoxSideReplyGate(unittest.TestCase):
    SKILL = " ".join((Path(__file__).resolve().parents[1] / "SKILL.md").read_text().split())

    def test_the_skill_names_the_refused_start_next_step(self):
        self.assertIn("a refused start prints its `Next:`: do exactly that", self.SKILL)

    def test_the_skill_version_is_above_the_previous_one(self):
        version = re.search(r'version: "(\d+)\.(\d+)\.(\d+)"', self.SKILL).groups()
        self.assertGreater(tuple(int(p) for p in version), (3, 43, 104))


if __name__ == "__main__":
    unittest.main()
