# Take profit (`exit.take_profit_roe_pct`, signal `takeProfitRoePct`)

Requires `@senpi-ai/runtime` `<MIN_RUNTIME_VERSION>` or later. On an older runtime the scaffold drops a
signal's `takeProfitRoePct` with only a stderr warning and no take profit is placed, `POST /signals` refuses
it with 400, and the yaml key fails at load with `exit.dsl_preset` (`UNKNOWN_DSL_CONFIG_KEY`) and at strategy
start without one.

- **Where:** `exit.take_profit_roe_pct: <number>`, under `exit:` beside `dsl_preset`, never inside it, is the
  strategy default. It works without a `dsl_preset`. A signal's top-level `takeProfitRoePct` overrides it
  ([scan-contract.md](scan-contract.md)).
- **Signal value scope:** a signal's value covers only the position it opens, in that direction. A later
  position on the same coin, or a flip to the other direction, gets the yaml value or its own signal's value.
- **Unit:** ROE %, the same unit as `trigger_pct`. A number from 0.1 to 1000, inclusive; any other yaml value
  is refused. A signal with any other value is refused whole: nothing opens, the yaml value is not used
  instead, and `signal.outcome` carries reason code `invalid_take_profit`.
- **What it does:** closes the whole position. The runtime places it after the open fills, checks every ~30 s,
  and places it again when it is missing, short of the size or off its price. The yaml value covers every
  position of the strategy: positions already open, adopted ones, and resting entries once they fill. If the
  price is already past the target, the runtime closes the position at market.
- **Short limit:** a short whose target price would be at or below 0 (take profit at or above 100 × leverage,
  for example 300 or more at 3x) gets no take profit.
- **Not placed:** a short past that limit, or an edit that fails with an answer, logs a WARN and emits
  `take_profit.not_placed`, at most once per coin every 10 minutes. Its
  `senpi.take_profit.not_placed_reason` is `short_target_at_or_below_zero` or `edit_failed`. The next check
  tries again.
- **Pace:** each check places, closes or cancels at most 3 times; the rest wait for the next check, ~30 s
  later. A coin with a placement sent less than 60 s ago is skipped.
- **Read cost:** with the yaml key set, or a signal value saved, each check reads the positions every ~30 s,
  also while the strategy holds none. It reuses a positions read the runtime made less than 30 s before. It
  reads open orders once for each dex that holds a position due a check. With neither set, and no removal
  pending, it reads nothing.
- **Adding the key to a running strategy:** a position already past its target closes at market within
  about 30 s, and a take profit set by hand or by `strategy_update` on that coin is replaced. Tell the user
  before adding it.
- **Removing the key from a running strategy:** the next checks cancel, once, every take-profit order on the
  main dex and on each dex with a position, including ones set by hand or by `strategy_update`. An order on a
  coin whose signal value still applies is kept. Tell the user before removing it.
- **Tiers:** a take profit at or below the first tier's `trigger_pct` closes before the ratchet starts, so no
  tier engages; tell the user (`senpi validate` warns).
- **Simulation strategies:** the take profit works the same.
- **Close reason:** `take_profit`, defined in [runtime-concepts.md](runtime-concepts.md#dsl-close-reasons),
  marks only the runtime's own market close. When the take-profit order fills on the exchange, the record
  reads `manual_close`, or `closed_externally` when reconciliation finds the position gone.
- **Not `takeProfitPercentage`.** Both are ROE, but `strategy_update` `takeProfitPercentage` is a separate
  setting of the trading engine. On a runtime strategy use the runtime key.
