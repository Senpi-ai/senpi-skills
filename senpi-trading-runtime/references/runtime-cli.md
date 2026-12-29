# Runtime CLI — `senpi …`

The complete command surface for interacting with the Senpi trading runtime (`@senpi-ai/runtime`).
The runtime runs as its own daemon beside OpenClaw, and its CLI is **`senpi <group> <subcommand>`**:
it talks to the daemon directly, so it works while the agent (the OpenClaw gateway) sleeps. Most read
commands accept `--json` to print the raw payload, and `-r/--runtime <id>` / `-a/--address <wallet>`
to filter to one runtime.

**`openclaw senpi …` still works** — same commands, flags, output and exit codes (on a daemon box it
simply runs `senpi`). On a box without the daemon `senpi` answers *"the runtime daemon is not installed
on this box yet"*: run the same command as `openclaw senpi …` there. `senpi --version` prints the
runtime version (and is the quickest "is the daemon CLI here?" check).

`senpi call senpi.<method> --json --timeout <ms> --params '<json>'` calls one runtime method and prints
exactly what `openclaw gateway call <method> --json` prints, plus `sent: "nothing" | "maybe"` in every
error (`nothing`: not sent, safe to retry; `maybe`: check status before retrying). The skill scripts use
it; prefer the commands below by hand.

## Install

A Senpi box installs and updates the runtime itself: never install it there. Your own OpenClaw host:

```bash
openclaw plugins install @senpi-ai/runtime
```

## `senpi config` — manage CLI preferences

Stored in `~/.openclaw/senpi-cli.json`; changes require a runtime restart to apply.

| Command | What it does |
|---|---|
| `config set-chat-id <chatId>` | Store the Telegram chat id for lifecycle notifications |
| `config set-senpi-jwt-token <token>` | Store the Senpi MCP JWT (Bearer); falls back after `openclaw.json` apiKey |
| `config set-state-dir <dir>` | Set the base Senpi state directory (registry + per-runtime state) |
| `config get <key>` | Print one stored value (`telegram-chat-id`, `senpi-jwt-token`, `state-dir`) |
| `config list` | List all preferences (secrets masked) |
| `config unset <key>` | Remove a key |
| `config reset` | Clear all preferences |

## `senpi validate` — prove a strategy runs, before it is funded (the gate)

Runs **locally** rather than forwarding to the runtime (as `config` and `guide` also do), so CI can
run the offline depths with no runtime present and a validation can never touch a live runtime. It loads
every scanner file, runs one real `scan()` tick against live read-only data, counts what it read, and
checks each emitted signal against intake's own wire schema. **No wallet, no funding, no deploy.**

A full, **unscoped** run at `live` depth that PASSES writes `.senpi-proof.json` beside that instance's
recipe — the proof `senpi deploy` refuses to fund a package without
(`[E_VALIDATE_NO_PROOF]` / `[E_VALIDATE_CONTENT_CHANGED]` / `[E_VALIDATE_RUNTIME_VERSION_CHANGED]`).
`--scanner`, `--no-attest` and `--stage static|import` all run their checks and deliberately record
nothing, and the python validators write no proof either — so only this command ends the deploy loop.

| Command | What it does | Options |
|---|---|---|
| `validate [target]` | Validate a recipe, a directory containing one, a scanner directory, or a scanner file. **The target is a DIRECTORY, never an instance name** — the package root for a flat package (root `runtime.yaml`, no `instances:`), the instance's own dir once `strategy.yaml` lists instances. Validation runs against ONE recipe, so a root that lists instances and holds no recipe of its own refuses `[E_VALIDATE_NO_RECIPE]` and lists the instances to pick from. Run it once per instance. | `-p, --path <path>` (alias for the positional target) · `-c, --content <yaml>` (recipe text instead of a path) · `--dir <dir>` (directory relative scanner paths resolve against, for `--content`) · `--stage <static\|import\|live>` (default `live`) · `--scanner <name>` (restrict to one scanner; never records a proof) · `--wallet <address>` (account to run against; default an empty placeholder account) · `--timeout <seconds>` (per-scanner tick budget) · `--strict` (treat warnings as failures) · `--no-attest` (run everything, record no proof) · `--json` (one JSON document on stdout, everything else on stderr) |

Depths are cumulative — `live` runs `static` + `import` + `live`. Only `live` executes a tick, so a
`--stage import` run cannot see a tick fail and must never be reported as the gate passing.

Exit codes: `0` PASS · `1` FAIL · `2` UNPROVEN · `3` the request itself was wrong (unknown `--stage`,
bad `--timeout`, target not found, an unresolvable package root).

- **PASS** — the code loads, a real tick ran, it read live data, and its signals would be accepted.
- **UNPROVEN** — it ran cleanly and established **nothing**: zero successful reads. Not a pass.
  Usually a gate in `scan()` returning early; have it consult `ctx.dry_run`.
- **FAIL** — each finding carries `what` / `why` / `fix` computed against the package.

```bash
senpi validate strategies/spider/swing        # an instance dir — the target is a directory
senpi validate ./my-strategy --stage import   # fast, offline, no credentials — NOT the gate
```

## `senpi replay` — would the scanner have signalled? (advice, never a gate)

Runs a strategy's scanner over the last 4 weeks, one scan every 5 minutes, on past candles and funding from Hyperliquid.
A slower scanner runs at its own interval, rounded up to the next 5 minutes (7 becomes 10). The runtime runs it in the
sandbox, one at a time; a second waits its turn, and its time limit starts then.

A deploy, a simulation, or a validation the runtime runs (any code that is not the catalog's own) ends a running replay and
any waiting one. A validation of unchanged catalog code runs in the CLI and leaves it running.

It writes no deployment proof, and no deploy reads its verdict. The runtime keeps the result for 30 minutes and the price
history for about an hour, for the next replay. A replay ends about 2 minutes after the command that asked for it is gone.

| Command | What it does | Options |
|---|---|---|
| `replay [target]` | The target is what `senpi validate` takes: the directory that holds one `runtime.yaml` | `--scanner <name>` · `--days <1-28>` (default 28) · `--budget <usd>` (what the made-up account holds, default 1000) · `--max-minutes <n>` (default 10, at most 30, fetching included) · `--json` |

Exit code `0` for **every** verdict. Any other code means there is no verdict, so read the error text: `3` is an option
that is not a number above 0; `1` is a request the runtime turned down (`--days 29`, a folder or scanner that does not
exist, a recipe it can't read) or a runtime that did not answer.

| Verdict | JSON `verdict` | It means |
|---|---|---|
| SIGNALS | `signals` | At least one signal the runtime would accept. `setups` counts one that lasts several scans once |
| NEVER SIGNALS | `never_signals` | Two full runs, one just before each 5-minute mark and one on it, had every read answered and gave no signal the runtime would accept, on a made-up account with no position. It does not say the code is wrong. `stopped_by` lists the checks that stopped it, `absent_keys` the fields it looked for that no answer had. Both come from a third run that may not finish: `no_explanation` then says why, and the cause is unknown |
| THE SCAN FAILS | `scan_fails` | No usable signal: scans raised or their reads failed (`failures`, with the line when there is one), the scanner did not load, or the runtime would refuse every signal (`refusal`, no line) |
| CAN'T BE REPLAYED | `not_replayable` | `reason` says why. It is **not** silence |

It can't replay a scanner that uses open interest, the order book, the leader board, trader positions or rankings,
smart-money or cross-asset flows, market-wide funding, a data source outside Senpi, an open position, or more than
256 MB. Nor one whose candles go back under 7 days, as 1- and 3-minute ones do. A scanner that reads 5-, 15- or 30-minute
candles usually covers about 17 days: a candle still open is rebuilt from 5-minute ones, and those go no further back. One
that only scans as its own candles close, such as a 15-minute scanner on 15-minute candles, can cover all 28. Report the
dates and the pace the output prints. The account is flat throughout.

```bash
senpi replay /data/workspace/strategies/<id>
```

## `senpi deploy` — take a strategy package live (the deploy path)

One verb, run as a **detached job**: reconcile → funds preflight → wallet create+fund (carrying the
package's `skillName`/`skillVersion` attribution) → install → one **observed** scanner tick. It
returns in ~1s with a `deployId`; poll it with `python3 deploy.py status` until the job is
terminal (do NOT re-run `create` to check on it). Package-level gates run **pre-money** — no DSL
exit on an instance, an unsupported scanner-level `enabled` key, and the live-universe check
(`[E_UNIVERSE_NOT_LIVE]`, fail-closed when the instrument list is unreadable).

| Command | What it does | Options |
|---|---|---|
| `deploy -p <package-dir>` | Start the deploy job for a strategy package. One job per agent (a second refuses `[E_DEPLOY_IN_PROGRESS]`); re-running reconciles and adopts what exists, it never duplicates. There is no `cancel` — undeploying is closing the strategy. | `--budget <usd>` (split across instances by `funding_share`, min $10/wallet) · `--max-wait <s>` (wallet-ACTIVE budget, default 150) · `--tick-wait <s>` (observe budget, default 120; `0` skips and can never report `live`) · `--decision-model <model>` · `--json` |
| `deploy status [deployId]` | The job's phase while running, the full verified report once terminal. **Read-only** — it starts nothing. | `--json` |

Exit codes (`deploy status` and `deploy.py` alike): `0` live · `2` refused · `3` failed · `4`
installed-unobserved · `5` interrupted · `6` pending/still running · `1` internal/transport error.
`deploy.py` alone adds `9`: out of memory (a call was SIGKILLed) — stop, don't retry or poll now; safe
again when `senpi-strategy-ops`' `status.py` exits `0`.
`deploy status` sets the JOB's code and then prints the snapshot, on `--json` too — a non-zero code
there is a verdict about the deploy, not a failed read.

**Deploy through `senpi-strategy-ops/scripts/deploy.py create <id> --budget <usd>`**, which resolves
the package (a bare catalog id is fetched), runs the structural preflight and drives this verb.

## `senpi runtime` — manage runtimes

| Command | What it does | Options |
|---|---|---|
| `runtime create` | **Internal — not the deploy path.** Adds a runtime from a YAML file (or pasted YAML) and hot-loads it, skipping the funds preflight, the attribution and the verified tick that `senpi deploy` performs. Pasted as content (`-c`) with no `--runtime-yaml-dir` it also leaves a relative scanner path nothing to resolve against and the install gate refuses `[E_VALIDATE_UNRESOLVABLE_SCANNER_PATH]` — `-p` derives that directory from the file, so only the content form breaks. | `-p, --path <path>` (path to the runtime.yaml) · `-c, --content <yaml>` (paste YAML directly) · `--runtime-id <id>` (name; default derived from the file name/content) · `--runtime-yaml-dir <dir>` (directory to resolve relative scanner paths against — content installs only; `-p` derives it) |
| `runtime list` | List all installed runtimes with their id, source, and status (running/stopped). A runtime whose entry scanners failed to wire shows `running — NO ENTRY SCANNERS`: the runtime is up but cannot produce entry signals — `senpi status` names the failed phase; check `senpi events` for the failure. | `--json` |
| `runtime delete [runtime_id]` | Remove a runtime by id or wallet address. | `--id <runtime_id>` (from `runtime list`) · `--address <wallet>` |

```bash
senpi deploy -p strategies/spider --budget 300   # the deploy path (detached; then poll: deploy.py status)
senpi runtime list                               # verify it is running
senpi runtime delete --id iguana-tracker         # tear down (packages: close.py <id>, which also closes the strategy)
```

## `senpi dsl` — inspect the DSL exit engine

| Command | What it does | Options |
|---|---|---|
| `dsl positions` | List active DSL-tracked positions across running runtimes. | `-r, --runtime <id>` · `-a, --address <addr>` · `--json` |
| `dsl inspect <asset>` | Show the full DSL state for an open position by asset symbol (e.g. `SOL`, `BTC`, `xyz:GOLD`). | `-r` · `-a` · `--json` |
| `dsl closes` | List archived (closed) DSL positions with close reason and ROE. | `-r` · `-a` · `-l, --limit <n>` (max rows after merge) · `--json` |

**"Are my open positions actually protected by DSL?"** → the step-by-step verdict (PROTECTED /
UNPROTECTED / STOP-NOT-ON-VENUE), incl. the open-vs-tracked reconciliation an unprotected position hides
behind: **`references/dsl-protection-check.md`**.

## `senpi action` — inspect the action layer

| Command | What it does | Options |
|---|---|---|
| `action list` | List registered actions with health and counters. | `-r` · `-a` · `--json` |
| `action inspect <actionName>` | Show the persisted latest state for one action (name from the runtime.yaml). | `-r` (required when multiple runtimes run) · `-a` (defaults to the runtime wallet) · `--json` |
| `action history [actionName]` | Rolling execution history with decision audit fields. Omit the name to merge all actions for the runtime. | `-r` · `-a` · `-l, --limit <n>` (default 50) · `--json` |
| `action decisions [actionName]` | History rows where the decision engine ran (reasoning in JSON). | `-r` · `-a` · `-l` (default 50) · `--json` |

## `senpi risk` — risk eligibility

| Command | What it does | Options |
|---|---|---|
| `risk` | Whether the runtime is allowed to trade (eligibility OPEN/COOLDOWN/CLOSED), gate totals, and per-gate status/reason — plus the evaluation faults (`failureKind`, fallback applied) the `status` summary hides. | `-r, --runtime <id>` · `--json` |
| `risk audit` | Per-wallet gate-check audit log — the decision *history* behind the live `risk` view, as a digest (time, source, `guardrail=result` with reasons). Renders "No risk audit." until the first gate check runs. | `-r, --runtime <id>` (required) · `-a, --address <addr>` · `--since <iso>` · `-l, --limit <n>` (default 100) · `--json` |

## `senpi scanner` — per-scanner supervisor health

| Command | What it does | Options |
|---|---|---|
| `scanner` | Per-scanner health: schedule mode, error/consecutive-error counts, in-flight, cumulative `signals` produced, `last` run status. Interval scanners add `runs=` and `next=`. External scanners show `alive` (heartbeat age, e.g. `alive=12s_ago`; older runtimes print it as epoch ms, plus `runs=` and an empty `next=`). An external scanner records a run only when it delivers a signal or an error, so a quiet one has a run count of 0. Judge it by `alive` first, then `health`: an error keeps `health` `degraded` (two in a row: `unhealthy`) until the next accepted signal, while `alive` stays fresh. `alive` is `n/a` for interval scanners. A scanner that is alive and has run but produced no signals is flagged `(no signals yet)`. Reuses the `state` RPC. | `-r, --runtime <id>` · `--json` |

## `senpi audit` — backend trade-audit trail

| Command | What it does | Options |
|---|---|---|
| `audit` | Backend trade trail: MCP tool calls with success, duration, and AI reasoning. Compact table by default. | `-r, --runtime <id>` (required) · `--tool <name>` · `--action-type <read\|create\|update\|delete>` · `--success <bool>` · `--since <iso>` · `--until <iso>` · `-l, --limit <n>` (default 50) · `--json` |

## `senpi events` / `senpi explain` — local domain-event log

The trade narrative (position/dsl/order/signal/runtime events) is persisted to a per-strategy on-disk ring, queryable locally without the collector. Every event is stored as its body + capped scalars; only the redacted free-text slot (LLM reasoning, venue errors) stays collector-only. Because signal processing is strictly serial, the time-ordered window already reflects causal order.

| Command | What it does | Options |
|---|---|---|
| `events` | The domain-event log as a table (time, level, event, asset, narrative). | `-r, --runtime <id>` (required) · `-a, --address <addr>` · `--name <event>` · `--asset <symbol>` · `--level <debug\|info\|warn\|error>` · `--since <iso>` · `--until <iso>` · `-l, --limit <n>` (default 200) · `--json` |
| `explain <asset>` | Stitch one asset's position lifecycle (opened → dsl transitions → close+reason) into a chronological narrative tagged by position id. | `-r, --runtime <id>` (required) · `-a, --address <addr>` · `-l, --limit <n>` (events to scan, default 500) · `--json` |

## `senpi status` / `senpi state` — runtime health

| Command | What it does | Options |
|---|---|---|
| `status` | Lightweight runtime health digest for running runtimes: overall health, scanner summary (with a degraded-scanner count) followed by one line per non-healthy scanner carrying its restart count and its reason (a crash-loop cause, or the last tick error while the last run errored; older runtimes print only a crash-loop cause, prefixed `crash loop:`), DSL monitor liveness (running/stopped, tick-in-flight, next tick, last tick error), and — when risk is enabled — trade eligibility (OPEN/COOLDOWN/CLOSED) and the per-gate table. Scanner health is fail-closed: an external scanner never proven by a recent tick reads `unknown`, not `healthy`; when entry scanners never wired the scanner line reads `running — NO ENTRY SCANNERS (<phase> failed; see events)`. On OpenClaw 10.x it can begin with a box-level `WARNING trade approvals` line → SKILL.md "Trade approvals (OpenClaw 10.x)". | `-r, --runtime <id>` · `--json` |
| `state` | Full runtime state for running runtimes — the escape hatch when the `status` digest isn't enough. | `-r` · `--json` |

## `senpi skills` — manage Senpi skills

| Command | What it does | Options |
|---|---|---|
| `skills status` | Show installed skills, their versions, and any pending updates. | `--json` |
| `skills update <name>` | Force an immediate version check + apply for one skill by name. | `--json` |
| `skills update-all` | Force an immediate version check + apply for all managed skills. | `--json` |

## `senpi guide` — in-shell reference

Printed reference for `@senpi-ai/runtime`, available on the host without leaving the shell:

| Command | Prints |
|---|---|
| `guide scanners` | Scanner types and config fields |
| `guide actions` | Action types and decision modes |
| `guide dsl` | DSL exit engine: phases, lock modes, tiers, time-based cuts |
| `guide examples` | A minimal strategy YAML to stdout |
| `guide schema` | The full YAML schema field reference |
| `guide version` | Plugin version and changelog URL |

`senpi --cheatsheet` prints the whole command cheatsheet.

> Every CLI command that reaches a running runtime wraps one runtime method (`senpi call
> senpi.<method>`); `validate`, `config` and `guide` run locally and wrap none. The CLI is the
> supported human-facing surface; reach for the raw RPCs only for programmatic automation.
