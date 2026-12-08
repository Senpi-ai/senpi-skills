# The walkthrough (Step 0.75) — what to say before the budget question, and how to make the fork

The resident rule is in SKILL.md: before a dollar is asked for, ops reads the package and says what it does,
two levers, the fee load and design budget, and the name; asks as-is-or-fork once; the budget question comes
after the answer. This file is the depth: which levers, the name rules, the cost classes, the consent
sentences, and the mechanics of the fork on disk.

## 0. Every block is bullets

A paragraph on the walkthrough gets skipped — the eye lands on the bullets beside it. Nothing here is
prose: **what it does** is three bullets (the signal it reads · when it enters · how it exits), **how it
is set** is the four lines, each lever is one bullet, the name is one line. No config keys anywhere in
the chat — a key is for the edit, and a user cannot know what `marginPctBase` means.

## 1. What it does and how it is set by default

Three bullets for what it does, then the same four lines as the post-live "How it runs" block (cadence ·
scoring and the entry bar · protection as outcomes · daily cap), read from `strategy.yaml` (`catalog:`) and
each instance's `runtime.yaml` — plain language, no YAML. Say it here, before the money moves, then again
after it is live.

## 1a. The pre-move gate is a DEFAULT — say what it does and offer the alternatives

`penguin`, `penguins-duo`, `pelican`, `pelicans-duo`, `purple-penguin` and `penguin-x5` ship
`maxPreMovePct: 1.5` as of 2026-10-07. A user who says "run penguin" gets the strictest setting
without having chosen it, so block 1 carries one extra bullet and block 2 carries it as a lever:

> • **It will skip a late entry.** If the price has already moved 1.5% in the signal's own
>   direction in the hour before the signal, it waits for the next one — about one entry in five.
>   Buying after a fall, or selling after a rally, still goes through: it only refuses chasing.
>   **2% and 3% versions exist if you want it looser.**

Two things to have ready if they ask:

- **Why 1.5 rather than looser** — the quant desk measured 55% of penguin's entries arriving after
  a >= 3% move, running a profit factor of 0.3 against 3.3 for entries taken before the move. The
  tightest setting is the one that acts on that.
- **What it costs** — on 7 days of candidate telemetry, 1.5% rejects about 18% of would-be entries,
  2% about 9%, 3% about 7%. Stricter means fewer trades, not better ones, and nobody has live
  evidence yet on which pays more; the arms exist to find out.

Do NOT recommend one over another on P&L. As of 2026-10-07 the arms had taken the SAME trades —
nothing had yet arrived above +1.10%, so no cap had rejected anything and any P&L gap between them
was execution noise.

## 1b. If it is a VARIANT, say what it varies — before the budget question

Many listed templates vary another listed template (the catalog's `varies` field) by one or two
numbers, among them the six `*-chase-*bp` arms, `penguins-duo` / `pelicans-duo` / `puffin-duo`,
`penguin-x5`, `purple-penguin`, and the three `wild-*` / `*-wild` forks.

A user funding one of these has usually been shown it by name. They cannot read its results without
knowing what it is a variant OF, so block 1 has one extra bullet, phrased as a difference:

> • **This is Penguin with one change:** it skips an entry once the price has already moved 1.5% in
>   the hour before the signal. About one entry in five. Everything else — the signal, the 90%
>   margin at 10x, the stop, the profit ladder — is Penguin's.

Three cases worth saying plainly rather than letting the user discover them:

- **`*-chase-300bp`** is the cap plain Penguin / Penguins Duo already runs. Funding it is funding the
  parent under a different name. If they wanted a comparison, they want 1.5% or 2%.
- **the 2% and 3% arms** differ by about one trade in forty. Say "weeks before these two separate"
  rather than letting them check daily and conclude it is broken.
- **`puffin-duo`** cannot size up on its best signals the way puffin does (two slots and that
  conviction tier do not fit under the same margin cap). Both its positions are always 45%.

A variant's P&L alone means nothing — it is only readable against its parent over the same window.
Say so at funding time, not when they ask why it is flat. Which family varies what, with the
measured numbers: `senpi-strategy-discover/references/variant-families.md`.

## 2. Two levers (one for a `tier: starter` template)

Each lever is one bullet in the user's words — **what it controls**, what it is set to now in their
terms, what moving it down and up does to trades, fees and risk, and what it means at the budget on the
table. The key never appears in the chat; it is what you edit on the fork afterwards. The shape:

- *"**How picky it is about crowding** — now: 65% of the cohort on one side before it counts. Lower =
  more trades (and more fees); higher = fewer, stronger ones."* (`tiltThreshold: 65`)
- *"**How much of the wallet each position uses** — now 15%: about $95 of margin per position on your
  $635, $285 of exposure at 3×. Higher = bigger positions, fewer of them at once."* (`marginPctBase: 15`)

Pick the two that matter for THIS template from `scanners[].inputs` (the template-specific knobs: an
agreement bar, a threshold, a cohort size, a basket) and from the universal ones every runtime.yaml has —
**read these keys first, they are in 100% of the catalog**:

| Lever | Key | Say it as |
|---|---|---|
| Max positions | `strategy.slots` | "up to N open at once" |
| Leverage | `strategy.default_leverage` | "N×" |
| Risk per trade | `exit.dsl_preset.phase1.max_loss_pct` | in ROE **and** in price at the leverage: 15% ROE at 5× is 3% of price |
| Daily entry cap, drawdown halt | `risk.guard_rails` | "at most N entries a day; halts at −X%" |
| Cadence | the scanner's `interval_seconds` | "looks every N minutes" |
| Sleeve weighting (multi-wallet funds) | `instances[].funding_share` in `strategy.yaml` | "65/35 alpha/hedge" — the shares must total 100% and each wallet keeps the $10 floor; on a fund it is the first lever |

Position size (`strategy.margin_pct`, present in about half the catalog) is the biggest *felt* lever after
the stop — offer it where it exists. Scanner-side `maxSlots` / `maxLeverage` / `leverageTiers` exist in a
minority of templates: read them where present, never look for them first. A static universe is a lever
where there is one. Name the rest in one line.

## 3. The name — two spellings, one fact

Every template deploys under the user's name, moved levers or not. Read their Senpi username first
(`user_get_me` → `userName`) — never an id or an email; ops reads the same field when it forks. The name is
**stated, never asked** — unless the account has no username, and then you ask what to call it:

*"It deploys as **Ignas's Phalanx** (`ignas-phalanx` in your strategy list) — say a different name if you
want one."*

Two spellings because the platform has two places: the spoken possessive (`Ignas's Phalanx`) lives in the
fork's `catalog.name` and the runtime description — it is what you say, before and after; the strategy
list shows the id the deploy verb derives from the package (`<owner>-<template>`, lowercase, no spaces:
`ignas-phalanx`). Their own words win: `--name "Shield Wall"` → `shield-wall`. A second fork of the same
template needs a name that tells them apart — ask.

## 4. The question — and the two other routes

*"What do you want to make yours — shift one of these, or add a rule of your own? Or say **go** to run it
unchanged."* Lead with the change: the fork is theirs, and a lever they chose is what makes it so. A bare "go", "deploy",
"yes" or "as-is" = the defaults, under their name. A status check — "did you finish?", "how's it going?" —
is not a yes: answer it and wait. Never a gate, never re-asked; the budget question comes after the answer.

**Arrived with one name, not from the picker** (a quick action, a typed template name)? They were shown one
template, not a choice. Beside the question, one line each, once: **a different signal** →
`senpi-strategy-discover` ranks the whole catalog (never a shortlist from memory); **their own** →
`senpi-strategy-author`, a peer, not a consolation. Variants are §1b and the concentration-sibling line, not repeated here.

## 5. Fee load and the design budget

Say what the cadence, slots, margin and leverage cost in fees at the budget on the table — a 10-minute
scanner turning a $200 book pays more in fees than it wins or loses on direction; those are Hyperliquid's
exchange fees, and Senpi adds none on a paid plan — and say the design
budget (`min_budget` is the floor; the catalog card says what the design assumes). **Deploying below the
design budget needs the user's explicit yes after hearing what degrades**; the `[W_BUDGET_*]` warn after
the fact is not that consent.

**The cost to run it**, said beside the fee load in these words: *"Cost: $0.00 to run live."* A live
strategy uses no credits: credits pay for simulations and for chat.

**"What does it need?" is answered with the calculated minimum — never the $10 wallet floor.** The floor is
what the *platform* accepts; the calculated minimum is what the *design* needs, and below it the smallest
slot cannot reach the engine's bumped notional, so the strategy **no-trades**: it funds, it installs, it
scans, and it never opens. `min_budget.py` is the arithmetic —
`max($10, $12 / (marginPct/100 × min_leverage) + $1.50)` per wallet — so a 15%-margin, 3× sleeve needs
$30 (the card rounds 28.17 up to the next step), not $11.50, and quoting the floor hands the user a funded strategy that cannot trade. Quote the
calculated figure (`minBudget` on the deploy report, `min_budget` on the catalog card), and if neither is to
hand, do that division before naming a number. **Never describe a below-minimum deploy as "tight, but it'll
trade."**

## 6. Guardrails are consent, both ways

Removing a guardrail (a daily-loss limit, a cap) or lowering a threshold you just recommended gets a
one-line consequence and an explicit yes — never "done". "It tripped three times in four days" is the
sentence, not an afterthought.

## The cost class — a fact, said when asked

A true fact, said when asked, never as a reason to pick a template or to talk them out of building: as-is
is the cheapest thing the agent does; a lever fork adds a little; a bespoke edit (a new universe, a
different signal — `senpi-strategy-author`'s edit path) adds more; building their own is roughly two to
three times a template. Named installs ("just
install spider") get the walkthrough too — one turn, skippable — the user who names a strategy is the one
most likely to fork it. One simulation ("simulate spider with $50") gets no walkthrough: ops Step 0.75's one-message confirm.

## The fork — the verb makes it

`deploy.py create <template> --budget <usd>` does the fork and the deploy in one go: it reads the user's
username (`--owner` only overrides it) and copies the fetched template to `<strategies root>/<username>-<template>/` (the root `deploy.py where`
prints — never a CWD-relative `strategies/`), leaving out `.deploy-state.json`, any proof and any
`__pycache__`; rewrites `id`, `catalog.name` (the spoken name), each runtime's `name`/`group` linkage and
the first line of its `description` (`Ignas's Phalanx — forked from Phalanx 1.1.0.` — the mandate
`senpi-portfolio` reads back); records `forked_from: {id, version, parent}` (`parent`: `template:<id>`, or the `--fork-of` id); validates the copy; proves it
(`senpi validate --stage live`); then deploys **the fork**. `--name "<their words>"` names it their
way. A second `create` reuses the same fork. A user ID passed as a name is refused, and so is a bare template
id when no username can be read — nothing is created; ask what to call it and pass `--name`. From then on the id is the fork's (`ignas-phalanx`) for `status`, `verify`,
`update` and `close`.

When levers move first: `deploy.py fork <template>` makes the copy and stops; apply the
moved levers with the edit path — values only, never structure; `wallet_env` names stay as they are — run
the normal gate (`python3 /data/.openclaw/skills/senpi-strategy-author/scripts/validate_strategy.py <dir>` — it warns on a stop
that is too tight at the leverage, sizing with no free-margin gate, a daily cap at or below the slots, a
fee load above 0.5% of the budget a day, and refuses a maker-only entry — relay every warn; then
`senpi validate <dir>`), and `deploy.py create <dir> --budget <usd>` — the **directory**.

A fork is a copy: a later fix to the template does not reach it — say so if asked.

## A `Source strategy id` hand-off — the user's own strategy a copy starts from

A client hand-off can carry a line `Source strategy id: <id>`: the user's own strategy the new one starts from.
- **A copy (fork or create):** `Source strategy id: <id>` adds `--fork-of <id>` to `deploy.py fork`/`create`,
  always with `--name "<their words>"`; the copy records `<id>` as its `forked_from.parent`. Never
  `senpi deploy --fork-of`: that verb forks a public simulation, and a `Source strategy id` hand-off is never
  that, since it names the user's own strategy.
- **`--fork-of` needs `--name`.** A refusal that asks for a name means: ask the user what to call the copy, then
  re-run the same command with `--name "<their words>"`; never re-run it without `--fork-of`, and never drop
  `--forked-from` or `forkedFrom` to get past a refusal.
- **A name an earlier copy holds.** With `--fork-of <id>`, a folder under that name that records another
  parent is refused, and the refusal names that parent: ask the user for another name and re-run with
  `--name "<their words>"`; never deploy that folder by directory, since it would count under the parent it
  records. Only a folder that records `<id>` itself may be deployed by directory, if it is the copy they meant.
- **One simulation** takes the hand-off's id too, though it skips the rest of the walkthrough. A local package:
  `deploy.py plan <dir> --budget <their budget> --forked-from <id>`, and on the yes
  `deploy.py create <dir> --simulation --user-said-yes --budget <their budget> --fork-of <id> --name "<their words>"`,
  the command the plan prints. A catalog id: `deploy.py plan <catalog id> --budget <their budget> --forked-from <id>`,
  then `start-plan <catalog id> --user-said-yes --budget <their budget>`.
- **Taking a simulation live:** the hand-off's `Source strategy id` is that `simulation-<id>`; it goes to
  `--from-simulation`, as SKILL.md's take-live rule says.
- **A variation that changes code:** `deploy.py fork <that package> --name "<variation name>" --fork-of <source id>`
  (`<source id>`: the hand-off's `Source strategy id`, else the simulation it varies, else no flag).
- **A variations batch** never sends `forkOf`. A batch `plan` can quote goes through
  `deploy.py plan <catalog id> --forked-from <Source strategy id>`, and `start-plan` sends that id as the
  batch's `forkedFrom`. A raw `startBatch` call (budgets that differ on a catalog id, or a `parentId` batch)
  adds `"forkedFrom":"<Source strategy id>"` itself: always by catalog id (`"strategy":"<catalog id>"`), and
  by `parentId` unless the `Source strategy id` is the simulation the batch varies.
- **Settings-only variations of a local package** (the user's own strategy, deployed from its directory):
  `start-plan` and `startBatch` take no directory, so each variation is its own copy, never a raw `startBatch` by
  catalog id (that varies the template, not their package). Quote them with
  `deploy.py plan <dir> --budget <their budget> --design "…" --trades "…" --variant "…" --forked-from <Source strategy id>`.
  On the yes, run the commands it prints: the design as
  `deploy.py create <dir> --simulation --user-said-yes --budget <their budget> --fork-of <Source strategy id> --name "<their words>"`,
  then each variation as `deploy.py fork <dir> --name <label> --fork-of <Source strategy id>`, its settings
  set in the copy, and `create <fork dir> --simulation --user-said-yes --budget <its budget> --variant-of <the design's simulation id> --batch <one id>`.
  Budgets that differ: each `create` takes its own `--budget`, same route.
  For 6 hours after the plan, these are refused without that `--fork-of`: `fork <dir> --name <label>` for one of
  its variation labels, and `create <dir> --simulation` (several wallets too). A fork under another name and
  `create <fork dir> --variant-of` are not checked.

## How it runs, after a deploy

The user just funded a strategy; the last thing they see must explain **how what they funded behaves**, not just "it's live." After the `live` report, ALWAYS close the confirmation with a compact **"How it runs"** block per deployed strategy (per instance when their configs differ). Read every value from the **deployed `<instance>/runtime.yaml`** and the package **`strategy.yaml` catalog**; never invent a number. Three things, plain language, no raw YAML:

- **Cadence — how often it acts.** From the `external_scanner`'s `interval_seconds`. If `inputs` carry a slower *decision* clock (`recalibrationHours`, `thesisRefreshHours`, `regimeRefreshHours`), lead with THAT and note the wake interval. Translate to human: `interval_seconds: 300` → "scans every 5 minutes"; `interval_seconds: 21600` + `recalibrationHours: 168` → "re-reads the whole market **weekly**, waking every 6h to act on that read."
- **Scoring — what it grades and the entry bar.** One or two sentences: the catalog `belief_plain`/`thesis` (what signal it scores) + the runtime `inputs` gate (`minScore` and the conviction bands, `leverageTiers`/`marginPctTiers`). e.g. "ranks the book by relative strength + smart-money lean; opens a name only above its score threshold, sizing bigger at higher conviction (leverage steps up base→apex)."
- **Protection — the DSL exit ladder.** From `exit.dsl_preset`: the hard stop (`phase1.max_loss_pct`), the profit-lock ladder (`phase2.tiers`: first `trigger_pct` → top `lock_hw_pct`), and any time cut (`weak_peak_cut`/`hard_timeout`). State whether it has a manual close action or is **DSL-only** (no `CLOSE_POSITION` action → "no manual exits: the stop does all the selling"). e.g. "hard stop at −18% from entry; a trailing floor then locks profit from +8% to +80%; a stalled position is cut at 48h." Say every stop twice, as ROE and as price: the price distance is **ROE ÷ leverage** (15% ROE at 5× is 3% from entry, at 2× 7.5%); quote both from the recipe, never a computed table: one off by the leverage factor sells a leverage change the user did not understand.

- **Cap — how many entries a day.** From `risk.guard_rails.max_entries_per_day`: say the number, and that once it is hit the runtime logs `Runtime paused: Max Entries/Day` and opens nothing until 00:00 UTC, its own rule, not a fault. While it holds, `status.py` shows the row as **⏸ paused** (health stays ✅). Before raising `marginPct`, say `max_entries_per_day × marginPct`: the share of equity a day may commit (4 × 20% = 80%, where the venue starts warning); above ~60% say so and get a fresh yes, and never present the warning that follows as a market event.
- **Ownership — one line, the name first.** *"**PurpleFrog's Starling** is live — `purplefrog-starling` in your strategy list, saved at `/data/workspace/strategies/purplefrog-starling/`.
  Say 'widen the stop' any time; it applies in place — no close, no new wallet."* Never "Starling is live" — the template's name is not theirs (the update path below).

Keep it to ~5 short lines per strategy. Multi-instance packages whose legs differ (e.g. a long book vs a short book, core vs ballast) get one block each **or** a shared block that names the per-side difference. This is what turns "it's live" into "here's exactly how it trades" — required even when the user didn't ask.
