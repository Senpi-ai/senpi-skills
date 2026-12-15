# Adding to and reducing a held position

<!-- shared:position-scaling -->
A scan signal with `intent: "add"` adds margin to the held position on that asset; one with
`intent: "reduce"` and `reducePct` closes that percent of it. Both are off until `risk.position_scaling` in
`runtime.yaml` turns them on, and both run only on an `OPEN_POSITION` action in `decision_mode: rule`. The
signal keys: [scan-contract.md](scan-contract.md) → *The signal dict*.

## `risk.position_scaling`

| Key | Values |
|---|---|
| `allow_add`, `allow_reduce` | true / false (default false) |
| `max_adds_per_position` | integer 1–6; a new position starts at 0 |
| `max_asset_margin_pct` | > 0, ≤ 35. Checked on each add, never on an open: the position's entry margin plus the add's, as a percent of account value at the time of the add. An open at `marginPct: 20` plus an equal add is about 40%, refused at any cap. |
| `min_liquidation_distance_pct` | ≥ 8, < 100; the estimated liquidation price after the add, percent from mark |
| `min_seconds_between_adds` | integer 60–604800; the first add has no wait after the open |

- With `allow_add: true` all four limits are required. The block is read only under `risk:` (elsewhere it
  is ignored), and an unknown key in it is refused.
- With either switch on, validation also needs `exit.dsl_preset` and every `OPEN_POSITION` action in
  `decision_mode: rule`. List the scanner under that action's `scanners:` (no list hears every scanner).
- An add passes the same risk limits as an open and counts toward `guard_rails.max_entries_per_day`. A
  reduce passes no risk limit and is not an entry.

## The signals

- Leave `intent`, `reducePct` and `addMarginMultiple` out of an open signal, and set `intent` only on adds
  and reduces: in rule mode `CLOSE_POSITION` ignores any signal with an `intent`. Build an add or a reduce
  as a new dict, never as a copy of the open signal.
- A signal with `intent: None` is the same as one with no `intent`. On a held asset `OPEN_POSITION` skips it,
  but a rule `CLOSE_POSITION` that hears the scanner closes the whole position on it. For a held coin you
  are not changing, send no signal, and keep the scanner that adds or reduces out of `CLOSE_POSITION`'s
  `scanners:`.
- An add or a reduce on an asset not held is skipped.
- `direction` must be the held side. `strategy_get_clearinghouse_state {"strategy_wallet": ctx.wallet}`
  replies `{"success": …, "data": {"main": …, "xyz": …}}`, each book with
  `assetPositions[].position.{coin, szi, returnOnEquity}`; the side is the sign of `szi`, and
  `returnOnEquity` is a fraction (`0.08` is +8%). Pick the book from the asset first (`xyz` for an `xyz:`
  asset, else `main`), then match the coin in that book only, bare and upper case
  (`coin.split(":", 1)[-1].upper()`).
- `reducePct` is in (0, 100) and required on a reduce. `addMarginMultiple` is in (0, 64], only on an add, and
  never with `marginPct`. A broken rule refuses the whole signal. A `leverage` on an add or a reduce, and a
  `marginPct` on a reduce, is dropped with a warning.
- **Sizes:** an add is `addMarginMultiple` × the entry margin before the first add, else `marginPct`, else
  the recipe's margin. A reduce never closes the whole position: a full exit stays the DSL or a
  `CLOSE_POSITION` signal.
- **Minimums:** each change at least 5% of the position's margin; an add, the part a reduce closes and the
  part it leaves each at least $10 notional (a 30% reduce needs about $34).
- An add is refused once a profit lock has engaged. The runtime counts and spaces adds, so an add signal
  past the count is harmless every tick.
- **Reduces have no count or spacing:** a rule that still holds fires every tick. Track each reduce in
  `ctx.state` by book and coin (append-only: `last()`, change, `append()`; `state_history_max_count` above
  0). The state is saved before delivery, so record a reduce as sent, with the size it was sent from. It is
  done when a later read shows the position smaller. Resend only if a good read after the signal expired
  still shows that size; a failed read changes nothing. When the coin reads not held, append a record
  without it.

## The stop after an add or a reduce

The exit is changed in place: the profit lock and its stop, the best price and the time-cut clocks are kept;
the best ROE is recomputed from the new average entry.

- A reduce never loosens the stop the runtime closes at. Before the first lock the venue stop order can still
  move looser, as it sits on the max-loss level recomputed from the new average entry.
- An add before the first lock moves the stop to `max_loss_pct` from the new average entry: down for a long
  that averages down. If that stop is already at or past the price, the exit restarts as for a new open.

## Checking adds and reduces

Validation never runs them: a new package validates against an empty book. Check them in a running
simulation. Read the outcomes with `senpi events -r <id> --name signal.outcome`; `scan()` cannot read them. Success is `added` / `reduced`. Refusals to design around: `add_not_enabled`
(switch off, or block not under `risk:`), `intent_not_routed` (no `OPEN_POSITION` action hears the scanner),
`add_profit_locked`, `add_asset_margin_cap`, `add_liquidation_too_close`, `below_min_notional`,
`reduce_leaves_dust`. Held positions that never add or reduce where the rule should fire mean a design bug.
<!-- /shared:position-scaling -->
