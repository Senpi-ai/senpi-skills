# Take profit (`exit.take_profit_roe_pct`, signal `takeProfitRoePct`)

Requires `@senpi-ai/runtime` `<MIN_RUNTIME_VERSION>` or later. On an older runtime the scaffold drops a
signal's `takeProfitRoePct` with only a stderr warning and no take profit is placed, `POST /signals` refuses
it with 400, and the yaml key fails at load with `exit.dsl_preset` (`UNKNOWN_DSL_CONFIG_KEY`) and at strategy
start without one.

- **Where:** `exit.take_profit_roe_pct: <number>`, under `exit:` beside `dsl_preset`, never inside it, is the
  strategy default. A signal's top-level `takeProfitRoePct` overrides it for the position that signal opens
  only ([scan-contract.md](scan-contract.md)).
- **Unit:** ROE %, the same unit as `trigger_pct`. A number from 0.1 to 1000, inclusive; any other value is
  refused.
- **What it does:** closes the whole position. The runtime places it after the open fills, checks every ~30 s,
  and places it again when it is missing, short of the size or off its price. The yaml value covers every
  position of the strategy: positions already open, adopted ones, and resting entries once they fill. If the
  price is already past the target, the runtime closes the position at market.
- **Adding the key to a running strategy:** a position already past its target closes at market within
  about 30 s, and a take profit set by hand or by `strategy_update` on that coin is replaced. Tell the user
  before adding it.
- **Tiers:** a take profit at or below the first tier's `trigger_pct` closes before the ratchet starts, so no
  tier engages; tell the user (`senpi validate` warns).
- **Close reason:** `take_profit`, defined in [runtime-concepts.md](runtime-concepts.md#dsl-close-reasons).
- **Not `takeProfitPercentage`.** Both are ROE, but `strategy_update` `takeProfitPercentage` is a separate
  setting of the trading engine. On a runtime strategy use the runtime key.
