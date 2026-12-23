#!/usr/bin/env python3
"""Close a strategy PACKAGE — stop the runtime(s), TRIGGER strategy_close, return immediately.

  python3 close.py <id> [--instance <name>] [--dry-run] [--json]
  python3 close.py --all --expect <N>                        # close EVERY open strategy and simulation + delete their runtimes
                                                                # (refuses, closing nothing, unless N = the rows it acts on)
  python3 close.py --strategy-id <id> | --address <wallet>    # a wallet with NO package (unattributed
                                                                # or app-created) — <id>/--all only resolve a package
  python3 close.py <id> --simulation                         # the same, for simulations only (any form above)
  python3 close.py <id> --live                               # live only, though the package also has a simulation
  python3 close.py <uploaded id>                             # uploaded code: no package here, found by attribution

Does NOT wait for the on-chain flatten — it hands off to the agent to poll. Per strategy (discovered
from strategy_list by attribution skillName == manifest id, or directly by strategyId/wallet for
--strategy-id/--address; sid + wallet read from the strategy record, not the runtime, so orphans
close too):
  1. STOP    — gateway `senpi.deleteRuntime` (if a runtime is live), confirm gone from
               `senpi.listRuntimes`. An unreadable inventory refuses the whole run: nothing is closed.
               Nothing live but an unanswered deploy START whose job may still run also refuses.
  2. TRIGGER — submit MCP strategy_close(<strategyId>) — flattens ALL positions + closes the strategy
               (returns funds). Submit only; no poll.
  An open SIMULATION goes the other way round, 2 then 1: a run cut short must never leave a simulation
  running, and billing, with no runtime.
  → reports `closing`. strategy_close is async, so POLL by re-running `close.py <id>`: it's idempotent
    (runtime already gone → skip; status already closing/closed → skip re-submit) and reports `closed`
    once the strategy leaves the active set.
A strategy already terminal (closed in the app, or by a raw strategy_close) whose runtime still runs gets
step 1 only: when <id> or --all finds nothing live, close.py deletes the runtime of every terminal
strategy whose wallet no open strategy uses, then reports `closed`. strategy_close is never re-sent.

--instance scopes which instance(s) to close; --dry-run prints the plan with no side effects.
--strategy-id/--address are mutually exclusive with <id>/--all/--instance/--ref and with each other.
--simulation reads and closes simulations only (`strategy_list {simulation: true}`); --live, live strategies only.
Plain --all closes both. Any other run without --simulation reads live strategies only. When a plain --all cannot
close the simulations (unreadable, or simulations switched off), it still closes the live strategies, says the
simulations were NOT closed, and exits 2.
A plain `close.py <id>` that finds live strategies refuses, closing nothing, when the same package also has an
open simulation (or the simulation read is unknown): name `--live` or `--simulation` to say which.
Exit: 0 done · 2 failed/partial/refused · 1 error · `_cli.EXIT_OOM` (9) a call was SIGKILLed (out of
memory): the killed instance sends nothing more, and `--json` carries `oom: true`. In a parallel
close nothing is cancelled: the other workers run their own close to the end (delete retry, re-read,
strategy_close) and queued instances still start. Close is the safe direction, and each instance
reports its own outcome.
"""
# Copyright 2026 Senpi (https://senpi.ai) — Apache-2.0
import argparse
import json
import shlex
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _cli  # noqa: E402
import _fetch  # noqa: E402
import _fork  # noqa: E402
import _journal  # noqa: E402
import _pkg  # noqa: E402
from mcp_client import MCPClient, MCPError  # noqa: E402

SUBMIT_TIMEOUT = 60        # HTTP timeout for the strategy_close submit
# Alias, not a local copy: a separately-maintained tuple here once omitted FAILED, so a FAILED row
# matched neither this early-return nor the ACTIVE submit condition below and fell through to
# reporting "closing" having done nothing — a terminal strategy misreported as freshly triggered.
_CLOSED = _cli.DEAD_STATUSES
# Live (non-terminal) statuses — filter server-side so discovery doesn't pull a long closed history.
LIVE_STATUSES = _cli.LIVE_STATUSES


def _read_or_refuse(rows, why, what, simulation=False):
    """The strategy inventory, or a refusal — never an empty list standing in for an unread one.

    `strategy_list` degrading to `[]` on an unreadable read is not a silent no-op here: teardown then
    finds no targets, prints "no OPEN strategies to close" and exits **0**. That is a positive
    all-clear the surface never earned, answering the one question where being wrong is worst — the
    user asked to close everything and return their funds, and got told there was nothing to close
    while their wallets may be live and funded. Same rule `_runtime_gone` holds one call later: on the
    teardown money path, "couldn't read it" must never render as "there is nothing there"."""
    if rows is not None:
        return rows
    if simulation:
        raise SystemExit(_cli.simulation_refusal(what, why))
    raise SystemExit(
        f"error: could not read the strategy list, so NOTHING was closed and nothing about {what} is "
        f"known here — this is not 'there is nothing to close'.\n"
        f"  Cause: {why[0] if why else 'no cause reported'}\n"
        f"  Your strategies may be live and funded. Re-run this command, or read what is actually "
        f"open first (read-only):  python3 status.py")


def _live_only_if_no_simulation(mcp, pkg, targets, instance, a):
    """The world check for a plain package close (no `--live`/`--simulation`): refuses when the package
    also has a simulation, or its simulations cannot be read; True when the close is known to be live."""
    if a.simulation or a.live:
        return False
    return _refuse_if_simulations_exist(pkg.id, targets, instance, lambda w: _cli.strategies_for_or_none(
        mcp, skill_name=pkg.id, statuses=LIVE_STATUSES, why=w, simulation=True))


def _refuse_if_simulations_exist(name, targets, instance, read_sims):
    """A plain package close must not take the live strategy when the same package also has a
    simulation: an agent that meant the simulation and dropped `--simulation` would close real money.
    Refuses, naming both worlds and the command for each. An MCP with no simulation router has no
    simulations, so it passes; any other unreadable answer refuses too, since a simulation may exist.
    True when a simulation router answered, so the close it lets through is known to be the live world."""
    why = []
    sims = read_sims(why)
    base = f"close.py {name}" + (f" --instance {instance}" if instance else "")
    if sims is None:
        if why and isinstance(why[0], _cli.NoSimulationRouter):
            return False
        raise SystemExit(
            f"error: {name} has live strategies to close, but its simulations could not be read, so "
            f"NOTHING was closed.\n  Cause: {why[0] if why else 'no cause reported'}\n"
            f"  A simulation may exist. To close the live strategy only:  {base} --live")
    sims = [s for s in sims if _cli.strategy_open(s)]
    if not sims:
        return True
    raise SystemExit(
        f"error: {name} has both live strategies and simulations, so NOTHING was closed.\n"
        f"  Live ({len(targets)}): {', '.join(str(_cli.strategy_id_of(s))[:8] for _l, s in targets)}\n"
        f"  Simulation ({len(sims)}): {', '.join(str(_cli.strategy_id_of(s))[:8] for s in sims)}\n"
        f"  Close the live one(s):  {base} --live\n"
        f"  Close the simulation(s):  {base} --simulation")


def _stored_uploads():
    """`{strategy id: instance names}` for each upload this box stores. The instances decide how the
    runtime cut its copy ids; `main` is always among them (a flat package's instance)."""
    import deploy  # lazy: only uploaded closes read the store
    out = {}
    for d, record in deploy._stored_uploads():
        sid = str(record.get("strategyId") or "").strip().lower()
        if sid:
            out[sid] = list(dict.fromkeys(out.get(sid, ["main"]) + deploy._instance_names(d)))
    return out


def _uploaded_rows(mcp, name, why, simulation, statuses=None):
    """The strategies of uploaded code that `name` names, by attribution: the copy's own id, or a copy
    id the runtime made from the uploaded strategy's id (`_fork.is_copy_of`). None when `strategy_list`
    could not be read. Uploaded code has no `strategy.yaml` in the strategies root or the repo: it runs
    from the runtime's copy.

    The runtime cuts a long id to about 15 characters, so `momentum-breakout-btc` and
    `momentum-breakout-eth` both run as `momentum-breako-<tag>-<n>`. A cut copy is this upload's only
    when the store places it there and no other stored upload cuts to it; otherwise this refuses,
    closing nothing, and names the candidates."""
    want = str(name or "").strip().lower()
    rows = _cli.list_strategies_or_none(mcp, statuses=statuses, why=why, simulation=simulation)
    if rows is None:
        return None
    if not want:
        return []
    if _fork.COPY_ID.match(want):
        return [s for s in rows if str(_cli.strategy_skill_declared(s) or "").strip().lower() == want]
    stored = _stored_uploads()
    out, others = [], set()
    for s in rows:
        skill = str(_cli.strategy_skill_declared(s) or "").strip().lower()
        if not _fork.is_copy_of(skill, want, stored.get(want, ["main"])):
            continue
        out.append(s)
        owners = {sid for sid, instances in stored.items() if _fork.is_copy_of(skill, sid, instances)}
        if owners - {want} or (want not in owners and _fork.COPY_ID.match(skill)["prefix"] != want):
            others |= owners - {want} or {"(not in this box's upload store)"}
    if others:
        flag = " --simulation" if simulation else ""
        raise SystemExit(
            f"error: the runtime cuts {want!r} to its first characters in the ids it runs, and that cut also "
            f"fits {', '.join(sorted(others))}, so which run is {want!r} can't be told and NOTHING was "
            f"closed.\n  Candidates: " + ", ".join(
                f"{_cli.strategy_id_of(s)} ({_cli.strategy_skill_declared(s)})" for s in out)
            + f"\n  Close the one the user means:  close.py --strategy-id <id>{flag}")
    return out


def _refuse_if_a_package_shares_the_name(mcp, name, uploads, why, simulation):
    """An open strategy attributed to `name` itself, other than the `uploads` it names, is a package's
    (a fork, or one the user authored): closing by the name cannot tell which one the user means."""
    rows = _read_or_refuse(_cli.strategies_for_or_none(mcp, skill_name=name, statuses=LIVE_STATUSES,
                                                       why=why, simulation=simulation), why, name, simulation)
    mine = {_cli.strategy_id_of(s) for s in uploads}
    rows = [s for s in rows if _cli.strategy_open(s) and _cli.strategy_id_of(s) not in mine]
    if rows:
        raise SystemExit(
            f"error: {name!r} names both an uploaded strategy and a package's strategy "
            f"({', '.join(str(_cli.strategy_id_of(s)) for s in rows)}), so NOTHING was closed. "
            f"Read the strategy ids from status.py and close the one the user means with --strategy-id <id>.")


def _simulation_close_blocked(targets):
    """`(sid, error)` when `strategy_close` on these simulations would be refused, else None. With
    simulations switched off, the MCP still lists simulations but refuses `strategy_close` with
    SIMULATION_DISABLED. `strategy_get` on a simulation id is refused the same way and writes nothing, so
    it is asked first. It takes the close's route to simulation-service, so an unanswered probe counts
    too."""
    sid = next((_cli.strategy_id_of(s) for _l, s in targets
                if str(_cli.strategy_status(s) or "").upper() not in _CLOSED and _cli.strategy_id_of(s)),
               None)
    if sid is None:
        return None
    try:
        reply = MCPClient().mcp_call("strategy_get", timeout=SUBMIT_TIMEOUT, strategy_id=sid)
        # An empty or malformed 200 unwraps to None or {} without raising: only a reply that names
        # the strategy proves the close's route answered.
        if not (isinstance(reply, dict) and reply.get("success") is not False
                and str(sid) in json.dumps(reply, default=str)):
            raise RuntimeError(f"strategy_get answered without the simulation: {str(reply)[:200]}")
    except Exception as e:  # noqa: BLE001
        return sid, e
    return None


def _refuse_if_simulation_writes_off(targets, rerun):
    blocked = _simulation_close_blocked(targets)
    if blocked:
        sid, e = blocked
        if "SIMULATION_DISABLED" in str(e):
            raise SystemExit(
                f"error: simulations are switched off on this Senpi MCP (SIMULATION_DISABLED), so it would "
                f"refuse strategy_close. NOTHING was closed and no runtime was stopped: the simulation "
                f"stays open and keeps its runtime.\n  Cause: {e}\n"
                f"  The close works once simulations are switched back on. Then re-run: {rerun}")
        raise SystemExit(
            f"error: the simulation {sid} could not be read before closing it, so NOTHING was closed and "
            f"no runtime was stopped: strategy_close would likely fail the same way after the runtime "
            f"was stopped.\n  Cause: {e}\n  Re-run: {rerun}")


def _open_simulations_or_skip(mcp, dry_run):
    """The open simulations a plain `--all` closes beside the live strategies: `(rows, None)`, or
    `([], why)` when they cannot be closed now. The live close still runs then, and the reply says the
    simulations were NOT closed and exits 2: a sim outage must not keep real money open, and the user
    must not be told everything closed. An MCP with no simulation router has no simulation world:
    `(None, None, 0)`. A third value, `held`, is how many open simulations it read but will not close
    (None when unreadable): the user's `--expect` may count them."""
    why = []
    rows = _cli.list_strategies_or_none(mcp, statuses=LIVE_STATUSES, why=why, simulation=True)
    if rows is None:
        if why and isinstance(why[0], _cli.NoSimulationRouter):
            return None, None, 0
        return [], (f"they could not be read ({why[0] if why else 'no cause reported'}). Any you have "
                    f"may still be open and charged"), None
    rows = [s for s in rows if _cli.strategy_open(s)]
    blocked = None if dry_run else _simulation_close_blocked([(None, s) for s in rows])
    if blocked:
        held = sum(str(_cli.strategy_status(r) or "").upper() != "CLOSING_POSITIONS" for r in rows)
        return [], (f"strategy_close would be refused for them ({blocked[1]}). They keep running and keep "
                    f"being charged"), held
    return rows, None, 0


def _refuse_all_without_expect(targets, expect, world, dry_run=False, skipped=None, held=0):
    """`--all` closes every row it reads, and a closed simulation cannot be resumed. An agent once ran
    `--all --simulation` to close 5 named simulations and closed all 23 on the account, so `--all`
    needs `--expect N` equal to the rows it would act on. Exact, not a cap: a retry must not pick up a
    strategy started since the user confirmed. Rows already closing do not count (a poll re-run sends
    nothing new); a PAUSED row counts, since its runtime is stopped though no close is sent."""
    fresh = [(lbl, s) for lbl, s in targets
             if str(_cli.strategy_status(s) or "").upper() != "CLOSING_POSITIONS"]
    if dry_run:
        print(f"--all would act on {len(fresh)} {world}: a real run needs --expect {len(fresh)}.",
              file=sys.stderr)
        return
    if not fresh or expect == len(fresh):
        return
    # Simulations this run cannot close (outage) may be in the user's count: the live close must
    # still run, and the reply then says the simulations were NOT closed. Unreadable = count unknown.
    if skipped and expect is not None and (expect == len(fresh) + held if held is not None
                                           else expect > len(fresh)):
        return

    def line(lbl, s):
        sid, st = str(_cli.strategy_id_of(s)), str(_cli.strategy_status(s) or "").upper()
        note = "" if st in ("ACTIVE", "") else f"  ({st}: its runtime stops, no strategy_close is sent)"
        return (f"    {lbl}  {_cli.strategy_label(s) or _cli.strategy_name(s) or ''}  close.py --strategy-id "
                f"{sid}{' --simulation' if sid.startswith('simulation-') else ''}{note}")
    lines = "\n".join(line(lbl, s) for lbl, s in fresh)
    got = f"--expect {expect}, but " if expect is not None else ""
    raise SystemExit(
        f"error: {got}--all would act on these {len(fresh)} {world}, so NOTHING was closed:\n{lines}\n"
        f"  The user named only some of them: run the line of each one, one run at a time.\n"
        f"  Replacing a simulation with a new version: do not close it; quote the new one with "
        f"`deploy.py plan … --replaces <simulation id>`.\n"
        f"  The user asked to close all of these: re-run with --expect {len(fresh)}."
        + (f"\n  Your simulations are NOT in this close: {skipped}." if skipped else ""))


def _all_label(s):
    sid = str(_cli.strategy_id_of(s))
    if sid.startswith("simulation-"):
        return f"{_cli.strategy_skill(s) or 'simulation'} (simulation):{sid[len('simulation-'):][:8]}"
    return f"{_cli.strategy_skill(s) or 'strategy'}:{sid[:8]}"


def _skipped_simulations_note(why):
    return (f"\nYour simulations were NOT closed: {why}. Close them once they can be read: "
            f"close.py --all --simulation --dry-run prints N; then close.py --all --simulation --expect <N>")


def _select_direct_target(rows, target, simulation=False):
    """From an UNFILTERED-by-status `strategies_for_or_none()` read, pick the one row addressed by
    `--strategy-id`/`--address`. Refuses on 0 or >1 matches rather than guessing: `--all`/`<package>`
    answer a SET question ("what's open for X"), where zero rows is a legitimate true fact; this
    answers an EXISTENCE question about one named target, where zero rows must never be read as the
    generic 'no OPEN strategies to close' all-clear — that would report success on a typo'd id or
    address over a live, funded wallet. `strategy_id` is a backend primary key so >1 should not
    happen for `--strategy-id`; wallets are documented elsewhere in this codebase as only ever
    duplicated across DIFFERENT addresses (never one address on two strategy rows), so >1 here would
    mean an unmodeled backend state — refuse and name every match rather than pick one silently."""
    if not rows:
        hint = (f"\n  {target!r} looks like a simulation. Simulations are closed with --simulation."
                if not simulation and _cli.looks_simulation(target) else "")
        world = "simulation" if simulation else "strategy"
        raise SystemExit(f"error: no {world} found for {target!r} on this account — nothing to close.{hint}")
    if len(rows) > 1:
        ids = ", ".join(str(_cli.strategy_id_of(s) or "?")[:8] for s in rows)
        raise SystemExit(f"error: {target!r} matched {len(rows)} strategies ({ids}) — refusing to "
                         f"guess which to close. Re-run with --strategy-id for the exact one.")
    return rows[0]


def _runtime_gone(name, why=None):
    """True ONLY when `senpi.listRuntimes` was read successfully AND `name` is absent from it. An
    UNREADABLE inventory (no answer / no runtimes list → None) returns False: on teardown's money path we must never mistake
    'couldn't read the inventory' for 'the runtime is gone' and then strategy_close a strategy whose
    runtime is still live and could re-enter positions. Fail CLOSED here — the caller retries / reports.
    `why`, a list, receives the read's `_cli.Cause` when it failed."""
    rts = _cli.list_runtimes_or_none(why=why)
    if rts is None:
        return False
    return not any(_cli.runtime_name(r) == name for r in rts)


# `senpi.deleteRuntime` budget (RPC ms / our wall clock s). A DSL teardown with open positions makes MCP
# calls; measured 1.1-1.5 s on 10.10.
DELETE_RPC_MS, DELETE_WALL_S = 90000, 100


def _delete_runtime(rname, log, label, refuse_open=False):
    """`senpi.deleteRuntime` by id (the handler ignores `address` when `id` is given). Its answer is
    not trusted either way; `_runtime_gone` decides."""
    params = {"id": rname, "refuseOpenSimulation": True} if refuse_open else {"id": rname}
    r = _cli.gateway_call("senpi.deleteRuntime", params, rpc_timeout_ms=DELETE_RPC_MS,
                          timeout_s=DELETE_WALL_S)
    msg = " ".join(str(r["message"] or "").split())
    kill = _cli.killed_note(r["rc"]) if isinstance(r["rc"], int) else ""
    if kill and len(msg) > 200:   # the clip must never cut the kill: it is the one sure fact here
        msg = msg[:max(0, 200 - len(kill) - 3)] + " … " + kill
    elif len(msg) > 200:
        msg = msg[:200]
    log(f"  [{label}] senpi.deleteRuntime: {r['kind']} in {r['elapsed']}s" + (f" ({msg})" if msg else ""))
    return r


def _close_rerun(rerun):
    return rerun or f"python3 {Path(__file__).resolve()} <the same arguments>"


def oom_not_closed(rerun):
    """The out-of-memory stop for teardown (`_cli.oom_stop`): what is true (NOT closed, may be
    trading), and the one sanctioned way back. Never a raw strategy_close."""
    return (_cli.oom_stop("The strategy is NOT closed yet, and its runtime may still be trading.",
                          "the strategy is NOT closed yet")
            + f" Then re-run: {_close_rerun(rerun)}. Do not call strategy_close directly: it leaves "
            f"the runtime trading.")


def _deploy_job_unknown_stop(rerun):
    """The out-of-memory stop when the deploy job-record read was killed: whether a lost START's job
    is still running (and funding) is unknown, so nothing is read or re-run now."""
    return (_cli.oom_stop("Whether the earlier deploy job is still running is unknown, and it may "
                          "still fund a wallet.",
                          "the strategy is NOT fully torn down yet and a deploy may still be running")
            + f" Then re-run: {_close_rerun(rerun)}. Do not run `deploy.py create` meanwhile.")


def _inventory_or_stop(rerun, as_json, soft=False):
    """The runtime inventory (`senpi.listRuntimes`), read ONCE for the whole run, or a stop: NOTHING
    is closed off an unreadable inventory. Every target needs it (a strategy_close sent past a live
    runtime leaves it trading), and so does `--instance`, which maps the instance to its wallet
    through it: an unreadable read there is never "no such runtime". `soft` is the sweep's read, where
    nothing is about to be closed: an unreadable inventory returns None (the caller reports the
    strategies and "runtimes not checked") instead of the stop. A killed read stops either way."""
    vwhy, rwhy = [], []
    _cli.runtime_cli_available(why=vwhy)
    runtimes = _cli.list_runtimes_or_none(why=rwhy)
    if runtimes is not None:
        return runtimes
    head = (f"error: the runtime inventory (`senpi.listRuntimes`) could not be read "
            f"({_cli.cause_fact(rwhy[0]) if rwhy else 'no cause'}), so no runtime could be stopped first. "
            f"NOTHING WAS CLOSED and no runtime was stopped.")
    # The kill comes first: a killed `senpi --version` / `openclaw --version` (rc -9) is the box
    # running out of memory, never the runtime CLI missing from this host.
    if _cli.sigkilled(rwhy, vwhy):
        sys.exit(_cli.emit_oom(f"{head}\n  {oom_not_closed(rerun)}", as_json,
                               {"status": "failed", "instances": []}))
    if soft:
        return None
    rc0 = getattr(vwhy[0], "rc", None) if vwhy else 0
    if rc0 != 0 and not (isinstance(rc0, int) and rc0 < -1):
        cure = ("No runtime CLI (`senpi` or `openclaw`) is available on this host, so no runtime can be stopped from here. Run "
                "this command on the agent's own box, where the runtimes run.")
    else:
        cure = "Re-run this command; if it keeps failing, the gateway is not answering."
    raise SystemExit(f"{head}\n  {cure}\n  Do not call strategy_close directly: it leaves the runtime "
                     f"trading.")


# The sweep's statuses: only a strategy that strategy_close flattened. A FAILED/INACTIVE/TERMINATED
# wallet may still hold a position, and the runtime's DSL is its only stop: deleting the runtime would
# leave that position unprotected, so those runtimes are left for the user to close.
_FLATTENED = ("CLOSED", "CLOSING_DONE")


def _sweep_targets(mcp, pkg, why, rerun, as_json, simulation=False, runtimes=None):
    """`(targets, runtimes)` for the terminal strategies (of `pkg`, or any with `pkg=None`) whose runtime
    still runs: closed outside close.py (the app, a raw strategy_close), they drop out of the LIVE read
    while the runtime keeps ticking against the emptied wallet. Only a wallet no open strategy uses, in
    any package: a runtime there may belong to the live one. An unreadable inventory sweeps nothing
    and returns `runtimes=None`: no runtime is deleted off it, and the strategies are still closed.
    One world, `simulation`'s: a `--simulation` close never deletes a closed live strategy's runtime.
    `runtimes` is an inventory this run already read."""
    if runtimes is None:
        runtimes = _inventory_or_stop(rerun, as_json, soft=True)
    if not runtimes:
        return [], runtimes
    every = _read_or_refuse(_cli.list_strategies_or_none(mcp, why=why, simulation=simulation), why,
                            "every strategy", simulation)
    live = [_cli.strategy_wallet(s) for s in every if _cli.strategy_open(s)]
    stranded = [s for s in every if str(_cli.strategy_status(s) or "").upper() in _FLATTENED
                and (pkg is None or _cli._match_strategy(s, pkg.id, None, None))
                and any(_cli.wallet_match(_cli.runtime_wallet(r), _cli.strategy_wallet(s)) for r in runtimes)
                and not any(_cli.wallet_match(w, _cli.strategy_wallet(s)) for w in live)]
    return [(f"{pkg.id}[{i + 1}]" if pkg else
             f"{_cli.strategy_skill(s) or 'strategy'}:{str(_cli.strategy_id_of(s))[:8]}", s)
            for i, s in enumerate(stranded)], runtimes


def _submit_close(rec, sid, log, label):
    """Send `strategy_close` (no wait). False, with the error on `rec`, when it was refused."""
    log(f"  [{label}] strategy_close({sid}) — submitting…")
    try:
        MCPClient().mcp_call("strategy_close", timeout=SUBMIT_TIMEOUT, strategyId=sid)
    except MCPError as e:
        rec["status"] = "failed"
        rec["error"] = f"strategy_close submit: {e}"
        return False
    log(f"  [{label}] strategy_close({sid}) — submitted, not waiting")
    return True


def _close_simulation(rec, sid, status0, rname, log, label):
    """Close an open simulation, THEN delete its runtime: the reverse of a live strategy.

    A run cut short between the two (the agent kills it, the box runs out of memory) used to leave a
    simulation RUNNING and billing with no runtime. Closed first, it leaves at worst a runtime, which
    the runtime's own lifecycle check removes within minutes. The runtime cannot re-enter meanwhile:
    a closing simulation takes no opens. A PAUSED one is closed too, or it would resume with no
    runtime at the next top-up. `refuseOpenSimulation` keeps the delete off a simulation still open."""
    if "CLOSING" not in status0 and not _submit_close(rec, sid, log, label):
        rec["runtime"] = "left running" if rname else "not_found"
        return rec
    rec["status"] = "closing"
    rec["runtime"] = "not_found"
    if rname:
        why = []
        r = _delete_runtime(rname, log, label, refuse_open=True)
        gone = _runtime_gone(rname, why)
        rec["runtime"] = "stopped" if gone else "left to the lifecycle reaper"
        if not gone and _cli.sigkilled(r, why):
            rec["error"] = _cli.oom_stop("The simulation is closing, and its runtime is removed by itself.",
                                         "the simulation is closing")
            rec.update(_cli.oom_fields())
    return rec


def close_one(label, strat, runtimes, dry_run, log, rerun=None, sweep=False):
    """Stop the runtime (FIRE — no confirm-wait) + TRIGGER strategy_close, then return immediately (an open
    simulation: `_close_simulation`, the other order). The
    agent polls by re-running close.py (idempotent: runtime already gone → skip; status closing/closed →
    skip re-submit). Thread-safe: uses the pre-fetched `runtimes` list and its OWN MCP client, so instances
    run in parallel. sid + wallet come from the strategy record, not the runtime. `rerun` is the exact
    close command, named in the out-of-memory stop. `sweep` is set only for a terminal strategy whose
    wallet no open strategy uses (main's sweep): its runtime is stopped, and nothing is sent.

    A killed delete, by signal: a SIGKILL (on a box near its memory limit, the OOM killer) gets no
    second delete, since that is killed too; the same holds for a SIGKILLed confirming read. Any other
    signal (a SIGTERM, a crash) gets the one retry an unconfirmed delete always gets: the delete is
    idempotent and `_runtime_gone` decides, so a retry can only finish the teardown."""
    sid = _cli.strategy_id_of(strat)
    wallet = _cli.strategy_wallet(strat)
    status0 = str(_cli.strategy_status(strat) or "").upper()
    rt = next((r for r in runtimes if _cli.wallet_match(_cli.runtime_wallet(r), wallet)), None)
    rname = _cli.runtime_name(rt) if rt else None
    simulation = _cli.is_simulation_address(wallet)
    rec = {"instance": label, "strategy_id": sid, "wallet": wallet, "runtime_id": rname,
           "strategy_status": status0 or None}

    if dry_run:
        rec["plan"] = ([f"senpi.deleteRuntime {{\"id\": \"{rname}\"}}"] if rt else ["(no live runtime)"])
        rec["plan"] += ([f"strategy_close({sid})  (trigger, no wait)"] if status0 not in _CLOSED
                        else ["(already closed)"])
        if simulation and status0 not in _CLOSED:
            rec["plan"].reverse()
        rec["status"] = "planned"
        return rec

    if not sid:
        rec["status"] = "failed"
        rec["error"] = "no strategyId on strategy record"
        return rec
    if status0 in _CLOSED and not (sweep and rt):
        rec["status"] = "closed"
        return rec
    if status0 in _CLOSED:
        log(f"  [{label}] strategy is already {status0}, but its runtime {rname!r} still runs")

    if simulation and status0 not in _CLOSED:
        return _close_simulation(rec, sid, status0, rname, log, label)

    # 1. stop the runtime if one is live. Trust `senpi.listRuntimes` (the authoritative inventory), NOT
    #    the delete's answer: the delete rides the flaky gateway AND answers an error when the runtime
    #    is ALREADY gone — so an error is NOT proof of failure. Trusting it both broke idempotent
    #    re-runs (a poll re-run hit not-found → false 'failed') and false-aborted the money-critical
    #    strategy_close below, stranding the strategy open (seen live). The delete succeeded iff the
    #    runtime is gone from `senpi.listRuntimes`.
    if rt:
        log(f"  [{label}] stopping runtime {rname!r}…")
        attempts = []
        for _ in range(2):   # still listed OR inventory unreadable → one retry, then treat as stuck
            why = []
            r = _delete_runtime(rname, log, label)
            attempts.append(r)
            if _runtime_gone(rname, why):
                break
            if _cli.sigkilled(r, why):
                # No second delete into a box that just killed a call: it is killed again, and
                # whether the delete stopped the runtime is not known.
                rec["status"] = "failed"
                what = (f"senpi.deleteRuntime was {_cli.killed_note(r['rc'])}" if _cli.is_sigkill(r["rc"])
                        else f"the read that confirms the delete was {_cli.killed_note(-9)}")
                rec["error"] = (f"{what}, and runtime {rname!r} is still in (or unreadable from) "
                                f"`senpi.listRuntimes` — whether it stopped is unknown, so no further "
                                f"delete was sent and strategy_close was NOT sent. {oom_not_closed(rerun)}")
                rec.update(_cli.oom_fields())
                return rec
        else:
            rec["status"] = "failed"
            last = attempts[-1]["rc"]
            if isinstance(last, int) and last < -1:
                # The retry was killed by another signal (not out of memory): the next read says
                # whether it stopped. A retry that ANSWERED and left the runtime listed is a stuck
                # runtime, whatever happened to the first delete: that gets the manual delete below.
                rec["error"] = (f"senpi.deleteRuntime was {_cli.killed_note(last)}, and runtime "
                                f"{rname!r} is still in (or unreadable from) `senpi.listRuntimes` after "
                                f"the retry — whether it stopped is unknown, so strategy_close was NOT "
                                f"sent. Read what is running now (read-only): python3 {_cli.STATUS_PY}, "
                                f"then re-run: {_close_rerun(rerun)}")
                return rec
            delete = _cli.runtime_call_hint("senpi.deleteRuntime", {"id": rname}, DELETE_RPC_MS)
            rec["error"] = (f"runtime {rname!r} still in (or unreadable from) `senpi.listRuntimes` after "
                            f"delete — it may re-enter positions, so strategy_close was NOT sent. Delete "
                            f"it ({delete}) then re-run close")
            return rec
        rec["runtime"] = "stopped"
    else:
        rec["runtime"] = "not_found"
    if status0 in _CLOSED:
        rec["status"] = "closed"
        return rec

    # 2. TRIGGER close (no wait). Only submit while still ACTIVE — once triggered it leaves ACTIVE, so a
    #    re-run won't re-submit. Own MCP client → safe to run instances concurrently.
    if (status0 == "ACTIVE" or not status0) and not _submit_close(rec, sid, log, label):
        return rec
    rec["status"] = "closing"   # handed off — agent polls (re-run close.py, or strategy_list) until closed
    return rec


def _package_status(overall, pending):
    """The package's status: `pending` when every instance is closed but its START request stays open."""
    return "pending" if pending and overall == "closed" else overall


def _take_live_unknown(pkg, job_id):
    """The clause for a take-live whose package is unknown (`_variant_live_after_its_job`'s `(None, job_id)`)."""
    if job_id:
        return (f"deploy job {job_id} took {pkg.id} live from a simulation, its history is gone and the package it "
                f"ran under was not recorded")
    return (f"a START took {pkg.id} live from a simulation, and neither the job it ran nor the package that job ran "
            f"under is recorded")


def _job_words(job_id):
    return f"deploy job {job_id}" if job_id else "a take-live START's job (not recorded)"


def _cap(text):
    return text[:1].upper() + text[1:]


def _settlement_words(pkg, job_id, withheld):
    return f"the runtime has not confirmed deploy job {job_id} (for {pkg.id}) can be settled ({withheld})"


def _variant_hold(pkg, variant_open, cmd_for, simulation=False):
    """`(entry, why)` keeping the package's START request open on what `_variant_live_after_its_job` found."""
    variant, job_id, withheld = (tuple(variant_open) + (None,))[:3]
    now = _journal.read(_journal.key(pkg.id, simulation)) or {}
    return ({"requestId": now.get("requestId") or "(none)", "sentAt": now.get("sentAt"), "jobOnly": True},
            _settlement_words(pkg, job_id, withheld) if withheld else
            (f"{_job_words(job_id)} took the variant {variant} live, and its strategy runs under {variant}, not "
             f"{pkg.id}: close it with: {cmd_for(variant)}") if variant else
            f"{_take_live_unknown(pkg, job_id)}, so whether it left a variant live cannot be checked")


def _moved_hold(pkg, simulation):
    """`(entry, why)` for a START recorded or acknowledged after this close's job check."""
    now = _journal.read(_journal.key(pkg.id, simulation)) or {}
    return ({"requestId": now.get("requestId") or "(none)", "sentAt": now.get("sentAt"), "jobOnly": True},
            f"a deploy START for {pkg.id} was recorded while this close ran, so its job was not checked")


def _close_open_request(pkg, a, checked=False, variant_check=None, seen=None):
    """Close the package's open START request (deploy journal) once this command ends with nothing of
    the package live: a close triggered now, or every strategy already terminal. A close that leaves
    something live, or that refused, keeps it open.

    The entry also stays open while the job record says a deploy may be running (the rule of
    `_unanswered_start_may_be_running`): a lost START can still be creating and funding wallets after
    the close of the ones already live, and the open entry is what makes the next poll refuse instead
    of reporting `closed`. Returns that `(entry, why)` when it kept the entry open, else None.
    `checked=True` skips the read when the caller has just made it. `variant_check` (a call returning
    `_variant_hold`'s result or None) runs after that read and before the settle, so a take-live variant
    the read itself discovered is checked too. `seen` (`_journal_state` at the inventory read) is compared
    under the settle's lock: a START recorded or acknowledged since keeps the request open, unsettled."""
    # `--instance` closes one instance; the package's other instances may still be live.
    if pkg is None or a.dry_run or a.instance:
        return None
    key = _journal.key(pkg.id, a.simulation)
    # The fence: the newest attempt seen before the check. A START that reserves its attempt after it
    # keeps the request open (`_journal.resolve` compares under the journal lock).
    fence = getattr(a, "_journal_fence", None)
    if not checked or fence is None:
        fence = _journal.newest_attempt(_journal.read(key))
    if not checked:
        pending = _unanswered_start_may_be_running(pkg, a.simulation)
        if pending:
            return pending
    held = variant_check() if variant_check is not None else None
    if held:
        return held
    with _journal.locked(key):
        if seen is not None and _journal_state(pkg, a.simulation) != seen:
            return _moved_hold(pkg, a.simulation)
        outcome, entry = _journal.settle(key, None, "closed-by-close.py", fence)
    if outcome == "fenced":
        return (entry, f"a START with request id {entry.get('requestId', '?')} reserved its attempt after this close "
                       f"checked (attempt {_journal.newest_attempt(entry) or 'unknown'}), so it may be in its checks")
    if outcome == "write-failed":
        return (entry, f"the deploy request journal ({_journal.path_for(key)}) could not be written, so the open "
                       f"request {entry.get('requestId', '?')} could not be closed; it stays open until a close can write it")
    return None


def _hold_next(entry, rerun, cmd_for):
    """The follow-up for a held teardown, re-running this exact command (`rerun`, shell-quoted, so a
    `--dry-run` preview stays a preview): a hold on one deploy job repeats this same scoped check (bare
    `deploy.py status` may show another package's job); an open START request is followed by status."""
    if entry.get("jobOnly"):
        variant = (f" Its strategy will run under the variant {entry['variant']}: once the job finishes, close that "
                   f"with: {cmd_for(entry['variant'])}") if entry.get("variant") else ""
        return (f"  Next: wait a minute, then re-run: {rerun} (it reads the same deploy job again). Do not run "
                f"`deploy.py create` meanwhile.{variant}")
    return (f"  Next: python3 deploy.py status   — wait until it shows no job running (or that job finished), "
            f"then re-run: {rerun}. Do not run `deploy.py create` meanwhile.")


def _hold_words(entry, why):
    """`(what holds the teardown, the request clause)` for a `_unanswered_start_may_be_running` result."""
    if entry.get("jobOnly"):
        return why, ""
    return (f"the deploy START {entry['requestId']} (sent at {entry.get('sentAt', '?')}) never got an answer, "
            f"and {why}", " and the request stays open")


def _unanswered_start_may_be_running(pkg, simulation=False, checkpoint=True):
    """`(open entry, why)` when the package has an open START request whose job may still be running,
    else None.

    Used when nothing of the package is live in strategy_list. That is exactly the window of a lost
    START: its job may still be in reconcile, preflight or wallet creation, with no strategy yet.
    Closing the entry there lets the next `create` mint a fresh id and START again over a job that
    goes on to fund a wallet (RT566-08's second funding). So the entry closes only on the rule
    `deploy.py` uses for it: the job record answers, the START's wall clock has passed, and no job is
    running (the gateway's `[NOT_FOUND]`, or a finished job; one deploy slot per agent). A running
    job or an unreadable record keeps it open.

    With no open request, the job its START was answered with (`_acknowledged_job`) can still be running
    before it creates its strategy: it is read by its id (the agent's last job only when the journal
    kept no id, then only if it is this package's, in this world), and a running one, or a read that
    fails, holds the teardown as `({"requestId", "sentAt", "jobOnly": True}, why)`; so does a finished one
    whose reply withholds settlement (`deploy.settlement_withheld`). A killed read's `why` is a `_cli.Cause`,
    for the out-of-memory stop."""
    import deploy  # lazy: only this branch needs the job-record reader
    entry = _journal.read(_journal.key(pkg.id, simulation)) or {}
    if entry.get("packageId") == str(pkg.id) and entry.get("resolved") is None and entry.get("requestId"):
        why = deploy._why_a_job_may_be_running(entry, checkpoint=checkpoint)
        return (entry, why) if why else None
    acked = _acknowledged_job(pkg, simulation)
    # No entry here at all (a START sent without a local receipt) is missing evidence, not "no job".
    no_receipt = entry.get("packageId") != str(pkg.id)
    if acked is None and not no_receipt:
        return None
    deploy_id = acked if acked is not None and acked.startswith("dpl-") else None
    which = f"deploy job {deploy_id}" if deploy_id else "the agent's last deploy job"
    job = {"requestId": entry.get("requestId") or "(none)", "sentAt": entry.get("sentAt"), "jobOnly": True}
    payload, words, no_job = _read_job(deploy_id)
    if payload is None:
        if no_job:
            return None
        if _cli.sigkilled(words):
            return (job, _cli.Cause(f"the read of {which} (for {pkg.id}) was {_cli.killed_note(words.rc)}", words.rc))
        return (job, f"the record of {which} (for {pkg.id}) could not be read ({words}), so whether a deploy of "
                     f"{pkg.id} is still running is unknown")
    snap = deploy._job_snapshot(payload)
    meta = (snap or {}).get("meta") or {}
    # A job read by the exact id this package's journal kept is this package's, also when it reports
    # another package id (a take-live of a variant runs under the variant's); the last job must match.
    ours = meta.get("deployId") in (None, deploy_id) if deploy_id is not None else meta.get("packageId") == str(pkg.id)
    if not ours or (meta.get("simulation") is True) != bool(simulation):
        return None
    if ((snap or {}).get("state") or {}).get("status") != "running":
        # A finished job the runtime still holds (an unconfirmed live wallet, incomplete evidence) is no teardown.
        withheld = deploy.settlement_withheld(snap)
        return (job, f"the runtime has not confirmed {which} (for {pkg.id}, request id {job['requestId']}) can be "
                     f"settled ({withheld})") if withheld else None
    variant = meta.get("packageId") if deploy_id is not None and meta.get("packageId") not in (None, str(pkg.id)) else None
    if variant:
        job["variant"] = str(variant)
    return (job, f"deploy job {meta.get('deployId') or deploy_id or '?'} for {pkg.id} (request id {job['requestId']}"
                 f"{f', taking variant {variant} live' if variant else ''}) is still running and may yet create its strategy")


def _variant_live_after_its_job(mcp, pkg, simulation, why, checkpoint=True):
    """`(variant, job id)` when the package's acknowledged job took a take-live variant live and finished,
    and that variant has an open strategy (or its strategies cannot be read): its strategy runs under the
    variant's package id, which this close's inventory does not read. `(None, job id | None)` when a take-live's
    package is unknown (its job's history is gone and no package was recorded, or an open request's take-live
    job was never found) and the simulation it took live does not name one either: whether it left a variant
    live cannot be checked. `(None, job id, why)` when the runtime withholds settlement of a finished job of the
    request (`deploy.settlement_withheld`). Else None. `checkpoint` keeps a package read from the acknowledged
    job on the receipt (`jobPackageId`); a dry run writes nothing."""
    import deploy  # lazy: only this branch needs the job-record reader
    key = _journal.key(pkg.id, simulation)
    entry = _journal.read(key) or {}
    acked = _acknowledged_job(pkg, simulation)
    rid = entry.get("requestId")
    # Only a take-live (`fromSimulationId`) can run under another package id.
    take_live = bool((entry.get("paramsKey") or {}).get("fromSimulationId")) or any(
        isinstance(x, dict) and x.get("fromSimulationId") for x in entry.get("attempts") or [])
    # The jobs settled attempts were attributed to (and the packages they ran under) are in the journal
    # itself, so this check needs no START scan to have run first (a close that found strategies to close).
    for x in entry.get("attempts") or []:
        if isinstance(x, dict) and x.get("settled") and isinstance(x.get("deployId"), str):
            deploy._note_seen_job(rid, x["deployId"], x.get("jobPackageId"))
    acked_id = acked if acked and acked.startswith("dpl-") else None
    if acked_id:
        deploy._note_seen_job(rid, acked_id, entry.get("jobPackageId"))
    # The job the journal kept, and any job this run's START scan saw for the request (a lost reply's).
    ids = ([acked_id] if acked_id else []) + deploy.SEEN_JOBS.get(rid, [])
    unknown = None
    for job_id in dict.fromkeys(ids):
        payload, _words, _no_job = _read_job(job_id)
        snap = deploy._job_snapshot(payload) if payload is not None else None
        meta = (snap or {}).get("meta") or {}
        # The runtime's hold on a finished job of this request (a checkpoint skips its exact read), whatever
        # package it ran under. A runtime without `deployStatusSettlement` withholds nothing.
        withheld = deploy.settlement_withheld(snap) if ((snap or {}).get("state") or {}).get("status") in (
            "done", "interrupted") and meta.get("deployId") in (None, job_id) else None
        if withheld:
            return None, job_id, withheld
        # A job whose history is gone still names its package when a checkpoint, replay or receipt recorded it.
        variant = meta.get("packageId") if payload is not None else deploy.SEEN_JOB_PACKAGES.get(job_id)
        if payload is not None and job_id == acked_id and take_live and checkpoint:
            _journal.note_job_package(key, acked_id, variant)
        if variant is None:
            if payload is None and take_live:
                unknown = unknown or job_id
            continue
        if variant == str(pkg.id) or (payload is not None and (meta.get("simulation") is True) != bool(simulation)):
            continue
        rows = _cli.strategies_for_or_none(mcp, skill_name=str(variant), statuses=LIVE_STATUSES, why=why, simulation=simulation)
        if rows is None or any(_cli.strategy_open(r) for r in rows):
            return str(variant), job_id
    # An open take-live request with no job found for a START the runtime did not refuse.
    if take_live and not ids and entry.get("resolved") is None and any(
            isinstance(x, dict) and not x.get("unsent") and x.get("settled") != "refused" for x in entry.get("attempts") or []):
        unknown = ""
    if unknown is None:
        return None
    # The simulation a take-live started from names the package its job ran under (the runtime refuses any other).
    variants = _simulation_packages(mcp, entry)
    if variants is None:
        return None, unknown or None
    if checkpoint and acked_id and len(variants) == 1:
        _journal.note_job_package(key, acked_id, next(iter(variants)))
    for variant in sorted(variants - {str(pkg.id)}):
        rows = _cli.strategies_for_or_none(mcp, skill_name=variant, statuses=LIVE_STATUSES, why=why, simulation=simulation)
        if rows is None or any(_cli.strategy_open(r) for r in rows):
            return variant, unknown or None
    return None


def _simulation_packages(mcp, entry):
    """The packages the simulations `entry`'s take-live STARTs named run under (their attribution), or None
    when any of them cannot be read or names none."""
    sims = {(entry.get("paramsKey") or {}).get("fromSimulationId")} | {
        x.get("fromSimulationId") for x in entry.get("attempts") or []
        if isinstance(x, dict) and not x.get("unsent") and x.get("settled") != "refused"}
    out = set()
    for sid in sorted(s for s in sims if isinstance(s, str) and s):
        rows = _cli.strategies_for_or_none(mcp, strategy_id=sid, why=[], simulation=True)
        skills = {_cli.strategy_skill_declared(r) for r in rows or [] if str(_cli.strategy_id_of(r) or "") == sid}
        if len(skills) != 1 or None in skills:
            return None
        out |= skills
    return out or None


_JOB_READS = {}


def _read_job(deploy_id):
    """`deploy.read_status(deploy_id)`, one answered read per job id per close run (`_JOB_READS`, reset by `main`)."""
    import deploy  # lazy: only the job checks need the job-record reader
    if deploy_id is not None and deploy_id in _JOB_READS:
        return _JOB_READS[deploy_id]
    got = deploy.read_status(deploy_id)
    if deploy_id is not None and got[0] is not None:
        _JOB_READS[deploy_id] = got
    return got


def _journal_state(pkg, simulation=False):
    """What the package's START request record says now: its id, how it was settled, its newest attempt."""
    entry = _journal.read(_journal.key(pkg.id, simulation)) or {}
    return entry.get("requestId"), entry.get("resolved"), _journal.newest_attempt(entry)


def _acknowledged_job(pkg, simulation=False):
    """The job the package's settled START request was answered with: its deploy id, `seen-by-status`
    (status saw it but kept no id), or None when the request named no job (refused, never sent, closed)."""
    entry = _journal.read(_journal.key(pkg.id, simulation)) or {}
    acked = entry.get("resolved") if entry.get("packageId") == str(pkg.id) else None
    return acked if isinstance(acked, str) and (acked.startswith("dpl-") or acked == "seen-by-status") else None


def main(argv):
    _JOB_READS.clear()
    import deploy  # the START scan's record of the jobs it saw, per run
    deploy.SEEN_JOBS.clear()
    deploy.SEEN_JOB_PACKAGES.clear()
    ap = argparse.ArgumentParser(description="Close strategies: stop runtime(s) → trigger strategy_close (no wait).")
    ap.add_argument("package", nargs="?", help="Strategy id (e.g. spider). Omit with --all.")
    ap.add_argument("--all", action="store_true",
                    help="Close EVERY open strategy and simulation (all packages) and delete their runtimes. "
                         "--live or --simulation keeps it to one world.")
    ap.add_argument("--instance", default=None, help="Close only this instance of <package>.")
    ap.add_argument("--ref", default=None, help="Branch/ref to fetch the package manifest from if not on disk.")
    ap.add_argument("--strategy-id", default=None,
                    help="Close by strategy id directly — for a wallet with NO package (unattributed "
                         "or app-created). Mutually exclusive with <package>/--all/--instance/--ref "
                         "and with --address.")
    ap.add_argument("--address", default=None,
                    help="Close by wallet address directly — same use as --strategy-id.")
    world = ap.add_mutually_exclusive_group()
    world.add_argument("--simulation", action="store_true",
                       help="Simulations only: list them with strategy_list {simulation: true} and close only "
                            "those. Without it, only live strategies are read, except by a plain --all.")
    world.add_argument("--live", action="store_true",
                       help="Live strategies only. Skips the refusal a plain `<package>` close makes "
                            "when the package also has a simulation.")
    ap.add_argument("--expect", type=int, default=None,
                    help="With --all: how many it acts on (--dry-run prints it). It refuses, closing "
                         "nothing, unless this equals the open rows it read, less those already closing.")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv[1:])
    if a.expect is not None and not a.all:
        raise SystemExit("error: --expect goes with --all only.")
    sfx = " --simulation" if a.simulation else " --live" if a.live else ""
    poll_sfx = sfx
    direct = a.strategy_id or a.address
    if a.strategy_id and a.address:
        raise SystemExit("error: pass --strategy-id or --address, not both.")
    if direct and (a.package or a.all or a.instance or a.ref):
        raise SystemExit("error: --strategy-id/--address addresses one strategy directly — drop the "
                         "package id, --all, --instance, and --ref.")
    if not a.package and not a.all and not direct:
        raise SystemExit("error: pass a strategy id, --strategy-id/--address for a wallet with no "
                         "package, or --all to close every open strategy.")

    msgs = []
    log = (lambda m: msgs.append(m)) if a.json else (lambda m: print(m))
    mcp = MCPClient()
    pkg = None
    uploaded = None   # uploaded code closed by its name through attribution: it has no package here
    why = []
    rerun = shlex.join(["python3", str(Path(__file__).resolve())] + list(argv[1:]))

    def cmd_for(name):
        """This exact command (every flag, `--dry-run` included) with the package named `name` instead. Only the
        package positional is replaced: an option value equal to it (`--ref omega`) stays."""
        out, value_next, done = [], False, False
        for x in argv[1:]:
            if value_next:
                value_next = False
            elif x.startswith("-") and "=" not in x:
                # An option that takes a value (argparse also takes a unique prefix of its name).
                hits = {act for opt, act in ap._option_string_actions.items() if opt == x} or \
                       {act for opt, act in ap._option_string_actions.items() if opt.startswith(x)}
                value_next = len(hits) == 1 and next(iter(hits)).nargs is None and next(iter(hits)).const is None
            elif not done and x == a.package:
                x, done = name, True
            out.append(x)
        return shlex.join(["python3", str(Path(__file__).resolve())] + out)
    runtimes = None   # the inventory, read once (`--instance` reads it before targeting)

    both = a.all and not a.simulation and not a.live
    sims = None      # a plain --all's open simulations; None when the MCP has no simulation router
    skipped = None   # why a plain --all closed no simulations
    if a.all:
        # Close every OPEN strategy across all packages. Plain --all ("close everything") closes the
        # simulations too; --live ("return funds") or --simulation keeps it to one world.
        # sid + wallet come from each strategy record; close_one stops the matching runtime (by wallet)
        # and triggers strategy_close, so package runtimes are never stranded.
        rows = _read_or_refuse(_cli.list_strategies_or_none(mcp, statuses=LIVE_STATUSES, why=why,
                                                            simulation=a.simulation),
                               why, "every open strategy", a.simulation)
        opens = [s for s in rows if _cli.strategy_open(s)]
        if both:
            sims, skipped, held = _open_simulations_or_skip(mcp, a.dry_run)
            opens += sims or []
        targets = [(_all_label(s), s) for s in opens]
        hdr = ("all open strategies and simulations" if both else
               "all open simulations" if a.simulation else "all open strategies")
        strategy_label = "ALL"
        _refuse_all_without_expect(targets, a.expect, hdr[len("all open "):], a.dry_run, skipped,
                                   held if both else 0)
    elif direct:
        # A wallet with NO package — unattributed, or app/manual-created — has no <id> to resolve
        # against. Read UNFILTERED by status, unlike --all/<package> above: a status-filtered read
        # cannot tell "no such id" from "already closed" (both return zero rows), and either would
        # otherwise fall through to the "no OPEN strategies to close" + exit 0 below — a false
        # all-clear on a target named explicitly. `_select_direct_target` refuses on 0 or >1 matches.
        rows = _read_or_refuse(
            _cli.strategies_for_or_none(mcp, strategy_id=a.strategy_id, wallet=a.address, why=why,
                                        simulation=a.simulation),
            why, direct, a.simulation)
        strat = _select_direct_target(rows, direct, a.simulation)
        sid = str(_cli.strategy_id_of(strat) or "")
        targets = [(f"strategy:{sid[:8]}", strat)]
        hdr = f"{'simulation' if a.simulation else 'strategy'} {sid[:8]} (no package attribution)"
        strategy_label = sid
    else:
        sid = Path(a.package).name
        missing = None
        try:
            pkg = _pkg.load(a.package)
        except _pkg.BadPackage as e:
            missing = e
        # Uploaded code is looked up before any fetch: the catalog fetch resolves `<anything>-<template>`
        # to the template, so `btc-hawk` would close the `hawk` strategy. A package here whose id is not
        # the name is such a fetch's leftover, never the upload's.
        if (pkg is None or pkg.id.lower() != sid.lower()) and not (a.instance or a.ref):
            ever = _read_or_refuse(_uploaded_rows(mcp, sid, why, a.simulation), why, sid, a.simulation)
            if ever:
                if any(_cli.strategy_open(s) for s in ever):
                    _refuse_if_a_package_shares_the_name(mcp, sid, ever, why, a.simulation)
                uploaded, pkg = sid, None
            elif not a.simulation and _uploaded_rows(mcp, sid, [], True):
                raise SystemExit(
                    f"error: {sid} is uploaded code with no live strategy on this account, only "
                    f"simulations, so NOTHING was closed.\n  Close its simulations:  close.py {sid} --simulation")
        if pkg is None and not uploaded:
            try:
                # Same durable, CWD-independent fetch root as deploy.py (see _pkg.strategies_root).
                dest_root = _pkg.strategies_root()
                _fetch.fetch_package(sid, dest_root, ref=a.ref)
                pkg = _pkg.load(dest_root / sid)
            except (_fetch.FetchError, _pkg.BadPackage):
                raise SystemExit(
                    f"error: {missing}\n  If this wallet has no package — unattributed, or created "
                    f"directly in the app — address it instead: --strategy-id <id> or "
                    f"--address <wallet> (read either from status.py).")
    if uploaded:
        targets = [(f"{uploaded}[{i + 1}]", s) for i, s in enumerate(s for s in ever if _cli.strategy_open(s))]
        if targets and not a.simulation and not a.live and _refuse_if_simulations_exist(
                uploaded, targets, None, lambda w: _uploaded_rows(mcp, uploaded, w, True, LIVE_STATUSES)):
            poll_sfx = " --live"
        hdr = f"{uploaded} (uploaded)" + (" (simulation)" if a.simulation else "")
        strategy_label = uploaded
    elif pkg is not None:
        if a.instance and a.instance not in {i.name for i in pkg.instances}:
            raise SystemExit(f"error: no instance {a.instance!r} in {pkg.id} (have: {', '.join(i.name for i in pkg.instances)})")
        rows = _read_or_refuse(_cli.strategies_for_or_none(mcp, skill_name=pkg.id,
                                                           statuses=LIVE_STATUSES, why=why,
                                                           simulation=a.simulation),
                               why, pkg.id, a.simulation)
        opens = [s for s in rows if _cli.strategy_open(s)]
        if a.instance:
            # The instance maps to its wallet only through its runtime, so the inventory is read
            # here, fail-closed: an unreadable read stops the run, never "no runtime".
            runtimes = _inventory_or_stop(rerun, a.json)
            rid = _cli.runtime_id_for(pkg.id, a.instance, a.simulation)
            rt = _cli.instance_runtime(runtimes, pkg.id, a.instance, a.simulation)
            w = _cli.runtime_wallet(rt) if rt else None
            targets = [(a.instance, s) for s in opens if w and _cli.wallet_match(w, _cli.strategy_wallet(s))]
            if not targets:
                raise SystemExit(f"error: can't map instance {a.instance!r} to a strategy without its live "
                                 f"runtime ({rid}). Omit --instance to close all of {pkg.id}{sfx}.")
        else:
            targets = [(f"{pkg.id}[{i + 1}]", s) for i, s in enumerate(opens)]
        if targets and _live_only_if_no_simulation(mcp, pkg, targets, a.instance, a):
            # The gate proved the world, so the poll names it: a simulation outage then cannot
            # refuse the poll of a close that is flattening live positions.
            poll_sfx = " --live"
        hdr = f"{pkg.id} v{pkg.version}" + (" (simulation)" if a.simulation else "")
        strategy_label = pkg.id

    sweep = unchecked = refound = False
    journal_seen = None
    if not targets:
        # A LIVE-filtered read that came back empty has TWO causes and they are not the same answer:
        # the close we are being polled for has completed, or this package was never deployed here.
        # `close.py`'s contract is that this poll "reports `closed` once the strategy leaves the
        # active set" (module docstring), and the poll hint printed above tells the agent to re-run
        # for exactly that. But `LIVE_STATUSES` excludes `CLOSED`, so a settled close reads as zero
        # rows and used to print the same all-clear as "nothing here". An agent that reads absence
        # as completion goes on to `deploy.py create`, which mints a fresh wallet — one per pass of
        # any loop that closes and redeploys.
        # Editing a live strategy no longer takes that path (`deploy.py update` applies in place),
        # but the changes `update` refuses — a different wallet, a renamed/moved external scanner,
        # a changed `action_type` — still close and redeploy, and every plain `close.py <id>` still
        # polls right here.
        # `--strategy-id`/`--address` already re-reads UNFILTERED for this reason; so does this now.
        if pkg is not None:
            ever = _read_or_refuse(
                _cli.strategies_for_or_none(mcp, skill_name=pkg.id, why=why, simulation=a.simulation), why, pkg.id,
                a.simulation)
            # The resolve that may follow is fenced by the newest attempt seen before this check.
            a._journal_fence = _journal.newest_attempt(_journal.read(_journal.key(pkg.id, a.simulation)))
            journal_seen = _journal_state(pkg, a.simulation)
            pending = None if a.instance else _unanswered_start_may_be_running(pkg, a.simulation, checkpoint=not a.dry_run)
            if pending and _cli.sigkilled(pending[1]):
                entry, why_open = pending
                held, request = _hold_words(entry, why_open)
                sys.exit(_cli.emit_oom(
                    f"{hdr}: NOT torn down. Nothing of this package is live in strategy_list, but {held}, so "
                    f"whether a deploy is running is unknown: it may still create and fund a wallet. Nothing "
                    f"was closed{request}.\n  "
                    + _deploy_job_unknown_stop(rerun),
                    a.json, {"strategy": strategy_label, "status": "failed", "instances": [],
                             "openDeployRequest": {"requestId": entry["requestId"],
                                                   "sentAt": entry.get("sentAt"), "why": why_open}}))
            if pending:
                entry, why_open = pending
                held, request = _hold_words(entry, why_open)
                print(f"{hdr}: NOT torn down. Nothing of this package is live in strategy_list, but "
                      f"{held}. A deploy MAY BE RUNNING and may still "
                      f"create and fund a wallet; close.py cannot stop a deploy job. Nothing was "
                      f"closed{request}.\n" + _hold_next(entry, rerun, cmd_for))
                sys.exit(2)
            if not a.instance:
                # Whatever the job check found (a finished job, a lost reply's job, none), a deploy of this
                # package may have created its strategy after the reads above: read again before calling
                # the package torn down, and pass what appears through the same world check.
                again = _read_or_refuse(_cli.strategies_for_or_none(mcp, skill_name=pkg.id, statuses=LIVE_STATUSES,
                                                                    why=why, simulation=a.simulation),
                                        why, pkg.id, a.simulation)
                targets = [(f"{pkg.id}[{i + 1}]", s) for i, s in enumerate(x for x in again if _cli.strategy_open(x))]
                if not targets and _journal_state(pkg, a.simulation) != journal_seen:
                    # A START was reserved or acknowledged after the job check above: its job was not read.
                    print(f"{hdr}: NOT torn down. Nothing of this package is live in strategy_list, but a deploy START "
                          f"for {pkg.id} was recorded while this close ran (request id "
                          f"{(_journal.read(_journal.key(pkg.id, a.simulation)) or {}).get('requestId', '?')}), so its "
                          f"job was not checked. Nothing was closed.\n"
                          f"  Next: wait a minute, then re-run: {rerun}. Do not run `deploy.py create` meanwhile.")
                    sys.exit(2)
                held_variant = None if targets else _variant_live_after_its_job(mcp, pkg, a.simulation, why,
                                                                                checkpoint=not a.dry_run)
                if held_variant and len(held_variant) > 2:
                    print(f"{hdr}: NOT torn down. Nothing of this package is live in strategy_list, but "
                          f"{_settlement_words(pkg, held_variant[1], held_variant[2])}. Nothing was closed.\n"
                          f"  Next: wait a minute, then re-run: {rerun}. Do not run `deploy.py create` meanwhile.")
                    sys.exit(2)
                if held_variant and held_variant[0] is None:
                    # The variant command is this one (`--dry-run` and world flags kept) naming the variant.
                    print(f"{hdr}: NOT torn down. {_cap(_take_live_unknown(pkg, held_variant[1]))}, so whether it left "
                          f"a variant live cannot be checked. Nothing was closed.\n"
                          f"  Next: find the variant's strategy (read-only): python3 {_cli.STATUS_PY}; then, for that "
                          f"variant: {cmd_for('<variant>')}; then re-run: {rerun}.")
                    sys.exit(2)
                if held_variant:
                    variant, job_id = held_variant
                    print(f"{hdr}: NOT torn down. {_cap(_job_words(job_id))} took the variant {variant} live, and its "
                          f"strategy runs under {variant}, not {pkg.id}. Nothing was closed.\n"
                          f"  Next: {cmd_for(variant)}")
                    sys.exit(2)
                if targets:
                    if _live_only_if_no_simulation(mcp, pkg, targets, None, a):
                        poll_sfx = " --live"
                    log(f"{hdr}: a deploy of this package created {len(targets)} strategy(ies) after the first read; "
                        f"closing them.")
                    refound = True
            if not refound and not a.instance and ever:   # never deployed here: no runtime of it to sweep
                targets, runtimes = _sweep_targets(mcp, pkg, why, rerun, a.json, a.simulation)
                unchecked = runtimes is None
        elif a.all:
            targets, runtimes = _sweep_targets(mcp, None, why, rerun, a.json, a.simulation)
            if sims is not None and skipped is None and runtimes:
                targets += _sweep_targets(mcp, None, why, rerun, a.json, True, runtimes)[0]
            unchecked = runtimes is None
        sweep = bool(targets) and not refound
    if not targets and not a.dry_run:
        # The strategy fact stays true off an unreadable inventory; only the runtimes are unknown.
        # Exit 2, not 0: the poll is not done until the sweep has read the inventory.
        note = ("\n  Runtimes not checked: the runtime inventory (`senpi.listRuntimes`) could not be "
                "read, so the runtime of a strategy closed elsewhere may still be running. Re-run on "
                f"the agent's own box, where the runtimes run: {rerun}") if unchecked else ""
        if uploaded:
            seen = sorted({str(_cli.strategy_status(r) or "?").upper() for r in ever})
            print(f"{hdr}: closed — {len(ever)} {'strategy' if len(ever) == 1 else 'strategies'}, "
                  f"all {'/'.join(seen)}.")
            sys.exit(0)
        if pkg is not None:
            # Nothing of this package is live, so this command ends with the package torn down: an
            # open START request is accounted for here too, not only after a triggered close (P2-03).
            # Settled first: a START that reserved its attempt after the check keeps it open (pending).
            # (Not when the runtime inventory went unchecked: that exit 2 leaves the request open, as before.)
            # Compared and settled under the journal lock: a START recorded or acknowledged at any point since
            # the job check (also during the runtime sweep) holds the teardown; its job was not read.
            with _journal.locked(_journal.key(pkg.id, a.simulation)):
                moved = journal_seen is not None and _journal_state(pkg, a.simulation) != journal_seen
                late = None if moved or (ever and unchecked) else _close_open_request(pkg, a, checked=True)
            if moved:
                print(f"{hdr}: NOT torn down. Nothing of this package is live in strategy_list, but a deploy START "
                      f"for {pkg.id} was recorded while this close ran (request id "
                      f"{(_journal.read(_journal.key(pkg.id, a.simulation)) or {}).get('requestId', '?')}), so its "
                      f"job was not checked. Nothing was closed.\n"
                      f"  Next: wait a minute, then re-run: {rerun}. Do not run `deploy.py create` meanwhile.")
                sys.exit(2)
            if late:
                entry, why_open = late
                request = _hold_words(entry, why_open)[1]
                print(f"{hdr}: NOT torn down. Nothing of this package is live in strategy_list, but {why_open}. "
                      f"A deploy MAY BE RUNNING and may still create and fund a wallet. Nothing was closed"
                      f"{request}.\n" + _hold_next(entry, rerun, cmd_for))
                sys.exit(2)
            if ever:
                # Rows exist but none is LIVE, so every one is terminal. Name the statuses rather
                # than printing a bare `closed.`: this branch also fires for a package whose only
                # records are old FAILED/TERMINATED strategies, where no close ever ran.
                seen = sorted({str(_cli.strategy_status(r) or "?").upper() for r in ever})
                noun = "strategy" if len(ever) == 1 else "strategies"
                print(f"{hdr}: closed — {len(ever)} {noun}, all {'/'.join(seen)}.{note}")
                if unchecked:
                    sys.exit(2)
            else:
                print(f"{hdr}: no strategies for this package on this account — nothing to close.")
            sys.exit(0)
        if skipped and a.json:
            print(json.dumps({"strategy": strategy_label, "status": "partial", "instances": [],
                              "simulationsNotClosed": skipped, "runtimesNotChecked": unchecked}, indent=2))
            sys.exit(2)
        what = "strategies or simulations" if both and not skipped else "strategies"
        print(f"{hdr}: no OPEN {what} to close.{note}" + (_skipped_simulations_note(skipped) if skipped else ""))
        sys.exit(2 if unchecked or skipped else 0)

    if a.simulation and not a.dry_run:
        _refuse_if_simulation_writes_off(targets, rerun)
    # stop runtime + trigger strategy_close per instance — in PARALLEL (each instance uses its own MCP client),
    # then hand off to the agent to poll. The runtime inventory is fetched ONCE and shared (instances target distinct ids).
    # Fail CLOSED. An unreadable inventory used to read as "no runtime", so every target skipped the
    # delete and strategy_close fired while its runtime kept running (and could re-enter).
    if runtimes is None:
        runtimes = _inventory_or_stop(rerun, a.json)
    if a.dry_run or len(targets) == 1:
        results = [close_one(label, strat, runtimes, a.dry_run, log, rerun, sweep)
                   for label, strat in targets]
    else:
        with ThreadPoolExecutor(max_workers=min(8, len(targets))) as ex:
            results = list(ex.map(lambda t: close_one(t[0], t[1], runtimes, a.dry_run, log, rerun, sweep),
                                  targets))

    statuses = {r["status"] for r in results}
    overall = ("planned" if a.dry_run else
               "failed" if "failed" in statuses else
               "closing" if "closing" in statuses else
               "closed" if statuses <= {"closed"} else "partial")
    out = {"strategy": strategy_label, "status": overall, "instances": results}
    if skipped:
        out["simulationsNotClosed"] = skipped
    oom = any(r.get("oom") for r in results)
    if oom:
        out.update(_cli.oom_fields())

    # A START for this package whose reply never came back left its request id open in the deploy
    # journal, and the next `deploy.py create` would reuse it: the runtime then answers with the OLD
    # job (`repeated`), now closed, and nothing new runs. Once the close is triggered, that START is
    # accounted for, so close the entry and let the next deploy mint a new id. Not while its job may
    # still be running, though: it can go on to create and fund a wallet the close did not see.
    # A take-live variant the package's job left live is checked before the START is settled here too: its
    # strategy runs under the variant's id, which this close's inventory did not read. The check runs after
    # the START scan, so it covers a variant job that scan is the first to find.
    def _variant_check():
        found = _variant_live_after_its_job(mcp, pkg, a.simulation, why)
        return _variant_hold(pkg, found, cmd_for, a.simulation) if found else None
    # A sweep-found target took this path with `journal_seen` set: a START recorded or acknowledged since the job
    # check was not read, so the settle compares against it first, under its lock.
    pending = _close_open_request(pkg, a, variant_check=_variant_check, seen=journal_seen) \
        if overall in ("closing", "closed") else None
    # The instances may be closed; the package's teardown is not done while its START request is open.
    overall = _package_status(overall, pending)
    out["status"] = overall
    if pending:
        entry, why_open = pending
        out["openDeployRequest"] = {"requestId": entry["requestId"], "sentAt": entry.get("sentAt"),
                                    "why": why_open}
    job_stop = None
    if pending and _cli.sigkilled(why_open):
        # The close went out, but the job-record read was killed: the stop, never "poll status now"
        # and never "poll by re-running close" (both load the CLI that was just killed).
        job_stop = (f"NOT torn down yet: the deploy START {entry['requestId']} (sent at "
                    f"{entry.get('sentAt', '?')}) never got an answer, and {why_open}, so whether a "
                    f"deploy is running is unknown: it may still create and fund a wallet. The request "
                    f"stays open.\n  " + _deploy_job_unknown_stop(rerun))
        oom = True
        out.update(_cli.oom_fields(stop=job_stop))

    if a.json:
        if job_stop:
            print(job_stop, file=sys.stderr)
        print(json.dumps(out, indent=2))
    else:
        print(f"\n{hdr}: {overall}")
        for r in results:
            extra = f"  ({r['error']})" if r.get("error") else ""
            print(f"  - {r['instance']}: {r['status']}{extra}")
        if overall == "closing" and not oom:
            if pkg:
                poll = f"close.py {pkg.id}{poll_sfx}"
            elif uploaded:
                poll = f"close.py {uploaded}{poll_sfx}"
            elif direct:
                poll = (f"close.py --strategy-id {a.strategy_id}{sfx}" if a.strategy_id
                        else f"close.py --address {a.address}{sfx}")
            else:
                poll = f"close.py --all{sfx}"
            print(f"\nClose triggered (runtimes stopped). strategy_close is async — positions flatten "
                  f"on-chain. Poll until closed by re-running: {poll}  (or check strategy_list status).")
        if skipped:
            print(_skipped_simulations_note(skipped))
        if job_stop:
            print(f"\nClose triggered for what is live (runtimes stopped); positions flatten on-chain.\n"
                  + job_stop, file=sys.stderr)
        elif pending:
            held, request = _hold_words(entry, why_open)
            print(f"\nNOT torn down yet: {held}. A deploy MAY BE "
                  f"RUNNING and may still create and fund a wallet; close.py cannot stop a deploy job"
                  f"{'; the request stays open' if request else ''}.\n" + _hold_next(entry, rerun, cmd_for))

    # state is ephemeral: once a package is torn down, clear its deploy state so the next deploy is clean
    if pkg and not a.dry_run:
        try:
            (pkg.dir / ".deploy-state.json").unlink()
        except OSError:
            pass
    sys.exit(_cli.EXIT_OOM if oom else 2 if overall in ("failed", "partial") or pending or skipped else 0)


if __name__ == "__main__":
    # OpenClaw reads exec output through a pipe; flushed lines survive an exec killed at its limit.
    sys.stdout.reconfigure(line_buffering=True)
    main(sys.argv)
