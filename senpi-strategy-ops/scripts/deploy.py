#!/usr/bin/env python3
"""Deploy a strategy PACKAGE — a thin wrapper over the runtime's deploy verb.

The runtime owns the whole go-live path now: funds preflight → wallet create+fund (with
skillName/skillVersion attribution) → runtime install → one observed scanner tick. It runs the
job DETACHED, so this script starts it and then polls its status until the job is terminal,
relaying the verb's report VERBATIM. Both calls go straight to the runtime (`senpi call
senpi.deploy.start` / `senpi.deploy.status`, falling back to `openclaw gateway call` only when senpi
sent nothing, see `_cli.gateway_call`), not through the `openclaw senpi deploy` CLI verb, whose plugin
load costs 30-160 s per call on OpenClaw 10.x. Nothing here re-derives a number, a
lifecycle claim, or a refusal string — the `[E_*]` codes pass straight through.

ONE refusal is repaired instead of relayed, and only one: a deploy refused because the package's
proof was recorded under a different runtime BUILD (`STALE_PROOF_REASON`). The runtime self-updates
in place, so every update invalidates every proof on the box at once, and relaying that would make
our own release cadence a fleet-wide deploy outage. The repair is `senpi validate` + ONE re-run —
see `stale_proof_dirs`, which keys on the gate's structured evidence, never on its wording.

  python3 deploy.py validate <id>                                  # preflight (no money, nothing installed; DOES fetch a bare id)
  python3 deploy.py create   <id> --budget <usd> [--max-wait S]    # run the deploy (create+fund+install+tick)
  python3 deploy.py runtime  <id> [--decision-model M]             # resume/complete the same deploy
  python3 deploy.py runtime  <id|dir> --simulation [--request-id R] # restart a started batch's interrupted rows
  python3 deploy.py plan     <id|dir> [--variant ...]              # quote the design and its variations as one batch
  python3 deploy.py start-plan <id|dir> --user-said-yes            # on the yes: start exactly that batch
                                                                   #   (`create <id> --simulation --user-said-yes` too)
  python3 deploy.py create   <id> --budget <usd> --from-simulation simulation-<id>
                                                                   # live deploy that keeps that simulation's identity
  python3 deploy.py verify   <id>                                  # READ-ONLY: is it live? (deploys/fetches nothing)
  python3 deploy.py status   [<id>]                                # the last deploy job's status

TWO subcommands move money — `create` and `runtime` — and they drive the SAME idempotent verb:
re-running either resumes (the verb reconciles against the backend + the runtime registry and adopts
whatever exists), so they are one path under two names, not two steps. **`verify` is not one of
them.** It is the read-only check its name has always promised: a composite of `strategy_list` +
`senpi.listRuntimes` + `senpi.getHealthStatus` (plus a verbatim relay of the last
deploy job's `[W_*]` warns) that only QUOTES what it read. It starts no job, funds nothing, installs
nothing and FETCHES nothing (it resolves the package on disk only — downloading and writing one is a
side effect too) — so an agent following an old transcript ("just re-check it: deploy.py verify
spider") against a package whose funded wallet was deliberately left runtime-less cannot start it
trading. When something IS missing, verify NAMES the resume (`create`/`runtime`) and says what it will
do; it never runs it, and it never emits a teardown command. The step it names is chosen against the
state it actually READ: only an `ACTIVE` wallet is resumable, a transitional or teardown status
(`PAUSED`/`CLOSING_POSITIONS`, or a deploy still in flight) gets read-only triage, and a deploy job
already RUNNING for this package sends the reader to that job's report instead of a second dispatch.

Exit codes for `validate`/`create`/`runtime`/`status` mirror the verb's own (D-12): 0 live · 2
refused · 3 failed · 4 installed-unobserved · 5 interrupted · 6 pending (a wallet still funding, or
the job still running) · 1 internal/transport error. **2 is any gate saying no with nothing created
past it** — the verb's refusals, and this wrapper's own structural preflight (`validate`, and the
same pass the action subcommands run before the verb is started); both are deterministic and refuse
identically on a re-run.

**`verify` runs no job, so it returns none of that range beyond 0/3/1/9**: `0` verified (every instance
has an ACTIVE wallet AND a registered runtime AND its health read healthy) · `3` NOT verified (something
is missing or unhealthy — each instance says what, quoted, with the one non-destructive next step for
that actual state) · `1` COULD NOT CHECK (a read it needs failed) · `9` a read was SIGKILLed (the
out-of-memory stop: don't re-run or poll now). 1 is fail-closed and load-bearing:
an unreadable surface must never render as verified, and must never steer at the money path over a
package that may be perfectly live.

1 is also the fallback for a status this wrapper does not recognise, AND for a start we could not
follow (a START with no answer — timeout or transport — that the job record could not match, or a
start answer with no deployId: the job may well be running, so read `python3 deploy.py status` and
do not re-run create; a spawn failure or a runtime plugin that PREDATES the verb is the opposite
case — nothing reached a deploy handler, so nothing was dispatched and the message says so), AND for a `status <id>` whose id is not the recorded
job's package, a `status` given `--ref` (it fetches nothing), or a `status` whose read produced NO
SNAPSHOT at all (the verb's own `[NOT_FOUND]`, or a failed read — relayed in the verb's words, never
restated here as an absence). In all of those the question could not be answered, no deploy outcome
is being reported, and re-running refuses identically. A `status` that DOES get a snapshot always
answers with that job's own D-12 code. There is no `cancel`: undeploying a strategy is
closing it (`close.py`), and a wedged job frees its own slot at the deploy deadline.

There is NO local deploy-state file any more. The backend strategies and the runtime registry ARE
the record — the sidecar `.deploy-state.json` was the source of the whole `E_STATE_*` lost-state
class, and it is gone. Package resolution (path or bare catalog id, with the remote fetch — which
`validate` runs too, so it is NOT side-effect-free: a bare id is downloaded and written under the
durable strategies root. `verify` is the only subcommand that resolves locally) and the structural
preflight stay here; the live-universe
gate and everything after them live in the
runtime (`[E_UNIVERSE_NOT_LIVE]`, pre-money, relayed verbatim like every other refusal). `validate`
still REPORTS the universe locally, from the same predicates the runtime ports — a report beside
the verdict, never the invariant.
"""
# Copyright 2026 Senpi (https://senpi.ai) — Apache-2.0
import argparse
import contextlib
import hashlib
import decimal
import json
import math
import os
import re
import secrets
import shlex
import shutil
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _cli  # noqa: E402
import _fork  # noqa: E402
import _journal  # noqa: E402
import _fetch  # noqa: E402
import _pkg  # noqa: E402
from mcp_client import MCPClient  # noqa: E402

# Direct gateway calls (`_cli.gateway_call`). A simulation batch row's start answers in RPC time. A
# `create`/`runtime` START answers only after its gates: a take-live reads the simulation over MCP and
# the catalog's code from GitHub (up to 60 s) before the approval check, and a loaded box took about
# 41 s end to end, so it waits 90 s (DEPLOY_START_*). The status read of an INTERRUPTED job makes up
# to two MCP strategy reads (`readDeployLiveLayer`, 90 s deadline each), so its budget is larger than
# a plain read; a status read that still times out is "could not check", never "no job". A START with
# no answer is never "nothing started" either: the gateway may have read the request before we gave
# up (a 60 s CLI START once did, and the job funded a wallet after this script had exited), so it
# goes through `_recover_lost_start`.
START_RPC_MS, START_WALL_S = 30000, 40
DEPLOY_START_RPC_MS, DEPLOY_START_WALL_S = 90000, 100
# A simulation quote (`startBatch` dry run) resolves every row and leg before it answers, and the bridge
# records it whatever this script does. A plan of a strategy with several wallets on a box running many
# simulations took 21-57 s, so a quote gets its own longer budget: a quote that times out is a plan the
# user never sees, and a retry is a second quote.
QUOTE_RPC_MS, QUOTE_WALL_S = 120000, 130
STATUS_RPC_MS, STATUS_WALL_S = 30000, 40
# One deadline for every read `_why_a_job_may_be_running` makes (each attempt by id, then the last job):
# a close runs it after its instance actions, under the caller's exec deadline.
JOB_SCAN_WALL_S = 40
STATUS_TIMEOUT = 30     # MCP `strategy_list` budget in verify
# After a START whose reply was lost: how long to keep reading the job record for our job.
RECOVER_READS, RECOVER_EVERY = 3, 3
# How many more reads a START the runtime says is still running its checks gets (by request id).
RECOVER_PENDING_WAITS = 40
# A job counts as ours only if it started no earlier than this before our START was sent.
RECOVER_SKEW_S = 5
# A START record under a reused id is this START's only if that START began at or after ours was
# sent, to the ms the runtime writes. The gateway runs on this box, so its clock is ours.
# The JOB's wallet-ACTIVE budget, forwarded verbatim to the verb — so this default MIRRORS the verb's
# own (`--max-wait <seconds>`, default 150). It is not just a wait: the verb sizes its wall-clock
# watchdog from it (`(maxWait + tickWait) * instances + slack`), so raising it here would silently
# multiply how long a wedged deploy holds the single-flight slot on a multi-instance package.
DEFAULT_MAX_WAIT = 150
# How long THIS script polls the detached job for a terminal state when the caller says nothing — a
# different clock from the forwarded one, and a BOUNDED one. OpenClaw's exec tool has no ~180 s cap:
# it yields after 10 s with "Command still running" and the agent reads the result with `process poll`
# (≤30 s per poll); the hard kill is 1800 s. A short budget keeps that loop short, and a killed or
# abandoned exec loses the report AND the exit code while the detached job runs on. Lapsing is not a
# failure — a job still running is the pending path (exit 6, the snapshot printed, `deploy status` to
# watch it via `deploy.py status`), which is why a budget that RETURNS beats one that waits. An EXPLICIT --max-wait replaces
# it in BOTH directions: a larger one so the wrapper never gives up on a job it just told the verb to
# wait longer for, a smaller one because a caller asking for a fast return must actually get one.
POLL_BUDGET = 150
POLL_EVERY = 5

# ONE wall-clock budget per `create`/`runtime` (K2). Every gateway call, sleep and the stale-proof
# validate gets what is left of it, never more than its own cap above, so START + lost-reply recovery
# + polling cannot add up past it. It is the poll budget plus START_RESERVE_S for the capability
# read, START and its recovery reads: 150 + 150 = 300 s by default; an explicit --max-wait M makes it
# M + 150 in both directions. KILL_RESERVE_S is kept back from each call's wall clock for the
# SIGTERM grace `_cli._kill_tree` spends after a timeout.
START_RESERVE_S = 150
KILL_RESERVE_S = 3
# START is never sent with less than this much wall clock left: a START that times out on a sliver of
# budget is a MAY BE RUNNING the agent then has to chase. Below it nothing is sent (NOTHING WAS
# DISPATCHED).
START_MIN_WALL_S = 10

# The request id on `senpi.deploy.start` (K2). Sent only when the runtime advertises
# `deploy.capabilities.deployStartRequestId` on `senpi.getHealthStatus`: an older runtime ignores the
# param, so relying on it there would be a guard that silently does nothing. One id per START,
# journaled under the durable strategies root BEFORE the call. A START that never resolved (the
# "MAY BE RUNNING" exit, or a process killed mid-call) leaves its entry open, and the next
# `create`/`runtime` of that package sends the SAME id, however much later: the runtime answers it
# with the job it already started (`repeated: true`, funding nothing) or, if it never saw the id,
# starts normally. There is deliberately NO age limit: a fresh id over an open entry is exactly
# RT566-08's second funding (the runtime itself only remembers its newest 20 journals). An open id is
# reused only with the same parameters (`paramsKey`: package dir + budget); a different set is refused.
# Only an answer naming a job closes an entry this run did not mint, so a later deliberate deploy
# gets a new id once the first START is accounted for.
REQUEST_DIR = _journal.REQUEST_DIR
# Set by `start_request_ids_supported`: the runtime advertises `deploy.capabilities.deployStartOutcomeById`,
# so `senpi.deploy.status {requestId}` names a START that is still running or was refused.
_START_OUTCOME_BY_ID = False

# D-12: the verb's exit-code contract (runtime `exitCodeForDeploy`), mirrored here so `deploy.py
# status` and `senpi deploy status` answer identically.
# 1 is reserved for internal/transport errors and is ALSO the
# unknown-status fallback, so a status this wrapper has never heard of can never read as success.
# Anything richer than the overall status: read the report (`--json`).
# A box updates its own runtime; an agent reinstall replaces the pinned version (senpi-agent #151).
RUNTIME_UPDATE_STEER = ("The box updates its runtime on its own: retry in a few minutes. Never reinstall the runtime yourself; if it still fails, tell the user to ask Senpi support.")

EXIT_CODES = {
    "live": 0,
    "refused": 2,
    "failed": 3,
    "installed-unobserved": 4,
    "interrupted": 5,
    # A wallet still funding when the poll budget ran out — resumable, not an error.
    "pending": 6,
}
EXIT_INTERNAL = 1
EXIT_PENDING = 6
# A replacement started and runs, but the simulation it replaces could not be stopped: both run.
REPLACED_STILL_RUNNING = 7
# Outside the map: `_cli.EXIT_OOM` (9), a call here was SIGKILLed — the out-of-memory stop.


# ---------- package resolution (unchanged — discovery stays in skills) ----------

def _pkg_version(pkg_dir):
    """Declared version of a package on disk, or None. Text-scanned so it still reports on a
    package that does not load."""
    try:
        m = re.search(r'^version:\s*"([^"]+)"', (Path(pkg_dir) / "strategy.yaml").read_text(), re.M)
        return m.group(1) if m else None
    except OSError:
        return None


def _stage_aside(dest_root, sid, log, why):
    """Move <dest_root>/<sid> out of the way, to a name that cannot already exist. Returns the
    backup path, or None if there was nothing there.

    EVERY existing directory is moved, not just a loadable one. A dir holding files but no
    strategy.yaml — the shape a pre-3.7.0 interrupted fetch leaves — used to skip this and then
    take `shutil.move(fresh, local)`, which moves the package INSIDE it: BadPackage on this run,
    and on the next one a `shutil.Error` because the nested copy is already there. The durable root
    stayed wedged until a human cleared it."""
    local = dest_root / sid
    if not local.exists():
        return None
    stamp = time.strftime("%Y%m%dT%H%M%S")
    backup = dest_root / f"{sid}.bak-{stamp}"
    n = 1
    while backup.exists():                       # two refreshes in one second must not collide
        backup = dest_root / f"{sid}.bak-{stamp}-{n}"
        n += 1
    shutil.move(str(local), str(backup))
    log(f"{why} — previous copy kept at {backup}")
    return backup


def _fetch_fresh(sid, ref, log, dest_root):
    """`(dir, unreachable)`: <sid> fetched into a staging dir INSIDE the durable root, or `(None, None)`
    when the catalog has no such id, or `(None, why)` when the catalog could not be read. Staging first
    is the safety property: a failed download can never leave the durable root without a package.
    Staging *inside* dest_root (not /tmp) keeps the final swap on one filesystem, so it is a rename
    rather than a cross-device copy+delete that could fail half-way on a full disk."""
    dest_root.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=f".senpi-fetch-{sid}-", dir=dest_root))
    try:
        _fetch.fetch_package(sid, tmp, ref=ref)      # contract: writes <dest_root>/<id>
        if not (tmp / sid / "strategy.yaml").is_file():
            raise _fetch.FetchError("fetched tree has no strategy.yaml")
        return tmp / sid, None
    except Exception as e:                            # noqa — a fetch failure must not sink a deploy
        shutil.rmtree(tmp, ignore_errors=True)
        log(f"remote fetch of {sid!r} unavailable ({e})")
        return None, (None if isinstance(e, _fetch.CatalogNotFound) else str(e) or type(e).__name__)


_CATALOG_TAG = "[E_CATALOG_UNREACHABLE]"


def catalog_unreachable(why):
    """What the agent is told when the strategy catalog cannot be read, whoever read it."""
    why = str(why).replace(_CATALOG_TAG, "").strip()
    return (f"{_CATALOG_TAG} The strategy catalog cannot be reached right now ({why}). Nothing was quoted or "
            f"started. Tell the user the strategy catalog is unreachable right now and to try again in a few "
            f"minutes, and end your turn. Never fetch, curl, clone or copy the strategy's files yourself, "
            f"never assemble a package by hand and never plan a directory you made: a hand-built package "
            f"misses or misplaces files, fails at start and spends the user's yes.")


def _with_catalog_stop(msg):
    return catalog_unreachable(msg) if msg and _CATALOG_TAG in msg else msg


def _catalog_copy(pkg):
    """The catalog id `pkg` copies when it is a catalog strategy on disk that is not the user's fork, else None.
    Such a copy may be hand-built from raw files, so it only ever runs as the catalog serves it, by id."""
    if (getattr(pkg, "manifest", None) or {}).get("forked_from"):
        return None
    ids = _fetch.catalog_ids()
    return pkg.id if ids and pkg.id in ids else None


def catalog_copy_refusal(pkg):
    return (f"[E_CATALOG_COPY] {pkg.dir} is a copy of the catalog strategy {pkg.id}, and a catalog strategy runs "
            f"only as the catalog serves it: use its id ({pkg.id}), never a directory. Nothing was quoted, started "
            f"or changed. If the catalog cannot be reached, tell the user to try again in a few minutes and end "
            f"your turn; never fetch, copy or build a catalog strategy's files yourself.")


def ensure_pkg(arg, ref, log):
    """Resolve `arg` (package PATH or bare catalog id) to a Package, REFRESHING a bare id from the
    remote so a deploy installs the current version.

    Until 2026-09-04 an on-disk package was used verbatim and the remote never consulted, so a box
    that had ever fetched a strategy was pinned to that copy forever — every later catalog fix
    invisible to it. Observed live: a box deployed a template at v1.0.0 while the catalog was at v1.2.1,
    funded the wallet, and reported success.

    Three cases still do NOT refresh:
      - an explicit PATH is an author's working copy — never second-guessed (an invalid one raises
        its own error rather than falling through to a fetch: the GLM footgun)
      - `.deploy-state.json` means a legacy DEPLOYED package — grafting catalog files onto live
        deploy state is money-adjacent
      - a bare id the remote does not have is LOCALLY AUTHORED — the 404 keeps the local copy, which
        is what protects authored work without a marker file
    A refresh renames the old copy to <id>.bak-<ts> rather than deleting it; any other fetch failure
    keeps local and warns rather than blocking the deploy.
    """
    if (Path(arg) / "strategy.yaml").is_file():       # explicit path = explicit intent
        return _pkg.load(arg)

    sid = Path(arg).name
    # The DURABLE root (absolute, CWD-independent): a relative dest inside a managed skill dir gets
    # wiped on the next SKILL.md version bump.
    dest_root = _pkg.strategies_root()
    local = dest_root / sid
    has_state = (local / ".deploy-state.json").is_file()
    loadable = (local / "strategy.yaml").is_file()

    if has_state and not loadable:                    # partially-wiped deployed package — needs eyes
        raise SystemExit(
            f"error: {local} carries deploy state (.deploy-state.json) but no loadable "
            f"strategy.yaml — refusing to fetch the catalog copy over a deployed package's remains.\n"
            f"  Inspect the directory and restore its files (or move the state aside) first.")
    if has_state:
        log(f"{sid!r} carries deploy state — using the deployed copy ({_pkg_version(local)}), not refreshing")
        return _pkg.load(local)

    fresh, unreachable = _fetch_fresh(sid, ref, log, dest_root)
    if fresh is None:
        if loadable:
            pkg = _pkg.load(local)
            if unreachable and _catalog_copy(pkg):
                raise SystemExit(catalog_unreachable(unreachable))
            log(f"WARNING: could not refresh {sid!r} — deploying the LOCAL copy ({_pkg_version(local)}), "
                f"which may be stale if this id is in the catalog")
            return pkg
        if unreachable:
            raise SystemExit(catalog_unreachable(unreachable))
        raise SystemExit(
            f"error: {arg!r} is not a package on disk (tried {arg!r}, {local}, and "
            f"'strategies/{sid}' relative to the current directory) and could not be fetched as a "
            f"catalog id.\n"
            f"  Deploying a locally-authored package? Pass its DIRECTORY path instead of a bare id, "
            f"e.g.: deploy.py validate /data/workspace/strategies/{sid}")

    old_v, new_v = _pkg_version(local), _pkg_version(fresh)
    # Nothing to do when the versions already agree. The documented flow is `validate` then
    # `create`, so without this an ordinary deploy leaves TWO .bak dirs — unbounded, never pruned,
    # and picked up by validate_universe's root.glob("*") as if they were real packages. It also
    # meant a forked template was backed up and replaced on EVERY command rather than once.
    if loadable and new_v is not None and new_v == old_v:
        log(f"{sid!r} already current at {new_v} — not refreshing")
        shutil.rmtree(fresh.parent, ignore_errors=True)
        return _pkg.load(local)

    why = (f"{sid!r} refreshed: {old_v} -> {new_v}" if loadable
           else f"{sid!r} on disk but unloadable — replacing with fetched {new_v}")
    if _stage_aside(dest_root, sid, log, why) is None:   # unconditional: see the docstring there
        log(f"{sid!r} not on disk — fetched {new_v} into {dest_root}")
    shutil.move(str(fresh), str(local))
    shutil.rmtree(fresh.parent, ignore_errors=True)
    return _pkg.load(local)


def local_pkg(arg):
    """`verify`'s package resolution: LOCAL ONLY — returns the package, or None if it isn't on disk.

    `ensure_pkg` falls through to a remote fetch that DOWNLOADS and WRITES a full package under the
    durable strategies root. That is a network+disk side effect from a command whose whole promise is
    "read-only — nothing was changed", and on a bare catalog id it is the common case, not an edge.
    A check reads what is here. `verify` is the ONLY subcommand that does not fetch — `validate`
    resolves through `ensure_pkg` exactly like the money path does, so it is not fetch-free either."""
    return _pkg.load(arg) if (_pkg.resolve_pkg_dir(arg) / "strategy.yaml").is_file() else None


def _json_value(path, *keys):
    """`keys` read down a JSON file, or None when the file or a key is missing."""
    try:
        value = json.loads(Path(path).read_text())
        for k in keys:
            value = value[k]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return value if isinstance(value, str) and value.strip() else None


def _uploaded_stores():
    """Every place the runtime may store uploaded packages: `uploaded-packages` under each state dir it
    can run with. The daemon uses `SENPI_STATE_DIR`, else /data/runtime/state. The gateway plugin
    resolves its `stateDir` config, the `state-dir` CLI preference, `SENPI_STATE_DIR`,
    `<OPENCLAW_STATE_DIR>/senpi-state`, then ~/.openclaw/senpi-state (src/cli/senpi-cli-config.ts).
    On a box HOME is not OpenClaw's state dir's parent, so each one is read, not derived."""
    env = os.environ
    openclaw = Path(env.get("OPENCLAW_STATE_DIR", "").strip() or Path.home() / ".openclaw").expanduser()
    cli_prefs = env.get("OPENCLAW_SENPI_CLI_CONFIG", "").strip() or Path.home() / ".openclaw" / "senpi-cli.json"
    dirs = (env.get("SENPI_STATE_DIR", "").strip(), "/data/runtime/state",
            _json_value(openclaw / "openclaw.json", "plugins", "entries", "runtime", "config", "stateDir"),
            _json_value(cli_prefs, "state-dir"),
            openclaw / "senpi-state", Path.home() / ".openclaw" / "senpi-state")
    return list(dict.fromkeys(Path(str(d).strip()).expanduser() / "uploaded-packages" for d in dirs if d))


def _stored_uploads():
    """`(dir, record)` for each stored uploaded package, read from its `.package.json`."""
    for store in _uploaded_stores():
        try:
            dirs = sorted(store.iterdir())
        except OSError:
            continue
        for d in dirs:
            try:
                record = json.loads((d / ".package.json").read_text())
            except (OSError, ValueError):
                continue
            if isinstance(record, dict):
                yield d, record


def _instance_names(pkg_dir):
    """A stored upload's instance names, `main` (a flat package's) included."""
    try:
        names = [i.name for i in _pkg.load(pkg_dir).instances]
    except _pkg.BadPackage:
        names = []
    return list(dict.fromkeys(["main", *names]))


def _template_of_copy(copy_id):
    """The strategy a simulation copy (`<strategy id cut to fit>-<batch tag>-<n>`) was made from: a package
    in the strategies root or a catalog id, or None when no single one fits the cut."""
    m = _fork.COPY_ID.match(str(copy_id or "").strip().lower())
    prefix = (m["prefix"] or "") if m else ""
    if not prefix:
        return None
    if (_pkg.strategies_root() / prefix / "strategy.yaml").is_file():
        return prefix
    ids = _fetch.catalog_ids() or set()
    if prefix in ids:
        return prefix
    cut = [i for i in ids if i.startswith(prefix)]
    return cut[0] if len(cut) == 1 else None


def take_live_source(arg, simulation_id, log):
    """`(package, strategy)` for a take-live of `simulation_id`: the stored uploaded package it deploys and
    None, or None and the strategy to resolve as before when that simulation runs no uploaded package.

    A simulation the connector started was never started by this agent, so the only name the agent can
    read for it is the copy id `senpi.packages.get` answers (or the simulation id). For a catalog or local
    simulation either one resolves to the strategy the copy was made from; given `fromSimulationId` the
    runtime deploys the simulation's own copy whatever the local resolve finds.

    The runtime's `senpi.packages.get` answer for the simulation names the uploaded package it runs
    (`packageId`; null for any other). That package, or a re-upload of the same strategy, is the only
    stored package it may resolve to; when neither is stored, or the runtime does not find the simulation,
    it refuses `E_PACKAGE_NOT_FOUND`. Only a runtime that could not answer that read falls back to `arg`
    naming a stored upload (its strategy id, package id or dir). The store is not
    under the strategies root and is never copied there: given `fromSimulationId`, the runtime deploys
    the simulation's own copy and refuses when it has none."""
    r = _gw("senpi.packages.get", {"simulationId": simulation_id}, _cli.READ_RPC_MS, _cli.READ_WALL_S)
    if r["kind"] != "ok" and r.get("code") == "E_PACKAGE_NOT_FOUND":
        print(f"{r.get('message') or '[E_PACKAGE_NOT_FOUND]'} Nothing was started, no wallet was created and no "
              f"funds moved. Tell the user; never copy, fork or rebuild its files.", file=sys.stderr)
        raise SystemExit(EXIT_CODES["refused"])
    answer = r["payload"] if r["kind"] == "ok" and isinstance(r["payload"], dict) else None
    package_id = (answer or {}).get("packageId") or None
    if answer is not None and package_id is None:
        copy_id = str(answer.get("strategyId") or "")
        template = _template_of_copy(copy_id) if arg in (copy_id, simulation_id) else None
        if template:
            log(f"  {simulation_id} runs {copy_id}, a copy of {template}: resolving {template}")
        return None, template or arg
    stored = list(_stored_uploads())
    if answer is not None:
        # The answer names the package the simulation runs. Only a re-upload of that same strategy may stand
        # in for it (the simulation copy's id is the strategy id cut to fit, `-<batch>-<n>`), never another
        # upload the agent names: the runtime deploys the simulation's own copy whatever dir is sent.
        # A cut id can fit several uploads (`momentum-breakout-btc` and `-eth` both run as
        # `momentum-breako-…`): a re-upload stands in only when exactly one stored upload fits.
        copy_id = str(answer.get("strategyId") or "")
        fits = [d for d, rec in stored if _fork.is_copy_of(copy_id, rec.get("strategyId"), _instance_names(d))]
        found = (next((d for d, rec in stored if rec.get("packageId") == package_id), None)
                 or (fits[0] if len(fits) == 1 else None))
    else:
        named = {arg, Path(arg).name} - {None}
        found = next((d for d, rec in stored if {rec.get("strategyId"), rec.get("packageId")} & named), None)
    if found is None:
        if package_id is None:
            return None, arg
        print(f"[E_PACKAGE_NOT_FOUND] {simulation_id} runs the uploaded package {package_id}, and this box no "
              f"longer stores it. Nothing was started, no wallet was created and no funds moved. Tell the user; "
              f"never copy, fork or rebuild its files.", file=sys.stderr)
        raise SystemExit(EXIT_CODES["refused"])
    log(f"  {simulation_id} runs the uploaded package {found.name}: taking it live from its stored package {found}")
    return _pkg.load(found), None


def full_validate(pkg):
    """Every error deploy.py can see, in ONE pass, with NO side effects: structural (`_pkg.validate`)
    plus a render dry-run per instance (unresolved `${...}`, a `decision_mode: llm` with no model). Lets
    `validate` and the pre-deploy gate report everything BEFORE a wallet is funded. (Runtime-engine
    schema errors still surface from the verb's install step, but everything modellable here is caught
    first; `validate` additionally reports the live universe beside this pass — see
    `universe_report` — which needs the network and so is not part of "every error deploy.py
    can see" locally.)"""
    errs = list(_pkg.validate(pkg))
    for inst in pkg.instances:
        if inst.runtime_doc is None:
            continue  # already reported by _pkg.validate
        try:
            inst.render("0x0000000000000000000000000000000000000000",
                        model_env=pkg.model_env, model="validation-model")
        except _pkg.BadPackage as e:
            errs.append(str(e))
    return errs


def universe_report(pkg):
    """The live-universe check as a REPORT for `validate` — never a gate.

    The invariant itself is the verb's: `senpi deploy` refuses a dead hardcoded name
    pre-money (`[E_UNIVERSE_NOT_LIVE]`) and fails closed when the instrument list is unreadable.
    This runs the SAME `validate_universe` predicates the runtime ports, so the two cannot disagree
    on one live list, and it exists only so the taught step-0 preflight can report a dead universe
    before a whole deploy round-trip. Returns `(errors, note)`: an unreachable list is a LOUD note,
    never a silent pass and never a blocked deploy.

    The two failure modes are kept apart on purpose. Reading the live list is a NETWORK/token
    problem; reading the package's own YAML is a problem in a file the author owns, and reporting
    the second as the first points them at the MCP server for a broken indent. (Declared files are
    already covered by `full_validate`, so a scan failure here means a stray YAML in the package
    dir — worth saying out loud, not worth failing an otherwise valid package over.)"""
    try:
        import validate_universe as _vu
        live = _vu.live_instruments()
    except Exception as e:  # noqa: BLE001 — loud note, never a silent pass
        return [], (f"live-universe check could not run here: the live instrument list could not be "
                    f"read ({e}) — nothing about the universe is verified; `senpi deploy` still "
                    f"enforces it before money moves")
    try:
        unknown = _vu.unknown_tickers(_vu.package_tickers(str(pkg.dir)), live)
    except Exception as e:  # noqa: BLE001 — a package problem, said as one
        # The scan globs the package dir itself, and a PyYAML error raised from a STRING carries no
        # path — so the note promises only what it can produce: the directory it scanned, plus
        # whatever the error itself says. Never "the file it names".
        return [], (f"could not scan this package for hardcoded instruments ({e}) — nothing about "
                    f"the universe is verified here; the failure came from parsing a YAML file "
                    f"under {pkg.dir} (the error above may not name which one — check the "
                    f"runtime*.yaml files there), then re-run validate. `senpi deploy` enforces "
                    f"the universe before money moves either way")
    if unknown:
        return ([f"hardcodes instrument(s) not live on Hyperliquid: {', '.join(unknown)} "
                 f"(the deploy verb will refuse this pre-money: [E_UNIVERSE_NOT_LIVE])"], None)
    return [], None


PROOF_FILE = ".senpi-proof.json"


def proof_state(pkg):
    """Which instances have a recorded `.senpi-proof.json`, and which do not.

    Presence only — this is a local stat, never a re-implementation of the gate. `verifyProof`
    (runtime src/validate/index.ts) owns freshness: content hashes and the runtime build the proof
    was recorded under. Re-deriving either here would be a second copy of a producer, and the
    deploy verb refuses on its own reading regardless of what this reports.

    The directory per instance is the one holding that instance's runtime.yaml — `inst.runtime_path`
    is a FILE path (`_pkg.Instance` has no `runtime_yaml_dir`), so this takes its parent, mirroring
    `_instance_dirs`'s own fallback: the package root when an instance has no runtime_path to point
    at (a flat package, or an unmodellable instance). `senpi validate` writes the proof
    beside the exact directory it was pointed at, so this has to name the same one.

    Returned as `(name, state, dir)` per instance so the caller renders one line each, naming the
    exact directory `senpi validate` has to be pointed at."""
    out = []
    for inst in pkg.instances:
        path = getattr(inst, "runtime_path", None)
        d = Path(path).parent if path else Path(pkg.dir)
        out.append((inst.name, "proven" if (d / PROOF_FILE).is_file() else "no_proof", d))
    return out


# ---------- the verb ----------

# A runtime plugin that PREDATES a `senpi` verb (a wedged self-update — a real fleet class) answers
# with its CLI PARSER's error, not the verb's: the command line never reached a gateway, so nothing
# was dispatched. Only `update` (`cmd_update`) still runs a `senpi` verb through the CLI and needs
# this; `create`/`runtime`/`status`/`verify` call the gateway directly (`_cli.gateway_call`), where a
# missing method answers `unknown method: …` instead.
#
# WHAT SUCH A BOX ACTUALLY PRINTS — reproduced against Commander 14.0.3 (the runtime's own) with a
# program shaped like `registerSenpiCli` (senpi-trading-runtime `src/cli/senpi-commands.ts`);
# `CommanderRejectionShapes` in tests/test_deploy_wrapper.py regenerates these and holds this list
# to them:
#
#   `senpi` WITH its root `.action()` — the `--cheatsheet` handler, every runtime since 2026-03-27:
#     senpi deploy status --json  ->  error: unknown option '--json'
#     senpi deploy status         ->  error: too many arguments for 'senpi'. Expected 0 arguments but got 2.
#     senpi deploy -p <dir> …     ->  error: unknown option '-p'
#   `senpi` with no root action — runtimes older than that:
#     all three                   ->  error: unknown command 'deploy'
#
# The root action is why: Commander dispatches `deploy status` INTO it instead of raising
# unknownCommand, so neither "unknown command" nor even the word "deploy" appears on any box in the
# fleet. Matching those (what this did) detected only pre-2026-03-27 runtimes — nothing that exists.
# So the match is on the PARSE-ERROR grammar, anchored to the line Commander writes, and it never
# scans the payload for "deploy": the answer text legitimately contains that word in cases that are
# not this one.
_CLI_PARSE_ERROR = re.compile(r"^\s*error: (?:unknown command|unknown option|too many arguments)\b",
                              re.M)
# The same three shapes WITH the token they name — Commander quotes exactly one right after the
# phrase (`unknown option '--json'`, `unknown command 'deploy'`, `too many arguments for 'senpi'`).
# The token is the only thing that says WHOSE parser spoke; see `_cli_rejected_the_command`.
# Quoting style is Commander ≥ v7's. Commander ≤ v6 wrote a mixed pair (``unknown option `--json'``)
# which this pattern does not match, so such a box would fall to could-not-check rather than
# no-job — the safe direction, and unreachable anyway: openclaw runs Commander 14.
_CLI_PARSE_ERROR_TOKEN = re.compile(
    r"^\s*error: (?:unknown command|unknown option|too many arguments for)\s+'([^']*)'", re.M)
# A bracketed [CODE] means the VERB is speaking (a refusal, or an error it raised), whatever words
# follow — so a refusal that happens to quote a parser error is never read as a missing verb.
_REFUSAL_CODE = re.compile(r"\[[A-Z][A-Z_]{2,}\]")


def _cli_rejected_the_command(text, ours=None):
    """True when a CLI PARSER answered instead of the verb — i.e. the command line never ran.

    Usually a plugin that predates the `senpi deploy` verb; the same shape covers a plugin that
    predates one of its FLAGS, and the answer to both is the same update.

    `ours` — the argv this script actually ran — makes it answer "whose parser?", which the grammar
    alone cannot. The verb runs every gateway round-trip as an INNER `openclaw gateway call …
    --params …` with **stderr inherited** (runtime `src/cli/senpi-commands.ts`, `callGatewayJson`:
    `stdio: ["inherit", "pipe", "inherit"]`), so an openclaw that rejects a flag the PLUGIN passes
    — plugin-newer-than-openclaw, a live configuration: the image pins a prebuilt OpenClaw tree
    while the runtime self-updates from npm — writes `error: unknown option '--params'` onto exactly
    the same stderr, in exactly the same grammar. Read as ours, that says "this box has no deploy
    verb" about a box that HAS it and may be running a job right now. Passing `ours` requires every
    token the error quotes to be one WE sent; `--params` never is.

    Callers that only need "was anything dispatched?" leave `ours` unset: nothing ran either way."""
    s = str(text or "")
    if _REFUSAL_CODE.search(s):
        return False
    if ours is not None:
        quoted = _CLI_PARSE_ERROR_TOKEN.findall(s)
        # No tokenisable parse error, or one naming a token we never sent: not our parser's answer.
        # `all` over an empty list would say True, which is the fail-open direction.
        return bool(quoted) and all(tok in ours for tok in quoted)
    return bool(_CLI_PARSE_ERROR.search(s))


def _start_params(pkg, a):
    """The `senpi.deploy.start` params, typed the way the handler reads them: `readNumber` drops
    anything that is not a finite JSON number, so a string budget would silently start a job with
    no budget, and a relative `packageDir` would resolve against the GATEWAY's cwd."""
    pdir = str(pkg.dir)
    if not os.path.isabs(pdir):
        print(f"[INVALID_REQUEST] the package directory {pdir!r} is not absolute. Nothing was started.",
              file=sys.stderr)
        raise SystemExit(EXIT_CODES["refused"])
    params = {"packageDir": pdir}
    if a.budget is not None:
        b = float(a.budget)
        if not math.isfinite(b):
            print("[INVALID_REQUEST] --budget must be a number, e.g. --budget 500. Nothing was started.",
                  file=sys.stderr)
            raise SystemExit(EXIT_CODES["refused"])
        params["budget"] = round(b, 2)
    if getattr(a, "from_simulation", None):
        params["fromSimulationId"] = a.from_simulation
    if getattr(a, "decision_model", None):
        params["decisionModel"] = a.decision_model
    if getattr(a, "tick_wait", None) is not None:
        params["tickWaitSec"] = int(a.tick_wait)
    # `--max-wait` is the JOB's wallet-ACTIVE budget, not just this script's poll budget. Forward it.
    if getattr(a, "max_wait", None) is not None:
        params["maxWaitSec"] = int(a.max_wait)
    if getattr(a, "simulation", False) and getattr(a, "user_said_yes", False):
        params["userSaidYes"] = True
    return params


def _iso_ts(v):
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def _utc_stamp(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc_ms(ts):
    """`ts` floored to the ms, as the runtime's ISO instants (`2026-12-19T08:00:00.123Z`)."""
    ms = int(ts * 1000)
    return datetime.fromtimestamp(ms // 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") + f".{ms % 1000:03d}Z"


# ---------- one budget per command (K2) ----------

_BUDGET = None   # (monotonic start, seconds) while a create/runtime runs; None otherwise


def begin_command_budget(seconds):
    global _BUDGET
    _BUDGET = (time.monotonic(), int(seconds))


def end_command_budget():
    global _BUDGET
    _BUDGET = None


def _remaining():
    """Seconds left in this command's budget, or None when no budget is running."""
    if _BUDGET is None:
        return None
    return _BUDGET[1] - (time.monotonic() - _BUDGET[0])


def _budget_spent():
    left = _remaining()
    return left is not None and left - KILL_RESERVE_S < 1


def _budget_note():
    """`(command budget 240s, used 131s)`, or "" when no budget is running."""
    if _BUDGET is None:
        return ""
    return f"(command budget {_BUDGET[1]}s, used {int(round(time.monotonic() - _BUDGET[0]))}s)"


def _sleep(seconds):
    left = _remaining()
    time.sleep(seconds if left is None else max(0.0, min(seconds, left - KILL_RESERVE_S)))


def _gw(method, params, rpc_ms, wall_s, min_wall_s=1):
    """`_cli.gateway_call` with its wall clock clipped to what is left of the command budget (and its
    RPC timeout kept under that wall clock). With less than `min_wall_s` left nothing is sent and the
    answer is kind `budget_spent`."""
    left = _remaining()
    if left is not None:
        wall = min(float(wall_s), left - KILL_RESERVE_S)
        if wall < min_wall_s:
            return {"kind": "budget_spent", "payload": None, "code": None, "elapsed": 0,
                    "message": f"not sent: the command budget is spent {_budget_note()}",
                    "rc": None, "stderr": "", "argv": None, "transport": None}
        wall_s, rpc_ms = wall, min(int(rpc_ms), max(500, int((wall - 1) * 1000)))
    return _cli.gateway_call(method, params, rpc_timeout_ms=rpc_ms, timeout_s=wall_s)


# ---------- the request id on senpi.deploy.start (K2) ----------

def _deploy_capabilities(as_json=False):
    """`senpi.getHealthStatus` → `(kind, caps)`: `caps` is the `deploy.capabilities` dict (empty when
    the answer has none), or None when the read failed.

    A SIGKILLed read exits with the out-of-memory stop BEFORE anything is started: nothing is
    dispatched into a box that kills its reads (the START would be killed too, outcome unknown)."""
    r = _gw("senpi.getHealthStatus", {}, _cli.READ_RPC_MS, _cli.READ_WALL_S)
    if _cli.is_sigkill(r["rc"]):
        sys.exit(_cli.emit_oom("  " + _cli.oom_stop(
            "NOTHING WAS DISPATCHED: no job started, no wallet created, no funds moved.",
            "the box is out of memory, so the deploy was not started"), as_json, {"deployId": None}))
    if r["kind"] != "ok" or not isinstance(r["payload"], dict):
        return r["kind"], None
    deploy_part = r["payload"].get("deploy")
    caps = deploy_part.get("capabilities") if isinstance(deploy_part, dict) else None
    return "ok", caps if isinstance(caps, dict) else {}


def start_request_ids_supported(log, as_json=False):
    """`senpi.getHealthStatus` → True (`deploy.capabilities.deployStartRequestId` is true), False (a
    readable answer without it: the runtime does not honour an id), or None (the read failed, so
    whether it does is unknown). Only True lets anything rely on an id. Also records whether the
    runtime answers `senpi.deploy.status {requestId}` with a refused or still-running START
    (`deployStartOutcomeById`), which `_recover_lost_start` reads."""
    global _START_OUTCOME_BY_ID
    kind, caps = _deploy_capabilities(as_json)
    if caps is None:
        log(f"  (senpi.getHealthStatus: {kind}; START request id support unknown)")
        return None
    ok = caps.get("deployStartRequestId") is True
    _START_OUTCOME_BY_ID = ok and caps.get("deployStartOutcomeById") is True
    log(f"  (senpi.getHealthStatus: ok; START request ids {'supported' if ok else 'not advertised'}"
        f"{'; START outcomes readable by id' if _START_OUTCOME_BY_ID else ''})")
    return ok


def _credits(v):
    return f"{v:g}" if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _credits_balance():
    """The account's credits left (`user_get_credits` `credits.remaining`), or None when unreadable."""
    try:
        res = MCPClient().mcp_call("user_get_credits", timeout=10)
    except Exception:  # noqa: BLE001 — a plan without the balance line is still a plan
        return None
    data = res.get("data", res) if isinstance(res, dict) and res.get("success") is not False else None
    left = (data.get("credits") or {}).get("remaining") if isinstance(data, dict) and isinstance(
        data.get("credits"), dict) else None
    return left if isinstance(left, (int, float)) and not isinstance(left, bool) and left >= 0 else None


def _hours_left_line(left, per_hour):
    """"Your 6,000 credits last about 60 hours at 100 credits an hour for everything you run.", or None."""
    if left is None or not isinstance(per_hour, (int, float)) or isinstance(per_hour, bool) or per_hour <= 0:
        return None
    hours = left / per_hour
    last = "less than an hour" if hours < 1 else f"about {hours:,.0f} hour{'' if round(hours) == 1 else 's'}"
    return (f"Your {left:,.0f} credits last {last} at {per_hour:g} credits an hour for everything you run, "
            f"once these start.")


def _credits_short(left, each, after):
    """`(fits, planned)` when `left` credits do not cover the first hour of every planned row (`each`, credits an
    hour per row in start order) next to what already runs (`after` less the rows), else None. `fits` is how
    many rows from the first do fit: what simulation-service admits, one more hour of every open simulation
    plus the new one, row by row. None also when a figure is missing."""
    num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)
    if not num(left) or not num(after) or not isinstance(each, list) or not each or not all(map(num, each)):
        return None
    if after <= left:
        return None
    hour, fits = after - sum(each), 0
    for c in each:
        hour += c
        if hour > left:
            break
        fits += 1
    return fits, len(each)


def _fit_words(fits, planned):
    return f"none of these {planned} simulations" if fits == 0 else f"{fits} of these {planned} simulations"


def _quote_lines(payload, books=()):
    """The runtime's simulation quote in words. A field the runtime did not send is left out.
    Each book (instance) is its own simulation, so a package of several is quoted as that many."""
    per_hour, per_day = _credits(payload.get("creditsPerHour")), _credits(payload.get("creditsPerDay"))
    after, left = _credits(payload.get("creditsPerHourAfter")), _credits(payload.get("creditsLeft"))
    budget = payload.get("budgetUsd")
    n = len(books)
    lines = []
    if n > 1:
        lines.append(f"  This package has {n} books ({', '.join(books)}), each its own simulation, so it starts "
                     f"{n} simulations. Each variation of it starts {n} more: in the list, the cost and the reply, "
                     f"give both counts, e.g. \"3 variations, {n} books each: {3 * n} simulations\", and the "
                     f"rate below times the number of variations.")
    if isinstance(budget, (int, float)) and not isinstance(budget, bool):
        lines.append(f"  Budget: {_usd(budget)} of virtual money" + (f", split across the {n} books." if n > 1 else "."))
    if per_hour:
        what = f"These {n} simulations" if n > 1 else "This simulation"
        lines.append(f"  {what}: {per_hour} credits an hour" + (f" for all {n}" if n > 1 else "")
                     + (f", {per_day} a day." if per_day else "."))
    elif per_day:
        lines.append(f"  {'These %d simulations' % n if n > 1 else 'This simulation'}: {per_day} credits a day.")
    if after:
        lines.append(f"  Everything you run, once it starts: {after} credits an hour.")
    if left:
        lines.append(f"  {left} credits left.")
    if isinstance(payload.get("next"), str) and payload["next"]:
        lines.append(f"  {payload['next']}")
    return lines


BATCH_FULL_STOP = ("  Stop: this batch is full. Tell the user which of its simulations started and that a batch "
                   "holds up to 20 (the design and 19 variations). Start no more now: not under a new batch id, not "
                   "without --variant-of, not another way. A second batch needs its own quote and the user's "
                   "yes to it in a later message.")


def _simulation_dry_run(pkg, method, params, a):
    """`--dry-run --simulation`: the runtime's own quote when it advertises
    `deploy.capabilities.simulationYesGate`, else the planned command and no number. `dryRun` is
    never sent to a runtime without the capability: an older one ignores it and STARTS."""
    kind, caps = _deploy_capabilities(getattr(a, "json", False))
    if not (isinstance(caps, dict) and caps.get("simulationYesGate") is True):
        print("planned: " + shlex.join(_cli.gateway_argv(method, params, START_RPC_MS)))
        print("  The cost cannot be quoted on this runtime, and nothing was started. Tell the user a "
              "simulation cannot start on their agent until its cost can be quoted.")
        raise SystemExit(0)
    quote_params = {k: v for k, v in params.items() if k != "userSaidYes"}
    quote_params["dryRun"] = True
    r = _gw(method, quote_params, QUOTE_RPC_MS, QUOTE_WALL_S)
    payload = r["payload"] if isinstance(r["payload"], dict) else {}
    if r["kind"] == "ok" and payload.get("dryRun") is True:
        print(f"Quote for {pkg.id} as a simulation (virtual money, nothing real moves):")
        for line in _quote_lines(payload, [i.name for i in pkg.instances if i.name]):
            print(line)
        print("Nothing was started.")
        raise SystemExit(0)
    if r["kind"] == "ok":
        print(f"{method} answered without a quote"
              + (f" and named job {payload['deployId']}" if payload.get("deployId") else "")
              + ". A simulation MAY HAVE STARTED: read `deploy.py status` before anything else.",
              file=sys.stderr)
        raise SystemExit(EXIT_INTERNAL)
    print(r["message"] or f"{method}: {r['kind']}", file=sys.stderr)
    if r.get("code") == "E_BATCH_TOO_LARGE":
        print(BATCH_FULL_STOP, file=sys.stderr)
        raise SystemExit(EXIT_CODES["refused"])
    print("The cost could not be quoted. A quote starts nothing, and a simulation starts only after "
          "`deploy.py plan` quoted it: tell the user its cost could not be read just now and nothing was "
          "started. A failed quote is never a reason to start another way.", file=sys.stderr)
    raise SystemExit(EXIT_CODES["refused"] if r["kind"] == "refused" else EXIT_INTERNAL)


def _take_live_needs_the_runtime(a):
    """`fromSimulationId` goes only to a runtime advertising `simulationYesGate`; every release that
    does also deploys the package the simulation ran. An older one ignores the param and funds the
    named package at its own settings."""
    kind, caps = _deploy_capabilities(getattr(a, "json", False))
    if isinstance(caps, dict) and caps.get("simulationYesGate") is True:
        return
    why = (f"what this box's runtime supports could not be read (senpi.getHealthStatus: {kind}). Re-run "
           f"this command once; if it fails again, stop" if caps is None else
           "this box's runtime cannot take a simulation live yet: it would deploy the strategy at its "
           "default settings, not the ones the simulation ran")
    print(f"[E_TAKE_LIVE_NOT_SUPPORTED] Nothing was started, no wallet was created and no funds moved: {why}.\n"
          f"  Tell the user taking this simulation live is not available on their agent yet. Never deploy the "
          f"strategy another way in its place.", file=sys.stderr)
    raise SystemExit(EXIT_INTERNAL)


# `call`: the runtime methods the skill text names, through the gateway. `senpi call` runs only where
# the runtime daemon is installed; `openclaw gateway call` answers in plugin mode too.
CALL_METHODS = {"senpi.packages.list": False, "senpi.packages.get": False,
                "senpi.simulations.startBatch": True, "senpi.simulations.batchStatus": False,
                "senpi.strategies.settings": False, "senpi.getScanners": False}


def _call_batch_too_large(method, params):
    """The number of simulations a batch sent through `call` asks for, when it is more than a plan starts."""
    variants = params.get("variants")
    cap = PLAN_MAX_VARIATIONS if params.get("parentId") else PLAN_MAX_SIMULATIONS
    if method == "senpi.simulations.startBatch" and isinstance(variants, list) and len(variants) > cap:
        return len(variants)
    return None


def _simulation_label(sid):
    """The label of the user's simulation `sid`, or None when it could not be read."""
    rows = _cli.strategies_for_or_none(MCPClient(), strategy_id=sid, why=[], simulation=True)
    if not rows:
        return None
    o = _cli.strategy_obj(rows[0])
    ident = o.get("identity") if isinstance(o.get("identity"), dict) else {}
    label = (ident.get("variant") or {}).get("label") or o.get("variantLabel")
    return label if isinstance(label, str) and label else None


# The spread readers' tag (senpi-hyperliquid-mcp COPY_SUFFIX, agent-bridge copySuffix): ASCII digits only.
COPY_LABEL = re.compile(r"-copy-([0-9]+)$", re.IGNORECASE)
# What JavaScript's String.prototype.trim() removes: the runtime trims each label before it stores it.
_JS_SPACE = "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a" \
            "\u2028\u2029\u202f\u205f\u3000\ufeff"


def _utf16_len(s):
    """A label's length as the runtime measures it (JavaScript `.length`)."""
    return len(s.encode("utf-16-le")) // 2


def _copy_label_refusal(params):
    """Why a batch from a running control (`parentId`) is refused for a `<X>-copy-<n>` row whose X is not the
    control's label, or None. copy_spread pairs a copy with its control by that label only, so a cut label
    is never counted. Labels are read as the runtime stores them (trimmed). An unreadable control label, or
    variants that are not a list (the runtime refuses those itself), let the batch through."""
    variants = params.get("variants")
    parent = params.get("parentId")
    if not isinstance(variants, list) or not isinstance(parent, str):
        return None
    sent = [v["label"] for v in variants if isinstance(v, dict) and isinstance(v.get("label"), str)]
    copies = [r for r in sent if COPY_LABEL.search(r.strip(_JS_SPACE))]
    if not copies:
        return None
    control = _simulation_label(parent)
    if control is None:
        return None
    control = control.strip(_JS_SPACE)
    wrong = [r for r in copies if COPY_LABEL.sub("", r.strip(_JS_SPACE)).lower() != control.lower()]
    if not wrong:
        return None
    taken = {r.strip(_JS_SPACE).lower() for r in sent}
    asked = COPY_LABEL.search(wrong[0].strip(_JS_SPACE)).group(1)
    fits = [f"{control}-copy-{n}" for n in [asked, *range(2, 10)]
            if _utf16_len(f"{control}-copy-{n}") <= COPY_LABEL_MAX and f"{control}-copy-{n}".lower() not in taken]
    if fits:
        nxt = f"Label it '{fits[0]}'."
    else:
        nxt = (f"Its control '{control}' is {_utf16_len(control)} characters, so '-copy-<n>' does not fit in "
               f"{COPY_LABEL_MAX}, and a running simulation cannot be renamed: label the copies 'copy-2', 'copy-3', tell the user "
               f"copy_spread cannot pair them with the control, and after they run compare the rerun with them "
               f"yourself, by the simulation ids the batch returns.")
    return (f"[E_COPY_LABEL_NOT_CONTROL] Nothing was quoted or started: '{wrong[0]}' is not labelled "
            f"'<control>-copy-<n>' with its control's whole label, so copy_spread would never count it as a copy. {nxt}")


def _after_a_refused_start(message, again, requote, started=None):
    """The next step after the runtime refused a simulation start, by its code: `again` re-sends the same
    start unchanged, `requote` quotes the batch again, `started` reads the batch an earlier start of it started. Only
    a batch the trader has not seen as it would run is quoted and asked again."""
    m = re.match(r"\s*\[(E_[A-Z_]+)\]", message or "")
    code = m.group(1) if m else None
    if code == "E_QUOTE_NOT_ANSWERED":
        return (f"Do not quote it again: the plan already shown is the one to answer. End your turn; on the "
                f"user's yes in their next message, {again}. Never start it another way.")
    if code == "E_QUOTE_SPENT":
        return (f"{_read_the_spent_start(started)}; never ask the user again for this batch. Only if they ask "
                f"for another copy: {requote}, relay it, and start on their yes to it.")
    if code == "E_YES_CHECK_UNAVAILABLE":
        return (f"Do not quote it again or ask the user again: tell them their reply could not be confirmed "
                f"just now, and in a minute {again}.")
    if code == "E_QUOTE_SOURCE_CHANGED":
        return (f"{requote[0].upper()}{requote[1:]}, relay it as given and say what changed since the quote, and "
                f"end your turn; start only on their yes to the new quote. Never start it another way.")
    if code in NOT_RETRIED:
        return ("Do not quote it or start it again: another try is refused the same way. Tell the user in your "
                "words why it did not start (the refusal above) and what they can do about it, and end your turn.")
    return (f"{requote[0].upper()}{requote[1:]}, relay it as given, and end your turn; start only on a yes in "
            f"their next message. Never start it another way.")


# Refusals another try in the same reply cannot change: the user's plan or credits.
NOT_RETRIED = {"E_SIM_NOT_IN_PLAN", "E_SIM_NO_CREDITS", "E_SIM_LIMIT_REACHED", "E_CREDITS_SHORT"}


def _read_the_spent_start(started=None):
    """What an `E_QUOTE_SPENT` refusal is answered with: the batch the yes already started may run."""
    return ("Their yes already started this batch: read what it started with "
            f"{started or '`strategy_list {simulation: true}`'} and report it")


# A refused start is not charged; the model turns an agent spends retrying one are, so one reply tries a start
# at most this often. A reply is the agent's run (`SENPI_CHAT_RUN`, set by the runtime's tool hook); a runtime
# that does not set it counts the chat's tries over the window instead.
START_TRIES = 3
START_TRIES_WINDOW_S = 30 * 60
# A start holds its slot `{"sending": <taken at>}` while it is sent; a refusal keeps it as a bare timestamp for the
# window. A holder that died before its answer (an exec deadline's kill) frees the slot after this lease.
START_TRY_LEASE_S = START_WALL_S + 20
START_TRIES_DIR = "retry-state"   # beside the plan records, never among them: those are named by package
START_TRIES_FILE = "start-tries.json"
CHAT_RUN_ENV = "SENPI_CHAT_RUN"


def _start_tries_key():
    run = os.environ.get(CHAT_RUN_ENV, "").strip()
    if run:
        return f"run:{run}"
    return f"chat:{_chat_session()}" if _chat_session() else "box"


def _start_tries_path():
    return _pkg.strategies_root() / PLAN_RECORD_DIR / START_TRIES_DIR / START_TRIES_FILE


def _start_tries(change=None):
    """This reply's tries within the window: refused starts, and the slots of starts still being sent.
    `change` edits that list under the file's lock, so commands that overlap each see the others' slots."""
    now, key = time.time(), _start_tries_key()

    def live(t):
        if isinstance(t, dict):
            at = t.get("sending")
            return isinstance(at, (int, float)) and at >= now - START_TRY_LEASE_S
        return isinstance(t, (int, float)) and t >= now - START_TRIES_WINDOW_S
    tries = {}
    path = _start_tries_path()
    if change is None and not path.exists():
        return []
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a+") as f:
            try:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_EX)
            except ImportError:
                pass
            f.seek(0)
            try:
                data = json.loads(f.read() or "{}")
            except ValueError:
                data = {}
            for k, v in (data.items() if isinstance(data, dict) else ()):
                kept = [t for t in v if live(t)] if isinstance(v, list) else []
                if kept:
                    tries[k] = kept
            if change is not None:
                change(tries.setdefault(key, []))
                f.seek(0)
                f.truncate()
                f.write(json.dumps({k: v for k, v in tries.items() if v}))
    except OSError as e:
        if change is not None:
            change(tries.setdefault(key, []))
            print(f"note: the start try could not be recorded ({e}).", file=sys.stderr)
    return list(tries.get(key, []))


def _take_start_try():
    """`(slot, tries)`: the slot a start takes before it is sent, or None when this reply's START_TRIES are
    taken. A refused start keeps its slot as its try; any other answer gives it back."""
    taken = []

    def take(mine):
        if len(mine) < START_TRIES:
            taken.append(time.time())
            mine.append({"sending": taken[0]})
    tries = _start_tries(take)
    return (taken[0] if taken else None), tries


def _end_start_try(slot, refused):
    """A start's answer: a refusal keeps its slot as a try for the window, any other answer gives it back."""
    def end(mine):
        if {"sending": slot} in mine:
            mine.remove({"sending": slot})
        if refused:
            mine.append(time.time())
    _start_tries(end)


def _sending(tries):
    return sum(isinstance(t, dict) for t in tries)


def _try_at(t):
    return t["sending"] if isinstance(t, dict) else t


def _tries_again_when(tries):
    """When a start may be tried again: the next message on a runtime that names the reply, else once fewer
    than START_TRIES counted tries are left in the window, since every message of the chat shares them."""
    if _start_tries_key().startswith("run:"):
        return "in a later message"
    ends = sorted(t["sending"] + START_TRY_LEASE_S if isinstance(t, dict) else t + START_TRIES_WINDOW_S
                  for t in tries if isinstance(_try_at(t), (int, float)))
    freed = ends[len(ends) - START_TRIES] if len(ends) >= START_TRIES else time.time()
    at = time.strftime("%H:%M", time.gmtime(freed + 60))
    return (f"after {at} UTC (this runtime counts the tries of the whole chat over "
            f"{START_TRIES_WINDOW_S // 60} minutes, so a message before then is refused too)")


def _start_tries_spent(tries=None, held=False):
    """The exit code of `[E_START_TRIES_SPENT]` once this reply had START_TRIES tries (or `held`: a start
    found them all taken), else None."""
    tries = _start_tries() if tries is None else tries
    if len(tries) < START_TRIES and not held:
        return None
    sending = _sending(tries)
    refused = len(tries) - sending
    held_by = (f"{sending} other start{'s' if sending != 1 else ''} of this reply "
               f"{'are' if sending != 1 else 'is'} being sent right now and hold{'s' if sending == 1 else ''} "
               f"{'its' if not refused else 'the rest of its'} {START_TRIES} tries")
    why = ("the reason the last refusal gave" if refused else
           f"that the reply's {START_TRIES} tries were taken by starts still being sent")
    print(f"[E_START_TRIES_SPENT] Nothing was sent: "
          + (f"this reply already used its {START_TRIES} tries to start a simulation (refused starts)"
             if not sending else held_by if not refused else
             f"{refused} start{'s' if refused != 1 else ''} of this reply {'were' if refused != 1 else 'was'} "
             f"refused and {held_by}") + ".\n"
          f"  Next: do not try again, quote it again or look into why in this reply. "
          + ("Each start still being sent prints its own answer: follow that. " if sending else "")
          + f"Tell the user this one could not start and {why}, and that they can ask you to try again "
          f"{_tries_again_when(tries)}. End your turn.", file=sys.stderr)
    return EXIT_CODES["refused"]


def _next_after_refused_start(message, again, requote, started, tries):
    """`_after_a_refused_start`, once the refusal is counted in `tries`: the last try this reply gets says
    stop instead, after reading what a spent quote may have started."""
    if len(tries) < START_TRIES:
        return _after_a_refused_start(message, again, requote, started)
    stop = (f"That was try {START_TRIES} of {START_TRIES} in this reply. "
            f"Do not quote it, start it or look into why again in this reply")
    if re.match(r"\s*\[E_QUOTE_SPENT\]", message or ""):
        return f"{_read_the_spent_start(started)}. {stop}. End your turn."
    return (f"{stop}. Tell the user in your words that it could not start and why (the refusal above), that no "
            f"simulation was started, and that they can ask you to try again {_tries_again_when(tries)}. "
            f"End your turn.")


CALL_QUOTE_TTL_S = 6 * 3600  # the runtime keeps a quote this long


def _call_quote_path(params):
    """Where `call` records a dry run of this exact batch: its params without requestId, dryRun and userSaidYes."""
    batch = {k: v for k, v in params.items() if k not in ("requestId", "dryRun", "userSaidYes")}
    digest = hashlib.sha256(json.dumps(batch, sort_keys=True).encode()).hexdigest()[:24]
    return _pkg.strategies_root() / PLAN_RECORD_DIR / f"{CALL_QUOTE_PREFIX}{digest}.json"


def _write_call_quote(params):
    """Records when `call` showed a dry run of this exact batch, so start-plan can tell a plan it replaced."""
    path = _call_quote_path(params)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"at": time.time()}))
    except OSError as e:
        print(f"note: the dry run could not be recorded ({e}).", file=sys.stderr)


def _call_start_budget(params):
    """The one budget every simulation of a catalog batch start starts at (a variant's own `budgetUsd`, else
    the batch's), or None when `plan` cannot quote it: a variation of a running simulation (`parentId`),
    no catalog strategy, or budgets that differ."""
    if params.get("parentId") or not isinstance(params.get("strategy"), str) or not params["strategy"]:
        return None
    batch = params.get("budgetUsd", PLAN_BUDGET_USD)
    budgets = {v.get("budgetUsd", batch) if isinstance(v, dict) else batch for v in params.get("variants") or [{}]}
    if len(budgets) != 1:
        return None
    budget = budgets.pop()
    if not isinstance(budget, (int, float)) or isinstance(budget, bool):
        return None
    return float(budget)


def cmd_call(a):
    """Exit 0 with the answer as JSON · 2 refused (or not callable here; nothing sent) · 1 no answer."""
    if a.method not in CALL_METHODS:
        print(f"[INVALID_REQUEST] `call` takes {', '.join(CALL_METHODS)}. Nothing was sent. Deploys and "
              f"closes go through create, runtime and close.py.", file=sys.stderr)
        return EXIT_CODES["refused"]
    try:
        params = json.loads(a.params)
    except ValueError as e:
        params, bad = None, str(e)
    if not isinstance(params, dict):
        print(f"[INVALID_REQUEST] --params must be a JSON object"
              f"{': ' + bad if params is None else ''}. Nothing was sent.", file=sys.stderr)
        return EXIT_CODES["refused"]
    starts = CALL_METHODS[a.method]
    count = _call_batch_too_large(a.method, params)
    if count is not None:
        what = (f"{count} variations of a running simulation in one batch; it takes at most {PLAN_MAX_VARIATIONS}, the "
                f"running simulation being the design" if params.get("parentId") else
                f"{count} simulations in one batch; a batch takes at most {PLAN_MAX_SIMULATIONS} (the design and "
                f"{PLAN_MAX_VARIATIONS} variations)")
        own_budgets = any(isinstance(v, dict) and "budgetUsd" in v for v in params["variants"])
        nxt = (f"quote each batch of {PLAN_MAX_VARIATIONS if params.get('parentId') else PLAN_MAX_SIMULATIONS} as "
               f"its own dry run in the same turn, show them together, and start them all after one yes in the "
               f"user's next message" if params.get("parentId") or own_budgets else
               f"put every variation in one `deploy.py plan {params.get('strategy') or '<catalog id>'}` (a --variant "
               f"line each): it quotes them all in batches of {PLAN_MAX_SIMULATIONS}, and on the user's yes "
               f"`start-plan` starts them all")
        print(f"[E_BATCH_TOO_LARGE] {what}. Nothing was quoted or started.\n"
              f"  Next: {nxt}. Never start it another way.", file=sys.stderr)
        return EXIT_CODES["refused"]
    if a.method == "senpi.simulations.startBatch":
        refusal = _copy_label_refusal(params)
        if refusal is not None:
            print(refusal, file=sys.stderr)
            return EXIT_CODES["refused"]
    budget = _call_start_budget(params) if a.method == "senpi.simulations.startBatch" else None
    if params.get("dryRun") is True and budget is not None:
        sent = params.get("forkedFrom")
        forked = f" --forked-from {sent.strip()}" if isinstance(sent, str) and sent.strip() else ""
        print(f"[E_QUOTE_WITH_PLAN] Nothing was quoted or started: a catalog batch is quoted by `deploy.py plan`, "
              f"so the user's yes to that quote starts what it showed.\n  Next: `deploy.py plan "
              f"{params['strategy']} --budget {budget:g}{forked}` with a --variant line per variation (the strategy as "
              f"it is: '<their word>|-|the strategy as it is'), relayed as given; end your turn; on their yes, "
              f"`deploy.py start-plan {params['strategy']} --budget {budget:g} --user-said-yes`.", file=sys.stderr)
        return EXIT_CODES["refused"]
    quote = starts and params.get("dryRun") is True
    batch_rows = (params["variants"] if starts and not quote and isinstance(params.get("variants"), list) else None)
    batch_key = _call_batch_key(params) if batch_rows else None
    if batch_key:
        rid = params.get("requestId")
        refusal = _started_batch_guard(batch_key, batch_rows, [rid] if isinstance(rid, str) else (),
                                       getattr(a, "again", False))
        if refusal is not None:
            return refusal
    slot = None
    if starts and not quote:
        slot, tries = _take_start_try()
        if slot is None:
            return _start_tries_spent(tries, held=True)
    r = _gw(a.method, params, QUOTE_RPC_MS if quote else START_RPC_MS if starts else _cli.READ_RPC_MS,
            QUOTE_WALL_S if quote else START_WALL_S if starts else _cli.READ_WALL_S)
    if slot is not None:
        _end_start_try(slot, r["kind"] == "refused")
    if _cli.is_sigkill(r["rc"]):
        return _cli.emit_oom("  " + _cli.oom_stop(
            "Whether it ran is not known." if starts else "Nothing was changed by this read.",
            "the box is out of memory"), False, {"method": a.method})
    if batch_key and r["kind"] in ("ok", "transport", "timeout") and isinstance(params.get("requestId"), str):
        _note_batch_started(batch_key, {params["requestId"]: batch_rows})
    if r["kind"] == "ok":
        if a.method == "senpi.simulations.startBatch" and params.get("dryRun") is True:
            if isinstance(r["payload"], dict) and r["payload"].get("dryRun") is True:
                _write_call_quote(params)
            else:
                print("It answered without a quote, so nothing was recorded and this batch cannot start: tell "
                      "the user its cost could not be quoted.", file=sys.stderr)
        print(json.dumps(r["payload"], indent=2))
        return 0
    print(r["message"] or f"{a.method}: {r['kind']}", file=sys.stderr)
    if starts and r["kind"] == "refused" and params.get("dryRun") is not True:
        print("  Next: " + _next_after_refused_start(
            r["message"], "send the same call again unchanged",
            "send this exact batch with \"dryRun\": true and a new requestId, show the user every row and its "
            "credits", None, _start_tries()), file=sys.stderr)
    elif r["kind"] == "unknown_method":
        print(f"  This box's runtime does not have {a.method} yet. Nothing was started.", file=sys.stderr)
    elif starts and r["kind"] in ("transport", "timeout"):
        print(f"  No answer came back: the batch MAY have started. Read it with `deploy.py batch-wait "
              f"<its requestId>` before anything else.", file=sys.stderr)
    return EXIT_CODES["refused"] if r["kind"] == "refused" else EXIT_INTERNAL


SETTINGS_METHOD = "senpi.strategies.settings"
SETTINGS_OLD_RUNTIME = "this box's runtime has no settings list; read the strategy's runtime.yaml for keys"


def _settings_params(arg):
    """`settings <id-or-dir>` → `(params, note, error)`, resolving the source exactly as `plan` does
    (`_plan_source_ref`, which never makes a fork): `simulation-…` is a parentId; a package directory an
    absolute packageDir; otherwise a catalog id. An explicit path (`/` in it, or a leading `.` or `~`) that
    is no package is an error, never a catalog lookup."""
    if arg.startswith("simulation-"):
        return {"parentId": arg}, None, None
    ref = os.path.expanduser(arg)
    try:
        pkg, note = _plan_source_ref(ref)
    except _fork.ForkError as e:
        return None, None, f"[INVALID_REQUEST] {arg}: {e}. Nothing was read."
    if pkg is not None and (Path(pkg) / "strategy.yaml").is_file():
        return {"packageDir": str(Path(pkg).resolve())}, note, None
    if "/" in arg or arg.startswith((".", "~")):
        return None, None, f"[INVALID_REQUEST] {arg!r} is not a strategy package (no strategy.yaml there). Nothing was read."
    return {"strategy": arg}, note, None


def _settings_readable(answer):
    """A settings answer this script can read: `{legs, settings}` (one list for every leg, since a batch row
    writes the same settings to each), or the older `{instances: [{name, settings}]}`."""
    return isinstance(answer, dict) and (isinstance(answer.get("settings"), list) or isinstance(answer.get("instances"), list))


def _settings_lines(answer):
    """One line per setting. The older per-instance answer is grouped under each instance's name."""
    def line(s, indent=""):
        key = s.get("key")
        label = s.get("label") or key
        check = "own check" if s.get("changesScanner") is True else "shares the check"
        values = s.get("values")
        shown = (", ".join(f"{leg} {json.dumps(v)}" for leg, v in values.items())
                 if isinstance(values, dict) and values else json.dumps(s.get("value")))
        also = s.get("alsoSets")
        tail = f"; also sets {', '.join(str(k) for k in also)}" if isinstance(also, list) and also else ""
        return f"{indent}{label}: {key} = {shown}  ({check}{tail})"

    if isinstance(answer.get("settings"), list):
        rows = [line(s) for s in answer["settings"] if isinstance(s, dict)]
        legs = [str(leg) for leg in answer.get("legs") or []]
        if rows and len(legs) > 1:
            rows.insert(0, f"every leg ({', '.join(legs)}) takes these; a variation sets them on all of them:")
        return rows
    instances = [i for i in answer.get("instances") or [] if isinstance(i, dict)]
    lines = []
    for inst in instances:
        indent = ""
        if len(instances) > 1:
            lines.append(f"{inst.get('name') or '?'}:")
            indent = "  "
        lines += [line(s, indent) for s in inst.get("settings") or [] if isinstance(s, dict)]
    return lines


def cmd_settings(a):
    """Read-only: the keys a variation may change. Exit 0 listed · 2 refused (the runtime's message) · 1 unreadable."""
    params, note, bad = _settings_params(a.target)
    if bad:
        print(bad, file=sys.stderr)
        return EXIT_INTERNAL
    if note:
        print(note, file=sys.stderr)
    r = _gw(SETTINGS_METHOD, params, _cli.READ_RPC_MS, _cli.READ_WALL_S)
    if _cli.is_sigkill(r["rc"]):
        return _cli.emit_oom("  " + _cli.oom_stop("Nothing was changed by this read.",
                                                   "the box is out of memory"), False, {"method": SETTINGS_METHOD})
    if r["kind"] == "unknown_method" or (r["kind"] == "cli_parse" and "unknown method" in (r["message"] or "")):
        print(SETTINGS_OLD_RUNTIME, file=sys.stderr)
        return EXIT_INTERNAL
    if r["kind"] == "refused":
        print(_with_catalog_stop(r["message"]) or f"{SETTINGS_METHOD}: refused", file=sys.stderr)
        return EXIT_CODES["refused"]
    payload = r["payload"] if r["kind"] == "ok" else None
    if isinstance(payload, dict) and payload.get("ok") is False:
        err = payload.get("error")
        msg = err.get("message") if isinstance(err, dict) else err
        print(_with_catalog_stop(msg) or f"{SETTINGS_METHOD}: refused", file=sys.stderr)
        return EXIT_CODES["refused"]
    answer = payload.get("answer", payload) if isinstance(payload, dict) else None
    if not _settings_readable(answer):
        print(r["message"] or f"{SETTINGS_METHOD}: no readable answer ({r['kind']}). Nothing was changed.",
              file=sys.stderr)
        return EXIT_INTERNAL
    if a.json:
        print(json.dumps(answer, indent=2))
        return 0
    lines = _settings_lines(answer)
    print("\n".join(lines) if lines else f"no settings found for {a.target}")
    return 0


def _journal_read(pkg_id):
    return _journal.read(pkg_id)


def _start_method(a):
    """`--simulation` starts the same job as a simulation through its own gateway method, so a runtime
    that predates simulations answers `unknown_method` instead of deploying live."""
    return "senpi.deploy.startSimulation" if getattr(a, "simulation", False) else "senpi.deploy.start"


def _journal_write(pkg_id, entry):
    return _journal.write(pkg_id, entry)


_REQUEST_ID_SHAPE = re.compile(r"^dpl-req-\d{8}T\d{6}Z-[0-9a-f]{8}$")
_BATCH_ID_SHAPE = re.compile(r"^[A-Za-z0-9_-]{1,100}\Z")
_SIMULATION_ID_SHAPE = re.compile(r"^simulation-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def _params_key(params):
    """What a reused id must agree on: the package dir and the budget the first START asked for."""
    return {"packageDir": params.get("packageDir"), "budget": params.get("budget"),
            **({"fromSimulationId": params["fromSimulationId"]} if params.get("fromSimulationId") else {})}


def _open_entry(pkg, simulation=False):
    """The journal's open entry for this package in this world (a START that never got an answer),
    or None."""
    entry = _journal_read(_journal.key(pkg.id, simulation)) or {}
    rid = entry.get("requestId")
    if (entry.get("packageId") == str(pkg.id) and entry.get("resolved") is None
            and isinstance(rid, str) and _REQUEST_ID_SHAPE.match(rid)):
        return entry
    return None


def _usd(v):
    return f"${v:.2f}" if isinstance(v, (int, float)) else "no budget"


def _refuse_changed_params(pkg, entry, params, why_open=None):
    """An open id is never reused with other parameters, and never replaced by a new one: the first
    START may have started (and funded) a job with ITS parameters. The way out depends on what
    `deploy.py status` shows, so the text gives both branches and nothing else. `why_open` is set on a
    runtime without request ids, where no job can ever carry the id: the way out is then no job
    running."""
    old = entry.get("paramsKey") or {}
    new = _params_key(params)
    me = Path(__file__).name
    rid = entry["requestId"]
    verb = entry.get("verb") if entry.get("verb") in ("create", "runtime") else "create"

    usd = _usd
    old_budget, old_dir = usd(old.get("budget")), old.get("packageDir", "?")
    print(f"[E_OPEN_DEPLOY_REQUEST] An earlier `{verb}` START for {pkg.id} (request id {rid}, sent at "
          f"{entry.get('sentAt', '?')}, budget {old_budget}, package {old_dir}) never got an answer, "
          f"so a deploy with THOSE parameters may already be running and a wallet may already be "
          f"funded. This command asks for budget {usd(new.get('budget'))} from "
          f"{new.get('packageDir')}. Nothing was started.", file=sys.stderr)
    if why_open:
        print(f"  This request closes when no job is running, and that is not confirmed: {why_open}.\n"
              f"  Next: python3 {me} status   — once it shows no job running, re-run this command. "
              f"That sends the new parameters; whatever the earlier job left in place stays, so "
              f"report it too. While a job runs, report that job and start nothing.", file=sys.stderr)
        raise SystemExit(EXIT_CODES["refused"])
    print(f"  Next: python3 {me} status   — then, by what it shows:\n"
          f"  - It shows a job with request id {rid}: that START is accounted for (status closes the "
          f"request). Report that job. Running this command after that starts a NEW deploy with the "
          f"new parameters on top of that job: run it only if the user asks for that.\n"
          f"  - It shows no job with request id {rid}: do not re-run anything. A re-run of the earlier "
          f"`{verb}` would start a NEW deploy at {old_budget}. Tell the user that request {rid} "
          f"({old_budget}, sent {entry.get('sentAt', '?')}) is open with no job seen, and ask what "
          f"they want.", file=sys.stderr)
    raise SystemExit(EXIT_CODES["refused"])


def settlement_withheld(snap):
    """The runtime's why when a status reply publishing `deploy.capabilities.deployStatusSettlement` withholds
    settlement (anything but `settlement.settleable: true`), else None. A runtime without the capability: None."""
    caps = (snap or {}).get("capabilities")
    if not (isinstance(caps, dict) and caps.get("deployStatusSettlement") is True):
        return None
    settlement = (snap or {}).get("settlement")
    if isinstance(settlement, dict) and settlement.get("settleable") is True:
        return None
    return (settlement.get("why") if isinstance(settlement, dict) else None) or "this reply carries no settlement"


def resolve_seen_request(snap, attempt=None):
    """`deploy.py status` closes an open journal entry when the job it read carries that entry's
    request id: the START is then accounted for. A different id, or none, leaves the entry open. The
    job's START (`attempt`: the replay's, else the job's own `meta.attemptId`) must still be the newest
    attempt journaled under it: a newer START with the id keeps the request open. A runtime that
    publishes `deploy.capabilities.deployStatusSettlement` (on this same reply) settles only on its
    positive `settlement.settleable: true` (`settlement_withheld`)."""
    meta = (snap or {}).get("meta") or {}
    withheld = settlement_withheld(snap) if meta.get("requestId") else None
    if withheld:
        # The receipt is not read here: it may already be settled, or there may be none.
        print(f"note: this status read did not settle request id {meta['requestId']}: the runtime has not confirmed "
              f"its START can be settled ({withheld}). Read status again later.", file=sys.stderr)
        return
    if meta.get("requestId"):
        key = _journal.key(meta.get("packageId"), meta.get("simulation") is True)
        # A take-live of a variant runs under the variant's package id: the entry that holds the id is the
        # one named with the dir the job records as requested (`requestedPackageDir`), and only that one.
        named = meta.get("requestedPackageDir")
        held = _journal.key_for_rid(meta["requestId"]) if named else None
        if held and held != key:
            entry = _journal.read(held) or {}
            # The dir of the attempt that created the job (a retry may come from another copy), else the
            # first START's.
            creator = next((x for x in entry.get("attempts") or []
                            if isinstance(x, dict) and meta.get("attemptId") and x.get("attemptId") == meta["attemptId"]), None)
            if creator is not None and creator.get("packageDir"):
                asked = [creator["packageDir"]]
            else:   # the creator fell out of `attempts` (or kept no dir): any dir that asked under this id
                asked = [d for d in (entry.get("packageDirs") or []) if isinstance(d, str)] + \
                        [(entry.get("paramsKey") or {}).get("packageDir") or ""]
            if any(d and _same_dir(d, named) for d in asked):
                key = held
        # An untagged job (a runtime that does not read STARTs by attempt) settles the entry only when it
        # can be the newest sent attempt's (see `_journal.settle`).
        fence = attempt or meta.get("attemptId") or ""
        # The package the job runs under (a take-live variant's id) rides the same fenced write.
        package = meta.get("packageId") if meta.get("deployId") else None
        outcome, _seen = _journal.settle(key, meta["requestId"], meta.get("deployId") or "seen-by-status", fence,
                                         job_untagged=not fence, job_started=_iso_ts(meta.get("startedAt")),
                                         package=package)
        if outcome == "not-open":
            # A receipt the START reply settled (cut off before its poll) gains the package too.
            _journal.note_job_package(key, meta.get("deployId"), package)


# The deploy jobs `_why_a_job_may_be_running` saw for a request id in this process (`{rid: [deploy id]}`):
# a close checks where such a job took its strategy, also when the journal kept no job id.
SEEN_JOBS = {}
# The package each such job ran under, when known (`{deploy id: package id}`): a take-live variant's job keeps
# its variant here, so a close checks that variant also once the job's own history is pruned.
SEEN_JOB_PACKAGES = {}


def _note_seen_job(rid, deploy_id, package_id=None):
    if rid and deploy_id and deploy_id not in SEEN_JOBS.setdefault(rid, []):
        SEEN_JOBS[rid].append(deploy_id)
    if deploy_id and isinstance(package_id, str) and package_id:
        SEEN_JOB_PACKAGES[deploy_id] = package_id


def _why_a_job_may_be_running(entry, checkpoint=True):
    """Why an open entry cannot be closed yet on a runtime without request ids, or None when the job
    record says no job is running. Fail-closed: only a readable record (a finished job, or the
    gateway's own "no deploy ever") clears it, and only once the START's wall clock has passed, since
    a job from a START still in flight would not show yet.

    An unreadable record comes back as a `_cli.Cause` carrying the read's rc, so a caller sees a
    SIGKILLed read (`_cli.sigkilled(why)`) and gives the out-of-memory stop, never "poll status"."""
    # The newest START under the id counts: a reused id's latest attempt may be minutes younger.
    sends = [_iso_ts(entry.get("sentAt"))] + [_iso_ts(x.get("sentAt")) for x in entry.get("attempts") or []
                                               if isinstance(x, dict) and not x.get("unsent")]
    sent = max((t for t in sends if t is not None), default=None)
    if sent is None or time.time() - sent < DEPLOY_START_WALL_S:
        return f"that START was sent under {DEPLOY_START_WALL_S}s ago, so its job may not show yet"
    rid = entry.get("requestId")
    # An attempt an earlier scan confirmed finished (`settled`) is not read again, so a retry gets past it;
    # the job it was attributed to rides its checkpoint (`deployId`, and the package it ran under,
    # `jobPackageId`), so a close still checks where that job took its strategy, never an unrelated latest job.
    for x in entry.get("attempts") or []:
        if isinstance(x, dict) and x.get("settled") and isinstance(x.get("deployId"), str):
            _note_seen_job(rid, x["deployId"], x.get("jobPackageId"))
    # A take-live checkpoint that finished with no job kept (a predecessor wrote only `settled`) is read
    # again: the job it ran names the package its strategy runs under.
    take_live = bool((entry.get("paramsKey") or {}).get("fromSimulationId"))
    by_id = [x for x in reversed(entry.get("attempts") or [])
             if isinstance(x, dict) and not x.get("unsent") and x.get("byId") and x.get("attemptId")
             and (not x.get("settled") or (x["settled"] != "refused" and not isinstance(x.get("deployId"), str)
                                           and (take_live or x.get("fromSimulationId"))))]
    jkey = _journal.key(entry.get("packageId"), entry.get("simulation") is True)
    end = time.monotonic() + JOB_SCAN_WALL_S
    out_of_time = (f"not every START with request id {rid} could be read within {JOB_SCAN_WALL_S}s, so one "
                   f"may still be running its checks")
    # A START still in its gates has no job yet; the runtime it was sent to reads STARTs by id. Every
    # sent attempt is read by its own id, newest first: a request-only read is job-first (an older job
    # would hide a newer START in its checks), and a refused newest attempt says nothing of an older
    # one still checking. Any pending one, any read that fails, or a scan that runs out of its one
    # deadline keeps the request open.
    for att in by_id if rid else []:
        left = end - time.monotonic()
        if left < 1:
            return out_of_time
        r = _gw("senpi.deploy.status", {"requestId": rid, "attemptId": att["attemptId"]}, *_status_wall(left))
        if _cli.is_sigkill(r["rc"]):
            return _cli.Cause(f"the read of the job record was {_cli.killed_note(r['rc'])}", r["rc"])
        start = r["payload"].get("start") if r["kind"] == "ok" and isinstance(r["payload"], dict) else None
        if isinstance(start, dict) and start.get("requestId") == rid and start.get("outcome") == "pending":
            return (f"a START with request id {rid} is still running its checks (since "
                    f"{start.get('startedAt', '?')}), so its job may not show yet")
        if r["kind"] != "ok" and not (r["kind"] == "refused" and _NO_DEPLOY_JOB.match(r["message"] or "")):
            # The last job could be another deployment while this START still checks: stay open.
            return _cli.Cause(f"the record of request id {rid} could not be read ({r['kind']})", r.get("rc"))
        snap_att = _job_snapshot(r["payload"]) if r["kind"] == "ok" else None
        meta_att = (snap_att or {}).get("meta") or {}
        job_status = (snap_att or {}).get("state", {}).get("status")
        if snap_att is not None and meta_att.get("requestId") == rid:
            # This START's own job (or the one its replay names): it answers, whatever the last job is.
            _note_seen_job(rid, meta_att.get("deployId"), meta_att.get("packageId"))
            if job_status == "running":
                return (f"deploy job {meta_att.get('deployId', '?')} of request id {rid} is running, so it may "
                        f"still create its strategy")
        if isinstance(start, dict) and start.get("outcome") == "repeated" and isinstance(start.get("deployId"), str):
            # A pruned replay names its job (and the package it ran under) only in its own record.
            _note_seen_job(rid, start["deployId"], start.get("packageId"))
        if isinstance(start, dict) and start.get("outcome") in ("refused", "repeated"):
            # A replay accounts for its START; the job it names is checked by the last-job read below.
            finished = "refused" if start["outcome"] == "refused" else "replayed"
        else:
            finished = job_status if job_status in ("done", "interrupted") else None
        if finished and checkpoint:     # a dry run reads, never writes
            # The job this attempt is attributed to (its own, or the one its replay names) is kept with the
            # checkpoint: a retry skips the attempt and must still know that job.
            own = snap_att is not None and meta_att.get("requestId") == rid
            attributed = meta_att.get("deployId") if own else None
            ran_under = meta_att.get("packageId") if own else None
            if attributed is None and isinstance(start, dict) and start.get("outcome") == "repeated":
                attributed, ran_under = start.get("deployId"), start.get("packageId")
            _journal.mark_attempt(jkey, rid, att["attemptId"], settled=finished,
                                  **({"deployId": attributed} if isinstance(attributed, str) else {}),
                                  **({"jobPackageId": ran_under} if isinstance(attributed, str) and isinstance(ran_under, str) else {}))
    left = end - time.monotonic()
    if left < 1:
        return out_of_time
    payload, message, no_job = read_status(None, left)
    if payload is None and not no_job and _cli.sigkilled(message):
        return _cli.Cause(f"the read of the job record was {_cli.killed_note(message.rc)}", message.rc)
    if no_job:
        return None
    snap = _job_snapshot(payload)
    status = (snap or {}).get("state", {}).get("status")
    if ((snap or {}).get("meta") or {}).get("requestId") == rid:
        _note_seen_job(rid, snap["meta"].get("deployId"), snap["meta"].get("packageId"))
        withheld = settlement_withheld(snap) if status in ("done", "interrupted") else None
        if withheld:
            return (f"the runtime has not confirmed deploy job {snap['meta'].get('deployId', '?')} of request id {rid} "
                    f"can be settled ({withheld})")
    if status in ("done", "interrupted"):
        return None
    if status == "running":
        meta = snap.get("meta") or {}
        return f"job {meta.get('deployId', '?')} for {meta.get('packageId', '?')} is running"
    return _cli.Cause("the job record could not be read", getattr(message, "rc", None))


def _request_id_for(pkg, params, log, caps, verb="create", simulation=False, as_json=False, reserve=None):
    """`_request_id_for_locked` under the journal entry's lock, plus `reserve` (this START's attempt
    record): the open-entry read, its reuse or close, a mint, and this START's attempt are one step
    against another deploy.py's append, resolve or mint, so no resolve can land between the id being
    picked and the attempt being journaled. Returns `(rid, reused, entry, changed, reserved)`. A runtime
    without ids (`caps is False`) never mints here, and its one resolve takes the lock itself."""
    if caps is False:
        return (*_request_id_for_locked(pkg, params, log, caps, verb, simulation, as_json), False)
    jkey = _journal.key(pkg.id, simulation)
    with _journal.locked(jkey):
        rid, reused, entry, changed = _request_id_for_locked(pkg, params, log, caps, verb, simulation, as_json)
        reserved = bool(rid and reserve) and _journal.record_attempt(jkey, rid, reserve)
        return rid, reused, entry, changed, reserved


def _request_id_for_locked(pkg, params, log, caps, verb="create", simulation=False, as_json=False):
    """`(request id | None, reused, the open entry | None, params changed)` for this START.

    An open entry (its START never got an answer) is reused, however old. With other parameters it is
    still SENT when the runtime advertised ids (`caps is True`): the runtime answers with the earlier
    job (`repeated`, the new parameters not applied, nothing funded) or starts fresh. Without the
    advertisement other parameters are refused (`[E_OPEN_DEPLOY_REQUEST]`), except under `caps is
    False` (a runtime that does not honour ids, and sends no id) when the job record shows no job
    running: that closes the entry and this START goes out. With no open entry a new id is minted
    under True and None (an older runtime ignores it; matching on it stays gated on True) and
    journaled, unresolved, before this returns. `simulation` picks the world's own entry."""
    jkey = _journal.key(pkg.id, simulation)
    entry = _open_entry(pkg, simulation)
    if entry:
        changed = entry.get("paramsKey") is not None and entry["paramsKey"] != _params_key(params)
        if changed and caps is False:
            why_open = _why_a_job_may_be_running(entry)
            if _cli.sigkilled(why_open):
                raise SystemExit(_cli.emit_oom(
                    f"[E_OPEN_DEPLOY_REQUEST] An earlier `{entry.get('verb') or 'create'}` START for "
                    f"{pkg.id} (request id {entry['requestId']}, sent at {entry.get('sentAt', '?')}) "
                    f"never got an answer, and {why_open}, so whether its job is running is unknown. "
                    f"Nothing was started.\n  "
                    + _cli.oom_stop("Nothing was started by this command; the earlier START's job MAY "
                                    "BE RUNNING and a wallet may already be funded.",
                                    "the earlier deploy's outcome is unknown and nothing new was started"),
                    as_json, {"deployId": None, "requestId": entry["requestId"],
                              "sentAt": entry.get("sentAt")}))
            if why_open:
                _refuse_changed_params(pkg, entry, params, why_open)
            _journal.resolve(jkey, entry["requestId"], "no-running-job")
            print(f"note: no job is running, so the unanswered START {entry['requestId']} (sent at "
                  f"{entry.get('sentAt', '?')}, budget {_usd((entry.get('paramsKey') or {}).get('budget'))}) "
                  f"is closed and this command's parameters go out.", file=sys.stderr)
            return None, False, None, False
        if changed and caps is not True:
            _refuse_changed_params(pkg, entry, params)
        if caps is False:
            return None, False, entry, changed
        rid = entry["requestId"]
        log(f"  reusing request id {rid}: the START sent at {entry.get('sentAt', '?')} never got an answer")
        return rid, True, entry, changed
    if caps is False:
        return None, False, None, False
    now = time.time()
    rid = f"dpl-req-{datetime.fromtimestamp(now, timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{os.urandom(4).hex()}"
    _journal_write(jkey, {"packageId": str(pkg.id), "requestId": rid, "sentAt": _utc_stamp(now),
                          "verb": verb, "paramsKey": _params_key(params), "resolved": None,
                          **({"simulation": True} if simulation else {})})
    return rid, False, None, False


def _journal_resolve(pkg, rid, outcome, simulation=False, attempt=None, package=None):
    """Close the journal entry for `rid` (only if it is still the open one, and, with `attempt`, only
    while that START's attempt is still the newest journaled under it), keeping `package` (the package
    the job runs under) in the same write."""
    if rid:
        _journal.resolve(_journal.key(pkg.id, simulation), rid, outcome, attempt, package=package)


def _rid_tag(rid):
    """` (request id dpl-req-…)` for a START that carried one, else ""."""
    return f" (request id {rid})" if rid else ""


def _poll_steer(pkg_id, rid, deploy_id=None, since=None, oom=False, attempt=None):
    """The one next step after a START or a poll that could not say how the deploy ended: poll
    `deploy.py status`, never re-run create. Names what to look for (the job, its request id).
    `oom`: a call here was SIGKILLed, so the poll waits until the box can answer reads again, and
    the user hears the outcome is unknown now instead of a loop of killed polls."""
    me = Path(__file__).name
    by_id = bool(rid) and not deploy_id and _START_OUTCOME_BY_ID
    # A job already named (recovered or started): read it by this START's own request and attempt.
    exact = bool(rid) and bool(attempt) and bool(deploy_id) and _START_OUTCOME_BY_ID
    if deploy_id:
        want = (f"until job {deploy_id}" + (f" (request id {rid})" if rid else "")
                + " shows a final outcome, and report THAT outcome.")
    elif by_id:
        want = ("until it shows that START's job with a final outcome, or its refusal, and report THAT. "
                "If it keeps saying the outcome is unknown, report that.")
    else:
        target = (f"a job with request id {rid}" if rid else
                  f"a job for {pkg_id}" + (f" started after {since}" if since else ""))
        want = (f"until it shows {target} with a final outcome, and report THAT outcome. If no such "
                f"job ever shows, report that the deploy's outcome is unknown.")
    cmd = (f"status --request-id {rid}" + (f" --attempt {attempt}" if attempt else "")
           + (f" --deploy-id {deploy_id}" if exact else "") if by_id or exact else "status")
    lines = [f"  Next: python3 {me} {cmd}   — read it {want}",
             "  Do not re-run create: a second start can fund a second wallet."]
    if oom:
        lines[:1] = ["  " + _cli.oom_stop("The deploy's outcome is unknown: a job MAY BE RUNNING and a "
                                          "wallet may already be funded.",
                                          "the deploy's outcome is unknown and a wallet may already be "
                                          "funded"),
                     f"  Then: python3 {me} {cmd}   — read it {want}"]
    note = _budget_note()
    if note:
        lines.append(f"  {note}")
    return "\n".join(lines)


def _attempt_terms(params):
    """What one START asked for, as a job's meta records it: budget, package dir, source simulation."""
    return {"budget": params.get("budget"), "packageDir": params.get("packageDir"),
            **({"fromSimulationId": params["fromSimulationId"]} if params.get("fromSimulationId") else {})}


_ATTEMPT_ID_SHAPE = re.compile(r"^att-\d{8}T\d{6}Z-[0-9a-f]{8}$")


def _mint_attempt_id(now):
    """One START's own id (`attemptId`): same-id retries share `requestId`, never this."""
    return f"att-{datetime.fromtimestamp(now, timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{os.urandom(4).hex()}"


def _is_this_start(start, attempt_id):
    """Whether a START record read by request id is the START that sent `attempt_id`: a refusal
    carries that `attemptId`, a pending record lists it in `attemptIds`. A record without one, or
    without this one, is another START's."""
    if not attempt_id:
        return False
    if start.get("outcome") == "pending":
        return attempt_id in (start.get("attemptIds") or [])
    return start.get("attemptId") == attempt_id


def _same_dir(a, b):
    return os.path.realpath(str(a)) == os.path.realpath(str(b))


def _job_terms(meta, terms):
    """A job's recorded terms against one START's: "same", "differs", "unconfirmed" (same source
    simulation at another package dir on a runtime that does not record the dir it was named,
    `requestedPackageDir`), or "unrecorded" (the job keeps no budget). The dir compared is the one the
    job was named with when the runtime took the simulation's own package."""
    job_budget, budget = meta.get("budget"), terms.get("budget")
    is_num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)  # noqa: E731
    numbers = is_num(job_budget) and is_num(budget)
    # A runtime that tags attempts writes the job's terms in full: a budget on one side only differs
    # (a simulation START without one gets the runtime's default, so that side is not known here).
    authoritative = bool(meta.get("attemptId") or meta.get("requestedPackageDir"))
    one_sided = (authoritative and is_num(job_budget) != is_num(budget)
                 and not (meta.get("simulation") is True and budget is None))
    source = terms.get("fromSimulationId")
    if ((numbers and round(job_budget, 2) != round(budget, 2)) or one_sided
            or (meta.get("fromSimulationId") or None) != (source or None)):
        return "differs"
    named = meta.get("requestedPackageDir") or meta.get("packageDir")
    if named and terms.get("packageDir") and not _same_dir(named, terms["packageDir"]):
        # A take-live without `requestedPackageDir` at another dir may be the runtime's own choice.
        # (one that tags attempts records `requestedPackageDir` whenever it substitutes).
        old_runtime = not meta.get("requestedPackageDir") and not meta.get("attemptId")
        return "unconfirmed" if source and old_runtime else "differs"
    return "same" if numbers or authoritative else "unrecorded"


def _set(a, name, value):
    try:
        setattr(a, name, value)
    except AttributeError:
        pass


def _note_recovered_replay(a, snap, params, entry, changed, t0, reused, attempt_id=None):
    """The replay checks of a `repeated` reply, for a job recovered by request id. The job's own
    recorded terms (`_job_terms`) say whether this command's were applied, whoever started it; the
    journal's earlier parameters decide only when the job records no budget. Sets
    `a.repeated_changed`, `a.repeated_unconfirmed` and `a.repeated_terminal`, which keep exit 0 from
    the caller. A job that began before this START is the earlier START's; it ended before this
    command only when its `endedAt` says so (a job ending during the wait is followed as it is). A job
    carrying this START's `attempt_id` is this START's own: no check applies."""
    meta = snap.get("meta") or {}
    if attempt_id and meta.get("attemptId") == attempt_id:
        return      # this very START made it: whatever it runs is what this command asked for
    deploy_id = meta.get("deployId")
    status = (snap.get("state") or {}).get("status")
    lo = int(t0 * 1000) / 1000
    began = _iso_ts(meta.get("startedAt"))
    before_us = began is not None and began < lo
    sent = (entry or {}).get("sentAt", "?") if reused else meta.get("startedAt", "?")
    new_budget = params.get("budget")
    verdict = _job_terms(meta, _attempt_terms(params))
    if verdict == "unrecorded":
        verdict = "differs" if before_us and changed else "same"
    if verdict == "differs":
        # The job's own terms when its runtime records them in full (a missing budget is "no budget");
        # the journal's first START only for legacy metadata whose terms are unknown.
        job_budget = meta.get("budget")
        authoritative = bool(meta.get("attemptId") or meta.get("requestedPackageDir"))
        if isinstance(job_budget, (int, float)) and not isinstance(job_budget, bool):
            old_budget = job_budget
        elif authoritative:
            old_budget = None
        else:
            old_budget = ((entry or {}).get("paramsKey") or {}).get("budget")
        if authoritative:
            sent = meta.get("startedAt", "?")
            who = f"the START that made it (attempt {meta.get('attemptId') or 'not recorded'}, started {sent})"
        else:
            who = f"the earlier START sent at {sent}"
        print(f"  Job {deploy_id} runs the parameters of {who} (budget {_usd(old_budget)}, package "
              f"{meta.get('packageDir', '?')}). This command's parameters (budget {_usd(new_budget)}, package "
              f"{params.get('packageDir')}) were NOT applied.", file=sys.stderr)
        _set(a, "repeated_changed", {"deployId": deploy_id, "sentAt": sent, "oldBudget": old_budget,
                                     "newBudget": new_budget})
    elif verdict == "unconfirmed":
        print(f"  Job {deploy_id} takes simulation {meta.get('fromSimulationId')} live from package "
              f"{meta.get('packageDir', '?')}; this command named {params.get('packageDir')}. The runtime does not "
              f"record whether it chose the simulation's own package, so whether this command's START made "
              f"it is not confirmed.", file=sys.stderr)
        _set(a, "repeated_unconfirmed", {"deployId": deploy_id, "packageDir": meta.get("packageDir")})
    if before_us and status in ("done", "interrupted"):
        ended = _iso_ts(snap.get("endedAt"))
        if ended is not None and ended >= lo:
            print(f"  Job {deploy_id}, started by the earlier START sent at {sent}, ended ({status}) while "
                  f"this command waited: following its outcome.", file=sys.stderr)
        else:
            when = "before this command ran" if ended is not None else "(when is not recorded)"
            print(f"  Job {deploy_id} had already ended ({status}) {when}: what follows is the outcome of "
                  f"the earlier START sent at {sent}, not a new deploy.", file=sys.stderr)
            _set(a, "repeated_terminal", {"deployId": deploy_id, "sentAt": sent, "endedBefore": ended is not None})


def _recover_lost_start(pkg, t0, log, rid=None, simulation=False, kills=None, reads=None, earlier=None,
                        attempt_id=None):
    """A START whose reply never came back may still have been taken: killing our client does not
    take back a request the gateway already read. Read the job record (`senpi.deploy.status {}`) up
    to RECOVER_READS times. Returns `{"job": <snapshot>}` for the adopted job, or None. Never starts
    anything, and None never means "nothing started".

    With `rid` (a request id the runtime advertised it honours) the match is exact: the job whose
    `meta.requestId` is ours, whenever it started (a retry's job was started by the first attempt).
    Without it the match is a heuristic (this package, started no earlier than RECOVER_SKEW_S before
    the call, same world: the job's `meta.simulation` must match `simulation`): a job for the same package
    and world started by someone else in the same window would be
    adopted. That can only make this script follow and report the wrong job; it never dispatches,
    funds or closes anything.

    A SIGKILLed read ends the reads (the next one is killed too) and its rc goes to `kills`. `reads`,
    a list, receives each read's rc, so the caller never says "the reads found no job" when the
    command's budget left room for none.

    With `rid` on a runtime that advertises `deployStartOutcomeById`, each read asks for that id: a
    refusal comes back as `{"refused": <the runtime's start record>}`, and a START still running its
    gates is read again until it answers or the budget runs out, without spending a read. Only THIS
    START's record counts (`_is_this_start`, by `attempt_id`): a reused id can carry another START's
    refusal or pending checks, which go to `earlier` (a list) and leave the outcome unknown."""
    by_id = bool(rid) and _START_OUTCOME_BY_ID
    _sleep(2)
    i = waits = 0
    while i < RECOVER_READS:
        if _budget_spent():
            break
        log(f"  reading the job record for a job the lost START may have started ({i + 1}/{RECOVER_READS})…")
        # Naming this START's attempt: its own job or record, even when another START's job holds the id.
        r = _gw("senpi.deploy.status",
                ({"requestId": rid, **({"attemptId": attempt_id} if attempt_id else {})} if by_id else {}),
                STATUS_RPC_MS, STATUS_WALL_S)
        if reads is not None:
            reads.append(r["rc"])
        if _cli.is_sigkill(r["rc"]):
            if kills is not None:
                kills.append(r["rc"])
            break
        start = r["payload"].get("start") if by_id and r["kind"] == "ok" and isinstance(r["payload"], dict) else None
        if isinstance(start, dict) and start.get("requestId") == rid and not _is_this_start(start, attempt_id):
            if earlier is not None and not earlier:
                earlier.append(start)
        elif isinstance(start, dict) and start.get("requestId") == rid:
            if start.get("outcome") == "repeated":
                return {"replayed": start}      # answered with a job whose own record is gone
            if start.get("outcome") == "refused":
                return {"refused": start}
            if start.get("outcome") == "pending" and waits < RECOVER_PENDING_WAITS:
                waits += 1
                log(f"  the runtime is still running the START's checks (since {start.get('startedAt', '?')}); waiting for its answer…")
                _sleep(RECOVER_EVERY)
                continue
        snap = _job_snapshot(r["payload"]) if r["kind"] == "ok" else None
        meta = (snap or {}).get("meta") or {}
        if rid:
            if meta.get("requestId") == rid and meta.get("deployId"):
                return {"job": snap}
        else:
            started = _iso_ts(meta.get("startedAt"))
            if (str(meta.get("packageId") or "") == str(pkg.id) and started is not None
                    and (meta.get("simulation") is True) == bool(simulation)
                    and started >= t0 - RECOVER_SKEW_S and meta.get("deployId")):
                return {"job": snap}
        i += 1
        if i < RECOVER_READS:
            _sleep(RECOVER_EVERY)
    return None


def start_deploy(pkg, a, log):
    """Start the detached job with a direct `senpi.deploy.start` gateway call. Returns the deployId,
    or exits with the gateway's own refusal text.

    `a.request_ids` is what `start_request_ids_supported` read: True (advertised) or None (the read
    failed: the retry is exactly when the gateway is sick, and an older runtime ignores the param)
    send a journaled request id, minted or reused; False sends none. Matching a job by its id
    (recovery, the steers) needs True; a reply that says `repeated: true` is trusted either way, since
    only a runtime that honours ids says it."""
    params = _start_params(pkg, a)
    method = _start_method(a)
    simulation = getattr(a, "simulation", False)
    if getattr(a, "dry_run", False):
        if simulation:
            _simulation_dry_run(pkg, method, params, a)
        print("planned: " + shlex.join(_cli.gateway_argv(method, params, DEPLOY_START_RPC_MS)))
        raise SystemExit(0)
    if params.get("fromSimulationId"):
        _take_live_needs_the_runtime(a)
    # A caller that never read the capability (no `request_ids`) neither sends an id nor touches the
    # journal; `main` always reads it for create/runtime.
    if not hasattr(a, "request_ids"):
        caps, rid, reused, entry, changed = False, None, False, None, False
    # A START the budget will not send reserves nothing: no attempt to mark unsent, nothing to wait for.
    left = _remaining()
    will_send = left is None or min(float(DEPLOY_START_WALL_S), left - KILL_RESERVE_S) >= START_MIN_WALL_S
    t_reserve = time.time()
    attempt_id = _mint_attempt_id(t_reserve)
    by_id_start = getattr(a, "request_ids", None) is True and _START_OUTCOME_BY_ID
    reserved = False
    if not hasattr(a, "request_ids"):
        caps, rid, reused, entry, changed = False, None, False, None, False
    else:
        caps = a.request_ids
        verb = getattr(a, "cmd", None) if getattr(a, "cmd", None) in ("create", "runtime") else "create"
        reserve = ({"attemptId": attempt_id, "sentAt": _utc_ms(t_reserve), **_attempt_terms(params),
                    **({"byId": True} if by_id_start else {})} if will_send else None)
        rid, reused, entry, changed, reserved = _request_id_for(pkg, params, log, caps, verb, simulation=simulation,
                                                                as_json=getattr(a, "json", False), reserve=reserve)
    for name in ("repeated_terminal", "repeated_changed", "repeated_unconfirmed"):
        _set(a, name, None)
    if rid:
        params["requestId"] = rid
    rid_by = rid if caps is True else None     # the id a job can be matched on
    open_rid = rid or (entry or {}).get("requestId")   # closes on a reply naming a job, id sent or not
    try:
        a.request_id = rid_by
    except AttributeError:
        pass
    t0 = time.time()
    attempt_id = attempt_id if rid else None
    _set(a, "attempt_id", attempt_id if rid_by and _START_OUTCOME_BY_ID else None)
    if attempt_id and rid_by and _START_OUTCOME_BY_ID:
        params["attemptId"] = attempt_id
    log("  starting the deploy job…" + _rid_tag(rid))
    if rid and will_send and not reserved:
        # An unjournaled START is one a close cannot see: it could create a job after a close settled the
        # request. So a START goes out only once its attempt is journaled.
        if not reused:
            _journal_resolve(pkg, rid, "not-sent", simulation, attempt_id)
        print(f"NOTHING WAS DISPATCHED: the request journal ({_journal.path_for(_journal.key(pkg.id, simulation))}) "
              f"could not record this START (request id {rid}), so it was not sent. No job started, no wallet "
              f"created, no funds moved. Re-run this command once the journal can be written.", file=sys.stderr)
        raise SystemExit(EXIT_INTERNAL)
    if rid_by and will_send:
        follow = (f"status --request-id {rid_by} --attempt {attempt_id}" if _START_OUTCOME_BY_ID else "status")
        print(f"  (if this command is cut off before it answers, read this START's outcome with: python3 "
              f"{Path(__file__).name} {follow}   — never re-run create)", file=sys.stderr)
    r = _gw(method, params, DEPLOY_START_RPC_MS, DEPLOY_START_WALL_S, min_wall_s=START_MIN_WALL_S)
    log(f"  ({method}: {r['kind']} in {r['elapsed']}s)")
    kind = r["kind"]
    if kind == "ok":
        payload = r["payload"] if isinstance(r["payload"], dict) else {}
        deploy_id = payload.get("deployId")
        if deploy_id:
            if rid and payload.get("repeated") is True:
                state = payload.get("state", "?")
                sent = (entry or {}).get("sentAt", "?") if reused else "?"
                print(f"note: request id {rid} already started job {deploy_id} (state {state}); "
                      f"nothing new was started or funded. Following that job.", file=sys.stderr)
                if _START_OUTCOME_BY_ID:
                    # This runtime records the job's own terms: judged against them when the job is read,
                    # whether or not this command matches the journal's first START.
                    print("  Whether this command's parameters were applied is checked against that job's own "
                          "terms when it is read.", file=sys.stderr)
                    _set(a, "repeated_changed", {"deployId": deploy_id, "sentAt": sent, "direct": True,
                                                 "journalChanged": bool(changed),
                                                 "terms": _attempt_terms(params),
                                                 "oldBudget": ((entry or {}).get("paramsKey") or {}).get("budget"),
                                                 "newBudget": params.get("budget")})
                elif changed:
                    old = (entry or {}).get("paramsKey") or {}
                    print(f"  That job belongs to the earlier START sent at {sent} (budget "
                          f"{_usd(old.get('budget'))}, package {old.get('packageDir', '?')}). This "
                          f"command's parameters (budget {_usd(params.get('budget'))}, package "
                          f"{params.get('packageDir')}) were NOT applied.", file=sys.stderr)
                    try:
                        a.repeated_changed = {"deployId": deploy_id, "sentAt": sent,
                                              "oldBudget": old.get("budget"),
                                              "newBudget": params.get("budget")}
                    except AttributeError:
                        pass
                if state in ("done", "interrupted"):
                    print(f"  Job {deploy_id} had already ended ({state}) before this command ran: "
                          f"what follows is the outcome of the earlier START sent at {sent}, not a "
                          f"new deploy.", file=sys.stderr)
                    try:
                        a.repeated_terminal = {"deployId": deploy_id, "sentAt": sent}
                    except AttributeError:
                        pass
                if payload.get("next"):
                    print(f"  {payload['next']}", file=sys.stderr)
            # A take-live's receipt keeps the package its job runs under when the reply names it (a replay does).
            _journal_resolve(pkg, open_rid, deploy_id, simulation, attempt_id,
                             payload.get("packageId") if params.get("fromSimulationId") else None)
            return deploy_id
        print(f"{method} answered but named no deployId, so this script cannot follow the "
              "job.\n"
              "  The outcome is UNKNOWN, and no gate said no: the deploy MAY BE RUNNING right now"
              f"{_rid_tag(rid)} — reconcile → preflight → create+fund can be in flight, and a wallet "
              "may already be funded.\n" + _poll_steer(pkg.id, rid_by, since=_utc_stamp(t0), attempt=attempt_id),
              file=sys.stderr)
        raise SystemExit(EXIT_INTERNAL)
    # A START this run did not send (or that a gate refused) closes only an id this run MINTED. A
    # reused id belongs to an earlier START that may have been taken; it stays open until a reply
    # names a job.
    if attempt_id and will_send and kind in ("budget_spent", "unknown_method", "cli_parse", "spawn_failed"):
        # Definitely never dispatched: out of the close wait, the earlier unanswered START still in it.
        if not _journal.mark_attempt(_journal.key(pkg.id, simulation), rid, attempt_id, unsent=True):
            print(f"note: this START (attempt {attempt_id}) could not be marked unsent in the request journal, "
                  f"so a whole-package close may wait up to {DEPLOY_START_WALL_S}s for it.", file=sys.stderr)
    if kind == "budget_spent":
        if not reused:
            _journal_resolve(pkg, rid, "not-sent", simulation, attempt_id)
        print(f"NOTHING WAS DISPATCHED: less than {START_MIN_WALL_S}s of this command's budget was "
              f"left for START, so it was not sent {_budget_note()}. No job started, no wallet "
              f"created, no funds moved. Re-running this command starts over with a fresh budget.",
              file=sys.stderr)
        raise SystemExit(EXIT_INTERNAL)
    if kind == "refused":
        if not reused:
            _journal_resolve(pkg, rid, "refused", simulation, attempt_id)
        print(r["message"], file=sys.stderr)
        raise SystemExit(EXIT_CODES["refused"])
    if kind in ("unknown_method", "cli_parse", "spawn_failed"):
        if not reused:
            _journal_resolve(pkg, rid, "not-dispatched", simulation, attempt_id)
        # Nothing reached a deploy handler: no such method, a command line the CLI rejected, or no
        # runtime CLI at all. Exit 1, never 2 — no gate said no; this box cannot run the call.
        print(r["message"] or kind, file=sys.stderr)
        if kind == "unknown_method" and simulation:
            cure = ("  This box's runtime plugin has no simulation deploy (`senpi.deploy.startSimulation`): "
                    "it predates simulations. Re-run this exact command once it is updated. "
                    + RUNTIME_UPDATE_STEER + "\n"
                    "  Do not re-run without --simulation: that deploys a live strategy with real money.")
        elif kind == "unknown_method":
            cure = ("  This box's runtime plugin has no `senpi.deploy.start` gateway method: it predates "
                    "the deploy verb, usually a wedged self-update. Re-run this exact command once it "
                    "is updated. " + RUNTIME_UPDATE_STEER)
        elif kind == "spawn_failed":
            cure = ("  Neither `senpi` nor `openclaw` could be started on this host. Run this command on "
                    "the agent's own box, where the runtime is installed.")
        else:
            cure = ("  This box's openclaw rejected the `openclaw gateway call` command line above. "
                    "Report it with the output of `openclaw --version` (read-only); re-running this "
                    "exact command fails the same way.")
        print(f"NOTHING WAS DISPATCHED: no job started, no wallet created, no funds moved, so there "
              f"is nothing to read and nothing to clean up.\n{cure}", file=sys.stderr)
        raise SystemExit(EXIT_INTERNAL)
    # timeout / transport / error / unreadable: the gateway may have taken the job.
    print(f"{method}: {kind}: {r['message'] or 'no message'}", file=sys.stderr)
    # The START's own SIGKILL is not enough to say "out of memory, every read is killed too": only a
    # recovery read that is killed as well says so. Reads that answer say the box can read, so poll.
    # A SIGKILLed START that no read followed (the budget left room for none) is the kill and nothing
    # else known: the stop too, never "poll now".
    kills, reads, earlier = [], [], []
    adopted = _recover_lost_start(pkg, t0, log, rid_by, simulation=simulation, kills=kills, reads=reads,
                                  earlier=earlier, attempt_id=attempt_id)
    if adopted and "replayed" in adopted:
        start = adopted["replayed"]
        print("note: the START reply was lost, but the runtime kept its answer: " + _replay_gone(start, rid_by, pkg.id),
              file=sys.stderr)
        # A replay record answers one attempt; a later START with this id may still be pending, so the
        # request stays open and a whole-package close keeps its own checks.
        raise SystemExit(EXIT_INTERNAL)
    if adopted and "refused" in adopted:
        # The id stays open: a START sent again reuses it, and the runtime runs every gate again.
        refusal = adopted["refused"]
        print(f"note: the START reply was lost, but the runtime kept its answer for request id {rid_by}: "
              f"it was REFUSED ({refusal.get('code', '?')}) at {refusal.get('at', '?')}. Nothing was "
              f"started, no wallet created, no funds moved. The refusal, as the runtime gave it:",
              file=sys.stderr)
        print(refusal.get("message") or f"[{refusal.get('code', '?')}]", file=sys.stderr)
        raise SystemExit(EXIT_CODES["refused"])
    if adopted:
        deploy_id = adopted["job"]["meta"]["deployId"]
        how = (f"the job record shows request id {rid_by} on job {deploy_id}" if rid_by else
               f"the gateway took job {deploy_id} for {pkg.id} after this command sent it")
        print(f"note: the START reply was lost, but {how}; following that job.", file=sys.stderr)
        replay = adopted["job"].get("replay") if isinstance(adopted["job"].get("replay"), dict) else {}
        if attempt_id and replay.get("attemptId") == attempt_id:
            print(f"note: attempt {attempt_id} was answered with job {deploy_id} (started by attempt "
                  f"{adopted['job']['meta'].get('attemptId') or 'not recorded'}): nothing new was started or "
                  f"funded.", file=sys.stderr)
        if rid_by:
            _note_recovered_replay(a, adopted["job"], params, entry, changed, t0, reused, attempt_id)
        _journal_resolve(pkg, open_rid, deploy_id, simulation, attempt_id,
                         adopted["job"]["meta"].get("packageId") if params.get("fromSimulationId") else None)
        return deploy_id
    if not reads and _cli.is_sigkill(r.get("rc")):
        kills.append(r["rc"])
    if not reads:
        note = _budget_note()
        found = "no read of the job record could be made" + (f" {note}" if note else "")
    elif kills:
        found = "a read of the job record was killed too"
    else:
        found = f"the reads of the job record found no job for {pkg.id} started by it"
    if earlier:
        prior = earlier[0]
        found += (f"; the runtime's record under request id {rid_by} is another START with this id "
                  f"(began {prior.get('startedAt', '?')}, {prior.get('outcome', '?')}"
                  + (f" {prior.get('code')}" if prior.get("code") else "") + "), not this START's answer")
    text = (f"  No answer came back for the START call{_rid_tag(rid)}, and {found}. That is not a "
            f"verdict: the gateway may have taken the deploy, so a job MAY BE RUNNING (a wallet may "
            f"already be funded). The START was sent at {_utc_stamp(t0)}.\n"
            + _poll_steer(pkg.id, rid_by, since=_utc_stamp(t0), oom=bool(kills), attempt=attempt_id))
    if kills:
        raise SystemExit(_cli.emit_oom(text, getattr(a, "json", False),
                                       {"deployId": None, "requestId": rid_by, "sentAt": _utc_stamp(t0)}))
    print(text, file=sys.stderr)
    raise SystemExit(EXIT_INTERNAL)


def _status_wall(wall_s):
    """`(rpc_ms, wall_s)` for one status read given `wall_s` at most, the RPC kept under the wall."""
    wall = min(float(STATUS_WALL_S), float(wall_s))
    return min(STATUS_RPC_MS, max(500, int((wall - 1) * 1000))), wall


def read_status(deploy_id, wall_s=STATUS_WALL_S):
    """`senpi.deploy.status` → `(snapshot | None, the call's own words when there is no snapshot,
    no_job)`. `no_job` is True only when the gateway itself answered `[NOT_FOUND]` (no deploy has
    ever run on this agent). Every other non-snapshot answer — including `unknown_method`, a runtime
    without the deploy verb — is a read that did not answer the question, and `no_job` is False.
    The words are a `_cli.Cause`: its `rc` says whether the read was killed."""
    r = _gw("senpi.deploy.status", {"deployId": deploy_id} if deploy_id else {},
            *_status_wall(wall_s))
    if r["kind"] == "ok" and isinstance(r["payload"], dict):
        return r["payload"], "", False
    msg = r["message"] or ""
    no_job = r["kind"] == "refused" and bool(_NO_DEPLOY_JOB.match(msg))
    if r["kind"] == "refused":
        return None, _cli.Cause(msg, r["rc"]), no_job
    words = " ".join(msg.split())
    kill = _cli.killed_note(r["rc"]) if isinstance(r["rc"], int) else ""
    if len(words) > 400:   # the clip never cuts the kill: it is the one sure fact
        words = (words[:max(0, 400 - len(kill) - 3)] + " … " + kill) if kill else words[:400]
    return None, _cli.Cause(f"senpi.deploy.status: {r['kind']}: {words}", r["rc"]), False


def _replay_gone(start, rid, package=None):
    """The words for a START the runtime answered with an existing job (`outcome: "repeated"`) whose own
    record is gone: the known replay, the unavailable report, and the inventory to read instead, scoped
    to `package` (unverified: the record names none) and to the record's world."""
    status_py = Path(__file__).with_name("status.py").name
    world = "simulation" if start.get("simulation") is True else "live"
    # A replay record that names the package its job ran under (a take-live variant's) scopes the follow-up.
    recorded = start.get("packageId") if isinstance(start.get("packageId"), str) and start.get("packageId") else None
    pkg_id = recorded or (Path(str(package).rstrip("/")).name if package else "")     # status.py filters by package id
    target = " ".join(x for x in (shlex.quote(pkg_id) if pkg_id else "", "--simulation" if world == "simulation" else "") if x)
    scope = (f" That job ran under {recorded}, as the replay record names it." if recorded else
             f" The package {pkg_id} is not verified: the replay record names no package." if pkg_id else "")
    return (f"attempt {start.get('attemptId', '?')} was answered with job {start.get('deployId', '?')} (request id "
            f"{rid}, at {start.get('at', '?')}): that START started nothing new, and the job's own record is gone, "
            f"so its final report is no longer kept here.{scope}\n"
            f"  Current inventory in the {world} world, not that job's report: python3 {status_py}"
            f"{(' ' + target) if target else ''}   ")


def status_by_request_id(rid, package, as_json, attempt=None, deploy_id=None):
    """`deploy.py status --request-id R [--attempt A]`: the START sent with R, read by its id
    (`senpi.deploy.status {requestId}`). Read-only. Anything it cannot attribute (no record, an
    unreadable one, a runtime that answers with another job) leaves the outcome unknown (exit 1),
    never "nothing started". The journal entry stays open on a refusal, as after recovery.

    `attempt` (the START's own `attemptId`, from its follow-up line) holds the answer to that one
    START and goes on the read, so the runtime answers for it even when another START's job holds the
    id; no journal is read. A refusal carrying A is its answer (exit 2); a pending record listing A
    is still running its checks (EXIT_PENDING); the job carrying A is reported as `status` reports a
    job. Another START's refusal, pending checks or job is printed as history and the outcome stays
    unknown. Without A, a refusal is never a verdict, a pending record still says a START with the id
    is running, and the job carrying R is reported. A refused or pending record names no package, so
    a named `package` cannot be held to it: unknown."""
    me = Path(__file__).name
    unknown = (f"  Whether the START sent with request id {rid} started a deploy is unknown: a job MAY BE "
               f"RUNNING and a wallet may already be funded. Do not re-run create; read "
               f"`python3 {me} status` for the agent's last job.")
    if not _REQUEST_ID_SHAPE.match(rid):
        print(f"error: {rid!r} is not a request id this script sends (dpl-req-<UTC stamp>-<8 hex>, as "
              f"its START lines print). Nothing was read.", file=sys.stderr)
        return EXIT_INTERNAL
    if deploy_id is not None and (attempt is None or not re.match(r"^dpl-[0-9a-f]{8}$", deploy_id)):
        print(f"error: --deploy-id goes with --attempt (as the follow-up line gives both) and takes a job id "
              f"(dpl-<8 hex>), not {deploy_id!r}. Nothing was read.", file=sys.stderr)
        return EXIT_INTERNAL
    if attempt is not None and not _ATTEMPT_ID_SHAPE.match(attempt):
        print(f"error: {attempt!r} is not an attempt id this script sends (att-<UTC stamp>-<8 hex>, as "
              f"its follow-up line prints it). Nothing was read.", file=sys.stderr)
        return EXIT_INTERNAL
    # The selectors this read used, kept in any advice that names another package.
    lookup = ["--request-id", rid, *(["--attempt", attempt] if attempt else []),
              *(["--deploy-id", deploy_id] if deploy_id else [])]
    r = _gw("senpi.deploy.status", {"requestId": rid, **({"attemptId": attempt} if attempt else {})},
            STATUS_RPC_MS, STATUS_WALL_S)
    if _cli.is_sigkill(r["rc"]):
        return _cli.emit_oom("  " + _cli.oom_stop(
            f"The START sent with request id {rid} was not read here: a job may still be running, so do "
            f"not run create meanwhile.", "the box is out of memory and the deploy's state is unknown"),
            as_json, {"requestId": rid})
    payload = r["payload"] if r["kind"] == "ok" and isinstance(r["payload"], dict) else None
    if (payload is None and deploy_id and attempt is not None and r["kind"] == "refused"
            and _NO_DEPLOY_JOB.match(r["message"] or "")):
        # The runtime answered this START with a job it named, but kept no record of the attempt: read that
        # job by its id (read-only; nothing is resolved, since the attempt cannot be tied to it here).
        print(r["message"], file=sys.stderr)
        snap, words, _no_job = read_status(deploy_id)
        if snap is None and _cli.sigkilled(words):
            return _cli.emit_oom("  " + _cli.oom_stop(
                f"Job {deploy_id} was not read here: a job may still be running, so do not run create meanwhile.",
                "the box is out of memory and the deploy's state is unknown"), as_json, {"requestId": rid, "deployId": deploy_id})
        meta = (snap or {}).get("meta") or {}
        if snap is not None and _job_snapshot(snap) is not None and meta.get("requestId") == rid:
            print(f"note: attempt {attempt} is not on record; job {deploy_id}, the job this START was answered "
                  f"with or followed under request id {rid}, is reported instead.", file=sys.stderr)
            check_status_package(package, snap, lookup)
            print_status(None, as_json, snap)
            return exit_code_for(snap)
        why = (f"job {deploy_id} carries request id {meta.get('requestId') or 'none'}, not {rid}" if snap is not None
               else f"job {deploy_id} could not be read ({words})")
        print(f"  The fallback read by job id does not answer for this START: {why}.", file=sys.stderr)
        print(unknown, file=sys.stderr)
        return EXIT_INTERNAL
    if payload is None:
        print(r["message"] or f"senpi.deploy.status: {r['kind']}", file=sys.stderr)
        if attempt is None and r["kind"] == "refused" and _NO_DEPLOY_JOB.match(r["message"] or ""):
            print(f"  No outcome is on record under request id {rid}: no kept job carries it and no START with "
                  f"it is running or kept a record. That is missing evidence, not an answer: refusals and replays "
                  f"share the newest 50 records and job journals are pruned.", file=sys.stderr)
        print(unknown, file=sys.stderr)
        return EXIT_INTERNAL
    start = payload.get("start")
    if (isinstance(start, dict) and start.get("requestId") == rid and start.get("outcome") == "repeated"
            and attempt is not None and start.get("attemptId") == attempt):
        if as_json:
            print(json.dumps(start))
        print(_replay_gone(start, rid, package), file=sys.stderr)
        return EXIT_INTERNAL
    if isinstance(start, dict) and start.get("requestId") == rid and start.get("outcome") in ("refused", "pending"):
        if as_json:
            print(json.dumps(start))
        began = start.get("startedAt", "?")
        why = None
        if attempt is not None and not _is_this_start(start, attempt):
            why = f"it is another START with this id (attempt {start.get('attemptId') or ', '.join(start.get('attemptIds') or []) or 'not recorded'}), not attempt {attempt}"
        elif attempt is None and start["outcome"] == "refused":
            why = ("this command was not told which START you are asking about (--attempt, from its follow-up "
                   "line), so the record may be another START with this id")
        elif package is not None:
            why = f"the record names no package, so it cannot be held to {package}"
        if why is not None:
            print(f"senpi.deploy.status holds a {start['outcome']} START under request id {rid} "
                  f"({start.get('code') or 'no code'}, began {began}), but it is not a verdict here: {why}.",
                  file=sys.stderr)
            if start["outcome"] == "refused":
                print(start.get("message") or f"[{start.get('code', '?')}]", file=sys.stderr)
            print(unknown, file=sys.stderr)
            return EXIT_INTERNAL
        if start["outcome"] == "pending":
            print(f"A START with request id {rid} (began {began}) is still running its checks: no "
                  f"job yet. Re-run this command for its answer.", file=sys.stderr)
            return EXIT_PENDING
        print(f"The START with request id {rid} (attempt {attempt}) was REFUSED "
              f"({start.get('code', '?')}) at {start.get('at', '?')}. Nothing was started for it, no wallet "
              f"created, no funds moved. The refusal, as the runtime gave it:", file=sys.stderr)
        print(start.get("message") or f"[{start.get('code', '?')}]", file=sys.stderr)
        return EXIT_CODES["refused"]
    snap = _job_snapshot(payload)
    if snap is not None and (snap.get("meta") or {}).get("requestId") == rid:
        meta = snap.get("meta") or {}
        replay = payload.get("replay") if isinstance(payload.get("replay"), dict) else {}
        if attempt is not None and replay.get("attemptId") == attempt and replay.get("requestId") == rid:
            print(f"note: attempt {attempt} was answered with job {meta.get('deployId', '?')} (started by attempt "
                  f"{meta.get('attemptId') or 'not recorded'}): that START started nothing new; this is the job's "
                  f"report.", file=sys.stderr)
        elif attempt is not None and meta.get("attemptId") != attempt:
            state = snap.get("state") or {}
            print(f"History: job {meta.get('deployId', '?')} under request id {rid} ({state.get('status', '?')}"
                  + (f", {state['overall']}" if state.get("overall") else "")
                  + f", started {meta.get('startedAt', '?')}, budget {_usd(meta.get('budget'))}, package "
                  f"{meta.get('packageDir', '?')}) is not the outcome of attempt {attempt}: another START with "
                  f"this id made it (attempt {meta.get('attemptId') or 'not recorded'}).", file=sys.stderr)
            print(unknown, file=sys.stderr)
            return EXIT_INTERNAL
        check_status_package(package, snap, lookup)
        replayed = attempt if attempt is not None and replay.get("attemptId") == attempt else None
        resolve_seen_request(snap, replayed)
        print_status(None, as_json, snap)
        return exit_code_for(snap)
    print(f"senpi.deploy.status answered, but not about request id {rid}: this box's runtime cannot read "
          f"a START by its request id (it needs `deploy.capabilities.deployStartOutcomeById`).",
          file=sys.stderr)
    print(unknown, file=sys.stderr)
    return EXIT_INTERNAL


def status_snapshot(deploy_id, why=None):
    """The job snapshot as JSON, or None when the call produced none (see `read_status`). `why`, a
    list, receives that read's `_cli.Cause` (its `rc` says whether it was killed)."""
    snap, words, _no_job = read_status(deploy_id)
    if snap is None and why is not None:
        why.append(words)
    return snap


def check_status_package(arg, snap, lookup=None):
    """Hold a `status <id>` to the snapshot it is about to print, or refuse. `lookup` is the exact read's
    selectors (`--request-id R [--attempt A] [--deploy-id D]`), kept in the advice it prints.

    There is ONE deploy-job record per agent and it is not package-addressed: `status_snapshot(None)`
    answers with the LAST job whatever package it ran. Printing polar's report and polar's exit code
    under a `status spider` prompt invites an agent to bind the wrong package's verdict, so a named
    package that the job does not match is a refusal, not a decoration. A snapshot that names no
    package at all can't be confirmed either way — say so rather than let the id ride along silently."""
    if not arg:
        return
    want = Path(arg).name
    if not want:
        # `.`, `/`, `./` — a path that names no package id. There is nothing to hold the job to, so
        # refusing here would build a refusal out of an empty string ("is not 'spider'" with no
        # spider). Say the argument asserted nothing and print the job.
        print(f"note: {arg!r} names no package id, so this job was not checked against it. Read the "
              f"package off the report below.", file=sys.stderr)
        return
    got = ((snap or {}).get("meta") or {}).get("packageId")
    if not got:
        print(f"note: this deploy job does not name its package, so it could NOT be confirmed as "
              f"{want!r}. Read the package off the report below before binding this verdict to {want}.",
              file=sys.stderr)
        return
    if str(got) != want:
        # An exact lookup's advice keeps its selectors: bare `status <got>` reads the agent's latest job.
        which = (f"the deploy job read for request id {lookup[1]}" if lookup else "the last deploy job on this agent")
        print(f"error: {which} is {str(got)!r}, not {want!r} — refusing to "
              f"print it under a {want!r} prompt.\n"
              f"  There is one deploy-job record per agent; `status` is not package-addressed.\n"
              f"  NO DEPLOY STATE IS REPORTED HERE — this says nothing about {want}'s deploy, and "
              f"nothing about {got}'s beyond its name. Re-running this exact command will refuse "
              f"again (exit 1 here means the question could not be answered, not a transport blip).\n"
              f"  What {want} is doing right now:  python3 "
              f"{Path(__file__).with_name('status.py').name} {want}\n"
              f"  The {got} job's report:          "
              + shlex.join(["python3", Path(__file__).name, "status", str(got), *(lookup or [])]),
              file=sys.stderr)
        raise SystemExit(EXIT_INTERNAL)


def print_status(deploy_id, as_json, snap):
    """Print the snapshot already read — no second call. The human form is one summary line, then the
    snapshot document itself, verbatim: the report, events, warns and `next` exactly as the job
    recorded them, except that a simulation job's (`meta.simulation`) `overall` `live`, in `state`
    and `report`, reads `running`: "live" means real money. Nothing else is re-derived or cut here;
    `--json` prints the snapshot unchanged. The human form does not re-run the CLI verb for the
    runtime's own rendering: on 10.x that pays a 30-160 s plugin capture."""
    if as_json:
        print(json.dumps(snap, indent=2))
        return
    if ((snap or {}).get("meta") or {}).get("simulation") is True:
        snap = {**snap, **{k: {**snap[k], "overall": "running"} for k in ("state", "report")
                           if isinstance(snap.get(k), dict) and snap[k].get("overall") == "live"}}
    meta, state = (snap or {}).get("meta") or {}, (snap or {}).get("state") or {}
    print(f"deploy {meta.get('deployId', deploy_id or '?')}"
          + (f" (request id {meta['requestId']})" if meta.get("requestId") else "")
          + f" — package {meta.get('packageId', '?')} "
          f"v{meta.get('version', '?')}: {state.get('status', '?')}"
          + (f" / {state.get('overall')}" if state.get("overall") else "")
          + (f" (phase {state.get('phase')})" if state.get("phase") else ""))
    print(json.dumps(snap, indent=2, ensure_ascii=False))


def wait_for_terminal(deploy_id, max_wait, log, why=None):
    """Poll until the job leaves `running`, or the wait budget (or the command budget) runs out.
    Returns the last snapshot. `why`, a list, receives each failed read's `_cli.Cause`; a SIGKILLed
    read ends the polling (the next read is killed too), and the caller says stop."""
    deadline = time.time() + max_wait
    snap = None
    while True:
        causes = []
        fresh = status_snapshot(deploy_id, why=causes)
        if why is not None:
            why.extend(causes)
        if _cli.sigkilled(causes):
            return snap
        if fresh:
            snap = fresh
            state = (snap.get("state") or {}).get("status")
            if state != "running":
                return snap
            log(f"  {(snap.get('state') or {}).get('phase', '…')}…")
        if time.time() >= deadline or _budget_spent():
            return snap
        _sleep(POLL_EVERY)


def exit_code_for(snap):
    """The D-12 code for a snapshot. Mirrors the verb's own `exitCodeForDeploy`, exactly."""
    state = (snap or {}).get("state") or {}
    # A snapshot with no state is a broken gateway contract, not a running job.
    if not state.get("status"):
        return EXIT_INTERNAL
    # `interrupted` is a terminal STATE, not an overall: a gateway restart killed the job. Nothing
    # is running, so it must never read as pending.
    if state.get("status") == "interrupted":
        return EXIT_CODES["interrupted"]
    if state.get("status") != "done":
        return EXIT_PENDING
    overall = state.get("overall")
    if not isinstance(overall, str):
        return EXIT_INTERNAL
    return EXIT_CODES.get(overall, EXIT_INTERNAL)


# ---------- the one repair: a proof the runtime moved out from under ----------

# The single proof state this wrapper repairs instead of relaying. `senpi deploy` refuses,
# pre-money, any package whose `.senpi-proof.json` was recorded under a different runtime build —
# and the fleet updates the runtime IN PLACE, hourly, which invalidates every proof on the box at
# once. Relayed, that turns our own release cadence into a deploy outage for every agent whose
# package was proven before the update.
#
# The other two reasons are deliberately NOT repaired. `no_proof` and `content_changed` both mean a
# human or an agent changed something (or never proved it at all), and re-proving on their behalf
# would record a PASS over an edit nobody has looked at — which is the exact fund-what-nobody-
# watched-run failure the gate exists to prevent.
STALE_PROOF_REASON = "runtime_version_changed"

# How long ONE `senpi validate` gets. The runtime's own default per-scanner tick budget is
# 120s (`DEFAULT_TICK_BUDGET_SECONDS`, src/validate/run.ts) and validate spawns Python and imports
# the scanner around it, so this is that plus headroom. A validate that outruns it comes back rc=-1
# and is reported as a FAILED re-validation — never as a repair, because no proof was written.
VALIDATE_TIMEOUT = 180
# A measuring validate (`--measure`, simulations) also runs the three-tick probe, beside the traced
# tick or after it depending on the runtime build: up to three more tick budgets.
VALIDATE_MEASURE_TIMEOUT = 3 * 120 + VALIDATE_TIMEOUT


def _refused_steps(snap):
    """Every `refused` step row in a terminal report — the rows a gate wrote.

    Tolerant of every shape but the one it expects, like the rest of this wrapper's JSON digging:
    this runs on the MONEY path, and a snapshot that is not shaped as documented must degrade to
    "nothing to repair here" (the refusal is then relayed) rather than escape as a traceback."""
    report = (snap or {}).get("report")
    instances = report.get("instances") if isinstance(report, dict) else None
    for inst in instances if isinstance(instances, list) else []:
        steps = inst.get("steps") if isinstance(inst, dict) else None
        for outcome in (steps.values() if isinstance(steps, dict) else ()):
            if isinstance(outcome, dict) and outcome.get("status") == "refused":
                yield outcome


def _instance_dirs(pkg):
    """Every distinct directory holding an instance's runtime.yaml, package root as the floor.

    The verb's own fallback, mirrored: when `verifyProof` reports no instance identity,
    `failingTarget` (runtime `src/deploy/proof-gate.ts`) targets every instance dir — which on a
    flat package IS the package root."""
    dirs = []
    for inst in getattr(pkg, "instances", None) or ():
        path = getattr(inst, "runtime_path", None)
        d = str(Path(path).parent) if path else None
        if d and d not in dirs:
            dirs.append(d)
    return dirs or [str(pkg.dir)]


def stale_proof_dirs(snap, pkg):
    """The directories to re-prove when this deploy was refused ONLY because its proof predates the
    running runtime — otherwise `[]`.

    Read off the gate's STRUCTURED evidence (`evidence.reason`), never off its prose. The three
    proof states are one refusal family whose wording the runtime owns and rewords, and two of them
    must reach a human; a wrapper keyed on words repairs the wrong one the day the sentence changes.
    `reason` is the field that distinguishes them — the bracketed code does too, but it is derived
    from the same verdict and only the reason is documented as the discriminator.

    Fail-closed in every direction: a non-refused job, a snapshot with no report (a runtime older
    than the gate), a refusal with no evidence, an unrecognised reason, ANY other refused step
    riding along, or an `instance_dir` that is not a plain relative subpath — all of them return
    `[]`, and the verb's refusal is relayed exactly as it was written."""
    state = (snap or {}).get("state") or {}
    if state.get("status") != "done" or state.get("overall") != "refused":
        return []
    refusals = list(_refused_steps(snap))
    if not refusals:
        return []
    # EVERY refused row must be this one reason. A stale proof beside another gate's refusal is not
    # ours to repair: re-running would only be refused again, by the gate we did not answer.
    def evidence(row):
        got = row.get("evidence")
        return got if isinstance(got, dict) else {}

    if any(evidence(r).get("reason") != STALE_PROOF_REASON for r in refusals):
        return []
    # The dir the job deployed: a take-live of uploaded code deploys the simulation's copy, not the
    # stored package this wrapper loaded, and the copy holds the proof.
    ran = ((snap or {}).get("meta") or {}).get("packageDir")
    root = Path(ran) if isinstance(ran, str) and Path(ran).is_absolute() else Path(pkg.dir)
    dirs = []
    for r in refusals:
        rel = evidence(r).get("instance_dir")
        if not rel or not isinstance(rel, str):
            continue
        # `instance_dir` is documented as relative to the package root (`relative(pkg.dir,
        # inst.runtimeYamlDir)`). Anything else — absolute, or climbing out with `..` — is a shape
        # this wrapper does not recognise, and it would point a live validation at a directory
        # outside the package. Relay instead; never act on a path we cannot place.
        p = Path(rel)
        if p.is_absolute() or ".." in p.parts:
            return []
        d = str(root / p)
        if d not in dirs:
            dirs.append(d)
    if dirs or root == Path(pkg.dir):
        return dirs or _instance_dirs(pkg)
    return [str(root / os.path.relpath(d, pkg.dir)) for d in _instance_dirs(pkg)]


def revalidate(dirs, log, measure=False):
    """Re-record each directory's proof, one dir at a time. Returns `(ok, the failing call's own
    words)`. `measure` (a simulation) adds `--measure`, so the proof carries each scanner's size and
    the deploy job does not run the scanner again to size it.

    `senpi validate` is the ONLY command that writes a `.senpi-proof.json`, and it writes
    one only when the run is proof-ELIGIBLE: `verdict === "PASS"` AND `depth === "live"` AND no
    `--scanner` scope AND `noAttest !== true` (runtime `src/validate/run.ts`, `proof_eligible`).
    That is why the python validator is not an option here — and why **`--stage live` is passed
    explicitly** (the flag is `--stage`, not `--depth`) rather than left to the CLI's default: a
    default that moved would leave this re-running the deploy after a validation that recorded
    nothing, and the deploy would refuse again with nothing here explaining why. The other two
    conditions cannot be stated positively — there is no affirmative flag for either — so they are
    held by never passing `--scanner` or `--no-attest`.

    Exit codes are validate's own: `0` PASS · `1` FAIL · `2` UNPROVEN · `3` invocation error. Only
    `0` records a proof, so only `0` is a repair; everything else hands back validate's text for the
    caller to surface unedited.

    Returns `(ok, text, cut_short, killed_rc)`. `cut_short`: this command's clock stopped validate;
    `killed_rc`: a signal did (`rc < -1`). Neither is a verdict on the package.

    The dirs run one at a time and the first failure stops the rest: each validate is its own node
    process peaking over 1 GB, and four at once measured about 5.3 GB on a 4 GiB box."""
    flags = ["--stage", "live"] + (["--measure"] if measure else [])
    cap = VALIDATE_MEASURE_TIMEOUT if measure else VALIDATE_TIMEOUT
    for d in dirs:
        # Clipped to what is left of the command budget (K2), like every gateway call.
        left = _remaining()
        timeout = cap if left is None else min(cap, left - KILL_RESERVE_S)
        if timeout < 1:
            return False, (f"senpi validate {d} was not run: this command's budget is "
                           f"spent {_budget_note()}."), True, None
        log(f"  re-proving {d} (senpi validate {' '.join(flags)})…")
        rc, out, err = _cli.run_runtime_cli(["validate", str(d), *flags], timeout=timeout)
        if rc != 0:
            # A timeout under a clipped budget is this command's clock, not a validate verdict.
            cut_short = timeout < cap and rc == -1 and str(err or "").startswith("timed out after")
            return False, (_cli.error_tail(err, out, limit=2000)
                           or f"senpi validate {d} exited {rc} and printed nothing."), \
                cut_short, (rc if rc < -1 else None)
    return True, "", False, None


def _validate_killed(rc, retry, state=""):
    """A killed `senpi validate`, in words: no verdict, and the next step by signal. `state`:
    what the caller did and did not do around it."""
    fact = (f"`senpi validate` was {_cli.killed_note(rc)}, so it never finished: that is NOT a "
            f"verdict on the package (it neither passed nor failed), and no proof was recorded.")
    if _cli.is_sigkill(rc):
        return (f"{fact} " + _cli.oom_stop(state, "the box is out of memory, so the package could not "
                                                   "be proven") + f" Then {retry}.")
    return f"{fact}{' ' + state if state else ''} {retry[0].upper()}{retry[1:]}."


def _validate_killed_exit(rc, a, prefix, state, doc=None):
    """Say a killed validate and return its exit: the out-of-memory stop for a SIGKILL, else
    `EXIT_INTERNAL` (no verdict; re-running is how to get one). One exit per kill, on every path."""
    text = prefix + _validate_killed(rc, "re-run this command", state)
    if _cli.is_sigkill(rc):
        return _cli.emit_oom(text, getattr(a, "json", False), doc)
    print(text, file=sys.stderr)
    return EXIT_INTERNAL


def _poll_deploy(pkg, a, log, why=None):
    """One start → poll pass: `(deployId, snapshot | None, the poll budget it used)`. `why` receives
    every failed poll's `_cli.Cause`."""
    deploy_id = start_deploy(pkg, a, log)
    poll_budget = getattr(a, "poll_budget", None)
    if poll_budget is None:
        poll_budget = POLL_BUDGET
    snap = wait_for_terminal(deploy_id, poll_budget, log, why)
    meta = (snap or {}).get("meta") or {}
    if getattr(a, "from_simulation", None) and meta.get("deployId") == deploy_id:
        # A take-live's receipt keeps the package its job runs under (a variant's own id).
        _journal.note_job_package(_journal.key(pkg.id, getattr(a, "simulation", False)), deploy_id, meta.get("packageId"))
    return deploy_id, snap, poll_budget


def _unreadable_job(pkg, deploy_id, rid=None, why=None, as_json=False, attempt=None):
    """The job was started but its status could not be read to an outcome. A SIGKILLed poll is the
    out-of-memory stop (never "poll now"); anything else is the ordinary poll steer."""
    if _cli.sigkilled(why or []):
        return _cli.emit_oom(f"A read of the deploy job's status was {_cli.killed_note(-9)}, and the job "
                             f"{deploy_id}{_rid_tag(rid)} may still be running.\n"
                             + _poll_steer(pkg.id, rid, deploy_id, oom=True, attempt=attempt),
                             as_json, {"deployId": deploy_id, "requestId": rid})
    print(f"Could not read the deploy job's status, and the job {deploy_id}{_rid_tag(rid)} may still "
          f"be running.\n" + _poll_steer(pkg.id, rid, deploy_id, attempt=attempt), file=sys.stderr)
    return EXIT_INTERNAL


def _simulation_sfx(a):
    return " --simulation" if getattr(a, "simulation", False) else ""


def _rerun_sfx(a):
    yes = " --user-said-yes" if getattr(a, "simulation", False) and getattr(a, "user_said_yes", False) else ""
    return _simulation_sfx(a) + yes + _lineage_flags(getattr(a, "from_simulation", None))


def _lineage_flags(from_simulation=None):
    return f" --from-simulation {from_simulation}" if from_simulation else ""


def run_deploy(pkg, a, log):
    """Start → poll → relay. Exit code: the D-12 map (see EXIT_CODES).

    ONE repair rides this path and only one: a deploy refused because the package's proof was
    recorded under a different runtime build is re-proven and re-run ONCE (`STALE_PROOF_REASON`).
    Everything else — every other gate, and the other two proof states — is relayed verbatim, and a
    re-validation that does not PASS carries validate's own findings out without re-running the
    deploy."""
    why = []
    deploy_id, snap, poll_budget = _poll_deploy(pkg, a, log, why)
    if snap is None or _cli.sigkilled(why):
        return _unreadable_job(pkg, deploy_id, getattr(a, "request_id", None), why,
                               as_json=getattr(a, "json", False), attempt=getattr(a, "attempt_id", None))
    dirs = stale_proof_dirs(snap, pkg)
    if dirs:
        # stderr, always: in `--json` mode stdout is the snapshot document and nothing else.
        print(f"note: the deploy was REFUSED before anything was created — the proof for "
              f"{', '.join(dirs)} was recorded under a different runtime build than the one running "
              f"here (the runtime updates itself in place, so this happens to a package nobody "
              f"touched). Re-proving it now with `senpi validate`; if that PASSES the "
              f"deploy is re-run ONCE, and if it does not, its findings are printed here and the "
              f"deploy is not re-run. Nothing was created, funded or installed by the refused run.",
              file=sys.stderr)
        ok, text, cut_short, killed_rc = revalidate(dirs, log, measure=getattr(a, "simulation", False))
        if ok:
            why = []
            deploy_id, fresh, poll_budget = _poll_deploy(pkg, a, log, why)
            if fresh is None or _cli.sigkilled(why):
                return _unreadable_job(pkg, deploy_id, getattr(a, "request_id", None), why,
                               as_json=getattr(a, "json", False), attempt=getattr(a, "attempt_id", None))
            snap = fresh
        elif killed_rc is not None:
            # The same exit and stop as the same kill in `_fork_for_deploy`. Never the refusal's
            # exit 2: that code's playbook step is "create repairs it", a re-run into the kill.
            print(text, file=sys.stderr)
            return _validate_killed_exit(killed_rc, a, f"✗ {pkg.id}: ",
                                         "The deploy was NOT re-run, and the stale-proof refusal "
                                         "stands. Nothing was created, funded or installed by either "
                                         "call.", {"deployId": deploy_id})
        elif cut_short:
            print(text, file=sys.stderr)
            print(f"This command's budget ran out before `senpi validate` finished "
                  f"{_budget_note()}, so no proof was recorded and the deploy was NOT re-run — its "
                  f"refusal is reported below, unchanged. That is this command's clock, not a "
                  f"validate verdict. Nothing was created, funded or installed by either call. "
                  f"Re-run this command with a larger --max-wait (or none).", file=sys.stderr)
        else:
            print(text, file=sys.stderr)
            print(f"`senpi validate` did not PASS, so no proof was recorded and the deploy "
                  f"was NOT re-run — its refusal is reported below, unchanged. Nothing was created, "
                  f"funded or installed by either call. Fix what validate reported above, then "
                  f"re-run this command.", file=sys.stderr)
    print_status(deploy_id, a.json, snap)
    state = snap.get("state") or {}
    if state.get("status") == "running":
        # In `--json` mode stdout is the machine surface — the snapshot document and nothing else.
        # This trailer used to land on the same stdout right after it, so `json.loads` broke on
        # exactly the pending outcome an agent must parse to decide whether to keep watching. The
        # steer is not dropped, it moves to stderr (where the human still reads it).
        rid = getattr(a, "request_id", None)
        print(f"\nStill running when this command stopped polling — job {deploy_id}{_rid_tag(rid)} "
              f"continues in the background.\n" + _poll_steer(pkg.id, rid, deploy_id, attempt=getattr(a, "attempt_id", None)),
              file=sys.stderr if a.json else sys.stdout)
    code = exit_code_for(snap)
    changed = getattr(a, "repeated_changed", None)
    meta = snap.get("meta") or {}
    if changed and changed.get("direct"):
        # A direct `repeated` reply, judged on the job's own recorded terms (the journal's first START may
        # have been refused and a later START made the job), as recovery does.
        verdict = _job_terms(meta, changed["terms"])
        authoritative = bool(meta.get("attemptId") or meta.get("requestedPackageDir"))
        if verdict == "same" or (verdict == "unrecorded" and authoritative):
            changed = None
        elif verdict in ("unrecorded", "unconfirmed") and not authoritative:
            # Untagged metadata that records no budget (or another dir): the journal decides.
            changed = changed if changed.get("journalChanged") else None
        else:
            job_budget = meta.get("budget")
            changed = {**changed, "sentAt": meta.get("startedAt", changed["sentAt"]),
                       "oldBudget": job_budget if isinstance(job_budget, (int, float)) and not isinstance(job_budget, bool) else None}
    if changed and code == 0:
        # Live, but at the EARLIER START's parameters. 0 would let the caller report the new budget.
        print(f"\nExit 1: this command's parameters were NOT applied (budget "
              f"{_usd(changed['newBudget'])}). Job {changed['deployId']} is the earlier START sent at "
              f"{changed['sentAt']}, budget {_usd(changed['oldBudget'])}, and that is what deployed.\n"
              f"  Next: python3 {Path(__file__).with_name('status.py').name} {pkg.id}{_simulation_sfx(a)}   — "
              f"read what is live now, and report that.", file=sys.stderr)
        return EXIT_INTERNAL
    unsure = getattr(a, "repeated_unconfirmed", None)
    if unsure and code == 0:
        # Live, but whether THIS command's START made it is not recorded (same simulation, other dir).
        print(f"\nExit 1: job {unsure['deployId']} is live from package {unsure['packageDir']}, but whether this "
              f"command's START made it is not confirmed: the runtime does not record whether it chose the "
              f"simulation's own package.\n"
              f"  Next: python3 {Path(__file__).with_name('status.py').name} {pkg.id}{_simulation_sfx(a)}   — "
              f"read what is live now, and report that.", file=sys.stderr)
        return EXIT_INTERNAL
    earlier = getattr(a, "repeated_terminal", None)
    if earlier and code == 0:
        # The job is the EARLIER START's, and it had ended before this command ran (or when is not
        # recorded). 0 would read as "this deploy went live just now"; it did not deploy anything.
        ended = ("it ended before this command ran" if earlier.get("endedBefore", True) else
                 "it had ended when this command read it (when is not recorded)")
        print(f"\nExit 1: this command started no deploy. Job {earlier['deployId']} is the outcome of "
              f"the earlier START sent at {earlier['sentAt']}, and {ended}; "
              f"whether that strategy still trades is not checked here.\n"
              f"  Next: python3 {Path(__file__).with_name('status.py').name} {pkg.id}{_simulation_sfx(a)}   — "
              f"read what is live now, and report that.", file=sys.stderr)
        return EXIT_INTERNAL
    return code


# ---------- verify: a READ-ONLY composite (it never starts the verb) ----------

# `verify`'s own exit codes. It runs no job, so it returns none of the job's D-12 range beyond these:
#   0 verified · 3 not verified · 1 could not check (a read failed — no verdict is rendered)
#   · `_cli.EXIT_OOM` (9) a read was SIGKILLed (the out-of-memory stop).
VERIFY_OK, VERIFY_NOT, VERIFY_UNREADABLE = 0, 3, EXIT_INTERNAL

# Flags `verify` carried while it was a wrapper around the deploy verb. They are ACCEPTED and
# IGNORED, never rejected: argparse answers an unknown flag with exit **2**, and 2 is D-12's
# "refused — a gate said no, nothing was created, retrying refuses identically". An agent replaying
# a pre-3.1.0 transcript (`deploy.py verify spider --max-wait 300`) would read that as "the deploy
# was refused" about a package that may be perfectly live, and would never re-run without the stale
# flag — the exact stale-transcript path the read-only rewrite exists to protect. So the check runs,
# unchanged, and stderr says which flag was dropped and where the current contract is written down.
# Only these five: a typo (`--bugdet`) still errors, because it is not the command its author meant.
OBSOLETE_VERIFY_FLAGS = {
    "--budget": "verify is the READ-ONLY check — it funds no wallet, so there is nothing to size",
    "--max-wait": "verify starts no job, so there is nothing to wait for",
    "--tick-wait": "verify observes no tick — it reads the health the runtime already published",
    "--decision-model": "verify installs nothing, so no action's model is chosen here",
    "--dry-run": "verify has no plan mode — being read-only, the check itself IS the whole effect",
}


def _obsolete_dest(flag):
    """A dest of its own per obsolete flag, so nothing downstream can read one as a live option —
    `--dry-run` in particular must not reach the `--dry-run --json` refusal, which is the money
    path's (there is no JSON rendering of a plan; a read-only verdict renders fine)."""
    return "_obsolete_" + flag.lstrip("-").replace("-", "_")


def warn_obsolete_verify_flags(a):
    """Name every obsolete flag this invocation carried, and where the current contract lives.

    stderr only, and before the verdict: stdout stays exactly one document (`--json` callers parse
    it), and the verdict below is byte-for-byte the one the flagless command renders."""
    used = [(flag, getattr(a, _obsolete_dest(flag), None)) for flag in OBSOLETE_VERIFY_FLAGS]
    used = [(flag, val) for flag, val in used if val not in (None, False)]
    if not used:
        return
    skill = Path(__file__).resolve().parents[1]
    n = len(used)
    print(f"warning: `verify` IGNORED {n} flag{'' if n == 1 else 's'} it no longer has — "
          f"{'it' if n == 1 else 'they'} changed NOTHING about the check below, and nothing was "
          f"deployed, funded, installed or planned:", file=sys.stderr)
    for flag, val in used:
        shown = flag if val is True else f"{flag} {val}"
        print(f"    - {shown} — obsolete: {OBSOLETE_VERIFY_FLAGS[flag]}.", file=sys.stderr)
    print(f"  The verdict below is exactly the one this command renders without "
          f"{'it' if n == 1 else 'them'}. If you are replaying an older transcript, that transcript "
          f"is out of date — the CURRENT contract is:\n"
          f"    python3 {Path(__file__).name} verify --help   # verify's flags and exit codes "
          f"(0 verified / 3 not verified / 1 could not check / 9 out of memory: stop)\n"
          f"    {skill / 'SKILL.md'}   # what verify checks and how to read its verdict\n"
          f"    {skill / 'references' / 'lifecycle.md'}   # the full deploy.py reference\n"
          f"  (These flags live on `create`/`runtime` — the MONEY path, which this check is not. "
          f"What to do next is the verdict below, not these flags.)", file=sys.stderr)


_WARN_CODE = re.compile(r"\[W_[A-Z][A-Z_]*\]")

# The gateway's own "no deploy has ever run on this agent" refusal, matched on the taxonomy code (not
# on prose) and ANCHORED to the start of the message — every refusal message OPENS with its code
# (runtime `src/deploy/register.ts`: "[NOT_FOUND] No deploy has been started on this agent. …"). It is
# the ONLY positive no-job answer: `read_status` applies it to a `refused` gateway answer, never to
# transport text, and a runtime without the method (`unknown method: …`) cannot prove there is no
# job, so that reads as could-not-check.
_NO_DEPLOY_JOB = re.compile(r"^\s*\[NOT_FOUND\]", re.M)


def _job_snapshot(snap):
    """The deploy-job snapshot, or None when what came back is not one.

    Every snapshot the verb emits carries a `state.status` of `running`/`done`/`interrupted` — the
    field checked here (source of truth: the runtime's `DeploySnapshotLike` in
    `src/cli/deploy-render.ts`, where `meta` rides along and is read separately by the caller,
    which has its own answer for a snapshot that names no package).
    `_extract_json` recovers ANY JSON object it can find in stdout, so
    without this shape check an `{"ok": false, "error": {…}}` envelope — or one complete JSON log
    line in a timed-out call's partial stdout — was accepted as a snapshot, missed the packageId
    comparison and returned "no job running": fail-open on the single bit every money steer in this
    check hangs off."""
    if not isinstance(snap, dict):
        return None
    state = snap.get("state")
    if not isinstance(state, dict) or not state.get("status"):
        return None
    return snap


# The read-failure signal lives in `_cli`, beside the strict readers that raise it — verify is only
# its first consumer. Aliased here because every `except ReadFailed` in this file reads better bare.
ReadFailed = _cli.ReadFailed


def _sanitize_strategy_name(raw):
    """The deploy verb's `sanitizeStrategyName`, ported: trim, whitespace → '-', drop anything
    outside `[A-Za-z0-9_-]`, trim leading/trailing **'-' only**, cap at 40 chars.

    Source of truth: senpi-trading-runtime `src/deploy/package.ts`
    (`.trim().replace(/\\s+/g,"-").replace(/[^A-Za-z0-9_-]/g,"").replace(/^-+|-+$/g,"").slice(0,40)`).
    This used to `.strip("-_")`, trimming underscores the verb keeps — so for any id or instance name
    with an edge underscore, verify re-derived a DIFFERENT wallet name than the one the deploy
    created, and reported a live deploy as NOT VERIFIED. There is no fallback here either: the verb
    refuses at load unless `sanitizeStrategyName(id) == id`, so a name this returns empty is a name
    no deploy could have created."""
    s = re.sub(r"[^A-Za-z0-9_-]", "", re.sub(r"\s+", "-", str(raw).strip()))
    return re.sub(r"^-+|-+$", "", s)[:40]


def _wallet_name(pkg, inst):
    """The strategyName the deploy verb gives this instance's wallet: `<id>-<instance>` for a
    multi-instance package, else the bare `<id>` — sanitized the way the verb sanitizes it.
    `verify` re-derives the SAME name to match a live strategy back to its instance, so the check and
    the deploy cannot disagree about which wallet belongs to which sleeve."""
    multi = len(pkg.instances) > 1
    raw = f"{pkg.id}-{inst.name}" if (multi and inst.name) else str(pkg.id)
    return _sanitize_strategy_name(raw)


def verify_reads(pkg):
    """The three read-only surfaces `verify` composes, or `ReadFailed` naming the one that failed.

    Every one of them is a READ: MCP `strategy_list` (what the backend says is live), `senpi.listRuntimes`
    (what is registered on this box — the authoritative inventory; the health read is transiently
    empty and is NOT one), and `senpi.getHealthStatus` (the runtime's OWN health
    verdict per runtime, the reliable liveness source). Nothing here creates, funds, installs or
    starts anything.

    All three are read STRICTLY, through the same `*_or_none` idiom: an unreadable surface answers
    None and is turned into a `ReadFailed` here, rather than degrading to "empty" — which would
    render as "nothing is deployed", the one answer a check must never invent."""
    try:
        mcp = MCPClient()
    except Exception as e:  # noqa: BLE001 — a client we cannot even build is an unreadable surface
        raise ReadFailed(f"MCP `strategy_list` could not be read ({e})")
    # None covers BOTH no-answer shapes — the call failed, or it answered with no recognisable
    # strategies list. The verdict is the same either way (render nothing), but the CAUSE is what an
    # operator acts on, so `why` carries it into the refusal instead of leaving them a bare "could
    # not read". A genuinely empty [] is an answer and falls through.
    why = []
    rows = _cli.list_strategies_or_none(mcp, timeout=STATUS_TIMEOUT, statuses=_cli.LIVE_STATUSES,
                                        why=why)
    if rows is None:
        raise ReadFailed(f"MCP `strategy_list` could not be read — the live-strategy inventory is "
                         f"not visible from here: {why[0] if why else 'no cause reported'}")
    strategies = [s for s in rows if _cli.strategy_open(s)]
    # `or_none` is the whole point: [] means "no runtimes", None means "the inventory is unreadable",
    # and a check that reads the second as the first reports every strategy on the box as runtime-less.
    rwhy = []
    runtimes = _cli.list_runtimes_or_none(why=rwhy)
    if runtimes is None:
        raise ReadFailed("`senpi.listRuntimes` could not be read — the runtime inventory is "
                         f"not visible from here ({rwhy[0] if rwhy else 'no cause'})",
                         rc=getattr(rwhy[0], "rc", None) if rwhy else None)
    hwhy = []
    health = _cli.health_or_none(why=hwhy)
    if health is None:
        raise ReadFailed("`senpi.getHealthStatus` could not be read — no runtime health verdict "
                         f"is available ({hwhy[0] if hwhy else 'no cause'})",
                         rc=getattr(hwhy[0], "rc", None) if hwhy else None)
    entries = _cli.find_list(health, "statuses")
    if not entries and any(_cli.runtime_running(r) for r in runtimes):
        # The gateway transiently answers with an empty `statuses[]` even while runtimes are running
        # (why `senpi.listRuntimes` is the inventory and this call is only health). One retry, as
        # `runtime_health_map` does — otherwise a flaky read turns every instance into could-not-check.
        rwhy2 = []
        retry = _cli.health_or_none(why=rwhy2)
        if _cli.sigkilled(rwhy2):
            raise ReadFailed("the retry of an empty `senpi.getHealthStatus` answer was killed — no "
                             f"runtime health verdict is available ({rwhy2[0]})", rc=rwhy2[0].rc)
        entries = _cli.find_list(retry, "statuses") if retry is not None else entries
    return strategies, runtimes, {_cli.runtime_name(e): e for e in entries}


def _raw_health(entry):
    """The health string the runtime itself published, for QUOTING. `health_verdict` classifies it;
    this is what gets printed, so the report never invents a word the runtime did not say.

    Only the HEALTH keys are read (`_cli.HEALTH_KEYS`). An entry whose only signal is a run state
    (`status: "running"`) has published no health, and quoting a run state under the word "health"
    is how an unproven runtime reads as a healthy one — that entry is unreadable health, and verify
    says so instead."""
    h = _cli._deep_first(entry, list(_cli.HEALTH_KEYS))
    return None if h is None else str(h)


def _funded_text(funded):
    """The funded figure for prose. `strategy_funded` is None when the backend record carried no
    amount that LANDED — say UNKNOWN and send the reader somewhere that can prove it, never a
    requested budget rendered as funded (see `_cli.strategy_funded`)."""
    return funded or "funded amount UNKNOWN — the strategy record carried no totalFunded/netFunded"


def package_simulations(pkg):
    """`(simulations, unread)` for the package. `simulations` is its open simulations (a list, empty
    when there are none) or None when the list was not read. `unread` is None unless the read failed
    in a way that leaves the outcome UNKNOWN (a timeout, a transport error, a payload with no list,
    SIMULATION_UNAVAILABLE, SIMULATION_DISABLED): then it is the cause. An MCP with no simulation router (no
    marker) is a clean answer, `(None, None)`: there are no simulations to find. Read-only; used only to keep `verify`
    from naming a live `create` over a package that runs as a simulation."""
    why = []
    try:
        rows = _cli.list_strategies_or_none(MCPClient(), timeout=STATUS_TIMEOUT,
                                            statuses=_cli.LIVE_STATUSES, why=why, simulation=True)
    except Exception as e:  # noqa: BLE001 — an unexpected failure is an unknown outcome, not "none"
        return None, f"the simulation lookup failed ({e})"
    if rows is None:
        if why and all(isinstance(w, _cli.NoSimulationRouter) for w in why):
            return None, None
        return None, (why[0] if why else "the simulation lookup produced no answer")
    return [s for s in rows if _cli.strategy_open(s) and _cli.strategy_skill(s) == pkg.id], None


def verify_instance(pkg, inst, strategies, runtimes, hmap, job_running=False, simulations=None,
                    sim_unread=None):
    """One instance's row: what exists, quoted — plus the ONE non-destructive next step for what does
    not. Never a close/teardown command, and never a step that is wrong for the state actually read.
    `simulations` is the package's open simulations (None: not read); `sim_unread` is the cause when
    that read failed with the outcome unknown, and then no live `create` is named."""
    want = _wallet_name(pkg, inst)
    rt_name = getattr(inst, "runtime_name", None) or f"{pkg.id}-{inst.name}"
    row = {"instance": inst.name, "strategy_name": want, "runtime": None, "wallet": None,
           "status": None, "funded": None, "health": None, "ok": False, "issue": None,
           "next": None, "unreadable": None, "collision": None}
    # The one next step for every state this check cannot resolve on its own: read-only, and never a
    # close — a check that emits a teardown command is a check that can lose someone's money.
    triage = (f"python3 {Path(__file__).with_name('status.py').name} {pkg.id}   # read-only: map each "
              f"wallet to its runtime/strategy")
    # A deploy job for THIS package running right now replaces every steer that would otherwise name
    # the resume: the resume IS that job, and a second dispatch races the one already funding a wallet.
    watch = ("python3 deploy.py status   # read-only: the report of the job already running; "
             "do not re-run create while it runs")

    # Match by the name the verb DERIVES, across every live strategy — then let attribution
    # DISAMBIGUATE between same-named candidates, never SHRINK the set to nothing.
    #
    # Both halves are regressions this has already had. Gating the match behind attribution dropped a
    # live funded wallet out of the check entirely and printed "nothing is funded here" over it —
    # `strategy_skill` falls back to tradingStrategyName, which on a multi-instance package can never
    # equal the package id ("spider-swing" != "spider") — a false quoted fact, steered at `create
    # --budget`. Matching on the name ALONE then adopted another package's wallet: single-instance
    # package `spider-swing` and `spider`'s `swing` sleeve derive the same name, so a never-deployed
    # sleeve rendered OK against someone else's wallet, runtime and health.
    #
    # So: a candidate is ruled out only by an attribution that was WRITTEN and names a DIFFERENT
    # package (`strategy_skill_declared`, no name fallback — silence is not a foreign owner).
    pkg_live = [s for s in strategies if _cli.strategy_skill(s) == pkg.id]
    named = [s for s in strategies if _cli.strategy_name_match(_cli.strategy_name(s), want)]
    is_foreign = [_cli.strategy_skill_declared(s) not in (None, pkg.id) for s in named]
    foreign = [s for s, bad in zip(named, is_foreign) if bad]
    cands = [s for s, bad in zip(named, is_foreign) if not bad]
    if not cands and len(pkg.instances) == 1:
        cands = list(pkg_live)          # single instance: the package's lone live strategy is it
    if not cands and foreign:
        # The name is TAKEN by another package's wallet, and nothing here belongs to this instance.
        # Not "nothing is funded" either, and not a second wallet: the verb's name route
        # (`resolveInstanceBinding`, orchestrator.ts) partitions its name-matches BY STAMP — ours or
        # absent binds, and when every match names another package it refuses
        # `[E_WALLET_OWNED_BY_OTHER_PACKAGE]` pre-money. Every candidate that lands here carries a
        # written foreign stamp (`strategy_skill_declared`, no name fallback), so `create --budget`
        # would hit exactly that refusal. A refusal is not a next step, though, and the verb's is the
        # only thing the user would see: this row is the layer that can name what the collision IS
        # and hand them a read. (Adoption of a STAMPLESS name-match is still live behaviour on both
        # sides — it just never reaches this branch, because an absent stamp keeps the candidate.)
        # One compare still differs from the runtime's: `is_foreign` above is exact where the verb
        # case-folds, so a wallet stamped for THIS package under a differently-cased id renders here
        # as foreign. The stamps are quoted, never asserted as authorship, which is what keeps that
        # row honest — and `strategy.yaml` now refuses a mixed-case id, so it cannot be reintroduced.
        # ONE producer for the stamps: the list, its rendering and every command built from it come
        # from here, so the row cannot name a stamp its command does not pass.
        owners = sorted({str(_cli.strategy_skill_declared(s)) for s in foreign})
        many = len(owners) > 1
        stamps = ", ".join(repr(o) for o in owners)
        status_py = Path(__file__).with_name('status.py').name
        row["collision"] = {"name": want, "attributed_to": owners}
        # QUOTE the stamp; do not assert who created the wallet. All this read is a `skillName`
        # field, and anything that calls the wallet-creation tool can write any value into it —
        # skill-script guards are advisory, so a raw MCP create, or this package under an older or
        # differently-cased id, produces exactly this row. "It was created by that package" is a
        # fact the check does not have, and stated as one over the user's OWN mis-stamped wallet it
        # is a false certainty attached to a do-not-deploy warning.
        #
        # The MATCH is what is asserted, not the record's name field: this row is reached because
        # `strategy_name` answered a name that MATCHES `want` (case-folded — the backend
        # case-normalizes what it stores), and that reader takes the first WRITTEN of
        # strategyName/tradingStrategyName/name the payload carries — so "the live strategy NAMED x"
        # would state which field was read, which it does not know.
        n = len(foreign)
        row["issue"] = (f"{'a live strategy matches' if n == 1 else f'{n} live strategies match'} the "
                        f"name this instance derives ({want!r}) but "
                        f"{'carries' if n == 1 else 'carry'} the skillName "
                        f"stamp{'s' if many else ''} {stamps}, not {pkg.id!r}. "
                        f"{'That stamp is' if not many else 'Those stamps are'} what the "
                        f"record{'' if n == 1 else 's'} say{'s' if n == 1 else ''}, not proof of who "
                        f"created {'it' if n == 1 else 'them'} (any caller of the wallet-creation "
                        f"tool can write any skillName), but {'it is not' if not many else 'none is'} "
                        f"this package's, so nothing here says this instance is deployed — and the "
                        f"name it would deploy under is taken")
        # The package-filtered triage would hide the very wallet in question: `status.py <id>` filters
        # on the same stamp, so a wallet stamped otherwise is not in that answer. Ask for it by the
        # stamp it carries — ONE COMMAND PER STAMP, because `status.py` takes a single id and a
        # joined list is a line that exits 2 on the read the reader was just told to make.
        reads = "\n        ".join(
            f"python3 {status_py} {o!r}   # read-only: what carries that stamp, and whether it is "
            f"yours" for o in owners)
        # One stamp: the route is a command. Several: a template naming the argument, never one
        # stamp picked arbitrarily and never a joined list — both would be commands that answer for
        # a wallet the reader did not ask about.
        verify_step = (f"python3 {Path(__file__).name} verify "
                       f"{'<that stamp>' if many else repr(owners[0])}")
        it, them, keeps = (("them", "they are", "the wallets go on running exactly as they are")
                           if many else
                           ("it", "it is", "the wallet goes on running exactly as it is"))
        row["next"] = (f"{reads}\n"
                       f"        python3 {status_py}   # read-only: every open strategy on this "
                       f"agent, whatever it is named\n"
                       f"        Do NOT deploy {pkg.id!r} until you know whose "
                       f"{'wallets those are' if many else 'wallet that is'} — the deploy verb "
                       f"matches by NAME with no attribution filter, so it would not create a fresh "
                       f"wallet here: a single live ACTIVE match is ADOPTED and {pkg.id!r}'s runtime "
                       f"installed onto it, leaving two packages' runtimes trading one funded "
                       f"address.\n"
                       f"        If {'a stamp names' if many else f'{owners[0]!r} is'} a package you "
                       f"have, that package is where the wallet is checked and operated: "
                       f"{verify_step} (read-only).\n"
                       f"        If {them} your own under a stamp nothing owns, no tool on this path "
                       f"rewrites a strategy's skillName: {pkg.id!r} cannot adopt {it} under this "
                       f"name, and {keeps}.")
        return row
    if not cands:
        if pkg_live:
            # Wallets for this package exist but none carries this instance's name (a create-time
            # name-rejection fallback, or a renamed wallet). NOT "nothing exists": steering at
            # `create --budget` here funds a SECOND wallet beside a possibly live, funded one.
            row["issue"] = (f"{len(pkg_live)} live {pkg.id} wallet(s) exist but none is named {want!r} "
                            f"— this instance could not be matched to one")
            row["next"] = triage
        elif job_running:
            row["issue"] = (f"no live strategy named {want!r} on the backend YET — and a deploy job "
                            f"for {pkg.id} is RUNNING on this agent right now, so its wallet may be "
                            f"mid-creation")
            row["next"] = watch
        elif sim_unread:
            # The simulation lookup failed and the outcome is unknown: the package may run as a
            # simulation, and a live `create` would fund a real wallet for a user who meant that.
            row["issue"] = (f"no live strategy named {want!r} on the backend — and the simulation list "
                            f"could not be read ({sim_unread}), so whether {pkg.id} runs as a "
                            f"SIMULATION is unknown")
            row["next"] = (f"python3 {Path(__file__).with_name('status.py').name} {pkg.id} --simulation   "
                           f"# read-only: check for a simulation first (or retry verify). Name a live "
                           f"deploy only once that read answers, and only if the user asks for real "
                           f"money")
        elif simulations:
            # verify reads live strategies only. A package that runs only as a simulation must not get
            # a live `create` as its next step: that funds a real wallet for a user who meant the
            # simulation.
            mine = [s for s in simulations if _cli.strategy_name_match(_cli.strategy_name(s), want)]
            if mine:
                row["issue"] = (f"no live strategy named {want!r} on the backend — {want!r} runs as a "
                                f"SIMULATION ({len(mine)} simulated strategy(s)), which this check "
                                f"does not verify")
            else:
                row["issue"] = (f"no live strategy named {want!r} on the backend, and no simulation of "
                                f"it either — but {pkg.id} has {len(simulations)} other simulated "
                                f"strategy(s), so the user may mean the simulation")
            row["next"] = (f"python3 {Path(__file__).with_name('status.py').name} {pkg.id} --simulation   "
                           f"# read-only: the simulation. A live deploy funds a REAL wallet: name one "
                           f"only if the user asks for real money")
        else:
            row["issue"] = f"no live strategy named {want!r} on the backend — nothing is funded here"
            row["next"] = (f"python3 {Path(__file__).name} create {pkg.id} --budget <usd>   # RUNS THE "
                           f"DEPLOY VERB: creates and funds a wallet, installs the runtime and starts "
                           f"trading")
        return row
    wallets = {str(_cli.strategy_wallet(s)).lower() for s in cands if _cli.strategy_wallet(s)}
    if len(cands) > 1 or len(wallets) > 1:
        row["issue"] = (f"{len(cands)} live strategies match instance {inst.name!r} — which one is this "
                        f"instance cannot be told from here")
        row["next"] = triage
        return row

    strat = cands[0]
    wallet = _cli.strategy_wallet(strat)
    row.update({"wallet": str(wallet) if wallet else None, "status": _cli.strategy_status(strat),
                "funded": _cli.strategy_funded(strat)})
    if not wallet:
        row["issue"] = ("the live strategy record carries no readable wallet address, so its runtime "
                        "could not be matched")
        row["next"] = triage
        return row
    if not _cli.strategy_active(strat):
        # Open, but NOT trading — and not resumable from here. `PAUSED`/`CLOSING_POSITIONS` is a wallet
        # being wound down (close.py's doctrine path leaves exactly that window: positions closing,
        # runtime already gone) and the verb ADOPTS it as live, so a `runtime <id>` steer here
        # reinstalls a runtime on a strategy someone is tearing down. `CREATE_WALLET`/`FUND_WALLET`/
        # `INITIALIZE_POSITIONS` is a deploy still in flight. Neither is verified-live either: a
        # registered, healthy runtime on a closing wallet is not "live and healthy".
        row["issue"] = (f"the backend reads this strategy as {str(row['status'])!r}, not ACTIVE — it is "
                        f"not trading, so it cannot be confirmed live from here"
                        + (f" (a deploy job for {pkg.id} is RUNNING on this agent right now)"
                           if job_running else ""))
        row["next"] = watch if job_running else triage
        return row

    rt = next((r for r in runtimes if _cli.wallet_match(_cli.runtime_wallet(r), wallet)), None)
    if rt is None:
        named = next((r for r in runtimes if _cli.runtime_name(r) == rt_name), None)
        if named:
            row["issue"] = (f"runtime {rt_name!r} is registered but bound to wallet "
                            f"{str(_cli.runtime_wallet(named) or '?')} — not this strategy's "
                            f"{str(wallet)[:10]}…")
            row["next"] = triage
            return row
        if job_running:
            row["issue"] = (f"the wallet {str(wallet)[:10]}… is live ({_funded_text(row['funded'])}) "
                            f"and no runtime is registered for it YET — a deploy job for {pkg.id} is "
                            f"RUNNING on this agent right now, which may be installing it")
            row["next"] = watch
            return row
        row["issue"] = (f"the wallet {str(wallet)[:10]}… is live ({_funded_text(row['funded'])}) but NO "
                        f"runtime is registered for it — funded and not trading")
        row["next"] = (f"python3 {Path(__file__).name} runtime {pkg.id}   # RUNS THE DEPLOY VERB: it "
                       f"installs the runtime and STARTS TRADING this funded wallet")
        if row["funded"] is None:
            # The amount at stake is the first thing a reader needs before running a money command.
            row["next"] += (f"\n        Read what is actually on that wallet FIRST: python3 "
                            f"{Path(__file__).with_name('status.py').name} {pkg.id}")
        return row

    row["runtime"] = _cli.runtime_name(rt)
    listed = str(_cli.dig(rt, "status", "state") or "?")
    if not _cli.runtime_running(rt) or _cli.runtime_no_entry_scanners(rt):
        row["issue"] = f"runtime {row['runtime']!r} is registered but `senpi.listRuntimes` reads {listed!r}"
        row["next"] = triage
        return row
    entry = hmap.get(row["runtime"])
    if entry is None:
        row["unreadable"] = (f"`senpi.getHealthStatus` reported no health for running runtime "
                             f"{row['runtime']!r}")
        return row
    row["health"] = _raw_health(entry)
    verdict = _cli.health_verdict(entry)
    if row["health"] is None:
        if verdict in ("degraded", "unhealthy"):
            # No health field, but the entry says outright that it is broken. `health_verdict`
            # downgrades on positive broken evidence wherever it finds it (it only refuses to
            # PROMOTE off a run state), and declaring the row unreadable before it ran turned a
            # `{name, status: "failed"}` runtime into "COULD NOT CHECK — retry" instead of NOT
            # VERIFIED with the box's own word for it. The state is quoted as a run state, never
            # under the word "health".
            row["issue"] = (f"runtime {row['runtime']!r} published no health, and its run state reads "
                            f"{str(_cli.run_state(entry))!r} (`senpi.getHealthStatus`) — that "
                            f"is broken evidence, not a missing read")
            row["next"] = triage
            return row
        # Nothing classifiable either way — including a bare `status: "running"`, which is a run
        # state and can never promote to healthy. Unreadable, not a verdict.
        row["unreadable"] = (f"`senpi.getHealthStatus` carries no health field for runtime "
                             f"{row['runtime']!r}")
        return row
    if verdict != "healthy":
        # Quoted, never re-derived: degraded / unhealthy / the runtime's fail-closed `unknown` (no tick
        # has proven the scanner yet) are all "not confirmed live", and each is triage, not a redeploy.
        row["issue"] = (f"runtime {row['runtime']!r} is running but its health reads "
                        f"{row['health']!r} (`senpi.getHealthStatus`)")
        row["next"] = triage
        return row
    row["ok"] = True
    return row


def _warn_lines(obj):
    """Every `[W_*]` line the deploy snapshot carries, verbatim, in the order found. Walks the whole
    document so a warn added to a new field still reaches the reader — this relays, it never composes."""
    found, seen = [], set()
    stack = [obj]
    while stack:
        cur = stack.pop(0)
        if isinstance(cur, dict):
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)
        elif isinstance(cur, str) and _WARN_CODE.search(cur) and cur not in seen:
            seen.add(cur)
            found.append(cur)
    return found


def deploy_job_facts(pkg_id):
    """`(warn lines, is a job for THIS package running right now)` from the agent's LAST deploy job,
    or `ReadFailed` when the job state could not be read at all.

    Three classifications, and the read is only ever one of them:

      * a **valid snapshot** (`_job_snapshot` — `state.status` present, the shape the verb emits),
      * a **positive no-job answer** (`read_status`'s `no_job` — the gateway's own `[NOT_FOUND]`),
      * anything else: the read did not happen. `ReadFailed` — never "no job". That includes a
        runtime without the `senpi.deploy.status` method: it cannot prove there is no job.

    That last one is fail-closed on purpose. Every money steer this check emits is conditioned on the
    `running` bit, so a status read that simply did not answer must not let verify name
    `create`/`runtime` while a job may be funding the wallet at that moment.

    A package deployed before the verb legitimately has no job, so a no-job answer stays silent.
    There is one job record per agent and it is not package-addressed, so another package's job is
    skipped entirely: relaying polar's shortfall under a `verify spider` prompt is an invitation to
    bind the wrong package's numbers, and polar's running job says nothing about what spider's next
    step should be. A snapshot that names NO package cannot be sorted that way — so it is only safe
    while nothing is running; a RUNNING job whose package cannot be read leaves this check's whole
    question open, and says so."""
    raw, tail, no_job = read_status(None)
    snap = _job_snapshot(raw)
    if snap is None:
        # Only the gateway's own `[NOT_FOUND]` refusal is a positive no-job (see `read_status`).
        if no_job:
            return [], False
        # Only for the human/ReadFailed text — never fed back to the classifier above.
        why = tail or (f"the answer carried no deploy-job state: {json.dumps(raw)[:200]}"
                       if raw is not None else "")
        raise ReadFailed(f"`senpi.deploy.status` could not be read, so whether a deploy job "
                         f"is running right now is unknown — and every next step here depends on it: "
                         f"{why or 'no snapshot and no error text came back'}",
                         rc=getattr(tail, "rc", None))
    running = ((snap.get("state") or {}).get("status") == "running")
    job_pkg = str(((snap.get("meta") or {}).get("packageId") or ""))
    if not job_pkg:
        if running:
            raise ReadFailed(f"a deploy job is RUNNING on this agent but its snapshot names no "
                             f"package, so whether it is {pkg_id}'s job cannot be told from here — "
                             f"and every next step here depends on that: python3 {Path(__file__).name} status (and do not "
                             f"re-run create while it runs)")
        return [], False
    if job_pkg != str(pkg_id):
        return [], False
    return _warn_lines(snap), running


def cmd_verify(pkg, a):
    """Is `<id>` live? A READ-ONLY composite — it starts no deploy, moves no money, and installs
    nothing. Exit: 0 verified · 3 not verified · 1 could not check · `_cli.EXIT_OOM` a read was
    SIGKILLed (out of memory)."""
    if not pkg.instances:
        return _verify_unreadable(pkg.id, [f"{pkg.id} declares no instances, so there is nothing to "
                                           f"check against"], a.json)
    try:
        strategies, runtimes, hmap = verify_reads(pkg)
        # Read the job BEFORE the rows: whether a deploy is running right now decides which next step
        # each row is allowed to name — so an unreadable job read is could-not-check like any other.
        warns, job_running = deploy_job_facts(pkg.id)
    except ReadFailed as e:
        return _verify_unreadable(pkg.id, [str(e)], a.json, killed_rc=e.rc)
    # Only a package with no live wallet and no running job can reach the live `create` step, so
    # only then is the simulation list worth one more read.
    sims, sim_unread = None, None
    if not job_running and not any(_cli.strategy_skill(s) == pkg.id for s in strategies):
        sims, sim_unread = package_simulations(pkg)
    rows = [verify_instance(pkg, inst, strategies, runtimes, hmap, job_running, sims, sim_unread)
            for inst in pkg.instances]
    unreadable = [r["unreadable"] for r in rows if r["unreadable"]]
    if unreadable:
        return _verify_unreadable(pkg.id, unreadable, a.json, job_running=job_running)
    verdict = "verified" if (rows and all(r["ok"] for r in rows)) else "not-verified"
    if a.json:
        # `next` is null here on purpose: a rendered verdict's next steps are per-instance (each
        # row's own `next`), so there is no package-level one to state. The key exists on all three
        # verdicts so a caller can read it unconditionally — see `_verify_unreadable`.
        print(json.dumps({"verdict": verdict, "id": pkg.id, "instances": rows,
                          "warnings": warns, "deploy_job_running": job_running,
                          "unreadable": [], "next": None}, indent=2))
        return VERIFY_OK if verdict == "verified" else VERIFY_NOT
    if verdict == "verified":
        print(f"✓ {pkg.id}: VERIFIED — {len(rows)} instance(s) live and healthy. Read-only check: "
              f"nothing was deployed, funded or installed.")
        for r in rows:
            print(f"    - {r['instance']}: {r['runtime']} {r['health']}  {str(r['wallet'])[:10]}…  "
                  f"funded {r['funded'] or 'UNKNOWN'}  [{r['status']}]")
    else:
        bad = [r for r in rows if not r["ok"]]
        print(f"✗ {pkg.id}: NOT VERIFIED — {len(bad)} of {len(rows)} instance(s) are not confirmed "
              f"live. This check read only; nothing was changed.", file=sys.stderr)
        for r in rows:
            if r["ok"]:
                print(f"    - {r['instance']}: OK — {r['runtime']} {r['health']}, funded "
                      f"{r['funded'] or 'UNKNOWN'}", file=sys.stderr)
                continue
            print(f"    - {r['instance']}: {r['issue']}\n        Next: {r['next']}", file=sys.stderr)
    if job_running:
        # A fact about the box, not a verdict: what this check read is a snapshot of a package that is
        # being changed as it reads.
        print(f"note: a deploy job for {pkg.id} is RUNNING on this agent right now, so what is above is "
              f"a mid-flight picture. Its own report: python3 {Path(__file__).name} status (do not re-run "
              f"create while it runs)", file=sys.stderr)
    for w in warns:
        # The last deploy job's own words about THIS package — relayed, never restated.
        print(f"warn (from the last deploy job): {w}", file=sys.stderr)
    return VERIFY_OK if verdict == "verified" else VERIFY_NOT


def _verify_unreadable(pkg_id, reasons, as_json, tail=None, job_running=None, killed_rc=None):
    """A read failed, so there IS no verdict. Say only that — a "couldn't check" that renders as
    verified is a lie, and one that renders as not-verified steers at the money path over a package
    that may be perfectly live. Takes the ID, not the package: the package itself is one of the
    things that may not have been readable, and `tail` is how that case names its own next step
    (retrying a package that is not on disk answers nothing).

    `job_running` keeps all three verdict shapes ONE schema: `None` when the job state was never
    read (most could-not-check paths fail before it), the read value when it was. A key that exists
    only on exit 0/3 makes a caller's `payload["deploy_job_running"]` a KeyError exactly on the
    answer that says "unknown".

    `tail` rides the JSON document as `next` for the same reason. The taught exit-1 doctrine is
    "re-read", and these two paths are the ONE could-not-check subclass where re-reading can never
    succeed — a package that does not parse, a package that is not here. Printed only on the human
    path, that steer was silently dropped for `--json` callers, who then loop re-running the check
    against a file that will never parse. It goes in the document rather than beside it: stdout
    carries the snapshot and nothing else (93ade5c7). ONE producer for that step, so the two callers
    cannot render different next steps for the same failed read.

    `killed_rc`, a SIGKILLed read: "Retry" is the loop the kill steer forbids, so the step is the
    out-of-memory stop and when to try again, in `next` too."""
    oom = tail is None and _cli.is_sigkill(killed_rc)
    if oom:
        tail = "  " + _cli.oom_stop(f"Nothing was changed, and nothing about {pkg_id} was verified "
                                    f"(this says nothing about whether it is live).",
                                    f"{pkg_id} could not be checked because the box is out of memory")
    step = tail or (f"  Nothing was changed. Retry, or triage read-only: python3 "
                    f"{Path(__file__).with_name('status.py').name} {pkg_id}")
    code = _cli.EXIT_OOM if oom else VERIFY_UNREADABLE
    if oom:   # each reason says the fact; the stop is said once, in `next`
        reasons = [_cli.cause_fact(r) for r in reasons]
    if as_json:
        print(json.dumps({"verdict": "could-not-check", "id": pkg_id, "instances": [],
                          "warnings": [], "deploy_job_running": job_running,
                          "unreadable": reasons, "next": step.strip(),
                          **(_cli.oom_fields(killed_rc) if oom else {})}, indent=2))
        return code
    print(f"? {pkg_id}: COULD NOT CHECK — a read this check needs failed, so NOTHING about {pkg_id} "
          f"is verified here (this says nothing about whether it is live):", file=sys.stderr)
    for r in reasons:
        print(f"    - {r}", file=sys.stderr)
    print(step, file=sys.stderr)
    return code


# ---------- update: an edit applied IN PLACE ----------

UPDATE_TIMEOUT = 180   # an --apply reloads scanner code and re-registers; a plan is seconds


def update_target(pkg, runtime_id=None, address=None):
    """Which instance dir `senpi update` is pointed at, and the selector it is handed. Returns
    `(instance, selector_args, refusal_text)` — exactly one of instance / refusal_text is set.

    `--id` names the runtime (`<id>-<instance>`), and a multi-instance package MUST name one: each
    arm is its own runtime, and pointing the verb at the wrong arm's dir re-tunes the wrong sleeve.
    A one-instance package implies it. The selector is ALWAYS sent (the verb needs one whenever
    several runtimes are installed on the box — which has nothing to do with how many this package
    has); `--address` passes through only where it cannot be ambiguous."""
    insts = list(pkg.instances)
    ids = ", ".join(str(i.runtime_name) for i in insts) or "(none)"
    if runtime_id:
        # A simulation runs the same instance dir under `<id>-<inst>-simulation` (what `status.py
        # --simulation` prints for a drifted one); the id is kept exactly as given so the verb is
        # pointed at the simulation's runtime, not the live one.
        live = next((i for i in insts if i.runtime_name == runtime_id), None)
        simulation = next((i for i in insts
                           if _cli.runtime_id_for(pkg.id, i.name, True) == runtime_id), None)
        if live and simulation:
            # Instances `main` and `main-simulation` both answer to `<id>-main-simulation`. The box
            # holds one runtime by that id, and its wallet says which world, so which instance, it is.
            why = []
            rt = next((r for r in _cli.list_runtimes_or_none(why=why) or []
                       if _cli.runtime_name(r) == runtime_id), None)
            both = f"{runtime_id!r} is the live runtime of {live.name!r} and the simulation of {simulation.name!r}"
            if _cli.sigkilled(why):
                return None, [], _cli.Cause(
                    f"✗ {pkg.id}: {both}, and the runtime list read that tells which was killed. "
                    + _cli.oom_stop("Nothing was changed: no update was sent.", "the box is out of memory"),
                    why[0].rc)
            if rt is None:
                return None, [], (f"✗ {pkg.id}: {both}, and no runtime by that id could be read on this "
                                  f"box to tell which. Nothing was changed.")
            if not _cli.runtime_wallet(rt):
                return None, [], (f"✗ {pkg.id}: {both}, and that runtime has no wallet on record, which "
                                  f"is the only thing that tells which. Nothing was changed.")
            live = None if _cli.runtime_world_is(rt, True) else live
        inst = live or simulation
        if inst is None:
            return None, [], (f"✗ {pkg.id}: no instance of this package runs as {runtime_id!r} — its "
                              f"runtime ids are: {ids}. Nothing was changed.")
        return inst, ["--id", runtime_id], None
    if len(insts) == 1:
        inst = insts[0]
        return inst, (["--address", address] if address else ["--id", str(inst.runtime_name)]), None
    return None, [], (f"✗ {pkg.id}: {len(insts)} instances — name the one to update with --id "
                      f"(one of: {ids}). Each arm is its own runtime; nothing was changed.")


def cmd_update(a):
    """Apply an edit to a LIVE strategy IN PLACE — `senpi update` — plan by default,
    `--apply` commits. Around the verb, three things: the same structural preflight `create` runs
    (a package the deployer would refuse is refused here, before the verb is called); the instance
    dir resolved from `--id`; and a clear stop when the box's runtime has no `update` verb yet.

    What it will never do: delete a runtime, create one, fund a wallet, or close anything. There is
    no path from this command to a fresh wallet — an edit that `update` refuses (a changed
    `strategy.wallet`, a renamed/moved external scanner, a changed `action_type`) is a close-and-
    redeploy CONVERSATION with the user, not a fallback this wrapper takes on its own.

    Exit codes are the verb's: 0 planned/applied · 1 FAILED DURING APPLY (the runtime may not be
    where you left it — read the message) · 2 refused, nothing changed (also this wrapper's own
    refusals) · 3 bad invocation. A box with no `update` verb exits 1 with the edit left on disk."""
    try:
        pkg = local_pkg(a.package)
    except _pkg.BadPackage as e:
        print(f"✗ {a.package}: could not be read as a package — {e}. Nothing was changed.",
              file=sys.stderr)
        return EXIT_CODES["refused"]
    if pkg is None:
        print(f"✗ {a.package!r} is not a package on disk here — `update` applies an EDITED package, "
              f"so it never fetches one; pass the directory you edited. Nothing was changed.",
              file=sys.stderr)
        return EXIT_CODES["refused"]
    refusal = outside_durable_root(pkg, "update")
    if refusal:
        print(refusal, file=sys.stderr)
        return EXIT_CODES["refused"]
    gate = full_validate(pkg)
    if gate:
        print(f"✗ {pkg.id}: {len(gate)} issue(s) to fix before it can be applied — the verb was not "
              f"called, nothing was changed:", file=sys.stderr)
        for e in gate:
            print(f"    - {e}", file=sys.stderr)
        return EXIT_CODES["refused"]
    inst, selector, refusal = update_target(pkg, getattr(a, "runtime_id", None),
                                            getattr(a, "address", None))
    if refusal:
        if _cli.sigkilled(refusal):
            return _cli.emit_oom(refusal, a.json, {"id": pkg.id}, refusal.rc)
        print(refusal, file=sys.stderr)
        return EXIT_CODES["refused"]
    target = inst.runtime_path.parent
    # The follow-up read matches the selector actually sent: `--id` naming a runtime other than the
    # instance's live one, or `--address` with a simulation wallet, targets the simulation, so every
    # follow-up read must name the simulation, or it reads the live world. The world is `--paper` on
    # a tree that predates the simulation rename and `--simulation` after it; `_cli` says which.
    renamed = hasattr(_cli, "is_simulation_address")
    is_simulation_wallet = _cli.is_simulation_address if renamed else _cli.is_paper_address
    flag, value = selector[0], selector[1]
    simulated = ((flag == "--id" and value != inst.runtime_name)
                 or (flag == "--address" and is_simulation_wallet(value)))
    read = f"python3 {_cli.STATUS_PY} {pkg.id}" + ((" --simulation" if renamed else " --paper") if simulated else "")
    if a.apply and not (target / PROOF_FILE).is_file():
        # The verb refuses this too (`E_UPDATE_PROOF_REQUIRED`); saying it here saves the round-trip
        # and names the exact command. A STALE proof is the verb's call, not ours — it knows the bytes.
        print(f"✗ {pkg.id}: no proof in {target} — `--apply` needs a PASS from\n"
              f"    senpi validate {target}\n"
              f"  first (it records the proof `update --apply` requires). The verb was not called; "
              f"nothing was changed.", file=sys.stderr)
        return EXIT_CODES["refused"]
    argv = _cli.runtime_verb_argv(["update", str(target)] + list(selector))
    if a.apply:
        argv.append("--apply")
    if getattr(a, "code_only", False):
        argv.append("--code-only")
    if a.json:
        argv.append("--json")
    rc, out, err = _cli.run_runtime_cli(argv[1:], timeout=UPDATE_TIMEOUT)
    tail = _cli.error_tail(err, out)
    if rc != 0 and _cli_rejected_the_command(tail, ours=argv):
        # A parser answered, not the verb: this runtime build predates `senpi update`. The edit is
        # on disk, unapplied — and the ONE thing not to do about that is close and redeploy.
        print(tail, file=sys.stderr)
        print(f"✗ {pkg.id}: this runtime has no `senpi update` verb yet, so the edit in {target} is "
              f"on disk and NOT applied — nothing was changed. Do NOT close and redeploy to apply it "
              f"(that market-exits every open position and drops their stops): tell the user the "
              f"runtime plugin needs the release that carries `senpi update`, and leave the running "
              f"strategy as it is.", file=sys.stderr)
        return EXIT_INTERNAL
    if out:
        sys.stdout.write(out if out.endswith("\n") else out + "\n")
    if err and err.strip():
        sys.stderr.write(err if err.endswith("\n") else err + "\n")
    if rc == 0 and not a.json:
        if a.apply:
            print(f"applied. Re-read what is running now: {read}   — and remember `dsl_preset` is forward-only: positions already open "
                  f"keep the ladder they were opened under (the plan named them).", file=sys.stderr)
        else:
            print(f"PLAN only — nothing changed. Read it to the user, then commit with:\n"
                  f"    python3 {Path(__file__).name} update {a.package} {' '.join(selector)} --apply",
                  file=sys.stderr)
    if rc in (0, 1, 2, 3):
        return rc
    if rc < -1:  # killed, by any signal: stderr above carries the bare fact, the next step is said here
        head = f"✗ {pkg.id}: `senpi update` was killed before it answered (rc {rc})."
        if _cli.is_sigkill(rc):
            if a.apply:
                stop = _cli.oom_stop("The outcome is unknown: the edit may have been applied before the "
                                     "kill.", "the update's outcome is unknown")
                then = f" Then read what is running before anything else: {read}."
            else:
                stop = _cli.oom_stop("This was a plan (no --apply), so nothing was changed, and no plan "
                                     "came back.", "the plan could not be computed yet")
                then = " Then re-run this same plan."
            return _cli.emit_oom(f"{head} {stop}{then}", a.json, {"id": pkg.id})
        if a.apply:
            nxt = (f"The outcome is unknown: the edit may have been applied before the kill. Read what is "
                   f"running now before telling the user: {read}. Do NOT re-run --apply until that read "
                   f"shows whether it landed.")
        else:
            nxt = ("This was a plan (no --apply), so nothing was changed, and no plan came back. Re-run "
                   "this same plan: a plan changes nothing.")
        print(f"{head} {nxt}", file=sys.stderr)
        return EXIT_INTERNAL
    # `status.py`, not `openclaw senpi runtime list`: that verb loads the same plugin tree and, on a
    # box whose memory killed this one, is killed too.
    print(f"✗ {pkg.id}: `senpi update` did not answer (rc {rc}) — {tail or 'no output'}. Read the "
          f"runtime before retrying: {read}",
          file=sys.stderr)
    return EXIT_INTERNAL


# ---------- cli ----------

def _ownership_flags(p):
    p.add_argument("--owner", default=None, metavar="USERNAME",
                   help="Override whose name the fork carries. Default: the user's Senpi username, read from user_get_me — "
                        "`ignas-phalanx`, spoken as \"Ignas's Phalanx\". Never their user ID.")
    p.add_argument("--name", default=None, metavar="WORDS",
                   help="A name of the user's own instead (\"Shield Wall\" → id shield-wall). Wins over --owner.")


def _fork_of_flag(p):
    p.add_argument("--fork-of", dest="fork_of", default=None, metavar="STRATEGY_ID",
                   help="The strategy this copy starts from (the hand-off's `Source strategy id`), recorded as the "
                        "copy's forked_from.parent. Needs --name.")


def _explicit_dir(package):
    """True when the package argument is a directory holding strategy.yaml: the author's own package."""
    return (Path(package) / "strategy.yaml").is_file()


def _username():
    """The user's Senpi username (`user_get_me` → data.user.userName), or None when it cannot be read — no
    token, a failed call, or no username on the account. The caller then asks the user; it never falls back
    to the id, because an id is not a name."""
    mcp = MCPClient()
    if not mcp.token:
        return None
    try:
        doc = mcp.mcp_call("user_get_me")
    except Exception:  # noqa: BLE001 — unreadable means ask, never guess
        return None
    user = _cli.dig(_cli.dig(doc, "data") or {}, "user") or {}
    return str(_cli.dig(user, "userName") or "").strip() or None


def _in_durable_root(path):
    """True when `path` is under the durable strategies root, or the host has none to hold it to."""
    root = _pkg.strategies_root()
    if not root.is_absolute():
        return True
    root, here = root.resolve(), Path(path).resolve()
    return here == root or root in here.parents


def outside_durable_root(pkg, cmd, simulation=False, from_simulation=None):
    """The refusal for a package that lives outside the durable strategies root, or None.

    A runtime keeps reading its scanners from the directory it was installed (or updated) from, and
    the box keeps only its volume across a restart. A package deployed from a `git clone` in /tmp
    trades until the next restart, then loses every scanner while the wallet stays funded. A host
    with no durable root (a dev checkout) has nothing to hold the package to."""
    if _in_durable_root(pkg.dir):
        return None
    root, here = _pkg.strategies_root().resolve(), Path(pkg.dir).resolve()
    dest = root / (pkg.id or here.name)
    return (f"✗ {pkg.id}: {here} is outside the durable strategies root {root}. A runtime keeps "
            f"reading its scanners from the directory it was deployed from, and the box wipes "
            f"everything outside its volume on restart — the strategy would keep its wallet and lose "
            f"every scanner. Copy the package in and use the copy:\n"
            f"    cp -r {here} {dest}\n"
            f"    python3 {Path(__file__).name} {cmd} {dest}{' --simulation' if simulation else ''}"
            f"{_lineage_flags(from_simulation)} ...\n"
            f"  (A catalog strategy can also go by its bare id, which fetches into {root}.) "
            f"Nothing was created, funded, installed or changed.")


def _forks_as_template(pkg, ref):
    """`create <ref>` forks `pkg` under the user's name: a catalog template named by bare id."""
    # a catalog template carries a `catalog.tier`; a fork carries `forked_from`; an authored package may
    # carry either but deploys by DIRECTORY — the refusal names that path
    return (not _explicit_dir(ref) and bool((getattr(pkg, "catalog", None) or {}).get("tier"))
            and not (getattr(pkg, "manifest", None) or {}).get("forked_from"))


def _fork_names(pkg, a):
    """`(owner, name)` a `create`/`runtime` forks `pkg` under, or None when it deploys `pkg` itself: their
    Senpi username unless --owner/--name says otherwise. When the username cannot be read, a bare template
    id is refused and the agent asks what to call it; an explicit directory is the author's own package and
    is never second-guessed."""
    owner, name = getattr(a, "owner", None), getattr(a, "name", None)
    if owner or name:
        return owner, name
    if not (a.cmd == "create" and _forks_as_template(pkg, a.package)):
        return None
    owner = _username()
    if not owner:
        print(f"✗ {pkg.id}: a template deploys under the user's name, never as the bare template, and their Senpi "
              f"username could not be read. Ask what to call it, then re-run with\n"
              f"    python3 {Path(__file__).name} create {a.package} --name \"<their words>\" --budget <usd>{_rerun_sfx(a)}\n"
              f"  A user ID is never a name. Nothing was created, funded or installed.", file=sys.stderr)
        sys.exit(EXIT_CODES["refused"])
    return owner, None


def _fork_for_deploy(pkg, a, log):
    """`create`/`runtime` of a template: fork it under the user's name (`_fork_names`) and deploy THE FORK."""
    names = _fork_names(pkg, a)
    if names is None:
        return pkg
    owner, name = names
    try:
        dest, info = _fork.fork(pkg, _pkg.strategies_root(), owner=owner, name=name,
                                fork_of=getattr(a, "fork_of", None), authored=_explicit_dir(a.package), log=log,
                                simulation=getattr(a, "simulation", False))
    except _fork.ForkError as e:
        print(f"✗ {pkg.id}: {e}. Nothing was created, funded or installed.", file=sys.stderr)
        sys.exit(EXIT_CODES["refused"])
    log(f"  deploying the fork: {info['id']} — \"{info['display']}\" (from {info['forked_from']['id']} "
        f"{info['forked_from']['version']}); use the id {info['id']} for status, verify and close")
    forked = _pkg.load(dest)
    if a.cmd == "create" and not getattr(a, "dry_run", False):
        # A fresh fork carries no proof and the verb refuses an unproven package: record it now — the same
        # `senpi validate --stage live` the agent would otherwise be sent to run by hand.
        unproven = [d for _n, st, d in proof_state(forked) if st == "no_proof"]
        if unproven:
            ok, text, cut_short, killed_rc = revalidate(unproven, log, measure=getattr(a, "simulation", False))
            if not ok and killed_rc is not None:
                print(text, file=sys.stderr)
                sys.exit(_validate_killed_exit(killed_rc, a, f"✗ {info['id']}: ",
                                               f"The deploy was not started. The fork is on disk at "
                                               f"{dest}. Nothing was created, funded or installed."))
            if not ok and cut_short:
                print(text, file=sys.stderr)
                print(f"✗ {info['id']}: this command's budget ran out before `senpi validate` finished on "
                      f"the fork {_budget_note()}, so no proof was recorded and the deploy was not started. That is "
                      f"this command's clock, not a validate verdict. The fork is on disk at {dest}; re-run this "
                      f"command with a larger --max-wait (or none). Nothing was created, funded or installed.",
                      file=sys.stderr)
                sys.exit(EXIT_CODES["refused"])
            if not ok:
                print(text, file=sys.stderr)
                print(f"✗ {info['id']}: `senpi validate` did not PASS on the fork, so no proof was recorded and "
                      f"the deploy was not started. The fork is on disk at {dest}; fix what validate reported, then re-run "
                      f"this command. Nothing was created, funded or installed.", file=sys.stderr)
                sys.exit(EXIT_CODES["refused"])
    return forked


def cmd_fork(pkg, a, log):
    owner = a.owner or (None if a.name else _username())
    try:
        dest, info = _fork.fork(pkg, _pkg.strategies_root(), owner=owner, name=a.name, fork_of=a.fork_of,
                                authored=_explicit_dir(a.package), log=log)
    except _fork.ForkError as e:
        print(f"✗ {pkg.id}: {e}. Nothing was written.", file=sys.stderr)
        return EXIT_CODES["refused"]
    gate = full_validate(_pkg.load(dest))
    if a.json:
        print(json.dumps({**info, "errors": gate}))
        return 0 if not gate else EXIT_CODES["refused"]
    print(f"{'reusing' if info['reused'] else 'forked'} {pkg.id} → {dest}")
    print(f"  id {info['id']} · \"{info['display']}\" · runtimes {', '.join(info['runtimes'])} · from {pkg.id} {pkg.version}")
    if gate:
        print(f"✗ {info['id']}: {len(gate)} issue(s):", file=sys.stderr)
        for e in gate:
            print(f"    - {e}", file=sys.stderr)
        return EXIT_CODES["refused"]
    print(f"  move levers on it with the normal edit path, then:\n"
          f"    python3 {Path(__file__).name} create {dest} --budget <usd>   # proves it (senpi validate) and deploys it")
    return 0


# `batch-wait`: read a started batch until no row is still starting. Phases are the runtime's
# (`VariantPhase`, src/deploy/batch/batch.ts); a row whose status is not `started` was refused at
# admission and has no phase.
# Short enough that START plus this wait ends well inside the exec limit an agent sets (one set 120 s or
# less); a batch still starting is exit 6, read on with `batch-wait`.
BATCH_WAIT_BUDGET, BATCH_WAIT_EVERY = 45, 3
BATCH_STARTING = ("queued", "validating", "deploying")
BATCH_NOT_STARTED = EXIT_CODES["failed"]


JOB_RECORD_LOST = "running (job record lost)"


def _row_interrupted(row):
    return "interrupted" in (row.get("status"), row.get("phase"))


def _is_open(o):
    return _cli.strategy_open(o) and str(_cli.strategy_status(o) or "").upper() != "STOPPED"


def _row_runs(row, number, batch_id, open_rows):
    """Whether this batch row's simulation is open: the list row with the row's simulation id, else the one
    whose variant name (`skillName`) ends `-<tag>-<row number>`: the runtime names variants
    `<strategy prefix>-<batchId[6:12]>-<row number>` (the prefix can be cut short). Closed, failed and
    stopped simulations do not count."""
    sid = row.get("simulationId")
    if isinstance(sid, str) and sid:
        return any(_cli.strategy_id_of(o) == sid and _is_open(o) for o in open_rows)
    if not (isinstance(batch_id, str) and len(batch_id) >= 12):
        return False
    suffix = f"-{batch_id[6:12]}-{number}".lower()
    return any(_is_open(o) and str(_cli.strategy_skill_declared(o) or "").lower().endswith(suffix)
               for o in open_rows)


def _recheck_interrupted(rows, batch_id=None):
    """`interrupted` rows read against the user's open simulations, once for the whole batch: the runtime can
    prune a job record of a simulation that deployed and runs. A row found running is marked
    `jobRecordLost` (and counts as running); the rest, and every row when the read fails, stay as reported."""
    interrupted = [r for r in rows if _row_interrupted(r)]
    if not interrupted:
        return rows
    open_rows = _open_simulations()
    if open_rows is None:
        print("note: the user's open simulations could not be read, so whether the interrupted rows run was not "
              "checked; they stay interrupted as reported.", file=sys.stderr)
        return rows
    return [{**r, "jobRecordLost": True} if _row_interrupted(r) and _row_runs(r, n, batch_id, open_rows) else r
            for n, r in enumerate(rows, start=1)]


def _batch_row_state(row):
    if row.get("jobRecordLost"):
        return "started"
    if row.get("status") != "started":
        return "not_started"
    phase = row.get("phase")
    if phase == "live":
        return "started"
    return "starting" if phase in BATCH_STARTING or phase is None else "not_started"


def cmd_batch_wait(a):
    """Read-only: polls `senpi.simulations.batchStatus` and starts nothing. Exit 0 every row runs ·
    `BATCH_NOT_STARTED` a row was refused, failed or interrupted · `EXIT_PENDING` a row was still
    starting when the budget ran out · 1 the batch could not be read · 9 the out-of-memory stop."""
    begin_command_budget(a.budget)
    answer, failure = None, None
    while True:
        r = _gw("senpi.simulations.batchStatus", {"requestId": a.request_id}, _cli.READ_RPC_MS, _cli.READ_WALL_S)
        if r["kind"] == "budget_spent":
            break
        if _cli.is_sigkill(r["rc"]):
            return _cli.emit_oom("  " + _cli.oom_stop(
                "Nothing was started or changed by this read; the batch runs on without it.",
                "the box is out of memory, so the batch could not be read"), a.json, {"requestId": a.request_id})
        if r["kind"] == "ok" and isinstance(r["payload"], dict) and isinstance(r["payload"].get("rows"), list):
            answer = r["payload"]
            if not any(_batch_row_state(row) == "starting" for row in answer["rows"]):
                break
        elif r["kind"] in ("refused", "unknown_method", "cli_parse"):
            failure = r["message"] or r["kind"]
            break
        else:
            failure = r["message"] or r["kind"]
        if _budget_spent():
            break
        _sleep(BATCH_WAIT_EVERY)
    if answer is None:
        print(f"Could not read batch {a.request_id}: {failure or 'no answer'} {_budget_note()}. Nothing was "
              f"started or changed by this command.", file=sys.stderr)
        return EXIT_INTERNAL
    answer["rows"] = _recheck_interrupted(answer["rows"], answer.get("batchId"))
    _remember_simulation_ids(a.request_id, answer["rows"], answer.get("batchId"))
    states = [_batch_row_state(row) for row in answer["rows"]]
    outcome, code = (("not_started", BATCH_NOT_STARTED) if "not_started" in states else
                     ("still_starting", EXIT_PENDING) if "starting" in states else ("started", 0))
    if a.json:
        print(json.dumps({"requestId": a.request_id, "outcome": outcome, "rows": answer["rows"]}, indent=2))
        return _stop_what_it_replaces(a.request_id, quiet=True) if code == 0 else code
    rows = answer["rows"]
    no_room = [row for row in rows if row.get("status") in BOX_REFUSALS]
    if no_room:
        box = answer.get("box") if isinstance(answer.get("box"), dict) else {}
        words = _box_refusal_words(no_room[0]["status"], len(no_room), states.count("started") or None,
                                   box.get("beforeGb"), no_room[0].get("detail")).replace(" Nothing was started.", " Those did not start.")
        rows = [{**row, "status": "did not start", "detail": "no room on the box (below)"} if row in no_room
                else row for row in rows]
    if len(rows) > PLAN_COMPACT_OVER:
        # The report the agent relays as given: counts, then only the rows that are not running. Each
        # running row's simulation id is in `--json`.
        print(f"{states.count('started')} of {len(rows)} running, {states.count('not_started')} did not start, "
              f"{states.count('starting')} still starting.")
    for row, state in zip(rows, states):
        if len(rows) > PLAN_COMPACT_OVER and state == "started":
            continue
        # A started row's runtime phase `live` prints as `running`: "live" means real money.
        where = (JOB_RECORD_LOST if row.get("jobRecordLost") else
                 row.get("status") if row.get("status") != "started" else
                 "running" if row.get("phase") == "live" else row.get("phase"))
        sim = f" ({row['simulationId']})" if row.get("simulationId") else ""
        detail = row.get("detail") if row.get("detail") != where else ""   # a detail repeating the state word is dropped
        print(f"  {row.get('label')}: {where}{sim} — {detail or ''}".rstrip(" —"))
    if no_room:
        print(words)
        print(BOX_REFUSAL_NEXT, file=sys.stderr)
    print({"started": "Every simulation in the batch is running.",
           "not_started": "At least one did not start: report its detail above.",
           "still_starting": f"Still starting when this command stopped waiting {_budget_note()}: run "
                             f"`deploy.py batch-wait {a.request_id}` to keep waiting; never start it again."}[outcome])
    return _stop_what_it_replaces(a.request_id) if code == 0 else code


def _started_records():
    """`[(path, record)]` of every batch start this box recorded."""
    try:
        paths = list(_batch_records_dir().glob(f"{BATCH_RECORD_PREFIX}*.json"))
    except OSError:
        return []
    out = []
    for path in paths:
        try:
            rec = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(rec, dict) and isinstance(rec.get("batches"), dict):
            out.append((path, rec))
    return out


def _stopped_replaced_ids():
    return {s["rep"]["id"] for _p, rec in _started_records() for s in rec.get("stops") or []
            if isinstance(s, dict) and s.get("stopped") and isinstance(s.get("rep"), dict)}


def _stop_what_it_replaces(request_id, quiet=False):
    """Stops each simulation a plan replaced once every batch it waits for (`requests`) has been read running,
    this one now included, and returns 0, or the code of a stop that failed. A start that timed out leaves
    the stop to this read: on dev the replaced simulation ran on for 8 minutes beside its replacement."""
    code = 0
    for path, rec in _started_records():
        if request_id not in rec["batches"]:
            continue
        running = sorted(set(rec.get("running") or []) | {request_id})
        rec["running"] = running
        for stop in rec.get("stops") or []:
            if (not isinstance(stop, dict) or stop.get("stopped") or not isinstance(stop.get("rep"), dict)
                    or not set(stop.get("requests") or [request_id]) <= set(running)):
                continue
            stopped = _stop_replaced_once_running(stop["rep"], 0, "", quiet)
            stop["stopped"] = stopped == 0
            code = code or stopped
        with contextlib.suppress(OSError):
            path.write_text(json.dumps(rec))
    return code


# How a test plan closes. A user who asked for simulations has chosen them, and asked to choose again they
# read it as not being listened to: the plan asks only to start. --or-live is the agent saying the test is
# its own proposal and the user has said neither simulate nor live; only then does the plan offer live too.
PLAN_START = "Start them?"
PLAN_QUESTION = "Simulate these first, or take it live as it is now?"
# Every plan says what live costs beside what the test costs: a user shown only credits an hour has to guess
# whether live uses them too.
PLAN_LIVE_COST = "Cost: $0.00 to run live. A live strategy uses no credits."
# Only a plan of the user's own package: it asks them to start code they have not been shown.
PLAN_CODE_OFFER = "To read the code first, ask to see it: you get every file."
# Only a plan of the user's own package: the FILES card of the package being quoted (the app shows its files;
# it asks nothing, the plan's question and any approval card do). It names the base package dir as the
# workspace sees it, so the agent never writes one of its own.
PLAN_PACKAGE_FENCE = "senpi_package"


def _switch_on(raw):
    """An off-by-default env switch: only 1/true/on/yes turns it on; unset, empty or anything else is off."""
    return (raw or "").strip().lower() in ("1", "true", "on", "yes")


# The one switch for printing that files card at quote time, off by default: the approval card lists the
# quoted package's files and opens them in the app's files panel. SENPI_PACKAGE_BLOCK_AT_QUOTE=1 prints the
# block again (a client without the approval card).
PLAN_PACKAGE_BLOCK_AT_QUOTE = _switch_on(os.environ.get("SENPI_PACKAGE_BLOCK_AT_QUOTE"))
# The runtime's own rule for a package dir name: no leading dot or space, at most 128 characters.
_PLAN_PACKAGE_DIR = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9 _.-]{0,127}\Z")
PLAN_BUDGET_USD = 1000.0
# Matches the runtime's per-batch limit (senpi-trading-runtime MAX_BATCH_SIMULATIONS): one quote and
# one yes start up to 20 simulations; the user's credits and the box's room decide how many start.
PLAN_MAX_SIMULATIONS = 20
PLAN_MAX_VARIATIONS = PLAN_MAX_SIMULATIONS - 1
_VARIANT_LABEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,39}\Z")


class PlanInputError(ValueError):
    pass


def plan_label(raw):
    """A label as the plan uses it: '%' becomes 'pct', '+' 'plus', and any other run of characters a label
    can't hold becomes one '-' (`stop 4%` -> `stop-4pct`), so a natural label is used rather than refused.
    The quote shows the converted label, and the start uses the same one."""
    s = raw.replace("%", "pct").replace("+", "plus")
    s = re.sub(r"[^A-Za-z0-9_.-]+", "-", s)
    return re.sub(r"-{2,}", "-", s).lstrip("-_.").rstrip("-")


def _plan_value(raw):
    """A setting's value as the runtime reads it: a JSON number, true/false or null, else the text."""
    try:
        v = json.loads(raw)
    except ValueError:
        return raw
    return v if isinstance(v, (int, float, bool)) or v is None else raw


DESIGN_ROW_SETTING = "-"
_PLAN_UNCHANGED_LABELS = {"as-designed", "as-is", "as-written", "base", "baseline", "control", "default",
                          "original", "standard", "unchanged"}


def parse_plan_variant(text):
    """`label|key=value[;key=value...]|what it tests[|how often it trades]` -> {label, settings, tests,
    trades, design}. Settings are separated by `;` only: a second `=` in one setting, or a `,` in its key, is
    refused rather than read as part of one value."""
    parts = [p.strip() for p in text.split("|")]
    if len(parts) not in (3, 4) or not all(parts):
        raise PlanInputError(f"--variant {text!r}: expected 'label|key=value[;key=value]|what it tests' "
                             f"(and, if it trades at another pace, '|how often it trades')")
    label, setting, tests = parts[:3]
    trades = parts[3] if len(parts) == 4 else None
    label = plan_label(label)
    if not _VARIANT_LABEL.match(label):
        raise PlanInputError(f"--variant {text!r}: the label is 1-40 letters, digits, '-', '_' or '.'")
    if setting == DESIGN_ROW_SETTING:
        return {"label": label, "settings": {}, "tests": tests, "trades": trades, "design": True}
    if label.lower() in _PLAN_UNCHANGED_LABELS:
        raise PlanInputError(f"--variant {text!r}: the design as it is is simulation 1: name it "
                             f"'{label}|-|the strategy as it is'; each other variation changes something from it. An "
                             f"identical copy of it, to measure run-to-run noise, is {_copy_label_hint(label)}")
    settings = {}
    for one in setting.split(";"):
        key, sep, raw = one.partition("=")
        key, raw = key.strip(), raw.strip()
        if not sep or not key or not raw or "=" in raw or "," in key or " " in key:
            raise PlanInputError(f"--variant {text!r}: each setting is key=value, several separated by ';' "
                                 f"(e.g. scanner.inputs.maxLeverage=2;scanner.inputs.minScore=3)")
        if key in settings:
            raise PlanInputError(f"--variant {text!r}: {key} is set twice")
        settings[key] = _plan_value(raw)
    return {"label": label, "settings": settings, "tests": tests, "trades": trades, "design": False}


COPY_LABEL_SUFFIX = re.compile(r"-copy-\d+$", re.I)
COPY_LABEL_MAX = 40


def _copy_label_hint(label, taken=()):
    """The row that adds an identical copy of the control `label`: '<label>-copy-<n>|-|identical copy' with the
    first n not taken, or, when that label would pass the 40-character limit, how short the control's label must
    be. A copy is known by that label: the spread of the copies reads it."""
    taken = {t.lower() for t in taken}
    n = next(i for i in range(2, 100) if f"{label}-copy-{i}".lower() not in taken)
    copy = f"{label}-copy-{n}"
    if len(copy) > COPY_LABEL_MAX:
        return (f"a copy of it is labelled '<control>-copy-<n>', which needs a control label of "
                f"{COPY_LABEL_MAX - len(f'-copy-{n}')} characters or fewer: name the control shorter first")
    return f"'{copy}|-|identical copy' as one more row"


def _copy_words(design_label, n=1):
    """What an identical copy of the design row is for, as a plan row says it."""
    if n == 1:
        return f"identical copy of {design_label}, measures run-to-run noise"
    return f"identical copies of {design_label}, measure run-to-run noise"


def _plan_versions_words(variants, of=None):
    """"4 variations", "2 identical copies" or "4 variations and 2 identical copies", each copy counted
    apart from the variations; `of` names what the copies copy."""
    nc = sum(bool(v.get("copy_of")) for v in variants)
    nv = len(variants) - nc
    words = [f"{nv} variation{'s' * (nv != 1)}"] if nv else []
    if nc:
        words.append(f"{nc} identical cop{'y' if nc == 1 else 'ies'}" + (f" of {of}" if of else ""))
    return " and ".join(words)


def _plan_settings_shown(settings):
    return ", ".join(f"{k} = {v if isinstance(v, str) else json.dumps(v)}" for k, v in settings.items())


def parse_budget_choices(text):
    if text is None:
        return [PLAN_BUDGET_USD]
    out = []
    for part in text.split(","):
        try:
            v = float(part.strip().lstrip("$").replace("_", ""))
        except ValueError:
            raise PlanInputError(f"--budget-choices {text!r}: each choice is a dollar amount, e.g. 100,500,1000")
        if not math.isfinite(v) or v <= 0:
            raise PlanInputError(f"--budget-choices {text!r}: each choice is above $0")
        out.append(v)
    if not 2 <= len(out) <= 4 or len(set(out)) != len(out):
        raise PlanInputError(f"--budget-choices {text!r}: offer two to four different amounts")
    return out


def _plan_money(v):
    return f"${v:,.0f}" if float(v).is_integer() else f"${v:,.2f}"


def _plan_resolve(ref):
    """The read-only part of choosing what `plan` quotes: `("dir", path)` for a path or a package of the user's
    own, `("catalog", None)` for a catalog batch, `("fork", pkg)` for a catalog template of several wallets
    (which a catalog batch refuses and `plan` quotes as the user's fork of it). Reads only."""
    if "/" in ref or Path(ref).is_dir():
        return "dir", _pkg.resolve_pkg_dir(ref)
    try:
        pkg = _pkg.load(ref)
    except Exception:  # noqa: BLE001 — not on this box: the catalog batch quotes it
        return "catalog", None
    if not _forks_as_template(pkg, ref):
        return "dir", Path(pkg.dir)
    if len(pkg.instances) <= 1:
        return "catalog", None
    return "fork", pkg


def _plan_source_ref(ref):
    """`(dir, note)`: the directory `plan` would quote for `ref`, or None for the catalog, without ever making
    the user's fork. `note` says why a several-wallet template lists the catalog (no fork yet). A fork
    conflict raises `_fork.ForkError`."""
    kind, pkg = _plan_resolve(ref)
    if kind != "fork":
        return pkg, None
    owner = _username()
    if owner:
        dest, reused = _fork.resolve(pkg, _pkg.strategies_root(), owner=owner, simulation=True)
        if reused:
            return dest, None
    return None, f"no fork of {ref} yet; listing the catalog's settings"


def _plan_source(ref):
    """`(dir, copy)`: the package directory `plan` quotes and starts as one `packageDir` batch, or None for
    a catalog batch; `copy` names the user's fork when `dir` is it. A path or a package of the user's own
    quotes as itself. A catalog template of several wallets, which a catalog batch refuses, quotes the
    user's fork of it, edits and all, made now when there is none: the start runs exactly the directory
    the quote names."""
    kind, pkg = _plan_resolve(ref)
    if kind != "fork":
        return pkg, None
    owner = _username()
    if not owner:
        raise PlanInputError(f"{ref} has several wallets and simulates as the user's own copy, and their Senpi "
                             f"username could not be read to name it. Ask what to call it, run `deploy.py fork "
                             f"{ref} --name \"<their words>\"`, then plan the directory it prints")
    try:
        dest, info = _fork.fork(pkg, _pkg.strategies_root(), owner=owner, simulation=True)
    except _fork.ForkError as e:
        raise PlanInputError(f"{ref}: {e}")
    return dest, dest.name if info.get("reused") else f"{dest.name}, made from {ref} just now"


def _package_gaps(local):
    """Why the package directory a plan would quote cannot start, as the runtime's start would refuse it."""
    try:
        return _pkg.missing_files(_pkg.load(local))
    except _pkg.BadPackage as e:
        return [str(e)]


def _plan_source_is_local(ref):
    """Whether `plan` quotes `ref` as a package directory, read without making the user's copy."""
    return _plan_resolve(ref)[0] != "catalog"


def _several_wallets(local):
    try:
        return len(_pkg.load(local).instances) > 1
    except Exception:  # noqa: BLE001
        return False


SEVERAL_WALLETS_HINT = ("A strategy with several wallets cannot be simulated yet: a simulation batch takes one "
                        "wallet a row until it can start every wallet of a row together. Tell the user this "
                        "strategy cannot be simulated on their agent yet and nothing was started, and end your "
                        "turn. Never start it another way.")


def plan_package_block(local, copy=None, forked_from=None):
    """The one fenced `senpi_package` block a plan of the user's own package carries, naming its base dir as
    `strategies/<dir>`, else None: for a catalog strategy, a running simulation, an uploaded package (not
    under the strategies root), a fork (made by this plan, recording `forked_from`, or quoted
    `--forked-from`), or a dir whose name breaks the runtime's rule (`_PLAN_PACKAGE_DIR`, no trailing space)."""
    if not local or copy or forked_from:
        return None
    try:
        root = _pkg.strategies_root()
        if root.name != "strategies":   # read before resolve: a symlinked `strategies` is still the workspace's
            return None
        pdir = Path(local).resolve()
        if pdir.parent != root.resolve():
            return None
        if (getattr(_pkg.load(pdir), "manifest", None) or {}).get("forked_from"):
            return None
    except Exception:  # noqa: BLE001 — unreadable: no block rather than a wrong one
        return None
    name = pdir.name
    if name != name.rstrip() or not _PLAN_PACKAGE_DIR.match(name):
        return None
    return "\n".join([f"```{PLAN_PACKAGE_FENCE}", json.dumps({"path": f"strategies/{name}"},
                                                             separators=(",", ":")), "```"])


def _plan_batch_source(ref, local, parent=None):
    """What names the batch a plan quotes and its yes starts: the package dir, else the simulation a
    replacement replaces (its own package and settings, so only the keys the user changed differ), else
    the catalog id."""
    return {"packageDir": str(local)} if local else {"parentId": parent} if parent else {"strategy": ref}


def _batch_parent(variants, n, parent=None):
    """The simulation batch `n` (from 1) of a plan of `variants` starts from: the replaced simulation of its
    row when each row replaces its own (`_plan_batches` makes one batch a row then), else `parent`."""
    if any(v.get("parent") for v in variants):
        return variants[n - 1].get("parent")
    return parent


_TOO_LARGE_COUNT = re.compile(r"\[E_BATCH_TOO_LARGE\]\s*(\d+) simulations in one batch")


def _plan_quote(ref, variants, budget, local, forked_from=None, design_label=None, legs=1, baseline=None,
                parent=None):
    """One quote at `budget` for the design and every variation, as the batches its start sends: of the
    package directory `local` (`packageDir`), else of the catalog batch `ref`. Returns (per_hour_each,
    total_after, refusals, error, books, refused): per_hour_each is a list (one per line of the plan, design
    first) or None; books names the strategy's books when the quote answered one row a book, else [];
    `refused` is whether the runtime refused the whole batch, not a timeout or other failure. A batch
    quoted with `forked_from` sends it as the batch's `forkedFrom`.

    `legs` is how many books the batches were split for. The quote names the real count (one row a
    book, or the runtime's E_BATCH_TOO_LARGE count): when that splits the rows differently, the plan is
    quoted once more split for it, so every batch quoted is one its start can send."""
    if local:
        kind, caps = _deploy_capabilities(False)
        if not (isinstance(caps, dict) and caps.get("simulationBatchPackageDir") is True):
            return None, None, [], "this runtime cannot quote a simulation of the user's own package", [], False
    legs = max(1, int(legs or 1))
    for _ in range(2):
        out, learned = _plan_quote_batches(ref, variants, budget, local, forked_from, design_label, legs, baseline,
                                           parent)
        if not learned or learned == legs or (_plan_batches(variants, design_label, bool(local), learned, baseline)
                                              == _plan_batches(variants, design_label, bool(local), legs, baseline)):
            return out
        legs = learned
    return None, None, [], out[3] or "the quote named a different number of books each time", [], out[5]


_quoted_proposal_id = None


def _plan_quote_batches(ref, variants, budget, local, forked_from, design_label, legs, baseline=None, parent=None):
    """`_plan_quote`'s answer for the batches split for `legs` books, and the book count the quote named
    (None when it named none).

    A runtime with `simulationProposals` gets one `proposalId` on every batch of the pass; it is left in
    `_quoted_proposal_id` when the pass would start a simulation, else None."""
    global _quoted_proposal_id
    _quoted_proposal_id = None
    _kind, caps = _deploy_capabilities(False)
    proposal_id = "sp_" + secrets.token_hex(8) if isinstance(caps, dict) and caps.get("simulationProposals") is True \
        else None
    stamp, each, refusals, books, would_start = int(time.time()), [], [], [], 0
    for n, batch in enumerate(_plan_batches(variants, design_label, bool(local), legs, baseline), start=1):
        params = {"requestId": f"quote-{_plan_key(ref)}-{stamp}-{legs}-{n}",
                  **_plan_batch_source(ref, local, _batch_parent(variants, n, parent)),
                  "budgetUsd": budget, "dryRun": True, "variants": batch,
                  **({"forkedFrom": forked_from} if forked_from else {}),
                  **({"proposalId": proposal_id} if proposal_id else {})}
        r = _gw("senpi.simulations.startBatch", params, QUOTE_RPC_MS, QUOTE_WALL_S)
        too_large = _TOO_LARGE_COUNT.search(r["message"] or "") if r["kind"] == "refused" else None
        if too_large and int(too_large.group(1)) % len(batch) == 0 and int(too_large.group(1)) // len(batch) > legs:
            return (None, None, [], r["message"], [], True), int(too_large.group(1)) // len(batch)
        payload = r["payload"] if isinstance(r["payload"], dict) else {}
        raw = payload.get("rows") if r["kind"] == "ok" and payload.get("dryRun") is True else None
        rows = _rows_by_variant(raw, batch) if raw is not None else None
        if not isinstance(rows, list) or len(rows) != len(batch):
            return (None, None, [], r["message"] or f"the quote answered {r['kind']}", [], r["kind"] == "refused"), None
        if n == 1:
            books = _quoted_books(raw, batch)
            if len(books) > legs and _plan_batches(variants, design_label, bool(local), len(books), baseline) != \
                    _plan_batches(variants, design_label, bool(local), legs, baseline):
                return (None, None, [], None, books, False), len(books)
        box_gb = (payload.get("box") or {}).get("beforeGb") if isinstance(payload.get("box"), dict) else None
        fits = sum(row.get("status") == "would_start" for row in rows)
        would_start += fits
        refusals += [{"label": row.get("label"), "reason": row.get("reason"), "detail": row.get("detail"),
                      "fits": fits, "boxGb": box_gb}
                     for row in rows if row.get("status") == "would_refuse"]
        each += [row.get("creditsPerHour") for row in rows]
        if n == 1:
            running_and_first, first_rows = payload.get("creditsPerHourAfter"), len(rows)
    learned = len(books) or None
    _quoted_proposal_id = proposal_id if would_start else None
    if refusals or not all(isinstance(c, (int, float)) and not isinstance(c, bool) for c in each):
        return (None, None, refusals, None if refusals else "the quote named no credits an hour", books, False), learned
    if not isinstance(running_and_first, (int, float)) or isinstance(running_and_first, bool):
        return (each, None, [], None, books, False), learned
    return (each, running_and_first + sum(each[first_rows:]), [], None, books, False), learned


def _quoted_books(rows, batch):
    """The books a quote answered one row each for (`row`, `leg`), in its order, or [] when it answered
    one row a variant."""
    if not isinstance(rows, list) or not batch:
        return []
    first = batch[0]["label"]
    legs = [r.get("leg") for r in rows if isinstance(r, dict) and r.get("row") == first]
    if not legs or not all(isinstance(leg, str) and leg for leg in legs):
        return []
    return list(dict.fromkeys(legs))


def _rows_by_variant(rows, variants):
    """The quote's rows, one per variant. A package of several wallets answers one row a leg
    (`row`, `leg`): a variant costs the credits of all its legs and would refuse when any leg would."""
    if not isinstance(rows, list) or not all(isinstance(r, dict) and r.get("row") is not None for r in rows):
        return rows
    labels = [v["label"] for v in variants]
    legs = {label: [r for r in rows if r["row"] == label] for label in labels}
    if any(not group for group in legs.values()) or sum(map(len, legs.values())) != len(rows):
        return rows
    out = []
    for label, group in legs.items():
        refused = [r for r in group if r.get("status") == "would_refuse"]
        credits = [r.get("creditsPerHour") for r in group]
        numeric = all(isinstance(c, (int, float)) and not isinstance(c, bool) for c in credits)
        out.append({"label": label, "status": "would_refuse" if refused else "would_start",
                    "reason": next((r.get("reason") for r in refused if r.get("reason")), None),
                    "detail": "; ".join(f"{r.get('leg')}: {r.get('detail') or r.get('reason')}" for r in refused) or None,
                    "creditsPerHour": sum(credits) if numeric else None})
    return out


def _open_simulations():
    """The user's running (ACTIVE) simulations from `strategy_list`, or None when it could not be read.
    A paused, starting or closing one is not a running design: the plan quotes the design for it."""
    try:
        return _cli.list_strategies_or_none(MCPClient(), timeout=STATUS_TIMEOUT, statuses=["ACTIVE"],
                                            simulation=True)
    except Exception:  # noqa: BLE001 — an unreadable list plans as if nothing ran
        return None


def _design_wallet_names(ref):
    """This local package's id and the strategy names the deploy verb gives its books (`<id>-<book>`,
    or the bare `<id>` for one book), or (None, []) when the package cannot be read."""
    try:
        pkg = _pkg.load(ref)
    except (_pkg.BadPackage, OSError):
        return None, []
    return pkg.id, [_wallet_name(pkg, inst) for inst in pkg.instances]


def _running_design(pkg_id, names):
    """The simulation id of the design when every one of its books already runs as exactly one of this
    package's simulations under its wallet name (`_design_wallet_names`), else None. `create <dir>
    --simulation` adopts those instead of starting new ones."""
    rows = _open_simulations() if names else None
    if not rows:
        return None
    found = {}
    for row in rows:
        sid = _cli.strategy_id_of(row)
        if not sid or _cli.strategy_skill_declared(row) not in (None, pkg_id):
            continue  # another package's simulation; an unattributed one can still be ours
        for n in names:
            if _cli.strategy_name_match(_cli.strategy_name(row), n):
                found.setdefault(n, set()).add(sid)
    if len(found) != len(names) or any(len(ids) != 1 for ids in found.values()):
        return None
    return next(iter(found[names[0]]))


def _design_record_path(key):
    return _batch_records_dir() / f"{DESIGN_RECORD_PREFIX}{key}.json"


def _recorded_design_ids(key):
    try:
        ids = json.loads(_design_record_path(key).read_text()).get("simulationIds")
    except (OSError, ValueError, AttributeError):
        return []
    return [i for i in ids if isinstance(i, str) and i] if isinstance(ids, list) else []


def _remember_design_ids(key, ids):
    """Adds the simulation ids of the design row a plan of `key` added itself, so a later plan of the same
    package knows the design already runs. Kept past the batch guard's TTL: a design runs for days."""
    ids = list(dict.fromkeys(_recorded_design_ids(key) + ids))[-DESIGN_RECORD_MAX:]
    try:
        path = _design_record_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"simulationIds": ids, "at": time.time()}))
    except OSError:
        pass


def _design_runs(ref, local):
    """Whether the strategy `ref` (a catalog id, or the user's own package `local`) already runs as it is: a
    simulation of a design row a plan of it started is ACTIVE, or every book of `local` runs under the deploy
    verb's wallet name (`create <dir> --simulation`). An unreadable list of simulations reads as not
    running, and the plan quotes the design."""
    ids = set(_recorded_design_ids(_plan_key(ref)))
    if ids:
        rows = _open_simulations()
        if rows and ids & {_cli.strategy_id_of(r) for r in rows}:
            return True
    return bool(local) and _running_design(*_design_wallet_names(local)) is not None


def _plan_has_design(variants, design_label=None, local=False):
    """Whether a plan has a row for the strategy as it is. It has one when the user asked for it (a
    design row, `design_label`), when the plan is of the user's own package (the design is what they wrote),
    and when there is no variation at all. Variations of a catalog strategy get none unasked: the user
    counted the versions they asked for, and a row they did not ask for is a simulation they did not agree
    to pay for when the agent's own summary leaves it out."""
    return bool(design_label or local or not variants)


def _plan_batches(variants, design_label=None, local=False, legs=1, baseline=None):
    """The rows a plan quotes and its yes starts, split into batches of up to PLAN_MAX_SIMULATIONS
    simulations: a strategy of several books (legs) starts one simulation a book for every row, so a
    batch of it holds PLAN_MAX_SIMULATIONS // legs rows. `baseline` forces the design row in or out, for a
    plan on record that says which it was quoted with. A row that replaces its own running simulation
    (`parent`) is a batch of its own, started from that simulation."""
    rows = [{"label": v["label"], **({"budgetUsd": v["budgetUsd"]} if v.get("budgetUsd") is not None else {}),
             "settings": v["settings"]} for v in variants]
    if any(v.get("parent") for v in variants):
        return [[r] for r in rows]
    if _plan_has_design(variants, design_label, local) if baseline is None else baseline:
        rows = [{"label": design_label or DESIGN_ROW_LABEL, "settings": {}}] + rows
    size = max(1, PLAN_MAX_SIMULATIONS // max(1, int(legs or 1)))
    return [rows[i:i + size] for i in range(0, len(rows), size)]


def _plan_credits(each, flat=False):
    """"10 credits an hour each (30 an hour for all 3, 720 a day)"; `flat` drops the parentheses, for a
    budget choice that is itself in parentheses."""
    total = sum(each)
    if len(each) == 1:
        head, rest = f"{each[0]:g} credits an hour", f"{each[0] * 24:g} a day"
    else:
        head = (f"{each[0]:g} credits an hour each" if len(set(each)) == 1
                else "credits an hour " + " · ".join(f"{c:g}" for c in each))
        rest = f"{total:g} an hour for all {len(each)}, {total * 24:g} a day"
    return f"{head}, {rest}" if flat else f"{head} ({rest})"


def _plan_cost(b, each, n_variants):
    """"$1,000 each, 10 credits an hour each (30 an hour for all 3, 720 a day)" or, alone, "$1,000, 10 credits
    an hour (240 a day)"."""
    if not n_variants:
        return f"{_plan_money(b)}, {_plan_credits(each)}"
    return f"{_plan_money(b)} each, {_plan_credits(each)}"


PLAN_COMPACT_OVER = 5   # more simulations than this: one line per group of settings, not one per row


def _plan_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _plan_exact(v):
    """A value printed exactly as the runtime will read it (no rounding)."""
    return v if isinstance(v, str) else json.dumps(v)


def _plan_values_shown(values, distinct=False):
    """Every value, in order, as written; a range ("4–13 in steps of 1") only when 3+ numbers repeat
    nothing and each is exactly the start plus k steps. `distinct` first drops repeats (a cross-product)."""
    vals = list(dict.fromkeys(values)) if distinct else list(values)
    shown = [_plan_exact(v) for v in vals]
    if len(vals) >= 3 and all(_plan_num(v) for v in vals) and len(set(shown)) == len(shown) \
            and not any("e" in t.lower() for t in shown):
        dec = sorted((decimal.Decimal(t), t) for t in shown)
        step = dec[1][0] - dec[0][0]
        if step > 0 and all(dec[i][0] == dec[0][0] + i * step for i in range(len(dec))):
            return f"{dec[0][1]}–{dec[-1][1]} in steps of {format(step, 'f')}"
    return ", ".join(shown)


def _plan_what(keys, members):
    """What one group of versions changes: per-key values when its versions are the full cross-product of
    them (or one key), else each version's values in order as a tuple, so no pairing is lost."""
    if len(keys) == 1:
        return f"{keys[0]} {_plan_values_shown([v['settings'][keys[0]] for v, _, _ in members])}"
    tuples = [tuple(_plan_exact(v["settings"][k]) for k in keys) for v, _, _ in members]
    per_key = [{t[i] for t in tuples} for i in range(len(keys))]
    size = 1
    for d in per_key:
        size *= len(d)
    if len(tuples) > 1 and len(set(tuples)) == len(tuples) == size:
        return "; ".join(f"{k} {_plan_values_shown([v['settings'][k] for v, _, _ in members], distinct=True)}"
                         for k in keys) + " (every combination)"
    return "/".join(keys) + ": " + ", ".join("/".join(t) for t in tuples)


def _plan_group_lines(rows, money, running=False):
    """One line per group of variations that change the same settings at the same pace, and one for the
    identical copies of the design at a pace. `rows` = [(variant, credits an hour, pace)]; `money` is the
    budget each starts with, or None when the plan offers choices."""
    groups = {}
    for v, credits, pace in rows:
        groups.setdefault((v.get("copy_of"), tuple(sorted(v["settings"])), pace), []).append((v, credits, pace))
    out = []
    for (copy_of, keys, pace), members in groups.items():
        n = len(members)
        what = _copy_words(copy_of, n) if copy_of else _plan_what(keys, members)
        bits = [what, f"{n} version{'s' * (n != 1)}"]
        if pace:
            bits.append(f"trades {pace}")
        if money:
            cs = [c for _, c, _ in members]
            bits += [f"{money} each", f"{min(cs):g} credits an hour each" if min(cs) == max(cs)
                     else f"{min(cs):g}–{max(cs):g} credits an hour each"]
        out.append("- " + " · ".join(bits))
    return out


def _plan_count(versions, books):
    """"All 6" or, for a strategy of several books, "All 6 versions × 2 books = 12 simulations": each book
    of each version is its own simulation, so a plan of several books names both counts."""
    if not books:
        return f"All {versions}"
    return f"All {versions} versions × {len(books)} books = {versions * len(books)} simulations"


def render_plan(name, design, trades, variants, quotes, books=(), running=False, design_label=None,
                with_design=None, or_live=False):
    """The plan the agent relays as given. Every fact sits on the line of the simulation it belongs to
    (what it is, how often it trades, its budget, its credits an hour), so no line can be dropped without
    dropping a simulation. `quotes` maps each budget to its quote (per_hour_each, after)."""
    budgets = list(quotes)
    one = budgets[0] if len(budgets) == 1 else None
    if with_design is None:
        with_design = _plan_has_design(variants, design_label)
    batches = len(_plan_batches(variants, design_label, legs=len(books) or 1, baseline=with_design))
    shown = with_design and not running   # the design is row 1 of the list
    together = (f"They start together after one yes, in {batches} batches of up to {PLAN_MAX_SIMULATIONS}."
                if batches > 1 else None)

    def facts(what, pace, i, own=None):
        bits = [what] if what else []
        if pace:
            bits.append(f"trades {pace}")
        if one is not None:
            each = quotes[one][0][i]
            bits += [_plan_money(own if own is not None else one), f"{each:g} credits an hour" + ("" if variants else f" ({each * 24:g} a day)")]
        return " · ".join(bits)

    if len(variants) == 1 and not design_label:
        v = variants[0]
        what = f"{v['label']}: {v['tests']} ({_plan_settings_shown(v['settings'])})"
        variants = []
        lines = [f"Simulation of {name}, on virtual money (nothing real moves): {facts(what, v.get('trades') or trades, 0, v.get('budgetUsd'))}"]
    elif variants:
        head = (f"Test plan for {name}, on virtual money (nothing real moves): {_plan_versions_words(variants)} of "
                f"your running {name} simulation, which keeps running as it is." if running else
                f"Test plan for {name}, on virtual money (nothing real moves):")
        if shown:
            # The count says the design row is one of them, so a quote relayed without row 1 reads short.
            copies = sum(bool(v.get("copy_of")) for v in variants)
            if not design_label:
                asked = f"the {len(variants)} you asked for plus the strategy as it is (1.)"
            elif copies == len(variants):
                asked = f"{design_label}, the strategy as it is, plus {_plan_versions_words(variants)} of it"
            elif copies:
                asked = f"{_plan_versions_words(variants, design_label)}, plus {design_label}, the strategy as it is"
            else:
                asked = f"{_plan_versions_words(variants)} plus {design_label}, the strategy as it is"
            head += f" {len(variants) + 1} versions: {asked}."
        elif not running:
            head += (f" the {len(variants)} versions you asked for; the strategy as it is is not one of them "
                     f"(ask to add it).")
        lines = [head + (f" It has {len(books)} books ({', '.join(books)}), so each version below starts "
                         f"{len(books)} simulations." if books else "")]
        if shown:
            lines.append(f"1. {design_label + ' (as designed)' if design_label else 'As designed'}: "
                         f"{facts(design, trades, 0)}")
        first = 2 if shown else 1
        off = 1 if shown else 0    # the design's quote row comes first when it has one
        listed = variants
        if len(variants) + off > PLAN_COMPACT_OVER:
            lines += _plan_group_lines(
                [(v, quotes[one][0][i - first + off] if one is not None else None,
                  v.get("trades") or trades) for i, v in enumerate(variants, start=first)],
                _plan_money(one) if one is not None else None, running)
            listed = []
        for i, v in enumerate(listed, start=first):
            what = (_copy_words(v["copy_of"]) if v.get("copy_of") else
                    f"{v['tests']} ({_plan_settings_shown(v['settings'])})")
            lines.append(f"{i}. {v['label']}: {facts(what, v.get('trades') or trades, i - first + off, v.get('budgetUsd'))}")
    else:
        lines = [f"Simulation of {name}, on virtual money (nothing real moves): {facts(design, trades, 0)}"]
    if one is not None:
        each = quotes[one][0]
        if variants:
            lines.append(f"{_plan_count(len(each), books)}: {sum(each):g} credits an hour ({sum(each) * 24:g} a day). "
                         f"Nothing has started.")
            lines += [together] if together else []
            lines.append(PLAN_QUESTION if or_live else PLAN_START)
        else:
            lines[0] += "." + (f" It has {len(books)} books ({', '.join(books)}), so it starts {len(books)} "
                               f"simulations." if books else "") + " Nothing has started."
            lines.append("Start it?")
    else:
        choices = " · ".join(f"{_plan_money(b)} ({_plan_credits(quotes[b][0], flat=True)})" for b in budgets)
        if variants and books:
            lines.append(_plan_count(len(quotes[budgets[0]][0]), books) + ".")
        lines.append(("Budget each: " if variants else "Budget: ") + choices + ". Nothing starts until you pick one.")
        lines += [together] if together else []
        lines.append("Which budget? Or take it live as it is now?" if variants and or_live else "Which budget?")
    return "\n".join(lines)


# Leads the order to show the plan when plan quotes a catalog strategy alone, so the agent reads one order,
# by what the user asked. A catalog pick reaches plan from discover without the author skill, which is where
# the test is described.
PLAN_ONE_NOTE = ("This plan is one simulation, with nothing beside it to compare. If the user chose simulating "
                 "before going live (\"simulate first\", \"simulate it first\", said with their pick or in "
                 "answer to \"go live now, or simulate first?\"), they get the test instead, the strategy as it "
                 "is next to three to ten variations: do not show this plan. `deploy.py settings {ref}` lists "
                 "its settings; pick the variations, one change each, and run plan again with --design, "
                 "--trades, one --variant each and --variant 'Control|-|the strategy as it is'.\n"
                 "If they asked to simulate this strategy (\"simulate {ref}\", \"simulate {ref} with $50\"), "
                 "one simulation is what they asked for: ")


def _plan_after_yes(ref, variants, local, books=(), running=None, forked_from=None, card=None):
    show = ("Call show_widget with the proposal_id on the last line before you write anything: the card shows "
            "this plan and its cost, and the trader answers on it. Showing it starts nothing, so show it even when "
            "they said not to start anything. Then ask in one line whether to start, and end your turn." if card else "Show it and end your turn.")
    yes = (show + " Only an explicit yes in their NEXT message starts them: \"yes\", "
           "\"simulate\", \"go\", a budget they tapped or typed; the request that asked for this plan is not "
           "the yes. "
           "\"Your call\", \"sounds good\", \"you pick\" and silence are not a yes: recommend simulating and ask "
           "the question again. On \"live\", the live walkthrough takes over; never start a simulation. "
           "A simulation needs no deposit and no funds: never tell them to deposit first.")
    if local:
        yes += (f" An ask to see the code is not a yes: show every file of {local} in full, each under its "
                f"file name, then ask the plan's question again.")
    return yes + "\n" + (f"After the yes: `deploy.py start-plan {shlex.quote(ref)} --user-said-yes` (with "
                         f"`--budget <the one they picked>` when it offered choices), once. It starts exactly what "
                         f"this plan quoted, every row together.")

def cmd_plan(a):
    """Quotes the design and its variations as one simulation batch and prints the test plan, the one
    message the agent relays as given. Starts nothing; a template of several wallets is forked first."""
    with _plan_lock(a.package) as held:
        if not held:
            print(f"[E_ONE_PLAN] Nothing was quoted: another plan of {_plan_key(a.package)} is being quoted right "
                  f"now. One plan holds every variation of a request, with one --replaces per --variant for each "
                  f"running simulation it replaces.\n"
                  f"  Next: wait for that plan's answer. If it quotes all of the request, relay it and end your "
                  f"turn. If it quotes only part, run plan once more with every --variant line (and its --replaces) "
                  f"and --new-request, relay that one, and end your turn.", file=sys.stderr)
            return EXIT_CODES["refused"]
        return _cmd_plan(a)


def _cmd_plan(a):
    a.replaces = list(a.replaces or [])
    try:
        variants = [parse_plan_variant(t) for t in (a.variant or [])]
        seen = set()
        for v in variants:
            if v["label"].lower() in seen:
                raise PlanInputError(f"each variation needs its own label: {v['label']} is used twice")
            seen.add(v["label"].lower())
        designs = [v["label"] for v in variants if v["design"]]
        # The first design row is the control; each further one is an identical copy of it, labelled
        # <control>-copy-<n>: the spread of the copies reads that label, so a copy without its control is refused.
        if designs and COPY_LABEL_SUFFIX.search(designs[0]):
            control = COPY_LABEL_SUFFIX.sub("", designs[0])
            raise PlanInputError(f"--variant {designs[0]}: a copy starts only beside its control, in the same plan: "
                                 f"add '{control}|-|the strategy as it is' first, or leave the copies out")
        for d in designs[1:]:
            if COPY_LABEL_SUFFIX.sub("", d).lower() != designs[0].lower() or not COPY_LABEL_SUFFIX.search(d):
                raise PlanInputError(f"--variant {d}: a further row of the strategy as it is is an identical copy "
                                     f"of {designs[0]}, labelled {_copy_label_hint(designs[0], [v['label'] for v in variants])}")
        variants = [v if not v["design"] or v["label"] == designs[0] else
                    {**v, "design": False, "copy_of": designs[0], "tests": _copy_words(designs[0])}
                    for v in variants]
        variants = [v for v in variants if not v["design"]]
        design_label = designs[0] if designs and variants else None
        if len(variants) > PLAN_MAX_VARIATIONS and _plan_source_is_local(a.package):
            raise PlanInputError(f"a test plan has up to {PLAN_MAX_VARIATIONS} variations (--variant), each with every "
                                 "setting it changes; one --variant quotes one simulation with its settings, "
                                 "none the strategy as it is")
        if len(variants) == 1 and not design_label and _plan_source_is_local(a.package):
            raise PlanInputError("the user's own package takes a setting by editing it: change it in the "
                                 "package, then plan it with no --variant")
        if len(variants) + bool(design_label) > 1 and not (a.design and a.trades):
            raise PlanInputError("a test plan needs --design (one sentence) and --trades (how often it "
                                 "should trade)")
        if not a.replaces and not getattr(a, "new_request", False):
            _refuse_dropped_replaces(a.package)
        # A replacement is one simulation for one: on dev one --replaces (the long book's) with a --variant per
        # book started both books from the long one.
        if a.replaces and not _plan_source_is_local(a.package) and (
                len(a.replaces) != max(len(variants), 1) or design_label or len(set(a.replaces)) != len(a.replaces)):
            raise PlanInputError(f"{len(a.replaces)} --replaces for {len(variants) + bool(design_label)} versions: "
                                 f"a replacement is one simulation for each one it replaces. Give one --replaces "
                                 f"per --variant, in the same order, each the running simulation that version "
                                 f"replaces (a change to both books is two --variant lines, each with its own "
                                 f"book's --replaces)" + (
                                     ". The strategy as it is and any identical copy of it are new simulations, "
                                     "never replacements: plan them in a plan with no --replaces"
                                     if design_label else ""))
        if len(a.replaces) > 1 and a.budget_choices is not None:
            raise PlanInputError("each replacement keeps the budget of the simulation it replaces: pass --budget "
                                 "only when the user named one, never --budget-choices")
        unread = []  # settings whose design value is not on disk: checked against the settings list below
        for v in variants:
            v["settings"] = _full_setting_keys(a.package, v)
            for key, value in v["settings"].items():
                have = _design_value(a.package, key)
                if have is _MISSING:
                    unread.append((v["label"], key, value))
                elif _same_value(have, value) and not a.replaces:
                    raise PlanInputError(_design_value_refusal(v["label"], key, value, design_label))
                else:
                    split = _books_split_refusal(v["label"], key, value, _disk_book_values(a.package, key))
                    if split:
                        raise PlanInputError(split)
        budgets = [a.budget] if a.budget is not None else parse_budget_choices(a.budget_choices)
        if a.budget is not None and a.budget_choices is not None:
            raise PlanInputError("pass --budget (the user named one) or --budget-choices, not both")
        if a.forked_from is not None:
            a.forked_from = _fork.parent_id(a.forked_from, "--forked-from")
        if a.replaces and _plan_source_is_local(a.package) and (variants or design_label):
            raise PlanInputError("a replacement is one simulation: plan the user's package with no --variant")
        each = [_replaced_simulation(sid) for sid in a.replaces]
        replaces = each[0] if len(each) == 1 else None
        if replaces and a.budget is None and a.budget_choices is None and replaces.get("budget"):
            budgets = [replaces["budget"]]
        if replaces and replaces.get("label") and len(variants) == 1:
            variants[0]["label"] = replaces["label"]
        if len(each) > 1:
            replaces = each
            for v, rep in zip(variants, each):
                v["parent"] = rep["id"]
                v["label"] = rep.get("label") or v["label"]
                if a.budget is None and rep.get("budget"):
                    v["budgetUsd"] = rep["budget"]
            if len({v["label"].lower() for v in variants}) != len(variants):
                raise PlanInputError("two of the simulations it replaces have the same label: give each "
                                     "--replaces its own")
            if a.budget is None:
                budgets = [variants[0].get("budgetUsd") or PLAN_BUDGET_USD]
    except (PlanInputError, _fork.ForkError) as e:
        print(f"[INVALID_REQUEST] {e}. Nothing was quoted or started.", file=sys.stderr)
        return EXIT_CODES["refused"]
    local =_plan_source_is_local(a.package)
    refusal = _open_plan_refusal(a.package, variants, design_label, budgets, getattr(a, "new_request", False))
    if refusal is not None:
        return refusal
    off = _simulations_off(a.package)
    if off is not None:
        print(off[1], file=sys.stderr)
        return off[0]
    running = bool(variants) and _plan_has_design(variants, design_label, local) and _design_runs(a.package, a.package if local else None)
    if running and any(v.get("copy_of") for v in variants):
        print(f"[E_COPIES_OF_RUNNING_CONTROL] Nothing was quoted: {design_label} already runs as a simulation, so "
              f"its copies start from that simulation, with the package, settings and budget it runs, beside a rerun "
              f"of any variation they test. This plan would start them from {a.package} as it is now.\n"
              f"  Next: quote them with `deploy.py call senpi.simulations.startBatch` and "
              f"\"parentId\":\"simulation-<{design_label}'s id>\", as references/control-copies.md says.",
              file=sys.stderr)
        return EXIT_CODES["refused"]
    refusal = _started_batch_guard(_plan_key(a.package), _batch_rows(
        _plan_batches(variants, design_label, local, baseline=False if running else None),
        not running and _auto_baseline(variants, design_label, local)), (), getattr(a, "again", False))
    if refusal is not None:
        return refusal
    # The design's files are not on the box when the agent took its keys from `deploy.py settings`; the same
    # list then gives the design's values, read only once everything else about the plan holds.
    listed = {}
    for label, key, value in unread:
        have = _listed_design_value(a.package, key, listed)
        refusal = (_design_value_refusal(label, key, value, design_label)
                   if have is not _MISSING and _same_value(have, value) and not a.replaces
                   else _books_split_refusal(label, key, value, _listed_book_values(a.package, key, listed)))
        if refusal:
            print(f"[INVALID_REQUEST] {refusal}. Nothing was quoted or started.", file=sys.stderr)
            return EXIT_CODES["refused"]
    # + 2: the health read, and one more quote when the first names more books than the batches were split for
    begin_command_budget(QUOTE_WALL_S * (len(budgets) * len(_plan_batches(variants, design_label, local)) + 2))
    try:
        return _plan_quote_and_print(a, variants, budgets, design_label, replaces, running)
    finally:
        end_command_budget()


# The create every simulation start ends in. The MCP lists it only with simulations switched on;
# `strategy_list {simulation: true}`, the runtime's routing probe, still answers with them off.
SIMULATION_CREATE_TOOL = "strategy_create_simulation_strategy"


def _simulations_off(ref):
    """`(exit code, what to tell the agent)` when this account's Senpi MCP cannot start a simulation, or
    None. An MCP that cannot be read counts as off: a start would need it too."""
    live = (f"Offer the live deploy instead (Step 0.75's walkthrough, then `deploy.py create {ref} --budget "
            f"<usd>` on their yes), and never offer a simulation.")
    try:
        tools = MCPClient().list_tools()
    except Exception as e:  # noqa: BLE001 — any failure to read is an unread MCP, reported with its cause
        return EXIT_INTERNAL, (f"Whether simulations are on could not be read (the MCP tools/list failed: {e}). "
                               f"Nothing was quoted or started. Run plan once more; if it fails again: {live}")
    if SIMULATION_CREATE_TOOL in tools:
        return None
    return EXIT_CODES["refused"], (f"[E_SIMULATIONS_OFF] Simulations are not available on this account yet, so "
                                   f"nothing was quoted or started. {live}")


def _replaced_simulation(sid):
    """The running simulation a plan replaces, as `{id, name, label}`, read from the user's own
    `strategy_list {simulation: true}`: an id not in it is not theirs."""
    why = []
    rows = _cli.strategies_for_or_none(MCPClient(), strategy_id=sid, why=why, simulation=True)
    if rows is None:
        raise PlanInputError(f"--replaces: your simulations could not be read ({why[0] if why else 'no cause'}), "
                             f"so {sid} cannot be checked")
    if not rows:
        raise PlanInputError(f"--replaces: {sid} is not one of your simulations (read the id from "
                             f"`strategy_list {{simulation: true}}`)")
    if not _cli.strategy_active(rows[0]):
        raise PlanInputError(f"--replaces: {sid} is not running (it is {_cli.strategy_status(rows[0])}), so "
                             f"there is nothing to replace: plan the new one without --replaces")
    o = _cli.strategy_obj(rows[0])
    ident = o.get("identity") if isinstance(o.get("identity"), dict) else {}
    budget = _cli.dig(o, "initialBudget")
    return {"id": sid, "budget": budget if isinstance(budget, (int, float)) and not isinstance(budget, bool)
            and budget > 0 else None,
            "name": (ident.get("group") or {}).get("name") or _cli.strategy_name(rows[0]) or sid,
            "label": (ident.get("variant") or {}).get("label") or o.get("variantLabel")}


def _replaced_name(rep):
    return f"{rep['name']} ({rep['label'] or rep['id']})"


def _plan_legs(local):
    """How many books a plan's batches are split for before the quote names them: the package's own
    instances when it is on disk, else 1 (the quote then names the real count)."""
    if not local:
        return 1
    try:
        return max(1, len(_pkg.load(local).instances))
    except Exception:  # noqa: BLE001 — unreadable here: the quote names the count
        return 1


BOX_REFUSALS = ("BOX_UPGRADE", "BOX_FULL", "BOX_MEMORY")
BOX_REFUSAL_NEXT = ("Next: tell the user the line above in your words. Never show them a code in brackets or "
                    "the box's memory figures. To start fewer, run plan again with only the versions they pick.")


BOX_RAISING = re.compile(r"Your box is being raised to [\d.]+ GB[^.]*\. That usually takes a minute or two;[^.]*\.")


def _box_refusal_words(reason, refused, fits=None, box_gb=None, detail=None):
    """What the user reads when their box has no room for `refused` simulations, from the refusal's
    code and the quote's counts. Of the runtime's `detail` only its being-raised sentence is kept (why
    and how long); the rest is left out because its MB figures leave out the box's own use and its
    headroom, so they read as a box with room. `fits` is how many of the same quote would start, None
    when unknown."""
    box = f"Your box ({box_gb:g} GB)" if isinstance(box_gb, (int, float)) and not isinstance(box_gb, bool) \
        else "Your box"
    if fits:
        head = (f"{box} has room for {fits} of these {fits + refused} simulations, not all of them, "
                f"next to what already runs.")
    else:
        head = f"{box} has no room for {'this simulation' if refused == 1 else 'these simulations'} next to what already runs."
    how = {"BOX_UPGRADE": " To make room, stop a running simulation or start fewer at once. Paying accounts "
                          "get a bigger box: top up credits or subscribe at senpi.ai.",
           "BOX_FULL": " It is already at its largest size, so stop a running simulation or start fewer at once.",
           "BOX_MEMORY": " It is being made bigger or its size could not be checked: try again in a few "
                         "minutes, or start fewer at once."}[reason]
    raising = BOX_RAISING.search(detail or "") if reason == "BOX_MEMORY" else None
    if raising:
        how = f" {raising.group(0)} Try again in 2 minutes, or start fewer at once."
    return head + how + " Nothing was started."


def _bare_key_hint(variants, refusals):
    """A note for a refusal of a setting named without its path (`minScore`): the runtime keys every
    setting by its full path, so a bare name is never one."""
    bare = [k for v in variants for k in v["settings"] if "." not in k
            and any(f"{k}:" in r or f"{k} " in r for r in refusals)]
    if not bare:
        return ""
    k = bare[0]
    return (f" A setting is named by its full path, never alone: scanner.inputs.{k} for a scanner input (or "
            f"strategy.<key>, entry.<param>, exit.<path>, risk.<path>), not {k}.")


def _plan_quote_and_print(a, variants, budgets, design_label=None, replaces=None, running=False):
    try:
        local, copy = _plan_source(a.package)
    except PlanInputError as e:
        print(f"[INVALID_REQUEST] {e}. Nothing was quoted or started.", file=sys.stderr)
        return EXIT_CODES["refused"]
    gaps = _package_gaps(local) if local else []
    copied = None if gaps or not local else _catalog_copy(_pkg.load(local))
    if copied:
        print(catalog_copy_refusal(_pkg.load(local)), file=sys.stderr)
        return EXIT_CODES["refused"]
    if gaps:
        print(f"[E_PACKAGE_INCOMPLETE] {local} cannot start: {'; '.join(gaps)}. Nothing was quoted or started. "
              f"Never fetch, copy or rebuild a catalog strategy's files by hand: plan a catalog strategy by its "
              f"id, and if the catalog cannot be reached, tell the user to try again in a few minutes and end "
              f"your turn. The user's own package is fixed in senpi-strategy-author, then planned again.",
              file=sys.stderr)
        return EXIT_CODES["refused"]
    name = a.name or Path(a.package.rstrip("/")).name
    quotes, names, proposal_id = {}, [], None
    with_design = _plan_has_design(variants, design_label, local) and not running
    legs = _plan_legs(local)
    for b in budgets:
        each, after, refusals, error, quoted, refused = _plan_quote(a.package, variants, b, local, a.forked_from,
                                                           design_label, legs, with_design,
                                                           None if local or not isinstance(replaces, dict) else replaces["id"])
        names = quoted or names
        proposal_id = _quoted_proposal_id
        legs = max(len(names), 1) if names else legs
        if refusals:
            box = [r for r in refusals if r["reason"] in BOX_REFUSALS]
            other = [f"{r['label']}: {r['detail'] or r['reason']}" for r in refusals if r not in box]
            if box:
                single = len(_plan_batches(variants, design_label, bool(local), legs, with_design)) == 1
                print(_box_refusal_words(box[0]["reason"], len(box), box[0]["fits"] if single else None,
                                         box[0]["boxGb"], box[0]["detail"]), file=sys.stderr)
                print(BOX_REFUSAL_NEXT, file=sys.stderr)
            if other:
                print(f"The quote at {_plan_money(b)} would refuse: " + "; ".join(other)
                      + "." + _bare_key_hint(variants, other)
                      + " Fix those variations (or the budget) and run plan again. Nothing was started.",
                      file=sys.stderr)
            return EXIT_CODES["refused"]
        if (error or "").startswith("[E_YES_CHECK_UNAVAILABLE]"):
            print(f"{error}\n  Next: show no plan and never estimate a cost; in a minute run `deploy.py plan "
                  f"{a.package}` again with the same flags. If it fails again, tell the user their simulation "
                  f"could not be quoted just now and nothing was started, and end your turn.", file=sys.stderr)
            return EXIT_INTERNAL
        if _CATALOG_TAG in (error or ""):
            print(catalog_unreachable(error), file=sys.stderr)
            return EXIT_INTERNAL
        if refused and local and _several_wallets(local):
            print(f"The quote was refused ({error}). {SEVERAL_WALLETS_HINT}", file=sys.stderr)
            return EXIT_CODES["refused"]
        if error:
            print(f"The cost could not be quoted ({error}). Nothing was started, and nothing can start "
                  f"until a quote succeeds. Show no plan, never estimate a cost and never start it another "
                  f"way: tell the user its cost could not be read just now and nothing was started, and end "
                  f"your turn.", file=sys.stderr)
            return EXIT_INTERNAL
        quotes[b] = (each, after)
    books = names if len(names) > 1 else []
    if copy:
        print(f"This quotes your own copy, {copy}, edits and all, because that copy is what a start runs.")
    lines = render_plan(name, a.design, a.trades, variants, quotes, books, running=running,
                        design_label=design_label, with_design=with_design,
                        or_live=getattr(a, "or_live", False)).split("\n")
    if isinstance(replaces, list):
        lines.insert(-1, f"Replaces {' and '.join(map(_replaced_name, replaces))}: each stops only once its "
                         f"replacement is running.")
    elif replaces:
        lines.insert(-1, f"Replaces {_replaced_name(replaces)}: it stops only once this one is running.")
    left = _credits_balance() if len(budgets) == 1 else None
    hours = _hours_left_line(left, quotes[budgets[0]][1]) if left is not None else None
    if hours:
        lines.insert(-1, hours)
    short = _credits_short(left, *quotes[budgets[0]]) if left is not None else None
    if short:
        lines.insert(-1, f"These won't all start: your {left:,.0f} credits cover {_fit_words(*short)} for their "
                         f"first hour next to what already runs, and a plan starts all of them or none.")
    # The files card: one a plan, for the base package, whatever its budgets, while the switch is on; the
    # agent relays it once, as given.
    block = plan_package_block(local, copy, a.forked_from) if PLAN_PACKAGE_BLOCK_AT_QUOTE else None
    lines[-1:-1] = ([block] if block else []) + ([PLAN_CODE_OFFER] if local else []) + [PLAN_LIVE_COST]
    print("\n".join(lines), flush=True)
    card = proposal_id if len(budgets) == 1 else None
    if short:
        print(f"Tell the user the line about their credits before you ask. On a yes, start-plan refuses the whole "
              f"plan and starts nothing unless their credits cover it then. They can top up credits at senpi.ai"
              + (f", or pick {short[0]} of them: then run plan again with only those --variant lines and "
                 f"--new-request" + (", the control's line first whenever its copies are picked: a copy starts only "
                                     "beside its control" if any(v.get("copy_of") for v in variants) else "")
                 + "." if short[0] else "."), file=sys.stderr)
    lone = not (variants or design_label or local or replaces or a.forked_from)
    print("\n" + (PLAN_ONE_NOTE.format(ref=shlex.quote(a.package)) if lone else "")
          + _plan_after_yes(a.package, variants, local, books, running or None, a.forked_from, card), file=sys.stderr)
    if running:
        print("The strategy as it is already runs as a simulation, so this plan starts only the variations "
              "beside it. Never start the strategy as it is again for this plan.", file=sys.stderr)
    elif not with_design:
        print("The strategy as it is is not in this plan, and it starts only if the user asks for it: then run "
              "plan again with every --variant above and one more, '<their word>|-|the strategy as it is'. "
              "Never add it unasked.", file=sys.stderr)
    for rep in replaces if isinstance(replaces, list) else [replaces] if replaces else []:
        print(f"Never close {rep['id']} yourself, before or after: that start stops it once the new one "
              f"runs.", file=sys.stderr)
    if card:
        print(f'NEXT: call show_widget {{"widget_type":"simulation_approval","proposal_id":"{card}"}} '
              f'and end your turn.', file=sys.stderr)
    _write_plan_record(a.package, list(quotes), variants, local, quotes, a.forked_from, design_label, replaces,
                       legs=len(books) or 1, baseline=with_design)
    return 0


PLAN_RECORD_DIR = ".simulation-plans"
CALL_QUOTE_PREFIX = "call-"
PLAN_RECORD_TTL_S = 6 * 3600   # how long a plan's --forked-from binds a copy of one of its variations
_MISSING = object()


def _plan_key(ref):
    return Path(str(ref).rstrip("/")).name


def _plan_record_path(ref):
    return _pkg.strategies_root() / PLAN_RECORD_DIR / f"{_plan_key(ref)}.json"


def _write_plan_record(ref, budgets, variants, quoted, quotes=None, forked_from=None, design_label=None,
                       replaces=None, legs=1, baseline=None):
    """What `plan` quoted, so `start-plan` sends exactly that, with the `forkedFrom` it was quoted with:
    `quoted` is the package directory it priced, or None for a catalog batch. Best-effort: with no record
    `start-plan` has nothing to send and names `plan`."""
    path = _plan_record_path(ref)
    quote = {"package": str(ref), "budgets": budgets, "local": quoted is not None,
             "variants": [{"label": v["label"], "settings": v["settings"],
                           **{k: v[k] for k in ("parent", "budgetUsd") if v.get(k) is not None}} for v in variants],
             **({"fingerprint": _package_fingerprint(quoted)} if quoted is not None else {}),
             "legs": legs,
             "baseline": _plan_has_design(variants, design_label, quoted is not None) if baseline is None else baseline,
             "batches": _plan_batches(variants, design_label, quoted is not None, legs, baseline),
             **({"dir": str(quoted)} if quoted is not None else {}),
             "costs": [[b, *quotes[b]] for b in budgets] if quotes else None,
             **({"forked_from": forked_from} if forked_from else {}),
             **({"design_label": design_label} if design_label else {}),
             **({"replaces": replaces} if replaces else {}),
             **({"session": _chat_session()} if _chat_session() else {}),
             "at": time.time()}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _started_lock(ref):
            path.write_text(json.dumps(quote))
    except OSError as e:
        print(f"note: the plan could not be recorded ({e}); a start of this package will ask for plan again.",
              file=sys.stderr)


def _plan_record(ref):
    """The plan on record for `ref`, or None."""
    try:
        rec = json.loads(_plan_record_path(ref).read_text())
    except (OSError, ValueError):
        return None
    return rec if isinstance(rec, dict) else None


OPEN_PLAN_TTL_S = 3600   # how long a plan nobody started holds its package against a second plan


def _chat_session():
    return os.environ.get(_cli.CHAT_SESSION_ENV, "").strip() or None


def _package_fingerprint(path):
    """A digest of every file of the package directory `path` (names and bytes), or None when it cannot be
    read. A quote binds the files it priced; an edit after it makes this differ, as it makes the runtime
    refuse that quote's start (`E_QUOTE_SOURCE_CHANGED`)."""
    root = Path(path)
    digest = hashlib.sha256()
    try:
        for f in sorted(p for p in root.rglob("*") if p.is_file() and "__pycache__" not in p.parts):
            digest.update(str(f.relative_to(root)).encode() + b"\0" + f.read_bytes() + b"\0")
    except OSError:
        return None
    return digest.hexdigest()


@contextlib.contextmanager
def _plan_lock(ref):
    """Holds the plan of `ref` while one `plan` quotes it, yielding False when another `plan` of it holds it
    now. On dev an agent ran one plan per book at the same moment; each read no plan on record, and the
    record kept only the one that wrote last."""
    path = _plan_record_path(ref).with_suffix(".lock")
    try:
        import fcntl
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    except (ImportError, OSError):
        yield True   # no lock to take here: the plan goes on as before
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True
    finally:
        os.close(fd)


def _recorded_replaces(rec):
    """The simulations a plan on record replaces: `[rep]` when one replaces every row, one per row when each
    row replaces its own, else []."""
    rep = rec.get("replaces") if isinstance(rec, dict) else None
    reps = rep if isinstance(rep, list) else [rep] if rep else []
    return [r for r in reps if isinstance(r, dict) and r.get("id")]


def _refuse_dropped_replaces(ref):
    """Raises when a plan of `ref` with no --replaces follows an unstarted replacement plan of it from the last
    hour in this chat. A replacement is never carried into a later plan: carried, it closed a simulation the
    user had asked to keep, and on dev the long book's id, carried into a re-quote of both books, started two
    long books. Dropped silently, the new one runs beside the old one. So the agent says which it is."""
    rec = _plan_record(ref)
    reps = _recorded_replaces(rec)
    if (not reps or rec.get("startedAs") or rec.get("startedBatches") or not _chat_session()
            or not isinstance(rec.get("at"), (int, float)) or time.time() - rec["at"] > OPEN_PLAN_TTL_S
            or rec.get("session") != _chat_session()):
        return
    flags = " ".join(f"--replaces {r['id']}" for r in reps)
    raise PlanInputError(f"the plan on record replaces {' and '.join(map(_replaced_name, reps))}, and this one "
                         f"names no --replaces. If it still replaces them, re-run it with {flags} (one --replaces "
                         f"per --variant, in the same order, when each version replaces its own simulation). If "
                         f"the user dropped the replacement and keeps them running, re-run it with --new-request")


def _open_plan_refusal(ref, variants, design_label, budgets, new_request=False):
    """None to quote, else the exit code of a refusal: a plan of `ref` that did not start is on record from the
    last hour in this chat (the runtime names the chat in every exec), and this one is not a larger plan holding
    all of its rows. On dev an agent quoted 49 variations as three plans of 19, 20 and 10, each replacing the
    last record, then planned all 49 again after the user's "go", which made the runtime refuse the start as a
    quote the user had not answered."""
    rec = _plan_record(ref)
    if (new_request or not rec or rec.get("startedAs") or rec.get("startedBatches")
            or not isinstance(rec.get("at"), (int, float)) or time.time() - rec["at"] > OPEN_PLAN_TTL_S
            or not _chat_session() or rec.get("session") != _chat_session()):
        return None
    if rec.get("local") and rec.get("dir") and rec.get("fingerprint") != _package_fingerprint(rec["dir"]):
        return None   # the package changed since its quote: the runtime refuses that quote's start
    old = [r for b in rec.get("batches") or [] for r in b if isinstance(r, dict)]
    have = {_row_hash(r) for r in rec.get("variants") or [] if isinstance(r, dict)} | (
        {"design:" + rec["design_label"].lower()} if isinstance(rec.get("design_label"), str) else set())
    want = {_row_hash(r) for r in variants} | ({"design:" + design_label.lower()} if design_label else set())
    same_money = sorted(rec.get("budgets") or []) == sorted(budgets)
    if want > have or (want == have and not same_money):
        return None
    key, n = _plan_key(ref), len(old)
    labels = [str(r.get("label")) for r in old]
    shown = ", ".join(labels[:5]) + (f" and {n - 5} more" if n > 5 else "")
    ago = max(1, round((time.time() - rec["at"]) / 60))
    head = (f"a plan of {key} with {n} simulation{'s' if n != 1 else ''} ({shown}), quoted {ago} minute"
            f"{'s' if ago != 1 else ''} ago, is on record and has not started")
    start = f"`deploy.py start-plan {ref} --user-said-yes`"
    if want == have:
        print(f"[E_PLAN_ON_RECORD] Nothing was quoted: this exact plan is on record. {head[0].upper()}{head[1:]}.\n"
              f"  Next: if the user said yes to it in a message after it was shown, run {start} now. Never quote "
              f"it again: a quote made after their yes is one they have not answered, and the start is then "
              f"refused. If they have not seen it yet, relay that plan as it printed and end your turn.",
              file=sys.stderr)
    else:
        print(f"[E_ONE_PLAN] Nothing was quoted: {head}. One plan holds every variation: run plan once with all "
              f"--variant lines, the ones already quoted plus the new ones, however many, each replacement with its "
              f"own --replaces in the same order. It splits them into "
              f"batches of 20 itself, and one yes starts them all. Never quote a request in parts.\n"
              f"  Next: if the user said yes to that plan in a message after it was shown, run {start}. Only if "
              f"their latest message asked for a different set of versions than that plan, re-run this with "
              f"--new-request.", file=sys.stderr)
    return EXIT_CODES["refused"]


@contextlib.contextmanager
def _started_lock(ref):
    """Holds the plan record of `ref` while one start or `plan` writes it; another waits. Unlocked, two starts
    that read the record at once each wrote it back without the other's id."""
    path = _plan_record_path(ref).with_suffix(".started.lock")
    try:
        import fcntl
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    except (ImportError, OSError):
        yield
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _note_started(ref, rec, request_ids, rows_by_rid=None, stops=()):
    """Keeps the request ids a start of this plan was sent as, so a re-run reads them instead of sending them
    again and `runtime --simulation` restarts them. It adds to the ids on record now (an overlapping start's
    included) and never drops one: the runtime reads a batch whose journal it cannot read as NOT_FOUND too, and
    the id is the only way back to it. A new plan of `ref` is a new record: one quoted after this start read
    `rec` is left as it is, and only the batch record of this start is written."""
    with _started_lock(ref):
        newer = False
        with contextlib.suppress(OSError, ValueError):
            now = json.loads(_plan_record_path(ref).read_text())
            if isinstance(now, dict):
                newer, rec = now.get("at") != rec.get("at"), now
        if not newer:
            kept = [r for r in rec.get("startedBatches") or [rec.get("startedAs")] if isinstance(r, str) and r]
            ids = kept + [r for r in request_ids if r not in kept]
            started = {"startedAs": ids[0], "startedBatches": ids} if ids else {}
            with contextlib.suppress(OSError):
                _plan_record_path(ref).write_text(json.dumps(
                    {**{k: v for k, v in rec.items() if k not in ("startedAs", "startedBatches")}, **started}))
        _note_batch_started(_plan_key(ref), rows_by_rid or {}, stops)


# A batch this box started is remembered (strategy, request ids, each request's rows by hash and label, the
# simulation ids a read of it named) so a start of any of those versions can be refused while it still runs.
BATCH_RECORD_PREFIX = "started-"
BATCH_GUARD_TTL_S = 6 * 3600
DESIGN_RECORD_PREFIX = "design-"
DESIGN_RECORD_MAX = 40
DESIGN_ROW_LABEL = "as-designed"


def _batch_rows(batches, auto_first=False):
    """The rows of `batches` as label and settings; `auto_first` marks the first as the baseline row `plan`
    added itself, which keeps its row number but is never matched by the guard."""
    rows = [{"label": r.get("label"), "settings": r.get("settings") or {}} for b in batches for r in b]
    if auto_first and rows:
        rows[0]["auto"] = True
    return rows


def _auto_baseline(variants, design_label, local):
    """Whether `_plan_batches` adds its own `as-designed` row to this plan."""
    return not design_label and _plan_has_design(variants, design_label, local)


def _same_number(settings, whole):
    """`settings` with every number (never a bool) in one form: a float, or with `whole` an integral one as an
    int. The agent writes one value as `7` in one chat and `7.0` in the next; both are the same version."""
    def one(v):
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return v
        if whole:
            return int(v) if isinstance(v, int) or (math.isfinite(v) and v.is_integer()) else v
        return float(v)
    return {k: one(v) for k, v in settings.items()}


def _row_hash(row, whole=False):
    """One version: its label and settings, numbers compared by value (`7` and `7.0` are one version)."""
    settings = row.get("settings") or {}
    if isinstance(settings, dict):
        settings = _same_number(settings, whole)
    return hashlib.sha256(json.dumps([str(row.get("label")).strip().lower(), settings],
                                     sort_keys=True).encode()).hexdigest()[:16]


def _row_hashes(row):
    """Every hash a recorded row of this version may carry: the one recorded now (numbers as floats), and the
    whole-number form, which is what a record written before numbers were compared by value holds for `7`."""
    return {_row_hash(row), _row_hash(row, whole=True)}


def _batch_records_dir():
    return _pkg.strategies_root() / PLAN_RECORD_DIR


def _fresh_batch_records(key):
    """`[(path, record)]` of the batches this box started for `key` within the TTL; older records are deleted."""
    out = []
    try:
        paths = list(_batch_records_dir().glob(f"{BATCH_RECORD_PREFIX}*.json"))
    except OSError:
        return out
    for path in paths:
        try:
            rec = json.loads(path.read_text())
            fresh = isinstance(rec, dict) and time.time() - rec["at"] <= BATCH_GUARD_TTL_S
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if not fresh:
            with contextlib.suppress(OSError):
                path.unlink()
        elif rec.get("strategy") == key and isinstance(rec.get("batches"), dict):
            out.append((path, rec))
    return out


def _call_batch_key(params):
    """What names the strategy of a `call` batch, the same word `plan` keys it by."""
    for k in ("strategy", "packageDir"):
        if isinstance(params.get(k), str) and params[k].strip():
            return _plan_key(params[k])
    if isinstance(params.get("parentId"), str) and params["parentId"].strip():
        return "parent:" + params["parentId"].strip()
    return None


def _note_batch_started(key, rows_by_rid, stops=()):
    """Records that this box started these request ids (`{requestId: rows}`) of `key`; one record per start,
    joined to an earlier one that shares a request id. Best-effort."""
    rows_by_rid = {r: rows for r, rows in rows_by_rid.items() if isinstance(r, str) and rows}
    if not key or not rows_by_rid:
        return
    mine = {r: [{"hash": _row_hash(x), "label": x.get("label"), **({"auto": True} if x.get("auto") else {}),
                 **({"design": True} if not x.get("settings") else {})}
                for x in rows] for r, rows in rows_by_rid.items()}
    path, old = None, {}
    for p, rec in _fresh_batch_records(key):
        if set(rec["batches"]) & set(mine):
            path, old = p, rec
            break
    if path is None:
        digest = hashlib.sha256(f"{key}|{sorted(mine)[0]}".encode()).hexdigest()[:24]
        path = _batch_records_dir() / f"{BATCH_RECORD_PREFIX}{digest}.json"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        kept = {s["rep"]["id"]: s for s in old.get("stops", []) if isinstance(s, dict) and s.get("rep")}
        path.write_text(json.dumps({"strategy": key, "batches": {**old.get("batches", {}), **mine},
                                    "at": time.time(), "batchIds": old.get("batchIds", {}),
                                    "running": old.get("running", []),
                                    "stops": list({**{s["rep"]["id"]: s for s in stops}, **kept}.values())}))
    except OSError:
        pass


def _remember_simulation_ids(request_id, rows, batch_id=None):
    """Adds what a read of batch `request_id` named (the design row's simulation ids, the batch id) to the
    record of the batch it belongs to."""
    if not batch_id and not any(isinstance(r, dict) and r.get("simulationId") for r in rows):
        return
    try:
        paths = list(_batch_records_dir().glob(f"{BATCH_RECORD_PREFIX}*.json"))
    except OSError:
        return
    for path in paths:
        try:
            rec = json.loads(path.read_text())
            if request_id in rec.get("batches", {}):
                labels = {x.get("label") for x in rec["batches"][request_id] if x.get("auto") or x.get("design")}
                if labels:
                    design = [r["simulationId"] for r in rows if isinstance(r, dict)
                              and isinstance(r.get("simulationId"), str) and r["simulationId"]
                              and (r.get("row") or r.get("label")) in labels]
                    if design:
                        _remember_design_ids(rec.get("strategy"), design)
                if isinstance(batch_id, str) and batch_id:
                    rec["batchIds"] = {**rec.get("batchIds", {}), request_id: batch_id}
                path.write_text(json.dumps(rec))
        except (OSError, ValueError, AttributeError):
            continue


def _version(label):
    return str(label or "").strip().lower()


def _sim_batch_tag(o):
    """The batch tag in a simulation's variant name `<strategy prefix>-<batchId[6:12]>-<row number>`."""
    m = re.search(r"-([0-9a-f]{6})-\d+$", str(_cli.strategy_skill_declared(o) or "").lower())
    return m.group(1) if m else None


def _sim_of_version(o, version):
    """Whether this simulation is a book of `version`: its variant label is `<version>` (one book) or
    `<version>:<book>`."""
    s = _cli.strategy_obj(o)
    label = _version(_cli.dig(_cli.dig(_cli.dig(s, "identity"), "variant"), "label") or _cli.dig(s, "variantLabel"))
    return label == version or label.startswith(version + ":")


def _running_versions(rec, wanted, open_rows):
    """`{label: interrupted}` of the recorded versions whose hash is in `wanted` (never the auto baseline row)
    that run now, matched by version name, never by row position (a batch has one row per book). A version
    runs when a runtime row of it is still starting or its simulation is open, or when one of the user's open
    simulations of this batch carries its name. A batch whose read failed is tied through the batch id a
    read of it remembered; a version tied to nothing is not counted."""
    found = {}
    for rid, rows in rec["batches"].items():
        labels = {_version(x["label"]): x["label"] for x in rows if x["hash"] in wanted and not x.get("auto")}
        if not labels:
            continue
        r = _gw("senpi.simulations.batchStatus", {"requestId": rid}, _cli.READ_RPC_MS, _cli.READ_WALL_S)
        read = (r["payload"].get("rows") if r["kind"] == "ok" and isinstance(r["payload"], dict) else None)
        batch_id = (r["payload"].get("batchId") if read is not None else None) or (rec.get("batchIds") or {}).get(rid)
        for n, row in enumerate(read if isinstance(read, list) else [], start=1):
            v = _version(row.get("row") or row.get("label")) if isinstance(row, dict) else None
            if v not in labels or (row.get("status") != "started" and not _row_interrupted(row)):
                continue
            if row.get("phase") in BATCH_STARTING or _row_runs(row, n, batch_id, open_rows):
                found[labels[v]] = found.get(labels[v], False) or _row_interrupted(row)
        tag = batch_id[6:12].lower() if isinstance(batch_id, str) and len(batch_id) >= 12 else None
        for v, label in labels.items():
            if tag and any(_is_open(o) and _sim_batch_tag(o) == tag and _sim_of_version(o, v) for o in open_rows):
                found.setdefault(label, False)
    return found


def _started_batch_guard(key, rows, request_ids=(), again=False):
    """None to go on, else the exit code of the refusal `[E_BATCH_ALREADY_STARTED]`: a version (label and
    settings) of this start was started on this box for the same strategy in the last 6 hours and its
    simulation still runs. `again` skips it; a start sharing a request id with a recorded batch is a retry of
    it, not a second one. An unreadable list of simulations does not block."""
    if again or not key or not rows:
        return None
    mine = {h for r in rows if isinstance(r, dict) and not r.get("auto") for h in _row_hashes(r)}
    if not mine:
        return None
    records = [(p, rec) for p, rec in _fresh_batch_records(key)
               if not set(request_ids) & set(rec["batches"])
               and mine & {x["hash"] for b in rec["batches"].values() for x in b if not x.get("auto")}]
    if not records:
        return None
    open_rows = _open_simulations()
    if open_rows is None:
        print("note: the user's open simulations could not be read, so the check for versions already started "
              "did not run and this start goes on.", file=sys.stderr)
        return None
    found, rids = {}, []
    for _p, rec in records:
        runs = _running_versions(rec, mine, open_rows)
        if runs:
            for label, interrupted in runs.items():
                found[label] = found.get(label, False) or interrupted
            rids += list(rec["batches"])
    if not found:
        return None
    rids = list(dict.fromkeys(rids))
    package = key[len("parent:"):] if key.startswith("parent:") else key
    restart = (f"A row of it was reported interrupted: read `deploy.py batch-wait {rids[-1]}` and restart only "
               f"what is not running, through the same batch: `deploy.py runtime {package} --simulation "
               f"--request-id {rids[-1]}`. " if any(found.values()) else "")
    print(f"[E_BATCH_ALREADY_STARTED] Nothing was started: these versions of {key} are already running from "
          f"batch {', '.join(rids)} on this box: {', '.join(map(str, found))}.\n"
          f"  Next: {restart}Leave out the versions named here: plan again with only the others, if any. "
          f"Only if the user explicitly asks to run the same versions again alongside the running ones, re-run this with "
          f"--again.", file=sys.stderr)
    return EXIT_CODES["refused"]


def _fresh_plan(ref):
    """The plan on record for `ref` while it is fresh (PLAN_RECORD_TTL_S), else {}. Unlike a start, a copy or
    a start of several wallets is not tied to a quoted budget or to the turn the plan came in."""
    try:
        rec = json.loads(_plan_record_path(ref).read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(rec, dict) or not isinstance(rec.get("at"), (int, float)):
        return {}
    return rec if time.time() - rec["at"] <= PLAN_RECORD_TTL_S else {}


def _fork_of_exit(code, done, why, quoted):
    """The refusal for a command whose --fork-of is not the --forked-from of the plan the user saw: the fix
    is the same command with that --fork-of, never a new plan."""
    print(f"[{code}] Nothing was {done}: {why}.\n"
          f"  Next: the user saw that plan; re-run this command with --fork-of {quoted} --name \"<their words>\" "
          f"(ask what to call it when they named nothing). Never run it without --fork-of.", file=sys.stderr)
    sys.exit(EXIT_CODES["refused"])


def _copy_needs_its_plans_fork_of(a):
    """`fork <pkg> --name <label>` where <label> names a variation of the fresh plan for <pkg> and that plan
    carries --forked-from: the copy is that variation, so it records the same strategy as its parent. A copy
    under any other name is not part of the plan and is not checked."""
    rec = _fresh_plan(a.package)
    quoted = rec.get("forked_from")
    labels = {_fork.slug(v.get("label")) for v in rec.get("variants") or [] if isinstance(v, dict)} - {""}
    name = _fork.slug(a.name) if a.name else ""
    sent = a.fork_of.strip() if isinstance(a.fork_of, str) and a.fork_of.strip() else None
    if quoted and name in labels and sent != quoted:
        _fork_of_exit("INVALID_REQUEST", "written",
                      f"{a.name.strip()} is a variation of the plan for {_plan_key(a.package)}, which was quoted "
                      f"with --forked-from {quoted}, so its copy needs --fork-of {quoted}", quoted)


def _no_plan_exit(ref, budget_flag, why):
    print(f"[E_NO_PLAN] Nothing was started: {why}. A simulation starts only after the user saw it quoted "
          f"by plan and said yes.\n"
          f"  Next: run `deploy.py plan {ref}{budget_flag}` (with --design, --trades and the --variant "
          f"lines for a test plan, and --forked-from <id> for a hand-off's `Source strategy id`) if it was "
          f"not shown, relay what it prints as given, and end your turn. "
          f"After an explicit yes in their next message, re-run this command.", file=sys.stderr)
    sys.exit(EXIT_CODES["refused"])


def _batch_held(request_id):
    """`(held, r)`: True when the runtime holds batch `request_id`, False when it answered it holds none, and
    None when the read could not say (`r` is that read)."""
    r = _gw("senpi.simulations.batchStatus", {"requestId": request_id}, _cli.READ_RPC_MS, _cli.READ_WALL_S)
    if r["kind"] == "ok":
        return True, r
    if r["kind"] == "refused" and (r.get("code") == "NOT_FOUND" or re.match(r"\s*\[NOT_FOUND\]", r["message"] or "")):
        return False, r
    return None, r


def _spent_reads(key, rows, mine):
    """The reads of the batches this box recorded with these same rows at the budget of plan request `mine`:
    what a spent quote's yes started. A plan's request id ends `-<budget>-<n>`; one sent through `call` names
    no budget."""
    want = sorted(_row_hash(r) for r in rows)
    budget = mine.rsplit("-", 2)[1]
    rids = [rid for _p, rec in _fresh_batch_records(key) for rid, got in rec["batches"].items()
            if sorted(x["hash"] for x in got) == want
            and (not rid.startswith(f"plan-{key}-") or rid.rsplit("-", 2)[1] == budget)]
    return " and ".join(f"`deploy.py batch-wait {r}`" for r in dict.fromkeys(rids)) or None


def _plan_request_id(key, rec, budget, n):
    """The same plan at the same budget is the same requests, so a re-run answers the batches that started."""
    money = f"{budget:.2f}".rstrip("0").rstrip(".")   # the runtime takes [A-Za-z0-9._:-]: never "1e+06"
    return f"plan-{key}-{int(rec['at'])}-{money}-{n}"


def _quoted_after(at):
    """Whether `call` recorded a dry run after `at` (epoch seconds) that is still fresh: a later quote the
    user was shown, which a start of an earlier plan would not be."""
    now = time.time()
    for path in (_pkg.strategies_root() / PLAN_RECORD_DIR).glob("call-*.json"):
        try:
            t = json.loads(path.read_text()).get("at")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(t, (int, float)) and t > at and now - t <= CALL_QUOTE_TTL_S:
            return True
    return False


def cmd_start_plan(a):
    """Starts exactly the batches `plan` quoted, at a budget it quoted, after the user's yes. `create
    --simulation --user-said-yes` comes here too. Whether the user said yes to that quote, and whether it
    already started, is the runtime's to answer."""
    if not a.user_said_yes:
        print(f"[E_NEEDS_USER_YES] Nothing was started. Show the plan from `deploy.py plan {a.package}`, end "
              f"your turn, and re-run this with --user-said-yes after an explicit yes in their next message.",
              file=sys.stderr)
        return EXIT_CODES["refused"]
    rec = _plan_record(a.package)
    quoted_budgets = [b for b in (rec or {}).get("budgets") or [] if isinstance(b, (int, float))]
    if a.budget is None and len(quoted_budgets) > 1:
        print(f"[INVALID_REQUEST] Nothing was started: its plan offered "
              f"{', '.join(_plan_money(b) for b in quoted_budgets)}. Re-run this with --budget <the one the user "
              f"picked>; if they picked none, ask which.", file=sys.stderr)
        return EXIT_CODES["refused"]
    budget = a.budget if a.budget is not None else quoted_budgets[0] if quoted_budgets else PLAN_BUDGET_USD
    budget_flag = "" if a.budget is None else f" --budget {a.budget:g}"
    if rec is None or not isinstance(rec.get("at"), (int, float)) or (rec.get("local") and not rec.get("dir")):
        _no_plan_exit(a.package, budget_flag, "no plan was shown for it")
    if not any(abs(b - budget) < 0.005 for b in quoted_budgets):
        _no_plan_exit(a.package, budget_flag, f"its plan did not quote {_plan_money(budget)}")
    if _quoted_after(rec["at"]):
        print("[E_NO_PLAN] Nothing was started: a later quote (a `deploy.py call senpi.simulations.startBatch` "
              "dry run) was shown after this plan, so the user's yes answers that one, not this plan.\n"
              "  Next: start what that dry run quoted: send its params again unchanged through `deploy.py call "
              "senpi.simulations.startBatch` with \"dryRun\": false, \"userSaidYes\": true and a new requestId. "
              "Never start this plan for it.", file=sys.stderr)
        return EXIT_CODES["refused"]
    legs = rec.get("legs") if isinstance(rec.get("legs"), int) and not isinstance(rec.get("legs"), bool) else 1
    planned = rec.get("variants") or []
    # A plan recorded before `baseline` was quoted with the design row whenever it had no single variation:
    # it starts as it was quoted.
    baseline = rec["baseline"] if isinstance(rec.get("baseline"), bool) else bool(
        rec.get("design_label") or rec.get("local") or len(planned) != 1)
    batches = _plan_batches(planned, rec.get("design_label"), bool(rec.get("local")), legs, baseline)
    reps = _recorded_replaces(rec)
    local_dir = rec["dir"] if rec.get("local") else None
    key, k = _plan_key(a.package), len(batches)
    rids = [_plan_request_id(key, rec, budget, n) for n in range(1, k + 1)]
    # One replaced simulation stops once every batch of the plan runs; one a row, once its row's batch runs.
    stops = ([{"rep": r, "requests": [rid]} for r, rid in zip(reps, rids)] if isinstance(rec.get("replaces"), list)
             else [{"rep": reps[0], "requests": rids}] if reps else [])
    forked = {"forkedFrom": rec["forked_from"]} if rec.get("forked_from") else {}
    plan_flag = "" if abs(budget - PLAN_BUDGET_USD) < 0.005 else f" --budget {budget:g}"
    earlier = [r for r in rec.get("startedBatches") or [rec.get("startedAs")] if isinstance(r, str) and r]
    auto = baseline and not rec.get("design_label")
    begin_command_budget(START_WALL_S * k + BATCH_WAIT_BUDGET)
    try:
        refusal = _started_batch_guard(key, _batch_rows(batches, auto), rids, getattr(a, "again", False))
        if refusal is not None:
            return refusal
        if not earlier and _credits_refusal(a.package, rec, budget, budget_flag, plan_flag):
            return EXIT_CODES["refused"]
        sent, refused, unconfirmed, unsent, ids, rows_by_rid = [], [], [], [], [], {}
        for n, batch in enumerate(batches, start=1):
            rid = _plan_request_id(key, rec, budget, n)
            what = f"Batch {n} of {k} ({', '.join(str(v.get('label')) for v in batch)})"
            rows = _batch_rows([batch], auto and n == 1)
            if rid in earlier:
                held, r = _batch_held(rid)
                if _cli.is_sigkill(r["rc"]):
                    return _cli.emit_oom("  " + _cli.oom_stop(
                        f"Batch {n} of {k} and every batch after it were not sent.", "the box is out of memory"))
                if held:
                    ids.append(rid)
                    rows_by_rid[rid] = rows
                    _note_started(a.package, rec, ids, rows_by_rid, stops)
                    sent.append((what, rid, True))
                    continue
                if held is None:
                    unconfirmed.append((f"{what} was not sent again: whether it started could not be read "
                                        f"({r['message'] or r['kind']}). Read `deploy.py batch-wait {rid}` before "
                                        f"anything else; never start it again.", rid))
                    continue
            slot, tries = (None, None) if unsent else _take_start_try()
            if slot is None:
                unsent.append(f"{what} was not sent: this reply already had {START_TRIES} start tries.")
                continue
            source = _plan_batch_source(key, local_dir, _batch_parent(planned, n, reps[0]["id"] if reps else None))
            r = _gw("senpi.simulations.startBatch", {"requestId": rid, **source, "budgetUsd": budget,
                                                     "dryRun": False, "userSaidYes": True, "variants": batch,
                                                     **forked}, START_RPC_MS, START_WALL_S)
            _end_start_try(slot, r["kind"] == "refused")
            if r["kind"] not in NOT_DISPATCHED and r["kind"] != "refused":
                ids.append(rid)
                rows_by_rid[rid] = rows
                _note_started(a.package, rec, ids, rows_by_rid, stops)
            if _cli.is_sigkill(r["rc"]):
                return _cli.emit_oom("  " + _cli.oom_stop(
                    f"Whether batch {n} of {k} started is not known, and no batch after it was sent.",
                    "the box is out of memory"))
            if r["kind"] in ("refused", "budget_spent"):
                refused.append((what, r["message"] or r["kind"], rid, rows))
            elif r["kind"] != "ok":
                unconfirmed.append((f"{what}: the start was not confirmed ({r['message'] or r['kind']}). Read "
                                    f"`deploy.py batch-wait {rid}` before anything else; never start it again.", rid))
            else:
                sent.append((what, rid, False))
        tries = _start_tries()
        if unsent and not (sent or refused or unconfirmed):
            return _start_tries_spent(tries, held=True)
        codes = [EXIT_INTERNAL] * bool(unconfirmed) + [EXIT_CODES["refused"]] * bool(refused or unsent)
        wait_until = time.monotonic() + BATCH_WAIT_BUDGET
        for what, rid, before in sent:
            print(f"The plan started earlier as request {rid}." if k == 1 and before else
                  f"Started the plan as request {rid}." if k == 1 else
                  f"{what}, request {rid}{', started earlier' if before else ''}:")
            left = wait_until - time.monotonic()
            if left < _cli.READ_WALL_S + KILL_RESERVE_S:
                print(f"  Not read: this command's wait ran out. Run `deploy.py batch-wait {rid}` once.")
                codes.append(EXIT_PENDING)
                continue
            codes.append(cmd_batch_wait(argparse.Namespace(request_id=rid, budget=left, json=False)))
            if codes[-1] == _cli.EXIT_OOM:
                break
        # A spent quote is read before anything else is said: its batch may run.
        spent_by = [_spent_reads(key, rows, rid) for _w, m, rid, rows in refused
                    if re.match(r"\s*\[E_QUOTE_SPENT\]", m)]
        started = " and ".join(dict.fromkeys(r for r in spent_by if r)) or None
        spent_read = f"{_read_the_spent_start(started)}. " if spent_by else ""
        again = f"deploy.py start-plan {shlex.quote(a.package)}{budget_flag} --user-said-yes"
        if refused and not sent and not unconfirmed:
            messages = list(dict.fromkeys(m for _w, m, _r, _x in refused))
            print("\n".join((messages if k == 1 else [f"{w} was not started: {m}" for w, m, _r, _x in refused])
                            + unsent),
                  file=sys.stderr)
            first = next((m for m in messages if re.match(r"\s*\[E_QUOTE_SPENT\]", m)), messages[0])
            print("  Next: " + _next_after_refused_start(
                first, f"re-run `{again}` unchanged",
                f"run `deploy.py plan {a.package}{plan_flag}` again (with the same --variant lines)", started,
                tries), file=sys.stderr)
        else:
            for line in ([f"{w} was not started: {m}" for w, m, _r, _x in refused] + unsent
                         + [u for u, _r in unconfirmed]):
                print(line, file=sys.stderr)
            reads = " and ".join(f"`deploy.py batch-wait {r}`" for _u, r in unconfirmed)
            read_first = (f"First read {reads}: {'that batch' if len(unconfirmed) == 1 else 'those batches'} may "
                          f"still be starting, and a read is not a start. " if unconfirmed else "")
            states = ("which simulations are running, which may still be starting, which were refused (with the "
                      "reason above) and which were not sent" if unconfirmed or unsent else
                      "which simulations are running and which did not start, with the reason above")
            if refused and len(tries) >= START_TRIES:
                print(f"  Next: {read_first}{spent_read}That was try {START_TRIES} of {START_TRIES} in this reply. "
                      f"Do not start, quote or look into the ones that did not start again in this reply. Tell the "
                      f"user {states}, and that they can ask you to try the rest again "
                      f"{_tries_again_when(tries)}. End your turn.", file=sys.stderr)
            elif unsent and not refused:
                print(f"  Next: {read_first}Tell the user {states}. Do not start the rest in this reply. They can "
                      f"ask you to start it {_tries_again_when(tries)}: then re-run this same `{again}` once: it "
                      f"only reads the batches that started and sends the rest. Never run `deploy.py plan` again "
                      f"for this request or start the rest another way. End your turn.", file=sys.stderr)
            elif refused:
                print(f"  Next: {read_first}{spent_read}Tell the user {states}. To retry the ones that did not "
                      f"start, re-run this same `{again}` once: it only reads the batches that started and sends "
                      f"the rest. Never run `deploy.py plan` again for "
                      f"this request: a new plan would start them twice.", file=sys.stderr)
        code = next((c for c in (_cli.EXIT_OOM, EXIT_INTERNAL, EXIT_CODES["refused"], BATCH_NOT_STARTED,
                                 EXIT_PENDING, REPLACED_STILL_RUNNING) if c in codes), 0)
        stopped = _stopped_replaced_ids()
        for stop in stops:
            if stop["rep"]["id"] in stopped or code == REPLACED_STILL_RUNNING:
                continue
            print(f"Nothing was stopped: {_replaced_name(stop['rep'])} is still running. It stops once "
                  + " and ".join(f"`deploy.py batch-wait {r}`" for r in stop["requests"])
                  + " reads its replacement running."
                  + (f" Re-run `{again}` once: it waits for "
                     f"the started batches and stops it only when they run." if code == EXIT_PENDING else ""))
        return code
    finally:
        end_command_budget()


def _credits_refusal(ref, rec, budget, budget_flag, plan_flag):
    """True after printing `[E_CREDITS_SHORT]` when the credits left do not cover the first hour of every row
    the plan quoted at `budget` next to what ran then. simulation-service admits one simulation at a time on a
    balance that falls while the batches start, so a request that does not fit before batch 1 starts part of
    itself and bills it. An unread balance or a plan recorded with no costs starts as before."""
    cost = next((c[1:] for c in rec.get("costs") or [] if isinstance(c, list) and len(c) == 3
                 and isinstance(c[0], (int, float)) and abs(c[0] - budget) < 0.005), None)
    if cost is None:
        return False
    left = _credits_balance()
    short = _credits_short(left, *cost)
    if left is None:
        print("note: the credits left could not be read, so whether they cover this plan was not checked.",
              file=sys.stderr)
    if not short:
        return False
    running = cost[1] - sum(cost[0])
    print(f"[E_CREDITS_SHORT] Nothing was started: your {left:,.0f} credits cover the first hour of "
          f"{_fit_words(*short)}, not all {short[1]}, next to what already runs ({running:g} credits an hour). "
          f"A plan starts all of its simulations or none.\n"
          f"  Next: tell the user that in your words: they can top up credits at senpi.ai and say go again"
          + (f", or pick {short[0]} of them" if short[0] else "") + f". After a top-up and their go, re-run "
          f"`deploy.py start-plan {ref}{budget_flag} --user-said-yes` unchanged"
          + (f"; for the ones they pick, `deploy.py plan {ref}{plan_flag} --new-request` with only those "
             f"--variant lines (a copy only with its control's line), relayed, and start-plan on their yes to it"
             if short[0] else "")
          + ". Never start part of it another way.", file=sys.stderr)
    return True


NOT_DISPATCHED = ("budget_spent", "unknown_method", "cli_parse", "spawn_failed")


def _stop_replaced_once_running(rep, code, when_pending, quiet=False):
    """A replacement's stop, after its start: the replaced simulation is closed through close.py's own
    path only when `code` says the new simulation runs, so nothing of the user's stops before that."""
    if not rep:
        return code
    out = sys.stderr if quiet else sys.stdout
    if code != 0:
        print(f"Nothing was stopped: {_replaced_name(rep)} is still running."
              + (f" {when_pending}." if code == EXIT_PENDING else ""), file=out)
        return code
    import close
    print(f"The new simulation is running, so {_replaced_name(rep)} stops now:", file=out)
    try:
        with contextlib.redirect_stdout(out):
            close.main(["close.py", "--strategy-id", rep["id"], "--simulation"])
        stopped = 0
    except SystemExit as e:
        stopped = e.code or 0
    if stopped == 0:
        return 0
    if not isinstance(stopped, int):
        print(stopped, file=sys.stderr)
    print(f"The new simulation is running, and {_replaced_name(rep)} is still running: its stop failed (above). "
          f"Retry the stop: `close.py --strategy-id {rep['id']} --simulation`.", file=sys.stderr)
    return _cli.EXIT_OOM if stopped == _cli.EXIT_OOM else REPLACED_STILL_RUNNING


def cmd_resume_batch(a):
    """`runtime <package> --simulation`: sends the start of the batch that started it again, so the
    runtime restarts that batch's interrupted rows under the user's yes to it. No new yes is asked:
    the runtime re-spends that same yes for the batch's own requestId, and a new batch is not
    reachable from here."""
    rec = _plan_record(a.package) or {}
    ids = ([a.batch_request_id] if a.batch_request_id else
           [r for r in rec.get("startedBatches") or [rec.get("startedAs")] if isinstance(r, str) and r])
    if not ids:
        print(f"[E_NO_BATCH] Nothing was started: no batch started from {a.package} is recorded on this box. An "
              f"interrupted simulation restarts only through the batch that started it: re-run this with "
              f"--request-id <its requestId> (the one `deploy.py batch-wait` and the runtime's refusal name). "
              f"A simulation that never started is a new batch: `deploy.py plan {a.package}`, relayed, end your "
              f"turn, and `deploy.py start-plan {a.package} --user-said-yes` after their yes.", file=sys.stderr)
        return EXIT_CODES["refused"]
    if a.dry_run:
        for request_id in ids:
            print("planned: " + shlex.join(_cli.gateway_argv("senpi.simulations.startBatch",
                                                             {"requestId": request_id, "userSaidYes": True},
                                                             START_RPC_MS)))
        return 0
    begin_command_budget(START_WALL_S * len(ids) + BATCH_WAIT_BUDGET)
    try:
        _kind, caps = _deploy_capabilities()
        if caps is not None and caps.get("simulationBatchResume") is not True:
            reads = " and ".join(f"`deploy.py batch-wait {r}`" for r in ids)
            print(f"Nothing was started: this box's runtime cannot restart a batch's rows yet. Read the batch with "
                  f"{reads}; to restart its interrupted rows, re-run this command once the runtime is "
                  f"updated. {RUNTIME_UPDATE_STEER} Never start them another way.", file=sys.stderr)
            return EXIT_INTERNAL
        codes = []
        for request_id in ids:
            r = _gw("senpi.simulations.startBatch", {"requestId": request_id, "userSaidYes": True},
                    START_RPC_MS, START_WALL_S)
            if _cli.is_sigkill(r["rc"]):
                return _cli.emit_oom("  " + _cli.oom_stop(
                    f"Whether batch {request_id} restarted is not known, and no batch after it was sent.",
                    "the box is out of memory"))
            if r["kind"] == "refused":
                print(f"Batch {request_id}: {r['message']}\n  Nothing of it was restarted. Do what it says; never "
                      f"start it another way, and never ask the user again for this batch.", file=sys.stderr)
                codes.append(EXIT_CODES["refused"])
                continue
            if r["kind"] != "ok":
                print(f"The restart of batch {request_id} was not confirmed ({r['message'] or r['kind']}). Read "
                      f"`deploy.py batch-wait {request_id}` before anything else.", file=sys.stderr)
                codes.append(EXIT_INTERNAL)
                continue
            restarted = (r["payload"] or {}).get("restarted") if isinstance(r["payload"], dict) else None
            print(f"Restarted: {', '.join(restarted)}." if restarted else
                  f"Nothing in batch {request_id} needed a restart.")
            codes.append(cmd_batch_wait(argparse.Namespace(request_id=request_id, budget=BATCH_WAIT_BUDGET,
                                                           json=False)))
            if codes[-1] == _cli.EXIT_OOM:
                return codes[-1]
        return next((c for c in (_cli.EXIT_OOM, EXIT_INTERNAL, EXIT_CODES["refused"]) if c in codes),
                    next((c for c in codes if c), 0))
    finally:
        end_command_budget()


def _doc_value(doc, key):
    """The value one runtime.yaml has for a variation key, or _MISSING. `strategy.<k>`, `scanner.inputs.<name>`
    (or a bare input name), `entry.<path>`, `exit.<path>`, `risk.<path>`."""
    parts = key.split(".")
    if parts[:2] == ["scanner", "inputs"]:
        parts = parts[2:]
    if len(parts) == 1 or key.startswith("scanner.inputs."):
        for sc in doc.get("scanners") or []:
            inputs = sc.get("inputs") if isinstance(sc, dict) else None
            if isinstance(inputs, dict) and len(parts) == 1 and parts[0] in inputs:
                return inputs[parts[0]]
        return _MISSING
    node = doc
    for p in parts:
        if not isinstance(node, dict) or p not in node:
            return _MISSING
        node = node[p]
    return node


def _design_value(ref, key):
    """The value the design's runtime.yaml already has for a variation key, or _MISSING when the package
    is not on disk or does not name it."""
    for _book, doc in _runtime_books(ref):
        have = _doc_value(doc, key)
        if have is not _MISSING:
            return have
    return _MISSING


def _runtime_books(ref):
    """`(book, parsed runtime.yaml)` for every runtime of `ref` on disk (book = its instance dir), or []."""
    try:
        pkg_dir = Path(_pkg.resolve_pkg_dir(ref))
    except Exception:  # noqa: BLE001 — no package on disk: nothing to compare with
        return []
    books = []
    for rt in sorted(pkg_dir.glob("runtime.yaml")) + sorted(pkg_dir.glob("*/runtime.yaml")):
        try:
            doc = _pkg.yaml.safe_load(rt.read_text())
        except Exception:  # noqa: BLE001 — an unreadable runtime is validate's to report
            continue
        if isinstance(doc, dict):
            books.append((rt.parent.name, doc))
    return books


def _disk_book_values(ref, key):
    """Each book's own value for a variation key, from the files on disk: `{book: value}`."""
    out = {}
    for book, doc in _runtime_books(ref):
        have = _doc_value(doc, key)
        if have is not _MISSING:
            out[book] = have
    return out


def _listed_book_values(ref, key, cache):
    """Each book's own value for a variation key as `senpi.strategies.settings` lists it, or {}."""
    answer = _settings_answer(ref, cache)
    if answer is None:
        return {}
    wanted = {key} if key.startswith("scanner.inputs.") or "." in key else {key, f"scanner.inputs.{key}"}
    hit = lambda st: isinstance(st, dict) and (st.get("key") in wanted or wanted & set(st.get("alsoSets") or []))
    if isinstance(answer.get("settings"), list):
        for st in answer["settings"]:
            if hit(st) and isinstance(st.get("values"), dict):
                return dict(st["values"])
        return {}
    out = {}
    for inst in answer.get("instances") or []:
        if isinstance(inst, dict):
            for st in inst.get("settings") or []:
                if hit(st) and "value" in st:
                    out[str(inst.get("name") or "?")] = st["value"]
    return out


def _books_split_refusal(label, key, value, books):
    """A refusal when one value for every book would raise one book's own value and lower another's (the
    batch writes a row's settings to every book alike), else None. A value that moves every book the same
    way, or a key every book shares, is quoted."""
    nums = {b: v for b, v in books.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}
    if len(nums) < 2 or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not min(nums.values()) < value < max(nums.values()):
        return None
    each = ", ".join(f"{b} {v:g}" for b, v in nums.items())
    moves = ", ".join(f"{b} {v:g} to {value:g}" for b, v in nums.items())
    return (f"--variant {label}: each book has its own {key} ({each}), and a variation sets one value on every "
            f"book, so {key}={value:g} would move {moves}: up for one book and down for another. A "
            f"variation cannot change each book's own value (half, double, etc.) yet. Tell the user that, with "
            f"each book's value, and ask for one value for every book, below all of them or above all of them; "
            f"never describe it as changing each book's own value")


def _bare_key_paths(docs, name):
    """The full setting keys a bare name can be in these runtimes: a scanner input, a `strategy:` key,
    an entry (open action) param, or a top-level `exit:` / `risk:` key."""
    found = []
    for doc in docs:
        for sc in doc.get("scanners") or []:
            if isinstance(sc, dict) and isinstance(sc.get("inputs"), dict) and name in sc["inputs"]:
                found.append(f"scanner.inputs.{name}")
        for section in ("strategy", "exit", "risk"):
            if isinstance(doc.get(section), dict) and name in doc[section]:
                found.append(f"{section}.{name}")
        for act in doc.get("actions") or []:
            if (isinstance(act, dict) and act.get("action_type") == "OPEN_POSITION"
                    and isinstance(act.get("params"), dict) and name in act["params"]):
                found.append(f"entry.{name}")
    return list(dict.fromkeys(found))


def _full_setting_keys(ref, variant):
    """A variation's settings with each bare name (`minScore`) written as the one full key it is in the
    package on disk (`scanner.inputs.minScore`): the runtime takes a setting only by its full path. A name
    that is in several places is refused, naming them; one that is in none, or a package not on disk, is
    sent as given (the quote refuses it and plan names the full form)."""
    docs = None
    out = {}
    for key, value in variant["settings"].items():
        if "." not in key:
            docs = [doc for _b, doc in _runtime_books(ref)] if docs is None else docs
            paths = _bare_key_paths(docs, key)
            if len(paths) > 1:
                raise PlanInputError(f"--variant {variant['label']}: {key} is in more than one place in this "
                                     f"strategy ({', '.join(paths)}); name the one to change by its full key")
            if len(paths) == 1:
                key = paths[0]
        if key in out:
            raise PlanInputError(f"--variant {variant['label']}: {key} is set twice")
        out[key] = value
    return out


def _design_value_refusal(label, key, value, design_label=None):
    return (f"--variant {label}: {key} = {value!r} is already the design's own value, so it changes nothing. If "
            f"the user asked for the strategy as it is, that is the design row: '{label}|-|the strategy as it "
            f"is'; else leave that setting out; never change another setting to make it differ. If they want an "
            f"identical copy of the strategy to measure run-to-run noise, add "
            f"{_copy_label_hint(design_label or label)}; never set a key to the design's own value to make a copy")


def _listed_design_value(ref, key, cache):
    """The design's value for a variation key as `senpi.strategies.settings` lists it, for a strategy whose
    files are not on this box (the agent took its keys from `deploy.py settings` and never fetched them), or
    _MISSING. One read per plan (`cache`). A key several books list with different values has no single design
    value, so it is _MISSING; so is any read that fails or a runtime without the method: the check then does
    not run, as it did not before."""
    answer = _settings_answer(ref, cache)
    if answer is None:
        return _MISSING
    wanted = {key} if key.startswith("scanner.inputs.") or "." in key else {key, f"scanner.inputs.{key}"}
    # A linked key (the scanner's leverage input beside strategy.default_leverage) is listed once, under alsoSets.
    listed = (answer["settings"] if isinstance(answer.get("settings"), list)
              else [st for inst in answer.get("instances") or [] if isinstance(inst, dict) for st in inst.get("settings") or []])
    values = [st["value"] for st in listed
              if isinstance(st, dict) and "value" in st
              and (st.get("key") in wanted or wanted & set(st.get("alsoSets") or []))]
    if not values or any(not _same_value(values[0], other) for other in values[1:]):
        return _MISSING
    return values[0]


def _settings_answer(ref, cache):
    """`senpi.strategies.settings` for `ref`, read once per plan (`cache`), or None when it cannot be read."""
    if "answer" not in cache:
        cache["answer"] = None
        params, _note, bad = _settings_params(ref)
        if not bad:
            r = _gw(SETTINGS_METHOD, params, _cli.READ_RPC_MS, _cli.READ_WALL_S)
            payload = r["payload"] if r["kind"] == "ok" and isinstance(r["payload"], dict) else None
            if payload is not None and payload.get("ok") is not False:
                answer = payload.get("answer", payload)
                if _settings_readable(answer):
                    cache["answer"] = answer
    return cache["answer"]


def _same_value(a, b):
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(float(a) - float(b)) < 1e-9
    return a == b


def _simulation_flag(p):
    p.add_argument("--simulation", action="store_true",
                   help="Run the package as a simulation: simulated money, no real funds move. With create, "
                        "it starts the batch `deploy.py plan` quoted, as start-plan does; with runtime, it "
                        "restarts the interrupted rows of the batch that started it, under the user's yes to "
                        "that batch (no new yes).")
    p.add_argument("--user-said-yes", dest="user_said_yes", action="store_true",
                   help="With --simulation: the user saw the cost in this chat and said yes. Without it, "
                        "--simulation starts nothing.")


def _refuse_simulation_dry_run(a):
    if not (getattr(a, "simulation", False) and getattr(a, "dry_run", False)):
        return
    budget = "" if a.budget is None else f" --budget {a.budget:g}"
    fork_of = getattr(a, "fork_of", None)
    fork_of = fork_of.strip() if isinstance(fork_of, str) and fork_of.strip() else None
    print(f"[E_QUOTE_WITH_PLAN] Nothing was quoted or started: a simulation is quoted by `deploy.py plan`, so "
          f"the user's yes to that quote starts what it showed.\n  Next: `deploy.py plan {a.package}{budget}"
          f"{f' --forked-from {fork_of}' if fork_of else ''}`, relayed as given; end your turn; on their yes, "
          f"`deploy.py {a.cmd} {a.package}{budget} --simulation --user-said-yes"
          f"{f' --fork-of {fork_of}' if fork_of else ''}"
          f"{_lineage_flags(None)}`.",
          file=sys.stderr)
    sys.exit(EXIT_CODES["refused"])


def _simulation_waits_for_the_yes(a):
    """A simulation bills credits from its start, so the start needs the user's yes to the cost. A skill
    rule alone did not hold: an agent whose cost quote failed started one through this command."""
    if not getattr(a, "simulation", False) or getattr(a, "user_said_yes", False) or getattr(a, "dry_run", False):
        return
    print(f"[E_NEEDS_USER_YES] Nothing was started. A simulation bills credits by the hour from its start, so it "
          f"starts only after the user has seen its cost in this chat and said yes.\n"
          f"  If they have not said yes to it: run `deploy.py plan {getattr(a, 'package', '<package>')}` and relay "
          f"what it prints as given, and end your turn. When it could not quote, nothing can start: say so. "
          f"A failed or refused cost quote is never a reason to start without it.\n"
          f"  After their yes: re-run this exact command with --user-said-yes.", file=sys.stderr)
    sys.exit(EXIT_CODES["refused"])


def _main(argv):
    ap = argparse.ArgumentParser(
        description="Deploy a strategy package via the runtime's deploy verb (gateway method `senpi.deploy.start`).")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("package", help="Strategy id (e.g. spider) or package dir (strategies/spider).")
        p.add_argument("--ref", default=None, help="Branch/ref to fetch the package from if not on disk.")
        p.add_argument("--json", action="store_true")

    pc = sub.add_parser("create", help="Run the deploy: create + fund the wallet(s), install, observe a tick.")
    common(pc)
    pc.add_argument("--budget", type=float, default=None, help="Total USDC split across wallets by funding_share.")
    pc.add_argument("--max-wait", type=int, default=None,
                    help=f"Seconds the JOB waits for wallets to reach ACTIVE, forwarded to the "
                         f"verb (default {DEFAULT_MAX_WAIT} — the verb's own). An explicit value "
                         f"is also how long this script polls.")
    pc.add_argument("--decision-model", default=None, help="Bare model name (only for a decision_mode: llm action).")
    pc.add_argument("--tick-wait", type=int, default=None,
                    help="Seconds the job waits to observe one verified scanner tick (0 skips).")
    pc.add_argument("--dry-run", action="store_true")
    _simulation_flag(pc)
    pc.add_argument("--again", action="store_true",
                    help="Skip the check for a simulation batch of these same versions already running. Only for when the user "
                            "explicitly asks to run the same versions again alongside the running ones.")
    pc.add_argument("--from-simulation", dest="from_simulation", default=None, metavar="SIMULATION_ID",
                    help="Take a simulation live: deploy this package live and keep that simulation's group, "
                         "variant and settings. Not with --simulation.")
    _ownership_flags(pc)
    _fork_of_flag(pc)

    pr = sub.add_parser("runtime", help="Resume/complete the same deploy (installs the runtime(s)).")
    common(pr)
    pr.add_argument("--budget", type=float, default=None, help="Only needed if a wallet still has to be created.")
    pr.add_argument("--max-wait", type=int, default=None,
                    help=f"Seconds the JOB waits for wallets to reach ACTIVE, forwarded to the "
                         f"verb (default {DEFAULT_MAX_WAIT} — the verb's own). An explicit value "
                         f"is also how long this script polls.")
    pr.add_argument("--decision-model", default=None, help="Bare model name (only for a decision_mode: llm action).")
    pr.add_argument("--tick-wait", type=int, default=None,
                    help="Seconds the job waits to observe one verified scanner tick (0 skips).")
    pr.add_argument("--dry-run", action="store_true")
    _simulation_flag(pr)
    pr.add_argument("--request-id", dest="batch_request_id", default=None,
                    help="With --simulation: the requestId of the batch to restart. Default: the one "
                         "start-plan recorded for this package.")
    _ownership_flags(pr)

    # `fork` makes the user's copy of a template and stops there — no money, nothing installed. It is
    # what `create <template> --owner` runs first; on its own it lets the agent move levers on the fork
    # (the normal edit path) before funding it.
    pf = sub.add_parser("fork", help="Make the user's copy of a template under the durable root (<owner>-<template>, or "
                                     "--name <their words>): id, catalog.name, runtime name/group/description rewritten, "
                                     "forked_from recorded. No money moves, nothing is installed.")
    common(pf)
    _ownership_flags(pf)
    _fork_of_flag(pf)

    # `verify` is the READ-ONLY check. NONE of the deploy flags does anything here — a check that
    # honours `--budget` is a check that can fund a wallet, which is exactly the trap this command is
    # not, and `--max-wait`/`--tick-wait`/`--dry-run` are meaningless with no job to run or plan. They
    # are still ACCEPTED, and ignored with a warning: rejecting them exits 2, which the taught D-12
    # map reads as "refused" (see OBSOLETE_VERIFY_FLAGS). Hidden from `--help` — the help text is the
    # CURRENT contract, and an accepted-but-dead flag advertised there would read as a live one.
    pv = sub.add_parser("verify",
                        help="READ-ONLY check: is <id> live? (strategy + runtime + health; deploys nothing)")
    common(pv)
    for flag in OBSOLETE_VERIFY_FLAGS:
        kw = ({"action": "store_true"} if flag == "--dry-run"
              # Untyped and unvalidated: the value is consumed only so it can never be read as the
              # package positional, and then dropped. `--budget nonsense` is ignored like any other.
              else {"default": None, "metavar": "IGNORED"})
        pv.add_argument(flag, dest=_obsolete_dest(flag), help=argparse.SUPPRESS, **kw)

    # `status` reports the agent's LAST deploy job — one record, not package-addressed — so it needs
    # no package and never resolves (or fetches) one. An id may still be given: it is checked against
    # the job, so a mismatch refuses instead of printing another package's verdict under it.
    sub.add_parser("where", help="Print the durable strategies root — where fetched packages and forks live "
                                  "(SENPI_STRATEGIES_DIR > $OPENCLAW_WORKSPACE_DIR/strategies > /data/workspace/strategies).")
    ps = sub.add_parser("status", help="Show the last deploy job for this agent.")
    ps.add_argument("package", nargs="?", default=None,
                    help="Optional: the package you expect this job to be. A mismatch is refused.")
    ps.add_argument("--json", action="store_true")
    ps.add_argument("--request-id", dest="by_request_id", default=None, metavar="R",
                    help="Read the START sent with request id R (dpl-req-…) instead of the last job: its "
                         "job, else whether it is still running its checks or was refused.")
    ps.add_argument("--deploy-id", dest="deploy_id", default=None, metavar="J",
                    help="With --request-id and --attempt: the job that START was answered with, read by its id "
                         "when the runtime kept no record of the attempt (read-only).")
    ps.add_argument("--attempt", dest="attempt", default=None, metavar="A",
                    help="With --request-id: that START's own attempt id (att-…, as its follow-up line "
                         "gives it). Only a record or job carrying A answers for it.")
    # Accepted but never advertised: `status` fetches nothing, so --ref selects nothing. Taking it here
    # buys the refusal below — argparse's own "unrecognized arguments" exits 2, which this wrapper's map
    # reads as "the deploy was refused, nothing created".
    ps.add_argument("--ref", default=None, help=argparse.SUPPRESS)

    pval = sub.add_parser("validate",
                          help="Preflight: is the package structurally deploy-ready? (structure + render — no money moved, nothing installed; a bare catalog id IS fetched to disk)")
    common(pval)

    # `update` is the in-place edit path: the same preflight as `create`, then `senpi
    # update`. Plans by default; `--apply` commits. It fetches nothing (it applies the package you
    # EDITED) and it can never delete, create, fund or close — see `cmd_update`.
    pu = sub.add_parser("update",
                        help="Apply an edit to a LIVE strategy IN PLACE via `senpi update` — plans by default, --apply commits. Never closes or re-creates anything.")
    pu.add_argument("package", help="The edited package: its directory, or an id already on disk. Fetches nothing.")
    pu.add_argument("--id", dest="runtime_id", default=None,
                    help="Runtime to update (<id>-<instance>). Required on a multi-instance package; implied on a one-instance one.")
    pu.add_argument("--address", default=None, help="Alternative to --id (one-instance packages only).")
    pu.add_argument("--apply", action="store_true",
                    help="Commit the change. Needs a PASS proof in the instance dir (senpi validate <dir>). Without it: plan only.")
    pu.add_argument("--code-only", dest="code_only", action="store_true",
                    help="Assert only scanner code changed; the verb refuses if the recipe moved too.")
    pu.add_argument("--json", action="store_true", help="The verb's report as one JSON document on stdout.")

    pcall = sub.add_parser("call", help="Call one runtime method through the gateway (works in plugin and daemon mode): "
                                         + ", ".join(CALL_METHODS) + ". Prints the answer as JSON.")
    pcall.add_argument("method", help="One of: " + ", ".join(CALL_METHODS))
    pcall.add_argument("--params", default="{}", help="The method's params, a JSON object.")
    pcall.add_argument("--again", action="store_true",
                       help="Skip the check for a batch of these same versions already running. Only for when the user "
                            "explicitly asks to run the same versions again alongside the running ones.")

    pset = sub.add_parser("settings", help="READ-ONLY: list the keys a variation may change, with each one's value "
                                           "and whether it needs its own check (senpi.strategies.settings).")
    pset.add_argument("target", help="Catalog id, simulation-<id>, or a package dir.")
    pset.add_argument("--json", action="store_true", help="Print the runtime's answer as JSON.")

    pbw = sub.add_parser("batch-wait",
                         help="READ-ONLY: wait for a started simulation batch (senpi.simulations.batchStatus) "
                              "until no row is still starting, then print each row. Starts nothing.")
    pbw.add_argument("request_id", metavar="requestId", help="The requestId the batch was started with.")
    pbw.add_argument("--budget", type=int, default=BATCH_WAIT_BUDGET,
                     help=f"Seconds to wait at most (default {BATCH_WAIT_BUDGET}).")
    pbw.add_argument("--json", action="store_true")

    psp = sub.add_parser("start-plan",
                         help="Start exactly the batch `deploy.py plan` quoted, after the user's yes in their "
                              "next message. `create <package> --simulation --user-said-yes` does the same.")
    psp.add_argument("package", help="What the plan quoted: a catalog id (e.g. hawk) or the user's package dir.")
    psp.add_argument("--budget", type=float, default=None,
                     help="The budget they picked, when the plan offered choices. Default: the one it quoted.")
    psp.add_argument("--user-said-yes", dest="user_said_yes", action="store_true",
                     help="The user said an explicit yes to the plan in a message after it was shown.")
    psp.add_argument("--again", action="store_true",
                     help="Skip the check for a batch of these same versions already running. Only for when the user "
                            "explicitly asks to run the same versions again alongside the running ones.")

    pp = sub.add_parser("plan",
                        help="READ-ONLY: quote a strategy and its variations (up to 99) as simulations "
                             "and print the test plan to relay as given. Starts nothing.")
    pp.add_argument("package", help="Catalog id (e.g. hawk) or the package dir the user's strategy lives in.")
    pp.add_argument("--design", default=None, help="The strategy as designed, in one plain sentence (required with --variant).")
    pp.add_argument("--trades", default=None, help="How often it should trade, in plain words (required with --variant).")
    pp.add_argument("--variant", action="append", metavar="LABEL|KEY=VALUE[;KEY=VALUE]|WHAT IT TESTS",
                    help="One variation: a label, every setting it changes (';' between them), and what it "
                         "tests. Three to ten, by how much the design left open.")
    pp.add_argument("--budget", type=float, default=None, help="The budget the user named, in USD.")
    pp.add_argument("--budget-choices", default=None,
                    help="Two to four budgets to offer as choices (e.g. 100,500,1000), each quoted.")
    pp.add_argument("--name", default=None, help="The strategy's name as the user knows it.")
    pp.add_argument("--replaces", action="append", default=None, metavar="SIMULATION_ID",
                    help="The running simulation this one replaces: start-plan stops it only once the new one runs. "
                         "One per --variant, in the same order, when each version replaces its own simulation "
                         "(both books of a strategy: two --variant lines, each with its book's --replaces).")
    pp.add_argument("--again", action="store_true",
                    help="Skip the check for a batch of these same versions already running. Only for when the user "
                            "explicitly asks to run the same versions again alongside the running ones.")
    pp.add_argument("--new-request", dest="new_request", action="store_true",
                    help="Replace a plan of this package that has not started. Only when the user's latest "
                         "message asked for a different set of versions than that plan.")
    pp.add_argument("--or-live", dest="or_live", action="store_true",
                    help="Only when the test is your proposal and the user has said neither simulate nor live: "
                         "the plan then closes \"Simulate these first, or take it live as it is now?\". Without "
                         "it a test plan closes \"Start them?\": a user who asked for simulations has chosen.")
    pp.add_argument("--forked-from", dest="forked_from", default=None, metavar="STRATEGY_ID",
                    help="The hand-off's `Source strategy id`: the batch's forkedFrom, so every variation records "
                         "that strategy as its parent. start-plan sends what the plan recorded.")

    a = ap.parse_args(argv[1:])

    variant, batch =getattr(a, "variant_of", None), getattr(a, "batch", None)
    problem = (None if variant is None and batch is None else
               "--variant-of needs --simulation" if variant is not None and not a.simulation else
               "--variant-of cannot be combined with --from-simulation"
               if variant is not None and getattr(a, "from_simulation", None) else
               f"--variant-of: {variant!r} is not a simulation id (expected simulation-<uuid>, as `strategy_list` shows it)"
               if variant is not None and not _SIMULATION_ID_SHAPE.match(variant) else
               "--batch needs --variant-of" if variant is None else
               "--variant-of needs --batch <id>, one id shared by every variation started together "
               "(a batch holds at most 20 simulations)" if batch is None else
               f"--batch: {batch!r} is not a batch id (1-100 characters of A-Z a-z 0-9 _ -)"
               if batch is not None and not _BATCH_ID_SHAPE.match(batch) else None)
    if problem:
        print(f"[INVALID_REQUEST] {problem}. Nothing was started.", file=sys.stderr)
        sys.exit(EXIT_CODES["refused"])

    if getattr(a, "fork_of", None) is not None and not (a.name and a.name.strip()):
        print("[INVALID_REQUEST] --fork-of needs --name: a copy started from a running strategy gets a name of "
              "its own. Ask what to call it and pass --name \"<their words>\". Nothing was written.", file=sys.stderr)
        sys.exit(EXIT_CODES["refused"])

    src = getattr(a, "from_simulation", None)
    if src is not None:
        problem = ("it starts a LIVE deploy, so it cannot be combined with --simulation"
                   if a.simulation else
                   None if _SIMULATION_ID_SHAPE.match(src) else
                   f"{src!r} is not a simulation id (expected simulation-<uuid>, as `strategy_list` shows it)")
        if problem:
            print(f"[INVALID_REQUEST] --from-simulation: {problem}. Nothing was started.", file=sys.stderr)
            sys.exit(EXIT_CODES["refused"])
    if a.cmd == "runtime" and a.simulation:
        sys.exit(cmd_resume_batch(a))
    if a.cmd == "create":
        _refuse_simulation_dry_run(a)
        _simulation_waits_for_the_yes(a)
    if a.cmd == "create" and a.simulation and not a.dry_run:
        sys.exit(cmd_start_plan(a))

    # `where` answers one question — the durable strategies root, the only directory a fork or a
    # fetched package may be written to — and takes no flags, so it is answered before the flag-
    # reading code below (which assumes every other verb declared --json).
    if a.cmd == "where":
        print(_pkg.strategies_root())
        return 0
    if a.cmd == "call":
        sys.exit(cmd_call(a))
    if a.cmd == "settings":
        sys.exit(cmd_settings(a))
    if a.cmd == "batch-wait":
        sys.exit(cmd_batch_wait(a))
    if a.cmd == "start-plan":
        sys.exit(cmd_start_plan(a))
    if a.cmd == "plan":
        sys.exit(cmd_plan(a))

    log = (lambda m: None) if a.json else (lambda m: print(m))

    if a.cmd in ("create", "runtime") and not getattr(a, "dry_run", False):
        # ONE budget for the whole command (K2), started before the package fetch so it counts too.
        begin_command_budget((POLL_BUDGET if a.max_wait is None else a.max_wait) + START_RESERVE_S)

    if getattr(a, "dry_run", False) and a.json:
        # `--dry-run` prints the PLANNED command as prose; there is no JSON rendering of a plan. The
        # two flags together used to print the prose line and no document at all, so a caller parsing
        # stdout got nothing — and the only fix that keeps the promise is refusing, not inventing a
        # shape. (A structured plan is the verb's `deploy --plan --json` work, not this wrapper's.)
        print(f"error: `--dry-run --json` is not a combination this command can answer — --dry-run "
              f"renders the planned `senpi call {_start_method(a)}` line as PROSE, and there is no JSON "
              f"rendering of a plan. NOTHING WAS STARTED, planned or resolved here.\n"
              f"  The plan (read-only, nothing runs):  python3 {Path(__file__).name} {a.cmd} "
              f"{a.package}{_simulation_sfx(a)} … --dry-run\n"
              f"  A JSON report needs a REAL run:      drop --dry-run"
              f"{' and keep --simulation' if getattr(a, 'simulation', False) else ''} — that RUNS THE DEPLOY VERB "
              f"(creates + funds wallets, installs, starts trading) and its report is what --json "
              f"renders.", file=sys.stderr)
        sys.exit(EXIT_INTERNAL)

    # `status` reports the agent's last deploy JOB, which has nothing to do with the package on
    # disk — so it must not resolve (and possibly remote-fetch) a package just to print a snapshot.
    if a.cmd == "status":
        if a.ref:
            print(f"error: `status` reads this agent's deploy-job record — it resolves and fetches no "
                  f"package, so --ref selects nothing. Nothing was read; re-run without it:\n"
                  f"  python3 {Path(__file__).name} status [<id>]", file=sys.stderr)
            sys.exit(EXIT_INTERNAL)
        if a.deploy_id is not None and (a.by_request_id is None or a.attempt is None):
            print(f"error: --deploy-id is the fallback of one START's exact read, so it needs --request-id and "
                  f"--attempt too (the follow-up line gives all three). Alone it would read the agent's last job. "
                  f"Nothing was read.", file=sys.stderr)
            sys.exit(EXIT_INTERNAL)
        if a.attempt is not None and a.by_request_id is None:
            print(f"error: --attempt names one START of a request id, so it needs --request-id too (both are on "
                  f"the START's follow-up line). Without it this would read the agent's last job, whatever it "
                  f"is. Nothing was read.", file=sys.stderr)
            sys.exit(EXIT_INTERNAL)
        if a.by_request_id is not None:
            sys.exit(status_by_request_id(a.by_request_id, a.package, a.json, a.attempt, a.deploy_id))
        snap, tail, no_job = read_status(None)
        if snap is None:
            # No snapshot came back at all. That is the verb's `[NOT_FOUND]` (no deploy has ever run
            # here — and that refusal carries its own start command) or a status read that failed;
            # this wrapper cannot tell them apart, so it relays the verb's words rather than
            # asserting an absence. It used to compose "No deploy job recorded … Start one: create
            # <id> --budget <usd>" for every non-live job, steering at a FUNDED deploy while a job
            # was running or had just been refused.
            print(tail or "senpi.deploy.status returned no snapshot and no error text.",
                  file=sys.stderr)
            if no_job:
                print("  The gateway answered that no deploy job has ever run on this agent, so there "
                      "is no job to report.", file=sys.stderr)
            elif tail.startswith("senpi.deploy.status: unknown_method:"):
                # The gateway DID answer: this box's plugin has no such method. Re-running cannot
                # change that; the cure is the plugin update, as on START.
                print("  The gateway answered, but this box's runtime plugin has no "
                      "`senpi.deploy.status` method: it predates the deploy verb, usually a wedged "
                      "self-update. Whether a deploy job is running is NOT known from here.\n"
                      "  " + RUNTIME_UPDATE_STEER + " Do not run create meanwhile: a job may be "
                      "running.", file=sys.stderr)
            elif tail.startswith("senpi.deploy.status: spawn_failed:"):
                print("  Neither `senpi` nor `openclaw` could be started on this host, so nothing was "
                      "read. Run this command on the agent's own box, where the runtime runs.",
                      file=sys.stderr)
            elif _cli.sigkilled(tail):
                sys.exit(_cli.emit_oom("  " + _cli.oom_stop(
                    "No deploy state was read here, so nothing about any deploy is reported — a job "
                    "may still be running, so do not run create meanwhile.",
                    "the box is out of memory and the deploy's state is unknown"), a.json, {}))
            else:
                print("  No deploy state was read here, so nothing about any deploy is reported — a "
                      "job may still be running. Re-run this command; if it keeps failing, the "
                      "gateway is not answering.", file=sys.stderr)
            sys.exit(EXIT_INTERNAL)
        check_status_package(a.package, snap)
        resolve_seen_request(snap)
        print_status(None, a.json, snap)
        sys.exit(exit_code_for(snap))

    # `verify` reads the package only for its instance list — it deploys nothing, so the pre-deploy
    # structural gate (whose whole job is to refuse BEFORE money moves) has nothing to protect here,
    # and refusing a read-only check over a render error would just hide the live state being asked
    # about. It also resolves LOCALLY: `ensure_pkg` would fetch a bare catalog id from the remote and
    # WRITE it under the durable strategies root — a network+disk side effect from a command that
    # promises nothing was changed.
    if a.cmd == "verify":
        warn_obsolete_verify_flags(a)
        if a.ref:
            print(f"note: `verify` resolves the package on disk and fetches nothing, so --ref selected "
                  f"nothing.", file=sys.stderr)
        try:
            pkg = local_pkg(a.package)
        except _pkg.BadPackage as e:
            # The package is HERE but unmodellable (bad YAML, no id, no instances). That is an
            # unreadable surface like any other — and the one surface whose failure used to escape
            # as a raw traceback with an EMPTY stdout, so a `--json` caller parsed nothing at all.
            sid = Path(a.package).name
            sys.exit(_verify_unreadable(sid, [
                f"{_pkg.resolve_pkg_dir(a.package) / 'strategy.yaml'} could not be read as a "
                f"package, so this check has no instance list to check against: {e}"], a.json,
                tail=(f"  Nothing was read or changed, and this says nothing about whether {sid} is "
                      f"live. Retrying answers nothing — the file has to parse:\n"
                      f"    Fix the strategy.yaml named above, then re-run this check.\n"
                      f"    python3 {Path(__file__).with_name('status.py').name}   # read-only: "
                      f"everything actually live on this agent, whatever it is named")))
        if pkg is None:
            sid = Path(a.package).name
            status_py = Path(__file__).with_name('status.py').name
            sys.exit(_verify_unreadable(sid, [
                f"{a.package!r} is not on disk here (tried {a.package!r}, "
                f"{_pkg.strategies_root() / sid}, and 'strategies/{sid}' relative to the current "
                f"directory), so this check has no instance list to check against — and it does not "
                f"fetch: a read-only check must not download and write a package"], a.json,
                tail=(f"  Nothing was read, downloaded or changed. Retrying answers nothing — the "
                      f"package has to be here:\n"
                      f"    python3 {status_py}   # read-only: everything actually live on this "
                      f"agent, whatever it is named\n"
                      f"    python3 {Path(__file__).name} verify <dir>   # if you have the package "
                      f"locally, pass its DIRECTORY\n"
                      f"  (`create`/`runtime` DO fetch a bare catalog id, and so does `validate` — "
                      f"this check is the one that does not.)")))
        sys.exit(cmd_verify(pkg, a))

    if a.cmd == "update":
        sys.exit(cmd_update(a))

    uploaded, strategy = None, a.package
    if a.cmd == "create" and src is not None:
        local = _pkg.resolve_pkg_dir(a.package)
        if not ((local / "strategy.yaml").is_file() and _in_durable_root(local)):
            uploaded, strategy = take_live_source(a.package, src, log)
    pkg = uploaded or ensure_pkg(strategy, a.ref, log)

    if a.cmd == "fork":
        _copy_needs_its_plans_fork_of(a)
        sys.exit(cmd_fork(pkg, a, log))
    if a.cmd in ("create", "runtime") and uploaded is None:
        pkg = _fork_for_deploy(pkg, a, log)
        refusal = outside_durable_root(pkg, a.cmd, getattr(a, "simulation", False),
                                       from_simulation=getattr(a, "from_simulation", None))
        if refusal:
            print(refusal, file=sys.stderr)
            sys.exit(EXIT_CODES["refused"])

    # `validate` is the standalone preflight — no money moves and nothing is installed, but it is not
    # side-effect-free: `ensure_pkg` above fetches a bare catalog id and writes it under the durable
    # strategies root. The action subcommands run the SAME full check before the verb touches money.
    gate = full_validate(pkg)
    if a.cmd == "validate":
        # `validate` also REPORTS the live universe (the verb enforces it; this saves a deploy
        # round-trip). A dead name is an error like any other; an unreadable instrument list is a
        # note that never changes the exit code — it is not this command's invariant to hold.
        u_errors, u_note = universe_report(pkg)
        errors = gate + u_errors
        proofs = proof_state(pkg)
        unproven = [(n, d) for n, s, d in proofs if s == "no_proof"]
        if a.json:
            print(json.dumps({"status": "valid" if not errors else "invalid", "id": pkg.id,
                              "errors": errors, "proof": {n: s for n, s, _ in proofs},
                              **({"note": u_note} if u_note else {})}))
        else:
            # The note rides EVERY verdict, not just the clean one: it says a check did not run,
            # which is as true of an otherwise-invalid package as of a green one.
            if u_note:
                print(f"note: {u_note}", file=sys.stderr)
            if errors:
                print(f"✗ {pkg.id}: {len(errors)} issue(s) to fix before deploy:", file=sys.stderr)
                for e in errors:
                    print(f"    - {e}", file=sys.stderr)
            else:
                proven = ", ".join(f"{n} ✓" for n, s, _ in proofs if s == "proven")
                print(f"✓ {pkg.id}: structurally deploy-ready ({len(pkg.instances)} instance(s))"
                      + (f" — proven: {proven}" if proven else ""))
                print(f"next: unless they asked for live, propose the test plan: `deploy.py plan {a.package} "
                      f"--design \"<one sentence>\" --trades \"<how often>\" --variant \"<label>|<key>=<value>|"
                      f"<what it tests>\"` (3-10, by how much the design left open; every setting each changes, ';' between them), relayed as given. No deposit is needed "
                      f"to simulate.")
            # The proof gate is the runtime's, and it refuses PRE-MONEY. Naming it here is the whole
            # point: an unproven instance makes the NEXT command fail, not this one.
            for name, d in unproven:
                print(f"  {name}: NO PROOF — `senpi validate {d}` must PASS before "
                      f"`create` will fund this package", file=sys.stderr)
        sys.exit(EXIT_CODES["refused"] if errors else 0)
    if gate:
        # A gate said no and nothing was created past it — D-12's 2, the same code the verb's own
        # refusals carry. It exited 1, which is this wrapper's "the question could not be answered"
        # class: an agent reading that is taught the job may well be running (go read `deploy
        # status`) and that a retry is worth a try. Neither is true of a deterministic package error.
        print(f"✗ {pkg.id}: {len(gate)} issue(s) to fix before deploy — nothing was started:",
              file=sys.stderr)
        for e in gate:
            print(f"    - {e}", file=sys.stderr)
        sys.exit(EXIT_CODES["refused"])

    # An EXPLICIT --max-wait is the caller's answer to BOTH clocks: it is forwarded to the verb and
    # it is how long this script polls — a shorter one has to return sooner, a larger one is honoured
    # because the caller asked for it by name. Unset: the verb's own default is forwarded, and polling
    # keeps its own short budget.
    #
    # The whole command, the stale-proof repair (`poll₁ + validate + poll₂`, see `run_deploy`)
    # included, runs inside the ONE command budget begun above: each call gets what is left of it.
    # If the harness does kill the call, the repair note is already on stderr BEFORE validate runs,
    # so a killed wrapper still says what it was doing and that nothing was created; the detached
    # job, as ever, is read back with `python3 deploy.py status`.
    a.poll_budget = POLL_BUDGET if a.max_wait is None else a.max_wait
    if a.max_wait is None:
        a.max_wait = DEFAULT_MAX_WAIT
    # K2: send a request id on START only when this runtime says it honours one.
    a.request_ids = (not getattr(a, "dry_run", False)) and start_request_ids_supported(log, a.json)

    sys.exit(run_deploy(pkg, a, log))


def main(argv):
    try:
        return _main(argv)
    finally:
        end_command_budget()


if __name__ == "__main__":
    # OpenClaw reads exec output through a pipe; flushed lines survive an exec killed at its limit.
    sys.stdout.reconfigure(line_buffering=True)
    main(sys.argv)
