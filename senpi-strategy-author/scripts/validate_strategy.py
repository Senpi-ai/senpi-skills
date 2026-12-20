#!/usr/bin/env python3
"""Validate a Senpi strategy PACKAGE (scanner.py + runtime.yaml(s) + strategy.yaml).

Usage:  python3 validate_strategy.py <package-dir> [<package-dir> ...]

Asserts the manifest ↔ runtime ↔ package consistency the deterministic install
relies on. Exit 0 = all packages valid; exit 1 = at least one error.

Two channels. `validate()` returns ERRORS (the exit code); `warnings()` returns ADVISORY findings —
things a green package will still make the user feel in their first week (a stop inside intraday
noise, multi-slot sizing that the second open cannot fund, a daily entry cap at or below the slot count, a daily entry cap at or below the slot count). Warnings never change the exit code; the author relays them.
"""
# Copyright 2026 Senpi (https://senpi.ai) — Apache-2.0
import ast
import re
import sys
from pathlib import Path

try:
    import yaml  # prefer PyYAML when present
except ImportError:
    # Agent hosts may lack PyYAML AND pip (externally-managed Python) — never make the author
    # pip-install just to validate. Same vendored stdlib-only fallback _pkg.py (strategy-ops) uses.
    import _yaml as yaml


_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
# The keys a SLOT SIZE is written under, and the only two places one is read: `strategy.margin_pct`
# (the single margin the runtime itself interprets) and the `marginPct` / `marginPctBase` a scanner
# passes through to its emitted signal. Deliberately NOT a `*marginPct*` walk of the whole document:
# a scanner's clamp bounds (`minMarginPct`) and its private tier tunables are in whatever units that
# scanner defines and are converted before emit, so a pattern refuses CORRECT packages — it made
# caribou, dire and hydra undeployable. Same scoping the runtime settled on independently
# (`findMarginPctFraction`, senpi-trading-runtime src/validate/recipe-checks.ts).
_SIZING_KEYS = {"marginpct", "margin_pct", "marginpctbase", "margin_pct_base"}
_SIZING_PARENTS = {"strategy", "inputs"}


def margin_fraction_offenders(doc, path="", parent=None):
    """Slot-size keys whose value is a fraction (0,1) where a PERCENT (0,100] is required
    (`marginPct: 0.10` meant 10 — 100× too small, so every order lands under the min notional).
    Exactly 1 passes: it is a legal 1%, and "fixing" it to 100 sizes the slot at all of withdrawable
    (the runtime's `findMarginPctFraction` lets 1 through for the same reason).
    Scoped to `_SIZING_KEYS` under `_SIZING_PARENTS`; an emitted per-signal value is checked at the
    live stage instead, where the real number is visible rather than inferred. Kept identical to
    senpi-strategy-ops `_pkg.margin_fraction_offenders`. Returns [(dotted_key, value), ...]."""
    out = []
    if isinstance(doc, dict):
        for k, v in doc.items():
            kp = f"{path}.{k}" if path else str(k)
            if parent in _SIZING_PARENTS and str(k).lower() in _SIZING_KEYS \
                    and isinstance(v, (int, float)) and not isinstance(v, bool) and 0 < v < 1:
                out.append((kp, v))
            else:
                out.extend(margin_fraction_offenders(v, kp, str(k).lower()))
    elif isinstance(doc, list):
        for i, v in enumerate(doc):
            out.extend(margin_fraction_offenders(v, f"{path}[{i}]", parent))
    return out


_WATCH_ONLY_FIX = "for watch-only (no new entries, DSL keeps managing open positions) set `decision_mode: none` on each OPEN_POSITION action"


def inert_entry_stop_offenders(doc):
    """runtime.yaml keys that look like a way to stop new entries but stop nothing, each as a ready error message.
    The runtime never reads `enabled` on an action (the action schema passes unknown keys through) or
    `strategy.enabled`, and it turns `strategy.slots: 0` into 1, so each of these deploys clean and keeps
    trading. A negative `slots` is not turned into 1, so it gets its own message: an invalid count.
    Kept identical to senpi-strategy-ops `_pkg.inert_entry_stop_offenders`, so author-green == deploy-green."""
    out = []
    if not isinstance(doc, dict):
        return out
    actions = doc.get("actions")
    for a in actions if isinstance(actions, list) else []:
        if isinstance(a, dict) and "enabled" in a:
            out.append(f"action {a.get('name')!r} has `enabled`, which the runtime does not read on an "
                       f"action, so this action would keep trading. Remove it; {_WATCH_ONLY_FIX}")
    strat = doc.get("strategy")
    if isinstance(strat, dict):
        if strat.get("enabled") is False:
            out.append(f"`strategy.enabled: false` is not read by the runtime and stops no entries. "
                       f"Set it to `true`; {_WATCH_ONLY_FIX}")
        slots = strat.get("slots")
        if isinstance(slots, (int, float)) and not isinstance(slots, bool):
            if slots == 0:
                out.append(f"`strategy.slots: {slots}` stops no entries (the runtime turns 0 into 1). "
                           f"Set it to 1 or more; {_WATCH_ONLY_FIX}")
            elif slots < 0:
                out.append(f"`strategy.slots: {slots}` is not a valid slot count. "
                           f"Set it to 1 or more; {_WATCH_ONLY_FIX}")
    return out


def _truthy_preset(value):
    """The runtime's `isTruthyPreset` (`src/deploy/package.ts`): `true`, a nonzero number, a string that
    is not blank, or a non-empty map or list. Anything else is no preset."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (dict, list)):
        return bool(value)
    return False


def has_dsl_exit_block(doc):
    """True iff the PARSED runtime.yaml ships a DSL exit: an `exit:` map with a truthy `dsl_preset` or an
    `engine` that case-folds to `dsl`. The runtime's `hasDslExitBlock` reads the same two shapes, and
    senpi-strategy-ops `_pkg.Instance.has_dsl` mirrors it, so author-green == deploy-green. A text search
    cannot answer this: `exit:` with an empty body, a non-dsl engine, a top-level `dsl_preset:`, or a
    `dsl_preset:` nested under some other block all match one and all deploy with no DSL exit."""
    ex = doc.get("exit") if isinstance(doc, dict) else None
    if not isinstance(ex, dict):
        return False
    engine = ex.get("engine")
    return _truthy_preset(ex.get("dsl_preset")) or (isinstance(engine, str) and engine.lower() == "dsl")


# Candles (market_get_asset_data) are keyed o/h/l/c/v; the long forms (open/high/low/close) don't exist,
# so `candle.get("close")` is always None → the scan silently emits nothing. A file that reads a long key
# with NO short-form counterpart anywhere is the bug (0 fleet false positives). volume/v is EXCLUDED —
# scanners legitimately read a `volume` field from market rows.
_OHLCV_LONG = {"open": "o", "high": "h", "low": "l", "close": "c"}
_CANDLE_ACCESS = {k: re.compile(r"""(?:\.get\(|\[)\s*['"]%s['"]""" % k)
                  for k in list(_OHLCV_LONG) + list(_OHLCV_LONG.values())}


def candle_key_bug(text):
    """Long-form OHLCV keys accessed on a dict with NO short-form counterpart in the file — the silent
    candle-key bug (`candle.get("close")` where Senpi candles are keyed `c`). Returns [(long, short), ...]."""
    return [(lng, sht) for lng, sht in _OHLCV_LONG.items()
            if _CANDLE_ACCESS[lng].search(text) and not _CANDLE_ACCESS[sht].search(text)]


def _names(node):
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _taint(tree, is_seed, masked=frozenset()):
    """A predicate: does an expression derive from one `is_seed` accepts? Followed per function scope through
    assignments, for/with targets, comprehensions, a local function's return value, and a tainted argument
    into a local function's parameter. A module-level name is seen from every function."""
    funcs = {f.name: f for f in ast.walk(tree) if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))}
    scope_of = {}

    def index(node, scope):
        for c in ast.iter_child_nodes(node):
            scope_of[c] = scope
            index(c, c if isinstance(c, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)) else scope)
    index(tree, None)
    names, tfuncs = set(), set()

    def hot(e):
        return e is not None and any(
            id(n) not in masked and (is_seed(n)
            or (isinstance(n, ast.Name) and ((scope_of.get(n), n.id) in names or (None, n.id) in names))
            or (isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in tfuncs))
            for n in ast.walk(e))

    def mark(target, scope):
        new = {(scope, i) for i in _names(target)} - names
        names.update(new)
        return bool(new)

    grew = True
    while grew:
        grew = False
        for n in ast.walk(tree):
            sc = scope_of.get(n)
            if isinstance(n, ast.Assign) and hot(n.value):
                for t in n.targets:
                    grew |= mark(t, sc)
            elif isinstance(n, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr)) and hot(n.value):
                grew |= mark(n.target, sc)
            elif isinstance(n, (ast.For, ast.AsyncFor, ast.comprehension)) and hot(n.iter):
                grew |= mark(n.target, sc)
            elif isinstance(n, ast.withitem) and n.optional_vars is not None and hot(n.context_expr):
                grew |= mark(n.optional_vars, sc)
            elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name not in tfuncs:
                if any(isinstance(r, ast.Return) and hot(r.value) for r in ast.walk(n)):
                    tfuncs.add(n.name)
                    grew = True
            elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in funcs:
                callee = funcs[n.func.id]
                plist = callee.args.posonlyargs + callee.args.args
                for i, arg in enumerate(n.args):
                    if i < len(plist) and hot(arg):
                        grew |= mark(ast.Name(id=plist[i].arg), callee)
                for k in n.keywords:
                    if k.arg and hot(k.value):
                        grew |= mark(ast.Name(id=k.arg), callee)
    return hot


def _key_reads(tree, keys):
    """(key, node) for every `X.get("key", ...)` / `X["key"]` in the tree with key in `keys`."""
    for n in ast.walk(tree):
        if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "get" and n.args
                and isinstance(n.args[0], ast.Constant) and n.args[0].value in keys):
            yield n.args[0].value, n.func.value
        elif isinstance(n, ast.Subscript) and isinstance(n.slice, ast.Constant) and n.slice.value in keys:
            yield n.slice.value, n.value


# `strategy_get_clearinghouse_state` replies `{main|xyz: {assetPositions: [{position: {coin, szi, entryPx,
# marginUsed, ...}}], marginSummary, withdrawable}}`. There is no `positions` key and no entry time: a read of
# either is always empty, so the scanner sees no position, every tick, with no error. Shipped 12/2026 on three
# authored packages (position guards blind; an age cut that never ran).
_ENTRY_TIME_KEYS = {"entryTime", "entryTimestamp", "openTimestamp", "openTime"}


def _is_clearinghouse_call(n):
    """The call in either published form: call_tool("strategy_get_clearinghouse_state", {...}) or with the
    tool name as a keyword (call_tool(name=..., args=...))."""
    return isinstance(n, ast.Call) and any(
        isinstance(a, ast.Constant) and a.value == "strategy_get_clearinghouse_state"
        for a in list(n.args) + [k.value for k in n.keywords if k.arg in ("name", "tool", "tool_name")])


def clearinghouse_shape_bugs(text):
    """Keys the clearinghouse reply never has, read on a value derived from that reply (the call's result,
    followed per scope through assignments, loops and local helpers). A read on another tool's reply, or on a
    dict the scanner built itself with that key (`book = {"positions": ...}`), is left alone."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    if not any(_is_clearinghouse_call(n) for n in ast.walk(tree)):
        return []
    keys = {"positions"} | _ENTRY_TIME_KEYS
    built = {}   # name -> keys its own dict literal / dict(...) defines
    for n in ast.walk(tree):
        if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
            v = n.value
            if isinstance(v, ast.Dict):
                lits = {k.value for k in v.keys if isinstance(k, ast.Constant)}
            elif isinstance(v, ast.Call) and isinstance(v.func, ast.Name) and v.func.id == "dict":
                lits = {k.arg for k in v.keywords if k.arg}
            else:
                continue
            built.setdefault(n.targets[0].id, set()).update(lits)
    hot = _taint(tree, _is_clearinghouse_call)
    out = set()
    for k, base in _key_reads(tree, keys):
        own = (isinstance(base, ast.Name) and k in built.get(base.id, ())) or (
            isinstance(base, ast.Dict) and any(isinstance(x, ast.Constant) and x.value == k for x in base.keys))
        if not own and hot(base):
            out.add(k)
    return sorted(out, key=lambda k: (k != "positions", k))


# A sim runs the package from a read-only copy (runtime >= 3.0.360): a file written into the package folder
# fails with PermissionError(13) on every tick that writes. Memory belongs in `ctx.state`.
_NAME_PARTS = {"name", "stem", "suffix", "suffixes"}


def _file_name_only(tree):
    """ids of nodes whose value is only a file NAME (`.stem`, `.name`, `basename()`, `splitext()`): a path
    built from those is not in the package folder."""
    out = set()
    for n in ast.walk(tree):
        inner = []
        if isinstance(n, ast.Attribute) and n.attr in _NAME_PARTS:
            inner = [n.value]
        elif isinstance(n, ast.Call):
            f = n.func
            fname = f.attr if isinstance(f, ast.Attribute) else (f.id if isinstance(f, ast.Name) else "")
            if fname in ("basename", "splitext"):
                inner = list(n.args)
        for e in inner:
            out |= {id(x) for x in ast.walk(e)}
    return out


def _write_mode(node):
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and bool(set(node.value) & set("wax"))


def package_dir_writes(text):
    """Line numbers of writes whose destination is built from `__file__` — its folder (`dirname`, `.parent`)
    or the file path itself (`with_suffix`, `__file__ + ".json"`) — followed through assignments:
    `open(p, "w"|"a"|"x")`, `p.open("w")`, `p.write_text/write_bytes(...)`. A name taken from `__file__`
    (`.stem`, `.name`, `basename`) and placed in a temp dir or $SENPI_STATE_DIR is not flagged."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    hot = _taint(tree, lambda n: isinstance(n, ast.Name) and n.id == "__file__", _file_name_only(tree))
    out = []
    for c in ast.walk(tree):
        if not isinstance(c, ast.Call):
            continue
        f = c.func
        mode_kw = next((k.value for k in c.keywords if k.arg == "mode"), None)
        if isinstance(f, ast.Name) and f.id == "open" and c.args:
            if _write_mode(c.args[1] if len(c.args) > 1 else mode_kw) and hot(c.args[0]):
                out.append(c.lineno)
        elif isinstance(f, ast.Attribute) and hot(f.value):
            if f.attr in ("write_text", "write_bytes") or (
                    f.attr == "open" and _write_mode(c.args[0] if c.args else mode_kw)):
                out.append(c.lineno)
    return sorted(set(out))


# A strategy id literal reads ONE strategy, usually the live one the package was first written for. A sim (and
# every redeploy) runs under its own id and wallet, so the read finds nothing (or the wrong book). Key reads on
# `ctx.wallet`, or keep the value in `ctx.state`. Counts only a UUID that reaches a strategy-id argument — a
# dict key or keyword spelled strategy_id / strategyId — inline or through a name it was assigned to.
_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def strategy_id_literals(text):
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    is_sid = lambda k: isinstance(k, str) and "strategyid" in k.replace("_", "").lower()  # noqa: E731
    is_uuid = lambda v: isinstance(v, ast.Constant) and isinstance(v.value, str) and bool(_UUID.fullmatch(v.value))  # noqa: E731
    consts = {}
    for n in ast.walk(tree):
        if isinstance(n, (ast.Assign, ast.AnnAssign)) and is_uuid(n.value):
            for t in (n.targets if isinstance(n, ast.Assign) else [n.target]):
                if isinstance(t, ast.Name):
                    consts[t.id] = n.value.value
    value = lambda v: v.value if is_uuid(v) else (consts.get(v.id) if isinstance(v, ast.Name) else None)  # noqa: E731
    out = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Dict):
            out |= {value(v) for k, v in zip(n.keys, n.values) if isinstance(k, ast.Constant) and is_sid(k.value)}
        elif isinstance(n, ast.keyword) and is_sid(n.arg):
            out.add(value(n.value))
    return sorted(x for x in out if x)


_INPUT_READ = re.compile(r"""inputs(?:\.get\(|\[)\s*['"]([A-Za-z_][A-Za-z0-9_]*)['"]""")


def input_spelling_offenders(src, declared):
    """[(read, declared)] for an `inputs` key the code reads that a scanner running this file sets under
    another spelling (`require_trend_filter` vs `requireTrendFilter`): for that scanner the read always gets
    its default, so the setting (and any variant that changes it) does nothing. `declared` is one scanner's
    `inputs` keys, or a list of them (one per scanner that runs a shared helper): each is checked on its own."""
    sets = declared if isinstance(declared, list) else [declared]
    norm = lambda k: k.replace("_", "").lower()  # noqa: E731
    reads = sorted({m.group(1) for m in _INPUT_READ.finditer(src)})
    out = []
    for keys in sets:
        keys = {k for k in (keys or ()) if isinstance(k, str)}   # YAML allows `1: true`
        by_norm = {norm(k): k for k in keys}
        out += [(k, by_norm[norm(k)]) for k in reads if k not in keys and norm(k) in by_norm]
    return sorted(set(out))


def scanner_code(pkg: Path, by_recipe=None):
    """({file: [inputs keys of each scanner that runs it]}, [outside]) for the code external_scanners run, the
    path resolved as the runtime does (runtime.yaml dir / path / entrypoint). A scanner's entrypoint carries only
    the scanners whose entrypoint it is; a helper on the path carries every scanner on that path. Other
    scanners/ modules carry []. `outside` lists configured scanner paths that leave the package.
    When `by_recipe` is a dict it is filled with {resolved runtime.yaml: {resolved scanner folder: [files]}}:
    the files inside the package each configured scanner folder holds (tests/ excluded), its entrypoint
    included."""
    root = pkg.resolve()
    files, entry, outside = {}, {}, []

    def inside(f, label):
        try:
            r = f.resolve()
        except (OSError, RuntimeError):
            r = None
        if r is None or (r != root and root not in r.parents):
            outside.append(label)
            return None
        return r

    for rt, rt_doc in _runtime_docs(pkg):
        for sc in (rt_doc.get("scanners") or []):
            if not isinstance(sc, dict) or sc.get("type") != "external_scanner":
                continue
            name = sc.get("name", "?")
            d = inside(rt.parent / str(sc.get("path") or "scanners"), f"{name}: {sc.get('path')}")
            if d is None:
                continue
            ins = set(sc["inputs"]) if isinstance(sc.get("inputs"), dict) else set()
            ep = inside(d / str(sc.get("entrypoint") or "scan.py"), f"{name}: {sc.get('entrypoint')}")
            mine = by_recipe.setdefault(rt.resolve(), {}).setdefault(d, set()) if by_recipe is not None else set()
            if ep is not None:
                entry.setdefault(ep, []).append(ins)
                if ep.is_file():
                    mine.add(ep)
            for f in (sorted(d.rglob("*.py")) if d.is_dir() else []):
                r = inside(f, f"{name}: {f.relative_to(d)}")
                if r is not None:
                    files.setdefault(r, []).append(ins)
                    if "tests" not in r.relative_to(root).parts:
                        mine.add(r)
    out = {}
    for f, sets in files.items():
        if "tests" not in f.relative_to(root).parts:
            out[f] = entry.get(f, sets)
    for f, sets in entry.items():
        if f.is_file():
            out[f] = sets
    for f in pkg.rglob("*.py"):
        r = inside(f, f"{f.relative_to(pkg)}")
        if r is not None and "scanners" in r.relative_to(root).parts and "tests" not in r.relative_to(root).parts:
            out.setdefault(r, [])
    if by_recipe is not None:
        for folders in by_recipe.values():
            for d in folders:
                folders[d] = sorted(folders[d])
    return out, sorted(set(outside))


# A signal `data` field declared `type: number|string|...` in signal_data_schema is REJECTED by the
# runtime when its value is null — even with `required: false`. The whole candidate is dropped
# (`candidate_rejected`), silently, so the strategy funds and never trades. An optional field that
# does not apply to this signal must be OMITTED, not set to None. (ibis shipped 100% dead on this.)
_NONE_IN_DATA = re.compile(r'"(\w+)":\s*(?:th\[[^\]]+\]|None)\s*(?:,|\})')
_STRIPS_NONE = re.compile(r'if\s+v\s+is\s+not\s+None')


def undeclared_signal_data_offenders(scan_src, schema):
    """Keys in a signal's `data` that `signal_data_schema` does not declare.

    The scaffold refuses the whole candidate for an undeclared key, so the scanner logs a healthy
    EMIT and nothing reaches the venue. Declaring it is the fix, not removing it — penguin carries
    `leverage` in `data` and declares it. Only a literal `"data": {...}` is read: one built from a
    variable is left alone rather than guessed at, because a check that refuses a working strategy
    is worse than no check."""
    if not schema:
        return []
    try:
        tree = ast.parse(scan_src)
    except SyntaxError:
        return []
    out = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Dict):
            continue
        for key, value in zip(node.keys, node.values):
            if isinstance(key, ast.Constant) and key.value == "data" and isinstance(value, ast.Dict):
                out.update(k.value for k in value.keys
                           if isinstance(k, ast.Constant) and isinstance(k.value, str)
                           and k.value not in schema)
    return sorted(out)


def null_signal_field_offenders(scan_src, scoring_src, schema):
    """Fields emitted into a signal's `data` that can be None while declared as a typed schema
    field. Returns [(field, declared_type), ...]. Empty when the scanner strips Nones at emit."""
    if not schema or _STRIPS_NONE.search(scan_src):
        return []
    nullable = set(re.findall(r'"(\w+)":\s*None', scoring_src or ""))
    out = []
    for m in re.finditer(r'"(\w+)":\s*th\["(\w+)"\]', scan_src):
        camel, snake = m.group(1), m.group(2)
        ty = (schema.get(camel) or {}).get("type") if isinstance(schema.get(camel), dict) else None
        if snake in nullable and ty in ("number", "string", "boolean", "array"):
            out.append((camel, ty))
    return sorted(set(out))


# ── close-signal wiring ────────────────────────────────────────────────────────
# The runtime routes a signal only to the actions whose `scanners:` name its scanner; a signal from a
# scanner no action lists is dropped without a log line. And a close is not a direction: the open
# action refuses anything but LONG/SHORT (`invalid_direction`), so a "force-flat" `direction: CLOSE`
# is refused or, from an unlisted scanner, silently dropped. The working pattern is a dedicated
# close scanner emitting the position's asset + side, consumed by its own
# CLOSE_POSITION action. Both halves are decidable here, before a wallet exists.
_DIRECTION_LITERAL = re.compile(r"""["']direction["']\s*(?::|\]\s*=)\s*["']([A-Za-z_]+)["']""")   # dict literal, or s["direction"] = "…"
# Only the close-intent words: analysis dicts legitimately carry `direction: NEUTRAL` / `UP` and are
# never emitted as signals (eleven catalog scanners do this).
_CLOSE_WORDS = {"CLOSE", "FLAT", "EXIT", "CLOSE_ALL", "FORCE_FLAT", "FORCE_CLOSE"}


def unconsumed_scanners(rt_doc):
    """Names of external scanners no action lists in `scanners:` or `context[].scanner`."""
    consumed = set()
    for a in (rt_doc.get("actions") or []) if isinstance(rt_doc, dict) else []:
        if not isinstance(a, dict):
            continue
        consumed.update(str(s) for s in (a.get("scanners") or []) if s)
        consumed.update(str(c.get("scanner")) for c in (a.get("context") or [])
                        if isinstance(c, dict) and c.get("scanner"))
    return [str(sc.get("name") or "<unnamed>") for sc in ((rt_doc.get("scanners") or []) if isinstance(rt_doc, dict) else [])
            if isinstance(sc, dict) and sc.get("type") == "external_scanner"
            and str(sc.get("name")) not in consumed]


def direction_literal_offenders(src):
    """`"direction": "<X>"` literals in scanner source that name a close: CLOSE, FLAT, EXIT, …"""
    return sorted({m.group(1) for m in _DIRECTION_LITERAL.finditer(src) if m.group(1).upper() in _CLOSE_WORDS})


# ── add / reduce need their switch ─────────────────────────────────────────────
# A signal with `intent: "add"` or `intent: "reduce"` runs only when `risk.position_scaling.allow_add` /
# `allow_reduce` is true; a rule-mode OPEN_POSITION action answers it `add_not_enabled` / `reduce_not_enabled`
# otherwise. The block is read only under `risk:`; at the top level or under `risk.guard_rails` it loads and is
# ignored. The runtime reads `intent` and `reducePct` off the top-level candidate, never out of `data`. A string
# counts as an intent only where it reaches an intent value outside `data`: the value of an `"intent"` key, an
# `intent=` keyword, `x["intent"] = ...`, a name bound to one of those, or the argument a call passes to a
# parameter used as one. A name resolves as Python resolves it: in its own function, then the enclosing
# functions, then module level, where the modules of one scanner folder are judged together. A `reducePct` key,
# keyword or item outside `data` means a reduce. `data` covers a value written there, a name bound to it, and
# what a function called there returns. An intent value that is no constant (a call, `inputs[...]`) is
# reported apart, as a warning.
_SCALING_INTENTS = {"add", "reduce"}
_MODULE = "module"
_FLOW_COMPS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_FLOW_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda) + _FLOW_COMPS


def _intent_flow(*srcs):
    """(intents, opaque) for the scanner modules `srcs` taken together: the `add` / `reduce` intents they emit,
    and (index into `srcs`, line) of each intent value that resolves to no constant. Source that does not
    parse is skipped (the runtime's import check reports it)."""
    where, scope_of, nodes = {}, {}, []
    parent, binds, params, declared, funcs, calls = {}, {}, {}, {}, {}, {}

    def bind(scope, name, value=None):
        binds.setdefault(scope, {}).setdefault(name, [])
        if value is not None:
            binds[scope][name].append(value)

    def bind_target(scope, t):
        if isinstance(t, ast.Name):
            bind(scope, t.id)
        elif isinstance(t, (ast.Tuple, ast.List)):
            for x in t.elts:
                bind_target(scope, x)
        elif isinstance(t, ast.Starred):
            bind_target(scope, t.value)

    def visit(n, scope, i):
        where[id(n)] = i
        scope_of[id(n)] = scope
        nodes.append(n)
        if isinstance(n, (ast.Assign, ast.AnnAssign)) and n.value is not None:
            for t in (n.targets if isinstance(n, ast.Assign) else [n.target]):
                if isinstance(t, ast.Name):
                    bind(scope, t.id, n.value)
                else:
                    bind_target(scope, t)
        elif isinstance(n, ast.NamedExpr):
            s = scope
            while isinstance(s, _FLOW_COMPS):
                s = parent[id(s)]
            bind(s, n.target.id, n.value)
        elif isinstance(n, (ast.AugAssign, ast.For, ast.AsyncFor)):
            bind_target(scope, n.target)
        elif isinstance(n, ast.withitem) and n.optional_vars is not None:
            bind_target(scope, n.optional_vars)
        elif isinstance(n, ast.ExceptHandler) and n.name:
            bind(scope, n.name)
        elif isinstance(n, (ast.Global, ast.Nonlocal)):
            declared.setdefault(scope, {}).update({x: type(n) for x in n.names})
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bind(scope, n.name)
            for x in n.decorator_list:
                visit(x, scope, i)
        if isinstance(n, _FLOW_SCOPES):
            parent[id(n)] = scope
            a = getattr(n, "args", None)
            if a is not None:
                for d in a.defaults + [d for d in a.kw_defaults if d is not None]:
                    visit(d, scope, i)
                pos = a.posonlyargs + a.args
                skip = 1 if pos and pos[0].arg in ("self", "cls") else 0
                defaults = dict(zip([p.arg for p in pos][len(pos) - len(a.defaults):], a.defaults))
                defaults.update({p.arg: d for p, d in zip(a.kwonlyargs, a.kw_defaults) if d is not None})
                fname = getattr(n, "name", None)
                own = params.setdefault(id(n), {})
                for j, p in enumerate(pos):
                    own[p.arg] = (fname, j - skip, defaults.get(p.arg))
                for p in a.kwonlyargs:
                    own[p.arg] = (fname, None, defaults.get(p.arg))
                for p in (a.vararg, a.kwarg):
                    if p is not None:
                        own[p.arg] = (None, None, None)
            if hasattr(n, "name"):
                funcs.setdefault(n.name, []).append(n)
            if isinstance(n, _FLOW_COMPS):
                for k, g in enumerate(n.generators):
                    visit(g.iter, scope if k == 0 else n, i)
                    bind_target(n, g.target)
                    for x in [g.target] + g.ifs:
                        visit(x, n, i)
                for x in ([n.key, n.value] if isinstance(n, ast.DictComp) else [n.elt]):
                    visit(x, n, i)
                return
            body = n.body if isinstance(n.body, list) else [n.body]
            for x in body + ([n.returns] if getattr(n, "returns", None) else []):
                visit(x, n, i)
            return
        if isinstance(n, ast.ClassDef):
            for x in n.bases + n.keywords + n.body:
                visit(x, scope, i)
            return
        if isinstance(n, ast.Call):
            f = n.func
            calls.setdefault(f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else None,
                             []).append(n)
        for x in ast.iter_child_nodes(n):
            visit(x, scope, i)

    for i, src in enumerate(srcs):
        try:
            tree = ast.parse(src)
        except SyntaxError:
            continue
        for x in tree.body:
            visit(x, _MODULE, i)

    def key(scope):
        return scope if scope == _MODULE else id(scope)

    def resolve(name, scope):
        """The scope (a function node, or the module level) that binds `name` as read in `scope`, or None."""
        while scope != _MODULE:
            kind = declared.get(scope, {}).get(name)
            if kind is ast.Global:
                break
            if kind is None and (name in params.get(id(scope), {}) or name in binds.get(scope, {})):
                return scope
            scope = parent[id(scope)]
        return _MODULE if name in binds.get(_MODULE, {}) else None

    def sources(e):
        """The expressions a name or a module attribute takes: its assignments, and as a parameter its default
        and call arguments."""
        if isinstance(e, ast.Attribute):
            return list(binds.get(_MODULE, {}).get(e.attr, []))
        scope = resolve(e.id, scope_of[id(e)])
        if scope is None:
            return []
        out = list(binds.get(scope, {}).get(e.id, []))
        if scope != _MODULE and e.id in params.get(id(scope), {}):
            fn, j, default = params[id(scope)][e.id]
            out += [default] if default is not None else []
            for c in calls.get(fn, []) if fn else []:
                if j is not None and 0 <= j < len(c.args) and not isinstance(c.args[j], ast.Starred):
                    out.append(c.args[j])
                out += [kw.value for kw in c.keywords if kw.arg == e.id]
        return out

    def strings(k):
        """The strings a dict key or a subscript index can hold."""
        if isinstance(k, ast.Constant):
            return {k.value}
        if isinstance(k, (ast.Name, ast.Attribute)):
            return {v.value for v in sources(k) if isinstance(v, ast.Constant)}
        return set()

    def fields(field):
        """(container, value) for each value written to `field`: a dict key, a call keyword, an item assignment."""
        out = []
        for n in nodes:
            if isinstance(n, ast.Dict):
                out += [(n, v) for k, v in zip(n.keys, n.values) if k is not None and field in strings(k)]
            elif isinstance(n, ast.Call):
                out += [(n, kw.value) for kw in n.keywords if kw.arg == field]
            elif isinstance(n, ast.Assign):
                out += [(t.value, n.value) for t in n.targets
                        if isinstance(t, ast.Subscript) and field in strings(t.slice)]
        return out

    # `data`: every node of a value written there, the names bound to it, and what a function called there
    # returns.
    in_data, data_names, seen = set(), set(), set()
    todo = [v for _, v in fields("data")]
    while todo:
        e = todo.pop()
        if id(e) in seen:
            continue
        seen.add(id(e))
        if isinstance(e, ast.Name):
            scope = resolve(e.id, scope_of[id(e)])
            if scope is not None:
                data_names.add((key(scope), e.id))
                todo += sources(e)
            continue
        for x in ast.walk(e):
            in_data.add(id(x))
        if isinstance(e, ast.Call):
            f = e.func
            for fn in funcs.get(f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else None,
                                []):
                todo += [r.value for x in fn.body for r in ast.walk(x)
                         if isinstance(r, ast.Return) and r.value is not None and scope_of.get(id(r)) is fn]

    def outside_data(c):
        if isinstance(c, ast.Name):
            scope = resolve(c.id, scope_of[id(c)])
            return scope is None or (key(scope), c.id) not in data_names
        return id(c) not in in_data

    found, opaque, seen = set(), set(), set()
    todo = [v for c, v in fields("intent") if outside_data(c)]
    while todo:
        e = todo.pop()
        if id(e) in seen:
            continue
        seen.add(id(e))
        if isinstance(e, ast.Constant):
            found.add(e.value)
        elif isinstance(e, ast.IfExp):
            todo += [e.body, e.orelse]
        elif isinstance(e, ast.BoolOp):
            todo += e.values
        elif isinstance(e, (ast.Name, ast.Attribute)) and sources(e):
            todo += sources(e)
        else:
            opaque.add((where[id(e)], e.lineno))
    intents = found & _SCALING_INTENTS
    if any(outside_data(c) for c, _ in fields("reducePct")):
        intents.add("reduce")
    return intents, sorted(opaque)


def scaling_intents(*srcs):
    """The intents (`add`, `reduce`) the scanner modules `srcs` emit, taken together. Comments and docstrings
    never count; source that does not parse yields none (the runtime's import check reports it)."""
    return sorted(_intent_flow(*srcs)[0])


def _read(f):
    return f.read_text(errors="replace")


def records_state(*srcs):
    """Whether any of the modules `srcs` calls `<x>.state.append(...)`."""
    for src in srcs:
        try:
            tree = ast.parse(src)
        except SyntaxError:
            continue
        if any(isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "append"
               and isinstance(n.func.value, ast.Attribute) and n.func.value.attr == "state" for n in ast.walk(tree)):
            return True
    return False


def scaling_switch_errors(rt_doc, intents):
    """For each intent in `intents` whose `risk.position_scaling.allow_<intent>` is not true: (intent, switch,
    where the block sits instead, or None)."""
    risk = rt_doc.get("risk") if isinstance(rt_doc.get("risk"), dict) else {}
    scaling = risk.get("position_scaling") if isinstance(risk.get("position_scaling"), dict) else {}
    rails = risk.get("guard_rails") if isinstance(risk.get("guard_rails"), dict) else {}
    misplaced = ("the top level" if "position_scaling" in rt_doc else
                 "risk.guard_rails" if "position_scaling" in rails else None)
    return [(i, f"allow_{i}", misplaced) for i in sorted(intents) if scaling.get(f"allow_{i}") is not True]


# ── momentum is not smart money ────────────────────────────────────────────────
# `leaderboard_get_markets` is the 4h board: its `pct_of_top_traders_gain` / `longPct` say which side was
# winning over the last four hours, so a direction taken from them is a momentum read of the board —
# whoever was on the winning side is at the top, and calling that "smart money" is circular (SKILL.md,
# decision 2). A smart-money thesis reads the proven cohort, `discovery_get_trader_state`; a package that
# never does may not describe itself as smart money in anything a user reads. And a PnL sign is not a
# side: a short is green when the price falls — the side is the sign of `szi`. Grep-level on purpose.
_BOARD_SIDE = re.compile(r"pct_of_top_traders_gain|longPct|long_pct")
_SMART_MONEY = re.compile(r"smart[ _-]money", re.I)
# `"LONG" if … pnl … >= 0 else "SHORT"` (either order): a direction from the sign of a PnL field.
_PNL_SIGN = re.compile(
    r"""["'](?:LONG|SHORT)["']\s+if\s+[^\n]*?(\w*[Pp][Nn][Ll]\w*)[^\n<>=!]*?(?:[<>]=?|[!=]=)\s*0(?:\.0+)?(?![.\d])[^\n]*?\s+else\s+["'](?:LONG|SHORT)["']""")


def pnl_sign_directions(src):
    """The PnL fields whose sign picks LONG/SHORT in `src` (`"LONG" if delta_pnl >= 0 else "SHORT"`)."""
    return sorted({m.group(1) for m in _PNL_SIGN.finditer(src)})


# ── a name read before it exists ───────────────────────────────────────────────
# Python binds a function's locals at compile time, so a read on a path that runs before the
# assignment raises UnboundLocalError — it does NOT fall back to the module-level name of the same
# spelling. The closure variant raises NameError: a nested `_persist()` defined above its free
# variable and called from an early return reads a name the enclosing scope has not bound yet.
# Both are latent — the tick that takes the branch can be days after the deploy, and the scanner
# then crashes EVERY tick until someone looks — hours of dead ticks on a funded wallet.
# `ast.parse` above proves the file compiles, which is precisely what these two survive.
# Only what is certain, because a finding fails validation: control flow in a function runs forward
# except round a loop, so a read that precedes every binding of a local, outside any loop that also
# binds it, crashes whenever it runs. A closure counts only when it reads the name on EVERY call —
# `_persist(result=None)` reading it under `if result is not None` cannot crash an early `_persist()`.
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
_COMPS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_CAPTURES = tuple(getattr(ast, c) for c in ("MatchAs", "MatchStar", "MatchMapping") if hasattr(ast, c))  # py3.10+
_ALIAS = getattr(ast, "TypeAlias", ())                                                                   # py3.12+


def _scope(fn):
    """`fn`'s own scope in one walk → (loads, binds, declared, loops, defs, calls).
    loads [(name, pos)] · binds {name: [(pos, is_augassign)]} · declared global/nonlocal names ·
    loops [(first, last line)] · nested defs · calls {name: [pos]}; pos is (line, col).
    An assignment binds at the END of its statement — `x = x + 1` and `x += 1` read x first — and a
    walrus at its START: `x if (x := f()) else y` and `[x for t in ts if (x := g(t))]` read x after it,
    though the source puts the read first. A nested def's body is its own scope, but its name, defaults
    and decorators belong here; a comprehension's targets are its own, every other name it reads is
    read here."""
    loads, binds, declared, loops, defs, calls = [], {}, set(), [], [], {}
    stmt = [(fn.lineno, fn.col_offset)]          # start of the statement being walked

    def bind(name, pos, aug=False):
        binds.setdefault(name, []).append((pos, aug))

    def target(t, pos, aug):
        if isinstance(t, ast.Name):
            bind(t.id, pos, aug)
        elif isinstance(t, (ast.Tuple, ast.List, ast.Starred)):
            for e in (t.elts if not isinstance(t, ast.Starred) else [t.value]):
                target(e, pos, aug)
        else:                                    # s["k"] = v reads s
            visit(t, frozenset())

    def visit(n, hidden):
        if isinstance(n, ast.stmt):
            stmt[0] = (n.lineno, n.col_offset)
        if isinstance(n, _SCOPES):
            a = getattr(n, "args", None)
            for ch in [*getattr(n, "decorator_list", []), *getattr(n, "bases", []),
                       *(a.defaults + [d for d in a.kw_defaults if d] if a else [])]:
                visit(ch, hidden)
            if not isinstance(n, ast.Lambda):
                bind(n.name, (n.lineno, n.col_offset))
                if not isinstance(n, ast.ClassDef):
                    defs.append(n)
            return
        if isinstance(n, _COMPS):
            first, *rest = n.generators
            visit(first.iter, hidden)
            inner = hidden | {t.id for g in n.generators for t in ast.walk(g.target) if isinstance(t, ast.Name)}
            for ch in [*first.ifs, *(x for g in rest for x in (g.iter, *g.ifs)),
                       *([n.key, n.value] if isinstance(n, ast.DictComp) else [n.elt])]:
                visit(ch, inner)
            return
        if isinstance(n, ast.Name):
            if n.id not in hidden:
                if isinstance(n.ctx, ast.Load):
                    loads.append((n.id, (n.lineno, n.col_offset)))
                else:
                    bind(n.id, (n.lineno, n.col_offset))
            return
        if isinstance(n, (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.NamedExpr)):
            if n.value is None:                  # a bare annotation binds nothing
                return
            visit(n.value, hidden)
            aug = isinstance(n, ast.AugAssign)
            for t in n.targets if isinstance(n, ast.Assign) else [n.target]:
                if aug and isinstance(t, ast.Name):
                    loads.append((t.id, (t.lineno, t.col_offset)))
                target(t, stmt[0] if isinstance(n, ast.NamedExpr) else (n.end_lineno, n.end_col_offset), aug)
            return
        if isinstance(n, _ALIAS):                # `type X = …` binds X; its value is evaluated lazily
            bind(n.name.id, (n.lineno, n.col_offset))
            return
        if isinstance(n, ast.ExceptHandler) and n.name:
            bind(n.name, (n.lineno, n.col_offset))
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            for al in n.names:
                bind((al.asname or al.name).split(".")[0], (n.lineno, n.col_offset))
        elif isinstance(n, _CAPTURES):           # `case {"k": str(x)}` binds x
            for nm in (getattr(n, "name", None), getattr(n, "rest", None)):
                if nm:
                    bind(nm, (n.lineno, n.col_offset))
        elif isinstance(n, (ast.Global, ast.Nonlocal)):
            declared.update(n.names)
        elif isinstance(n, (ast.For, ast.AsyncFor, ast.While)):
            loops.append((n.lineno, n.end_lineno))
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name):
            calls.setdefault(n.func.id, []).append((n.lineno, n.col_offset))
        for ch in ast.iter_child_nodes(n):
            visit(ch, hidden)

    a = fn.args
    for p in [x.arg for x in (*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg) if x] \
            + [t.name for t in getattr(fn, "type_params", [])]:
        bind(p, (fn.lineno, fn.col_offset))
    for s in fn.body:
        visit(s, frozenset())
    return loads, binds, declared, loops, defs, calls


def _eager(node):
    """Name loads `node` makes whenever it runs — not in an IfExp branch, a BoolOp's later operands,
    a comprehension past its first iterable, a nested def/lambda/class, or a lazy `type` alias."""
    if isinstance(node, ast.Name):
        return [node] if isinstance(node.ctx, ast.Load) else []
    kids = ([node.test] if isinstance(node, ast.IfExp) else node.values[:1] if isinstance(node, ast.BoolOp)
            else [node.generators[0].iter] if isinstance(node, _COMPS)
            else [] if isinstance(node, _SCOPES) or isinstance(node, _ALIAS) else ast.iter_child_nodes(node))
    return [x for k in kids for x in _eager(k)]


def _every_call_reads(g):
    """Name loads `g` makes on EVERY call: its leading statements, up to the first compound statement
    (whose if/while test or for iterable still runs) or return."""
    out = []
    for s in g.body:
        if hasattr(s, "body"):
            return out + _eager(s.test if isinstance(s, (ast.If, ast.While)) else getattr(s, "iter", ast.Pass()))
        out += _eager(s)
        if isinstance(s, (ast.Return, ast.Raise)):
            break
    return out


def unbound_name_offenders(src):
    """Names a function reads on a path that runs before the name exists.
    Returns [(func, name, read_line, bind_line, kind), ...]; kind is 'local' or 'free'."""
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return []                                  # the syntax error is reported on its own
    out = []
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        loads, binds, declared, loops, defs, calls = _scope(fn)
        nonlocal_ = {n for x in ast.walk(fn) if isinstance(x, ast.Nonlocal) for n in x.names}  # a nested def binds it
        local = {n: b for n, b in binds.items() if n not in declared | nonlocal_}

        def first(name):
            return min(p for p, _ in local[name])

        def rerun(pos, name):
            """A loop can run `pos` again after binding `name` — unless `x += …` is its only binding."""
            bs = local[name]
            return not all(aug for _, aug in bs) and any(
                lo <= pos[0] <= hi and any(lo <= p[0] <= hi for p, _ in bs) for lo, hi in loops)

        for name, pos in loads:
            if name in local and pos < first(name) and not rerun(pos, name):
                out.append((fn.name, name, pos[0], first(name)[0], "local"))
        for g in defs:
            if isinstance(g, ast.AsyncFunctionDef) or any(isinstance(x, (ast.Yield, ast.YieldFrom)) for x in ast.walk(g)):
                continue                                # calling it builds a coroutine/generator; the body runs later
            _, g_binds, g_declared, *_ = _scope(g)
            for r in _every_call_reads(g):
                name = r.id
                if name not in local or name in g_binds or name in g_declared:
                    continue
                if any((g.lineno, g.col_offset) < c < first(name) and not rerun(c, name)
                       for c in calls.get(g.name, [])):
                    out.append((g.name, name, r.lineno, first(name)[0], "free"))
    return sorted(set(out))


# ── marginPct must stay a percent ──────────────────────────────────────────────
# `marginPct` is a PERCENT in (0, 100]. The runtime drops the whole candidate at delivery
# (`delivery_candidate_invalid: marginPct must be a number in (0, 100] when set`) when it is not,
# so the strategy funds, ticks clean and never opens a position. Every catalog scanner reads it
# from `inputs` as a configured constant and is safe by construction. The shape that breaks is a
# percent recomputed from a live balance — `max(size, MIN_ORDER) / free_margin * 100` — which is
# fine while the wallet is liquid and blows past 100 the moment the floor binds and free margin is
# smaller than the minimum order — the emitted percent then climbs as the margin drains, and every
# candidate is dropped. A literal out of range is certain (an error); a division by a live balance
# with no clamp is only likely (a warning), because whether it can pass 100 is not in the source.
# `margin_fraction_offenders` already owns the opposite error (a fraction where a percent belongs),
# so a literal in (0, 1] is left to it.


def _unwrap(node):
    """round(x, n) / float(x) / int(x) → x."""
    while isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
            and node.func.id in ("round", "float", "int") and node.args:
        node = node.args[0]
    return node


def _number(v):
    """A numeric literal with its sign (`-5` parses as a UnaryOp), else None."""
    if isinstance(v, ast.UnaryOp) and isinstance(v.op, ast.USub):
        n = _number(v.operand)
        return None if n is None else -n
    ok = isinstance(v, ast.Constant) and isinstance(v.value, (int, float)) and not isinstance(v.value, bool)
    return v.value if ok else None


def _clamped(v):
    """The outermost call is min(…), or max(lo, min(…)) — the two-sided clamp."""
    v = _unwrap(v)
    return isinstance(v, ast.Call) and isinstance(v.func, ast.Name) and (
        v.func.id == "min" or v.func.id == "max" and any(_clamped(a) for a in v.args))


def _bounded(fn, name):
    """`if pct > 100: return []` — the name compared with a literal in [1, 100] somewhere in `fn`."""
    for c in ast.walk(fn):
        if isinstance(c, ast.Compare):
            sides = [c.left, *c.comparators]
            if any(isinstance(s, ast.Name) and s.id == name for s in sides) \
                    and any(1 <= (_number(s) or 0) <= 100 for s in sides):
                return True
    return False


def _live(fn):
    """Names assigned from `ctx` — directly, or through each other: the scanner's live reads."""
    pairs = [(t, n.value) for n in ast.walk(fn) if isinstance(n, (ast.Assign, ast.AnnAssign)) and n.value
             for t in (n.targets if isinstance(n, ast.Assign) else [n.target])]
    live = {"ctx"}
    while True:
        new = {x.id for t, v in pairs if live & {y.id for y in ast.walk(v) if isinstance(y, ast.Name)}
               for x in ast.walk(t) if isinstance(x, ast.Name)} - live
        if not new:
            return live
        live |= new


def _margin_values(fn):
    """Every value `fn` sets marginPct to: {"marginPct": v}, dict(marginPct=v), s["marginPct"] = v."""
    for n in ast.walk(fn):
        if isinstance(n, ast.Dict):
            pairs = zip(n.keys, n.values)
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "dict":
            pairs = ((ast.Constant(k.arg), k.value) for k in n.keywords)
        elif isinstance(n, ast.Assign):
            pairs = ((t.slice, n.value) for t in n.targets if isinstance(t, ast.Subscript))
        else:
            continue
        yield from (v for k, v in pairs if isinstance(k, ast.Constant) and k.value == "marginPct")


def margin_pct_offenders(src):
    """Emitted `marginPct` values that can leave (0, 100]. Returns [(line, kind, detail), ...]: kind
    'literal' is a number outside the range; 'ratio' is a division by a live balance with no clamp."""
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return []
    out = []
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        live = _live(fn)
        assigned = sorted(((n.lineno, t.id, n.value) for n in ast.walk(fn)
                           if isinstance(n, (ast.Assign, ast.AnnAssign)) and n.value is not None
                           for t in (n.targets if isinstance(n, ast.Assign) else [n.target])
                           if isinstance(t, ast.Name)), key=lambda a: a[0])
        for v in _margin_values(fn):
            v = _unwrap(v)
            num = _number(v)
            if num is not None:
                if not 0 < num <= 100:
                    out.append((v.lineno, "literal", f"{num:g}"))
                continue
            name, expr = None, v
            if isinstance(v, ast.Name):            # the assignment that reaches this line
                prior = [e for line, n, e in assigned if n == v.id and line <= v.lineno]
                if not prior:
                    continue
                name, expr = v.id, prior[-1]
            if _clamped(expr) or name and _bounded(fn, name):
                continue
            if any(isinstance(d, ast.BinOp) and isinstance(d.op, ast.Div)
                   and live & {x.id for x in ast.walk(d.right) if isinstance(x, ast.Name)}
                   for d in ast.walk(expr)):
                out.append((v.lineno, "ratio", f"`{name}` (line {expr.lineno})" if name else "the value"))
    return sorted(set(out))


def _strings(obj, path=""):
    """(dotted_path, text) for every string in a parsed YAML value."""
    if isinstance(obj, str):
        yield path, obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from _strings(v, f"{path}.{k}" if path else str(k))
    elif isinstance(obj, list):
        for v in obj:
            yield from _strings(v, path)


def smart_money_mentions(pkg: Path):
    """[(file, field, phrase)] — "smart money" in the text a user reads: strategy.yaml `catalog` (name,
    tagline, belief_plain, thesis, tags — what discover ranks on) and `description`, each runtime.yaml's
    registered `description` (the mandate portfolio reads back), and README.md."""
    docs = []
    for f in [pkg / "strategy.yaml", *sorted(pkg.rglob("runtime.yaml"))]:
        try:
            d = yaml.safe_load(f.read_text()) or {}
        except Exception:  # noqa: BLE001 — unparseable YAML is reported elsewhere
            continue
        keys = ("catalog", "description") if f.name == "strategy.yaml" else ("description",)
        docs.append((str(f.relative_to(pkg)), {k: d.get(k) for k in keys} if isinstance(d, dict) else {}))
    if (pkg / "README.md").is_file():
        docs.append(("README.md", {"text": (pkg / "README.md").read_text(errors="ignore")}))
    return [(f, field, m.group(0)) for f, d in docs for field, s in _strings(d)
            for m in [_SMART_MONEY.search(s)] if m]


def _runtime_docs(pkg: Path):
    """(path, doc) for every parsed runtime.yaml in the package (flat or nested)."""
    out = []
    for rt in pkg.rglob("runtime.yaml"):
        try:
            d = yaml.safe_load(rt.read_text()) or {}
        except Exception:  # noqa: BLE001
            continue
        if isinstance(d, dict):
            out.append((rt, d))
    return out


def _flat_wallet_env(pkg: Path, sid) -> str:
    """Mirror the deployer's flat-instance synthesis: bind wallet_env to the ${...} the flat
    runtime.yaml already uses for its wallet, falling back to <ID>_WALLET."""
    try:
        doc = yaml.safe_load((pkg / "runtime.yaml").read_text()) or {}
        m = _VAR_RE.search(str((doc.get("strategy") or {}).get("wallet") or ""))
        if m:
            return m.group(1)
    except Exception:  # noqa: BLE001 — best-effort; the binding check below flags a miss
        pass
    return re.sub(r"[^A-Za-z0-9]", "_", str(sid or "")).upper().strip("_") + "_WALLET"


def validate(pkg: Path) -> list:
    errs = []
    man_path = pkg / "strategy.yaml"
    if not man_path.is_file():
        return [f"{pkg}: missing strategy.yaml"]
    try:
        man = yaml.safe_load(man_path.read_text()) or {}
    except Exception as e:  # noqa: BLE001
        return [f"{man_path}: unparseable ({e})"]

    sid = man.get("id")
    if sid != pkg.name:
        errs.append(f"id {sid!r} != package dir {pkg.name!r}")
    # Same rule, same wording as strategy-ops `_pkg.validate`, so author-green == deploy-green: the id
    # becomes the wallet's `skillName` stamp verbatim while the backend stores it case-normalized, so
    # a mixed-case id is stamped under one spelling and looked up under another.
    if sid and str(sid) != str(sid).lower():
        errs.append(f"id {str(sid)!r} must be lowercase — set `id: {str(sid).lower()}` in "
                    f"strategy.yaml and rename the package directory to match. The id is written "
                    f"into the wallet's `skillName` stamp verbatim and read back case-normalized, so "
                    f"a mixed-case id is stamped under one spelling and looked up under another")
    if not man.get("version"):
        errs.append("missing version (single source for catalog + attribution)")
    if not man.get("instances"):
        # FLAT single-instance package — the layout agents naturally scaffold; the deployer accepts
        # it (strategy-ops v2.4.0+) by synthesizing the canonical `main` instance. Synthesize the SAME
        # instance here so every code-level check below still runs — a red author validator on a
        # package the deployer would accept is exactly the author↔ops drift this file must not have.
        if (pkg / "runtime.yaml").is_file():
            man = dict(man)
            man["instances"] = [{"name": "main", "runtime": "runtime.yaml",
                                 "wallet_env": _flat_wallet_env(pkg, sid)}]
        else:
            errs.append("no instances[] (and no flat root runtime.yaml to synthesize one from)")

    seen_wallet_envs = set()
    for inst in man.get("instances", []):
        name = inst.get("name", "?")
        rt_rel = inst.get("runtime")
        wenv = inst.get("wallet_env")

        rt = pkg / rt_rel if rt_rel else None
        if not rt or not rt.is_file():
            errs.append(f"instance {name}: runtime {rt_rel!r} not found")
            continue
        rt_text = rt.read_text()

        # Linkage convention — the deployer + runtime engine key on these, and it was the #1
        # tripwire in the 3-model deploy bake-off (every model wrote `name: <id>`): the runtime's
        # `name:` must be `<id>-<instance>` and `group:` must be `<id>`. Same prescriptive wording
        # as strategy-ops `_pkg.validate`, so author-green ≈ deploy-green.
        try:
            rt_doc = yaml.safe_load(rt_text) or {}
        except Exception:  # noqa: BLE001 — unparseable YAML surfaces via the checks below
            rt_doc = None
        if isinstance(rt_doc, dict):
            expect = f"{sid}-{name}"
            if rt_doc.get("name") != expect:
                errs.append(f"instance {name}: set runtime `name: {expect}` (found {rt_doc.get('name')!r})")
            if rt_doc.get("group") != sid:
                errs.append(f"instance {name}: set runtime `group: {sid}` (found {rt_doc.get('group')!r})")
            # marginPct is a PERCENT in (0,100]; a value below 1 is the fraction slip (0.10 meant 10, 100x
            # too small). Flag it pre-deploy with the exact fix. (See scan-contract.md.)
            for kp, val in margin_fraction_offenders(rt_doc):
                errs.append(f"instance {name}: `{kp}` must be a PERCENT in (0,100] — set {val * 100:g} "
                            f"(not {val})")
            for msg in inert_entry_stop_offenders(rt_doc):
                errs.append(f"instance {name}: {msg}")
            for msg in r_ladder_check(rt_doc)[0]:
                errs.append(f"instance {name}: {msg}")

        # data_retention: Runtime 3.0 uses data_retention_seconds (integer 3600–604800);
        # the v2 data_retention_hours field is deprecated. (See senpi-trading-runtime/references/runtime-yaml.md.)
        if re.search(r"^\s*data_retention_hours\s*:", rt_text, re.M):
            errs.append(f"instance {name}: {rt_rel} uses deprecated 'data_retention_hours' — "
                        f"use 'data_retention_seconds' (integer 3600-604800; hours x 3600)")
        m = re.search(r"^\s*data_retention_seconds\s*:\s*([0-9]+)", rt_text, re.M)
        if m and not (3600 <= int(m.group(1)) <= 604800):
            errs.append(f"instance {name}: {rt_rel} data_retention_seconds {m.group(1)} "
                        f"out of range [3600, 604800] (1h-7d)")

        # guard_rails cooldowns: the runtime REJECTS below-minimum values at registration
        # (cooldown_seconds >= 60, per_asset_cooldown_seconds >= 300) — a 0 fails to register.
        # (See senpi-trading-runtime/references/runtime-yaml.md.)
        for _field, _lo in (("cooldown_seconds", 60), ("per_asset_cooldown_seconds", 300)):
            cm = re.search(rf"^\s*{_field}\s*:\s*([0-9]+)", rt_text, re.M)
            if cm and int(cm.group(1)) < _lo:
                errs.append(f"instance {name}: {rt_rel} {_field} {cm.group(1)} below runtime min {_lo}")

        # Protection is not optional: every instance must ship a DSL exit block (the built-in
        # trailing stop-loss / two-phase exit). Downstream skills (senpi-portfolio / -strategy-ops)
        # treat a deployed strategy as risk-managed — a strategy with no DSL exit is a naked position.
        # Read from the parsed recipe, the way the runtime reads it (see has_dsl_exit_block).
        if isinstance(rt_doc, dict) and "dsl_preset" in rt_doc:
            # The runtime refuses this at load (`dsl_preset` must be nested under `exit:`): the DSL
            # plugin reads only `exit.dsl_preset`, so a top-level one would protect nothing.
            errs.append(f"instance {name}: {rt_rel} has `dsl_preset:` at the top level — nest it under "
                        f"`exit:` (`exit:` → `dsl_preset:`); the runtime refuses a top-level "
                        f"`dsl_preset`, and its DSL plugin reads only `exit.dsl_preset`")
        elif not has_dsl_exit_block(rt_doc):
            unread = " (the file does not parse as YAML)" if rt_doc is None else ""
            errs.append(f"instance {name}: {rt_rel} has no DSL exit block{unread} — set `exit.dsl_preset` "
                        f"or `exit.engine: dsl`; every strategy must ship built-in protection")

        # Self-describing is not optional: every instance needs a substantive top-level `description`.
        # The runtime REGISTERS it and senpi-portfolio reads it back (via `openclaw senpi runtime list
        # --json`, never a registry file) as the strategy's mandate — "is it doing its job?". A
        # missing/stub description makes an authored strategy invisible to portfolio analysis (and
        # works the same for user-authored strategies).
        dlines, capture, dbody = rt_text.splitlines(), False, []
        for ln in dlines:
            if not capture and re.match(r"^description\s*:", ln):
                capture = True
                dbody.append(re.sub(r"^description\s*:\s*[>|]?\s*", "", ln))
                continue
            if capture:
                if ln.strip() == "" or ln[:1] in (" ", "\t"):
                    dbody.append(ln.strip())
                else:
                    break
        if len(re.sub(r"\s+", "", " ".join(dbody))) < 40:
            errs.append(f"instance {name}: {rt_rel} has no meaningful top-level description: — write "
                        f"2-4 sentences on what it trades / the edge / how it exits; the runtime "
                        f"registers it and senpi-portfolio reads it back as the strategy's mandate")

        # Runtime 3.0 scanner package: <runtime_dir>/scanners/scan.py exports scan(inputs, ctx);
        # the thesis math is a sibling scanners/scoring.py imported as `import scoring` (NO __init__.py).
        scn_dir = rt.parent / "scanners"
        scan_py = scn_dir / "scan.py"
        scoring_py = scn_dir / "scoring.py"
        if not scan_py.is_file():
            errs.append(f"instance {name}: missing {scan_py.relative_to(pkg)} (Runtime 3.0 scan() entrypoint)")
        elif "def scan(" not in scan_py.read_text():
            errs.append(f"instance {name}: {scan_py.relative_to(pkg)} does not define scan(inputs, ctx)")
        # scoring.py is OPTIONAL — CLAUDE.md: "scoring.py  optional pure math (no I/O) so the edge
        # unit-tests". Requiring it unconditionally hard-failed a structurally sound package whose
        # scanner imports a vendored engine instead, and it went unnoticed only because every other
        # package happens to have one. Ask the question that actually matters: does anything import
        # `scoring` without it being there.
        importers = sorted(f.name for f in scn_dir.glob("*.py")
                           if f.is_file() and f.name != "scoring.py"
                           and re.search(r"^\s*(?:import\s+scoring|from\s+scoring\s+import)\b",
                                         f.read_text(errors="replace"), re.M))
        if importers and not scoring_py.is_file():
            errs.append(f"instance {name}: {', '.join(importers)} imports `scoring` but "
                        f"{scoring_py.relative_to(pkg)} is missing")
        if (scn_dir / "__init__.py").is_file():
            errs.append(f"instance {name}: {(scn_dir / '__init__.py').relative_to(pkg)} present — remove it (sibling-import model)")
        # Asked of the PARSED `strategy.wallet`, never of the file's text. A `${WALLET_ENV}` sitting
        # anywhere at all — a `note:`, a comment, an input nothing reads — satisfies a text search
        # while `strategy.wallet` holds a hardcoded address; the render then substitutes that stray
        # token harmlessly and leaves no `${...}`, so the unresolved-placeholder check clears it too.
        # Deploy would fund a fresh wallet and install the strategy, exit engine included, against
        # the pinned one. The runtime refuses that (`E_VALIDATE_WALLET_UNBOUND`) off this same field,
        # so asking a weaker question here is how author-green stops meaning deploy-green.
        # An OPEN_POSITION action with the taker fallback OFF is accepted by every static check and
        # cannot be executed: the executor does not rest maker orders, so it fails every order or —
        # worse — a partial maker fill is reconciled as a foreign position and DSL-closed, fees both
        # ways for no position (five days on a live book, 68 of 79 signals). Decidable here, so it is
        # an error here, not prose.
        if isinstance(rt_doc, dict):
            for act in rt_doc.get("actions") or []:
                if not isinstance(act, dict) or act.get("action_type") != "OPEN_POSITION":
                    continue
                params = act.get("params") if isinstance(act.get("params"), dict) else {}
                aname = act.get("name", "?")
                ot = params.get("order_type")
                # The action-path `params` is an open record in the runtime schema, so `order_type` is
                # checked nowhere before the executor — and the executor does not refuse an unknown one,
                # it falls back to MARKET with a warning: full taker fees on every entry while the recipe
                # says otherwise. A LIMIT open needs a price the runtime's open action never supplies.
                if ot == "LIMIT":
                    errs.append(
                        f"instance {name}: [exec] action {aname!r} opens with `params.order_type: LIMIT` — the "
                        f"runtime's open action never supplies the `limitPrice` a LIMIT order needs. A runtime "
                        f"with senpi-trading-runtime#394 runs the entry as MARKET instead (full taker fees on "
                        f"every entry while the recipe says otherwise); an older one sends it unpriced and the "
                        f"venue rejects every open. Use `FEE_OPTIMIZED_LIMIT` for a maker-first entry, or `MARKET`")
                elif ot is not None and (not isinstance(ot, str) or ot not in OPEN_ORDER_TYPES):
                    errs.append(
                        f"instance {name}: [exec] action {aname!r} has `params.order_type: {ot!r}` — not an "
                        f"order type the runtime knows ({', '.join(OPEN_ORDER_TYPES)}). It would not fail: the "
                        f"runtime logs a warning and falls back to MARKET, so every entry pays full taker fees "
                        f"while the recipe says otherwise. Write `FEE_OPTIMIZED_LIMIT` (a maker window, then "
                        f"taker) or `MARKET`")
                folo = params.get("fee_optimized_limit_options")
                if ot == "FEE_OPTIMIZED_LIMIT" and isinstance(folo, dict) and folo.get("ensure_execution_as_taker") is False:
                    errs.append(
                        f"instance {name}: [exec] action {aname!r} opens with "
                        f"`ensure_execution_as_taker: false` — a maker-only entry. The executor cannot rest "
                        f"a maker order: it fails every order, or a partial fill is reconciled as a foreign "
                        f"position and closed (fees both ways, no position). Set "
                        f"`ensure_execution_as_taker: true` and keep `execution_timeout_seconds` as the maker "
                        f"window before the taker fallback")
        if not wenv:
            errs.append(f"instance {name}: missing wallet_env in strategy.yaml")
        elif isinstance(rt_doc, dict):
            _strat = rt_doc.get("strategy")
            _bound = _strat.get("wallet") if isinstance(_strat, dict) else None
            _bound = _bound.strip() if isinstance(_bound, str) else None
            if _bound != "${%s}" % wenv:
                _found = "no strategy.wallet" if _bound is None else repr(_bound)
                errs.append(f"instance {name}: set runtime `strategy.wallet: \"${{{wenv}}}\"` in "
                            f"{rt_rel} (found {_found}) — deploy substitutes the wallet it creates, "
                            f"so a literal address there funds one wallet and trades another")
        if isinstance(rt_doc, dict):   # a recipe with no actions at all is the worst case: every scanner is orphaned
            for scn in unconsumed_scanners(rt_doc):
                errs.append(
                    f"instance {name}: scanner {scn!r} feeds no action — the runtime routes a signal only to "
                    f"the actions whose `scanners:` name its scanner, and a signal with no consumer is dropped "
                    f"without a log line. List it under an OPEN_POSITION action (entries) or a CLOSE_POSITION "
                    f"action (closes), or remove it")
        seen_wallet_envs.add(wenv)

    # multi-instance must use distinct wallets
    if len(man.get("instances", [])) > 1 and len(seen_wallet_envs) < len(man["instances"]):
        errs.append("multi-instance strategy must declare a distinct wallet_env per instance")

    # scanner present + parses; candle-key sanity; no '@senpi/runtime' without -ai anywhere
    for py in pkg.rglob("*.py"):
        src = py.read_text()
        try:
            ast.parse(src)
        except SyntaxError as e:
            errs.append(f"{py.name}: syntax error ({e})")
        for lng, sht in candle_key_bug(src):
            errs.append(f"{py.name}: candles are keyed `o/h/l/c/v` — use `candle['{sht}']`, not `{lng}` "
                        f"(no such key → always None → the scan emits nothing).")
        for fname, name, read, bound, kind in unbound_name_offenders(src):
            how = ("UnboundLocalError" if kind == "local" else
                   "NameError — the closure is called before the enclosing scope binds it")
            errs.append(f"{py.name}: {fname}() reads `{name}` at line {read} but binds it at line {bound} "
                        f"→ {how}. The path crashes the first tick that takes it, then every tick after. "
                        f"Bind `{name}` before the first read (`{name} = <empty>` above the branch).")
        if "scanners" in py.parts:
            for line, kind, detail in margin_pct_offenders(src):
                if kind == "literal":        # a division by a live balance is warnings()' — it may stay in range
                    errs.append(f"{py.name}: emits `marginPct: {detail}` at line {line} — marginPct is a PERCENT "
                                f"in (0, 100]; the runtime drops the whole candidate at delivery "
                                f"(`delivery_candidate_invalid`), so the strategy ticks clean and never opens.")
            for lit in direction_literal_offenders(src):
                errs.append(
                    f"{py.name}: emits `direction: {lit!r}` — a direction is LONG or SHORT, nothing else; the "
                    f"open action refuses anything else (`invalid_direction`). To close from a signal, emit the "
                    f"position's asset and its side (LONG/SHORT) from a dedicated scanner and consume it with a "
                    f"CLOSE_POSITION action (creating-a-strategy.md §6)")
            for fld in pnl_sign_directions(src):
                errs.append(f"{py.name}: direction from a PnL sign (`{fld}`) is not a direction — use the "
                            f"position's side (szi sign)")

    # momentum is not smart money: a side taken from the 4h board, no proven-cohort read anywhere in the
    # package, and text that says smart money. One line per package, naming the first mention. The board
    # read is searched in scanners/ (where a direction is decided); the cohort read that earns the phrase is
    # searched in every module outside tests/ — a helper can hold it, a test mock cannot buy it.
    scn = {str(p.relative_to(pkg)): p.read_text() for p in sorted(pkg.rglob("*.py")) if "scanners" in p.parts}
    board = [f for f, s in scn.items() if _BOARD_SIDE.search(s)]
    cohort = any("discovery_get_trader_state" in p.read_text() for p in pkg.rglob("*.py") if "tests" not in p.parts)
    if board and not cohort:
        for f, field, phrase in smart_money_mentions(pkg)[:1]:
            errs.append(f"{', '.join(board)}: momentum read of the 4h board described as smart money "
                        f"({f} {field}: {phrase!r}) — rename to 4h leader momentum, or read the proven "
                        f"cohort via discovery_get_trader_state")

    # null-in-typed-schema: an optional signal field set to None is REJECTED by the runtime
    # (candidate_rejected, silently) — omit it instead. Checked per scanner dir so scan.py,
    # its sibling scoring.py, and the runtime's signal_data_schema are compared together.
    for scan_py in pkg.rglob("scanners/scan.py"):
        scoring_py = scan_py.with_name("scoring.py")
        scoring_src = scoring_py.read_text() if scoring_py.is_file() else ""
        for _, rt_doc in _runtime_docs(pkg):
            for sc in (rt_doc.get("scanners") or []):
                if not isinstance(sc, dict) or sc.get("type") != "external_scanner":
                    continue
                for field, ty in null_signal_field_offenders(
                        scan_py.read_text(), scoring_src, sc.get("signal_data_schema") or {}):
                    errs.append(
                        f"{scan_py.name}: signal field `{field}` is declared `type: {ty}` but can be "
                        f"None — OMIT it when it doesn't apply (a null fails schema validation and the "
                        f"runtime drops the whole candidate silently). Build data as "
                        f"`{{k: v for k, v in {{...}}.items() if v is not None}}`.")
    # API-shape mistakes that tick clean and do nothing — every file a configured external_scanner runs
    # (its own `path`, not only scanners/), plus any other scanners/ module.
    by_recipe = {}
    code, outside = scanner_code(pkg, by_recipe)
    for o in outside:
        errs.append(f"scanner {o}: resolves outside the package — a sim runs only the package's own files. "
                    f"Put the scanner code inside the package and point `path`/`entrypoint` at it")
    for py, declared in sorted(code.items()):
        src, rel = py.read_text(), py.relative_to(pkg.resolve())
        bad = clearinghouse_shape_bugs(src)
        if "positions" in bad:
            errs.append(f"{rel}: reads `positions` off the strategy_get_clearinghouse_state reply, which has no "
                        f"such key → always empty, so the scanner never sees a position. The reply is "
                        f"`{{main|xyz: {{assetPositions: [{{position: {{coin, szi, entryPx, marginUsed, ...}}}}]}}}}`")
        if [k for k in bad if k != "positions"]:
            errs.append(f"{rel}: reads an entry time ({', '.join(k for k in bad if k != 'positions')}) off the "
                        f"strategy_get_clearinghouse_state reply, which carries none → always None, so a cut by "
                        f"position age never runs. Keep the first-seen time per coin in ctx.state "
                        f"(state_history_max_count > 0)")
        lines = package_dir_writes(src)
        if lines:
            errs.append(f"{rel}: line {lines[0]} writes a file into its own package folder. A sim runs the package "
                        f"read-only, so every write fails with PermissionError(13) — keep memory in ctx.state "
                        f"(state_history_max_count > 0)")
        for sid in strategy_id_literals(src):
            errs.append(f"{rel}: hardcodes the strategy id {sid!r}. A sim and every redeploy run under their own "
                        f"strategy id and wallet, so this reads another strategy (often the live one). Key reads "
                        f"on ctx.wallet, or keep the value (e.g. a peak ROE) in ctx.state")
        for read, decl in input_spelling_offenders(src, declared):
            errs.append(f"{rel}: reads inputs[{read!r}] but its scanner's runtime.yaml sets {decl!r} → the read "
                        f"always gets its default and the setting (and any variant of it) does nothing. Use one "
                        f"spelling")
    # undeclared `data` keys — each scanner against ITS OWN file, resolved as the runtime does
    # (runtime.yaml dir / path / entrypoint): a package can ship two external_scanners on one `path`
    # (e.g. scan.py + close_all.py), and spider's swing + scalp each ship a scanners/scan.py — pairing
    # by filename alone checks one against the other's schema and invents offenders.
    for rt, rt_doc in _runtime_docs(pkg):
        for sc in (rt_doc.get("scanners") or []):
            if not isinstance(sc, dict) or sc.get("type") != "external_scanner":
                continue
            schema = sc.get("signal_data_schema") or {}
            scan_py = rt.parent / str(sc.get("path") or "scanners") / str(sc.get("entrypoint") or "scan.py")
            if scan_py.is_file():
                for key in undeclared_signal_data_offenders(scan_py.read_text(), schema):
                    errs.append(
                        f"{scan_py.relative_to(pkg)}: signal `data` carries `{key}`, which "
                        f"`{sc.get('name', 'this scanner')}`'s `signal_data_schema` does not declare "
                        f"— the scaffold refuses the whole candidate (`delivery_candidate_invalid`: "
                        f"data has unknown key '{key}'), so the scanner logs a healthy EMIT and "
                        f"nothing reaches the venue. Declare `{key}` in `signal_data_schema`, or "
                        f"stop emitting it.")
    # add / reduce intents against the switch of the recipe whose scanners emit them
    for rt, rt_doc in _runtime_docs(pkg):
        intents = set()
        for files in by_recipe.get(rt.resolve(), {}).values():
            intents.update(scaling_intents(*(_read(py) for py in files)))
        for intent, switch, misplaced in scaling_switch_errors(rt_doc, intents):
            where = (f" Your `position_scaling` block sits at {misplaced}, where it loads and is ignored: "
                     f"move it under `risk:`." if misplaced else "")
            errs.append(
                f"{rt.relative_to(pkg)}: a scanner emits `intent: \"{intent}\"` but "
                f"`risk.position_scaling.{switch}` is not true — the runtime runs no such signal (a rule-mode "
                f"OPEN_POSITION action answers `{intent}_not_enabled`; other outcomes: position-scaling.md). "
                f"Set `{switch}: true` under `risk.position_scaling` (senpi-trading-runtime/references/"
                f"position-scaling.md), or stop emitting it.{where}")
    for f in pkg.rglob("*"):
        if f.is_file() and f.suffix in (".py", ".yaml", ".md"):
            t = f.read_text(errors="ignore")
            if "@senpi/runtime" in t and "@senpi-ai/runtime" not in t.replace("@senpi/runtime", ""):
                # crude: flag any bare @senpi/runtime occurrence
                if "@senpi/runtime" in t:
                    errs.append(f"{f.name}: contains '@senpi/runtime' (use '@senpi-ai/runtime')")
                    break
    return errs


# ---------------------------------------------------------------------------------------------
# ADVISORY warnings — a channel of their own, never an error. Each one is a fact the deploy report
# cannot say and that a validate PASS does not cover: the package runs, and then behaves like this.
# ---------------------------------------------------------------------------------------------

# A hard stop closer than this to entry, in PRICE terms, sits inside ordinary intraday movement on
# most perps. It is hit by a wick, not by the thesis failing, and every hit pays a round trip of fees;
# the user then reads a string of small losses as "the strategy is broken". `max_loss_pct` is ROE %,
# so the price distance is max_loss_pct ÷ leverage — more leverage is a TIGHTER stop.
WARN_STOP_PRICE_PCT = 1.0
# [fees] — fee spend as % of the budget per DAY above which we warn. An ESTIMATE from the recipe's own
# cadence / cap / slots / margin / leverage at an ASSUMED 0.05% per side (stated in the message, never a
# quote): 1,314 fills on a $200 book paid $59 in fees against −$46 of PnL — fees, not direction, took the
# money, and nothing said so before the user funded it. 0.05% per side is Hyperliquid's base taker rate
# (0.045%) rounded up; Senpi adds no fee on a paid plan.
WARN_FEE_PCT_PER_DAY = 0.5
# The order types the runtime's open path accepts (its constants/order-types.ts VALID_OPEN_ORDER_TYPES).
# Anything else is not refused by the runtime: it logs a warning and falls back to MARKET (`LIMIT` included).
OPEN_ORDER_TYPES = ("MARKET", "FEE_OPTIMIZED_LIMIT")
FEE_RATE_PER_SIDE = 0.0005

_PRESETS_FILE = Path(__file__).resolve().parent.parent / "references" / "dsl-presets.yaml"
# The free-margin reads a multi-slot scanner makes before it emits (the camel `_get_positions` gate):
# without one, every signal in a tick is sized off the same balance and only the first can fund.
# Searched across every module in `scanners/` — authored packages split the read into a sibling file.
_FREE_MARGIN_RE = re.compile(
    r"withdrawable|free_margin|freeMargin|available_margin|availableMargin|marginSummary|totalMarginUsed")


def _num(v):
    """A real number, or None — bools are not numbers here (`enabled: true` is not a leverage)."""
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _nums(v):
    """Every number inside a scalar / list / dict value (a `leverage: {conservative: 3, …}` map, a
    `leverageTiers` list of tiers) — the shapes the catalog actually uses for these knobs."""
    if isinstance(v, dict):
        return [n for x in v.values() for n in _nums(x)]
    if isinstance(v, list):
        return [n for x in v for n in _nums(x)]
    n = _num(v)
    return [n] if n is not None else []


def _preset_max_loss(name):
    """`max_loss_pct` of a NAMED preset, read from this skill's own dsl-presets.yaml (None if unknown)."""
    try:
        doc = yaml.safe_load(_PRESETS_FILE.read_text()) or {}
        p = ((doc.get("presets") or {}).get(name) or {}).get("dsl_preset") or {}
        v = _num(p.get("max_loss_pct"))
        return v if v is not None else _num((p.get("phase1") or {}).get("max_loss_pct"))
    except Exception:  # noqa: BLE001 — an unreadable preset file is "cannot tell", never a warning
        return None


def _js_number(v):
    """What the runtime's `Number()` reads from a YAML value: a finite number or a numeric string, else None."""
    if isinstance(v, bool):
        return None
    try:
        n = float(v) if isinstance(v, (int, float, str)) else None
    except ValueError:
        return None
    return n if n is not None and n == n and abs(n) != float("inf") else None


def _first(d, *keys):
    """The first of `keys` that `d` sets to a non-null value (the runtime's `a ?? b`)."""
    return next((d[k] for k in keys if d.get(k) is not None), None)


def resolved_max_loss_pct(rt_doc):
    """The hard-stop ROE % this recipe will enforce, or None when it cannot be told from the file.
    Same order the runtime reads it in: `dsl_preset.phase1.max_loss_pct`, then `dsl_preset.max_loss_pct`
    (parse-phase.ts `phase1.max_loss_pct ?? presetMaxLossPct`); a named preset is looked up in
    `references/dsl-presets.yaml`. Only `dsl_preset` is read: the runtime refuses these keys under `exit`."""
    ex = rt_doc.get("exit") if isinstance(rt_doc, dict) else None
    pre = ex.get("dsl_preset") if isinstance(ex, dict) else None
    if isinstance(pre, str):
        return _preset_max_loss(pre)
    if not isinstance(pre, dict):
        return None
    p1 = pre.get("phase1") if isinstance(pre.get("phase1"), dict) else {}
    own = p1.get("max_loss_pct")
    return _js_number(own) if own is not None else _num(pre.get("max_loss_pct"))


_EXIT_ONLY_UNDER_PRESET = ("max_loss_pct", "phase1", "phase2", "tiers")


def _tier_ladder(pre):
    """(where, tiers) — the one inline ladder the runtime loads from a `dsl_preset` map: `phase2.tiers`
    when it has any, else the legacy `tiers` on the preset root. A named preset has none."""
    if not isinstance(pre, dict):
        return None
    p2 = pre.get("phase2")
    for where, tiers in (("exit.dsl_preset.phase2.tiers", p2.get("tiers") if isinstance(p2, dict) else None),
                         ("exit.dsl_preset.tiers", pre.get("tiers"))):
        if isinstance(tiers, list) and tiers:
            return where, tiers
    return None


def _r_tier_errors(where, t):
    """The runtime's refusals (parse-tiers.ts `parseTier`) for one tier written with `trigger_r`."""
    errs = []
    if _first(t, "trigger_pct", "triggerPct") is not None:
        errs.append(f"[tiers] {where}: a tier carries both `trigger_pct` and `trigger_r` — use one")
    tr = _js_number(t["trigger_r"])
    if tr is None or tr <= 0:
        errs.append(f"[tiers] {where}: `trigger_r` must be a number > 0 (found {t['trigger_r']!r})")
    hw = _first(t, "lock_hw_pct", "lockHwPct")
    if (t.get("lock_r") is not None) == (hw is not None):
        errs.append(f"[tiers] {where}: a `trigger_r` tier needs exactly one of `lock_r` or `lock_hw_pct`")
    elif hw is not None:
        n = _js_number(hw)
        if n is None or not 0 <= n <= 100:
            errs.append(f"[tiers] {where}: `lock_hw_pct` must be a number in [0, 100] (found {hw!r})")
    else:
        lr = _js_number(t["lock_r"])
        if lr is None or lr < 0:
            errs.append(f"[tiers] {where}: `lock_r` must be a number >= 0 (found {t['lock_r']!r})")
        elif tr is not None and lr > tr:
            errs.append(f"[tiers] {where}: `lock_r` {lr:g} is above `trigger_r` {tr:g} — a tier cannot "
                        f"lock more than it has reached")
    return errs


def r_ladder_check(rt_doc):
    """(errors, converted) for the exit's tiers written in R, mirroring the runtime's refusals.
    1R = `max_loss_pct` ROE; the runtime converts at load: trigger_pct = trigger_r × max_loss_pct,
    lock_hw_pct = lock_r ÷ trigger_r × 100. `converted` is [(where, [(trigger_pct, lock_hw_pct)])] for
    the ladder when it is entirely valid R tiers. `max_loss_pct` must be explicit, never the default."""
    ex = rt_doc.get("exit") if isinstance(rt_doc, dict) else None
    if not isinstance(ex, dict):
        return [], []
    errs = []
    pre = ex.get("dsl_preset")
    ladder = _tier_ladder(pre)
    if ladder is None:
        return errs, []
    where, tiers = ladder
    rows = [t for t in tiers if isinstance(t, dict)]
    r_rows = [t for t in rows if t.get("trigger_r") is not None]
    for t in rows:
        if t.get("trigger_r") is None and t.get("lock_r") is not None:
            errs.append(f"[tiers] {where}: `lock_r` on a `trigger_pct` tier — write the trigger as "
                        f"`trigger_r` too, or the lock as `lock_hw_pct`")
        elif t.get("trigger_r") is not None:
            errs += _r_tier_errors(where, t)
    if not r_rows:
        return errs, []
    for key in _EXIT_ONLY_UNDER_PRESET:
        if key in ex:
            errs.append(f"[tiers] exit.{key}: not a key of `exit` — the runtime refuses it "
                        f"(UNKNOWN_DSL_CONFIG_KEY); put it under `exit.dsl_preset`")
    if len(r_rows) != len(rows) and any(_first(t, "trigger_pct", "triggerPct") is not None
                                        for t in rows if t.get("trigger_r") is None):
        errs.append(f"[tiers] {where}: mixes `trigger_pct` and `trigger_r` tiers in one ladder — "
                    f"write every tier in ROE % or every tier in R")
    triggers = [_js_number(t["trigger_r"]) for t in r_rows]
    if all(n is not None for n in triggers) and any(b <= a for a, b in zip(triggers, triggers[1:])):
        errs.append(f"[tiers] {where}: tiers must be sorted ascending by `trigger_r`")
    if not isinstance(pre.get("phase1"), dict):
        errs.append(f"[tiers] exit.dsl_preset.phase1: the runtime refuses a `dsl_preset` with no `phase1` "
                    f"block (INVALID_PRESET_CONFIG); `phase1: {{enabled: false, max_loss_pct: N}}` keeps phase 1 off")
    ml = resolved_max_loss_pct(rt_doc)
    if ml is None:
        errs.append(f"[tiers] {where}: trigger_r/lock_r need an initial stop: set max_loss_pct "
                    f"(1R = max_loss_pct ROE)")
    elif not 0 < ml <= 100:
        errs.append(f"[tiers] {where}: `max_loss_pct` must be > 0 and <= 100 (found {ml:g})")
    if errs:
        return errs, []
    return errs, [(where, [
        (_js_number(t["trigger_r"]) * ml,
         _js_number(t["lock_r"]) / _js_number(t["trigger_r"]) * 100 if t.get("lock_r") is not None
         else _js_number(_first(t, "lock_hw_pct", "lockHwPct")))
        for t in r_rows])]


def r_ladder_notes(pkg: Path) -> list:
    """Info lines: each R ladder as the ROE % tiers the runtime will load."""
    out = []
    for name, rt in _instances(pkg):
        try:
            rt_doc = yaml.safe_load(rt.read_text()) or {}
        except Exception:  # noqa: BLE001 — validate() reports unparseable YAML
            continue
        ml = resolved_max_loss_pct(rt_doc)
        for where, rows in r_ladder_check(rt_doc)[1]:
            tiers = ", ".join(f"trigger_pct {t:g} / lock_hw_pct {lk:g}" for t, lk in rows)
            out.append(f"instance {name}: {where} in R, 1R = {ml:g}% ROE, loads as {tiers}")
    return out


def max_leverage(rt_doc):
    """The highest leverage the recipe can trade at, or None: `strategy.default_leverage`, the
    per-risk `leverage_multipliers`, and the scanner inputs' `leverage` / `maxLeverage` /
    `leverageTiers` in whatever shape they take (scalar, per-risk map, tier list)."""
    found = []
    strat = rt_doc.get("strategy") if isinstance(rt_doc, dict) else None
    if isinstance(strat, dict):
        found += _nums(strat.get("default_leverage")) + _nums(strat.get("leverage_multipliers"))
    for sc in (rt_doc.get("scanners") or []) if isinstance(rt_doc, dict) else []:
        inp = sc.get("inputs") if isinstance(sc, dict) else None
        if isinstance(inp, dict):
            for k in ("leverage", "maxLeverage", "max_leverage", "leverageCap"):
                found += _nums(inp.get(k))
            found += tier_leverages(inp.get("leverageTiers"))
    found = [v for v in found if v > 0]
    return max(found) if found else None


def tier_leverages(tiers):
    """The LEVERAGE column of `leverageTiers`, in the two shapes the catalog uses. A list of rows is
    documented as `[[min_score, lev, margin_pct], ...]` (condor: `[[15, 10, 80], ...]`) — flattening it
    reads a score threshold or a margin percentage as leverage (condor came out as 80x). A map is
    `{apex: 5, good: 4, base: 3}` — every value is a leverage."""
    if isinstance(tiers, dict):
        return _nums(tiers)
    if isinstance(tiers, list):
        out = []
        for row in tiers:
            if isinstance(row, (list, tuple)) and len(row) >= 2:
                v = _num(row[1])
                if v is not None:
                    out.append(v)
            else:
                out += _nums(row)
        return out
    return []


def tier_margins(tiers):
    """The MARGIN column (index 2) of row-shaped `leverageTiers`; a map carries no margin."""
    out = []
    if isinstance(tiers, list):
        for row in tiers:
            if isinstance(row, (list, tuple)) and len(row) >= 3:
                v = _num(row[2])
                if v is not None:
                    out.append(v)
    return out


def slot_plan(rt_doc):
    """(slots, margin % per slot or None). Slots from `strategy.slots` (the ceiling the runtime
    enforces), else the scanner's `maxSlots`; margin from `strategy.margin_pct`, else the largest
    `marginPct`/`marginPctBase` the scanner inputs carry (a PERCENT — see margin_fraction_offenders)."""
    strat = rt_doc.get("strategy") if isinstance(rt_doc, dict) else None
    strat = strat if isinstance(strat, dict) else {}
    slots = _num(strat.get("slots"))
    margin = _num(strat.get("margin_pct"))
    for sc in (rt_doc.get("scanners") or []) if isinstance(rt_doc, dict) else []:
        inp = sc.get("inputs") if isinstance(sc, dict) else None
        if not isinstance(inp, dict):
            continue
        if slots is None:
            slots = _num(inp.get("maxSlots"))
        if margin is None:
            ms = _nums(inp.get("marginPct")) + _nums(inp.get("marginPctBase")) + tier_margins(inp.get("leverageTiers"))
            margin = max(ms) if ms else None
    return (int(slots) if slots and slots >= 1 else 1), margin


def _daily_cap(rt_doc):
    risk = rt_doc.get("risk") if isinstance(rt_doc, dict) else None
    rails = risk.get("guard_rails") if isinstance(risk, dict) else None
    return _num(rails.get("max_entries_per_day")) if isinstance(rails, dict) else None


def _interval_seconds(rt_doc):
    """The fastest external scanner cadence in the recipe, or None."""
    best = None
    for sc in (rt_doc.get("scanners") or []) if isinstance(rt_doc, dict) else []:
        if isinstance(sc, dict) and sc.get("type") == "external_scanner":
            v = _num(sc.get("interval_seconds"))
            if v and v > 0 and (best is None or v < best):
                best = v
    return best


def fee_drag_pct_per_day(rt_doc):
    """(pct_of_budget_per_day, entries_per_day, basis) or None — an ESTIMATE of fee spend:
    entries/day × margin × leverage × 2 sides × FEE_RATE_PER_SIDE. Entries/day is the daily cap when
    the recipe has one; else the slots turning 3×/day at a cadence ≤ 15 min, 1×/day up to 4 h, ½×/day
    beyond. No margin or no leverage in the recipe → None (nothing to size)."""
    slots, margin = slot_plan(rt_doc)
    lev = max_leverage(rt_doc)
    if not margin or not lev:
        return None
    cap, interval = _daily_cap(rt_doc), _interval_seconds(rt_doc)
    if cap:
        entries, basis = float(cap), "the daily cap"
    elif interval:
        turns = 3.0 if interval <= 900 else (1.0 if interval <= 4 * 3600 else 0.5)
        entries = slots * turns
        basis = "%d slot(s) turning %g×/day at a %s cadence" % (slots, turns, _cadence(interval))
    else:
        return None
    pct = entries * (margin / 100.0) * lev * 2 * FEE_RATE_PER_SIDE * 100.0
    return pct, entries, basis


def _cadence(seconds):
    return "%gm" % (seconds / 60) if seconds < 3600 else "%gh" % (seconds / 3600)


def _instances(pkg: Path):
    """[(name, runtime.yaml path)] — declared instances, or the synthesized flat `main`."""
    try:
        man = yaml.safe_load((pkg / "strategy.yaml").read_text()) or {}
    except Exception:  # noqa: BLE001 — validate() already reported it
        return []
    insts = man.get("instances") if isinstance(man, dict) else None
    if not insts:
        return [("main", pkg / "runtime.yaml")] if (pkg / "runtime.yaml").is_file() else []
    return [(i.get("name", "?"), pkg / i["runtime"]) for i in insts
            if isinstance(i, dict) and i.get("runtime")]


def _recipe_scanner_files(pkg: Path) -> dict:
    """{resolved runtime.yaml: {scanner folder: [files]}}, the contained inventory scanner_code() builds."""
    by_recipe = {}
    scanner_code(pkg, by_recipe)
    return by_recipe


def warnings(pkg: Path) -> list:
    """Advisory findings for a package — never errors, never the exit code. Each names its fix, and
    each is worded to be RELAYED to the user, because every one of them is something the user will
    otherwise discover from their fills."""
    out = []
    scanner_folders = _recipe_scanner_files(pkg)
    for name, rt in _instances(pkg):
        try:
            rt_doc = yaml.safe_load(rt.read_text()) or {}
        except Exception:  # noqa: BLE001 — unparseable YAML is validate()'s error
            continue
        if not isinstance(rt_doc, dict):
            continue
        tag = f"instance {name}"

        # [scaling] per scanner folder: an intent value the validator can not resolve to a constant while a
        # switch is off, and a reduce with no ctx.state record (the same rule then fires every tick).
        off = [switch for _, switch, _ in scaling_switch_errors(rt_doc, _SCALING_INTENTS)]
        for files in scanner_folders.get(rt.resolve(), {}).values():
            srcs = [_read(f) for f in files]
            intents, opaque = _intent_flow(*srcs)
            if opaque and off:
                at = ", ".join(f"{files[i].relative_to(pkg.resolve())}:{line}" for i, line in opaque)
                out.append(
                    f"{tag}: [scaling] {at} sets `intent` from a value the validator can not tell (not a "
                    f"constant). If it can be \"add\" or \"reduce\", the runtime runs it only with "
                    f"{' / '.join(f'`risk.position_scaling.{o}: true`' for o in off)} (otherwise "
                    f"`add_not_enabled` / `reduce_not_enabled`). Turn on the switch for each intent it can take, "
                    f"or write the intent as a constant")
            if "reduce" in intents and not records_state(*srcs):
                out.append(
                    f"{tag}: [reduce] a scanner in {files[0].parent.relative_to(pkg.resolve())} emits "
                    f"`intent: \"reduce\"` and no module there calls `ctx.state.append` — with no record of "
                    f"the reduce already sent, the rule fires again every tick and shrinks the position toward "
                    f"the venue minimum. Record each reduce in ctx.state by asset "
                    f"(senpi-trading-runtime/references/position-scaling.md)")

        # [exec] fee options under an order type that never reads them: the runtime forwards
        # `fee_optimized_limit_options` only for FEE_OPTIMIZED_LIMIT, so under MARKET (the default when
        # order_type is absent) or LIMIT the maker window is configured and never used — every entry is
        # a taker order while the recipe reads as maker-first.
        for act in rt_doc.get("actions") or []:
            if not isinstance(act, dict) or act.get("action_type") != "OPEN_POSITION":
                continue
            params = act.get("params") if isinstance(act.get("params"), dict) else {}
            ot = params.get("order_type")
            if isinstance(params.get("fee_optimized_limit_options"), dict) and ot != "FEE_OPTIMIZED_LIMIT":
                out.append(
                    f"{tag}: [exec] action {act.get('name', '?')!r} sets `fee_optimized_limit_options` under "
                    f"`order_type: {ot if ot is not None else 'MARKET (the default)'}` — the runtime reads those "
                    f"options only for FEE_OPTIMIZED_LIMIT, so the maker window is never used and every entry "
                    f"is a taker order. Set `order_type: FEE_OPTIMIZED_LIMIT`, or drop the options")

        # [stop] the hard stop's distance in PRICE, at the leverage the recipe can reach
        ml, lev = resolved_max_loss_pct(rt_doc), max_leverage(rt_doc)
        if ml and lev:
            price = ml / lev
            if price <= WARN_STOP_PRICE_PCT:
                out.append(
                    f"{tag}: [stop] the hard stop is {price:.2f}% of price from entry (`max_loss_pct` "
                    f"{ml:g}% ROE at {lev:g}x). For a crypto perp that is inside ordinary intraday "
                    f"movement, so expect stop-outs on wicks rather than on the thesis failing, each paying "
                    f"a round trip of fees; for an `xyz:` equity, index or commodity, judge it against that "
                    f"market's own daily range. Widen `max_loss_pct`, lower the leverage, or tell the user "
                    f"this is a known cost before they fund it (a run of small losses otherwise reads as 'broken')")

        # [sizing] a marginPct recomputed from a live balance passes 100 once the balance is small enough
        for py in sorted((rt.parent / "scanners").glob("*.py")):
            for line, kind, detail in margin_pct_offenders(py.read_text()):
                if kind == "ratio":
                    out.append(
                        f"{tag}: [sizing] {py.name} line {line} emits `marginPct` from {detail}, a division by "
                        f"a live balance with no upper clamp — once the balance falls below the size it divides "
                        f"(a `MIN_ORDER` floor binds), the percent passes 100 and the runtime drops every "
                        f"candidate (`delivery_candidate_invalid`): the strategy ticks clean and never opens. "
                        f"Clamp it with `min(pct, 100.0)`, or skip the signal when the size cannot be funded")

        # [sizing] multi-slot: every slot must be fundable, and emits must be gated on free margin
        slots, margin = slot_plan(rt_doc)
        if slots > 1:
            if margin and slots * margin > 100:
                short = slots - int(100 // margin)
                out.append(
                    f"{tag}: [sizing] {slots} slots × {margin:g}% margin = {slots * margin:g}% of the "
                    f"account — the last {short} slot(s) can never fund, and every tick the scanner "
                    f"emits for them the runtime logs a failed open (`position_open_failed`). Size so "
                    f"slots × margin ≤ 100, or run fewer slots")
            scn = rt.parent / "scanners"
            src = "\n".join(f.read_text() for f in sorted(scn.glob("*.py"))) if scn.is_dir() else ""
            if src and not _FREE_MARGIN_RE.search(src):
                out.append(
                    f"{tag}: [sizing] a {slots}-slot scanner with no free-margin gate — every signal "
                    f"in one tick is sized off the same balance read, so the second and later opens "
                    f"land `position_open_failed` (insufficient margin), tick after tick. Read "
                    f"`withdrawable` (free margin) in scan.py and emit only what it funds — the camel "
                    f"`_get_positions` gate")

        # [cap] a daily entry cap is normal practice (most catalog packages set one) and the How-it-runs
        # summary already says it; only a cap AT OR BELOW the slot count is worth a warning — the book
        # fills once, and every re-entry after a stop-out waits for UTC midnight.
        # [fees] the recipe's own turnover, priced: what the book pays before direction earns anything
        fd = fee_drag_pct_per_day(rt_doc)
        if fd and fd[0] >= WARN_FEE_PCT_PER_DAY:
            pct, entries, basis = fd
            out.append(
                f"{tag}: [fees] at {entries:g} entries/day ({basis}), {margin:g}% margin at {lev:g}x, fees "
                f"run ≈{pct:.2f}% of the budget per day (≈{pct * 30:.0f}%/month) at an assumed 0.05% per "
                f"side — direction has to beat that before the book makes anything, and on a small budget "
                f"that is the whole edge. Lengthen the cadence, cut slots or leverage, or say the number to "
                f"the user before they fund it")

        cap = _daily_cap(rt_doc)
        if cap and cap <= slots:
            out.append(
                f"{tag}: [cap] `max_entries_per_day: {cap:g}` is at or below the {slots} slot(s): the "
                f"book fills once, then every re-entry after a stop-out waits for 00:00 UTC — the runtime "
                f"logs `Runtime paused: Max Entries/Day` until then. That is the strategy's own rule, not "
                f"a fault: say it in the How-it-runs summary, or the quiet reads as a dead strategy; raise "
                f"the cap or lower the slots if re-entries are meant to happen")
    return out


def main(argv):
    if len(argv) < 2:
        sys.exit(__doc__)
    bad = 0
    for d in argv[1:]:
        pkg = Path(d).resolve()
        errs = validate(pkg)
        if errs:
            bad += 1
            print(f"✗ {pkg.name}:")
            for e in errs:
                print(f"    - {e}")
        else:
            man = yaml.safe_load((pkg / "strategy.yaml").read_text())
            n = len(man.get("instances") or [])
            label = f"{n} instance(s)" if n else "flat single-instance"
            print(f"✓ {pkg.name} v{man.get('version')} ({label})")
        for note in r_ladder_notes(pkg):
            print(f"  ℹ {note}")
        # Advisory, under the verdict, whatever the verdict was: the exit code is the errors' alone.
        warns = warnings(pkg)
        if warns:
            print(f"  ⚠ {len(warns)} advisory warning(s) — not blocking; relay each to the user:")
            for w in warns:
                print(f"    - {w}")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main(sys.argv)
