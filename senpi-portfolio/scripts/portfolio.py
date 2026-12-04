#!/usr/bin/env python3
"""senpi-portfolio engine — real-time wallet/balance taxonomy + holdings analysis (hidden).

The agent (LLM) runs this via the OpenClaw `exec` tool, reads the JSON on stdout, and NARRATES a
portfolio analysis (see SKILL.md). The script does the precise, real-time data work — enumerate every
wallet, classify every dollar into the right bucket, attribute positions, and pull market context for
analysis — and the LLM does the prose, the comparison, and the CTAs.

  python3 portfolio.py              # full real-time pull (all wallets + market context)
  python3 portfolio.py --no-market  # skip the per-asset market enrichment
  python3 portfolio.py --fixture f.json   # offline: recorded MCP-response map (tests)
  python3 portfolio.py --dry        # dump raw MCP responses for schema debugging

WHY THIS EXISTS — the balance-bucket trap:
Agents conflate `total_withdrawable` (free margin sitting INSIDE strategy wallets) with "idle cash in
the main embedded wallet." They are different buckets. This engine computes three structurally
separate pools so the agent never mixes them:
  1. idle_in_embedded   = total_in_hyperliquid + HL spot USDC + EVM token_balances   (truly free; deploy or withdraw)
  2. idle_in_strategies = sum of each strategy wallet's `withdrawable`      (in a strategy, not a position)
  3. deployed           = margin backing open positions
Grand total = idle_in_embedded + idle_in_strategies + deployed.

REAL-TIME, NEVER CACHED: account_get_portfolio caches HL data 12h unless forceFetch=true — this
engine always passes forceFetch. Per-strategy truth comes from live strategy_get_clearinghouse_state.

⚠ All tools here are USER-scoped (your own account): needs a USER-scoped SENPI_AUTH_TOKEN.
"""
# Copyright 2026 Senpi (https://senpi.ai) — Apache-2.0
import argparse
import calendar
import json
import math
import os
import re
import signal
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
MARKET_ENRICH_CAP = 24      # cap the per-asset market pull
CLOSED_HISTORY_CAP = 5      # recent closed trades to surface per strategy (realized PnL is over the full pull)
CLOSED_HISTORY_PULL = 50    # closed positions to pull for the realized-PnL total (API default page)
QUIET_AFTER_HOURS = 48      # a strategy whose newest CLOSE is older than this is reported as quiet

# WHAT A STRATEGY DOES = its `profile`, and the load-bearing field is `profile.description`, taken from
# the descriptor the RUNTIME renders for each runtime it has. This is UNIVERSAL: it works for a user's
# OWN authored strategy, not just our catalog templates — every deployed strategy has a runtime.yaml,
# only templates are in the catalog. The catalog stays as OPTIONAL enrichment
# (archetype/belief_plain/asset_classes/…) for templates, keyed by skill_name.
#   registry (universal, the runtime's own rendered descriptor)  →  the "what it does / how it works"
#   catalog  (templates only, our packages)                      →  extra facets when present
# Neither is agent memory; the runtime outranks the catalog.

# Runtime reads go through `senpi call` (the runtime daemon's CLI: answers while OpenClaw sleeps), and
# through `openclaw gateway call` only when senpi provably sent nothing (no daemon on this box). The
# `openclaw senpi …` verbs are avoided: on OpenClaw 10.x each one first copies and hashes the runtime's
# dependency tree (30-160 s). Vendored from senpi-strategy-ops/scripts/_cli.py
# (test_name_reader_parity.py pins the copy).
READ_RPC_MS = 15000


def gateway_argv(method, params=None, rpc_timeout_ms=READ_RPC_MS):
    """The exact `senpi call` argv for one runtime method (also what `--dry-run` prints). `senpi` is
    the runtime daemon's CLI: it answers with the gateway's own payload and error envelope (plus
    `sent`), with OpenClaw asleep or awake. Every call passes its own `--timeout`. Params are JSON
    with `allow_nan=False`, so a non-finite number raises ValueError here, before anything runs."""
    return ["senpi", "call", method, "--json", "--timeout", str(int(rpc_timeout_ms)),
            "--params", json.dumps(params or {}, allow_nan=False)]


def openclaw_gateway_argv(method, params=None, rpc_timeout_ms=READ_RPC_MS):
    """The `openclaw gateway call` argv for the same call: the fallback on a box without the runtime
    daemon (see `senpi_sent_nothing`). The OpenClaw CLI default timeout is 10 s, so it is always passed."""
    return ["openclaw", "gateway", "call", method, "--json", "--timeout", str(int(rpc_timeout_ms)),
            "--params", json.dumps(params or {}, allow_nan=False)]


# `senpi` speaking for itself before anything reached the runtime: the box launcher on a box without
# the daemon, the CLI's API-version check, or its own command-line parser (an older `senpi`).
_SENPI_SENT_NOTHING = re.compile(
    r"not installed on this box yet|^senpi: this CLI speaks runtime API|"
    r"^senpi: the runtime daemon did not report an API version|"
    r"^\s*error: (?:unknown command|unknown option|too many arguments|required option|"
    r"missing required argument|option '[^']*' argument missing)", re.M)


def senpi_sent_nothing(rc, out, err, spawn_error=None):
    """True ONLY when a `senpi call` provably reached no runtime handler: `senpi` never ran, it
    refused before calling (`_SENPI_SENT_NOTHING`), or its envelope says `"sent": "nothing"` for no
    answer (daemon unreachable), a command-line error, or `unknown method`. This is the one gate for
    falling back to `openclaw gateway call`. An answered refusal is THE answer even though the daemon
    marks it `sent: nothing` (nothing applied): a fallback would swap it for whatever a sleeping
    gateway says. Everything else — a timeout, a kill, an envelope without `sent`, unreadable output —
    may have reached the runtime, and a fallback then could send a write (a deploy START) twice."""
    if spawn_error is not None:
        return True
    if not isinstance(rc, int) or rc <= 0:
        return False
    try:
        doc = json.loads((out or "").strip())
    except ValueError:
        doc = None
    if isinstance(doc, dict) and doc.get("ok") is False and isinstance(doc.get("error"), dict):
        e = doc["error"]
        if e.get("sent") != "nothing":
            return False
        if e.get("type") == "gateway_request_error":
            return str(e.get("message") or "").startswith("unknown method: ")
        return e.get("type") in ("gateway_transport_error", "cli_error")
    return bool(_SENPI_SENT_NOTHING.search(err or ""))


# ASK THE RUNTIME, don't guess at its files. Every registry-derived field on this surface comes from
# this ONE call — the process that owns the registry, answering through the gateway.
RUNTIME_LIST_CMD = gateway_argv("senpi.listRuntimes")
RUNTIMES_FIXTURE_ENV = "SENPI_RUNTIMES_FIXTURE"     # offline test hook (see load_runtime_registry)
# The producer's exact blind-runtime status is `running — NO ENTRY SCANNERS` (em dash, U+2014). Matched
# on the phrase, not the whole string, so a dash/spacing drift cannot silently repaint blind as healthy.
RUNTIME_BLIND_MARK = "NO ENTRY SCANNERS"
# Runtime liveness (health check): `openclaw senpi status -r <runtime_id> --json` — the runtime's own
# view of itself, read from the user's own box. NOT the internal telemetry stack; do not narrate it
# to a user as "telemetry reports", which sounds like something they cannot see. It says whether a
# REGISTERED runtime is actually WORKING (healthy vs degraded), not just present in the registry. Same
# fail-open + fixture pattern as senpi-improve-trades' event-log read. Offline test hook: a JSON file at
# $SENPI_STATUS_FIXTURE keyed {"<runtime_id>": {status payload}} is read instead of shelling out.
STATUS_FIXTURE_ENV = "SENPI_STATUS_FIXTURE"
# ONE call for every runtime's health — the document `senpi-strategy-ops/scripts/_cli.py`'s
# `runtime_health_map` reads. A per-runtime `status -r <id>` costs a plugin start each (~2-3 s) and
# ran sequentially, so the `strategies` step grew with the runtime count and blew the exec window.
FLEET_STATUS_CMD = gateway_argv("senpi.getHealthStatus")

CATALOG_REF = os.environ.get("SENPI_SKILLS_REF", "main")
CATALOG_URL = f"https://raw.githubusercontent.com/Senpi-ai/senpi-skills/{CATALOG_REF}/strategies/catalog.json"
# Compact catalog enrichment = the extra facets the agent judges a template strategy against (SKILL.md).
# Not the whole record. `description` is NOT sourced here — it comes from the runtime registry.
CATALOG_KEYS = ("belief_plain", "thesis", "archetype", "archetype_label", "sub_style", "direction",
                "asset_classes", "risk_level", "time_horizon", "tagline")


# ──────────────────────────────────────────────────────────────── guarded I/O helpers
# Vendored from senpi-strategy-ops/scripts/_cli.py — skills install as bare sibling dirs, so there
# is no cross-skill import. Held identical by tests/test_name_reader_parity.py; edit both or neither.
SPAWN_FAILED_PREFIX = "command not found: "


def _cli_env():
    """The child env every openclaw call gets.

    SENPI_LOG_LEVEL=error keeps the senpi plugin's info logs (printed to STDOUT) out of `--json`
    output. OPENCLAW_NO_RESPAWN=1 keeps the CLI in ONE process: `openclaw` otherwise re-executes
    itself to add node flags, and on OpenClaw 10.x, when stdio is not a TTY (always the case here),
    that worker is spawned `detached` into its own process group (`entry.respawn.ts`,
    `process/respawn-child-runner.ts`). A group kill of our child then misses the worker, and a
    timed-out START keeps running and can still deliver after this script reported (RT566-08). The
    flag is honoured by 5.7, 5.12 and 10.10 (`entry.respawn.ts`, `isTruthyEnvValue(env.OPENCLAW_NO_RESPAWN)`).

    SENPI_OPENCLAW_CLI_SKIP_PLUGIN_CAPTURE=1 lets an `openclaw senpi …` call skip the 10.x plugin
    generation capture (two copies + hashes of the runtime's whole install tree, ~18 s of a 25 s
    `senpi validate`). Only an agent image carrying the senpi-agent #102 dist patch reads it, and only
    for the `runtime` plugin; 5.x and unpatched 10.x read nothing by this name, so it is inert there.
    Built-in calls (`gateway call`, `--version`) load no plugins, so it is a no-op on them too."""
    return dict(os.environ, SENPI_LOG_LEVEL="error", OPENCLAW_NO_RESPAWN="1",
                SENPI_OPENCLAW_CLI_SKIP_PLUGIN_CAPTURE="1")


def _kill_tree(p):
    """Stop a child started with `start_new_session=True` and everything in its process group:
    SIGTERM to the group, 2 s grace, then SIGKILL to the group ALWAYS, then reap. Never raises.

    The SIGKILL is unconditional: the leader exiting on SIGTERM says nothing about the rest of its
    group, and a member that ignores SIGTERM would otherwise outlive the call and hold the output
    pipes open (so the caller's read blocks on it)."""
    try:
        os.killpg(p.pid, signal.SIGTERM)
    except OSError:
        pass
    try:
        p.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except OSError:
        pass
    try:
        p.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def _spawn(args, timeout):
    """Run `args` in its own session with stdin closed. Returns
    `(rc, stdout, stderr, timed_out, spawn_error)`. On timeout the whole process group is killed
    (`_kill_tree`), so nothing the call started outlives the answer this script gives."""
    try:
        p = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, env=_cli_env(),
                             start_new_session=True)
    except OSError as e:
        return -1, "", "", False, e
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(p)
        try:
            out, err = p.communicate(timeout=5)
        except (subprocess.TimeoutExpired, ValueError, OSError):
            out, err = "", ""
        return -1, out or "", err or "", True, None
    out, err, note = out or "", err or "", killed_note(p.returncode)
    if note:  # the fact only, on stderr; stdout stays where it was (`error_tail` reads both)
        err = "\n".join(t for t in (err.rstrip(), note) if t)
    return p.returncode, out, err, False, None


def killed_note(rc):
    """The bare fact when a child died by signal: Python's `rc < -1`. Never a `128 + n` exit: the
    CLI is exec'd with no shell, and a Node CLI exits 130/143 on purpose from its own signal handlers.
    `-1` is this module's own timeout/spawn sentinel, never a signal here.

    A SIGKILLed CLI prints nothing, and `rc -9, no output` read as a mystery: the same command was
    retried again and again into a box that kept killing it. This line says only what happened. What
    to do next depends on the verb (a read, a write, a poll), so the caller says it."""
    n = -rc if rc < -1 else None
    if n is None:
        return ""
    try:
        name = signal.Signals(n).name
    except ValueError:
        name = f"signal {n}"
    return f"killed by {name} (rc {rc}) before it answered"


def _run_cli(args, timeout=60):
    """Run a CLI command; return (returncode, stdout, stderr). rc=-1 on spawn failure/timeout —
    `SPAWN_FAILED_PREFIX` on stderr distinguishes the never-ran case from the stopped-waiting one.
    NEVER raises for a failure to run: EVERY spawn-side OSError is caught, not just the missing
    binary, because a caller that dies here takes the whole script's output with it.

    The child runs in its own process group with stdin closed, and a timeout kills the whole group
    (see `_cli_env` for why one process is not enough on 10.x)."""
    rc, out, err, timed_out, spawn_error = _spawn(args, timeout)
    if spawn_error is not None:
        e = spawn_error
        # The command NEVER RAN. FileNotFoundError (no such binary) is the common case; the rest are
        # fork/exec failures a strained box really does produce (ENOMEM, EAGAIN, EACCES, ENOEXEC).
        return -1, "", f"{SPAWN_FAILED_PREFIX}{args[0]}" + ("" if isinstance(e, FileNotFoundError)
                                                            else f" ({e})")
    if timed_out:
        return -1, "", f"timed out after {timeout}s: {' '.join(args)}"
    return rc, out, err


def _run_gateway(method, params=None, timeout=30, rpc_timeout_ms=READ_RPC_MS):
    """One runtime read → (rc, stdout, stderr), as `_run_cli`: `senpi call` first, `openclaw gateway
    call` within the same wall clock ONLY when `senpi_sent_nothing` (no daemon here, daemon down,
    unknown method). With openclaw missing too, senpi's own answer stands unless senpi never ran."""
    t0 = time.monotonic()
    rc, out, err = _run_cli(gateway_argv(method, params, rpc_timeout_ms), timeout)
    never_ran = rc == -1 and err.startswith(SPAWN_FAILED_PREFIX)
    if not (never_ran or senpi_sent_nothing(rc, out, err)):
        return rc, out, err
    left = timeout - (time.monotonic() - t0)
    if left < 1:
        return rc, out, err
    rc2, out2, err2 = _run_cli(openclaw_gateway_argv(method, params, rpc_timeout_ms), left)
    if rc2 == -1 and err2.startswith(SPAWN_FAILED_PREFIX) and not never_ran:
        return rc, out, err
    return rc2, out2, err2


def _extract_json(text):
    """Recover a JSON object/array from output that may be polluted with leading/trailing log lines
    (e.g. `[plugins] [senpi-runtime] …` printed to stdout). Tries a clean parse, then raw_decode at
    every `{`/`[` offset and returns the LARGEST successful parse (the real payload, not a log line)."""
    text = text.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    dec = json.JSONDecoder()
    best = None
    best_len = -1
    for i, ch in enumerate(text):
        if ch not in "{[":
            continue
        try:
            obj, end = dec.raw_decode(text, i)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, (dict, list)) and (end - i) > best_len:
            best, best_len = obj, end - i
    return best


def _ok(resp):
    if isinstance(resp, dict):
        if resp.get("success") is False:
            return None
        return resp.get("data", resp)
    return resp


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _f(d, *keys, default=0.0):
    if isinstance(d, dict):
        for k in keys:
            if k in d and d[k] is not None:
                n = _num(d[k])
                if n is not None:
                    return n
    return default


def _field(d, *names, default=None):
    if isinstance(d, dict):
        for n in names:
            if n in d and d[n] is not None:
                return d[n]
    return default


# ── VENDORED, byte-identical in senpi-portfolio/scripts/portfolio.py and
# ── senpi-improve-trades/scripts/review.py — skills install standalone, so neither may import the other.
# ── senpi-portfolio/tests/test_name_reader_parity.py fails the moment the two copies drift.
def _first_written(d, *names, default=None):
    """The first of `names` whose value someone actually WROTE, as a stripped string.

    A boundary reader, so it coerces: `_field` hands back whatever the payload held, and a dict or a
    number landing in a name field renders as one. A container is never a name; a scalar is stringified.

    The strip is the load-bearing part. `_field` already skips a present-but-NULL key, so the null case
    survives on its own — this exists so that silence at one leg can never answer for the legs behind it
    NO MATTER the shape it arrives in, and so the two vendored copies answer identically."""
    if isinstance(d, dict):
        for n in names:
            v = d.get(n)
            if v is None or isinstance(v, (dict, list, tuple, set, bool)):
                continue                      # a container or a flag never names anything
            v = str(v).strip()
            if v:
                return v
    return default
# ── end vendored block


# ── VENDORED external-wallets reader, byte-identical in senpi-portfolio/scripts/portfolio.py,
# ── senpi-improve-trades/scripts/review.py and quant-desk/scripts/addresses.py — skills install
# ── standalone, so none may import another. senpi-portfolio/tests/test_name_reader_parity.py fails
# ── the moment the copies drift.
EXTERNAL_OK = "ok"
EXTERNAL_UNAVAILABLE = "unavailable"


def _external_wallets(me):
    """(status, wallets) from a `user_get_me` payload, outer `data` already stripped.

    The keys live inside `user`: `external_wallets_status` ("ok" | "unavailable") and, only when ok,
    `external_wallets` [{address, label, added_at, access}]. status is "ok" or "unavailable";
    wallets is a list only when status is "ok", else None. An ABSENT status key (an MCP older than
    saved wallets) is "unavailable", never [] — unknown is never empty, so this never reads a
    missing key with a default. `access` is the MCP's read-only line, carried verbatim."""
    user = me.get("user") if isinstance(me, dict) and isinstance(me.get("user"), dict) else me
    if not isinstance(user, dict) or user.get("external_wallets_status") != EXTERNAL_OK:
        return EXTERNAL_UNAVAILABLE, None
    rows = user.get("external_wallets")
    if not isinstance(rows, list):
        return EXTERNAL_UNAVAILABLE, None
    wallets = []
    for w in rows:
        if isinstance(w, dict) and isinstance(w.get("address"), str) and w["address"].strip():
            wallets.append({"address": w["address"].strip().lower(), "label": w.get("label"),
                            "added_at": w.get("added_at"), "access": w.get("access")})
    return EXTERNAL_OK, wallets
# ── end external-wallets reader


def _strategy_name_and_source(s):
    """What to CALL a strategy, and WHICH FIELD said so — `(name, name_source)`.

    ONE reader: the full read and the fast money map both build a row per wallet and must never name the
    same wallet two different things.

    `strategyName` first: it is the strategy's own name, and `deploy.py` creates it as `<id>-<instance>`,
    so it is the only field that tells one sleeve of a multi-wallet strategy from another.
    `tradingStrategyName` is NOT a second name — `strategy_list` sets it to `strategyMetadata.skillName`
    verbatim, so it is the PACKAGE id, identical across every instance of a package (three cub sleeves all
    render as "cub" through it) and already surfaced as `skill_name`.

    It stays in the chain as the fallback because `strategyName` is nullable BY MECHANISM: `strategy_create`
    takes no name at all and it is optional on `strategy_create_custom_strategy` (null on 21 of 23 rows in a
    live sample — the fallback is the COMMON path, not the edge case). For an unnamed strategy the package
    id is the most informative thing on the record; `"strategy"` is the last resort.

    Which is exactly why `name_source` is returned beside the name and rendered on every row: the name
    alone cannot tell "this strategy is called cub" from "this strategy is unnamed and cub is its package",
    and a surface that presents the second as the first is claiming a name it cannot prove. The source is
    the FIELD that answered, not a category, so it stays checkable against the payload. It also disambiguates
    the collision the fallback creates: a user-named `cub` and an unnamed strategy from package `cub` both
    render `name: "cub"`, and only `name_source` separates them.

    No `shortTraderAddress` leg. `strategy_list` DOES carry the field — the MCP maps every row through
    `withShortTraderAddress` — but it is the masked OG *trader* address (a copy-trade lineage), empty for
    the custom strategies this skill reads, and the row already carries `wallet`/`wallet_short`."""
    for key in ("strategyName", "tradingStrategyName", "name"):
        got = _first_written(s, key)
        if got:
            return got, key
    return "strategy", None


def _pct(mark, prev):
    m, p = _num(mark), _num(prev)
    if m is None or p is None or p == 0:
        return None
    return round((m - p) / p * 100, 2)


# ────────────────────────────── the runtime's own inventory (ASK THE RUNTIME — never read its files)
def _collapse_ws(s):
    """Collapse internal whitespace/newlines in a folded `description` block to single spaces + strip."""
    if not isinstance(s, str):
        return None
    out = " ".join(s.split()).strip()
    return out or None


def _runtime_read_failed(meta, cause):
    """A failed runtime read, made LOUD and returned as three Nones — never as empty maps.

    Empty maps read as "asked, and there is nothing", which is what turned every registry-derived field
    into a reassuring value on a host where the read never worked. The warning names the command, the
    cause, and the fields the failure disarms, so the narrator cannot mistake silence for an all-clear."""
    meta.setdefault("warnings", []).append(
        f"RUNTIME STATE UNVERIFIED — `{' '.join(RUNTIME_LIST_CMD)}` failed ({cause}). On EVERY strategy "
        f"this run, runtime_registered / not_running / running_blind / protected are null and "
        f"runtime_health is 'unverified': we could NOT check whether a runtime is behind a strategy, nor "
        f"whether a DSL exit is protecting it. Say so — never report a strategy as running, protected, "
        f"or not-running from this run.")
    meta["runtime_read_ok"] = False
    return None, None, None


def load_runtime_registry(meta):
    """wallet_lower → the engine's rendered descriptor, for every runtime the RUNTIME says it has.

    SOURCE: the `senpi.listRuntimes` gateway method — the process that owns the registry, asked
    directly. This used to resolve `~/.openclaw/senpi-state` by hand, which is `/root/…` on a box
    where OpenClaw lives under `/data/…`: the read failed on every real host and said nothing.
    FAIL-LOUD: a failed read returns (None, None, None) — three Nones, NOT empty maps — so callers
    render "could not verify" rather than a reassuring false. Offline test hook:
    $SENPI_RUNTIMES_FIXTURE is read instead of shelling out.
    Returns (descriptors_by_wallet, id_map, status_by_wallet) or (None, None, None)."""
    fixture = os.environ.get(RUNTIMES_FIXTURE_ENV)
    if fixture:
        try:
            with open(fixture) as fh:
                payload = json.load(fh)
        except Exception as e:  # noqa — a bad fixture is a failed read like any other, never an empty one
            return _runtime_read_failed(meta, f"fixture {fixture} unreadable ({e})")
    else:
        rc, out, err = _run_gateway("senpi.listRuntimes", timeout=30)
        payload = _extract_json(out)          # stdout carries `[plugins]` banners on a real box
        if payload is None:                   # spawn failure, timeout, or nothing parseable on stdout
            if rc < -1:                       # killed: any further read would be too
                meta["_telemetry_dead"] = True
                return _runtime_read_failed(meta, _killed_read(rc))
            return _runtime_read_failed(meta, (err or "").strip()[:200] or f"exit {rc}, no JSON on stdout")
    if not isinstance(payload, dict):
        return _runtime_read_failed(meta, "output was not a JSON object")
    if payload.get("ok") is False:
        return _runtime_read_failed(meta, f"reported ok:false ({str(payload.get('error'))[:120]})")
    entries = payload.get("runtimes")
    if not isinstance(entries, list):         # no `runtimes` key ⇒ not the payload we asked for
        return _runtime_read_failed(meta, "payload carried no `runtimes` list")

    # An EMPTY list is a successful read of zero runtimes — an answer, not a failure.
    descriptors, id_map, statuses = {}, {}, {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        wallet = entry.get("wallet")
        if not wallet:                        # unattributable to a strategy row; nothing to key it by
            continue
        wl = str(wallet).lower()
        # PRESENCE is the key's existence; the VALUE may be None. `descriptor: null` is what the engine
        # emits when an entry's YAML was absent/unparseable — that runtime is still registered and
        # running, it is just undescribed (and, having no read exit, not assertable as protected).
        desc = entry.get("descriptor")
        descriptors[wl] = desc if isinstance(desc, dict) else None
        rid = _field(entry, "id", "runtimeId", "runtime_id")   # the `senpi status -r <id>` address
        if rid:
            id_map[wl] = rid
        # The key is written for EVERY listed runtime, `status` present or not — a missing/null status
        # is "the inventory did not say", which must stay tellable from "not in the list at all".
        st = entry.get("status")
        statuses[wl] = str(st) if st is not None else None
    meta["runtime_read_ok"] = True
    return descriptors, id_map, statuses


def _profile_from_descriptor(desc):
    """The engine's rendered descriptor → the universal profile fields this surface narrates. None when
    the runtime had no descriptor to give (YAML absent/unparseable). Never raises."""
    if not isinstance(desc, dict):
        return None
    return {
        "runtime_name": desc.get("name"),
        "group": desc.get("group"),
        "version": desc.get("version"),
        "description": _collapse_ws(desc.get("description")),   # the UNIVERSAL "what it does / how it works"
        "dsl_preset": desc.get("dslPreset"),
        # The DSL protection LADDER as the ENGINE renders it: the phase1 hard-stop floor (active FROM
        # ENTRY) + the phase2 profit-lock tiers, or {preset_name, note} for a named preset. Reported per
        # strategy; the per-position tier state comes live from ratchet_stop_list (see hydrate).
        "dsl": desc.get("dsl"),
    }


# ──────────────────────────────────────────── telemetry liveness (is a REGISTERED runtime actually working?)
# Registry presence says a runtime was DEPLOYED; telemetry says it's actually RUNNING/healthy. Same
# fail-open + fixture pattern as senpi-improve-trades' event-log read: absence degrades to "unknown" (never
# a false "broken"), and once a host shows no CLI we stop shelling out.
def _killed_read(rc):
    """A killed runtime read, in words: the bare fact, the out-of-memory reading only for SIGKILL (a
    SIGTERM from a container stop or a SIGSEGV is not that), and that it was not retried."""
    oom = ", most likely out of memory" if rc == -signal.SIGKILL else ""
    return f"{killed_note(rc)}{oom} — not retried"


def _note_telemetry_unavailable(meta, msg, always=False):
    """One-time telemetry warning; marks meta so the rollup can say liveness is unverified (registry-only).
    `always=True` is for a kill: an earlier, milder note must not swallow the one that says the box is
    killing its reads (each kill also sets `_telemetry_dead`, so it still prints once per run)."""
    if always or not meta.get("_telemetry_warned"):
        meta.setdefault("warnings", []).append(f"telemetry: {msg}")
        meta["_telemetry_warned"] = True


def _fleet_statuses(meta):
    """Every `RuntimeHealthStatus` the runtime publishes, from ONE `openclaw senpi status --json`,
    cached on `meta` for the run. `None` = the read failed or answered nothing (the gateway is
    flaky-empty, so it is retried once) — the caller then falls back to the per-id read for that
    runtime, so a box where the fleet call misbehaves loses nothing it had before. Fixture-driven
    runs never come here (the per-id fixture keeps its contract). Progress goes to stderr, flushed,
    so a streaming exec shows what the step is waiting on.

    Reached only for a runtime the registry lists, so a user with no runtimes never pays for the call.
    An EMPTY `statuses[]` while the registry lists runtimes is the gateway's known flaky-empty answer
    (see `senpi-strategy-ops/scripts/_cli.py` `list_runtimes`), not "no runtimes" — that is what the
    single retry is for, and after it the per-id read gets its own chance at each runtime."""
    if "_fleet_statuses" in meta:
        return meta["_fleet_statuses"]
    meta["_fleet_statuses"] = None
    if meta.get("_telemetry_dead"):
        return None
    print("reading runtime health (one status call for the whole fleet)…", file=sys.stderr, flush=True)
    for _ in range(2):
        rc, out, err = _run_gateway("senpi.getHealthStatus", timeout=30)
        if rc < -1:                                # killed: the per-id reads would be too
            meta["_telemetry_dead"] = True
            _note_telemetry_unavailable(meta, f"runtime status read {_killed_read(rc)}; liveness unverified",
                                        always=True)
            return None
        if rc != 0:
            head = (err or out or "")[:200]       # 10.x writes a gateway error to stdout, 5.x to stderr
            if head.startswith(SPAWN_FAILED_PREFIX) or "unknown method" in head.lower():
                return None                        # a dead host; the per-id path says so once and stops
            timed_out = _read_timed_out(out, err)
            if timed_out:                          # the per-id reads would wait the same: don't run N more
                meta["_telemetry_dead"] = True
                _note_telemetry_unavailable(meta, f"runtime status read {timed_out} — liveness unverified")
                return None
            continue
        data = _extract_json(out)
        recs = _status_entries(data) if isinstance(data, dict) else []
        if recs:
            meta["_fleet_statuses"] = recs
            return recs
    return None


def _read_timed_out(out, err):
    """How a failed read ran out of time, or None: our wall clock fired (`timed out after Ns`), or the
    gateway's own RPC timeout (5.x `GatewayTransportError: … timeout …` on stderr, 10.x a
    `gateway_transport_error` envelope on stdout)."""
    err = err or ""
    if err.startswith("timed out"):
        return err.split(":")[0]
    text = f"{err}\n{out or ''}".lower()
    if ("gatewaytransporterror" in text or "gateway_transport_error" in text) and "timeout" in text:
        return "timed out (gateway RPC timeout)"
    return None


def _record_is(rec, runtime_id):
    """Does this fleet record describe `runtime_id`? A `RuntimeHealthStatus` carries the registry id as
    `runtimeId` (optional) and its name as `runtimeName` (always) — senpi-trading-runtime
    src/health/types.ts. Only those two keys: this decides a FUNDED strategy's health, and a looser
    match (`id`, `name`) would let an unrelated record shaped `{name: …}` claim it."""
    want = str(runtime_id)
    return isinstance(rec, dict) and any(
        str(rec.get(k)) == want for k in ("runtimeId", "runtimeName") if rec.get(k) is not None)


def _fetch_runtime_status(runtime_id, meta):
    """`openclaw senpi status -r <id> --json` → parsed dict or None. FAIL-OPEN: no `openclaw` / a
    fork-or-exec failure / timeout / non-zero exit / unknown method / parse error → None + a one-time
    note. Raises on none of those: the spawn itself is guarded inside `_run_cli`, which catches every
    OSError (not just the missing binary) precisely so this claim holds. `meta._telemetry_dead`
    short-circuits once the host has no CLI. Offline test hook: $SENPI_STATUS_FIXTURE = JSON
    {"<runtime_id>": {the document that call prints}} is read instead of shelling out (tests use this —
    no subprocess), so a fixture carries the real `{ok, statuses:[…]}` shape, never an invented one."""
    if not runtime_id or meta.get("_telemetry_dead"):
        return None
    fixture = os.environ.get(STATUS_FIXTURE_ENV)
    if fixture:
        try:
            with open(fixture) as fh:
                data = json.load(fh)
            v = data.get(str(runtime_id)) if isinstance(data, dict) else None
            return v if isinstance(v, dict) else None
        except Exception as e:  # noqa — a bad fixture is fail-open too
            _note_telemetry_unavailable(meta, f"status fixture unreadable ({e})")
            return None
    fleet = _fleet_statuses(meta)
    if meta.get("_telemetry_dead"):               # the fleet read timed out: this per-id read would too
        return None
    if fleet:
        # The per-runtime slice of the fleet document, in the shape the `-r <id>` call prints, so
        # `_liveness_from_status` / `_risk_pause_from_status` read both paths identically. An id the
        # fleet document does not list gets an EMPTY `statuses` — the same answer the per-id call
        # gives for a runtime that is registered but not running — which maps to 'unknown'.
        return {"ok": True, "statuses": [r for r in fleet if _record_is(r, runtime_id)]}
    rc, out, err = _run_gateway("senpi.getHealthStatus", {"runtimeId": str(runtime_id)}, timeout=20)
    if rc != 0:
        err = (err or out or "")[:200]            # 10.x writes a gateway error to stdout, 5.x to stderr
        if rc < -1:                               # killed: the next id would be too
            meta["_telemetry_dead"] = True
            _note_telemetry_unavailable(meta, f"status read {_killed_read(rc)}; liveness unverified",
                                        always=True)
        elif err.startswith(SPAWN_FAILED_PREFIX):   # not a runtime host → every call fails; stop shelling out
            meta["_telemetry_dead"] = True
            _note_telemetry_unavailable(meta, "runtime CLI (senpi/openclaw) not found — runtime liveness unverified")
        elif "unknown method" in err.lower():
            meta["_telemetry_dead"] = True
            _note_telemetry_unavailable(meta, "runtime build predates the status RPC — liveness unverified")
        else:
            _note_telemetry_unavailable(meta, f"status read exit {rc} ({err.strip()})")
        return None
    # NOT a strict json.loads: on a real box stdout carries `[plugins] …` banners around the payload, so
    # strict parsing failed even when the payload was right there. (`_run_cli` also forces
    # SENPI_LOG_LEVEL=error, which suppresses most of them at the source.)
    data = _extract_json(out)
    if data is None:
        _note_telemetry_unavailable(meta, "status read returned no parseable JSON")
    return data


# The runtime's own health vocabulary is healthy/degraded/unhealthy/disabled/unknown (the engine's
# `ComponentHealth`). Only the HEALTHY family earns 'live'; the broken family earns 'degraded'; everything
# else (`unknown`, `disabled`, and any verdict we don't recognise) is UNPROVEN, not confirmed working.
_HEALTH_LIVE = ("healthy", "ok")
# The runtime separates ONE bad tick from a real fault, and so must we. `derivePushDrivenScannerHealth`
# (senpi-trading-runtime scanners/runtime-module.ts): `lastRunStatus === "error"` yields "unhealthy" at
# consecutiveErrorCount >= 2 and "degraded" at 1 — and `recordRunComplete` zeroes that counter, so a
# single "degraded" is already clearing itself on the next successful tick. Collapsing the two reports a
# transient blip with the same verdict as a dead scanner.
_HEALTH_RECOVERING = ("degraded", "warn", "warning")
# Severity for rolling a multi-wallet strategy's sleeves into one verdict, worst first. `recovering`
# sits ABOVE `live` (a sleeve whose last tick errored is not a clean all-clear) and BELOW `unknown`
# (an unproven sleeve is a bigger gap than a measured blip — fail-closed outranks informative).
_GROUP_HEALTH_WORST_FIRST = ("not_running", "degraded", "unverified", "unknown", "recovering", "live")
_HEALTH_BROKEN = ("unhealthy", "failed", "error", "down", "false", "stopped")
# The keys that carry a HEALTH VERDICT the runtime computed about ITSELF (`RuntimeHealthStatus.health`;
# `overallHealth` is the older spelling this skill has always accepted). ONLY these may promote to 'live'.
_HEALTH_KEYS = ("overallHealth", "health")
# Keys that carry a RUN or JOB STATE, not health: `runtime list`'s `status`, a deploy snapshot's
# `state.overall`. They prove a process exists — never that it works — so they may only DOWNGRADE, never
# promote. `senpi-strategy-ops/scripts/_cli.py` splits the two for exactly this reason, and its comment
# records the incident: reading a run state as health turned a `{name, status: "running"}` entry into a ✅
# for a runtime no tick had ever proven.
_RUN_STATE_KEYS = ("overall", "status")


def _classify_health(raw, allow_live):
    """One verdict string → live / degraded / recovering / unknown. `allow_live=False` for a run state:
    it can say the process is stopped (→ degraded), it can never say the runtime is working.

    Neither broken verdict may promote to 'live' — fail-closed is unchanged. The split is only in how
    bad 'not live' is, because 'the last tick errored' and 'this scanner is dead' are not the same fact.
    A run state never yields 'recovering': a stopped process is not mid-recovery.
    """
    h = str(raw).strip().lower()
    if h in _HEALTH_BROKEN:
        return "degraded"
    if allow_live and h in _HEALTH_RECOVERING:
        return "recovering"
    if h in _HEALTH_RECOVERING:
        return "degraded"
    if allow_live and h in _HEALTH_LIVE:
        return "live"
    return "unknown"    # runtime-reported unknown/disabled, a run state, or an unrecognised verdict


def _entry_verdict(entry):
    """One `RuntimeHealthStatus` record → live / degraded / unknown. Health keys first (they may
    promote), then run-state keys (they may only downgrade), then 'unknown' — a record we could read but
    could not interpret is UNPROVEN, never 'live'."""
    if not isinstance(entry, dict):
        return "unknown"
    for k in _HEALTH_KEYS:
        if entry.get(k) is not None:
            return _classify_health(entry[k], allow_live=True)
    for k in _RUN_STATE_KEYS:
        if entry.get(k) is not None:
            return _classify_health(entry[k], allow_live=False)
    return "unknown"


def _status_entries(payload):
    """The `RuntimeHealthStatus` records inside a `senpi status --json` DOCUMENT.

    The document the CLI actually writes is `{ok: true, statuses: [RuntimeHealthStatus…]}` — the verdict
    lives one level DOWN, inside the array. Corroborated twice: the producer (senpi-trading-runtime
    `src/cli/senpi-commands.ts`, the status subcommand's `writeJson({ ok: true, statuses })`) and this
    repo's field-proven reader (`senpi-strategy-ops/scripts/_cli.py`'s `runtime_health_map`, which reads
    `find_list(obj, "statuses")`). A mapper that only looked at the wrapper found no verdict on EVERY
    real payload — which is how a fail-open default read `live` for a runtime the engine called unhealthy.

    An EMPTY `statuses` is a real ANSWER — the gateway is running no runtime under that id — and returns
    `[]`, which the caller maps to 'unknown' (never 'live').

    Also accepts the single-record shape (`{status: {…}}`, what the gateway hands the `-r <id>` form
    before the CLI folds it into `statuses`) and a bare record (a flatter/rewrapped payload)."""
    scopes = [payload] + [payload.get(k) for k in ("payload", "data", "result", "runtime")]
    scopes = [s for s in scopes if isinstance(s, dict)]
    for s in scopes:
        if isinstance(s.get("statuses"), list):
            return s["statuses"]                      # THE shape the CLI writes
        if isinstance(s.get("status"), dict):
            return [s["status"]]                      # the single-record shape
    for s in scopes:
        if any(s.get(k) is not None for k in _HEALTH_KEYS + _RUN_STATE_KEYS):
            return [s]                                # the scope IS the record
    return []


def _liveness_from_status(status):
    """Map a `senpi status -r <id> --json` DOCUMENT → runtime_health: 'live' / 'degraded' / 'unknown'.

    'live' has to be EARNED by a health verdict the runtime computed about itself (healthy/ok). A run
    state ("running") is not that verdict and cannot promote; a document we could read but found no
    recognisable verdict in is 'unknown'; an empty `statuses[]` is 'unknown'. None ⇒ 'unknown' too.
    A real fault (unhealthy/failed/stopped/…) → 'degraded'; the runtime's own 'degraded' — one errored
    tick, already clearing — → 'recovering'. Worst wins across records
    (degraded > unknown > recovering > live) — an id that answers with several runtimes cannot have the
    sick one averaged away. `unknown` outranks `recovering` for the same reason it outranks `live`: an
    unproven record must not be painted over by a proven one, even a proven-slightly-bad one.

    'unknown' is NOT PROVEN LIVE — telemetry unavailable, or the runtime itself says it can't vouch for
    the runtime yet (never-heard scanners, right after a restart, a scanner-only runtime whose overall
    verdict renders `unknown`). It is never asserted as broken and never upgraded to 'live': the runtime
    is fail-closed about `unknown` (it refuses to paint an unproven scanner healthy), so painting that
    `unknown` as 'live' here would re-open exactly the fail-open it closes. Registered-vs-not-running is
    the registry read's verdict, not this one's — telemetry that reports nothing may neither upgrade a
    strategy to running nor condemn it.

    Reads the verdict ONLY from a record's own top level — NOT via a deep search. A deep search would
    pick up a per-scanner / per-order `status:"error"` on an otherwise-healthy runtime and cry DEGRADED
    (a false alarm); the OVERALL verdict is `RuntimeHealthStatus.health`."""
    if not isinstance(status, dict) or not status:
        return "unknown"
    if status.get("ok") is False:                     # the document itself says it could not answer
        return "unknown"
    verdicts = [_entry_verdict(e) for e in _status_entries(status)]
    for worst in ("degraded", "unknown", "recovering", "live"):
        if worst in verdicts:
            return worst
    return "unknown"                                  # no records at all (empty `statuses[]`)


def _scanner_reasons(status):
    """The runtime's own words for WHY a scanner is not healthy: each `components.scanners.scanners[]`
    row's `degradedReason` — the supervisor's crash-loop cause, or the scanner's last tick error while
    its last run errored (older runtimes set only the crash-loop cause). ['<scanner>: <reason>', …] in
    document order; [] when the runtime carried none. Quoted to the user, never interpreted here."""
    out = []
    for entry in (_status_entries(status) if isinstance(status, dict) else []):
        comps = entry.get("components") if isinstance(entry, dict) else None
        comp = comps.get("scanners") if isinstance(comps, dict) else None
        rows = comp.get("scanners") if isinstance(comp, dict) else (comp if isinstance(comp, list) else None)
        for r in rows or []:
            if isinstance(r, dict) and r.get("degradedReason"):
                out.append(f"{r.get('scannerId') or r.get('name') or 'scanner'}: {r['degradedReason']}")
    return out


# ──────────────────────────────────────────────────────────────── strategy profile (catalog enrichment)
# The runtime's own entry-gate vocabulary (senpi-trading-runtime src/health/types.ts: `RiskGateStatus`,
# `RiskGateId`). When each gate lets entries resume is the reader's next question, so it rides the field.
_RISK_PAUSED = ("CLOSED", "COOLDOWN")
_RISK_GATE_RESET = {
    "max_entries_day": "resets at 00:00 UTC",
    "daily_loss_halt": "resets at 00:00 UTC",
    "drawdown_halt": "holds until PnL recovers from its peak (or the day rollover, if configured)",
    "consecutive_loss": "expires on its own after the cooldown",
    "per_asset_cooldown": "expires on its own, for that asset",
}


def _risk_pause_from_status(status):
    """The runtime's OWN entry gate, read off the same document `_liveness_from_status` reads:
    `{"eligibility": "CLOSED"|"COOLDOWN", "gates": [{gate, id, reason, reset}]}` while a guard rail
    holds entries, else None — OPEN, or no risk component at all ("cannot tell" is not "paused").

    NOT a health downgrade, and that is the whole point: a runtime held by its daily entry cap reports
    `health: healthy` — it ticks, it manages what it holds, it opens nothing. Reported only as `live`,
    that quiet reads as a dead strategy and the user's next move is a redeploy that market-exits the
    book and starts the same gate again from zero. Worst pause wins across records (CLOSED > COOLDOWN)."""
    if not isinstance(status, dict) or status.get("ok") is False:
        return None
    found = None
    for rec in _status_entries(status):
        comps = rec.get("components") if isinstance(rec, dict) else None
        risk = comps.get("risk") if isinstance(comps, dict) else None
        if not isinstance(risk, dict):
            continue
        elig = str(risk.get("eligibility") or "").upper()
        if elig not in _RISK_PAUSED:
            continue
        gates = []
        for g in risk.get("gates") or []:
            if not isinstance(g, dict) or str(g.get("status") or "").upper() not in _RISK_PAUSED:
                continue
            gid = str(g.get("gateId") or "") or None
            gates.append({"gate": g.get("gateName") or gid or "risk gate", "id": gid,
                          "reason": g.get("reason"), "reset": _RISK_GATE_RESET.get(gid or "")})
        cand = {"eligibility": elig, "gates": gates}
        if found is None or (elig == "CLOSED" and found["eligibility"] != "CLOSED"):
            found = cand
    return found


def _catalog_facets(rec):
    """The OPTIONAL template-only enrichment facets, pulled from a strategy's catalog record (its
    strategy.yaml). None if the strategy isn't in the catalog (e.g. a user-authored/custom strategy)."""
    if not isinstance(rec, dict):
        return None
    m = {k: rec[k] for k in CATALOG_KEYS if rec.get(k) is not None}
    return m or None


def _merge_profile(registry_prof, catalog_facets):
    """Merge the universal registry profile (load-bearing `description`) with optional catalog facets
    into a single `profile` dict. Sparse-safe: registry-only, catalog-only, or neither.
      - registry present            → `description` + runtime_name/group/dsl_preset (source "registry")
      - catalog present             → belief_plain/thesis/archetype/… (source adds "+catalog"/"catalog")
      - neither                     → None
    """
    if not registry_prof and not catalog_facets:
        return None
    prof = {
        "description": None, "runtime_name": None, "group": None, "version": None,
        "dsl_preset": None, "dsl": None,
        "belief_plain": None, "thesis": None, "archetype": None, "sub_style": None,
        "asset_classes": None, "risk_level": None, "time_horizon": None, "tagline": None,
        "source": None,
    }
    if registry_prof:
        prof["description"] = registry_prof.get("description")
        prof["runtime_name"] = registry_prof.get("runtime_name")
        prof["group"] = registry_prof.get("group")
        prof["version"] = registry_prof.get("version")
        prof["dsl_preset"] = registry_prof.get("dsl_preset")
        prof["dsl"] = registry_prof.get("dsl")   # the DSL protection ladder (how DSL works for this strat)
    if catalog_facets:
        for k in ("belief_plain", "thesis", "archetype", "sub_style", "asset_classes",
                  "risk_level", "time_horizon", "tagline"):
            if catalog_facets.get(k) is not None:
                prof[k] = catalog_facets[k]
    if registry_prof and catalog_facets:
        prof["source"] = "registry+catalog"
    elif registry_prof:
        prof["source"] = "registry"
    else:
        prof["source"] = "catalog"
    return prof


def _catalog_local_paths():
    """Candidate local catalog.json locations, freshest-first. A local copy (repo checkout or a
    co-installed senpi-strategy-discover) is fresh + offline; first that parses wins."""
    cands = []
    env = os.environ.get("SENPI_CATALOG_PATH")
    if env:
        cands.append(env)
    root = os.path.dirname(HERE)          # senpi-portfolio/       (HERE = .../scripts)
    repo = os.path.dirname(root)          # senpi-skills/  (dev/repo checkout)
    cands += [
        os.path.join(repo, "strategies", "catalog.json"),
        os.path.join(repo, "senpi-strategy-discover", "catalog.json"),
        os.path.expanduser("~/.openclaw/senpi-skills/senpi-strategy-discover/catalog.json"),
        os.path.expanduser("~/.claude/skills/senpi-strategy-discover/catalog.json"),
    ]
    return cands


def load_catalog(meta):
    """id → catalog record for every template strategy (its strategy.yaml facets, compiled by
    gen_catalog). OPTIONAL enrichment only — the universal mandate `description` comes from the runtime
    registry, not here; the catalog just adds template facets (archetype/belief_plain/…), keyed by
    skill_name. Local copy first (fresh, offline), then the remote catalog, then degrade to {} + a
    warning. Never raises. Returns (map, src)."""
    raw, src = None, None
    for p in _catalog_local_paths():
        try:
            if p and os.path.isfile(p):
                with open(p) as fh:
                    raw = json.load(fh)
                src = "local"
                break
        except Exception:  # noqa — a bad local copy shouldn't block the remote fallback
            continue
    if raw is None:
        try:
            import urllib.request
            with urllib.request.urlopen(CATALOG_URL, timeout=6) as r:
                raw = json.loads(r.read().decode("utf-8"))
            src = "remote"
        except Exception as e:  # noqa
            meta.setdefault("warnings", []).append(
                f"strategy catalog unavailable ({e}); template facets omitted — registry description still applies")
            return {}, None
    recs = raw.get("skills", raw) if isinstance(raw, dict) else raw
    out = {}
    for rec in (recs if isinstance(recs, list) else []):
        sid = rec.get("id") if isinstance(rec, dict) else None
        if sid:
            out[sid] = rec
    return out, src


# ──────────────────────────────────────────────────────────────── client
def _get_client():
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    from mcp_client import MCPClient
    return MCPClient()


class _FixtureClient:
    """Offline stand-in. Keys a call by (tool, strategy_wallet) or (tool, asset/dex) so a fixture can
    return per-wallet clearinghouse state. Falls back to the bare tool name."""
    def __init__(self, recorded):
        self._r = recorded

    def mcp_call(self, tool, timeout=12, **kw):
        if kw.get("simulation") is True:
            return self._r.get(f"{tool}::simulation")
        for keyer in ("strategy_wallet", "strategy_wallet_address", "trader_address", "strategyId", "asset"):
            if kw.get(keyer):
                k = f"{tool}::{str(kw[keyer]).lower()}"
                if k in self._r:
                    return self._r[k]
        if "dex" in kw:
            k = f"{tool}::{kw['dex']}"
            if k in self._r:
                return self._r[k]
        return self._r.get(tool)


# ──────────────────────────────────────────────────────────────── wallet discovery
USER_GET_ME_TIMEOUT_S = 22       # user_get_me now waits on moxie's saved-wallets read (MCP 20 s timeout)


def _read_me(client, meta):
    """ONE `user_get_me` per run, shared by the embedded-wallet read and the saved-wallets read.
    A failed read is {} + a warning — both readers then report unknown, never empty."""
    try:
        me = _ok(client.mcp_call("user_get_me", timeout=USER_GET_ME_TIMEOUT_S)) or {}
        return me if isinstance(me, dict) else {}
    except Exception as e:  # noqa
        meta.setdefault("warnings", []).append(f"user_get_me failed: {e}")
        return {}


# ── VENDORED Senpi main-wallet reader, byte-identical in senpi-portfolio/scripts/portfolio.py,
# ── senpi-improve-trades/scripts/review.py and quant-desk/scripts/addresses.py — skills install
# ── standalone, so none may import another. senpi-portfolio/tests/test_name_reader_parity.py fails
# ── the moment the copies drift: every skill values the main wallet with ONE rule, so their managed
# ── subtotals reconcile.
MAIN_WALLET_LABEL = "Senpi main wallet"
MAIN_WALLET_STABLES = ("USDC", "USDC.E", "USDT")


def _main_wallet_address(me):
    """The Senpi main (embedded) wallet's address from a `user_get_me` payload (outer `data` already
    stripped) — the first wallet whose `walletType` is "embedded". None when the payload names none."""
    if not isinstance(me, dict):
        return None
    user = me.get("user") if isinstance(me.get("user"), dict) else {}
    wallets = me.get("wallets") or user.get("wallets") or []
    for w in wallets if isinstance(wallets, list) else []:
        if not isinstance(w, dict):
            continue
        kind = w.get("walletType") if w.get("walletType") is not None else w.get("type")
        if str(kind if kind is not None else "").lower() == "embedded":
            return w.get("walletAddress") if w.get("walletAddress") is not None else w.get("address")
    return None


def _main_wallet_value(p):
    """The main wallet's idle cash from ONE `account_get_portfolio` payload (forceFetch, outer `data`
    stripped): perps USDC (`total_in_hyperliquid`) + Hyperliquid spot USDC + EVM stablecoins. None when
    the payload isn't a dict (a failed read — unknown, never $0); a dict reads its fields, 0 when absent.

    GetPortfolioV3 nests the fields under `portfolio`; the idle field is `total_in_hyperliquid` (the old
    `total_usdc_in_hyperliquid` is a harmless fallback); spot is NOT inside it (omitting it under-reports
    the idle by exactly the spot balance); a token row's USD value of exactly 0 is the API's
    zero-as-missing sentinel, so it falls back to `formattedBalance` × `tokenPriceInUSD` (a 0 price → 1)."""
    if not isinstance(p, dict):
        return None
    if isinstance(p.get("portfolio"), dict):
        p = p["portfolio"]

    def num(d, *keys, default=0.0):
        for k in keys:
            if isinstance(d, dict) and d.get(k) is not None:
                try:
                    return float(d[k])
                except (TypeError, ValueError):
                    continue
        return default

    out = {"idle_hl_usdc": num(p, "total_in_hyperliquid", "total_usdc_in_hyperliquid"),
           "spot_usd": num(p, "total_spot_usd_in_hyperliquid"), "evm_usdc": []}
    evm = 0.0
    for tb in p.get("token_balances") if isinstance(p.get("token_balances"), list) else []:
        if not isinstance(tb, dict):
            continue
        sym = tb.get("symbol") if tb.get("symbol") is not None else tb.get("tokenSymbol")
        if str(sym if sym is not None else "").upper() not in MAIN_WALLET_STABLES:
            continue
        amt = num(tb, "usdValue", "usd_value", "amountUsd", "balanceUsd", "balanceInUSD", "amount")
        if amt == 0.0:
            amt = num(tb, "formattedBalance", "amount") * (num(tb, "tokenPriceInUSD", default=1.0) or 1.0)
        chain = next((tb[k] for k in ("chain", "network", "chainName") if tb.get(k) is not None), "EVM")
        if amt:
            out["evm_usdc"].append({"chain": chain, "usd": round(amt, 2)})
            evm += amt
    out["idle_total"] = round(out["idle_hl_usdc"] + out["spot_usd"] + evm, 2)
    return out
# ── end main-wallet reader


def fetch_embedded(client, meta, me=None):
    """Main/embedded wallet idle cash — the ONLY truly-free pool. Real-time (forceFetch). `me` is the
    run's `user_get_me` payload (read here when not passed). Address and value come from the vendored
    main-wallet reader, the same one improve-trades and the quant desk value this wallet with."""
    out = {"address": None, "idle_hl_usdc": None, "evm_usdc": [], "spot_usd": None,
           "idle_total": None, "hl_withdrawable": None}
    if me is None:
        me = _read_me(client, meta)
    try:
        out["address"] = _main_wallet_address(me)
    except Exception as e:  # noqa
        meta.setdefault("warnings", []).append(f"user_get_me failed: {e}")

    try:
        # forceFetch=True → bypass the 12h HL cache. This is the cache-freshness guarantee.
        p = _ok(client.mcp_call("account_get_portfolio", forceFetch=True, strategyStatus="ALL", timeout=25)) or {}
    except Exception as e:  # noqa
        meta.setdefault("warnings", []).append(f"account_get_portfolio failed: {e}")
        return out, {}

    # `or {}` above keeps this skill's long-standing read: an empty reply reads its fields as 0
    out.update(_main_wallet_value(p))
    if isinstance(p.get("portfolio"), dict):
        p = p["portfolio"]
    # What Hyperliquid lets the main wallet withdraw now. idle_hl_usdc is its perps account value, which
    # includes margin in open positions; None (field absent or unreadable) is unknown, never $0.
    out["hl_withdrawable"] = _usd(p.get("funding_wallet_withdrawable"))
    portfolio_totals = {
        "total_balance_usd": _f(p, "total_balance_usd", default=None),
        "total_allocated_in_strategy": _f(p, "total_allocated_in_strategy", default=None),
        "total_withdrawable": _f(p, "total_withdrawable", default=None),
    }
    return out, portfolio_totals


# ──────────────────────────────────────────────────────────── saved wallets (read-only, never Senpi money)
EXTERNAL_STATE_TIMEOUT_S = 25    # moxie answers within ~6.5 s; the MCP's own moxie timeout is 20 s — wait past it
# Senpi-strategy facts that do not exist for a wallet the user trades by hand. Rendered "not applicable",
# never as a fault ("no DSL", "runtime not running", "drained").
EXTERNAL_NOT_APPLICABLE = ("dsl", "runtime_health", "mandate", "funded_drained", "telemetry")


def fetch_external(client, me, meta):
    """The user's SAVED wallets — the ones they added in Your wallets and trade themselves. Read-only:
    Senpi can analyze them and cannot place, change or cancel orders on them.

    Never part of the Senpi money map: nothing here enters `totals`, `exposure`, `signals` or
    `strategy_groups`, and `reconciles` stays Senpi-only (GetPortfolioV3 never counts them). Each
    wallet's `state` is `account_get_external_wallets`' object VERBATIM (camelCase, decimal strings,
    `positions[].protection` + `stopOrders`) — quoted, never re-derived.

    status "unavailable" (MCP couldn't load them, or an MCP too old to know) → wallets None: say you
    couldn't load them, never that there are none."""
    status, wallets = _external_wallets(me)
    out = {"status": status, "wallets": None}
    if status != EXTERNAL_OK:
        return out
    out["wallets"] = []
    if not wallets:
        return out
    states = None
    try:
        resp = _ok(client.mcp_call("account_get_external_wallets", timeout=EXTERNAL_STATE_TIMEOUT_S)) or {}
        rows = _field(resp, "external_wallets", default=None) if isinstance(resp, dict) else None
        if not isinstance(rows, list):
            raise ValueError("no external_wallets list in the response")
        states = {str(_field(r, "address", default="")).lower(): r.get("state")
                  for r in rows if isinstance(r, dict)}
    except Exception as e:  # noqa — the list stays; only the balances/positions become unknown
        meta.setdefault("warnings", []).append(
            f"account_get_external_wallets failed: {e}; saved wallets listed without state "
            f"(balances and positions unknown, not zero)")
    for w in wallets:
        st = states.get(w["address"]) if states is not None else None
        if not isinstance(st, dict):
            read = "unavailable"
        elif st.get("readError"):
            read = "error"
        else:
            read = "ok"
        out["wallets"].append(dict(w, kind="external", state_read=read,
                                   state=st if isinstance(st, dict) else None,
                                   not_applicable=list(EXTERNAL_NOT_APPLICABLE)))
    return out


def _no_strategy_path(strategies, saved):
    """True when the user has saved wallets and no Senpi strategy — the read is about wallets they
    trade by hand, so DSL / runtime / mandate / funded-drained / telemetry are not applicable and no
    strategy is pitched."""
    return not strategies and bool((saved or {}).get("wallets"))


# ──────────────────────────────────────────── the ONE wallet list (every wallet first-class, by value)
# Every wallet the user has — the Senpi main wallet, each Senpi strategy (ALL its wallets: a strategy is
# one row, never one row per sleeve) and each wallet they added — in ONE list ordered by value. Origin is
# the `kind` column (managed / read-only), never a rank and never a section break. The order and every
# total are computed HERE so the agent narrates an order it was given. The managed subtotal IS
# `totals.grand_total_usd` (same float, same rows): the money map's three buckets ride on it unchanged.
# Unknown is never zero: a wallet that couldn't load sorts last, is never summed, and the total names it.
KIND_MANAGED = "managed"
KIND_READ_ONLY = "read-only"
EMBEDDED_LABEL = MAIN_WALLET_LABEL
DEEP_DIVE_QUESTION = "Which one do you want me to go deeper on?"
BOOK_ORDER_RULE = "by value, largest first; ties by label, then address; a wallet that couldn't load last"
POSITIONS_SCOPE = "the Hyperliquid main and xyz dexes"
READ_ONLY_NOTE = ("read-only: the wallets you added. Senpi can analyze them and cannot trade them, so this "
                  "money is never idle, never deployable and never in the managed subtotal")
STRATEGY_DETAIL_COLUMNS = ["open_positions", "protected", "unrealized_pnl_usd"]


def _usd(v):
    """A dollar figure as a finite float rounded to cents, else None (unknown — never 0)."""
    n = _num(v)
    return round(n, 2) if n is not None and math.isfinite(n) else None


def _money_str(v):
    return f"${v:,.2f}"


def _embedded_row(embedded):
    emb = embedded or {}
    value = _usd(emb.get("idle_total"))
    return {"label": EMBEDDED_LABEL, "kind": KIND_MANAGED, "origin": "embedded",
            "address": emb.get("address"), "address_short": _short_wallet(emb.get("address")) or None,
            "value_usd": value, "loaded": value is not None,
            # no strategy trades from the main wallet: it holds the idle cash legs (perps + spot + EVM USDC)
            "holds": "cash", "not_applicable": ["open_positions", "protection", "pnl"]}


def _strategy_label(key, insts):
    """The group id (`cub`) for a packaged strategy; an ungrouped one (keyed by its own wallet) by its
    own name when it has one, else by its short wallet — never a 42-character address as a label."""
    if all(key != str(s.get("wallet")) for s in insts):
        return key
    s = insts[0]
    if s.get("name_source") in ("strategyName", "shortTraderAddress") and s.get("name"):
        return s.get("name")
    return f"strategy {_short_wallet(s.get('wallet'))}"


# ── VENDORED book group key — byte-identical in senpi-portfolio, senpi-improve-trades and quant-desk;
# pinned by senpi-portfolio/tests/test_name_reader_parity.py. Edit all three or none.
def _book_group_key(strat):
    """The book's key for a strategy's wallets — one Senpi strategy is ONE row, with all its wallets.

    The invariant it rests on: one package = one strategy. The deploy verb stamps `skillName = <package
    id>` on every wallet it creates and names each `<id>-<instance>` (bare `<id>` for one instance); a
    re-run ADOPTS the live wallet of that name instead of funding a second, and refuses a wallet stamped
    by another package. So a package's instances are its wallets, and they share this key. A fork is a
    new id, so a new row. A wallet created outside the deploy path has no stamp: nothing says which
    wallets are one strategy, so it is its own row. A duplicate wallet (a deploy race) carries the same
    stamp and lands on the SAME row as an extra wallet — visible in its wallet count, never a second
    strategy.

    The SAME key in every step and every skill: portfolio's `money` step reads no runtime registry (the
    fast slice), so there is no `profile.group` there — grouping by it made one strategy two rows, then
    one. `skill_name` (from strategy_list) is on every read."""
    if strat.get("skill_name"):
        return str(strat["skill_name"])
    return str(strat.get("wallet") or id(strat))
# ── end vendored book group key


def _strategy_rows(strategies, groups):
    """One row per Senpi strategy, summed across ALL its wallets (`_book_group_key` — one key in every
    step). `groups` is None on the `money` step, which reads no positions — those columns are then
    `not_read_this_step` (asked later), not unknown. A wallet whose clearinghouse read failed has no
    `account_value`: it is counted in `wallets_couldnt_load`, never summed as $0."""
    order, buckets = [], {}
    for s in (strategies or []):
        try:
            key = _book_group_key(s)
        except Exception:  # noqa — a malformed row must not sink the list
            key = str(s.get("wallet") or id(s))
        if key not in buckets:
            buckets[key] = []
            order.append(key)
        buckets[key].append(s)
    rows = []
    for key in order:
        insts = buckets[key]
        read = [s for s in insts if _usd(s.get("account_value")) is not None]
        value = round(sum(_usd(s.get("account_value")) for s in read), 2) if read else None
        row = {"label": _strategy_label(key, insts), "kind": KIND_MANAGED, "origin": "strategy",
               "strategy_group": key, "wallet_count": len(insts),
               "strategy_wallets": [{"name": s.get("name"), "wallet": s.get("wallet"),
                                     "wallet_short": _short_wallet(s.get("wallet")),
                                     "value_usd": _usd(s.get("account_value"))} for s in insts],
               "value_usd": value, "loaded": value is not None,
               "wallets_couldnt_load": len(insts) - len(read)}
        if groups is None:
            row.update({c: None for c in STRATEGY_DETAIL_COLUMNS})
            row["not_read_this_step"] = list(STRATEGY_DETAIL_COLUMNS)
            row["detail_step"] = "strategies"
        else:
            # rolled up over THIS row's wallets with group_strategies' own rules (all-protected, worst health,
            # realized summed over the wallets that read) — never looked up by a key the money step lacks
            row["open_positions"] = sum(len(s.get("positions") or []) for s in read) if read else None
            # the runtime-exit word for a Senpi strategy — never `protection` (that is live stops on a saved wallet)
            row["protected"] = _rollup_flag(insts, "protected")
            row["runtime_health"] = next((v for v in _GROUP_HEALTH_WORST_FIRST
                                          if any(s.get("runtime_health") == v for s in insts)), "unknown")
            row["unrealized_pnl_usd"] = (round(sum(_num(p.get("upnl")) or 0.0 for s in read
                                                   for p in (s.get("positions") or [])), 2) if read else None)
            realized = [_num((s.get("closed") or {}).get("realized_pnl")) for s in insts]
            realized = [v for v in realized if v is not None]
            row["realized_pnl_usd"] = round(sum(realized), 2) if realized else None
        rows.append(row)
    return rows


def _saved_rows(saved):
    """One row per wallet the user added. Every figure is quoted from its verbatim `state`; a wallet whose
    state couldn't be read is `loaded: false` with every column null."""
    rows = []
    for w in ((saved or {}).get("wallets") or []):
        st = w.get("state") if w.get("state_read") == "ok" and isinstance(w.get("state"), dict) else None
        value = _usd(st.get("totalValueUsd")) if st else None
        no_activity = bool(st and str(st.get("role") or "").upper() == "MISSING" and not value)
        if no_activity:
            value = 0.0      # the read succeeded and Hyperliquid has no account here: a real $0
        positions = st.get("positions") if st and isinstance(st.get("positions"), list) else None
        if value is None:
            positions = None
        protection = upnl = None
        if positions is not None:
            protection = {}
            for p in positions:
                k = str(p.get("protection")) if isinstance(p, dict) else "None"
                protection[k] = protection.get(k, 0) + 1
            vals = [_num(p.get("unrealizedPnlUsd")) if isinstance(p, dict) else None for p in positions]
            upnl = round(sum(vals), 2) if all(v is not None for v in vals) else None
        unpriced = st.get("unpricedCoins") if st else None
        rows.append({"label": w.get("label") or _short_wallet(w.get("address")),
                     "kind": KIND_READ_ONLY, "origin": "saved",
                     "address": w.get("address"), "address_short": _short_wallet(w.get("address")),
                     "value_usd": value, "loaded": value is not None,
                     "open_positions": len(positions) if positions is not None else None,
                     # live stops on the exchange (FULL / PARTIAL / NONE counts) — never `protected`
                     "protection": protection, "unrealized_pnl_usd": upnl,
                     "excludes_coins": list(unpriced) if isinstance(unpriced, list) and unpriced else [],
                     "no_hyperliquid_activity": no_activity, "positions_scope": POSITIONS_SCOPE,
                     "state_read": w.get("state_read"), "access": w.get("access"),
                     "not_applicable": list(EXTERNAL_NOT_APPLICABLE)})
    return rows


def _book_sort_key(row):
    v = row.get("value_usd")
    addr = row.get("address") or min((str(w.get("wallet") or "") for w in row.get("strategy_wallets") or []),
                                     default="")
    return (v is None, -(v or 0.0), str(row.get("label") or "").lower(), str(addr or "").lower())


def _join(parts):
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]


def _deep_dive_worthy(row):
    """A row the deep-dive question offers: something to go deeper on — a non-zero value, an open
    position, or a value that couldn't load (unknown is never "nothing there"). A read $0 with no open
    position (an empty Senpi main wallet, a saved wallet with no Hyperliquid activity) is still a row of
    the list, never an option of the question."""
    v = row.get("value_usd")
    return v is None or v != 0 or bool(row.get("open_positions"))


def build_book(embedded, strategies, saved, totals, groups=None, strategies_unreadable=False):
    """`book` — the ONE wallet list + the one book total. `totals` is this step's Senpi money map;
    `managed_usd` is its `grand_total_usd`, exactly. Additive: nothing here feeds back into `totals`.
    `strategies_unreadable`: strategy_list itself failed, so the managed subtotal is the Senpi main wallet
    only — said on the line and in `excludes`, never presented as the whole managed side."""
    rows = [_embedded_row(embedded)] + _strategy_rows(strategies, groups) + _saved_rows(saved)
    rows.sort(key=_book_sort_key)
    saved_ok = (saved or {}).get("status") == EXTERNAL_OK
    managed = totals.get("grand_total_usd")
    ro_rows = [r for r in rows if r["kind"] == KIND_READ_ONLY]
    ro_loaded = [r for r in ro_rows if r["loaded"]]
    # None = unknown, never 0: the saved-wallets read failed, or not one of the saved wallets loaded
    read_only = (round(sum(r["value_usd"] for r in ro_loaded), 2)
                 if saved_ok and (ro_loaded or not ro_rows) else None)
    total = round((managed or 0.0) + (read_only or 0.0), 2)
    # what the total leaves out: every wallet that couldn't load (a strategy's unread sleeve by its name),
    # the saved-wallets read when it failed, and every coin a saved wallet could not price
    excluded = []
    for r in rows:
        if r["origin"] == "strategy" and r["wallets_couldnt_load"]:
            excluded += [str(w.get("name") or w.get("wallet_short")) for w in r["strategy_wallets"]
                         if w.get("value_usd") is None]
        elif not r["loaded"]:
            excluded.append(str(r["label"]))
    coins = sorted({c for r in rows for c in (r.get("excludes_coins") or []) if isinstance(c, str)})
    parts = []
    if strategies_unreadable:
        parts.append("your Senpi strategies (couldn't be read)")
    if excluded:
        parts.append(f"{len(excluded)} wallet{'s' if len(excluded) != 1 else ''} that couldn't load "
                     f"({', '.join(excluded)})")
    if not saved_ok:
        parts.append("the wallets you added (couldn't load them)")
    if coins:
        parts.append(f"{', '.join(coins)} (no price)")
    excludes_note = f"total excludes {_join(parts)}" if parts else None
    reconciles = totals.get("reconciles")
    if strategies_unreadable:
        # the strategy buckets are unknown, not $0 — the managed figure is the main wallet alone
        line = (f"Book total {_money_str(total)} — managed by Senpi {_money_str(managed or 0.0)} "
                f"(your {EMBEDDED_LABEL} only — your Senpi strategies couldn't be read)")
    else:
        line = (f"Book total {_money_str(total)} — managed by Senpi {_money_str(managed or 0.0)} "
                f"(idle in your {EMBEDDED_LABEL} {_money_str(totals.get('idle_in_embedded') or 0.0)} · "
                f"idle in strategies {_money_str(totals.get('idle_in_strategies') or 0.0)} · "
                f"deployed in positions {_money_str(totals.get('deployed_in_positions') or 0.0)})")
    hl_withdrawable = (embedded or {}).get("hl_withdrawable")
    if hl_withdrawable is not None:
        line += (f" · {_money_str(hl_withdrawable)} withdrawable from Hyperliquid in your {EMBEDDED_LABEL} "
                 f"(not its perps account value, not its EVM USDC)")
    # the read-only clause: omitted when there are no saved wallets (nothing to say); "unknown" when none
    # loaded; "N of M" when only some did. An unavailable read is said in the excludes note instead.
    if saved_ok and ro_rows:
        if read_only is None:
            line += " · read-only unknown"
        else:
            count = (f"{len(ro_loaded)} of {len(ro_rows)} wallets you added" if len(ro_loaded) < len(ro_rows)
                     else "wallets you added")
            line += f" · read-only {_money_str(read_only)} ({count} — Senpi cannot trade or deploy it)"
    if excludes_note:
        line += f" · {excludes_note}"
    if reconciles is False:
        line += " · the managed figures do not reconcile (see meta.warnings) — re-run before quoting this total"
    return {
        "order_rule": BOOK_ORDER_RULE,
        "wallets": rows,
        "totals": {
            "total_usd": total,
            "managed_usd": managed,               # == totals.grand_total_usd, by construction
            "managed_breakdown": {k: totals.get(k) for k in
                                  ("idle_in_embedded", "idle_in_strategies", "deployed_in_positions",
                                   "reconciles")},
            # False = strategy_list failed: managed_usd is the Senpi main wallet only (said on the line)
            "managed_complete": not strategies_unreadable,
            # None = unknown, never 0: the saved-wallets read failed, or none of the saved wallets loaded
            "read_only_usd": read_only,
            "read_only_wallets": ({"total": len(ro_rows), "loaded": len(ro_loaded)} if saved_ok
                                  else {"total": None, "loaded": None}),
            "read_only_note": READ_ONLY_NOTE,
            "excludes": {"wallets": excluded, "coins": coins, "saved_wallets_unavailable": not saved_ok,
                         "strategies_unreadable": bool(strategies_unreadable)},
            "excludes_note": excludes_note,
            "line": line,
        },
        # only rows with something to go deeper on (`_deep_dive_worthy`), in the list's order
        "deep_dive": {"offer": sum(1 for r in rows if _deep_dive_worthy(r)) > 1, "question": DEEP_DIVE_QUESTION,
                      "order": [r["label"] for r in rows if _deep_dive_worthy(r)]},
    }




def _strategy_rows_of(sl):
    return sl if isinstance(sl, list) else _field(sl, "strategies", "data", default=[])


def _live_rows(sl):
    """The live `strategy_list` rows, never a simulation's: a row marked `simulation: true` belongs to the
    simulations section, and its money is never live money."""
    return [s for s in (_strategy_rows_of(sl) or []) if not (isinstance(s, dict) and s.get("simulation") is True)]


def _sim_label(s):
    """The name the user knows a simulation by, as Your strategies shows it: "hawk aggressive" from its
    `identity` (group name, variation label), or None when it carries neither."""
    ident = s.get("identity") if isinstance(s.get("identity"), dict) else {}
    group = (ident.get("group") or {}).get("name") if isinstance(ident.get("group"), dict) else None
    label = (ident.get("variant") or {}).get("label") if isinstance(ident.get("variant"), dict) else None
    return " ".join(str(p).strip() for p in (group, label) if isinstance(p, str) and p.strip()) or None


def fetch_simulations(client):
    """Simulations, read with their OWN `strategy_list {simulation: true}` call and kept apart from live:
    never in `strategies`, the book, the totals or any reconcile. `status` says what the read proved:
      ok          — the MCP routes simulations; `strategies` holds the rows marked `simulation: true`
      unproven    — the reply carried no `simulation_routing: true` (an MCP with no simulation router answers
                    with live rows), so nothing from it is shown
      unavailable — the call failed (`SIMULATION_UNAVAILABLE`, transport); `reason` quotes it
    Neither failure touches the live part. Each simulation's simulated money comes from its own
    `strategy_get_clearinghouse_state`, which the MCP routes by the simulation wallet address."""
    try:
        raw = client.mcp_call("strategy_list", status=["ACTIVE"], simulation=True, timeout=20)
    except Exception as e:  # noqa — a failed simulation read leaves the live part intact
        return {"status": "unavailable", "strategies": [], "reason": str(e), "warnings": []}
    if isinstance(raw, dict) and raw.get("success") is False:
        err = raw.get("error") or {}
        reason = f"{err.get('code')}: {err.get('message')}" if isinstance(err, dict) else str(err)
        return {"status": "unavailable", "strategies": [], "reason": reason, "warnings": []}
    data = _ok(raw)
    if not (isinstance(data, dict) and data.get("simulation_routing") is True):
        return {"status": "unproven", "strategies": [], "warnings": [],
                "reason": "strategy_list {simulation: true} was answered without simulation_routing: true"}
    sims, local = [], {"warnings": []}
    for s in (_field(data, "strategies", default=[]) or []):
        if not (isinstance(s, dict) and s.get("simulation") is True):
            continue
        wallet = _field(s, "strategyWalletAddress", "strategy_wallet_address", "walletAddress")
        if not wallet:
            continue
        name, name_source = _strategy_name_and_source(s)
        meta_obj = _field(s, "strategyMetadata", "metadata")
        skill_name = _field(meta_obj, "skillName", "skill_name") if isinstance(meta_obj, dict) else None
        sims.append({"name": name, "name_source": name_source, "label": _sim_label(s),
                     "skill_name": skill_name or _field(s, "skillName", "skill_name", "skill"),
                     "wallet": wallet, "strategy_id": _field(s, "id", "strategyId", "strategy_id"),
                     "status": _field(s, "status", default="ACTIVE"),
                     "budget": _f(s, "totalFunded", "total_funded", "initialBudget", default=None)})
    sims = [_hydrate_money(client, s, local) for s in sims]
    return {"status": "ok", "strategies": sims, "warnings": sorted(local["warnings"])}


def _simulations_from_state(client, state):
    sims = state.get("simulations")
    if not (isinstance(sims, dict) and "status" in sims):
        sims = fetch_simulations(client)
        state["simulations"] = sims
    return sims


def fetch_strategies(client, meta):
    """Live per-strategy state: enumerate strategies, then clearinghouse state per wallet (real-time,
    both DEXes). withdrawable = free margin idle IN that strategy; positions = deployed."""
    try:
        sl = _ok(client.mcp_call("strategy_list", status=["ACTIVE"], timeout=20))
    except Exception as e:  # noqa
        meta.setdefault("warnings", []).append(f"strategy_list failed: {e}")
        meta["strategy_list_failed"] = True     # unknown, never "no strategies" (no_strategy_path, book)
        return []
    rows = _live_rows(sl)
    # UNIVERSAL source of "what it does / how it works": the descriptor the RUNTIME renders for each
    # runtime it has, keyed by wallet — works for user-authored strategies, not just catalog templates.
    # THREE NONES when the read failed: every field below then reports null, never a reassuring value.
    descriptors, runtime_id_map, runtime_statuses = load_runtime_registry(meta)
    read_ok = descriptors is not None
    meta["registry_source"] = "runtime-cli" if read_ok else None
    # OPTIONAL template enrichment (archetype/belief_plain/…), keyed by skill_name.
    catalog, catalog_src = load_catalog(meta)
    meta["catalog_source"] = catalog_src
    strategies = []
    for s in (rows or []):
        wallet = _field(s, "strategyWalletAddress", "strategy_wallet_address", "walletAddress")
        if not wallet:
            continue
        # Attribution: the package a strategy was deployed under. Lives in strategyMetadata.skillName/
        # skillVersion (set by strategy_create_custom_strategy's skillName arg), with flat fallbacks.
        skill_name, skill_version = None, None
        meta_obj = _field(s, "strategyMetadata", "metadata")
        if isinstance(meta_obj, dict):
            skill_name = _field(meta_obj, "skillName", "skill_name")
            skill_version = _field(meta_obj, "skillVersion", "skill_version")
        if not skill_name:
            skill_name = _field(s, "skillName", "skill_name", "skill")
        if not skill_version:
            skill_version = _field(s, "skillVersion", "skill_version")
        wl = str(wallet).lower()
        desc = descriptors.get(wl) if read_ok else None
        rt_status = runtime_statuses.get(wl) if read_ok else None
        # UNIVERSAL profile: the descriptor's `description` (keyed by wallet) is the load-bearing "what it
        # does / how it works" — present for user-authored strategies too. Catalog facets enrich templates
        # only. Merged into a single `profile`; None only if BOTH are absent.
        registry_prof = _profile_from_descriptor(desc)
        catalog_facets = _catalog_facets(catalog.get(skill_name) if skill_name else None)
        profile = _merge_profile(registry_prof, catalog_facets)
        # MIRROR / copy-trade strategies (`strategy_create`, via senpi-trade) run WITHOUT a runtime — they
        # follow the copied trader's positions AND exits, and carry their OWN risk config (multiplier +
        # strategy-level SL/TP). The runtime questions below (registered / not_running / running_blind /
        # DSL-protected) do NOT apply to them; answering them False would misread an intentional copy-trade
        # as a broken, unprotected custom strategy — the senpi-trade → portfolio blind spot this fixes.
        strategy_type = str(_field(s, "strategyType", "strategy_type", default="") or "")
        is_mirror = strategy_type.upper() == "MIRROR"
        short_trader = _first_written(s, "shortTraderAddress", "short_trader_address")
        # Registered per the runtime itself. None ⇒ we could not ask — never False, which reads as
        # "we checked and there is nothing", a claim no failed read has earned. PRESENCE-based, not
        # descriptor-based: a registered runtime whose YAML the engine couldn't render is still RUNNING.
        runtime_registered = (wl in descriptors) if read_ok else None
        # ACTIVE + funded + attributed, with no runtime behind it: the trap that let a user think a
        # funded-but-never-registered strategy was live and protected. Unanswerable ⇒ None.
        not_running = (bool(skill_name) and runtime_registered is False) if read_ok else None
        # Up, and structurally unable to produce entry signals. Invisible on this surface before now.
        # Tri-state for the same reason every field here is: a registered runtime whose inventory row
        # carried NO status was never checked, and False there would claim "we checked, and it can
        # enter positions" — the reassuring answer, which is what a dropped field must never buy.
        if not read_ok:
            running_blind = None
        elif not runtime_registered:
            running_blind = False        # no runtime at all — `not_running` carries that, not this
        elif rt_status is None:
            running_blind = None         # listed, but it did not say
        else:
            running_blind = RUNTIME_BLIND_MARK in rt_status.upper()
        # PROTECTED — from an exit the ENGINE read in the deployed runtime.yaml (`descriptor.hasExit`, the
        # engine's own funding-gate predicate). The presence of a skillName stamp is ATTRIBUTION, not
        # protection, and asserting it as DSL protection is what this field did on every real host.
        if not read_ok:
            protected = None
        elif not_running:
            protected = False
        else:
            protected = bool(desc and desc.get("hasExit"))
        if is_mirror:
            # N/A, not False — a mirror has no runtime; False here reads as "we checked, and it's broken/naked".
            runtime_registered = not_running = running_blind = protected = None
        name, name_source = _strategy_name_and_source(s)
        if is_mirror and name_source != "strategyName" and short_trader:
            name, name_source = f"copy of {short_trader}", "shortTraderAddress"   # a mirror has no name of its own
        strategies.append({
            "name": name,
            # WHICH field named it: "strategyName" = its own name; "tradingStrategyName"/"name" = the
            # package id standing in; None = unnamed, `name` is the "strategy" placeholder.
            "name_source": name_source,
            "wallet": wallet,
            # strategyId — needed for the live per-position DSL/ratchet lookup (ratchet_stop_list keys
            # on strategyId + wallet). Kept off the presentation surface; used only by hydrate().
            "strategy_id": _field(s, "id", "strategyId", "strategy_id"),
            "status": _field(s, "status", default="ACTIVE"),
            "total_funded": _f(s, "totalFunded", "total_funded", default=None),
            "total_withdrawn": _f(s, "totalWithdrawn", "total_withdrawn", default=None),
            "skill_name": skill_name,
            "skill_version": skill_version,
            # PROTECTED — an exit the ENGINE read in the deployed runtime.yaml. True | False | None
            # (null = the runtime read failed; we could not check, so nothing here is claimed).
            "protected": protected,
            "runtime_registered": runtime_registered,   # True | False | None (null — could not ask)
            "not_running": not_running,                  # ACTIVE + funded skill strategy, no runtime → dead
            "running_blind": running_blind,              # up, but with NO entry scanners — cannot enter
            # COPY-TRADE / MIRROR: `strategy_kind` "mirror" (else "custom"). A mirror follows `mirror_of`'s
            # book + exits and carries its OWN risk levers (multiplier + strategy-level SL/TP) — NOT a DSL
            # runtime. For a mirror the runtime flags above are null (N/A); judge it on these fields instead.
            "strategy_kind": "mirror" if is_mirror else "custom",
            "mirror_of": short_trader if is_mirror else None,          # the copied OG (masked) — its name + risk anchor
            "mirror_multiplier": _f(s, "mirrorMultiplier", "mirror_multiplier", default=None) if is_mirror else None,
            "stop_loss_pct": _f(s, "stopLossPercentage", "stop_loss_percentage", default=None) if is_mirror else None,
            "take_profit_pct": _f(s, "takeProfitPercentage", "take_profit_percentage", default=None) if is_mirror else None,
            # The strategy's declared job — `profile.description` from the descriptor the RUNTIME
            # rendered for it, plus optional catalog facets. The yardstick to judge it against.
            "profile": profile,
        })

    # Where did the strategies' profiles come from, in aggregate: registry / catalog / mixed / None.
    prof_srcs = {s["profile"]["source"] for s in strategies if s.get("profile")}
    if not prof_srcs:
        meta["profile_source"] = None
    elif prof_srcs <= {"registry"}:
        meta["profile_source"] = "registry"
    elif prof_srcs <= {"catalog"}:
        meta["profile_source"] = "catalog"
    else:
        meta["profile_source"] = "mixed"

    def hydrate(strat):
        try:
            ch = _ok(client.mcp_call("strategy_get_clearinghouse_state", strategy_wallet=strat["wallet"], timeout=20))
        except Exception as e:  # noqa
            meta.setdefault("warnings", []).append(f"clearinghouse {strat['wallet'][:8]} failed: {e}")
            return strat
        dex_av, dex_wd, positions = {}, {}, []
        for dex in ("main", "xyz"):
            d = _field(ch, dex, default={}) if isinstance(ch, dict) else {}
            ms = _field(d, "marginSummary", "margin_summary", default={}) or {}
            dex_av[dex] = _f(ms, "accountValue", "account_value", default=0.0)
            dex_wd[dex] = _f(d, "withdrawable", default=0.0)
            for ap in (_field(d, "assetPositions", "asset_positions", default=[]) or []):
                pos = _field(ap, "position", default=ap) or {}
                szi = _f(pos, "szi", "size", default=0.0)
                if szi == 0:
                    continue
                lev = pos.get("leverage") or {}
                positions.append({
                    "asset": _field(pos, "coin", "asset"),
                    "dex": dex,
                    "direction": "long" if szi > 0 else "short",
                    "leverage": _f(lev, "value", default=None) if isinstance(lev, dict) else _num(lev),
                    "notional": round(abs(_f(pos, "positionValue", "position_value", default=0.0)), 2),
                    "margin": round(_f(pos, "marginUsed", "margin_used", default=0.0), 2),
                    "entry_px": _f(pos, "entryPx", "entry_px", default=None),
                    "upnl": round(_f(pos, "unrealizedPnl", "unrealized_pnl", default=0.0), 2),
                    "return_on_equity_pct": round(_f(pos, "returnOnEquity", "return_on_equity", default=0.0) * 100, 2),
                    "liq_px": _f(pos, "liquidationPx", "liquidation_px", default=None),
                })
        # CRITICAL — main and xyz are two VIEWS of ONE wallet, not separate pools. `withdrawable` is
        # the SHARED idle collateral, mirrored identically in both views — count it ONCE (max == either).
        # Each view's accountValue = shared idle + that DEX's own position equity (margin + uPnL), so:
        #   wallet_value = main.av + xyz.av − shared_idle   (subtract the duplicated base exactly once)
        # Summing av (or summing withdrawable) double-counts the shared collateral — the bug this fixes.
        shared_idle = max(dex_wd.get("main", 0.0), dex_wd.get("xyz", 0.0))
        deployed = sum(max(0.0, dex_av.get(dex, 0.0) - shared_idle) for dex in ("main", "xyz"))
        strat["idle_withdrawable"] = round(shared_idle, 2)         # shared free margin (counted once)
        strat["deployed"] = round(deployed, 2)                     # position equity across BOTH dexes
        strat["account_value"] = round(shared_idle + deployed, 2)  # = main.av + xyz.av − shared_idle
        strat["position_margin"] = round(sum(p["margin"] for p in positions), 2)   # initial margin detail
        strat["positions"] = positions
        # RECONCILE status vs live wallet — the clearinghouse is the TRUTH, `status` is not. `strategy_list`
        # can report a just-closed strategy as ACTIVE (the status lags the close). A $0 account value with
        # NO positions AND NO idle is an EMPTY wallet: the strategy was CLOSED/DRAINED (funds returned to
        # the embedded wallet) or never funded. Flag it so the narrator never presents `total_funded` as
        # live/idle/reserved capital and never counts a ghost as a live strategy. (A FLAT sleeve merely
        # waiting for a signal still holds idle margin → account_value > 0 → NOT flagged empty.)
        tf, tw = strat.get("total_funded"), strat.get("total_withdrawn")
        strat["empty"] = (strat["account_value"] <= 0.01 and strat["idle_withdrawable"] <= 0.01 and not positions)
        if strat["empty"]:
            drained = bool(tf and tf > 0 and tw is not None and tw >= tf - 0.01)
            strat["empty_reason"] = "closed_or_drained" if drained else "unfunded"
        # LIVE per-position DSL/ratchet tier — read-guarded + fail-open. Attaches a `dsl` object to each
        # open position (armed → tier/lock; sub-Tier-1, incl. a tier -1 record → "protected from entry,
        # ratchet arms at +X%" for a runtime ladder; no ladder → never "protected" off the ratchet alone).
        # NEVER leaves a runtime-ladder position looking "unprotected." (See attach_position_dsl.)
        attach_position_dsl(client, strat, meta)
        strat["closed"] = fetch_closed(client, strat["wallet"], meta)
        return strat

    try:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=6) as ex:
            strategies = list(ex.map(hydrate, strategies))
    except Exception:  # noqa
        strategies = [hydrate(s) for s in strategies]
    # TELEMETRY LIVENESS — for each strategy WITH a registered runtime, ask the runtime itself (senpi
    # status) whether it's actually healthy, not just registered. runtime_health:
    #   unverified  — the runtime read FAILED; we could not ask ANY of it (never say running/protected)
    #   not_running — the read succeeded and there is no runtime behind an ACTIVE + funded strategy
    #   degraded    — up but broken: no entry scanners, stopped, or the runtime reports unhealthy
    #                 (>=2 consecutive scan errors)
    #   recovering  — the runtime's own "degraded": the LAST scan errored, once. It clears on the next
    #                 successful tick. Not a fault, and not a reason to alarm a user whose strategy is
    #                 opening and closing positions
    #   live        — registered and the runtime reports itself healthy. Only this earns "running"
    #   unknown     — NOT PROVEN LIVE (telemetry unavailable, or the runtime won't vouch for it yet)
    # Fail-open + short-circuited by _telemetry_dead; sequential (few per user).
    for s in strategies:
        if s.get("strategy_kind") == "mirror":
            s["runtime_health"] = "mirror"         # copy-trade: no runtime BY DESIGN — the runtime flags are N/A,
            #                                        not "broken"; judge it on mirror_of + multiplier + SL/TP
        elif s.get("runtime_registered") is None:
            s["runtime_health"] = "unverified"     # the read failed — nothing below was ever asked
        elif s.get("not_running"):
            s["runtime_health"] = "not_running"
        elif s.get("running_blind"):
            s["runtime_health"] = "degraded"       # up, and structurally unable to enter a position
        elif s.get("running_blind") is None:
            # Registered, but the inventory carried no status for it: we do not know whether it can
            # enter a position at all, so telemetry's "healthy" cannot make this row read 'live'.
            s["runtime_health"] = "unknown"
        elif s.get("runtime_registered") is not True:
            s["runtime_health"] = "unknown"        # unattributed strategy with no runtime (e.g. copy-trade)
        elif str(runtime_statuses.get(str(s.get("wallet")).lower(), "")).lower().startswith("stopped"):
            s["runtime_health"] = "degraded"       # the inventory itself says the process is stopped
        else:
            rid = runtime_id_map.get(str(s.get("wallet")).lower())
            doc = _fetch_runtime_status(rid, meta) if rid else None
            s["runtime_health"] = _liveness_from_status(doc)
            reasons = _scanner_reasons(doc)
            if reasons:
                s["runtime_reason"] = "; ".join(reasons)   # the runtime's own words — quote them
            # A second fact off the same document, never a downgrade of the first (see the reader).
            s["risk_pause"] = _risk_pause_from_status(doc)
    for s in strategies:
        s.setdefault("risk_pause", None)     # mirror / unverified / not_running rows: not asked, not paused
    paused = [s["name"] for s in strategies if s.get("risk_pause")]
    if paused:
        meta["paused_by_risk_gate"] = paused
    # Roll up any strategy reported ACTIVE but holding $0 (empty wallet) — status/clearinghouse mismatch.
    dormant = [s["name"] for s in strategies if s.get("empty")]
    if dormant:
        meta["dormant_active"] = dormant
        meta.setdefault("warnings", []).append(
            f"{len(dormant)} strategy(ies) report status ACTIVE but hold $0 (empty wallet) — likely just "
            f"closed, funds returned to embedded (or never funded): {', '.join(str(d) for d in dormant)}")
    # Roll up any ACTIVE + funded strategy with NO runtime registered — status says ACTIVE but there is no
    # runtime, so it is NOT running: no scanner, no DSL, no guardrails. The "ACTIVE record ≠ live runtime"
    # trap — must be surfaced as unprotected/not-running, never as "alive and waiting".
    not_running = [s["name"] for s in strategies if s.get("not_running")]
    if not_running:
        meta["not_running"] = not_running
        meta.setdefault("warnings", []).append(
            f"{len(not_running)} strategy(ies) show status ACTIVE but have NO runtime registered — NOT "
            f"running: no scanner, no DSL, no guardrails despite 'ACTIVE'. Report as UNPROTECTED / not "
            f"running, never as live or 'waiting for a setup': {', '.join(str(n) for n in not_running)}. "
            f"Confirm + fix with senpi-strategy-ops `status.py <id>` (then close.py → redeploy).")
    # Up, and CANNOT ENTER: the runtime reports `running — NO ENTRY SCANNERS`. Broken wiring, not a quiet
    # market — a strategy that will never take a position no matter what its scanners would have found.
    # Kept out of the degraded roll-up below so the cause the agent relays is the real one.
    blind = [s["name"] for s in strategies if s.get("running_blind")]
    if blind:
        meta["running_blind"] = blind
        meta.setdefault("warnings", []).append(
            f"{len(blind)} strategy(ies) are RUNNING WITH NO ENTRY SCANNERS — the runtime is up but has no "
            f"scanner wired to produce entry signals, so it can never open a position (this is broken "
            f"wiring, NOT 'waiting for a setup'): {', '.join(str(b) for b in blind)}. Confirm + fix with "
            f"senpi-strategy-ops `status.py <id>` (then close.py → redeploy).")
    # Registered but telemetry says the runtime is DEGRADED/unhealthy — running, but not cleanly (scanner
    # erroring, monitor stalled, etc.). Distinct from not_running (no runtime) and from live (healthy).
    degraded = [s["name"] for s in strategies
                if s.get("runtime_health") == "degraded" and not s.get("running_blind")]
    degraded_text = ", ".join(
        f"{s['name']} ({s['runtime_reason']})" if s.get("runtime_reason") else str(s["name"])
        for s in strategies if s.get("runtime_health") == "degraded" and not s.get("running_blind"))
    if degraded:
        meta["degraded_runtimes"] = degraded
        meta.setdefault("warnings", []).append(
            f"{len(degraded)} strategy(ies) have a runtime the engine reports UNHEALTHY (degraded) — two or more "
            f"consecutive scan errors, not a blip. Confirm the cause with senpi-strategy-ops "
            f"`status.py <id>` (runtime verdict + position count; `senpi scanner -r <rt>` for health/alive/errors): "
            f"{degraded_text}. A reason in parentheses is the runtime's own words (a crash-loop cause or the scanner's "
            f"last tick error) — tell the user that, in those words, before anything else; call it a crash loop "
            f"only when it says crashes.")
    # NOT a warning: one errored tick that the next successful one clears. Carried so the narration can
    # mention it if the user asks, never so it can be read back as a fault on a strategy that is trading.
    recovering = [s["name"] for s in strategies if s.get("runtime_health") == "recovering"]
    if recovering:
        meta["recovering_runtimes"] = recovering
    # RECENCY — the newest CLOSE per strategy, with its age. This is the last CLOSE, not the last
    # activity: a clearinghouse position carries no open time, so an entry taken since it is invisible.
    # A strategy with NO close on record is never flagged — `strategy_list` carries no creation date, so
    # "never closed" cannot be told apart from "deployed ten minutes ago".
    quiet = []
    for s in strategies:
        c = s.get("closed") if isinstance(s.get("closed"), dict) else {}
        s["last_close_utc"] = c.get("closed_record_newest_utc")
        s["hours_since_last_close"] = h = _age_hours(s["last_close_utc"])
        if h is not None and h >= QUIET_AFTER_HOURS and not s.get("empty"):
            quiet.append({"name": s.get("name"), "hours": h, "holding": len(s.get("positions") or [])})
    # Data, NOT a `meta.warnings` line: warnings are this file's fault channel (degraded, not running,
    # a failed read), and a slow-clock sleeve holding a book for days is working as designed. A warning
    # that is usually benign is one people learn to skip. SKILL.md says when it is worth narrating.
    if quiet:
        meta["quiet_strategies"] = quiet
    return strategies


def _closed_direction(row):
    """Side of a CLOSED trade, read only from a side label on the row. The real `discovery_get_trader_history`
    row labels the side in `type` ("Close Long" / "Close Short") and carries an UNSIGNED at-close `szi` —
    positive on a closed short too — so the sign of the size says nothing about the side. The label is on
    every row the feed returns. A label in `dir` / `side` / `direction` / `positionSide` / `type` containing
    "long" or "short" (any case) decides it, and nothing else is read: not the size's sign, not realized PnL
    against the price move, not a buy / sell side (on a closed row that can be the closing fill, which is the
    opposite side). No label → None, and the row counts as `unknown_side`."""
    for name in ("dir", "side", "direction", "positionSide", "type"):
        label = str(_field(row, name, default="") or "").strip().lower()
        if "short" in label:
            return "short"
        if "long" in label:
            return "long"
    return None


def _utc_iso(ts):
    """An epoch timestamp as `YYYY-MM-DDTHH:MM:SSZ` (UTC), or None when it does not read as one. The
    trader-history `closeTime` is epoch SECONDS; a value of 1e12 or more is MILLISECONDS (the same cut as
    senpi-improve-trades' `_ms`). Only a 10-digit second (2001-2286) is a date: text, zero, a negative
    or a number of any other size is None, never a date made up from it."""
    n = _num(ts)
    if n is None:
        return None
    secs = n / 1000.0 if n >= 1e12 else n
    if not 1e9 <= secs < 1e10:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(secs))


def _age_hours(iso):
    """Whole hours between a `_utc_iso` stamp and now, or None when it does not read as one.
    `timegm` (not `mktime`) because the stamp is UTC and the host's local zone must not shift it.
    An unparseable stamp is "cannot tell" → None, never an age invented from it."""
    if not isinstance(iso, str):
        return None
    try:
        secs = calendar.timegm(time.strptime(iso, "%Y-%m-%dT%H:%M:%SZ"))
    except Exception:  # noqa — bad stamp in, None out
        return None
    return max(0, int((time.time() - secs) // 3600))


def fetch_closed(client, wallet, meta):
    """Read-guarded closed-position ledger for a strategy wallet: total realized PnL, the record over the
    whole pull (winners / losers / win rate / longs / shorts) + a short list of recent closed trades.
    The record is printed so the narration quotes it — `recent[]` is the last few trades, and a win rate
    or a long/short split read off it is a guess. Extraction matches the real `discovery_get_trader_history` shape
    (senpi://guides/trader-closed-positions): a `closedPositions[]` of records with `coin`, the side labelled
    in `type` ("Close Long" / "Close Short") beside an UNSIGNED at-close `szi`, string `realizedPnl`,
    `closeTime`, `entryPx`/`exitPx`. The side is read by `_closed_direction`, never off the sign of `szi`.
    Each close is dated in UTC (`closed_at_utc`) and `closed_record_newest_utc` is the newest close the
    record holds: the record is ingested after the fact, so a close can be missing from it for hours.
    Fails OPEN — any read/parse error → empty closed block + a meta.warning, never crashes."""
    empty = {"realized_pnl": None, "trade_count": None, "winners": None, "losers": None, "win_rate_pct": None,
             "longs": None, "shorts": None, "unknown_side": None, "closed_record_newest_utc": None, "recent": []}
    try:
        h = _ok(client.mcp_call("discovery_get_trader_history", trader_address=wallet,
                                sort_by="CLOSED_TIME", sort_direction="DESC",
                                limit=CLOSED_HISTORY_PULL, timeout=20))
    except Exception as e:  # noqa
        meta.setdefault("warnings", []).append(f"trader_history {wallet[:8]} failed: {e}")
        return empty
    if h is None:
        # _ok returns None on an explicit success:false envelope
        meta.setdefault("warnings", []).append(f"trader_history {wallet[:8]} returned no data")
        return empty
    rows = h if isinstance(h, list) else _field(h, "closedPositions", "closed_positions", "positions", default=[])
    if not isinstance(rows, list):
        rows = []
    realized_total = 0.0
    winners = losers = longs = shorts = unknown_side = 0
    parsed = 0                   # the denominator is the rows actually read, never len(rows)
    undated = 0
    newest = None
    recent = []
    for p in rows:
        if not isinstance(p, dict):
            continue
        parsed += 1
        pnl = _f(p, "realizedPnl", "realized_pnl", default=0.0)   # often a string → _f coerces
        realized_total += pnl
        side = _closed_direction(p)
        close_raw = _field(p, "closeTime", "closed_time", "closeTimeMs")
        closed_at = _utc_iso(close_raw)
        if closed_at is None:
            undated += 1
        elif newest is None or closed_at > newest:    # same-width ISO strings sort in time order
            newest = closed_at
        if pnl > 0:
            winners += 1
        elif pnl < 0:
            losers += 1              # a flat close counts as neither, so winners + losers <= trade_count
        if side == "long":
            longs += 1
        elif side == "short":
            shorts += 1
        else:
            unknown_side += 1        # None = nothing on the row reads as a side, and the gap stays visible
        if len(recent) < CLOSED_HISTORY_CAP:
            recent.append({
                "asset": _field(p, "coin", "coinDisplayName", "asset"),
                "direction": side,
                "realized_pnl": round(pnl, 2),
                "entry_px": _field(p, "entryPx", "entry_px"),
                "exit_px": _field(p, "exitPx", "exit_px"),
                "closed_time": close_raw,         # raw epoch as the feed sent it; quote closed_at_utc
                "closed_at_utc": closed_at,
            })
    if undated:
        meta.setdefault("warnings", []).append(
            f"trader_history {wallet[:8]}: {undated} closed trade(s) with no readable close time — "
            f"closed_at_utc is null for them; give those closes no date")
    n = parsed
    return {"realized_pnl": round(realized_total, 2), "trade_count": n,
            "winners": winners, "losers": losers,
            "win_rate_pct": round(100.0 * winners / n, 1) if n else None,
            "longs": longs, "shorts": shorts, "unknown_side": unknown_side,
            "closed_record_newest_utc": newest, "recent": recent}


# ──────────────────────────────────────────────────────────────── live per-position DSL / ratchet tier
def _record_tiers(rec):
    """The record's own ladder, `dslConfig.tiered.tiers[]` ({triggerRoe, lockRoe}), or None. This is
    what the backend enforces (a `ratchet_stop_edit` changes it, not the runtime.yaml)."""
    cfg = rec.get("dslConfig") if isinstance(rec, dict) else None
    tiered = cfg.get("tiered") if isinstance(cfg, dict) else None
    tiers = tiered.get("tiers") if isinstance(tiered, dict) else None
    return tiers if isinstance(tiers, list) else None


def _locked_pct_at_tier(rec, ladder, tier_index):
    """% of the peak locked at `tier_index`: the record's `tiers[i].lockRoe` first, else the profile
    ladder's `lock_hw_pct`. Same unit — the runtime hands `lockHwPct` to the backend as `lockRoe` 1:1
    (`engine-client/config-mapping.ts`). None if neither has that tier."""
    for tiers, key in ((_record_tiers(rec), "lockRoe"),
                       ((ladder or {}).get("tiers") if isinstance(ladder, dict) else None, "lock_hw_pct")):
        if isinstance(tiers, list) and 0 <= tier_index < len(tiers) and isinstance(tiers[tier_index], dict):
            got = tiers[tier_index].get(key)
            if _num(got) is not None and not isinstance(got, bool):
                return got
    return None


def _engaged_tier(rec):
    """The record's `currentTierIndex` (0-based) as an int when a tier is ENGAGED (>= 0), else None. The
    backend reports -1 (with `tierFloorPrice: null` and no SL order of its own) from open until the first
    tier fires: a strategy whose runtime starts in phase 2 (`phase1.enabled: false`) is handed to the
    backend at open. Missing / null / non-numeric / negative ⇒ not engaged ⇒ sub-Tier-1, never "armed"."""
    ti = _field(rec, "currentTierIndex", "current_tier_index")
    if isinstance(ti, bool):
        return None
    n = _num(ti)
    if n is None or n != n or n < 0:      # n != n: NaN
        return None
    return int(n)


def _record_arm_at(rec):
    """Tier 1's trigger ROE from the record's own ladder (`dslConfig.tiered.tiers[0].triggerRoe`), or None."""
    tiers = _record_tiers(rec)
    if tiers and isinstance(tiers[0], dict):
        return _num(tiers[0].get("triggerRoe"))
    return None


def _is_ladder(d):
    """A ladder the ENGINE rendered (`RuntimeDslLadder`: hard stop + tiers). `{preset_name, note}` — a
    string preset, which the runtime says installs no ladder — is not one."""
    return isinstance(d, dict) and "preset_name" not in d and ("hard_stop_roe_pct" in d or "tiers" in d)


def _exit_kind(ladder, strat):
    """What stands behind an open position before Tier 1 (the runtime's `runtime-descriptor.ts` is the
    contract: `hasExit` = the author ASKED for a DSL exit; only a non-null `dsl` ladder proves one runs):
      "ladder"            — the engine rendered a ladder: max-loss stop from entry, ratchet arms at Tier 1
      "mirror"            — a copy-trade: no DSL by design; the trader's exits + its own strategy SL/TP
      "unverified"        — the runtime read did not answer (`protected: null`), or a registered runtime's
                            descriptor did not render: nothing is claimed either way
      "no_preset"         — `exit: {engine: dsl}` with no `dsl_preset` (hasExit true, dsl null): the engine
                            runs no ladder, so no hard stop and no trailing floor
      "preset_unenforced" — a `dsl_preset` the engine could not install (a string preset, or one its
                            parser refuses — the runtime then does not load it): no ladder enforced
      "raw"               — no runtime DSL exit: a raw position, a not_running strategy, or a runtime
                            whose runtime.yaml has no DSL exit"""
    if _is_ladder(ladder):
        return "ladder"
    strat = strat if isinstance(strat, dict) else {}
    if strat.get("strategy_kind") == "mirror":
        return "mirror"
    prot = strat.get("protected")
    if prot is None:
        return "unverified"
    prof = strat.get("profile") if isinstance(strat.get("profile"), dict) else {}
    described = prof.get("source") in ("registry", "registry+catalog")   # a descriptor rendered
    if strat.get("runtime_registered") is True and not described:
        return "unverified"               # registered and running; its runtime.yaml did not render
    if prot is True:
        return "preset_unenforced" if (prof.get("dsl_preset") or isinstance(ladder, dict)) else "no_preset"
    return "raw"


_OPEN_ORDERS_HINT = ("resting stop orders are not read here — read strategy_get_open_orders before saying it "
                     "has no stop")


def _unarmed_dsl(ladder, roe, strat, rec=None, read_failed=False):
    """The ONE builder for an open position that has NOT crossed Tier 1: no ratchet record, a record at
    tier -1 / null / missing (`rec`), or the ratchet read failed (`read_failed`). Every note for this case
    is written here, so a wording change cannot miss a copy.
      - "ladder": NOT "no DSL / unprotected" — the max-loss stop rests from entry (even with phase1
        trailing disabled) and the profit-ratchet simply hasn't ARMED yet. Never framed as unmonitored.
      - any other kind never says "protected". `downside_stop: false` = no downside stop from the DSL /
        ratchet (a raw tier -1 record: `ratchet_stop_add` persists no max-loss floor today — revisit once
        it does; no_preset / preset_unenforced: the engine runs no ladder). `null` = not read here.
    "arms at +X%" prefers the record's `tiers[0].triggerRoe` (what the backend will do) over the profile."""
    kind = _exit_kind(ladder, strat)
    lad = ladder if kind == "ladder" else {}
    hard = lad.get("hard_stop_roe_pct")
    arm = _record_arm_at(rec)
    if arm is None:
        arm = lad.get("arm_at_roe_pct")
    obj = {
        "armed": False,
        "hard_stop_roe_pct": hard,        # floor active FROM ENTRY — only from an engine-rendered ladder
        "arm_at_roe_pct": arm,            # where the profit-ratchet ARMS (Tier 1)
        "roe": roe,                       # this position's current ROE
    }
    arm_txt = f" (+{arm:g}%)" if isinstance(arm, (int, float)) else ""
    pending = f"ratchet registered, not yet armed (Tier 1{arm_txt}); " if rec is not None else ""
    if kind == "ladder":
        if arm is not None:
            roe_txt = f"+{roe}%" if (roe is not None and roe >= 0) else (f"{roe}%" if roe is not None else "n/a")
            floor_txt = f"; hard stop at {hard}% ROE" if hard is not None else ""
            obj["note"] = (f"protected from entry by the phase1 hard stop{floor_txt}; profit-ratchet arms at "
                           f"Tier 1{arm_txt} — currently {roe_txt}")
        elif hard is not None:
            obj["note"] = (f"protected from entry by the phase1 hard stop (floor {hard}% ROE); "
                           f"phase1-only preset — no profit-ratchet tiers")
        else:
            obj["note"] = "protected by the strategy's DSL exit from entry; live ratchet tier not yet armed"
    elif kind == "mirror":
        obj["downside_stop"] = None
        obj["note"] = (pending + "copy-trade: no DSL by design — exits follow the copied trader plus the "
                       "strategy-level SL/TP (stop_loss_pct / take_profit_pct)")
    elif kind == "unverified":
        obj["downside_stop"] = None
        why = ("runtime read did not answer" if (strat or {}).get("protected") is None
               else "the runtime is registered but its runtime.yaml did not render")
        obj["note"] = (pending + f"{why}: whether a DSL exit protects this position could not be verified "
                       f"on this host")
    elif kind in ("no_preset", "preset_unenforced"):
        obj["downside_stop"] = False
        what = ("its exit is `engine: dsl` with no dsl_preset" if kind == "no_preset"
                else "the engine could not install its dsl_preset")
        obj["note"] = (pending + f"{what}, so the runtime enforces no hard stop and no trailing floor; "
                       + _OPEN_ORDERS_HINT)
    elif rec is not None:                 # raw, tier -1 record
        obj["downside_stop"] = False
        obj["note"] = (f"ratchet registered, not yet armed: no downside stop from the ratchet until Tier 1"
                       f"{arm_txt}; " + _OPEN_ORDERS_HINT)
    else:                                 # raw, no record (or the ratchet read failed)
        obj["downside_stop"] = None
        head = ("ratchet read failed, so whether a ratchet is registered is unknown; no runtime DSL exit; "
                if read_failed else "no ratchet: no runtime DSL exit; ")
        obj["note"] = head + _OPEN_ORDERS_HINT
    if rec is not None:
        obj["ratchet_record"] = True      # the backend holds a record; its tier is not engaged yet
        obj["tier_index"] = _field(rec, "currentTierIndex", "current_tier_index")
        obj["status"] = _field(rec, "status", default="ACTIVE")
    return obj


_RATCHET_ROW_KEYS = ("positions", "configs", "ratchetStops", "data", "items")


def _ratchet_rows(rl):
    """The record list from a `ratchet_stop_list` result (after `_ok`), or None when the shape is not one
    we know: `{positions, count, query}` is the MCP's; the other keys are older shapes. None — never [] —
    for a `success: false`, a raw-text `_unwrap` fallback or a dict with none of these keys, so the caller
    fails open and warns instead of reading every position as "no record"."""
    if isinstance(rl, list):
        return rl
    if isinstance(rl, dict):
        for k in _RATCHET_ROW_KEYS:
            if isinstance(rl.get(k), list):
                return rl[k]
    return None


def attach_position_dsl(client, strat, meta):
    """Attach a `dsl` object to each open position of ONE strategy instance — its LIVE ratchet tier state.

    Read-guarded + FAIL-OPEN. One `ratchet_stop_list(strategyId, wallet, status:ACTIVE)` call per
    instance, indexed by the record's `asset` as is (a HIP-3 row is `asset: "xyz:CL", dex: "xyz"`, the
    book's coin; a main-dex coin is bare, so the two cannot collide — a bare-asset row with a HIP-3 dex is
    skipped). Rows come newest first; the first row per asset wins.
      - a record with an ENGAGED tier (`currentTierIndex` >= 0, 0-based) → armed: true, `tier` (1-based,
        the "Tier N" to say), tier_index, high_water_roe, status, locked (the record's `lockRoe` at that
        tier, else the profile ladder's lock_hw_pct).
      - a record at tier -1 / null / missing (sub-Tier-1: a phase-2-from-open strategy is handed to the
        backend at open) → `_unarmed_dsl(..., rec)`: armed: false, never "armed at tier -1".
      - NO record (sub-Tier-1) → `_unarmed_dsl`: armed: false + the "protected from entry, ratchet arms at
        +X%" framing for an engine-rendered ladder. This is EXPECTED, not a gap.
      - the ratchet call fails, or answers a shape we don't know → `_unarmed_dsl(..., read_failed=True)`
        for every position, plus a meta.warnings note.
    A ladder position is NEVER framed "no DSL / no monitoring"; any other position is never framed
    "protected" off a ratchet record or a failed read.
    """
    positions = strat.get("positions") or []
    if not positions:
        return
    prof = strat.get("profile") or {}
    ladder = prof.get("dsl")
    sid = strat.get("strategy_id")
    wallet = strat.get("wallet")

    records = None
    try:
        rl = _ok(client.mcp_call("ratchet_stop_list", strategyId=sid,
                                 strategy_wallet_address=wallet, status="ACTIVE", timeout=15))
        rows = _ratchet_rows(rl)
        if rows is None:
            meta.setdefault("warnings", []).append(
                f"ratchet_stop_list {str(wallet)[:8]} answered an unrecognised shape "
                f"({type(rl).__name__}: {str(rl)[:80]}); DSL tier from config only")
        else:
            records = {}
            for r in rows:
                asset = _field(r, "asset", "coin") if isinstance(r, dict) else None
                if not asset:
                    continue
                dex = str(r.get("dex") or "")
                if dex not in ("", "main") and ":" not in str(asset):
                    continue              # a HIP-3 row is always "xyz:SYM"; a bare one could match a main-dex coin
                records.setdefault(str(asset), r)
    except Exception as e:  # noqa — fail-open: config-based framing stands alone
        meta.setdefault("warnings", []).append(
            f"ratchet_stop_list {str(wallet)[:8]} failed: {e}; DSL tier from config only")
        records = None

    for p in positions:
        roe = p.get("return_on_equity_pct")
        rec = records.get(str(p.get("asset"))) if isinstance(records, dict) else None
        ti = _engaged_tier(rec) if rec is not None else None
        if ti is not None:
            p["dsl"] = {
                "armed": True,
                "tier": ti + 1,                              # 1-based: "Tier N"
                "tier_index": ti,                            # the record's 0-based currentTierIndex
                "high_water_roe": _field(rec, "highWaterRoe", "high_water_roe"),
                "status": _field(rec, "status", default="ACTIVE"),
                "locked": _locked_pct_at_tier(rec, ladder, ti),   # % of peak locked at the active tier
            }
        else:
            p["dsl"] = _unarmed_dsl(ladder, roe, strat, rec=rec, read_failed=records is None)


# ──────────────────────────────────────────────────────────────── market context (for analysis)
def enrich_market(client, strategies, meta):
    """Per-held-asset 24h move so the LLM can compare each position to the broader market."""
    assets = []
    for s in strategies:
        for p in s.get("positions", []):
            tag = (p["asset"], p["dex"])
            if p["asset"] and tag not in assets:
                assets.append(tag)
    assets = assets[:MARKET_ENRICH_CAP]

    def one(item):
        asset, dex = item
        kw = dict(asset=asset, candle_intervals=["1h"], include_order_book=False, timeout=12)
        if dex == "xyz" or str(asset).startswith("xyz:"):
            kw["dex"] = "xyz"
        try:
            data = _ok(client.mcp_call("market_get_asset_data", **kw))
            ctx = _field(data, "asset_context", "context", default={}) or {}
            # live schema nests the quote under `context`; handle both
            inner = ctx if ("markPx" in ctx) else (_field(data, "context", default={}) or {})
            mark = _field(ctx, "markPx", default=None) or _field(inner, "markPx", default=None)
            prev = _field(ctx, "prevDayPx", default=None) or _field(inner, "prevDayPx", default=None)
            return (asset, _pct(mark, prev))
        except Exception:  # noqa
            return (asset, None)

    facts = {}
    try:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=6) as ex:
            for a, chg in ex.map(one, assets):
                facts[a] = chg
    except Exception:  # noqa
        for item in assets:
            a, chg = one(item)
            facts[a] = chg
    # fold onto positions + tag alignment
    for s in strategies:
        for p in s.get("positions", []):
            chg = facts.get(p["asset"])
            if chg is None:
                continue
            p["market_24h_pct"] = chg
            # a short is "working" when the asset is down; a long when it's up
            working = (p["direction"] == "short" and chg < 0) or (p["direction"] == "long" and chg > 0)
            p["vs_market"] = "with the move" if working else "against the move"
    return facts


# ──────────────────────────────────────────────────────────────── taxonomy + signals
def _reconcile_tolerance(grand_total):
    """THE reconciliation tolerance — the single definition behind the `reconciles` flag in BOTH totals
    builders (compute / _money_totals) and the warning that quotes it. Inlining the formula at each site
    is how the warning ends up quoting a stale tolerance while the flag uses the real one."""
    return max(2.0, 0.01 * (grand_total or 0.0))


def _warn_if_not_reconciled(totals, meta):
    """A `reconciles: false` must land in meta.warnings like every other failure mode in this file —
    a reader scanning warnings and seeing [] next to a silent mismatch never triggers SKILL.md's
    "STOP and re-run on reconciles: false" rule. Names the two figures and the gap so the narrator
    can quote what disagreed."""
    if meta is None or totals.get("reconciles") is not False:
        return
    pbal = totals.get("portfolio_total_balance_usd")
    grand = totals.get("grand_total_usd") or 0.0
    gap = round(abs((pbal or 0.0) - grand), 2)
    tol = round(_reconcile_tolerance(grand), 2)
    msg = (f"TOTALS DO NOT RECONCILE — the portfolio aggregate (${pbal:,.2f}) and the per-wallet grand "
           f"total (${grand:,.2f}) disagree by ${gap:,.2f} (tolerance ${tol:,.2f}): a bucket is missing or "
           f"double-counted. STOP and re-run before narrating any dollar figure (SKILL.md); if it "
           f"persists, trust the per-wallet (live) figures and say the aggregate disagrees.")
    warnings = meta.setdefault("warnings", [])
    if msg not in warnings:          # idempotent: a later step re-checks what an earlier one already said
        warnings.append(msg)


def compute(embedded, strategies, portfolio_totals, meta=None):
    idle_strat = round(sum(_num(s.get("idle_withdrawable")) or 0.0 for s in strategies), 2)
    deployed = round(sum(_num(s.get("deployed")) or 0.0 for s in strategies), 2)
    idle_emb = embedded.get("idle_total") or 0.0
    strat_acct = round(sum(_num(s.get("account_value")) or 0.0 for s in strategies), 2)
    grand_total = round(idle_emb + strat_acct, 2)

    # exposure
    gross_long = gross_short = 0.0
    by_asset = {}
    upnl_total = 0.0
    largest = None
    for s in strategies:
        for p in s.get("positions", []):
            n = p["notional"]
            upnl_total += p["upnl"]
            if p["direction"] == "long":
                gross_long += n
            else:
                gross_short += n
            sign = n if p["direction"] == "long" else -n
            by_asset[p["asset"]] = round(by_asset.get(p["asset"], 0.0) + sign, 2)
            if largest is None or n > largest["notional"]:
                largest = {"asset": p["asset"], "notional": n, "strategy": s["name"]}

    totals = {
        "grand_total_usd": grand_total,
        "idle_in_embedded": round(idle_emb, 2),
        "idle_in_strategies": idle_strat,
        "deployed_in_positions": deployed,
        "strategy_account_value": strat_acct,
        "unrealized_pnl": round(upnl_total, 2),
        # cross-check against the (cached-bypassed) portfolio aggregate, if present
        "portfolio_total_balance_usd": portfolio_totals.get("total_balance_usd"),
        "portfolio_total_withdrawable": portfolio_totals.get("total_withdrawable"),
    }
    # reconciliation flag — surfaces silent drift between the two sources
    pbal = portfolio_totals.get("total_balance_usd")
    totals["reconciles"] = (pbal is None) or (abs(pbal - grand_total) <= _reconcile_tolerance(grand_total))
    _warn_if_not_reconciled(totals, meta)

    net = round(gross_long - gross_short, 2)
    exposure = {
        "net_notional_usd": net, "net_bias": ("long" if net > 0 else "short" if net < 0 else "flat"),
        "gross_long_usd": round(gross_long, 2), "gross_short_usd": round(gross_short, 2),
        "by_asset_net_usd": by_asset, "largest_position": largest,
    }
    working_cap = idle_emb + strat_acct
    signals = {
        "idle_drag_pct": round((idle_emb + idle_strat) / working_cap * 100, 1) if working_cap else None,
        "deployed_pct": round(deployed / working_cap * 100, 1) if working_cap else None,
        "largest_position_pct_of_deployed": round(largest["notional"] / (gross_long + gross_short) * 100, 1)
            if largest and (gross_long + gross_short) else None,
    }
    return totals, exposure, signals


# ──────────────────────────────────────────────────────────────── strategy grouping (A STRATEGY IS ALL ITS WALLETS)
def _group_key(strat):
    """The grouping key for a per-wallet `strategies[]` row → the STRATEGY it belongs to.

    A single strategy can deploy as MULTIPLE instances on SEPARATE wallets (ox = core+ballast,
    cougar = long+short, cub = long+short+preipo). `strategy_list` returns each instance/wallet as its
    OWN row, so the engine lists them as separate `strategies[]` entries. Re-uniting them is the whole
    point: `profile.group` (from the deployed runtime.yaml, shared by every instance of a strategy) is
    the authoritative key → fall back to `skill_name` (package attribution) → fall back to the wallet
    itself (a genuinely ungrouped / custom one-off is its own group of one). Fail-open: never raises."""
    prof = strat.get("profile") or {}
    grp = prof.get("group")
    if grp:
        return str(grp)
    if strat.get("skill_name"):
        return str(strat["skill_name"])
    return str(strat.get("wallet") or id(strat))


def _short_wallet(w):
    w = str(w or "")
    return f"{w[:6]}...{w[-4:]}" if len(w) > 12 else w


def _rollup_flag(insts, field):
    """ALL-instances roll-up of a tri-state flag: None if ANY instance is null (we could not check that
    sleeve, so the strategy-level answer is not known either), else all(...)."""
    vals = [s.get(field) for s in insts]
    if any(v is None for v in vals):
        return None
    return all(bool(v) for v in vals)


def _rollup_any(insts, field):
    """ANY-instance roll-up of a tri-state flag: True if any sleeve says yes (one is enough), else None
    if any sleeve is unknown, else False. A null sleeve may never roll up as a reassuring False."""
    vals = [s.get(field) for s in insts]
    if any(v is True for v in vals):
        return True
    if any(v is None for v in vals):
        return None
    return False


def group_strategies(strategies, meta):
    """Collapse the per-wallet `strategies[]` rows into `strategy_groups[]` — ONE entry per real strategy.

    SUPPLEMENTS `strategies[]` (does not replace it — the bucket math + per-wallet detail still rely on
    the flat list). Each group re-unites every instance/wallet of a strategy so the agent reasons at the
    STRATEGY level: a multi-wallet strategy (long+short, core+ballast, multi-sleeve) is ONE strategy
    across N wallets, never N separate strategies. Order is preserved by first appearance. Fail-open:
    a malformed row can't sink the grouping; worst case it lands in its own wallet-keyed group."""
    order = []          # group keys, first-seen order
    buckets = {}        # key → list of strategies
    for s in (strategies or []):
        try:
            key = _group_key(s)
        except Exception:  # noqa — a malformed row must not sink the grouping
            key = str(s.get("wallet") or id(s))
        if key not in buckets:
            buckets[key] = []
            order.append(key)
        buckets[key].append(s)

    groups = []
    for key in order:
        insts = buckets[key]
        # Instances share the strategy's identity (profile is per-strategy, mirrored on every wallet);
        # pull the shared facets from the first instance that carries a profile, else the first row.
        prof = next((s.get("profile") for s in insts if s.get("profile")), None) or {}
        first = insts[0]
        # mandate = the strategy's declared job — description (universal, from the deployed runtime.yaml)
        # or belief_plain (catalog facet); instances share it.
        mandate = prof.get("description") or prof.get("belief_plain")
        skill_name = next((s.get("skill_name") for s in insts if s.get("skill_name")), None)

        instances = []
        for s in insts:
            instances.append({
                "name": s.get("name"),                          # = runtime_name, e.g. ox-core
                "wallet": s.get("wallet"),
                "wallet_short": _short_wallet(s.get("wallet")),
                "account_value": s.get("account_value"),
                "idle_withdrawable": s.get("idle_withdrawable"),
                "deployed": s.get("deployed"),
                "upnl": round(sum(_num(p.get("upnl")) or 0.0 for p in (s.get("positions") or [])), 2),
                "positions": s.get("positions", []),
                "closed": s.get("closed"),
            })

        # totals — summed across every instance/wallet of the strategy (a strategy is all its wallets)
        def _sum(field):
            vals = [_num(i.get(field)) for i in instances]
            vals = [v for v in vals if v is not None]
            return round(sum(vals), 2) if vals else None
        realized_vals = [_num((s.get("closed") or {}).get("realized_pnl")) for s in insts]
        realized_vals = [v for v in realized_vals if v is not None]

        def _closed_count(field):
            vals = [_num((s.get("closed") or {}).get(field)) for s in insts]
            vals = [v for v in vals if v is not None]
            return int(sum(vals)) if vals else None
        closed_counts = {f: _closed_count(f) for f in ("trade_count", "winners", "losers", "longs", "shorts", "unknown_side")}
        n_closed = closed_counts["trade_count"] or 0
        newest = [(s.get("closed") or {}).get("closed_record_newest_utc") for s in insts]
        totals = {
            "account_value": _sum("account_value"),
            "idle_withdrawable": _sum("idle_withdrawable"),
            "deployed": _sum("deployed"),
            "upnl": _sum("upnl"),
            "realized_pnl": round(sum(realized_vals), 2) if realized_vals else None,
            # the closed record summed across the strategy's wallets — quote these, never a rate
            # worked out from the per-wallet `recent[]` samples
            **closed_counts,
            "win_rate_pct": (round(100.0 * closed_counts["winners"] / n_closed, 1)
                             if n_closed and closed_counts["winners"] is not None else None),
            "closed_record_newest_utc": max(filter(None, newest), default=None),   # newest close on any wallet
        }

        # flat instances = an instance with NO open positions. For a multi-wallet strategy this is its
        # OTHER sleeve waiting for its signal (e.g. cougar's long book flat while its short book trades),
        # NOT redeployable idle. Named so the agent never calls it "dead money."
        flat_instances = [i["name"] for i, s in zip(instances, insts) if not (s.get("positions") or [])]

        groups.append({
            "label": key,                                       # the group id, e.g. ox / cougar / cub
            "skill_name": skill_name,
            "archetype": prof.get("archetype"),
            "archetype_label": prof.get("archetype_label"),
            "direction": prof.get("direction"),
            "mandate": mandate,                                 # the strategy's declared job (shared)
            # HOW the strategy's DSL works — the phase1 hard-stop floor + phase2 tier ladder, shared by
            # every instance (one config per strategy). Surfaced once here; per-position tier state lives
            # on each position's `dsl` object. None for a named-preset/no-phase2 strategy handled inline.
            "dsl": prof.get("dsl"),
            "is_multi_wallet": len(insts) > 1,
            "instances": instances,                             # per-wallet detail
            "totals": totals,                                   # summed across all wallets
            # protected ONLY if ALL instances are protected — a strategy with one unguarded sleeve is not
            # fully protected. None if ANY instance is null: the roll-up may not launder an unverified
            # instance into a verdict (bool(None) would quietly render "we checked, and it is not").
            "protected": _rollup_flag(insts, "protected"),
            # not_running: ANY instance is ACTIVE + funded but has no runtime registered → the strategy (or
            # a sleeve of it) isn't actually running. running_blind: ANY sleeve is up but cannot enter.
            # runtime_registered: True (all registered) / False (some missing) / None (could not ask).
            "not_running": _rollup_any(insts, "not_running"),
            "running_blind": _rollup_any(insts, "running_blind"),
            "runtime_registered": _rollup_flag(insts, "runtime_registered"),
            # runtime_health = the WORST across instances (not_running > degraded > unverified > unknown >
            # recovering > live) — one dead/degraded/unverifiable sleeve makes the whole strategy
            # not-fully-live. `recovering` sits ABOVE live (a sleeve that errored its last tick is not a
            # clean all-clear) and BELOW unknown (an unproven sleeve is a bigger gap than a known blip,
            # and fail-closed outranks informative). Omit it and a both-recovering strategy falls through
            # to the default 'unknown' — claiming we could not check what we had measured — while a
            # recovering+live pair reports a clean 'live'.
            "runtime_health": next((v for v in _GROUP_HEALTH_WORST_FIRST
                                    if any(s.get("runtime_health") == v for s in insts)), "unknown"),
            # risk_pause: ANY sleeve held by its own risk gate → the strategy is (partly) paused by its
            # rule. The first paused sleeve's gate is carried; per-sleeve detail is on each instance.
            "risk_pause": next((s.get("risk_pause") for s in insts if s.get("risk_pause")), None),
            "flat_instances": flat_instances,
            "profile_source": prof.get("source"),
        })

    if any(g["is_multi_wallet"] for g in groups):
        meta["has_multi_wallet_strategy"] = True
    return groups


# ──────────────────────────────────────────────────────────────── orchestration
def run(client, want_market=True):
    meta = {"warnings": [], "real_time": True, "force_fetch": True}
    me = _read_me(client, meta)
    embedded, portfolio_totals = fetch_embedded(client, meta, me=me)
    saved = fetch_external(client, me, meta)
    strategies = fetch_strategies(client, meta)
    if want_market and strategies:
        enrich_market(client, strategies, meta)
    totals, exposure, signals = compute(embedded, strategies, portfolio_totals, meta)
    meta["strategy_count"] = len(strategies)
    meta.setdefault("has_multi_wallet_strategy", False)   # default; group_strategies flips it to True
    # A STRATEGY IS ALL ITS WALLETS — re-unite the per-wallet rows into one entry per real strategy.
    # SUPPLEMENTS `strategies[]` (kept — bucket math + detail rely on it); groups add the strategy-level view.
    strategy_groups = group_strategies(strategies, meta)
    _mark_no_wallet_data(meta, strategies, embedded, saved)
    # per-wallet reads run in a thread pool, so warnings land in completion order; sort them so two runs
    # over the same data are byte-identical (the `all` step is compared to run() that way)
    meta["warnings"] = sorted(meta["warnings"])
    simulations = fetch_simulations(client)
    return {
        "as_of": "live",
        # EVERY wallet in ONE list by value (kind = managed / read-only) + the one book total — present
        # from here; managed subtotal == totals.grand_total_usd
        "book": build_book(embedded, strategies, saved, totals, strategy_groups,
                           strategies_unreadable=bool(meta.get("strategy_list_failed"))),
        "totals": totals,           # the three buckets — NEVER conflate them (the MANAGED money only)
        "embedded_wallet": embedded,
        # READ-ONLY wallets the user trades by hand — their raw state; never in totals/idle/reconciles.
        # Presented as rows of `book`, never as a section of their own.
        "external_wallets": saved,
        "strategies": strategies,
        # ONE entry per real strategy (a strategy is ALL its wallets); reason + recommend at THIS level.
        "strategy_groups": strategy_groups,
        "exposure": exposure,
        "signals": signals,
        "meta": meta,
        "simulations": simulations,
    }


# ──────────────────────────────────────────────────────────── shared state file (resumable steps)
# The step subcommands (money → strategies → positions) are FAST, resumable slices that persist their work
# to a shared JSON state file so a later step never re-fetches what an earlier one already pulled. The
# agent runs them in sequence and NARRATES between — no single call carries the whole multi-wallet pull
# (which trips the exec timeout and pushes the agent to raw MCP, losing every guardrail). Each step is
# idempotent + fail-open: a missing/corrupt state file → recompute (self-heal); every step also works
# STANDALONE (just slower). `all` writes the same state but prints run()'s full composed dict
# (byte-identical to the pre-steps output). State default: <tempdir>/senpi-portfolio/state.json.
STATE_SUBDIR = "senpi-portfolio"


def _default_state_path():
    """Default shared-state path <tempdir>/senpi-portfolio/state.json. Uses tempfile.gettempdir()
    (never $HOME — the state dir may live somewhere else on a runtime host)."""
    return os.path.join(tempfile.gettempdir(), STATE_SUBDIR, "state.json")


STATE_TTL_S = 90   # a shared state file older than this is cross-run STALE (well beyond one narrated
                   # money→strategies→positions turn) → recomputed, so nothing lingers across runs.


def _load_state(path):
    """Read the shared state JSON. Never raises — a missing/corrupt/unreadable file → {} (fail-open: the
    step then recomputes its prerequisites and self-heals). Also drops a state file older than STATE_TTL_S
    (see above): it persists across separate runs, so past that window any snapshot is treated as cross-run
    STALE — the same fail-open self-heal as a corrupt file. This is what stops a strategy CLOSED since a
    prior run from lingering as a ghost on a standalone `strategies`/`positions` call."""
    if not path or not os.path.isfile(path):
        return {}
    try:
        if time.time() - os.path.getmtime(path) > STATE_TTL_S:
            return {}
        with open(path) as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa — corrupt/unreadable/undatable state is fail-open → recompute
        return {}


def _save_state(path, state):
    """Merge-write the shared state JSON (best-effort; a write failure never sinks the step — the slice was
    already printed to stdout). Creates the parent dir. Atomic-ish via a temp file + replace."""
    if not path:
        return
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(state, fh)
        os.replace(tmp, path)
    except Exception:  # noqa — persistence is best-effort; the printed slice is the contract
        pass


def _fresh_meta():
    """A meta skeleton seeded like run()'s — the same real_time/force_fetch scaffolding, so every step's
    meta reads consistently whether it ran standalone or off state."""
    return {"warnings": [], "real_time": True, "force_fetch": True}


# ─────────────────────────────────────────── money-lite hydrate (fast bucket math, no positions detail)
def _hydrate_money(client, strat, meta):
    """The FAST per-strategy money pull for the `money` step: ONE strategy_get_clearinghouse_state call
    per wallet → account_value / idle_withdrawable / deployed ONLY. This is exactly the bucket math from
    fetch_strategies.hydrate (the shared-idle de-dup across the main+xyz views), WITHOUT the positions
    detail, the live DSL/ratchet pull, the closed-history read, or the market enrichment — those are the
    slow parts and belong to the `strategies`/`positions` steps. Fail-open: a read error leaves the
    strategy money-less + a meta.warnings note, never crashes."""
    try:
        ch = _ok(client.mcp_call("strategy_get_clearinghouse_state", strategy_wallet=strat["wallet"], timeout=20))
    except Exception as e:  # noqa
        meta.setdefault("warnings", []).append(f"clearinghouse {strat['wallet'][:8]} failed: {e}")
        return strat
    dex_av, dex_wd = {}, {}
    for dex in ("main", "xyz"):
        d = _field(ch, dex, default={}) if isinstance(ch, dict) else {}
        ms = _field(d, "marginSummary", "margin_summary", default={}) or {}
        dex_av[dex] = _f(ms, "accountValue", "account_value", default=0.0)
        dex_wd[dex] = _f(d, "withdrawable", default=0.0)
    # main + xyz are two VIEWS of ONE wallet — `withdrawable` is the SHARED idle, mirrored in both; count
    # it ONCE (see fetch_strategies.hydrate for the full derivation). deployed = each DEX's own position
    # equity (accountValue − shared idle), summed. wallet_value = main.av + xyz.av − shared_idle.
    shared_idle = max(dex_wd.get("main", 0.0), dex_wd.get("xyz", 0.0))
    deployed = sum(max(0.0, dex_av.get(dex, 0.0) - shared_idle) for dex in ("main", "xyz"))
    strat["idle_withdrawable"] = round(shared_idle, 2)
    strat["deployed"] = round(deployed, 2)
    strat["account_value"] = round(shared_idle + deployed, 2)
    return strat


def fetch_strategy_money(client, meta):
    """The FAST money-map strategy fetch: enumerate ACTIVE strategies (same strategy_list call + wallet
    extraction as fetch_strategies) and money-lite-hydrate each wallet in parallel. Returns lightweight
    strategy rows carrying name / wallet / strategy_id / status / total_funded / total_withdrawn plus the
    account_value / idle_withdrawable / deployed money fields — NO profile / dsl / protected / positions /
    closed (those are the `strategies` step). Deliberately DOES NOT read the runtime registry or catalog
    (both are for the mandate read, not the money map). Fail-open: []. Mirrors fetch_strategies' skeleton
    so the two agree on the wallet set + the bucket math."""
    try:
        sl = _ok(client.mcp_call("strategy_list", status=["ACTIVE"], timeout=20))
    except Exception as e:  # noqa
        meta.setdefault("warnings", []).append(f"strategy_list failed: {e}")
        meta["strategy_list_failed"] = True     # unknown, never "no strategies" (no_strategy_path, book)
        return []
    rows = _live_rows(sl)
    strategies = []
    for s in (rows or []):
        wallet = _field(s, "strategyWalletAddress", "strategy_wallet_address", "walletAddress")
        if not wallet:
            continue
        name, name_source = _strategy_name_and_source(s)
        meta_obj = _field(s, "strategyMetadata", "metadata")
        skill_name = _field(meta_obj, "skillName", "skill_name") if isinstance(meta_obj, dict) else None
        strategies.append({
            "name": name,
            "name_source": name_source,     # see fetch_strategies — same reader, same contract
            # the package (same reader as fetch_strategies) — the `book` groups a strategy's wallets by it
            "skill_name": skill_name or _field(s, "skillName", "skill_name", "skill"),
            "wallet": wallet,
            "strategy_id": _field(s, "id", "strategyId", "strategy_id"),
            "status": _field(s, "status", default="ACTIVE"),
            "total_funded": _f(s, "totalFunded", "total_funded", default=None),
            "total_withdrawn": _f(s, "totalWithdrawn", "total_withdrawn", default=None),
        })
    try:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=6) as ex:
            strategies = list(ex.map(lambda s: _hydrate_money(client, s, meta), strategies))
    except Exception:  # noqa — fail-open to sequential
        strategies = [_hydrate_money(client, s, meta) for s in strategies]
    return strategies


def _money_totals(embedded, strategies, portfolio_totals, meta=None):
    """The three-bucket money map — the SAME classification compute() does, over money-lite strategy rows
    (which carry idle_withdrawable / deployed / account_value). idle_in_embedded / idle_in_strategies /
    deployed_in_positions + grand_total_usd + reconciles. No exposure/signals here (those need the full
    positions detail — the `positions` step)."""
    idle_strat = round(sum(_num(s.get("idle_withdrawable")) or 0.0 for s in strategies), 2)
    deployed = round(sum(_num(s.get("deployed")) or 0.0 for s in strategies), 2)
    idle_emb = embedded.get("idle_total") or 0.0
    strat_acct = round(sum(_num(s.get("account_value")) or 0.0 for s in strategies), 2)
    grand_total = round(idle_emb + strat_acct, 2)
    totals = {
        "grand_total_usd": grand_total,
        "idle_in_embedded": round(idle_emb, 2),
        "idle_in_strategies": idle_strat,
        "deployed_in_positions": deployed,
        "strategy_account_value": strat_acct,
        "portfolio_total_balance_usd": portfolio_totals.get("total_balance_usd"),
        "portfolio_total_withdrawable": portfolio_totals.get("total_withdrawable"),
    }
    pbal = portfolio_totals.get("total_balance_usd")
    totals["reconciles"] = (pbal is None) or (abs(pbal - grand_total) <= _reconcile_tolerance(grand_total))
    _warn_if_not_reconciled(totals, meta)
    return totals


# ─────────────────────────────────────────────── self-heal: full strategies[] in state (for step 2 / 3)
def _ensure_full_strategies_in_state(client, state, want_market, meta):
    """Return the FULLY-hydrated strategies[] (positions + DSL + closed + profile/mandate) — from the state
    file when a prior step already built it, else recompute the full fetch right here (so the `strategies`
    and `positions` steps each work STANDALONE). Also rehydrates the embedded wallet + portfolio totals
    from state (or re-fetches). Merges its work back into state for the next step. Returns (embedded,
    strategies, portfolio_totals).

    Freshness is enforced UPSTREAM, not here: `step_money` (step 1) starts each turn from a clean state,
    and `_load_state` discards a state file older than STATE_TTL_S. So any snapshot this reuses is from
    the CURRENT turn — the cross-run ghost (a strategy CLOSED since a prior run, or one DEPLOYED since) is
    killed at the source, with no per-step strategy_list round-trip."""
    embedded = state.get("embedded_wallet")
    portfolio_totals = state.get("portfolio_totals")
    strategies = state.get("strategies_full")
    if isinstance(embedded, dict) and isinstance(strategies, list) and isinstance(portfolio_totals, dict):
        if state.get("strategy_list_failed"):
            meta["strategy_list_failed"] = True
        return embedded, strategies, portfolio_totals
    # state absent/partial → recompute the full pull (embedded + fully-hydrated strategies). The market
    # enrichment is the `positions` step's job — skip it here (want_market only gates step 3's fold).
    me = _read_me(client, meta)
    embedded, portfolio_totals = fetch_embedded(client, meta, me=me)
    if not _has_external(state):
        state["external_wallets"] = fetch_external(client, me, meta)
    strategies = fetch_strategies(client, meta)
    state["embedded_wallet"] = embedded
    state["portfolio_totals"] = portfolio_totals
    state["strategies_full"] = strategies
    state["strategy_list_failed"] = bool(meta.get("strategy_list_failed"))
    # MERGE, never overwrite: the `money` step's stored warnings (a failed read, TOTALS DO NOT RECONCILE)
    # are still true of this turn, and the book line points at them
    stored = list(state.get("meta_warnings") or [])
    state["meta_warnings"] = stored + [w for w in meta.get("warnings", []) if w not in stored]
    state["registry_source"] = meta.get("registry_source")
    state["catalog_source"] = meta.get("catalog_source")
    state["profile_source"] = meta.get("profile_source")
    if "runtime_read_ok" in meta:
        state["runtime_read_ok"] = meta["runtime_read_ok"]
    return embedded, strategies, portfolio_totals


def _has_external(state):
    saved = state.get("external_wallets")
    return isinstance(saved, dict) and "status" in saved


def _ensure_external_in_state(client, state, meta):
    """The saved-wallets section for the `strategies`/`positions` steps — from state when an earlier
    step (or the full-fetch self-heal) stored it, else the same fetch `money` makes. Without it a
    saved-only user's empty strategy list reads as "no positions" and invites a strategy pitch."""
    if _has_external(state):
        return state["external_wallets"]
    saved = fetch_external(client, _read_me(client, meta), meta)
    state["external_wallets"] = saved
    return saved


def _mark_no_wallet_data(meta, strategies, embedded, saved):
    """`meta.no_strategy_path` for a saved-only user, else the token fault when nothing came back —
    one rule for `run()` and every step. A FAILED strategy_list is not "no strategy": never the
    no-strategy path on an unread list."""
    if _no_strategy_path(strategies, saved) and not meta.get("strategy_list_failed"):
        meta["no_strategy_path"] = True
    elif not strategies and not embedded.get("address"):
        meta["degraded"] = "no wallet data — check the token is USER-scoped"


def _carry_provenance(meta, state):
    """Restore the read-provenance keys onto a step's own `meta` from the shared state.

    On a state HIT the reads that set these ran in an EARLIER step, so without this a step drops
    `registry_source` — documented in SKILL.md as always present, and the field a reader checks before
    trusting any runtime claim. `runtime_read_ok` is copied only when the state HAS it: a bool defaulted
    to null would report a failed runtime read this step never made."""
    for k in ("registry_source", "catalog_source", "profile_source"):
        meta[k] = state.get(k, meta.get(k))
    if "runtime_read_ok" in state:
        meta["runtime_read_ok"] = state["runtime_read_ok"]


# ──────────────────────────────────────────── step subcommands (fast, resumable, standalone)
def step_money(client, want_market=True, state_path=None):
    """STEP 1 `money` — the FAST money map the agent NARRATES FIRST. Embedded idle + each strategy wallet's
    account_value/withdrawable → the three buckets (idle_in_embedded / idle_in_strategies /
    deployed_in_positions) + grand_total_usd + reconciles. Persists the strategy list + wallets so
    `strategies`/`positions` don't re-enumerate. FAST: no positions detail, no DSL/ratchet, no closed
    history, no market. `want_market` is accepted for a uniform step signature but unused here."""
    if state_path is None:
        state_path = _default_state_path()
    # step 1 is by definition the START of a turn — derived snapshots from a PRIOR run (e.g. a
    # `strategies_full` cached while a since-closed strategy was ACTIVE) must not survive it. Start clean;
    # money re-fetches everything it needs. (_load_state's TTL covers a standalone `strategies`/`positions`.)
    state = {}
    meta = _fresh_meta()
    me = _read_me(client, meta)
    embedded, portfolio_totals = fetch_embedded(client, meta, me=me)
    saved = fetch_external(client, me, meta)
    strategies = fetch_strategy_money(client, meta)
    totals = _money_totals(embedded, strategies, portfolio_totals, meta)
    meta["strategy_count"] = len(strategies)
    _mark_no_wallet_data(meta, strategies, embedded, saved)
    # persist the money-lite strategy rows (name/wallet/id/status/money) so the later steps reuse the
    # wallet set; the full hydrate (positions/DSL/closed/profile) is the `strategies` step's self-heal.
    state["embedded_wallet"] = embedded
    state["portfolio_totals"] = portfolio_totals
    state["strategies_money"] = strategies
    state["external_wallets"] = saved
    state["totals"] = totals
    state["strategy_list_failed"] = bool(meta.get("strategy_list_failed"))
    state["meta_warnings"] = meta.get("warnings", [])
    state["simulations"] = simulations = fetch_simulations(client)
    _save_state(state_path, state)
    return {"book": build_book(embedded, strategies, saved, totals,
                               strategies_unreadable=bool(meta.get("strategy_list_failed"))),
            "totals": totals,
            "embedded_wallet": embedded, "external_wallets": saved, "strategies": strategies, "meta": meta,
            "simulations": simulations}


def step_strategies(client, want_market=True, state_path=None):
    """STEP 2 `strategies` — the per-strategy detail (the verdict surface). Reads state (or self-heals the
    full fetch when state is absent): fully-hydrated `strategies[]` (mandate/DSL from the registry +
    `protected` + closed/realized) + `strategy_groups[]` (a strategy is ALL its wallets). Runs the runtime
    registry + catalog reads here (the mandate source). NO market enrichment (that's `positions`)."""
    if state_path is None:
        state_path = _default_state_path()
    state = _load_state(state_path)
    meta = _fresh_meta()
    embedded, strategies, portfolio_totals = _ensure_full_strategies_in_state(
        client, state, want_market, meta)
    # carry forward any warnings the self-heal fetch (or an earlier step) recorded
    for w in state.get("meta_warnings", []):
        if w not in meta["warnings"]:
            meta["warnings"].append(w)
    saved = _ensure_external_in_state(client, state, meta)
    _carry_provenance(meta, state)
    meta["strategy_count"] = len(strategies)
    meta.setdefault("has_multi_wallet_strategy", False)
    strategy_groups = group_strategies(strategies, meta)
    _mark_no_wallet_data(meta, strategies, embedded, saved)
    # this step prints no `totals`; the book's managed subtotal is the same money map over these rows. Its
    # line says "(see meta.warnings)" on a mismatch, so the warning is raised here too (once — the warn is
    # idempotent against the one carried from the `money` step).
    book = build_book(embedded, strategies, saved, _money_totals(embedded, strategies, portfolio_totals, meta),
                      strategy_groups, strategies_unreadable=bool(meta.get("strategy_list_failed")))
    state["strategies_full"] = strategies
    state["strategy_groups"] = strategy_groups
    state["meta_warnings"] = meta.get("warnings", [])
    state["has_multi_wallet_strategy"] = meta.get("has_multi_wallet_strategy", False)
    simulations = _simulations_from_state(client, state)
    _save_state(state_path, state)
    return {"book": book, "strategies": strategies, "strategy_groups": strategy_groups,
            "external_wallets": saved, "meta": meta, "simulations": simulations}


def step_positions(client, want_market=True, state_path=None):
    """STEP 3 `positions` — position-level analysis. Reads the full strategies[] from state (self-heals if
    absent), runs the per-asset market enrichment (`market_24h_pct`/`vs_market` — the fan-out isolated
    HERE), then computes `exposure` + `signals` off the full positions detail. Skipped-to-no-fold when
    --no-market (positions keep their bucket math; market fields stay absent)."""
    if state_path is None:
        state_path = _default_state_path()
    state = _load_state(state_path)
    meta = _fresh_meta()
    embedded, strategies, portfolio_totals = _ensure_full_strategies_in_state(
        client, state, want_market, meta)
    for w in state.get("meta_warnings", []):
        if w not in meta["warnings"]:
            meta["warnings"].append(w)
    saved = _ensure_external_in_state(client, state, meta)
    if want_market and strategies:
        enrich_market(client, strategies, meta)
    totals, exposure, signals = compute(embedded, strategies, portfolio_totals, meta)
    _carry_provenance(meta, state)   # same restore as `step_strategies` — see _carry_provenance
    meta["strategy_count"] = len(strategies)
    meta.setdefault("has_multi_wallet_strategy", False)
    # REBUILD strategy_groups AFTER the market fold so the persisted groups reference the market-enriched
    # positions — this is exactly run()'s order (enrich_market → group_strategies), keeping the shared
    # state after the full pipeline byte-consistent with `all`.
    strategy_groups = group_strategies(strategies, meta)
    _mark_no_wallet_data(meta, strategies, embedded, saved)
    # persist the enriched strategies (market fields now folded onto positions) + exposure/signals + the
    # refreshed groups (over the enriched positions).
    state["strategies_full"] = strategies
    state["strategy_groups"] = strategy_groups
    state["exposure"] = exposure
    state["signals"] = signals
    state["totals"] = totals            # the full totals (incl. unrealized_pnl from positions)
    state["meta_warnings"] = meta.get("warnings", [])
    state["has_multi_wallet_strategy"] = meta.get("has_multi_wallet_strategy", False)
    simulations = _simulations_from_state(client, state)
    _save_state(state_path, state)
    return {"book": build_book(embedded, strategies, saved, totals, strategy_groups,
                               strategies_unreadable=bool(meta.get("strategy_list_failed"))),
            "strategies": strategies, "strategy_groups": strategy_groups, "external_wallets": saved,
            "exposure": exposure, "signals": signals, "totals": totals, "meta": meta,
            "simulations": simulations}


# ──────────────────────────────────────────────────────────────── CLI
def _dry(client):
    out = {}
    for label, tool, kw in (("user_get_me", "user_get_me", {}),
                            ("account_get_portfolio", "account_get_portfolio", {"forceFetch": True}),
                            ("strategy_list", "strategy_list", {})):
        try:
            out[label] = client.mcp_call(tool, timeout=20, **kw)
        except Exception as e:  # noqa
            out[label] = {"error": str(e)}
    return out


_STEPS = ("money", "strategies", "positions", "all")
_STEP_FNS = {"money": step_money, "strategies": step_strategies, "positions": step_positions}


def _all_and_persist(client, want_market, state_path):
    """`all` = the composed one-shot. Runs the UNCHANGED `run()` (its output is byte-identical to the
    pre-steps engine) and ALSO writes the shared state file (the same shape the steps build) so an `all`
    run can seed a later narrow step. The state write never alters the printed dict."""
    result = run(client, want_market=want_market)
    if state_path is None:
        state_path = _default_state_path()
    state = {
        "embedded_wallet": result.get("embedded_wallet"),
        "external_wallets": result.get("external_wallets"),
        "strategies_full": result.get("strategies"),
        "strategy_groups": result.get("strategy_groups"),
        "totals": result.get("totals"),
        "exposure": result.get("exposure"),
        "signals": result.get("signals"),
        "meta_warnings": (result.get("meta") or {}).get("warnings", []),
        "registry_source": (result.get("meta") or {}).get("registry_source"),
        "catalog_source": (result.get("meta") or {}).get("catalog_source"),
        "profile_source": (result.get("meta") or {}).get("profile_source"),
        "has_multi_wallet_strategy": (result.get("meta") or {}).get("has_multi_wallet_strategy", False),
        "strategy_list_failed": bool((result.get("meta") or {}).get("strategy_list_failed")),
        "simulations": result.get("simulations"),
    }
    _save_state(state_path, state)
    return result


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    # optional leading positional STEP (money|strategies|positions|all); default `all` = the composed
    # one-shot (unchanged output + shape). Parsed before argparse so the flags stay shared.
    step = "all"
    if argv and not argv[0].startswith("-"):
        cand = argv[0]
        if cand not in _STEPS:
            print(json.dumps({"strategies": [], "meta": {"error": f"unknown step {cand!r}; "
                                                         f"expected one of {', '.join(_STEPS)}"}}))
            return 1
        step, argv = cand, argv[1:]

    ap = argparse.ArgumentParser(
        description="senpi portfolio engine (real-time wallet taxonomy + analysis). Optional leading STEP: "
                    "money|strategies|positions|all (default all = the composed one-shot). Steps share a "
                    "state file so later steps don't re-fetch.")
    ap.add_argument("--no-market", action="store_true", help="skip per-asset market enrichment")
    ap.add_argument("--state", default=None,
                    help="shared STEP state file path (default <tempdir>/senpi-portfolio/state.json) — "
                         "not the runtime state dir; this engine no longer reads one")
    ap.add_argument("--fixture", help="offline: path to a recorded MCP-response map (tests only)")
    ap.add_argument("--dry", action="store_true", help="dump raw MCP responses for schema debugging")
    # `step` was already peeled off argv above; feed the remainder (flags only).
    args = ap.parse_args(argv)

    if args.fixture:
        try:
            with open(args.fixture) as f:
                client = _FixtureClient(json.load(f))
        except Exception as e:  # noqa
            print(json.dumps({"strategies": [], "meta": {"error": f"fixture load failed: {e}"}}))
            return 1
    else:
        try:
            client = _get_client()
        except Exception as e:  # noqa
            print(json.dumps({"strategies": [], "meta": {"error": f"mcp client init failed: {e}"}}))
            return 1

    if args.dry:
        print(json.dumps(_dry(client), ensure_ascii=False, indent=2, default=str))
        return 0

    want_market = not args.no_market
    try:
        if step == "all":
            result = _all_and_persist(client, want_market, args.state)
        else:
            fn = _STEP_FNS[step]
            result = fn(client, want_market=want_market, state_path=args.state)
    except Exception as e:  # noqa
        print(json.dumps({"strategies": [], "meta": {"error": f"engine failure: {e}"}}))
        return 1
    print(json.dumps(_shown(result), ensure_ascii=False))
    return 0


def _shown(result):
    """The printed result carries `simulations` only when the read proved them (`ok`). Until the skill
    text documents simulations, a failed or unproven read must not name the simulation parameter to the
    agent: on an MCP with no simulation router that parameter is dropped and the call acts on live money."""
    sims = result.get("simulations") if isinstance(result, dict) else None
    if isinstance(sims, dict) and sims.get("status") != "ok":
        return {k: v for k, v in result.items() if k != "simulations"}
    return result


if __name__ == "__main__":
    sys.exit(main())
