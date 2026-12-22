"""The deploy request journal (K2): one JSON entry per package and world under the durable strategies
root, `<strategies_root()>/.deploy-requests/<package id>.json` (`<package id>.simulation.json` for a
simulation), holding the request id the last
`senpi.deploy.start` carried and whether that START was accounted for (`resolved`).

`deploy.py` writes it (mint, reuse, resolve on a reply naming a job, `deploy.py status` seeing the
job); `close.py <id>` resolves it when it ends with nothing of the package live
(a close it triggered, or every strategy already closed) and, when no strategy is live, only once
the job record shows no deploy job running. Nothing deletes an entry."""
# Copyright 2026 Senpi (https://senpi.ai) — Apache-2.0
import contextlib
import fcntl
import json
import os
import re
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _pkg  # noqa: E402

REQUEST_DIR = ".deploy-requests"
# A package id names a file under the journal dir: only a plain name is ever used as one.
_PLAIN_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*")


def utc_stamp(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def key(pkg_id, simulation):
    """The journal key for a package in one world. A simulation deploy (`senpi.deploy.startSimulation`)
    keeps its own entry, so a simulation START never reuses a live START's request id, nor the reverse."""
    return f"{pkg_id}.simulation" if simulation else pkg_id


def path_for(pkg_id):
    return _pkg.strategies_root() / REQUEST_DIR / f"{pkg_id}.json"


_held = threading.local()


@contextlib.contextmanager
def locked(pkg_id):
    """Serialize every read-update-write of `pkg_id`'s entry (mint, attempt, resolve) across processes
    and threads: an exclusive `flock` on `<entry>.lock`. Re-entrant within one thread. A lock file that
    cannot be opened runs the update unlocked, as before, with a warning."""
    depth = getattr(_held, "depth", None)
    if depth is None:
        depth = _held.depth = {}
    if depth.get(pkg_id):
        depth[pkg_id] += 1
        try:
            yield
        finally:
            depth[pkg_id] -= 1
        return
    path = path_for(pkg_id).with_name(f"{pkg_id}.json.lock")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as e:
        print(f"warning: could not lock the deploy request journal {path} ({e}); updating it unlocked.",
              file=sys.stderr)
        yield
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        depth[pkg_id] = 1
        try:
            yield
        finally:
            depth[pkg_id] = 0
    finally:
        os.close(fd)        # closing the descriptor releases the lock


def read(pkg_id):
    if not isinstance(pkg_id, str) or not _PLAIN_ID.fullmatch(pkg_id):
        return None
    try:
        entry = json.loads(path_for(pkg_id).read_text())
    except FileNotFoundError:
        # A simulation journaled while simulations were called paper sits under `<id>.paper`; it
        # moves to the `.simulation` key on its first read.
        if not pkg_id.endswith(".simulation"):
            return None
        entry = read(pkg_id.removesuffix(".simulation") + ".paper")
        if entry:
            write(pkg_id, entry)
        return entry
    except (OSError, ValueError):
        return None
    return entry if isinstance(entry, dict) else None


def write(pkg_id, entry):
    path = path_for(pkg_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(entry, indent=2) + "\n")
        os.replace(tmp, path)
        return True
    except OSError as e:
        print(f"warning: could not write the deploy request journal {path} ({e}).", file=sys.stderr)
        return False


# How many START attempts an entry keeps (`attempts`, oldest first).
ATTEMPTS_KEEP = 20
# How many distinct package dirs an entry remembers having asked under its id (`packageDirs`).
PACKAGE_DIRS_KEEP = 50


def record_attempt(pkg_id, rid, attempt):
    """Append one START attempt (`{"sentAt": <ms ISO>, "budget", "packageDir", "fromSimulationId"?}`)
    to `pkg_id`'s entry when it holds `rid`, before that START is sent: `deploy.py status --request-id`
    holds a record to the attempt that can have produced it. Returns True when written."""
    with locked(pkg_id):
        entry = read(pkg_id)
        if not entry or entry.get("requestId") != rid:
            return False
        attempts = [a for a in entry.get("attempts") or [] if isinstance(a, dict)]
        # Every dir that asked under this id, kept past the attempt list's bound: a job whose creating
        # attempt fell out of `attempts` is still matched to the dir it was named with. An entry from
        # before `packageDirs` is seeded from its first dir and every attempt it still holds.
        if "packageDirs" in entry:
            seed = entry.get("packageDirs") or []
        else:
            seed = [(entry.get("paramsKey") or {}).get("packageDir")] + [a.get("packageDir") for a in attempts]
        dirs = []
        for d in seed + [attempt.get("packageDir")]:
            if isinstance(d, str) and d and d not in dirs:
                dirs.append(d)
        entry["attempts"] = (attempts + [attempt])[-ATTEMPTS_KEEP:]
        entry["packageDirs"] = dirs[-PACKAGE_DIRS_KEEP:]
        return write(pkg_id, entry)


def mark_attempt(pkg_id, rid, attempt_id, **fields):
    """Set `fields` on the attempt `attempt_id` of `pkg_id`'s entry holding `rid` (e.g. `unsent=True` for a
    START that was definitely never dispatched). Returns True when written."""
    with locked(pkg_id):
        entry = read(pkg_id)
        if not entry or entry.get("requestId") != rid:
            return False
        hit = False
        for a in entry.get("attempts") or []:
            if isinstance(a, dict) and a.get("attemptId") == attempt_id:
                a.update(fields)
                hit = True
        return write(pkg_id, entry) if hit else False


def note_job_package(pkg_id, deploy_id, package_id):
    """Keep on `pkg_id`'s entry, settled with job `deploy_id`, the package that job runs under (`jobPackageId`):
    a take-live of a variant runs under the variant's id, which a close checks after the job's history is pruned.
    Returns True when written."""
    if not (isinstance(deploy_id, str) and isinstance(package_id, str) and package_id):
        return False
    with locked(pkg_id):
        entry = read(pkg_id)
        if not entry or entry.get("resolved") != deploy_id or entry.get("jobPackageId") == package_id:
            return False
        entry["jobPackageId"] = package_id
        return write(pkg_id, entry)


def newest_attempt(entry):
    """The id of the newest attempt journaled in `entry` that was not marked unsent, "" when none: the
    fence a caller passes to `resolve` after reading the entry."""
    sent = [a for a in (entry or {}).get("attempts") or [] if isinstance(a, dict) and not a.get("unsent")]
    return (sent[-1].get("attemptId") or "") if sent else ""


def key_for_rid(rid):
    """The journal key whose entry holds request id `rid`, or None."""
    try:
        files = sorted((_pkg.strategies_root() / REQUEST_DIR).glob("*.json"))
    except OSError:
        return None
    for path in files:
        try:
            entry = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(entry, dict) and entry.get("requestId") == rid:
            return path.name[: -len(".json")]
    return None


def find_by_rid(rid):
    """The entry (open or resolved) that holds request id `rid`, or None."""
    try:
        files = sorted((_pkg.strategies_root() / REQUEST_DIR).glob("*.json"))
    except OSError:
        return None
    for path in files:
        try:
            entry = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(entry, dict) and entry.get("requestId") == rid:
            return entry
    return None


def resolve(pkg_id, rid, outcome, attempt=None, job_untagged=False, job_started=None, package=None):
    """`settle(...)`'s outcome is "resolved"."""
    return settle(pkg_id, rid, outcome, attempt, job_untagged, job_started, package)[0] == "resolved"


def resolve_detail(pkg_id, rid, outcome, attempt=None, job_untagged=False, job_started=None):
    """`settle(...)`'s outcome alone."""
    return settle(pkg_id, rid, outcome, attempt, job_untagged, job_started)[0]


def _epoch(iso):
    try:
        return datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def settle(pkg_id, rid, outcome, attempt=None, job_untagged=False, job_started=None, package=None):
    """Close `pkg_id`'s entry if it is still open, and (with `rid`) only if it holds that id. `package`, the
    package the settling job runs under, is kept in the same write (`jobPackageId`, see `note_job_package`). With
    `attempt`, only if that is still the newest sent attempt journaled under it ("" = the caller saw
    none): a newer START that reserved its own attempt keeps the request open. `job_untagged` is a job
    that carries no attempt id (a runtime that does not read STARTs by attempt). It settles the entry
    only when it can be the newest sent attempt's: no attempt was sent tagged (`byId`, whose job would
    carry its id), and the job started (`job_started`, epoch seconds) no earlier than that attempt was
    reserved, or, with no start time, that attempt is the only one.

    Returns `(outcome, entry)`: "resolved", "not-open" (no entry, or already closed), "other-id",
    "fenced" (a newer attempt) or "write-failed", with the entry as read under the lock ({} if none)."""
    with locked(pkg_id):
        entry = read(pkg_id)
        if not entry or entry.get("resolved") is not None:
            return "not-open", entry or {}
        if rid is not None and entry.get("requestId") != rid:
            return "other-id", entry
        sent = [a for a in entry.get("attempts") or [] if isinstance(a, dict) and not a.get("unsent")]
        if job_untagged:
            if any(a.get("byId") for a in sent):
                return "fenced", entry
            reserved = _epoch(sent[-1].get("sentAt")) if sent else None
            if sent and not (job_started is None and len(sent) == 1) and \
                    (job_started is None or reserved is None or job_started < reserved):
                return "fenced", entry
        # The fence: `attempt` is the newest attempt the caller saw ("" for none); a START that reserved
        # its attempt since keeps the request open.
        elif attempt is not None and sent and sent[-1].get("attemptId") != attempt:
            return "fenced", entry
        seen = dict(entry)
        entry.update(resolved=outcome, resolvedAt=utc_stamp(time.time()),
                     **({"jobPackageId": package} if isinstance(package, str) and package else {}))
        return ("resolved" if write(pkg_id, entry) else "write-failed"), seen
