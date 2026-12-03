---
name: senpi-strategy-ops
description: >-
  Deploy / monitor / close a NAMED Senpi trading strategy. Monitoring is on demand:
  never an agent-turn cron — the runtime
  supervises it at zero model cost. Simulations: virtual money on a copy of Hyperliquid, no real balance read or moved; recommended before live, after the user's yes.
  Use when the user names a strategy to run — "install spider", "deploy polar",
  "set up kodiak", "reinstall athena", "run the spider strategy", "is my strategy live?",
  "what am I running", "list my strategies" (→ status.py), "why isn't polar trading?" /
  "is it broken or just no signal?" (→ health + lastAliveAt; a tail of events.jsonl lists only errors, never ok ticks),
  A STRATEGY IS A PACKAGE, NEVER A SKILL: "install/reinstall <name>" is
  `deploy.py create <id>` here — never `openclaw skills install`, never clawhub, and
  never a GitHub user or repo named after the strategy. A package missing from disk is
  normal (it was closed, or never fetched) and `deploy.py` fetches it by id.
  "are my positions protected? / do they have a stop-loss (DSL)?",
  "close/uninstall polar", "pause polar" / "stop new trades" / "stop opening positions" (→ watch-only, decision_mode: none; never the MCP strategy_pause),
  "close my trades / positions" (→ strategy_close_positions, coins named; not close.py) — and for teardown:
  "return funds to main", "close all my strategies", "withdraw everything" (→ close.py --all --live);
  "close everything", "tear everything down", "strategies and simulations" (→ close.py --all). ALWAYS tear
  down via close.py, never a raw strategy_close (that strands the runtime). ops
  does NOT author or edit strategy files — an edit
  ("make my live strategy more aggressive", change leverage/sizing/DSL) is authored
  in senpi-strategy-author, the only skill that knows the scanner / yaml / DSL
  schema — and "tighten the ratchet / change the tiers / the locks" on a LIVE strategy
  is applied here (update --apply), never parked "for the next position". `deploy.py
  create <id> --budget <usd>` takes a package live (gates it, then runs
  the runtime's deploy job; watch with `deploy.py status`); close.py flattens and returns funds. Before a live budget question ops runs THE WALKTHROUGH (Step 0.75; one sim: a short confirm):
  what the template does, how it is set, the two levers worth shifting — all in
  bullets and plain words, never a config key — and its name: every template deploys
  as the user's own fork, named after their Senpi username (`deploy.py create <template>` → `ignas-phalanx`,
  spoken as "Ignas's Phalanx"; `--name` for their own words), as-is or with levers moved. The id (spider, polar, kodiak) is the package folder. NOT for choosing WHICH strategy
  (senpi-strategy-discover) or authoring / editing the strategy files themselves, nor for a user who
  wants their own (senpi-strategy-author).
  ONE SIMULATION OR SEVERAL: relay `deploy.py plan` as given (budget choices only from its
  `--budget-choices`); no start (batch, `create`, fork) before "yes", "simulate", "go" or a tapped
  budget ("your call" is not one); then one `deploy.py start-plan --user-said-yes` starts what it quoted.
  "hide my simulation from Discover"; "make my simulation public"; "Fork simulation <id>".
license: Apache-2.0
metadata:
  author: Senpi
  version: "3.43.54"
  platform: senpi
  exchange: hyperliquid
  requires:
    - senpi-trading-runtime
---

# Senpi Strategy Ops — deploy, monitor, close

A strategy is a **package**: `strategy.yaml` (the deploy manifest) + one `runtime.yaml` per instance +
`<instance>/scanners/`. The runtime **spawns and supervises** each `scanners/scan.py`, calling
`scan(inputs, ctx)` every `interval_seconds` and owning everything downstream — signal validation,
sizing/execution, the two-phase DSL exit, risk guard-rails. **There is no separate scanner daemon, no
`push_signal`.** Ops owns the deployed lifecycle. Deploy is **one verb**, run as a **detached job**:
funds preflight → wallet create+fund → runtime install → one observed scanner tick. It returns in ~1s
and you poll until it is terminal. `senpi …` is the runtime's own CLI and works while the agent sleeps; where it answers *not installed on this box yet*, run the same command as `openclaw senpi …` (same flags, output and exit codes).

```
senpi validate <recipe-dir>  # 0a. does it RUN? records the proof create needs
python3 /data/.openclaw/skills/senpi-strategy-ops/scripts/deploy.py validate <id>  # 0b. preflight — structurally deploy-ready? (no money, nothing installed; a bare id is fetched to disk)
python3 /data/.openclaw/skills/senpi-strategy-ops/scripts/deploy.py fork <id>  # 0c. their copy on disk — only when levers move before funding
python3 /data/.openclaw/skills/senpi-strategy-ops/scripts/deploy.py create <id> --budget <usd> # 1. THE FUNDED PATH: forks it under their username, proves it, starts the deploy
python3 /data/.openclaw/skills/senpi-strategy-ops/scripts/deploy.py settings <id>  # variation keys
python3 /data/.openclaw/skills/senpi-strategy-ops/scripts/deploy.py status  # 2. read the job until terminal; the verified report (read-only)
python3 /data/.openclaw/skills/senpi-strategy-ops/scripts/status.py   # what am I running? (+ health)
python3 /data/.openclaw/skills/senpi-strategy-ops/scripts/close.py <id> | --all  # teardown one strategy | EVERY open strategy and simulation
```
**Public simulations and forks.** Every simulation shows on Discover from its start; never offer to publish one. "Hide <sim / group>" or "private" → `simulation_set_public` `public` false, "make it public" or "show it again" → true (`ids`, or `groupId` = `identity.group.id` from `strategy_list {simulation: true}`); free, no quote. Say others see its name, settings, results and chart under an anonymous label, never its wallet, positions or fills. "Fork simulation <id>": `simulation_public_get {id}`; `forkable` false → quote `forkBlockedReason` and stop. Else `senpi deploy --fork-of <id> --dry-run` (`--budget` if named), show the quote, end the turn: the request is never the yes. Refused → quote it, stop; never `create --fork-of` or a fresh deploy. After their yes, the same with `--user-said-yes` for `--dry-run`, then `senpi deploy fork-status <requestId>`. "… and change X" is not applied: say so.
**"Install"/"reinstall <name>" = `deploy.py create <id>`** — a strategy is a package, not an openclaw/clawhub skill; not on disk just means fetch it by id. **`E_CATALOG_UNREACHABLE`** (catalog fetch refused): tell the user the catalog can't be reached, try again in a few minutes; end the turn. Never curl, clone, copy or hand-build a catalog package. **Fund through `deploy.py create|runtime <id>`, not through the bare verb.** Both resolve the package,
run the structural preflight, then start the runtime's `senpi deploy` job, poll it, and relay its
report **verbatim**.
Both call `senpi call senpi.*` (~1 s; `openclaw gateway call` only when `senpi` sent nothing): read the job with **`deploy.py status`**.
"Hard stop?" Yes: `max_loss_pct`, exchange stop from entry (1x LONG at 100: none). `enabled: false` ends trailing only; never "fix" it.
**Always tear down through `close.py`** (one `<id>` or `--all`) — it deletes the runtime *and* closes
the strategy. A raw `strategy_close` MCP call closes the strategy but **leaves the runtime
registered**, which collides on the next deploy.
**`close.py` is never a repair.** It market-exits every position and returns the funds; a deploy after it is a
NEW wallet whose scanner state starts empty — needed only when `update` refuses `E_UPDATE_WALLET_CHANGED` (below).
"Relaunch", "restart", "redeploy", "fix it" → the read-only `deploy.py verify` on the id they run (`status.py`
lists their fork). VERIFIED = nothing to relaunch; "my edit isn't live" / "it isn't trading" → `status.py <id>`,
its ✎ / ⏸ rows; healthy but has never traded → its binding gate, threshold and universe count, never "being
selective" ([`references/liveness-verification.md`](references/liveness-verification.md)). A step verify marks `RUNS THE DEPLOY VERB` needs their yes first: `runtime <id>` starts trading
the wallet it adopts, `create --budget` funds a NEW one (say the amount). PAUSED has no resume: tell the user,
run nothing. **What is being closed decides the verb.** Trades ("close my trades", "the shorts", "flatten") → **flatten, keep it running** ([steps](references/lifecycle.md#flatten--close-the-trades-keep-the-strategy)): `strategy_close_positions` naming only the coins they asked for — never `coins: []`, never omit `coins` (that offboards the wallet). Close only on the *strategy* ("close / tear down <strategy>", "withdraw", "return funds") → `close.py`, or a yes to "the strategy shuts down, every position closes at market, funds return to main". Unsure → ask.
A bare "stop" / "pause" / "stop trading" is ambiguous: ask once, "turn on watch-only (no new entries; open positions keep their DSL stops) or close everything at market?" Watch-only is `decision_mode: none` (below). Never call the MCP `strategy_pause` on a runtime strategy: it is for mirror strategies and has no resume.
Pass the **strategy `id`** for a CATALOG strategy (e.g. `spider`), fetched if not on disk; for a
**locally-authored package, pass its DIRECTORY path**. Either way the package belongs in the **durable
strategies root** (`SENPI_STRATEGIES_DIR` if set, else `/data/workspace/strategies`) and **never inside
a skill directory** (a skill update deletes it). Mechanics + state machine: [`references/lifecycle.md`](references/lifecycle.md) · manifest schema: [`references/strategy-yaml-schema.md`](references/strategy-yaml-schema.md).

## Deploy — one lifecycle: start the verb, poll `status` until terminal

> **`status` is the gate, not a suggestion.** A strategy is LIVE only when the deploy report's `overall`
> is **`live`** — every instance created + installed + a **verified scanner tick observed**.
> `installed-unobserved` means the tick was NOT seen inside the wait window — not failure and not
> success; say exactly that. Never report "live" off a started job, a running phase, or an install alone, nor a VERSION off the catalog; quote deploy's own `package <id> vX.Y.Z`.

**Step 0 — resolve which strategy.** The user's word ("spider") is a strategy **`id`**. Confirm it
exists in the registry (`curl -s https://raw.githubusercontent.com/Senpi-ai/senpi-skills/refs/heads/main/strategies/catalog.json`);
no match → hand to **senpi-strategy-discover**.

**Step 0.5 — preflight (required).** `deploy.py validate <id>` reports every structural + render
issue in **one pass**, with **no money moved and nothing installed**. It also **reports** the live
universe the verb gates pre-money (a network read needing `SENPI_AUTH_TOKEN`).

**Preflight is two questions, two commands.** `senpi validate <recipe-dir>` answers **does it
run** — one real tick against live read-only data, no wallet and no funding — and **a `PASS` is also
what RECORDS the proof `create` refuses without**. So it is **validate → deploy, per instance**: **one
run per instance, pointed at the dir holding that instance's `runtime.yaml`** (the package root for a
flat package, the instance's own dir once `strategy.yaml` lists them), and an edited package needs a
fresh `senpi validate` before the next `create`. **`UNPROVEN` (exit 2) is not a pass.**
`deploy.py validate <id>` answers the other question, **is the package well formed**. Do not deploy a
package that has not returned `PASS`. The proof: [`references/lifecycle.md`](references/lifecycle.md).

**Step 0.75 — the walkthrough (REQUIRED before a live deploy's budget question).**
**Simulate first, unless asked for live:** a new start gets `deploy.py plan` (as is plus 2–4 variations, quoted), relayed as given. If it exits `[E_SIMULATIONS_OFF]`: no simulation pitch or question, live only. A live ask ("deploy spider live with $50") or taking a simulation live: no pitch. A bare "install spider": one line. `status.py --recent` mostly live: ask "go live now, or simulate a few options first?". The package is on disk. Read their username first (`user_get_me` → `userName`; none → ask what to call it). Before you ask for a dollar, read `strategy.yaml` (`catalog:`)
and each instance's `runtime.yaml` and say it **all in bullets — plain words, no YAML, no config keys**:
**what it does** (three bullets: the signal · when it enters · how it exits), **how it is set** (the
post-live block's four lines), **two levers** worth a look (one for `tier: starter`) — each named by what
it controls, never by its key (*"How much of the wallet each position uses —
15%: about $95 of margin per position on your $635"*), the **fee load and the design budget**, and **the
name as a fact, never a question**: *"It deploys as **Ignas's Phalanx** (`ignas-phalanx` in your strategy
list) — say a different name if you want one."* Then one question, leading with the change: *"What do you
want to make yours — shift one of these, or add a rule of your own? Or say **go** to run it unchanged."* A bare "go" / "deploy" / "yes" = as-is under their name; a status
check ("did you finish?", "how's it going?") is not a yes. Never a gate, never re-asked; the budget question follows the answer. Cost class is a fact said when asked, never a reason to pick a template; named installs get it too. Below the design budget, a guardrail removed or a threshold lowered:
the consequence in one line and an explicit yes, never "done". **The fork is the verb's job:**
`deploy.py create <template> --budget <usd>` reads their username itself, copies the template to
`<username>-<template>` under the durable root, rewrites its identity (`id`, `catalog.name`, runtime
name/group/description, `forked_from`), proves and deploys it; `--name "<their words>"` for a name of
their own; `deploy.py fork <template>` copies first when levers move (the edit path on the fork,
then `create <dir>`). Any `Source strategy id` hand-off: walkthrough.md. Never drop its `--fork-of`: a refusal asking for a name means ask the user for one. A user ID is never a name; with no username to read, a bare template id is **refused**. The
lever language, the name rules, the fork, and — for a VARIANT template — the one extra bullet naming what it varies from: [`references/walkthrough.md`](references/walkthrough.md). **One simulation skips it** ("simulate Hawk with $50"): no walkthrough, no levers, no name line, unless a `Source strategy id` hand-off came: its walkthrough.md section applies, name included. Quote it with `deploy.py plan <id>` (`--budget` if named; `--budget-choices` only to offer amounts) and relay it as given: its cost is this simulation's, never `creditsPerHourAfter`. Named settings: `plan <id> --variant` with all of them, `;` between. On a yes in their next message (never the request itself), `deploy.py start-plan <id> --user-said-yes` (`--budget` for a choice). No budget named: $1,000 for a new simulation. **A replacement** ("replace X with a version that…", "improve X and replace the running one", or closing X and starting its package or variation again) starts at X's `initialBudget` from `strategy_list {simulation: true}` unless the user names one: in each variant's `budgetUsd`, or `--budget` on `deploy.py plan <dir>`; the quote states that budget and `start-plan` sends it. Create nothing before the yes: quote with `plan … --replaces simulation-<id>` (X's) and start it with one `start-plan` on the yes, which stops X once the new one runs; never `close.py` X yourself, before or after. Report its row as a batch's. A package of several wallets (`wallet_count` above 1) is quoted once `deploy.py validate <id>` put it here: `plan <id>`, relayed, end the turn; on the yes, `start-plan <id> --user-said-yes`. It quotes and starts the user's own copy, edits and all (`plan` makes it when none). Until the runtime can start every wallet of a simulation together, it refuses that quote and `plan` says so: tell the user it cannot be simulated on their agent yet. A quote that fails starts nothing: say its cost could not be read and nothing was started. **A local package** (no catalog id): `deploy.py plan <dir>` (variations as `--variant` lines: the design and every variation are one batch; `--forked-from <id>` for a `Source strategy id`), relayed, end the turn; on the yes, `deploy.py start-plan <dir> --user-said-yes` (it refuses without that plan): one plan, one yes, one `start-plan`, not one per variation; never call `senpi.deploy.startSimulation` yourself. A live deploy, a simulation going live and several simulations keep what they have.

**Say how often it will trade before you fund it.** One line: the number and what makes it go quiet —
a measured rate if you have one, otherwise the CEILING from `max_entries_per_day`, `slots` and the
cooldowns, said as a ceiling. A user who is not told reads normal silence as breakage. Never quote a rate off the package NAME. Detail:
[`trade-frequency.md`](../senpi-strategy-discover/references/trade-frequency.md).
**A strategy with a concentration sibling: name it once before you fund.** If the requested id's family
(`catalog.varies`) holds a member with fewer `max_slots` / higher `leverage_max`, say so in ONE line with
what a stop costs on each (`max_loss_pct x marginPct / 100`), then deploy the one they NAMED unless they
switch. Read the axis off those two fields, never off tags (`penguin-x5` is tagged `concentrated` at HALF
the leverage). Wording: [`variant-families.md`](../senpi-strategy-discover/references/variant-families.md).

**Step 1 — start the deploy.** Budget splits across instances by `funding_share`, **min $10 each** (the
platform wallet floor) — **ask for the amount now — after the walkthrough, never before it — and confirm
it**. Two tiers, and only the first
stops anything: below the $10/wallet floor the deploy **refuses**; a wallet left with less than **its
own** sizing needs still **deploys**, with a `[W_BUDGET_BELOW_STRATEGY_MIN]` warn to relay.
```
python3 /data/.openclaw/skills/senpi-strategy-ops/scripts/deploy.py create spider --budget 300  # username PurpleFrog → purplefrog-spider, "PurpleFrog's Spider"
```
It validates locally, starts the job — which itself refuses pre-money on a dead universe — then polls
the job's record (`senpi.deploy.status`, the same read `deploy.py status` does) and prints its report verbatim. Flags: `--decision-model <model>` (only for a
`decision_mode: llm` action), `--tick-wait <s>` (tick-observation window, default 120; **`0` skips it
and can then never report `live`**), `--max-wait <s>` (ACTIVE-wallet wait, default 150 — an explicit
value also becomes `deploy.py`'s own poll budget), `--json` (clean stdout, notes on stderr).

**Re-running `create` is how you resume**, and it never double-funds: the verb reconciles first and
**adopts a wallet that already exists**, then installs whatever is still missing rather than funding a
second beside it. The **`--budget` is a hard target**: if the live balance can't cover it the deploy
**refuses** with the exact shortfall and **NEVER silently funds less** (the "$1,000 → $10" failure).
Fund/free USDC or confirm a smaller amount, then re-run — **never lower `--budget` to dodge a funding
error**. When the user names a budget per strategy ("$1k on X, $2k on Y"), deploy each with its own
and **confirm the split before funding**.
**A strategy an outside AI uploaded** (listed by `deploy.py call senpi.packages.list`, or a simulation made from one) can go live only from one of its simulations, as below, after the user approves that exact code. In that take-live `<strategy>` is its id as `senpi.packages.list` lists it, or the simulation id: `create` finds the stored package. The take-live is refused first (`E_UPLOADED_PACKAGE_NOT_LIVE`). When the refusal names `senpi_approve_live_code` and a `packageDir`: relay it, ask if they approve this exact code trading real money, on yes call `senpi_approve_live_code` with that `packageDir`, then rerun the same take-live. When it says the strategy stays a simulation, this box can't take it live yet: say so and stop; never call `senpi_approve_live_code`. Changed code (a re-upload) is refused until approved again. Never copy its files into the strategies root, fork, rename or deploy it any other way; never send the user to the Senpi app for its simulations. **Taking a simulation live** ("take Puffin v13 live", "take the lev3 one live"): it goes live from the package that simulation ran, with the settings it ran with; never choose a strategy to go live in its place. Read what it ran first: `deploy.py call senpi.packages.get --params '{"simulationId":"simulation-<id>"}'` (its `strategyId` and `settings`). Confirm in plain words the settings that go live, read from that answer (*"Hawk at leverage 3, as it ran"*), never the strategy's defaults: the walkthrough's "how it is set" comes from that answer too, with no levers and no name line, since it goes live as it ran (a change is a new simulation first). Its budget was virtual: ask for a real-money amount and confirm it as for any live deploy; never reuse the simulation's. On the yes: `create <strategy> --budget <usd> --from-simulation simulation-<id>`, `<strategy>` being the one the simulation was started from, unchanged: the box deploys the simulation's own package, so relay the deploy's line saying it takes the simulation live from its own package. That read or the deploy refused for the simulation's package (`E_PACKAGE_NOT_FOUND`, `E_SIMULATION_PACKAGE_NOT_FOUND`, `SIMULATION_PACKAGE_MISMATCH`): relay it and stop; never drop `--from-simulation` or deploy the strategy as it is unasked.
**Running variations** ("run 3 variations of Penguin", "try Penguin with a 4% stop"): **nothing starts before the user says yes to the list, on every start path**: **variations that change only settings start as one batch.** A setting is a value the strategy already has: `strategy.<key>`, `scanner.inputs.<name>`, `entry.<param>`, `exit.<path>` or `risk.<path>`. Find each key with `deploy.py settings <id>` first (it also confirms the id: no catalog fetch); failed or not listed: read the strategy's files. Quote with `deploy.py plan <catalog id> --variant "<label>|<key>=<value>[;<key>=<value>…]|<what it tests>"` (one per variation, `;`-separated full keys (`scanner.inputs.minScore=3`); never drop a setting the user asked for; "standard" is the design: `--variant "<their word>|-|the strategy as it is"`) and relay it as given; on a yes in their next message, `deploy.py start-plan <catalog id> --user-said-yes`: it starts exactly that batch, no fork, no `create`; relay its report as given (over 5: a count line plus each non-running row with detail) (exit 6 = still starting, `deploy.py batch-wait <requestId>` again until it exits other than 6; never start them again). A row `interrupted`: the exit-code table's rule (restarts run under the same yes: no new plan, no new yes); never `senpi.deploy.startSimulation` or `openclaw senpi deploy -p … --simulation`. Never send `startBatch` with `"dryRun":false` yourself except for what `plan` cannot quote (`parentId`, budgets that differ): the call below with `"dryRun":false`, `"userSaidYes":true` and a new `requestId`, only on a yes in a later message; then `batch-wait`. **All variations asked go in ONE `plan`, however many (50 is one plan: it splits them into batches of 20 itself); ONE `start-plan` on the yes starts all**: never one plan per batch, never `plan` after the yes (`E_ONE_PLAN` / `E_PLAN_ON_RECORD`: do its `Next:`; `--new-request` only when the user's latest message asked for a different set). A quote whose credits do not cover all of it says so: tell the user before you ask; `start-plan` then starts all or nothing (`E_CREDITS_SHORT`: its `Next:`). `E_BATCH_TOO_LARGE`, `E_NO_QUOTE` or `E_NO_PLAN` = stop: never start it another way; a refused start prints its `Next:`: do exactly that; never ask the user twice for one batch. Only a variation that changes code is its own package: `deploy.py fork <that package> --name "<variation name>"` (a package already the user's fork is copied with its edits; never edit the parent's directory), edit the copy, then `deploy.py plan <copy dir>` and, on its yes, `deploy.py start-plan <copy dir> --user-said-yes`: its own plan and yes. **The count is the count:** never start a base the list did not show; 5 asked = 5 simulations. Each book (`instances`) is its own simulation: 2 books × 5 variations = 10, so the list, the cost and the reply give both counts. A batch holds up to 20 simulations; `plan` splits one request into as many as it needs, under one quote and one yes. **Show the batch, then start it on a yes.** Before the first create, in one message (over 5: a line per group, as `plan` prints): every variation of the count, each with its name, what it changes from the strategy as it is in plain words ("the strategy as it is" for the base), and its budget ($1,000 when none is named, or for a replacement the replaced one's); the total budget; that each runs on virtual money (never call a simulation real); and the cost, from `deploy.py plan` (never `create --dry-run` or a catalog `call` dry run); what `plan` cannot quote takes this: `deploy.py call senpi.simulations.startBatch --params '{"requestId":"quote-<id>-<unix seconds>","strategy":"<catalog id>","budgetUsd":<budget>,"dryRun":true,"variants":[{"label":"<name>","budgetUsd":<its budget>,"settings":{…}}, … one per variation, as you will start them]}'` (`"parentId":"simulation-<id>"` replaces `strategy` for a simulation's variations). The batch's `budgetUsd` is what a variant without its own starts with: when budgets differ, each goes in its variant's `budgetUsd`, never their total as the batch's `budgetUsd`; read each budget back from each row's `budgetUsd`. Quote its `creditsPerHourAfter` (credits an hour for all they run after these start; ×24 a day) and any `would_refuse` row's `detail` (unknown key: fix it before you show it). Then ask; create nothing until the user says yes. A refused or unreadable quote starts nothing on any path: say its cost could not be read, never an estimate of your own. Start exactly what you showed; if they change anything, show the new batch and its cost and ask again. One simulation needs no list: Step 0.75's one-message confirm. A running simulation's variations (`parentId`) join its group as the next vN. **A variation refused or failed = stop there**: start nothing more and ask exactly: *"<name> failed: <its row's detail, in its own words>. Should I run them as standalone simulations (each its own strategy, not a variation of <parent>), retry, or stop?"* Never say nothing was created unless the row does, or start them another way.
**Simulations: running, ranked by return.** To the user it is a "Hypersim" (plural "Hypersims"); `simulation` stays in commands, ids, flags, tool names and a line a command prints, relayed as given. Always call a running Hypersim "running", never "live": "live" means real money. Where a read answers `live` for a simulation (the batch's `phase`, `deploy.py`'s `overall`), say "running": in the message after a batch starts, a status column, and the **How it runs** block. "Show my best simulations" ranks them by return, unless the user names another measure (Sharpe ratio, drawdown, win rate, trade count): then rank by that one. Either way, say which measure ranks them. "How are my simulations doing?" and any status of several rank the same way, best first. Return is each one's `simulation_metrics.return_pct` from `strategy_get_pnl_and_account_value_history` (`strategy_wallet` = its wallet), quoted as written, never computed; a null one goes last with its `not_available` reason.

`deploy.py` polls for ~150s and then **returns** (exec says "Command still running" after 10s: `process poll` it until it exits) — with one bounded exception, the stale-proof repair
([`references/refusal-playbook.md`](references/refusal-playbook.md)), whose note reaches stderr
*before* validation starts, so **a call killed mid-repair still says nothing was created**: read
`deploy.py status`, and do NOT re-run `create`. A job still running at the lapse is **exit
`6` / pending** with the snapshot and the command to watch it — normal on a slow funding leg or a long
scanner interval, **not** a failure and not a reason to re-run `create`. Nor is exit `1` with **a job MAY BE RUNNING** (a lost START reply): run `deploy.py status` until it shows the job (by its request id, or the start time named) with an outcome, and never re-run `create`.

Inside the job, per instance: **reconcile → preflight → create → install → observe** — the phase names
`deploy.py status` prints while it runs; an existing live wallet is adopted at reconcile, never
duplicated, and only a **fresh** tick counts at observe. Per-step mechanics:
[`references/lifecycle.md`](references/lifecycle.md).

**Only one deploy runs at a time.** A second start is refused, naming the running job — watch that one.
**There is no `cancel` verb:** undeploying is closing the strategy (`close.py <id>`), not stopping the
job; a wedged deploy abandons itself at a step boundary and frees the slot on its own.

**Step 2 — read `deploy.py status` until it is terminal.** While running it prints the phase
as an in-progress fact; once terminal, the per-instance report with its evidence quoted (`totalFunded`,
the scanner row's `lastRunStatus`/`runCount`).

**Terminal outcomes** — the exit code and the report's `overall` are one branch table (for both
`deploy.py status` and `deploy.py create`):

| exit | `overall` | Meaning | What to do |
|---|---|---|---|
| `0` | `live` | every instance installed **and** a scanner tick observed | report live + the **How it runs** block. A `[W_BUDGET_*]` warn may ride a `live` report: relay it; it did **not** stop the deploy (see the relay contract below) |
| `4` | `installed-unobserved` | installed, no tick seen inside `--tick-wait` (or `--tick-wait 0` skipped the check) | say exactly that; check `senpi scanner -r <runtimeId>` in a few minutes. External scanners legitimately tick on long intervals. **`--tick-wait 0` can never report `live`** — nothing was verified |
| `6` | `pending` | the job still running when the poll budget ran out, **or** the job ended with a wallet still funding | still running: read `python3 deploy.py status` until it shows the outcome, and do not re-run `create`. Ended `pending` (status shows it done): re-run the same deploy command — it resumes and adopts the wallet |
| `2` | `refused` | a gate said no (`[E_FUNDS_*]`, `[E_VALIDATE_*]`, `[E_UNIVERSE_NOT_LIVE]`, `[E_STATE_AMBIGUOUS_WALLETS]`, `[E_INSTANCE_BINDING_UNKNOWN]`, `[E_WALLET_OWNED_BY_OTHER_PACKAGE]`, `[INVALID_REQUEST]`) | **do what the refusal's code says**; per-code depth in [`references/refusal-playbook.md`](references/refusal-playbook.md); nothing was created past it |
| `3` | `failed` | a step genuinely failed (backend rejection, install error, scanner erroring) | read the quoted cause, fix it, re-run — **except `[E_INSTALL_INDETERMINATE]`** (an install whose outcome is UNKNOWN — nothing to fix, and the money may still be out: do its read first) **and `[E_WALLET_INSTALL_IN_FLIGHT]`** (a race, not a defect: "fix it" is not "clear the stuck install"; **never** `runtime delete` here) **and a backend `SERR124`** (this account's pool of strategy wallets is empty, per account; nothing was created or debited: tell the user, route it to Senpi support, one later attempt after they confirm, never a retry loop) **and a backend `SERR183` / `SERR184`** (the user's plan limit on running strategies / new strategies per billing cycle (the last 30 days when there is no billing cycle); nothing was created: quote the limit, offer closing one themselves (`SERR183` only), waiting until the stated time (`SERR184` only: when the count resets or the next start frees up) or an upgrade; never retry, never close a strategy for them, never split the deploy into smaller creates). All of these: per [`references/refusal-playbook.md`](references/refusal-playbook.md) |
| `5` | `interrupted` | a runtime restart killed the job mid-run | **nothing resumes on its own**: re-run the deploy; it reconciles. A simulation restarts through its batch: `deploy.py runtime <package> --simulation`. **A batch row `interrupted`: first check whether it runs (`batch-wait` already does; `running (job record lost)` = it runs). If every interrupted row runs, restart nothing; else run once `deploy.py runtime <package> --simulation --request-id <the batch's requestId>`: it restarts only what is not running. Never start a new plan or batch for versions of a batch already started (`E_BATCH_ALREADY_STARTED`: its `Next:`).** |
| `9` | — (no report) | out of memory: a call here was SIGKILLed | stop, don't retry or poll now; tell the user what the stop says; safe again when `status.py` exits `0` |

**`2` is any gate saying no with nothing created past it** — the verb's refusals, and `deploy.py`'s own
structural preflight when `create`/`runtime` fail it (nothing started; fix what it names and re-run — a
bare retry refuses identically). **`1` is "could not answer", never an outcome**, and it is also what an
unrecognised status returns, so a new status can never read as success. **`9` is the out-of-memory stop** (a call was SIGKILLed; the same code from `close.py`, `status.py`, `verify` and `update`, and `--json` carries `oom: true`): tell the user what it says and run nothing, not even a poll, until the box restarts or memory frees: safe again when `status.py` exits `0` (it does only once it has read the runtime list; `1` or `9` = not yet). Branch on the code.

**Re-running is always safe.** There is **no local deploy-state file**: the backend strategies and the
runtime registry are the record, so re-running the same command reconciles and adopts whatever already
exists instead of duplicating it. A wallet still **initializing** is **waited for** — but only the
statuses that resolve on their own are (a PAUSED strategy never becomes ACTIVE by itself, so it is
refused, not waited for — see the PAUSED section of
[`references/refusal-playbook.md`](references/refusal-playbook.md)).

> **The verb adopts an existing wallet; tell the user** it **never adds funds to it** ($500 asked against
> a wallet holding $100: the report says the $500 was NOT added — top up separately, or close it and fund
> a new one, a market exit), and re-running never makes a fresh wallet.

> **Do NOT improvise.** A package strategy is a **runtime-supervised scanner** — deploy it **only** via
> `deploy.py create|runtime`. Never substitute a raw `strategy_create_custom_strategy` MCP call: that
> makes an **empty** custom-position strategy, not the running scanner, and it carries no attribution.
> Never reach for `senpi runtime create` — it is internal and skips the funds preflight, the
> attribution and the verified tick. Funding is **automatic**, drawn from the funding wallet's Hyperliquid **perps** balance only; spot USDC does not count (only the user can move it — Balances in the app), and EVM balances do not bridge in.
> **Follow the refusal's code, exactly**: [`references/refusal-playbook.md`](references/refusal-playbook.md).

### Refusals and warns — the relay contract

Every refusal and warn is **rendered by the runtime against the state it actually read**, and names its
own next step. So:

- **Relay it verbatim** — **the figure it names, not one beside it** (a report carries the requested
  amount too; quoting that one is the wrong number). Never re-derive a number or a lifecycle claim.
- **Execute the step it names** — never improvise one, never widen its scope. If it names a read-only
  triage, that is the step. **Never substitute a destructive escape for a named non-destructive one.**
- **If it names no command, that is the answer**, not a gap for you to fill. Some reports
  deliberately carry none, because no safe command exists for that state.
- **`W_` is advisory — it blocked nothing.** Never report a deploy as failed *because of* a warn,
  and never close a wallet over one. A warn rides `failed` and `pending` reports too, so `overall`
  still decides whether it went through. `E_` means refused or failed.
- **One report, one teardown instruction.** Where `[E_ROLLBACK_INCOMPLETE]` appears it owns the
  cleanup — do that first, follow its command exactly, and **tell the user either way**: a funded,
  unwatched wallet is never left unreported.
- **A pre-money gate says what THAT RUN did, not what exists.** The universe and proof gates read one
  instrument list, or the package's own files, and stop before reading this package's live state — so
  their "nothing was created" is scoped to that run. Never widen it to "there is no wallet": on a
  resume the package may already own a funded, live wallet, and the unscoped sentence is what funds a
  second one beside it.

**Two money rules the report cannot enforce for you** — and, when a code fires, the per-code depth is
in [`references/refusal-playbook.md`](references/refusal-playbook.md):
- **Never lower `--budget` to clear a funding refusal without asking the user.** `[E_FUNDS_SHORT]`
  names the exact figure it *can* fund — offer it as a choice, alongside depositing more.
  `[E_FUNDS_BELOW_FLOOR]` means **no** budget is valid: help the user deposit
  (`senpi-deposit-withdraw-transfer`), and never suggest a smaller one.
- **Which wallet is which is the USER's call.** Where a refusal lists live wallets
  (`[E_STATE_AMBIGUOUS_WALLETS]`, `[E_INSTANCE_BINDING_UNKNOWN]`, `[E_WALLET_OWNED_BY_OTHER_PACKAGE]`),
  relay the list and ask. Triage is read-only — run the read the refusal names (`status.py <id>`, or
  `senpi status` / `strategy_list`). Never close or recreate to "start clean": that can tear
  down a funded live strategy, and a wallet stamped for another package holds someone else's funds.

### Report from the structured output, not raw logs

Then always close with the **How it runs** block below. `funded` is the backend's `totalFunded` and the tick line is the scanner row's own fields: **quote both verbatim** (the document's shape: [`references/lifecycle.md`](references/lifecycle.md)).

### The funded path — `deploy.py create|runtime`

Both resolve the package, preflight it, start the **same** verb and print its report verbatim, with
the verb's exit codes: a failure exits 3, never 2, so **branch on the whole table**, never `== 2`
alone. **`create` and `runtime` are one path under two names** — either resumes, adopting what exists.
Depth: [`references/lifecycle.md`](references/lifecycle.md).

> **`deploy.py verify <id>` is READ-ONLY** — it starts no deploy, funds nothing, installs nothing and
> **fetches nothing** (on-disk packages only). It quotes MCP `strategy_list` + `senpi runtime
> list` + `senpi status --json`, plus the last deploy job's `[W_*]` warns when that job was
> this package's; it never re-derives a status or a number. Exit codes are its own: **`0`** verified ·
> **`3`** not verified (it names, per instance, what is missing and the one non-destructive next step
> for that state) · **`1`** could not check (a read it needs failed — that is **not** "not live";
> re-read) · **`9`** out of memory: stop, don't retry or poll now; safe again when `status.py` exits `0`. **The resume is always `create`/`runtime`, never `verify`.** A wallet's `skillName` stamp it
> quotes is **never proof of who created the wallet** (any caller can write any stamp). Mechanics, the states it will and will not steer at, and the codes it can name:
> [`references/lifecycle.md`](references/lifecycle.md) ·
> [`references/refusal-playbook.md`](references/refusal-playbook.md).

Host prerequisites and install: [`references/lifecycle.md`](references/lifecycle.md#host-prerequisites-and-install).

### Final step — tell the user HOW each strategy runs (REQUIRED on every deploy)

The user just funded a strategy; the last thing they see must explain **how what they funded behaves**, not just "it's live." After the `live` report, ALWAYS close the confirmation with a compact **"How it runs"** block per deployed strategy (per instance when their configs differ). Read every value from the **deployed `<instance>/runtime.yaml`** and the package **`strategy.yaml` catalog**; never invent a number. Three things, plain language, no raw YAML:

- **Cadence — how often it acts.** From the `external_scanner`'s `interval_seconds`. If `inputs` carry a slower *decision* clock (`recalibrationHours`, `thesisRefreshHours`, `regimeRefreshHours`), lead with THAT and note the wake interval. Translate to human: `interval_seconds: 300` → "scans every 5 minutes"; `interval_seconds: 21600` + `recalibrationHours: 168` → "re-reads the whole market **weekly**, waking every 6h to act on that read."
- **Scoring — what it grades and the entry bar.** One or two sentences: the catalog `belief_plain`/`thesis` (what signal it scores) + the runtime `inputs` gate (`minScore` and the conviction bands, `leverageTiers`/`marginPctTiers`). e.g. "ranks the book by relative strength + smart-money lean; opens a name only above its score threshold, sizing bigger at higher conviction (leverage steps up base→apex)."
- **Protection — the DSL exit ladder.** From `exit.dsl_preset`: the hard stop (`phase1.max_loss_pct`), the profit-lock ladder (`phase2.tiers`: first `trigger_pct` → top `lock_hw_pct`), and any time cut (`weak_peak_cut`/`hard_timeout`). State whether it has a manual close action or is **DSL-only** (no `CLOSE_POSITION` action → "no manual exits: the stop does all the selling"). e.g. "hard stop at −18% from entry; a trailing floor then locks profit from +8% to +80%; a stalled position is cut at 48h." Say every stop twice, as ROE and as price: the price distance is **ROE ÷ leverage** (15% ROE at 5× is 3% from entry, at 2× 7.5%); quote both from the recipe, never a computed table: one off by the leverage factor sells a leverage change the user did not understand.

- **Cap — how many entries a day.** From `risk.guard_rails.max_entries_per_day`: say the number, and that once it is hit the runtime logs `Runtime paused: Max Entries/Day` and opens nothing until 00:00 UTC, its own rule, not a fault. While it holds, `status.py` shows the row as **⏸ paused** (health stays ✅). Before raising `marginPct`, say `max_entries_per_day × marginPct`: the share of equity a day may commit (4 × 20% = 80%, where the venue starts warning); above ~60% say so and get a fresh yes, and never present the warning that follows as a market event.
- **Ownership — one line, the name first.** *"**PurpleFrog's Starling** is live — `purplefrog-starling` in your strategy list, saved at `/data/workspace/strategies/purplefrog-starling/`.
  Say 'widen the stop' any time; it applies in place — no close, no new wallet."* Never "Starling is live" — the template's name is not theirs (the update path below).

Keep it to ~5 short lines per strategy. Multi-instance packages whose legs differ (e.g. a long book vs a short book, core vs ballast) get one block each **or** a shared block that names the per-side difference. This is what turns "it's live" into "here's exactly how it trades" — required even when the user didn't ask.

## Monitor — what am I running? / is it actually live?

**"What strategies am I running?" / "list my strategies" / "is my fleet healthy?"** → **Read the scanner fields by `scheduleMode` — the same value means different things.**
On `interval`, `runCount` climbs **every tick** (complete, skip and error alike; the signals it emitted are
`signalsProduced`, a separate counter). On `external` — every signal scanner the catalog ships; `position_tracker`
is `interval` — the scaffold POSTs on every tick, but an empty list updates the liveness clock and returns before
ingest, so `runCount` climbs **only on an accepted signal or an error**, `initialized` stays `false` until the first non-empty
POST, and `intervalSeconds: 0` / `nextRunAt: null` are the correct values rather than an unwired runtime.
`lastAliveAt` is the tick. So `runCount: 0` with a fresh `lastAliveAt` is a scanner finding nothing, not one that
never ran — and the recipe's own `interval_seconds` is the scaffold's POST cadence, so a file saying 60 while the
runtime reports 0 is not a contradiction either
— never call a strategy dead without checking its ticks first (`events/events.jsonl` is not a tick log: an `ok` tick with no candidates writes nothing there, so its `tail` is only errors; judge ticks by `health` + a fresh `lastAliveAt`): never a fault, never a reason to close and recreate (each new strategy wallet costs a real creation fee); the fix for "it isn't trading" is the gates or the budget, applied in place (below). A scanner interval under 60 s on a small book is fee churn: refuse it with the arithmetic (fills × fee against the budget), not a claim about timing. Decision tree: [`references/liveness-verification.md`](references/liveness-verification.md).
**"Why hasn't it traded?" (a strategy or a simulation) always says when it last checked and what it saw:** `deploy.py call senpi.getScanners --params '{"runtimeId":"<runtime>","limit":3}'`, then the signal scanner's `lastCheckAt` as a UTC clock time with how long ago, and the newest `scanner.empty_scan` `summary` quoted ("last checked 22:19 UTC, 3 minutes ago: Scan found no signals"). A summary of only "Scan found no signals" carries no values: say the strategy does not record what it compared, and never present its rulebook as what it saw.
`python3 /data/.openclaw/skills/senpi-strategy-ops/scripts/status.py` (`<id>` filters, `--fast` skips the per-runtime health call, `--json` for
machine output). It is the single source of truth — live `strategy_list` ∪ `runtime list` (the same runtime-CLI
read `senpi-portfolio` also quotes — neither surface independently confirms the other), never the
ephemeral deploy state — so **don't hand-compose `strategy_list`**. A strategy with **no runtime is not
"broken"**: it is just not autonomous, and `status.py` labels how it is managed (copy, manual, …) — never
call it idle. The one real anomaly is an autonomous package strategy missing its runtime
(**no-runtime**). Full label set: [`references/lifecycle.md`](references/lifecycle.md).
Two more facts ride every deep row, because health alone misleads on both: **⏸ paused** — the runtime's OWN risk gate (`components.risk`) holds entries (daily cap, loss halt, cooldown), printed with the gate's reason and reset verbatim; health stays ✅ and nothing is broken. A close clears the gate only by market-exiting the book onto a new wallet: say that before you offer one. **✎ running recipe ≠ disk** — the descriptor the runtime renders differs from the package on disk: an edit that was never applied → `deploy.py update` (below).
When YOU call a trade tool (`ratchet_stop_add`, `strategy_close`, `create_position`…) it runs behind the user's trade-approval gate: an unapproved call times out, is **denied**, and returns an **EMPTY** result. Empty = not executed: say the approval timed out and nothing was placed; never report it as done, never re-issue it in a loop (the same rule senpi-trade's guardrail row carries — keep the two in sync).

**"Are my open positions protected? / do they have a stop-loss?"** → the DSL coverage verdict (PROTECTED
/ UNPROTECTED / STOP-NOT-ON-VENUE) — a separate read, not the runtime list above. Key trap: an
unprotected position is an **absence** in `senpi dsl positions` — reconcile the tracked set:
[`senpi-trading-runtime/references/dsl-protection-check.md`](../senpi-trading-runtime/references/dsl-protection-check.md).

Do **not** trust "runtime: running" alone. A strategy is **live** only when its runtime is running AND
each instance's `external_scanner` has a recent successful tick. Confirm it on a **read-only** surface
— every one of these is read-only; the money path is `deploy.py create|runtime` (see the funded path
above) and nothing here is it:
- `python3 /data/.openclaw/skills/senpi-strategy-ops/scripts/deploy.py verify <id>` — the per-instance verdict over the surfaces below
- `python3 /data/.openclaw/skills/senpi-strategy-ops/scripts/status.py <id>`: the fleet view + each runtime's own health verdict
- `deploy.py status [<id>]` — the agent's ONE last-deploy-job record
- `senpi scanner -r <runtime_id>` — the scanner rows. External: live when `alive` is recent; `health` second — `degraded`/`unhealthy` + `last=error` + fresh `alive` = a past delivery error (read `reason`); `unhealthy` + `inFlight=true`, or a crash-loop reason = real fault; `unknown` + `alive=—` = not heard from yet
- `senpi status -r <runtime_id> --json` / `state -r <runtime_id> --json`; liveness decision
  tree → [`references/liveness-verification.md`](references/liveness-verification.md); DSL / action /
  position troubleshooting → `senpi dsl|action …` and
  `senpi-trading-runtime/references/runtime-concepts.md`

`runtime_id` = each instance's `runtime.yaml` top-level `name` (`spider-swing`); they all carry
`group: <id>`, so `senpi runtime list` matching `group == <id>` rediscovers them ledger-free.
**Never schedule an agent-turn cron to watch a strategy** — every `openclaw cron` firing is a full model call (a 5-minute job is ~288 a day), and the runtime already supervises it at zero model cost; read it here on demand. A check-in the user asks for: at most twice a day, cost stated first, a yes before creating it.

## Close — stop → trigger → (agent polls)

```
python3 /data/.openclaw/skills/senpi-strategy-ops/scripts/close.py spider  # stop runtime(s) + trigger strategy_close; re-run to poll
python3 /data/.openclaw/skills/senpi-strategy-ops/scripts/close.py --all  # close EVERY open strategy and simulation (all packages) + delete runtimes
python3 /data/.openclaw/skills/senpi-strategy-ops/scripts/close.py --strategy-id <id> | --address <wallet>  # a wallet with NO package at all
```
Per strategy: **stop the runtime** (if live) → **trigger `strategy_close`** (flattens **all** positions
+ closes the strategy, funds returned). `strategy_close` is **async**, so the script **does not wait** —
it returns `closing` and hands polling to you: **re-run `close.py spider`** until it reports `closed`.
**A simulation the user names** ("close my aggressive sim"): match their words against each row's `label` from `status.py --simulation --json` ("hawk aggressive", as Your strategies shows it), then act on that row's `name`.
Re-runs are idempotent. **`--all` closes simulations too** (`--all --live` or `--all --simulation` keeps it to one world). **The user's words pick the world.** Money or live words ("return funds to main", "close my strategies", "withdraw") → `close.py --all --live`: a simulation holds no funds, and a closed one cannot be resumed. "Close everything" or "strategies and simulations" → plain `close.py --all`. When the words don't settle it and `close.py --all --dry-run` lists both, ask once which to close. When it says `Your simulations were NOT closed`, it closed only the live strategies and exits 2: tell the user what it says about their simulations, and run the command it names when it says. **A plain `close.py <id>` refuses and closes nothing when the package also has a simulation, or its simulations cannot be read:** re-run with `--live` or `--simulation`. A `--simulation` close refused: tell the user, re-run when it says. **Two refusals close nothing (exit ≠ 0), and neither has an override:** the runtime inventory (`senpi.listRuntimes`) could not be read, so no runtime could be stopped first (a live runtime would re-enter the positions); or nothing is live but a deploy START never got an answer and its job may still be running. Tell the user why, never call `strategy_close` yourself, and re-run once the gateway answers / `deploy.py status` shows no job running. A close that triggers while that START's job may still be running also exits ≠ 0 (`NOT torn down yet`): the live strategies are closing, but the job may still fund a wallet, so follow the same wait before re-running and never `deploy.py create` meanwhile. **A subset = one run each, sequential, never backgrounded with `&`** ([lifecycle.md](references/lifecycle.md#closing-several)). `--instance <name>` scopes an instance (needs its live runtime to map; else omit
to close all). **Starting over on a new wallet** = `senpi validate` → `close` → `create`, in that order. Discovery is strategy-driven: close also cleans up an attributed package's **orphaned** (no-runtime) wallet, and
**Uploaded code closes by its name too** (`close.py <the uploaded strategy id>`): its live run has no package here, so close.py finds it by attribution. `--strategy-id`/`--address` close one with **no package at all** ([`references/lifecycle.md`](references/lifecycle.md)).

## Applying an edit to a strategy that is already LIVE

"Make my live strategy more aggressive." **The edit is authored in `senpi-strategy-author`**, never here. **Read the runtime's own state first** (`status.py <id>` / `senpi status -r <runtime>`): a `Runtime paused: Max Entries/Day` line or a gate that is not `OPEN` means nothing opens today at any balance: a top-up "for a fifth position" is the wrong advice; free margin for a perp book is the perps `withdrawable`, never spot-side USDC. The clearinghouse alone cannot say why nothing is opening.
**A running SIMULATION is never edited or updated in place:** no `senpi update`, no `deploy.py update`, no edit of its files or of the runtime's state copy. A change to a simulation ("change my aggressive sim to 3x leverage") is always a quoted replacement: `deploy.py plan <id> --replaces simulation-<id>` with the changed settings, relayed, and `start-plan` only on the user's yes in their next message (the replacement rules above). Everything below is for live strategies only.
**Re-running `create` (or `senpi deploy`) will NOT apply it** — it is idempotent, so it adopts the existing wallet and leaves
the deployed scanner as it is.

**Apply it in place — `senpi update`.** No close, no fresh wallet, no market exit; DSL state,
scanner stores and action history survive. `senpi validate <instance-dir>` writes the proof `--apply`
needs, and only a run of it may: **never write, edit or copy `.senpi-proof.json` yourself** — matching hashes are not a validation; if validate cannot finish (killed (rc -9, exit 137, or 'Killed')), the edit is saved, **not applied**: tell the user and stop, and try again only after the box restarts or memory frees (`status.py` exits `0`); `python3 /data/.openclaw/skills/senpi-strategy-ops/scripts/deploy.py update <pkg> --id <runtime_id>` PLANS (the structural preflight, then the verb; add `--apply` to commit; it stops if the box has no `update` verb yet: then STOP too, never a close). **Read the
plan out first**: `dsl_preset` is **forward-only**: new entries only, never one already open (other `exit:`
fields, e.g. `order_type`, DO reach open positions) — never let "tighter" be heard as "my open trades are tighter".
**A DSL change has two targets, and the user picks which: (a) future positions — the file, via `update`;
(b) the positions open now — `ratchet_stop_edit`, one call and one approval per position; (c) both.** Read
both first (the file and `ratchet_stop_list`), show the drift and each position's new floor in numbers, then
ask (a), (b) or (c) — never assume (a), never touch an open position without its own approval:
[`references/editing-a-live-strategy.md`](references/editing-a-live-strategy.md). Call it an **update** to the user, never a
close or a new wallet — those are the market-exit path below; an edit that closes nothing must never sound like one.
**No open positions → only (a), now:** `strategy_get_clearinghouse_state` shows none (never infer it from `ratchet_stop_list`; an open position can have no live row yet) → edit, validate, `deploy.py update … --apply`, read back in the same turn; never park it for "the next position", never offer a row that is not ACTIVE or PAUSED (SL_TRIGGERED, MANUALLY_CLOSED, LIQUIDATED, ADL, DELETED) as a template — reference §4.
**Saved is not applied.** `update` without `--apply` only plans — its first line reads `Dry run for <runtime_id> — nothing has been applied.` —
so never pipe `senpi` output through `tail`/`head`. An edit is live only once `--apply` exits `0` and the running strategy
shows the change (the two reads: [`references/editing-a-live-strategy.md`](references/editing-a-live-strategy.md)); until then tell
the user it is **saved, not applied** — never "done" or "live".

**Only a changed `strategy.wallet` needs a new wallet** (`update` refuses it with `E_UPDATE_WALLET_CHANGED`): a close,
which market-exits every open position and drops any custom ratchet ladder — take **explicit consent in those
words first**. Its other refusals name an in-place fix. Everything else: [`references/editing-a-live-strategy.md`](references/editing-a-live-strategy.md). **Watch-only ("stop new trades", "watch only") = `decision_mode: none` on every `OPEN_POSITION` action**, applied with `update`; keep the position tracker and `exit`, so DSL still manages open positions. `enabled: false`, `slots: 0` and `max_entries_per_day: 0` stop no entries (same reference, §Watch-only).

## Invariants

- The wallet-creation MCP call carries attribution **`skillName`/`skillVersion` = the package
  `strategy.yaml` `id`/`version`** (not this skill's); `deploy.py` does it automatically.
- The runtime package is **`@senpi-ai/runtime`** — never `@senpi/runtime`.

