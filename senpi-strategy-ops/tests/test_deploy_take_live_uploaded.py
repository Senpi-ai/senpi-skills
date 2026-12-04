#!/usr/bin/env python3
"""`deploy.py create <strategy> --from-simulation <id>` of a simulation that runs an uploaded package:
it starts `senpi.deploy.start` from the stored package, whichever way the strategy is named, and never
asks for a copy. A catalog or local simulation named by its copy id or simulation id resolves to the
strategy it was made from; named any other way it resolves as before.

    python3 -m pytest senpi-strategy-ops/tests/test_deploy_take_live_uploaded.py
"""
# Copyright 2026 Senpi (https://senpi.ai) — Apache-2.0
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import _cli    # noqa: E402
import deploy  # noqa: E402

SIMULATION_ID = "simulation-0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
PACKAGE_ID = "pkg-00c0ffee00c0ffee"
STRATEGY_ID = "probe-upload"
COPY_ID = "probe-upload-abc123-1"

MANIFEST = """schema_version: 1
id: {id}
version: "1.0.0"
{catalog}requires:
  runtime: ">=3.0.0"
"""

RUNTIME = """name: {id}-main
group: {id}
version: 1.0.0
strategy:
  wallet: "${{PROBE_WALLET}}"
  slots: 1
  margin_pct: 10
  default_leverage: 2
  enabled: true
scanners:
  - name: probe
    type: external_scanner
    path: ./scanners
    entrypoint: scan.py
    interval_seconds: 60
    signal_data_schema:
      score: {{ type: number }}
actions:
  - name: probe_entry
    action_type: OPEN_POSITION
    decision_mode: rule
    scanners: [probe]
exit:
  engine: dsl
  interval_seconds: 30
  dsl_preset:
    phase1:
      enabled: true
      max_loss_pct: 5.0
"""

APPROVAL_PENDING = ("[E_UPLOADED_PACKAGE_NOT_LIVE] this strategy runs code the trader's outside AI uploaded to this "
                    "box (strategy probe-upload-abc123-1, digest 1111, hosts it declares: none). Taking it live "
                    "needs the trader's own approval in the Senpi app or Senpi agent chat, never in the outside "
                    "app. Call the senpi_approve_live_code tool with packageDir \"/state/sim/probe\": it asks the "
                    "trader. Nothing was deployed.")
NOT_APPROVED = ("[E_UPLOADED_PACKAGE_NOT_LIVE] this strategy runs code the trader's outside AI uploaded to this box "
                "(strategy probe-upload-abc123-1). Its code changed since the trader approved digest 2222, so it "
                "runs as a simulation until they approve it again. Nothing was deployed.")
BELOW_FLOOR = ("[E_FUNDS_BELOW_FLOOR] Requested $10.00 across 1 wallet(s) (min $10.00/wallet), but only $4.00 is "
               "accessible ($3.00 after fees) — short by $7.00. NOT funding; no wallet was created. Deposit USDC "
               "first, then re-run. Do NOT retry with a lower --budget: no lower budget is valid.")


def _gw(kind, payload=None, message=None, code=None):
    return {"kind": kind, "payload": payload, "message": message, "code": code, "rc": 0, "stderr": "",
            "argv": [], "elapsed": 0.1, "transport": None}


def _write_package(d, sid, record=None, catalog=""):
    (d / "scanners").mkdir(parents=True)
    (d / "strategy.yaml").write_text(MANIFEST.format(id=sid, catalog=catalog))
    (d / "runtime.yaml").write_text(RUNTIME.format(id=sid))
    (d / "scanners" / "scan.py").write_text("def scan(inputs, ctx):\n    return []\n")
    if record is not None:
        (d / ".package.json").write_text(json.dumps(record))
    return d


def _done(overall, refusal=None):
    state = {"status": "done", "overall": overall}
    if refusal:
        state["error"] = refusal
    return {"deployId": "dpl-1", "packageId": COPY_ID, "state": state, "steps": [],
            **({"report": refusal} if refusal else {})}


class _Rig(unittest.TestCase):
    def setUp(self):
        self._orig = _cli.gateway_call
        self._fetch = deploy._fetch_fresh
        deploy._fetch_fresh = lambda *a, **k: (None, None)   # offline: no catalog has these ids
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        self.root, self.state = tmp / "strategies", tmp / "state"
        self.root.mkdir()
        self.stored = _write_package(self.state / "uploaded-packages" / STRATEGY_ID, STRATEGY_ID,
                                     {"packageId": PACKAGE_ID, "strategyId": STRATEGY_ID},
                                     catalog="catalog:\n  name: Probe Upload\n  tier: beginner\n")
        for k, v in (("SENPI_STRATEGIES_DIR", str(self.root)), ("SENPI_STATE_DIR", str(self.state)),
                     ("HOME", str(tmp / "home"))):
            old = os.environ.get(k)
            os.environ[k] = v
            self.addCleanup(lambda k=k, old=old: os.environ.__setitem__(k, old) if old is not None
                            else os.environ.pop(k, None))
        self.calls = []
        self.sim_answer = _gw("ok", {"packageId": PACKAGE_ID, "strategyId": COPY_ID, "source": "simulation"})
        self.start = _gw("ok", {"deployId": "dpl-1"})
        self.snapshot = _done("live")

        def _gateway(method, params=None, rpc_timeout_ms=None, timeout_s=None):
            self.calls.append((method, dict(params or {})))
            if method == "senpi.getHealthStatus":
                return _gw("ok", {"deploy": {"capabilities": {"deployStartRequestId": True,
                                                              "simulationYesGate": True}}})
            if method == "senpi.packages.get":
                return self.sim_answer
            if method == "senpi.deploy.start":
                return self.start
            if method == "senpi.deploy.status":
                return _gw("ok", self.snapshot)
            return _gw("timeout")
        _cli.gateway_call = _gateway

    def tearDown(self):
        _cli.gateway_call = self._orig
        deploy._fetch_fresh = self._fetch

    def _create(self, strategy, *extra):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            try:
                deploy.main(["deploy.py", "create", strategy, "--budget", "10", "--from-simulation", SIMULATION_ID,
                             *extra])
                code = 0
            except SystemExit as e:
                code = e.code
        if isinstance(code, str):
            return 1, out.getvalue() + err.getvalue() + code
        return code, out.getvalue() + err.getvalue()

    def _starts(self):
        return [p for m, p in self.calls if m == "senpi.deploy.start"]

    def assertTookLiveFromTheStoredPackage(self, strategy):
        code, text = self._create(strategy)
        self.assertEqual(code, 0, text)
        start, = self._starts()
        self.assertEqual(start["packageDir"], str(self.stored.resolve()))
        self.assertEqual(start["fromSimulationId"], SIMULATION_ID)
        self.assertEqual(start["budget"], 10.0)
        self.assertNotIn("Copy the package", text)
        self.assertEqual(sorted(p.name for p in self.root.iterdir() if not p.name.startswith(".")), [])
        return text


class TakeLiveUploaded(_Rig):
    def test_by_the_uploaded_strategy_id(self):
        self.assertTookLiveFromTheStoredPackage(STRATEGY_ID)

    def test_by_the_package_id(self):
        self.assertTookLiveFromTheStoredPackage(PACKAGE_ID)

    def test_by_the_stored_package_dir(self):
        self.assertTookLiveFromTheStoredPackage(str(self.stored))

    def test_by_the_simulation_id_alone(self):
        self.assertTookLiveFromTheStoredPackage(SIMULATION_ID)

    def test_by_the_strategy_id_the_simulation_answer_names(self):
        self.assertTookLiveFromTheStoredPackage(COPY_ID)

    def test_after_a_re_upload_the_named_strategy_still_finds_it(self):
        self.sim_answer = _gw("ok", {"packageId": "pkg-0000000000000001", "strategyId": COPY_ID})
        self.assertTookLiveFromTheStoredPackage(STRATEGY_ID)

    def test_a_re_upload_is_not_guessed_between_two_uploads_that_share_the_cut(self):
        for sid in ("momentum-breakout-btc", "momentum-breakout-eth"):
            _write_package(self.state / "uploaded-packages" / sid, sid,
                           {"packageId": f"pkg-{sid[-3:]}", "strategyId": sid})
        self.sim_answer = _gw("ok", {"packageId": "pkg-0000000000000001", "strategyId": "momentum-breako-abc123-1"})
        code, text = self._create(SIMULATION_ID)
        self.assertNotEqual(code, 0, text)
        self.assertIn("E_PACKAGE_NOT_FOUND", text)
        self.assertEqual(self._starts(), [])

    def test_an_unanswered_simulation_read_still_finds_the_named_upload(self):
        self.sim_answer = _gw("timeout")
        self.assertTookLiveFromTheStoredPackage(STRATEGY_ID)

    def test_the_dry_run_plans_the_stored_package(self):
        code, text = self._create(STRATEGY_ID, "--dry-run")
        self.assertEqual(code, 0, text)
        self.assertIn("planned:", text)
        self.assertIn(str(self.stored.resolve()), text)
        self.assertEqual(self._starts(), [])

    def test_a_simulation_whose_package_is_no_longer_stored_starts_nothing(self):
        shutil.rmtree(self.stored)
        code, text = self._create(SIMULATION_ID)
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("[E_PACKAGE_NOT_FOUND]", text)
        self.assertIn(PACKAGE_ID, text)
        self.assertNotIn("Copy the package", text)
        self.assertEqual(self._starts(), [])

    def test_a_gone_package_is_never_taken_live_under_another_uploads_name(self):
        self.sim_answer = _gw("ok", {"packageId": "pkg-0000000000000001", "strategyId": "alpha-abc123-1",
                                     "source": "simulation"})
        code, text = self._create(STRATEGY_ID)
        self.assertEqual(code, deploy.EXIT_CODES["refused"], text)
        self.assertIn("[E_PACKAGE_NOT_FOUND]", text)
        self.assertIn("pkg-0000000000000001", text)
        self.assertNotIn(f"runs the uploaded package {STRATEGY_ID}", text)
        self.assertEqual(self._starts(), [])

    def test_a_simulation_the_runtime_does_not_find_is_refused_with_its_answer(self):
        self.sim_answer = _gw("refused", message="[E_PACKAGE_NOT_FOUND] simulation " + SIMULATION_ID +
                              " does not run on this box.", code="E_PACKAGE_NOT_FOUND")
        code, text = self._create(STRATEGY_ID)
        self.assertEqual(code, deploy.EXIT_CODES["refused"], text)
        self.assertIn("does not run on this box", text)
        self.assertEqual(self._starts(), [])

    def test_a_runtime_too_old_to_read_by_simulation_still_finds_the_named_upload(self):
        self.sim_answer = _gw("refused", message="[INVALID_REQUEST] send exactly one of packageId or strategyId.",
                              code="INVALID_REQUEST")
        self.assertTookLiveFromTheStoredPackage(STRATEGY_ID)

    def test_the_approval_refusals_reach_the_agent_verbatim(self):
        for refusal in (APPROVAL_PENDING, NOT_APPROVED):
            self.calls.clear()
            self.start = _gw("refused", message=refusal, code="E_UPLOADED_PACKAGE_NOT_LIVE")
            code, text = self._create(STRATEGY_ID)
            self.assertEqual(code, deploy.EXIT_CODES["refused"])
            self.assertIn(refusal, text)
            self.assertNotIn("Copy the package", text)
            self.assertNotIn("not a package on disk", text)

    def test_a_funds_refusal_reaches_the_agent_verbatim(self):
        self.snapshot = _done("refused", BELOW_FLOOR)
        code, text = self._create(STRATEGY_ID)
        self.assertEqual(code, deploy.EXIT_CODES["refused"], text)
        self.assertIn("[E_FUNDS_BELOW_FLOOR]", text)
        self.assertIn("no lower budget is valid", text)
        self.assertNotIn("Copy the package", text)


class TakeLiveFindsTheStoreInEveryStateDir(_Rig):
    """The runtime keeps uploads under its state dir, which depends on how the box runs it: the daemon's
    `SENPI_STATE_DIR` (else /data/runtime/state), or the gateway plugin's `stateDir` config, the
    `state-dir` CLI preference, `SENPI_STATE_DIR`, `<OPENCLAW_STATE_DIR>/senpi-state` or
    ~/.openclaw/senpi-state. On a gateway box HOME is not the OpenClaw state dir's parent."""

    def _move_store(self, state_dir, **env):
        os.environ.pop("SENPI_STATE_DIR", None)
        for k, v in env.items():
            old = os.environ.get(k)
            os.environ[k] = v
            self.addCleanup(lambda k=k, old=old: os.environ.__setitem__(k, old) if old is not None
                            else os.environ.pop(k, None))
        dest = Path(state_dir) / "uploaded-packages" / STRATEGY_ID
        dest.parent.mkdir(parents=True, exist_ok=True)
        self.stored = Path(shutil.move(str(self.stored), str(dest)))

    def test_the_gateway_plugins_openclaw_state_dir(self):
        oc = self.state.parent / "data-openclaw"
        self._move_store(oc / "senpi-state", OPENCLAW_STATE_DIR=str(oc))
        self.assertTookLiveFromTheStoredPackage(STRATEGY_ID)

    def test_the_state_dir_cli_preference(self):
        home = Path(os.environ["HOME"])
        (home / ".openclaw").mkdir(parents=True)
        custom = self.state.parent / "custom-state"
        (home / ".openclaw" / "senpi-cli.json").write_text(json.dumps({"state-dir": str(custom)}))
        self._move_store(custom)
        self.assertTookLiveFromTheStoredPackage(STRATEGY_ID)

    def test_the_plugins_state_dir_config(self):
        oc = self.state.parent / "data-openclaw"
        oc.mkdir()
        custom = self.state.parent / "plugin-state"
        (oc / "openclaw.json").write_text(json.dumps(
            {"plugins": {"entries": {"runtime": {"config": {"stateDir": str(custom)}}}}}))
        self._move_store(custom, OPENCLAW_STATE_DIR=str(oc))
        self.assertTookLiveFromTheStoredPackage(STRATEGY_ID)


class CatalogAndLocalUnchanged(_Rig):
    def setUp(self):
        super().setUp()
        self.sim_answer = _gw("ok", {"packageId": None, "strategyId": "omega", "source": "simulation"})

    def test_a_local_package_in_the_root_starts_from_its_own_dir_without_asking_the_store(self):
        local = _write_package(self.root / "omega", "omega")
        code, text = self._create(str(local))
        self.assertEqual(code, 0, text)
        start, = self._starts()
        self.assertEqual(start["packageDir"], str(local.resolve()))
        self.assertEqual(start["fromSimulationId"], SIMULATION_ID)
        self.assertNotIn("senpi.packages.get", [m for m, _ in self.calls])

    def test_a_bare_id_of_no_uploaded_simulation_resolves_as_before(self):
        code, text = self._create("omega")
        self.assertIn("is not a package on disk", text)
        self.assertNotEqual(code, 0)
        self.assertEqual(self._starts(), [])

    def test_a_package_outside_the_root_is_still_refused_with_its_copy_steer(self):
        clone = _write_package(self.root.parent / "tmp-clone" / "omega", "omega")
        code, text = self._create(str(clone))
        self.assertEqual(code, deploy.EXIT_CODES["refused"])
        self.assertIn("outside the durable strategies root", text)
        self.assertEqual(self._starts(), [])



class TakeLiveCatalogStartedElsewhere(_Rig):
    """A catalog simulation the connector started: the agent reads only its copy id, never the template."""

    def setUp(self):
        super().setUp()
        self.sim_answer = _gw("ok", {"packageId": None, "strategyId": "omega-0c65bf-1", "source": "simulation"})
        self._ids = deploy._fetch.catalog_ids
        deploy._fetch.catalog_ids = lambda *a, **k: {"omega", "omega-plus", "kestrel"}
        self.addCleanup(setattr, deploy._fetch, "catalog_ids", self._ids)
        self.fetched = []

        def _fetch_fresh(sid, ref, log, dest_root):
            self.fetched.append(sid)
            if sid not in deploy._fetch.catalog_ids():
                return None, None
            return _write_package(Path(tempfile.mkdtemp(dir=dest_root)) / sid, sid), None
        deploy._fetch_fresh = _fetch_fresh

    def assertTookLiveFromTheTemplate(self, strategy, template="omega"):
        code, text = self._create(strategy)
        self.assertEqual(code, 0, text)
        start, = self._starts()
        self.assertEqual(Path(start["packageDir"]).name, template)
        self.assertEqual(start["fromSimulationId"], SIMULATION_ID)
        self.assertEqual(self.fetched, [template])
        for wrong in ("not a package on disk", "Copy the package", "uploaded package", "E_UPLOADED"):
            self.assertNotIn(wrong, text)

    def test_by_the_copy_id_the_simulation_answer_names(self):
        self.assertTookLiveFromTheTemplate("omega-0c65bf-1")

    def test_by_the_simulation_id_alone(self):
        self.assertTookLiveFromTheTemplate(SIMULATION_ID)

    def test_by_the_template_id_as_before(self):
        self.assertTookLiveFromTheTemplate("omega")

    def test_a_template_whose_id_was_cut_to_fit(self):
        self.sim_answer = _gw("ok", {"packageId": None, "strategyId": "kest-0c65bf-1", "source": "simulation"})
        self.assertTookLiveFromTheTemplate("kest-0c65bf-1", "kestrel")

    def test_a_local_strategy_in_the_root(self):
        _write_package(self.root / "mine", "mine")
        self.sim_answer = _gw("ok", {"packageId": None, "strategyId": "mine-0c65bf-1", "source": "simulation"})
        code, text = self._create(SIMULATION_ID)
        self.assertEqual(code, 0, text)
        start, = self._starts()
        self.assertEqual(start["packageDir"], str((self.root / "mine").resolve()))

    def test_a_cut_two_templates_fit_resolves_nothing(self):
        self.sim_answer = _gw("ok", {"packageId": None, "strategyId": "ome-0c65bf-1", "source": "simulation"})
        code, text = self._create("ome-0c65bf-1")
        self.assertNotEqual(code, 0, text)
        self.assertEqual(self._starts(), [])

if __name__ == "__main__":
    unittest.main(verbosity=2)
