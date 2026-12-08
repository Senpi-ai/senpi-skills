# Discover's list: `simulation_public_list`

One read-only tool answers "top / worst simulations on Discover" and "sims like the top ones". It lists public simulations only, never copy-trading strategies.

- **Order.** Rows come best first. `direction` flips it: for "worst" send the opposite of the default. The default is `desc` for every sort except `max_drawdown`, where best (smallest drawdown) is `asc`, so its worst is `desc`. Never send `asc` for "worst" without checking the sort.
- **Pages.** `limit` is at most 25 (default 10). A reply with `next_cursor` has more rows: send it back as `cursor`. "Top 50" is two calls; read every page the question needs.
- **Rows.** Each row has `id`, `forkable`, `fork_blocked_reason` (when not forkable) and `too_few_trades`. Name a `too_few_trades` row as too early to judge. For a blocked row, quote `fork_blocked_reason`.
- **By strategy.** `group_by` `strategy` returns `strategies` rows instead: `strategy_name`, `median_return_pct` and so on. A strategy row has no `id`, `forkable` or `too_few_trades` of its own: they sit inside its `median_simulation`. Say that a fork copies that one median simulation, not the strategy. The sorts `simulations` and `profitable` work only with `group_by` `strategy`.
- **Filters.** `asset` is case-sensitive: `BTC`, `kPEPE`.
- **Forks.** "Sims like the top ones": fork each forkable row by the fork rule in SKILL.md (`senpi deploy --fork-of <id> --dry-run`), all quotes in one message, one yes. A row that is not forkable: quote its `fork_blocked_reason`.
