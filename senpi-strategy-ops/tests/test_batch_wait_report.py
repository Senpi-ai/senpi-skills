"""batch-wait's report, which start-plan prints too: over 5 rows, a count line and only the rows not running."""
import argparse
import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import deploy  # noqa: E402


def _row(label, phase="live", status="started", detail="", sid=None):
    return {"label": label, "status": status, "phase": phase, "detail": detail,
            **({"simulationId": sid} if sid else {})}


def _run(rows, json_out=False):
    """batch-wait with one read answering `rows`; its command budget is ended after, as the CLI's exit does.
    A row still starting keeps batch-wait polling, so the read after the first answers that the budget is
    spent, and the report is of `rows`."""
    answer = {"kind": "ok", "payload": {"rows": rows}, "message": None, "rc": 0}
    spent = {"kind": "budget_spent", "payload": None, "message": None, "rc": 0}
    out = io.StringIO()
    try:
        with mock.patch.object(deploy, "_gw", side_effect=[answer, spent]), \
                mock.patch.object(deploy, "_sleep", lambda s: None), contextlib.redirect_stdout(out):
            code = deploy.cmd_batch_wait(argparse.Namespace(request_id="rid-1", budget=5, json=json_out))
    finally:
        deploy.end_command_budget()
    return code, out.getvalue()


def _wait(rows):
    code, out = _run(rows)
    return code, out.splitlines()


class Report(unittest.TestCase):
    def test_over_five_all_running_is_one_count_line_and_the_outcome(self):
        code, lines = _wait([_row(f"stop-{n}", sid=f"simulation-{n}") for n in range(10)])
        self.assertEqual(code, 0)
        self.assertEqual(lines, ["10 of 10 running, 0 did not start, 0 still starting.",
                                 "Every simulation in the batch is running."])

    def test_over_five_lists_only_the_rows_not_running_with_their_detail(self):
        rows = [_row(f"stop-{n}") for n in range(8)]
        rows[3] = _row("stop-3", status="refused", phase=None, detail="the box is full")
        code, lines = _wait(rows)
        self.assertEqual(code, deploy.BATCH_NOT_STARTED)
        self.assertEqual(lines[0], "7 of 8 running, 1 did not start, 0 still starting.")
        self.assertEqual(lines[1], "  stop-3: refused — the box is full")
        self.assertEqual(len(lines), 3)

    def test_five_or_fewer_keep_one_line_per_row(self):
        code, lines = _wait([_row(f"stop-{n}", sid=f"simulation-{n}") for n in range(5)])
        self.assertEqual(code, 0)
        self.assertEqual(lines[:5], [f"  stop-{n}: running (simulation-{n})" for n in range(5)])

    def test_a_started_row_prints_running_never_the_runtime_phase_live(self):
        _code, out = _run([_row("Control", sid="simulation-1", detail="started")])
        self.assertIn("Control: running (simulation-1)", out)
        self.assertNotIn("live", out)

    def test_json_still_carries_every_row(self):
        _code, out = _run([_row(f"s{n}", sid=f"simulation-{n}") for n in range(9)], json_out=True)
        self.assertIn("simulation-8", out)


class RunningNotLive(unittest.TestCase):
    """A simulation runs on virtual money, so the human report calls a started row running: `live` means
    real money. The runtime's row phase is `live` for both, and `--json` keeps it as the runtime sent it."""

    def test_in_a_mixed_batch_only_the_started_rows_read_running(self):
        code, out = _run([_row("as-designed", sid="simulation-1"),
                          _row("lev3", phase="deploying"),
                          _row("lev5", status="failed", phase=None, detail="[E_SCANNER] it crashed")])
        self.assertEqual(code, deploy.BATCH_NOT_STARTED)
        self.assertEqual(out.splitlines()[:3], ["  as-designed: running (simulation-1)",
                                                "  lev3: deploying",
                                                "  lev5: failed — [E_SCANNER] it crashed"])
        self.assertNotRegex(out, r"\blive\b")

    def test_a_row_not_started_prints_its_own_phase_or_status(self):
        rows = [_row("q", phase="queued"), _row("v", phase="validating"), _row("d", phase="deploying"),
                _row("i", status="interrupted", phase=None, detail="the runtime restarted")]
        with mock.patch.object(deploy, "_open_simulations", return_value=[]):
            _code, out = _run(rows)
        self.assertEqual(out.splitlines()[:4], ["  q: queued", "  v: validating", "  d: deploying",
                                                "  i: interrupted — the runtime restarted"])
        self.assertNotIn("running", "\n".join(out.splitlines()[:4]))

    def test_a_detail_that_repeats_the_state_word_is_dropped(self):
        # Rows as the runtime's batchStatus builds them from a job: `overall` live -> detail "running";
        # installed-unobserved -> detail "installed; <next>"; a running job -> "deploying (<phase>)".
        code, out = _run([_row("as-designed", sid="simulation-1", detail="running"),
                          _row("lev3", sid="simulation-2", detail="installed; no tick observed yet"),
                          _row("lev5", phase="deploying", detail="deploying (create)", sid="simulation-3")])
        self.assertEqual(code, deploy.EXIT_PENDING)
        self.assertEqual(out.splitlines()[:3], ["  as-designed: running (simulation-1)",
                                                "  lev3: running (simulation-2) — installed; no tick observed yet",
                                                "  lev5: deploying (simulation-3) — deploying (create)"])

    def test_json_keeps_the_runtimes_live_phase(self):
        code, out = _run([_row("as-designed", sid="simulation-1"), _row("lev3", phase="deploying")], json_out=True)
        doc = json.loads(out)
        self.assertEqual(code, deploy.EXIT_PENDING)
        self.assertEqual([(r["label"], r["phase"]) for r in doc["rows"]], [("as-designed", "live"), ("lev3", "deploying")])
        self.assertNotIn("running", out)


class Waiting(unittest.TestCase):
    """A row the runtime holds until its startsAt is started: batch-wait reports when it starts and does not wait."""

    def _waiting(self, label):
        return _row(label, phase="queued", detail="waits until 2026-12-08T14:30:00.000Z, then validate and deploy") \
            | {"startsAt": "2026-12-08T14:30:00.000Z"}

    def test_a_waiting_row_reports_its_start_time_and_the_batch_counts_as_started(self):
        with mock.patch.object(deploy, "_gw", side_effect=[
                {"kind": "ok", "payload": {"rows": [_row("Control", sid="simulation-1"), self._waiting("copy-2")]},
                 "message": None, "rc": 0}]), mock.patch.object(deploy, "_sleep", lambda s: None), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            try:
                code = deploy.cmd_batch_wait(argparse.Namespace(request_id="rid-1", budget=5, json=False))
            finally:
                deploy.end_command_budget()
        lines = out.getvalue().splitlines()
        self.assertEqual(code, 0)
        self.assertEqual(lines[:2], ["  Control: running (simulation-1)", "  copy-2: waiting, starts at 14:30 UTC"])
        self.assertIn("waits for its start time", lines[2])

    def test_over_five_rows_the_waiting_ones_are_counted_and_listed(self):
        code, lines = _wait([_row(f"r{n}", sid=f"simulation-{n}") for n in range(4)]
                            + [self._waiting("copy-2"), self._waiting("copy-3")])
        self.assertEqual(code, 0)
        self.assertEqual(lines[:3], ["4 of 6 running, 0 did not start, 0 still starting, 2 waiting for their start "
                                     "time.", "  copy-2: waiting, starts at 14:30 UTC",
                                     "  copy-3: waiting, starts at 14:30 UTC"])


class QuoteHead(unittest.TestCase):
    def test_a_user_named_design_row_is_counted_by_its_name(self):
        text = deploy.render_plan("hawk", "the design", "a few a day",
                                  [{"label": f"stop-{n}", "tests": "t", "settings": {"k": n}} for n in range(6)],
                                  {1000.0: ([10.0] * 7, 70.0)}, design_label="standard")
        self.assertIn("7 versions: 6 variations plus standard, the strategy as it is.", text.splitlines()[0])
        self.assertIn("All 7", text)


class NoRoom(unittest.TestCase):
    UPGRADE = ("[BOX_UPGRADE] This simulation needs more memory than your box has room for. The box holds 960 MB "
               "of scanner reserves and this one needs 64 MB more, which does not fit its 4 GB. Nothing was created.")

    def test_a_row_the_box_had_no_room_for_reads_as_plain_words(self):
        rows = [_row("a", sid="simulation-1"), _row("b", status="BOX_UPGRADE", phase=None, detail=self.UPGRADE)]
        code, out = _run(rows)
        self.assertEqual(code, deploy.BATCH_NOT_STARTED)
        self.assertNotIn("BOX_UPGRADE", out)
        self.assertNotIn("MB", out)
        self.assertIn("  b: did not start — no room on the box (below)", out)
        self.assertIn("Your box has room for 1 of these 2 simulations, not all of them, next to what already runs. "
                      "To make room, stop a running simulation or start fewer at once. Paying accounts get a bigger "
                      "box: top up credits or subscribe at senpi.ai. Those did not start.", out)

    def test_a_row_refused_while_the_box_is_raised_keeps_the_reason_and_the_wait(self):
        raising = ("[BOX_MEMORY] The box holds 960 MB of scanner reserves and this one needs 64 MB more, which does "
                   "not fit its 4 GB. Your box is being raised to 16 GB because you bought credits. That usually "
                   "takes a minute or two; if it still does not fit after 10 minutes, it can take up to an hour. Try "
                   "again in 2 minutes. Nothing was created.")
        _code, out = _run([_row("a", sid="simulation-1"), _row("b", status="BOX_MEMORY", phase=None, detail=raising)])
        self.assertNotIn("MB", out)
        self.assertIn("Your box has room for 1 of these 2 simulations, not all of them, next to what already runs. "
                      "Your box is being raised to 16 GB because you bought credits. That usually takes a minute or "
                      "two; if it still does not fit after 10 minutes, it can take up to an hour. Try again in 2 "
                      "minutes, or start fewer at once. Those did not start.", out)
