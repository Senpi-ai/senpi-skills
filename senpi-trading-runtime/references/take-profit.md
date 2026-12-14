# Take profit (`exit.take_profit_price_pct`, signal `takeProfitPricePct`)

Requires `@senpi-ai/runtime` `<MIN_RUNTIME_VERSION>` or later. An older runtime refuses the key as unknown
(`UNKNOWN_DSL_CONFIG_KEY`): at load when `exit.dsl_preset` is set; otherwise load and `senpi validate` pass,
and the runtime refuses it when it starts. Either way the strategy does not run.

- **Where:** `exit.take_profit_price_pct: <number>`, > 0 and < 100, is the strategy default; a value out of
  range fails at load. A signal's top-level `takeProfitPricePct` (camelCase, like `marginPct`) overrides it
  for the position that signal opens ([scan-contract.md](scan-contract.md) → *The signal dict*). A signal
  value outside (0, 100) is rejected by the scaffold and by `POST /signals`. On a batch ingest item
  (`signals[]`) it is left off silently, and in an LLM decision payload it is ignored with a WARN; in both
  cases the yaml value applies. `senpi validate` warns
  (`W_VALIDATE_TAKE_PROFIT_PCT_SUSPICIOUS`) on a signal value below 0.1: `0.03` means 0.03%, not 3%.
- **Unit: price % from the entry fill, at any leverage.** Not ROE, not % of margin. `3` is +3% in price:
  entry 100 → 103 on a long, 97 on a short.
- **What the runtime does:** right after an open fills, it places the take profit once, as a market trigger
  order that closes the whole position. It works with or without `dsl_preset`. With the DSL on, it sits
  beside the DSL stop. A partial entry fill gets a take profit sized to the filled part.
- **Price already past the target** when the order is placed: the runtime closes the position at market,
  but only when the venue's refusal names the open's direction. A refusal for the other side (the position
  was flipped by hand) logs a WARN and closes nothing.
- **Placement failure:** any other refusal or error, after retries on a busy answer, logs a WARN and may
  leave the position with no take profit. A failed past-price market close logs an ERROR.
- **Not placed for:** an entry that rests unfilled; positions the runtime adopts; add and reduce signals
  (the take profit from the open stays, and the venue resizes it to the new size). A crash between the
  fill and the placement leaves the position with no take profit; it is not placed later.
- **Misspelled key:** an unknown `exit:` key is refused (`UNKNOWN_DSL_CONFIG_KEY`): at load with
  `exit.dsl_preset`; without it, only when the runtime starts (load and `senpi validate` pass).
- **Close reason:** `take_profit`; the app shows "take profit hit". With the DSL off and no
  `position_tracker` scanner, the runtime records no close.
- **Not `takeProfitPercentage`.** `strategy_update` `takeProfitPercentage` is a different, strategy-level
  setting that the trading engine applies, in ROE. For a runtime strategy use `exit.take_profit_price_pct`
  and `takeProfitPricePct`.
