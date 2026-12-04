#!/usr/bin/env python3
"""`deploy.py plan` refuses, before any quote, a variation whose leverage setting is above what the strategy
can trade at: the strategy's own `catalog.leverage_max`, and Hyperliquid's `max_leverage` for its coins (read
once from `market_list_instruments`). The refusal names the key, the value, the cap and where the cap comes
from, and nothing is quoted or started. A plan with no leverage setting makes no venue read and prints the same.

    python3 -m pytest senpi-strategy-ops/tests/test_plan_leverage_cap.py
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
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import _cli        # noqa: E402
import _fetch      # noqa: E402
import deploy      # noqa: E402
import mcp_client  # noqa: E402
from test_deploy_plan import BATCH, CAPABILITIES, HEALTH, START, _answer, _batch_quote  # noqa: E402

VENUE_READ = "market_list_instruments"
REFUSED = deploy.EXIT_CODES["refused"]
NOTHING = "Nothing was quoted or started."

# Hyperliquid's instrument list as `market_list_instruments` answers it: data.instruments[], each row with
# its name and max_leverage. The highest max on the venue is BTC's 40.
VENUE = [
    {"name": "BTC", "max_leverage": 40, "is_delisted": False},
    {"name": "ETH", "max_leverage": 25, "is_delisted": False},
    {"name": "SOL", "max_leverage": 20, "is_delisted": False},
    {"name": "DOGE", "max_leverage": 10, "is_delisted": False},
    {"name": "FARTCOIN", "max_leverage": 3, "is_delisted": False},
    {"name": "xyz:NVDA", "max_leverage": 20, "is_delisted": False},
]


def _runtime(name, leverage, extra_inputs=""):
    return f"""name: {name}-main
strategy:
  wallet: "${{{name.upper().replace('-', '_')}_WALLET}}"
  default_leverage: {leverage}
scanners:
  - name: breakouts
    type: external_scanner
    path: ./scanners
    entrypoint: scan.py
    inputs:
      leverage: {leverage}
      minScore: 5
{extra_inputs}exit:
  dsl_preset:
    phase1:
      max_loss_pct: 8
"""


def _catalog_package(root, name, leverage_max, assets=None, scope="basket", leverage=5, extra_inputs=""):
    """A one-wallet catalog strategy on disk under the strategies root, planned by its bare id the way the
    agent plans a catalog strategy it fetched: `catalog.leverage_max` and the coin list are in strategy.yaml,
    the design's leverage in main/runtime.yaml."""
    pkg = root / name
    (pkg / "main" / "scanners").mkdir(parents=True)
    lines = [f"schema_version: 1", f"id: {name}", 'version: "1.0.0"', "catalog:", f"  name: {name}",
             "  tier: starter", f"  asset_scope: {scope}"]
    if leverage_max is not None:
        lines.append(f"  leverage_max: {leverage_max}")
    if assets is not None:
        lines.append(f"  assets: [{', '.join(assets)}]")
    lines += ["instances:", "  - name: main", "    runtime: main/runtime.yaml",
              f"    wallet_env: {name.upper().replace('-', '_')}_WALLET", "    funding_share: 1.0"]
    (pkg / "strategy.yaml").write_text("\n".join(lines) + "\n")
    (pkg / "main" / "runtime.yaml").write_text(_runtime(name, leverage, extra_inputs))
    (pkg / "main" / "scanners" / "scan.py").write_text("")
    return pkg


class PlanLeverageCap(unittest.TestCase):
    def setUp(self):
        self.calls, self.mcp_calls = [], []
        self.instruments = list(VENUE)
        self.venue_error = None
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
                return _batch_quote(params)
            if method == START:
                return _answer("ok", {"dryRun": True, "budgetUsd": 1000, "creditsPerHour": 10})
            if method == deploy.SETTINGS_METHOD:
                return _answer("unknown_method", None, "unknown method")
            raise AssertionError(f"unexpected gateway call {method}")
        orig_gw = _cli.gateway_call
        _cli.gateway_call = _gateway
        self.addCleanup(setattr, _cli, "gateway_call", orig_gw)

        def _mcp_call(client, tool, timeout=12, **kw):
            self.mcp_calls.append((tool, kw))
            if tool == VENUE_READ:
                if self.venue_error is not None:
                    raise self.venue_error
                return {"data": {"per_dex": {}, "instruments": list(self.instruments)}}
            raise mcp_client.MCPError(f"no {tool} in these tests")
        orig_call = mcp_client.MCPClient.mcp_call
        mcp_client.MCPClient.mcp_call = _mcp_call
        self.addCleanup(setattr, mcp_client.MCPClient, "mcp_call", orig_call)

        orig_open = deploy._open_simulations
        deploy._open_simulations = lambda: []
        self.addCleanup(setattr, deploy, "_open_simulations", orig_open)

        # The catalog listing on github.com cannot be reached: a strategy not on disk has no cap from it.
        def _no_network(*a, **k):
            raise OSError("no network in tests")
        orig_get = _fetch._get
        _fetch._get = _no_network
        self.addCleanup(setattr, _fetch, "_get", orig_get)

    def _run(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = deploy._main(["deploy.py", "plan", *argv]) or 0
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def _hawk(self):
        return _catalog_package(self.root, "hawk", 5, ["BTC", "ETH", "SOL"])

    def _venue_reads(self):
        return [t for t, _kw in self.mcp_calls if t == VENUE_READ]

    def _quotes(self):
        return [p for m, p in self.calls if m == BATCH]

    def _refusal(self, code, out, err):
        """Asserts a refusal before any quote and returns its [INVALID_REQUEST] line."""
        self.assertEqual(code, REFUSED, f"the plan was not refused (exit {code}); stdout:\n{out}\nstderr:\n{err}")
        self.assertEqual(out, "")
        self.assertIn(NOTHING, err)
        self.assertEqual([m for m, _p in self.calls if m in (BATCH, START)], [], "a quote or start was sent")
        self.assertEqual([t for t, _kw in self.mcp_calls if t.startswith("strategy_create")], [])
        self.assertEqual(list((self.root / deploy.PLAN_RECORD_DIR).glob("*.json")), [],
                         "a plan record was written, so start-plan could start it")
        [line] = [ln for ln in err.splitlines() if ln.startswith("[INVALID_REQUEST]")]
        return line

    # ----- the strategy's own cap (catalog.leverage_max) -----

    def test_hawk_at_100x_default_leverage_is_refused_naming_the_strategy_cap(self):
        self._hawk()
        code, out, err = self._run("hawk", "--variant", "lev-100|strategy.default_leverage=100|100x leverage")
        line = self._refusal(code, out, err)
        self.assertIn("strategy.default_leverage", line)
        self.assertRegex(line, r"\b100\b")
        self.assertRegex(line, r"\b5\b")
        self.assertIn("leverage_max", line)

    def test_hawk_scanner_leverage_7_is_refused(self):
        self._hawk()
        code, out, err = self._run("hawk", "--variant", "lev-7|scanner.inputs.leverage=7|7x leverage")
        line = self._refusal(code, out, err)
        self.assertIn("scanner.inputs.leverage", line)
        self.assertRegex(line, r"\b7\b")
        self.assertIn("leverage_max", line)

    def test_a_bare_leverage_name_is_checked_as_the_key_it_resolves_to(self):
        self._hawk()
        code, out, err = self._run("hawk", "--variant", "lev-10|leverage=10|10x leverage")
        line = self._refusal(code, out, err)
        self.assertIn("scanner.inputs.leverage", line)
        self.assertRegex(line, r"\b10\b")

    def test_a_leverage_setting_beside_another_setting_is_still_checked(self):
        self._hawk()
        code, out, err = self._run("hawk", "--variant", "both|minScore=7;leverage=9|pickier and 9x")
        self.assertRegex(self._refusal(code, out, err), r"\b9\b")

    def test_every_spelling_of_a_leverage_key_is_checked(self):
        self._hawk()
        for key in ("scanner.inputs.maxLeverage", "risk.max_leverage", "scanner.inputs.leverageCap",
                    "scanner.inputs.leverageDefault", "scanner.inputs.defaultLeverage", "risk.maxLeverage"):
            with self.subTest(key=key):
                self.calls.clear()
                self.mcp_calls.clear()
                code, out, err = self._run("hawk", "--variant", f"lev-9|{key}={9}|9x leverage")
                self.assertIn(key, self._refusal(code, out, err))

    def test_a_value_below_the_cap_that_differs_from_the_design_is_quoted(self):
        self._hawk()
        code, out, err = self._run("hawk", "--variant", "lev-4|scanner.inputs.leverage=4|4x leverage")
        self.assertEqual(code, 0, err)
        self.assertEqual([v["settings"] for q in self._quotes() for v in q["variants"]],
                         [{"scanner.inputs.leverage": 4}])

    def test_a_value_at_the_cap_is_quoted(self):
        _catalog_package(self.root, "calm", 5, ["BTC", "ETH", "SOL"], leverage=3)
        code, out, err = self._run("calm", "--variant", "lev-5|strategy.default_leverage=5|5x leverage")
        self.assertEqual(code, 0, err)
        self.assertEqual([v["settings"] for q in self._quotes() for v in q["variants"]],
                         [{"strategy.default_leverage": 5}])

    def test_a_strategy_not_on_disk_with_no_readable_cap_refuses_a_leverage_setting(self):
        # Not on disk, no settings list on this runtime and no catalog listing: the cap is unknown.
        code, out, err = self._run("zz-not-on-disk", "--variant", "lev-2|strategy.default_leverage=2|2x leverage")
        self.assertIn("strategy.default_leverage", self._refusal(code, out, err))

    # ----- tier lists and per-risk maps -----

    TIERS = ("      leverageTiers: [[6, 3, 20], [8, 5, 25]]\n"
             "      leverageByRisk: {apex: 4, good: 3, base: 2}\n")

    def test_a_tier_list_with_a_leverage_above_the_cap_is_refused(self):
        _catalog_package(self.root, "tiers", 5, ["BTC", "ETH"], extra_inputs=self.TIERS)
        code, out, err = self._run("tiers", "--variant",
                                   "hot|scanner.inputs.leverageTiers=[[6,3,20],[8,7,25]]|7x on the top tier")
        line = self._refusal(code, out, err)
        self.assertIn("scanner.inputs.leverageTiers", line)
        self.assertRegex(line, r"\b7\b")

    def test_a_tier_list_whose_score_and_margin_are_above_the_cap_is_quoted(self):
        # Column 1 is a score and column 3 a margin percent; only column 2 is a leverage.
        _catalog_package(self.root, "tiers", 5, ["BTC", "ETH"], extra_inputs=self.TIERS)
        code, out, err = self._run("tiers", "--variant",
                                   "picky|scanner.inputs.leverageTiers=[[6,3,20],[9,4,25]]|score 9 for 4x")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._quotes()), 1)

    def test_a_per_risk_map_with_a_leverage_above_the_cap_is_refused(self):
        _catalog_package(self.root, "tiers", 5, ["BTC", "ETH"], extra_inputs=self.TIERS)
        code, out, err = self._run("tiers", "--variant",
                                   'apex-7|scanner.inputs.leverageByRisk={"apex":7,"good":3,"base":2}|7x on apex')
        line = self._refusal(code, out, err)
        self.assertIn("scanner.inputs.leverageByRisk", line)
        self.assertRegex(line, r"\b7\b")

    # ----- Hyperliquid's cap for the strategy's coins -----

    def test_a_coin_whose_venue_max_is_below_the_strategy_cap_sets_the_cap(self):
        _catalog_package(self.root, "memes", 10, ["BTC", "ETH", "FARTCOIN"], leverage=2)
        code, out, err = self._run("memes", "--variant", "lev-5|strategy.default_leverage=5|5x leverage")
        line = self._refusal(code, out, err)
        self.assertIn("strategy.default_leverage", line)
        self.assertRegex(line, r"\b5\b")
        self.assertIn("FARTCOIN", line)
        self.assertRegex(line, r"\b3\b")
        self.assertIn("Hyperliquid", line)

    def test_a_listed_coin_missing_from_the_venue_is_refused_naming_it(self):
        _catalog_package(self.root, "gone", 5, ["BTC", "ETH", "NOTACOIN"], leverage=2)
        code, out, err = self._run("gone", "--variant", "lev-3|strategy.default_leverage=3|3x leverage")
        self.assertIn("NOTACOIN", self._refusal(code, out, err))

    def test_a_strategy_with_no_coin_list_is_refused_above_the_highest_venue_max(self):
        _catalog_package(self.root, "screener", 50, None, scope="universe", leverage=10)
        code, out, err = self._run("screener", "--variant", "lev-45|strategy.default_leverage=45|45x leverage")
        line = self._refusal(code, out, err)
        self.assertRegex(line, r"\b45\b")
        self.assertRegex(line, r"\b40\b")
        self.assertIn("Hyperliquid", line)

    def test_a_strategy_with_no_coin_list_quotes_below_the_highest_venue_max_and_its_own_cap(self):
        _catalog_package(self.root, "screener", 50, None, scope="universe", leverage=10)
        code, out, err = self._run("screener", "--variant", "lev-30|strategy.default_leverage=30|30x leverage")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._quotes()), 1)

    def test_a_failed_venue_read_refuses_a_leverage_setting_and_says_to_plan_again(self):
        self._hawk()
        for why, error, rows in (("read raises", mcp_client.MCPError("market_list_instruments HTTP 502"), VENUE),
                                 ("no instruments", None, [])):
            with self.subTest(why):
                self.calls.clear()
                self.mcp_calls.clear()
                self.venue_error, self.instruments = error, list(rows)
                code, out, err = self._run("hawk", "--variant", "lev-4|scanner.inputs.leverage=4|4x leverage")
                self.assertEqual(code, REFUSED, f"the plan was not refused (exit {code}); stderr:\n{err}")
                self.assertEqual(out, "")
                self.assertIn(NOTHING, err)
                self.assertRegex(err, r"(?i)plan again")
                self.assertEqual(self._quotes(), [])

    def test_the_venue_is_read_once_for_a_plan_with_several_leverage_settings(self):
        self._hawk()
        code, out, err = self._run("hawk", "--design", "d", "--trades", "t",
                                   "--variant", "lev-4|scanner.inputs.leverage=4|4x",
                                   "--variant", "lev-3|strategy.default_leverage=3|3x",
                                   "--variant", "lev-2|leverage=2|2x")
        self.assertEqual(code, 0, err)
        self.assertEqual(self._venue_reads(), [VENUE_READ])

    # ----- values the venue never takes -----

    def test_a_leverage_below_one_or_not_whole_is_refused(self):
        self._hawk()
        for value in ("0", "2.5", "-1"):
            with self.subTest(value=value):
                self.calls.clear()
                self.mcp_calls.clear()
                code, out, err = self._run("hawk", "--variant", f"odd|scanner.inputs.leverage={value}|odd leverage")
                line = self._refusal(code, out, err)
                self.assertIn("scanner.inputs.leverage", line)
                self.assertIn(value, line)

    # ----- where the strategy's own cap comes from -----

    def _catalog_lists(self, *records):
        """The catalog.json on github.com lists these records."""
        body = json.dumps({"skills": list(records)}).encode()

        def _get(host, path, accept, timeout):
            if path.endswith("/strategies/catalog.json"):
                return 200, body, {}
            raise OSError("no network in tests")
        _fetch._get = _get

    def test_a_strategy_not_on_disk_takes_its_cap_from_the_catalog_listing(self):
        self._catalog_lists({"id": "zz-listed", "leverage_max": 3, "assets": ["BTC", "ETH"]})
        code, out, err = self._run("zz-listed", "--variant", "lev-4|strategy.default_leverage=4|4x leverage")
        line = self._refusal(code, out, err)
        self.assertIn("leverage_max", line)
        self.assertRegex(line, r"\b3\b")
        self.calls.clear()
        self.mcp_calls.clear()
        code, out, err = self._run("zz-listed", "--variant", "lev-3|strategy.default_leverage=3|3x leverage")
        self.assertEqual(code, 0, err)
        self.assertEqual([v["settings"] for q in self._quotes() for v in q["variants"]],
                         [{"strategy.default_leverage": 3}])

    def test_a_package_with_no_leverage_max_is_held_to_the_hyperliquid_cap_only(self):
        _catalog_package(self.root, "mine", None, ["BTC", "ETH"], leverage=2)
        code, out, err = self._run("mine", "--variant", "lev-30|strategy.default_leverage=30|30x leverage")
        line = self._refusal(code, out, err)
        self.assertIn("Hyperliquid", line)
        self.assertIn("ETH", line)
        self.assertRegex(line, r"\b25\b")
        code, out, err = self._run("mine", "--variant", "lev-20|strategy.default_leverage=20|20x leverage")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._quotes()), 1)

    # ----- strategy.leverage_multipliers: fractions of each coin's Hyperliquid max -----

    def test_leverage_multipliers_that_trade_above_the_strategy_cap_are_refused(self):
        # The runtime trades at the coin's max times the multiplier, rounded down: 0.5 of BTC's 40x is 20x.
        self._hawk()
        code, out, err = self._run("hawk", "--variant",
                                   'risky|strategy.leverage_multipliers={"moderate":0.5}|half the venue max')
        line = self._refusal(code, out, err)
        self.assertIn("strategy.leverage_multipliers", line)
        self.assertIn("BTC", line)
        self.assertRegex(line, r"\b20x\b")
        self.assertIn("leverage_max", line)

    def test_leverage_multipliers_within_the_strategy_cap_are_quoted(self):
        self._hawk()
        code, out, err = self._run("hawk", "--variant",
                                   'calm|strategy.leverage_multipliers={"moderate":0.1}|a tenth of the venue max')
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._quotes()), 1)

    # ----- a batch sent through `deploy.py call senpi.simulations.startBatch` -----

    def _call(self, params):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = deploy._main(["deploy.py", "call", BATCH, "--params", json.dumps(params)]) or 0
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def _start_params(self, source, settings):
        return {"requestId": "r-1", **source, "budgetUsd": 1000, "dryRun": False, "userSaidYes": True,
                "variants": [{"label": "a", "settings": {}}, {"label": "b", "settings": settings}]}

    def test_a_start_through_call_above_the_cap_is_refused_and_nothing_is_sent(self):
        pkg = self._hawk()
        for source in ({"strategy": "hawk"}, {"packageDir": str(pkg)}):
            with self.subTest(source=source):
                self.calls.clear()
                code, out, err = self._call(self._start_params(source, {"scanner.inputs.leverage": 7}))
                line = self._refusal(code, out, err)
                self.assertIn("scanner.inputs.leverage", line)
                self.assertIn("leverage_max", line)

    def test_a_start_through_call_within_the_cap_goes_to_the_runtime(self):
        self._hawk()
        code, out, err = self._call(self._start_params({"strategy": "hawk"}, {"scanner.inputs.leverage": 4}))
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._quotes()), 1)
        self.assertEqual(self._venue_reads(), [VENUE_READ])

    def test_a_parent_batch_that_sets_leverage_is_refused_and_one_that_does_not_is_sent(self):
        parent = {"parentId": "simulation-11111111-2222-4333-8444-555555555555"}
        code, out, err = self._call(self._start_params(parent, {"strategy.default_leverage": 3}))
        self.assertIn("strategy.default_leverage", self._refusal(code, out, err))
        code, out, err = self._call(self._start_params(parent, {"scanner.inputs.minScore": 7}))
        self.assertEqual(code, 0, err)
        self.assertEqual(self._venue_reads(), [])

    # ----- a plan with no leverage setting is unchanged -----

    def test_a_plan_with_no_leverage_setting_reads_no_venue_and_prints_the_same_plan(self):
        self._hawk()
        code, out, err = self._run("hawk", "--design", "buys breakouts", "--trades", "a few times a week",
                                   "--variant", "pickier|scanner.inputs.minScore=7|pickier entries",
                                   "--variant", "wider-stop|exit.dsl_preset.phase1.max_loss_pct=9|a looser stop",
                                   "--variant", "as-designed|-|the strategy as it is")
        self.assertEqual(code, 0, err)
        self.assertEqual(self._venue_reads(), [])
        self.assertEqual(out.strip().splitlines(), [
            "Test plan for hawk, on virtual money (nothing real moves): 3 versions: 2 variations plus "
            "as-designed, the strategy as it is.",
            "1. as-designed (as designed): buys breakouts · trades a few times a week · $1,000 · "
            "10 credits an hour",
            "2. pickier: pickier entries (scanner.inputs.minScore = 7) · trades a few times a week · $1,000 · "
            "10 credits an hour",
            "3. wider-stop: a looser stop (exit.dsl_preset.phase1.max_loss_pct = 9) · trades a few times a week · "
            "$1,000 · 10 credits an hour",
            "All 3: 30 credits an hour (720 a day). Nothing has started.",
            "Simulate these first, or take it live as it is now?"])


    # ----- settings named for leverage that are not a leverage a position opens at -----

    def test_a_minimum_leverage_of_0_is_quoted(self):
        self._hawk()
        code, out, err = self._run("hawk", "--variant", "any|scanner.inputs.minLeverage=0|any coin")
        self.assertEqual(code, 0, err)
        self.assertEqual([v["settings"] for q in self._quotes() for v in q["variants"]],
                         [{"scanner.inputs.minLeverage": 0}])

    def test_a_minimum_leverage_above_the_cap_is_refused(self):
        # A floor under the leverage a position opens at: above the cap, a position would open above it.
        self._hawk()
        line = self._refusal(*self._run("hawk", "--variant", "floor|scanner.inputs.minLeverage=7|at least 7x"))
        self.assertIn("scanner.inputs.minLeverage", line)
        self.assertIn("leverage_max", line)

    def test_settings_that_only_pick_coins_by_their_venue_max_are_quoted_with_no_venue_read(self):
        self._hawk()
        for key, value in (("scanner.inputs.minLeverageStrict", "true"), ("scanner.inputs.minMaxLeverage", "20"),
                           ("scanner.inputs.ipopMaxLeverageCap", "8")):
            with self.subTest(key=key):
                self.calls.clear()
                self.mcp_calls.clear()
                code, out, err = self._run("hawk", "--variant", f"pick|{key}={value}|another pick of coins")
                self.assertEqual(code, 0, err)
                self.assertEqual(len(self._quotes()), 1)
                self.assertEqual(self._venue_reads(), [])

    def test_tier_rows_written_as_maps_are_read_by_their_leverage(self):
        _catalog_package(self.root, "tiers", 5, ["BTC", "ETH"], extra_inputs=self.TIERS)
        line = self._refusal(*self._run(
            "tiers", "--variant", 'hot|scanner.inputs.leverageTiers=[{"min_score":11,"leverage":7}]|7x on apex'))
        self.assertIn("scanner.inputs.leverageTiers", line)
        self.assertIn("leverage_max", line)
        self.calls.clear()
        self.mcp_calls.clear()
        code, out, err = self._run(
            "tiers", "--variant", 'calm|scanner.inputs.leverageTiers=[{"min_score":11,"leverage":4}]|4x on apex')
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._quotes()), 1)

    # ----- a catalog batch runs the catalog's package, not a copy on this box -----

    def test_a_catalog_strategy_takes_its_cap_from_the_catalog_before_its_copy_on_disk(self):
        _catalog_package(self.root, "zz-stale", 9, ["BTC", "ETH"], leverage=2)
        self._catalog_lists({"id": "zz-stale", "version": "1.1.0", "leverage_max": 5, "assets": ["BTC", "ETH"]})
        line = self._refusal(*self._run("zz-stale", "--variant", "lev-7|strategy.default_leverage=7|7x leverage"))
        self.assertRegex(line, r"\b5\b")
        self.assertIn("leverage_max", line)

    # ----- a variation of a running simulation (`parentId`) -----

    PARENT = "simulation-11111111-2222-4333-8444-555555555555"

    def _parent_runs(self, source, listed=True):
        """`strategy_list {simulation: true}` lists PARENT (when `listed`) with this `strategyMetadata.source`."""
        sent = mcp_client.MCPClient.mcp_call

        def _mcp_call(client, tool, timeout=12, **kw):
            if tool == "strategy_list":
                self.mcp_calls.append((tool, kw))
                rows = [{"id": self.PARENT, "status": "ACTIVE", "simulation": True,
                         "strategyMetadata": {"skillName": "hawk-a1b2c3-1", "source": source}}] if listed else []
                return {"data": {"simulation_routing": True, "strategies": rows}}
            return sent(client, tool, timeout, **kw)
        mcp_client.MCPClient.mcp_call = _mcp_call
        self.addCleanup(setattr, mcp_client.MCPClient, "mcp_call", sent)

    def test_a_parent_batch_takes_the_cap_of_the_catalog_strategy_its_simulation_runs(self):
        self._hawk()  # hawk 1.0.0 on disk; the catalog lists a later hawk, so the copy on disk holds 1.0.0
        self._parent_runs({"catalogId": "hawk", "catalogVersion": "1.0.0", "instance": "main", "modified": False})
        parent = {"parentId": self.PARENT}
        line = self._refusal(*self._call(self._start_params(parent, {"scanner.inputs.leverage": 7})))
        self.assertIn("scanner.inputs.leverage", line)
        self.assertIn("leverage_max", line)
        self.calls.clear()
        self.mcp_calls.clear()
        code, out, err = self._call(self._start_params(parent, {"scanner.inputs.leverage": 4}))
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._quotes()), 1)
        self.assertEqual([t for t, _kw in self.mcp_calls], ["strategy_list", VENUE_READ])

    def test_a_parent_batch_reads_the_catalog_at_the_version_its_simulation_runs(self):
        self._catalog_lists({"id": "zz-cat", "version": "2.0.0", "leverage_max": 3, "assets": ["BTC", "ETH"]})
        self._parent_runs({"catalogId": "zz-cat", "catalogVersion": "2.0.0", "instance": "main", "modified": False})
        line = self._refusal(*self._call(self._start_params({"parentId": self.PARENT},
                                                            {"strategy.default_leverage": 4})))
        self.assertRegex(line, r"\b3\b")
        self.assertIn("leverage_max", line)

    def test_a_parent_batch_whose_strategy_cannot_be_told_is_refused(self):
        self._catalog_lists({"id": "zz-cat", "version": "2.0.0", "leverage_max": 3, "assets": ["BTC", "ETH"]})
        for why, source, listed in (
                ("code changed", {"catalogId": "zz-cat", "catalogVersion": "2.0.0", "modified": True}, True),
                ("not a catalog strategy", {"modified": True}, True),
                ("a version neither the catalog nor this box holds",
                 {"catalogId": "zz-cat", "catalogVersion": "1.0.0", "modified": False}, True),
                ("not one of the user's simulations", None, False)):
            with self.subTest(why):
                self.calls.clear()
                self.mcp_calls.clear()
                self._parent_runs(source, listed)
                line = self._refusal(*self._call(self._start_params({"parentId": self.PARENT},
                                                                    {"strategy.default_leverage": 2})))
                self.assertIn("strategy.default_leverage", line)
                self.assertEqual(self._venue_reads(), [])

    # ----- values too large for a float -----

    HUGE = "1" + "0" * 400

    def test_a_leverage_too_large_for_a_float_is_refused_not_a_crash(self):
        self._hawk()
        for name, run in (
                ("tier list in plan", lambda: self._run(
                    "hawk", "--variant", f"big|scanner.inputs.leverageTiers=[[6,{self.HUGE},20]]|a huge tier")),
                ("number in call", lambda: self._call(self._start_params(
                    {"strategy": "hawk"}, {"scanner.inputs.leverage": int(self.HUGE)}))),
                ("multipliers in call", lambda: self._call(self._start_params(
                    {"strategy": "hawk"}, {"strategy.leverage_multipliers": {"moderate": int(self.HUGE)}})))):
            with self.subTest(name):
                self.calls.clear()
                line = self._refusal(*run())
                self.assertIn("leverage", line)

    # ----- start-plan with a plan recorded before leverage settings were checked -----

    def _start_plan(self):
        orig_wait = deploy.cmd_batch_wait
        deploy.cmd_batch_wait = lambda _a: 0
        self.addCleanup(setattr, deploy, "cmd_batch_wait", orig_wait)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = deploy._main(["deploy.py", "start-plan", "hawk", "--user-said-yes"]) or 0
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def _unchecked_record(self, variants):
        """A plan record as `plan` wrote it before it checked leverage settings."""
        deploy._write_plan_record("hawk", [1000.0], variants, None)
        path = deploy._plan_record_path("hawk")
        rec = json.loads(path.read_text())
        rec.pop("leverage_checked", None)
        path.write_text(json.dumps(rec))

    def test_start_plan_refuses_an_unchecked_recorded_plan_whose_leverage_is_above_the_cap(self):
        # The runtime keeps a quote for 6 hours, so a yes in that time would start the 100x row.
        self._hawk()
        self._unchecked_record([{"label": "lev-100", "settings": {"strategy.default_leverage": 100}}])
        code, out, err = self._start_plan()
        self.assertEqual(code, REFUSED, f"stdout:\n{out}\nstderr:\n{err}")
        self.assertEqual([p for m, p in self.calls if m == BATCH], [], "a batch was started")
        [line] = [ln for ln in err.splitlines() if ln.startswith("[INVALID_REQUEST]")]
        self.assertIn("strategy.default_leverage = 100", line)
        self.assertIn("leverage_max", line)

    def test_start_plan_starts_an_unchecked_recorded_plan_within_the_cap(self):
        self._hawk()
        self._unchecked_record([{"label": "lev-4", "settings": {"scanner.inputs.leverage": 4}}])
        self._start_plan()
        self.assertEqual([[v["settings"] for v in p["variants"]] for m, p in self.calls if m == BATCH],
                         [[{"scanner.inputs.leverage": 4}]])
        self.assertEqual(self._venue_reads(), [VENUE_READ])

    def test_start_plan_of_a_plan_that_checked_its_leverage_reads_no_venue(self):
        self._hawk()
        code, out, err = self._run("hawk", "--variant", "lev-4|scanner.inputs.leverage=4|4x leverage")
        self.assertEqual(code, 0, err)
        self.mcp_calls.clear()
        self.calls.clear()
        self._start_plan()
        self.assertEqual([[v["settings"] for v in p["variants"]] for m, p in self.calls if m == BATCH],
                         [[{"scanner.inputs.leverage": 4}]])
        self.assertEqual(self._venue_reads(), [])

if __name__ == "__main__":
    unittest.main()
