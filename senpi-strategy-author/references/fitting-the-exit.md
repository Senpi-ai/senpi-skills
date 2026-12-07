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

**First read the market now:** each traded market's current price (`market_get_prices`) and its recent daily
range (`market_get_asset_data`). Every dollar level in the idea (a box width, a stop under a swing low) is a
percent of today's price, never of a price you remember.

1. **Put the stop where the idea is wrong.** Price it beyond the level that invalidates the entry: the
   extreme of the sweep you are fading, the far side of the range, or back inside the level that broke.
   Then check it against the market's normal swing. A stop inside an ordinary day's range gets taken by
   noise before the idea has played out.
2. **Choose the leverage from the stop, then make it a leverage that can trade.** Start from
   `leverage = max_loss_pct ÷ stop distance`, both in percent: a 15% ROE stop 5% from entry is 3×.
   - **Bound it.** Leverage trades only as a whole number from 1× up to the market's maximum, and the
     runtime raises anything under 1× to 1×. A raised or rounded leverage moves the stop: an 8% ROE stop
     meant to sit 20% from entry asks for 0.4×, and at the 1× the runtime uses it sits 8% from entry. So
     round DOWN to a whole number inside that range, then recompute what it means: the stop now sits
     `max_loss_pct ÷ leverage` from entry, at or beyond the level you chose. To keep the stop exactly
     there instead, keep the whole-number leverage and set `max_loss_pct = leverage × stop distance`,
     then size from that new figure (step 3).
     Example: a 5% stop with an 8% ROE `max_loss_pct` asks for 1.6×. Round down to 1×: the stop is now
     8% from entry, beyond the 5% level. To keep it at 5%, set `max_loss_pct: 5` at 1× and size from 5%.
   - **No whole number fits** (the stop is wider than `max_loss_pct` allows even at 1×): widen
     `max_loss_pct` and size from the new figure (step 3), or skip the trade. Never let the runtime move
     the stop inside the idea.
   - **One market, one stop distance:** set the result as `strategy.default_leverage`.
   - **Markets that move differently:** emit a whole-number `leverage` on each signal (top level, see
     `senpi-trading-runtime/references/scan-contract.md`), worked out this way for each market and capped
     at its maximum, so the same `max_loss_pct` lands at or beyond each market's own invalidation. A
     scanner cannot read the `exit:` block: give it the same `max_loss_pct` as a scanner input and change
     the two together.
   - **A stop distance that changes per trade** (a box edge, a swing low, a multiple of the recent range):
     the same, worked out on each signal from that trade's own stop distance. The stop then sits at its own
     level on every trade, and each trade risks the same share of the balance (step 3).
   - **Set `catalog.leverage_max`** to the highest leverage the strategy can use. A leverage that differs
     by market goes on the signal, not in a setting.
3. **Size so a stop costs what the user accepts.** With a percent margin (`marginPct` on a signal,
   `margin_pct` in `runtime.yaml`), the gross loss at the stop is about `marginPct × max_loss_pct ÷ 100`
   percent of the balance the runtime sizes from: the WITHDRAWABLE balance at that moment, not total
   equity. For example, 5% margin with a 20% ROE stop risks about 1% of that balance (5 × 20 ÷ 100) on
   every trade and every market, whatever the leverage. Open positions' margin comes off the withdrawable
   balance, so later trades usually risk less of the account. With a fixed margin (`margin_per_slot`, or
   `budget` ÷ `slots`) the loss at the stop is that margin × `max_loss_pct` ÷ 100 in dollars, and it does
   not shrink as positions open. Fees, funding and slippage come on top of the gross figure.
4. **Set the rungs in multiples of the stop.** With the stop at `max_loss_pct`, a rung at twice that ROE
   means "twice what you risked".
   With per-signal leverage every trade's stop is the same ROE, so a rung is a multiple of the risk on every
   trade: `trigger_pct: 2 × max_loss_pct` is 2R. Example: `marginPct: 10` with `max_loss_pct: 10` risks 1%
   of the balance a trade; a stop 2.5% away is 4×; rungs at 2R, 3R and 5R are `trigger_pct` 20, 30 and 50.
   - Put the first lock where the edge's typical move has happened: a fade's snap back, a breakout's first leg.
   - Raise the locks after it.
   - Keep every rung's floor above the round trip's fees. The floor at a rung is at least `trigger_pct ×
     lock_hw_pct ÷ 100` in ROE (`lock_hw_pct` is a share of the best gain, not an ROE), and the fees in ROE
     are the round trip's price cost × leverage. A `lock_hw_pct` of 0 puts the stop at entry and closes at the
     round trip's cost: say so, and offer the lock that clears it (`lock_hw_pct ≥ 100 × fees in ROE ÷
     trigger_pct`).
   - A time cut's `weak_peak_cut.min_value` is ROE too. If a time cut is on, refit it with the leverage,
     or a multi-day idea becomes a 6-hour one.
5. **Test the fit before you call it fitted.** Replay the strategy's own entries with three to five stop
   sizes (offline, following [`shadow-testing.md`](shadow-testing.md)), or run them as simulation
   variations. A stop-size variation moves the stop in price at the same risk: change the leverage (or
   the scanner's stop input when the leverage is per signal) and keep `max_loss_pct` and the margin. The
   rungs move in price with it. Pick from the results, not from the preset.
6. **Say it in price terms.** For example: *"At 3× your stop is 5% from entry. BTC has been moving about
   5% a day, so an ordinary day won't take it out. The first lock engages at +20% ROE, which is +6.7% of
   price."*

## Worked example

Replay of a squeeze-breakout rule on 59 Hyperliquid markets (every market that traded at least $10M on
4 Dec 2026 and had enough history), May to 4 Dec 2026, on hourly candles from the public info API. Costs:
a round trip of 0.11% on crypto and 0.04% on stock perps (taker fees plus slippage), and each market's own
average hourly funding over the last 60 days, charged for the hold.
Each trade risks 1% of account equity (the replay's basis); at most 4 positions, 3 on one side. The rule enters when a market breaks its
24-hour range after its volatility has compressed.

| Exit (same `let_winners_run` rungs) | Stop in price | Result | Worst closed-trade drawdown |
|---|---|---|---|
| The preset as written, 4× | 2% | +35% | −23% |
| Stop fitted to the markets, 3× at 15% ROE | 5% | +36% | −6% |
| Tighter | 3% | +12% | −16% |
| Looser | 7.5% | −6% | −12% |

The entry rule and the rungs in ROE were the same in every row. The rungs' distance in price moved with
each row's leverage, and a different stop frees and fills slots at different times. Fitting the stop to
how far these markets move cut the worst closed-trade drawdown from 23% to 6%, and both a tighter and a
looser stop did worse. The
preset's number was a starting point; the right one came from testing.

## What stays fixed

- Field names and structure come from `dsl-presets.yaml`. Never invent a field.
- Time cuts follow the horizon: [`time-cuts-by-horizon.md`](time-cuts-by-horizon.md).
