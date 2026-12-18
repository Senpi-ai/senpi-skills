#!/usr/bin/env python3
"""`deploy.py plan` quotes a strategy and its variations as simulations and prints the test plan the
agent relays as given: each variation carries every setting it changes, the plan carries the quoted credits an hour
on every budget it offers, ends on its closing question, and starts nothing.

    python3 -m pytest senpi-strategy-ops/tests/test_deploy_plan.py
"""
# Copyright 2026 Senpi (https://senpi.ai) — Apache-2.0
import contextlib
import io
import json
import os
import re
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
QUESTION = "Simulate these first, or take it live as it is now?"   # only with --or-live
START_THEM = "Start them?"
LIVE_COST = "Cost: $0.00 to run live. A live strategy uses no credits."
CODE_OFFER = "To read the code first, ask to see it: you get every file."
CAPABILITIES = {"simulationYesGate": True, "simulationBatchPackageDir": True}


def _answer(kind, payload=None, message=None):
    return {"kind": kind, "payload": payload, "message": message, "code": None, "rc": 0, "stderr": "",
            "argv": [], "elapsed": 0.1, "transport": None}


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


SIMULATIONS_OFF = ("strategy_list", "strategy_create_custom_strategy")


def _use_mcp(case, tools):
    """The account's Senpi MCP tools/list as `deploy.py` reads it, or the error reading it raises."""
    def _list_tools(self, timeout=12):
        if isinstance(tools, Exception):
            raise tools
        return list(tools)
    orig = deploy.MCPClient.list_tools
    case.addCleanup(lambda: setattr(deploy.MCPClient, "list_tools", orig))
    deploy.MCPClient.list_tools = _list_tools


def _write_pkg(root, name="dip-gift"):
    pkg = root / name
    pkg.mkdir()
    (pkg / "strategy.yaml").write_text(f"id: {name}\nname: {name}\n")
    (pkg / "runtime.yaml").write_text(RUNTIME_YAML)
    (pkg / "scanners").mkdir(exist_ok=True)
    (pkg / "scanners" / "scan.py").write_text("")
    return pkg


TWENTY = [x for i in range(1, 21) for x in ("--variant", f"v{i}|leverage={i + 10}|leverage {i + 10}")]

# The splitting into batches still runs past the per-batch limit (20); these tests pin the limit
# at the old 5 so they keep covering it with a small plan.
SMALL_BATCHES = mock.patch.multiple(deploy, PLAN_MAX_SIMULATIONS=5, PLAN_MAX_VARIATIONS=4)


# The row a user asks for when the strategy as it is should run beside its variations.
DESIGN_ROW = ("--variant", "as-designed|-|the strategy as it is")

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
                return _answer("ok", {"deploy": {"capabilities": CAPABILITIES}})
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
        orig_open = getattr(deploy, "_open_simulations", None)
        deploy._open_simulations = lambda: []
        self.addCleanup(lambda: setattr(deploy, "_open_simulations", orig_open))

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
        self.assertEqual(lines[0], "Test plan for hawk, on virtual money (nothing real moves): the 2 versions you "
                                   "asked for; the strategy as it is is not one of them (ask to add it).")
        self.assertEqual(lines[1], "1. pickier: pickier entries: score 7 instead of 5 (scanner.inputs.minScore = 7) · "
                                   "trades a few times a week · $1,000 · 10 credits an hour")
        self.assertTrue(lines[2].startswith("2. wider-stop: a looser stop"))
        self.assertTrue(lines[2].endswith(" · trades a few times a week · $1,000 · 10 credits an hour"))
        self.assertEqual(lines[3], "All 2: 20 credits an hour (480 a day). Nothing has started.")
        self.assertEqual(lines[4:], [LIVE_COST, START_THEM])

    NEXT_LINE = re.compile(r'^NEXT: call show_widget \{"widget_type":"simulation_approval",'
                           r'"proposal_id":"(sp_[0-9a-f]{16})"\} and end your turn\.$', re.M)

    def test_a_runtime_without_proposals_gets_no_proposal_id_and_no_next_line(self):
        code, out, err = self._catalog()
        self.assertEqual(code, 0, err)
        quotes = [p for m, p in self.calls if m == BATCH]
        self.assertTrue(quotes)
        self.assertTrue(all("proposalId" not in q for q in quotes))
        self.assertNotIn("NEXT:", out + err)

    @SMALL_BATCHES
    def test_with_proposals_every_batch_of_a_pass_carries_the_same_proposal_id_and_the_plan_names_it(self):
        with mock.patch.dict(CAPABILITIES, {"simulationProposals": True}):
            code, out, err = self._run("hawk", "--design", "d", "--trades", "t", *TWENTY)
        self.assertEqual(code, 0, err)
        quotes = [p for m, p in self.calls if m == BATCH]
        self.assertEqual(len(quotes), 4)
        ids = {q["proposalId"] for q in quotes}
        self.assertEqual(len(ids), 1)
        [pid] = ids
        self.assertRegex(pid, r"^sp_[0-9a-f]{16}$")
        self.assertEqual(self.NEXT_LINE.findall(out + err), [pid])
        self.assertTrue(all(q["dryRun"] is True for q in quotes))

    def test_with_a_card_the_plan_ends_on_the_card_and_never_says_to_show_the_text(self):
        with mock.patch.dict(CAPABILITIES, {"simulationProposals": True}):
            code, out, err = self._catalog()
        self.assertEqual(code, 0, err)
        self.assertNotIn("NEXT:", out)
        self.assertRegex(err.strip().splitlines()[-1], self.NEXT_LINE)
        self.assertNotIn("Show it and end your turn", err)
        self.assertIn("Call show_widget with the proposal_id on the last line before you write anything", err)
        self.assertIn("Showing it starts nothing, so show it even when they said not to start anything", err)

    def test_without_a_card_the_plan_still_says_to_show_it(self):
        code, out, err = self._catalog()
        self.assertEqual(code, 0, err)
        self.assertIn("Show it and end your turn", err)

    def test_each_plan_mints_its_own_proposal_id(self):
        with mock.patch.dict(CAPABILITIES, {"simulationProposals": True}):
            self._catalog()
            self._catalog("--new-request")
        ids = [p["proposalId"] for m, p in self.calls if m == BATCH]
        self.assertEqual(len(ids), 2)
        self.assertNotEqual(ids[0], ids[1])

    def test_a_plan_that_would_start_nothing_prints_no_next_line(self):
        self.batch = lambda params: _batch_quote(params, refuse="pickier")
        with mock.patch.dict(CAPABILITIES, {"simulationProposals": True}):
            code, out, err = self._catalog()
        self.assertNotEqual(code, 0)
        self.assertNotIn("NEXT: call show_widget", out + err)

    def test_a_variation_can_name_how_often_it_trades(self):
        code, out, err = self._run("hawk", "--design", "d", "--trades", "a few times a week",
                                   "--variant", "pickier|scanner.inputs.minScore=7|pickier entries|about once a week",
                                   "--variant", "ok|leverage=3|half leverage")
        self.assertEqual(code, 0, err)
        self.assertIn("1. pickier: pickier entries (scanner.inputs.minScore = 7) · trades about once a week · "
                      "$1,000 · 10 credits an hour", out)
        self.assertIn("2. ok: half leverage (scanner.inputs.leverage = 3) · trades a few times a week ·", out)

    def test_the_plan_starts_nothing(self):
        self._catalog()
        self.assertTrue(self.calls)
        for method, params in self.calls:
            self.assertNotIn("userSaidYes", params)
            if method in (BATCH, START):
                self.assertIs(params.get("dryRun"), True)

    def test_one_quote_carries_the_design_and_every_variation(self):
        self._catalog(*DESIGN_ROW)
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
        self.assertIn("1. lev2-low: leverage 2, lower score (scanner.inputs.maxLeverage = 2, scanner.inputs.minScore = 3) · trades t ·", out)
        self.assertIn("2. lev3-low: leverage 3, lower score (scanner.inputs.maxLeverage = 3, scanner.inputs.minScore = 3) · trades t ·", out)
        [quote] = [p for m, p in self.calls if m == BATCH]
        self.assertEqual([v["settings"] for v in quote["variants"]],
                         [{"scanner.inputs.maxLeverage": 2, "scanner.inputs.minScore": 3}, {"scanner.inputs.maxLeverage": 3, "scanner.inputs.minScore": 3}])

    def test_one_simulation_with_two_settings_shows_both(self):
        code, out, err = self._run("hawk", "--variant", "lev2-low|maxLeverage=2;minScore=3|a calmer entry")
        self.assertEqual(code, 0, err)
        self.assertTrue(out.startswith("Simulation of hawk, on virtual money (nothing real moves): lev2-low: a calmer "
                                       "entry (scanner.inputs.maxLeverage = 2, scanner.inputs.minScore = 3) · $1,000"), out)

    def test_a_value_with_a_comma_stays_one_setting(self):
        code, out, err = self._run("hawk", "--variant", "majors|scanner.inputs.coins=BTC,ETH;maxLeverage=2|majors only")
        self.assertEqual(code, 0, err)
        [quote] = [p for m, p in self.calls if m == BATCH]
        self.assertEqual([v["settings"] for v in quote["variants"]],
                         [{"scanner.inputs.coins": "BTC,ETH", "scanner.inputs.maxLeverage": 2}])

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
        self.assertEqual(lines[2:], [LIVE_COST, "Which budget?"])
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
        self.assertIn("is simulation 1: name it 'baseline|-|the strategy as it is'", err)
        self.assertEqual(self.calls, [])

    def test_one_simulation_needs_no_design_or_trades(self):
        code, out, err = self._run("hawk")
        self.assertEqual(code, 0, err)
        self.assertEqual(out.strip().splitlines()[0], "Simulation of hawk, on virtual money (nothing real moves): "
                                                      "$1,000 · 10 credits an hour (240 a day). Nothing has started.")

    def test_a_catalog_strategy_quoted_alone_says_what_the_test_is(self):
        # A catalog pick reaches plan from discover, without the author skill that describes the test.
        _, _, err = self._run("hawk")
        self.assertIn("`deploy.py settings hawk` lists its settings", err)
        self.assertIn("--variant 'Control|-|the strategy as it is'", err)
        # One order, not two: the test comes first, and showing this plan is tied to an ask for this simulation.
        self.assertLess(err.index("do not show this plan"), err.index("Show it and end your turn"))
        self.assertIn('("simulate hawk", "simulate hawk with $50"), one simulation is what they asked for: Show it',
                      err)
        # Not when the plan already holds versions, or quotes a package of the user's own.
        self.assertNotIn("three to ten variations", self._catalog()[2])
        self.assertNotIn("three to ten variations", self._run(str(_write_pkg(self.root)))[2])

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

    def _two_books_on_disk(self):
        pkg = self.root / "two-books"
        pkg.mkdir()
        (pkg / "strategy.yaml").write_text("id: two-books\nname: two-books\ninstances:\n"
                                           "  - name: swing\n    runtime: swing/runtime.yaml\n"
                                           "  - name: scalp\n    runtime: scalp/runtime.yaml\n")
        for book, stop in (("swing", 12.0), ("scalp", 3)):
            (pkg / book / "scanners").mkdir(parents=True)
            (pkg / book / "scanners" / "scan.py").write_text("")
            (pkg / book / "runtime.yaml").write_text(RUNTIME_YAML.replace("max_loss_pct: 6", f"max_loss_pct: {stop}"))
        return pkg

    def test_one_stop_that_tightens_one_book_and_loosens_the_other_is_refused_naming_each_books_stop(self):
        books = [str(self._two_books_on_disk())]
        self.settings = _answer("ok", {"source": "catalog hawk", "legs": ["swing", "scalp"], "settings": [
            {"key": "exit.dsl_preset.phase1.max_loss_pct", "label": "stop", "changesScanner": False,
             "values": {"swing": 12, "scalp": 3}}]})
        for source in books + [LISTED_ONLY]:
            self.calls.clear()
            code, out, err = self._run(source, "--design", "d", "--trades", "t",
                                       "--variant", "tighter-stop|exit.dsl_preset.phase1.max_loss_pct=6|half the stop",
                                       "--variant", "lev-3|strategy.default_leverage=2|lower leverage")
            self.assertEqual(code, deploy.EXIT_CODES["refused"], (source, err))
            self.assertIn("each book has its own exit.dsl_preset.phase1.max_loss_pct (", err)
            for moved in ("swing 12 to 6", "scalp 3 to 6", "up for one book and down for another"):
                self.assertIn(moved, err)
            self.assertEqual(out, "")
            self.assertEqual([m for m, _p in self.calls if m != deploy.SETTINGS_METHOD], [], source)

    def test_one_stop_below_every_books_own_is_quoted(self):
        code, _out, err = self._run(str(self._two_books_on_disk()), "--design", "d", "--trades", "t",
                                    "--variant", "tight|exit.dsl_preset.phase1.max_loss_pct=2|2% on both",
                                    "--variant", "lev-2|strategy.default_leverage=2|lower leverage")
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
        self.assertEqual(lines[1:], [LIVE_COST, "Start it?"])
        [quote] = [p for m, p in self.calls if m == BATCH]
        self.assertEqual([v["settings"] for v in quote["variants"]], [{"exit.dsl_preset.phase1.max_loss_pct": 4}])

    def test_nineteen_variations_and_the_design_are_one_plan_quoted_in_one_batch(self):
        code, out, err = self._run("hawk", "--design", "d", "--trades", "t", *TWENTY[:38], *DESIGN_ROW)
        self.assertEqual(code, 0, err)
        quotes = [p for m, p in self.calls if m == BATCH]
        self.assertEqual([len(q["variants"]) for q in quotes], [20])
        self.assertTrue(quotes[0]["dryRun"] is True)
        self.assertEqual([v["label"] for v in quotes[0]["variants"]], ["as-designed"] + [f"v{i}" for i in range(1, 20)])
        self.assertNotIn("batches of up to", out)

    def test_twenty_variations_and_the_design_are_quoted_in_two_batches_of_up_to_twenty(self):
        code, out, err = self._run("hawk", "--design", "d", "--trades", "t", *TWENTY, *DESIGN_ROW)
        self.assertEqual(code, 0, err)
        quotes = [p for m, p in self.calls if m == BATCH]
        self.assertEqual([len(q["variants"]) for q in quotes], [20, 1])
        self.assertIn("in 2 batches of up to 20", out)

    @SMALL_BATCHES
    def test_twenty_variations_are_one_plan_quoted_in_four_batches(self):
        code, out, err = self._run("hawk", "--design", "d", "--trades", "t", *TWENTY)
        self.assertEqual(code, 0, err)
        quotes = [p for m, p in self.calls if m == BATCH]
        self.assertEqual([len(q["variants"]) for q in quotes], [5, 5, 5, 5])
        self.assertTrue(all(q["dryRun"] is True for q in quotes))
        labels = [v["label"] for q in quotes for v in q["variants"]]
        self.assertEqual(labels, [f"v{i}" for i in range(1, 21)])
        self.assertEqual(len({q["requestId"] for q in quotes}), 4)
        lines = out.strip().splitlines()
        self.assertEqual(lines[0], "Test plan for hawk, on virtual money (nothing real moves): the 20 versions you "
                                   "asked for; the strategy as it is is not one of them (ask to add it).")
        self.assertEqual(lines[1], "- scanner.inputs.leverage 11–30 in steps of 1 · 20 versions · trades t · $1,000 each · "
                                   "10 credits an hour each")
        self.assertEqual(lines[2], "All 20: 200 credits an hour (4800 a day). Nothing has started.")
        self.assertEqual(lines[3], "They start together after one yes, in 4 batches of up to 5.")
        self.assertEqual(lines[4:], [LIVE_COST, START_THEM])

    @SMALL_BATCHES
    def test_twenty_variations_and_the_design_are_one_plan_quoted_in_five_batches(self):
        code, out, err = self._run("hawk", "--design", "d", "--trades", "t", *TWENTY, *DESIGN_ROW)
        self.assertEqual(code, 0, err)
        quotes = [p for m, p in self.calls if m == BATCH]
        self.assertEqual([len(q["variants"]) for q in quotes], [5, 5, 5, 5, 1])
        self.assertTrue(all(q["dryRun"] is True for q in quotes))
        labels = [v["label"] for q in quotes for v in q["variants"]]
        self.assertEqual(labels, ["as-designed"] + [f"v{i}" for i in range(1, 21)])
        self.assertEqual(len({q["requestId"] for q in quotes}), 5)
        lines = out.strip().splitlines()
        self.assertEqual(lines[0], "Test plan for hawk, on virtual money (nothing real moves): 21 versions: 20 "
                                   "variations plus as-designed, the strategy as it is.")
        self.assertEqual(lines[1], "1. as-designed (as designed): d · trades t · $1,000 · 10 credits an hour")
        self.assertEqual(lines[2], "- scanner.inputs.leverage 11–30 in steps of 1 · 20 versions · trades t · $1,000 each · "
                                   "10 credits an hour each")
        self.assertEqual(lines[3], "All 21: 210 credits an hour (5040 a day). Nothing has started.")
        self.assertEqual(lines[4], "They start together after one yes, in 5 batches of up to 5.")
        self.assertEqual(lines[5:], [LIVE_COST, START_THEM])

    def _variants(self, n, key="exit.stop", start=4):
        return [x for i in range(n) for x in ("--variant", f"v{i + 1}|{key}={start + i}|stop {start + i}")]

    def test_up_to_five_rows_keep_one_line_per_simulation(self):
        code, out, err = self._run("hawk", "--design", "d", "--trades", "t", *self._variants(5))
        self.assertEqual(code, 0, err)
        lines = out.strip().splitlines()
        self.assertEqual(len(lines), 9)     # head + 5 rows + total + live cost + question
        self.assertEqual(lines[5], "5. v5: stop 8 (exit.stop = 8) · trades t · $1,000 · 10 credits an hour")
        self.assertFalse(any(ln.startswith("- ") for ln in lines))

    def test_six_rows_are_summarised_by_setting_group_not_listed(self):
        # The design row counts as a row only when it is there: here the user asked for it.
        code, out, err = self._run("hawk", "--design", "d", "--trades", "t", *self._variants(5),
                                   "--variant", "standard|-|the strategy as it is")
        self.assertEqual(code, 0, err)
        lines = out.strip().splitlines()
        self.assertEqual(lines[0], "Test plan for hawk, on virtual money (nothing real moves): 6 versions: 5 "
                                   "variations plus standard, the strategy as it is.")
        self.assertEqual(lines[1], "1. standard (as designed): d · trades t · $1,000 · 10 credits an hour")
        self.assertEqual(lines[2], "- exit.stop 4–8 in steps of 1 · 5 versions · trades t · $1,000 each · "
                                   "10 credits an hour each")
        self.assertEqual(lines[3], "All 6: 60 credits an hour (1440 a day). Nothing has started.")
        self.assertEqual(lines[-1], START_THEM)
        self.assertNotIn("v3", out)

    def test_identical_copies_in_a_long_plan_get_one_line_of_their_own(self):
        code, out, err = self._run("hawk", "--design", "d", "--trades", "t", *self._variants(4),
                                   "--variant", "standard|-|the strategy as it is",
                                   "--variant", "standard-copy-2|-|noise", "--variant", "standard-copy-3|-|noise")
        self.assertEqual(code, 0, err)
        lines = out.strip().splitlines()
        self.assertEqual(lines[0], "Test plan for hawk, on virtual money (nothing real moves): 7 versions: 4 "
                                   "variations and 2 identical copies of standard, plus standard, the strategy "
                                   "as it is.")
        self.assertEqual(self._groups(out), [
            "- exit.stop 4–7 in steps of 1 · 4 versions · trades t · $1,000 each · 10 credits an hour each",
            "- identical copies of standard, measure run-to-run noise · 2 versions · trades t · $1,000 each · "
            "10 credits an hour each"])
        self.assertIn("All 7: 70 credits an hour", out)
        self.assertNotIn("- : ", out)

    def test_each_group_of_settings_gets_its_own_line_and_a_list_when_not_a_range(self):
        args = (*self._variants(3), "--variant", "a|risk.lev=2|l", "--variant", "b|risk.lev=5|l",
                "--variant", "c|exit.stop=3;risk.lev=9|both")
        code, out, err = self._run("hawk", "--design", "d", "--trades", "t", *args)
        self.assertEqual(code, 0, err)
        groups = [ln for ln in out.splitlines() if ln.startswith("- ")]
        self.assertEqual(groups, [
            "- exit.stop 4–6 in steps of 1 · 3 versions · trades t · $1,000 each · 10 credits an hour each",
            "- risk.lev 2, 5 · 2 versions · trades t · $1,000 each · 10 credits an hour each",
            "- exit.stop/risk.lev: 3/9 · 1 version · trades t · $1,000 each · "
            "10 credits an hour each"])
        self.assertIn("All 6: 60 credits an hour (1440 a day)", out)

    def _plan6(self, *variants, extra=()):
        """A plan of the variations plus the design row the user asked for, so five variations are six rows
        and print one line per group."""
        return self._run("hawk", "--design", "d", "--trades", "t", *extra, *variants, *DESIGN_ROW)

    @staticmethod
    def _v(label, settings, pace=None):
        return ("--variant", f"{label}|{settings}|x" + (f"|{pace}" if pace else ""))

    def _groups(self, out):
        return [ln for ln in out.splitlines() if ln.startswith("- ")]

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

    def test_two_books_say_each_version_starts_that_many_simulations(self):
        code, out, err = self._run("hawk", "--design", "d", "--trades", "t", *self._variants(5))
        self.assertEqual(code, 0, err)
        out2 = deploy.render_plan("hawk", "d", "t", [deploy.parse_plan_variant(f"v{i}|a={i}|x") for i in range(5)],
                                  {1000.0: ([10.0] * 5, 50)}, books=["fast", "slow"])
        self.assertIn("so each version below starts 2 simulations.", out2)
        self.assertIn("All 5 versions × 2 books = 10 simulations: 50 credits an hour (1200 a day).", out2)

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
        code, out, err = self._run("hawk", "--design", "d", "--trades", "t", *self._variants(6))
        self.assertEqual(code, 0, err)
        self.assertIn("6 versions · trades t · $1,000 each · 10–15 credits an hour each", out)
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
    def test_five_variations_fill_two_batches_and_the_design_is_only_in_the_first(self):
        five = [x for i in range(1, 6) for x in ("--variant", f"v{i}|leverage={i + 10}|lev")]
        code, out, err = self._run("hawk", "--design", "d", "--trades", "t", *five, *DESIGN_ROW)
        self.assertEqual(code, 0, err)
        quotes = [p for m, p in self.calls if m == BATCH]
        self.assertEqual([[v["label"] for v in q["variants"]] for q in quotes],
                         [["as-designed", "v1", "v2", "v3", "v4"], ["v5"]])
        self.assertIn("All 6: 60 credits an hour (1440 a day). Nothing has started.", out)
        self.assertIn("in 2 batches of up to 5.", out)

    def test_four_variations_stay_one_batch_with_no_batch_line(self):
        four = [x for i in range(1, 5) for x in ("--variant", f"v{i}|leverage={i + 10}|lev")]
        code, out, err = self._run("hawk", "--design", "d", "--trades", "t", *four)
        self.assertEqual(code, 0, err)
        self.assertEqual(len([p for m, p in self.calls if m == BATCH]), 1)
        self.assertNotIn("batches", out)

    def test_a_refusal_in_any_batch_refuses_the_whole_plan(self):
        self.batch = lambda params: _batch_quote(params, refuse="v17")
        code, out, err = self._run("hawk", "--design", "d", "--trades", "t", *TWENTY)
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertEqual(out, "")
        self.assertIn("v17: unknown setting key", err)
        self.assertEqual(list((self.root / deploy.PLAN_RECORD_DIR).glob("*.json")), [])

    @SMALL_BATCHES
    def test_a_quote_that_fails_in_a_later_batch_leaves_nothing_to_start(self):
        self.batch = lambda params: (_answer("timeout", None, "the gateway did not answer in 40s")
                                     if params["requestId"].endswith("-3") else _batch_quote(params))
        code, out, err = self._run("hawk", "--design", "d", "--trades", "t", *TWENTY)
        self.assertEqual(code, deploy.EXIT_INTERNAL)
        self.assertEqual(out, "")
        self.assertEqual(list((self.root / deploy.PLAN_RECORD_DIR).glob("*.json")), [])

    def test_a_label_with_percent_or_spaces_is_converted_and_the_quote_and_record_use_it(self):
        code, out, err = self._run("hawk", "--design", "d", "--trades", "t",
                                   "--variant", "stop-4%|leverage=4|stop at 4%",
                                   "--variant", "stop 5 %|leverage=6|stop at 5%")
        self.assertEqual(code, 0, err)
        [quote] = [p for m, p in self.calls if m == BATCH]
        self.assertEqual([v["label"] for v in quote["variants"]], ["stop-4pct", "stop-5-pct"])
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

    def test_labels_that_differ_only_in_case_are_refused_before_any_quote(self):
        code, _out, err = self._run("hawk", "--design", "d", "--trades", "t", *TWENTY[:8],
                                    "--variant", "V1|leverage=99|again")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("each variation needs its own label", err)
        self.assertEqual(self.calls, [])

    @SMALL_BATCHES
    def test_every_budget_choice_quotes_every_batch(self):
        code, out, err = self._run("hawk", "--design", "d", "--trades", "t", *TWENTY, "--budget-choices", "100,500")
        self.assertEqual(code, 0, err)
        self.assertEqual(sorted(p["budgetUsd"] for m, p in self.calls if m == BATCH), [100] * 4 + [500] * 4)
        self.assertIn("$100 (10 credits an hour each, 200 an hour for all 20, 4800 a day)", out)
        self.assertIn("They start together after one yes, in 4 batches of up to 5.", out)

    @SMALL_BATCHES
    def test_the_users_own_package_still_takes_at_most_four_variations(self):
        pkg = self.root / "dip-gift"
        pkg.mkdir()
        five = [x for i in range(1, 6) for x in ("--variant", f"v{i}|leverage={i + 10}|lev")]
        code, _out, err = self._run(str(pkg), "--design", "d", "--trades", "t", *five)
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("up to 4 variations", err)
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

    def test_with_simulations_off_plan_quotes_nothing_and_offers_live(self):
        _use_mcp(self, SIMULATIONS_OFF)
        code, out, err = self._catalog()
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertEqual(out, "")
        self.assertIn("[E_SIMULATIONS_OFF]", err)
        self.assertIn("`deploy.py create hawk --budget <usd>`", err)
        self.assertEqual(self.calls, [])
        self.assertEqual(list(self.root.glob(f"{deploy.PLAN_RECORD_DIR}/*.json")), [])

    def test_when_the_mcp_cannot_be_read_plan_quotes_nothing(self):
        _use_mcp(self, OSError("connection refused"))
        code, out, err = self._run("hawk")
        self.assertEqual(code, deploy.EXIT_INTERNAL)
        self.assertEqual(out, "")
        self.assertIn("connection refused", err)
        self.assertIn("`deploy.py create hawk --budget <usd>`", err)
        self.assertEqual(self.calls, [])

    def test_with_simulations_on_plan_quotes(self):
        code, _out, err = self._run("hawk")
        self.assertEqual(code, 0, err)
        self.assertNotIn("E_SIMULATIONS_OFF", err)

    def test_budget_choices_each_carry_their_quoted_cost(self):
        code, out, err = self._catalog("--budget-choices", "100,500,1000")
        self.assertEqual(code, 0, err)
        self.assertIn("1. pickier: pickier entries: score 7 instead of 5 (scanner.inputs.minScore = 7) · trades a "
                      "few times a week\n", out)
        self.assertIn("Budget each: $100 (10 credits an hour each, 20 an hour for all 2, 480 a day) · $500 (10 "
                      "credits an hour each", out)
        self.assertIn("· $1,000 (10 credits an hour each", out)
        self.assertIn("Nothing starts until you pick one.", out)
        self.assertEqual(sorted(p["budgetUsd"] for m, p in self.calls if m == BATCH), [100, 500, 1000])
        self.assertEqual(out.strip().splitlines()[-1], "Which budget?")

    def test_a_test_the_user_did_not_ask_for_offers_live_too(self):
        # A user who asked for simulations has chosen them, so the plan asks only to start. --or-live is
        # the agent saying the test is its own proposal and the user has said neither simulate nor live.
        code, out, err = self._catalog("--or-live")
        self.assertEqual(code, 0, err)
        self.assertEqual(out.strip().splitlines()[-2:], [LIVE_COST, QUESTION])

    def test_budget_choices_offer_live_only_with_or_live(self):
        code, out, err = self._catalog("--budget-choices", "100,500,1000", "--or-live")
        self.assertEqual(code, 0, err)
        self.assertEqual(out.strip().splitlines()[-1], "Which budget? Or take it live as it is now?")

    def test_a_named_budget_is_quoted_at_that_budget(self):
        code, out, err = self._catalog("--budget", "250")
        self.assertEqual(code, 0, err)
        self.assertIn("· $250 · 10 credits an hour", out)
        self.assertIn("All 2: 20 credits an hour (480 a day).", out)
        self.assertEqual([p["budgetUsd"] for m, p in self.calls if m == BATCH], [250])

    def test_the_users_own_package_is_quoted_as_one_batch_of_the_design_and_its_variations(self):
        pkg = _write_pkg(self.root)
        code, out, err = self._run(str(pkg), "--design", "buys BTC and ETH dips in an uptrend",
                                   "--trades", "1 to 3 times a week", *self.VARIANTS)
        self.assertEqual(code, 0, err)
        self.assertEqual([m for m, _p in self.calls if m == START], [])
        [quote] = [p for m, p in self.calls if m == BATCH]
        self.assertIs(quote["dryRun"], True)
        self.assertEqual(quote["packageDir"], str(pkg))
        self.assertEqual([v["label"] for v in quote["variants"]], ["as-designed", "pickier", "wider-stop"])
        self.assertIn("Test plan for dip-gift, on virtual money", out)
        self.assertIn("All 3: 30 credits an hour (720 a day).", out)
        self.assertEqual(out.strip().splitlines()[-1], START_THEM)

    def test_only_a_plan_of_the_users_own_package_offers_its_code(self):
        pkg = _write_pkg(self.root)
        _, out, err = self._run(str(pkg), "--design", "d", "--trades", "t", *self.VARIANTS)
        self.assertEqual(out.strip().splitlines()[-3:], [CODE_OFFER, LIVE_COST, START_THEM])
        self.assertIn(f"An ask to see the code is not a yes: show every file of {pkg} in full", err)
        _, out, err = self._catalog()
        self.assertNotIn(CODE_OFFER, out)
        self.assertNotIn("An ask to see the code", err)

    def _two_book_quote(self):
        self.start = _answer("ok", {"dryRun": True, "budgetUsd": 1000, "creditsPerHour": 20, "creditsPerDay": 480,
                                    "creditsPerHourAfter": 60,
                                    "instances": [{"name": "long"}, {"name": "short"}]})

    def _package(self, pkg_id, books):
        pkg = self.root / pkg_id
        pkg.mkdir()
        (pkg / "strategy.yaml").write_text(
            f"id: {pkg_id}\nversion: 1.0.0\ninstances:\n"
            + "".join(f"  - name: {b}\n    runtime: {b}/runtime.yaml\n" for b in books))
        return pkg

    def _open(self, rows):
        orig = deploy._open_simulations
        deploy._open_simulations = lambda: rows
        self.addCleanup(lambda: setattr(deploy, "_open_simulations", orig))

    def test_a_hand_off_plan_quotes_its_batch_forked_from_the_source(self):
        code, _out, err = self._catalog("--forked-from", " 6f1c2b7e-3d4a-4b8e-9a10-0c5d7e2f1a99 ")
        self.assertEqual(code, 0, err)
        [quote] = [p for m, p in self.calls if m == BATCH]
        self.assertEqual(quote["forkedFrom"], "6f1c2b7e-3d4a-4b8e-9a10-0c5d7e2f1a99")
        self.assertNotIn("forkOf", quote)

    def test_without_forked_from_the_quote_has_no_forked_from_key(self):
        self._catalog()
        [quote] = [p for m, p in self.calls if m == BATCH]
        self.assertEqual(set(quote), {"requestId", "strategy", "budgetUsd", "dryRun", "variants"})

    def test_a_blank_forked_from_is_refused_before_any_quote(self):
        code, out, err = self._catalog("--forked-from", "  ")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("--forked-from needs the id of the strategy", err)
        self.assertEqual(out, "")
        self.assertEqual(self.calls, [])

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
            id=Path(arg).name, version="1.0.0", manifest={}, catalog={}, dir=deploy._pkg.resolve_pkg_dir(arg),
            instances=[types.SimpleNamespace(name=n) for n in self.instances])
        deploy._fork_for_deploy = lambda p, a, log: p
        deploy.outside_durable_root = lambda p, cmd, simulation=False, **k: None
        deploy.full_validate = lambda p: []
        deploy.start_request_ids_supported = lambda log, as_json=False: True
        orig_sleep = deploy._sleep
        self.addCleanup(lambda: setattr(deploy, "_sleep", orig_sleep))
        deploy._sleep = lambda s: None

        def _gateway(method, params=None, rpc_timeout_ms=None, timeout_s=None):
            if method == HEALTH:
                return _answer("ok", {"deploy": {"capabilities": CAPABILITIES}})
            if method == BATCH and (params or {}).get("dryRun") is True:
                self.quotes.append((method, dict(params)))
                if self.quote_fails:
                    return _answer("error", None, "simulation-service is temporarily unavailable")
                return _batch_quote(params)
            if method == BATCH:
                self.started.append((params["packageDir"], params["budgetUsd"]))
                return _answer("ok", {"requestId": params["requestId"], "dryRun": False, "rows": []})
            if method == "senpi.simulations.batchStatus":
                return _answer("ok", {"requestId": params["requestId"], "rows": [
                    {"label": "as-designed", "status": "started", "phase": "live"}]})
            if method == deploy.SETTINGS_METHOD:  # a runtime without the settings list
                return {"kind": "unknown_method", "payload": None, "message": "unknown method", "code": None,
                        "rc": 0, "stderr": "", "argv": [], "elapsed": 0.1, "transport": None}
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

    def _plan(self, *extra, ref=None):
        code, _out, err = self._main("plan", ref or str(self.pkg_dir), *extra)
        self.assertEqual(code, 0, err)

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

    def test_a_local_plan_without_forked_from_starts_by_directory_or_as_a_named_copy(self):
        self._plan()
        code, _out, err = self._main("create", str(self.pkg_dir), "--simulation", "--user-said-yes")
        self.assertEqual(code, 0, err)
        self._plan()
        code, _out, err = self._main("create", str(self.pkg_dir), "--simulation", "--user-said-yes",
                                     "--name", "Mine", "--fork-of", "6f1c2b7e-3d4a-4b8e-9a10-0c5d7e2f1a99")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.started), 2)

    def test_a_budget_choice_the_plan_quoted_starts(self):
        self._plan("--budget-choices", "100,500")
        code, _out, err = self._main("create", str(self.pkg_dir), "--simulation", "--user-said-yes",
                                     "--budget", "500")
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
            (pkg / book / "scanners").mkdir(exist_ok=True)
            (pkg / book / "scanners" / "scan.py").write_text("")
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
        code, _out, err = self._main("create", str(self.pkg_dir), "--simulation", "--user-said-yes")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_NO_PLAN]", err)
        self.assertEqual(self.started, [])

    def test_a_live_create_is_untouched(self):
        code, _out, err = self._main("create", str(self.pkg_dir), "--budget", "50")
        self.assertNotIn("E_NO_PLAN", err)


class ACopyKeepsItsPlansSource(unittest.TestCase):
    """`deploy.py fork` of a package whose plan on record carries --forked-from must carry the same
    --fork-of, so every variation copy records that strategy as its parent."""

    def setUp(self):
        AStartNeedsItsPlan.setUp(self)
        self.forked = []
        orig = deploy.cmd_fork
        self.addCleanup(lambda: setattr(deploy, "cmd_fork", orig))
        deploy.cmd_fork = lambda p, a, log: self.forked.append((a.name, a.fork_of)) or 0

    _main = AStartNeedsItsPlan._main
    _plan = AStartNeedsItsPlan._plan

    VARIANTS = ("--design", "d", "--trades", "t",
                "--variant", "pickier|scanner.inputs.minScore=7|pickier entries: score 7 instead of 5",
                "--variant", "wider-stop|exit.dsl_preset.phase1.max_loss_pct=9|a looser stop: 9% instead of 6%")

    def test_a_copy_named_for_a_plan_variation_without_the_plans_fork_of_is_refused(self):
        self._plan(*self.VARIANTS, "--forked-from", "6f1c2b7e-3d4a-4b8e-9a10-0c5d7e2f1a99")
        code, _out, err = self._main("fork", str(self.pkg_dir), "--name", "pickier")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[INVALID_REQUEST] Nothing was written", err)
        self.assertIn("pickier is a variation of the plan for dip-gift", err)
        self.assertIn('re-run this command with --fork-of 6f1c2b7e-3d4a-4b8e-9a10-0c5d7e2f1a99 --name "<their words>"', err)
        code, _out, err = self._main("fork", str(self.pkg_dir), "--name", "Wider Stop")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        code, _out, err = self._main("fork", str(self.pkg_dir), "--name", "pickier", "--fork-of", "simulation-9")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertEqual(self.forked, [])
        code, _out, err = self._main("fork", str(self.pkg_dir), "--name", "pickier", "--fork-of", "6f1c2b7e-3d4a-4b8e-9a10-0c5d7e2f1a99")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.forked, [("pickier", "6f1c2b7e-3d4a-4b8e-9a10-0c5d7e2f1a99")])

    def test_an_unrelated_copy_of_a_planned_package_is_untouched(self):
        self._plan(*self.VARIANTS, "--forked-from", "6f1c2b7e-3d4a-4b8e-9a10-0c5d7e2f1a99")
        code, _out, err = self._main("fork", str(self.pkg_dir), "--name", "Weekend Experiment")
        self.assertEqual(code, 0, err)
        code, _out, err = self._main("fork", str(self.pkg_dir), "--name", "Weekend Experiment",
                                     "--fork-of", "simulation-9")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.forked, [("Weekend Experiment", None), ("Weekend Experiment", "simulation-9")])

    def test_a_copy_with_no_plan_or_a_plan_without_forked_from_is_untouched(self):
        code, _out, err = self._main("fork", str(self.pkg_dir), "--name", "pickier")
        self.assertEqual(code, 0, err)
        self._plan(*self.VARIANTS)
        code, _out, err = self._main("fork", str(self.pkg_dir), "--name", "pickier")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.forked), 2)

    def test_a_stale_plan_does_not_bind_a_copy(self):
        self._plan(*self.VARIANTS, "--forked-from", "6f1c2b7e-3d4a-4b8e-9a10-0c5d7e2f1a99")
        rec = deploy._plan_record_path(str(self.pkg_dir))
        rec.write_text(json.dumps({**json.loads(rec.read_text()), "at": time.time() - deploy.PLAN_RECORD_TTL_S - 1}))
        code, _out, err = self._main("fork", str(self.pkg_dir), "--name", "pickier")
        self.assertEqual(code, 0, err)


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
    """`plan spider` of a catalog template of several wallets quotes the user's fork of it, edits and all,
    and the yes starts that fork. On dev the user's fork had a third book: `plan spider` quoted the two-book
    template at 20 credits an hour, and the yes started the fork's three simulations at 30."""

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
        deploy.run_deploy = lambda p, a, log: self.fail("a simulation start never runs the deploy verb")
        deploy.ensure_pkg = lambda arg, ref, log: deploy._pkg.load(arg)
        deploy.full_validate = lambda p: []
        deploy.start_request_ids_supported = lambda log, as_json=False: True
        deploy.revalidate = lambda dirs, log, measure=False: (True, "", False, None)
        deploy._username = lambda: self.OWNER
        orig_sleep = deploy._sleep
        self.addCleanup(lambda: setattr(deploy, "_sleep", orig_sleep))
        deploy._sleep = lambda s: None

        def _gateway(method, params=None, rpc_timeout_ms=None, timeout_s=None):
            if method == HEALTH:
                return _answer("ok", {"deploy": {"capabilities": CAPABILITIES}})
            if method == BATCH and (params or {}).get("dryRun") is True:
                self.quotes.append(Path(params["packageDir"]).name)
                if self.quote_fails:
                    return _answer("error", None, "simulation-service is temporarily unavailable")
                return _batch_quote(params, per_hour=10 * len(deploy._pkg.load(params["packageDir"]).instances))
            if method == BATCH:
                pkg = deploy._pkg.load(params["packageDir"])
                self.started.append((Path(params["packageDir"]).name, [i.name for i in pkg.instances]))
                return _answer("ok", {"requestId": params["requestId"], "dryRun": False, "rows": []})
            if method == "senpi.simulations.batchStatus":
                return _answer("ok", {"requestId": params["requestId"], "rows": [
                    {"label": "as-designed", "status": "started", "phase": "live"}]})
            if method == deploy.SETTINGS_METHOD:  # a runtime without the settings list
                return {"kind": "unknown_method", "payload": None, "message": "unknown method", "code": None,
                        "rc": 0, "stderr": "", "argv": [], "elapsed": 0.1, "transport": None}
            raise AssertionError(f"unexpected gateway call {method} {params}")
        _cli.gateway_call = _gateway

    @staticmethod
    def _write_book(pkg_dir, book):
        (pkg_dir / book / "scanners").mkdir(parents=True)
        (pkg_dir / book / "runtime.yaml").write_text(BOOK_RUNTIME.format(book=book, upper=book.upper()))
        (pkg_dir / book / "scanners").mkdir(exist_ok=True)
        (pkg_dir / book / "scanners" / "scan.py").write_text("")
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
        return self._main("plan", "spider", "--budget", "1000")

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

    def test_with_no_copy_yet_the_plan_makes_it_and_the_yes_starts_it(self):
        code, out, err = self._plan()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.quotes, [self.FORK])
        self.assertIn(f"{self.FORK}, made from spider just now", out)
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
            if method == deploy.SETTINGS_METHOD:  # a runtime without the settings list
                return {"kind": "unknown_method", "payload": None, "message": "unknown method", "code": None,
                        "rc": 0, "stderr": "", "argv": [], "elapsed": 0.1, "transport": None}
            if method == "senpi.getHealthStatus":
                return _answer("ok", {"deploy": {"capabilities": {}}})
            raise AssertionError(f"unexpected gateway call {method}")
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
        code, _out, err = self._main("plan", "hawk", "--design", "d", "--trades", "t", *extra)
        self.assertEqual(code, 0, err)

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
                         [{"scanner.inputs.minScore": 7}, {"scanner.inputs.leverage": 3}])
        self.assertIn("as-designed: running (simulation-1)", out)   # the batch read's own row, relayed

    def test_the_same_quote_again_in_the_yes_turn_still_starts_it(self):
        self._plan()
        self._plan()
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
        self.assertEqual(rec["batches"], [[{"label": "lev2-low", "settings": {"scanner.inputs.maxLeverage": 2, "scanner.inputs.minScore": 3}},
                                           {"label": "lev4-low", "settings": {"scanner.inputs.maxLeverage": 4, "scanner.inputs.minScore": 3}}]])
        code, _out, err = self._main("start-plan", "hawk", "--user-said-yes")
        self.assertEqual(code, 0, err)
        self.assertEqual([v["settings"] for v in self._starts()[0]["variants"]],
                         [{"scanner.inputs.maxLeverage": 2, "scanner.inputs.minScore": 3}, {"scanner.inputs.maxLeverage": 4, "scanner.inputs.minScore": 3}])

    def test_one_named_setting_starts_alone(self):
        code, _out, err = self._main("plan", "hawk", "--variant", "lev3|leverage=3|half the leverage")
        self.assertEqual(code, 0, err)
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

    def test_a_catalog_start_through_call_after_its_plan_is_sent(self):
        self._plan()
        code, _out, err = self._call_start()
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._starts()), 1)

    def test_one_variant_with_its_own_budget_starts_after_a_plan_at_that_budget(self):
        self._plan("--budget", "999")
        code, _out, err = self._call_start(variants=[{"label": "as-designed", "settings": {}, "budgetUsd": 999}])
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._starts()), 1)

    def test_a_catalog_dry_run_through_call_is_sent_to_plan(self):
        code, _out, err = self._call_start(dryRun=True)
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_QUOTE_WITH_PLAN]", err)
        self.assertIn("deploy.py plan hawk --budget 1000", err)
        self.assertEqual(self.calls, [])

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
            self.assertNotIn("second batch", err)
        self.assertEqual(self.calls, [])
        _code, _out, err = self._call_start(variants=ten)
        self.assertIn("put every variation in one `deploy.py plan hawk`", err)
        _code, _out, err = self._main("call", "senpi.simulations.startBatch", "--params", json.dumps(variation))
        self.assertIn("quote each batch of 4 as its own dry run in the same turn", err)
        self.assertIn("start them all after one yes", err)
        priced = [{**v, "budgetUsd": 50 + i} for i, v in enumerate(ten)]
        _code, _out, err = self._call_start(variants=priced)
        self.assertIn("quote each batch of 5 as its own dry run in the same turn", err)
        self.assertNotIn("deploy.py plan", err)

    @SMALL_BATCHES
    def test_five_variations_of_a_running_simulation_through_call_are_refused(self):
        five = [{"label": f"v{i}", "settings": {"leverage": i + 1}} for i in range(5)]
        body = {"requestId": "r-5", "parentId": "simulation-1", "budgetUsd": 1000, "dryRun": True, "variants": five}
        code, _out, err = self._main("call", "senpi.simulations.startBatch", "--params", json.dumps(body))
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_BATCH_TOO_LARGE]", err)
        self.assertEqual(self.calls, [])

    def test_five_simulations_at_their_own_budgets_through_call_are_quoted(self):
        five = [{"label": f"v{i}", "budgetUsd": 50 + i, "settings": {"leverage": i + 1}} for i in range(5)]
        code, _out, err = self._call_start(variants=five, dryRun=True)
        self.assertEqual(code, 0, err)

    def test_start_plan_sends_the_forked_from_its_plan_recorded(self):
        self._plan("--variant", "lev3|leverage=3|less", "--variant", "lev2|leverage=2|less still",
                   "--forked-from", "6f1c2b7e-3d4a-4b8e-9a10-0c5d7e2f1a99")
        rec = json.loads(next((self.root / deploy.PLAN_RECORD_DIR).glob("*.json")).read_text())
        self.assertEqual(rec["forked_from"], "6f1c2b7e-3d4a-4b8e-9a10-0c5d7e2f1a99")
        code, _out, err = self._main("start-plan", "hawk", "--user-said-yes")
        self.assertEqual(code, 0, err)
        [start] = self._starts()
        self.assertEqual(start["forkedFrom"], "6f1c2b7e-3d4a-4b8e-9a10-0c5d7e2f1a99")

    def test_start_plan_without_forked_from_sends_todays_payload(self):
        self._plan("--variant", "lev3|leverage=3|less", "--variant", "lev2|leverage=2|less still")
        rec = json.loads(next((self.root / deploy.PLAN_RECORD_DIR).glob("*.json")).read_text())
        self.assertNotIn("forked_from", rec)
        code, _out, err = self._main("start-plan", "hawk", "--user-said-yes")
        self.assertEqual(code, 0, err)
        [start] = self._starts()
        self.assertEqual(set(start), {"requestId", "strategy", "budgetUsd", "dryRun", "userSaidYes", "variants"})

    def test_start_plan_takes_no_forked_from_of_its_own(self):
        self._plan()
        code, _out, _err = self._main("start-plan", "hawk", "--user-said-yes", "--forked-from", "x")
        self.assertEqual(code, 2)
        self.assertEqual(self._starts(), [])

    def _plan_twenty(self, *extra):
        self._plan(*TWENTY, *extra)
        rec = json.loads((self.root / deploy.PLAN_RECORD_DIR / "hawk.json").read_text())
        quoted = [p["variants"] for m, p in self.calls if m == BATCH and p.get("dryRun")]
        self.calls.clear()
        return rec, quoted

    def test_a_plan_at_a_million_starts_with_request_ids_the_runtime_takes(self):
        self._plan("--budget", "1000000", *TWENTY[:4])
        self.calls.clear()
        code, _out, err = self._main("start-plan", "hawk", "--budget", "1000000", "--user-said-yes")
        self.assertEqual(code, 0, err)
        ids = [s["requestId"] for s in self._starts()]
        self.assertEqual(len(ids), 1)
        self.assertRegex(ids[0], r"^plan-hawk-[0-9]+-1000000-1$")

    def test_twenty_variations_and_the_design_start_as_two_batches_on_one_yes(self):
        rec, quoted = self._plan_twenty(*DESIGN_ROW)
        self.assertEqual([len(b) for b in rec["batches"]], [20, 1])
        code, _out, err = self._main("start-plan", "hawk", "--user-said-yes")
        self.assertEqual(code, 0, err)
        starts = self._starts()
        self.assertEqual([s["variants"] for s in starts], quoted)

    def test_more_than_twenty_simulations_through_call_are_refused(self):
        many = [{"label": f"v{i}", "settings": {"leverage": 2}} for i in range(21)]
        code, _out, err = self._call_start(variants=many)
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_BATCH_TOO_LARGE]", err)
        self.assertIn("at most 20", err)
        self.assertEqual(self.calls, [])

    @SMALL_BATCHES
    def test_twenty_variations_start_in_every_quoted_batch_on_one_yes(self):
        rec, quoted = self._plan_twenty()
        self.assertEqual(rec["batches"], quoted)
        self.assertEqual([len(b) for b in rec["batches"]], [5, 5, 5, 5])
        code, out, err = self._main("start-plan", "hawk", "--user-said-yes")
        self.assertEqual(code, 0, err)
        starts = self._starts()
        self.assertEqual([s["variants"] for s in starts], quoted)
        at = int(rec["at"])
        self.assertEqual([s["requestId"] for s in starts], [f"plan-hawk-{at}-1000-{n}" for n in range(1, 5)])
        self.assertTrue(all(s["userSaidYes"] is True and s["budgetUsd"] == 1000 for s in starts))
        methods = [m for m, _p in self.calls]
        self.assertLess(max(i for i, m in enumerate(methods) if m == BATCH),
                        min(i for i, m in enumerate(methods) if m == "senpi.simulations.batchStatus"))
        self.assertEqual([p["requestId"] for m, p in self.calls if m == "senpi.simulations.batchStatus"],
                         [f"plan-hawk-{at}-1000-{n}" for n in range(1, 5)])
        self.assertEqual(out.count("as-designed: running (simulation-1)"), 4)

    def test_the_same_plan_started_twice_reads_the_same_requests_and_sends_none(self):
        self._plan_twenty()
        self._main("start-plan", "hawk", "--user-said-yes")
        first = [s["requestId"] for s in self._starts()]
        self.calls.clear()
        self._main("start-plan", "hawk", "--user-said-yes")
        self.assertEqual(self._starts(), [])
        read = [p["requestId"] for m, p in self.calls if m == "senpi.simulations.batchStatus"]
        self.assertEqual(list(dict.fromkeys(read)), first)

    @SMALL_BATCHES
    def test_one_batch_refused_at_start_leaves_the_others_started_and_says_which(self):
        self._plan_twenty()
        orig = _cli.gateway_call
        no_quote = "[E_NO_QUOTE] Nothing was started: this box answered no quote of this exact batch."
        _cli.gateway_call = lambda method, params=None, **kw: (
            _answer("refused", None, no_quote)
            if method == BATCH and not (params or {}).get("dryRun") and params["requestId"].endswith("-3")
            else orig(method, params, **kw))
        code, out, err = self._main("start-plan", "hawk", "--user-said-yes")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertEqual([s["requestId"][-1] for s in self._starts()], ["1", "2", "4"])
        waited = [p["requestId"] for m, p in self.calls if m == "senpi.simulations.batchStatus"]
        self.assertEqual([w[-1] for w in waited], ["1", "2", "4"])
        self.assertIn("Batch 3 of 4 (v11, v12, v13, v14, v15) was not started: [E_NO_QUOTE]", err)
        self.assertIn("re-run this same `deploy.py start-plan hawk --user-said-yes` once", err)
        self.assertIn("Never run `deploy.py plan` again for this request", err)
        self.assertEqual(out.count("as-designed: running (simulation-1)"), 3)

    @SMALL_BATCHES
    def test_a_send_killed_for_memory_stops_there_with_the_out_of_memory_stop(self):
        self._plan_twenty()
        orig = _cli.gateway_call

        def _gateway(method, params=None, **kw):
            if method == BATCH and not (params or {}).get("dryRun") and params["requestId"].endswith("-2"):
                self.calls.append((method, dict(params)))
                return {**_answer("error", None, "killed"), "rc": -9}
            return orig(method, params, **kw)
        _cli.gateway_call = _gateway
        code, _out, err = self._main("start-plan", "hawk", "--user-said-yes")
        self.assertEqual(code, _cli.EXIT_OOM)
        self.assertEqual([s["requestId"][-1] for s in self._starts()], ["1", "2"])
        self.assertEqual([m for m, _p in self.calls if m == "senpi.simulations.batchStatus"], [])
        self.assertIn("out of memory", err)
        self.assertNotIn("batch-wait", err)

    @SMALL_BATCHES
    def test_batches_still_starting_never_hold_the_command_past_its_budget(self):
        clock = [1000.0]
        fake_time = types.SimpleNamespace(monotonic=lambda: clock[0], time=time.time)
        orig_time, orig_sleep = deploy.time, deploy._sleep
        self.addCleanup(lambda: setattr(deploy, "time", orig_time))
        self._plan_twenty()
        deploy.time = fake_time
        deploy._sleep = lambda s: clock.__setitem__(0, clock[0] + s)
        orig = _cli.gateway_call

        def _gateway(method, params=None, **kw):
            clock[0] += 1
            if method == "senpi.simulations.batchStatus":
                self.calls.append((method, dict(params)))
                return _answer("ok", {"requestId": params["requestId"], "rows": [
                    {"label": "as-designed", "status": "started", "phase": "validating"}]})
            return orig(method, params, **kw)
        _cli.gateway_call = _gateway
        code, out, err = self._main("start-plan", "hawk", "--user-said-yes")
        self.assertEqual(code, deploy.EXIT_PENDING)
        self.assertLessEqual(clock[0] - 1000.0, deploy.START_WALL_S * 4 + deploy.BATCH_WAIT_BUDGET)
        self.assertEqual(len(self._starts()), 4)
        at = int(json.loads((self.root / deploy.PLAN_RECORD_DIR / "hawk.json").read_text())["at"])
        self.assertIn(f"deploy.py batch-wait plan-hawk-{at}-1000-4", out + err)

    def test_a_plan_recorded_before_batches_starts_what_it_quoted(self):
        rec = {"at": time.time() - 1, "package": "hawk", "budgets": [1000.0],
               "local": False, "variants": [{"label": "lev3", "settings": {"leverage": 3}},
                                            {"label": "lev4", "settings": {"leverage": 4}}]}
        (self.root / deploy.PLAN_RECORD_DIR).mkdir(parents=True)
        (self.root / deploy.PLAN_RECORD_DIR / "hawk.json").write_text(json.dumps(rec))
        code, _out, err = self._main("start-plan", "hawk", "--user-said-yes")
        self.assertEqual(code, 0, err)
        self.assertEqual([[v["label"] for v in s["variants"]] for s in self._starts()], [["as-designed", "lev3", "lev4"]])

    def test_the_plan_tells_the_agent_to_start_with_start_plan(self):
        _code, _out, err = self._main("plan", "hawk", "--design", "d", "--trades", "t")
        self.assertIn("deploy.py start-plan hawk --user-said-yes", err)
        self.assertNotIn("senpi.simulations.startBatch", err)



class ACatalogPlanStartsOnlyWhatWasAsked(unittest.TestCase):
    """Variations of a catalog strategy are quoted and started as asked, with no row for the strategy as it
    is unless the user asked for it: 5 variations were quoted and started as 6 simulations, the sixth a
    row the agent's own summary left out. The user's own package keeps its design row."""

    HEAD = "Test plan for hawk, on virtual money (nothing real moves): "
    NOT_IN_PLAN = "The strategy as it is is not in this plan"
    SIX = [x for i in range(1, 7) for x in ("--variant", f"v{i}|exit.stop={i + 3}|stop {i + 3}")]
    TWO = ("--variant", "pickier|scanner.inputs.minScore=7|pickier entries",
           "--variant", "wider-stop|exit.dsl_preset.phase1.max_loss_pct=9|a looser stop")

    def setUp(self):
        ACatalogPlanStartsFromItsRecord.setUp(self)
        catalog = _cli.gateway_call

        def _gateway(method, params=None, rpc_timeout_ms=None, timeout_s=None):
            if method == HEALTH:    # read only by a plan of the user's own package
                return _answer("ok", {"deploy": {"capabilities": CAPABILITIES}})
            return catalog(method, params, rpc_timeout_ms=rpc_timeout_ms, timeout_s=timeout_s)
        _cli.gateway_call = _gateway

    _main = ACatalogPlanStartsFromItsRecord._main
    _starts = ACatalogPlanStartsFromItsRecord._starts

    def _plan(self, *variants, ref="hawk"):
        code, out, err = self._main("plan", ref, "--design", "d", "--trades", "t", *variants)
        self.assertEqual(code, 0, err)
        return out, err

    def _quotes(self):
        return [p for m, p in self.calls if m == BATCH and p.get("dryRun")]

    def _record(self):
        return self.root / deploy.PLAN_RECORD_DIR / "hawk.json"

    def test_six_variations_are_quoted_as_six_with_no_design_row(self):
        out, err = self._plan(*self.SIX)
        [quote] = self._quotes()
        self.assertEqual([v["label"] for v in quote["variants"]], [f"v{i}" for i in range(1, 7)])
        lines = out.strip().splitlines()
        self.assertEqual(lines[0], self.HEAD + "the 6 versions you asked for; the strategy as it is is not one of "
                                               "them (ask to add it).")
        self.assertEqual(lines[1], "- exit.stop 4–9 in steps of 1 · 6 versions · trades t · $1,000 each · "
                                   "10 credits an hour each")
        self.assertEqual(lines[2], "All 6: 60 credits an hour (1440 a day). Nothing has started.")
        self.assertEqual(lines[3:], [LIVE_COST, START_THEM])
        self.assertIn(self.NOT_IN_PLAN, err)

    def test_a_design_row_the_user_asked_for_is_quoted_first(self):
        out, err = self._plan(*self.TWO, "--variant", "standard|-|the strategy as it is")
        [quote] = self._quotes()
        self.assertEqual([v["label"] for v in quote["variants"]], ["standard", "pickier", "wider-stop"])
        self.assertEqual([v["settings"] for v in quote["variants"]],
                         [{}, {"scanner.inputs.minScore": 7}, {"exit.dsl_preset.phase1.max_loss_pct": 9}])
        lines = out.strip().splitlines()
        self.assertEqual(lines[0], self.HEAD + "3 versions: 2 variations plus standard, the strategy as it is.")
        self.assertEqual(lines[1], "1. standard (as designed): d · trades t · $1,000 · 10 credits an hour")
        self.assertEqual(lines[4], "All 3: 30 credits an hour (720 a day). Nothing has started.")
        self.assertNotIn("is not in this plan", err)
        rec = json.loads(self._record().read_text())
        self.assertIs(rec["baseline"], True)
        self.assertEqual(rec["design_label"], "standard")

    def test_the_users_own_package_still_quotes_its_design_row_first(self):
        pkg = _write_pkg(self.root)
        out, err = self._plan(*self.TWO, ref=str(pkg))
        [quote] = self._quotes()
        self.assertEqual(quote["packageDir"], str(pkg))
        self.assertEqual([v["label"] for v in quote["variants"]], ["as-designed", "pickier", "wider-stop"])
        lines = out.strip().splitlines()
        self.assertEqual(lines[0], "Test plan for dip-gift, on virtual money (nothing real moves): 3 versions: the 2 "
                                   "you asked for plus the strategy as it is (1.).")
        self.assertEqual(lines[1], "1. As designed: d · trades t · $1,000 · 10 credits an hour")
        self.assertEqual(lines[4], "All 3: 30 credits an hour (720 a day). Nothing has started.")
        self.assertNotIn("is not in this plan", err)
        rec = json.loads((self.root / deploy.PLAN_RECORD_DIR / "dip-gift.json").read_text())
        self.assertIs(rec["baseline"], True)
        variants = [{"label": "a", "settings": {"x": 1}}, {"label": "b", "settings": {"x": 2}}]
        self.assertEqual(deploy._plan_batches(variants, None, True),
                         [[{"label": "as-designed", "settings": {}}, *variants]])
        self.assertEqual(deploy._plan_batches(variants, None, False), [variants])

    def test_the_yes_starts_exactly_the_six_quoted(self):
        self._plan(*self.SIX)
        rec = json.loads(self._record().read_text())
        self.assertIs(rec["baseline"], False)
        self.assertEqual([[v["label"] for v in b] for b in rec["batches"]], [[f"v{i}" for i in range(1, 7)]])
        [quote] = self._quotes()
        self.calls.clear()
        code, _out, err = self._main("start-plan", "hawk", "--user-said-yes")
        self.assertEqual(code, 0, err)
        [start] = self._starts()
        self.assertIs(start["dryRun"], False)
        self.assertIs(start["userSaidYes"], True)
        self.assertEqual([v["label"] for v in start["variants"]], [f"v{i}" for i in range(1, 7)])
        self.assertEqual(start["variants"], quote["variants"])

    def test_a_plan_on_record_from_before_baseline_was_recorded_starts_with_the_design_row_it_was_quoted_with(self):
        self._plan(*self.TWO)
        rec = json.loads(self._record().read_text())
        self.assertIs(rec.pop("baseline"), False)
        self.assertNotIn("design_label", rec)
        self.assertIs(rec["local"], False)
        self._record().write_text(json.dumps(rec))
        self.calls.clear()
        code, _out, err = self._main("start-plan", "hawk", "--user-said-yes")
        self.assertEqual(code, 0, err)
        [start] = self._starts()
        self.assertIs(start["dryRun"], False)
        self.assertEqual(start["variants"], [{"label": "as-designed", "settings": {}},
                                             {"label": "pickier", "settings": {"scanner.inputs.minScore": 7}},
                                             {"label": "wider-stop",
                                              "settings": {"exit.dsl_preset.phase1.max_loss_pct": 9}}])

    def test_which_plans_have_a_design_row(self):
        one = [{"label": "a", "settings": {"x": 1}}]
        two = one + [{"label": "b", "settings": {"x": 2}}]
        for variants, design_label, local, want in (([], None, False, True), (one, None, False, False),
                                                    (two, None, False, False), (two, "standard", False, True),
                                                    (two, None, True, True)):
            self.assertIs(deploy._plan_has_design(variants, design_label, local), want,
                          (variants, design_label, local))



def _leg_quote(params, legs, cap=20):
    """A runtime quote of a catalog strategy with these books: one row a book for each variant, and its
    per-batch limit counted in simulations (books × rows), as senpi-trading-runtime counts it."""
    n = len(params["variants"]) * len(legs)
    if n > cap:
        return _answer("refused", None, f"[E_BATCH_TOO_LARGE] {n} simulations in one batch; that is over the "
                                        f"per-batch limit of {cap}. Nothing was quoted or started.")
    rows = [{"label": v["label"], "row": v["label"], "leg": leg, "status": "would_start",
             "budgetUsd": params["budgetUsd"], "creditsPerHour": 10, "detail": "ok"}
            for v in params["variants"] for leg in legs]
    return _answer("ok", {"requestId": params["requestId"], "dryRun": True, "budgetUsd": params["budgetUsd"],
                          "rows": rows, "creditsPerHourAfter": 10 * len(rows), "box": {}})


class VariationsOfARunningDesignStartOnlyTheVariations(unittest.TestCase):
    """On dev a user simulating their own two-book package asked for two variations of it: the plan quoted
    the strategy as it is again, and the yes started a second billed copy beside the running one (60
    credits an hour where 40 were asked). A design a plan of the package started, still running, is not
    quoted or started again."""

    BOOKS = ("swing", "scalp")
    TWO = ("--variant", "lev3|scanner.inputs.maxLeverage=3|lower leverage",
           "--variant", "slots2|strategy.slots=2|fewer slots")

    def setUp(self):
        ACatalogPlanStartsFromItsRecord.setUp(self)
        self.open_ids = None
        self.pkg = _write_pkg(self.root, "my-spidey")
        orig_open = deploy._open_simulations
        self.addCleanup(lambda: setattr(deploy, "_open_simulations", orig_open))
        deploy._open_simulations = lambda: (None if self.open_ids is None else
                                            [{"strategyId": i, "status": "ACTIVE"} for i in self.open_ids])
        self.sent = {}

        def _gateway(method, params=None, rpc_timeout_ms=None, timeout_s=None):
            params = dict(params or {})
            self.calls.append((method, params))
            if method == HEALTH:
                return _answer("ok", {"deploy": {"capabilities": CAPABILITIES}})
            if method == BATCH:
                legs = [{"label": f"{v['label']}:{b}", "row": v["label"], "leg": b} for v in params["variants"]
                        for b in self.BOOKS]
                if params.get("dryRun"):
                    return _answer("ok", {"requestId": params["requestId"], "dryRun": True, "budgetUsd": 1000,
                                          "creditsPerHourAfter": 10 * len(legs), "box": {},
                                          "rows": [{**r, "status": "would_start", "creditsPerHour": 10}
                                                   for r in legs]})
                self.sent[params["requestId"]] = legs
                return _answer("ok", {"requestId": params["requestId"], "dryRun": False,
                                      "rows": [{**r, "status": "started", "phase": "queued"} for r in legs]})
            if method == "senpi.simulations.batchStatus":
                return _answer("ok", {"requestId": params["requestId"], "rows": [
                    {**r, "status": "started", "phase": "live", "simulationId": f"simulation-{params['requestId']}-{n}"}
                    for n, r in enumerate(self.sent[params["requestId"]], start=1)]})
            if method == deploy.SETTINGS_METHOD:
                return _answer("unknown_method", None, "unknown method")
            raise AssertionError(f"unexpected gateway call {method}")
        _cli.gateway_call = _gateway

    _main = ACatalogPlanStartsFromItsRecord._main
    _starts = ACatalogPlanStartsFromItsRecord._starts

    def _plan_and_start(self, *variants, src=None):
        src = src or str(self.pkg)
        code, out, err = self._main("plan", src, "--design", "d", "--trades", "t", *variants)
        self.assertEqual(code, 0, err)
        self.calls.clear()
        code, _o, start_err = self._main("start-plan", src, "--user-said-yes")
        self.assertEqual(code, 0, start_err)
        [start] = self._starts()
        return out, err, start

    def _design_started(self, *variants, src=None, label="as-designed"):
        _out, _err, start = self._plan_and_start(*variants, src=src)
        self.assertEqual([v["label"] for v in start["variants"]][0], label)
        return [f"simulation-{start['requestId']}-{n}" for n in (1, 2)]

    STANDARD = ("--variant", "Standard|-|the strategy as it is")

    def test_variations_of_a_running_catalog_design_start_only_the_variations_even_with_a_design_row(self):
        self.open_ids = self._design_started(src="hawk")
        self.calls.clear()
        out, err, start = self._plan_and_start(*self.STANDARD, *self.TWO, src="hawk")
        self.assertEqual([v["label"] for v in start["variants"]], ["lev3", "slots2"])
        self.assertIn("already runs as a simulation", err)
        self.assertNotIn("Standard", out)

    def test_a_design_row_the_user_named_is_not_started_again_while_it_runs(self):
        self.open_ids = self._design_started(*self.STANDARD, "--variant", "slots5|strategy.slots=5|more slots",
                                             src="hawk", label="Standard")
        self.calls.clear()
        _out, err, start = self._plan_and_start(*self.STANDARD, *self.TWO, src="hawk")
        self.assertEqual([v["label"] for v in start["variants"]], ["lev3", "slots2"])
        self.assertIn("already runs as a simulation", err)

    def test_a_named_design_row_of_the_users_running_package_is_not_started_again(self):
        self.open_ids = self._design_started()
        self.calls.clear()
        _out, _err, start = self._plan_and_start(*self.STANDARD, *self.TWO)
        self.assertEqual([v["label"] for v in start["variants"]], ["lev3", "slots2"])

    COPY = ("--variant", "Standard-copy-2|-|noise")

    def test_copies_beside_a_running_control_are_refused_for_its_own_simulation(self):
        # Review on #1277: a plan quotes from the package as it is now, not the running control's own package.
        self.open_ids = self._design_started(src="hawk")
        for rows in ((*self.STANDARD, *self.COPY, self.TWO[0], self.TWO[1]), (*self.STANDARD, *self.COPY)):
            self.calls.clear()
            code, out, err = self._main("plan", "hawk", "--design", "d", "--trades", "t", *rows)
            self.assertEqual(code, deploy.EXIT_CODES["refused"], out)
            self.assertIn("[E_COPIES_OF_RUNNING_CONTROL]", err)
            self.assertIn('"parentId":"simulation-<Standard\'s id>"', err)
            self.assertEqual(self._starts(), [])
            self.assertFalse([m for m, _p in self.calls if m == "senpi.simulations.startBatch"])

    def test_a_catalog_design_that_stopped_is_quoted_when_asked_for(self):
        self._design_started(src="hawk")
        self.open_ids = ["simulation-someone-else"]
        _out, _err, start = self._plan_and_start(*self.STANDARD, *self.TWO, src="hawk")
        self.assertEqual([v["label"] for v in start["variants"]], ["Standard", "lev3", "slots2"])

    def test_variations_of_a_running_design_quote_and_start_only_the_variations(self):
        self.open_ids = self._design_started()
        self.calls.clear()
        out, err, start = self._plan_and_start(*self.TWO)
        self.assertEqual([v["label"] for v in start["variants"]], ["lev3", "slots2"])
        self.assertIn("2 variations of your running my-spidey simulation, which keeps running as it is.", out)
        self.assertNotIn("As designed", out)
        self.assertIn("All 2 versions × 2 books = 4 simulations: 40 credits an hour", out)
        self.assertIn("already runs as a simulation", err)

    def test_a_design_that_stopped_is_quoted_and_started_again(self):
        self._design_started()
        self.open_ids = ["simulation-someone-else"]
        out, _err, start = self._plan_and_start(*self.TWO)
        self.assertEqual([v["label"] for v in start["variants"]], ["as-designed", "lev3", "slots2"])
        self.assertIn("1. As designed:", out)

    def test_an_unreadable_list_of_simulations_quotes_the_design_as_before(self):
        self._design_started()
        self.open_ids = None
        out, _err, start = self._plan_and_start(*self.TWO)
        self.assertEqual([v["label"] for v in start["variants"]], ["as-designed", "lev3", "slots2"])
        self.assertIn("1. As designed:", out)


class APlanOfSeveralBooksCountsSimulations(unittest.TestCase):
    """A strategy of two books starts two simulations a row, and the runtime's batch limit counts them: on a
    test box 5 versions of a two-book strategy quoted "6 versions, 120 credits an hour" and the agent told the
    user "5 simulations", and 12 versions (24 simulations) were refused as one batch."""

    LEGS = ["swing", "scalp"]

    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.root = Path(tmp)
        old = os.environ.get("SENPI_STRATEGIES_DIR")
        os.environ["SENPI_STRATEGIES_DIR"] = tmp
        self.addCleanup(lambda: os.environ.__setitem__("SENPI_STRATEGIES_DIR", old) if old is not None
                        else os.environ.pop("SENPI_STRATEGIES_DIR", None))
        self.calls, self.cap = [], 20
        orig = _cli.gateway_call
        self.addCleanup(lambda: setattr(_cli, "gateway_call", orig))
        orig_sleep = deploy._sleep
        self.addCleanup(lambda: setattr(deploy, "_sleep", orig_sleep))
        deploy._sleep = lambda s: None

        def _gateway(method, params=None, rpc_timeout_ms=None, timeout_s=None):
            params = dict(params or {})
            self.calls.append((method, params))
            if method == BATCH and params.get("dryRun"):
                return _leg_quote(params, self.LEGS, self.cap)
            if method == BATCH:
                if len(params["variants"]) * len(self.LEGS) > 20:
                    return _answer("refused", None, "[E_BATCH_TOO_LARGE] too many")
                return _answer("ok", {"requestId": params["requestId"], "dryRun": False, "rows": [
                    {"label": v["label"], "status": "starting"} for v in params["variants"]]})
            if method == "senpi.simulations.batchStatus":
                return _answer("ok", {"requestId": params["requestId"], "rows": [
                    {"label": "as-designed", "status": "started", "phase": "live", "simulationId": "simulation-1"}]})
            if method == "senpi.strategies.settings":  # not on disk here: an unreadable list skips the check
                return _answer("refused", None, "[E_UNKNOWN_METHOD] no such method")
            if method == "senpi.getHealthStatus":
                return _answer("ok", {"deploy": {"capabilities": {}}})
            raise AssertionError(f"unexpected gateway call {method}")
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

    def _plan(self, n, *extra):
        variants = [x for i in range(1, n + 1) for x in ("--variant", f"v{i}|strategy.margin_pct={i}|margin {i}")]
        return self._main("plan", "twobook", "--design", "d", "--trades", "t", *variants, *extra)

    def _quotes(self, legs=None):
        return [p for m, p in self.calls if m == BATCH and p.get("dryRun")]

    def test_five_versions_say_versions_times_books_equals_simulations(self):
        code, out, err = self._plan(5)
        self.assertEqual(code, 0, err)
        self.assertEqual([len(q["variants"]) for q in self._quotes()], [5])
        lines = out.strip().splitlines()
        self.assertEqual(lines[0], "Test plan for twobook, on virtual money (nothing real moves): the 5 versions you "
                                   "asked for; the strategy as it is is not one of them (ask to add it). It has 2 "
                                   "books (swing, scalp), so each version below starts 2 simulations.")
        self.assertEqual(lines[1], "1. v1: margin 1 (strategy.margin_pct = 1) · trades t · $1,000 · 20 credits an hour")
        self.assertIn("All 5 versions × 2 books = 10 simulations: 100 credits an hour (2400 a day). "
                      "Nothing has started.", lines)
        self.assertNotIn("batches of up to", out)

    def test_versions_past_ten_are_split_so_no_batch_holds_more_than_twenty_simulations(self):
        code, out, err = self._plan(15)
        self.assertEqual(code, 0, err)
        quotes = self._quotes()
        # The first quote, split for one book, is refused as 30 simulations; the plan is quoted again in tens.
        self.assertEqual([len(q["variants"]) for q in quotes], [15, 10, 5])
        self.assertEqual(len({q["requestId"] for q in quotes}), 3)
        labels = [v["label"] for q in quotes[1:] for v in q["variants"]]
        self.assertEqual(labels, [f"v{i}" for i in range(1, 16)])
        self.assertIn("All 15 versions × 2 books = 30 simulations: 300 credits an hour (7200 a day). "
                      "Nothing has started.", out)
        self.assertIn("They start together after one yes, in 2 batches of up to 20.", out)
        rec = json.loads(next((self.root / deploy.PLAN_RECORD_DIR).glob("*.json")).read_text())
        self.assertEqual(rec["legs"], 2)
        self.assertEqual([len(b) for b in rec["batches"]], [10, 5])
        code, _out, err = self._main("start-plan", "twobook", "--user-said-yes")
        self.assertEqual(code, 0, err)
        starts = [p for m, p in self.calls if m == BATCH and not p.get("dryRun")]
        self.assertEqual([len(s["variants"]) for s in starts], [10, 5])

    def test_a_runtime_that_takes_more_still_gets_batches_of_twenty_simulations(self):
        self.cap = 100   # a runtime from before the limit of 20: it quotes the 30 in one batch
        code, out, err = self._plan(15)
        self.assertEqual(code, 0, err)
        self.assertEqual([len(q["variants"]) for q in self._quotes()], [15, 10, 5])
        self.assertIn("in 2 batches of up to 20.", out)

    def test_each_budget_choice_is_quoted_split_for_the_books_the_first_named(self):
        code, out, err = self._plan(15, "--budget-choices", "100,1000")
        self.assertEqual(code, 0, err)
        self.assertEqual([len(q["variants"]) for q in self._quotes()], [15, 10, 5, 10, 5])
        self.assertIn("All 15 versions × 2 books = 30 simulations.", out)

    def test_a_plan_on_record_from_before_books_were_recorded_starts_as_it_was_quoted(self):
        code, _out, err = self._plan(3)
        self.assertEqual(code, 0, err)
        path = next((self.root / deploy.PLAN_RECORD_DIR).glob("*.json"))
        rec = json.loads(path.read_text())
        rec.pop("legs")
        path.write_text(json.dumps(rec))
        code, _out, err = self._main("start-plan", "twobook", "--user-said-yes")
        self.assertEqual(code, 0, err)
        starts = [p for m, p in self.calls if m == BATCH and not p.get("dryRun")]
        self.assertEqual([len(s["variants"]) for s in starts], [3])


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


UNREACHABLE = ("[E_CATALOG_UNREACHABLE] the strategy catalog could not be read (fetch failed). Nothing was "
               "started; try again.")
HAND_BUILT = "never assemble a package by hand"


class AnUnreachableCatalogStopsThePlan(unittest.TestCase):
    """A box whose catalog fetch is refused said so, and its agent built the package by hand from raw files."""
    setUp, tearDown, _run = Plan.setUp, Plan.tearDown, Plan._run

    def test_a_refused_catalog_quote_tells_the_agent_to_stop_not_to_build_it(self):
        self.batch = lambda params: _answer("refused", None, UNREACHABLE)
        code, out, err = self._run("hawk", "--budget", "100")
        self.assertEqual(code, deploy.EXIT_INTERNAL, err)
        self.assertEqual(out, "")
        self.assertIn("The strategy catalog cannot be reached right now (the strategy catalog could not be read", err)
        self.assertIn("try again in a few minutes, and end your turn", err)
        self.assertIn(HAND_BUILT, err)
        self.assertTrue(all(p.get("dryRun") is True for m, p in self.calls if m == BATCH))

    def test_a_hand_built_package_missing_its_scanner_is_refused_before_any_quote(self):
        pkg = self.root / "hawk"
        (pkg / "main").mkdir(parents=True)
        (pkg / "scanners").mkdir()
        (pkg / "scanners" / "scan.py").write_text("")
        (pkg / "strategy.yaml").write_text("id: hawk\nversion: 1.0.0\ninstances:\n  - name: main\n"
                                           "    runtime: main/runtime.yaml\n    wallet_env: HAWK_WALLET\n")
        (pkg / "main" / "runtime.yaml").write_text(RUNTIME_YAML.replace("DIP_GIFT", "HAWK"))
        code, out, err = self._run(str(pkg), "--budget", "100")
        self.assertEqual(code, deploy.EXIT_CODES["refused"], err)
        self.assertEqual(out, "")
        self.assertIn(f"[E_PACKAGE_INCOMPLETE] {pkg} cannot start: instance main: scanner entrypoint 'scan.py' "
                      f"not found at {pkg.resolve() / 'main' / 'scanners'}. Nothing was quoted or started.", err)
        self.assertEqual([m for m, _p in self.calls if m == BATCH], [])

    def test_a_package_with_no_runtime_is_refused_before_any_quote(self):
        pkg = self.root / "hawk"
        pkg.mkdir()
        (pkg / "strategy.yaml").write_text("id: hawk\ninstances:\n  - name: main\n    runtime: main/runtime.yaml\n")
        code, _out, err = self._run(str(pkg), "--budget", "100")
        self.assertEqual(code, deploy.EXIT_CODES["refused"], err)
        self.assertIn("instance main: runtime 'main/runtime.yaml' not found", err)
        self.assertEqual([m for m, _p in self.calls if m == BATCH], [])

    def test_a_refused_settings_read_says_the_same(self):
        self.settings = _answer("refused", None, UNREACHABLE)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = deploy.cmd_settings(types.SimpleNamespace(target="hawk", json=False))
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn(HAND_BUILT, err.getvalue())


class AnUnreachableCatalogStopsAFetch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        patcher = mock.patch.dict(os.environ, {"SENPI_STRATEGIES_DIR": tmp})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _ensure(self, raised):
        with mock.patch.object(deploy._fetch, "fetch_package", side_effect=raised):
            with self.assertRaises(SystemExit) as e:
                deploy.ensure_pkg("hawk", None, lambda m: None)
        return str(e.exception.code)

    def test_a_rate_limited_fetch_says_the_catalog_is_unreachable(self):
        msg = self._ensure(deploy._fetch.FetchError("GitHub refused the strategy catalog listing (HTTP 403)"))
        self.assertTrue(msg.startswith("[E_CATALOG_UNREACHABLE] The strategy catalog cannot be reached right now "
                                       "(GitHub refused the strategy catalog listing (HTTP 403))"), msg)
        self.assertIn(HAND_BUILT, msg)

    def test_a_host_that_refuses_the_connection_says_the_same(self):
        self.assertIn(HAND_BUILT, self._ensure(ConnectionRefusedError(111, "Connection refused")))

    def test_an_id_the_catalog_lacks_still_points_at_a_local_directory(self):
        msg = self._ensure(deploy._fetch.CatalogNotFound("strategy 'hawk' not found under strategies/"))
        self.assertIn("is not a package on disk", msg)
        self.assertNotIn("E_CATALOG_UNREACHABLE", msg)


def _hand_built_hawk(root, forked_from=False):
    """A complete hawk package curled from raw into the strategies root, as a box agent built it on dev."""
    pkg = root / "hawk"
    (pkg / "main" / "scanners").mkdir(parents=True)
    (pkg / "main" / "scanners" / "scan.py").write_text("")
    (pkg / "strategy.yaml").write_text("id: hawk\nversion: 1.2.2\ncatalog:\n  tier: starter\n"
                                       + ("forked_from:\n  id: hawk\n" if forked_from else "")
                                       + "instances:\n  - name: main\n    runtime: main/runtime.yaml\n"
                                       "    wallet_env: HAWK_WALLET\n")
    (pkg / "main" / "runtime.yaml").write_text(RUNTIME_YAML.replace("DIP_GIFT", "HAWK"))
    return pkg


class AHandBuiltCatalogCopyNeverRuns(unittest.TestCase):
    """Pressed to retry, a box agent curled hawk's three files into place and planned the directory."""
    setUp, tearDown, _run = Plan.setUp, Plan.tearDown, Plan._run

    def _catalog(self, ids):
        patcher = mock.patch.object(deploy._fetch, "catalog_ids", lambda *a, **k: ids)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_plan_of_its_directory_is_refused_before_any_quote(self):
        self._catalog({"hawk", "polar"})
        pkg = _hand_built_hawk(self.root)
        code, out, err = self._run(str(pkg), "--budget", "100")
        self.assertEqual(code, deploy.EXIT_CODES["refused"], err)
        self.assertEqual(out, "")
        self.assertIn(f"[E_CATALOG_COPY] {pkg.resolve()} is a copy of the catalog strategy hawk", err)
        self.assertIn("use its id (hawk), never a directory", err)
        self.assertEqual([m for m, _p in self.calls if m == BATCH], [])

    def test_the_users_fork_of_it_still_quotes(self):
        self._catalog({"hawk"})
        code, _out, err = self._run(str(_hand_built_hawk(self.root, forked_from=True)), "--budget", "100")
        self.assertEqual(code, 0, err)

    def test_a_package_of_the_users_own_still_quotes(self):
        self._catalog({"polar"})
        code, _out, err = self._run(str(_hand_built_hawk(self.root)), "--budget", "100")
        self.assertEqual(code, 0, err)

    def test_an_unreadable_catalog_list_blocks_nothing(self):
        self._catalog(None)
        code, _out, err = self._run(str(_hand_built_hawk(self.root)), "--budget", "100")
        self.assertEqual(code, 0, err)

    def test_its_bare_id_with_the_catalog_unreachable_is_not_deployed_from_disk(self):
        self._catalog({"hawk"})
        _hand_built_hawk(self.root)
        with mock.patch.object(deploy._fetch, "fetch_package", side_effect=ConnectionRefusedError(111, "refused")):
            with self.assertRaises(SystemExit) as e:
                deploy.ensure_pkg("hawk", None, lambda m: None)
        self.assertIn("[E_CATALOG_UNREACHABLE]", str(e.exception.code))


if __name__ == "__main__":
    unittest.main()


class FirstBatchWords(unittest.TestCase):
    """What a trader reads on their first batch: how long their credits last, and a full box in plain words."""
    setUp, tearDown, _run, _catalog, VARIANTS = Plan.setUp, Plan.tearDown, Plan._run, Plan._catalog, Plan.VARIANTS

    UPGRADE = ("[BOX_UPGRADE] This simulation needs more memory than your box has room for. The box holds 960 MB "
               "of scanner reserves and this one needs 64 MB more, which does not fit its 4 GB. Larger boxes are for "
               "accounts that pay: top up credits or subscribe at senpi.ai. Nothing was created.")

    # The runtime's rows at 01837b32 (batch.ts boxRefusal, box-status.ts boxResizingSentence).
    FACT = ("The box holds 960 MB of scanner reserves and this one needs 64 MB more, which does not fit its "
            "4 GB.")
    RAISING = (f"[BOX_MEMORY] {FACT} Your box is being raised to 16 GB because auto top-up is on. That usually "
               "takes a minute or two; if it still does not fit after 10 minutes, it can take up to an hour. "
               "Try again in 2 minutes. Nothing was created.")
    UNCHECKED = (f"[BOX_MEMORY] {FACT} The box's size could not be checked: the orchestrator could not be "
                 "reached (fetch failed). Nothing was created.")

    def _box_refuses(self, reason, refused, detail=None):
        def quote(params):
            ans = _batch_quote(params)
            for row in ans["payload"]["rows"]:
                if row["label"] in refused:
                    row.update(status="would_refuse", reason=reason, detail=detail or self.UPGRADE)
                    row.pop("creditsPerHour")
            ans["payload"]["box"] = {"beforeGb": 4}
            return ans
        self.batch = quote

    def test_the_plan_says_how_many_hours_the_credits_last(self):
        with mock.patch.object(deploy, "_credits_balance", return_value=6000):
            code, out, err = self._catalog()
        self.assertEqual(code, 0, err)
        lines = out.strip().splitlines()
        self.assertEqual(lines[3], "All 2: 20 credits an hour (480 a day). Nothing has started.")
        self.assertEqual(lines[4], "Your 6,000 credits last about 300 hours at 20 credits an hour for everything "
                                   "you run, once these start.")
        self.assertEqual(lines[5:], [LIVE_COST, START_THEM])

    def test_the_hours_count_what_already_runs(self):
        self.batch = lambda params: {**_batch_quote(params), "payload": {
            **_batch_quote(params)["payload"], "creditsPerHourAfter": 100}}
        with mock.patch.object(deploy, "_credits_balance", return_value=6000):
            _code, out, _err = self._catalog()
        self.assertIn("Your 6,000 credits last about 60 hours at 100 credits an hour", out)

    def test_an_unread_balance_adds_no_line(self):
        code, out, err = self._catalog()
        self.assertEqual(code, 0, err)
        self.assertNotIn("credits last", out)

    def test_a_box_with_no_room_is_refused_in_plain_words(self):
        self._box_refuses("BOX_UPGRADE", {"wider-stop"})
        code, out, err = self._catalog()
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertEqual(out, "")
        self.assertNotIn("[BOX_UPGRADE]", err)
        self.assertNotIn("scanner reserves", err)
        self.assertNotIn("Fix those variations", err)
        self.assertIn("Your box (4 GB) has room for 1 of these 2 simulations, not all of them, next to what already "
                      "runs. To make room, stop a running simulation or start fewer at once. Paying accounts get a "
                      "bigger box: top up credits or subscribe at senpi.ai. Nothing was started.", err)

    def test_a_box_being_raised_keeps_the_reason_and_the_wait(self):
        self._box_refuses("BOX_MEMORY", {"wider-stop"}, self.RAISING)
        _code, _out, err = self._catalog()
        self.assertNotIn("[BOX_MEMORY]", err)
        self.assertNotIn("MB", err)
        self.assertIn("Your box (4 GB) has room for 1 of these 2 simulations, not all of them, next to what already "
                      "runs. Your box is being raised to 16 GB because auto top-up is on. That usually takes a "
                      "minute or two; if it still does not fit after 10 minutes, it can take up to an hour. Try "
                      "again in 2 minutes, or start fewer at once. Nothing was started.", err)

    def test_a_box_whose_size_could_not_be_checked_gets_the_generic_line(self):
        self._box_refuses("BOX_MEMORY", {"wider-stop"}, self.UNCHECKED)
        _code, _out, err = self._catalog()
        self.assertNotIn("orchestrator", err)
        self.assertIn("Your box (4 GB) has room for 1 of these 2 simulations, not all of them, next to what already "
                      "runs. It is being made bigger or its size could not be checked: try again in a few minutes, "
                      "or start fewer at once. Nothing was started.", err)

    def test_an_upgrade_row_ignores_a_raise_sentence(self):
        self._box_refuses("BOX_UPGRADE", {"wider-stop"}, self.RAISING)
        _code, _out, err = self._catalog()
        self.assertNotIn("being raised", err)
        self.assertIn("To make room, stop a running simulation or start fewer at once. Paying accounts get a bigger "
                      "box: top up credits or subscribe at senpi.ai. Nothing was started.", err)

    def test_a_box_at_its_largest_says_so(self):
        self._box_refuses("BOX_FULL", {"pickier", "wider-stop"})
        _code, _out, err = self._catalog()
        self.assertIn("Your box (4 GB) has no room for these simulations next to what already runs. It is already "
                      "at its largest size", err)

    def test_other_refusals_keep_their_detail(self):
        self.batch = lambda params: _batch_quote(params, refuse="pickier")
        _code, _out, err = self._catalog()
        self.assertIn("would refuse: pickier: unknown setting key", err)
