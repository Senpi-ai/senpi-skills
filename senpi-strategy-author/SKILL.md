---
name: senpi-strategy-author
description: >-
  Build or edit the user's OWN Senpi trading strategy — interactively, ONE decision
  at a time. The DEFAULT for every strategy ask: a thesis or an X take, "build a
  strategy", "I have a trading idea", "what should I trade?" (as a strategy ask,
  not a market read), "recommend a strategy" (naming stocks or coins keeps it one: "a
  basket like Apple, Microsoft and Nvidia" is built with those assets, never stock
  research), "set me up", and mandates ("trade for me", "you decide", "be
  aggressive": one or two questions make it a thesis, then build). Also ANY
  strategy that needs DSL (stop-loss, trailing stop, profit-lock ladder): raw MCP
  strategy_create* / create_position calls can't carry a DSL and must never stand
  up a named or protected strategy; a strategy built here does. Builds from scratch
  with the user, or from a template only when they want one and it fits (no template
  search first). Then proposes 3 to 10 variations (scoring, thresholds, entry and exit
  management) to simulate before live (ops `--simulation`, after their yes), or live
  as-is if they choose; straight to live when they ask for live. "How does a simulation
  work?", "is it paper trading?": references/variations.md. Never a scanner
  re-run on a timer. Never asks for a budget to build (asked once, at
  deploy); exits default to letting winners run, stated in price at leverage; the
  user names what you build. NOT for installing (senpi-strategy-ops).
license: Apache-2.0
metadata:
  author: Senpi
  version: "3.37.0"
  platform: senpi
  exchange: hyperliquid
  requires:
    - senpi-trading-runtime
---

# Senpi Strategy Author — build a strategy *with* the user, one decision at a time

You build a strategy **by interviewing the user**, not by lecturing them. A strategy is a deployable
package; the runtime owns execution, sizing, exits, slots, risk, and state. The user only needs to
decide **the thesis** (what to trade and how to score it) and **the guardrails** (how to exit, how
much risk). Your job is to draw those out, one question at a time, and compile them.

> **DSL ⟹ author here. This is the boundary.** DSL — a runtime-supervised exit (stop-loss, trailing
> stop, profit-lock ladder, any managed stop that persists) — exists **only** inside a Runtime 3.0
> `runtime.yaml` `exit:` block, which is what this skill compiles. **Never** stand up a DSL-protected,
> named, or persistent strategy with a raw `strategy_create_custom_strategy` / `create_position` MCP
> call: that path can carry at most a *flat* `stopLossPercentage`, leaves `tradingStrategyName` null, and
> never registers in `installed_runtimes.json` — so the strategy is unnamed, unsupervised, and invisible
> to portfolio/DSL tooling (the confirmed **Decoupling** failure: $3k, three cross positions, *no* DSL,
> no name). The raw MCP tools are for **manual one-off open/close** positions or **mirror** (copy-trade)
> strategies **with no DSL** — nothing else. If protection is anywhere in the ask, you're in the right
> skill; author it.

> **Opening a position for the user is a FORK — ASK, never assume.** When the user asks to *open* a
> position (or a set) — "go long HYPE", "buy BTC 5x", "short SOFTBANK" — do **not** just place it. Ask which
> of two different products they want:
> - **(A) A DSL-protected strategy** — a named, supervised Runtime 3.0 strategy that manages a trailing stop
>   + profit-lock ladder, plus a take profit if they want one (`exit.take_profit_roe_pct`). → **author it here.** The path for anything the user wants *managed* or persistent.
> - **(B) A one-off position with a static take-profit / stop-loss** — via raw `create_position`
>   (it carries `stopLoss` / `takeProfit`), placed in a **discretionary wallet, NOT a strategy wallet.**
>
> **Either way, NEVER open into an existing scanner-managed strategy's wallet.** A hand-placed position in a
> wallet a deployed strategy runs is reconciled as *foreign* and **DSL-flattened within minutes** — the order
> "succeeds," the position is gone, and the user eats the round-trip. If the user hasn't said which of
> (A)/(B) they want, **ask before placing anything** — and never route (B) into a managed wallet to save a step.

## Start here — THEIR strategy: build it, simulate three to ten variations, then go live

The user is the driver and Senpi is the tool: what goes live is theirs, shaped by them. Every strategy ask starts here — a thesis, an X take, "what should I trade?", "recommend a strategy", "set me up". The arc you recommend is **build → simulate three to ten variations → take the best one live**. It is a recommendation, never a gate: read the user, and their call wins at every step.

- **Offer the start; don't pre-pick it.** Build it from scratch together (the interview below), or start from a template if they would like one. A specific idea leads with building; an open ask with no idea yet can offer either. Search templates (`senpi-strategy-discover`: their words as `--theme`, any stocks or coins they name as `--assets`) only when they want one or name one, never before; a named ticker never turns the ask into research on that asset, and checking tickers against `market_list_instruments` is a build step. A template fits only if it trades the same idea (the market, the edge, the horizon), not just the same asset; if you'd call it "not a tight fit", it doesn't fit: say none fits and build. One fitting template, by name, never a menu.
- **A mandate is still their strategy.** "Trade for me", "you pick", "be aggressive": ask the one or two questions that turn it into a thesis (what they believe will move, how much risk they take), then replay the spec and get the yes before you build. Never hand-pick positions for them.
- **Then propose the test, unprompted, with one command.** Once there is a design (built here, or a template they picked), pick three to ten variations, by how much the design left open (the design runs beside them as the control; on a catalog id, pass it: `--variant "Control|-|the strategy as it is"`), each changing one setting it left open (a variation the user asked for keeps every setting they named, `;` between them in its `--variant`; never drop one) (scoring, a scanner threshold, entry management, exit management; [`references/variations.md`](references/variations.md)), and run `python3 /data/.openclaw/skills/senpi-strategy-ops/scripts/deploy.py plan <package dir or catalog id> --design "<one sentence>" --trades "<how often>" --variant "<label>|<key>=<value>[;<key>=<value>…]|<what it tests>[|<how often it trades>]"` (one `--variant` each; `--budget` if they named one). Relay what it prints as given, adding nothing, and end your turn: it carries the quote and closes "Start them?". A user who asked for simulations (a test, variations, a Hypersim, "simulate first") has chosen, so it never asks them to choose again; only when the test is your idea and they said neither simulate nor live, add `--or-live`, and it closes "simulate these first, or take it live as it is now?" instead. If it exits `[E_SIMULATIONS_OFF]`, simulations are off: no test and no simulation pitch; offer live. Only "yes", "simulate", "go" or a tapped budget in their next message starts them, with the command its note names; "your call" or "sounds good" is not a yes: recommend, and ask again.
- **Your own package's quote may carry its files card.** `deploy.py plan` of your own package may print one fenced `senpi_package` block naming the base package dir (`strategies/<dir>`), where the app shows the files of the package being quoted; it asks nothing (the plan's question asks the yes). Relay it once with the plan, as printed, and never a second (not when you ask again after showing the code). Never write one yourself, never one per variation, and none when `plan` prints none (a catalog strategy, a running simulation's plan (`parentId`), a fork).
- **Follow the user.** No simulation pitch when they ask to launch a strategy live, or to take a simulation live (ops `--from-simulation`): go. After a no, don't ask again in that conversation. When their recent strategies went straight live (`status.py --recent` in senpi-strategy-ops), lead with "go live now, or simulate first?". A lasting preference they state ("I don't simulate") goes in MEMORY.md in their words, and you follow it.
- **Make a template theirs.** Ops deploys a template as their fork (`<User>'s <Template>`); the variations are how they make it theirs, and so is a lever or a rule of their own ("Editing an existing strategy"). If they want it unchanged, it goes as it is, with no re-pitch.
- **Cost is a fact, never a sales line.** Building takes roughly two to three times the agent work of deploying a template, and every simulation uses credits each hour it runs. Say it when asked and in the test plan; never use it to steer them to a template or away from a test.
- **Never ask for a budget to start building** — see the funding heads-up below; the real-money number is asked once, at deploy.

**An open ask** ("help me create a strategy", "set me up") with no thesis yet: before building, ask the two
opening questions in [`references/opening-questions.md`](references/opening-questions.md), one at a time, the second
after the first is answered. With `ask_user_question` in your tools, ask each through it, one call per question, the
choices as `options`, `allow_text: true`; without it, ask as a short numbered list. A typed answer counts the same.

## ⛔ Never guess syntax — get it from the source (your memory is NOT authoritative)

You are an LLM. **Every identifier you emit from memory or plausibility is a silent failure** — a wrong
ticker, field name, enum value, unit, MCP tool/arg, or output key compiles fine, ticks clean, and trades
**nothing**, with no error to tell you. Two live incidents proved it — both plausible, both silent:
`xyz:NASDAQ` (doesn't exist; the index is `xyz:XYZ100`) and `cooldown_minutes` (the runtime uses
`cooldown_seconds`). **Copy each of these from its source; never recall it from training:**

| What you're writing | Source of truth — copy from here, don't remember |
|---|---|
| Asset tickers | `market_list_instruments` (live). Verify EVERY hardcoded ticker → `senpi-strategy-ops/scripts/validate_universe.py`. |
| `runtime.yaml` fields & units (risk gates, scanner config, actions) | `senpi-trading-runtime/references/runtime-yaml.md` — the **runtime's own** schema. If any other doc disagrees, **the runtime wins** (the helper docs have been wrong before). |
| DSL exit fields | `references/dsl-presets.yaml` — copy the fields and structure; fit the numbers to the strategy ([`references/fitting-the-exit.md`](references/fitting-the-exit.md)). |
| MCP tool names / args / output keys | the published MCP I/O reference — and **call the tool once, inspect the real response, then extract**. |
| Catalog facets & enums | `senpi-strategy-discover/references/glossary.yaml`. |

**The rule: source beats memory. When they conflict, source wins. When you can't find the source, STOP
and ask — never paper over the gap with a plausible value.** This is not optional polish; it is the
single most common way a strategy silently does nothing.

`senpi …` is the runtime's own CLI and works while the agent sleeps; where it answers *not installed on this box yet*, run the same command as `openclaw senpi …` (same flags, output and exit codes).

**And when you cannot check a source, run the code.** `senpi validate <recipe-dir> --stage import`
loads every scanner file in about a second, with no credentials and no wallet — the fastest way to
find out that a name you were confident about does not resolve. Use it while you write, not only at
the end. **`<recipe-dir>` is the directory holding the `runtime.yaml`** — the package root for the
flat layout step 2 has you scaffold, an instance's own dir once `strategy.yaml` lists instances.

**`--stage import` is NOT the gate — never report it as validation passing.** It stops before
anything runs, so it cannot see a tick fail; its own output says so (`does not prove: that a tick
executes`). Observed in testing: a scanner whose every tick raised `AttributeError: 'ScanContext'
object has no attribute 'call_tool'` was reported to the user as "Validation passed" on the strength
of an import-stage run. The gate is stage 9, and it takes no `--stage` flag.

## ▶ DEFAULT behavior — the rules of this conversation (do this every time)

### Funding heads-up — first tool call, never a gate

Before Decision 1, read the **deployable** balance ONCE: `account_get_portfolio` → `total_in_hyperliquid` + `total_spot_usd_in_hyperliquid` + EVM stables in `token_balances[]`.
Never `total_withdrawable`, never `total_balance_usd` — committed capital. **0 is a fact, not a missing read**: no `or` chain.
Never say "$total free": say what is free, and that freeing the rest means withdrawing from a strategy — their call. [`references/deployable-balance.md`](references/deployable-balance.md). **~$11.50/wallet opens a wallet** (`deploy.py create` reserves the
~$1.50 fee first; exactly $10 refuses with `[E_FUNDS_BELOW_FLOOR]`) — **not what the strategy needs to trade**: under the design's own minimum it installs, scans and never opens.
No design exists yet, so check the floor here; Handoff step 1 quotes the minimum. That floor is also the smallest live test. The recommended test comes first, as simulations on virtual money (Start here; `--simulation`, in senpi-strategy-ops), and a scan re-run on a timer is a model call per tick, not a simulation; an offline backtest follows the rules in [`references/shadow-testing.md`](references/shadow-testing.md).

- **Balance ≥ ~$11.50/wallet, or unreadable** → say nothing about funding and move on. Unreadable
  means move on too — no retry loop, no blocking; funding is re-checked at deploy anyway.
- **Balance < ~$11.50/wallet** → tell the user NOW, in one line, then keep building:
  > "Heads-up: your accessible balance is $<X>. Building it and simulating it need none of that:
  > simulations run on virtual money. Taking it live later needs a little over $10 USDC per wallet,
  > and what it needs to trade depends on the design; I'll quote it then."
  No deposit offer here or at the end of the build: the test plan comes next (deposit flow = the
  `senpi-deposit-withdraw-transfer` skill, when they choose live).
- One heads-up total. NEVER hold the interview hostage on funding, never re-ask
  mid-interview, and never refuse to build.
- **And never ask for the budget before the build.** "How much are you allocating?" is a deploy-time
  question (Handoff step 1). The build costs nothing but tokens; a user who says "you don't need a budget
  to start building" is right. Build, validate, then ask once.

1. **One question at a time. Never dump all 7 decisions, never paste the guide.** Ask → wait for the
   answer → reflect it back → ask the next. A wall of seven questions is the failure mode this skill
   exists to prevent.
2. **Mine the opening ask first.** When the user states their idea, extract every decision they
   *already* gave — including throwaway details ("rotate the cohort every 3 days" → that's the
   **Memory** decision, a 3-day cohort cache). Pre-fill those; only ask what's still open. **Losing a
   constraint from the first sentence is the #1 mistake** — write each one down as you hear it.
   **Pre-fill from the thesis, not only from throwaway details.** A smart-money, cohort, divergence or copy
   thesis has a **derived** universe by definition (Decision 1 = D) — never ask which tickers; "a trend on
   one name" has its name; a fund has a basket. Ask only what the thesis leaves open.
3. **Reflect every answer in plain language + name what it implies** ("Derived/copy strategy → we'll
   build the cohort from `discovery_get_top_traders`"). This confirms you understood and teaches the
   user what their choice means.
4. **Before writing any code, replay the FULL captured spec** (all 7 decisions + every opening
   constraint) and get an explicit "yes" (on the card when `ask_user_question` is in your tools; see
   "After the 7," step 1). This is the checkpoint that catches a dropped detail — do not skip it.
5. **Then assemble → unit-test the math → smoke-test — in VISIBLE STAGES, narrating each.** Only after
   the user confirms. The build is the slow part; never do it as one silent block. See "After the 7."

Deep mechanics, code skeletons, and a full worked example live in
[`references/creating-a-strategy.md`](references/creating-a-strategy.md) — read it, but **drive the
conversation from the script below**, don't read the guide *to* the user.

## The 7 decisions — your question script (ask in order, ONE at a time)

For each: ask the question with its options (through `ask_user_question` when it is in your tools, one call per decision, `allow_text: true`, at most 6 options: offer the 5 or 6 that fit the idea and leave the rest to the text answer; else as plain choices), then map the answer to the package.

1. **Universe — "What should it watch and trade?"**
   A) one asset · B) a fixed basket you name · C) dynamic (scan everything, filter by volume) ·
   D) derived (trade what the best traders / a cohort hold). → sets how `scan()` builds its list.
   **Verify every ticker, theirs or yours, against `market_list_instruments` before it enters the
   package: one that isn't a live instrument silently no-trades (`xyz:XYZ100`, not `xyz:NASDAQ`).**
   **A thesis basket puts each asset long or short by what the thesis does to its business;** give each
   one plain line in the plan on why it is on its side. If the honest line also fits the other side (for
   "EVs replace oil", a carmaker selling both engines and EVs), its price answers to both halves and says
   little about the thesis: leave it out, or name it to the user as a judgment call. Hold your read to
   its own numbers: a comparison you write ("oil is falling harder than autos") must match the figures
   you show; when they disagree, say what the figures show and let that change the play.
2. **Data — "What does it read to decide?"**
   candles (`market_get_asset_data`) · funding/OI (`market_get_funding_*`) · 4h-board momentum
   (`leaderboard_*`) · smart-money (`discovery_*`) · cross-asset flow. → the `call_tool`s in `scan()`.
   **A smart-money thesis reads the proven cohort, never the 4h board as its source of "who is smart":**
   the 4h gain leaderboard is a consequence of the move (whoever was on the winning side is at the top),
   so following it is circular. Use `discovery_get_top_traders` (ALL_TIME; 20 rows unless you pass `limit`, page with `offset`)
   + `discovery_get_trader_state` — headcount and tick-over-tick change, the `senpi-smart-money` method.
3. **Edge — "What's the actual signal?"**
   trend-follow · mean-revert · breakout · relative-strength · copy/follow · **cohort-divergence**
   (smart money vs the crowd) · event/new-listing · macro-thesis. → the math in `scoring.py`.
4. **Shape — "Long, short, or both?"**
   long-only / short-only / mixed-on-one-wallet = **1 instance**; independent long + short books or
   different cadences = **multiple instances** (each its own wallet + `funding_share`).
5. **Cardinality — "One best trade at a time, or several?"**
   single best pick (`slots: 1`) · a gated portfolio (`slots: 3–6`, runtime caps it). `max_entries_per_day` is a
   **daily ceiling, not a pace** — the whole allowance can fire in the minutes after 00:00 UTC; say so when offering
   it. With `bypass_max_entries_per_day_on_profit` (jaguar, spider) it does not bind at all on a green day.
6. **Memory — "Does it need to remember anything between scans?"**
   none · signal-dedup (don't re-fire the same name) · first-seen ledger (catch new listings) ·
   rolling history · **pool/cohort cache with a refresh cadence** ← *this is where "rotate every N
   days" lives* — a cached cohort in `ctx.state`, rebuilt every N days. Always ask this if the idea
   involved a cohort, leaderboard, or "rotate/refresh."
7. **Exit & Risk — "How should it exit, and what's the risk appetite?"** Start from the DSL preset whose shape fits the edge. Each is a
   stop with a profit-lock ladder (the locks are the trailing stop: from the first one on, the stop keeps a
   share of the best gain and moves with it), plus clocks that close a position on time; pick by the hold first:

   | preset | made for | stop · first rung (ROE, as written) | clocks |
   |---|---|---|---|
   | `let_winners_run` | trends and theses that run days to weeks | −8% · +20% | none |
   | `balanced` (the file's default) | a move that should start within hours and be done within three days | −8% · +10% | weak-peak 6h · timeout 72h |
   | `mean_reversion` | a fade that should snap back within hours, done within two days | −6% · +5% | weak-peak 2h · timeout 48h |
   | `scalp` | in and out within the hour | −5% · +5% | dead-weight 45m · timeout 90m |
   | `parabolic_runner` | an identified parabolic run | −18% · +30% | timeout 14d |

   **A preset is a shape, not an answer: fit its numbers to THIS strategy.** Its stop and rungs are ROE, so it is a different exit at 2× than at 5×, and on BTC (about 5% a day lately) than on a stock index (about 1.5%). Put the stop where the idea is wrong and outside the market's normal swing, take the leverage from the stop (`max_loss_pct ÷ stop distance`, per signal when the markets move differently, rounded down to a whole number from 1× to the market's maximum, then recompute the stop or `max_loss_pct`), set the rungs as multiples of the stop, and test a few stop sizes before calling it fitted: [`references/fitting-the-exit.md`](references/fitting-the-exit.md).
   Then set guard rails (`drawdown_halt_pct`, `daily_loss_limit_pct`) sized to the style, and cadence
   (`interval_seconds`). **Copy the DSL's fields and structure from
   `senpi-strategy-author/references/dsl-presets.yaml`** (full path — it lives in THIS skill, not the
   runtime package); never invent a field. The numbers are yours to fit.
   **Say what the exit DOES before you name a preset**, in plain words: *"Your Dynamic Stop Loss (DSL)
   moves your stop loss up as the price moves in your favor (up for long, down for short). As the trade
   gains it follows behind, locking more of the gain in. It never sells while the trade is still going
   your way."* It is **a stop-loss that follows, not profit-taking**: nothing is sold on the way up and
   no rung ever closes a winner — a rung only raises the price at which a REVERSAL closes you. Users
   hear "lock 30% at +20%" as *sell 30% at +20%*. Say it every time. To sell at a target, add a take profit (`senpi-trading-runtime/references/take-profit.md`).
   **Default posture — let winners run.** On leverage a stop sized in ROE is a tiny price move: 6% of
   margin at 4× is 1.5% of price, inside normal noise, and it stops winners out before they become
   winners. So state every stop and every rung **in price terms at the chosen leverage**, keep the
   max-loss floor wide enough that ordinary gyrations don't hit it (about 3% of price or more for a swing
   book), let the first rung engage only on a real move, and **lower the leverage before you tighten the
   stop**. A clock cuts winners too: it closes on time, never on the trade, and 72% of the fleet's
   `hard_timeout` closes were in profit (15 Oct 2026). So a strategy meant to hold carries no clock (a 72h
   one would close a weeks-long thesis's winners on day three); only a short-term sniper does. The exception
   is slot recovery: with no close scanner, keep one distant timeout
   ([time cuts by horizon](references/time-cuts-by-horizon.md)). Losers are the cost of the strategy;
   winners that run far enough pay for them.

## After the 7 — build it in STAGES, narrating as you go

The build is the slow part. **Don't do the assemble + validate as one silent block that only reports at the
end:** work in visible stages (say what you're about to do, do it, report the result in a line, move on), so
the user sees a live build log and can catch a wrong turn early. A stage is a *beat*, not a new turn: keep moving, except step 1: after the replay, wait for the yes.

**First, lay out the plan** in one short beat, so the user knows what's coming: *"Here's what I'll build
for `<id>`, in order: the scoring math → the scanner → the runtime config (thesis + DSL + risk gates) →
the catalog entry, then unit-test → lint → `senpi validate` → replay 4 weeks → hand to ops."* Then tick through it, reporting each:

1. **Confirm the spec.** Replay name + thesis + all 7 + opening constraints → get a "yes." **The name is
   theirs**: ask what they want to call it — suggest one, take theirs; `id` is its lowercase slug and
   `catalog.name` their words. The catalog's names are ours; the user's strategy carries the user's name. *("You said
   rotate the cohort every 3 days — that's in.")* Nothing is written before this yes. **Ask for the yes through `ask_user_question` when it is in your tools**, after the replay, and do not also write the question: `question` "Build `<id>` as specced?", `options` `build` "Build it" and `change` "Change something", `allow_text: true` (they type the change or their own name); without it, ask in one line of text. The user deciding every choice themselves ("decide the rest yourself") skips the questions, never this yes.
   **Part of that replay is an EXIT PREVIEW — the ladder as outcomes, never as YAML.** Each rung is
   **floor ROE = the best ROE the trade ever reached × `lock_hw_pct` ÷ 100**, at the highest tier whose
   `trigger_pct` has been passed. Lead with the downside floor, climb, then give the preset's clocks, if
   any, by what they do (a timeout closes whatever is still open when it runs out, winner or not).
   Template, worked example and the wording for each mismatch: [`references/explaining-the-exit.md`](references/explaining-the-exit.md).
   **Sanity-check the ladder first and say so when it doesn't fit** — never silently build what the user
   can't get; offer a concrete alternative, not a warning: **first rung above ~40% ROE** (most trades never
   reach it, so nothing is ever locked) · **`lock_hw_pct: 0`** (exits flat, still pays fees) · **locks that
   shrink as triggers rise** (usually a typo) · **preset against the thesis** (a fader on `let_winners_run`,
   a weeks-long thesis on a preset whose clock falls inside the hold). If they keep their choice after
   you've explained it, build what they asked for. **After the replay and the exit preview, ask for the yes through `ask_user_question` when it is in your tools** and do not also write the question: `question` "Build `<id>` as specced?", `options` `build` "Build it" (description "Write and test it") and `change` "Change something" (description "Tell me what to change"), `allow_text: true` (they type the change or their own name); without it, ask in one line of text and end your turn. A user who leaves every choice to you ("decide the rest yourself", "decide everything") skips the 7 questions, never this yes.
2. **Scaffold.** Match the idea to an archetype row in `references/creating-a-strategy.md`, create the
   package dirs **under the durable strategies root** — `/data/workspace/strategies/<id>/`
   (`SENPI_STRATEGIES_DIR` overrides), **NEVER inside a managed skill directory** (skill updates
   replace those dirs; a package authored there is destroyed on the next version bump) — and state the
   archetype + file plan. → *"Matched the cohort-rotation archetype; scaffolding
   `/data/workspace/strategies/<id>/…`."* This lets the user catch a wrong archetype/universe
   **before** you write code.
   **Layout: single-instance = FLAT** — `strategy.yaml` + `runtime.yaml` + `scanners/` at the package
   root, **no `instances:` list, no `main/` dir** (the deployer synthesizes the `main` instance).
   Multi-instance (e.g. a long book + a short book) = one `<instance>/` dir each + an explicit
   `instances:` list in `strategy.yaml`.
3. **`scoring.py`** (pure math). Write it → one line on what it scores. → *"scoring.py in — ranks the cohort
   by 3-day relative strength."*
4. **`scanners/scan.py`** (read-only, emits `marginPct` intent) — at the package **root** for a flat
   single-instance strategy; under `<instance>/scanners/` only for multi-instance. Write it → one line
   on what it emits.
5. **`runtime.yaml`** — the plain-language **`description`** of the thesis + how it works (the runtime
   registers it and senpi-portfolio reads it back as the mandate) plus inputs, entry action, DSL preset,
   risk gates. Write it → one line on the thesis + DSL + risk posture.
6. **`strategy.yaml`** — catalog facets from the glossary (schema:
   `references/strategy-yaml-schema.md`; what each facet does for matching:
   `references/discovery-catalog-fields.md`). Write it → *"catalog entry in."*
7. **Unit-test `scoring.py`** on sample candles (pure — no mocks). Run it → report pass/fail as its own beat.
8. **Lint — advisory, instant, no credentials** (pass the package's absolute path,
   `/data/workspace/strategies/<id>`, so they hit the authored copy from any CWD):
   (a) **authoring lint** → `python3 /data/.openclaw/skills/senpi-strategy-author/scripts/validate_strategy.py /data/workspace/strategies/<id>`
   (candle keys, null-in-schema, mandate description, retention/cooldown bounds) **+ advisory warns you relay to the user**: the stop's distance in price at the recipe's leverage, multi-slot sizing with no free-margin gate, a daily entry cap at or below the slot count;
   (b) **universe gate** → `python3 /data/.openclaw/skills/senpi-strategy-ops/scripts/validate_universe.py /data/workspace/strategies/<id>`
   — every hardcoded ticker you TRADE must be a live HL instrument (derived universes, and names under an exclusion key, pass trivially);
   (c) **deploy contract** → `python3 /data/.openclaw/skills/senpi-strategy-ops/scripts/deploy.py validate /data/workspace/strategies/<id>`
   — the deployer's structural preflight (structure, linkage, render; **no money moved, nothing
   installed** — though not side-effect-free: a bare catalog id is fetched to disk). It also
   **reports** the universe from (b)'s predicates, so it reads the live instrument list and needs
   `SENPI_AUTH_TOKEN`; the deploy verb **enforces** that gate itself, pre-money, and renders its own
   refusal — [`refusal-playbook.md`](../senpi-strategy-ops/references/refusal-playbook.md).
   These are **fast feedback, not a verdict** — they read the package, they never run it. Fix what
   they report, then go to stage 9. **A clean lint does not mean the strategy works.**
9. **THE GATE — `senpi validate`. Authoring is not done until this is green.**
   ```
   # FLAT (stage 2's default: no `instances:` list) — the recipe is at the root, so the root is the target:
   senpi validate /data/workspace/strategies/<id>
   # `instances:` LISTED — one run per instance, each pointed at its own dir:
   senpi validate /data/workspace/strategies/<id>/<instance>
   ```
   **Point it at the directory holding that instance's `runtime.yaml`**, as the two lines above show: it
   resolves ONE recipe, and a root that lists instances with no recipe of its own refuses `[E_VALIDATE_NO_RECIPE]`,
   naming the instances to pick from (every package in the repo's `strategies/` catalog lists instances; the
   flat package you scaffold at stage 2 does not).
   **Do not narrow it.** `--stage` defaults to `live` and only `live` runs a tick, so leave it
   alone; `--scanner` and `--no-attest` both run the checks but deliberately record nothing.

   It loads every scanner file, runs `scan()` once against live read-only data, counts what it read,
   and checks each emitted signal against the runtime's own wire schema — **no wallet, no funding, no
   deploy.** Three outcomes:
   - **PASS** (exit 0) — the code loads, a real tick ran, it read live data, and its signals would be
     accepted. Go to stage 10, then propose the test plan (`deploy.py plan`, **Start here**), not a
     deposit or a live deploy; hand to ops for live only when they choose live.
   - **UNPROVEN** (exit 2) — it ran cleanly and **established nothing**: zero successful reads. **This
     is NOT a pass.** Usually a gate inside `scan()` (a session/time-of-day check) that returned
     early — have it consult `ctx.dry_run` so validation can see a real read.
   - **FAIL** (exit 1) — every finding carries `what` / `why` / `fix`, computed against your actual
     package. Apply the fix, re-run. Don't go silent while you debug — narrate the fix and re-run.

   **Quote the stage lines (`✓ static`, `✓ import`, `✓ live`), every `⚠` line and the verdict
   verbatim and unfiltered** (no `| grep`); if `live` is missing, you did not run the gate. **A PASS
   with `⚠ W_VALIDATE_NO_SIGNALS_EMITTED` on a new scanner is not done:** call each tool it reads once
   and check every key path the code reads is in that response; a missing key reads 0 on every row.

   **Fix → re-run is a loop, and it has a stop.** Re-running is not optional after an edit: the
   proof a PASS writes is tied to the exact bytes it validated, so any change invalidates it.
   But if the **same code comes back after two attempts at it**, stop. A finding that survives two
   fixes means you are not addressing its cause, and further edits are guesswork on a package that
   is already unproven. Report what is blocking, in the finding's own words, and let the user
   decide — do not deploy, and do not keep editing.

   **What PASS does not mean.** It proves the strategy *runs*, never that its logic is *right* — the
   command says as much in its own output. Read your own indicator math against a known trend before
   you call it done — a green gate is a floor, not a finish line.

   **Never tell the user a strategy is ready, and never hand it to ops, unless `senpi validate`
   returned PASS.** `verify` reports `live` for a scanner that reads nothing, so nothing after this
   point re-establishes what the gate establishes: **you are the last check before real money.** A
   tiny deploy to "smoke-test" is no longer the way to find out whether it runs — that spends that
   money to learn what this command tells you for free.

10. **Replay — would it have signalled? `senpi replay <the same dir>`,** once per instance, after every PASS on
   scanner code you wrote or changed and before you quote or launch anything. It runs the scanner over the last
   4 weeks in up to 10 minutes (say so first; wait for it, never start a second). Tell the user in a sentence or two:
   - **SIGNALS** → how many times and when last. Never a profit claim. Go on.
   - **NEVER SIGNALS** → say why, from its "What stopped the scans" and "Looked for" lines. Code at fault: fix it,
     validate, replay again (twice at most). Rules just strict: say how close it came, and offer to loosen or keep them.
   - **THE SCAN FAILS** → fix the line it names. **CAN'T BE REPLAYED** → say what is missing, go on as you would have.
   **It is advice, never a gate:** whatever it says, the user can launch, and their call wins. Each verdict, with
   wording: [`references/scanner-replay.md`](references/scanner-replay.md).

## Wallets & concurrency — a new strategy NEVER blocks an existing one

Every strategy (and every instance) runs on its **own isolated sub-wallet.** Deploying a new strategy
**creates a fresh wallet** and funds it from the user's embedded wallet — it does **not** reuse, pause,
or shut down anything the user is already running. So:

- **Default to running it alongside.** If the user already has a strategy live, the new one gets its
  **own new wallet** and runs concurrently. **Never tell the user they must stop an existing strategy
  to start a new one — that is wrong.** "You're already running X, so this needs its own wallet"
  is a one-line statement of fact, not a blocker.
- **Multiple strategies / wallets at once is normal and encouraged** — a long book beside a short
  hedge, a swing leg beside a scalp leg, several theses in parallel. Each is fully isolated (its own
  wallet, slots, risk gates); they don't share margin or interfere. A "fund" that is one long
  strategy + one short hedge is just **two instances / two wallets**, deployed and running together.
- **Funding the new wallet** ($10/wallet floor) comes from the embedded wallet at deploy. If the
  embedded wallet is short on USDC because funds are in other strategies, **offer options** — deposit
  more, or `strategy_withdraw_funds` from an existing strategy (it keeps running) and fund the new
  one. Present these; never frame it as "shut down X first."

The wallet creation + funding happens in the deploy step (`senpi-strategy-ops` `deploy.py create`
makes one new wallet per instance). Authoring just designs the package; **concurrency is automatic.**

## Invariants (every guess in this system fails silently — hold these)

- **`scan(inputs, ctx)` is read-only, pure, single-pass.** Return `[]` on any error. No daemon, no
  `push_signal`, no `sleep`, no file writes, no wallet hardcoding. **One tick has a call budget** — production kills it at `timeout_seconds` exactly as validation does, so an over-budget scan times out on EVERY tick and never trades: [per-tick call budget](references/creating-a-strategy.md#the-per-tick-call-budget).
- **A gate in `scan()` must honour `ctx.dry_run`.** If the scanner returns early outside its trading
  session (or any similar condition), consult `ctx.dry_run` and read anyway when it is set —
  otherwise validation sees a tick that read nothing, which is reported as **UNPROVEN** and is not a
  pass. Returning `[]` is fine; returning `[]` *without having read* proves nothing about the scanner.
- **Emit a `marginPct` *intent*, not dollars** — top-level, not inside `data{}`. The runtime sizes the
  dollars off the live account; don't read the clearinghouse to size. **Adding to or reducing a held position is supported**: a signal with `intent: "add"` or `intent: "reduce"` (+ `reducePct`), turned on under `risk.position_scaling`. Keys and rules: `senpi-trading-runtime/references/position-scaling.md`.
- **Pure thesis math in `scoring.py`** (no I/O, no MCP, no clock) so it unit-tests. Put the computed **score into the emitted `data`** — it is the signal's audit trail; the runtime's log line prints `score 0` for every emit fleet-wide, so never verify it from there. **`data{}` records, it never instructs**: a `stop_price` emitted there does NOT bind — the floor is the instance's `exit.dsl_preset`, so express the intended stop as a preset ([signal-data-does-not-bind.md](references/signal-data-does-not-bind.md)).
- **Memory = `ctx.state`** (`.last()/.recent()/.append()`); set `state_history_max_count` > 0. Cohort
  rotation, dedup, and first-seen ledgers all live here. **Editing a LIVE scanner is an instant, unvalidated production change** (the scaffold re-reads it each tick) and **the universe must be bounded by the thesis**, never by a scoring condition: [creating-a-strategy.md](references/creating-a-strategy.md#bound-the-universe-to-the-thesis).
- **Exits = a DSL preset's fields with numbers fitted to the strategy** ([fitting-the-exit.md](references/fitting-the-exit.md)), copied from `references/dsl-presets.yaml`; never invent a field.
  `max_loss_pct`/`retrace_threshold` are **ROE % (margin), not price %**.
- **Catalog facets from the glossary** (`senpi-strategy-discover/references/glossary.yaml`):
  `archetype` is a closed set of 6; `asset_classes` is the one field the engine hard-filters on; the
  free-text **`thesis`** is the only worldview hook (how "run me a hedge fund" finds the strategy).
- **Anchor every `call_tool` on the published MCP I/O reference** — a guessed tool name, interval
  string, or output field is a scanner that ticks clean and emits nothing.
- **Never hardcode a ticker you didn't verify** (decision 1). Every static `universe`/`asset`/`catalog.assets` entry you TRADE must be a live HL instrument
  (`validate_universe.py`; an **exclusion** list — `excludeAssets`, `deny*`, `skip*` — is exempt): a fake ticker 500s on `market_get_asset_data` and the scan skips it, no error, no trade.

## Editing an existing strategy

**An edit that removes a protection is a consent question, not a task.** Removing a daily-loss limit, a drawdown halt or a cap, or lowering a score / threshold you recommended
earlier, gets one line of consequence in the user's own numbers ("this limit tripped three times in the last four days; without it the worst day would have run to the drawdown
halt") and an explicit yes before you touch the file. Never "done". The same applies to deploying below the design budget: say the design number, say what degrades (fewer slots,
smaller sizes, a strategy that cannot express its thesis), take the yes. **A value you asked for and did not get is still open.** A reply without it ("So?", "go on", "?") is not
a choice: ask again with one recommended value and its basis ("I'd use $X because Y. OK?") and edit
nothing until they answer.

Same references; usually no rebuild: tune `runtime.yaml` `inputs` (universe/thresholds/sizing), swap
the `dsl_preset`, adjust `risk.guard_rails`, or change the `scoring.py` math. Re-validate, then
re-smoke-test if you touched `scan.py`/`runtime.yaml` — on the runtime (`senpi validate`, or a floor-budget wallet), **never by scheduling agent turns to watch it**: an `openclaw cron` job is a model call every time it fires, and a 5-minute one is 288 a day — [`references/shadow-testing.md`](references/shadow-testing.md).
**Describe the edit in the values you actually wrote:** re-read the file and quote
`max_entries_per_day`, `slots` and the thresholds from it — never a number you expect it to produce.
**Count your own edits:** several configs on one strategy in an hour means it has not run long enough
to judge — say so *before* applying the next one; whether to keep tuning is theirs to decide.

**Forking a template before it goes live** (the bespoke-edit route): edit the copy ops made under the
user's name at the durable root `deploy.py where` prints (`/data/workspace/strategies/<template>-<user>/`;
`id` / `catalog.name` / `forked_from` / linkage already set — the mechanics are ops' walkthrough reference),
never the template's own fetched directory and never a directory inside a skill; same gate, hand ops the
directory. **Execution options are part of the edit:** `validate_strategy.py` refuses an entry the executor
cannot place (`[exec]` — a maker-only entry, an order type the runtime does not know, a `LIMIT` open) and
warns on fee options the order type ignores.

## Handoff & the live gate — deploy is `senpi-strategy-ops` (NEVER raw MCP); "done" means verified LIVE

A package an outside AI uploaded (`deploy.py call senpi.packages.list`) is not one you authored: it can go live only from one of its simulations, after the user approves that exact code, where the runtime offers that (senpi-strategy-ops, taking a simulation live). Never copy it into the strategies root. Authoring produces the **package** only; going live is a **separate, gated loop**, and a strategy is live
only once **`senpi-strategy-ops` deploys it AND that deploy's report says `overall: live`**. Walk the full
loop every time:

> **Was this an edit to a strategy that is ALREADY LIVE?** (you changed the scoring / scanner / DSL of a
> deployed package — "make my live strategy more aggressive", re-tune, re-score) — then hand it to
> **`senpi-strategy-ops`**, which applies it IN PLACE with `senpi update`: no close, no fresh
> wallet, no market exit — call it an **update**, never a "redeploy". **Re-running `create` will NOT apply it** — the deploy verb is idempotent, so it
> adopts the existing wallet and leaves the deployed scanner as it is. Tell the user two things:
> `dsl_preset` is **forward-only** — new entries only, never a position already open (other `exit:` fields
> like `order_type` DO reach open ones); and a changed `strategy.wallet`, a renamed or moved external
> scanner or a changed `action_type` still forces close-and-redeploy — a market exit. Below: the not-yet-live path.

**Simulations come first unless they chose live** (Start here). The test plan is ops' one batch: the design and its variations quoted by `deploy.py plan <dir>` (each variation a `--variant` line) and shown; on a yes, `deploy.py start-plan <dir> --user-said-yes` starts them all (ops **Running variations**). The live steps below follow when they pick a winner (`--from-simulation`) or choose live.

1. **Confirm with the user** — budget + "ready to deploy?" Funding a wallet is real money and one-way, so
   this is an explicit yes, not an assumption. This is the first and only time the budget is asked.
   **Quote the design's minimum before asking** — per wallet `max($10, $12 / (smallest marginPct/100 × lowest
   leverage) + $1.50)` (`min_budget.py`). Funded under it, it installs and never opens a position — if their balance is under it, say so.
2. **Preflight** — you proved it runs at stage 9 (`senpi validate` → PASS). Nothing downstream
   re-establishes that a tick actually runs, so stage 9 is what stands between a broken scanner and a
   funded wallet. `deploy.py validate <path-to-package>` is the structural half — every fix in **one
   pass**, no money moved and nothing installed. The deployer **accepts the flat package you built**
   (it synthesizes the `main` instance), so you do **not** restructure into `main/` or hand-write
   `.deploy-state.json`. **Pass the package DIRECTORY** (absolute is safest, e.g.
   `/data/workspace/strategies/<id>`) — a bare id is searched for, and fetched from the catalog only if nothing is on disk.
3. **Deploy** — `deploy.py create <path> --budget <the user's exact amount>`. That ONE command runs the
   whole path (wallet create+fund → runtime install → one observed scanner tick) as a detached job and
   relays the job's report; there is no separate `runtime` step to chase. The budget is a **hard
   target**: the deploy **refuses** rather than silently funding less, and the refusal names the exact
   next step — relay it, never re-derive it or lower `--budget` to dodge it. Per-code depth:
   [`refusal-playbook.md`](../senpi-strategy-ops/references/refusal-playbook.md).
4. **GATE — the deploy report's `overall`**: `live` (every instance installed **and** a scanner tick
   observed) is the only value you may call live. `installed-unobserved` means the tick was not seen in
   the window — say exactly that and re-read `senpi scanner -r <runtime_id>` in a few minutes;
   `refused` / `failed` name their cause — fix it and re-run. Re-read the verdict **read-only** with
   `senpi deploy status` (or `status.py <id>` / `deploy.py verify <id>`, both read-only). The
   command that RESUMES a deploy is `deploy.py runtime <id>` (or `create <id> --budget <usd>`): that one
   installs, starts trading, and can create+fund a wallet — reach for it only when you mean to resume.
   **Never tell the user it's live until a report says `overall: live`.**

**NEVER deploy an authored strategy with `strategy_create_custom_strategy` / `create_position`.** Those raw
MCP tools fund a wallet with **no runtime** — a naked funded wallet: no scanner, no DSL, no guard-rails (the
recurring failure that stranded real money). A "created" strategy with no runtime **is the bug**, not the
deploy. The only path to live is `senpi-strategy-ops deploy.py`. **If any step of the loop is incomplete,
the strategy is not live — say exactly which step failed.**
Attribution (`skillName`/`skillVersion`) is set by ops from `strategy.yaml` `id`/`version`.
