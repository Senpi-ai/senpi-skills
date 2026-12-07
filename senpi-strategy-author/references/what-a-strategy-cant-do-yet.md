# What a strategy can't do yet, and what to offer instead

A strategy holds **one position per asset**: one entry opens it and one exit closes all of it. Say so
before you design around it, as the user's agent: "I can't add to an open position yet, but I can…".

## What happens today

- **A signal on an asset that is already open is skipped** (`position_already_exists`), long or short.
  The runtime never adds to, averages or reverses a position and never changes its leverage, so the
  scanner needs no state to prevent that.
- **`slots` counts positions on different assets.** On a one-asset strategy, `slots` above 1 does nothing.
- **Every exit closes the whole position.** No rung of the ladder sells part of it, and a scanner
  cannot: every write, `edit_position` included, is blocked to scanners.
- **Leverage is set once, when the position opens**: the signal's `leverage`, else the strategy's
  default. The stop's distance in price follows from it (`max_loss_pct ÷ leverage`).

## What to offer

| The user asks for | What works today |
|---|---|
| Scaling in: adds on a pullback, averaging | One full-size entry. A new entry on that asset can follow only after the position has closed (`per_asset_cooldown_seconds` can hold it back). |
| A leverage ladder: leverage that steps as the trade moves | Leverage chosen on each entry, from that trade's own stop distance ([`fitting-the-exit.md`](fitting-the-exit.md), step 2). |
| Scaling out: "sell a third at +10%, let the rest run" | The closest full-close ladder: locks that start at the user's levels. Nothing is sold on the way up, and a reversal closes all of it at the locked level ([`explaining-the-exit.md`](explaining-the-exit.md)). |
| A stop moved to breakeven | A rung with `lock_hw_pct: 0` puts the stop at entry: it closes flat before fees, a small loss after them. Say so, and offer the lock that clears them ([`fitting-the-exit.md`](fitting-the-exit.md), step 4). |

Then build what the user chooses.
