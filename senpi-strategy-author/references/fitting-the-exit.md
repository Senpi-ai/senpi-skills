# Fitting the exit to the strategy

A DSL preset is a shape, not an answer. Its `max_loss_pct` and every `trigger_pct` are ROE (a percent of
margin), and ROE becomes a price move by dividing by leverage. So one preset is a different exit at 2× and at
5×, and a different exit on a market that swings 10% a day and one that swings 1.5%. Copy a preset's fields
and structure from [`dsl-presets.yaml`](dsl-presets.yaml), then fit its numbers to the strategy you are building.

## How far markets move

Median daily high-to-low range, 13 Nov to 4 Dec 2026:

| Market | Range | Market | Range |
|---|---|---|---|
| xyz:SP500 | 1.5% | SOL | 5.6% |
| xyz:XYZ100 | 2.6% | xyz:NVDA | 6.7% |
| xyz:GOLD | 2.9% | HYPE | 8.1% |
| BTC | 4.8% | ZEC | 10.8% |
| ETH | 5.1% | xyz:SOXL | 17.9% |

`let_winners_run` at 4× puts the stop 2% from entry (8% ROE ÷ 4). That is wider than a normal day on the
S&P perp and inside a normal few hours on HYPE. These numbers move: read the markets' current range from
their candles (`market_get_asset_data`) when you fit.

## The method

1. **Put the stop where the idea is wrong.** Price it beyond the level that invalidates the entry: the
   extreme of the sweep you are fading, the far side of the range, or back inside the level that broke.
   Then check it against the market's normal swing. A stop inside an ordinary day's range gets taken by
   noise before the idea has played out.
2. **Choose the leverage from the stop, then make it a leverage that can trade.** Start from
   `leverage = max_loss_pct ÷ stop distance`, both in percent: a 15% ROE stop 5% from entry is 3×.
   - **Bound it.** Leverage trades only as a whole number from 1× up to the market's maximum, and the
     runtime raises anything under 1× to 1×. A raised or rounded leverage moves the stop: 8% ROE at 1×
     is 8% from entry, not the 20% you chose. So round DOWN to a whole number inside that range, then
     recompute what it means: the stop now sits `max_loss_pct ÷ leverage` from entry, at or beyond the
     level you chose. To keep the stop exactly there instead, keep the whole-number leverage and set
     `max_loss_pct = leverage × stop distance`, then size from that new figure (step 3).
     Example: a 5% stop with an 8% ROE `max_loss_pct` asks for 1.6×. Use 2× with `max_loss_pct: 10`
     (still 5% from entry) and size from 10%.
   - **No whole number fits** (the stop is wider than `max_loss_pct` allows even at 1×): widen
     `max_loss_pct`, or skip the trade. Never let the runtime move the stop inside the idea.
   - **One market:** set the result as `strategy.default_leverage`.
   - **Markets that move differently:** emit a whole-number `leverage` on each signal (top level, see the
     scan contract), worked out this way for each market and capped at its maximum, so the same
     `max_loss_pct` lands at or beyond each market's own invalidation.
3. **Size so a stop costs what the user accepts.** The gross loss at the stop is about `marginPct ×
   max_loss_pct` of the balance the runtime sizes from: the WITHDRAWABLE balance at that moment, not
   total equity. For example, 5% margin with a 20% ROE stop risks about 1% of that balance on every trade
   and every market, whatever the leverage. With other positions open the withdrawable balance is smaller,
   so later trades risk less of the account, and fees, funding and slippage come on top of the gross
   figure.
4. **Set the rungs in multiples of the stop.** With the stop at `max_loss_pct`, a rung at twice that ROE
   means "twice what you risked".
   - Put the first lock where the edge's typical move has happened: a fade's snap back, a breakout's first leg.
   - Raise the locks after it.
   - Keep every rung's floor above the round trip's fees. The floor at a rung is `trigger_pct × lock_hw_pct ÷ 100`
     in ROE (`lock_hw_pct` is a share of the best gain, not an ROE), and the fees in ROE are the round trip's
     price cost × leverage. No `lock_hw_pct` is 0.
5. **Test the fit before you call it fitted.** Replay the strategy's own entries with three to five stop
   sizes (offline, following [`shadow-testing.md`](shadow-testing.md)), or run them as simulation
   variations. Pick from the results, not from the preset.
6. **Say it in price terms.** For example: *"At 3× your stop is 5% from entry. BTC has been moving about
   5% a day, so an ordinary day won't take it out. The first lock engages at +20% ROE, which is +6.7% of
   price."*

## Worked example

Replay of a squeeze-breakout rule on 59 Hyperliquid markets (every market that traded at least $10M on
4 Dec 2026 and had enough history), May to 4 Dec 2026, on hourly candles from the public info API. Costs:
a round trip of 0.11% on crypto and 0.04% on stock perps (taker fees plus slippage), and each market's own
average hourly funding over the last 60 days, charged for the hold.
Each trade risks 1% of the account; at most 4 positions, 3 on one side. The rule enters when a market breaks its
24-hour range after its volatility has compressed.

| Exit (same `let_winners_run` rungs) | Stop in price | Result | Worst drawdown |
|---|---|---|---|
| The preset as written, 4× | 2% | +35% | −23% |
| Stop fitted to the markets, 3× at 15% ROE | 5% | +36% | −6% |
| Tighter | 3% | +12% | −16% |
| Looser | 7.5% | −6% | −12% |

The entries and the rung shape were the same in every row. Fitting the stop to how far these markets
move cut the worst drawdown from 23% to 6%, and both a tighter and a looser stop did worse. The
preset's number was a starting point; the right one came from testing.

## What stays fixed

- Field names and structure come from `dsl-presets.yaml`. Never invent a field.
- No `lock_hw_pct` is 0.
- Time cuts follow the horizon: [`time-cuts-by-horizon.md`](time-cuts-by-horizon.md).
