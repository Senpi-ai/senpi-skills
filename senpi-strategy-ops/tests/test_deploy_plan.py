#!/usr/bin/env python3
"""`deploy.py plan` quotes a strategy and its variations as simulations and prints the test plan the
agent relays as given: each variation carries every setting it changes, the plan carries the quoted credits an hour
on every budget it offers, ends with the simulate-or-live question, and starts nothing.

    python3 -m pytest senpi-strategy-ops/tests/test_deploy_plan.py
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
from unittest import mock
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import _cli      # noqa: E402
import deploy    # noqa: E402

BATCH = "senpi.simulations.startBatch"
START = "senpi.deploy.startSimulation"
HEALTH = "senpi.getHealthStatus"
QUESTION = "Simulate these first, or take it live as it is now?"


def _answer(kind, payload=None, message=None):
    return {"kind": kind, "payload": payload, "message": message, "code": None, "rc": 0, "stderr": "",
            "argv": [], "elapsed": 0.1, "transport": None}


def _chat(wrote_s_ago, **fields):
    """One chat as `sessions.list` lists it, the user's last message `wrote_s_ago` seconds ago."""
    return {"key": "agent:main:dashboard:x", "lastInteractionAt": (time.time() - wrote_s_ago) * 1000, **fields}


def _chats_answer(chats):
    """`sessions.list`. None: the user has just written (a later message than any plan in a test)."""
    if chats == "unreadable":
        return _answer("error", message="gateway closed")
    return _answer("ok", {"sessions": [_chat(0)] if chats is None else chats})


def _batch_quote(params, per_hour=10, refuse=None):
    rows = []
    for v in params["variants"]:
        if v["label"] == refuse:
            rows.append({"label": v["label"], "status": "would_refuse", "detail": "unknown setting key"})
        else:
            rows.append({"label": v["label"], "status": "would_start", "budgetUsd": params["budgetUsd"],
                         "creditsPerHour": per_hour, "detail": "would be validated and started"})
    return _answer("ok", {"requestId": params["requestId"], "dryRun": True, "budgetUsd": params["budgetUsd"],
                          "rows": rows, "creditsPerHourAfter": per_hour * len(rows), "box": {}})


RUNTIME_YAML = """name: dip-gift-main
strategy:
  wallet: "${DIP_GIFT_WALLET}"
  default_leverage: 3
scanners:
  - name: dips
    type: external_scanner
    path: ./scanners
    entrypoint: scan.py
    inputs:
      pullbackThreshold: 5.0
      minScore: 5
exit:
  dsl_preset:
    phase1:
      max_loss_pct: 6
"""


def _write_pkg(root, name="dip-gift"):
    pkg = root / name
    pkg.mkdir()
    (pkg / "strategy.yaml").write_text(f"id: {name}\nname: {name}\n")
    (pkg / "runtime.yaml").write_text(RUNTIME_YAML)
    return pkg


NINETEEN = [x for i in range(1, 20) for x in ("--variant", f"v{i}|leverage={i + 10}|leverage {i + 10}")]

# These tests pin the per-batch limit at the old 5 so they keep covering a plan over the limit with a
# small one; the runtime's limit is 100.
SMALL_BATCHES = mock.patch.multiple(deploy, PLAN_MAX_SIMULATIONS=5, PLAN_MAX_VARIATIONS=4)


# A catalog id with no package anywhere on disk (not even the repo's strategies/), so plan has only the settings list.
LISTED_ONLY = "zz-listed-only"


class Plan(unittest.TestCase):
    def setUp(self):
        self._orig = _cli.gateway_call
        self.calls = []
        self.batch = lambda params: _batch_quote(params)
        self.start = _answer("ok", {"dryRun": True, "budgetUsd": 1000, "creditsPerHour": 10,
                                    "creditsPerDay": 240, "creditsPerHourAfter": 25})
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.root = Path(tmp)
        old = os.environ.get("SENPI_STRATEGIES_DIR")
        os.environ["SENPI_STRATEGIES_DIR"] = tmp
        self.addCleanup(lambda: os.environ.__setitem__("SENPI_STRATEGIES_DIR", old) if old is not None
                        else os.environ.pop("SENPI_STRATEGIES_DIR", None))

        def _gateway(method, params=None, rpc_timeout_ms=None, timeout_s=None):
            self.calls.append((method, dict(params or {})))
            if method == HEALTH:
                return _answer("ok", {"deploy": {"capabilities": {"simulationYesGate": True}}})
            if method == BATCH:
                return self.batch(params)
            if method == START:
                return self.start
            if method == deploy.SETTINGS_METHOD:
                return self.settings
            raise AssertionError(f"unexpected gateway call {method}")
        # A runtime without the settings list, unless a test lists the design's values.
        self.settings = _answer("unknown_method", None, "unknown method")
        _cli.gateway_call = _gateway

    def tearDown(self):
        _cli.gateway_call = self._orig

    def _run(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                deploy._main(["deploy.py", "plan", *argv])
                code = 0
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    VARIANTS = ("--variant", "pickier|scanner.inputs.minScore=7|pickier entries: score 7 instead of 5",
                "--variant", "wider-stop|exit.dsl_preset.phase1.max_loss_pct=9|a looser stop: 9% instead of 6%")

    def _catalog(self, *extra):
        return self._run("hawk", "--design", "buys breakouts with a 6% stop", "--trades", "a few times a week",
                         *self.VARIANTS, *extra)

    def test_catalog_plan_lists_each_variation_with_its_cost_and_ends_on_the_question(self):
        code, out, err = self._catalog()
        self.assertEqual(code, 0, err)
        lines = out.strip().splitlines()
        self.assertEqual(lines[0], "Test plan for hawk, on virtual money (nothing real moves): 3 versions: the 2 you "
                                   "asked for plus the strategy as it is (1.).")
        self.assertEqual(lines[1], "1. As designed: buys breakouts with a 6% stop · trades a few times a week · "
                                   "$1,000 · 10 credits an hour")
        self.assertEqual(lines[2], "2. pickier: pickier entries: score 7 instead of 5 (scanner.inputs.minScore = 7) · "
                                   "trades a few times a week · $1,000 · 10 credits an hour")
        self.assertTrue(lines[3].startswith("3. wider-stop: a looser stop"))
        self.assertTrue(lines[3].endswith(" · trades a few times a week · $1,000 · 10 credits an hour"))
        self.assertEqual(lines[4], "All 3: 30 credits an hour (720 a day). Nothing has started.")
        self.assertEqual(lines[5], QUESTION)
        self.assertEqual(len(lines), 6)

    def test_a_variation_can_name_how_often_it_trades(self):
        code, out, err = self._run("hawk", "--design", "d", "--trades", "a few times a week",
                                   "--variant", "pickier|scanner.inputs.minScore=7|pickier entries|about once a week",
                                   "--variant", "ok|leverage=3|half leverage")
        self.assertEqual(code, 0, err)
        self.assertIn("2. pickier: pickier entries (scanner.inputs.minScore = 7) · trades about once a week · "
                      "$1,000 · 10 credits an hour", out)
        self.assertIn("3. ok: half leverage (scanner.inputs.leverage = 3) · trades a few times a week ·", out)

    def test_the_plan_starts_nothing(self):
        self._catalog()
        self.assertTrue(self.calls)
        for method, params in self.calls:
            self.assertNotIn("userSaidYes", params)
            if method in (BATCH, START):
                self.assertIs(params.get("dryRun"), True)

    def test_one_quote_carries_the_design_and_every_variation(self):
        self._catalog()
        batch = [p for m, p in self.calls if m == BATCH]
        self.assertEqual(len(batch), 1)
        self.assertEqual([v["settings"] for v in batch[0]["variants"]],
                         [{}, {"scanner.inputs.minScore": 7}, {"exit.dsl_preset.phase1.max_loss_pct": 9}])
        self.assertEqual(batch[0]["strategy"], "hawk")

    def test_a_variation_changing_two_settings_is_quoted_and_shown_with_both(self):
        code, out, err = self._run("hawk", "--design", "d", "--trades", "t",
                                   "--variant", "lev2-low|maxLeverage=2;minScore=3|leverage 2, lower score",
                                   "--variant", "lev3-low|maxLeverage=3; minScore=3|leverage 3, lower score")
        self.assertEqual(code, 0, err)
        self.assertIn("2. lev2-low: leverage 2, lower score (maxLeverage = 2, scanner.inputs.minScore = 3) · trades t ·", out)
        self.assertIn("3. lev3-low: leverage 3, lower score (maxLeverage = 3, scanner.inputs.minScore = 3) · trades t ·", out)
        [quote] = [p for m, p in self.calls if m == BATCH]
        self.assertEqual([v["settings"] for v in quote["variants"]],
                         [{}, {"maxLeverage": 2, "scanner.inputs.minScore": 3}, {"maxLeverage": 3, "scanner.inputs.minScore": 3}])

    def test_one_simulation_with_two_settings_shows_both(self):
        code, out, err = self._run("hawk", "--variant", "lev2-low|maxLeverage=2;minScore=3|a calmer entry")
        self.assertEqual(code, 0, err)
        self.assertTrue(out.startswith("Simulation of hawk, on virtual money (nothing real moves): lev2-low: a calmer "
                                       "entry (maxLeverage = 2, scanner.inputs.minScore = 3) · $1,000"), out)

    def test_a_value_with_a_comma_stays_one_setting(self):
        code, out, err = self._run("hawk", "--variant", "majors|scanner.inputs.coins=BTC,ETH;maxLeverage=2|majors only")
        self.assertEqual(code, 0, err)
        [quote] = [p for m, p in self.calls if m == BATCH]
        self.assertEqual([v["settings"] for v in quote["variants"]],
                         [{"scanner.inputs.coins": "BTC,ETH", "maxLeverage": 2}])

    def test_settings_run_together_without_a_semicolon_are_refused_before_any_quote(self):
        for setting in ("scanner.inputs.minScore=7,leverage=3", "minScore=7 leverage=3", "minScore=3;minScore=4",
                        "minScore=3;", "minScore=3;;leverage=2"):
            self.calls.clear()
            code, out, err = self._run("hawk", "--design", "d", "--trades", "t",
                                       "--variant", f"both|{setting}|two things",
                                       "--variant", "ok|leverage=3|half leverage")
            self.assertEqual(code, deploy.EXIT_CODES["refused"], setting)
            self.assertEqual(out, "", setting)
            self.assertEqual(self.calls, [], setting)

    def test_one_simulation_the_user_asked_for_is_quoted_on_every_budget_choice(self):
        code, out, err = self._run("hawk", "--design", "buys breakouts with a 6% stop", "--trades", "a few times a week",
                                   "--budget-choices", "100,1000")
        self.assertEqual(code, 0, err)
        lines = out.strip().splitlines()
        self.assertEqual(lines[0], "Simulation of hawk, on virtual money (nothing real moves): buys breakouts with a 6% "
                                   "stop · trades a few times a week")
        self.assertEqual(lines[1], "Budget: $100 (10 credits an hour, 240 a day) · $1,000 (10 credits an hour, "
                                   "240 a day). Nothing starts until you pick one.")
        self.assertEqual(lines[2], "Which budget?")
        self.assertEqual(len(lines), 3)
        self.assertEqual([v["settings"] for m, p in self.calls if m == BATCH for v in p["variants"]], [{}, {}])

    def test_one_simulation_at_the_default_budget_asks_to_start(self):
        code, out, err = self._run("hawk", "--design", "d", "--trades", "t")
        self.assertEqual(code, 0, err)
        self.assertIn("Simulation of hawk, on virtual money (nothing real moves): d · trades t · $1,000 · "
                      "10 credits an hour (240 a day). Nothing has started.", out)
        self.assertEqual(out.strip().splitlines()[-1], "Start it?")

    def test_a_variation_that_changes_nothing_is_refused(self):
        code, out, err = self._run("hawk", "--design", "d", "--trades", "t",
                                   "--variant", "baseline|leverage=5|the design as is",
                                   "--variant", "ok|leverage=3|half leverage")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("already simulation 1", err)
        self.assertEqual(self.calls, [])

    def test_one_simulation_needs_no_design_or_trades(self):
        code, out, err = self._run("hawk")
        self.assertEqual(code, 0, err)
        self.assertEqual(out.strip().splitlines()[0], "Simulation of hawk, on virtual money (nothing real moves): "
                                                      "$1,000 · 10 credits an hour (240 a day). Nothing has started.")

    def test_a_test_plan_needs_design_and_trades(self):
        code, _out, err = self._run("hawk", *self.VARIANTS)
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("--design", err)
        self.assertEqual(self.calls, [])

    def test_the_agent_is_told_a_simulation_needs_no_deposit(self):
        _, _, err = self._catalog()
        self.assertIn("A simulation needs no deposit", err)

    def test_a_variation_set_to_the_designs_own_value_is_refused_whatever_its_label(self):
        pkg = _write_pkg(self.root)
        for setting in ("pullbackThreshold=5.0", "scanner.inputs.pullbackThreshold=5", "strategy.default_leverage=3",
                        "exit.dsl_preset.phase1.max_loss_pct=6"):
            self.calls.clear()
            code, out, err = self._run(str(pkg), "--design", "d", "--trades", "t",
                                       "--variant", f"tighter-floor|{setting}|a tighter floor",
                                       "--variant", "ok|minScore=7|pickier entries")
            self.assertEqual(code, deploy.EXIT_CODES["refused"], setting)
            self.assertIn("is already the design's own value", err)
            self.assertEqual(out, "")
            self.assertEqual(self.calls, [], setting)

    def test_a_variation_with_one_setting_at_the_designs_value_is_refused_even_beside_a_real_change(self):
        pkg = _write_pkg(self.root)
        for settings in ("minScore=3;pullbackThreshold=5", "pullbackThreshold=5;minScore=5"):
            self.calls.clear()
            code, out, err = self._run(str(pkg), "--design", "d", "--trades", "t",
                                       "--variant", f"mixed|{settings}|a mixed change",
                                       "--variant", "ok|minScore=7|pickier entries")
            self.assertEqual(code, deploy.EXIT_CODES["refused"], settings)
            self.assertIn("is already the design's own value", err)
            self.assertEqual(self.calls, [], settings)

    def _listed(self, *instances):
        self.settings = _answer("ok", {"source": "catalog hawk", "instances": [
            {"name": name, "settings": [{"key": k, "value": v, "label": k, "changesScanner": k.startswith("scanner.")}
                                        for k, v in values.items()]} for name, values in instances]})

    def test_the_one_list_answer_and_a_key_it_lists_under_also_sets_are_read_too(self):
        self.settings = _answer("ok", {"source": "catalog hawk", "legs": ["main"], "settings": [
            {"key": "strategy.default_leverage", "value": 5, "label": "leverage", "changesScanner": True,
             "alsoSets": ["scanner.inputs.leverage"]}]})
        for setting in ("strategy.default_leverage=5", "scanner.inputs.leverage=5", "leverage=5"):
            self.calls.clear()
            code, out, err = self._run(LISTED_ONLY, "--design", "d", "--trades", "t",
                                       "--variant", f"same|{setting}|nothing changes",
                                       "--variant", "ok|strategy.default_leverage=3|lower leverage")
            self.assertEqual(code, deploy.EXIT_CODES["refused"], setting)
            self.assertIn("is already the design's own value", err)

    def test_a_variation_at_the_listed_design_value_is_refused_when_the_files_are_not_on_the_box(self):
        self._listed(("main", {"exit.dsl_preset.phase1.max_loss_pct": 5, "scanner.inputs.minScore": 5}))
        for setting in ("exit.dsl_preset.phase1.max_loss_pct=5", "exit.dsl_preset.phase1.max_loss_pct=5.0",
                        "scanner.inputs.minScore=5", "minScore=5"):
            self.calls.clear()
            code, out, err = self._run(LISTED_ONLY, "--design", "d", "--trades", "t",
                                       "--variant", f"same|{setting}|nothing changes",
                                       "--variant", "ok|exit.dsl_preset.phase1.max_loss_pct=7|a wider stop")
            self.assertEqual(code, deploy.EXIT_CODES["refused"], setting)
            self.assertIn("is already the design's own value", err)
            self.assertEqual([m for m, _p in self.calls if m != deploy.SETTINGS_METHOD], [], setting)

    def test_the_settings_list_is_read_once_per_plan(self):
        self._listed(("main", {"exit.dsl_preset.phase1.max_loss_pct": 5}))
        code, _out, err = self._run(LISTED_ONLY, "--design", "d", "--trades", "t",
                                    *[a for n in (4, 6, 7, 8) for a in
                                      ("--variant", f"stop-{n}|exit.dsl_preset.phase1.max_loss_pct={n}|stop {n}")])
        self.assertEqual(code, 0, err)
        self.assertEqual([m for m, _p in self.calls].count(deploy.SETTINGS_METHOD), 1)

    def test_a_listed_value_that_differs_is_quoted(self):
        self._listed(("main", {"exit.dsl_preset.phase1.max_loss_pct": 5}))
        code, _out, err = self._run(LISTED_ONLY, "--design", "d", "--trades", "t",
                                    "--variant", "stop-4|exit.dsl_preset.phase1.max_loss_pct=4|tighter",
                                    "--variant", "stop-6|exit.dsl_preset.phase1.max_loss_pct=6|wider")
        self.assertEqual(code, 0, err)

    def test_books_with_one_design_value_refuse_it_and_books_that_differ_do_not(self):
        self._listed(("core", {"risk.maxLeverage": 3}), ("dip", {"risk.maxLeverage": 3}))
        code, _out, err = self._run(LISTED_ONLY, "--design", "d", "--trades", "t",
                                    "--variant", "lev-3x|risk.maxLeverage=3|same", "--variant", "lev-5x|risk.maxLeverage=5|more")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("is already the design's own value", err)
        self._listed(("core", {"risk.maxLeverage": 3}), ("dip", {"risk.maxLeverage": 2}))
        code, _out, err = self._run(LISTED_ONLY, "--design", "d", "--trades", "t",
                                    "--variant", "lev-3x|risk.maxLeverage=3|same", "--variant", "lev-5x|risk.maxLeverage=5|more")
        self.assertEqual(code, 0, err)

    def test_an_unreadable_settings_list_does_not_block_the_plan(self):
        for answer in (_answer("unknown_method", None, "unknown method"), _answer("transport", None, "down"),
                       _answer("ok", {"ok": False, "error": {"message": "nope"}}), _answer("ok", {"weird": 1})):
            self.settings = answer
            code, _out, err = self._run(LISTED_ONLY, "--design", "d", "--trades", "t",
                                        "--variant", "stop-5|exit.dsl_preset.phase1.max_loss_pct=5|maybe the design",
                                        "--variant", "stop-6|exit.dsl_preset.phase1.max_loss_pct=6|wider")
            self.assertEqual(code, 0, (answer, err))

    def test_files_on_the_box_are_compared_without_reading_the_settings_list(self):
        pkg = _write_pkg(self.root)
        self._run(str(pkg), "--design", "d", "--trades", "t",
                  "--variant", "tighter-floor|pullbackThreshold=3|a shallower dip",
                  "--variant", "ok|minScore=7|pickier entries")
        self.assertNotIn(deploy.SETTINGS_METHOD, [m for m, _p in self.calls])

    def test_a_real_change_from_the_designs_value_is_quoted(self):
        pkg = _write_pkg(self.root)
        code, out, err = self._run(str(pkg), "--design", "d", "--trades", "t",
                                   "--variant", "tighter-floor|pullbackThreshold=3|a shallower dip",
                                   "--variant", "ok|minScore=7|pickier entries")
        self.assertEqual(code, 0, err)

    def test_one_variation_is_one_simulation_with_that_setting(self):
        code, out, err = self._run("hawk", "--variant", "stop4|exit.dsl_preset.phase1.max_loss_pct=4|a 4% stop")
        self.assertEqual(code, 0, err)
        lines = out.strip().splitlines()
        self.assertEqual(lines[0], "Simulation of hawk, on virtual money (nothing real moves): stop4: a 4% stop "
                                   "(exit.dsl_preset.phase1.max_loss_pct = 4) · $1,000 · 10 credits an hour (240 a day). "
                                   "Nothing has started.")
        self.assertEqual(lines[1], "Start it?")
        [quote] = [p for m, p in self.calls if m == BATCH]
        self.assertEqual([v["settings"] for v in quote["variants"]], [{"exit.dsl_preset.phase1.max_loss_pct": 4}])

    def test_a_label_with_percent_or_spaces_is_converted_and_the_quote_and_record_use_it(self):
        code, out, err = self._run("hawk", "--design", "d", "--trades", "t",
                                   "--variant", "stop-4%|leverage=4|stop at 4%",
                                   "--variant", "stop 5 %|leverage=6|stop at 5%")
        self.assertEqual(code, 0, err)
        [quote] = [p for m, p in self.calls if m == BATCH]
        self.assertEqual([v["label"] for v in quote["variants"]], ["as-designed", "stop-4pct", "stop-5-pct"])
        self.assertIn("stop-4pct", out)
        [rec] = [json.loads(f.read_text()) for f in (self.root / deploy.PLAN_RECORD_DIR).glob("*.json")]
        self.assertEqual([v["label"] for v in rec["variants"]], ["stop-4pct", "stop-5-pct"])

    def test_labels_that_convert_to_the_same_label_are_refused_naming_it(self):
        code, _out, err = self._run("hawk", "--design", "d", "--trades", "t",
                                    "--variant", "stop-4%|leverage=4|a", "--variant", "stop-4pct|leverage=6|b")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("stop-4pct is used twice", err)
        self.assertEqual(self.calls, [])

    def test_plan_label_conversions(self):
        for raw, want in [("stop-4%", "stop-4pct"), ("lev 3x", "lev-3x"), ("+2 lev", "plus2-lev"),
                          ("tp/sl 2:1", "tp-sl-2-1"), ("v1", "v1"), ("a.b_c", "a.b_c"), ("%", "pct"), ("!!", "")]:
            self.assertEqual(deploy.plan_label(raw), want, raw)
        with self.assertRaises(deploy.PlanInputError):
            deploy.parse_plan_variant("!!|leverage=2|x")

    def _variants(self, n, key="exit.stop", start=4):
        return [x for i in range(n) for x in ("--variant", f"v{i + 1}|{key}={start + i}|stop {start + i}")]

    @staticmethod
    def _v(label, settings, pace=None):
        return ("--variant", f"{label}|{settings}|x" + (f"|{pace}" if pace else ""))

    def _plan6(self, *variants, extra=()):
        """Five variations and the design row: six rows, one line per group of settings."""
        return self._run("hawk", "--design", "d", "--trades", "t", *extra, *variants)

    def _groups(self, out):
        return [ln for ln in out.splitlines() if ln.startswith("- ")]

    def test_up_to_five_rows_keep_one_line_per_simulation(self):
        code, out, err = self._run("hawk", "--design", "d", "--trades", "t", *self._variants(4))
        self.assertEqual(code, 0, err)
        lines = out.strip().splitlines()
        self.assertEqual(len(lines), 8)     # head + 5 rows + total + question
        self.assertEqual(lines[5], "5. v4: stop 7 (exit.stop = 7) · trades t · $1,000 · 10 credits an hour")
        self.assertFalse(any(ln.startswith("- ") for ln in lines))

    def test_six_rows_are_summarised_by_setting_group_not_listed(self):
        code, out, err = self._run("hawk", "--design", "d", "--trades", "t", *self._variants(5))
        self.assertEqual(code, 0, err)
        lines = out.strip().splitlines()
        self.assertEqual(lines[0], "Test plan for hawk, on virtual money (nothing real moves): 6 versions: the 5 you "
                                   "asked for plus the strategy as it is (1.).")
        self.assertEqual(lines[1], "1. As designed: d · trades t · $1,000 · 10 credits an hour")
        self.assertEqual(lines[2], "- exit.stop 4–8 in steps of 1 · 5 versions · trades t · $1,000 each · "
                                   "10 credits an hour each")
        self.assertEqual(lines[3], "All 6: 60 credits an hour (1440 a day). Nothing has started.")
        self.assertEqual(lines[-1], QUESTION)
        self.assertNotIn("v3", out)

    def test_each_group_of_settings_gets_its_own_line_and_a_list_when_not_a_range(self):
        args = (*self._variants(3), "--variant", "a|risk.lev=2|l", "--variant", "b|risk.lev=5|l",
                "--variant", "c|exit.stop=3;risk.lev=9|both")
        code, out, err = self._run("hawk", "--design", "d", "--trades", "t", *args)
        self.assertEqual(code, 0, err)
        self.assertEqual(self._groups(out), [
            "- exit.stop 4–6 in steps of 1 · 3 versions · trades t · $1,000 each · 10 credits an hour each",
            "- risk.lev 2, 5 · 2 versions · trades t · $1,000 each · 10 credits an hour each",
            "- exit.stop/risk.lev: 3/9 · 1 version · trades t · $1,000 each · "
            "10 credits an hour each"])
        self.assertIn("All 7: 70 credits an hour (1680 a day)", out)

    def test_two_settings_that_are_not_a_cross_product_keep_their_pairs(self):
        vs = [x for i, st in enumerate(["a=2;b=3", "a=3;b=2", "a=2;b=2", "a=3;b=3", "a=2;b=4"])
              for x in self._v(f"v{i}", st)]
        code, out, err = self._plan6(*vs)
        self.assertEqual(code, 0, err)
        self.assertEqual(self._groups(out)[0].split(" · ")[0], "- a/b: 2/3, 3/2, 2/2, 3/3, 2/4")

    def test_a_full_cross_product_may_list_each_setting(self):
        vs = [x for i, st in enumerate(["a=2;b=3", "a=2;b=4", "a=3;b=3", "a=3;b=4", "a=4;b=3", "a=4;b=4"])
              for x in self._v(f"v{i}", st)]
        code, out, err = self._plan6(*vs)
        self.assertEqual(self._groups(out)[0].split(" · ")[0],
                         "- a 2–4 in steps of 1; b 3, 4 (every combination)")

    def test_repeated_values_are_all_listed_and_never_a_range(self):
        vs = [x for i, v in enumerate([3, 3, 4, 5, 5]) for x in self._v(f"v{i}", f"a={v}")]
        code, out, err = self._plan6(*vs)
        self.assertEqual(self._groups(out)[0].split(" · ")[:2], ["- a 3, 3, 4, 5, 5", "5 versions"])

    def test_numbers_print_exactly_never_rounded(self):
        vs = [x for i, v in enumerate([1234567, 1234568, 1234569, 1234570, 1234571]) for x in self._v(f"v{i}", f"a={v}")]
        vs += [x for i, v in enumerate([0.1234567, 0.2234567]) for x in self._v(f"f{i}", f"b={v}")]
        code, out, err = self._plan6(*vs)
        g = self._groups(out)
        self.assertEqual(g[0].split(" · ")[0], "- a 1234567–1234571 in steps of 1")
        self.assertEqual(g[1].split(" · ")[0], "- b 0.1234567, 0.2234567")

    def test_uneven_steps_are_a_list(self):
        vs = [x for i, v in enumerate([1, 2, 4, 8, 16]) for x in self._v(f"v{i}", f"a={v}")]
        code, out, err = self._plan6(*vs)
        self.assertEqual(self._groups(out)[0].split(" · ")[0], "- a 1, 2, 4, 8, 16")

    def test_decimal_steps_are_a_range_only_when_exact(self):
        vs = [x for i, v in enumerate([0.1, 0.2, 0.3, 0.4, 0.5]) for x in self._v(f"v{i}", f"a={v}")]
        code, out, err = self._plan6(*vs)
        self.assertEqual(self._groups(out)[0].split(" · ")[0], "- a 0.1–0.5 in steps of 0.1")

    def test_different_paces_are_not_merged(self):
        vs = [*self._v("a", "x=1", "daily"), *self._v("b", "x=2", "daily"), *self._v("c", "x=3", "daily"),
              *self._v("d", "x=4", "weekly"), *self._v("e", "x=5", "weekly")]
        code, out, err = self._plan6(*vs)
        g = self._groups(out)
        self.assertEqual(len(g), 2)
        self.assertIn("trades daily", g[0])
        self.assertIn("trades weekly", g[1])

    def test_a_summary_with_mixed_costs_shows_the_range_and_the_total_stays_exact(self):
        self.batch = lambda params: _answer("ok", {
            "requestId": params["requestId"], "dryRun": True, "budgetUsd": params["budgetUsd"],
            "rows": [{"label": v["label"], "status": "would_start", "budgetUsd": params["budgetUsd"],
                      "creditsPerHour": 10 + n, "detail": "ok"} for n, v in enumerate(params["variants"])],
            "creditsPerHourAfter": 0, "box": {}})
        code, out, err = self._run("hawk", "--design", "d", "--trades", "t", *self._variants(5))
        self.assertEqual(code, 0, err)
        self.assertIn("1. As designed: d · trades t · $1,000 · 10 credits an hour", out)
        self.assertIn("5 versions · trades t · $1,000 each · 11–15 credits an hour each", out)
        self.assertIn("All 6: 75 credits an hour (1800 a day).", out)

    def test_budget_choices_summary_carries_no_per_row_budget_and_still_asks(self):
        code, out, err = self._run("hawk", "--design", "d", "--trades", "t", "--budget-choices", "500,1000",
                                   *self._variants(6))
        self.assertEqual(code, 0, err)
        self.assertIn("- exit.stop 4–9 in steps of 1 · 6 versions · trades t", out)
        self.assertNotIn("$500 each", out)
        self.assertIn("Budget each: $500", out)
        self.assertIn("Which budget?", out)

    @SMALL_BATCHES
    def test_more_than_four_variations_is_refused(self):
        many = [x for i in range(5) for x in ("--variant", f"v{i}|leverage={i + 1}|lev {i + 1}")]
        code, _out, err = self._run("hawk", "--design", "d", "--trades", "t", *many)
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("up to 4 variations", err)

    def test_nineteen_variations_are_one_plan_quoted_in_one_batch(self):
        code, out, err = self._run("hawk", "--design", "d", "--trades", "t", *NINETEEN)
        self.assertEqual(code, 0, err)
        quotes = [p for m, p in self.calls if m == BATCH]
        self.assertEqual([len(q["variants"]) for q in quotes], [20])
        self.assertTrue(quotes[0]["dryRun"] is True)
        self.assertEqual([v["label"] for v in quotes[0]["variants"]], ["as-designed"] + [f"v{i}" for i in range(1, 20)])

    def test_more_than_19_variations_is_refused(self):
        many = [x for i in range(20) for x in ("--variant", f"v{i}|leverage={i + 1}|lev {i + 1}")]
        code, _out, err = self._run("hawk", "--design", "d", "--trades", "t", *many)
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("up to 19 variations", err)
        self.assertEqual(self.calls, [])

    def test_a_refused_variation_prints_no_plan(self):
        self.batch = lambda params: _batch_quote(params, refuse="pickier")
        code, out, err = self._catalog()
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertEqual(out, "")
        self.assertIn("pickier: unknown setting key", err)

    def test_an_unquotable_plan_prints_no_plan_and_no_estimate(self):
        self.batch = lambda params: _answer("error", None, "simulation-service is temporarily unavailable")
        code, out, err = self._catalog()
        self.assertEqual(code, deploy.EXIT_INTERNAL)
        self.assertEqual(out, "")
        self.assertIn("never estimate", err)

    def test_budget_choices_each_carry_their_quoted_cost(self):
        code, out, err = self._catalog("--budget-choices", "100,500,1000")
        self.assertEqual(code, 0, err)
        self.assertIn("2. pickier: pickier entries: score 7 instead of 5 (scanner.inputs.minScore = 7) · trades a "
                      "few times a week\n", out)
        self.assertIn("Budget each: $100 (10 credits an hour each, 30 an hour for all 3, 720 a day) · $500 (10 "
                      "credits an hour each", out)
        self.assertIn("· $1,000 (10 credits an hour each", out)
        self.assertIn("Nothing starts until you pick one.", out)
        self.assertEqual(sorted(p["budgetUsd"] for m, p in self.calls if m == BATCH), [100, 500, 1000])
        self.assertEqual(out.strip().splitlines()[-1], "Which budget? Or take it live as it is now?")

    def test_a_named_budget_is_quoted_at_that_budget(self):
        code, out, err = self._catalog("--budget", "250")
        self.assertEqual(code, 0, err)
        self.assertIn("· $250 · 10 credits an hour", out)
        self.assertIn("All 3: 30 credits an hour (720 a day).", out)
        self.assertEqual([p["budgetUsd"] for m, p in self.calls if m == BATCH], [250])

    def test_the_users_own_package_is_quoted_through_its_simulation_dry_run(self):
        pkg = self.root / "dip-gift"
        pkg.mkdir()
        code, out, err = self._run(str(pkg), "--design", "buys BTC and ETH dips in an uptrend",
                                   "--trades", "1 to 3 times a week", *self.VARIANTS)
        self.assertEqual(code, 0, err)
        starts = [p for m, p in self.calls if m == START]
        self.assertEqual(len(starts), 1)
        self.assertIs(starts[0]["dryRun"], True)
        self.assertIn("Test plan for dip-gift, on virtual money", out)
        self.assertIn("All 3: 30 credits an hour (720 a day).", out)
        self.assertEqual(out.strip().splitlines()[-1], QUESTION)

    def test_an_unclear_reply_is_not_a_yes(self):
        _, _, err = self._catalog()
        self.assertIn("\"Your call\", \"sounds good\", \"you pick\" and silence are not a yes", err)


class AStartNeedsItsPlan(unittest.TestCase):
    """`create --simulation --user-said-yes` starts a package only after `plan` quoted it at that budget:
    on dev an agent skipped the plan and started three charged simulations on "sounds good"."""

    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.root = Path(tmp)
        old = os.environ.get("SENPI_STRATEGIES_DIR")
        os.environ["SENPI_STRATEGIES_DIR"] = tmp
        self.addCleanup(lambda: os.environ.__setitem__("SENPI_STRATEGIES_DIR", old) if old is not None
                        else os.environ.pop("SENPI_STRATEGIES_DIR", None))
        self.pkg_dir = _write_pkg(self.root)
        self.started = []
        self.quotes = []
        self.quote_fails = False
        self.instances = ["main"]
        names = ("run_deploy", "ensure_pkg", "_fork_for_deploy", "outside_durable_root", "full_validate",
                 "start_request_ids_supported")
        orig = {n: getattr(deploy, n) for n in names}
        orig_gw = _cli.gateway_call
        self.addCleanup(lambda: [setattr(deploy, n, f) for n, f in orig.items()])
        self.addCleanup(lambda: setattr(_cli, "gateway_call", orig_gw))
        deploy.run_deploy = lambda p, a, log: self.started.append((a.package, a.budget)) or 0
        deploy.ensure_pkg = lambda arg, *a, **k: types.SimpleNamespace(
            id=Path(arg).name, dir=deploy._pkg.resolve_pkg_dir(arg), instances=self.instances)
        deploy._fork_for_deploy = lambda p, a, log: p
        deploy.outside_durable_root = lambda p, cmd, simulation=False, **k: None
        deploy.full_validate = lambda p: []
        deploy.start_request_ids_supported = lambda log, as_json=False: True
        self.chats = None

        def _gateway(method, params=None, rpc_timeout_ms=None, timeout_s=None):
            if method == HEALTH:
                return _answer("ok", {"deploy": {"capabilities": {"simulationYesGate": True}}})
            if method == START and (params or {}).get("dryRun") is True:
                self.quotes.append((method, dict(params)))
                if self.quote_fails:
                    return _answer("error", None, "simulation-service is temporarily unavailable")
                return _answer("ok", {"dryRun": True, "budgetUsd": params.get("budget"), "creditsPerHour": 10,
                                      "creditsPerDay": 240, "creditsPerHourAfter": 10})
            if method == "sessions.list":
                return _chats_answer(self.chats)
            if method == deploy.SETTINGS_METHOD:  # a runtime without the settings list
                return _answer("unknown_method", None, "unknown method")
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

    def _plan(self, *extra, age=None, ref=None):
        code, _out, err = self._main("plan", ref or str(self.pkg_dir), *extra)
        self.assertEqual(code, 0, err)
        self._age(deploy.PLAN_MIN_GAP_S + 1 if age is None else age)

    def _age(self, seconds):
        for rec in (self.root / deploy.PLAN_RECORD_DIR).glob("*.json"):
            data = json.loads(rec.read_text())
            data["at"] -= seconds
            rec.write_text(json.dumps(data))

    def test_a_yes_start_with_no_plan_starts_nothing_and_names_plan(self):
        code, _out, err = self._main("create", str(self.pkg_dir), "--simulation", "--user-said-yes")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_NO_PLAN]", err)
        self.assertIn(f"deploy.py plan {self.pkg_dir}", err)
        self.assertEqual(self.started, [])

    def test_after_its_plan_the_yes_starts_it(self):
        self._plan()
        code, _out, err = self._main("create", str(self.pkg_dir), "--simulation", "--user-said-yes")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.started), 1)

    def test_the_plan_counts_for_the_package_by_its_id_too(self):
        self._plan()
        code, _out, err = self._main("create", "dip-gift", "--simulation", "--user-said-yes")
        self.assertEqual(code, 0, err)

    def test_a_budget_the_plan_did_not_quote_starts_nothing(self):
        self._plan()
        code, _out, err = self._main("create", str(self.pkg_dir), "--simulation", "--user-said-yes",
                                     "--budget", "500")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("--budget 500", err)
        self.assertEqual(self.started, [])

    def test_a_budget_choice_the_plan_quoted_starts(self):
        self._plan("--budget-choices", "100,500")
        code, _out, err = self._main("create", str(self.pkg_dir), "--simulation", "--user-said-yes",
                                     "--budget", "500")
        self.assertEqual(code, 0, err)

    def _start(self):
        return self._main("create", str(self.pkg_dir), "--simulation", "--user-said-yes")

    def _refused_as_same_turn(self, code, err):
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_NO_PLAN]", err)
        self.assertIn("end your turn", err)
        self.assertEqual(self.started, [])

    def test_a_start_in_the_same_turn_as_its_plan_starts_nothing(self):
        self.chats = [_chat(wrote_s_ago=30)]
        self._plan(age=0)
        self._refused_as_same_turn(*self._start()[::2])

    def test_waiting_inside_the_turn_that_quoted_it_still_starts_nothing(self):
        self.chats = [_chat(wrote_s_ago=120)]
        self._plan(age=60)
        self._refused_as_same_turn(*self._start()[::2])

    def test_a_yes_seconds_after_the_quote_starts_it(self):
        self.chats = [_chat(wrote_s_ago=0)]
        self._plan(age=3)
        code, _out, err = self._start()
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.started), 1)

    def test_a_subagent_or_background_chat_is_not_the_user(self):
        self.chats = [_chat(wrote_s_ago=30), _chat(wrote_s_ago=0, spawnDepth=1),
                      _chat(wrote_s_ago=0, isBackground=True)]
        self._plan(age=5)
        self._refused_as_same_turn(*self._start()[::2])

    def test_when_the_chats_cannot_be_read_a_start_this_soon_is_the_same_turn(self):
        self.chats = "unreadable"
        self._plan(age=3)
        self._refused_as_same_turn(*self._start()[::2])

    def test_when_the_chats_cannot_be_read_a_later_start_goes_ahead(self):
        self.chats = "unreadable"
        self._plan(age=deploy.PLAN_MIN_GAP_S + 1)
        code, _out, err = self._start()
        self.assertEqual(code, 0, err)

    def test_a_stale_plan_does_not_count(self):
        self._plan(age=deploy.PLAN_RECORD_TTL_S + 1)
        code, _out, err = self._main("create", str(self.pkg_dir), "--simulation", "--user-said-yes")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_NO_PLAN]", err)

    def test_a_variation_fork_of_a_started_simulation_needs_no_plan_of_its_own(self):
        code, _out, err = self._main("create", str(self.pkg_dir), "--simulation", "--user-said-yes",
                                     "--variant-of", "simulation-11111111-2222-4333-8444-555555555555",
                                     "--batch", "b-1")
        self.assertEqual(code, 0, err)

    def _write_books(self, name="two-books"):
        pkg = self.root / name
        pkg.mkdir()
        (pkg / "strategy.yaml").write_text(
            f"id: {name}\ninstances:\n  - name: long\n    runtime: long/runtime.yaml\n"
            f"  - name: short\n    runtime: short/runtime.yaml\n")
        for book in ("long", "short"):
            (pkg / book).mkdir()
            (pkg / book / "runtime.yaml").write_text(RUNTIME_YAML)
        self.instances = ["long", "short"]
        return pkg

    def test_a_package_of_several_wallets_starts_nothing_without_its_plan(self):
        self._write_books()
        code, _out, err = self._main("create", "two-books", "--simulation", "--user-said-yes")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_NO_PLAN]", err)
        self.assertEqual(self.started, [])

    def test_a_package_of_several_wallets_is_quoted_by_its_id_and_starts_on_the_yes(self):
        self._write_books()
        self._plan(ref="two-books")
        self.assertEqual([p.get("dryRun") for m, p in self.quotes], [True])
        code, _out, err = self._main("create", "two-books", "--simulation", "--user-said-yes")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.started), 1)

    def test_a_failed_quote_lets_nothing_start(self):
        self.quote_fails = True
        code, out, err = self._main("plan", str(self.pkg_dir))
        self.assertEqual(code, deploy.EXIT_INTERNAL)
        self.assertEqual(out, "")
        self.assertIn("could not be quoted", err)
        self._age(deploy.PLAN_MIN_GAP_S + 1)
        code, _out, err = self._main("create", str(self.pkg_dir), "--simulation", "--user-said-yes")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_NO_PLAN]", err)
        self.assertEqual(self.started, [])

    def test_runtime_is_the_same_start_and_needs_the_plan_too(self):
        code, _out, err = self._main("runtime", str(self.pkg_dir), "--simulation", "--user-said-yes")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_NO_PLAN]", err)
        self.assertEqual(self.started, [])

    def test_a_live_create_is_untouched(self):
        code, _out, err = self._main("create", str(self.pkg_dir), "--budget", "50")
        self.assertNotIn("E_NO_PLAN", err)


SPIDER = """id: spider
version: "1.0.0"
catalog:
  name: "Spider — Two Books"
  tier: core
instances:
{books}"""

BOOK = """  - name: {book}
    runtime: {book}/runtime.yaml
    wallet_env: SPIDER_{upper}_WALLET
    funding_share: {share}
"""

BOOK_RUNTIME = """name: spider-{book}
group: spider
description: >
  Spider, the {book} book.
strategy:
  wallet: "${{SPIDER_{upper}_WALLET}}"
  default_leverage: 3
exit:
  dsl_preset: let_winners_run
scanners:
  - type: external_scanner
    path: ./scanners
    entrypoint: scan.py
    interval_seconds: 300
    inputs:
      minScore: 5
    signal_data_schema:
      score:
        type: float
"""


class AStartRunsWhatWasQuoted(unittest.TestCase):
    """`create spider --simulation` of a catalog template reuses the user's existing fork of it untouched. On
    dev the user's fork had a third book: `plan spider` quoted the two-book template at 20 credits an hour,
    and the yes started the fork's three simulations at 30."""

    OWNER = "TopCharcoalVest"
    FORK = "topcharcoalvest-spider"

    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.root = Path(tmp)
        old = os.environ.get("SENPI_STRATEGIES_DIR")
        os.environ["SENPI_STRATEGIES_DIR"] = tmp
        self.addCleanup(lambda: os.environ.__setitem__("SENPI_STRATEGIES_DIR", old) if old is not None
                        else os.environ.pop("SENPI_STRATEGIES_DIR", None))
        self.template = self.root / "spider"
        self.template.mkdir()
        books = "".join(BOOK.format(book=b, upper=b.upper(), share=0.5) for b in ("long", "short"))
        (self.template / "strategy.yaml").write_text(SPIDER.format(books=books))
        for b in ("long", "short"):
            self._write_book(self.template, b)
        self.started = []
        self.quotes = []
        self.quote_fails = False
        names = ("run_deploy", "ensure_pkg", "full_validate", "start_request_ids_supported", "revalidate",
                 "_username")
        orig = {n: getattr(deploy, n) for n in names}
        orig_gw = _cli.gateway_call
        self.addCleanup(lambda: [setattr(deploy, n, f) for n, f in orig.items()])
        self.addCleanup(lambda: setattr(_cli, "gateway_call", orig_gw))
        deploy.run_deploy = lambda p, a, log: self.started.append(
            (Path(p.dir).name, [i.name for i in p.instances])) or 0
        deploy.ensure_pkg = lambda arg, ref, log: deploy._pkg.load(arg)
        deploy.full_validate = lambda p: []
        deploy.start_request_ids_supported = lambda log, as_json=False: True
        deploy.revalidate = lambda dirs, log, measure=False: (True, "", False, None)
        deploy._username = lambda: self.OWNER

        def _gateway(method, params=None, rpc_timeout_ms=None, timeout_s=None):
            if method == HEALTH:
                return _answer("ok", {"deploy": {"capabilities": {"simulationYesGate": True}}})
            if method == START and (params or {}).get("dryRun") is True:
                self.quotes.append(Path(params["packageDir"]).name)
                if self.quote_fails:
                    return _answer("error", None, "simulation-service is temporarily unavailable")
                per_hour = 10 * len(deploy._pkg.load(params["packageDir"]).instances)
                return _answer("ok", {"dryRun": True, "budgetUsd": params.get("budget"), "creditsPerHour": per_hour,
                                      "creditsPerDay": per_hour * 24, "creditsPerHourAfter": per_hour})
            if method == "sessions.list":
                return _chats_answer(None)
            if method == deploy.SETTINGS_METHOD:  # a runtime without the settings list
                return _answer("unknown_method", None, "unknown method")
            raise AssertionError(f"unexpected gateway call {method} {params}")
        _cli.gateway_call = _gateway

    @staticmethod
    def _write_book(pkg_dir, book):
        (pkg_dir / book / "scanners").mkdir(parents=True)
        (pkg_dir / book / "runtime.yaml").write_text(BOOK_RUNTIME.format(book=book, upper=book.upper()))
        (pkg_dir / book / "scanners" / "scan.py").write_text("def scan(inputs, ctx):\n    return []\n")

    def _fork(self):
        dest, _info = deploy._fork.fork(deploy._pkg.load(self.template), self.root, owner=self.OWNER,
                                        simulation=True)
        return dest

    def _add_book(self, pkg_dir, book="swing"):
        self._write_book(pkg_dir, book)
        man = pkg_dir / "strategy.yaml"
        man.write_text(man.read_text() + BOOK.format(book=book, upper=book.upper(), share=0.34))

    def _main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                deploy._main(["deploy.py", *argv])
                code = 0
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def _plan(self):
        code, out, err = self._main("plan", "spider", "--budget", "1000")
        self._age(deploy.PLAN_MIN_GAP_S + 1)
        return code, out, err

    def _age(self, seconds):
        for rec in (self.root / deploy.PLAN_RECORD_DIR).glob("*.json"):
            data = json.loads(rec.read_text())
            data["at"] -= seconds
            rec.write_text(json.dumps(data))

    def _start(self):
        return self._main("create", "spider", "--simulation", "--user-said-yes", "--budget", "1000")

    def test_the_plan_quotes_the_users_edited_copy_and_the_yes_starts_that_copy(self):
        self._add_book(self._fork())
        code, out, err = self._plan()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.quotes, [self.FORK])
        self.assertIn(self.FORK, out)
        self.assertIn("30 credits an hour", out)
        code, _out, err = self._start()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.started, [(self.FORK, ["long", "short", "swing"])])

    def test_a_copy_edited_after_its_quote_starts_nothing(self):
        fork = self._fork()
        code, _out, err = self._plan()
        self.assertEqual(code, 0, err)
        self._add_book(fork)
        code, _out, err = self._start()
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_NO_PLAN]", err)
        self.assertIn("deploy.py plan spider --budget 1000", err)
        self.assertEqual(self.started, [])

    def test_a_copy_made_after_the_template_was_quoted_starts_nothing(self):
        code, _out, err = self._plan()
        self.assertEqual(code, 0, err)
        self._add_book(self._fork())
        code, _out, err = self._start()
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_NO_PLAN]", err)
        self.assertEqual(self.started, [])

    def test_an_edit_whose_new_quote_failed_starts_nothing(self):
        fork = self._fork()
        code, _out, err = self._plan()
        self.assertEqual(code, 0, err)
        self._add_book(fork)
        self.quote_fails = True
        code, out, _err = self._plan()
        self.assertEqual(code, deploy.EXIT_INTERNAL)
        self.assertEqual(out, "")
        code, _out, err = self._start()
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_NO_PLAN]", err)
        self.assertEqual(self.started, [])

    def test_with_no_copy_yet_the_template_is_quoted_and_the_yes_forks_it(self):
        code, out, err = self._plan()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.quotes, ["spider"])
        self.assertIn("20 credits an hour", out)
        code, _out, err = self._start()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.started, [(self.FORK, ["long", "short"])])


class ACatalogPlanStartsFromItsRecord(unittest.TestCase):
    """`start-plan` starts exactly the batch `plan` quoted, only after a later yes: on dev an agent ran
    `plan hawk` and started it in the same turn, reading "simulate hawk" as the yes."""

    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.root = Path(tmp)
        old = os.environ.get("SENPI_STRATEGIES_DIR")
        os.environ["SENPI_STRATEGIES_DIR"] = tmp
        self.addCleanup(lambda: os.environ.__setitem__("SENPI_STRATEGIES_DIR", old) if old is not None
                        else os.environ.pop("SENPI_STRATEGIES_DIR", None))
        self.calls = []
        orig = _cli.gateway_call
        self.addCleanup(lambda: setattr(_cli, "gateway_call", orig))
        orig_sleep = deploy._sleep
        self.addCleanup(lambda: setattr(deploy, "_sleep", orig_sleep))
        deploy._sleep = lambda s: None

        def _gateway(method, params=None, rpc_timeout_ms=None, timeout_s=None):
            params = dict(params or {})
            self.calls.append((method, params))
            if method == BATCH:
                if params.get("dryRun"):
                    return _batch_quote(params)
                return _answer("ok", {"requestId": params["requestId"], "dryRun": False, "rows": [
                    {"label": v["label"], "status": "starting"} for v in params["variants"]]})
            if method == "senpi.simulations.batchStatus":
                return _answer("ok", {"requestId": params["requestId"], "rows": [
                    {"label": "as-designed", "status": "started", "phase": "live", "simulationId": "simulation-1"}]})
            if method == "sessions.list":
                return _chats_answer(self.chats)
            if method == deploy.SETTINGS_METHOD:  # a runtime without the settings list
                return _answer("unknown_method", None, "unknown method")
            raise AssertionError(f"unexpected gateway call {method}")
        _cli.gateway_call = _gateway
        self.chats = None

    def _main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                deploy._main(["deploy.py", *argv])
                code = 0
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def _plan(self, *extra, age=None):
        code, _out, err = self._main("plan", "hawk", "--design", "d", "--trades", "t", *extra)
        self.assertEqual(code, 0, err)
        for rec in (self.root / deploy.PLAN_RECORD_DIR).glob("*.json"):
            data = json.loads(rec.read_text())
            data["at"] -= deploy.PLAN_MIN_GAP_S + 1 if age is None else age
            rec.write_text(json.dumps(data))

    def _starts(self):
        return [p for m, p in self.calls if m == BATCH and not p.get("dryRun")]

    def test_after_the_yes_it_starts_the_quoted_batch(self):
        self._plan("--variant", "pickier|scanner.inputs.minScore=7|pickier", "--variant", "lev3|leverage=3|less")
        code, out, err = self._main("start-plan", "hawk", "--user-said-yes")
        self.assertEqual(code, 0, err)
        [start] = self._starts()
        self.assertIs(start["userSaidYes"], True)
        self.assertEqual(start["strategy"], "hawk")
        self.assertEqual(start["budgetUsd"], 1000)
        self.assertEqual([v["settings"] for v in start["variants"]],
                         [{}, {"scanner.inputs.minScore": 7}, {"scanner.inputs.leverage": 3}])
        self.assertIn("as-designed: live (simulation-1)", out)

    def test_the_opening_request_is_not_the_yes(self):
        self.chats = [_chat(wrote_s_ago=40)]
        self._plan(age=30)
        code, _out, err = self._main("start-plan", "hawk", "--user-said-yes")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_NO_PLAN]", err)
        self.assertIn("end your turn", err)
        self.assertEqual(self._starts(), [])

    def test_the_same_quote_again_in_the_yes_turn_still_starts_it(self):
        self.chats = [_chat(wrote_s_ago=5)]
        self._plan(age=30)
        self._plan(age=0)
        code, _out, err = self._main("start-plan", "hawk", "--user-said-yes")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._starts()), 1)

    def test_a_different_quote_in_the_yes_turn_is_unseen(self):
        self.chats = [_chat(wrote_s_ago=5)]
        self._plan(age=30)
        self._plan("--variant", "lev3|leverage=3|less", age=0)
        code, _out, err = self._main("start-plan", "hawk", "--user-said-yes")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("end your turn", err)
        self.assertEqual(self._starts(), [])

    def test_a_yes_sent_right_after_the_quote_starts_it(self):
        self.chats = [_chat(wrote_s_ago=0)]
        self._plan(age=4)
        code, _out, err = self._main("start-plan", "hawk", "--user-said-yes")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._starts()), 1)

    def test_no_plan_no_start(self):
        code, _out, err = self._main("start-plan", "hawk", "--user-said-yes")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("deploy.py plan hawk", err)
        self.assertEqual(self.calls, [])

    def test_without_the_yes_flag_it_starts_nothing(self):
        self._plan()
        code, _out, err = self._main("start-plan", "hawk")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("E_NEEDS_USER_YES", err)
        self.assertEqual(self._starts(), [])

    def test_a_tapped_budget_choice_starts_at_that_budget(self):
        self._plan("--budget-choices", "100,500")
        code, _out, err = self._main("start-plan", "hawk", "--user-said-yes", "--budget", "500")
        self.assertEqual(code, 0, err)
        self.assertEqual(self._starts()[0]["budgetUsd"], 500)

    def test_an_unquoted_budget_starts_nothing(self):
        self._plan()
        code, _out, err = self._main("start-plan", "hawk", "--user-said-yes", "--budget", "250")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("--budget 250", err)
        self.assertEqual(self._starts(), [])

    def test_every_quoted_setting_of_a_variation_is_recorded_and_started(self):
        self._plan("--variant", "lev2-low|maxLeverage=2;minScore=3|leverage 2, lower score",
                   "--variant", "lev4-low|maxLeverage=4;minScore=3|leverage 4, lower score")
        rec = json.loads(next((self.root / deploy.PLAN_RECORD_DIR).glob("*.json")).read_text())
        self.assertEqual(rec["variants"], [{"label": "lev2-low", "settings": {"maxLeverage": 2, "scanner.inputs.minScore": 3}},
                                           {"label": "lev4-low", "settings": {"maxLeverage": 4, "scanner.inputs.minScore": 3}}])
        code, _out, err = self._main("start-plan", "hawk", "--user-said-yes")
        self.assertEqual(code, 0, err)
        self.assertEqual([v["settings"] for v in self._starts()[0]["variants"]],
                         [{}, {"maxLeverage": 2, "scanner.inputs.minScore": 3}, {"maxLeverage": 4, "scanner.inputs.minScore": 3}])

    def test_one_named_setting_starts_alone(self):
        code, _out, err = self._main("plan", "hawk", "--variant", "lev3|leverage=3|half the leverage")
        self.assertEqual(code, 0, err)
        rec = next((self.root / deploy.PLAN_RECORD_DIR).glob("*.json"))
        rec.write_text(json.dumps({**json.loads(rec.read_text()), "at": time.time() - deploy.PLAN_MIN_GAP_S - 1}))
        code, _out, err = self._main("start-plan", "hawk", "--user-said-yes")
        self.assertEqual(code, 0, err)
        self.assertEqual([v["settings"] for v in self._starts()[0]["variants"]], [{"scanner.inputs.leverage": 3}])

    def test_a_start_the_runtime_refuses_says_so_and_sends_the_agent_back_to_plan(self):
        self._plan()
        orig = _cli.gateway_call
        no_quote = ("[E_NO_QUOTE] Nothing was started: this box answered no quote of this exact batch in the last "
                    "6 hours. Quote it with these params and \"dryRun\": true, show the user, and end your turn.")
        _cli.gateway_call = lambda method, params=None, **kw: (
            _answer("refused", None, no_quote) if method == BATCH and not (params or {}).get("dryRun")
            else orig(method, params, **kw))
        code, _out, err = self._main("start-plan", "hawk", "--user-said-yes")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_NO_QUOTE]", err)
        self.assertIn("deploy.py plan hawk", err)
        self.assertNotIn("batch-wait", err)

    def _call_start(self, **params):
        body = {"requestId": "r-1", "strategy": "hawk", "budgetUsd": 1000, "dryRun": False, "userSaidYes": True,
                "variants": [{"label": "as-designed", "settings": {}}], **params}
        return self._main("call", "senpi.simulations.startBatch", "--params", json.dumps(body))

    def test_a_catalog_start_through_call_needs_its_plan_too(self):
        code, _out, err = self._call_start()
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_NO_PLAN]", err)
        self.assertIn("deploy.py start-plan hawk --user-said-yes", err)
        self.assertEqual(self.calls, [])

    def test_a_catalog_start_through_call_after_its_plan_is_sent(self):
        self._plan()
        code, _out, err = self._call_start()
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._starts()), 1)

    def test_one_variant_with_its_own_budget_needs_its_plan(self):
        code, _out, err = self._call_start(variants=[{"label": "own-budget", "budgetUsd": 999}])
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_NO_PLAN]", err)
        self.assertIn("`deploy.py plan hawk --budget 999`", err)
        self.assertIn("`deploy.py start-plan hawk --budget 999 --user-said-yes`", err)
        self.assertEqual(self.calls, [])

    def test_one_variant_with_its_own_budget_starts_after_a_plan_at_that_budget(self):
        self._plan("--budget", "999")
        code, _out, err = self._call_start(variants=[{"label": "own-budget", "budgetUsd": 999}])
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._starts()), 1)

    def test_variants_whose_budgets_differ_keep_their_path(self):
        code, _out, err = self._call_start(variants=[{"label": "a", "budgetUsd": 60},
                                                     {"label": "b", "budgetUsd": 80}])
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("no dry run of this exact batch", err)
        self.assertNotIn("deploy.py plan", err)

    def test_a_dry_run_through_call_needs_no_plan(self):
        code, _out, err = self._call_start(dryRun=True)
        self.assertEqual(code, 0, err)

    def _age_call_quotes(self):
        for rec in (self.root / deploy.PLAN_RECORD_DIR).glob("call-*.json"):
            rec.write_text(json.dumps({"at": time.time() - deploy.PLAN_MIN_GAP_S - 1}))

    def _variation_call(self, **params):
        body = {"requestId": "r-2", "parentId": "simulation-1", "budgetUsd": 1000, "dryRun": False,
                "userSaidYes": True, "variants": [{"label": "lev3", "settings": {"leverage": 3}}], **params}
        return self._main("call", "senpi.simulations.startBatch", "--params", json.dumps(body))

    def test_a_variation_of_a_running_simulation_starts_after_its_dry_run_in_an_earlier_turn(self):
        code, _out, err = self._variation_call(requestId="q-2", dryRun=True)
        self.assertEqual(code, 0, err)
        code, _out, err = self._variation_call()
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("same turn", err)
        self._age_call_quotes()
        code, _out, err = self._variation_call()
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._starts()), 1)

    def test_a_variation_of_a_running_simulation_without_its_dry_run_starts_nothing(self):
        code, _out, err = self._variation_call()
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_NO_PLAN]", err)
        self.assertIn('"dryRun": true', err)
        self.assertEqual(self._starts(), [])

    def test_budgets_that_differ_start_only_as_their_dry_run_quoted_them(self):
        self._plan()
        quoted = [{"label": "a", "budgetUsd": 60, "settings": {}}, {"label": "b", "budgetUsd": 80, "settings": {"leverage": 3}}]
        code, _out, err = self._call_start(variants=quoted)
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("no dry run of this exact batch", err)
        code, _out, err = self._call_start(variants=quoted, requestId="q-1", dryRun=True)
        self.assertEqual(code, 0, err)
        self._age_call_quotes()
        changed = [quoted[0], {**quoted[1], "budgetUsd": 1001}]
        code, _out, err = self._call_start(variants=changed)
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertEqual(self._starts(), [])
        code, _out, err = self._call_start(variants=quoted)
        self.assertEqual(code, 0, err)
        self.assertEqual([v["budgetUsd"] for v in self._starts()[0]["variants"]], [60, 80])

    @SMALL_BATCHES
    def test_more_than_five_simulations_through_call_are_refused_quote_or_start(self):
        ten = [{"label": f"v{i}", "settings": {"leverage": i + 1}} for i in range(10)]
        variation = {"requestId": "r-3", "parentId": "simulation-1", "budgetUsd": 1000, "dryRun": False,
                     "userSaidYes": True, "variants": ten}
        for call, cap in ((lambda: self._call_start(variants=ten), "at most 5"),
                          (lambda: self._call_start(variants=ten, dryRun=True), "at most 5"),
                          (lambda: self._main("call", "senpi.simulations.startBatch", "--params", json.dumps(variation)),
                           "at most 4")):
            code, _out, err = call()
            self.assertEqual(code, deploy.EXIT_CODES["refused"])
            self.assertIn("[E_BATCH_TOO_LARGE]", err)
            self.assertIn(cap, err)
            self.assertIn("second batch", err)
        self.assertEqual(self.calls, [])

    @SMALL_BATCHES
    def test_five_variations_of_a_running_simulation_through_call_are_refused(self):
        five = [{"label": f"v{i}", "settings": {"leverage": i + 1}} for i in range(5)]
        body = {"requestId": "r-5", "parentId": "simulation-1", "budgetUsd": 1000, "dryRun": True, "variants": five}
        code, _out, err = self._main("call", "senpi.simulations.startBatch", "--params", json.dumps(body))
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_BATCH_TOO_LARGE]", err)
        self.assertEqual(self.calls, [])

    def test_more_than_twenty_simulations_through_call_are_refused(self):
        many = [{"label": f"v{i}", "settings": {"leverage": 2}} for i in range(21)]
        code, _out, err = self._call_start(variants=many)
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_BATCH_TOO_LARGE]", err)
        self.assertIn("at most 20", err)
        self.assertEqual(self.calls, [])

    def test_nineteen_variations_start_as_one_batch_on_one_yes(self):
        self._plan(*NINETEEN)
        code, _out, err = self._main("start-plan", "hawk", "--user-said-yes")
        self.assertEqual(code, 0, err)
        [start] = self._starts()
        self.assertEqual([v["label"] for v in start["variants"]], ["as-designed"] + [f"v{i}" for i in range(1, 20)])

    def test_five_simulations_through_call_are_quoted(self):
        five = [{"label": f"v{i}", "settings": {"leverage": i + 1}} for i in range(5)]
        code, _out, err = self._call_start(variants=five, dryRun=True)
        self.assertEqual(code, 0, err)

    def test_the_plan_tells_the_agent_to_start_with_start_plan(self):
        _code, _out, err = self._main("plan", "hawk", "--design", "d", "--trades", "t")
        self.assertIn("deploy.py start-plan hawk --user-said-yes", err)
        self.assertNotIn("senpi.simulations.startBatch", err)


class ABareSettingNameIsWrittenAsItsFullKey(unittest.TestCase):
    """The runtime takes a setting only by its full path: on a test box `minScore=3` was refused as "not a
    setting of this strategy" and the agent spent turns finding `scanner.inputs.minScore`."""

    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.root = Path(tmp)

    def _pkg(self, extra_strategy=""):
        pkg = self.root / "dip"
        pkg.mkdir()
        (pkg / "runtime.yaml").write_text(RUNTIME_YAML.replace("  default_leverage: 3\n",
                                                               "  default_leverage: 3\n" + extra_strategy))
        return pkg

    def test_a_name_in_one_place_becomes_that_key(self):
        pkg = self._pkg()
        v = {"label": "a", "settings": {"minScore": 7, "default_leverage": 2, "exit.dsl_preset.phase1.max_loss_pct": 4}}
        self.assertEqual(deploy._full_setting_keys(str(pkg), v),
                         {"scanner.inputs.minScore": 7, "strategy.default_leverage": 2,
                          "exit.dsl_preset.phase1.max_loss_pct": 4})

    def test_a_name_in_two_places_is_refused_naming_both(self):
        pkg = self._pkg("  minScore: 4\n")
        with self.assertRaises(deploy.PlanInputError) as e:
            deploy._full_setting_keys(str(pkg), {"label": "a", "settings": {"minScore": 7}})
        self.assertIn("scanner.inputs.minScore, strategy.minScore", str(e.exception))

    def test_a_name_and_its_full_key_together_are_one_setting_set_twice(self):
        pkg = self._pkg()
        with self.assertRaises(deploy.PlanInputError) as e:
            deploy._full_setting_keys(str(pkg), {"label": "a", "settings": {"minScore": 7,
                                                                              "scanner.inputs.minScore": 6}})
        self.assertIn("set twice", str(e.exception))

    def test_a_name_in_no_place_or_off_disk_is_sent_as_given(self):
        pkg = self._pkg()
        self.assertEqual(deploy._full_setting_keys(str(pkg), {"label": "a", "settings": {"nope": 1}}), {"nope": 1})
        self.assertEqual(deploy._full_setting_keys("no-such-strategy-here", {"label": "a", "settings": {"minScore": 1}}),
                         {"minScore": 1})

    def test_a_refused_bare_name_names_its_full_form(self):
        hint = deploy._bare_key_hint([{"label": "a", "settings": {"minScore": 3}}],
                                     ["a: minScore: is not a setting of this strategy"])
        self.assertIn("scanner.inputs.minScore", hint)
        self.assertEqual(deploy._bare_key_hint([{"label": "a", "settings": {"scanner.inputs.x": 3}}],
                                               ["a: scanner.inputs.x: is not a setting"]), "")


if __name__ == "__main__":
    unittest.main()
