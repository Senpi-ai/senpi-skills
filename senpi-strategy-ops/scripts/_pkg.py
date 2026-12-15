#!/usr/bin/env python3
"""Strategy-package model: parse / validate / render — shared by deploy.py and close.py.

A strategy PACKAGE is `strategy.yaml` (our manifest) + one self-contained `runtime.yaml`
per instance + `<instance>/scanners/`. `strategy.yaml` is a thin deploy manifest; the
`runtime.yaml` owns everything the runtime needs (scanners, actions, exit, risk).

Linkage convention (validator-enforced, enables ledger-free reverse lookup):
  - every instance's runtime.yaml has  `group: <strategy id>`  and  `name: <id>-<instance>`
  - the manifest's `instances[].wallet_env` is bound as `${WALLET_ENV}` in that runtime.yaml

Render substitutes ONLY `${wallet_env}` (+ the decision-model env iff a runtime has an
`decision_mode: llm` action), then asserts zero `${...}` placeholders remain before deploy.
"""
# Copyright 2026 Senpi (https://senpi.ai) — Apache-2.0
import operator
import os
import re
import sys
from pathlib import Path

try:
    import yaml  # prefer PyYAML when present
except ImportError:
    import _yaml as yaml  # vendored stdlib-only fallback — agent hosts may lack PyYAML / pip

_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
# The keys a SLOT SIZE is written under, and the only two places one is read: `strategy.margin_pct`
# (the single margin the runtime itself interprets) and the `marginPct` / `marginPctBase` a scanner
# passes through to its emitted signal. Deliberately NOT a `*marginPct*` walk of the whole document:
# a scanner's clamp bounds (`minMarginPct`) and its private tier tunables are in whatever units that
# scanner defines and are converted before emit, so a pattern refuses to fund CORRECT packages — it
# made caribou, dire and hydra undeployable. Same scoping the runtime settled on independently
# (`findMarginPctFraction`, senpi-trading-runtime src/validate/recipe-checks.ts).
_SIZING_KEYS = {"marginpct", "margin_pct", "marginpctbase", "margin_pct_base"}
_SIZING_PARENTS = {"strategy", "inputs"}


def margin_fraction_offenders(doc, path="", parent=None):
    """Slot-size keys whose value is a fraction (0,1) where a PERCENT (0,100] is required
    (`marginPct: 0.10` meant 10 — 100× too small, so every order lands under the min notional).
    Exactly 1 passes: it is a legal 1%, and "fixing" it to 100 sizes the slot at all of withdrawable
    (the runtime's `findMarginPctFraction` lets 1 through for the same reason).
    Scoped to `_SIZING_KEYS` under `_SIZING_PARENTS`; an emitted per-signal value is checked at the
    live stage instead, where the real number is visible rather than inferred. Mirrors
    senpi-strategy-author validate_strategy so author-green == deploy-green. [(key, value), ...]."""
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
    Kept identical to senpi-strategy-author `validate_strategy.inert_entry_stop_offenders`, so author-green == deploy-green."""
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


class BadPackage(Exception):
    """Raised on a structurally unusable package (can't even build the model)."""


class Instance:
    """One deployable instance = one manifest entry + its runtime.yaml."""

    def __init__(self, manifest_entry, pkg_dir):
        e = manifest_entry if isinstance(manifest_entry, dict) else {}
        self.name = e.get("name")
        self.runtime_rel = e.get("runtime")
        self.wallet_env = e.get("wallet_env")
        self.funding_share = e.get("funding_share")
        self.runtime_path = (pkg_dir / self.runtime_rel) if self.runtime_rel else None
        self.runtime_text = None
        self.runtime_doc = None
        if self.runtime_path and self.runtime_path.is_file():
            self.runtime_text = self.runtime_path.read_text()
            try:
                self.runtime_doc = yaml.safe_load(self.runtime_text) or {}
            except yaml.YAMLError:
                self.runtime_doc = None

    # ---- fields read from the runtime.yaml ----
    @property
    def runtime_name(self):
        """The runtime instance id (`runtime delete --id`); == <strategy id>-<instance>."""
        return (self.runtime_doc or {}).get("name")

    @property
    def group(self):
        return (self.runtime_doc or {}).get("group")

    @property
    def wallet(self):
        """`strategy.wallet` as authored — the field that decides what the runtime actually binds.

        Read PARSED, never by searching `runtime_text`: a `${WALLET_ENV}` sitting anywhere in the
        file satisfies a text search while `strategy.wallet` holds a hardcoded address, and the
        render then substitutes that stray token harmlessly and leaves no `${...}` for the
        placeholder check either. Only this field says which wallet the deploy would trade.
        """
        strat = (self.runtime_doc or {}).get("strategy")
        w = strat.get("wallet") if isinstance(strat, dict) else None
        return w.strip() if isinstance(w, str) else None

    @property
    def external_scanner(self):
        for s in (self.runtime_doc or {}).get("scanners", []) or []:
            if isinstance(s, dict) and s.get("type") == "external_scanner":
                return s
        return {}

    @property
    def interval_seconds(self):
        return self.external_scanner.get("interval_seconds")

    @property
    def exit_block(self):
        ex = (self.runtime_doc or {}).get("exit")
        return ex if isinstance(ex, dict) else {}

    @property
    def has_dsl(self):
        """True iff the runtime.yaml ships a DSL exit block (`exit:` with a preset or `engine: dsl`) —
        the built-in trailing stop. A deployed strategy WITHOUT one runs its positions naked (the
        funded-but-no-DSL hole). Mirrors the author-side validate_strategy exit-block requirement."""
        ex = self.exit_block
        return bool(ex) and (bool(ex.get("dsl_preset")) or str(ex.get("engine", "")).lower() == "dsl")

    @property
    def needs_model(self):
        """True iff any action runs decision_mode: llm (then a decision-model env must be injected)."""
        for a in (self.runtime_doc or {}).get("actions", []) or []:
            if isinstance(a, dict) and str(a.get("decision_mode", "")).lower() == "llm":
                return True
        return False

    def render(self, wallet, model_env=None, model=None):
        """Return the runtime.yaml text with ${wallet_env} (+ model env iff needed) resolved.

        Raises BadPackage if any `${...}` placeholder remains unresolved.
        """
        if self.runtime_text is None:
            raise BadPackage(f"instance {self.name}: runtime {self.runtime_rel!r} not readable")
        text = self.runtime_text.replace("${%s}" % self.wallet_env, wallet)
        if self.needs_model:
            if not (model_env and model):
                raise BadPackage(f"instance {self.name}: decision_mode: llm needs a decision model")
            text = text.replace("${%s}" % model_env, model)
        leftover = sorted(set(_VAR_RE.findall(text)))
        if leftover:
            raise BadPackage(
                f"instance {self.name}: unresolved ${{...}} after render: {', '.join(leftover)}")
        return text


class Package:
    def __init__(self, pkg_dir, manifest):
        self.dir = pkg_dir
        self.manifest = manifest
        self.id = manifest.get("id")
        self.version = manifest.get("version")
        self.defaults = manifest.get("defaults") or {}
        self.catalog = manifest.get("catalog") or {}
        self.instances = [Instance(e, pkg_dir) for e in (manifest.get("instances") or [])]

    @property
    def model_env(self):
        return self.defaults.get("decision_model_env")

    @property
    def any_needs_model(self):
        return any(i.needs_model for i in self.instances)


def strategies_root():
    """Absolute, CWD-independent root where fetched strategy packages live.

    MUST stay outside any managed skill dir: the runtime's skills-manager swap-replaces those
    dirs on every SKILL.md version bump, destroying anything inside (the 2026-07-30 incident —
    a CWD-relative dest meant deploys run from a skill dir were wiped on the next bump).

    Precedence: SENPI_STRATEGIES_DIR env > <OPENCLAW_WORKSPACE_DIR>/strategies (the agent
    workspace, relocatable) > /data/workspace/strategies (agent-host default) > CWD-relative
    strategies/ (dev hosts with no workspace — legacy behavior, WARNED loudly because it
    reintroduces the exact CWD-dependence this function exists to remove)."""
    env = os.environ.get("SENPI_STRATEGIES_DIR", "").strip()
    if env:
        root = Path(env)
        if not root.is_absolute():
            print(f"⚠ SENPI_STRATEGIES_DIR={env!r} is a RELATIVE path — packages there may not "
                  f"survive skill updates; use an absolute path.", file=sys.stderr)
        return root
    # A SET workspace env is honored even before the dir exists (fresh volume, gateway not yet
    # booted — the gateway mkdir -p's it at boot, and fetch mkdir -p's on write): gating on
    # is_dir() would fall through to CWD-relative, the exact incident behavior. Existence-gating
    # is only legitimate on the hardcoded tier below, where it's host detection.
    workspace_env = os.environ.get("OPENCLAW_WORKSPACE_DIR", "").strip()
    if workspace_env:
        if not Path(workspace_env).is_absolute():
            print(f"⚠ OPENCLAW_WORKSPACE_DIR={workspace_env!r} is a RELATIVE path — packages there "
                  f"may not survive skill updates; use an absolute path.", file=sys.stderr)
        return Path(workspace_env) / "strategies"
    workspace = Path("/data/workspace")
    if workspace.is_dir():
        return workspace / "strategies"
    print("⚠ no durable strategies root found (no SENPI_STRATEGIES_DIR, no workspace dir) — "
          "falling back to CWD-relative strategies/. Packages here may not survive skill updates.",
          file=sys.stderr)
    return Path("strategies")


def resolve_pkg_dir(arg):
    """Accept a package PATH (strategies/spider) OR a bare strategy id (spider, as discover emits)
    and return the directory that holds strategy.yaml. Tries the arg as-is (an explicit path is
    explicit intent — never second-guessed), then <strategies_root()>/<arg> (the durable root where
    remote fetches land), then strategies/<arg> (CWD-relative, legacy fallback for pre-durable-root
    deploys). When BOTH the durable and CWD copies exist, the one carrying .deploy-state.json wins —
    that file is what distinguishes THE DEPLOYED PACKAGE from a checkout of the same id. Either
    direction of shadowing is money-adjacent: a pristine copy over the deployed one makes `runtime`
    render catalog-default parameters onto a live recovered wallet; ties go durable (and two copies
    BOTH carrying state is a real ambiguity — warned loudly, the backend reconcile owns wallet truth)."""
    p = Path(arg)
    if (p / "strategy.yaml").is_file():
        return p
    # Bare-id tiers key on the BASENAME — the strategy id, and exactly what ensure_pkg would fetch.
    # Keying on the raw arg doubled the prefix for the documented path form (strategies/<id> →
    # <root>/strategies/<id>), so the deployed package looked missing from a foreign CWD and the
    # fallback fetch overwrote its tuned files IN PLACE (deploy state intact, files pristine).
    # Resolution must always try the exact location the fetch would write to.
    sid = p.name
    durable = strategies_root() / sid
    nested = Path("strategies") / sid
    dur_ok = (durable / "strategy.yaml").is_file()
    nest_ok = (nested / "strategy.yaml").is_file()
    if dur_ok and nest_ok and durable.resolve() != nested.resolve():
        dur_state = (durable / ".deploy-state.json").is_file()
        nest_state = (nested / ".deploy-state.json").is_file()
        if nest_state and not dur_state:
            return nested
        if nest_state and dur_state:
            print(f"⚠ two copies of {sid!r} BOTH carry deploy state ({durable} and {nested.resolve()}) "
                  f"— using the durable one. If that's wrong, pass the package path explicitly.",
                  file=sys.stderr)
        return durable
    if dur_ok:
        return durable
    if nest_ok:
        return nested
    return p  # let load() raise the BadPackage with the original arg


_DEFAULT_INSTANCE = "main"


def _flat_instance(pkg_dir, pkg_id):
    """Synthesize the manifest entry for a FLAT single-instance package (one `runtime.yaml` at the
    package root + `scanners/`) — the layout agents naturally scaffold. Binds `wallet_env` to the
    `${...}` the flat runtime already uses for its wallet, so render substitutes correctly; falls back
    to `<ID>_WALLET` when the runtime declares none (validate then flags the missing binding, rather
    than the deploy failing opaquely). The synthesized instance flows through validate/render/deploy
    identically to a declared one."""
    wallet_env = None
    try:
        doc = yaml.safe_load((pkg_dir / "runtime.yaml").read_text()) or {}
        wallet_ref = (doc.get("strategy") or {}).get("wallet") if isinstance(doc, dict) else None
        m = _VAR_RE.search(str(wallet_ref or ""))
        if m:
            wallet_env = m.group(1)
    except Exception:  # noqa — best-effort detection; validate catches a bad/absent binding
        pass
    if not wallet_env:
        wallet_env = re.sub(r"[^A-Za-z0-9]", "_", str(pkg_id or "")).upper().strip("_") + "_WALLET"
    return {"name": _DEFAULT_INSTANCE, "runtime": "runtime.yaml",
            "wallet_env": wallet_env, "funding_share": 1.0}


def load(pkg_dir) -> Package:
    """Parse strategy.yaml into a Package. Accepts a path or a bare id (resolved to strategies/<id>).
    Raises BadPackage if it can't be modelled at all."""
    pkg = resolve_pkg_dir(pkg_dir).resolve()
    man_path = pkg / "strategy.yaml"
    if not man_path.is_file():
        sid = Path(str(pkg_dir)).name
        raise BadPackage(f"{pkg_dir!r}: no strategy.yaml found (looked at {pkg_dir}, "
                         f"{strategies_root() / sid}, and strategies/{sid}) — "
                         f"pass a strategy id or package directory")
    try:
        man = yaml.safe_load(man_path.read_text())
    except yaml.YAMLError as e:
        raise BadPackage(f"strategy.yaml is not valid YAML: {e}")
    if not isinstance(man, dict):
        raise BadPackage("strategy.yaml did not parse to a mapping")
    if not man.get("id"):
        raise BadPackage("strategy.yaml: missing 'id'")
    if not isinstance(man.get("instances"), list) or not man["instances"]:
        # Accept a FLAT single-instance package — synthesize the canonical `main` instance when there
        # IS a root runtime.yaml to point it at. A package with neither instances nor a root
        # runtime.yaml is genuinely unusable.
        if (pkg / "runtime.yaml").is_file():
            man = dict(man)
            man["instances"] = [_flat_instance(pkg, man.get("id"))]
        else:
            raise BadPackage("strategy.yaml: 'instances' must be a non-empty list "
                             "(or ship a single flat runtime.yaml at the package root)")
    return Package(pkg, man)


def required_runtime(manifest):
    """The semver range a package declares under `requires: runtime:`, or None when it declares none."""
    req = manifest.get("requires") if isinstance(manifest, dict) else None
    spec = req.get("runtime") if isinstance(req, dict) else None
    return str(spec).strip() or None if spec is not None else None


_SEMVER = re.compile(r"v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?")
_COMPARATORS = {">=": operator.ge, ">": operator.gt, "<=": operator.le, "<": operator.lt, "=": operator.eq}


def _semver_key(text):
    """A sort key in semver 2.0 precedence, or None for text that is not x.y.z: a pre-release sorts below its
    release (3.0.493-canary.1 < 3.0.493 < 3.0.522-canary.1), its numeric identifiers numerically and below
    alphanumeric ones; build metadata never counts."""
    m = _SEMVER.fullmatch(str(text).strip())
    if not m:
        return None
    pre = m.group(4)
    return (*map(int, m.group(1, 2, 3)),
            (1,) if pre is None else (0, *((0, int(p), "") if p.isdigit() else (1, 0, p) for p in pre.split("."))))


def runtime_satisfies(version, spec):
    """Whether runtime `version` is in the range `spec` (comparators >=, >, <=, < or = joined by spaces, each
    of which must hold; a bare version means =), or None when either cannot be read here (^, ~, x, || and
    hyphen ranges included): unknown, never a verdict."""
    v = _semver_key(version)
    tokens = re.sub(r"(>=|<=|>|<|=)\s+", r"\1", str(spec)).split()
    bounds = [re.fullmatch(r"(>=|<=|>|<|=)?(.*)", t) for t in tokens]
    keys = [_semver_key(m.group(2)) for m in bounds]
    if v is None or not tokens or None in keys:
        return None
    return all(_COMPARATORS[m.group(1) or "="](v, k) for m, k in zip(bounds, keys))


def scanner_entrypoint(inst):
    """The file the runtime spawns for the instance's external scanner, or None when it has none."""
    es = inst.external_scanner
    if not es:
        return None
    return inst.runtime_path.parent / (es.get("path") or ".").lstrip("./") / es.get("entrypoint", "scan.py")


def missing_files(pkg: Package) -> list:
    """The files a start needs that this package lacks: each instance's runtime and scanner entrypoint."""
    gaps = []
    for inst in pkg.instances:
        tag = f"instance {inst.name or '?'}"
        if not inst.runtime_rel or inst.runtime_path is None or not inst.runtime_path.is_file():
            gaps.append(f"{tag}: runtime {inst.runtime_rel!r} not found")
            continue
        ep = scanner_entrypoint(inst)
        if ep is not None and not ep.is_file():
            gaps.append(f"{tag}: scanner entrypoint {ep.name!r} not found at {ep.parent}")
    return gaps


def validate(pkg: Package) -> list:
    """Return a list of consistency errors ([] == valid). Asserts the manifest ↔ runtime ↔
    package invariants deploy relies on, including the group/name linkage convention."""
    errs = []
    if pkg.id != pkg.dir.name:
        errs.append(f"id {pkg.id!r} != package dir {pkg.dir.name!r}")
    # The id is the attribution stamp: `deploy` writes it into `skillName` VERBATIM while the backend
    # stores it case-normalized, so a mixed-case id is stamped under one spelling and looked up under
    # another. Every reader then has to case-fold to find the wallet its own package created; one
    # canonical spelling is what makes that lookup trivial instead of a convention each consumer must
    # remember.
    #
    # Deliberately a VALIDATE error and not a `load` refusal: `close.py` loads a package to tear it
    # down, and a load that rejects mixed case would lock a package ALREADY deployed under one out of
    # the only command that returns its funds — the exact exposure the case-folded stamp match exists
    # to close. Refusing at validate stops the class where the stamp is minted (deploy, pre-money) and
    # leaves teardown reachable.
    if pkg.id and str(pkg.id) != str(pkg.id).lower():
        errs.append(f"id {str(pkg.id)!r} must be lowercase — set `id: {str(pkg.id).lower()}` in "
                    f"strategy.yaml and rename the package directory to match. The id is written "
                    f"into the wallet's `skillName` stamp verbatim and read back case-normalized, so "
                    f"a mixed-case id is stamped under one spelling and looked up under another")
    if not pkg.version:
        errs.append("missing version (single source for catalog + attribution)")

    seen_wallet_envs = set()
    for inst in pkg.instances:
        tag = f"instance {inst.name or '?'}"
        if not inst.name:
            errs.append(f"{tag}: missing name")
        if not inst.runtime_rel or inst.runtime_path is None or not inst.runtime_path.is_file():
            errs.append(f"{tag}: runtime {inst.runtime_rel!r} not found")
            continue
        if inst.runtime_doc is None:
            errs.append(f"{tag}: runtime {inst.runtime_rel!r} is not valid YAML")
            continue
        # linkage convention — messages are PRESCRIPTIVE (the exact value to set), since every model
        # in the bake-off tripped on `name: <id>` vs the required `<id>-<instance>`.
        if inst.group != pkg.id:
            errs.append(f"{tag}: set runtime `group: {pkg.id}` (found {inst.group!r})")
        expect_name = f"{pkg.id}-{inst.name}"
        if inst.runtime_name != expect_name:
            errs.append(f"{tag}: set runtime `name: {expect_name}` (found {inst.runtime_name!r})")
        # marginPct is a PERCENT in (0,100]; a value below 1 is the fraction slip (0.10 meant 10, 100x too
        # small). Refuse to fund it (author's validate_strategy flags it too; ops re-checks fetched packages).
        for kp, val in margin_fraction_offenders(inst.runtime_doc):
            errs.append(f"{tag}: `{kp}` must be a PERCENT in (0,100] — set {val * 100:g} (not {val})")
        for msg in inert_entry_stop_offenders(inst.runtime_doc):
            errs.append(f"{tag}: {msg}")
        # wallet binding — asked of the PARSED `strategy.wallet`, not of the file's text. A text
        # search passes on a recipe that pins an address while parking the token in some field
        # nothing reads, and deploy would then fund a fresh wallet and install the strategy, exit
        # engine included, against the pinned one. The runtime refuses that
        # (`E_VALIDATE_WALLET_UNBOUND`) off the same field; asking a weaker question here leaves
        # this validator green on exactly the bytes deploy rejects.
        expect_wallet = "${%s}" % inst.wallet_env
        if not inst.wallet_env:
            errs.append(f"{tag}: missing wallet_env")
        elif inst.wallet != expect_wallet:
            found = "no strategy.wallet" if inst.wallet is None else repr(inst.wallet)
            errs.append(
                f"{tag}: set runtime `strategy.wallet: \"{expect_wallet}\"` (found {found}) — deploy "
                f"substitutes the wallet it creates, so a literal address there funds one wallet and "
                f"trades another"
            )
        else:
            seen_wallet_envs.add(inst.wallet_env)
        # external scanner + entrypoint
        es = inst.external_scanner
        if not es:
            errs.append(f"{tag}: runtime has no external_scanner")
        else:
            ep = scanner_entrypoint(inst)
            if not ep.is_file():
                errs.append(f"{tag}: scanner entrypoint {ep.name!r} not found at {ep.parent}")
            # the runtime engine requires a non-empty signal_data_schema MAP on the external_scanner,
            # as a sibling of `inputs` (not nested inside it) — the other bake-off tripwire. Surface it
            # here, pre-funding, instead of at runtime-create after the wallet is already funded.
            sds = es.get("signal_data_schema")
            if not isinstance(sds, dict) or not sds:
                errs.append(f"{tag}: external_scanner needs a non-empty `signal_data_schema` map "
                            f"(a sibling of `inputs`, not nested inside it)")
        # Protection is not optional — a deployed strategy with no DSL exit runs every position naked
        # (the funded-but-no-DSL hole). Refuse to deploy it. (author's validate_strategy checks this too;
        # ops re-checks so a hand-edited or fetched package can't slip a naked strategy past deploy.)
        if not inst.has_dsl:
            errs.append(f"{tag}: runtime {inst.runtime_rel!r} has no DSL exit block "
                        f"(exit.dsl_preset / engine: dsl) — every deployed strategy must ship "
                        f"built-in protection")
        if inst.funding_share is None:
            errs.append(f"{tag}: missing funding_share")
        # llm actions need a model env declared
        if inst.needs_model and not pkg.model_env:
            errs.append(f"{tag}: decision_mode: llm but no defaults.decision_model_env declared")

    if len(pkg.instances) > 1 and len(seen_wallet_envs) < len(pkg.instances):
        errs.append("multi-instance strategy must declare a distinct wallet_env per instance")

    shares = [i.funding_share for i in pkg.instances if i.funding_share is not None]
    if shares and abs(sum(shares) - 1.0) > 1e-6:
        errs.append(f"funding_share must sum to 1.0 (got {sum(shares)})")

    # no bare @senpi/runtime anywhere in the package
    for f in pkg.dir.rglob("*"):
        if f.is_file() and f.suffix in (".py", ".yaml", ".yml", ".md", ".json"):
            t = f.read_text(errors="ignore")
            if "@senpi/runtime" in t.replace("@senpi-ai/runtime", ""):
                errs.append(f"{f.relative_to(pkg.dir)}: contains '@senpi/runtime' (use '@senpi-ai/runtime')")
                break
    return errs
