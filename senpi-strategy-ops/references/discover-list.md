# Discover's list: `simulation_public_list`

One read-only tool answers "top / worst simulations on Discover", "how many traded" and "sims like the top ones". It lists Discover's simulations, never copy-trading strategies.

- **Order.** Rows come best first. `direction` flips it: for "worst" send the opposite of the default. The default is `desc` for every sort except `max_drawdown`, where best (smallest drawdown) is `asc`, so its worst is `desc`. Never send `asc` for "worst" without checking the sort.
- **Pages.** `limit` is at most 25 (default 10). A reply with `next_cursor` has more rows: call again with the same arguments plus `cursor`. A cursor alone drops the sort and filters and is refused (`CURSOR_MISMATCH`). Page until you hold the count asked for: "top 50" is two full pages at `limit` 25.
- **Rows.** A public row has `id`, `forkable`, `fork_blocked_reason` (when not forkable) and `too_few_trades`. Name a `too_few_trades` row as too early to judge. For a blocked row, quote `fork_blocked_reason`. An `is_you: true` row is the user's own: say so, never offer it as a fork.
- **Private rows.** With no asset, strategy, leverage or search filter, the page can hold a `private: true` row. Keep its rank and show its owner and results as private, results only. It has no `id`: never read, quote or fork it.
- **Totals.** `summary` covers every match, not the page. The total is `total_count` (strategy rows under `group_by` `strategy`). `summary.simulation_count` is public simulations only. `summary.traded`, when present, is the sample the median and `positive_pct` cover. Never add `traded` and `never_traded` for a total: private simulations count in both, and one whose return is pending is in neither. `traded` 0 with matches means no returns yet.
- **By strategy.** `group_by` `strategy` returns `strategies` rows instead: `strategy_name`, `median_return_pct` and so on. A strategy row has no `id`, `forkable` or `too_few_trades` of its own: they sit inside its `median_simulation`. Say that a fork copies that one median simulation, not the strategy. The sorts `simulations` and `profitable` work only with `group_by` `strategy`.
- **Filters.** A coin in the question ("top BTC sims") is `asset`, a catalog strategy is `strategy`: send them, never pick rows out of an unfiltered page yourself. `asset` is case-sensitive: `BTC`, `kPEPE`.

## Forks: "sims like the top ones"

1. **One fork per deployment.** `simulation_public_get` each forkable row you picked. Its `legs` lists every simulation of that deployment, and a fork starts all of them. Two picked rows whose ids share one `legs` list are one fork: keep one.
2. **Quote.** `senpi deploy --fork-of <id> --dry-run` for each (the fork rule in SKILL.md), all quotes in one message. Name every leg each quote lists, and give the credits an hour of all of them together. Say each fork starts on its own, so one can start and use credits while another is refused.
3. **One yes, then start.** The same with `--user-said-yes` per fork. Then `senpi deploy fork-status <requestId> --json` for each, and report every leg in `rows`: which started and use credits, which stopped and why. Costs come from the confirmed quote. A refused fork needs a new quote and a new yes; never retry it unasked.
4. **Lost reply.** A start whose reply never came has no request id to follow. Read `strategy_list {simulation: true}` for the fork before starting it again.
