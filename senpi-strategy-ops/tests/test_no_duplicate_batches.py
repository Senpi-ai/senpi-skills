#!/usr/bin/env python3
"""An `interrupted` batch row, real or false, never becomes a duplicate simulation.

- `deploy.py batch-wait` reads the user's open simulations once when a row is `interrupted`: a row whose
  simulation runs prints `running (job record lost)` and counts as running; a failed read changes nothing.
- `plan`, `start-plan` and `call senpi.simulations.startBatch` refuse `[E_BATCH_ALREADY_STARTED]` while a
  batch of the same strategy and variants, started on this box in the last 6 hours, still runs; `--again`
  skips it; an unreadable list of simulations never blocks.

    python3 -m pytest senpi-strategy-ops/tests/test_no_duplicate_batches.py -q
"""
# Copyright 2026 Senpi (https://senpi.ai) — Apache-2.0
import contextlib
import io
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

OPS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(OPS / "scripts"))
sys.path.insert(0, str(OPS / "tests"))

import _cli    # noqa: E402
import deploy  # noqa: E402

START, STATUS = "senpi.simulations.startBatch", "senpi.simulations.batchStatus"
SIM_A, SIM_B = "simulation-aaaaaaaa-1111-4111-8111-111111111111", "simulation-bbbbbbbb-2222-4222-8222-222222222222"


def _gw(kind="ok", payload=None, message=None, rc=0):
    return {"kind": kind, "payload": payload, "message": message, "code": None, "rc": rc, "stderr": "",
            "argv": [], "elapsed": 0.1, "transport": None}


def _row(label, phase="live", detail="", status="started", **kw):
    return {"label": label, "status": status, "phase": phase, "detail": detail, **kw}


def _rows(*rows):
    return _gw(payload={"requestId": "req-1", "rows": list(rows)})


def _open(*ids):
    return [{"strategyId": i, "strategyName": f"hawk-{n}", "status": "ACTIVE"} for n, i in enumerate(ids)]


class _Box(unittest.TestCase):
    def setUp(self):
        self._saved = (_cli.gateway_call, deploy._open_simulations, deploy.time.sleep)
        self.addCleanup(lambda: (setattr(_cli, "gateway_call", self._saved[0]),
                                 setattr(deploy, "_open_simulations", self._saved[1]),
                                 setattr(deploy.time, "sleep", self._saved[2]), deploy.end_command_budget()))
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        old = os.environ.get("SENPI_STRATEGIES_DIR")
        os.environ["SENPI_STRATEGIES_DIR"] = tmp
        self.addCleanup(lambda: os.environ.__setitem__("SENPI_STRATEGIES_DIR", old) if old is not None
                        else os.environ.pop("SENPI_STRATEGIES_DIR", None))
        deploy.time.sleep = lambda s: None
        self.calls, self.open_rows, self.status_answer, self.start_answer = [], [], _rows(), _gw(payload={"ok": True})
        self.reads = 0

        def gateway(method, params=None, rpc_timeout_ms=None, timeout_s=None):
            self.calls.append((method, dict(params or {})))
            return self.status_answer if method == STATUS else self.start_answer
        _cli.gateway_call = gateway

        def open_sims():
            self.reads += 1
            return self.open_rows
        deploy._open_simulations = open_sims

    def _main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                deploy.main(["deploy.py", *argv])
                code = 0
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def _starts(self):
        return [p for m, p in self.calls if m == START]


class BatchWaitRechecksInterruptedRows(_Box):
    def _wait(self, *rows):
        self.status_answer = _rows(*rows)
        return self._main("batch-wait", "req-1")

    def test_an_interrupted_row_whose_simulation_runs_is_running_and_exits_0(self):
        self.open_rows = _open(SIM_A)
        code, out, _err = self._wait(_row("base", simulationId="simulation-zzz"),
                                     _row("lev3", "interrupted", simulationId=SIM_A))
        self.assertEqual(code, 0)
        self.assertIn("lev3: running (job record lost) (" + SIM_A + ")", out)
        self.assertIn("Every simulation in the batch is running.", out)
        self.assertEqual(self.reads, 1)

    def test_one_read_serves_every_interrupted_row(self):
        self.open_rows = _open(SIM_A, SIM_B)
        code, out, _ = self._wait(_row("a", "interrupted", simulationId=SIM_A),
                                  _row("b", "interrupted", status="interrupted", simulationId=SIM_B))
        self.assertEqual((code, self.reads, out.count("running (job record lost)")), (0, 1, 2))

    def _named(self, skill, status="ACTIVE", as_string=False):
        meta = {"skillName": skill}
        self.open_rows = [{"strategyId": "simulation-x", "status": status,
                           "strategyMetadata": json.dumps(meta) if as_string else meta}]

    def _lost(self, **kw):
        self.status_answer = _gw(payload={"requestId": "req-1", "batchId": "batch-17df2e1238274434",
                                          "rows": [_row("a", "live")] * 3 + [_row("lev3", "interrupted", **kw)]})
        return self._main("batch-wait", "req-1")

    def test_a_row_with_no_simulation_id_is_matched_by_its_variant_name(self):
        self._named("hawk-17df2e-4")
        code, out, _ = self._lost()
        self.assertEqual(code, 0)
        self.assertIn("lev3: running (job record lost)", out)

    def test_a_cut_short_prefix_still_matches(self):
        self._named("h-17df2e-4")
        self.assertEqual(self._lost()[0], 0)

    def test_the_same_name_closed_stays_interrupted(self):
        for status in ("CLOSED", "FAILED", "STOPPED"):
            self._named("hawk-17df2e-4", status)
            code, out, _ = self._lost()
            self.assertEqual(code, deploy.BATCH_NOT_STARTED, status)
            self.assertNotIn("job record lost", out)

    def test_another_batch_tag_or_row_number_does_not_match(self):
        for name in ("hawk-aaaaaa-4", "hawk-17df2e-5", "hawk-17df2e-14"):
            self._named(name)
            self.assertEqual(self._lost()[0], deploy.BATCH_NOT_STARTED, name)

    def test_strategy_metadata_as_a_json_string_is_parsed(self):
        self._named("hawk-17df2e-4", as_string=True)
        self.assertEqual(self._lost()[0], 0)

    def test_an_interrupted_row_that_is_not_running_stays_interrupted_with_todays_exit(self):
        self.open_rows = _open(SIM_B)
        code, out, _ = self._wait(_row("base"), _row("lev3", "interrupted", "the runtime restarted",
                                                       simulationId=SIM_A))
        self.assertEqual(code, deploy.BATCH_NOT_STARTED)
        self.assertIn("lev3: interrupted (" + SIM_A + ") — the runtime restarted", out)
        self.assertNotIn("job record lost", out)

    def test_a_failed_read_leaves_the_rows_and_says_the_check_could_not_run(self):
        self.open_rows = None
        code, out, err = self._wait(_row("lev3", "interrupted", "the runtime restarted", simulationId=SIM_A))
        self.assertEqual(code, deploy.BATCH_NOT_STARTED)
        self.assertIn("interrupted", out)
        self.assertNotIn("job record lost", out)
        self.assertIn("could not be read", err)

    def test_no_interrupted_row_means_no_read(self):
        self.open_rows = None
        code, _out, err = self._wait(_row("base"), _row("lev3", "failed", "x"))
        self.assertEqual((self.reads, "could not be read" in err), (0, False))

    def test_json_marks_the_row(self):
        self.open_rows = _open(SIM_A)
        self.status_answer = _rows(_row("lev3", "interrupted", simulationId=SIM_A))
        code, out, _ = self._main("batch-wait", "req-1", "--json")
        doc = json.loads(out)
        self.assertEqual((code, doc["outcome"], doc["rows"][0]["jobRecordLost"]), (0, "started", True))


VARIANTS = [{"label": "lev2", "settings": {"scanner.inputs.maxLeverage": 2}}, {"label": "lev3", "settings": {"scanner.inputs.maxLeverage": 3}}]


class StartedBatchGuard(_Box):
    def _start(self, rid, variants=None, *extra, **over):
        params = {"requestId": rid, "strategy": "hawk", "budgetUsd": 1000, "dryRun": False, "userSaidYes": True,
                  "variants": variants if variants is not None else VARIANTS, **over}
        return self._main("call", START, "--params", json.dumps(params), *extra)

    def _first(self):
        code, _o, err = self._start("first-1")
        self.assertEqual(code, 0, err)
        self.calls.clear()

    def test_the_same_variants_with_one_still_running_are_refused_and_nothing_is_sent(self):
        self._first()
        self.status_answer = _rows(_row("lev2", simulationId=SIM_A), _row("lev3", simulationId=SIM_B))
        self.open_rows = _open(SIM_B)
        code, _out, err = self._start("second-1")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_BATCH_ALREADY_STARTED]", err)
        self.assertIn("first-1", err)
        self.assertNotIn("--request-id", err)
        self.assertEqual(self._starts(), [])

    def test_all_of_them_closed_starts_again_without_again(self):
        self._first()
        self.status_answer = _rows(_row("lev2", simulationId=SIM_A), _row("lev3", simulationId=SIM_B))
        self.open_rows = _open("simulation-someone-else")
        code, _out, err = self._start("second-1")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._starts()), 1)

    def test_different_settings_are_a_different_batch(self):
        self._first()
        self.status_answer = _rows(_row("lev2", simulationId=SIM_A))
        self.open_rows = _open(SIM_A)
        other = [{"label": "lev2", "settings": {"scanner.inputs.maxLeverage": 5}}, VARIANTS[1]]
        code, _o, err = self._start("second-1", other)
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._starts()), 1)

    def _value_written_another_way(self, first, second):
        code, _o, err = self._start("first-1", [{"label": "Stop-7pct", "settings": {"maxLoss": first}}])
        self.assertEqual(code, 0, err)
        self.calls.clear()
        self.status_answer = _rows(_row("Stop-7pct", simulationId=SIM_A))
        self.open_rows = _open(SIM_A)
        return self._start("second-1", [{"label": "stop-7pct", "settings": {"maxLoss": second}}])

    def test_a_value_written_7_0_then_7_is_the_same_version(self):
        code, _out, err = self._value_written_another_way(7.0, 7)
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_BATCH_ALREADY_STARTED]", err)
        self.assertEqual(self._starts(), [])

    def test_a_value_written_7_then_7_0_is_the_same_version(self):
        code, _out, err = self._value_written_another_way(7, 7.0)
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertEqual(self._starts(), [])

    def test_a_record_written_before_values_were_compared_by_value_still_matches(self):
        code, _o, err = self._start("first-1", [{"label": "Stop-7pct", "settings": {"maxLoss": 7}}])
        self.assertEqual(code, 0, err)
        [path] = list((Path(os.environ["SENPI_STRATEGIES_DIR"]) / deploy.PLAN_RECORD_DIR).glob("started-*.json"))
        rec = json.loads(path.read_text())
        old_hash = hashlib.sha256(json.dumps(["stop-7pct", {"maxLoss": 7}], sort_keys=True).encode()).hexdigest()[:16]
        for rows in rec["batches"].values():
            for row in rows:
                row["hash"] = old_hash
        path.write_text(json.dumps(rec))
        self.calls.clear()
        self.status_answer = _rows(_row("Stop-7pct", simulationId=SIM_A))
        self.open_rows = _open(SIM_A)
        for value in (7, 7.0):
            code, _out, err = self._start(f"second-{value}", [{"label": "stop-7pct", "settings": {"maxLoss": value}}])
            self.assertEqual(code, deploy.EXIT_CODES["refused"], (value, err))

    def test_a_different_number_is_still_a_different_version(self):
        code, _out, err = self._value_written_another_way(7, 7.5)
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._starts()), 1)

    def test_true_and_1_are_not_the_same_value(self):
        code, _out, err = self._value_written_another_way(1, True)
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._starts()), 1)

    def test_a_batch_older_than_six_hours_is_not_guarded(self):
        self._first()
        [path] = list((Path(os.environ["SENPI_STRATEGIES_DIR"]) / deploy.PLAN_RECORD_DIR).glob("started-*.json"))
        rec = json.loads(path.read_text())
        rec["at"] = time.time() - 6 * 3600 - 60
        path.write_text(json.dumps(rec))
        self.status_answer = _rows(_row("lev2", simulationId=SIM_A))
        self.open_rows = _open(SIM_A)
        code, _o, err = self._start("second-1")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._starts()), 1)

    def test_again_skips_the_guard(self):
        self._first()
        self.status_answer = _rows(_row("lev2", simulationId=SIM_A))
        self.open_rows = _open(SIM_A)
        code, _o, err = self._start("second-1", None, "--again")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._starts()), 1)

    def test_a_failed_read_does_not_block_and_says_so(self):
        self._first()
        self.open_rows = None
        code, _o, err = self._start("second-1")
        self.assertEqual(code, 0, err)
        self.assertIn("did not run", err)
        self.assertEqual(len(self._starts()), 1)

    def test_a_batch_the_runtime_lost_is_found_by_its_batch_id_and_the_version_name(self):
        self._first()
        self.status_answer = _gw(payload={"requestId": "first-1", "batchId": "batch-17df2e1238274434",
                                          "rows": [_row("lev2", simulationId=SIM_A)]})
        self._main("batch-wait", "first-1")                               # batch-wait names the batch...
        self.status_answer = _gw("refused", message="unknown requestId")  # ...then the job record is pruned
        self.open_rows = [{"strategyId": SIM_A, "status": "ACTIVE", "strategyMetadata": {"skillName": "hawk-17df2e-1"},
                           "identity": {"variant": {"label": "lev2"}}}]
        code, _o, err = self._start("second-1")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_BATCH_ALREADY_STARTED]", err)

    def test_the_same_request_again_is_a_retry_not_a_second_batch(self):
        self._first()
        self.status_answer = _rows(_row("lev2", simulationId=SIM_A))
        self.open_rows = _open(SIM_A)
        code, _o, err = self._start("first-1")
        self.assertEqual(code, 0, err)

    def test_a_dry_run_quote_is_never_guarded(self):
        self._first()
        self.status_answer = _rows(_row("lev2", simulationId=SIM_A))
        self.open_rows = _open(SIM_A)
        code, _o, err = self._start("quote-1", dryRun=True)
        self.assertNotIn("E_BATCH_ALREADY_STARTED", err)

    def _seed_plan_batch(self, ids=("plan-first-1",)):
        """A batch a plan started with the `as-designed` row it added itself (a plan of the user's own package,
        or one on record from before a catalog plan stopped adding it)."""
        rows = deploy._batch_rows(deploy._plan_batches(
            [{"label": "lev2", "settings": {"scanner.inputs.maxLeverage": 2}}, {"label": "lev3", "settings": {"scanner.inputs.maxLeverage": 3}}],
            None, False, baseline=True), True)
        deploy._note_batch_started("hawk", {ids[0]: rows})

    def _plan(self, *extra):
        saved = deploy._simulations_off
        deploy._simulations_off = lambda ref: None
        self.addCleanup(lambda: setattr(deploy, "_simulations_off", saved))
        return self._main("plan", "hawk", "--design", "d", "--trades", "t", "--variant", "lev2|maxLeverage=2|x",
                          "--variant", "lev3|maxLeverage=3|y", *extra)

    def test_a_plan_of_the_same_variants_is_refused_before_any_quote(self):
        self._seed_plan_batch()
        self.status_answer = _rows(_row("as-designed", simulationId=SIM_B), _row("lev2", simulationId=SIM_A))
        self.open_rows = _open(SIM_A)
        code, _out, err = self._plan()
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_BATCH_ALREADY_STARTED]", err)
        self.assertIn("plan-first-1", err)
        self.assertEqual([m for m, _p in self.calls if m == START], [])

    def test_a_plan_with_again_goes_on_to_its_quote(self):
        self._seed_plan_batch()
        self.status_answer = _rows(_row("lev2", simulationId=SIM_A))
        self.open_rows = _open(SIM_A)
        _code, _out, err = self._plan("--again")
        self.assertNotIn("E_BATCH_ALREADY_STARTED", err)

    def test_start_plan_refuses_the_same_variants_while_one_runs(self):
        deploy._write_plan_record("hawk", [1000.0], [{"label": "lev2", "settings": {"scanner.inputs.maxLeverage": 2}},
                                                     {"label": "lev3", "settings": {"scanner.inputs.maxLeverage": 3}}], None)
        self._seed_plan_batch(("plan-hawk-old-1000-1",))
        self.status_answer = _rows(_row("as-designed", simulationId=SIM_B), _row("lev2", simulationId=SIM_A))
        self.open_rows = _open(SIM_A)
        code, _out, err = self._main("start-plan", "hawk", "--user-said-yes")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_BATCH_ALREADY_STARTED]", err)
        self.assertEqual(self._starts(), [])


class AnyRunningVersionIsGuarded(StartedBatchGuard):
    """The incident: 6 of a batch's rows reported interrupted and were started again as a new, smaller batch."""

    def _lost_batch(self, open_skill):
        self._first()
        self.status_answer = _gw(payload={"requestId": "first-1", "batchId": "batch-17df2e1238274434", "rows": [
            _row("lev2", "interrupted", "restart"), _row("lev3", "interrupted", "restart")]})
        self.open_rows = [{"strategyId": "simulation-x", "status": "ACTIVE",
                           "strategyMetadata": {"skillName": open_skill}}]

    def test_a_subset_restart_of_a_version_that_runs_is_refused_and_names_it(self):
        self._lost_batch("hawk-17df2e-2")
        code, _o, err = self._start("second-1", [VARIANTS[1]])
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("lev3", err)
        self.assertNotIn("lev2", err)
        self.assertEqual(self._starts(), [])

    def test_a_version_of_the_old_batch_that_does_not_run_starts(self):
        self._lost_batch("hawk-17df2e-2")
        code, _o, err = self._start("second-1", [VARIANTS[0]])
        self.assertEqual(code, 0, err)

    def test_a_subset_whose_matching_rows_are_all_closed_starts(self):
        self._first()
        self.status_answer = _rows(_row("lev2", simulationId=SIM_A), _row("lev3", simulationId=SIM_B))
        self.open_rows = [{"strategyId": SIM_B, "status": "CLOSED"}]
        code, _o, err = self._start("second-1", [VARIANTS[1]])
        self.assertEqual(code, 0, err)

    def test_a_new_row_that_overlaps_nothing_starts(self):
        self._first()
        self.status_answer = _rows(_row("lev2", simulationId=SIM_A), _row("lev3", simulationId=SIM_B))
        self.open_rows = _open(SIM_A, SIM_B)
        code, _o, err = self._start("second-1", [{"label": "lev9", "settings": {"scanner.inputs.maxLeverage": 9}}])
        self.assertEqual(code, 0, err)

    def test_the_refusal_names_every_request_id_of_the_matching_batches(self):
        self._first()
        self._start("other-1", [{"label": "lev9", "settings": {}}])
        self._start("again-1", VARIANTS, "--again")
        self.status_answer = _rows(_row("lev2", simulationId=SIM_A), _row("lev3", simulationId=SIM_B))
        self.open_rows = _open(SIM_A, SIM_B)
        _code, _o, err = self._start("third-1", [VARIANTS[0]])
        self.assertIn("first-1", err)
        self.assertIn("again-1", err)
        self.assertNotIn("other-1", err)

    def test_an_interrupted_row_of_a_parent_batch_names_a_real_command(self):
        parent = "simulation-cccccccc-3333-4333-8333-333333333333"
        params = {"requestId": "p-1", "parentId": parent, "dryRun": False, "userSaidYes": True, "variants": VARIANTS}
        self._main("call", START, "--params", json.dumps(params))
        self.status_answer = _rows(_row("lev2", "interrupted", simulationId=SIM_A))
        self.open_rows = _open(SIM_A)
        _c, _o, err = self._main("call", START, "--params", json.dumps({**params, "requestId": "p-2"}))
        self.assertIn(f"deploy.py runtime {parent} --simulation --request-id p-1", err)
        self.assertNotIn("parent:", err.split("Next:")[1])

    def test_an_expired_record_is_deleted(self):
        self._first()
        [path] = list((Path(os.environ["SENPI_STRATEGIES_DIR"]) / deploy.PLAN_RECORD_DIR).glob("started-*.json"))
        rec = json.loads(path.read_text())
        rec["at"] = time.time() - 6 * 3600 - 60
        path.write_text(json.dumps(rec))
        self._start("second-1", [{"label": "x", "settings": {}}])
        self.assertFalse(path.exists())

    def test_a_multi_batch_start_plan_retry_after_a_refused_batch_is_not_refused(self):
        saved = deploy.PLAN_MAX_SIMULATIONS
        deploy.PLAN_MAX_SIMULATIONS = 2
        self.addCleanup(lambda: setattr(deploy, "PLAN_MAX_SIMULATIONS", saved))
        variants = [{"label": f"v{n}", "settings": {"scanner.inputs.maxLeverage": n}} for n in (1, 2, 3)]
        deploy._write_plan_record("hawk", [1000.0], variants, None)
        answers = [_gw(payload={"ok": True}), _gw("refused", message="[E_BOX_FULL] no room")]
        sent = []

        def gateway(method, params=None, rpc_timeout_ms=None, timeout_s=None):
            if method == START:
                sent.append(params["requestId"])
                return answers.pop(0) if answers else _gw(payload={"ok": True})
            return _rows(_row("as-designed", simulationId=SIM_A), _row("v1", simulationId=SIM_B))
        _cli.gateway_call = gateway
        self.open_rows = _open(SIM_A, SIM_B)
        code, _o, _e = self._main("start-plan", "hawk", "--user-said-yes")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertEqual(len(sent), 2)
        code, _o, err = self._main("start-plan", "hawk", "--user-said-yes")
        self.assertNotIn("E_BATCH_ALREADY_STARTED", err)
        self.assertEqual(sent[2:], [sent[1]])


class TheAutoBaselineRowIsNotAVersion(StartedBatchGuard):
    """`plan` adds the `as-designed` row itself only to a plan of the user's own package (and `start-plan` to a
    plan on record from before a catalog plan stopped adding it): that row is never matched by the guard."""

    def _baseline_running(self):
        self._seed_plan_batch()
        self.status_answer = _rows(_row("as-designed", simulationId=SIM_B), _row("lev2", simulationId=SIM_A),
                                   _row("lev3", simulationId="simulation-lev3"))
        self.open_rows = _open(SIM_B)       # only the baseline runs

    def _plan_new(self, *extra):
        saved = deploy._simulations_off
        deploy._simulations_off = lambda ref: None
        self.addCleanup(lambda: setattr(deploy, "_simulations_off", saved))
        pkg = Path(os.environ["SENPI_STRATEGIES_DIR"]) / "hawk"     # the user's own package: its plan
        pkg.mkdir(exist_ok=True)                                      # carries the design row unasked
        variants = [{"label": "lev5", "settings": {"maxLeverage": 5}}, {"label": "lev6", "settings": {"maxLeverage": 6}}]
        self.assertTrue(deploy._auto_baseline(variants, None, deploy._plan_source_is_local(str(pkg))))
        return self._main("plan", str(pkg), "--design", "d", "--trades", "t", "--variant", "lev5|maxLeverage=5|x",
                          "--variant", "lev6|maxLeverage=6|y", *extra)

    def test_a_plan_of_new_variants_is_allowed_while_an_earlier_baseline_runs(self):
        self._baseline_running()
        _code, _out, err = self._plan_new()
        self.assertNotIn("E_BATCH_ALREADY_STARTED", err)

    def test_a_catalog_plan_of_variations_has_no_baseline_row_of_its_own(self):
        variants = [{"label": "lev5", "settings": {"maxLeverage": 5}}, {"label": "lev6", "settings": {"maxLeverage": 6}}]
        self.assertIs(deploy._auto_baseline(variants, None, False), False)
        self.assertIs(deploy._auto_baseline(variants, "standard", False), False)
        self.assertIs(deploy._auto_baseline(variants, None, True), True)
        self.assertIs(deploy._auto_baseline([], None, False), True)

    def test_start_plan_of_new_variants_is_allowed_while_an_earlier_baseline_runs(self):
        self._baseline_running()
        deploy._write_plan_record("hawk", [1000.0], [{"label": "lev5", "settings": {"maxLeverage": 5}},
                                                     {"label": "lev6", "settings": {"maxLeverage": 6}}], None)
        path = deploy._plan_record_path("hawk")     # a plan on record from before `baseline`: quoted with the row
        rec = json.loads(path.read_text())
        rec.pop("baseline")
        path.write_text(json.dumps(rec))
        _code, _out, err = self._main("start-plan", "hawk", "--user-said-yes")
        self.assertNotIn("E_BATCH_ALREADY_STARTED", err)
        self.assertEqual([[v["label"] for v in s["variants"]] for s in self._starts()],
                         [["as-designed", "lev5", "lev6"]])

    def test_a_new_plans_baseline_is_not_refused_by_an_explicit_as_designed_row(self):
        deploy._note_batch_started("hawk", {"call-1": [{"label": "as-designed", "settings": {}}, VARIANTS[0]]})
        self.status_answer = _rows(_row("as-designed", simulationId=SIM_B), _row("lev2", simulationId=SIM_A))
        self.open_rows = _open(SIM_B)
        _code, _out, err = self._plan_new()
        self.assertNotIn("E_BATCH_ALREADY_STARTED", err)

    def test_a_restart_of_one_version_that_runs_is_still_refused(self):
        self._seed_plan_batch()
        self.status_answer = _rows(_row("as-designed", simulationId=SIM_B), _row("lev2", simulationId=SIM_A),
                                   _row("lev3", simulationId="simulation-lev3"))
        self.open_rows = _open("simulation-lev3")
        code, _o, err = self._start("second-1", [VARIANTS[1]])
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("lev3", err)

    def test_a_pruned_record_with_only_the_baseline_open_does_not_block_a_closed_version(self):
        self._seed_plan_batch()
        self.status_answer = _gw("refused", message="unknown requestId")
        self.open_rows = _open(SIM_B)
        code, _o, err = self._start("second-1", [VARIANTS[1]])
        self.assertEqual(code, 0, err)

    def test_only_request_ids_with_a_matching_row_are_read(self):
        deploy._note_batch_started("hawk", {"old-1": [{"label": "zzz", "settings": {}}],
                                            "old-2": [VARIANTS[1]]})
        self.status_answer = _rows(_row("lev3", simulationId=SIM_A))
        self.open_rows = _open(SIM_A)
        self._start("second-1", [VARIANTS[1]])
        self.assertEqual([p["requestId"] for m, p in self.calls if m == STATUS], ["old-2"])


TWO_BOOK = [{"label": lbl, "settings": {"scanner.interval_seconds": s}}
            for lbl, s in (("Scan-120s", 120), ("Scan-600s", 600), ("DailyLoss-6", 6), ("Drawdown-10", 10))]
TWO_BOOK_BATCH = "batch-7d1e2fa9c0b14e55"


def _two_book_rows(running):
    """batchStatus of a two-book batch: one row per book, labelled `<version>:<book>`; the versions in
    `running` started, the rest refused for room."""
    rows = []
    for v in TWO_BOOK:
        for leg in ("breakout", "catalyst"):
            on = v["label"] in running
            rows.append({"label": f"{v['label']}:{leg}", "row": v["label"], "leg": leg,
                         "status": "started" if on else "BOX_UPGRADE",
                         **({"phase": "live", "simulationId": f"simulation-{v['label'].lower()}-{leg}"} if on
                            else {"detail": "did not start, no room on the box"})})
    return _gw(payload={"requestId": "first-1", "batchId": TWO_BOOK_BATCH, "rows": rows})


def _sim(version, leg, status="ACTIVE", tag=TWO_BOOK_BATCH[6:12], n=1):
    return {"strategyId": f"simulation-{version.lower()}-{leg}", "status": status,
            "strategyMetadata": {"skillName": f"caracal-{tag}-{n}"},
            "identity": {"group": {"name": "caracal"}, "variant": {"label": f"{version}:{leg}"}}}


class TwoBookBatchRoomRefusal(_Box):
    """A two-book batch where the box had room for one version. The versions refused for room never
    ran, so a new plan of them starts; a version that runs is still refused, whatever its row position."""

    _start = StartedBatchGuard._start

    def _first_two_book(self, running):
        code, _o, err = self._start("first-1", TWO_BOOK, strategy="caracal")
        self.assertEqual(code, 0, err)
        self.calls.clear()
        self.status_answer = _two_book_rows(running)
        self.open_rows = [_sim(v, leg) for v in running for leg in ("breakout", "catalyst")]

    def test_the_versions_refused_for_room_start_in_a_new_batch(self):
        self._first_two_book({"Scan-120s"})
        code, _o, err = self._start("second-1", TWO_BOOK[1:], strategy="caracal")
        self.assertEqual(code, 0, err)
        self.assertNotIn("E_BATCH_ALREADY_STARTED", err)
        self.assertEqual(len(self._starts()), 1)

    def test_a_running_version_is_refused_whatever_its_row_position(self):
        self._first_two_book({"DailyLoss-6"})
        code, _o, err = self._start("second-1", [TWO_BOOK[2]], strategy="caracal")
        self.assertEqual(code, deploy.EXIT_CODES["refused"], err)
        self.assertIn("on this box: DailyLoss-6.", err)
        self.assertEqual(self._starts(), [])

    def test_only_the_running_version_of_a_mixed_ask_is_named(self):
        self._first_two_book({"Scan-120s"})
        code, _o, err = self._start("second-1", TWO_BOOK[:2], strategy="caracal")
        self.assertEqual(code, deploy.EXIT_CODES["refused"], err)
        self.assertIn("on this box: Scan-120s.", err)
        self.assertNotIn("Scan-600s", err)

    def test_the_refusal_of_a_running_version_does_not_send_the_agent_to_the_batch_resend(self):
        self._first_two_book({"DailyLoss-6"})
        _code, _o, err = self._start("second-1", [TWO_BOOK[2]], strategy="caracal")
        self.assertNotIn("--request-id", err)
        self.assertNotIn("restart only through the same batch", err)

    def test_a_version_still_starting_is_refused(self):
        self._first_two_book(set())
        rows = self.status_answer["payload"]["rows"]
        rows[4:6] = [{**r, "status": "started", "phase": "deploying"} for r in rows[4:6]]
        code, _o, err = self._start("second-1", [TWO_BOOK[2]], strategy="caracal")
        self.assertEqual(code, deploy.EXIT_CODES["refused"], err)
        self.assertIn("DailyLoss-6", err)

    def test_a_pruned_batch_is_read_from_the_users_simulations_by_version_name(self):
        self._first_two_book({"DailyLoss-6"})
        self._main("batch-wait", "first-1")
        self.status_answer = _gw("refused", message="unknown requestId")
        for ask, refused in ((TWO_BOOK[2], True), (TWO_BOOK[1], False)):
            self.calls.clear()
            code, _o, err = self._start(f"second-{ask['label']}", [ask], strategy="caracal")
            self.assertEqual(code == deploy.EXIT_CODES["refused"], refused, (ask["label"], err))

    def test_the_same_version_name_in_another_batch_is_not_this_one(self):
        self._first_two_book(set())
        self.open_rows = [_sim("DailyLoss-6", "breakout", tag="aaaaaa")]
        code, _o, err = self._start("second-1", [TWO_BOOK[2]], strategy="caracal")
        self.assertEqual(code, 0, err)

    def test_a_closed_simulation_of_the_version_does_not_count(self):
        self._first_two_book(set())
        self.open_rows = [_sim("DailyLoss-6", leg, status="CLOSED") for leg in ("breakout", "catalyst")]
        code, _o, err = self._start("second-1", [TWO_BOOK[2]], strategy="caracal")
        self.assertEqual(code, 0, err)


class SkillTextCarriesTheRule(unittest.TestCase):
    def test_the_interrupted_row_rule_sits_next_to_the_exit_code_table_row(self):
        text = (OPS / "SKILL.md").read_text()
        [row] = [ln for ln in text.splitlines() if ln.startswith("| `5` | `interrupted`")]
        for phrase in ("first check whether it runs", "`batch-wait` already does", "E_BATCH_ALREADY_STARTED",
                       "If every interrupted row runs, restart nothing",
                       "deploy.py runtime <package> --simulation --request-id <the batch's requestId>",
                       "Never start a new plan or batch for versions of a batch already started"):
            self.assertIn(phrase, row)


if __name__ == "__main__":
    unittest.main()
