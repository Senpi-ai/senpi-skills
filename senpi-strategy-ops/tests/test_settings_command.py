#!/usr/bin/env python3
"""`deploy.py settings <id-or-dir> [--json]`: the keys a variation may change, read from the runtime's
`senpi.strategies.settings` through the gateway. The runtime method is faked the way test_deploy_call.py
fakes `_cli.gateway_call`.

    python3 -m pytest senpi-strategy-ops/tests/test_settings_command.py
"""
# Copyright 2026 Senpi (https://senpi.ai) — Apache-2.0
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

OPS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(OPS / "scripts"))

import _cli    # noqa: E402
import _fork   # noqa: E402
import _pkg    # noqa: E402
import deploy  # noqa: E402


def _gw(kind, payload=None, message=None, rc=0):
    return {"kind": kind, "payload": payload, "message": message, "code": None, "rc": rc, "stderr": "",
            "argv": [], "elapsed": 0.1, "transport": None}


def _setting(key, value, label, scanner=False, group="exit"):
    return {"key": key, "value": value, "group": group, "label": label, "changesScanner": scanner}


HAWK = {"source": "catalog hawk", "instances": [{"name": "main", "settings": [
    _setting("exit.dsl_preset.phase1.max_loss_pct", 8, "stop-loss (max loss, % ROE)"),
    _setting("scanner.inputs.minScore", 6, "minimum score", scanner=True, group="scanner"),
]}]}

TWO = {"source": "catalog duo", "instances": [
    {"name": "swing", "settings": [_setting("risk.maxLeverage", 5, "max leverage", group="risk")]},
    {"name": "scalp", "settings": [_setting("scanner.inputs.window", 3, "window", scanner=True, group="scanner")]},
]}


class _Base(unittest.TestCase):
    def setUp(self):
        self._orig = _cli.gateway_call
        self.calls = []
        self.answer = _gw("ok", payload=HAWK)

        def _gateway(method, params=None, rpc_timeout_ms=None, timeout_s=None):
            self.calls.append((method, dict(params or {}), rpc_timeout_ms))
            return self.answer
        _cli.gateway_call = _gateway
        # An empty strategies root and cwd, so no repo package or stray dir answers for an id.
        self.root, self.cwd = Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp())
        self._in(self.root, self.cwd)

    def tearDown(self):
        _cli.gateway_call = self._orig
        import shutil
        shutil.rmtree(self.root, ignore_errors=True)
        shutil.rmtree(self.cwd, ignore_errors=True)

    def _main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                deploy.main(["deploy.py", *argv])
                code = 0
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def _in(self, root, cwd):
        import os
        self._env, self._cwd = os.environ.get("SENPI_STRATEGIES_DIR"), os.getcwd()
        os.environ["SENPI_STRATEGIES_DIR"] = str(root)
        os.chdir(cwd)

        def undo():
            os.chdir(self._cwd)
            if self._env is None:
                os.environ.pop("SENPI_STRATEGIES_DIR", None)
            else:
                os.environ["SENPI_STRATEGIES_DIR"] = self._env
        self.addCleanup(undo)



class Settings(_Base):
    def test_a_hawk_answer_prints_one_line_per_setting(self):
        code, out, _ = self._main("settings", "hawk")
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), [
            "stop-loss (max loss, % ROE): exit.dsl_preset.phase1.max_loss_pct = 8  (shares the check)",
            "minimum score: scanner.inputs.minScore = 6  (own check)",
        ])

    def test_several_instances_are_grouped_under_their_names(self):
        self.answer = _gw("ok", payload=TWO)
        code, out, _ = self._main("settings", "duo")
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), [
            "swing:",
            "  max leverage: risk.maxLeverage = 5  (shares the check)",
            "scalp:",
            "  window: scanner.inputs.window = 3  (own check)",
        ])

    def test_one_list_for_every_leg_shows_each_legs_value_and_what_a_key_also_sets(self):
        self.answer = _gw("ok", payload={"source": "catalog duo", "legs": ["swing", "scalp"], "settings": [
            {**_setting("strategy.default_leverage", 5, "leverage", scanner=True, group="strategy"),
             "alsoSets": ["scanner.inputs.leverage"]},
            {**{k: v for k, v in _setting("strategy.margin_pct", 0, "position size", group="strategy").items() if k != "value"},
             "values": {"swing": 20, "scalp": 10}},
        ]})
        code, out, _ = self._main("settings", "duo")
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), [
            "every leg (swing, scalp) takes these; a variation sets them on all of them:",
            "leverage: strategy.default_leverage = 5  (own check; also sets scanner.inputs.leverage)",
            "position size: strategy.margin_pct = swing 20, scalp 10  (shares the check)",
        ])

    def test_one_leg_answer_has_no_leg_line(self):
        self.answer = _gw("ok", payload={"source": "catalog hawk", "legs": ["main"], "settings": HAWK["instances"][0]["settings"]})
        code, out, _ = self._main("settings", "hawk")
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), [
            "stop-loss (max loss, % ROE): exit.dsl_preset.phase1.max_loss_pct = 8  (shares the check)",
            "minimum score: scanner.inputs.minScore = 6  (own check)",
        ])

    def test_the_argument_maps_to_the_one_param(self):
        sim = "simulation-11111111-2222-4333-8444-555555555555"
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "strategy.yaml").write_text("id: x\n")
            for arg, want in (("hawk", {"strategy": "hawk"}), (sim, {"parentId": sim}),
                              (d, {"packageDir": str(Path(d).resolve())})):
                self.calls.clear()
                code, _, err = self._main("settings", arg)
                self.assertEqual(code, 0, err)
                self.assertEqual(self.calls[0][:2], ("senpi.strategies.settings", want))

    def test_a_wrapped_ok_answer_is_read_too(self):
        self.answer = _gw("ok", payload={"ok": True, "answer": HAWK})
        code, out, _ = self._main("settings", "hawk")
        self.assertEqual(code, 0)
        self.assertEqual(len(out.splitlines()), 2)

    def test_no_settings_is_one_line_not_a_blank(self):
        for answer in ({"source": "catalog hawk", "instances": []},
                       {"source": "catalog hawk", "legs": ["main"], "settings": []},
                       {"source": "catalog hawk", "instances": [{"name": "main", "settings": []}]}):
            self.answer = _gw("ok", payload=answer)
            code, out, _ = self._main("settings", "hawk")
            self.assertEqual(code, 0)
            self.assertEqual(out, "no settings found for hawk\n")

    def test_a_cwd_dir_named_like_a_catalog_id_that_is_no_package_stays_a_strategy(self):
        (Path(self.cwd) / "hawk").mkdir()
        code, _, err = self._main("settings", "hawk")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.calls[0][1], {"strategy": "hawk"})

    def test_a_fork_under_the_strategies_root_is_a_package_dir(self):
        fork = _write_pkg(self.root, "me-hawk", tier=None, forked_from="hawk")
        code, _, err = self._main("settings", "me-hawk")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.calls[0][1], {"packageDir": str(fork.resolve())})

    def test_a_missing_explicit_path_is_an_error_not_a_catalog_lookup(self):
        for arg in ("./nope", "no/such/dir", "~/nope-xyz"):
            code, out, err = self._main("settings", arg)
            self.assertEqual(code, 1, arg)
            self.assertIn("not a strategy package", err)
            self.assertEqual(out, "")
        self.assertEqual(self.calls, [])

    def test_it_uses_the_read_budget(self):
        self._main("settings", "hawk")
        self.assertEqual(self.calls[0][2], _cli.READ_RPC_MS)

    def test_json_prints_the_answer(self):
        code, out, _ = self._main("settings", "hawk", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), HAWK)

    def test_a_refusal_exits_refused_with_the_runtime_message(self):
        msg = "[E_STRATEGY_NOT_FOUND] no catalog strategy 'nope'"
        self.answer = _gw("refused", message=msg, rc=1)
        code, out, err = self._main("settings", "nope")
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn(msg, err)
        self.assertEqual(out, "")

    def test_an_older_runtime_without_the_method_says_so_and_exits_1(self):
        self.answer = _gw("unknown_method", message="unknown method: senpi.strategies.settings", rc=1)
        code, out, err = self._main("settings", "hawk")
        self.assertEqual(code, 1)
        self.assertEqual(err.strip(), "this box's runtime has no settings list; read the strategy's runtime.yaml for keys")
        self.assertEqual(out, "")

    def test_an_unreadable_answer_exits_1(self):
        self.answer = _gw("unreadable", message="garbage", rc=1)
        code, out, _ = self._main("settings", "hawk")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")

    def test_the_method_is_a_read_not_a_start(self):
        self.assertIn("senpi.strategies.settings", deploy.CALL_METHODS)
        self.assertIs(deploy.CALL_METHODS["senpi.strategies.settings"], False)


RUNTIME = """name: x
strategy:
  wallet: "${{W_{upper}}}"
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


def _write_pkg(root, pid, books=("main",), tier="core", forked_from=None):
    d = Path(root) / pid
    d.mkdir(parents=True)
    inst = "".join(f"  - name: {b}\n    runtime: {b}/runtime.yaml\n    wallet_env: W_{b.upper()}\n"
                   f"    funding_share: {1 / len(books):.2f}\n" for b in books)
    head = f'id: {pid}\nversion: "1.0.0"\n'
    if tier:
        head += f"catalog:\n  name: {pid}\n  tier: {tier}\n"
    if forked_from:
        head += f"forked_from:\n  id: {forked_from}\n  version: \"1.0.0\"\n  parent: template:{forked_from}\n"
    (d / "strategy.yaml").write_text(head + "instances:\n" + inst)
    for b in books:
        (d / b).mkdir()
        (d / b / "runtime.yaml").write_text(RUNTIME.format(upper=b.upper()))
        (d / b / "scanners").mkdir()
        (d / b / "scanners" / "scan.py").write_text("def scan(inputs, ctx):\n    return []\n")
    return d


class SameSourceAsPlan(_Base):
    """`settings <id>` reads the source `plan <id>` quotes, and never makes the user's fork."""

    OWNER = "TopCharcoalVest"

    def setUp(self):
        super().setUp()
        orig = deploy._username
        deploy._username = lambda: self.OWNER
        self.addCleanup(lambda: setattr(deploy, "_username", orig))

    def _settings_source(self, pid):
        code, _, err = self._main("settings", pid)
        self.assertEqual(code, 0, err)
        return self.calls[-1][1], err

    def test_a_fetched_single_instance_template_is_the_catalog_in_both(self):
        _write_pkg(self.root, "hawk")
        params, _ = self._settings_source("hawk")
        self.assertEqual(params, {"strategy": "hawk"})
        self.assertEqual(deploy._plan_source("hawk"), (None, None))

    def test_a_fork_is_its_directory_in_both(self):
        d = _write_pkg(self.root, "me-hawk", tier=None, forked_from="hawk")
        params, _ = self._settings_source("me-hawk")
        self.assertEqual(params, {"packageDir": str(d.resolve())})
        self.assertEqual(deploy._plan_source("me-hawk")[0].resolve(), d.resolve())

    def test_a_package_with_no_tier_is_its_directory_in_both(self):
        d = _write_pkg(self.root, "mine", tier=None)
        params, _ = self._settings_source("mine")
        self.assertEqual(params, {"packageDir": str(d.resolve())})
        self.assertEqual(deploy._plan_source("mine")[0].resolve(), d.resolve())

    def test_a_several_book_template_with_its_fork_is_the_fork_in_both(self):
        tpl = _write_pkg(self.root, "spider", books=("long", "short"))
        dest, _ = _fork.fork(_pkg.load(str(tpl)), self.root, owner=self.OWNER, simulation=True)
        params, err = self._settings_source("spider")
        self.assertEqual(params, {"packageDir": str(dest.resolve())})
        self.assertEqual(err, "")
        self.assertEqual(deploy._plan_source("spider")[0].resolve(), dest.resolve())

    def test_a_several_book_template_without_a_fork_lists_the_catalog_and_makes_none(self):
        _write_pkg(self.root, "spider", books=("long", "short"))
        before = sorted(p.name for p in self.root.iterdir())
        params, err = self._settings_source("spider")
        self.assertEqual(params, {"strategy": "spider"})
        self.assertIn("no fork of spider yet; listing the catalog's settings", err)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), before)
        self.assertTrue(deploy._plan_source_is_local("spider"))  # plan would fork it; settings does not


if __name__ == "__main__":
    unittest.main()
