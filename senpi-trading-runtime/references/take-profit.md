# Take profit (`exit.take_profit_price_pct`, signal `takeProfitPricePct`)

Requires `@senpi-ai/runtime` `<MIN_RUNTIME_VERSION>` or later. An older runtime refuses the key as unknown
(`UNKNOWN_DSL_CONFIG_KEY`), and the strategy does not run.

- **Where:** `exit.take_profit_price_pct: <number>`, > 0 and < 100, is the strategy default. A signal's
  top-level `takeProfitPricePct` (camelCase, like `marginPct`) overrides it for the position that signal
  opens ([scan-contract.md](scan-contract.md) → *The signal dict*).
- **Unit: price % from the entry fill, at any leverage.** Not ROE, not % of margin. `3` is +3% in price:
  entry 100 → 103 on a long, 97 on a short.
- **What the runtime does:** right after an open fills, it places the take profit once, as a market trigger
  order that closes the whole position. It works with or without `dsl_preset`. With the DSL on, it sits
  beside the DSL stop.
- **Price already past the target** when the order is placed: the runtime closes the position at market.
- **Not placed for:** an entry that rests unfilled; positions the runtime adopts; add and reduce signals
  (the take profit from the open stays, and the venue resizes it to the new size).
- **Close reason:** `take_profit`, shown as "take profit hit".
- **Not `takeProfitPercentage`.** `strategy_update` `takeProfitPercentage` is a different, strategy-level
  setting that the trading engine applies, in ROE. For a runtime strategy use `exit.take_profit_price_pct`
  and `takeProfitPricePct`.
