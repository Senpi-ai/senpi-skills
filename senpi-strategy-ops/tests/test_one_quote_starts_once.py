#!/usr/bin/env python3
# Copyright 2026 Senpi (https://senpi.ai) — Apache-2.0
"""A start sends what its quote showed; whether that quote was answered or already spent is the runtime's.

- `start-plan` re-run at its budget is its retry: the same request ids answer the batches that started.
- A dry run through `call` answered without a quote records none, so no later plan reads it as shown.

    python3 -m pytest senpi-strategy-ops/tests/test_one_quote_starts_once.py -q
"""
import json
import shutil
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import _cli      # noqa: E402
import deploy    # noqa: E402
from test_yes_starts_what_was_quoted import BATCH, Rig, _answer, _write_pkg  # noqa: E402

REFUSED = deploy.EXIT_CODES["refused"]
_Sim = type("_Sim", (), {"simulation": True})


class Base(Rig):
    def _create(self, pkg, *extra, cmd="create"):
        return self._main(cmd, str(pkg), "--simulation", "--user-said-yes", *extra)

    def _call(self, **params):
        body = {"requestId": "r-1", "strategy": "hawk", "budgetUsd": 1000, "dryRun": False, "userSaidYes": True,
                "variants": [{"label": "as-designed", "settings": {}}], **params}
        return self._main("call", "senpi.simulations.startBatch", "--params", json.dumps(body))


class ATestPlansRowsStartOnceEach(Base):
    def _local_plan(self):
        parent = _write_pkg(self.root, "churn", leverage=10)
        self._plan(str(parent), "--design", "d", "--trades", "t",
                   "--variant", "lev5|strategy.default_leverage=5|half the leverage",
                   "--variant", "lev20|strategy.default_leverage=20|double the leverage")
        return parent

    def _fork(self, parent, name, leverage):
        fork = self.root / name
        shutil.copytree(parent, fork)
        rt = (fork / "runtime.yaml").read_text().replace("name: churn-main", f"name: {name}-main")
        (fork / "runtime.yaml").write_text(rt.replace("default_leverage: 10", f"default_leverage: {leverage}"))
        (fork / "scanners").mkdir(exist_ok=True)
        (fork / "scanners" / "scan.py").write_text("")
        (fork / "strategy.yaml").write_text(f"id: {name}\nname: {name}\nforked_from:\n  id: churn\n")
        return fork

class StartPlanSpendsItsPlan(Base):
    def setUp(self):
        super().setUp()
        _write_pkg(self.root, "hawk")

    def test_a_retry_at_its_budget_resends_the_same_requests(self):
        self._plan("hawk", "--budget-choices", "100,500")
        for _ in range(2):
            code, _out, err = self._main("start-plan", "hawk", "--budget", "500", "--user-said-yes")
            self.assertEqual(code, 0, err)
        [first] = self._starts()
        self.assertIn(first["requestId"], [p["requestId"] for m, p in self.calls
                                           if m == "senpi.simulations.batchStatus"])


class ACallStartSpendsItsQuote(Base):
    def setUp(self):
        super().setUp()
        _write_pkg(self.root, "hawk")

    def test_a_dry_run_answered_without_a_quote_records_none(self):
        variation = {"parentId": "simulation-1", "variants": [{"label": "lev3", "settings": {"leverage": 3}}]}
        orig = _cli.gateway_call
        _cli.gateway_call = lambda method, params=None, **kw: (
            _answer("ok", {"requestId": params["requestId"], "rows": []}) if method == BATCH
            else orig(method, params, **kw))
        self._call(requestId="q-1", dryRun=True, **variation)
        _cli.gateway_call = orig
        self.assertEqual(list((self.root / deploy.PLAN_RECORD_DIR).glob("call-*.json")), [])


if __name__ == "__main__":
    unittest.main()
