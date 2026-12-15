#!/usr/bin/env python3
"""A package's `requires: runtime:` range is checked against the runtime this box runs BEFORE anything
validates, quotes or starts it, on every path that installs a package: create (live, and from a
simulation), runtime, validate, update, plan, start-plan and `call senpi.simulations.startBatch`. A box
below the range refuses (exit 2) naming both versions and how the runtime gets updated; a version that
cannot be read is said on stderr and never blocks.

    python3 -m pytest senpi-strategy-ops/tests/test_runtime_requirement.py
"""
# Copyright 2026 Senpi (https://senpi.ai) — Apache-2.0
import json
import signal
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import _cli    # noqa: E402
import _fetch  # noqa: E402
import _pkg    # noqa: E402
import deploy  # noqa: E402
from test_deploy_plan import RUNTIME_YAML, _answer, _batch_quote  # noqa: E402

HEALTH = "senpi.getHealthStatus"
BATCH = "senpi.simulations.startBatch"
NEEDS = ">=3.0.493"
OLD = "3.0.480"
CATALOG_ID = "zz-needs-a-newer-runtime"   # on no disk here: planned as a catalog batch
PLAN = ("--design", "d", "--trades", "t", "--variant", "pickier|scanner.inputs.minScore=7|pickier entries",
        "--variant", "looser|scanner.inputs.pullbackThreshold=7|a deeper pullback")
REFUSED = deploy.EXIT_CODES["refused"]


# ---------- the comparator ----------

@pytest.mark.parametrize("version, spec, met", [
    ("3.0.493", NEEDS, True),
    ("3.0.600", NEEDS, True),
    ("3.0.492", NEEDS, False),
    ("2.9.999", NEEDS, False),
    ("3.0.522-canary.1", NEEDS, True),        # a pre-release of a later version is past the range's floor
    ("3.0.493-canary.1", NEEDS, False),       # a pre-release sorts below its own release
    ("3.0.493-dev.20261214", NEEDS, False),
    ("v3.0.500", NEEDS, True),
    ("3.0.500+build.7", NEEDS, True),         # build metadata never counts
    ("3.0.493", ">= 3.0.493", True),
    ("3.0.493", ">3.0.493", False),
    ("3.0.492", "<=3.0.493", True),
    ("3.0.493", "3.0.493", True),             # a bare version is that version
    ("3.0.494", "=3.0.493", False),
    ("3.5.0", ">=3.0.493 <4.0.0", True),      # comparators joined by a space must all hold
    ("4.0.0", ">=3.0.493 <4.0.0", False),
    ("4.0.0-rc.1", ">=3.0.493 <4.0.0", True),
])
def test_the_comparator_follows_semver_precedence(version, spec, met):
    assert _pkg.runtime_satisfies(version, spec) is met


@pytest.mark.parametrize("version, spec", [
    ("3.0.493", "^3.0.0"), ("3.0.493", "~3.0.0"), ("3.0.493", "3.0.x"), ("3.0.493", ">=3.0.0 || >=4.0.0"),
    ("3.0.493", "1.0.0 - 4.0.0"), ("3.0.493", ""), ("unknown", NEEDS), ("3.0", NEEDS), ("", NEEDS),
])
def test_what_it_cannot_read_is_unknown_never_a_verdict(version, spec):
    assert _pkg.runtime_satisfies(version, spec) is None


def test_pre_releases_order_as_the_semver_spec_lists_them():
    chain = ["1.0.0-alpha", "1.0.0-alpha.1", "1.0.0-alpha.beta", "1.0.0-beta", "1.0.0-beta.2", "1.0.0-beta.11",
             "1.0.0-rc.1", "1.0.0"]
    for lower, higher in zip(chain, chain[1:]):
        assert _pkg.runtime_satisfies(higher, f">{lower}") is True
        assert _pkg.runtime_satisfies(lower, f">={higher}") is False


@pytest.mark.parametrize("manifest, spec", [
    ({"id": "x", "requires": {"runtime": NEEDS}}, NEEDS),
    ({"id": "x", "requires": {"runtime": f" {NEEDS} "}}, NEEDS),
    ({"id": "x"}, None),
    ({"id": "x", "requires": None}, None),
    ({"id": "x", "requires": {}}, None),
    ({"id": "x", "requires": {"runtime": ""}}, None),
    (None, None),
])
def test_the_range_is_read_from_requires_runtime(manifest, spec):
    assert _pkg.required_runtime(manifest) == spec


# ---------- the box, its packages, and the steps after the check ----------

def _manifest(pid="manatee", requires=NEEDS):
    return f"id: {pid}\nname: {pid}\nversion: 3.0.0\n" + (f'requires:\n  runtime: "{requires}"\n' if requires else "")


def _package(root, requires=NEEDS, pid="manatee"):
    pkg = root / pid
    (pkg / "scanners").mkdir(parents=True)
    (pkg / "scanners" / "scan.py").write_text("")
    (pkg / "runtime.yaml").write_text(RUNTIME_YAML)
    (pkg / "strategy.yaml").write_text(_manifest(pid, requires))
    return pkg


class Box:
    """The gateway of a box running runtime `version` (None: its health answer names no version), or whose
    health read answers `kind` (with exit code `rc`). Every call lands in `calls`."""

    def __init__(self):
        self.version, self.kind, self.rc, self.calls, self.started = "3.0.522", "ok", 0, [], []

    def __call__(self, method, params=None, rpc_timeout_ms=None, timeout_s=None):
        params = dict(params or {})
        self.calls.append((method, params))
        if method == HEALTH:
            if self.kind != "ok":
                return {**_answer(self.kind, None, f"{HEALTH}: {self.kind}"), "rc": self.rc}
            return _answer("ok", {"updater": {"currentVersion": self.version} if self.version else {},
                                  "deploy": {"capabilities": {"simulationBatchPackageDir": True}}})
        if method == BATCH:
            if params.get("dryRun"):
                return _batch_quote(params)
            self.started = [v["label"] for v in params["variants"]]
            return _answer("ok", {"requestId": params["requestId"], "dryRun": False,
                                  "rows": [{"label": label, "status": "starting"} for label in self.started]})
        if method == "senpi.simulations.batchStatus":
            return _answer("ok", {"requestId": params["requestId"], "rows": [
                {"label": label, "status": "started", "phase": "live", "simulationId": f"simulation-{n}"}
                for n, label in enumerate(self.started, start=1)]})
        if method == deploy.SETTINGS_METHOD:
            return _answer("unknown_method", None, "unknown method")
        raise AssertionError(f"unexpected gateway call {method}")

    def methods(self):
        return [m for m, _ in self.calls]


@pytest.fixture
def box(monkeypatch, tmp_path):
    b = Box()
    monkeypatch.setattr(_cli, "gateway_call", b)
    monkeypatch.setenv("SENPI_STRATEGIES_DIR", str(tmp_path))
    monkeypatch.setattr(deploy, "_sleep", lambda s: None)
    monkeypatch.setattr(deploy, "_open_simulations", lambda: [])
    return b


@pytest.fixture
def after(monkeypatch, box):
    """The steps after the check on create, runtime, validate and update, each recorded with how many gateway
    calls came before it: the fork (whose `senpi validate` proves it), the structural preflight, the live
    universe read, the deploy verb and any `senpi` CLI run."""
    seen = []

    def step(name, result):
        def run(*a, **k):
            seen.append((name, len(box.calls)))
            return result(*a) if callable(result) else result
        return run
    monkeypatch.setattr(deploy, "_fork_for_deploy", step("fork", lambda pkg, a, log: pkg))
    monkeypatch.setattr(deploy, "full_validate", step("validate", []))
    monkeypatch.setattr(deploy, "universe_report", step("universe", ([], None)))
    monkeypatch.setattr(deploy, "run_deploy", step("deploy", 0))
    monkeypatch.setattr(_cli, "run_runtime_cli", step("senpi", (0, "", "")))
    return seen


def _run(capsys, *argv):
    try:
        code = deploy.main(["deploy.py", *argv])
    except SystemExit as e:
        code = e.code
    out, err = capsys.readouterr()
    return code, out, err


def _refused_for_the_runtime(err, version, what="manatee 3.0.0"):
    assert "[E_RUNTIME_TOO_OLD]" in err
    assert f"{what} needs runtime {NEEDS}" in err
    assert f"this box runs {version}" in err
    assert deploy.RUNTIME_UPDATE_STEER in err


# ---------- create, runtime, validate, update ----------

@pytest.mark.parametrize("version", [OLD, "3.0.493-canary.1"])
@pytest.mark.parametrize("cmd", [("create", "--budget", "100"), ("runtime",), ("validate",), ("update",)])
def test_a_box_below_the_range_refuses_before_anything_validates(cmd, version, box, after, tmp_path, capsys):
    box.version = version
    code, _out, err = _run(capsys, cmd[0], str(_package(tmp_path)), *cmd[1:])
    assert code == REFUSED, err
    _refused_for_the_runtime(err, version)
    assert box.methods() == [HEALTH]
    assert after == []      # no fork, no validate, no deploy verb, no `senpi` run


@pytest.mark.parametrize("version", ["3.0.493", "3.0.522-canary.1", "v3.1.0"])
def test_a_box_that_meets_the_range_goes_on_to_validate_and_deploy(version, box, after, tmp_path, capsys):
    box.version = version
    code, _out, err = _run(capsys, "create", str(_package(tmp_path)), "--budget", "100")
    assert code == 0, err
    assert box.methods()[0] == HEALTH
    assert after == [("fork", 1), ("validate", 1), ("deploy", 2)]
    assert "E_RUNTIME_TOO_OLD" not in err and "not checked" not in err


@pytest.mark.parametrize("cmd, first", [(("create", "--budget", "100"), "fork"), (("validate",), "validate")])
def test_no_requires_block_reads_nothing_and_says_nothing(cmd, first, box, after, tmp_path, capsys):
    code, _out, err = _run(capsys, cmd[0], str(_package(tmp_path, requires=None)), *cmd[1:])
    assert code == 0, err
    assert after[0] == (first, 0)
    assert "E_RUNTIME_TOO_OLD" not in err and "not checked" not in err


@pytest.mark.parametrize("kind, version, why", [
    ("timeout", None, "senpi.getHealthStatus: timeout"),
    ("transport", None, "senpi.getHealthStatus: transport"),
    ("ok", None, "no updater.currentVersion"),
    ("ok", "unknown", "this box runs unknown"),
])
def test_a_version_that_cannot_be_read_is_said_and_never_blocks(kind, version, why, box, after, tmp_path, capsys):
    box.kind, box.version = kind, version
    code, _out, err = _run(capsys, "create", str(_package(tmp_path)), "--budget", "100")
    assert code == 0, err
    assert [name for name, _ in after] == ["fork", "validate", "deploy"]
    assert f"manatee 3.0.0 needs runtime {NEEDS}" in err and why in err
    assert "was not checked here" in err
    assert "E_RUNTIME_TOO_OLD" not in err


def test_a_killed_version_read_is_the_out_of_memory_stop(box, after, tmp_path, capsys):
    box.kind, box.rc = "transport", -signal.SIGKILL
    code, _out, err = _run(capsys, "validate", str(_package(tmp_path)))
    assert code == _cli.EXIT_OOM
    assert "out of memory" in err and "nothing was validated, quoted, started or changed" in err
    assert after == []


def test_taking_a_simulation_live_checks_the_package_it_deploys(box, after, monkeypatch, tmp_path, capsys):
    uploaded = _pkg.load(_package(tmp_path / "uploads"))
    monkeypatch.setattr(deploy, "take_live_source", lambda arg, sid, log: (uploaded, arg))
    box.version = OLD
    code, _out, err = _run(capsys, "create", "manatee", "--budget", "100",
                           "--from-simulation", "simulation-0b6a1f3e-8f1e-4a5c-9d2b-3c4d5e6f7a8b")
    assert code == REFUSED, err
    _refused_for_the_runtime(err, OLD)
    assert box.methods() == [HEALTH]
    assert after == []


# ---------- plan, start-plan, call ----------

def test_a_plan_of_a_package_refuses_before_its_quote(box, tmp_path, capsys):
    box.version = OLD
    code, _out, err = _run(capsys, "plan", str(_package(tmp_path)), *PLAN)
    assert code == REFUSED, err
    _refused_for_the_runtime(err, OLD)
    assert box.methods() == [HEALTH]


def test_a_plan_of_a_package_the_box_can_run_is_quoted(box, tmp_path, capsys):
    code, _out, err = _run(capsys, "plan", str(_package(tmp_path)), *PLAN)
    assert code == 0, err
    assert box.methods()[0] == HEALTH and BATCH in box.methods()


def test_a_plan_of_a_catalog_strategy_checks_the_catalogs_strategy_yaml(box, monkeypatch, capsys):
    asked = []
    monkeypatch.setattr(_fetch, "catalog_manifest", lambda sid, *a, **k: asked.append(sid) or _manifest(CATALOG_ID))
    box.version = OLD
    code, _out, err = _run(capsys, "plan", CATALOG_ID, *PLAN)
    assert code == REFUSED, err
    assert asked == [CATALOG_ID]
    _refused_for_the_runtime(err, OLD, what=f"{CATALOG_ID} 3.0.0")
    assert BATCH not in box.methods()


def test_a_catalog_strategy_yaml_that_cannot_be_read_is_said_and_never_blocks(box, monkeypatch, capsys):
    def unreachable(sid, *a, **k):
        raise _fetch.FetchError("raw fetch HTTP 503 for strategies/x/strategy.yaml")
    monkeypatch.setattr(_fetch, "catalog_manifest", unreachable)
    code, _out, err = _run(capsys, "plan", CATALOG_ID, *PLAN)
    assert code == 0, err
    assert "HTTP 503" in err and "was not checked here" in err
    assert BATCH in box.methods()


def test_start_plan_checks_again_before_it_starts(box, tmp_path, capsys):
    pkg = _package(tmp_path)
    code, _out, err = _run(capsys, "plan", str(pkg), *PLAN)
    assert code == 0, err
    box.version, box.calls[:] = OLD, []
    code, _out, err = _run(capsys, "start-plan", str(pkg), "--user-said-yes")
    assert code == REFUSED, err
    _refused_for_the_runtime(err, OLD)
    assert box.methods() == [HEALTH]


def test_start_plan_on_a_box_that_meets_the_range_starts(box, tmp_path, capsys):
    pkg = _package(tmp_path)
    assert _run(capsys, "plan", str(pkg), *PLAN)[0] == 0
    box.calls[:] = []
    code, _out, err = _run(capsys, "start-plan", str(pkg), "--user-said-yes")
    assert code == 0, err
    starts = [n for n, (m, p) in enumerate(box.calls) if m == BATCH and not p.get("dryRun")]
    assert len(starts) == 1 and box.methods().index(HEALTH) < starts[0]


def _call(capsys, **params):
    body = {"requestId": "r-1", "budgetUsd": 1000, "dryRun": False, "userSaidYes": True,
            "variants": [{"label": "as-designed", "settings": {}}], **params}
    return _run(capsys, "call", BATCH, "--params", json.dumps(body))


@pytest.mark.parametrize("dry_run", [False, True])
def test_a_batch_of_a_package_sent_through_call_refuses_before_it_is_sent(dry_run, box, tmp_path, capsys):
    box.version = OLD
    code, _out, err = _call(capsys, packageDir=str(_package(tmp_path)), dryRun=dry_run)
    assert code == REFUSED, err
    _refused_for_the_runtime(err, OLD)
    assert box.methods() == [HEALTH]


def test_a_catalog_batch_sent_through_call_refuses_before_it_is_sent(box, monkeypatch, capsys):
    monkeypatch.setattr(_fetch, "catalog_manifest", lambda sid, *a, **k: _manifest(CATALOG_ID))
    box.version = OLD
    code, _out, err = _call(capsys, strategy=CATALOG_ID)
    assert code == REFUSED, err
    _refused_for_the_runtime(err, OLD, what=f"{CATALOG_ID} 3.0.0")
    assert box.methods() == [HEALTH]


def test_a_batch_sent_through_call_on_a_box_that_meets_the_range_is_sent(box, tmp_path, capsys):
    code, _out, err = _call(capsys, packageDir=str(_package(tmp_path)))
    assert code == 0, err
    assert box.methods() == [HEALTH, BATCH]


def test_a_batch_from_a_running_simulation_reads_no_requirement(box, monkeypatch, capsys):
    """It runs the package that simulation already runs on this box."""
    monkeypatch.setattr(_fetch, "catalog_manifest", lambda *a, **k: pytest.fail("no strategy.yaml is read"))
    box.version = OLD
    code, _out, err = _call(capsys, parentId="simulation-1", variants=[{"label": "lev3", "settings": {"leverage": 3}}])
    assert code == 0, err
    assert box.methods() == [BATCH]


# ---------- reading a catalog strategy.yaml ----------

def test_the_catalog_strategy_yaml_is_read_at_the_listings_commit(github_with, _catalog_manifest_unread):
    text = _manifest("manatee").encode()
    gh = github_with({"strategies/manatee/strategy.yaml": text, "strategies/manatee/runtime.yaml": b"name: m\n"})
    assert _catalog_manifest_unread("manatee") == text.decode()
    assert _catalog_manifest_unread("jason-manatee") == text.decode()     # a fork reads its template's
    assert gh.file_reads() == [f"/Senpi-ai/senpi-skills/{'a' * 40}/strategies/manatee/strategy.yaml"] * 2
