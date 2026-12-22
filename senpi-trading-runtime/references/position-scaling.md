# Adding to and reducing a held position

A scan signal with `intent: "add"` adds margin to the held position. A scan signal with `intent: "reduce"` and
`reducePct` closes that percent of it. Both are off until `risk.position_scaling` turns them on, and both run on
an `OPEN_POSITION` action in `decision_mode: rule`. The signal keys: [scan-contract.md](scan-contract.md) →
*The signal dict*.

## `risk.position_scaling` in runtime.yaml

```yaml
risk:
  position_scaling:
    allow_add: true
    allow_reduce: true
    max_adds_per_position: 2          # integer 1–6
    max_asset_margin_pct: 30          # >0, ≤35
    min_liquidation_distance_pct: 10  # ≥8, <100
    min_seconds_between_adds: 300     # integer 60–604800
```

| Field | Constraints |
|---|---|
| `allow_add` | bool (default false) |
| `allow_reduce` | bool (default false) |
| `max_adds_per_position` | integer 1–6. Adds per position; a new position on the asset starts at 0 |
| `max_asset_margin_pct` | > 0, ≤ 35. The position's entry margin (size × entry price ÷ leverage) plus the add's margin, as % of account value |
| `min_liquidation_distance_pct` | ≥ 8, < 100. The estimated liquidation price after the add, % away from mark; not checked when no liquidation price can be estimated |
| `min_seconds_between_adds` | integer 60–604800. Between adds; the first add has no wait after the open |

- With `allow_add: true` all four limits are required; they have no defaults. A limit that is set is always
  checked against its bounds.
- The block is read only under `risk:`. At the top level or under `risk.guard_rails` it loads and is ignored,
  so no add or reduce runs. Inside it an unknown (misspelled) key is rejected.
- With either switch `true`, validation refuses the file unless `exit.dsl_preset` is set, there is an
  `OPEN_POSITION` action, and **every** `OPEN_POSITION` action uses `decision_mode: rule`.
- Adds and reduces run on `OPEN_POSITION`, never on `CLOSE_POSITION`. List the scanner that emits them under an
  `OPEN_POSITION` action's `scanners:` (an action with no `scanners` list hears every scanner). From a scanner
  no `OPEN_POSITION` action hears, a signal with an `intent` is not run and is reported `intent_not_routed`.
- An add passes the same risk gates as an open and counts as one entry toward
  `guard_rails.max_entries_per_day`. A reduce passes no risk gate and is not an entry.

## The signals

- `intent` is `open` (the default when absent), `add` or `reduce`. It is unrelated to `marginPct` sizing.
- **A signal with no `intent` on an asset already held is skipped** (`position_already_exists`). To add, emit
  `intent: "add"`. An add or a reduce on an asset not held is skipped (`add_no_position` / `no_open_position`).
- `direction` is still required and must be the held side (`add_direction_mismatch` /
  `reduce_direction_mismatch`). Read what is held from `strategy_get_clearinghouse_state`
  `{"strategy_wallet": ctx.wallet}`: it replies `{"success": …, "data": {"main": …, "xyz": …}}`, each book with
  `assetPositions[].position.{coin, szi}`; the side is the sign of `szi`. Compare names bare and upper-case
  (`coin.split(":", 1)[-1].upper()`), as the templates do, and emit `asset` as for an open on that book.
- For ROE, read `float(position["returnOnEquity"])`: a fraction (`0.08` is +8%) on the DSL's basis, the move
  from entry price × leverage.
- `reducePct`, in (0,100), is required with `intent: "reduce"` and refused with any other intent.
  `addMarginMultiple`, in (0,64], is allowed only with `intent: "add"` and not together with `marginPct`.
  Never set `leverage` on an add or a reduce: the held position's leverage is used. Never set `marginPct` on a
  reduce. A broken rule rejects the whole candidate at the scaffold.
- Set `intent` only on add and reduce signals: in rule mode `CLOSE_POSITION` never closes on a signal with any
  `intent`, `open` included.
- **Add size:** `addMarginMultiple` × the position's entry margin before its first add; else `marginPct`,
  sized as for an open; else the recipe's margin config.
- **The open and every add must fit under `max_asset_margin_pct`**, or the add is refused (`add_asset_margin_cap`).
  `marginPct` is a % of withdrawable. With nothing else held, an open at `marginPct: 20` and one add at
  `addMarginMultiple: 1` come to about 40% of account value, so the add is refused at any cap.
- **Reduce size:** `reducePct` percent of the position. A reduce never closes it fully: a full exit stays the
  DSL or a `CLOSE_POSITION` signal.
- An add or a reduce under 5% of the position's current margin is refused (`add_below_min_change` /
  `reduce_below_min_change`; at 0.2% or less `add_too_small` / `reduce_too_small`). An add, the part a reduce
  closes and the part it leaves must each be at least $10 notional (`below_min_notional`, `reduce_leaves_dust`):
  size the budget so they clear it (a 30% reduce needs a position of about $34 notional).
- An add is refused once a DSL tier has locked (`add_profit_locked`). An add or a reduce is refused while the
  DSL is exiting the position (`add_exit_pending` / `reduce_exit_pending`).
- The runtime enforces the add count and spacing (`add_max_reached`, `add_too_soon`) and the add caps
  (`add_asset_margin_cap`, `add_liquidation_too_close`). The scanner does not need to count adds: an add past the
  count (`add_max_reached`) is skipped before the risk gates and sends nothing, so it is harmless every tick.
- **Reduces have no count or spacing.** A reduce rule that still holds fires again every tick until the
  floors above stop it. Record each reduce in `ctx.state` by asset (not by entry price, which moves after an
  add), clear it on a tick that reads the asset as not held, and reduce once per condition.

## The DSL after an add or a reduce

The position's DSL state is resized in place: phase, tier, high water and time-cut clocks are kept. After an add
with no tier engaged, the phase-1 floor is recomputed from the new average entry; a reduce keeps the floor and
tier. The state is rebuilt from scratch only when the kept floor is at or past the price.

## Outcomes

`scan()` cannot read them. Operators read them with `senpi events -r <id> --name signal.outcome`: `added` /
`reduced` on success; `add_not_enabled` / `reduce_not_enabled` (switch off or block misplaced, on a rule-mode
`OPEN_POSITION` action); `intent_not_supported` (an `OPEN_POSITION` action not in rule mode); `intent_not_routed`
(no `OPEN_POSITION` action hears the scanner); `add_dsl_state_missing` / `add_position_unreadable` (can follow
right after an open); the refusals above.
