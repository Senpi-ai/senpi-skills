"""batch-wait's report, which start-plan prints too: over 5 rows, a count line and only the rows not running."""
import argparse
import contextlib
import io
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import deploy  # noqa: E402


def _row(label, phase="live", status="started", detail="", sid=None):
    return {"label": label, "status": status, "phase": phase, "detail": detail,
            **({"simulationId": sid} if sid else {})}


def _wait(rows):
    answer = {"kind": "ok", "payload": {"rows": rows}, "message": None, "rc": 0}
    out = io.StringIO()
    with mock.patch.object(deploy, "_gw", return_value=answer), contextlib.redirect_stdout(out):
        code = deploy.cmd_batch_wait(argparse.Namespace(request_id="rid-1", budget=5, json=False))
    return code, out.getvalue().splitlines()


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
        self.assertEqual(lines[:5], [f"  stop-{n}: live (simulation-{n})" for n in range(5)])

    def test_json_still_carries_every_row(self):
        answer = {"kind": "ok", "payload": {"rows": [_row(f"s{n}", sid=f"simulation-{n}") for n in range(9)]},
                  "message": None, "rc": 0}
        out = io.StringIO()
        with mock.patch.object(deploy, "_gw", return_value=answer), contextlib.redirect_stdout(out):
            deploy.cmd_batch_wait(argparse.Namespace(request_id="rid-1", budget=5, json=True))
        self.assertIn("simulation-8", out.getvalue())


class QuoteHead(unittest.TestCase):
    def test_a_user_named_design_row_is_counted_by_its_name(self):
        text = deploy.render_plan("hawk", "the design", "a few a day",
                                  [{"label": f"stop-{n}", "tests": "t", "settings": {"k": n}} for n in range(6)],
                                  {1000.0: ([10.0] * 7, 70.0)}, design_label="standard")
        self.assertIn("7 versions: 6 variations plus standard, the strategy as it is.", text.splitlines()[0])
        self.assertIn("All 7", text)
