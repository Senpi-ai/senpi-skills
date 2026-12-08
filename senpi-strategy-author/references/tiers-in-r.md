# Writing tiers in R

R is the strategy's max loss: 1R = `max_loss_pct` ROE (the phase-1 max-loss floor is the only initial stop). Set it in `phase1.max_loss_pct`; the runtime reads that before `max_loss_pct` on the preset root. A ladder written in R keeps its meaning when `max_loss_pct` or the leverage changes. A ladder in fixed `trigger_pct` does not.

| Key | Type | Description |
|-----|------|-------------|
| `trigger_r` | number | R multiple that activates the tier. Must be > 0. |
| `lock_r` | number | R the floor sits at when the tier fires. 0 to `trigger_r`. |

```yaml
exit:
  dsl_preset:
    phase1: { enabled: false, max_loss_pct: 10 }
    phase2:
      enabled: true
      tiers:
        - { trigger_r: 2, lock_r: 1 }
        - { trigger_r: 4, lock_r: 3 }
```

The runtime converts at load: `trigger_pct = trigger_r × max_loss_pct`, `lock_hw_pct = lock_r ÷ trigger_r × 100`. Above that is 20 / 50 and 40 / 75. An R tier may use `lock_hw_pct` instead of `lock_r`.

With `max_loss_pct` 10, `{ trigger_r: 2, lock_r: 1 }` fires at +20% ROE with the floor at exactly +10%. It then trails the best ROE like every tier and never goes below 1R: at +29% ROE it sits at +14.5%.

`lock_r: 0` is breakeven: it exits flat and still pays fees. Build it only when the trader asks.

R stays fixed per instance: it comes from `max_loss_pct`, never from a per-signal level.

## Refused at validate

- `trigger_pct` and `trigger_r` tiers in one ladder.
- Both trigger keys on one tier.
- `lock_r` above `trigger_r`.
- `lock_r` on a `trigger_pct` tier.
- An R tier with no lock, or with both `lock_r` and `lock_hw_pct`; a `lock_hw_pct` outside 0-100.
- A ladder that is not ascending by `trigger_r`.
- A `dsl_preset` with no `phase1` block (`phase1: { enabled: false, max_loss_pct: N }` keeps phase 1 off).
- `max_loss_pct`, `phase1`, `phase2` or `tiers` directly under `exit`: they belong under `exit.dsl_preset`.
- R tiers with no explicit `max_loss_pct` on the preset or `phase1`: `trigger_r/lock_r need an initial stop: set max_loss_pct (1R = max_loss_pct ROE)`.

`validate_strategy.py` prints each R ladder as the ROE % tiers the runtime will load.
