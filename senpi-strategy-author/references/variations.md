# Variations to simulate: picking them, wording them, reading them

The test plan is how a strategy earns real money: the strategy as designed (the control) plus three to ten variations, run as
simulations on virtual money, then the best one taken live. Offer it unprompted once a design exists (built
here, or a template the user picked). Skip it when they asked to go live, or to take a simulation live. It
is a recommendation, never a gate: they can take it live as it is at any point.

## How many

The strategy as designed, which is the control, plus three to ten variations, by how much the design left open:
about three when one or two settings are in question, up to ten when its scoring, its scanner thresholds, its
entries and its exits each leave something open. When they name a number ("test 10 versions"), that is the number.
Every variation of a catalog strategy goes in ONE `plan`: it splits them into batches and quotes them all; relay
it; on the yes, ONE `start-plan` starts them all. Never quote or start a batch at a time, and never run `plan` again
after the yes. A package of their own takes at most 19 in its plan: offer the rest after that plan's yes. Each
simulation uses credits every hour it runs and room on their agent's box, so every variation has to answer a real
question: never pad the list to reach a number.
When their list names the design itself ("3x, standard and 10x"), that one is the design row, under their word
(`--variant "Standard|-|the strategy as it is"`), never a fourth simulation and never a setting changed to make it
differ: 3 asked = 3 quoted = 3 started.
A catalog strategy's plan has no control unless that row is passed. When the test is your proposal, pass it
(`--variant "Control|-|the strategy as it is"`): the plan counts it and quotes it. When they named the count, the
count is theirs, and the plan itself offers to add the control.

## What to vary: one thing per variation

Vary what the design left open: a choice you made for them in the interview, a default they did not pick, the
number you were least sure of. Leverage is always open, a template's too (below). When you pick them, one change per variation, so a result can be traced to its
cause. When the user asks for a variation that changes several things ("leverage 3 with a lower minimum
score"), it keeps every one: all its settings go in its one `--variant`, `;` between them
(`strategy.default_leverage=3;scanner.inputs.minScore=3`). Never drop a setting they asked for: the simulation would not be
what they said yes to.

| Area | Examples | What it tests |
|---|---|---|
| Scoring | the entry score a signal needs | fewer, stronger entries against more, weaker ones |
| Scanner thresholds | a lookback, the move or volume a signal needs, a trend filter on or off | what counts as a setup |
| Entry management | cooldown, max entries a day, slots, size per position (margin %), adds to a held position (`risk.position_scaling`) | how hard it presses a setup |
| Leverage | the leverage, up or down from the design's: 3x and 10x beside its 5x | what a move earns against how often the same ROE stop is hit |
| Exit management | the stop, tighter or looser, inside the design's own preset: the leverage moves it, `max_loss_pct` and the margin stay ([`fitting-the-exit.md`](fitting-the-exit.md)); a clock's length, on a short-term design only | how much room a trade gets |

- **Keys come from the package, never memory.** A setting is a value its `runtime.yaml` already has, keyed
  `strategy.<key>`, `scanner.inputs.<name>`, `entry.<param>`, `exit.<path>` or `risk.<path>` (ops
  **Running variations**). A change to code (a scanner's logic, a new rule) is a fork, not a setting.
- **Adds and reduces are settings only when the base `runtime.yaml` carries every `risk.position_scaling` key
  the variation sets, limits included**; a variation with a key the base lacks is refused. To compare with
  and without adds, build the base with `allow_add: true` and its four limits, and vary
  `risk.position_scaling.allow_add=false` or one limit.
- **Far enough apart to show.** Leverage 2 against 2.1 tells nothing in a few weeks; 2 against 4 does.
- **Leverage is a setting to test, up or down.** A template's leverage (`leverage_max` in the catalog) is the
  choice that version made, not a limit on a test: the money is virtual, so 3x against 10x is what the user
  should learn. Say what moves with it: the same ROE stop sits closer in price (ROE ÷ leverage) and is hit more
  often, a stop still costs the margin × `max_loss_pct`, fees cost more ROE, and the liquidation price comes
  closer (at 10x it can be under 10% from entry, and simulations liquidate as Hyperliquid does), so a wide stop
  can sit past it. A lower leverage shrinks every order: the budget needs `min_budget` × `leverage_max` ÷ the
  variant's leverage (hawk: $15 × 5 ÷ 3 = $25 at 3x), or that variant opens fewer positions than designed, or
  none. Where the scanner caps
  leverage with an input, raise it in the same `--variant`
  (`strategy.default_leverage=10;scanner.inputs.maxLeverage=10`). The only limits: each coin's Hyperliquid
  maximum (the quote names a coin that caps a variant, and it trades at that maximum there), and a
  `leverage_ceiling` a package declares because its code holds leverage down. Lifting that is a code change:
  a fork with the cap raised, its own plan and yes.
- **An exit variation changes one thing in the design's exit, never the preset.** A preset bundles a stop, a
  profit-lock ladder and clocks (SKILL.md decision 7), so a swap changes several things and the result can't be
  traced. `balanced` for `let_winners_run` is not a tighter stop: the stop stays −8%, the first lock drops from
  +20% to +10%, and it adds a 6h weak-peak cut and a 72h timeout. On a thesis that needs weeks, that timeout
  decides the simulation: it closes whatever is open on day three, winner or not (72% of the fleet's
  `hard_timeout` closes were in profit, 15 Oct 2026). To test a tighter exit on a long hold, keep every clock
  off and move the stop as [`fitting-the-exit.md`](fitting-the-exit.md) sets it: through the leverage, with `max_loss_pct`
  and the margin unchanged, so a stop costs every version the same. At a 15% ROE stop,
  `strategy.default_leverage=5` against the design's 3 puts it 3% from entry instead of 5% (2 puts it 7.5% away), and
  the locks, ROE too, move with it. Keep it beyond the market's normal swing. An earlier lock moves
  the ladder's rungs, a list in the package rather than a setting, so it is its own fork, plan and yes, like a
  code change (senpi-strategy-ops, **Running variations**). `retrace_threshold` and `consecutive_breaches_required`
  do nothing while `phase1.enabled` is false, as in every preset, so a variation that changes only them runs the
  control. A clock is a variation only on a short-term design ([`time-cuts-by-horizon.md`](time-cuts-by-horizon.md)).
- **Fees count.** A variation that trades more pays more fees, and simulations charge them: it has to beat
  them, not just win more often.

## Say each one in plain words

Name it by what it changes and what it tests, never by its key: *"Pickier entries: score 7 instead of 5, so
fewer trades but stronger ones."* Those words go in each `--variant` of ops' `deploy.py plan`, which quotes the
list with how often it should trade, the virtual budget ($1,000 unless they name one) and the credits an hour;
relay it as given. A setting set to the design's own value is refused: it would test nothing.

Example, for "crypto is entering a decade-long bull market" (BTC and ETH, long): the strategy as designed buys
pullbacks in an uptrend and gives its exits room; then *deeper pullbacks only* (a scanner threshold), *a
looser trailing stop* (exit management), *half the size per position* (entry management).

## What a simulation is, when the user asks

- **Asked if it is paper trading, say yes: paper trading modernized for the AI era.** Paper trading tested one
  idea at a time. Here the agent codes the strategy and runs many versions of it at once, all day, on
  Hyperliquid's live market with virtual money. Then give the details below.
- **Their strategy's real code, on the real runtime.** A simulation runs the same code on the same runtime as a
  live strategy, on their own agent. No AI model places a trade: the code does, the same way every time.
- **Only the exchange is simulated.** Its orders go to Senpi's simulated exchange, not to Hyperliquid, from a
  wallet with a virtual balance that can't send or receive funds.
- **The market is real.** Hyperliquid's live mainnet prices, order book and funding: not the testnet, and not a
  replay of the past.
- **Fills are modeled.** Each order is priced against the top 20 levels of the live order book; a market order is
  a limit 3% from the mid, with no random slippage added. Hyperliquid's base fees and hourly funding are charged,
  and stops are checked every 3 seconds. Left out: queue position, market impact and latency, so live fills can
  differ.
- **Never guess past this.** Give the page that answers their question:
  [what it is](https://senpi.ai/resources/learn/ai-trading-simulations-on-hyperliquid),
  [how it works](https://senpi.ai/resources/learn/how-hypersim-works),
  [how orders fill](https://senpi.ai/resources/learn/how-simulated-orders-fill-on-senpi),
  [testing many versions](https://senpi.ai/resources/learn/test-strategy-versions-in-hypersim),
  [taking one live](https://senpi.ai/resources/learn/take-a-hypersim-simulation-live).

## Reading the results

- **Time first.** A strategy that trades about once a week needs weeks of running before a ranking means
  anything. Say when it is worth looking; never set a timer to look for them.
- **Rank as senpi-strategy-ops ranks simulations** (its return is already after fees), with the trade count
  and the drawdown beside it: a variation with two trades has proved little.
- **Recommend, then take it live on their yes.** Ops takes that simulation live as it ran
  (`--from-simulation`), with a real-money budget asked then. A simulated result is a record of a simulation,
  never money made and never a promise of live returns.
