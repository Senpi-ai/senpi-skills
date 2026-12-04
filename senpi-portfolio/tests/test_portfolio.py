#!/usr/bin/env python3
"""Offline engine test — runs portfolio.run() against a recorded MCP fixture (no network).

The fixture reproduces the canonical bug scenario: embedded wallet holds ~$0 idle, all funds are in
strategies, and `total_withdrawable` is large. The test guards that the engine reports those as
SEPARATE buckets and never collapses strategy-margin into "embedded idle."

    python3 -m pytest senpi-portfolio/tests/   # or: python3 tests/test_portfolio.py
"""
# Copyright 2026 Senpi (https://senpi.ai) — Apache-2.0
import json
import os
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "scripts"))

import portfolio  # noqa: E402

FIXTURE = os.path.join(HERE, "fixtures", "portfolio_fixture.json")
# The shape `openclaw senpi runtime list --json` emits — ONE registered runtime (kodiak-main).
RUNTIMES_FIXTURE = os.path.join(HERE, "fixtures", "runtimes_list.json")
# the wallet the runtimes fixture registers kodiak-main under
KODIAK_WALLET = "0xKODIAK00000000000000000000000000000kdk"
# ACTIVE + funded + attributed, and ABSENT from the runtime list — the trap `not_running` exists to catch
GHOST_WALLET = "0xGHOST00000000000000000000000000000ghost"
# the two wallets of the cougar long/short pair (one strategy, two instances)
COUGAR_LONG_WALLET = "0xCOUGARLONG000000000000000000000000000lng"
COUGAR_SHORT_WALLET = "0xCOUGARSHORT00000000000000000000000000sht"

_TMP = tempfile.mkdtemp(prefix="senpi-portfolio-tests-")
# The engine SHELLS OUT (`openclaw senpi runtime list --json`) — so on a host that actually HAS the CLI
# these tests would read that host's real runtimes. Empty PATH while THIS module's tests run: the only
# way data reaches the engine here is the offline hooks ($SENPI_RUNTIMES_FIXTURE / $SENPI_STATUS_FIXTURE),
# and a test that sets neither exercises the REAL spawn-failure path deterministically.
_EMPTY_BIN = os.path.join(_TMP, "empty-bin")
os.makedirs(_EMPTY_BIN, exist_ok=True)
_SAVED_PATH = "unset"  # sentinel distinct from `None` (PATH legitimately absent from the environment)


def _empty_path():
    """Save the real PATH, then empty it. Must bracket ONLY this module's own test run: setting PATH
    at import time with no restore is what starved `test_run_sh.py`'s `subprocess.run(["bash", ...])`
    of `bash` for the rest of the pytest process — collection imports every test module up front, so
    an unrestored mutation here outlives this file."""
    global _SAVED_PATH
    _SAVED_PATH = os.environ.get("PATH", None)
    os.environ["PATH"] = _EMPTY_BIN


def _restore_path():
    global _SAVED_PATH
    if _SAVED_PATH == "unset":
        return  # _empty_path() never ran — nothing to undo
    if _SAVED_PATH is None:
        os.environ.pop("PATH", None)
    else:
        os.environ["PATH"] = _SAVED_PATH
    _SAVED_PATH = "unset"


def setup_module(module):  # pytest xunit-style hook — runs once before this module's tests
    _empty_path()


def teardown_module(module):  # runs once after this module's tests, restoring PATH for every module after
    _restore_path()


def _write_runtimes(payload):
    """Persist a `runtime list --json` payload; return the path to hand to $SENPI_RUNTIMES_FIXTURE."""
    fd, path = tempfile.mkstemp(suffix=".json", dir=_TMP)
    with os.fdopen(fd, "w") as fh:
        json.dump(payload, fh)
    return path


def _runtimes_payload():
    with open(RUNTIMES_FIXTURE) as fh:
        return json.load(fh)


def fixture_with_status(status):
    """The canonical runtimes fixture with kodiak-main's `status` replaced (running / stopped /
    `running — NO ENTRY SCANNERS`)."""
    payload = _runtimes_payload()
    payload["runtimes"][0]["status"] = status
    return _write_runtimes(payload)


def fixture_with_descriptor(patch):
    """The canonical runtimes fixture with kodiak-main's `descriptor` patched (or replaced by null —
    what the producer emits when the entry's YAML was absent/unparseable). Honors the producer's
    guarantee that hasExit/dslPreset/dsl agree: hasExit False ⇒ the other two are null."""
    payload = _runtimes_payload()
    entry = payload["runtimes"][0]
    if patch is None:
        entry["descriptor"] = None
        return _write_runtimes(payload)
    entry["descriptor"].update(patch)
    if entry["descriptor"].get("hasExit") is not True:
        entry["descriptor"]["dslPreset"] = None
        entry["descriptor"]["dsl"] = None
    return _write_runtimes(payload)


def _engine_fixture():
    """The default MCP fixture behind `run_engine`: ONE strategy the runtime list registers (kodiak,
    $200 idle) + ONE that is ACTIVE, funded $2,000 and attributed but has NO runtime behind it (ghost)."""
    fixture = {
        "user_get_me": {"wallets": [
            {"walletType": "embedded", "walletAddress": "0xembed00000000000000000000000000000000ed"}]},
        "account_get_portfolio": {"total_balance_usd": 2200, "total_withdrawable": 2200,
                                  "total_usdc_in_hyperliquid": 0, "token_balances": []},
        "strategy_list": {"strategies": [
            {"strategyName": "kodiak", "tradingStrategyName": "kodiak",
             "strategyMetadata": {"skillName": "kodiak", "skillVersion": "1.0.0"},
             "strategyWalletAddress": KODIAK_WALLET, "status": "ACTIVE", "totalFunded": 200},
            {"strategyName": "gibbon", "tradingStrategyName": "gibbon",
             "strategyMetadata": {"skillName": "gibbon", "skillVersion": "1.0.0"},
             "strategyWalletAddress": GHOST_WALLET, "status": "ACTIVE", "totalFunded": 2000}]},
    }
    for w, usd in ((KODIAK_WALLET, "200"), (GHOST_WALLET, "2000")):
        fixture[f"strategy_get_clearinghouse_state::{w.lower()}"] = {
            "main": {"marginSummary": {"accountValue": usd}, "withdrawable": usd, "assetPositions": []},
            "xyz": {"marginSummary": {"accountValue": usd}, "withdrawable": usd, "assetPositions": []}}
    return fixture


def run_engine(runtimes_fixture=RUNTIMES_FIXTURE, status_fixture=None, mcp_fixture=None,
               cli_missing=False, want_market=False):
    """Run the engine offline against `mcp_fixture` (default `_engine_fixture`), with the runtime read
    served from `runtimes_fixture`. `cli_missing=True` (or `runtimes_fixture=None`) leaves the hook unset
    so the engine really tries to spawn the CLI — which cannot be found on this module's emptied PATH."""
    wanted = {"SENPI_RUNTIMES_FIXTURE": None if cli_missing else runtimes_fixture,
              "SENPI_STATUS_FIXTURE": status_fixture}
    saved = {k: os.environ.get(k) for k in wanted}
    try:
        for k, v in wanted.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        return portfolio.run(portfolio._FixtureClient(mcp_fixture or _engine_fixture()),
                             want_market=want_market)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def by_wallet(out, wallet):
    """The strategy row for `wallet` — rows are keyed by wallet, never by a name a fixture chose."""
    return next(s for s in out["strategies"] if str(s["wallet"]).lower() == str(wallet).lower())


def _result():
    with open(FIXTURE) as f:
        client = portfolio._FixtureClient(json.load(f))
    return portfolio.run(client, want_market=True)


def test_embedded_idle_is_not_total_withdrawable():
    """THE bug guard: embedded idle is the $1.51 EVM USDC, NOT the $2,301 total_withdrawable."""
    t = _result()["totals"]
    assert t["idle_in_embedded"] == 1.51                 # only the EVM USDC; HL embedded is $0
    assert t["idle_in_strategies"] > 2000                # this is where total_withdrawable lives
    assert t["idle_in_embedded"] != t["idle_in_strategies"]


def test_three_buckets_sum_to_total():
    t = _result()["totals"]
    s = t["idle_in_embedded"] + t["idle_in_strategies"] + t["deployed_in_positions"]
    assert abs(s - t["grand_total_usd"]) <= 2.0          # the three buckets reconcile to the total


def test_shared_dex_collateral_not_double_counted():
    """REGRESSION: `withdrawable` is shared/mirrored across the main+xyz views — count it ONCE.
    cub-short raw: main.av 1149.42 / xyz.av 970.67 / shared withdrawable 740.32.
    Correct wallet value = 1149.42 + 970.67 − 740.32 = 1379.77 (NOT 2120.09 summed, NOT 1149.42 max)."""
    strat = {s["name"]: s for s in _result()["strategies"]}
    short = strat["cub-short"]
    assert short["idle_withdrawable"] == 740.32          # shared idle, counted once (not 1480.64)
    assert short["account_value"] == 1379.77             # main.av + xyz.av − shared idle
    assert short["deployed"] == 639.45                   # position equity across BOTH dexes (409.10 + 230.35)
    # and the grand total reflects it — ~$3,103, not the double-counted ~$5,560
    t = _result()["totals"]
    assert 3050 <= t["grand_total_usd"] <= 3150


def test_canonical_fixture_sleeves_group_by_attribution_not_by_name():
    """The canonical fixture is a 3-sleeve cub deploy, so it must exercise the multi-wallet path: three
    distinct instance names, ONE group re-uniting them, keyed off the `strategyMetadata.skillName` stamp
    `deploy.py` writes. (It previously carried a distinct `tradingStrategyName` per row and no stamp —
    a shape the backend cannot produce, since that field IS the stamp — so the three sleeves fell into
    three wallet-keyed groups of one and the grouping this skill leads with was never exercised here.)"""
    res = _result()
    assert [s["name"] for s in res["strategies"]] == ["cub-long", "cub-short", "cub-preipo"]
    assert all(s["name_source"] == "strategyName" for s in res["strategies"])
    assert all(s["skill_name"] == "cub" for s in res["strategies"])
    groups = res["strategy_groups"]
    assert len(groups) == 1 and groups[0]["label"] == "cub"
    assert groups[0]["is_multi_wallet"] is True
    assert len(groups[0]["instances"]) == 3
    # `protected` does NOT follow the stamp. This run has no runtime read behind it (no CLI on PATH),
    # so no exit was ever read — every row reports null, not the reassuring True the stamp used to buy.
    # That True is the defect: an attributed strategy whose runtime was never registered was rendered
    # "✅ DSL protected" on exactly this evidence.
    assert all(s["protected"] is None for s in res["strategies"])
    assert all(s["runtime_health"] == "unverified" for s in res["strategies"])


def test_embedded_address_resolved():
    e = _result()["embedded_wallet"]
    assert e["address"] == "0xembed00000000000000000000000000000000ed"
    assert e["idle_hl_usdc"] == 0                         # all funds moved into strategies


def test_short_book_positions_and_market_alignment():
    """cub-short holds 3 shorts, all working WITH today's selloff."""
    strat = {s["name"]: s for s in _result()["strategies"]}
    short = strat["cub-short"]
    assert len(short["positions"]) == 3
    assert all(p["direction"] == "short" for p in short["positions"])
    eth = next(p for p in short["positions"] if p["asset"] == "ETH")
    assert eth["market_24h_pct"] < 0 and eth["vs_market"] == "with the move"
    assert eth["return_on_equity_pct"] == 11.9           # leveraged return, not raw price %


def test_flat_strategies_are_all_idle():
    strat = {s["name"]: s for s in _result()["strategies"]}
    lng = strat["cub-long"]
    assert lng["positions"] == [] and lng["deployed"] == 0
    assert lng["idle_withdrawable"] > 1500               # 100% free margin


def test_exposure_net_short():
    exp = _result()["exposure"]
    assert exp["net_bias"] == "short"                    # every open position is a short
    assert exp["gross_long_usd"] == 0


def test_fails_open_on_empty():
    res = portfolio.run(portfolio._FixtureClient({}), want_market=True)
    assert "totals" in res and res["meta"].get("degraded")


def test_profile_description_comes_from_the_engine_descriptor():
    """The mandate is the engine's rendered description — the skill no longer parses runtime.yaml."""
    out = run_engine(runtimes_fixture=RUNTIMES_FIXTURE)
    kodiak = by_wallet(out, KODIAK_WALLET)
    assert kodiak["profile"]["description"] == "SOL alpha hunter"
    # the RUNTIME answered, never the catalog alone (whether catalog facets also landed depends only on
    # whether a catalog.json is reachable from wherever this runs — it never supplies the description)
    assert kodiak["profile"]["source"] in ("registry", "registry+catalog")
    assert kodiak["profile"]["runtime_name"] == "kodiak-main"
    assert kodiak["profile"]["group"] == "kodiak"
    assert kodiak["profile"]["version"] == 7


def test_registered_running_runtime_is_not_not_running():
    out = run_engine(runtimes_fixture=RUNTIMES_FIXTURE)
    kodiak = by_wallet(out, KODIAK_WALLET)
    assert kodiak["runtime_registered"] is True
    assert kodiak["not_running"] is False
    assert kodiak["running_blind"] is False
    assert kodiak["protected"] is True            # descriptor.hasExit — an exit the ENGINE read


def test_active_funded_strategy_absent_from_the_list_is_not_running():
    """The trap this field exists to catch: ACTIVE + funded + stamped, with no runtime behind it."""
    out = run_engine(runtimes_fixture=RUNTIMES_FIXTURE)
    ghost = by_wallet(out, GHOST_WALLET)
    assert ghost["runtime_registered"] is False
    assert ghost["not_running"] is True
    assert ghost["protected"] is False
    assert ghost["runtime_health"] == "not_running"
    assert out["meta"].get("not_running") == ["gibbon"]
    assert ghost.get("strategy_kind") == "custom"        # a real custom strategy is still classified normally
    assert any("not running" in w.lower() for w in out["meta"]["warnings"])


def test_mirror_copy_trade_is_not_flagged_not_running_or_unprotected():
    """A copy-trade / MIRROR strategy (strategy_create, via senpi-trade) has NO runtime BY DESIGN. It must NOT
    be misread as an unprotected, not-running custom strategy: its runtime flags are null (N/A, never False),
    runtime_health is 'mirror', it is named by the copied trader, and it never lands in meta.not_running — even
    though it is ACTIVE + funded + absent from the runtime list (the exact shape that trips `not_running`)."""
    W = "0xB67D00000000000000000000000000000000B67D"
    fixture = {
        "user_get_me": {"wallets": [
            {"walletType": "embedded", "walletAddress": "0xembed00000000000000000000000000000000ed"}]},
        "account_get_portfolio": {"total_balance_usd": 500, "total_withdrawable": 500,
                                  "total_usdc_in_hyperliquid": 0, "token_balances": []},
        "strategy_list": {"strategies": [{
            "strategyName": None, "strategyType": "MIRROR",
            "shortTraderAddress": "0x35d1...acb1",
            "traderAddress": "0x35d1000000000000000000000000000000acb1",
            "mirrorMultiplier": 1.0, "stopLossPercentage": None, "takeProfitPercentage": None,
            "strategyMetadata": {"skillName": "senpi-trade", "skillVersion": "1.0.0"},
            "strategyWalletAddress": W, "status": "ACTIVE", "totalFunded": 500}]},
        f"strategy_get_clearinghouse_state::{W.lower()}": {
            "main": {"marginSummary": {"accountValue": "500"}, "withdrawable": "50",
                     "assetPositions": [{"position": {
                         "coin": "BTC", "szi": "-0.1", "leverage": {"type": "cross", "value": 20},
                         "entryPx": "60000", "positionValue": "6000", "unrealizedPnl": "5"}}]},
            "xyz": {"marginSummary": {"accountValue": "500"}, "withdrawable": "50", "assetPositions": []}},
    }
    out = run_engine(mcp_fixture=fixture)                 # default runtime list — the mirror wallet is NOT in it
    m = by_wallet(out, W)
    assert m["strategy_kind"] == "mirror"
    assert m["runtime_health"] == "mirror"
    # the runtime questions are N/A for a mirror — null, never False (False reads as "checked, and it's broken")
    assert m["runtime_registered"] is None and m["not_running"] is None
    assert m["running_blind"] is None and m["protected"] is None
    assert m["mirror_of"] == "0x35d1...acb1" and m["mirror_multiplier"] == 1.0
    assert m["name"] == "copy of 0x35d1...acb1"           # named by the copied trader, never "unnamed"/"strategy"
    assert out["meta"].get("not_running") is None         # a mirror is NEVER an unprotected/not-running warning


def test_running_blind_is_surfaced():
    """`running — NO ENTRY SCANNERS`: the runtime is up and cannot produce entry signals. Before this,
    this surface rendered it as plain healthy."""
    out = run_engine(runtimes_fixture=fixture_with_status("running — NO ENTRY SCANNERS"))
    kodiak = by_wallet(out, KODIAK_WALLET)
    assert kodiak["running_blind"] is True
    assert kodiak["runtime_health"] == "degraded"
    assert kodiak["runtime_registered"] is True    # it IS registered and up — just blind
    assert out["meta"].get("running_blind") == ["kodiak"]
    assert any("no entry scanners" in w.lower() for w in out["meta"]["warnings"])


def test_a_listed_runtime_with_no_status_does_not_claim_it_can_enter():
    """A dropped field must buy nothing. If the inventory row carries no `status` — key missing, or
    present and null — we never checked whether that runtime has entry scanners, so `running_blind` is
    null, not False. False there asserts "we checked, and it can enter positions"; and with telemetry
    answering healthy the row would otherwise read running_blind False + runtime_health live."""
    for label, payload in (("missing key", _runtimes_payload()), ("explicit null", _runtimes_payload())):
        entry = payload["runtimes"][0]
        if label == "missing key":
            entry.pop("status")
        else:
            entry["status"] = None
        res = _run_with_status({"kodiak-main": status_doc({"health": "healthy"})},
                               runtimes_fixture=_write_runtimes(payload))
        strat = by_wallet(res, KODIAK_WALLET)
        assert strat["running_blind"] is None, label
        assert strat["runtime_registered"] is True, label      # it IS listed — that much we did check
        assert strat["runtime_health"] == "unknown", label     # and telemetry cannot upgrade it to live
        assert res["strategy_groups"][0]["running_blind"] is None, label
        assert res["strategy_groups"][0]["runtime_health"] == "unknown", label


def test_a_stopped_runtime_never_reads_live():
    """`stopped` is the producer's third status. It is registered, so it is not `not_running` — but a
    stopped process is not working either, and must never fall through to a 'live' verdict."""
    out = run_engine(runtimes_fixture=fixture_with_status("stopped"))
    kodiak = by_wallet(out, KODIAK_WALLET)
    assert kodiak["runtime_registered"] is True
    assert kodiak["runtime_health"] == "degraded"


def test_protected_is_false_when_the_descriptor_reports_no_exit():
    """`protected` must come from an exit actually read, never from the presence of a skillName.
    (`hasExit` is the ENGINE's funding-gate predicate — stricter than the `exit:`-block-exists test this
    skill used to apply, so some strategies correctly flip from protected to unprotected here.)"""
    out = run_engine(runtimes_fixture=fixture_with_descriptor({"hasExit": False, "dsl": None}))
    kodiak = by_wallet(out, KODIAK_WALLET)
    assert kodiak["skill_name"]          # attribution IS present
    assert kodiak["protected"] is False  # and it is not what decides this


def test_unreadable_cli_degrades_to_null_and_warns_loudly():
    """The whole finding in one test: no field may degrade to its reassuring value, and the
    sourcing failure may not be silent."""
    out = run_engine(runtimes_fixture=None, cli_missing=True)
    for s in out["strategies"]:
        assert s["runtime_registered"] is None
        assert s["not_running"] is None
        assert s["running_blind"] is None
        assert s["protected"] is None
        assert s["runtime_health"] == "unverified"
    assert out["meta"]["warnings"], "a silent sourcing failure is the defect"
    assert any("senpi.listRuntimes" in w for w in out["meta"]["warnings"])
    # and the group roll-up may not launder those nulls into a verdict either
    for g in out["strategy_groups"]:
        assert g["protected"] is None and g["not_running"] is None
        assert g["runtime_health"] == "unverified"


def _raise_oserror(*_a, **_kw):
    """What `subprocess.Popen` really does on a memory-constrained box: the FORK fails, so the child
    never runs. Not a FileNotFoundError — an ENOMEM OSError, which used to propagate."""
    raise OSError(12, "Cannot allocate memory")


def test_a_fork_failure_is_a_failed_read_not_a_dead_engine():
    """A spawn that fails for any reason other than a missing binary must degrade like any other
    failed read. It used to propagate out of the registry read, through fetch_strategies, out of
    run() — taking the money map, the positions and the whole JSON answer with it, on the exact
    kind of strained box where a user most wants to know where their money is."""
    real = portfolio.subprocess.Popen
    portfolio.subprocess.Popen = _raise_oserror
    try:
        rc, out, err = portfolio._run_cli(["openclaw", "senpi", "runtime", "list", "--json"])
        assert (rc, out) == (-1, "")
        # never-ran, so it carries the never-ran prefix the money path in deploy.py branches on —
        # a timeout (ran, still in flight) remains the only rc=-1 without it
        assert err.startswith(portfolio.SPAWN_FAILED_PREFIX)
        assert "Cannot allocate memory" in err
        res = run_engine(cli_missing=True)
    finally:
        portfolio.subprocess.Popen = real
    assert len(res["strategies"]) == 2, "the whole read died with the spawn"
    assert res["totals"]["grand_total_usd"] > 0
    for s in res["strategies"]:
        assert s["runtime_health"] == "unverified"
        assert s["protected"] is None
    assert any("senpi.listRuntimes" in w for w in res["meta"]["warnings"])


def test_a_payload_that_is_not_ok_is_a_failed_read_not_an_empty_fleet():
    """`ok: false` means the runtime could not answer. Reading that as 'zero runtimes' would flag every
    funded strategy not_running — a false alarm as bad as the false all-clear."""
    out = run_engine(runtimes_fixture=_write_runtimes({"ok": False, "error": "gateway unreachable"}))
    kodiak = by_wallet(out, KODIAK_WALLET)
    assert kodiak["runtime_registered"] is None
    assert kodiak["runtime_health"] == "unverified"
    assert any("senpi.listRuntimes" in w for w in out["meta"]["warnings"])


def test_an_empty_runtimes_list_is_a_successful_read_of_zero_runtimes():
    """The other side of it: `{ok: true, runtimes: []}` IS an answer — the box has no runtimes, so an
    ACTIVE + funded + attributed strategy really is not running."""
    out = run_engine(runtimes_fixture=_write_runtimes({"ok": True, "runtimes": []}))
    kodiak = by_wallet(out, KODIAK_WALLET)
    assert kodiak["runtime_registered"] is False
    assert kodiak["not_running"] is True
    assert kodiak["protected"] is False


def _kodiak_only_fixture():
    """One ACTIVE kodiak strategy on the wallet the runtimes fixture registers (id=kodiak-main)."""
    return {
        "user_get_me": {"wallets": [
            {"walletType": "embedded", "walletAddress": "0xembed00000000000000000000000000000000ed"}]},
        "account_get_portfolio": {"total_balance_usd": 200, "total_withdrawable": 200,
                                  "total_usdc_in_hyperliquid": 0, "token_balances": []},
        "strategy_list": {"strategies": [
            {"tradingStrategyName": "kodiak", "strategyWalletAddress": KODIAK_WALLET, "status": "ACTIVE"}]},
        f"strategy_get_clearinghouse_state::{KODIAK_WALLET.lower()}": {
            "main": {"marginSummary": {"accountValue": "200"}, "withdrawable": "200", "assetPositions": []},
            "xyz": {"marginSummary": {"accountValue": "200"}, "withdrawable": "200", "assetPositions": []}},
    }


def status_doc(*records):
    """The DOCUMENT `openclaw senpi status -r <id> --json` really prints: `{ok: true, statuses: [...]}`.

    Every telemetry fixture here goes through this, because a fixture that invents a shape the producer
    never emits certifies nothing: these tests were green over a mapper that found no verdict in ANY
    real payload and defaulted to 'live'. The shape is the producer's own — senpi-trading-runtime
    `src/cli/senpi-commands.ts` writes `writeJson({ ok: true, statuses })`, and each record is a
    `RuntimeHealthStatus` (`health`, `components`, …) — and it is what `_cli.runtime_health_map` reads."""
    return {"ok": True, "statuses": list(records)}


def _run_with_status(status_by_id, runtimes_fixture=RUNTIMES_FIXTURE, mcp_fixture=None):
    """Run the engine with kodiak-main registered (the runtimes fixture) and a `senpi status` telemetry
    fixture keyed by runtime id — no subprocess. Each value is the whole document that id's call prints
    (build it with `status_doc`). Returns the result dict."""
    return run_engine(runtimes_fixture=runtimes_fixture,
                      status_fixture=_write_runtimes(status_by_id),
                      mcp_fixture=mcp_fixture or _kodiak_only_fixture())

def test_registered_runtime_healthy_status_is_live():
    """A registered runtime whose `senpi status` telemetry reports healthy → runtime_health 'live'."""
    res = _run_with_status({"kodiak-main": status_doc({"health": "healthy", "activePositions": 0})})
    strat = {s["name"]: s for s in res["strategies"]}["kodiak"]
    assert strat["runtime_registered"] is True
    assert strat["runtime_health"] == "live"
    assert "degraded_runtimes" not in res["meta"]


def test_one_errored_tick_is_recovering_not_a_fault():
    """The runtime's own 'degraded' is `lastRunStatus == "error"` with consecutiveErrorCount 1, and
    `recordRunComplete` zeroes that counter — so it is already clearing on the next successful tick.
    Reporting it as a fault put a red warning on strategies that were visibly opening and closing
    positions, and sent users to an ops script. It is carried, never alarmed on."""
    res = _run_with_status({"kodiak-main": status_doc({"health": "degraded"})})
    strat = {s["name"]: s for s in res["strategies"]}["kodiak"]
    assert strat["runtime_health"] == "recovering"
    assert res["meta"].get("recovering_runtimes") == ["kodiak"]
    assert "degraded_runtimes" not in res["meta"]
    assert not any("degraded" in w.lower() for w in res["meta"].get("warnings", [])), \
        "one bad tick may not raise a warning"
    # …and it still may not read as clean: fail-closed is unchanged.
    assert strat["runtime_health"] != "live"


def test_group_rollup_carries_recovering_rather_than_swallowing_it():
    """A multi-wallet strategy (ox = core + ballast) rolls its sleeves up to one verdict. `recovering`
    was missing from that ordering, so BOTH-recovering fell through to the default 'unknown' — telling
    the user we could not check something we had measured — and recovering+live reported a clean 'live'.
    Severity: not_running > degraded > unverified > unknown > recovering > live."""
    order = portfolio._GROUP_HEALTH_WORST_FIRST   # the engine's own tuple, not a copy of it

    def rollup(*healths):
        insts = [{"runtime_health": h} for h in healths]
        return next((v for v in order if any(s["runtime_health"] == v for s in insts)), "unknown")

    assert rollup("recovering", "recovering") == "recovering"   # was 'unknown'
    assert rollup("recovering", "live") == "recovering"         # was 'live'
    assert rollup("recovering", "degraded") == "degraded"       # a real fault still wins
    assert rollup("recovering", "unknown") == "unknown"         # unproven outranks a known blip
    assert rollup("live", "live") == "live"


def test_two_consecutive_errors_is_a_real_fault_and_warns():
    """>=2 consecutive scan errors is the engine's 'unhealthy' — the signal that always deserved the
    warning. Unchanged."""
    res = _run_with_status({"kodiak-main": status_doc({"health": "unhealthy"})})
    strat = {s["name"]: s for s in res["strategies"]}["kodiak"]
    assert strat["runtime_health"] == "degraded"
    assert res["meta"].get("degraded_runtimes") == ["kodiak"]
    assert any("degraded" in w.lower() for w in res["meta"]["warnings"])


def test_a_degraded_runtime_quotes_the_runtimes_own_reason():
    """The health row's `degradedReason` is the runtime's own words for why — the supervisor's
    crash-loop cause (long-running-supervisor.ts recordFailure) or the last tick error. Carried on the row and quoted in the
    warning, verbatim."""
    reason = "5 crashes in a row, each within 10s of starting"
    res = _run_with_status({"kodiak-main": status_doc({
        "runtimeName": "kodiak-main", "health": "unhealthy",
        "components": {"scanners": {"scanners": [
            {"scannerId": "kodiak_main_signals", "health": "unhealthy", "degradedReason": reason}]}}})})
    strat = {s["name"]: s for s in res["strategies"]}["kodiak"]
    assert strat["runtime_health"] == "degraded"
    assert strat["runtime_reason"] == f"kodiak_main_signals: {reason}"
    assert any(f"(kodiak_main_signals: {reason})" in w for w in res["meta"]["warnings"]), "the warning must carry the reason"


def test_the_runtime_the_engine_calls_unhealthy_never_reads_live():
    """THE regression this branch made load-bearing, measured against the document the producer really
    writes: `{ok, statuses:[{health:'unhealthy', …}]}`. The verdict lives INSIDE `statuses[]`; a mapper
    that searched only the wrapper found none, fell through to its 'live' default, and reported live +
    protected + no warning for a runtime the engine itself called unhealthy."""
    res = _run_with_status({"kodiak-main": status_doc(
        {"runtimeName": "kodiak-main", "health": "unhealthy", "lastError": "scan threw"})})
    strat = {s["name"]: s for s in res["strategies"]}["kodiak"]
    assert strat["runtime_health"] == "degraded"
    assert res["meta"].get("degraded_runtimes") == ["kodiak"]
    assert any("degraded" in w.lower() for w in res["meta"]["warnings"]), "and it may not be silent"


def test_no_running_runtime_at_all_is_not_live():
    """`{ok: true, statuses: []}` — the gateway answered, and it is running NO runtime under that id.
    That is the emptiest possible answer and it must not read as confirmation: 'unknown' (unproven), and
    not 'degraded' either — registered-vs-not is the registry read's verdict, not telemetry's."""
    res = _run_with_status({"kodiak-main": status_doc()})
    strat = {s["name"]: s for s in res["strategies"]}["kodiak"]
    assert strat["runtime_registered"] is True     # the registry DID list it
    assert strat["runtime_health"] == "unknown"
    assert "degraded_runtimes" not in res["meta"]


def test_a_run_state_never_promotes_a_runtime_to_live():
    """`status: "running"` is a RUN STATE, not a health verdict: it proves a process exists, never that
    it works. Promoting one is the incident `_cli.py`'s HEALTH_KEYS/_RUN_STATE_KEYS split records — a
    `{name, status: 'running'}` row rendered as a ✅ for a runtime no tick had ever proven."""
    res = _run_with_status({"kodiak-main": status_doc({"runtimeName": "kodiak-main",
                                                       "status": "running"})})
    strat = {s["name"]: s for s in res["strategies"]}["kodiak"]
    assert strat["runtime_health"] == "unknown"
    assert "degraded_runtimes" not in res["meta"]


def test_registered_runtime_no_telemetry_is_unknown():
    """Registered runtime but telemetry has no entry for it (and no subprocess) → runtime_health 'unknown'
    — liveness unverified, never asserted broken."""
    res = _run_with_status({"some-other-runtime-id": status_doc({"health": "healthy"})})
    strat = {s["name"]: s for s in res["strategies"]}["kodiak"]
    assert strat["runtime_registered"] is True
    assert strat["runtime_health"] == "unknown"


def test_runtime_reported_unknown_is_not_live():
    """The runtime's own overall health of `unknown` (never-heard scanner, just-restarted runtime) must NOT
    be painted 'live' — it is UNPROVEN, not confirmed working. It also must not join the DEGRADED warning
    list: unproven is not broken."""
    res = _run_with_status({"kodiak-main": status_doc({"health": "unknown"})})
    strat = {s["name"]: s for s in res["strategies"]}["kodiak"]
    assert strat["runtime_registered"] is True
    assert strat["runtime_health"] == "unknown"
    assert "degraded_runtimes" not in res["meta"]


def test_unrecognised_health_verdict_is_not_live():
    """Fail-closed on vocabulary drift: a verdict in neither the healthy nor the broken family (here the
    runtime's `disabled`) reads 'unknown', never 'live'."""
    res = _run_with_status({"kodiak-main": status_doc({"health": "disabled"})})
    strat = {s["name"]: s for s in res["strategies"]}["kodiak"]
    assert strat["runtime_health"] == "unknown"
    assert "degraded_runtimes" not in res["meta"]


def test_liveness_mapping_table():
    """Pin the whole `_liveness_from_status` mapping in one place, against the REAL document shape:
    healthy→live, unhealthy→degraded, the engine's own degraded→recovering, unknown/disabled→unknown,
    empty `statuses[]`→unknown,
    a run state→unknown (never promoted) unless it is a broken one (→degraded), and a document with no
    verdict we recognise→unknown. Nothing but a health verdict earns 'live'."""
    doc = status_doc
    assert portfolio._liveness_from_status(doc({"health": "healthy"})) == "live"
    assert portfolio._liveness_from_status(doc({"health": "ok"})) == "live"
    assert portfolio._liveness_from_status(doc({"health": "degraded"})) == "recovering"
    assert portfolio._liveness_from_status(doc({"health": "unhealthy"})) == "degraded"
    # worst wins: a real fault is not softened by a recovering sibling, and vice versa
    assert portfolio._liveness_from_status(
        doc({"health": "degraded"}, {"health": "unhealthy"})) == "degraded"
    assert portfolio._liveness_from_status(
        doc({"health": "degraded"}, {"health": "healthy"})) == "recovering"
    assert portfolio._liveness_from_status(doc({"health": "unknown"})) == "unknown"
    assert portfolio._liveness_from_status(doc({"health": "disabled"})) == "unknown"
    assert portfolio._liveness_from_status(doc({"health": "sparkling"})) == "unknown"
    assert portfolio._liveness_from_status(doc()) == "unknown"              # answered: no runtime running
    assert portfolio._liveness_from_status(doc({"status": "running"})) == "unknown"   # run state ≠ health
    assert portfolio._liveness_from_status(doc({"status": "stopped"})) == "degraded"  # …may downgrade
    assert portfolio._liveness_from_status(doc({"activePositions": 2})) == "unknown"  # no verdict at all
    # worst wins across records — one sick runtime is not averaged away by a healthy sibling
    assert portfolio._liveness_from_status(
        doc({"health": "healthy"}, {"health": "unhealthy"})) == "degraded"
    # the single-record shape the `-r <id>` form may hand back, and a bare record, still classify
    assert portfolio._liveness_from_status({"ok": True, "status": {"health": "healthy"}}) == "live"
    assert portfolio._liveness_from_status({"overallHealth": "healthy"}) == "live"
    assert portfolio._liveness_from_status({"data": {"health": "unknown"}}) == "unknown"
    assert portfolio._liveness_from_status({"ok": False, "error": "gateway unreachable"}) == "unknown"
    assert portfolio._liveness_from_status({}) == "unknown"
    assert portfolio._liveness_from_status(None) == "unknown"
    assert portfolio._liveness_from_status([{"health": "healthy"}]) == "unknown"


def test_nested_component_status_does_not_falsely_degrade():
    """A runtime whose OVERALL verdict is healthy but whose nested per-scanner health is unhealthy must
    read 'live', not 'degraded'. Deep-matching a health key anywhere would cry DEGRADED on a runtime the
    engine itself calls healthy — a false alarm. The overall verdict is `RuntimeHealthStatus.health`."""
    res = _run_with_status({"kodiak-main": status_doc(
        {"runtimeName": "kodiak-main", "health": "healthy", "activePositions": 2,
         "components": {"scanners": {"component": "scanners", "health": "unhealthy",
                                     "scanners": [{"scannerId": "kodiak_signals",
                                                   "health": "unhealthy"}]}}})})
    strat = {s["name"]: s for s in res["strategies"]}["kodiak"]
    assert strat["runtime_health"] == "live"
    assert "degraded_runtimes" not in res["meta"]


def test_a_stopped_run_state_still_classifies_degraded():
    """The other side of the promotion rule: a run state may only DOWNGRADE, and it still does — a
    record reporting `status: "stopped"` reads degraded, not unknown."""
    res = _run_with_status({"kodiak-main": status_doc({"status": "stopped"})})
    strat = {s["name"]: s for s in res["strategies"]}["kodiak"]
    assert strat["runtime_health"] == "degraded"


def test_registered_runtime_with_a_null_descriptor_is_still_running():
    """The producer emits `descriptor: null` when an entry's YAML was absent or unparseable. That runtime
    is still REGISTERED and still RUNNING — never flagged not_running. But its exit was never read, so it
    is not asserted protected either: undescribed is undescribed in BOTH directions."""
    res = _run_with_status({"kodiak-main": status_doc({"health": "healthy"})},
                           runtimes_fixture=fixture_with_descriptor(None))
    strat = by_wallet(res, KODIAK_WALLET)
    assert strat["runtime_registered"] is True      # present in the list → registered
    assert strat["not_running"] is False            # registered ⇒ NOT "not running"
    assert strat["runtime_health"] == "live"        # telemetry says healthy
    assert strat["protected"] is False              # no exit was read — nothing earns True here
    assert strat["profile"] is None                 # undescribed …
    assert "not_running" not in res["meta"]         # … which must NOT downgrade it to not-running


def _cougar_runtimes():
    """A `runtime list --json` payload for the cougar pair — two instances of ONE strategy (shared
    `group`), which is what re-unites them into a single strategy_groups[] entry."""
    def entry(name, wallet, sleeve):
        return {"id": name, "wallet": wallet, "source": "(inline)", "status": "running",
                "descriptor": {"name": name, "group": "cougar", "version": 1,
                               "description": f"COUGAR — a market-neutral long/short pair. This {sleeve} "
                                              f"sleeve holds its half of the book.",
                               "hasExit": True, "dslPreset": "conviction",
                               "dsl": {"preset_name": "conviction",
                                       "note": "named preset — ladder not inlined"}}}
    return _write_runtimes({"ok": True, "runtimes": [
        entry("cougar-long", COUGAR_LONG_WALLET, "LONG"),
        entry("cougar-short", COUGAR_SHORT_WALLET, "SHORT")]})


def test_multi_wallet_strategy_groups_into_one():
    """A STRATEGY IS ALL ITS WALLETS. cougar deploys as TWO instances on TWO wallets (cougar-long +
    cougar-short, sharing `group: cougar` in the descriptors the runtime renders). `strategy_list` returns
    them as two separate rows; the engine must re-unite them into ONE `strategy_groups[]` entry with
    `is_multi_wallet: true` and 2 instances — never present the two sleeves as two strategies."""
    fixture = {
        "user_get_me": {"wallets": [
            {"walletType": "embedded", "walletAddress": "0xembed00000000000000000000000000000000ed"}]},
        "account_get_portfolio": {"portfolio": {
            "total_balance_usd": 2000, "total_withdrawable": 1200,
            "total_in_hyperliquid": 0, "token_balances": []}},
        "strategy_list": {"strategies": [
            {"strategyName": "cougar-long", "tradingStrategyName": "cougar",
             "strategyMetadata": {"skillName": "cougar", "skillVersion": "1.0.0"},
             "strategyWalletAddress": COUGAR_LONG_WALLET, "status": "ACTIVE"},
            {"strategyName": "cougar-short", "tradingStrategyName": "cougar",
             "strategyMetadata": {"skillName": "cougar", "skillVersion": "1.0.0"},
             "strategyWalletAddress": COUGAR_SHORT_WALLET, "status": "ACTIVE"}]},
        # long sleeve: flat, all idle (its other-sleeve-waiting-for-signal case)
        f"strategy_get_clearinghouse_state::{COUGAR_LONG_WALLET.lower()}": {
            "main": {"marginSummary": {"accountValue": "1000"}, "withdrawable": "1000", "assetPositions": []},
            "xyz": {"marginSummary": {"accountValue": "1000"}, "withdrawable": "1000", "assetPositions": []}},
        # short sleeve: one working short
        f"strategy_get_clearinghouse_state::{COUGAR_SHORT_WALLET.lower()}": {
            "main": {"marginSummary": {"accountValue": "1000"}, "withdrawable": "800", "assetPositions": [
                {"position": {"coin": "ETH", "szi": -0.5, "positionValue": 800, "marginUsed": 200,
                              "entryPx": 1719.7, "unrealizedPnl": 20, "returnOnEquity": 0.1,
                              "leverage": {"value": 4}, "liquidationPx": 2100}}]},
            "xyz": {"marginSummary": {"accountValue": "800"}, "withdrawable": "800", "assetPositions": []}},
    }
    res = run_engine(runtimes_fixture=_cougar_runtimes(), mcp_fixture=fixture)

    # still two per-wallet rows in strategies[] (bucket math relies on it) …
    assert len(res["strategies"]) == 2
    # … but ONE strategy_groups[] entry re-uniting them
    groups = res["strategy_groups"]
    assert len(groups) == 1
    g = groups[0]
    assert g["label"] == "cougar"
    assert g["is_multi_wallet"] is True
    assert len(g["instances"]) == 2
    names = {i["name"] for i in g["instances"]}
    assert names == {"cougar-long", "cougar-short"}
    # the flat long sleeve is its OTHER book waiting for a signal — surfaced, not "dead money"
    assert g["flat_instances"] == ["cougar-long"]
    # totals summed across BOTH wallets
    assert g["totals"]["account_value"] == 1000 + 1000        # long wallet + short wallet
    assert g["totals"]["deployed"] == 200                     # only the short sleeve has a position
    assert g["totals"]["upnl"] == 20
    # mandate shared across instances (from the descriptor the runtime rendered)
    assert isinstance(g["mandate"], str) and "market-neutral" in g["mandate"]
    # meta flag flips on
    assert res["meta"]["has_multi_wallet_strategy"] is True


def test_single_wallet_strategy_is_one_instance_group():
    """A single-instance strategy is its own group with is_multi_wallet: false and one instance —
    and with no multi-wallet strategy present, the meta flag stays False."""
    res = run_engine(mcp_fixture=_kodiak_only_fixture())
    groups = res["strategy_groups"]
    assert len(groups) == 1
    g = groups[0]
    assert g["label"] == "kodiak"                # descriptor.group, via profile.group
    assert g["is_multi_wallet"] is False
    assert len(g["instances"]) == 1
    assert res["meta"]["has_multi_wallet_strategy"] is False


def test_dsl_ladder_comes_from_the_descriptor():
    """(1) HOW DSL works: the engine renders the ladder (phase1 hard-stop floor + the phase2 tiers) into
    `descriptor.dsl`, and this skill reports it verbatim — the CONFIG side of the "protected from entry"
    story. Nothing here re-derives it from a runtime.yaml the skill never reads."""
    res = run_engine(mcp_fixture=_kodiak_only_fixture())
    dsl = by_wallet(res, KODIAK_WALLET)["profile"]["dsl"]
    assert dsl is not None
    assert dsl["hard_stop_roe_pct"] == -14          # the hard floor, active FROM ENTRY
    assert dsl["arm_at_roe_pct"] == 8               # where the profit-ratchet ARMS
    assert dsl["has_phase2"] is True
    assert dsl["tiers"] == [{"trigger_pct": 8, "lock_hw_pct": 50}]
    # the group surfaces the ladder once per strategy too
    assert res["strategy_groups"][0]["dsl"]["arm_at_roe_pct"] == 8


def test_named_preset_dsl_is_reported_not_dropped():
    """A NAMED string preset ("conviction") renders as a preset name + a note, never None — the ladder
    just isn't inlined. Reported as-is; a named preset is never "no DSL"."""
    res = run_engine(runtimes_fixture=_cougar_runtimes(), mcp_fixture={
        "user_get_me": {"wallets": [
            {"walletType": "embedded", "walletAddress": "0xembed00000000000000000000000000000000ed"}]},
        "account_get_portfolio": {"total_balance_usd": 100, "total_withdrawable": 100,
                                  "total_usdc_in_hyperliquid": 0, "token_balances": []},
        "strategy_list": {"strategies": [
            {"strategyName": "cougar-long", "strategyWalletAddress": COUGAR_LONG_WALLET,
             "status": "ACTIVE"}]},
        f"strategy_get_clearinghouse_state::{COUGAR_LONG_WALLET.lower()}": {
            "main": {"marginSummary": {"accountValue": "100"}, "withdrawable": "100", "assetPositions": []},
            "xyz": {"marginSummary": {"accountValue": "100"}, "withdrawable": "100", "assetPositions": []}},
    })
    prof = by_wallet(res, COUGAR_LONG_WALLET)["profile"]
    assert prof["dsl"] == {"preset_name": "conviction", "note": "named preset — ladder not inlined"}
    assert prof["dsl_preset"] == "conviction"


def test_live_position_dsl_armed_and_unarmed():
    """(2) WHICH open position is in WHICH tier — the core fix.

    Two open positions on the kodiak strategy:
      - SOL: a LIVE ratchet record at tier 0 → dsl.armed True, tier_index 0, locked = lock_hw_pct at
        tier 0 (from the descriptor's ladder = 50).
      - ETH: NO ratchet record (sub-Tier-1) → dsl.armed False, but framed as PROTECTED from entry with
        the arm-at note — NEVER a falsy/'none' that reads as unprotected.
    ratchet_stop_list is keyed by wallet in the fixture (the engine calls it with strategy_wallet_address)."""
    fixture = {
        "user_get_me": {"wallets": [
            {"walletType": "embedded", "walletAddress": "0xembed00000000000000000000000000000000ed"}]},
        "account_get_portfolio": {"portfolio": {
            "total_balance_usd": 500, "total_withdrawable": 100,
            "total_in_hyperliquid": 0, "token_balances": []}},
        "strategy_list": {"strategies": [
            {"tradingStrategyName": "kodiak", "id": "strat-kodiak-1",
             "strategyWalletAddress": KODIAK_WALLET, "status": "ACTIVE"}]},
        f"strategy_get_clearinghouse_state::{KODIAK_WALLET.lower()}": {
            "main": {"marginSummary": {"accountValue": "500"}, "withdrawable": "100", "assetPositions": [
                # SOL: deep in profit, has crossed Tier 1 → will get a live ratchet record
                {"position": {"coin": "SOL", "szi": 3.0, "positionValue": 600, "marginUsed": 120,
                              "entryPx": 150, "unrealizedPnl": 40, "returnOnEquity": 0.33,
                              "leverage": {"value": 5}, "liquidationPx": 90}},
                # ETH: only +6% ROE, sub-Tier-1 → NO ratchet record, must still read as protected
                {"position": {"coin": "ETH", "szi": 0.2, "positionValue": 400, "marginUsed": 100,
                              "entryPx": 1700, "unrealizedPnl": 6, "returnOnEquity": 0.06,
                              "leverage": {"value": 4}, "liquidationPx": 1300}}]},
            "xyz": {"marginSummary": {"accountValue": "100"}, "withdrawable": "100", "assetPositions": []}},
        # LIVE ratchet state — only SOL has crossed Tier 1. ETH is absent BY DESIGN.
        # The MCP's real envelope and row shape (see `_ratchet_row`).
        f"ratchet_stop_list::{KODIAK_WALLET.lower()}": _ratchet_envelope(
            [_ratchet_row("SOL", 0, hw=36.5, tiers=((8, 50),))], KODIAK_WALLET),
    }
    res = run_engine(mcp_fixture=fixture)
    pos = {p["asset"]: p for p in by_wallet(res, KODIAK_WALLET)["positions"]}

    # SOL — armed at the live tier, with the locked % pulled from the descriptor's ladder
    sol = pos["SOL"]["dsl"]
    assert sol["armed"] is True
    assert sol["tier_index"] == 0 and sol["tier"] == 1     # 0-based index, 1-based "Tier N"
    assert sol["high_water_roe"] == 36.5
    assert sol["status"] == "ACTIVE"
    assert sol["locked"] == 50          # lock_hw_pct at tier 0

    # ETH — NO ratchet record, but NEVER unprotected: armed False + the arm-at framing, and the note
    # must read as PROTECTED, not as a gap.
    eth = pos["ETH"]["dsl"]
    assert eth["armed"] is False
    assert eth["hard_stop_roe_pct"] == -14      # phase1 floor still protecting from entry
    assert eth["arm_at_roe_pct"] == 8           # ratchet arms at Tier 1 (+8%)
    assert eth["roe"] == 6.0                    # this position is at +6% — below the arm point
    assert "protected from entry" in eth["note"]
    low = eth["note"].lower()
    assert "no dsl" not in low and "unprotected" not in low and "no monitoring" not in low


def test_live_position_dsl_fails_open_when_ratchet_call_absent():
    """If the ratchet_stop_list call returns nothing at all (no fixture entry → None), that is not a
    record list: an open position STILL gets a config-based dsl object (armed False + arm-at framing)
    that stands alone — never left looking unprotected — and meta.warnings says the read was not usable."""
    fixture = {
        "user_get_me": {"wallets": [
            {"walletType": "embedded", "walletAddress": "0xembed00000000000000000000000000000000ed"}]},
        "account_get_portfolio": {"portfolio": {
            "total_balance_usd": 500, "total_withdrawable": 100,
            "total_in_hyperliquid": 0, "token_balances": []}},
        "strategy_list": {"strategies": [
            {"tradingStrategyName": "kodiak", "id": "strat-kodiak-1",
             "strategyWalletAddress": KODIAK_WALLET, "status": "ACTIVE"}]},
        f"strategy_get_clearinghouse_state::{KODIAK_WALLET.lower()}": {
            "main": {"marginSummary": {"accountValue": "500"}, "withdrawable": "100", "assetPositions": [
                {"position": {"coin": "SOL", "szi": 3.0, "positionValue": 600, "marginUsed": 120,
                              "entryPx": 150, "unrealizedPnl": 40, "returnOnEquity": 0.33,
                              "leverage": {"value": 5}, "liquidationPx": 90}}]},
            "xyz": {"marginSummary": {"accountValue": "100"}, "withdrawable": "100", "assetPositions": []}},
        # NOTE: no ratchet_stop_list::<wallet> fixture — the list call yields no records at all.
    }
    res = run_engine(mcp_fixture=fixture)
    sol = by_wallet(res, KODIAK_WALLET)["positions"][0]["dsl"]
    assert sol["armed"] is False
    assert sol["hard_stop_roe_pct"] == -14
    assert sol["arm_at_roe_pct"] == 8
    assert "protected from entry" in sol["note"]
    assert any("ratchet_stop_list" in w and "unrecognised shape" in w for w in res["meta"]["warnings"])


# ── sub-Tier-1 ratchet records (1.36.0) ───────────────────────────────────────────────────────────────
# A strategy with `phase1.enabled: false` starts in phase 2, so the runtime hands the position to the
# backend at open: `ratchet_stop_list` returns a record FROM OPEN with currentTierIndex -1, a null floor
# and no SL order of its own (a live xyz:CL short, 22 Oct). The runtime's max-loss stop still rests
# on the venue. Such a record is sub-Tier-1 — never "armed", never "unprotected" for a runtime ladder.
#
# Rows below are the REAL `ratchet_stop_list` shape (Box A, 2026-10-23): a `{positions, count, query}`
# envelope; `currentTierIndex` a 0-based int, -1 before the first tier, never null (the column is
# NOT NULL DEFAULT -1); `highWaterRoe` a float from 0.0; `dslConfig.tiered.tiers[] = {triggerRoe,
# lockRoe}`; crypto rows `dex: ""`; HIP-3 rows `asset: "xyz:SYM", dex: "xyz"`; newest first.
RAW_WALLET = "0xRAW0000000000000000000000000000000000raw"
REAL_TIERS = ((10, 0), (14, 40), (24, 62), (40, 80))      # tiers[0].triggerRoe 10 ≠ kodiak's +8 ladder


def _ratchet_row(asset, tier, dex="", hw=0.0, tiers=REAL_TIERS, status="ACTIVE"):
    engaged = tier >= 0
    return {
        "id": f"dsl-{asset}-{tier}", "strategyId": "strat-1", "asset": asset,
        "strategyWalletAddress": "0xwallet", "dex": dex, "direction": "LONG", "entryPrice": 100,
        "size": 1.0, "leverage": 5, "status": status, "currentTierIndex": tier,
        "tierFloorPrice": 101.5 if engaged else None, "highWaterPrice": 107.0 if engaged else None,
        "highWaterRoe": hw, "currentBreachCount": 0,
        "activeSLOrderId": "521763973955" if engaged else None,
        "dslConfig": {"tiered": {"tiers": [{"triggerRoe": t, "lockRoe": lk} for t, lk in tiers]}},
        "lastEvaluatedAt": "2026-10-23T12:00:00Z", "lastPrice": 104.0, "lastPriceSource": "price-feed",
        "createdAt": "2026-10-23T00:04:59Z", "updatedAt": "2026-10-23T12:42:18Z"}


def _ratchet_envelope(rows, wallet):
    return {"success": True,
            "data": {"positions": rows, "count": len(rows),
                     "query": {"filter": {"strategyId": "strat-1", "strategyWalletAddress": wallet},
                               "status": "ACTIVE", "limit": 500}},
            "meta": {"tool": "ratchet_stop_list", "action_type": "read"}}


def _one_strategy_fixture(wallet, positions, ratchet_rows=None, strat_extra=None, ratchet_resp=None):
    """ONE strategy on `wallet` holding `positions` ({coin, dex, szi, roe}); `ratchet_rows` go into the
    MCP's real `ratchet_stop_list` envelope; `ratchet_resp` replaces the whole response; neither = no
    entry at all (the fixture client answers None)."""
    by_dex = {"main": [], "xyz": []}
    for p in positions:
        by_dex[p.get("dex", "main")].append({"position": {
            "coin": p["coin"], "szi": p["szi"], "positionValue": 500, "marginUsed": 100, "entryPx": 100,
            "unrealizedPnl": 1, "returnOnEquity": p["roe"], "leverage": {"value": 5}, "liquidationPx": 50}})
    strat = {"id": "strat-1", "strategyWalletAddress": wallet, "status": "ACTIVE"}
    strat.update(strat_extra or {})
    fixture = {
        "user_get_me": {"wallets": [
            {"walletType": "embedded", "walletAddress": "0xembed00000000000000000000000000000000ed"}]},
        "account_get_portfolio": {"portfolio": {"total_balance_usd": 500, "total_withdrawable": 100,
                                                "total_in_hyperliquid": 0, "token_balances": []}},
        "strategy_list": {"strategies": [strat]},
        f"strategy_get_clearinghouse_state::{wallet.lower()}": {
            dex: {"marginSummary": {"accountValue": "500"}, "withdrawable": "100", "assetPositions": rows}
            for dex, rows in by_dex.items()},
    }
    if ratchet_resp is not None:
        fixture[f"ratchet_stop_list::{wallet.lower()}"] = ratchet_resp
    elif ratchet_rows is not None:
        fixture[f"ratchet_stop_list::{wallet.lower()}"] = _ratchet_envelope(ratchet_rows, wallet)
    return fixture


def _kodiak(positions, ratchet_rows=None, ratchet_resp=None):
    return _one_strategy_fixture(KODIAK_WALLET, positions, ratchet_rows,
                                 {"tradingStrategyName": "kodiak",
                                  "strategyMetadata": {"skillName": "kodiak", "skillVersion": "1.0.0"}},
                                 ratchet_resp)


def _raw(positions, ratchet_rows=None, ratchet_resp=None):
    return _one_strategy_fixture(RAW_WALLET, positions, ratchet_rows, {"strategyName": "my eth long"},
                                 ratchet_resp)


def _kodiak_with_descriptor(descriptor):
    """The runtimes fixture with kodiak-main's descriptor replaced (None = registered, did not render)."""
    payload = _runtimes_payload()
    payload["runtimes"][0]["descriptor"] = descriptor
    return _write_runtimes(payload)


def _kodiak_dsl(positions, ratchet_rows=None, descriptor="keep", ratchet_resp=None):
    rt = RUNTIMES_FIXTURE if descriptor == "keep" else _kodiak_with_descriptor(descriptor)
    res = run_engine(runtimes_fixture=rt, mcp_fixture=_kodiak(positions, ratchet_rows, ratchet_resp))
    return res, {p["asset"]: p["dsl"] for p in by_wallet(res, KODIAK_WALLET)["positions"]}


def _assert_never_protected(dsl):
    low = dsl["note"].lower()
    assert "protected" not in low, dsl["note"]
    assert dsl["hard_stop_roe_pct"] is None


def test_tier_minus_one_record_on_a_runtime_ladder_is_sub_tier1_and_protected():
    """(a) That live shape on a runtime strategy: a -1 / null-floor / no-SL-order record on the real HIP-3
    row (`asset: "xyz:CL", dex: "xyz"`, the book's coin). Not armed, framed as protected from entry, and
    "arms at" is the RECORD's tiers[0].triggerRoe (+10), what the backend will do — not the profile's +8."""
    _, pos = _kodiak_dsl([{"coin": "xyz:CL", "dex": "xyz", "szi": -2.0, "roe": -0.03}],
                         [_ratchet_row("xyz:CL", -1, dex="xyz")])
    dsl = pos["xyz:CL"]
    assert dsl["armed"] is False
    assert dsl["ratchet_record"] is True and dsl["tier_index"] == -1
    assert "locked" not in dsl and "tier" not in dsl
    assert dsl["hard_stop_roe_pct"] == -14 and dsl["arm_at_roe_pct"] == 10
    assert "protected from entry" in dsl["note"] and "Tier 1 (+10%)" in dsl["note"]
    low = dsl["note"].lower()
    assert "unprotected" not in low and "no dsl" not in low and "no downside stop" not in low


def test_no_record_on_a_runtime_ladder_keeps_the_profile_arm_point():
    """Without a record the profile ladder's arm point (+8) stands."""
    _, pos = _kodiak_dsl([{"coin": "SOL", "szi": 1.0, "roe": 0.02}], [])
    assert pos["SOL"]["arm_at_roe_pct"] == 8 and "Tier 1 (+8%)" in pos["SOL"]["note"]


def test_hip3_row_matches_only_its_own_coin():
    """Records match on their `asset` as is. The real xyz row (`xyz:CL`) arms xyz:CL and never a main-dex
    `CL`; a bare-asset row with a HIP-3 dex (never seen in real data) is skipped, so it cannot match a
    main-dex coin of the same name either."""
    rows = [_ratchet_row("xyz:CL", 1, dex="xyz", hw=17.2),
            _ratchet_row("CL", 2, dex="xyz", hw=30.0)]
    _, pos = _kodiak_dsl([{"coin": "xyz:CL", "dex": "xyz", "szi": -2.0, "roe": 0.15},
                          {"coin": "CL", "szi": 1.0, "roe": 0.01}], rows)
    assert pos["xyz:CL"]["armed"] is True and pos["xyz:CL"]["tier"] == 2
    assert pos["CL"]["armed"] is False and "ratchet_record" not in pos["CL"]


def test_tier_minus_one_record_on_a_raw_position_says_no_downside_stop():
    """(b) A raw position (no runtime, no ladder: `protected: false`) with a -1 record. `ratchet_stop_add`
    does not persist a max-loss floor, so the ratchet gives NO downside stop until Tier 1: armed false,
    downside_stop false, and the note says so — never "protected"."""
    res = run_engine(mcp_fixture=_raw([{"coin": "ETH", "szi": 0.5, "roe": 0.02}], [_ratchet_row("ETH", -1)]))
    row = by_wallet(res, RAW_WALLET)
    assert row["protected"] is False and row["profile"] is None
    dsl = row["positions"][0]["dsl"]
    assert dsl == {
        "armed": False, "hard_stop_roe_pct": None, "arm_at_roe_pct": 10, "roe": 2.0, "downside_stop": False,
        "note": ("ratchet registered, not yet armed: no downside stop from the ratchet until Tier 1 (+10%); "
                 "resting stop orders are not read here — read strategy_get_open_orders before saying it "
                 "has no stop"),
        "ratchet_record": True, "tier_index": -1, "status": "ACTIVE"}


def test_engaged_tier_is_one_based_with_locked_from_the_record():
    """(c) currentTierIndex is 0-based: index 2 is Tier 3 (`tier`), with `tier_index` kept. `locked` is the
    RECORD's lockRoe at that tier (what the backend enforces, e.g. after a `ratchet_stop_edit`), not the
    profile ladder's — kodiak's profile says 50 at tier 0, this record says 0."""
    _, pos = _kodiak_dsl([{"coin": "BTC", "szi": 0.1, "roe": 0.3}, {"coin": "SOL", "szi": 3.0, "roe": 0.2}],
                         [_ratchet_row("BTC", 2, hw=35.456002), _ratchet_row("SOL", 0, hw=10.4)])
    assert pos["BTC"] == {"armed": True, "tier": 3, "tier_index": 2, "high_water_roe": 35.456002,
                          "status": "ACTIVE", "locked": 62}
    assert pos["SOL"]["tier"] == 1 and pos["SOL"]["locked"] == 0


def test_armed_raw_position_reads_locked_from_its_record():
    """An armed position with NO runtime ladder (raw / `ratchet_stop_add`) used to read `locked: null`;
    the record carries its own ladder."""
    res = run_engine(mcp_fixture=_raw([{"coin": "ETH", "szi": 0.5, "roe": 0.2}], [_ratchet_row("ETH", 1, hw=15.0)]))
    dsl = by_wallet(res, RAW_WALLET)["positions"][0]["dsl"]
    assert dsl == {"armed": True, "tier": 2, "tier_index": 1, "high_water_roe": 15.0, "status": "ACTIVE",
                   "locked": 40}


def test_locked_falls_back_to_the_profile_ladder():
    """A record without its own ladder falls back to the profile's lock_hw_pct at that tier."""
    row = _ratchet_row("SOL", 0, hw=9.0)
    del row["dslConfig"]
    _, pos = _kodiak_dsl([{"coin": "SOL", "szi": 3.0, "roe": 0.2}], [row])
    assert pos["SOL"]["locked"] == 50


def test_record_with_missing_or_non_numeric_tier_is_unarmed():
    """(d) Defensive: the real column is NOT NULL DEFAULT -1, but a record with no `currentTierIndex` (or a
    null / non-numeric one) is still not evidence of an engaged tier: sub-Tier-1, never armed."""
    rows = []
    for coin, tier in (("SOL", "drop"), ("ETH", None), ("BTC", "n/a")):
        r = _ratchet_row(coin, -1)
        if tier == "drop":
            del r["currentTierIndex"]
        else:
            r["currentTierIndex"] = tier
        rows.append(r)
    rows.append(_ratchet_row("HYPE", 0))                    # control: the rows were read
    _, pos = _kodiak_dsl([{"coin": c, "szi": 1.0, "roe": 0.01} for c in ("SOL", "ETH", "BTC", "HYPE")], rows)
    assert pos["HYPE"]["armed"] is True
    for coin in ("SOL", "ETH", "BTC"):
        assert pos[coin]["armed"] is False, coin
        assert pos[coin]["ratchet_record"] is True, coin
        assert "protected from entry" in pos[coin]["note"], coin


def test_raw_position_without_a_record_is_no_ratchet_never_protected():
    """No record and no runtime ladder on a raw position: "no ratchet", never "protected by the strategy's
    DSL exit" (that framing is for a runtime the engine read). Resting stops are not read here."""
    res = run_engine(mcp_fixture=_raw([{"coin": "ETH", "szi": 0.5, "roe": 0.02}], []))
    dsl = by_wallet(res, RAW_WALLET)["positions"][0]["dsl"]
    assert dsl["armed"] is False and dsl["downside_stop"] is None
    assert dsl["note"].startswith("no ratchet: no runtime DSL exit")
    _assert_never_protected(dsl)


def test_mirror_position_without_a_record_is_framed_as_a_copy_trade():
    """A copy-trade has no DSL by design: its position's dsl note names the trader's exits + its own SL/TP,
    never "protected by the strategy's DSL exit"."""
    res = run_engine(mcp_fixture=_one_strategy_fixture(
        RAW_WALLET, [{"coin": "BTC", "szi": -0.1, "roe": 0.01}], [],
        {"strategyType": "MIRROR", "shortTraderAddress": "0x35d1...acb1"}))
    dsl = by_wallet(res, RAW_WALLET)["positions"][0]["dsl"]
    assert dsl["armed"] is False
    assert dsl["note"].startswith("copy-trade: no DSL by design")
    assert "DSL exit from entry" not in dsl["note"]


def test_mirror_tier_minus_one_note_comes_from_the_same_builder():
    """A copy-trade's -1 record: the same copy-trade body as no record, prefixed "ratchet registered"."""
    res = run_engine(mcp_fixture=_one_strategy_fixture(
        RAW_WALLET, [{"coin": "BTC", "szi": -0.1, "roe": 0.01}], [_ratchet_row("BTC", -1)],
        {"strategyType": "MIRROR", "shortTraderAddress": "0x35d1...acb1"}))
    dsl = by_wallet(res, RAW_WALLET)["positions"][0]["dsl"]
    assert dsl["note"].startswith("ratchet registered, not yet armed (Tier 1 (+10%)); copy-trade: no DSL by design")
    assert dsl["downside_stop"] is None and dsl["ratchet_record"] is True


# ── a DSL exit the engine does not enforce (runtime-descriptor.ts `hasExit` docs) ─────────────────────
def test_dsl_exit_with_no_preset_is_not_protected_from_entry():
    """`exit: {engine: dsl}` with no `dsl_preset` = hasExit true, dsl null: the engine runs no ladder, so
    the strategy has no hard stop and no trailing floor. Never "protected by the strategy's DSL exit"."""
    desc = {"name": "kodiak-main", "group": "kodiak", "description": "SOL alpha hunter",
            "hasExit": True, "dslPreset": None, "dsl": None}
    res, pos = _kodiak_dsl([{"coin": "SOL", "szi": 1.0, "roe": 0.02}], [], descriptor=desc)
    assert by_wallet(res, KODIAK_WALLET)["protected"] is True       # config posture unchanged
    dsl = pos["SOL"]
    assert dsl["downside_stop"] is False and dsl["arm_at_roe_pct"] is None
    assert dsl["note"].startswith("its exit is `engine: dsl` with no dsl_preset, so the runtime enforces "
                                  "no hard stop and no trailing floor")
    _assert_never_protected(dsl)


def test_dsl_preset_the_engine_could_not_install_is_not_protected():
    """A preset the descriptor did not render — a string preset (`{preset_name, note}`) or an inline one
    the engine's parser refused (`dsl: null` with a `dslPreset`) — installs no ladder. With a -1 record
    the note keeps the record's arm point."""
    for dsl_field, preset in (({"preset_name": "conviction", "note": "string preset — unsupported by this "
                                "runtime; no ladder installed"}, "conviction"), (None, True)):
        desc = {"name": "kodiak-main", "group": "kodiak", "description": "SOL alpha hunter",
                "hasExit": True, "dslPreset": preset, "dsl": dsl_field}
        _, pos = _kodiak_dsl([{"coin": "SOL", "szi": 1.0, "roe": 0.02}], [_ratchet_row("SOL", -1)],
                             descriptor=desc)
        dsl = pos["SOL"]
        assert dsl["downside_stop"] is False and dsl["arm_at_roe_pct"] == 10, preset
        assert dsl["note"].startswith("ratchet registered, not yet armed (Tier 1 (+10%)); the engine could "
                                      "not install its dsl_preset"), preset
        _assert_never_protected(dsl)


def test_registered_runtime_whose_descriptor_did_not_render_is_unverified():
    """A registered, running runtime with `descriptor: null` has `protected: false` (no exit READ), but it
    is not a raw position: never "no runtime DSL exit", never `downside_stop: false`."""
    res, pos = _kodiak_dsl([{"coin": "SOL", "szi": 1.0, "roe": 0.02}, {"coin": "ETH", "szi": 1.0, "roe": 0.02}],
                           [_ratchet_row("ETH", -1)], descriptor=None)
    row = by_wallet(res, KODIAK_WALLET)
    assert row["runtime_registered"] is True and row["protected"] is False
    for coin in ("SOL", "ETH"):
        dsl = pos[coin]
        assert dsl["downside_stop"] is None, coin
        assert "the runtime is registered but its runtime.yaml did not render" in dsl["note"], coin
        assert "no runtime DSL exit" not in dsl["note"] and "no downside stop" not in dsl["note"], coin
        _assert_never_protected(dsl)


# ── the ratchet read failing, or answering a shape we don't know ──────────────────────────────────────
class _RaisingRatchet(portfolio._FixtureClient):
    def mcp_call(self, tool, timeout=12, **kw):
        if tool == "ratchet_stop_list":
            raise RuntimeError("SERR031 auth")
        return super().mcp_call(tool, timeout=timeout, **kw)


def _run_raising(fixture):
    saved = os.environ.get("SENPI_RUNTIMES_FIXTURE")
    os.environ["SENPI_RUNTIMES_FIXTURE"] = RUNTIMES_FIXTURE
    try:
        return portfolio.run(_RaisingRatchet(fixture), want_market=False)
    finally:
        if saved is None:
            os.environ.pop("SENPI_RUNTIMES_FIXTURE", None)
        else:
            os.environ["SENPI_RUNTIMES_FIXTURE"] = saved


def test_ratchet_call_raising_still_fails_open_with_config_framing():
    """The ratchet read RAISING keeps the fail-open contract: config-based framing for every position plus
    a `meta.warnings` entry."""
    res = _run_raising(_kodiak([{"coin": "SOL", "szi": 3.0, "roe": 0.2}]))
    dsl = by_wallet(res, KODIAK_WALLET)["positions"][0]["dsl"]
    assert dsl["armed"] is False and "protected from entry" in dsl["note"]
    assert any("ratchet_stop_list" in w and "DSL tier from config only" in w for w in res["meta"]["warnings"])


def test_ratchet_call_raising_never_makes_a_raw_or_mirror_position_protected():
    """The failed read used to drop the strategy row, so raw and copy-trade positions read "protected by
    the strategy's DSL exit from entry" on a transient MCP error."""
    res = _run_raising(_raw([{"coin": "ETH", "szi": 0.5, "roe": 0.02}]))
    dsl = by_wallet(res, RAW_WALLET)["positions"][0]["dsl"]
    assert dsl["downside_stop"] is None
    assert dsl["note"].startswith("ratchet read failed, so whether a ratchet is registered is unknown")
    _assert_never_protected(dsl)
    res = _run_raising(_one_strategy_fixture(RAW_WALLET, [{"coin": "BTC", "szi": -0.1, "roe": 0.01}], None,
                                             {"strategyType": "MIRROR", "shortTraderAddress": "0x35d1...acb1"}))
    dsl = by_wallet(res, RAW_WALLET)["positions"][0]["dsl"]
    assert dsl["note"].startswith("copy-trade: no DSL by design")
    _assert_never_protected(dsl)


def test_unrecognised_ratchet_shape_fails_open_with_a_warning():
    """A response that parses but carries none of the known row keys, a `success: false`, or the raw text
    `_unwrap` hands back, is NOT "no records": it takes the fail-open path and says so in meta.warnings."""
    for resp in ({"success": True, "data": {"dslPositions": [_ratchet_row("ETH", 1)]}},
                 {"success": False, "error": {"code": "SERR031"}},
                 "upstream error: 502 Bad Gateway"):
        res = run_engine(mcp_fixture=_raw([{"coin": "ETH", "szi": 0.5, "roe": 0.02}], ratchet_resp=resp))
        dsl = by_wallet(res, RAW_WALLET)["positions"][0]["dsl"]
        assert dsl["note"].startswith("ratchet read failed"), resp
        assert any("ratchet_stop_list" in w and "unrecognised shape" in w
                   for w in res["meta"].get("warnings", [])), resp


def test_embedded_idle_reads_nested_total_in_hyperliquid():
    """Regression (the invisible-$10k bug): account_get_portfolio nests balances under a `portfolio`
    key and the idle-HL field is `total_in_hyperliquid` — NOT `total_usdc_in_hyperliquid`. The old code
    missed both, so embedded idle always read $0 and a large infusion was invisible. This fixture
    (nested + correct field, $10,446 idle, no strategies) must surface as idle-in-embedded; it reads $0
    under the pre-fix code."""
    fixture = {
        "user_get_me": {"wallets": [
            {"walletType": "embedded", "walletAddress": "0xembed00000000000000000000000000000000ed"}]},
        "account_get_portfolio": {"portfolio": {
            "total_balance_usd": 10446.0, "total_allocated_in_strategy": 0, "total_withdrawable": 0,
            "total_in_hyperliquid": 10446.0, "total_spot_usd_in_hyperliquid": 0, "token_balances": []}},
        "strategy_list": {"strategies": []},
    }
    res = portfolio.run(portfolio._FixtureClient(fixture), want_market=False)
    assert res["embedded_wallet"]["idle_hl_usdc"] == 10446.0
    assert res["totals"]["idle_in_embedded"] == 10446.0


def _withdrawable_fixture(funding_wallet_withdrawable):
    portfolio_payload = {
        "total_balance_usd": 150.0, "total_allocated_in_strategy": 0, "total_withdrawable": 0.000001,
        "total_in_hyperliquid": 120.0, "total_spot_usd_in_hyperliquid": 0,
        "token_balances": [{"tokenSymbol": "USDC", "balanceInUSD": 30.0, "chainId": 8453}]}
    if funding_wallet_withdrawable is not ...:
        portfolio_payload["funding_wallet_withdrawable"] = funding_wallet_withdrawable
    return {
        "user_get_me": {"wallets": [
            {"walletType": "embedded", "walletAddress": "0xembed00000000000000000000000000000000ed"}]},
        "account_get_portfolio": {"portfolio": portfolio_payload},
        "strategy_list": {"strategies": []},
    }


def test_main_wallet_withdrawable_is_hyperliquid_withdrawable_not_account_value_or_evm():
    """With margin in an open position, the main wallet's perps account value ($120) is more than
    Hyperliquid lets it withdraw ($80), and EVM USDC ($30) is not on Hyperliquid at all. What the user
    can withdraw is the portfolio's funding_wallet_withdrawable, named on its own in the book line."""
    res = portfolio.run(portfolio._FixtureClient(_withdrawable_fixture(80.0)), want_market=False)
    emb = res["embedded_wallet"]
    assert emb["hl_withdrawable"] == 80.0
    assert emb["idle_hl_usdc"] == 120.0
    assert res["totals"]["idle_in_embedded"] == 150.0
    assert "$80.00 withdrawable from Hyperliquid" in res["book"]["totals"]["line"]


def test_main_wallet_withdrawable_unknown_is_none_never_account_value():
    """An MCP without the field, or a failed read of it (null), leaves the withdrawable unknown: None,
    never $0 and never the account value, and the book line names no withdrawable figure."""
    for missing in (..., None):
        res = portfolio.run(portfolio._FixtureClient(_withdrawable_fixture(missing)), want_market=False)
        assert res["embedded_wallet"]["hl_withdrawable"] is None
        assert "withdrawable from Hyperliquid" not in res["book"]["totals"]["line"]


def test_embedded_evm_usdc_reads_balanceInUSD():
    """Regression (the always-empty evm_usdc bug): live GetPortfolioV3 token_balances carry the USD
    amount as `balanceInUSD` (with `tokenSymbol`/`formattedBalance`), none of which were in the old
    field-name fallback chain — so every EVM token read $0 and evm_usdc was always []. This fixture
    (the exact live shape, USDC on Base) must surface as embedded EVM idle."""
    fixture = {
        "user_get_me": {"wallets": [
            {"walletType": "embedded", "walletAddress": "0xembed00000000000000000000000000000000ed"}]},
        "account_get_portfolio": {"portfolio": {
            "total_balance_usd": 7.98, "total_allocated_in_strategy": 0, "total_withdrawable": 0,
            "total_in_hyperliquid": 0, "total_spot_usd_in_hyperliquid": 0,
            "token_balances": [{
                "tokenSymbol": "USDC",
                "tokenAddress": "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913",
                "formattedBalance": "7.984101",
                "balanceInUSD": 7.983940679251919,
                "chainId": 8453}]}},
        "strategy_list": {"strategies": []},
    }
    res = portfolio.run(portfolio._FixtureClient(fixture), want_market=False)
    assert res["embedded_wallet"]["evm_usdc"] == [{"chain": "EVM", "usd": 7.98}]
    assert res["totals"]["idle_in_embedded"] == 7.98


def test_embedded_evm_usdc_falls_back_to_formattedBalance_times_price():
    """When `balanceInUSD` is absent the amount comes from formattedBalance x tokenPriceInUSD."""
    fixture = {
        "user_get_me": {"wallets": [
            {"walletType": "embedded", "walletAddress": "0xembed00000000000000000000000000000000ed"}]},
        "account_get_portfolio": {"portfolio": {
            "total_balance_usd": 5.0, "total_allocated_in_strategy": 0, "total_withdrawable": 0,
            "total_in_hyperliquid": 0, "total_spot_usd_in_hyperliquid": 0,
            "token_balances": [{
                "tokenSymbol": "USDC",
                "formattedBalance": "5.0",
                "tokenPriceInUSD": 0.9998,
                "chainId": 42161}]}},
        "strategy_list": {"strategies": []},
    }
    res = portfolio.run(portfolio._FixtureClient(fixture), want_market=False)
    assert res["embedded_wallet"]["evm_usdc"] == [{"chain": "EVM", "usd": 5.0}]
    assert res["totals"]["idle_in_embedded"] == 5.0


def test_embedded_evm_usdc_survives_a_present_and_zero_price():
    """Regression (PR #481 review): `_f` returns the first PRESENT numeric key, so `tokenPriceInUSD: 0`
    yielded price 0.0 and raw × 0 == 0 made the balance invisible again — the exact failure the
    balanceInUSD fix closed. Zero-as-missing is a known shape on this API (#537 coerces the same `0`
    sentinels to None); a present-and-zero price must fall back to 1.0, never multiply the balance away."""
    fixture = {
        "user_get_me": {"wallets": [
            {"walletType": "embedded", "walletAddress": "0xembed00000000000000000000000000000000ed"}]},
        "account_get_portfolio": {"portfolio": {
            "total_balance_usd": 93.95, "total_allocated_in_strategy": 0, "total_withdrawable": 0,
            "total_in_hyperliquid": 0, "total_spot_usd_in_hyperliquid": 0,
            "token_balances": [{
                "tokenSymbol": "USDC",
                "formattedBalance": "93.95",
                "tokenPriceInUSD": 0,
                "chainId": 8453}]}},
        "strategy_list": {"strategies": []},
    }
    res = portfolio.run(portfolio._FixtureClient(fixture), want_market=False)
    assert res["embedded_wallet"]["evm_usdc"] == [{"chain": "EVM", "usd": 93.95}]
    assert res["totals"]["idle_in_embedded"] == 93.95


def test_embedded_idle_counts_the_hl_spot_bucket():
    """Regression (PR #481 review, follow-up 1): `spot_usd` was read and never added, so idle_total
    omitted the HL spot USDC bucket — the funding waterfall is perps + spot + EVM. On the review's live
    payload that under-reported embedded idle by $1.81, quietly enough to hide under the reconciliation
    tolerance. All three legs must sum: 135.21 (perps) + 1.81 (spot) + 93.95 (EVM) = 230.97."""
    fixture = {
        "user_get_me": {"wallets": [
            {"walletType": "embedded", "walletAddress": "0xembed00000000000000000000000000000000ed"}]},
        "account_get_portfolio": {"portfolio": {
            "total_balance_usd": 230.97, "total_allocated_in_strategy": 0, "total_withdrawable": 0,
            "total_in_hyperliquid": 135.21, "total_spot_usd_in_hyperliquid": 1.81,
            "token_balances": [{
                "tokenSymbol": "USDC",
                "formattedBalance": "93.953021",
                "balanceInUSD": 93.9511,
                "chainId": 8453}]}},
        "strategy_list": {"strategies": []},
    }
    res = portfolio.run(portfolio._FixtureClient(fixture), want_market=False)
    e = res["embedded_wallet"]
    assert e["spot_usd"] == 1.81
    assert e["idle_total"] == 230.97                       # perps + SPOT + EVM — spot no longer dropped
    assert res["totals"]["idle_in_embedded"] == 230.97
    assert res["totals"]["reconciles"] is True


def test_canonical_fixture_token_balances_use_the_live_shape():
    """Regression (PR #481 review, follow-up 2): the shared fixture carried `{symbol, chain, usdValue}` —
    a token_balances shape GetPortfolioV3 does not return — so the suite proved the parser reads the
    fixture, not the API, and the always-empty evm_usdc bug shipped green. Every entry must carry the
    live field names (`tokenSymbol`/`balanceInUSD`/`chainId`) and none of the invented ones."""
    with open(FIXTURE) as f:
        tbs = json.load(f)["account_get_portfolio"]["portfolio"]["token_balances"]
    assert tbs, "the canonical fixture must exercise the token_balances parser"
    for tb in tbs:
        assert "tokenSymbol" in tb and "balanceInUSD" in tb and "chainId" in tb
        for invented in ("symbol", "chain", "usdValue"):
            assert invented not in tb, f"fixture regressed to the invented `{invented}` field"


def test_reconcile_mismatch_is_a_loud_warning_not_a_silent_flag():
    """Regression (PR #481 review, follow-up 3): `totals.reconciles == false` emitted no meta.warnings
    entry — the ONLY failure mode in the engine that stayed silent — so a reader scanning warnings saw []
    next to a mismatch and SKILL.md's "STOP and re-run on reconciles: false" rule never fired. Both
    totals builders (run()/`positions` and the `money` step) must append the warning, naming the gap."""
    fixture = {
        "user_get_me": {"wallets": [
            {"walletType": "embedded", "walletAddress": "0xembed00000000000000000000000000000000ed"}]},
        # aggregate says $500; the per-wallet legs sum to $100 → gap $400, far past the $2 tolerance
        "account_get_portfolio": {"portfolio": {
            "total_balance_usd": 500.0, "total_allocated_in_strategy": 0, "total_withdrawable": 0,
            "total_in_hyperliquid": 100.0, "total_spot_usd_in_hyperliquid": 0, "token_balances": []}},
        "strategy_list": {"strategies": []},
    }
    res = portfolio.run(portfolio._FixtureClient(fixture), want_market=False)
    assert res["totals"]["reconciles"] is False
    warns = [w for w in res["meta"]["warnings"] if "RECONCILE" in w.upper()]
    assert warns, "a silent reconciliation mismatch is the defect"
    assert "$400.00" in warns[0]                           # the gap is quoted, not just asserted
    # the fast money step computes reconciles through its own builder — it must be just as loud
    m = portfolio.step_money(portfolio._FixtureClient(fixture),
                             want_market=False, state_path=_tmp_state())
    assert m["totals"]["reconciles"] is False
    assert any("RECONCILE" in w.upper() for w in m["meta"]["warnings"])


def test_reconciled_totals_stay_quiet():
    """The other side: reconciles True (or unknowable — no aggregate) appends nothing."""
    res = _result()
    assert res["totals"]["reconciles"] is True
    assert not any("RECONCILE" in w.upper() for w in res["meta"]["warnings"])


# ──────────────────────────────────────────────── streaming STEPS (money · strategies · positions · all)
def _client():
    """A fresh fixture client on the canonical portfolio fixture (each step consumes its own client)."""
    with open(FIXTURE) as f:
        return portfolio._FixtureClient(json.load(f))


def _tmp_state():
    return os.path.join(tempfile.mkdtemp(), "state.json")


def test_step_money_emits_the_three_buckets_offline():
    """STEP `money` — the fast money map: the three buckets + grand_total + reconciles, offline against
    the fixture. Same bucket values run() produces (idle-in-embedded is the $1.51 EVM USDC, NOT the
    $2,461 idle-in-strategies), computed WITHOUT the positions/DSL/closed detail."""
    out = portfolio.step_money(_client(), want_market=True, state_path=_tmp_state())
    t = out["totals"]
    assert set(("grand_total_usd", "idle_in_embedded", "idle_in_strategies",
                "deployed_in_positions", "reconciles")) <= set(t)
    assert t["idle_in_embedded"] == 1.51                  # only the EVM USDC (bucket 1)
    assert t["idle_in_strategies"] > 2000                 # total_withdrawable lives here (bucket 2)
    assert t["deployed_in_positions"] == 639.45           # margin backing open positions (bucket 3)
    assert 3050 <= t["grand_total_usd"] <= 3150
    s = t["idle_in_embedded"] + t["idle_in_strategies"] + t["deployed_in_positions"]
    assert abs(s - t["grand_total_usd"]) <= 2.0           # the buckets reconcile to the total
    # money-lite strategy rows carry the money fields but NOT the heavy detail
    assert len(out["strategies"]) == 3
    row = out["strategies"][0]
    assert "account_value" in row and "idle_withdrawable" in row and "deployed" in row
    assert "positions" not in row and "profile" not in row and "closed" not in row


def test_step_strategies_emits_per_strategy_detail_offline():
    """STEP `strategies` — the per-strategy verdict surface: fully-hydrated strategies[] (positions +
    mandate/DSL + closed) + strategy_groups[]. Self-heals its own fetch when state is absent."""
    out = portfolio.step_strategies(_client(), want_market=False, state_path=_tmp_state())
    assert len(out["strategies"]) == 3
    assert len(out["strategy_groups"]) >= 1
    short = {s["name"]: s for s in out["strategies"]}["cub-short"]
    assert len(short["positions"]) == 3                   # full positions detail present
    assert "closed" in short                              # closed/realized block present
    # each open position carries its live DSL tier object (never left looking unprotected)
    assert all("dsl" in p for p in short["positions"])


def test_step_positions_emits_market_exposure_signals_offline():
    """STEP `positions` — the position-level slice: market enrichment folded onto positions
    (market_24h_pct/vs_market) + exposure + signals. The market fan-out is isolated in this step."""
    out = portfolio.step_positions(_client(), want_market=True, state_path=_tmp_state())
    assert out["exposure"]["net_bias"] == "short"         # every open position is a short
    assert out["exposure"]["gross_long_usd"] == 0
    assert set(("idle_drag_pct", "deployed_pct")) <= set(out["signals"])
    short = {s["name"]: s for s in out["strategies"]}["cub-short"]
    eth = next(p for p in short["positions"] if p["asset"] == "ETH")
    assert eth["market_24h_pct"] < 0 and eth["vs_market"] == "with the move"


def test_every_step_reports_where_the_runtime_read_came_from():
    """`meta.registry_source` is documented as always present, and it is what a reader checks before
    trusting any runtime claim on a row. The `positions` step used to drop it on the state-HIT path (the
    read ran in an earlier step), so its output carried runtime-derived fields with no provenance beside
    them. Pinned on both steps that carry those fields, and pinned to AGREE. (`money` is exempt by
    design: it makes no runtime read and its rows carry no runtime-derived field to qualify.)"""
    saved = os.environ.get("SENPI_RUNTIMES_FIXTURE")
    os.environ["SENPI_RUNTIMES_FIXTURE"] = RUNTIMES_FIXTURE
    try:
        sp = _tmp_state()
        portfolio.step_money(_client(), want_market=False, state_path=sp)
        outs = [portfolio.step_strategies(_client(), want_market=False, state_path=sp),
                portfolio.step_positions(_client(), want_market=False, state_path=sp)]
    finally:
        if saved is None:
            os.environ.pop("SENPI_RUNTIMES_FIXTURE", None)
        else:
            os.environ["SENPI_RUNTIMES_FIXTURE"] = saved
    for key in ("registry_source", "catalog_source", "profile_source", "runtime_read_ok"):
        assert all(key in o["meta"] for o in outs), key
        assert len({json.dumps(o["meta"][key]) for o in outs}) == 1, key
    assert outs[-1]["meta"]["registry_source"] == "runtime-cli"
    assert outs[-1]["meta"]["runtime_read_ok"] is True


def test_step_sequence_reproduces_all_values():
    """money → strategies → positions over ONE shared state reproduces `all`'s values: the money buckets,
    and (after the market-folding positions step) the enriched strategies[], strategy_groups, exposure,
    signals, and full totals all match run()/`all` exactly."""
    allres = portfolio._all_and_persist(_client(), want_market=True, state_path=_tmp_state())
    sp = _tmp_state()
    m = portfolio.step_money(_client(), want_market=True, state_path=sp)
    s = portfolio.step_strategies(_client(), want_market=True, state_path=sp)
    p = portfolio.step_positions(_client(), want_market=True, state_path=sp)
    # money buckets match all
    for k in ("grand_total_usd", "idle_in_embedded", "idle_in_strategies", "deployed_in_positions",
              "reconciles"):
        assert m["totals"][k] == allres["totals"][k]
    # after the positions step (which folds market, then rebuilds groups over the enriched positions,
    # exactly as run() does) the full picture matches all exactly
    assert p["strategies"] == allres["strategies"]
    assert p["strategy_groups"] == allres["strategy_groups"]
    assert p["exposure"] == allres["exposure"]
    assert p["signals"] == allres["signals"]
    assert p["totals"] == allres["totals"]
    # the `strategies` step also produced groups (pre-market) — a valid standalone verdict surface
    assert len(s["strategy_groups"]) == len(allres["strategy_groups"])


def test_all_step_is_byte_identical_to_run():
    """`all` (via _all_and_persist) is BYTE-IDENTICAL to run() — the steps machinery must not perturb the
    one-shot composed output. State is written to a temp path so no real state file is touched."""
    direct = portfolio.run(_client(), want_market=True)
    allres = portfolio._all_and_persist(_client(), want_market=True, state_path=_tmp_state())
    a = json.dumps(direct, ensure_ascii=False, sort_keys=True)
    b = json.dumps(allres, ensure_ascii=False, sort_keys=True)
    assert a == b


def test_steps_self_heal_on_absent_state():
    """Each step works STANDALONE against an ABSENT state file (self-heals its prerequisite fetch). The
    strategies + positions steps recompute the full pull when the state file doesn't exist yet."""
    missing = os.path.join(tempfile.mkdtemp(), "does-not-exist.json")
    assert not os.path.isfile(missing)
    s = portfolio.step_strategies(_client(), want_market=False, state_path=missing)
    assert len(s["strategies"]) == 3                      # recomputed from scratch
    missing2 = os.path.join(tempfile.mkdtemp(), "nope.json")
    p = portfolio.step_positions(_client(), want_market=True, state_path=missing2)
    assert p["exposure"]["net_bias"] == "short"           # self-healed the fetch, then computed exposure


def test_steps_fail_open_on_corrupt_state():
    """A corrupt/garbage state file → each step RECOMPUTES (never crashes). Guards the fail-open contract:
    the money map, the per-strategy detail, and the positions analysis all recover from unparseable state."""
    corrupt = os.path.join(tempfile.mkdtemp(), "state.json")
    with open(corrupt, "w") as f:
        f.write("}{ not json at all ][")
    m = portfolio.step_money(_client(), want_market=True, state_path=corrupt)
    assert 3050 <= m["totals"]["grand_total_usd"] <= 3150   # recovered the money map
    # overwrite corrupt again (money just wrote valid state) and prove strategies/positions also recover
    with open(corrupt, "w") as f:
        f.write("<<<garbage>>>")
    s = portfolio.step_strategies(_client(), want_market=False, state_path=corrupt)
    assert len(s["strategies"]) == 3
    with open(corrupt, "w") as f:
        f.write("null and void")
    p = portfolio.step_positions(_client(), want_market=True, state_path=corrupt)
    assert p["exposure"]["net_bias"] == "short"


def test_closed_but_active_strategy_flagged_empty_not_idle():
    """RECONCILE status vs live wallet: strategy_list can report a just-CLOSED strategy as ACTIVE (status
    lags the close). The engine must flag such a $0 wallet `empty: true` (never count its `total_funded`
    as live/idle capital) — the exact failure where a closed strategy was narrated as holding $3K idle.
    A flat-but-FUNDED strategy (idle margin, no positions) must NOT be flagged empty."""
    WOLF = "0xwolf000000000000000000000000000000000wf"      # CLOSED — drained, reported ACTIVE
    HORNET = "0xhornet00000000000000000000000000000hnt"     # funded + one position
    IDLE = "0xidle000000000000000000000000000000000id"      # funded, flat, waiting (NOT empty)
    fixture = {
        "user_get_me": {"wallets": [{"walletType": "embedded",
                                     "walletAddress": "0xembed00000000000000000000000000000000ed"}]},
        "account_get_portfolio": {"total_balance_usd": 12605, "total_withdrawable": 4620,
                                  "total_usdc_in_hyperliquid": 12605, "token_balances": []},
        "strategy_list": {"strategies": [
            {"tradingStrategyName": "wolf", "strategyWalletAddress": WOLF, "status": "ACTIVE",
             "id": "wolf-1", "totalFunded": 3000, "totalWithdrawn": 3000},
            {"tradingStrategyName": "hornet", "strategyWalletAddress": HORNET, "status": "ACTIVE",
             "id": "hornet-1", "totalFunded": 4000, "totalWithdrawn": 0},
            {"tradingStrategyName": "idlecat", "strategyWalletAddress": IDLE, "status": "ACTIVE",
             "id": "idle-1", "totalFunded": 2000, "totalWithdrawn": 0},
        ]},
        f"strategy_get_clearinghouse_state::{WOLF.lower()}": {   # EMPTY: closed/drained
            "main": {"marginSummary": {"accountValue": "0"}, "withdrawable": "0", "assetPositions": []},
            "xyz":  {"marginSummary": {"accountValue": "0"}, "withdrawable": "0", "assetPositions": []}},
        f"strategy_get_clearinghouse_state::{HORNET.lower()}": {  # $2000 idle + one position
            "main": {"marginSummary": {"accountValue": "2000"}, "withdrawable": "2000", "assetPositions": []},
            "xyz":  {"marginSummary": {"accountValue": "3420"}, "withdrawable": "2000", "assetPositions": [
                {"position": {"coin": "SKHX", "szi": "3.5", "positionValue": "5679", "marginUsed": "1420",
                              "entryPx": "1594.3", "unrealizedPnl": "42.79", "returnOnEquity": "0.03"}}]}},
        f"strategy_get_clearinghouse_state::{IDLE.lower()}": {    # funded, FLAT (idle margin, no positions)
            "main": {"marginSummary": {"accountValue": "2000"}, "withdrawable": "2000", "assetPositions": []},
            "xyz":  {"marginSummary": {"accountValue": "2000"}, "withdrawable": "2000", "assetPositions": []}},
    }
    res = portfolio.run(portfolio._FixtureClient(fixture), want_market=False)
    strat = {s["name"]: s for s in res["strategies"]}
    # wolf: reported ACTIVE but $0 wallet → empty, closed_or_drained (totalWithdrawn ≈ totalFunded)
    assert strat["wolf"]["empty"] is True
    assert strat["wolf"]["empty_reason"] == "closed_or_drained"
    assert strat["wolf"]["account_value"] == 0 and strat["wolf"]["idle_withdrawable"] == 0
    # a funded-but-flat strategy is NOT empty (idle margin still there)
    assert strat["idlecat"]["empty"] is False
    assert strat["hornet"]["empty"] is False
    # meta surfaces the status/clearinghouse mismatch
    assert "wolf" in res["meta"].get("dormant_active", [])
    # the closed strategy contributes $0 — idle_in_strategies is hornet+idlecat only, NOT +$3K wolf
    assert res["totals"]["idle_in_strategies"] == 4000    # 2000 (hornet) + 2000 (idlecat); no phantom 3K


def test_unfunded_empty_strategy_reason():
    """An ACTIVE strategy never funded ($0 wallet, totalFunded 0) → empty with reason 'unfunded' (distinct
    from closed/drained), still excluded from idle."""
    W = "0xunfund000000000000000000000000000000un"
    fixture = {
        "user_get_me": {"wallets": [{"walletType": "embedded",
                                     "walletAddress": "0xembed00000000000000000000000000000000ed"}]},
        "account_get_portfolio": {"total_balance_usd": 100, "total_withdrawable": 0,
                                  "total_usdc_in_hyperliquid": 100, "token_balances": []},
        "strategy_list": {"strategies": [
            {"tradingStrategyName": "newbie", "strategyWalletAddress": W, "status": "ACTIVE",
             "id": "n-1", "totalFunded": 0, "totalWithdrawn": 0}]},
        f"strategy_get_clearinghouse_state::{W.lower()}": {
            "main": {"marginSummary": {"accountValue": "0"}, "withdrawable": "0", "assetPositions": []},
            "xyz":  {"marginSummary": {"accountValue": "0"}, "withdrawable": "0", "assetPositions": []}},
    }
    res = portfolio.run(portfolio._FixtureClient(fixture), want_market=False)
    s = {x["name"]: x for x in res["strategies"]}["newbie"]
    assert s["empty"] is True and s["empty_reason"] == "unfunded"
    assert res["totals"]["idle_in_strategies"] == 0


# ──────────────────────────────────────────────── the strategy's DISPLAY NAME (strategyName, #190)
def test_display_name_prefers_the_strategys_own_name():
    """`strategyName` is the strategy's OWN name; `tradingStrategyName` is the PACKAGE id it was created
    under (`strategy_list` sets it to `strategyMetadata.skillName` verbatim). Prefer the name over the
    package id — strategy-ops already answers this question that way, and the two skills naming the same
    object differently is the divergence."""
    assert portfolio._strategy_name_and_source(
        {"strategyName": "warpath", "tradingStrategyName": "spider"}) == ("warpath", "strategyName")


def test_a_present_but_empty_display_name_falls_through_to_the_package_id():
    """`strategyName` is NULLABLE by mechanism, not by accident: `strategy_create` takes no name at all
    and it is optional on `strategy_create_custom_strategy`. The key is now present on EVERY row, so
    silence at that leg must not answer for the legs behind it. (`""`/`"  "` are unreachable through the
    MCP's create schema — `.trim().min(3).regex(/^\\S+$/)` — this pins the READER, which must not depend
    on that schema holding.)"""
    for empty in (None, "", "   "):
        assert portfolio._strategy_name_and_source(
            {"strategyName": empty, "tradingStrategyName": "spider"}) == ("spider",
                                                                         "tradingStrategyName"), repr(empty)


def test_display_name_falls_back_to_the_placeholder_only_when_every_leg_is_silent():
    assert portfolio._strategy_name_and_source({}) == ("strategy", None)
    assert portfolio._strategy_name_and_source(
        {"strategyName": None, "tradingStrategyName": None, "name": ""}) == ("strategy", None)


def test_a_container_or_flag_in_a_name_field_is_not_a_name():
    """Boundary reader: `_field` hands back whatever the payload held, so a shape drift renders a dict
    as the strategy's name. A container is never a name; a scalar is stringified."""
    assert portfolio._strategy_name_and_source(
        {"strategyName": {"oops": 1}, "tradingStrategyName": "cub"}) == ("cub", "tradingStrategyName")
    assert portfolio._strategy_name_and_source(
        {"strategyName": True, "tradingStrategyName": "cub"}) == ("cub", "tradingStrategyName")
    assert portfolio._strategy_name_and_source({"strategyName": 42}) == ("42", "strategyName")


def test_name_source_separates_a_real_name_from_a_package_id_standing_in():
    """`name` alone cannot tell "this strategy is called cub" from "this strategy is unnamed and cub is
    its package" — and the fallback is the COMMON path (null on 21 of 23 rows in a live sample). The row
    must carry which field answered, or the surface is claiming a name it cannot prove."""
    res = portfolio.run(portfolio._FixtureClient(_multi_instance_fixture()), want_market=False)
    src = {s["name"]: s["name_source"] for s in res["strategies"]}
    assert src["cub-long"] == "strategyName"          # its own name
    assert src["gibbon"] == "tradingStrategyName"     # unnamed — this is the PACKAGE id standing in
    # and the collision the fallback creates is separable: same rendered name, different provenance
    named, unnamed = (portfolio._strategy_name_and_source({"strategyName": "cub"}),
                      portfolio._strategy_name_and_source({"tradingStrategyName": "cub"}))
    assert named[0] == unnamed[0] == "cub" and named[1] != unnamed[1]


def _multi_instance_fixture():
    """Three instances of ONE package as the backend really returns them post-#190: a distinct
    `strategyName` per instance (`deploy.py` creates them as `<id>-<instance>`), the SAME
    `tradingStrategyName` on all three because that field is the package id, and the
    `strategyMetadata.skillName` stamp `deploy.py` writes and `tradingStrategyName` is derived FROM —
    plus a fourth, unnamed strategy from a different package whose `strategyName` is null."""
    wallets = {"cub-long": "0xlong0000000000000000000000000000000long",
               "cub-short": "0xshort000000000000000000000000000000shrt",
               "cub-preipo": "0xpreipo00000000000000000000000000000prei",
               "unnamed": "0xnoname00000000000000000000000000000none"}
    rows = [{"strategyName": n, "tradingStrategyName": "cub",
             "strategyMetadata": {"skillName": "cub", "skillVersion": "1.0.0"},
             "strategyWalletAddress": w, "status": "ACTIVE", "id": f"s-{n}",
             "totalFunded": 100, "totalWithdrawn": 0}
            for n, w in wallets.items() if n != "unnamed"]
    rows.append({"strategyName": None, "tradingStrategyName": "gibbon",
                 "strategyMetadata": {"skillName": "gibbon", "skillVersion": "1.0.0"},
                 "strategyWalletAddress": wallets["unnamed"], "status": "ACTIVE",
                 "id": "s-unnamed", "totalFunded": 100, "totalWithdrawn": 0})
    fixture = {
        "user_get_me": {"wallets": [{"walletType": "embedded",
                                     "walletAddress": "0xembed00000000000000000000000000000000ed"}]},
        "account_get_portfolio": {"total_balance_usd": 400, "total_withdrawable": 400,
                                  "total_usdc_in_hyperliquid": 0, "token_balances": []},
        "strategy_list": {"strategies": rows},
    }
    for w in wallets.values():
        fixture[f"strategy_get_clearinghouse_state::{w.lower()}"] = {
            "main": {"marginSummary": {"accountValue": "100"}, "withdrawable": "100",
                     "assetPositions": []},
            "xyz": {"marginSummary": {"accountValue": "100"}, "withdrawable": "100",
                    "assetPositions": []}}
    return fixture


def test_instances_of_one_package_are_named_apart_not_collapsed():
    """The user-visible consequence: every instance of a multi-wallet strategy carries the SAME package
    id, so naming rows by `tradingStrategyName` renders three sleeves as three rows all called "cub".
    The instance's own name is what tells the long book from the short book — while the ATTRIBUTION, not
    the name, is what still re-unites them into one strategy."""
    res = portfolio.run(portfolio._FixtureClient(_multi_instance_fixture()), want_market=False)
    names = [s["name"] for s in res["strategies"]]
    assert names == ["cub-long", "cub-short", "cub-preipo", "gibbon"]
    # grouping keys off profile.group → skill_name → wallet, NEVER off the name: the three renamed
    # sleeves still land in ONE cub group, and the unnamed strategy in its own.
    groups = {g["label"]: g for g in res["strategy_groups"]}
    assert set(groups) == {"cub", "gibbon"}
    assert {i["name"] for i in groups["cub"]["instances"]} == {"cub-long", "cub-short", "cub-preipo"}


def test_the_money_map_names_strategies_the_same_way():
    """`fetch_strategy_money` re-derives the row skeleton for the fast money step; ONE reader, so the
    money map and the per-strategy detail can never name the same wallet two different things — nor
    disagree about whether that name was proven."""
    out = portfolio.step_money(portfolio._FixtureClient(_multi_instance_fixture()),
                               want_market=False, state_path=_tmp_state())
    assert [s["name"] for s in out["strategies"]] == ["cub-long", "cub-short", "cub-preipo", "gibbon"]
    assert [s["name_source"] for s in out["strategies"]] == (
        ["strategyName"] * 3 + ["tradingStrategyName"])

def _one_live_fixture(wallet, name="cub"):
    """Fixture: embedded wallet + ONE ACTIVE strategy at `wallet` (empty positions, $1000)."""
    return {
        "user_get_me": {"wallets": [
            {"walletType": "embedded", "walletAddress": "0xembed00000000000000000000000000000000ed"}]},
        "account_get_portfolio": {"total_balance_usd": 1000, "total_withdrawable": 1000,
                                  "total_usdc_in_hyperliquid": 0, "token_balances": []},
        "strategy_list": {"strategies": [
            {"tradingStrategyName": name, "skillName": name, "status": "ACTIVE",
             "id": f"{name}-1", "totalFunded": 1000, "strategyWalletAddress": wallet}]},
        f"strategy_get_clearinghouse_state::{wallet.lower()}": {
            "main": {"marginSummary": {"accountValue": "1000"}, "withdrawable": "1000", "assetPositions": []},
            "xyz": {"marginSummary": {"accountValue": "1000"}, "withdrawable": "1000", "assetPositions": []}},
    }


def _ghost_state(ghost_wallet, acct=1950.0):
    """A prior run's persisted state whose strategies_full carries a strategy that has since CLOSED."""
    return {
        "embedded_wallet": {"address": "0xembed00000000000000000000000000000000ed", "idle_total": 0.0},
        "portfolio_totals": {"total_balance_usd": 1000, "total_withdrawable": 1000},
        "strategies_full": [
            {"name": "orangutan", "wallet": ghost_wallet, "strategy_id": "orang-1", "status": "ACTIVE",
             "account_value": acct, "idle_withdrawable": acct - 80, "deployed": 80.0,
             "positions": [{"coin": "SOL", "margin": 80.0}], "empty": False}],
    }


def test_stale_cross_run_state_is_dropped_not_served_as_ghost():
    """The shared state file persists across runs (tempdir). A `strategies_full` cached in a PRIOR run —
    older than STATE_TTL_S — must be discarded, not served: `_load_state` drops it and `strategies`
    self-heals with a fresh fetch. Regression for 'recommend closing an already-closed strategy' (a closed
    strategy served from a stale snapshot as a live ghost)."""
    LIVE = "0xLIVE0000000000000000000000000000000live"
    GHOST = "0xORANG000000000000000000000000000000rng"
    with tempfile.TemporaryDirectory() as td:
        state_path = os.path.join(td, "state.json")
        with open(state_path, "w") as fh:
            json.dump(_ghost_state(GHOST), fh)
        old_mtime = time.time() - (portfolio.STATE_TTL_S + 10)   # a cross-run file, past the TTL
        os.utime(state_path, (old_mtime, old_mtime))
        res = portfolio.step_strategies(portfolio._FixtureClient(_one_live_fixture(LIVE)),
                                        want_market=False, state_path=state_path)
    names = {s["name"] for s in res["strategies"]}
    assert "orangutan" not in names, "closed strategy served from stale cross-run cache (ghost)"
    assert "cub" in names, "live strategy missing after the freshness re-fetch"


def test_step_money_starts_clean_and_wipes_prior_strategies_full():
    """step_money (step 1) starts each turn from a CLEAN state, so a `strategies_full` cached in a prior
    run cannot survive into this turn's `strategies` step — even within the TTL window. This is what makes
    `money` and `strategies` agree by construction (the 9-vs-10 mismatch that started the bug)."""
    LIVE = "0xLIVE0000000000000000000000000000000live"
    GHOST = "0xORANG000000000000000000000000000000rng"
    with tempfile.TemporaryDirectory() as td:
        state_path = os.path.join(td, "state.json")
        with open(state_path, "w") as fh:
            json.dump(_ghost_state(GHOST), fh)          # fresh mtime → within TTL; only step_money's reset drops it
        portfolio.step_money(portfolio._FixtureClient(_one_live_fixture(LIVE)),
                             want_market=False, state_path=state_path)
        with open(state_path) as fh:
            after = json.load(fh)
    assert "strategies_full" not in after, "step_money preserved a prior run's strategies_full into the turn"


def test_within_ttl_cached_state_is_reused():
    """A fresh (within-TTL) state file IS reused — the intra-turn fast path is preserved. The cache carries
    account_value=9999, impossible from the fixture's $1000 clearinghouse; seeing 9999 proves reuse (no
    re-fetch)."""
    W = "0xSAME0000000000000000000000000000000same"
    cached_state = {
        "embedded_wallet": {"address": "0xembed00000000000000000000000000000000ed", "idle_total": 0.0},
        "portfolio_totals": {"total_balance_usd": 1000, "total_withdrawable": 1000},
        "strategies_full": [
            {"name": "cub", "wallet": W, "strategy_id": "cub-1", "status": "ACTIVE",
             "account_value": 9999.0, "idle_withdrawable": 0.0, "deployed": 9999.0, "positions": []}],
    }
    with tempfile.TemporaryDirectory() as td:
        state_path = os.path.join(td, "state.json")
        with open(state_path, "w") as fh:
            json.dump(cached_state, fh)                 # fresh mtime → within TTL → reused
        res = portfolio.step_strategies(portfolio._FixtureClient(_one_live_fixture(W)),
                                        want_market=False, state_path=state_path)
    s = {x["name"]: x for x in res["strategies"]}["cub"]
    assert s["account_value"] == 9999.0, "within-TTL cache was re-fetched (fast path lost)"


if __name__ == "__main__":
    # Direct-script mode bypasses pytest's setup_module/teardown_module hooks entirely, so this run
    # must bracket the same guarantee by hand.
    _empty_path()
    try:
        fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
        for fn in fns:
            fn()
            print(f"  ✓ {fn.__name__}")
        print(f"\n{len(fns)}/{len(fns)} passed")
    finally:
        _restore_path()


# ─────────────────────────────────────────── fleet status: one call, and the risk-gate pause

_CAP_GATE = {"gateId": "max_entries_day", "gateName": "Max Entries/Day", "status": "CLOSED",
             "reason": "Max entries: 4/4 entries today", "evaluationOk": True}


def _paused_record(health="healthy"):
    return {"runtimeName": "kodiak-main", "health": health, "activePositions": 1,
            "components": {"risk": {"component": "risk", "enabled": True, "eligibility": "CLOSED",
                                    "gates": [{"gateId": "daily_loss_halt", "gateName": "Daily Loss Halt",
                                               "status": "OPEN"}, _CAP_GATE]}}}


def _run_with_cli(reply_for):
    """Run the engine against the kodiak fixture with `portfolio._run_cli` replaced by `reply_for(args)`
    — the ONE place a status read leaves the process — and return (result, the argv list of every call)."""
    calls = []
    orig = portfolio._run_cli

    def fake(args, timeout=60):
        calls.append(list(args))
        return reply_for(list(args))
    portfolio._run_cli = fake
    try:
        res = run_engine(status_fixture=None, mcp_fixture=_kodiak_only_fixture())
    finally:
        portfolio._run_cli = orig
    return res, calls


def test_runtime_health_is_one_fleet_status_call_not_one_per_runtime():
    """The `strategies` step used to shell out `status -r <id>` per runtime, sequentially, at a plugin
    start each — the step's cost grew with the runtime count until it blew the exec window. One
    `status --json` now serves every runtime; the per-id form is never called when it answers."""
    fleet = json.dumps(status_doc({"runtimeName": "kodiak-main", "health": "healthy", "activePositions": 0}))
    res, calls = _run_with_cli(lambda a: (0, fleet, "") if a == portfolio.FLEET_STATUS_CMD
                               else (1, "", "unexpected call"))
    assert by_wallet(res, KODIAK_WALLET)["runtime_health"] == "live"
    assert [c for c in calls if "runtimeId" in c[-1]] == [], calls   # never the per-runtime form
    assert sum(1 for c in calls if c == portfolio.FLEET_STATUS_CMD) == 1


def test_health_reads_are_direct_gateway_calls_with_the_raw_answer_shapes():
    """`gateway call` prints the handler's answer: no `ok`, and `-r` folded into `status`, not
    `statuses`. Both must read as the CLI's document did; a null `status` is 'unknown', never live."""
    assert portfolio.FLEET_STATUS_CMD[:3] == ["senpi", "call", "senpi.getHealthStatus"]
    assert portfolio.RUNTIME_LIST_CMD[:3] == ["senpi", "call", "senpi.listRuntimes"]
    extras = {"updater": {"state": "idle"}, "approvals": {}, "deploy": {"capabilities": []}}
    fleet = json.dumps({"statuses": [{"runtimeName": "kodiak-main", "health": "healthy"}], **extras})
    res, _ = _run_with_cli(lambda a: (0, fleet, "") if a == portfolio.FLEET_STATUS_CMD else (1, "", "unexpected"))
    assert by_wallet(res, KODIAK_WALLET)["runtime_health"] == "live"
    one = json.dumps({"status": {"runtimeId": "kodiak-main", "health": "healthy"}, **extras})
    res, _ = _run_with_cli(lambda a: (0, one, "") if "runtimeId" in a[-1] else (1, "", "no fleet form"))
    assert by_wallet(res, KODIAK_WALLET)["runtime_health"] == "live"
    empty = json.dumps({"status": None, **extras})
    res, _ = _run_with_cli(lambda a: (0, empty, "") if "runtimeId" in a[-1] else (1, "", "no fleet form"))
    assert by_wallet(res, KODIAK_WALLET)["runtime_health"] == "unknown"


def test_a_10x_gateway_error_on_stdout_reads_as_a_dead_status_rpc():
    """10.x writes a gateway error as a JSON envelope on stdout with empty stderr."""
    env = json.dumps({"ok": False, "error": {"type": "gateway_request_error",
                                             "message": "unknown method: senpi.getHealthStatus"}})
    res, calls = _run_with_cli(lambda a: (1, env, ""))
    assert by_wallet(res, KODIAK_WALLET)["runtime_health"] == "unknown"
    assert sum(1 for c in calls if c == portfolio.FLEET_STATUS_CMD) == 1, calls


def test_a_failed_fleet_read_falls_back_to_the_per_id_read():
    """The gateway is flaky-empty and older builds may not answer the fleet form at all; a box that
    cannot answer it loses nothing it had — the per-id read still runs for that runtime."""
    per_id = json.dumps(status_doc({"runtimeName": "kodiak-main", "health": "healthy"}))
    res, calls = _run_with_cli(lambda a: (0, per_id, "") if "runtimeId" in a[-1] else (1, "", "no fleet form here"))
    assert by_wallet(res, KODIAK_WALLET)["runtime_health"] == "live"
    assert any("runtimeId" in c[-1] and "kodiak-main" in c[-1] for c in calls)


def test_a_timed_out_fleet_read_is_not_retried_and_skips_the_per_id_reads():
    """A fleet read that ran out of time — our wall clock, or the gateway's own RPC timeout on 5.x
    (stderr) or 10.x (stdout envelope) — means every per-id read would wait the same: none is run."""
    env_10x = json.dumps({"ok": False, "error": {"type": "gateway_transport_error", "kind": "timeout",
                                                 "message": "gateway timeout after 15000ms"}})
    for reply in ((-1, "", "timed out after 30s: openclaw gateway call senpi.getHealthStatus"),
                  (1, "", "Gateway call failed: GatewayTransportError: gateway timeout after 15000ms"),
                  (1, env_10x, "")):
        res, calls = _run_with_cli(lambda a, reply=reply: reply if a == portfolio.FLEET_STATUS_CMD
                                   else (0, json.dumps(status_doc({"runtimeName": "kodiak-main",
                                                                   "health": "healthy"})), ""))
        assert sum(1 for c in calls if c == portfolio.FLEET_STATUS_CMD) == 1, (reply, calls)
        assert [c for c in calls if "runtimeId" in c[-1]] == [], (reply, calls)
        assert by_wallet(res, KODIAK_WALLET)["runtime_health"] != "live", reply


def test_a_runtime_the_fleet_document_does_not_list_is_unknown_never_live():
    fleet = json.dumps(status_doc({"runtimeName": "someone-else", "health": "healthy"}))
    res, _calls = _run_with_cli(lambda a: (0, fleet, ""))
    assert by_wallet(res, KODIAK_WALLET)["runtime_health"] == "unknown"


def test_risk_gate_pause_is_reported_beside_health_never_instead_of_it():
    """A runtime held by its own daily cap is HEALTHY and opens nothing. Reported only as `live`, the
    quiet reads as a dead strategy; reported as broken, the user redeploys over a rule. So it is a
    second field: the gate, its reason verbatim, and when it lets go."""
    res = _run_with_status({"kodiak-main": status_doc(_paused_record())})
    strat = by_wallet(res, KODIAK_WALLET)
    assert strat["runtime_health"] == "live"
    assert strat["risk_pause"]["eligibility"] == "CLOSED"
    assert [g["gate"] for g in strat["risk_pause"]["gates"]] == ["Max Entries/Day"]   # OPEN gates are not listed
    assert strat["risk_pause"]["gates"][0]["reason"] == "Max entries: 4/4 entries today"
    assert strat["risk_pause"]["gates"][0]["reset"] == "resets at 00:00 UTC"
    assert res["strategy_groups"][0]["risk_pause"]["eligibility"] == "CLOSED"
    assert res["meta"]["paused_by_risk_gate"] == ["kodiak"]
    assert "degraded_runtimes" not in res["meta"]


def test_open_gates_and_older_runtimes_are_not_paused():
    res = _run_with_status({"kodiak-main": status_doc({"health": "healthy", "components": {
        "risk": {"eligibility": "OPEN", "gates": [{"gateId": "max_entries_day", "status": "OPEN"}]}}})})
    assert by_wallet(res, KODIAK_WALLET)["risk_pause"] is None
    res = _run_with_status({"kodiak-main": status_doc({"health": "healthy"})})      # no risk component
    assert by_wallet(res, KODIAK_WALLET)["risk_pause"] is None
    assert "paused_by_risk_gate" not in res["meta"]


def test_a_killed_status_read_is_not_retried_and_the_per_id_reads_are_skipped():
    """A SIGKILL is the box's memory, not a flaky answer: retrying, then one read per runtime, only
    feeds it more kills."""
    res, calls = _run_with_cli(lambda a: (-9, "", portfolio.killed_note(-9)))
    assert len(calls) == 1, calls
    warns = " ".join(res["meta"]["warnings"])
    assert "killed by SIGKILL (rc -9)" in warns, warns
    assert "out of memory" in warns, warns


def test_only_a_sigkill_is_called_out_of_memory():
    """A SIGTERM (a container stop) or a SIGSEGV is a kill, not the box's memory."""
    for rc in (-15, -11):
        res, calls = _run_with_cli(lambda a, rc=rc: (rc, "", portfolio.killed_note(rc)))
        assert len(calls) == 1, (rc, calls)
        warns = " ".join(res["meta"]["warnings"])
        assert portfolio.killed_note(rc) in warns, warns
        assert "memory" not in warns, warns


def test_an_earlier_telemetry_note_does_not_swallow_the_kill():
    meta = {}
    portfolio._note_telemetry_unavailable(meta, "status read exit 1 (boom)")
    portfolio._note_telemetry_unavailable(meta, "status read " + portfolio._killed_read(-9), always=True)
    warns = " ".join(meta["warnings"])
    assert "boom" in warns and "killed by SIGKILL" in warns, warns


# ── runtime split: `senpi call` first, `openclaw gateway call` only when senpi sent nothing ──
_NOT_INSTALLED = (1, "", "senpi: the runtime daemon is not installed on this box yet (it is installed on a box "
                         "running RUNTIME_MODE=daemon)\n")
_UNREACHABLE = (1, json.dumps({"ok": False, "error": {"type": "gateway_transport_error", "kind": "unreachable",
                                                      "message": "runtime restarting or not running, retry "
                                                                 "(nothing was sent)", "sent": "nothing"}}), "")
_TIMEOUT_MAYBE = (1, json.dumps({"ok": False, "error": {"type": "gateway_transport_error", "kind": "timeout",
                                                        "message": "gateway timeout after 15000ms",
                                                        "sent": "maybe"}}), "")


def _gateway_with(replies):
    calls = []
    orig = portfolio._run_cli

    def fake(args, timeout=60):
        calls.append(list(args))
        return replies[args[0]].pop(0)
    portfolio._run_cli = fake
    try:
        return portfolio._run_gateway("senpi.listRuntimes", timeout=30), calls
    finally:
        portfolio._run_cli = orig


def test_runtime_reads_fall_back_to_openclaw_only_when_senpi_sent_nothing():
    listed = (0, json.dumps({"runtimes": []}), "")
    for nothing in (_NOT_INSTALLED, _UNREACHABLE, (-1, "", portfolio.SPAWN_FAILED_PREFIX + "senpi")):
        r, calls = _gateway_with({"senpi": [nothing], "openclaw": [listed]})
        assert r == listed, nothing
        assert [c[:3] for c in calls] == [["senpi", "call", "senpi.listRuntimes"],
                                          ["openclaw", "gateway", "call"]], nothing
    for maybe in (_TIMEOUT_MAYBE, (-1, "", "timed out after 30s: senpi call senpi.listRuntimes"),
                  (-9, "", "killed by SIGKILL (rc -9) before it answered"), listed):
        r, calls = _gateway_with({"senpi": [maybe], "openclaw": [listed]})
        assert r == maybe and len(calls) == 1, maybe


def test_no_cli_at_all_still_reads_as_cli_not_found():
    gone = (-1, "", portfolio.SPAWN_FAILED_PREFIX + "openclaw")
    r, _calls = _gateway_with({"senpi": [(-1, "", portfolio.SPAWN_FAILED_PREFIX + "senpi")], "openclaw": [gone]})
    assert r == gone
    r, _calls = _gateway_with({"senpi": [_UNREACHABLE], "openclaw": [gone]})
    assert r == _UNREACHABLE                         # openclaw missing: senpi's own answer stands
