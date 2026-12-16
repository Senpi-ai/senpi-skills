---
name: senpi-trading-runtime
description: >-
  The runtime engine (@senpi-ai/runtime) a Senpi strategy runs on: it calls the package's
  scan(inputs, ctx) each interval, then owns execution, risk guard_rails and two-phase DSL
  trailing-stop exits. Read it FIRST for "why did this trade open at this size / half margin / not
  full margin" (live or simulation): check the trade's signal.outcome event, not the strategy's
  code. Use when working with runtime.yaml, the scan contract, external_scanner, ctx, the DSL exit
  engine (the Ratchet Stop / tier ladder) or the risk guard rails (a latched daily-loss or
  drawdown halt) — including verifying open positions are protected by DSL (have a working
  stop-loss). NOT for building, installing, or picking a strategy (→ senpi-strategy-author /
  senpi-strategy-ops / senpi-strategy-discover).
license: Apache-2.0
metadata:
  author: Senpi
  version: "4.6.2"
  platform: senpi
  exchange: hyperliquid
---

# Senpi Trading Runtime — the runtime contract

This skill is **infrastructure**: the canonical knowledge of how the Senpi runtime
(**`@senpi-ai/runtime`**) behaves and how a strategy interacts with it. The lifecycle skills —
author (build), ops (install/monitor), discover (recommend) — reference this one for the contract.

## The runtime model

A strategy runs from a **`runtime.yaml`** that points at an in-repo Python module. The runtime **spawns and
supervises** that module and calls a frozen **`scan(inputs, ctx)`** every `interval_seconds`. The
division of labor is fixed:

- **Your code produces signals — nothing else.** `scan(inputs, ctx)` *reads* market and account data
  and *returns* a `list[dict]` of candidate signals. It does not open, close, size, schedule, or
  execute anything.
- **Zero model cost, and the only loop there is.** The runtime ticks every `interval_seconds` without a
  model call. Never put an agent-turn cron beside it — a producer, a re-check, a watcher — each
  firing is a full model call. A strategy is tested with `senpi validate`
  (one real tick, no wallet), then as a simulation (the recommended test, `--simulation` in
  senpi-strategy-ops) or live at the $10 floor.
- **The runtime owns everything downstream:** scheduling (`interval_seconds`), spawning +
  supervising + restarting the scanner, validating (`signal_data_schema`) + de-duplicating the
  signals you return, **sizing & order execution** (`FEE_OPTIMIZED_LIMIT`), slot accounting,
  `risk.guard_rails`, the two-phase **DSL** trailing-stop exits, an optional **take profit**
  (`references/take-profit.md`), and **crash-safe position reconcile** on restart.
- **Every DSL position has a hard stop, including `phase1.enabled: false` (every catalog strategy).**
  `max_loss_pct` is an exchange stop-loss at -max_loss_pct ROE from entry; `enabled: false` turns off
  the phase-1 trailing only. Asked "does it have a hard stop?", answer yes with that number, and never
  offer to "fix" it by enabling phase 1. **One exception: a 1x LONG with `max_loss_pct: 100`** floors at
  price 0, so the runtime places NO exchange stop (none rests on the venue, not even at 0) until a tier
  is reached; it closes the position itself on its floor and time cuts, with a MARKET order.
- **The runtime's own code can't change from the box.** Never edit, patch or reinstall the installed runtime,
  adapter or scaffold (`/data/runtime/**`, `node_modules/@senpi-ai/**`, `scaffold/*.py`, any `dist/` file), and
  never add hooks that re-apply a patch: every update installs a fresh copy, and a config key only a patch
  accepts then stops the strategy (`UNKNOWN_DSL_CONFIG_KEY`). When the runtime blocks what the user wants, first
  check whether the strategy's own `scan.py` can do it: an entry rule (when, what, how soon to re-enter)
  usually can, and that code is the user's to change (loss-only cooldown: `senpi-strategy-author/references/risk-gates.md`).
  Only when neither scan code nor config can, say so plainly, offer the closest supported config, and ask
  them to send the feature request to Senpi support (you can't send it).
- **Adding to and reducing a held position is a signal, not a tool call.** The DSL and `CLOSE_POSITION`
  close the WHOLE position, and `edit_position` is blocked to scanners (`PermissionError` every tick while
  the log reads as if the rule fired). A rule like "take 25% off at +10% ROE" or "add on a dip" is a signal
  with `intent: "reduce"` + `reducePct` or `intent: "add"`, turned on under `risk.position_scaling`:
  `references/position-scaling.md`.

## How your code talks to the runtime

The interaction surface is small and one-directional — you read, you return signals, the runtime acts.

- **`runtime.yaml`** declares the scanner(s), the action gate, the exit engine, and the risk
  guard-rails, and passes author tunables down via `inputs:`. → `references/runtime-yaml.md`
- **`scan(inputs, ctx)`** is the single entry point. `inputs` is the runtime's `inputs:` map; `ctx`
  gives you:
  - **`ctx.senpi_mcp.call_tool(name, args)`** — the Senpi MCP client, **read-only** (market,
    account, leaderboard, discovery, `strategy_get*`, …). It is the only way to fetch data.
  - **`ctx.state`** — transactional, runtime-persisted history (`last()` / `append()` / `len`) for
    dedup, rotation, and first-seen ledgers; advances only on a clean tick.
  - **`ctx.wallet`** — the strategy's wallet address.
  - → `references/scan-contract.md`
- **The return value** is a `list[dict]`, one per candidate signal (`asset`, `direction`,
  `marginPct`, `leverage`, `data{}`; `intent` to add to or reduce a held position). The runtime validates each `data{}` against the runtime.yaml's
  `signal_data_schema`, then sizes, executes, and manages exits.

Keep the thesis logic in a sibling pure **`scoring.py`** (no I/O, no MCP) so it is unit-testable;
`scan.py` does the reads + state, `scoring.py` does the math.

## Runtime commands (essentials)

The runtime runs as its own daemon beside OpenClaw. `senpi …` is the runtime's own CLI and works while the agent sleeps; where it answers *not installed on this box yet*, run the same command as `openclaw senpi …` (same flags, output and exit codes). Deploying a strategy and checking it:

```bash
senpi validate <dir-with-runtime.yaml>        # THE GATE, pre-money: one real tick, no wallet; a PASS records the proof deploy requires
senpi deploy -p <package-dir> --budget <usd>  # ONE verb, detached: funds preflight → wallet create+fund → install → one observed tick
senpi deploy status                           # the job's verified report (read-only); poll it with deploy.py status, below
senpi runtime list                            # id, source, status ("running — NO ENTRY SCANNERS" = scanners never wired)
```

**Deploy a package through `senpi-strategy-ops`' `deploy.py create <id> --budget <usd>`**, which
resolves the package, runs the structural preflight and drives that same verb. The verb owns the
gates — the live-universe check (`[E_UNIVERSE_NOT_LIVE]`, pre-money), the funds preflight, the
`skillName`/`skillVersion` attribution and the verified tick. **`runtime create` is internal**: it
installs a runtime and skips every one of those, so it is not the deploy path. Then run
**`python3 deploy.py status`** until the job is terminal (it calls the runtime directly with `senpi call`, ~1 s per read)
and relay its report; do NOT re-run `create` to check on a deploy.

**`senpi validate` is the gate every deploy runs through** — it loads the scanners and runs one
real tick with no wallet and no funding, and a full unscoped PASS at live depth is what writes the
`.senpi-proof.json` `senpi deploy` refuses to fund a package without. Run it before `deploy`, once per
instance, pointed at the directory holding that instance's `runtime.yaml`.

**To CHANGE a strategy that is already live** → `senpi update`, not a delete-and-redeploy.
Deleting a runtime abandons its DSL position files, so every open position loses the trailing stop
the strategy already promised and its replacement re-adopts from scratch at whatever price it
finds. `update` swaps the components in place and keeps DSL state, scanner stores and action
history — no wallet is created, nothing is funded, and no position is closed.

```bash
senpi update ./pkg                       # PLAN — what changes, what it leaves alone
senpi update ./pkg --apply               # commit (needs the same proof deploy needs)
senpi update ./pkg --apply --code-only   # assert only scan.py changed; refuses if not
```

It plans by default; `--apply` is the only way to commit. `phase2.tiers` is what users call the **ratchet**;
with no open position, the edit plus `--apply` is the whole change. **`dsl_preset` changes are forward-only** — new
entries only, while every open position keeps a snapshot of the preset it was opened under (other `exit:`
fields, e.g. `order_type`, are read live and DO reach open positions). Refused outright, changing
nothing: a different `strategy.wallet` (that is a new deployment, and the old wallet's positions
would be left unmanaged), an external scanner renamed or moved (state is keyed by name and position
together, and inserting or removing one moves every external scanner below it — appending at the end
moves nobody and is allowed), or a changed `action_type` under a stable name. `--apply` also needs a
passing proof that covers the recipe being applied, so point it at the package DIRECTORY: a recipe
handed over as bare text has nothing to verify against and is refused. Exit `2` means the runtime
was never touched; exit `1` means an apply was attempted and it may not be where you left it — read
the message before retrying.

**Saved is not applied.** Without `--apply`, `update` changes nothing, and only the first line of its
output says so — `Dry run for <runtime_id> — nothing has been applied.` — so never pipe
`senpi` output through `tail` or `head`. A scanner imports `scan.py` once, when it starts, so
a running strategy keeps its old code until `--apply` restarts its scanners (a crash or a runtime
restart would load the edit too, unannounced). `senpi validate` runs the copy on disk, never the
running one, and re-running `deploy` on a strategy that is already running applies nothing. The edit
is live once the apply exits `0` with `Updated <runtime_id>.` as its first line and no `WARNING` that
its external scanners are NOT running, and the running strategy shows it:

```bash
senpi events -r <runtime_id> --name runtime.updated   # an entry for this apply (code-only edits too)
senpi update ./pkg --id <runtime_id>                  # read-only: a recipe edit that landed plans "The recipe is unchanged."
```

Until both reads show it, tell the user the edit is **saved, not applied**. What a tick keeps and what
discards one: `references/scan-contract.md`.

Beyond `validate`, `deploy`/`deploy status`, `update` and `runtime list/delete`, the CLI exposes the runtime's live state — `senpi dsl
positions|inspect|closes` (the exit engine), `senpi action list|inspect|history|decisions` (the
decision layer), `senpi risk` (am I allowed to trade, and why not — the daily loss and drawdown halts
**latch**: they stay CLOSED after PnL recovers and survive restarts; a latched halt is the user's call, never
clear it or resume entries without their explicit approval → `senpi-strategy-author/references/risk-gates.md`), `senpi audit` (backend trade
trail with AI reasoning), `senpi scanner` (per-scanner health, liveness, and a `(no signals yet)` flag for scanners that run but produce nothing),
`senpi events`/`senpi explain <asset>` (the local domain-event log — the trade narrative, and one
asset's stitched lifecycle), `senpi status`/`senpi state` (health — fail-closed: an external scanner
never proven by a tick reads `unknown`, not `healthy`; non-healthy scanners get their own line with
restart count and cause), and `senpi guide …` (in-shell reference). Full surface with every option →
`references/runtime-cli.md`.

**Why a position opened at its size: read the record, never reconstruct it.** The sizing the runtime requested
is on the opening order's `signal.outcome` event: `senpi events -r <runtime_id> --name signal.outcome --asset
<SYM> --since <iso, before the order was submitted> --until <iso, just after its batch> --json` (it returns
the newest 200 matches, so an open-ended window can drop the opening row; raise `-l`, or widen the window when
no row matches, since the row is written only after the whole batch ends) → `senpi.outcome.margin_source`
(`signal_marginPct` = a per-signal override from the scanner or a decision; `config_margin_pct`;
`margin_per_slot`; `budget_over_slots`), `senpi.outcome.margin_amount` (the margin requested) and, for the two
percent sources, `senpi.outcome.margin_pct` (a percent of withdrawable, less margin held by entries already in
flight when the batch started). "Half" margin is against the `margin_pct` configured at entry (6 against 12 is
half); if you only know today's setting, say so. The row does not store the percent it overrode. Tie the row
to the opening by `senpi.order.id`: an add, a rejected try or another attempt on the same asset has its own
row, and an entry that rested before it filled can sit well before the open and carry an `error` result. A
resting or timed-out order's row can lack the order id. When no row matches by order id after that, even if
other rows come back, say the sizing could not be confirmed, and do not offer a similar row or a reason in its
place; the size that actually filled is in the matched venue fills. Never answer from scanner or runtime code
and its comments, from the position's `marginUsed ÷ positionValue` (it follows leverage, not the sizing rule),
or from totals that happen to divide out (`totalFunded ÷ slots`).

**Trade approvals (OpenClaw 10.x).** `status` can also begin with one box-level line, `WARNING trade
approvals: this box cannot tell chat turns from scheduled runs, so every run is asked, scheduled ones
included. Reason: <reason>.` It appears whatever the runtimes say, and only on an OpenClaw 10.x box
whose config needs a fix (the reason names the setting). Relay it to the user as a box setup problem
for Senpi support; nothing on the strategy side changes it. On OpenClaw 5.x there is no such line:
every run is asked there by design. `--json` carries the same fact as `approvals.turnClassification`
(`available` / `unavailable`, with `reason`, and `hostLimit: true` on 5.x). The `WARNING trade
approvals` line is about the box, not a runtime: it does not mean a runtime is unhealthy, and its
absence on 5.x is normal. When the box can classify runs, a trade tool that needs approval asks the
user only from a direct chat turn. From a cron or heartbeat run, or another background run, the call
is refused before it runs: `The trade was not executed: <tool> needs the user's approval, and this
scheduled run (cron) has no way to ask for it. …`. Nothing was executed. Do what the refusal says:
tell the user what you were about to do and that they can ask for it in chat, and do not retry it from
that run through another tool or script. A trade the user set to "Always allow" runs in any run kind.

**To confirm open positions are actually stop-loss protected** (a position with no DSL shows up as an
*absence* in `dsl positions`, so it's easy to miss) → the verdict procedure in
`references/dsl-protection-check.md`.

## The reference set

| Read this | For |
|---|---|
| `references/runtime-concepts.md` | How the runtime behaves end to end: the runtime pipeline, `position_tracker`, and the two-phase DSL exit engine |
| `references/runtime-yaml.md` | The `runtime.yaml` schema — every section, the `external_scanner` fields, the risk guard-rails |
| `references/take-profit.md` | The take profit: `exit.take_profit_roe_pct` and the signal's `takeProfitRoePct` |
| `references/scan-contract.md` | The author contract in depth: `scan(inputs, ctx)`, the `ctx` surface, the signal shape, and `scoring.py` |
| `references/runtime-cli.md` | The full `senpi …` command surface — **validate** (the pre-deploy gate: flags, depths, exit codes, the proof it records), deploy, runtime, dsl, action, status/state, skills, guide |
| `references/dsl-protection-check.md` | **Verify open positions are DSL-protected** — the PROTECTED / UNPROTECTED / STOP-NOT-ON-VENUE verdict + the open-vs-tracked reconciliation |

## Package naming (load-bearing)

The runtime package is **`@senpi-ai/runtime`** (with `-ai`) — the one users install on their hosts.
Always write it with the `-ai`.
