# A stop in the signal does not bind

A scanner cannot set a position's stop. The emitted signal's `data{}` is an **audit trail**: a
`stop_price`, `stop`, or `take_profit` computed in `scan()` is recorded there and nothing acts on it. When
the position opens, the DSL installs its own Phase-1 floor from that instance's `exit.dsl_preset` —
`entry × (1 - max_loss_pct/100/leverage)` ([dsl-configuration.md](dsl-configuration.md)) — and that is the only
stop the position has.

This is quiet in the worst way: the signal, the scanner's `latest.json` and the author's own reasoning all
carry the tighter structural level, while the live position sits behind the preset's wider one. A scanner
computing a retest low at 1.1% under entry on a 3× sleeve is authoring a 3.4% ROE stop; a `max_loss_pct: 6`
preset gives the position 6% — nearly double the intended risk, with nothing in the logs saying so.

**Express the intended stop as the preset.** Convert the level to ROE at the instance's leverage and set
the preset's `max_loss_pct` to it (shipped presets run 5–18, so none matches as-is), then size from it
([`fitting-the-exit.md`](fitting-the-exit.md), step 3):

```
max_loss_pct = (1 - stop_price / entry_price) × leverage × 100     # LONG
max_loss_pct = (stop_price / entry_price - 1) × leverage × 100     # SHORT
```

The stop distance is per instance (`max_loss_pct`), not per entry, and a per-signal level is never honoured.
For a structural level that moves per signal, size `max_loss_pct` to the widest stop the thesis tolerates and
say so to the user. Then write the exits in R (`trigger_r` / `lock_r`, 1R = `max_loss_pct` ROE) so the ladder
follows that stop when `max_loss_pct` or the leverage changes
([`tiers-in-r.md`](tiers-in-r.md)). Keep the level in `data{}` afterwards
if you want it in the audit trail; never as the mechanism.

## A take profit binds only at the top level

A `take_profit` inside `data{}` does nothing. A top-level `takeProfitPricePct` on the signal (beside
`marginPct`, camelCase like it) is the take profit for the position that signal opens and overrides the
instance's `exit.take_profit_price_pct`. It is a PRICE % from the entry fill, not ROE, > 0 and < 100. It is
used only on the open: an add or reduce signal does not change it. A stop has no such key. Full rules:
`senpi-trading-runtime/references/runtime-yaml.md` → Take profit.
