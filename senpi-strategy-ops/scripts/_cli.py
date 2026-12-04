#!/usr/bin/env python3
"""Shared helpers for the lifecycle scripts: CLI runner, direct runtime calls (`gateway_call`:
`senpi call`, `openclaw gateway call` only when senpi sent nothing), tolerant JSON digging and runtime/strategy lookups. Used by deploy.py, close.py
and status.py.

The openclaw/MCP JSON shapes are not strictly pinned, so every extractor tries a few key
spellings and degrades gracefully (returns None / []) rather than throwing on a missing field.
"""
# Copyright 2026 Senpi (https://senpi.ai) — Apache-2.0
import hashlib
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time


# ---- openclaw CLI ----

# The two rc=-1 causes are not the same event: a spawn failure means the command NEVER RAN, a timeout
# means it ran and we stopped waiting (so whatever it dispatched may still be in flight). Callers on the
# money path have to tell them apart, so the spawn message carries a stable prefix instead of prose.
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


def run_cli(args, timeout=60):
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


# The script beside this module that every kill steers to: resolved here, so it is right on an
# overlay or under `~/.openclaw`, not only at the image's `/data/.openclaw` path.
STATUS_PY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "status.py")
# `killed_note`'s line: a named signal, or `signal <n>` for one `signal.Signals` cannot name.
_KILLED_LINE = re.compile(r"^killed by (?:SIG[A-Z0-9]+|signal \d+) \(rc -\d+\) before it answered$")


def is_sigkill(rc):
    return isinstance(rc, int) and rc == -signal.SIGKILL


class Cause(str):
    """A failed call's cause: the text every caller prints, plus the call's `rc`, so a caller decides
    on the rc (a SIGKILL) and never on the wording. A `str`, so every existing reader is unchanged."""

    def __new__(cls, text, rc=None):
        c = super().__new__(cls, text)
        c.rc = rc
        return c


def sigkilled(*causes):
    """True when any cause (a `Cause`, a list of them, or a gateway_call result) carries a SIGKILL."""
    for c in causes:
        if isinstance(c, dict):
            c = [Cause("", c.get("rc"))]
        elif not isinstance(c, (list, tuple)):
            c = [c]
        if any(is_sigkill(getattr(x, "rc", None)) for x in c):
            return True
    return False


# The ONE exit code for "a call here was SIGKILLed: out of memory, stop" — every lifecycle script
# (deploy.py, close.py, status.py) exits with it, so a caller branches on the code, never the words.
# Outside every other map (D-12 0-6, verify 0/1/3, close 0/1/2, validate 0-3); mnemonic for SIGKILL.
EXIT_OOM = 9
# status.py's exit when the runtime list could not be read (and was not killed): no openclaw here,
# or `senpi.listRuntimes` failed or timed out. Its rows still print (runtime-unknown); only exit 0
# says the list was read, which is what makes 0 the out-of-memory way back (`oom_wait`).
STATUS_INVENTORY_UNREAD = 1


def oom_wait():
    """WHEN a SIGKILLed call may be tried again: an event, then the read that shows it happened. A
    kill steer without it strands the user (told to stop, with no sanctioned way back).

    The sign is status.py's exit 0, and only because status.py exits 0 ONLY when it actually read
    the runtime list: an unreadable or timed-out list exits `STATUS_INVENTORY_UNREAD`, a kill
    `EXIT_OOM`. "Not killed" alone is not the sign: a timed-out read on a box still short of memory
    is not killed either. A list unreadable for another reason never turns 1 into 0, so past a
    restart the way back follows the cause status.py prints (it is not always the gateway: an
    unreadable strategy list exits 1 too), and ends in telling the user and stopping when that cause
    repeats, rather than a wait or re-run with no end. It never calls that cause "not memory": a box
    still short of memory exits 1 on a timeout too."""
    return (f"Try again only after the box restarts or memory frees: `python3 {STATUS_PY}` exiting 0 "
            f"is the sign it has (it exits 0 only once it has read the runtime list; "
            f"{STATUS_INVENTORY_UNREAD} = the list could not be read, {EXIT_OOM} = killed again: "
            f"not yet). If status.py still exits {STATUS_INVENTORY_UNREAD} after a restart, follow the "
            f"cause it prints; if that cause repeats, tell the user and stop. Don't keep re-running.")


def oom_stop(state, tell):
    """THE out-of-memory stop, one producer for every script: a call here was SIGKILLed, so every
    further call on this box (a read, a poll, a re-run) loads the same CLI and is killed too. `state`
    is what is true now (what was or was not changed); `tell` is what the user hears. Never a retry
    now, and always the way back (`oom_wait`)."""
    return (f"The box is most likely out of memory (a SIGKILL is what its out-of-memory killer sends): "
            f"stop here. {state} Do not re-run this or any other command now, and do not poll: it is "
            f"killed too. Tell the user {tell}. {oom_wait()}")


def oom_fields(rc=-signal.SIGKILL, stop=None):
    """The JSON fields every `--json` document carries on the out-of-memory stop."""
    return {"oom": True, "killed_rc": rc, **({"stop": stop} if stop else {})}


def emit_oom(stop, as_json=False, doc=None, rc=-signal.SIGKILL):
    """Print the out-of-memory stop and return `EXIT_OOM`: the stop on stderr, and under `--json` one
    document on stdout (`doc` plus `oom_fields`). Callers return or `sys.exit` what this returns."""
    print(stop, file=sys.stderr)
    if as_json:
        print(json.dumps({**(doc or {}), **oom_fields(rc, stop)}, indent=2))
    return EXIT_OOM


def read_killed_hint(rc):
    """What a killed READ adds to the fact: on SIGKILL, stop. Any further read loads the same CLI on
    the same box and is killed too; a write was never in play, so there is nothing to check first."""
    if not is_sigkill(rc):
        return ""
    return (" — the box is most likely out of memory: stop here. Re-running this or another read now will "
            "be killed too; tell the user the box is out of memory. " + oom_wait())


def cause_fact(cause):
    """A cause without the stop `read_killed_hint` appended to it: for printing beside `oom_stop`,
    which says the stop once."""
    return str(cause).replace(read_killed_hint(-signal.SIGKILL), "")


def runtime_cli_available(why=None):
    """A runtime CLI answers here: `senpi --version` (the runtime daemon's CLI) rc 0, else — no daemon
    on this box — `openclaw --version` rc 0. A SIGKILLed probe is the box running out of memory,
    never a missing CLI: `why` receives its `Cause` (rc -9) so the caller says stop, not "no CLI"."""
    rc, out, err = run_cli(["senpi", "--version"], timeout=15)
    if rc == 0:
        return True
    senpi_said = f"senpi --version: {error_tail(err, out) or f'exited {rc}'}"
    if is_sigkill(rc):
        if why is not None:
            why.append(Cause(senpi_said + read_killed_hint(rc), rc))
        return False
    rc, out, err = run_cli(["openclaw", "--version"], timeout=15)
    if rc != 0 and why is not None:
        why.append(Cause(f"openclaw --version: {error_tail(err, out) or f'exited {rc}'} ({senpi_said})"
                         + read_killed_hint(rc), rc))
    return rc == 0


# ---- runtime CLI verbs (`senpi <verb>`, `openclaw senpi <verb>` on a box without the daemon) ----
#
# `senpi` and `openclaw senpi` are ONE implementation (OpenClaw's verb passes straight through to
# `senpi` on a daemon box), so the fallback is only for a box where `senpi` itself cannot run: no
# binary, or the box launcher's "not installed on this box yet". Any other senpi answer is THE answer.
SENPI_NOT_INSTALLED = re.compile(r"not installed on this box yet")


def runtime_verb_argv(args):
    """The `senpi <args>` argv (also what a hint shows the agent)."""
    return ["senpi", *args]


def run_runtime_cli(args, timeout=60):
    """`senpi <args>` → (rc, stdout, stderr), as `run_cli`. Falls back to `openclaw senpi <args>`
    within the same wall clock only when senpi never ran or the launcher says the daemon is not
    installed here: nothing reached a runtime, so the verb (an `update --apply` included) runs once."""
    t0 = time.time()
    rc, out, err = run_cli(runtime_verb_argv(args), timeout)
    never_ran = rc == -1 and err.startswith(SPAWN_FAILED_PREFIX)
    if not (never_ran or (rc == 1 and SENPI_NOT_INSTALLED.search(err or ""))):
        return rc, out, err
    left = timeout - (time.time() - t0)
    if left < 1:
        return rc, out, err
    rc2, out2, err2 = run_cli(["openclaw", "senpi", *args], left)
    if rc2 == -1 and err2.startswith(SPAWN_FAILED_PREFIX) and not never_ran:
        return rc, out, err
    return rc2, out2, err2


def runtime_cli_json(args, timeout=60):
    """`cli_json` for a runtime verb (`run_runtime_cli`): the parsed stdout object, or None."""
    _rc, out, _err = run_runtime_cli(args, timeout)
    if not out.strip():
        return None
    return _extract_json(out)


def runtime_call_hint(method, params=None, rpc_timeout_ms=None):
    """A runtime call the agent may be told to run by hand: the `senpi call` line, and the
    `openclaw gateway call` line for a box without the runtime daemon."""
    rpc_timeout_ms = READ_RPC_MS if rpc_timeout_ms is None else rpc_timeout_ms
    return (f"`{shlex.join(gateway_argv(method, params, rpc_timeout_ms))}` (on a box without the "
            f"runtime daemon: `{shlex.join(openclaw_gateway_argv(method, params, rpc_timeout_ms))}`)")


# ---- direct runtime calls (`senpi call <method> --json`, fallback `openclaw gateway call`) ----
#
# The runtime verbs are thin wrappers over one method each. `senpi call` (the runtime daemon's CLI)
# reaches the daemon over its local API, so it answers while the OpenClaw gateway sleeps, and prints
# exactly what `openclaw gateway call --json` prints on 10.x, plus `sent: "nothing" | "maybe"` in
# every error. On a box without the daemon the same call goes to `openclaw gateway call` (no plugin
# load, about 1 s) — but only when senpi provably sent nothing (`senpi_sent_nothing`).

# A gateway refusal is a message that OPENS with a bracketed taxonomy code; `W_` codes are warnings.
# Mirrors the runtime's `isRefusalMessage` (`src/deploy/taxonomy.ts`).
_REFUSAL_MESSAGE = re.compile(r"^\s*\[([A-Z][A-Z0-9_]*)\]")
# 5.x writes a gateway's error answer to stderr behind this prefix; the message is the rest.
_GW_REQUEST_ERROR_5X = re.compile(r"^Gateway call failed: GatewayClientRequestError: ", re.M)
_GW_TRANSPORT_5X = re.compile(r"GatewayTransportError: ?([^\n]*)")
_GW_CLI_PARSE = re.compile(r"^\s*error: (?:unknown command|unknown option|too many arguments|"
                           r"required option|option '[^']*' argument missing)", re.M)


def is_refusal_message(message):
    m = _REFUSAL_MESSAGE.match(str(message or ""))
    return bool(m) and not m.group(1).startswith("W_")


def _classify_gateway_message(method, message):
    # The FIRST line only: on 5.x the message is the rest of stderr, and warning lines can follow it.
    first = (str(message or "").strip().splitlines() or [""])[0].strip()
    if first == f"unknown method: {method}":
        return "unknown_method"
    return "refused" if is_refusal_message(message) else "error"


# Default budget (RPC ms / our wall clock s), used by the `senpi.listRuntimes` and
# `senpi.getHealthStatus` reads. They answer from the gateway's memory and registry: about 1 s on 10.10.
READ_RPC_MS, READ_WALL_S = 15000, 25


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


# The chat the agent's exec runs in, set by the runtime's tool hook. A simulation quote carries it so
# the user's yes is matched to the chat that showed the quote.
CHAT_SESSION_ENV = "SENPI_CHAT_SESSION"


def with_chat_session(method, params):
    """`params` of a batch dry run with `chatSession` from the exec's env; anything else unchanged."""
    session = os.environ.get(CHAT_SESSION_ENV, "").strip()
    if (method != "senpi.simulations.startBatch" or not isinstance(params, dict)
            or params.get("dryRun") is not True or not session or "chatSession" in params):
        return params
    return {**params, "chatSession": session}


def gateway_call(method, params=None, rpc_timeout_ms=READ_RPC_MS, timeout_s=READ_WALL_S):
    """Call one runtime method directly: `senpi call` first (the runtime daemon's CLI, which works
    while OpenClaw sleeps), then `openclaw gateway call` ONLY when `senpi_sent_nothing` says the
    senpi attempt reached nothing (no daemon on this box, daemon down, unknown method). Never after
    an answer, a timeout, a kill or anything unreadable: that call may have been sent, and a second
    one could start a deploy twice. Returns a dict, never raises:

      {"kind", "payload", "code", "message", "rc", "stderr", "argv", "elapsed", "transport",
       "via", "sent", "fallback_from"}

    `kind` is one of:
      ok              rc 0 and stdout parsed: `payload` is the handler's raw answer
      refused         the runtime answered no, with a taxonomy message (`[E_…]`, `[NOT_FOUND]` …)
      unknown_method  the runtime has no such method (a runtime without it)
      error           the runtime answered no, without a taxonomy code
      transport       no answer came back (closed, timeout); the request MAY have been sent
      timeout         this script's wall clock fired; the request MAY have been sent
      cli_parse       the CLI rejected the command line: nothing was sent
      spawn_failed    neither senpi nor openclaw ran: nothing was sent
      unreadable      anything else

    `via` is the CLI whose answer this is ("senpi" | "openclaw"); `fallback_from` is what senpi said
    when the answer is openclaw's; `sent` is the envelope's own `sent` when it carried one.

    Handles every error contract: openclaw 5.x writes the error to stderr as text; openclaw 10.x and
    senpi write a JSON envelope `{"ok": false, "error": {"type", "code", "message", …}}` to stdout."""
    r = {"kind": None, "payload": None, "code": None, "message": None, "rc": None, "stderr": "",
         "argv": None, "elapsed": None, "transport": None, "via": None, "sent": None,
         "fallback_from": None}
    params = with_chat_session(method, params)
    try:
        argv = gateway_argv(method, params, rpc_timeout_ms)
        openclaw_argv = openclaw_gateway_argv(method, params, rpc_timeout_ms)
    except (TypeError, ValueError) as e:
        r.update(kind="cli_parse", message=f"params are not valid JSON: {e}")
        return r
    r["argv"], r["via"] = argv, "senpi"
    t0 = time.time()
    rc, out, err, timed_out, spawn_error = _spawn(argv, timeout_s)
    if not timed_out and senpi_sent_nothing(rc, out, err, spawn_error):
        senpi_said = (f"{SPAWN_FAILED_PREFIX}senpi ({spawn_error})" if spawn_error is not None
                      else error_tail(err, out, 300) or f"senpi exited {rc}")
        left = timeout_s - (time.time() - t0)
        if left >= 1:
            rpc = min(int(rpc_timeout_ms), max(500, int((left - 1) * 1000)))
            fb_argv = openclaw_argv if rpc == int(rpc_timeout_ms) else openclaw_gateway_argv(method, params, rpc)
            fb = _spawn(fb_argv, left)
            # openclaw missing too: keep senpi's own answer, unless senpi never ran either.
            if fb[4] is None or spawn_error is not None:
                rc, out, err, timed_out, spawn_error = fb
                r.update(argv=fb_argv, via="openclaw", fallback_from=senpi_said)
    r["elapsed"] = round(time.time() - t0, 3)
    r["rc"], r["stderr"] = rc, (err or "")[-4000:]
    if spawn_error is not None:
        r.update(kind="spawn_failed",
                 message=f"{SPAWN_FAILED_PREFIX}{r['via']} ({spawn_error})"
                         + (f"; before it: {r['fallback_from']}" if r["fallback_from"] else ""))
        return r
    if timed_out:
        r.update(kind="timeout", message=f"no answer within {timeout_s}s; the process group was killed")
        return r
    obj = _extract_json(out)
    if rc == 0:
        if obj is None:
            r.update(kind="unreadable", message="rc 0 but stdout carried no JSON")
        else:
            r.update(kind="ok", payload=obj)
        return r
    if isinstance(obj, dict) and obj.get("ok") is False and isinstance(obj.get("error"), dict):
        e = obj["error"]
        etype, msg = e.get("type"), str(e.get("message") or "")
        r.update(code=e.get("code"), message=msg, sent=e.get("sent"))
        if etype == "gateway_request_error":
            r["kind"] = _classify_gateway_message(method, msg)
        elif etype == "gateway_transport_error":
            r.update(kind="transport", transport=e.get("kind"))
        elif etype == "cli_error" and _GW_CLI_PARSE.search(msg if msg.startswith("error:") else f"error: {msg}"):
            # 10.x reports a command-line rejection as `cli_error` — nothing was sent.
            r["kind"] = "cli_parse"
        else:
            # `gateway_credentials_required`, and `cli_error` as the catch-all for ANY unclassified
            # failure during the call (OpenClaw `formatCliJsonFailure`): it may have been sent.
            r["kind"] = "error"
        return r
    m = _GW_REQUEST_ERROR_5X.search(err or "")
    if m:
        msg = (err or "")[m.end():].strip()
        r.update(kind=_classify_gateway_message(method, msg), message=msg)
        return r
    t = _GW_TRANSPORT_5X.search(err or "")
    if t:
        kind = "timeout" if "timeout" in t.group(1).lower() else "closed"
        r.update(kind="transport", transport=kind, message=t.group(1).strip())
        return r
    if _GW_CLI_PARSE.search(err or ""):
        r.update(kind="cli_parse", message=error_tail(err))
        return r
    r.update(kind="unreadable", message=error_tail(err, out))
    return r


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


def cli_json(args, timeout=60):
    """Run a CLI command expected to emit JSON on stdout; return the parsed object or None.

    Does NOT gate on `rc`: some verbs (`deploy status`) exit with the JOB's own verdict code, not
    a transport code, so a refusal still prints a complete report. Discarding it on `rc != 0` threw
    away the one payload callers most need to read. Mirrors `deploy.py`'s `read_status`, which
    already ignores rc for the same reason. A transport failure still degrades to None here because
    it also leaves `out` empty or unparseable — the sentinel survives on those grounds, not on rc."""
    _rc, out, _err = run_cli(args, timeout)
    if not out.strip():
        return None
    return _extract_json(out)


# Stdout/stderr lines that are pure plugin/telemetry chatter — never the failure cause.
_NOISE_PREFIXES = ("[plugins]",)


def _head_and_tail(text, limit):
    """Both ends of an over-limit error, with the omission said out loud. A refusal opens with
    the `[CODE]` line agents branch on and closes with the cause detail — a tail-only cut
    decapitates the code line (the scanner-`enabled` refusal did exactly this), a head-only cut
    loses the cause. The tail gets the larger share: the code line is short, causes ramble."""
    if len(text) <= limit:
        return text
    head_n = limit // 3
    tail_n = limit - head_n
    marker = f"\n… [{len(text) - head_n - tail_n} chars omitted] …\n"
    return text[:head_n].rstrip() + marker + text[-tail_n:].lstrip()


def error_tail(err, out="", limit=600):
    """Best-available error text from a failed CLI call: prefer stderr, fall back to stdout;
    drop blank + known banner lines; over `limit` chars keep BOTH ends (head + tail, loud
    omission marker) — the head carries the `[CODE]` line agents branch on, the END carries
    the cause CLI failures print last. The raw fallback (nothing survived the noise filter)
    stays a plain LAST-`limit` cut: its text is unfiltered, so its head is exactly the banner
    flood that destroyed a cause once before (the register-error banner-flood blackout).

    ANSI escapes are stripped FIRST (before filtering) so a color-coded `\\x1b[90m[plugins]…`
    banner still matches the noise filter, and no raw escape sequences leak into
    `.deploy-state.json` / the report. If a stream filters down to nothing (all banner noise),
    we try the SAME filter on the other stream before the raw-tail fallback — a Node CLI that
    prints banners to stderr and the real error to stdout must not surface the banner as the
    cause. Filtering must never turn a non-empty capture into an empty message."""
    err_s = _strip_ansi(err or "").strip()
    out_s = _strip_ansi(out or "").strip()
    # A kill line (`killed_note`, appended by `_spawn`) is the one sure fact, so it is set aside and
    # always kept LAST; the cause is then looked for in the rest of stderr, then stdout (10.x writes
    # its error there), exactly as for a call that was not killed.
    err_lines = err_s.splitlines()
    kill = [ln.strip() for ln in err_lines if _KILLED_LINE.match(ln.strip())]
    if kill:
        err_s = "\n".join(ln for ln in err_lines if not _KILLED_LINE.match(ln.strip())).strip()
        rest = error_tail(err_s, out_s, max(limit - len(kill[-1]) - 1, 0)) if (err_s or out_s) else ""
        return "\n".join(t for t in (rest, kill[-1]) if t)
    for text in (err_s, out_s):
        if not text:
            continue
        lines = [ln for ln in text.splitlines()
                 if ln.strip() and not ln.strip().startswith(_NOISE_PREFIXES)]
        cleaned = "\n".join(lines).strip()
        if cleaned:
            return _head_and_tail(cleaned, limit)
    return (err_s or out_s)[-limit:]


# ---- tolerant extraction ----

def dig(obj, *keys, default=None):
    """Return obj[k] for the first key present (case-insensitive), else default."""
    if not isinstance(obj, dict):
        return default
    lower = {k.lower(): v for k, v in obj.items()}
    for k in keys:
        if k in obj:
            return obj[k]
        if k.lower() in lower:
            return lower[k.lower()]
    return default


def find_list_or_none(obj, *wrapper_keys):
    """Locate a list payload: a bare list, or nested under a common wrapper key. Returns **None**
    when the payload carries no list at all — which is NOT the same fact as an empty list.

    `find_list`'s `[]` answers both questions with one value, so a response whose shape drifted (a
    renamed wrapper, an error envelope) reads as "there is nothing" at every call site that trusts
    it. Callers that must fail closed on an unreadable surface use this one."""
    if isinstance(obj, list):
        return obj
    if isinstance(obj, dict):
        for k in wrapper_keys + ("data", "result", "items"):
            v = dig(obj, k)
            if isinstance(v, list):
                return v
        # single nested dict that itself wraps a list
        d = obj.get("data") if isinstance(obj.get("data"), dict) else None
        if d:
            return find_list_or_none(d, *wrapper_keys)
    return None


def find_list(obj, *wrapper_keys):
    """Locate a list payload (see `find_list_or_none`), degrading an unrecognised shape to `[]`."""
    found = find_list_or_none(obj, *wrapper_keys)
    return [] if found is None else found


# ---- runtime lookups (senpi.listRuntimes / senpi.getHealthStatus) ----

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def _strip_ansi(s):
    return _ANSI.sub("", s)


def wallet_match(a, b):
    """Compare two wallet strings, tolerating the truncated `0xabc…wxyz` / `0xabc...wxyz` form that
    `runtime list` prints in a TTY (full addresses when piped). Case-insensitive."""
    if not a or not b:
        return False
    a, b = str(a).strip().lower(), str(b).strip().lower()
    if a == b:
        return True
    for x, y in ((a, b), (b, a)):
        for sep in ("...", "…"):
            if sep in x:
                pre, _, suf = x.partition(sep)
                if pre and suf and y.startswith(pre) and y.endswith(suf):
                    return True
    return False


def _runtime_rows(payload):
    """`senpi.listRuntimes` payload → rows, or None when it carries no runtimes list (an empty list is
    an answer: no runtimes). Each row is the gateway's own (`id`, full `wallet`, `source`, `status`,
    lifecycle, `descriptor`) plus `name` = `id`, the key every reader here matches on. `status` holds
    the same strings the old `runtime list` table printed (`running`, `running — NO ENTRY SCANNERS`,
    `stopped`, boot-skip labels)."""
    rts = payload.get("runtimes") if isinstance(payload, dict) else None
    if not isinstance(rts, list):
        return None
    rows = []
    for r in rts:
        if not isinstance(r, dict):
            continue
        row = dict(r)
        row["name"] = r.get("id")
        rows.append(row)
    return rows


def list_runtimes_or_none(why=None):
    """The runtime inventory (running AND stopped), straight from `senpi.listRuntimes`, or None when
    the read produced no answer — so callers can tell 'no runtimes' (→ []) from 'couldn't read the
    inventory' (→ None). The teardown money path must never mistake an unreadable inventory for 'the
    runtime is gone'. `why`, a list, receives the cause as a `Cause` (its `rc` says if it was killed)."""
    r = gateway_call("senpi.listRuntimes", {}, rpc_timeout_ms=READ_RPC_MS, timeout_s=READ_WALL_S)
    rows = _runtime_rows(r["payload"]) if r["kind"] == "ok" else None
    if rows is None and why is not None:
        why.append(Cause(f"senpi.listRuntimes: {r['kind']}: {r['message'] or 'no runtimes list in the answer'}"
                         + read_killed_hint(r.get("rc")), r.get("rc")))
    return rows


def list_runtimes(why=None):
    """Like `list_runtimes_or_none` but [] on a failed read. Only for reads that ADD information;
    a money path uses `list_runtimes_or_none`. `why` still receives the failed read's `Cause`, so a
    caller can tell a SIGKILL (stop) from an empty inventory."""
    return list_runtimes_or_none(why=why) or []


def health_or_none(runtime_id=None, why=None):
    """`senpi.getHealthStatus` payload (`{statuses, updater, approvals?}`), or None when unreadable."""
    r = gateway_call("senpi.getHealthStatus", {"runtimeId": runtime_id} if runtime_id else {},
                     rpc_timeout_ms=READ_RPC_MS, timeout_s=READ_WALL_S)
    if r["kind"] == "ok" and isinstance(r["payload"], dict):
        return r["payload"]
    if why is not None:
        why.append(Cause(f"senpi.getHealthStatus: {r['kind']}: {r['message'] or 'no payload'}"
                         + read_killed_hint(r.get("rc")), r.get("rc")))
    return None


def runtime_name(rt):
    return dig(rt, "name", "id", "runtime_id", "runtimeId", "runtimeName")


def runtime_wallet(rt):
    # text-list entries carry "wallet" directly; `status -r` entries nest it under components — deep search.
    w = dig(rt, "wallet", "address", "walletAddress", "strategyWalletAddress", "strategyWallet")
    return w or _deep_first(rt, ["address", "wallet", "walletAddress", "strategyWalletAddress"])


def runtime_running(rt):
    st = dig(rt, "status", "state", "running", "health", "overallHealth")
    if isinstance(st, bool):
        return st
    s = str(st).lower()
    # "running — NO ENTRY SCANNERS" (B1) is a RUNNING runtime whose entry scanners never wired —
    # the process is up (and DSL may be protecting positions), so it must never read as stopped:
    # deploy.py's create closes "open but not running" strategies, and that would flatten a live one.
    if s.startswith("running"):
        return True
    if s in ("active", "live", "ok", "true", "healthy", "degraded"):
        return True
    return False


def runtime_no_entry_scanners(rt):
    """True when `runtime list` marks this running runtime as `running — NO ENTRY SCANNERS`
    (entry scanners never wired — positive wiring-failure evidence; NOT live)."""
    st = dig(rt, "status", "state")
    return "no entry scanners" in str(st or "").lower()


def find_runtime(name, why=None):
    """The runtime named `name`, or None. None is also an UNREADABLE inventory: `why` receives that
    read's `Cause`, and a caller that acts on "not found" must check it first."""
    for rt in list_runtimes(why=why):
        if runtime_name(rt) == name:
            return rt
    return None


def find_runtime_by_wallet(wallet, why=None):
    """Find a runtime bound to a wallet address (close maps strategy→runtime by wallet,
    so it doesn't depend on the runtime name). Tolerates truncated TTY wallets. `why`: as
    `find_runtime`."""
    if not wallet:
        return None
    for rt in list_runtimes(why=why):
        if wallet_match(runtime_wallet(rt), wallet):
            return rt
    return None


def _deep_first(obj, keys):
    """Deep-search a nested obj for the first value under any of `keys` (case-insensitive)."""
    if isinstance(obj, dict):
        v = dig(obj, *keys)
        if v is not None:
            return v
        for x in obj.values():
            r = _deep_first(x, keys)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for x in obj:
            r = _deep_first(x, keys)
            if r is not None:
                return r
    return None


# The few reads still on a runtime CLI verb (`senpi status|state -r`, not `senpi call`) share one
# budget: the openclaw fallback alone can take over a minute to start on a loaded box.
OPENCLAW_READ_TIMEOUT_S = 120


def runtime_status(name, timeout=OPENCLAW_READ_TIMEOUT_S):
    """`senpi status -r <name> --json` (`run_runtime_cli`) — lightweight per-runtime health (or None).

    Single fast read, no in-call retry. `_check_live` prefers the batched `runtime_health_map` (which
    already retries) and only falls here when a runtime is missing from that map; retry across reads is
    the caller's job (re-run `verify`, or its `--max-wait` poll loop) — NOT per call. Each CLI
    invocation pays ~2-3s startup, so a per-call retry loop silently blows verify's fast-single-check
    budget (regression seen live: 2× retries here + on `state` pushed one pass past verify's single-pass budget)."""
    return runtime_cli_json(["status", "-r", name, "--json"], timeout)


def runtime_state(name, timeout=OPENCLAW_READ_TIMEOUT_S):
    """`senpi state -r <name> --json` (`run_runtime_cli`) → parsed state, or None.

    Single fast read — do NOT retry in-call. `senpi.getSystemState` transiently THROWS for minutes
    after a runtime starts (external-scanner subprocesses still launching); a throw exits non-zero
    with empty stdout so this returns None. That is EXPECTED and cheap to handle: the scanner verdict
    falls straight through to `senpi status` (see deploy.py `_scanner_verdict`), which answers while
    `state` is still throwing. Waiting/retrying on `state` here just burns the caller's budget for a
    read we already know how to do without — retry belongs in the poll loop, not this call."""
    return runtime_cli_json(["state", "-r", name, "--json"], timeout)


def scanner_health_in_status(status_entry, scanner_name):
    """Per-scanner health string (or None) from a `senpi status` entry (getHealthStatus), by stable
    scanner name. The scanners component is `components.scanners.scanners[] = [{address, scannerId,
    health}]`. This is the RELIABLE liveness source: getHealthStatus keeps answering while
    getSystemState is still throwing post-deploy, and the runtime has already computed each scanner's
    health verdict for us here. Returns None both when status is unreadable and when the scanner isn't
    (yet) in the list — the caller treats both the same (a running runtime supervises the scanner
    regardless), so there is intentionally no 'was the list populated?' distinction to return."""
    for r in scanner_rows(status_entry):
        if dig(r, "scannerId", "name", "scanner") == scanner_name:
            return str(dig(r, "health") or "").lower() or None
    return None


def scanner_rows(status_entry):
    """`components.scanners.scanners[]` of a `senpi status` entry, tolerant of a flatter/rewrapped
    shape; [] when the entry carries none."""
    comp = None
    comps = dig(status_entry, "components")
    if isinstance(comps, dict):
        comp = comps.get("scanners")
    if not isinstance(comp, dict):
        comp = _deep_first(status_entry, ["scanners"])
    if isinstance(comp, dict):
        rows = comp.get("scanners")
    elif isinstance(comp, list):
        rows = comp
    else:
        rows = None
    return rows if isinstance(rows, list) else []


def scanner_reasons(status_entry):
    """The runtime's own words for why a scanner is not healthy — each row's `degradedReason`
    (the supervisor's crash-loop cause, or the scanner's last tick error while its last run errored;
    older runtimes set only the crash-loop cause).
    ['<scanner>: <reason>', …] for QUOTING; [] when the runtime carried none."""
    return [f"{dig(r, 'scannerId', 'name', 'scanner') or 'scanner'}: {r['degradedReason']}"
            for r in scanner_rows(status_entry) if isinstance(r, dict) and r.get("degradedReason")]


def runtime_health_map(why=None):
    """Health for ALL running runtimes in ONE `senpi.getHealthStatus` call, keyed by runtime name.
    One call regardless of fleet size. The gateway is flaky-empty, so try the single call twice.
    `why` receives a failed read's `Cause` (a SIGKILL among them)."""
    for _ in range(2):
        obj = health_or_none(why=why)
        if obj is None:  # failed or timed out: only the flaky-empty answer is worth a retry
            break
        sts = find_list(obj, "statuses")
        if sts:
            return {runtime_name(e): e for e in sts}
    return {}


# The keys that carry a HEALTH verdict the runtime itself computed. `RuntimeHealthStatus.health` and
# each `components.scanners.scanners[].health` are the real ones (senpi-trading-runtime
# `src/health/types.ts`); `overallHealth` is the older spelling this repo has always accepted.
HEALTH_KEYS = ("overallHealth", "health")
# Keys that carry a RUN or JOB state, not health: `runtime list`'s `status`, and a deploy snapshot's
# `state.overall`. They prove a process (or a job) exists — never that it is working.
_RUN_STATE_KEYS = ("overall", "status")


def _classify_health(raw, allow_healthy):
    h = str(raw).lower()
    if h in ("degraded", "warn", "warning"):
        return "degraded"
    if h in ("unhealthy", "failed", "error", "down", "false"):
        return "unhealthy"
    if allow_healthy and h in ("healthy", "ok"):
        return "healthy"
    return "unknown"  # unknown / disabled / a run state / unrecognised verdict → not proven live


def run_state(status_json):
    """The RUN/JOB state string an entry published (`status`/`overall`), or None — for QUOTING.

    Not health, and never rendered as health: it is the evidence a caller quotes when
    `health_verdict` reached its verdict off a run state because no health field was published."""
    h = _deep_first(status_json, list(_RUN_STATE_KEYS))
    return None if h is None else str(h)


def health_verdict(status_json):
    """Map a `senpi status` payload to healthy | degraded | unhealthy | unknown | None (shape-tolerant).

    Fail-closed twice over:

    * Any verdict that is PRESENT but not a recognised healthy/broken value — the runtime's
      `unknown` (scanner not yet proven by a tick), `disabled`, or future vocabulary — maps to
      `unknown`, never to None: None triggers the caller's "running" fallback, which would paint an
      unproven runtime ✅. None is reserved for payloads with no health field at all.
    * **Only a real health field may render `healthy`.** The runtime's health vocabulary is
      `healthy|degraded|unhealthy|disabled|unknown` — "running"/"live"/"true" are not in it, they are
      RUN states. Reading one as healthy turned a `{name, status: "running"}` entry into a ✅ for a
      runtime no tick had ever proven. A run-state key can still DOWNGRADE (positive broken evidence
      is believed wherever it is found); it can never promote.
    """
    h = _deep_first(status_json, list(HEALTH_KEYS))
    if h is not None:
        return _classify_health(h, allow_healthy=True)
    h = _deep_first(status_json, list(_RUN_STATE_KEYS))
    if h is None:
        return None
    return _classify_health(h, allow_healthy=False)


def active_positions(status_json):
    """Best-effort active-position count from a `senpi status` payload (None if not found)."""
    n = _deep_first(status_json, ["activePositions", "activePositionCount", "openPositions",
                                  "positionCount", "numPositions", "positions"])
    if isinstance(n, bool):
        return None
    if isinstance(n, (int, float)):
        return int(n)
    if isinstance(n, str) and n.strip().lstrip("-").isdigit():  # the gateway stringifies numbers
        return int(n)
    if isinstance(n, list):
        return len(n)
    return None


# ---- risk-gate pause: the runtime's own entry eligibility ----

RISK_PAUSED = ("CLOSED", "COOLDOWN")
# When each gate lets entries resume — the reader's next question. Ids are the runtime's `RiskGateId`
# (senpi-trading-runtime src/health/types.ts); an id this table does not know prints without a reset.
RISK_GATE_RESET = {
    "max_entries_day": "resets at 00:00 UTC",
    "daily_loss_halt": "resets at 00:00 UTC",
    "drawdown_halt": "holds until PnL recovers from its peak (or the day rollover, if configured)",
    "consecutive_loss": "expires on its own after the cooldown",
    "per_asset_cooldown": "expires on its own, for that asset",
}


def risk_pause(status_entry):
    """The runtime's own verdict on whether it may OPEN anything — `components.risk` of a
    `RuntimeHealthStatus` — as `{"eligibility": "CLOSED"|"COOLDOWN", "gates": [{gate, id, status,
    reason, reset}]}` while a guard rail holds entries, else None. None also when the record carries
    no risk component (older runtime, risk disabled): "cannot tell" is not "paused".

    This is NOT health, and it is why health alone misleads: a runtime paused by its own daily cap
    reports `health: healthy` — the scanner ticks, the DSL runs, and nothing opens. Left unsaid, the
    quiet reads as a dead strategy, and the wrong fix (close + redeploy) market-exits the book and
    starts the same gate again from zero."""
    comps = dig(status_entry, "components") if isinstance(status_entry, dict) else None
    risk = dig(comps, "risk") if isinstance(comps, dict) else None
    if not isinstance(risk, dict):
        return None
    elig = str(risk.get("eligibility") or "").upper()
    if elig not in RISK_PAUSED:
        return None
    gates = []
    for g in risk.get("gates") or []:
        if not isinstance(g, dict) or str(g.get("status") or "").upper() not in RISK_PAUSED:
            continue
        gid = str(g.get("gateId") or "") or None
        gates.append({"gate": g.get("gateName") or gid or "risk gate", "id": gid,
                      "status": str(g.get("status")).upper(), "reason": g.get("reason"),
                      "reset": RISK_GATE_RESET.get(gid or "")})
    return {"eligibility": elig, "gates": gates}


def describe_pause(pause):
    """One line for a `risk_pause` value — the gate's OWN words, then when it lets go:
    `CLOSED — Max Entries/Day: Max entries: 4/4 entries today (resets at 00:00 UTC)`."""
    if not pause:
        return ""
    bits = []
    for g in pause.get("gates") or []:
        s = str(g.get("gate") or "risk gate")
        if g.get("reason"):
            s += f": {g['reason']}"
        if g.get("reset"):
            s += f" ({g['reset']})"
        bits.append(s)
    return f"{pause['eligibility']} — " + ("; ".join(bits) if bits else "a risk gate holds entries")


# ---- the running recipe vs the package on disk ----

def runtime_descriptors(rows=None):
    """`senpi.listRuntimes` → {runtime name: descriptor} for every runtime that carries one. The
    engine renders the descriptor from the recipe it is actually RUNNING (senpi-trading-runtime
    `describeRuntimeEntry`), so it is the one read that can say whether an edit on disk ever reached
    the runtime. Fail-open `{}`: older builds carry no descriptor, and a status surface must not
    crash on that. `rows`: a `list_runtimes()` answer already read, so a caller does not list twice."""
    out = {}
    for e in (rows if rows is not None else (list_runtimes_or_none() or [])):
        if isinstance(e, dict) and isinstance(e.get("descriptor"), dict):
            name = e["descriptor"].get("name") or e.get("id") or e.get("name")
            if name:
                out[str(name)] = e["descriptor"]
    return out


# Recipe lines deploy REWRITES between the authored file and the running text: the wallet it
# creates, and the decision model it injects for an `llm` action. Dropped on both sides before
# hashing, so equal digests mean "the running recipe is this file" and nothing else differs.
RECIPE_HASH_DROP_KEYS = ("wallet", "model", "decision_model")
_RECIPE_DROP_LINE = re.compile(r"^\s*(%s)\s*:" % "|".join(RECIPE_HASH_DROP_KEYS))


def recipe_hash(text):
    """sha256 of a recipe's NORMALIZED text: blank and comment-only lines out, trailing whitespace
    off, `RECIPE_HASH_DROP_KEYS` lines out. The runtime publishes the same digest as the descriptor's
    `recipeHash` (when its build carries it); `config_drift` compares the two."""
    lines = []
    for ln in str(text or "").splitlines():
        s = ln.rstrip()
        if not s.strip() or s.lstrip().startswith("#") or _RECIPE_DROP_LINE.match(s):
            continue
        lines.append(s)
    return hashlib.sha256(("\n".join(lines) + "\n").encode("utf-8")).hexdigest()


def _collapse(s):
    return re.sub(r"\s+", " ", str(s or "")).strip()


def config_drift(descriptor, runtime_text, runtime_doc):
    """What differs between the RUNNING recipe (the descriptor) and the package ON DISK, as
    `[(field, running, on_disk)]`. `[]` = nothing this read can see differs; None = cannot compare
    (no descriptor, unparseable file). Compares only what the descriptor renders: the recipe hash
    when the runtime publishes one, the NAMED `dsl_preset`, and the collapsed `description` — an
    edited inline ladder with an unchanged name is invisible here until the hash ships, and this
    says "no drift seen", never "current"."""
    if not isinstance(descriptor, dict) or not isinstance(runtime_doc, dict):
        return None
    diffs = []
    rh = descriptor.get("recipeHash")
    if isinstance(rh, str) and rh:
        local = recipe_hash(runtime_text)
        if local != rh:
            diffs.append(("recipe", rh[:12], local[:12]))
    ex = runtime_doc.get("exit")
    local_preset = ex.get("dsl_preset") if isinstance(ex, dict) else None
    running_preset = descriptor.get("dslPreset")
    if isinstance(local_preset, str) and isinstance(running_preset, str) \
            and local_preset != running_preset:
        diffs.append(("dsl_preset", running_preset, local_preset))
    ld, rd = _collapse(runtime_doc.get("description")), _collapse(descriptor.get("description"))
    if ld and rd and ld != rd:
        short = lambda s: s if len(s) <= 48 else s[:48] + "…"  # noqa: E731
        diffs.append(("description", short(rd), short(ld)))
    return diffs


# ---- strategy lookups (MCP strategy_list) ----

class ReadFailed(Exception):
    """A surface a caller needs came back unusable — a transport failure, or a payload whose shape
    carries no answer. Raised by CALLERS of the fail-closed `*_or_none` readers
    (`list_strategies_or_none`, `list_runtimes_or_none`, `cli_json`) once they have turned that
    sentinel into a refusal: a caller that catches this must render NO verdict. `rc` is the failed
    call's own rc when it is known, so a caller can tell a SIGKILL without reading the message."""

    def __init__(self, message, rc=None):
        super().__init__(message)
        self.rc = rc


def list_strategies(mcp, timeout=15, statuses=None):
    """strategy_list, degrading to `[]` on a transport error or an unrecognised payload. Pass
    `statuses` to filter server-side (much smaller payload than fetching a long closed/failed
    history — strategy_list with no filter can return many dozens of records).

    A CHECK must not use this: "no strategies" and "I could not read the strategies" come back as
    the same empty list. `list_strategies_or_none` is that caller's reader."""
    args = {"status": statuses} if statuses else {}
    try:
        res = mcp.mcp_call("strategy_list", timeout=timeout, **args)
    except Exception:  # noqa: BLE001 — degrade to empty on transport error
        return []
    return find_list(res, "strategies")


def strategy_obj(x):
    """Unwrap the strategy dict from a response or list entry. strategy_create_custom_strategy nests
    it at data.strategy; strategy_list entries may be flat or wrapped. Tries data.strategy → strategy
    → data → x, returning the first dict that carries an id/status field."""
    if not isinstance(x, dict):
        return {}
    for path in (("data", "strategy"), ("strategy",), ("data",)):
        cur = x
        for k in path:
            cur = cur.get(k) if isinstance(cur, dict) else None
        if isinstance(cur, dict) and (dig(cur, "strategyId", "id", "strategy_id")
                                      or dig(cur, "status", "state")):
            return cur
    return x  # already the strategy object (flat)


def strategy_id_of(s):
    return dig(strategy_obj(s), "strategyId", "id", "strategy_id")


def strategy_status(s):
    return dig(strategy_obj(s), "status", "state")


def strategy_wallet(s):
    return dig(strategy_obj(s), "strategyWalletAddress", "walletAddress", "wallet", "address")


def strategy_name(s):
    """The strategyName a strategy was created under (create sets it to <id> or <id>-<instance>).
    Lets a lost-state redeploy match a backend strategy back to its package instance.

    `_first_written`, not `dig`: the MCP now SELECTS `strategyName`, so the key is PRESENT on every
    row and the column is NULLABLE (null on 21 of 23 rows in a live sample). `dig` answers with the
    first key that exists — null included — so a present-null would answer for the whole chain and
    switch off the `tradingStrategyName` fallback that is the only name most rows carry today. That
    is the exact shape of an upstream fix turning a working reader OFF.

    Fixed HERE and not in `dig` because `dig`'s present-but-falsy answer is load-bearing for other
    callers — `find_list_or_none` (`[]` is an answer, not an unreadable shape), `runtime_running`
    (`running: False` must not fall through to a health string) and `strategy_funded` (`totalFunded:
    0` is what LANDED) all flip the wrong way if it skips falsy. This reader has exactly ONE
    production consumer (`deploy.py`'s `verify_instance`), so the narrow fix is also the small one."""
    return _first_written(strategy_obj(s), "strategyName", "tradingStrategyName", "name")


def strategy_label(s):
    """The name the user knows a simulation by, as Your strategies shows it: "hawk aggressive" from its
    `identity` (group name, variation label), or None when it carries neither."""
    ident = dig(strategy_obj(s), "identity")
    group = dig(dig(ident, "group"), "name")
    label = dig(dig(ident, "variant"), "label")
    return " ".join(p.strip() for p in (group, label) if isinstance(p, str) and p.strip()) or None


def strategy_name_and_source(s):
    """What to CALL a strategy, and WHICH FIELD said so — `(name, name_source)`.

    Same fallback chain as `strategy_name` (`strategyName` → `tradingStrategyName` → `name`), and the
    exact `(name, name_source)` shape `senpi-portfolio/scripts/portfolio.py`'s
    `_strategy_name_and_source` returns — quoted, not reinvented. `strategyName` is the strategy's
    own name; `tradingStrategyName`/`name` are the package id standing in for an unnamed strategy
    (nullable by mechanism — `strategy_create_custom_strategy` makes it optional). `name_source`
    records which of those answered, so a caller can tell "this strategy is named cub" from "this
    strategy is unnamed and cub is its package" — a distinction `status.py`'s runtime-name column
    collapsed by printing a different field (`runtime`, not `strategyName`) in what a reader takes
    for the name column.

    The chain and the ANSWER are held identical to `portfolio._strategy_name_and_source` by
    `senpi-portfolio/tests/test_name_reader_parity.py::test_ops_chain_answers_match_portfolio_where_the_readers_cannot_disagree`
    — but this reader is built on `_first_written` below (`dig()`-dispatched: case-insensitive, no
    `.strip()`, no container/bool exclusion), NOT on portfolio's vendored one (exact-cased, strips,
    excludes dict/list/bool). The two are held to the same chain, not the same implementation, so a
    handful of shapes legitimately diverge — a case-only key variant, a whitespace-only string, a
    dict/bool/bare-scalar value in a name field — and each one is pinned to both readers' real
    answers by that same test file's `test_ops_chain_diverges_only_where_pinned_as_intended`, not
    left as an untested gap."""
    o = strategy_obj(s)
    for key in ("strategyName", "tradingStrategyName", "name"):
        got = _first_written(o, key)
        if got:
            return got, key
    return "strategy", None


def strategy_name_match(a, b):
    """Do these two strategy names name the same strategy? Case- and whitespace-insensitive; an
    empty/absent name on EITHER side is never a match.

    Case-folded because the backend case-normalizes what it stores (observed in production create
    calls: `"WARPATH"` in, `"warpath"` back) while `deploy.py`'s `_sanitize_strategy_name`
    deliberately preserves `[A-Za-z0-9_-]` capitals — so a mixed-case package id derives a name a
    case-SENSITIVE compare could never match, and the check reads its own live funded wallets as
    "nothing is funded here" and steers at a deploy that funds a second one beside each.

    Two absences are not an identity: an unnamed strategy matched on `"" == ""` binds to the first
    instance that asks. ONE producer, because the runtime's deploy verb asks this same question of
    this same field (`src/deploy/orchestrator.ts`, the `byName` filter) — the two consumers
    answering differently is how a wallet gets funded twice."""
    a, b = str(a or "").strip().lower(), str(b or "").strip().lower()
    return bool(a) and a == b


def strategy_skill_match(a, b):
    """Do these two attribution stamps name the same PACKAGE? Same normalisation as
    `strategy_name_match` — `.strip().lower()` on both sides — and an empty/absent stamp on either
    side is never a match.

    Case-folded for the same reason and against the same consumer: the runtime's deploy verb reads
    this field as `(s.skillName ?? "").trim().toLowerCase()` (`src/deploy/orchestrator.ts`, both the
    name route's stamp partition and `gateOrCreate`'s), while the verb STAMPS `pkg.id` verbatim and
    nothing forces a package id lowercase. An exact compare here therefore diverges from the layer
    that wrote the stamp: for a package id with a capital in it the runtime's own gates match and
    `close.py <id>` matches NOTHING, printing "no OPEN strategies to close." over a live, funded,
    trading wallet — a false all-clear on the one command a user runs to get their money back.

    Two absences are not an identity, for a sharper reason than names: an unattributed strategy that
    matched an empty filter would be handed to a teardown that was asked about one package."""
    a, b = str(a or "").strip().lower(), str(b or "").strip().lower()
    return bool(a) and a == b


def _strategy_metadata(o):
    """`strategyMetadata` as a dict, or None when the record carries none this reader can navigate.

    A JSON-encoded STRING is parsed rather than skipped. The MCP declares the field
    `Record<string, unknown> | null` but only passes the backend's GraphQL scalar straight through
    (`strategy_list` spreads it verbatim), so the shape is the backend's promise, not the MCP's —
    and read as "no metadata", a serializer drift would make a genuinely FOREIGN-attributed wallet
    read as unattributed, which is exactly the adoption `strategy_skill_declared` exists to stop."""
    meta = dig(o, "strategyMetadata", "metadata")
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except ValueError:
            return None
    return meta if isinstance(meta, dict) else None


def _first_written(o, *keys):
    """The first key of `o` carrying a value someone actually WROTE — a present-but-empty field
    (`skillName: ""`) is silence, not a value.

    `dig` stops at the first key that EXISTS, so it hands back `''` verbatim; a caller comparing
    that against a package id ("is this someone else's wallet?") then reads effectively-silent
    attribution as a foreign owner and drops the user's own live wallet out of the match."""
    for k in keys:
        v = dig(o, k)
        if v:
            return v
    return None


def _declared_skill(o):
    """The WRITTEN attribution on a strategy object: `strategyMetadata.skillName`, else a top-level
    one. None when every leg is absent or empty — silence, at every leg, is never an owner."""
    meta = _strategy_metadata(o)
    if meta:
        sk = _first_written(meta, "skillName", "skill_name")
        if sk:
            return sk
    return _first_written(o, "skillName", "skill_name", "skill")


def strategy_skill(s):
    """The package id a strategy was created under. Lives in strategyMetadata.skillName (set by
    strategy_create_custom_strategy's skillName arg); falls back to tradingStrategyName."""
    o = strategy_obj(s)
    return _declared_skill(o) or _first_written(o, "tradingStrategyName", "name")


def strategy_skill_declared(s):
    """The package id a strategy was actually ATTRIBUTED to, or **None** when the record carries no
    attribution at all — the same fields as `strategy_skill` minus its tradingStrategyName fallback.

    Two different questions, so two readers. `strategy_skill` answers "which package do we file this
    under" and guesses from the name when nobody said; that guess is unusable for deciding whether a
    wallet belongs to SOMEONE ELSE, because an unattributed wallet named `spider-swing` and a wallet
    a package called `spider-swing` really created read identically through it. Only an attribution
    that was WRITTEN can rule a candidate out — silence must never be read as a foreign owner, and
    an EMPTY stamp is silence by the same rule: `''` is not a package id, so returning it verbatim
    would make every caller comparing against a package id read a blank field as a DIFFERENT owner.
    (No sanctioned path writes one — the MCP's create schema is `z.string().trim().min(1)` — so this
    is the invariant held at the reader, not a field sighting.)"""
    return _declared_skill(strategy_obj(s))


# strategies in these states are done — never close them again, and they must NOT block a new deploy.
DEAD_STATUSES = ("CLOSED", "FAILED", "INACTIVE", "TERMINATED", "CLOSING_DONE")

# Live (non-terminal) statuses — pass to `strategy_list` to filter SERVER-side (much smaller payload
# than a long closed/failed history). One list, shared by every caller: three copies of it drifted
# apart is three different answers to "what is still live".
LIVE_STATUSES = ["ACTIVE", "PAUSED", "CREATE_WALLET", "FUND_WALLET", "INITIALIZE_POSITIONS",
                 "SUBSCRIBE_TRADER", "CLOSING_POSITIONS"]


def strategy_funded(s):
    """The backend's own funded figure for a strategy, rendered for display (`$300`), or **None**
    when the record carries none. ONE producer: `status.py` and `deploy.py verify` must print the
    same number for the same wallet — and it is always what the backend says LANDED (`totalFunded`,
    else `netFunded`), never a requested amount.

    `initialBudget` used to close the chain, and it is the REQUESTED figure: a $500 request that
    partially funded $60 printed as "funded $500". Same rule as the deploy verb's
    `[W_BUDGET_FUNDED_UNREADABLE]` — an unread amount is reported as unknown and the reader is sent
    to a surface that can prove it, never rendered as a number nobody read."""
    v = dig(strategy_obj(s), "totalFunded", "netFunded")
    return f"${float(v):g}" if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def strategy_trader(s):
    """The trader a COPY strategy follows (None for custom/manual). Distinguishes copy-trading
    (managed by the copy engine, no runtime) from autonomous custom strategies."""
    return dig(strategy_obj(s), "traderAddress", "trader")


def strategy_type(s):
    return dig(strategy_obj(s), "strategyType", "type")


def strategy_open(s):
    return str(strategy_status(s) or "").upper() not in DEAD_STATUSES


def strategy_active(s):
    """True only for `ACTIVE` — the one status that means this wallet is TRADING.

    Everything else `strategy_open` admits is a transition: `CREATE_WALLET`/`FUND_WALLET`/
    `INITIALIZE_POSITIONS`/`SUBSCRIBE_TRADER` is a deploy still in flight, `PAUSED`/
    `CLOSING_POSITIONS` is a wallet being wound down (`close.py`'s own doctrine path leaves exactly
    that window open, runtime already removed). Open and active are different questions: reading
    open as active is how a teardown-in-progress gets a "start trading this funded wallet" steer."""
    return str(strategy_status(s) or "").upper() == "ACTIVE"


# hypaper's simulation wallet format today (`0x`, 16 zeros, 13-digit ms timestamp, 11 hex). The
# timestamp is a real ms epoch, so it never starts with 0: that keeps the zero address, the runtime's
# stand-in wallet, live. Held equal to every copy in this repo by `tests/test_simulation_address_parity.py`.
SIMULATION_ADDRESS_RE = re.compile(r"^0x0{16}[1-9]\d{12}[0-9a-f]{11}$")
SIMULATION_RUNTIME_SUFFIX = "-simulation"


def is_simulation_address(address):
    return bool(SIMULATION_ADDRESS_RE.match(str(address or "").strip().lower()))


def looks_simulation(value):
    """A strategy id or wallet that names a simulation. Used only to point at `--simulation` in a refusal."""
    v = str(value or "").strip().lower()
    return v.startswith("simulation") or is_simulation_address(v)


def runtime_id_for(pkg_id, instance, simulation):
    """The runtime id the deploy verb installs: `<id>-<instance>`, plus `-simulation` for a simulation (the
    runtime's `runtimeIdFor`). Never cut: the runtime refuses a simulation `<id>-<instance>` that leaves no
    room for the suffix in 40 characters."""
    base = f"{pkg_id}-{instance}"
    return base + SIMULATION_RUNTIME_SUFFIX if simulation else base


def instance_runtime(runtimes, pkg_id, instance, simulation):
    """The runtime an instance runs as in one world. A simulation made while simulations were called
    paper runs as `<id>-<instance>-paper`; it answers only when no `-simulation` runtime exists, and
    only with a simulation wallet, since an instance named `<instance>-paper` runs live by that id."""
    rid = runtime_id_for(pkg_id, instance, simulation)
    rt = next((r for r in runtimes if runtime_name(r) == rid), None)
    if rt is None and simulation:
        rt = next((r for r in runtimes if runtime_name(r) == f"{pkg_id}-{instance}-paper"
                   and runtime_world_is(r, True)), None)
    return rt


def runtime_world_is(rt, simulation):
    """Whether a runtime belongs to the world being read, by its wallet."""
    return is_simulation_address(runtime_wallet(rt)) == bool(simulation)


def strategy_is_simulation(s):
    return (isinstance(s, dict) and s.get("simulation") is True) or strategy_obj(s).get("simulation") is True


def _simulation_routing(res):
    data = res.get("data") if isinstance(res, dict) and isinstance(res.get("data"), dict) else res
    return isinstance(data, dict) and data.get("simulation_routing") is True


def simulation_refusal(what, why):
    """The refusal for a `--simulation` command whose simulation list could not be read."""
    return (f"error: could not read your simulations, so NOTHING was done and nothing about {what} is "
            f"known here.\n"
            f"  Cause: {why[0] if why else 'no cause reported'}\n"
            f"  Simulations may not be available on this Senpi MCP yet. Do not re-run without --simulation: "
            f"that acts on live strategies with real money.")


class NoSimulationRouter(str):
    """A `why` entry for an unread simulation list that is a CLEAN answer, "this server holds no
    simulations": an MCP with no simulation router (a reply without the marker). Every other cause leaves
    the outcome unknown: a timeout, a transport error, a payload with no list, SIMULATION_UNAVAILABLE, and
    SIMULATION_DISABLED, which switches routing off but leaves every simulation made while it was on in
    simulation-service. Callers test the type."""


def list_strategies_or_none(mcp, timeout=15, statuses=None, why=None, simulation=False):
    """`strategy_list` for callers that must fail CLOSED: returns **None** when the read did not
    produce an answer — so a money path can tell 'no strategies' (→ `[]`, an answer) from 'couldn't
    read the list' (→ None) and REFUSE rather than fund a second wallet next to an unread live one.
    Mirrors `list_runtimes_or_none`.

    **Two ways a read produces no answer, and both return None:**

    * the call FAILED — a transport/tool error;
    * the call ANSWERED, but with a payload carrying no recognisable strategies list — a renamed
      wrapper key, an error envelope, any response-shape drift.

    The second is the one that hid, which is why this routes through `find_list_or_none` and not
    `find_list`: `find_list` navigating nothing returns `[]`, which looks exactly like a backend
    with nothing live, so a shape drift renders as "no live strategy — nothing is funded here" and
    steers at the money path over wallets that may be perfectly live. A genuinely empty list is
    still `[]` — that IS an answer, and the only one of the three this function reports as one.

    The **verdict** is the same for both, deliberately — render NOTHING, say the surface was
    unreadable — so there is one sentinel and no caller can treat either mode as benign. The
    **cause** is still worth printing, so pass `why`: a list the reason is appended to, for callers
    that render a "could not check" line an operator has to act on ("no SENPI_AUTH_TOKEN" and "the
    payload carried no list" send them to different places). Callers that only branch omit it.

    One world per call. `simulation=True` sends `simulation: true` and reads simulations only: a reply without
    `simulation_routing: true` came from an MCP with no simulation router, which drops the flag and answers with
    LIVE rows, so it is no answer (None). `simulation=False` is today's call, unchanged, and a reply that
    carries the marker is no answer either. Either way only rows of the asked world are returned."""
    args = {"status": statuses} if statuses else {}
    if simulation:
        args["simulation"] = True
    try:
        res = mcp.mcp_call("strategy_list", timeout=timeout, **args)
    except Exception as e:  # noqa: BLE001 — the WHOLE point: surface the failure instead of swallowing to []
        if why is not None:
            why.append(f"the MCP `strategy_list` call failed ({e})")
        return None
    found = find_list_or_none(res, "strategies")
    if found is None:
        if why is not None:
            why.append("MCP `strategy_list` answered, but with no recognisable strategies list in it "
                       "(an empty list would have read as an answer; this payload carries none)")
        return None
    if _simulation_routing(res) != bool(simulation):
        if why is not None:
            why.append(NoSimulationRouter("`strategy_list {simulation: true}` was answered without `simulation_routing: "
                                     "true`: this MCP has no simulation router, so its rows are live "
                                     "strategies, not simulations")
                       if simulation else
                       "`strategy_list` for live strategies was answered with `simulation_routing: true`, "
                       "a simulation reply")
        return None
    return [s for s in found if strategy_is_simulation(s) == bool(simulation)]


def _match_strategy(s, skill_name, strategy_id, wallet):
    if strategy_id is not None and strategy_id_of(s) != strategy_id:
        return False
    # The stamp compare goes through `strategy_skill_match`, not `!=`: the runtime case-folds this
    # field (it stamps `pkg.id` verbatim and reads it back lowercased) and an exact compare here
    # made `close.py <MixedCaseId>` match nothing and report "no OPEN strategies to close." over a
    # live funded wallet. One producer for the comparison, so the two layers cannot disagree.
    if skill_name is not None and not strategy_skill_match(strategy_skill(s), skill_name):
        return False
    if wallet is not None and str(strategy_wallet(s) or "").lower() != str(wallet).lower():
        return False
    return True


def strategies_for(mcp, skill_name=None, strategy_id=None, wallet=None, timeout=15, statuses=None):
    """Return strategies matching any provided filter (skill_name / strategyId / wallet). Pass `statuses`
    to filter server-side (faster; e.g. close only needs live ones). Leave None when you must also see
    CLOSED/FAILED (e.g. create's reconcile checks a recorded id's terminal state). Fail-OPEN ([] on read
    error) — fine for reads that only ADD work; use `strategies_for_or_none` on a money path."""
    return [s for s in list_strategies(mcp, timeout, statuses=statuses)
            if _match_strategy(s, skill_name, strategy_id, wallet)]


def strategies_for_or_none(mcp, skill_name=None, strategy_id=None, wallet=None, timeout=15,
                           statuses=None, why=None, simulation=False):
    """Fail-CLOSED `strategies_for`: returns None when the `strategy_list` read produced no answer —
    either it failed or its payload carried no list — so a money path can refuse rather than mistake
    'unreadable' for 'none' (the double-fund / un-consented-flatten trap). `why` carries the cause
    out for callers that render it; see `list_strategies_or_none`. `simulation` picks the world."""
    rows = list_strategies_or_none(mcp, timeout, statuses=statuses, why=why, simulation=simulation)
    if rows is None:
        return None
    return [s for s in rows if _match_strategy(s, skill_name, strategy_id, wallet)]
