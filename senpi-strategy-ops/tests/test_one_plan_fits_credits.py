#!/usr/bin/env python3
"""One request is one plan, and a plan starts only when the credits cover all of it.

On dev a trader asked for 50 versions of hawk. The agent quoted them as three plans (19, 20, 10), each
replacing the last on record, then planned all 49 again after "go"; the runtime refused that start as a
quote the user had not answered, and the trader said go twice. On the second go, the credits fell while
the batches started: 21 simulations started and billed, 28 were refused.

    python3 -m pytest senpi-strategy-ops/tests/test_one_plan_fits_credits.py
"""
# Copyright 2026 Senpi (https://senpi.ai) — Apache-2.0
import contextlib
import io
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import _cli      # noqa: E402
import deploy    # noqa: E402

BATCH = "senpi.simulations.startBatch"
RUNNING = 310   # credits an hour the trader's 31 simulations already cost


def _answer(kind, payload=None, message=None):
    return {"kind": kind, "payload": payload, "message": message, "code": None, "rc": 0, "stderr": "",
            "argv": [], "elapsed": 0.1, "transport": None}


def _variants(first, last):
    return [x for n in range(first, last + 1) for x in ("--variant", f"v{n}|scanner.inputs.minScore={100 + n}|score {100 + n}")]


class OnePlanFitsTheCredits(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        patches = [mock.patch.dict(os.environ, {"SENPI_STRATEGIES_DIR": tmp, _cli.CHAT_SESSION_ENV: "agent:main:chat-1"}),
                   mock.patch.object(deploy, "_sleep", lambda s: None),
                   mock.patch.object(deploy, "_open_simulations", lambda: []),
                   mock.patch.object(_cli, "gateway_call", self._gateway)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.calls = []

    def _gateway(self, method, params=None, rpc_timeout_ms=None, timeout_s=None):
        params = dict(params or {})
        self.calls.append((method, params))
        if method == BATCH:
            rows = [{"label": v["label"], "status": "would_start" if params.get("dryRun") else "starting",
                     "creditsPerHour": 10} for v in params["variants"]]
            return _answer("ok", {"requestId": params["requestId"], "dryRun": bool(params.get("dryRun")),
                                  "budgetUsd": params["budgetUsd"], "rows": rows,
                                  "creditsPerHourAfter": RUNNING + 10 * len(rows)})
        if method == "senpi.simulations.batchStatus":
            return _answer("ok", {"requestId": params["requestId"], "rows": []})
        if method == deploy.SETTINGS_METHOD:
            return _answer("unknown_method", None, "unknown method")
        if method == "senpi.getHealthStatus":
            return _answer("ok", {"deploy": {"capabilities": {}}})
        raise AssertionError(f"unexpected gateway call {method}")

    def _main(self, *argv, credits=None):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(deploy, "_credits_balance", lambda: credits), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                deploy._main(["deploy.py", *argv])
                code = 0
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def _plan(self, *variants, credits=None, extra=()):
        return self._main("plan", "hawk", "--design", "breakouts", "--trades", "daily", *variants, *extra,
                          credits=credits)

    def _quotes(self):
        return [p for m, p in self.calls if m == BATCH and p.get("dryRun")]

    def _starts(self):
        return [p for m, p in self.calls if m == BATCH and not p.get("dryRun")]

    def _recorded(self):
        return [v["label"] for v in deploy._plan_record("hawk")["variants"]]

    def test_a_request_quoted_in_parts_keeps_its_first_part_and_is_told_one_plan(self):
        code, _out, err = self._plan(*_variants(1, 19))
        self.assertEqual(code, 0, err)
        quoted = len(self._quotes())
        code, out, err = self._plan(*_variants(20, 39))
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertEqual(out, "")
        self.assertIn("[E_ONE_PLAN] Nothing was quoted: a plan of hawk with 19 simulations (v1, v2, v3, v4, v5 and "
                      "14 more)", err)
        self.assertIn("One plan holds every variation: run plan once with all --variant lines, the ones already "
                      "quoted plus the new ones, however many, each replacement with its own --replaces in the same order.",
                      err)
        self.assertEqual(len(self._quotes()), quoted)   # the refusal quotes nothing
        self.assertEqual(self._recorded(), [f"v{n}" for n in range(1, 20)])

    def test_the_whole_request_in_one_plan_replaces_its_part_and_the_first_go_starts_it(self):
        self._plan(*_variants(1, 19))
        self._plan(*_variants(20, 39))
        code, out, err = self._plan(*_variants(1, 49))
        self.assertEqual(code, 0, err)
        self.assertIn("All 49", out)
        self.assertEqual(len(self._recorded()), 49)
        code, _out, err = self._main("start-plan", "hawk", "--user-said-yes")
        self.assertEqual(code, 0, err)
        self.assertEqual([len(s["variants"]) for s in self._starts()], [20, 20, 9])

    def test_the_same_plan_again_after_the_go_is_refused_and_names_start_plan(self):
        self._plan(*_variants(1, 49))
        quoted = len(self._quotes())
        code, out, err = self._plan(*_variants(1, 49))
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertEqual(out, "")
        self.assertIn("[E_PLAN_ON_RECORD] Nothing was quoted: this exact plan is on record.", err)
        self.assertIn("run `deploy.py start-plan hawk --user-said-yes` now. Never quote it again", err)
        self.assertEqual(len(self._quotes()), quoted)

    def test_a_different_request_from_the_user_is_quoted_with_new_request(self):
        self._plan(*_variants(1, 10))
        code, _out, err = self._plan(*_variants(11, 12), extra=("--new-request",))
        self.assertEqual(code, 0, err)
        self.assertEqual(self._recorded(), ["v11", "v12"])

    def test_another_chat_or_a_started_plan_is_not_held(self):
        self._plan(*_variants(1, 10))
        with mock.patch.dict(os.environ, {_cli.CHAT_SESSION_ENV: "agent:main:chat-2"}):
            code, _out, err = self._plan(*_variants(11, 12))
        self.assertEqual(code, 0, err)
        self._main("start-plan", "hawk", "--user-said-yes")
        code, _out, err = self._plan(*_variants(13, 14))
        self.assertEqual(code, 0, err)

    def test_a_quote_the_credits_cover_adds_no_warning(self):
        code, out, err = self._plan(*_variants(1, 49), credits=1120)
        self.assertEqual(code, 0, err)
        self.assertNotIn("won't all start", out)

    def test_the_quote_says_how_many_the_credits_cover(self):
        code, out, err = self._plan(*_variants(1, 49), credits=600)
        self.assertEqual(code, 0, err)
        self.assertIn("These won't all start: your 600 credits cover 29 of these 49 simulations for their first "
                      "hour next to what already runs, and a plan starts all of them or none.", out)
        self.assertIn("or pick 29 of them: then run plan again with only those --variant lines and --new-request",
                      err)

    def test_a_go_the_credits_do_not_cover_starts_nothing(self):
        self._plan(*_variants(1, 49), credits=2000)
        code, _out, err = self._main("start-plan", "hawk", "--user-said-yes", credits=600)
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_CREDITS_SHORT] Nothing was started: your 600 credits cover the first hour of 29 of these "
                      "49 simulations, not all 49, next to what already runs (310 credits an hour). A plan starts "
                      "all of its simulations or none.", err)
        self.assertEqual(self._starts(), [])

    def test_a_go_with_no_credits_for_any_names_only_the_top_up(self):
        self._plan(*_variants(1, 3))
        code, _out, err = self._main("start-plan", "hawk", "--user-said-yes", credits=300)
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("cover the first hour of none of these 3 simulations", err)
        self.assertNotIn("pick", err)
        self.assertEqual(self._starts(), [])

    def test_a_go_the_credits_cover_starts_every_batch(self):
        self._plan(*_variants(1, 49))
        code, _out, err = self._main("start-plan", "hawk", "--user-said-yes", credits=800)
        self.assertEqual(code, 0, err)
        self.assertEqual(sum(len(s["variants"]) for s in self._starts()), 49)

    def test_an_unread_balance_starts_as_before(self):
        self._plan(*_variants(1, 3))
        code, _out, err = self._main("start-plan", "hawk", "--user-said-yes")
        self.assertEqual(code, 0, err)
        self.assertIn("the credits left could not be read", err)
        self.assertEqual(len(self._starts()), 1)


if __name__ == "__main__":
    unittest.main()
