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
from unittest import mock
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
VENUE_ARGS = {"fields": ["max_leverage"], "include_delisted": False, "limit": 500}
VENUE = [
    {"name": "BTC", "max_leverage": 40, "is_delisted": False},
    {"name": "ETH", "max_leverage": 25, "is_delisted": False},
    {"name": "SOL", "max_leverage": 20, "is_delisted": False},
    {"name": "DOGE", "max_leverage": 10, "is_delisted": False},
    {"name": "FARTCOIN", "max_leverage": 3, "is_delisted": False},
    {"name": "NIL", "max_leverage": 3, "is_delisted": False},
    {"name": "xyz:NVDA", "max_leverage": 20, "is_delisted": False},
]


def _runtime(name, leverage, extra_inputs=""):
    """main/runtime.yaml with `leverage` as both `strategy.default_leverage` and `scanner.inputs.leverage`, or
    neither when it is None."""
    default = "" if leverage is None else f"  default_leverage: {leverage}\n"
    scanner = "" if leverage is None else f"      leverage: {leverage}\n"
    return f"""name: {name}-main
strategy:
  wallet: "${{{name.upper().replace('-', '_')}_WALLET}}"
{default}scanners:
  - name: breakouts
    type: external_scanner
    path: ./scanners
    entrypoint: scan.py
    inputs:
{scanner}      minScore: 5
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


def _own_runtime(name, book, strategy="  default_leverage: 5\n", inputs="      leverage: 5\n"):
    """One book's runtime.yaml of the user's own package: `strategy` and `inputs` are the lines under
    `strategy:` (after its wallet) and the scanner's `inputs:` (beside `minScore: 5`)."""
    return f"""name: {name}-{book}
group: {name}
strategy:
  wallet: "${{{name.upper().replace('-', '_')}_{book.upper()}_WALLET}}"
{strategy}scanners:
  - name: breakouts
    type: external_scanner
    path: ./scanners
    entrypoint: scan.py
    inputs:
      minScore: 5
{inputs}exit:
  dsl_preset:
    phase1:
      max_loss_pct: 8
"""


def _own_package(root, name, books, leverage_max=None, assets=("BTC", "ETH")):
    """The user's own package (no `catalog.tier`), planned by its directory, so a simulation of it runs its
    own files (`packageDir`). `books` maps each book (instance) to its runtime.yaml. With no `leverage_max`
    the strategy states no cap of its own; with no `assets` it lists no coins."""
    pkg = root / name
    lines = ["schema_version: 1", f"id: {name}", 'version: "1.0.0"', "catalog:", f"  name: {name}",
             f"  asset_scope: {'basket' if assets else 'universe'}"]
    if leverage_max is not None:
        lines.append(f"  leverage_max: {leverage_max}")
    if assets:
        lines.append(f"  assets: [{', '.join(assets)}]")
    lines.append("instances:")
    for book, text in books.items():
        (pkg / book / "scanners").mkdir(parents=True)
        (pkg / book / "runtime.yaml").write_text(text)
        (pkg / book / "scanners" / "scan.py").write_text("")
        lines += [f"  - name: {book}", f"    runtime: {book}/runtime.yaml",
                  f"    wallet_env: {name.upper().replace('-', '_')}_{book.upper()}_WALLET",
                  f"    funding_share: {1 / len(books)}"]
    (pkg / "strategy.yaml").write_text("\n".join(lines) + "\n")
    return pkg


class PlanLeverageCap(unittest.TestCase):
    def setUp(self):
        self.calls, self.mcp_calls = [], []
        self.instruments = list(VENUE)
        self.venue_error = None
        self.venue_truncated = False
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
                rows = [{"name": r["name"], "max_leverage": r["max_leverage"]} for r in self.instruments]
                return {"data": {"count": len(rows), "total_matched": len(rows) + self.venue_truncated,
                                 "truncated": self.venue_truncated, "instruments": rows}}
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

    def test_a_value_within_the_highest_max_among_the_coins_is_quoted(self):
        # Each coin trades at no more than its own Hyperliquid max: NIL's 3x does not cap what BTC trades at.
        _catalog_package(self.root, "legs", 5, ["BTC", "NIL"], leverage=2)
        code, out, err = self._run("legs", "--variant", "lev-5|strategy.default_leverage=5|5x leverage")
        self.assertEqual(code, 0, err)
        self.assertEqual([v["settings"] for q in self._quotes() for v in q["variants"]],
                         [{"strategy.default_leverage": 5}])

    def test_a_value_above_every_coins_max_is_refused_naming_the_highest(self):
        _catalog_package(self.root, "memes", 50, ["ETH", "SOL", "NIL"], leverage=2)
        line = self._refusal(*self._run("memes", "--variant", "lev-30|strategy.default_leverage=30|30x leverage"))
        self.assertIn("strategy.default_leverage = 30 is above 25", line)
        self.assertIn("ETH", line)
        self.assertIn("Hyperliquid", line)

    def test_a_listed_coin_the_venue_does_not_list_is_left_out_of_the_venue_cap(self):
        _catalog_package(self.root, "gone", 50, ["BTC", "NOTACOIN"], leverage=2)
        line = self._refusal(*self._run("gone", "--variant", "lev-45|strategy.default_leverage=45|45x leverage"))
        self.assertIn("is above 40", line)
        self.assertIn("BTC", line)
        self.calls.clear()
        self.mcp_calls.clear()
        code, out, err = self._run("gone", "--variant", "lev-30|strategy.default_leverage=30|30x leverage")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._quotes()), 1)

    def test_a_strategy_none_of_whose_coins_the_venue_lists_is_held_to_its_leverage_max_alone(self):
        _catalog_package(self.root, "gone", 5, ["NOTACOIN"], leverage=2)
        line = self._refusal(*self._run("gone", "--variant", "lev-7|strategy.default_leverage=7|7x leverage"))
        self.assertIn("is above 5", line)
        self.assertIn("leverage_max", line)
        code, out, err = self._run("gone", "--variant", "lev-5|strategy.default_leverage=5|5x leverage")
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._quotes()), 1)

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

    def test_a_venue_read_that_fails_or_is_cut_checks_against_leverage_max_alone(self):
        self._hawk()
        for why, error, rows, cut in (
                ("read raises", mcp_client.MCPError("market_list_instruments HTTP 502"), VENUE, False),
                ("no instruments", None, [], False),
                ("answer cut", None, VENUE, True)):
            with self.subTest(why):
                self.calls.clear()
                self.mcp_calls.clear()
                shutil.rmtree(self.root / deploy.PLAN_RECORD_DIR, ignore_errors=True)
                self.venue_error, self.instruments, self.venue_truncated = error, list(rows), cut
                line = self._refusal(*self._run("hawk", "--variant", "lev-7|scanner.inputs.leverage=7|7x leverage"))
                self.assertIn("scanner.inputs.leverage = 7 is above 5", line)
                self.assertIn("leverage_max", line)
                code, out, err = self._run("hawk", "--variant", "lev-4|scanner.inputs.leverage=4|4x leverage")
                self.assertEqual(code, 0, err)
                self.assertEqual(len(self._quotes()), 1)

    def test_a_venue_read_that_fails_or_is_cut_with_no_leverage_max_leaves_nothing_to_check(self):
        pkg = _own_package(self.root, "mine", {"swing": _own_runtime("mine", "swing", "  default_leverage: 100\n")})
        for why, error, cut in (("read raises", mcp_client.MCPError("market_list_instruments HTTP 502"), False),
                                ("answer cut", None, True)):
            with self.subTest(why):
                self.calls.clear()
                self.venue_error, self.venue_truncated = error, cut
                code, out, err = self._run(str(pkg))
                self.assertEqual(code, 0, err)
                self.assertEqual(len(self._quotes()), 1)

    def test_the_venue_is_read_once_for_a_plan_with_several_leverage_settings(self):
        self._hawk()
        code, out, err = self._run("hawk", "--design", "d", "--trades", "t",
                                   "--variant", "lev-4|scanner.inputs.leverage=4|4x",
                                   "--variant", "lev-3|strategy.default_leverage=3|3x",
                                   "--variant", "lev-2|leverage=2|2x")
        self.assertEqual(code, 0, err)
        self.assertEqual(self._venue_reads(), [VENUE_READ])
        self.assertEqual([kw for t, kw in self.mcp_calls if t == VENUE_READ], [VENUE_ARGS])

    # ----- values the venue does not take -----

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

    def test_a_leverage_max_that_is_not_a_leverage_refuses_a_leverage_setting(self):
        _catalog_package(self.root, "broken", 0, ["BTC", "ETH"], leverage=2)
        line = self._refusal(*self._run("broken", "--variant", "lev-3|strategy.default_leverage=3|3x leverage"))
        self.assertIn("catalog.leverage_max (0)", line)
        self.assertEqual(self._venue_reads(), [])

    def test_a_package_with_no_leverage_max_is_held_to_the_hyperliquid_cap_only(self):
        _catalog_package(self.root, "mine", None, ["BTC", "ETH"], leverage=2)
        code, out, err = self._run("mine", "--variant", "lev-45|strategy.default_leverage=45|45x leverage")
        line = self._refusal(code, out, err)
        self.assertIn("Hyperliquid", line)
        self.assertIn("BTC", line)
        self.assertRegex(line, r"\b40\b")
        code, out, err = self._run("mine", "--variant", "lev-30|strategy.default_leverage=30|30x leverage")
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

    def test_leverage_multipliers_that_are_not_a_map_of_numbers_are_refused(self):
        self._hawk()
        line = self._refusal(*self._run("hawk", "--variant", "flat|strategy.leverage_multipliers=0.5|half"))
        self.assertIn("strategy.leverage_multipliers", line)
        self.assertIn("map", line)
        self.assertEqual(self._venue_reads(), [])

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

    def test_a_parent_batch_is_refused_when_the_users_simulations_cannot_be_read(self):
        parent = {"parentId": "simulation-11111111-2222-4333-8444-555555555555"}
        line = self._refusal(*self._call(self._start_params(parent, {"strategy.default_leverage": 3})))
        self.assertIn("strategy.default_leverage", line)
        self.assertIn("simulations could not be read", line)
        self.assertIn("Send this call again in a minute", line)

    def test_a_batch_that_names_no_strategy_is_refused_a_leverage_setting(self):
        line = self._refusal(*self._call(self._start_params({}, {"scanner.inputs.leverage": 3})))
        self.assertIn("scanner.inputs.leverage", line)
        self.assertIn("names no catalog id", line)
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

    def test_a_parent_batch_on_a_version_no_longer_held_takes_the_current_catalog_record(self):
        self._catalog_lists({"id": "zz-cat", "version": "2.0.0", "leverage_max": 3, "assets": ["BTC", "ETH"]})
        self._parent_runs({"catalogId": "zz-cat", "catalogVersion": "1.0.0", "instance": "main", "modified": False})
        parent = {"parentId": self.PARENT}
        line = self._refusal(*self._call(self._start_params(parent, {"strategy.default_leverage": 4})))
        self.assertIn("strategy.default_leverage = 4 is above 3", line)
        self.assertIn("leverage_max", line)
        self.calls.clear()
        self.mcp_calls.clear()
        code, out, err = self._call(self._start_params(parent, {"strategy.default_leverage": 3}))
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._quotes()), 1)

    def test_a_parent_batch_whose_strategy_cannot_be_told_is_refused_with_a_step_that_can_work(self):
        # Asking again cannot change these, so the refusal gives the next step instead of a retry.
        self._catalog_lists({"id": "zz-cat", "version": "2.0.0", "leverage_max": 3, "assets": ["BTC", "ETH"]})
        for why, source, listed, step in (
                ("code changed", {"catalogId": "zz-cat", "catalogVersion": "2.0.0", "modified": True}, True,
                 "as a new strategy"),
                ("no catalog id", {"catalogVersion": "2.0.0", "modified": False}, True, "as a new strategy"),
                ("not one of the user's simulations", None, False, "Check the simulation id")):
            with self.subTest(why):
                self.calls.clear()
                self.mcp_calls.clear()
                self._parent_runs(source, listed)
                line = self._refusal(*self._call(self._start_params({"parentId": self.PARENT},
                                                                    {"strategy.default_leverage": 2})))
                self.assertIn("strategy.default_leverage", line)
                self.assertIn(step, line)
                self.assertNotIn("again in a minute", line)
                self.assertEqual(self._venue_reads(), [])


    # ----- a package's own leverage values: a simulation of the user's own package runs its files -----
    # Every row of a plan of the user's own package starts its files: the design row as they are, and each
    # variation with only its own settings changed. So the package's own leverage values, in every book, are
    # held to the same cap as a variation's: its catalog.leverage_max when it states one, and Hyperliquid's
    # max for its coins (the highest on the venue with no coin list).

    BOOK = "swing"

    def _own(self, strategy="  default_leverage: 5\n", inputs="      leverage: 5\n", **kw):
        return _own_package(self.root, "mine", {self.BOOK: _own_runtime("mine", self.BOOK, strategy, inputs)}, **kw)

    def test_an_own_package_edited_to_100x_is_refused_when_planned_as_it_is(self):
        pkg = self._own(strategy="  default_leverage: 100\n")
        line = self._refusal(*self._run(str(pkg)))
        self.assertIn(self.BOOK, line)
        self.assertIn("strategy.default_leverage", line)
        self.assertRegex(line, r"\b100\b")
        self.assertRegex(line, r"\b40\b")  # BTC's Hyperliquid max, the higher of its two coins
        self.assertIn("BTC", line)
        self.assertIn("Hyperliquid", line)

    def test_every_own_leverage_key_and_floor_above_the_cap_is_refused(self):
        # As a scanner input, each set to 45: above BTC's 40. Floors (minLeverage, leverageMin) are held to it too.
        for key in sorted((deploy.LEVERAGE_KEYS | deploy.LEVERAGE_FLOORS) - {deploy.LEVERAGE_MULTIPLIERS}):
            with self.subTest(key=key):
                self.calls.clear()
                self.mcp_calls.clear()
                shutil.rmtree(self.root / "mine", ignore_errors=True)
                pkg = self._own(inputs=f"      {key}: 45\n")
                line = self._refusal(*self._run(str(pkg)))
                self.assertIn(f"scanner.inputs.{key}", line)
                self.assertRegex(line, r"\b45\b")

    def test_an_own_tier_list_with_a_leverage_above_the_cap_is_refused(self):
        # Column 2 of [score, leverage, margin] is the leverage: 45 is above BTC's 40; 50 is a margin percent.
        pkg = self._own(inputs="      leverageTiers: [[6, 3, 20], [8, 45, 50]]\n")
        line = self._refusal(*self._run(str(pkg)))
        self.assertIn("scanner.inputs.leverageTiers", line)
        self.assertRegex(line, r"\b45\b")

    def test_own_leverage_multipliers_that_trade_above_the_packages_leverage_max_are_refused(self):
        # No default_leverage, so the runtime trades at the coin's max times the multiplier of its trading risk
        # (moderate when none is set): 0.5 of BTC's 40x is 20x, above the package's own leverage_max of 5.
        pkg = self._own(strategy="  leverage_multipliers:\n    moderate: 0.5\n", leverage_max=5)
        line = self._refusal(*self._run(str(pkg)))
        self.assertIn("strategy.leverage_multipliers", line)
        self.assertRegex(line, r"\b20x\b")
        self.assertIn("leverage_max", line)

    def test_own_leverage_multipliers_too_large_for_a_float_product_are_read_as_the_runtime_reads_them(self):
        # 40 x 1e308 overflows to infinity: the runtime trades at BTC's 40x (above 5); with -1e308, at 1x.
        for multiplier, refused in (("1.0e+308", True), ("-1.0e+308", False)):
            with self.subTest(multiplier=multiplier):
                self.calls.clear()
                self.mcp_calls.clear()
                shutil.rmtree(self.root / "mine", ignore_errors=True)
                pkg = self._own(strategy=f"  leverage_multipliers:\n    moderate: {multiplier}\n", inputs="",
                                leverage_max=5)
                if refused:
                    self.assertRegex(self._refusal(*self._run(str(pkg))), r"\b40x\b")
                else:
                    code, out, err = self._run(str(pkg))
                    self.assertEqual(code, 0, err)
                    self.assertEqual(len(self._quotes()), 1)

    def test_own_leverage_multipliers_are_not_checked_when_default_leverage_is_set(self):
        # With default_leverage set the runtime opens at it and never reads the multipliers.
        pkg = self._own(strategy="  default_leverage: 3\n  trading_risk: aggressive\n  leverage_multipliers:\n"
                                 "    aggressive: 1.0\n", leverage_max=5)
        code, out, err = self._run(str(pkg))
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._quotes()), 1)

    def test_own_leverage_multipliers_are_checked_only_for_the_trading_risk_in_use(self):
        # 0.1 of BTC's 40x is 4x, within leverage_max 5; 1.0 of it is 40x, above it.
        for risk, refused in (("aggressive", True), ("conservative", False)):
            with self.subTest(risk=risk):
                self.calls.clear()
                self.mcp_calls.clear()
                shutil.rmtree(self.root / "mine", ignore_errors=True)
                pkg = self._own(strategy=f"  trading_risk: {risk}\n  leverage_multipliers:\n    conservative: 0.1\n"
                                         "    aggressive: 1.0\n", leverage_max=5)
                if refused:
                    line = self._refusal(*self._run(str(pkg)))
                    self.assertIn("strategy.leverage_multipliers", line)
                    self.assertRegex(line, r"\b40x\b")
                else:
                    code, out, err = self._run(str(pkg))
                    self.assertEqual(code, 0, err)
                    self.assertEqual(len(self._quotes()), 1)

    def test_a_rows_leverage_multipliers_are_not_checked_when_its_package_sets_default_leverage(self):
        pkg = self._own(leverage_max=5)  # default_leverage: 5
        code, out, err = self._call({
            "requestId": "r-1", "packageDir": str(pkg), "budgetUsd": 1000, "dryRun": True,
            "variants": [{"label": "risky", "settings": {"strategy.leverage_multipliers": {"moderate": 0.5}}}]})
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._quotes()), 1)

    # ----- sizingTiers rows: some carry a leverage beside their margin -----

    def test_own_sizing_tiers_with_a_leverage_above_the_cap_are_refused(self):
        pkg = self._own(inputs="      sizingTiers:\n        - { minScore: 9, leverage: 3, marginPct: 0.2 }\n"
                               "        - { minScore: 12, leverage: 50, marginPct: 0.3 }\n")
        line = self._refusal(*self._run(str(pkg)))
        self.assertIn("scanner.inputs.sizingTiers", line)
        self.assertRegex(line, r"\b50\b")

    def test_sizing_tiers_rows_with_no_leverage_are_skipped(self):
        pkg = self._own(strategy="", inputs="      sizingTiers:\n        - { minScore: 9, marginPct: 0.2 }\n")
        code, out, err = self._run(str(pkg))
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._quotes()), 1)
        self.assertEqual(self._venue_reads(), [])

    def test_a_variations_sizing_tiers_are_checked_by_their_leverage(self):
        _catalog_package(self.root, "tiers", 5, ["BTC", "ETH"],
                         extra_inputs="      sizingTiers: [{minScore: 9, leverage: 3, marginPct: 0.2}]\n")
        line = self._refusal(*self._run(
            "tiers", "--variant", 'hot|scanner.inputs.sizingTiers=[{"minScore":9,"leverage":7,"marginPct":0.2}]|7x'))
        self.assertIn("scanner.inputs.sizingTiers", line)
        self.assertIn("leverage_max", line)
        self.calls.clear()
        self.mcp_calls.clear()
        code, out, err = self._run(
            "tiers", "--variant", 'calm|scanner.inputs.sizingTiers=[{"minScore":9,"leverage":4,"marginPct":0.2}]|4x')
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._quotes()), 1)

    def test_an_own_package_at_its_leverage_max_with_a_coin_below_it_quotes(self):
        # As Spider ships: leverage_max 5, default 5, and NIL at 3x on Hyperliquid; BTC trades at 5x.
        pkg = self._own(leverage_max=5, assets=("BTC", "NIL"))
        code, out, err = self._run(str(pkg))
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._quotes()), 1)

    def test_an_own_value_above_the_cap_in_a_second_book_is_refused_naming_that_book(self):
        pkg = _own_package(self.root, "mine", {
            "swing": _own_runtime("mine", "swing"),
            "scalp": _own_runtime("mine", "scalp", inputs="      leverage: 50\n")})
        line = self._refusal(*self._run(str(pkg)))
        self.assertIn("scalp", line)
        self.assertIn("scanner.inputs.leverage", line)
        self.assertRegex(line, r"\b50\b")

    def test_an_own_value_takes_the_same_cap_as_a_variation(self):
        # The strategy's leverage_max when below Hyperliquid's; else the highest venue max among its coins; with
        # no coin list the highest venue max (BTC's 40 both times).
        for why, kw, value, named in (
                ("leverage_max", {"leverage_max": 5}, 7, ("leverage_max", r"\b5\b")),
                ("highest coin", {"assets": ("ETH", "SOL")}, 30, ("ETH", r"\b25\b", "Hyperliquid")),
                ("no coin list", {"assets": None}, 45, (r"\b40\b", "Hyperliquid"))):
            with self.subTest(why):
                self.calls.clear()
                self.mcp_calls.clear()
                shutil.rmtree(self.root / "mine", ignore_errors=True)
                pkg = self._own(strategy=f"  default_leverage: {value}\n", inputs="", **kw)
                line = self._refusal(*self._run(str(pkg)))
                for text in named:
                    self.assertRegex(line, text)

    def test_an_own_design_row_above_the_cap_is_refused_in_a_plan_with_variations(self):
        pkg = self._own(strategy="  default_leverage: 100\n")
        line = self._refusal(*self._run(str(pkg), "--design", "d", "--trades", "t",
                                        "--variant", "pickier|scanner.inputs.minScore=7|pickier",
                                        "--variant", "pickiest|scanner.inputs.minScore=8|pickiest"))
        self.assertIn("strategy.default_leverage", line)
        self.assertRegex(line, r"\b100\b")

    def test_variations_within_the_cap_do_not_clear_an_own_value_above_it(self):
        # The design row starts the package's own 50x beside the 4x and 3x variations.
        pkg = self._own(inputs="      leverage: 50\n")
        line = self._refusal(*self._run(str(pkg), "--design", "d", "--trades", "t",
                                        "--variant", "lev-4|scanner.inputs.leverage=4|4x",
                                        "--variant", "lev-3|scanner.inputs.leverage=3|3x"))
        self.assertIn("scanner.inputs.leverage", line)
        self.assertRegex(line, r"\b50\b")

    def test_a_replacement_planned_from_an_own_package_above_the_cap_is_refused(self):
        self._parent_runs({"catalogId": "mine", "catalogVersion": "1.0.0", "modified": True})
        pkg = self._own(strategy="  default_leverage: 100\n")
        line = self._refusal(*self._run(str(pkg), "--replaces", self.PARENT))
        self.assertIn("strategy.default_leverage", line)
        self.assertRegex(line, r"\b100\b")

    def test_create_simulation_starts_nothing_for_an_own_package_above_the_cap(self):
        # The start runs what the plan recorded; an own package above the cap leaves no plan to start.
        pkg = self._own(strategy="  default_leverage: 100\n")
        self._run(str(pkg))
        starts, sent = [], _cli.gateway_call

        def _gateway(method, params=None, *a, **k):
            if method == BATCH and (params or {}).get("dryRun") is False:
                starts.append(params)
                return _answer("refused", None, "no start in this test")
            return sent(method, params, *a, **k)
        _cli.gateway_call = _gateway
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = deploy._main(["deploy.py", "create", str(pkg), "--simulation", "--user-said-yes"]) or 0
            except SystemExit as e:
                code = e.code
        self.assertEqual(starts, [], f"a start was sent (exit {code}); stderr:\n{err.getvalue()}")
        self.assertEqual(code, REFUSED, err.getvalue())

    def test_a_call_batch_of_an_own_package_above_the_cap_is_refused(self):
        pkg = self._own(strategy="  default_leverage: 100\n")
        for dry in (True, False):
            with self.subTest(dryRun=dry):
                self.calls.clear()
                params = {"requestId": "r-1", "packageDir": str(pkg), "budgetUsd": 1000, "dryRun": dry,
                          **({} if dry else {"userSaidYes": True}), "variants": [{"label": "as-is", "settings": {}}]}
                line = self._refusal(*self._call(params))
                self.assertIn("strategy.default_leverage", line)
                self.assertRegex(line, r"\b100\b")

    # Controls: within the cap, a package quotes.

    def test_an_own_package_within_the_cap_quotes_with_one_venue_read(self):
        # No leverage_max: Hyperliquid's cap for BTC (40) is the only one, so the venue is read once.
        pkg = self._own(strategy="  default_leverage: 20\n", inputs="      leverage: 20\n      minLeverage: 0\n"
                        "      minLeverageStrict: true\n      minMaxLeverage: 20\n      ipopMaxLeverageCap: 8\n")
        code, out, err = self._run(str(pkg))
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._quotes()), 1)
        self.assertEqual(self._venue_reads(), [VENUE_READ])

    def test_an_own_package_with_no_leverage_value_quotes_with_no_venue_read(self):
        pkg = self._own(strategy="", inputs="")
        code, out, err = self._run(str(pkg))
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._quotes()), 1)
        self.assertEqual(self._venue_reads(), [])

    def test_a_catalog_package_with_leverage_values_planned_as_it_is_quotes_with_no_venue_read(self):
        # A catalog batch runs the catalog's package, not these files: its own values are not checked here.
        self._hawk()  # 5x, leverage_max 5
        code, out, err = self._run("hawk")
        self.assertEqual(code, 0, err)
        self.assertEqual([v["settings"] for q in self._quotes() for v in q["variants"]], [{}])
        self.assertEqual(self._venue_reads(), [])

    # The refusal of a package's own value names its file and says to ask the user before changing it; a
    # variation's asks the user for another value.

    def test_an_own_value_above_the_cap_names_its_file_and_says_to_ask_before_changing_it(self):
        pkg = self._own(strategy="  default_leverage: 100\n")
        line = self._refusal(*self._run(str(pkg)))
        self.assertIn(f"{pkg.resolve() / 'swing' / 'runtime.yaml'} sets strategy.default_leverage = 100, above 40, ",
                      line)
        self.assertIn("Tell the user and ask before changing that file", line)
        self.assertNotIn("Set it to", line)
        self.assertNotIn("ask for a value", line)

    def test_a_variation_above_the_cap_still_says_to_ask_the_user_for_a_value(self):
        self._hawk()
        line = self._refusal(*self._run("hawk", "--variant", "lev-9|scanner.inputs.leverage=9|9x"))
        self.assertIn("Tell the user and ask for a value of 5 or less", line)

    def test_a_call_row_with_no_settings_runs_the_packages_own_values(self):
        # The runtime starts a row with no `settings` as the package is, so the own 50x runs beside lev-4.
        pkg = self._own(inputs="      leverage: 50\n")
        line = self._refusal(*self._call({
            "requestId": "r-1", "packageDir": str(pkg), "budgetUsd": 1000, "dryRun": True,
            "variants": [{"label": "as-is"}, {"label": "lev-4", "settings": {"scanner.inputs.leverage": 4}}]}))
        self.assertIn("scanner.inputs.leverage", line)
        self.assertRegex(line, r"\b50\b")

    # A catalog template of several wallets is planned by its id and runs as the user's fork of it: the fork
    # already made, edits and all, else a copy of the template on disk made by the plan.

    OWNER = "TopCharcoalVest"

    def _duo(self, leverage=5):
        """A catalog template (`catalog.tier`) of two books, `swing` and `scalp`, with `leverage` as each
        book's `strategy.default_leverage`; the plan of it reads the user's name to name their fork."""
        orig = deploy._username
        deploy._username = lambda: self.OWNER
        self.addCleanup(setattr, deploy, "_username", orig)
        schema = "    signal_data_schema:\n      score:\n        type: float\n"
        pkg = _own_package(self.root, "duo", {b: _own_runtime("duo", b, f"  default_leverage: {leverage}\n", schema)
                                              for b in ("swing", "scalp")})
        man = pkg / "strategy.yaml"
        man.write_text(man.read_text().replace("catalog:\n", "catalog:\n  tier: starter\n"))
        return pkg

    def _duo_fork(self, template):
        dest, _info = deploy._fork.fork(deploy._pkg.load(template), self.root, owner=self.OWNER, simulation=True)
        return dest

    def test_a_several_wallet_template_is_checked_by_the_users_fork_it_runs(self):
        fork = self._duo_fork(self._duo())
        swing = fork / "swing" / "runtime.yaml"
        swing.write_text(swing.read_text().replace("default_leverage: 5", "default_leverage: 100"))
        line = self._refusal(*self._run("duo"))
        self.assertIn(f"{swing.resolve()} sets strategy.default_leverage = 100, above", line)

    def test_a_users_fork_within_the_cap_quotes_whatever_the_template_on_disk_holds(self):
        template = self._duo()
        fork = self._duo_fork(template)
        for book in ("swing", "scalp"):
            rt = template / book / "runtime.yaml"
            rt.write_text(rt.read_text().replace("default_leverage: 5", "default_leverage: 100"))
        code, out, err = self._run("duo")
        self.assertEqual(code, 0, err)
        self.assertEqual([Path(q["packageDir"]).name for q in self._quotes()], [fork.name])

    def test_a_several_wallet_template_with_no_fork_yet_is_checked_by_the_template_the_fork_copies(self):
        self._duo(leverage=100)
        line = self._refusal(*self._run("duo"))
        self.assertIn("strategy.default_leverage = 100", line)
        self.assertEqual(sorted(p.name for p in self.root.iterdir() if p.name != deploy.PLAN_RECORD_DIR), ["duo"],
                         "a fork was made")

    def test_a_several_wallet_template_whose_owner_cannot_be_read_for_the_check_is_refused(self):
        # The user's name finds their fork. Read once for the check (fails) and once for the quote (answers),
        # the check would read the template while the quote runs the fork edited to 100x.
        fork = self._duo_fork(self._duo())
        swing = fork / "swing" / "runtime.yaml"
        swing.write_text(swing.read_text().replace("default_leverage: 5", "default_leverage: 100"))
        answers = iter([None])
        deploy._username = lambda: next(answers, self.OWNER)
        self._refusal(*self._run("duo"))
        self.assertEqual(self._venue_reads(), [])

    # The files a start runs are the runtime files strategy.yaml names. One this script cannot parse may still
    # parse for the runtime (its YAML reader takes a tab after a colon), so it is refused, not passed unchecked.

    def test_a_runtime_file_that_does_not_parse_here_is_refused(self):
        pkg = self._own(strategy="  default_leverage:\t100\n")
        line = self._refusal(*self._run(str(pkg)))
        self.assertIn("swing/runtime.yaml does not parse as YAML here", line)
        self.assertIn("Tell the user and ask before changing that file", line)
        self.assertEqual(self._venue_reads(), [])

    def test_a_strategy_yaml_that_does_not_parse_here_is_refused_by_call_too(self):
        pkg = self._own(strategy="", inputs="")
        man = pkg / "strategy.yaml"
        man.write_text(man.read_text().replace('version: "1.0.0"', 'version:\t"1.0.0"'))
        line = self._refusal(*self._call({"requestId": "r-1", "packageDir": str(pkg), "budgetUsd": 1000,
                                          "dryRun": True, "variants": [{"label": "as-is", "settings": {}}]}))
        self.assertIn(f"{man.resolve()} cannot be read here", line)
        self.assertIn("Tell the user and ask before changing that file", line)

    def test_a_runtime_file_strategy_yaml_names_outside_book_dirs_is_checked(self):
        pkg = self._own()
        (pkg / "books").mkdir()
        shutil.move(str(pkg / self.BOOK), str(pkg / "books" / self.BOOK))
        rt = pkg / "books" / self.BOOK / "runtime.yaml"
        rt.write_text(rt.read_text().replace("default_leverage: 5", "default_leverage: 100"))
        man = pkg / "strategy.yaml"
        man.write_text(man.read_text().replace(f"runtime: {self.BOOK}/", f"runtime: books/{self.BOOK}/"))
        line = self._refusal(*self._run(str(pkg)))
        self.assertIn("strategy.default_leverage = 100", line)
        self.assertIn(f"books/{self.BOOK}/runtime.yaml", line)

    def test_a_runtime_file_strategy_yaml_does_not_name_is_not_read(self):
        pkg = self._own()
        (pkg / "old").mkdir()
        (pkg / "old" / "runtime.yaml").write_text(_own_runtime("mine", "old", "  default_leverage: 100\n"))
        code, out, err = self._run(str(pkg))
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._quotes()), 1)

    def test_a_package_the_runtime_cannot_load_is_left_to_the_package_check(self):
        # No strategy.yaml, or a book whose runtime file is missing: the runtime refuses to load either, and
        # plan refuses it as an incomplete package, with no venue read.
        for why in ("no strategy.yaml", "no runtime file"):
            with self.subTest(why):
                self.calls.clear()
                self.mcp_calls.clear()
                shutil.rmtree(self.root / "mine", ignore_errors=True)
                pkg = self._own(strategy="  default_leverage: 100\n")
                (pkg / ("strategy.yaml" if why == "no strategy.yaml" else f"{self.BOOK}/runtime.yaml")).unlink()
                code, out, err = self._run(str(pkg))
                self.assertEqual(code, REFUSED, err)
                self.assertIn("[E_PACKAGE_INCOMPLETE]", err)
                self.assertEqual(self._quotes(), [])
                self.assertEqual(self._venue_reads(), [])

    # The runtime reads a package's files with a YAML 1.2 reader: a number written with a leading zero is a
    # decimal there (`050` is 50, `08` is 8), where PyYAML, a YAML 1.1 reader, reads `050` as octal 40.

    def test_an_own_value_with_a_leading_zero_is_read_as_the_runtime_reads_it(self):
        # No coin list: the cap is the highest max on Hyperliquid, BTC's 40.
        for written, refused in (("050", True), ("08", False)):
            with self.subTest(written=written):
                self.calls.clear()
                self.mcp_calls.clear()
                shutil.rmtree(self.root / "mine", ignore_errors=True)
                pkg = self._own(strategy=f"  default_leverage: {written}\n", inputs="", assets=None)
                if refused:
                    line = self._refusal(*self._run(str(pkg)))
                    self.assertIn("sets strategy.default_leverage = 50, above 40", line)
                else:
                    code, out, err = self._run(str(pkg))
                    self.assertEqual(code, 0, err)
                    self.assertEqual(len(self._quotes()), 1)

    def test_a_runtime_file_whose_scanners_is_not_a_list_is_refused_not_a_crash(self):
        pkg = self._own(strategy="  default_leverage: 100\n")
        rt = pkg / self.BOOK / "runtime.yaml"
        rt.write_text(rt.read_text().replace("scanners:\n", "unused:\n") + "scanners: 5\n")
        line = self._refusal(*self._run(str(pkg)))
        self.assertIn(f"{self.BOOK}/runtime.yaml", line)
        self.assertIn("Tell the user and ask before changing that file", line)

    # A setting `scanner.inputs.<key>` is written to the signal scanner only: the first scanner of the first
    # OPEN_POSITION action. Any other scanner that action takes signals from keeps its own value.

    def _two_scanners(self, signal_leverage, other_leverage):
        pkg = self._own(inputs=f"      leverage: {signal_leverage}\n")
        rt = pkg / self.BOOK / "runtime.yaml"
        rt.write_text(rt.read_text().replace("exit:\n", (
            "  - name: second\n    type: external_scanner\n    path: ./scanners\n    entrypoint: scan.py\n"
            f"    inputs:\n      leverage: {other_leverage}\n"
            "actions:\n  - name: open\n    action_type: OPEN_POSITION\n    scanners: [breakouts, second]\n"
            "exit:\n"), 1))
        return pkg

    def _every_row_sets_leverage(self, pkg):
        return self._call({"requestId": "r-1", "packageDir": str(pkg), "budgetUsd": 1000, "dryRun": True,
                           "variants": [{"label": "lev-4", "settings": {"scanner.inputs.leverage": 4}},
                                        {"label": "lev-3", "settings": {"scanner.inputs.leverage": 3}}]})

    def test_a_scanner_input_every_row_sets_still_runs_on_a_scanner_that_is_not_the_signal_scanner(self):
        line = self._refusal(*self._every_row_sets_leverage(self._two_scanners(5, 100)))
        self.assertIn("scanner.inputs.leverage = 100", line)

    def test_a_scanner_input_every_row_sets_replaces_the_signal_scanners_own_value(self):
        code, out, err = self._every_row_sets_leverage(self._two_scanners(100, 5))
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self._quotes()), 1)

    def test_an_own_scanner_leverage_above_the_cap_is_refused_when_every_row_sets_the_strategy_leverage(self):
        # Only the key each row names is left out. The package's own scanner value stays in the check, so a
        # package file above the cap is refused even when every row sets strategy.default_leverage.
        pkg = self._own(inputs="      leverage: 50\n")
        line = self._refusal(*self._call({
            "requestId": "r-1", "packageDir": str(pkg), "budgetUsd": 1000, "dryRun": True,
            "variants": [{"label": "lev-4", "settings": {"strategy.default_leverage": 4}},
                         {"label": "lev-3", "settings": {"strategy.default_leverage": 3}}]}))
        self.assertIn(f"{pkg.resolve() / self.BOOK / 'runtime.yaml'} sets scanner.inputs.leverage = 50, above 40",
                      line)

    # A host without PyYAML reads package files with the vendored reader (`_yaml`), which takes only the YAML
    # the packages use and stops, with no error, at the first line it cannot read. The runtime reads on.

    def test_a_file_the_vendored_reader_cannot_read_whole_is_refused(self):
        import _yaml
        wrapped = "description: a long line\n  wrapped onto the next\n"
        for why, edit, file, said in (
                ("wrapped line in a runtime file", lambda t: wrapped + t, "swing/runtime.yaml",
                 "swing/runtime.yaml does not parse as YAML here"),
                ("document start line", lambda t: "---\n" + t, "swing/runtime.yaml",
                 "strategy.default_leverage = 100"),
                ("second document start line", lambda t: "---\n" + t + "---\n" + t, "swing/runtime.yaml",
                 "swing/runtime.yaml does not parse as YAML here"),
                ("byte order mark", lambda t: "\ufeff" + t[t.index("strategy:"):] + t[:t.index("strategy:")],
                 "swing/runtime.yaml", "strategy.default_leverage = 100"),
                ("byte order mark before strategy.yaml's id",
                 lambda t: "\ufeffid: mine\n" + t.replace("id: mine\n", ""), "strategy.yaml",
                 "strategy.default_leverage = 100"),
                ("wrapped line in strategy.yaml", lambda t: t.replace("instances:", wrapped + "instances:"),
                 "strategy.yaml", "cannot be read here")):
            with self.subTest(why), mock.patch.object(deploy._pkg, "yaml", _yaml):
                self.calls.clear()
                self.mcp_calls.clear()
                shutil.rmtree(self.root / "mine", ignore_errors=True)
                pkg = self._own(strategy="  default_leverage: 100\n")
                (pkg / file).write_text(edit((pkg / file).read_text()))
                line = self._refusal(*self._call({
                    "requestId": "r-1", "packageDir": str(pkg), "budgetUsd": 1000, "dryRun": True,
                    "variants": [{"label": "as-is", "settings": {}}]}))
                self.assertIn(said, line)

    # ----- values too large for a float -----

    HUGE = "1" + "0" * 400

    def test_a_leverage_too_large_for_a_float_is_refused_not_a_crash(self):
        self._hawk()
        for name, run in (
                ("tier list in plan", lambda: self._run(
                    "hawk", "--variant", f"big|scanner.inputs.leverageTiers=[[6,{self.HUGE},20]]|a huge tier")),
                ("multipliers in call", lambda: self._call(self._start_params(
                    {"strategy": "hawk"}, {"strategy.leverage_multipliers": {"moderate": int(self.HUGE)}})))):
            with self.subTest(name):
                self.calls.clear()
                line = self._refusal(*run())
                self.assertIn("leverage", line)


class CatalogOwnLeverage(unittest.TestCase):
    """Every catalog strategy's own leverage values, read from its files in this repo, are whole numbers at or
    under its catalog.leverage_max: a plan of it as it is would be refused otherwise."""

    def test_every_catalog_strategys_own_leverage_is_within_its_leverage_max(self):
        import _pkg
        keys = deploy.LEVERAGE_SETTINGS - {deploy.LEVERAGE_MULTIPLIERS}
        bad, checked = [], 0
        for manifest in sorted((Path(__file__).resolve().parents[2] / "strategies").glob("*/strategy.yaml")):
            doc = _pkg.yaml.safe_load(manifest.read_text()) or {}
            cap = (doc.get("catalog") or {}).get("leverage_max")
            for inst in doc.get("instances") or []:
                runtime = _pkg.yaml.safe_load((manifest.parent / inst["runtime"]).read_text()) or {}
                own = [(f"strategy.{k}", v) for k, v in (runtime.get("strategy") or {}).items() if k in keys]
                own += [(f"scanner.inputs.{k}", v) for sc in runtime.get("scanners") or []
                        for k, v in (sc.get("inputs") or {}).items() if k in keys]
                for key, value in own:
                    checked += 1
                    lowest = 0 if key.rsplit(".", 1)[-1] in deploy.LEVERAGE_FLOORS else 1
                    held = deploy._leverages_of(key, value) or []
                    whole = bool(held) and all(isinstance(n, (int, float)) and not isinstance(n, bool)
                                               and n >= lowest and float(n).is_integer() for n in held)
                    if not isinstance(cap, (int, float)) or not whole or max(held) > cap:
                        bad.append(f"{manifest.parent.name}/{inst.get('name')}: {key} = {value!r} "
                                   f"(leverage_max {cap!r})")
        self.assertGreater(checked, 0)
        self.assertEqual(bad, [], f"{len(bad)} own leverage values a plan would refuse")

    def test_every_catalog_package_is_read_for_its_own_leverage_by_both_readers(self):
        # With PyYAML and with the vendored reader of a host without it: no catalog package is refused as
        # unreadable, so a user's package made from one is not either.
        import _pkg
        import _yaml
        refused = []
        for manifest in sorted((Path(__file__).resolve().parents[2] / "strategies").glob("*/strategy.yaml")):
            for reader in (_pkg.yaml, _yaml):
                with mock.patch.object(_pkg, "yaml", reader):
                    rows = deploy._own_leverage_rows(str(manifest.parent), [])
                if isinstance(rows, str):
                    refused.append(f"{manifest.parent.name} ({reader.__name__}): {rows}")
        self.assertEqual(refused, [])


if __name__ == "__main__":
    unittest.main()
