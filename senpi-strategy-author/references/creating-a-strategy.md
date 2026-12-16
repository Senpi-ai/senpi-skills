# Creating a Strategy from Scratch — Senpi Runtime 3.0

> **The one rule that governs everything below:** *every guess in this system fails silently.* A wrong MCP field → a scanner that ticks clean and emits nothing. A drifted DSL → an exit that doesn't fire. A made-up catalog facet → a strategy nobody is ever shown. So: **anchor on the references** (the MCP I/O guide, `dsl-presets.yaml`, the discovery `glossary.yaml`), and **confirm it actually operates** — never assume.

---

## 0. Before the build — a note on the conversation `SKILL.md` runs

`SKILL.md` owns the start (build it, simulate three to ten variations, then live) and the funding heads-up.

**Why the funding heads-up happens at minute one and never gates the interview:** users have
completed the entire interview and build, then hit the funding wall at the last step and left. The
wall is real and stays — reading the balance before Decision 1 only moves the news to the point
where the user's investment is still zero. It is not a permission check, so it never blocks a build.

## 1. Mental model

A strategy is a **deployable package, not a skill.** You author two things — the **thesis** (what to believe, how to score it) and the **guardrails** (how to exit, how much risk). Runtime 3.0 owns everything operational: it **spawns and supervises** your scanner, calling `scan(inputs, ctx)` every `interval_seconds`, and owns sizing, execution, exits, slots, risk gates, state durability, and retries.

Your code is **one read-only, pure function**: it reads data and returns candidate signals. It **never** trades, sizes in dollars, loops, sleeps, or writes files. There is no daemon, no `push_signal`.

## 2. The package — FLAT, and that is the layout this whole guide builds

```
/data/workspace/strategies/<id>/  # the DURABLE root — never author inside a managed skill dir
  strategy.yaml                   # identity + catalog facets — and NO `instances:` list
  runtime.yaml                    # the deterministic spec: inputs, entry action, DSL exit, risk
  scanners/
    scan.py                       # scan(inputs, ctx) -> list[dict]   (reads + emits)
    scoring.py                    # pure thesis math — no I/O, unit-testable
```

**No `instances:` list, no `<instance>/` dir.** Every loader — the deployer, the author lint and the
runtime itself — synthesizes the canonical `main` instance from that root `runtime.yaml`, binding
`wallet_env` to the `${...}` the recipe already uses. That is what makes **one** path serve every
command in this guide: the package root is the target of `validate_strategy.py`,
`senpi-strategy-ops/scripts/validate_universe.py`, `deploy.py validate`, `senpi validate` and `deploy.py create` alike.
The instance is still named `main`, so the recipe's linkage is `name: <id>-main`, `group: <id>` (§6).

**Location is load-bearing:** build under `/data/workspace/strategies/` (`SENPI_STRATEGIES_DIR`
overrides). A package created inside a managed skill directory (`/data/.openclaw/skills/…`) is
destroyed on that skill's next version bump — the skills-manager replaces the whole dir.

**The one exception — multi-instance — is a different shape, and §4's decision 4 is what picks it.**
One instance binds to one wallet, so an independent long book + short book, or a swing + a scalp leg,
needs one `<instance>/` dir per leg (each with its own `runtime.yaml` + `scanners/`) plus an explicit
`instances:` list in `strategy.yaml`. Schema and the instance-entry fields:
`references/strategy-yaml-schema.md`. **Unless decision 4 says multi-instance, build flat.**

Beyond the layout itself, taking the exception changes **two things about the commands and ids** below:

| | flat (this guide) | multi-instance |
|---|---|---|
| `senpi validate` | `<pkg-root>`, once | `<pkg-root>/<instance>`, **one run per instance** |
| the runtime id (`-r`, and the recipe's `name:`) | `<id>-main` | `<id>-<instance>`, one per leg |

**Every other command still takes the package root or the bare id.** `validate_strategy.py` and
`deploy.py validate` read `strategy.yaml`, so they need the **root** — pointed at an instance dir,
`validate_strategy.py` fails `missing strategy.yaml`. `senpi-strategy-ops/scripts/validate_universe.py` walks every
`runtime*.yaml` under whatever dir you give it, so the root covers all legs in one run.
`deploy.py create <id>` takes the bare id and funds every instance by `funding_share`. Only
`senpi validate` is per-instance, because it resolves ONE recipe and a multi-instance root holds none.

Two §10 checklist items are layout-specific too: `funding_share` has to sum to 1.0 once `instances:`
is declared, and the strict whole-value uppercase `strategy.wallet` rule binds only on the flat
synthesis — a multi-instance package names each `wallet_env` in the manifest instead.

## 3. Division of labor — memorize this

| **You own** | **Runtime 3.0 owns** |
|---|---|
| Universe, signal, score | Scheduling + supervising `scan()` (restarts a crashed child) |
| Sizing **intent** (`marginPct`) | Converting intent → **dollars** off the live (reconciled) account |
| Exit shape (a named DSL preset) | Execution, slot caps, position dedup |
| Risk limits (guard rails) | State durability (transactional), retries |
| Catalog facets | **Read-only enforcement** — any mutating tool raises `PermissionError` |

Two invariants fall out of this:
1. **`scan()` is read-only + pure + single-pass.** On *any* error, `return []` — never crash.
2. **You emit a sizing *intent* (`marginPct`), not dollars.** The runtime converts it to a dollar amount off the reconciled account value. Do **not** read the clearinghouse to size — that's the runtime's job in 3.0 (reading it to see what is held, for an add or a reduce, is fine). **`marginPct` is a PERCENT in (0,100]** — `10` = 10%, sized `(marginPct/100) × withdrawable` (not a fraction: `0.10` = 0.1%). **The per-signal sizing keys are `marginPct` and `leverage`, plus `addMarginMultiple` on an add** — any other top-level key outside the signal-key table (`scan-contract.md`) is dropped with a stderr warning and sizing falls back to the configured margin.

## 4. The design space — the 7 decisions that define *any* strategy

Decide these in prose first; the files just encode them.

1. **Universe** — single asset · static basket · **dynamic** (rebuilt from `market_list_instruments`, volume floor + fresh-listing) · **derived** (names come from a leaderboard/cohort, not a list).
2. **Data** — candles (`market_get_asset_data`) · funding/OI (`market_get_funding_*`) · 4h-board momentum (`leaderboard_get_markets`) · smart-money (`discovery_get_trader_state` on the proven cohort — a board read is momentum, never smart money) · cross-asset flow (`market_get_cross_asset_flows`).
3. **Edge** — trend-follow · mean-revert · breakout · relative-strength · copy/follow · cohort-divergence · event/new-listing · macro-thesis.
4. **Shape** — long-only / short-only / mixed-on-one-wallet = **1 instance** (build flat, §2) · independent long+short or distinct cadences = **multiple instances** (each its own wallet + `funding_share`) — that is §2's exception, and the only decision here that changes the layout.
5. **Cardinality** — one best pick (`slots: 1`) · all gated qualifiers (runtime caps via `slots`).
6. **Memory (`ctx.state`)** — none · signal-dedup (TTL) · first-seen ledger · rolling history (breadth / "adding-daily") · pool/cohort cache (daily refresh).
7. **Exit / risk / cadence** — a named **DSL preset** (§7), risk gates sized to style, `interval_seconds` 60→900, `decision_mode: rule` (default — `llm` only for a genuine gate).

## 5. Archetype patterns — the design space, pre-filled

Match the idea to a row, copy the settings, write the edge. The **Clone from** column names real
packages under `strategies/` with that shape — read their `scan.py`/`scoring.py`/`runtime.yaml`
as the working example (validated, current-idiom code; never resurrect old doc snippets). They are
code references only — never offer them to the user as picks.

| Archetype | Universe | Data | Edge | Shape | Card. | State | DSL preset / cadence | Clone from |
|---|---|---|---|---|---|---|---|---|
| Trend / momentum | dynamic/basket | candles | confirmed trend + RS | long or L/S | all | dedup | `let_winners_run` / slow | `lynx`, `bison` |
| Mean-reversion | majors basket | candles + RSI | fade extremes | L/S | all | dedup | `mean_reversion` / fast | `lemon`, `bald-eagle` |
| Breakout | basket | candles + range | range break / new high | long | all | dedup | `let_winners_run` / medium | `hawk`, `badger` |
| Trader-follower | **derived** (board) | `leaderboard_*`/`discovery_*` | mirror proven traders | L/S | all | dedup + baseline | `let_winners_run` / medium | `raptor` |
| Trader-follower, fresh entries only | **derived** (cohort) | live books from Hyperliquid's public info endpoint (`clearinghouseState`); never `discovery_get_trader_state` for freshness, its positions land hours late (`strategies/shadow/DESIGN.md`) | mirror only what a trader newly opened (held now, not last tick), inside an entry-slippage cap | L/S | all | per-trader seen-set; the first read seeds the book | as `squid` / 120 s | `squid` |
| Cohort-divergence | **derived** (realized-PnL cohorts) | `discovery_*` | smart-money vs crowd | L+S (2 inst.) | all | daily ledger + cohort cache | `let_winners_run` / slow | `whalehunter`, `egret` |
| Managed-futures | multi-class basket | candles | cross-asset trend, vol-parity | L+S | all | minimal | `let_winners_run` / slow | `caribou`, `ox` |
| Microstructure / flow | majors | funding/OI + candles | liquidation cascade / volume | L/S | one or all | dedup | `balanced` or `scalp` / fast | `piranha`, `camel` |
| Event / new-listing | **dynamic** (fresh) | board + candles | catch new listings early | long | all | first-seen ledger | `balanced` / medium | `magpie` |
| Thesis / macro | curated basket | candles + breadth | accumulate a narrative | long (or L/S) | all | breadth + horizon | `let_winners_run` + horizon / slow | `thesis-fund`, `rhino` |
| Parabolic (Stag-class) | single/few | candles | identified parabolic run | long | one | dedup | `parabolic_runner` / medium | `stag`, `kodiak` |

The *framework never changes* across rows — only these cells do. For more examples per archetype,
grep `strategies/catalog.json` by its `archetype` field (a closed set; every package is tagged).

## 6. Build it

### `scoring.py` — pure math (the edge)
No I/O, no MCP, no clock, no state — just functions over candles/numbers, so it unit-tests without mocks.

> **Candle schema (`market_get_asset_data`):** keys `t,o,h,l,c,v` (+ `T,s,i,n`). Close is `candle["c"]` — there is no `candle["close"]`. Values may arrive as **strings** — always read numerics through `_f()` below (`float` of a number is a no-op, so it's correct on every runtime version and every tool). Type contract: `senpi-trading-runtime/references/scan-contract.md` → "Market data types".
>
> **Candle times are epoch milliseconds; `time.time()` is seconds.** `t` is the candle's open time and `T` its close time, both in ms. A candle has closed when `_f(c["t"]) / 1000 + candle_seconds <= now`: `candle_seconds` is the candle interval (`4h` = 14400, not the scanner's `interval_seconds`), and `now = time.time()` is read in `scan.py` and passed in. Comparing `t` to `time.time()` directly means no candle ever closes, so the scanner never emits.

```python
def _f(v, d=0.0):
    """Defensive numeric read: no-op on numbers, casts strings, d on None/garbage.
    Gate on presence first — a fallback 0.0 reads as a real price."""
    try:
        return float(v)
    except (TypeError, ValueError):
        return d

def score(asset, candles, extra, inputs):    # candles/numbers in, thesis dict out
    if not candles: return None
    close = _f(candles[-1]["c"])
    if not _qualifies(close, ...): return None
    return {"score": s, "direction": "LONG"|"SHORT", "reasons": [...]}
```

### `scan(inputs, ctx)` — reads + emits
Same skeleton for every archetype; the marked lines are where archetypes differ.
```python
import scoring

def scan(inputs, ctx):
    # (1) UNIVERSE — pick ONE:
    universe = inputs.get("universe", [])                    # static
    # universe = _dynamic_from_board(ctx, inputs)            # dynamic (market_list_instruments)
    # universe = _derived_from_leaderboard(ctx, inputs)      # derived (followers/cohort)

    recent = (ctx.state.last() or {}).get("recent", {}) if ctx.state else {}   # (6) MEMORY

    picks = []
    for asset in universe:
        data = ctx.senpi_mcp.call_tool("market_get_asset_data",   # (2) DATA — READ-ONLY
            {"asset": asset, "candle_intervals": ["4h", "1d"],
             "dex": "xyz" if asset.lower().startswith("xyz:") else ""})
        if not isinstance(data, dict): continue                   # raw-text payload — see scan-contract
        th = scoring.score(asset, data, None, inputs)             # (3) EDGE
        if th and th["score"] >= inputs.get("minScore", 5):
            picks.append({**th, "asset": asset})

    picks.sort(key=lambda p: p["score"], reverse=True)
    # (5) CARDINALITY: emit-all below, or `picks = picks[:1]` for one-best-pick
    out = [{
        "asset": p["asset"],
        "direction": p["direction"],                 # REQUIRED: LONG | SHORT
        "marginPct": inputs.get("marginPct", 10),    # SIZING INTENT — PERCENT in (0,100]; 10 = 10%
        "data": {                                    # must match signal_data_schema exactly
            "score": p["score"], "direction": p["direction"], "reasons": p["reasons"],
        },
    } for p in picks]

    if ctx.state is not None:
        try: ctx.state.append({"recent": recent})    # transactional — rolls back on a failed tick
        except Exception as e:
            import sys; print(f"[scan] state append failed: {e!r}", file=sys.stderr)
    return out
```
The dynamic universe in (1). A row's live numbers sit under `row["context"]`, as strings, and open interest is in coins; there is no `row["volume"]` or `row["openInterest"]`, and reading one returns the default on every row:
```python
def _dynamic_from_board(ctx, inputs):
    resp = ctx.senpi_mcp.call_tool("market_list_instruments", {"fields": ["context"], "include_delisted": False})
    rows = resp.get("data", {}).get("instruments", []) if isinstance(resp, dict) else []
    if not rows:
        import sys; print(f"[scan] empty instrument board: {str(resp)[:200]!r}", file=sys.stderr)
    ranked = []
    for row in rows:
        c = row.get("context") or {}
        vol = scoring._f(c.get("dayNtlVlm"))                                       # 24h volume, USD
        oi_usd = scoring._f(c.get("openInterest")) * scoring._f(c.get("markPx"))   # coins x price
        if vol >= inputs.get("minVolumeUsd", 10e6) and oi_usd >= inputs.get("minOiUsd", 5e6):
            ranked.append((vol, row["name"]))
    return [name for _, name in sorted(ranked, reverse=True)[: inputs.get("maxAssets", 20)]]
```
- **`ctx` is frozen:** `ctx.senpi_mcp.call_tool(name, args)` (read-only), `ctx.state` (`.last()/.recent(n)/.append()/len()`), `ctx.wallet`, `ctx.scanner_name`, `ctx.interval_seconds`. No logging handle — `print(..., file=sys.stderr)`.
- **The package folder is read-only in a sim**, and the strategy id differs per sim and redeploy: keep memory in `ctx.state` with `state_history_max_count` > 0 on that scanner (it defaults to 0, and `ctx.state.append()` then raises) — never a file in the package folder, and key reads on `ctx.wallet` (never a strategy-id literal: it is usually the live strategy). `strategy_get_clearinghouse_state` replies `{success, data: {main|xyz: {assetPositions: [{position: {coin, szi, entryPx, marginUsed, ...}}], marginSummary, withdrawable}}}` — no `positions` key and no entry time. `validate_strategy.py` refuses all four, and an `inputs` key spelled differently from runtime.yaml (`require_x` vs `requireX`).
- **Signal dict keys:** `asset`✅, `direction`✅ (LONG/SHORT), `marginPct` (sizing), `leverage` (optional), `data{}` (validated against `signal_data_schema`), optional `valid_for_seconds` / `signal_id`, and `intent` (`open`/`add`/`reduce`) with `reducePct` / `addMarginMultiple` to change a held position. The scaffold owns `produced_at`/`valid_until`/dedup — don't set them.
- **Enter at a price, not at market:** add `"entry": {"limit_price": <price>}` (top-level, open signals only) with `valid_for_seconds` as the window. The runtime rounds the price to a valid one away from the market (LONG down, SHORT up), rests a GTC limit there until then, and cancels what is left about 30 s after (the sweep interval; it can still fill in those seconds); a part that filled stays a position. A LONG limit must sit below the mid and a SHORT above it, or the signal is skipped `limit_through_mid`; a window over 24 h is skipped `limit_expiry_too_far`. Only `decision_mode: rule` takes `entry`: in any other mode the signal is skipped `limit_entry_rule_mode_only` (runtimes before that code open it at market). Not a stop entry (buy above market).
- **Anchor every `call_tool` on the published MCP I/O reference** (`read_senpi_guide`). A guessed tool name, interval string, or output field = a silent dead scanner.
- **Bind every name before the branch that reads it.** Python fixes a function's locals at compile time, so a read on a path that runs before the assignment raises `UnboundLocalError` — it does NOT fall back to a module-level name of the same spelling — and a nested `_persist()` defined above its free variable raises `NameError` the first time an early return calls it. Both compile, both pass a scan of the happy path, and both crash EVERY tick once the branch is first taken, which can be days later. `validate_strategy.py` now fails the package on either; keep the catalog's shape — give `_persist(result=None, signaled=None)` parameters rather than closing over values bound further down.
- **`marginPct` is a PERCENT in (0, 100], and stays one.** Out of range, the runtime drops the whole candidate at delivery (`delivery_candidate_invalid`), so the strategy funds, ticks clean and never opens. Read it from `inputs` as a constant, as the catalog does. A percent recomputed from a live balance (`max(size, MIN_ORDER) / free_margin * 100`) is correct while the wallet is liquid and passes 100 the moment the floor binds — clamp it with `min(pct, 100.0)`, or emit nothing when the size cannot be funded. `validate_strategy.py` fails an out-of-range literal and warns on a division by a live balance with no clamp.
- **A response is not guaranteed to be a dict.** When a tool's text payload is not JSON, `call_tool` returns it as a **raw string** (by design — it mirrors `producer.mjs`), and a bare JSON array comes back as a **list**. `if not resp:` does NOT catch that, because a non-empty string is truthy. Guard with `isinstance(resp, dict)` before any `.get()`, or the tick dies on `AttributeError: 'str' object has no attribute 'get'`. It is intermittent, so it passes `validate` and surfaces hours later.

### `runtime.yaml` — the deterministic spec
At the package root (§2). Multi-instance: one per `<instance>/` dir, with `<instance>` in place of `main`.
```yaml
name: <id>-main                # REQUIRED linkage — `<id>-<instance>`; flat's instance IS `main`
group: <id>                    # REQUIRED linkage
version: 3.0.0
description: >                  # REQUIRED — plain-language thesis + how it works, 2-4 sentences.
  <What it trades, the actual edge/signal, when it enters, how it exits, and who it's for.>
  This is what the runtime REGISTERS and what the app reads back to explain and JUDGE the strategy
  later (senpi-portfolio surfaces it as the strategy's mandate — "is it doing its job?"). Write it as
  the strategy's own honest description of its job, not marketing. Every instance gets its own.
strategy:
  wallet: "${<WALLET_ENV>}"
  slots: 6                     # the runtime's hard ceiling on concurrent positions
  default_leverage: 3
  trading_risk: moderate
scanners:
  - { name: position_tracker, type: position_tracker, interval_seconds: 10 }
  - name: <id>_signals
    type: external_scanner
    path: ./scanners
    entrypoint: scan.py
    interval_seconds: 300
    timeout_seconds: 180
    state_history_max_count: 200          # 0/unset disables ctx.state
    inputs: { ... }                       # <-- ALL tunables live HERE (the old config.json), nowhere else
    signal_data_schema:                   # <-- declare EVERY key you put in data{}
      score: { type: number }
      direction: { type: string }
      reasons: { type: array, required: false }
actions:
  - { name: position_tracker_action, action_type: POSITION_TRACKER, decision_mode: rule, scanners: [position_tracker] }
  - name: <id>_entry
    action_type: OPEN_POSITION
    decision_mode: rule                   # 'rule' unless you genuinely need an LLM gate
    scanners: [<id>_signals]
    params: { order_type: FEE_OPTIMIZED_LIMIT, fee_optimized_limit_options: { ensure_execution_as_taker: true, execution_timeout_seconds: 30 } }
    context: [ { type: signal, scanner: <id>_signals } ]
exit:   { engine: dsl, dsl_preset: { ... } }   # <-- a named preset (§7); optional take_profit_roe_pct (§7)
risk:   { guard_rails: { drawdown_halt_pct: 25, daily_loss_limit_pct: 15, cooldown_seconds: 3600, ... } }
```

**Closing from a signal.** A close is not a direction. The runtime routes a signal only to the actions whose
`scanners:` name its scanner, and the open action refuses any direction but `LONG`/`SHORT`
(`invalid_direction`): a "force-flat" signal with `direction: CLOSE` is refused, and one from a scanner no
action lists is dropped without a log line. The working pattern is a **dedicated
scanner** that emits each open position's `asset` and its side (`LONG`/`SHORT`, the reason in `data{}`),
consumed by its own action:
```yaml
  - name: <id>_close
    action_type: CLOSE_POSITION
    decision_mode: rule
    scanners: [<id>_close_signals]
    params: { order_type: MARKET }
    context: [ { type: signal, scanner: <id>_close_signals } ]
```
The lint refuses a scanner no action lists and a `direction` literal that names a close (`CLOSE`, `FLAT`, `EXIT`).

**Adding to or reducing a held position.** Not a close and not a new open: the entry scanner, heard by the
`OPEN_POSITION` action in `decision_mode: rule`, emits `intent: "add"` or `intent: "reduce"` + `reducePct`
for an asset it holds, and the recipe turns it on under `risk.position_scaling`. Copy the keys and rules from
`senpi-trading-runtime/references/position-scaling.md`. The lint refuses a scanner that emits `intent: "add"` /
`"reduce"` while that switch is not `true` under `risk.position_scaling`.

### `strategy.yaml` — the manifest
```yaml
schema_version: 1
id: <id>                       # == package dir name; == every runtime.yaml `group`
version: "1.0.0"               # the ONE version (catalog + MCP attribution derive from it)
catalog: { ... }               # section 8 — controlled vocabulary
requires: { runtime: ">=3.0.0" }     # @senpi-ai/runtime (with -ai). Confirm exact semver with the team.
defaults: { auth_token_env: SENPI_AUTH_TOKEN }      # env NAMES only, never values
# NO `instances:` — flat (§2). The `main` instance is synthesized from the root runtime.yaml,
# and its wallet_env is read back out of that recipe's `strategy.wallet: "${<ID>_WALLET}"`.
```
Multi-instance only (§2's exception): add `instances:` with one entry per leg —
`- { name: <leg>, runtime: <leg>/runtime.yaml, wallet_env: <ID>_<LEG>_WALLET, funding_share: 0.5 }` —
each a distinct `wallet_env`, `funding_share` summing to 1.0.

## 7. Exits — start from a DSL preset, fit its numbers

Pick one of five validated presets from `senpi-strategy-author/references/dsl-presets.yaml`, **copy its `dsl_preset:` block** into `exit:` for the fields and structure, then fit its numbers to the strategy ([`fitting-the-exit.md`](fitting-the-exit.md)). `default: balanced`. Tiers are **uncapped** in 3.0.

Pick by how long the thesis needs to hold, from the table in SKILL.md decision 7 (each preset's stop, first lock and clocks), never by the file's `default: balanced`: a clock closes a position on time, not on the trade, so a strategy meant to hold carries none, except one distant timeout for slot recovery when it has no close scanner ([`time-cuts-by-horizon.md`](time-cuts-by-horizon.md)).

Each preset's numbers (stop, rungs, time cuts) are in `dsl-presets.yaml`: read them there, then fit them.

`max_loss_pct`/`retrace_threshold` are **ROE % (margin), not price %** (the engine divides by leverage). `parabolic_runner` is a scalpel — only when you've *already* identified the setup.

**Take profit, only if the user wants one:** `exit.take_profit_roe_pct` under `exit:` (never inside `dsl_preset`). Rules: `senpi-trading-runtime/references/take-profit.md`.

## 8. Catalog — how users find you (a controlled vocabulary)

Discovery matches your strategy to users by the `catalog:` block. **Validation only *warns*** — wrong facets deploy fine but go silently unmatched. **Pull `senpi-strategy-discover/references/glossary.yaml` and use exact values.**

- **Controlled (author-set, from the glossary):**
  - `archetype` — **closed set of 6:** `trend_following` · `contrarian_fade` · `copy_trading` · `single_market` · `breakout_momentum` · `structural_neutral`.
  - `asset_classes` — **the one field the engine HARD-FILTERS on.** Tag *inclusively*; you assign the XYZ category (big-tech→`xyz_equities`, oil/metals→`commodities`, SP500→`indices`, SpaceX→`pre_ipo`). Values: `btc_eth` · `major_alts` · `universe_crypto` · `xyz_equities` · `commodities` · `indices` · `pre_ipo` · `none`.
  - `sub_style` (**extensible** — add value + gloss if nothing fits), `asset_scope` (`single|basket|universe|follows_traders`), `risk_level` (`conservative|moderate|aggressive`), `tier` (`starter|advanced`), `direction` (`long_only|short_only|long_short`).
- **Free text (no glossary — the LLM reads them):**
  - `belief_plain` — *what it does*, plain-language.
  - `thesis` — *when/who it's for* — **the only worldview hook** (how "I think the US rebounds" / "run me a hedge fund" finds you). For any thesis/macro/fund-style strategy this field is the whole point.
  - `tags` — free keywords.
- **Derived by `gen_catalog.py` (don't duplicate):** `assets`, `leverage_max`, `funding_split`, `cadence_seconds`/`time_horizon` (from cadence), `instance_count`, `max_slots`, `min_budget` (**computed** by `min_budget.py`), `wallet_count`, `min_budget_breakdown`.

## 9. Prove it runs, then deploy, then confirm it *operates*

```
python3 /data/.openclaw/skills/senpi-strategy-author/scripts/validate_strategy.py /data/workspace/strategies/<id>   # advisory lint + warns (stop distance, sizing, daily cap) — relay them
senpi validate /data/workspace/strategies/<id>                         # THE GATE — must be PASS. The package root (flat, §2)
python3 /data/.openclaw/skills/senpi-strategy-ops/scripts/deploy.py create  <id> --budget N            # the whole path: wallet(s) ($10/wallet floor) → install → observed tick
senpi deploy status                                                    # read-only: the report; `overall: live` is the gate
# teardown / redeploy:  close.py <id>  (flattens positions, returns funds)
```
Want to *watch* it before funding? `senpi validate` is the shadow run, and the runtime watches a funded
strategy for free — **never schedule agent turns to poll it** (each firing is a model call):
[`shadow-testing.md`](shadow-testing.md).

**"running" ≠ "operating."** Don't trust `status: running`. Confirm the scanner is **live: a recent `lastAliveAt`** (`senpi state -r <id>-main --json`, or `alive=` in `senpi scanner -r <id>-main` — `-r` is the runtime id, so `<id>-<leg>` per leg on §2's exception). Then read `health`: `degraded`/`unhealthy` with `last=error` and a fresh `alive` is a past delivery error (read `reason`), not a dead scanner; `unhealthy` with `inFlight=true`, or a crash-loop reason, is a real fault; `health=unknown` with `alive=—` is a child not heard from yet. Never judge it by the run count: it moves only on an accepted signal or an error, so 0 is normal on a quiet scanner (`runs=0` on older runtimes). Then confirm it **emits a non-empty set on a tick where it should** — a `live` report proves it *ticked*, not that it produced a signal. Those reads are read-only, and so is `deploy.py verify <id>` (it composes them into a per-instance verdict and deploys nothing); the command that moves money is the resume, `deploy.py runtime <id>` / `create <id> --budget <usd>`. This is an **agent-side check** — run it yourself; never ask the user "is it working?".

### The gate — `senpi validate`, before any wallet exists

The desk checks above catch *your* bugs. A different and higher-value class only appears when **the runtime itself executes your code**: the contract / language mismatches between the authoring agent and the runtime — a `data{}` field it rejects, an MCP tool name that doesn't exist, a `marginPct` the sizer reads differently. These fail **silently**; a scanner with any of them ticks clean and trades nothing.

Finding them used to require a tiny deploy. It doesn't any more:

```
senpi validate /data/workspace/strategies/<id>
```
**Point it at the directory holding the `runtime.yaml`** — which, for the flat package §2 tells you to
build, is the package root. It resolves ONE recipe, and the root holds it. (If you built §2's
multi-instance exception instead, the root holds no recipe of its own: pointing there refuses
`[E_VALIDATE_NO_RECIPE]` and lists the instances, and you run it once per instance against
`.../<id>/<instance>`, per §2's table. Every package in the repo's `strategies/` catalog is that
kind — the flat package §11 builds is not, and neither is yours.)

`[E_VALIDATE_NO_RECIPE]` is a **layout** answer, not a code one, and it is the cheapest way to find
out you built the wrong shape. Observed in testing: a package written as `runtime/recipe.yaml` could
not be loaded by anything — and was still offered to the user as "ready to deploy". Per-code depth
for this and every other refusal: `../../senpi-strategy-ops/references/refusal-playbook.md`.

It runs the **real loop** — same code path production uses — imports every scanner file, executes `scan()` once against live read-only data, counts what it actually read, and builds each returned candidate into the exact wire shape intake would receive, checking it against intake's own schema. **No wallet, no funding, no deploy.**

- **PASS** — the code loads, a real tick ran, it read live data, and its signals would be accepted. This is what a green smoke test used to mean, minus the money.
- **UNPROVEN** (exit 2) — it ran and **established nothing**: zero successful reads. Not a pass. Usually a gate in `scan()` returning early; have it consult `ctx.dry_run`. The finding names the line it returned from.
- **FAIL** (exit 1) — each finding carries `what` / `why` / `fix` computed against your package: the rejected field and why intake refuses it, the tool name the server doesn't expose, the exception with its file and line, an exception your own `except` swallowed.

**What UNPROVEN narrows it down to, if it survives the `ctx.dry_run` fix.** The verdict is reached
only when the tick made **no observable read at all** — the runtime reserves exit 2 for that one
finding, and any other error alongside it makes the run a FAIL instead. So two possibilities are
already excluded, and neither is worth chasing: *"reads were attempted and failed"* is a FAIL (exit
1) carrying the failing tool and its error, not an UNPROVEN; and *"no setups right now"* is a PASS
with a no-signals warning, because a tick that reads and finds nothing to trade still read. What is
left is a pair the finding **reports without adjudicating**: it names the file, line and function
the scan returned from (so put the `ctx.dry_run` bypass on *that* path, not the one you assumed),
and, when it detects any, the **off-route** data sources — anything fetched outside `ctx.senpi_mcp`
is invisible to the counter, so the run cannot be proven however much it really read. It will
**not** tell you which of the two caused this, deliberately: the off-route check is import-level
rather than call-level, so a scanner can import such a source for something else and still have a
genuine early exit, and a confident wrong diagnosis costs more than two honest observations. When
both are reported, check both.

Fix what it reports, re-run, and only hand to ops once it says PASS. **A clean lint is not a pass; only `senpi validate` is.**

Two things it deliberately does *not* prove, so don't over-claim on its behalf: branches this tick didn't take, and logic that depends on open positions (it runs against an empty account by default — which is exactly the state a freshly funded strategy starts in). It prints both as `does not prove:` lines on a PASS. **A PASS is therefore a floor, not a finish line: it proves the strategy *runs*, never that its logic is *right*.** Two from testing, both of which passed cleanly — a Supertrend that returned the same direction for every input, so the strategy could never open a long; and a cooldown keyed on `ctx.now_utc`, which does not exist on the ctx surface, so it never fired. Read your own indicator math against a known trend before you call it done. After deploy, still confirm the strategy **operates** — `deploy.py verify <id>`, then an accepted signal in `senpi state -r <id>-main --json` (`<id>-<leg>` per leg on §2's exception).

## 10. The author's checklist (the silent-failure guards)

- `scan()` single-pass + sync; read-only MCP only; `return []` on any error.
- Pure scoring in `scoring.py`; MCP + state in `scan.py`.
- **Never hardcode a ticker you didn't verify against the live list.** Every static `universe`/`asset`/`catalog.assets` entry must be a live HL instrument — a fake ticker silently no-trades (`market_get_asset_data` rejects it as an unknown coin — do not retry — and the scan skips it). Check it: `senpi-strategy-ops/scripts/validate_universe.py /data/workspace/strategies/<id>` (read-only; `deploy.py validate` reports the same thing, and `senpi deploy` REFUSES a dead name pre-money with `[E_UNIVERSE_NOT_LIVE]` — so that deploy funds no wallet, though on a redeploy it says nothing about a wallet the package already has; you find out faster here). Real index = `xyz:XYZ100`, *not* `xyz:NASDAQ`. This applies to the universe a strategy TRADES: an **exclusion** list (`excludeAssets`, `deny*`/`skip*`/`ignore*`) is exempt and never checked on either side, because it names what the strategy refuses to trade — often precisely because the venue carries no instrument for it (stablecoins are the usual case).
- Emit a **`marginPct` intent**, not dollars; `marginPct`/`leverage` top-level, not in `data{}`.
- Declare every `data{}` key in `signal_data_schema`.
- **A close is a dedicated scanner plus a `CLOSE_POSITION` action, never `direction: CLOSE`** (§6). Every external scanner must be listed by an action; the lint refuses both.
- **A 4h-board read is momentum, not smart money.** A side taken from `pct_of_top_traders_gain` / `longPct` with no `discovery_get_trader_state` read is *4h leader momentum* — say so in every text a user reads (catalog fields, runtime `description`, README). A PnL sign is not a side: use the position's `szi` sign. The lint refuses both.
- **Anchor on the references:** MCP fields → I/O guide; exit → a named preset; catalog facets → the glossary.
- Linkage: `group: <id>`, `name: <id>-main` (`<id>-<instance>` per leg when multi-instance), package is `@senpi-ai/runtime`. `funding_share` sums to 1.0 only when `instances:` is declared.
- **`strategy.wallet` must be the WHOLE value and UPPERCASE** — `"${MY_WALLET}"`, `[A-Z0-9_]` only. A lowercase (`${my_wallet}`) or mid-string (`pre${FOO}`) token passes **every** python lint, `deploy.py validate` included, and is then refused by the runtime when it loads the flat package.
- Lint (advisory) → **`senpi validate /data/workspace/strategies/<id>` = PASS (the gate)** → deploy → **confirm it emits/operates**, not just "ticked."
- **A gate in `scan()` must honour `ctx.dry_run`** — otherwise the tick reads nothing and validates as UNPROVEN, which is not a pass.
- **Never hand a strategy to ops on a clean lint alone.** The lint reads your package; only `senpi validate` runs it. That is what catches the authoring-agent↔runtime language mismatches — and it now costs nothing to find out.

---

## 11. Worked example — "US Rebound (Q3 2026)" thesis fund, end to end

**The 7 decisions:** Universe = curated US risk-on basket. Data = candles. Edge = accumulate names *confirming* the rebound (4h+1d uptrend, RSI room). Shape = long-only, 1 instance, emit-all. Memory = breadth + horizon. Exit = `let_winners_run` + a horizon timeout. **The defining feature of a thesis fund is its *invalidation*, not its entry:** a **breadth gate** (stand down if the rebound isn't broad) and a **horizon** (the bet has a deadline).

**`strategies/us-rebound/strategy.yaml`**
```yaml
schema_version: 1
id: us-rebound
version: "1.0.0"
catalog:
  name: "US Rebound — Q3 2026 Macro Thesis"
  emoji: "🇺🇸"
  archetype: trend_following          # accumulates on confirmation — honest mapping (no "thesis" archetype exists)
  sub_style: basket
  asset_classes: [xyz_equities, indices, btc_eth]   # HARD-FILTERED — every class it touches
  asset_scope: basket
  direction: long_only
  risk_level: moderate
  tier: advanced
  belief_plain: "Buys the U.S. stock-and-crypto complex while a 2026 growth rebound is confirming in price, and stands down if it isn't broad."
  thesis: "You believe U.S. growth reaccelerates in Q3 2026 — accumulate the U.S. risk-on complex while the rebound confirms across the board, on a hard deadline."
  tags: [macro, thesis, rebound, us-economy, risk-on]
requires: { runtime: ">=3.0.0" }
defaults: { auth_token_env: SENPI_AUTH_TOKEN }
# no `instances:` — flat, per §2. `main` is synthesized from the root runtime.yaml below,
# and its wallet_env comes from that recipe's `strategy.wallet: "${US_REBOUND_WALLET}"`.
```

**`strategies/us-rebound/runtime.yaml`** (key parts; `exit:` = `let_winners_run` with the horizon override)
```yaml
name: us-rebound-main
group: us-rebound
strategy: { wallet: "${US_REBOUND_WALLET}", slots: 9, default_leverage: 3, trading_risk: moderate }
scanners:
  - { name: position_tracker, type: position_tracker, interval_seconds: 10 }
  - name: us_rebound_signals
    type: external_scanner
    path: ./scanners
    entrypoint: scan.py
    interval_seconds: 900
    timeout_seconds: 180
    state_history_max_count: 100
    inputs:
      universe: ["xyz:SP500","xyz:XYZ100","xyz:NVDA","xyz:AMD","xyz:MSFT","xyz:JPM","xyz:CAT","BTC","ETH"]
      minScore: 5
      breadthMin: 4
      marginPct: 10          # PERCENT of withdrawable in (0,100]; 10 = 10%
      rsiMaxLong: 72
      horizonEndIso: "2026-10-01T00:00:00Z"
    signal_data_schema:
      score: { type: number }
      direction: { type: string }
      reasons: { type: array, required: false }
      breadth: { type: number, required: false }
actions:
  - { name: position_tracker_action, action_type: POSITION_TRACKER, decision_mode: rule, scanners: [position_tracker] }
  - { name: us_rebound_entry, action_type: OPEN_POSITION, decision_mode: rule, scanners: [us_rebound_signals],
      params: { order_type: FEE_OPTIMIZED_LIMIT, fee_optimized_limit_options: { ensure_execution_as_taker: true, execution_timeout_seconds: 30 } },
      context: [ { type: signal, scanner: us_rebound_signals } ] }
exit:
  engine: dsl
  dsl_preset:                                   # let_winners_run, with the only thesis-specific tweak:
    hard_timeout: { enabled: true, interval_in_minutes: 144000 }   # ~100d -> the Q3-2026 deadline
    phase1: { enabled: false, max_loss_pct: 8.0, retrace_threshold: 8, consecutive_breaches_required: 1 }   # enabled:false = no trailing; max_loss_pct still stops from entry
    phase2:
      enabled: true
      tiers:                                  # let_winners_run, verbatim from dsl-presets.yaml
        - { trigger_pct: 20,  lock_hw_pct: 25 }
        - { trigger_pct: 30,  lock_hw_pct: 40 }
        - { trigger_pct: 50,  lock_hw_pct: 60 }
        - { trigger_pct: 75,  lock_hw_pct: 75 }
        - { trigger_pct: 100, lock_hw_pct: 85 }
risk:
  guard_rails: { drawdown_halt_pct: 22, daily_loss_limit_pct: 12, max_entries_per_day: 9, cooldown_seconds: 3600, drawdown_reset_on_day_rollover: true }
```

**`strategies/us-rebound/scanners/scoring.py`**
```python
def confirm_rebound(c4, c1d, inputs):
    """A name confirms the rebound: uptrend on both timeframes, with RSI room. Pure."""
    if len(c4) < 6 or len(c1d) < 6: return None
    if _trend(c4) != "UP" or _trend(c1d) != "UP": return None      # both agree -> a real leg up
    rsi = _rsi(c4)
    if rsi > inputs.get("rsiMaxLong", 72): return None             # don't chase the top
    score = 3 + (1 if _trend_strength(c4) > 0.6 else 0) + (1 if rsi < 60 else 0)
    return {"score": score, "direction": "LONG",
            "reasons": [f"4h_up_{_trend_strength(c4):.0%}", f"rsi_{rsi:.0f}"]}
# _trend / _trend_strength / _rsi: standard candle math, unit-tested.
```

**`strategies/us-rebound/scanners/scan.py`**
```python
import sys, time, scoring

def scan(inputs, ctx):
    # INVALIDATION 1 - horizon: past Q3 2026 -> stop accumulating.
    h = inputs.get("horizonEndIso")
    if h and time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) >= h:
        return []

    universe    = inputs.get("universe", [])
    min_score   = int(inputs.get("minScore", 5))
    breadth_min = int(inputs.get("breadthMin", 4))
    base_pct    = float(inputs.get("marginPct", 10))    # PERCENT in (0,100]; 10 = 10%

    confirmers = []
    for asset in universe:
        md = ctx.senpi_mcp.call_tool("market_get_asset_data",
            {"asset": asset, "candle_intervals": ["4h", "1d"],
             "dex": "xyz" if asset.lower().startswith("xyz:") else ""})
        if not isinstance(md, dict): continue   # non-JSON payload comes back as RAW TEXT, and a
                                               # non-empty str passes `if not md` then dies on .get()
        c = (md.get("data", md) or {}).get("candles", {})
        th = scoring.confirm_rebound(c.get("4h", []), c.get("1d", []), inputs)
        if th and th["score"] >= min_score:
            confirmers.append({**th, "asset": asset})

    breadth = len(confirmers)
    if breadth < breadth_min:            # INVALIDATION 2 - breadth: not broad -> don't add
        return []

    conv = min(1.5, 1.0 + 0.1 * (breadth - breadth_min))   # broader rebound -> higher conviction, capped
    return [{
        "asset": p["asset"], "direction": "LONG",
        "marginPct": round(base_pct * conv, 4),            # INTENT - runtime sizes the dollars
        "data": {"score": p["score"], "direction": "LONG", "reasons": p["reasons"], "breadth": breadth},
    } for p in confirmers]
```

**Ship it:**
```
validate_strategy.py strategies/us-rebound          # advisory lint (this one DOES take the package dir)
senpi validate strategies/us-rebound      # THE GATE — PASS before ops. The package root: flat, per the manifest above
deploy.py create us-rebound --budget 200 ; senpi deploy status   # `overall: live` is the gate
```
…then confirm it **emits** on a tick where ≥4 names confirm — not just that it ticked.

**The portable lesson:** building any strategy = walk the 7 decisions → copy the matching archetype row → write the edge in `scoring.py` → name a DSL preset → fill the catalog facets from the glossary. The thesis fund's breadth+horizon, a scalp's tight preset, a follower's derived universe — those are *cells*, not different frameworks. And whatever you build, remember the creed: **every guess fails silently — anchor on the references and confirm it operates.**

## The per-tick call budget

`scan()` runs under the recipe's `timeout_seconds`, and **production enforces it exactly as
validation does**. So a scanner over budget does not fail once and get retried — it times out on
every tick, forever, and the strategy never trades. Validation reports this as
`E_VALIDATE_TICK_TIMEOUT` with the call count it observed.

Fan-out is what blows it. One `call_tool` per asset inside a loop over a wide universe reaches
several hundred calls before anything looks wrong in the code. Two scanners authored on 2026-09-18
came in at 398 and 390 calls against a 240s budget and both timed out.

- A healthy scanner sits in the **tens**. Roughly one call per 0.6s of `timeout_seconds` is the
  ceiling (~400 on a 240s tick), not a target.
- Fetch candles/state **once per unique asset** and reuse across every pair or leg that needs them.
- Hoist board-wide reads (`leaderboard_get_markets`, `discovery_get_top_traders`) out of the
  per-asset loop — one read per tick serves every asset.
- A ranked list is NOT the whole board: without `limit`, `discovery_get_top_traders` and
  `leaderboard_get_top` return 20 rows. Pass `limit` for the rows you use. `discovery_get_top_traders`
  takes up to 1000 per call and pages with `offset` (the ≥ $1M realized-cohort templates read 1000 per
  page; clone the paging from `starling`); `leaderboard_get_top` takes up to 500 and has no `offset`.
- Batch wallet reads (`discovery_get_trader_state` takes a list) rather than looping one per wallet.
- If the count really is irreducible, raise `timeout_seconds` deliberately and say why in the
  recipe. Don't discover the ceiling by failing validation: each attempt costs a multi-minute
  live run.

### A call budget is not enough on its own — every read needs a timeout

Counting calls bounds the work a tick *intends* to do. It does nothing about a single read that
never returns, and that is the failure that actually strands scanners: no output, no error, no
timeout line, the runtime alive and the scan silent for hours.

Observed 2026-09-19: a hand-authored scanner made the SAME reads as the signals engine's `sweep.py`
(today `strategies/signals-hunter/main/scanners/sweep.py`)
with the SAME limits — universe top-120, one cohort page, board 500, momentum 50 — and produced
**zero completed ticks in 2h49m**, while the sweep runs the identical gather in about a minute. The
limits were never the difference. The sweep budgets its reads; the scanner did not:

```python
READ_TIMEOUT_S  = 15    # per read
READ_ATTEMPTS   = 2     # one retry, because a degraded upstream usually recovers
FEED_DEADLINE_S = 100   # the whole gather's wall-clock budget
```

Against a bare `ctx.senpi_mcp.call_tool(name, args)` with neither, one hung call blocks the tick
forever. `timeout_seconds` in the recipe is the runtime's backstop, not your error handling — by the
time it fires you have lost the tick and learned nothing about which read hung.

So, for any scanner that makes more than a couple of reads:

- **Per-read timeout**, with one retry. Pass it to `call_tool` if the host accepts a `timeout=`
  keyword; `Client.mcp_call` in that `sweep.py` shows how to detect that once and fall back cleanly.
- **A whole-tick deadline** checked between reads, comfortably under `timeout_seconds`, so the scan
  returns `[]` on its own terms instead of being killed mid-flight.
- **Cheap reads first, the expensive lens last.** `sweep.py` reads market and leaderboard before the
  cohort precisely because the cohort can eat the entire deadline by itself — so a degraded cohort
  costs one detector rather than all of them.
- **Say what went dark.** A tick that skipped a read is not the same as a market with nothing in it,
  and the log line has to distinguish them — the recurring defect in this codebase.

## Editing a LIVE strategy's scanner is an instant production change

The scaffold re-reads `scanners/*.py` from disk on **every tick**. There is no apply step and no
validation gate on scanner code: `senpi update` compares *recipes* and cannot see code. So saving an
edit to a live strategy's `scan.py` or `scoring.py` puts it in front of real money at the next tick,
typically within a minute.

This is how the worst kind of change ships — the one made in a hurry because the strategy "isn't
firing". Observed 2026-09-19: a scanner was edited at 01:29 to turn a gate into a non-gate, and by
01:37 — eight minutes later, with no validation run — it had opened **six positions in 138
seconds**, every one of them stopped out within the hour and the risk gate halted the strategy for
the rest of the day.

**Before editing a live scanner:** run `senpi validate` against the edited package and read
the tick output, exactly as you would for a new one. If the edit loosens or removes a condition,
say out loud how many more emits per tick it allows and against which universe. "It isn't firing" is
a hypothesis about a rate — go measure the rate first (below), because the fix for "too strict" and
the fix for "broken" are opposite changes and shipping the wrong one costs money.

## Bound the universe to the thesis

A scanner may only trade names its thesis can actually speak about. If the strategy is "BTC bounced
and I think it's fake, so fade the pullback", the tradeable set is BTC and the alts that track it —
not everything the venue lists.

The failure is quiet, because the gate that bounds the universe is usually a *condition*, not a
list. Replace a condition like "this coin bounced" with a weaker one like "the cohort has any bias
on this coin" and the universe silently becomes every coin a single cohort wallet happens to hold.
The same 2026-09-19 scanner went from scoring bouncing coins to scoring anything with
`abs(smart_bias) >= 0.3` — and since one wallet holding a coin gives it a bias of ±1.0, that is
every coin anyone in the cohort touches. It emitted SHORT on gold, Apple and crude oil, none of
which its thesis has an opinion about.

- State the universe as a **list or an explicit filter** the thesis justifies, not as a side effect
  of a scoring condition.
- Set `catalog.assets` to what it actually trades, and keep the scanner's own filter in agreement.
- After any change to an entry condition, print the candidate count for one tick. A count that jumps
  by an order of magnitude is the bug, whatever the score says.

## Carry the score into the emitted signal

`scan()` must put the score it computed into the emitted `data` (`"data": {"score": <n>, ...}`) and
declare it in `signal_data_schema`. It is the signal's audit trail: the only durable record of how
much conviction the scanner had when it opened a position, and what any downstream consumer of the
signal reads.

**Do not use the runtime's log line to check it.** The runtime prints `<ASSET> <DIR> signal
(score N)` on every emit, and it prints `score 0` regardless of what the scanner attached —
fleet-wide, 21,013 signal lines across 118 runtimes in a 30-hour window, not one non-zero. Phalanx
passes `"score": c["conviction"]` correctly and still logs `score 0`. So that line tells you a
signal fired and nothing about its conviction; verify the field in the scanner's own output or in
`gen_ai.tool.call.result`, never from the log.

That matters when reading a strategy you did not write: `score 0` on every line looks exactly like
a scanner firing with no conviction, which is a misdiagnosis waiting to happen.
