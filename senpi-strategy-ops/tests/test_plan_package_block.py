#!/usr/bin/env python3
"""A plan of the user's own package carries one fenced `senpi_package` block naming its base package dir
(`strategies/<dir>`), so the app shows that package's files beside the quote: once a plan, never one a
variation, and never for a catalog strategy, a running simulation (`parentId`), an uploaded package, a fork,
a plan that asks no yes, or a dir name the app cannot read as a plain path (SIM-BUG-380).

    python3 -m pytest senpi-strategy-ops/tests/test_plan_package_block.py
"""
# Copyright 2026 Senpi (https://senpi.ai) — Apache-2.0
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import deploy  # noqa: E402
import test_deploy_plan as tdp  # noqa: E402

FENCE = "```senpi_package"


def _blocks(out):
    """Each `senpi_package` block in `out`, as its parsed body."""
    lines = out.splitlines()
    found = []
    for i, line in enumerate(lines):
        if line == FENCE:
            assert lines[i + 2] == "```", out
            found.append(json.loads(lines[i + 1]))
    return found


class AnOwnPackagePlanCarriesItsPath(unittest.TestCase):
    VARIANTS = tdp.Plan.VARIANTS

    def setUp(self):
        tdp.Plan.setUp(self)   # its cleanups restore SENPI_STRATEGIES_DIR
        self.root = self.root / "strategies"
        self.root.mkdir()
        os.environ["SENPI_STRATEGIES_DIR"] = str(self.root)

    def tearDown(self):
        tdp.Plan.tearDown(self)

    _run = tdp.Plan._run

    def _plan(self, pkg, *extra, variants=VARIANTS):
        return self._run(str(pkg), "--design", "buys dips", "--trades", "weekly", *variants, *extra)

    def test_one_block_names_the_base_package_dir_however_many_variations(self):
        pkg = tdp._write_pkg(self.root, "dip-gift")
        code, out, err = self._plan(pkg)
        self.assertEqual(code, 0, err)
        self.assertEqual(_blocks(out), [{"path": "strategies/dip-gift"}])
        self.assertIn('\n```senpi_package\n{"path":"strategies/dip-gift"}\n```\n', out)
        # the plan still closes on its question, after the code offer and the live cost
        self.assertEqual(out.strip().splitlines()[-4:], ["```", tdp.CODE_OFFER, tdp.LIVE_COST, tdp.START_THEM])

    def test_one_simulation_of_the_package_carries_it_too(self):
        pkg = tdp._write_pkg(self.root, "dip-gift")
        code, out, err = self._run(str(pkg))
        self.assertEqual(code, 0, err)
        self.assertEqual(_blocks(out), [{"path": "strategies/dip-gift"}])
        self.assertEqual(out.strip().splitlines()[-1], "Start it?")

    def test_budget_choices_carry_exactly_one_block(self):
        # every budget is quoted, but the files card is the base package's, once a plan
        pkg = tdp._write_pkg(self.root, "dip-gift")
        code, out, err = self._plan(pkg, "--budget-choices", "100,500,1000")
        self.assertEqual(code, 0, err)
        self.assertEqual(len([p for m, p in self.calls if m == tdp.BATCH]), 3)
        self.assertEqual(out.strip().splitlines()[-1], "Which budget?")
        self.assertEqual(out.count("senpi_package"), 1)
        self.assertEqual(_blocks(out), [{"path": "strategies/dip-gift"}])

    def test_credits_that_cover_none_of_the_rows_carry_exactly_one_block(self):
        pkg = tdp._write_pkg(self.root, "dip-gift")
        with mock.patch.object(deploy, "_credits_balance", return_value=5):
            code, out, err = self._plan(pkg)
        self.assertEqual(code, 0, err)
        self.assertIn("your 5 credits cover none of these 3 simulations", out)
        self.assertEqual(_blocks(out), [{"path": "strategies/dip-gift"}])

    def test_credits_that_cover_some_rows_still_carry_it(self):
        pkg = tdp._write_pkg(self.root, "dip-gift")
        with mock.patch.object(deploy, "_credits_balance", return_value=15):
            code, out, err = self._plan(pkg)
        self.assertEqual(code, 0, err)
        self.assertIn("your 15 credits cover 1 of these 3 simulations", out)
        self.assertEqual(_blocks(out), [{"path": "strategies/dip-gift"}])

    def test_a_replacement_of_the_users_own_package_carries_the_base_block(self):
        pkg = tdp._write_pkg(self.root, "dip-gift")
        rep = {"id": "simulation-abc", "budget": 500, "name": "dip-gift", "label": "as-designed"}
        with mock.patch.object(deploy, "_replaced_simulation", lambda sid: rep):
            code, out, err = self._run(str(pkg), "--replaces", "simulation-abc")
        self.assertEqual(code, 0, err)
        [quote] = [p for m, p in self.calls if m == tdp.BATCH]
        self.assertEqual(quote.get("packageDir"), str(pkg))
        self.assertNotIn("parentId", quote)
        self.assertEqual(_blocks(out), [{"path": "strategies/dip-gift"}])

    def test_variations_beside_a_running_design_carry_only_the_base_block(self):
        pkg = tdp._write_pkg(self.root, "dip-gift")
        with mock.patch.object(deploy, "_design_runs", lambda ref, local: True):
            code, out, err = self._plan(pkg)
        self.assertEqual(code, 0, err)
        [quote] = [p for m, p in self.calls if m == tdp.BATCH]
        self.assertEqual([v["label"] for v in quote["variants"]], ["pickier", "wider-stop"])
        self.assertIn("already runs as a simulation", err)
        self.assertEqual(_blocks(out), [{"path": "strategies/dip-gift"}])

    def test_a_package_named_by_its_bare_id_carries_it(self):
        tdp._write_pkg(self.root, "dip-gift")
        code, out, err = self._plan("dip-gift")
        self.assertEqual(code, 0, err)
        self.assertEqual(_blocks(out), [{"path": "strategies/dip-gift"}])

    def test_a_catalog_plan_has_none(self):
        code, out, err = self._run("hawk", "--design", "d", "--trades", "t", *self.VARIANTS)
        self.assertEqual(code, 0, err)
        self.assertNotIn("senpi_package", out)

    def test_a_replacement_of_a_running_catalog_simulation_has_none(self):
        rep = {"id": "simulation-abc", "budget": 500, "name": "Hawk", "label": "pickier"}
        with mock.patch.object(deploy, "_replaced_simulation", lambda sid: rep):
            code, out, err = self._run("hawk", "--replaces", "simulation-abc",
                                       "--variant", "pickier|scanner.inputs.minScore=7|pickier entries")
        self.assertEqual(code, 0, err)
        [quote] = [p for m, p in self.calls if m == tdp.BATCH]
        self.assertEqual(quote.get("parentId"), "simulation-abc")
        self.assertNotIn("senpi_package", out)

    def test_an_uploaded_package_outside_the_strategies_root_has_none(self):
        store = self.root.parent / "uploaded-packages"
        store.mkdir()
        pkg = tdp._write_pkg(store, "outside-ai")
        code, out, err = self._plan(pkg)
        self.assertEqual(code, 0, err)
        self.assertNotIn("senpi_package", out)

    def test_a_nested_dir_has_none(self):
        (self.root / "group").mkdir()
        pkg = tdp._write_pkg(self.root / "group", "dip-gift")
        code, out, err = self._plan(pkg)
        self.assertEqual(code, 0, err)
        self.assertNotIn("senpi_package", out)

    def test_a_fork_has_none(self):
        pkg = tdp._write_pkg(self.root, "ignas-hawk")
        (pkg / "strategy.yaml").write_text("id: ignas-hawk\nname: ignas-hawk\n"
                                           "forked_from:\n  id: hawk\n  version: 1.0.0\n")
        code, out, err = self._plan(pkg)
        self.assertEqual(code, 0, err)
        self.assertNotIn("senpi_package", out)

    def test_a_hand_off_quoted_forked_from_another_strategy_has_none(self):
        pkg = tdp._write_pkg(self.root, "dip-gift")
        code, out, err = self._plan(pkg, "--forked-from", "6f1c2b7e-3d4a-4b8e-9a10-0c5d7e2f1a99")
        self.assertEqual(code, 0, err)
        self.assertNotIn("senpi_package", out)

    def test_a_plan_whose_quote_refuses_prints_none(self):
        pkg = tdp._write_pkg(self.root, "dip-gift")
        self.batch = lambda params: tdp._batch_quote(params, refuse="pickier")
        code, out, err = self._plan(pkg)
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("would refuse: pickier: unknown setting key", err)
        self.assertEqual(out, "")

    def test_simulations_off_prints_none(self):
        pkg = tdp._write_pkg(self.root, "dip-gift")
        tdp._use_mcp(self, tdp.SIMULATIONS_OFF)
        code, out, err = self._plan(pkg)
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_SIMULATIONS_OFF]", err)
        self.assertEqual(out, "")

    def test_a_dir_name_with_a_space_is_kept_as_it_is(self):
        pkg = tdp._write_pkg(self.root, "dip gift_v2.1")
        code, out, err = self._plan(pkg)
        self.assertEqual(code, 0, err)
        self.assertEqual(_blocks(out), [{"path": "strategies/dip gift_v2.1"}])

    def test_a_dir_name_that_is_not_a_plain_path_has_none(self):
        for name in ("dip+gift", "café", "dip gift ", "dip$gift", ".dip", "..dip", " dip", "a" * 129):
            with self.subTest(name=name):
                pkg = tdp._write_pkg(self.root, name)
                code, out, err = self._plan(pkg, "--new-request")
                self.assertEqual(code, 0, err)
                self.assertNotIn("senpi_package", out)


class TheSwitchStopsTheBlockAtQuoteTime(unittest.TestCase):
    """`PLAN_PACKAGE_BLOCK_AT_QUOTE` (env SENPI_PACKAGE_BLOCK_AT_QUOTE, default off) is the one switch."""

    def setUp(self):
        AnOwnPackagePlanCarriesItsPath.setUp(self)

    def tearDown(self):
        tdp.Plan.tearDown(self)

    _run = tdp.Plan._run
    _plan = AnOwnPackagePlanCarriesItsPath._plan
    VARIANTS = AnOwnPackagePlanCarriesItsPath.VARIANTS

    def test_on_prints_the_block(self):
        self.assertIs(deploy.PLAN_PACKAGE_BLOCK_AT_QUOTE, True)  # conftest turns it on for the block tests
        pkg = tdp._write_pkg(self.root, "dip-gift")
        code, out, err = self._plan(pkg)
        self.assertEqual(code, 0, err)
        self.assertEqual(_blocks(out), [{"path": "strategies/dip-gift"}])

    def test_off_prints_no_block_and_the_rest_of_the_plan_as_before(self):
        pkg = tdp._write_pkg(self.root, "dip-gift")
        with mock.patch.object(deploy, "PLAN_PACKAGE_BLOCK_AT_QUOTE", False):
            code, out, err = self._plan(pkg)
        self.assertEqual(code, 0, err)
        self.assertNotIn("senpi_package", out)
        self.assertEqual(out.strip().splitlines()[-3:], [tdp.CODE_OFFER, tdp.LIVE_COST, tdp.START_THEM])

    def test_the_env_value_reads_as_on_or_off(self):
        for raw in ("1", "true", "ON", " yes "):
            self.assertIs(deploy._switch_on(raw), True, raw)
        for raw in (None, "", "0", "false", "OFF", " no ", "maybe"):
            self.assertIs(deploy._switch_on(raw), False, raw)

    def test_the_env_var_sets_the_switch_at_import(self):
        # a fresh interpreter, so this module's `deploy` (and its patches) is never reloaded
        import subprocess
        scripts = str(Path(deploy.__file__).resolve().parent)
        for raw, want in (("0", "False"), ("off", "False"), ("1", "True"), (None, "False")):
            env = {k: v for k, v in os.environ.items() if k != "SENPI_PACKAGE_BLOCK_AT_QUOTE"}
            if raw is not None:
                env["SENPI_PACKAGE_BLOCK_AT_QUOTE"] = raw
            got = subprocess.run([sys.executable, "-c", "import deploy; print(deploy.PLAN_PACKAGE_BLOCK_AT_QUOTE)"],
                                 cwd=scripts, env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(got.stdout.strip().splitlines()[-1:], [want], got.stderr)


class TheBlockItself(unittest.TestCase):
    """`plan_package_block` read on its own, against a strategies root on disk."""

    def setUp(self):
        import tempfile, shutil
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        self.root = tmp / "strategies"
        self.root.mkdir()
        patcher = mock.patch.dict(os.environ, {"SENPI_STRATEGIES_DIR": str(self.root)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_own_package(self):
        pkg = tdp._write_pkg(self.root, "hornet")
        self.assertEqual(deploy.plan_package_block(pkg), '```senpi_package\n{"path":"strategies/hornet"}\n```')

    def test_no_dir_a_copy_or_a_forked_from_has_none(self):
        pkg = tdp._write_pkg(self.root, "hornet")
        self.assertIsNone(deploy.plan_package_block(None))
        self.assertIsNone(deploy.plan_package_block(pkg, copy="hornet, made from hawk just now"))
        self.assertIsNone(deploy.plan_package_block(pkg, forked_from="simulation-abc"))

    def test_a_dot_segment_never_escapes_the_root(self):
        pkg = tdp._write_pkg(self.root, "hornet")
        self.assertEqual(deploy.plan_package_block(self.root / "x" / ".." / "hornet"),
                         '```senpi_package\n{"path":"strategies/hornet"}\n```')
        self.assertIsNone(deploy.plan_package_block(self.root / ".."))
        self.assertIsNone(deploy.plan_package_block(self.root / "."))
        self.assertEqual(pkg.name, "hornet")

    def test_a_symlink_out_of_the_root_has_none(self):
        outside = tdp._write_pkg(self.root.parent, "elsewhere")
        (self.root / "linked").symlink_to(outside, target_is_directory=True)
        self.assertIsNone(deploy.plan_package_block(self.root / "linked"))

    def test_a_name_of_128_characters_is_kept(self):
        pkg = tdp._write_pkg(self.root, "a" * 128)
        self.assertEqual(deploy.plan_package_block(pkg),
                         '```senpi_package\n{"path":"strategies/' + "a" * 128 + '"}\n```')

    def test_a_symlinked_strategies_root_still_carries_it(self):
        real = self.root.parent / "volume-packages"
        real.mkdir()
        pkg = tdp._write_pkg(real, "hornet")
        link = self.root.parent / "ws" / "strategies"
        link.parent.mkdir()
        link.symlink_to(real, target_is_directory=True)
        with mock.patch.dict(os.environ, {"SENPI_STRATEGIES_DIR": str(link)}):
            self.assertEqual(deploy.plan_package_block(link / "hornet"),
                             '```senpi_package\n{"path":"strategies/hornet"}\n```')
            self.assertEqual(deploy.plan_package_block(pkg),
                             '```senpi_package\n{"path":"strategies/hornet"}\n```')

    def test_a_root_not_named_strategies_has_none(self):
        other = self.root.parent / "packages"
        other.mkdir()
        pkg = tdp._write_pkg(other, "hornet")
        with mock.patch.dict(os.environ, {"SENPI_STRATEGIES_DIR": str(other)}):
            self.assertIsNone(deploy.plan_package_block(pkg))


if __name__ == "__main__":
    unittest.main()
