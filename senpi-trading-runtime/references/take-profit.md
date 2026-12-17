# Take profit (`exit.take_profit_roe_pct`, signal `takeProfitRoePct`)

Requires `@senpi-ai/runtime` `<MIN_RUNTIME_VERSION>` or later. On an older runtime the yaml key stops the
strategy from loading, and a signal's `takeProfitRoePct` is dropped with only a stderr warning, so no take
profit is placed.

- **Where:** `exit.take_profit_roe_pct: <number>` is the strategy default. It sits under `exit:` beside
  `dsl_preset`, never inside it, and never replaces it: `senpi validate` refuses a package with no preset
  (`E_VALIDATE_NO_DSL_EXIT`). A signal's top-level `takeProfitRoePct` overrides the default
  ([scan-contract.md](scan-contract.md)).
- **Signal value scope:** only the position that signal opens. A later position on the coin, or a flip, gets
  the yaml value or its own signal's value.
- **Unit:** ROE %, the same unit as `trigger_pct`. A number from 0.1 to 1000, inclusive; any other yaml value
  is refused.
- **Bad signal value:** the scanner rejects the signal before it is sent, as a scanner error with no
  `signal.outcome`; nothing opens and the yaml value is not used instead. `signal.outcome` reason
  `invalid_take_profit` comes only from a signal that skips the scanner's checks.
- **What it does:** closes the whole position. Placed after the open fills, checked every ~30 s, and placed
  again when missing, short or off its price. The yaml value covers every position: open, adopted, and resting
  entries once they fill. If the price is already past the target, the runtime closes at market.
- **Short limit:** a short whose target price would be at or below 0 (take profit at or above 100 ×
  leverage, e.g. 300 at 3x) gets no take profit.
- **Not placed:** a short past that limit, or a placement that fails, emits `take_profit.not_placed`.
- **Adding the key to a running strategy:** a position already past its target closes at market within
  about 30 s, and a take profit set by hand or by `strategy_update` on that coin is replaced. Tell the user
  before adding it.
- **Removing the key from a running strategy:** stops new take profits and cancels nothing. Existing
  take-profit orders stay and can still fill; a position with its own signal value keeps its take profit. To
  drop one, cancel it with `edit_position` (`takeProfit.percentage: 0`). Tell the user.
- **Tiers:** a take profit at or below the first tier's trigger in ROE (`trigger_pct`, or `trigger_r` × 1R)
  closes before the ratchet starts, so no tier engages; tell the user (`senpi validate` warns).
- **Simulation strategies:** the take profit works the same.
- **Close reason:** `take_profit` marks only the runtime's own market close; an exchange fill reads
  `manual_close` or `closed_externally` ([runtime-concepts.md](runtime-concepts.md#dsl-close-reasons)).
- **Not `takeProfitPercentage`.** Both are ROE, but `strategy_update` `takeProfitPercentage` is a separate
  setting of the trading engine. On a runtime strategy use the runtime key.
