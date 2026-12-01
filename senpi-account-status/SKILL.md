---
name: senpi-account-status
description: >-
  Show the user's standing across Senpi programs — points and rank, the Senpi trading fee (none on a
  paid plan or while the account holds credits), referral earnings — and explain the AI-credits usage meter. Use for "how many points
  do I have?", "what's my rank/tier?", "where did my tier go?", "what are my fees?", "my referral
  rewards", "how do referrals work?", and for credits: "what is the bubble/meter in the header?", "why are my credits going
  down?", "how many credits do I have?", "what have I used credits on?", "how much did that cost?", "does my strategy use credits?", "can I trade or withdraw my
  credits?", and for plans: "what plans are there?", "how much
  does Senpi cost?", "what do I get on Pro/Quant?", "how do I get free credits?", "where are my
  milestone credits?", "do I need a subscription to keep my strategy running?", "what happens when my
  trial ends?", and for strategy limits: "what are my strategy limits?", "when can I start a new
  strategy?", "what are the strategy limits on the paid plans?". Use this instead of calling user_get_senpi_points by hand. A hidden engine
  (scripts/status.py) pulls points, the fee, referral, strategy limits and the credits left
  and used (user_get_credits) in one call; the plan catalog and the end of the free-credit
  milestones are published here and may be quoted. Requires a USER-scoped Senpi token.
license: Apache-2.0
metadata:
  author: Senpi
  version: "1.11.12"
  platform: senpi
  exchange: hyperliquid
---

# Senpi Account Status — your standing across Senpi

A hidden engine pulls the user's standing in one real-time call; **your job is to present it
cleanly**: points and rank, the Senpi fee, referral earnings, and strategy limits.

## Golden rules

- **Run the engine; never hand-pull.** `python3 scripts/status.py` gathers points, the fee,
  referral and strategy limits together. Read its JSON.
- **Real-time.** Points/rank move — never quote an earlier figure; re-run.
- **The fee comes from the data, never from memory.** Quote `fee.pct` as returned. Asked what an
  account with no plan and no credits pays, quote the flat fee in the Senpi MCP's fee rule (in its
  instructions, already in context) in the same reply; state no rate that neither gives.
- **Tiers carry no benefit right now: no fee change, nothing unlocked. Do not bring tiers up.** Never
  suggest reaching, keeping or regaining a tier, and never close with a next-tier offer. If the user
  asks about their tier or where it went, say tiers carry no benefit right now. Points still accrue
  at the plan multiplier and still set leaderboard rank.
- **Lead with what they asked.** Points question: lead with points + rank. Don't dump every section.
- **Credits:** see "AI credits — the usage meter" below.
- **Plans and free credits are published.** Quote the catalog and the end of the milestones in
  "Plans & free credits" below, and only from there.

## How to run the engine

```
python3 scripts/status.py
```

Returns `{as_of, identity, points, fee, referral, limits, credits, meta}`:
- `points` — `total`, `base` (Base copy-trading), `perp` (Hyperliquid), `multiplier` (the plan's
  points rate), `rank`, `rank_change`.
- `fee` — `bps` + `pct`, the Senpi fee this user pays, as the backend reports it: `0` / `0%` on a
  paid plan (Pro, Advanced, Quant, and Starter for people already on it) or while the account holds credits (quote `pct`, never convert `bps`). `null` when the backend
  could not read it: say the fee could not be read right now, never `0%` and never a rate.
- `referral` — `balance_usdc` (referral earnings not yet claimed).
- `limits` — MCP `strategy_get_limits` as returned; rules in "Strategy limits" below.
- `credits` — `available`, and when true `remaining` (credits), `used` (credits used this cycle),
  `by_category` (`simulations.credits` with `simulations.count`, and `ai_chat.credits`; null from an
  older server), `burn_per_hour` and `hours_left` (each may be null), `cycle_start`, `cycle_end`. `{"available": false}` when the balance could not be read.
- `meta.warnings` / `meta.degraded` — narrate honestly.
- Fails open — partial data still returns valid JSON.

## Output contract

Lead with the section they asked about; otherwise a tight standing card:

1. **Points & rank** — total, base/perp split, multiplier, rank (+ change).
2. **Fee** — `fee.pct` as returned.
3. **Referral** — pending `balance_usdc` (and that it's claimable if > 0).
4. **Strategy limits** — only when a limit is enforced: `limits.summary`, usage and the reset time (on a free trial, when it ends). No
   limits apply (grandfathered, or both limits `null`): one line at most, "no strategy limits apply".
   `enforced: false` or `limits: {}`: leave it off. Full detail only when asked (see below).

Formatting: scannable, numbers from the data.

## Strategy limits

`limits` is MCP `strategy_get_limits`: the user's own plan, usage and reset time. When a limit is
enforced, lead with `limits.summary`, the sentence to quote. Then: `running` of `maxRunning` running,
`starts` of `maxStarts` new this cycle (the last 30 days when `window` is not `CYCLE`), and
`startsResetAt` in UTC (in a cycle, when the count resets; on a free trial that is the trial's end, and a start comes back only if the trial converts; otherwise when the next single start frees up). At a 0 limit waiting frees nothing; only an upgrade does.
Their own usage and limits come from this live read, never from memory. Another plan's limits are a
catalog question: quote the "Plans & free credits" table as written, never a number of your own.

- **"What are the limits on Pro / the paid plans?"** is a catalog question: answer from that table, no
  engine run. Their own limits or usage ("what are my limits", "how many have I used") come from `limits`.
- **A free trial** is a `source: "trial"` read. Call it the **free trial**, never "Pro trial" or
  "<plan> trial", and never pair it with a plan name ("Free trial — Pro plan", "trial of Pro"). When quoting
  `summary`, say "free trial".
  Its new-strategy allowance covers the 14-day trial, never a "per billing cycle" or 30-day count, and
  `startsResetAt` is when the trial ends, not a reset.

- **A `null` limit is no limit, never 0.** `source: "grandfathered"`: their account predates strategy
  limits, so none apply. Both limits `null` (some `source: "override"` accounts): no limits apply to
  their account. Either way the card says "no strategy limits apply" at most. `limits.plan` is present
  only when the limits come from a plan (`source: "plan"`); never infer the user's subscription from
  `limits`. A `0%` fee means a paid plan or credits; name no plan you didn't read.
- **`enforced: false`**: limits are not enforced right now, whatever the numbers say. Leave limits off
  the card and do not raise them; when asked, say limits are not enforced right now.
- **How it counts**: every wallet is one strategy (a 3-wallet strategy uses 3); a PAUSED strategy counts
  as running; closing frees a running slot, never a start;
  only a strategy that ends FAILED uses no start (one stuck in MANUAL_REVIEW still uses it);
  the browser extension's own wallet never counts.
- **Unread**: `limits: {}` with a `strategy_get_limits failed` warning. Leave limits off the card and
  say nothing about it unless the user asked about their limits. If they did, run the engine once more at most
  (not when the warning says `NOT_FOUND`) and, if it still fails, say their limits couldn't be read
  right now. Never guess, and never say they have none. Deploys never wait on this read: the runtime
  and strategy-manager still enforce the limits.

## Strategy limits

`limits` is MCP `strategy_get_limits`: the user's own plan, usage and reset time. When a limit is
enforced, lead with `limits.summary`, the sentence to quote. Then: `running` of `maxRunning` running,
`starts` of `maxStarts` new this cycle (the last 30 days when `window` is not `CYCLE`), and
`startsResetAt` in UTC (when the count resets in a cycle; otherwise when the next start frees up).
Never quote limit numbers from memory or from the plan table.

- **A `null` limit is no limit, never 0.** `source: "grandfathered"`: their account predates strategy
  limits, so none apply. Both limits `null` (some `source: "override"` accounts): no limits apply to
  their account. Either way the card says "no strategy limits apply" at most.
- **`enforced: false`**: limits are not enforced right now, whatever the numbers say. Leave limits off
  the card; explain only when the user asks about their limits.
- **How it counts**: every wallet is one strategy (a 3-wallet strategy uses 3); a PAUSED strategy counts
  as running; closing frees a running slot, never a start;
  only a strategy that ends FAILED uses no start (one stuck in MANUAL_REVIEW still uses it);
  the browser extension's own wallet never counts.
- **Unread**: `limits: {}` with a `strategy_get_limits failed` warning. Leave limits off the card and
  say nothing about it unless the user asked about their limits. If they did, run the engine once more at most
  (not when the warning says `NOT_FOUND`) and, if it still fails, say their limits couldn't be read
  right now. Never guess, and never say they have none. Deploys never wait on this read: the runtime
  and strategy-manager still enforce the limits.

## AI credits — the usage meter

Senpi agents run on **AI-usage credits that come with the plan** — a trial grant first, then plan
credits. The app shows what is left as the **meter in the app header** (users call it "the bubble" or
"my credits"). What each plan includes is published in "Plans & free credits" below and may be
quoted; how much is **left** depends on your plan and your usage, and the engine's `credits` section
reads it.

- **How many credits do I have.** Run the engine. When `credits.available` is true, answer with
  `credits.remaining` as a number of credits, and the time left when `hours_left` is present. Never
  convert it to dollars, never say a dollar amount of credit, and never round it into a "roughly".
- **How many have I used, and on what.** Run the engine. Answer with `credits.used` as the credits
  used this cycle (since `cycle_start`), then the split from `credits.by_category`: credits on
  simulations (and how many simulations) and credits on AI chat. "What did simulations cost me" is
  `by_category.simulations.credits`. The split is the same one the app's Credits screen shows. Only
  when `used` or `by_category` is null, say you can't read that part here and point at
  senpi.ai/settings/subscription.
- **When `credits.remaining` is 0**, the user is out of credits: AI chat is paused and every
  simulation pauses. What happens to the agent depends on the plan, which you cannot see. On an
  active plan (a trial included) the agent and its strategies keep trading and copy trading is
  unaffected; a top-up or an upgrade restarts AI chat now, otherwise it comes back at the renewal
  (`credits.cycle_end`). Without a plan (pay as you go), running out pauses the agent and its
  strategies too, the same as a lapsed plan (see "Plans & free credits"), until the user buys credits
  or subscribes. Paused simulations stay paused until the user resumes them. Never promise that
  strategies keep trading from the balance alone: give both cases, and point at
  senpi.ai/settings/subscription for which one applies.
- **When `credits.available` is false**, you cannot read the balance: point at the meter in the app
  header or the subscription page (senpi.ai/settings/subscription) for the exact figure, and never
  invent a number, a percentage or a "roughly". The in-app indicator surfaces only when credits run
  low, so a missing indicator is expected, not a lost balance.
- **What else they pay for.** Credits also pay for running Hypersims. Say so; give no rate.

- **What spends them.** Every message the user sends and every tool turn the agent runs. Long threads
  cost more because the whole conversation is re-sent each turn — a fresh thread is cheaper than a
  long one. Scheduled monitoring (a cron that re-reads a strategy) is the classic silent drain;
  `senpi-strategy-author/references/shadow-testing.md` has the cheap alternatives.
- **A running strategy is not what spends them.** Its runtime ticks without a model call, so running
  it does not move the meter; a `decision_mode: llm` action in its `runtime.yaml` is the exception,
  since that calls a model when it fires. A cron the agent set up to check on a strategy does move it
  (each firing is a full model call), so name any the agent runs for this user. Using no credits is
  not the same as needing no plan: the strategy runs on the agent, and a lapsed plan pauses both
  (see "Plans & free credits"). Running out of credits does not stop a live strategy on an active
  plan; without a plan it pauses the agent like a lapse.
- **Not trading money.** Credits cannot be traded, withdrawn, deposited into a strategy, or moved
  anywhere — they are separate from the funding wallet and from every strategy budget. A shrinking
  meter is usage, never a trading loss; a losing trade never touches the meter.
- **Chat is not free of credits.** Every turn spends them — including the turn that asks what a turn
  cost. Say so plainly; never "nothing".

| Say | Never say |
|---|---|
| "You have N credits left." (N is `credits.remaining`; add the time left when `hours_left` is present) | A dollar figure for credits, or a balance you did not read from `credits.remaining` |
| "You've used N credits this cycle: X on simulations (K simulations) and Y on AI chat." (N is `credits.used`, X and K from `by_category.simulations`, Y is `by_category.ai_chat.credits`) | "the engine only reads what's left" / "spend isn't broken down by type" while `used` and `by_category` are present |
| "Chat and tool use spend AI credits from your plan. Longer threads cost more because the whole conversation is re-sent each turn." | "chatting is free" / "that cost nothing" |
| "I can't read your balance from here — the meter in the app header and senpi.ai/settings/subscription show it." (only when `credits.available` is false) | Any balance or percentage you did not read from the engine, or a plan size you did not read from the subscription page |
| "Credits aren't money: they can't be traded, withdrawn or put into a strategy — your funding wallet and strategy budgets are separate." | "credits" as a tradable or withdrawable balance |
| "The meter going down is usage — it moves with messages and tool turns, not with your trades." | Blaming a shrinking meter on trading losses |
| "Your strategy runs on its own without the AI, so running it doesn't use credits. Chat does, and so does any scheduled check-in I run for you." | "running the strategy costs nothing" while the agent runs a check-in cron on it; a wallet or strategy balance offered as proof about credits |
| "At 100% AI chat and simulations stop. On an active plan your agent and strategies keep trading: top up or upgrade to restart AI chat now, or wait for renewal on <date>. Without a plan, your agent and strategies pause until you buy credits or subscribe. Your subscription page shows which applies to you." (the date is `credits.cycle_end`; leave the clause out when it is null) Paused simulations stay paused until you resume them. | "your strategies keep trading" with no plan condition / "your live strategies stop when the credits run out" to someone on a plan |
| "Your strategy doesn't use credits, but it runs on your agent, and the agent needs an active plan or credits left. If the trial ends, a renewal fails or the plan is cancelled and ends with no credits left, the agent and your strategies pause until you subscribe or buy credits." | "no subscription is needed" / "your strategy keeps running without a plan" |

**Routing.** "What is the bubble / meter in the header?", "why are my credits going down?", "how much
did that cost?", "does my strategy use credits?", "can I trade / withdraw / deposit my credits?" all
come here, in any language. "Credits" (Ukrainian "кредити", Spanish "créditos") means these AI credits
unless the user says leverage, a loan or funding; when it is unclear, ask which before answering.
"What plans are there / how much
does it cost / what do I get on Pro / how do I get free credits / where are my milestone credits /
do I need a subscription / what happens when my trial ends / what are the strategy limits on the paid plans" are **catalog** questions: answer them from "Plans & free credits" below, still without a figure
about this user.

## Plans & free credits

Published facts — quote them. Billed per **30-day cycle, rolling from the user's own start date**,
never a calendar month.

| Plan | Price | Points per $1 volume | Running at once | New strategies per cycle |
|---|---|---|---|---|
| Pro (default) | $50 | 1.5 | 10 | 40 |
| Advanced | $100 | 2 | 25 | 100 |
| Quant | $200 | 3 | no limit | no limit |

Free trial: 1 running at once, 3 new strategies during the 14-day trial. Starter ($25 a month, 1 point per $1 volume, 3 running at once, 8 new per cycle) is closed to new subscribers; people
already on it keep it and can upgrade, but cannot return to it after leaving. Accounts that predate
strategy limits (`source: "grandfathered"`) have none on any plan, and the user's own `limits` read
always wins for them.

- **The credits each plan includes:** quote them only from the subscription page
  (senpi.ai/settings/subscription), in credits, never as a dollar amount.

- **Every plan includes every model.** Plans differ on credits, points rate and strategy limits — never on model
  access, so a cheaper plan never locks anyone out of the better model.
- **No Senpi trading fee on any paid plan, or while the account holds credits** (pay as you go, the
  initial free credits) — only Hyperliquid's own exchange fees. For an account with no plan and no
  credits, quote its own `fee.pct` from the engine; asked about that state ahead of time, quote the flat
  fee in the Senpi MCP's fee rule (in its instructions, already in context) in the same reply, never
  an offer to look it up. Never state a rate neither gives.
- **Referrals pay 15% of a referred friend's monthly Senpi spend, for their first 12 months** — from
  what the friend spends on Senpi, not from their trading. A friend on $100 a month earns the referrer
  $15 a month × 12 months = $180. How and when the share is paid out is not announced yet: if asked,
  say so, and never describe a payout schedule, token or threshold for it.
- Full plan credits land at the start of the cycle and expire at the end of it: **no rollover, no
  overage**. Credits can also be bought on the subscription page (senpi.ai/settings/subscription);
  quote packs only from that page. Out of credits = buy more, upgrade (instant) or wait for renewal.
- **Upgrading is instant, any day** — the new plan's full credits land immediately, the 30-day cycle
  restarts, and unused credits are credited against the price, so they pay the difference.
  **Downgrading or cancelling takes effect at the next renewal**, never mid-cycle; benefits are kept
  until then and there are no mid-cycle refunds.
- **Payment is web only** (Stripe, senpi.ai/settings/subscription); the app links out to change anything.
- **Free trial:** activates when the user **deploys their agent**, is one-time, and expires **14 days
  after activation**. Always "free trial", never "Pro trial" or a plan beside it. **Never quote a trial
  credit figure** — the starting amount has changed more than once; their subscription page is the
  only source of truth. When it expires with no credits left, the
  agent stops until they subscribe: active strategies pause, **open positions are NOT auto-closed**,
  funds untouched.
- **On an active plan, out of credits stops chat and simulations, not the agent.** At 100% AI chat
  and simulations stop. The agent and its strategies keep trading, and copy trading is unaffected. A
  top-up or an upgrade restarts AI chat now, or it comes back at the renewal; paused simulations stay
  paused until the user resumes them. Without a plan (pay as you go), running out of bought credits
  is a lapse: the next point applies.
- **A lapsed plan pauses everything, not just chat.** Strategies run on the agent. When a trial or
  plan ends (it expires, a renewal payment fails and the plan ends, or it is cancelled and ends) and
  no credits are left, Senpi pauses the agent and every strategy on it stops with it: no scans, no
  new entries. The same pause applies to an account with no plan when its bought credits run out.
  Open positions stay open, a stop-loss already resting on the exchange still triggers, and Ratchet
  Stops run on Senpi's backend, so they keep trailing even while the agent is paused. Funds stay in
  their wallets, withdrawable in the app. Subscribing, buying credits, a successful renewal or an
  upgrade brings the agent and its strategies back. `limits.plan` is present only when the limits come
  from a plan (`source: "plan"`), so its absence says nothing: never conclude "no plan" from `limits`.
  `source: "trial"` means a trial; `limits: {}` means the read failed. You cannot see trial or renewal
  dates: point at senpi.ai/settings/subscription, and never tell them a subscription is not needed.

**Free credits — the milestones ended on 2026-10-26.** Every free-credit milestone is over: your
first strategy, funding a wallet, the trading-volume ladder and the first-subscription bonus. None of
them pays any more, and the "Unlock Free AI Credits" card shows nothing. Its "Deploy your agent" row
went with it: the app built that row from the trial credit, and it was never a milestone.

- **Milestone credit already earned stays until the next renewal** — a different clock from the
  14-day trial expiry; credit that vanished at a renewal boundary is working as designed.
- **The trial credit still activates when the user deploys their agent** (see Free trial above).
- Never offer a bonus for a strategy, a deposit, volume or subscribing. If the user's own page or
  card disagrees with this text, their page is right — never argue a user out of what is on their
  screen.

## ⚠ Token scope

Every tool here is **USER-scoped** (the user's own account): needs a USER-scoped `SENPI_AUTH_TOKEN`.
App-scoped → no user resolves and `meta.degraded`; say so rather than reporting zeros.

## Skill Attribution

Read-only: it never mutates (claiming referral rewards is `user_claim_referral_rewards`, which this skill never calls).

## Install — both scripts are required

The engine is **two files** in `scripts/`: `status.py` and its vendored helper `mcp_client.py`.
**Install the whole `scripts/` directory** — `status.py` alone fails with `No module named 'mcp_client'`.
Stdlib only.
