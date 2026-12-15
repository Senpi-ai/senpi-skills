# Adding to and reducing a held position

<!-- shared:position-scaling -->
A scan signal with `intent: "add"` adds margin to the held position on that asset; one with
`intent: "reduce"` and `reducePct` closes that percent of it. Both are off until `risk.position_scaling` in
`runtime.yaml` turns them on, and both run only on an `OPEN_POSITION` action in `decision_mode: rule`. The
signal keys: [scan-contract.md](scan-contract.md) → *The signal dict*.

## `risk.position_scaling`

```yaml
risk:
  position_scaling:
    allow_add: true
    allow_reduce: true
    max_adds_per_position: 2
    max_asset_margin_pct: 30
    min_liquidation_distance_pct: 10
    min_seconds_between_adds: 300
```

| Field | Values |
|---|---|
| `allow_add`, `allow_reduce` | true / false (default false) |
| `max_adds_per_position` | integer 1–6; a new position on the asset starts at 0 |
| `max_asset_margin_pct` | > 0, ≤ 35. Checked on each add, never on an open: the position's entry margin (size × entry price ÷ leverage) plus the add's margin, as a percent of account value at the time of the add. An open at `marginPct: 20` plus an add of the same size is about 40%, refused at any cap. |
| `min_liquidation_distance_pct` | ≥ 8, < 100; the estimated liquidation price after the add, percent from mark (skipped when none can be estimated) |
| `min_seconds_between_adds` | integer 60–604800; the first add has no wait after the open |

- With `allow_add: true` all four limits are required; they have no defaults.
- The block is read only under `risk:`; at the top level or under `risk.guard_rails` it is ignored. An
  unknown key inside it is refused.
- With either switch on, validation also needs `exit.dsl_preset` and at least one `OPEN_POSITION` action,
  every one in `decision_mode: rule`. List the scanner under that action's `scanners:` (no list hears every
  scanner).
- An add passes the same risk limits as an open and counts toward `guard_rails.max_entries_per_day`. A
  reduce passes no risk limit and is not an entry.

## The signals

- Leave `intent`, `reducePct` and `addMarginMultiple` out of an open signal (`None` counts as not set), and
  set `intent` only on adds and reduces: in rule mode `CLOSE_POSITION` ignores any signal with an `intent`.
  Build an add or a reduce as a new dict, never as a copy of the open signal.
- A signal with no `intent` on a held asset is skipped; an add or a reduce on an asset not held is skipped.
- `direction` must be the held side. Read the book with `strategy_get_clearinghouse_state
  {"strategy_wallet": ctx.wallet}`: `{"success": …, "data": {"main": …, "xyz": …}}`, each book with
  `assetPositions[].position.{coin, szi, returnOnEquity}`; the side is the sign of `szi`. Pick the book from
  the asset first (`xyz` for an `xyz:` asset, else `main`), then match the coin in that book only, bare and
  upper case (`coin.split(":", 1)[-1].upper()`). `returnOnEquity` is a fraction (`0.08` is +8%).
- `reducePct` is in (0, 100) and required on a reduce. `addMarginMultiple` is in (0, 64], only on an add, and
  never with `marginPct`. A broken rule refuses the whole signal. A `leverage` on an add or a reduce, and a
  `marginPct` on a reduce, is dropped with a warning: the held position's leverage is used.
- **Add size:** `addMarginMultiple` × the entry margin before the first add; else `marginPct`; else the
  recipe's margin. **Reduce size:** `reducePct` of the position, never all of it: a full exit stays
  the DSL or a `CLOSE_POSITION` signal.
- **Minimums:** each change at least 5% of the position's margin; an add, the part a reduce closes and the
  part it leaves each at least $10 notional (a 30% reduce needs about $34).
- An add is refused once a profit lock has engaged; an add or a reduce while the DSL is closing the
  position. The runtime counts and spaces adds, so an add signal past the count is harmless every tick.
- **Reduces have no count or spacing:** a rule that still holds fires every tick. Track each reduce in
  `ctx.state` (append-only: read `last()`, change, `append()`; `state_history_max_count` above 0), keyed by
  book and coin. Record it as sent, with the size it was sent from: the state is saved before delivery, so
  that proves nothing. It is done when a later read shows that position smaller. Resend only if a good read
  after the signal expired (`valid_for_seconds`, else `default_signal_validity_seconds`) still shows the
  same size; a failed read changes nothing. When the coin reads not held, append a record without it.

## The stop after an add or a reduce

The exit is changed in place: the profit lock and its stop, the best price and the time-cut clocks are kept.
The best ROE is recomputed from the new average entry.

- A reduce never loosens the stop the runtime closes at. Before the first lock the max-loss level is
  recomputed from the new average entry and the venue stop order sits on it, so the venue order can move
  looser while the closing stop holds. A price already at or past the stop is closed by the normal stop-out.
- An add before the first lock moves the stop to `max_loss_pct` from the new average entry: down for a long
  that averages down, up for a short that averages up. If that stop is already at or past the price, the
  exit restarts as for a new open; the add count is kept.

## Checking adds and reduces

Validation never runs them: a new package validates against an empty book. Check them in a running
simulation. Read the outcomes with `senpi events -r <id> --name signal.outcome`; `scan()` cannot read them. Success is `added` / `reduced`. Refusals to design around: `add_not_enabled` /
`reduce_not_enabled` (switch off, or block not under `risk:`), `intent_not_routed` (no `OPEN_POSITION` action
hears the scanner), `add_profit_locked`, `add_asset_margin_cap`, `add_liquidation_too_close`,
`below_min_notional`, `reduce_leaves_dust`. Positions held and no add or reduce where the rule should fire is
a design bug.
<!-- /shared:position-scaling -->
