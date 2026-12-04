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
2. **Choose the leverage from the stop, not the stop from the leverage.** `leverage = max_loss_pct ÷ stop
   distance`, both in percent: a 15% ROE stop 5% from entry is 3×.
   - **One market:** set it as `strategy.default_leverage`.
   - **Markets that move differently:** emit `leverage` on each signal (top level, see the scan contract), so
     the same `max_loss_pct` lands at each market's own distance. Cap it at the market's maximum leverage.
3. **Size so a stop costs what the user accepts.** Loss at the stop = `marginPct × max_loss_pct`. For
   example, 5% margin with a 20% ROE stop risks 1% of the account on every trade and every market,
   whatever the leverage.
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

Replay of a squeeze-breakout rule on 81 Hyperliquid markets, May to 4 Dec 2026. It includes fees and an
estimate of funding, at 1% of the account at risk per trade. The rule enters when a market breaks its
24-hour range after its volatility has compressed.

| Exit (same `let_winners_run` rungs) | Stop in price | Result | Worst drawdown |
|---|---|---|---|
| The preset as written, 4× | 2% | +34% | −23% |
| Stop fitted to the markets, 3× at 15% ROE | 5% | +36% | −6.7% |
| Tighter | 3% | +11% | −17% |
| Looser | 7.5% | −6% | −12% |

The entries and the rung shape were the same in every row. Fitting the stop to how far these markets
move cut the worst drawdown by about two-thirds, and both a tighter and a looser stop did worse. The
preset's number was a starting point; the right one came from testing.

## What stays fixed

- Field names and structure come from `dsl-presets.yaml`. Never invent a field.
- No `lock_hw_pct` is 0.
- Time cuts follow the horizon: [`time-cuts-by-horizon.md`](time-cuts-by-horizon.md).
