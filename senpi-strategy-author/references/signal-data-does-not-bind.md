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

**A level that moves per entry is set through the signal's leverage.** Keep `max_loss_pct` fixed: it is the
stop in ROE, one unit of risk. On each signal emit `leverage = max_loss_pct ÷ stop distance` (both in percent
of price), rounded down to a whole number and capped at the market's maximum
([`fitting-the-exit.md`](fitting-the-exit.md), step 2). The stop then sits at the level, or just beyond it,
on every entry, and a hit stop costs `marginPct × max_loss_pct ÷ 100` percent of the balance whatever the
leverage. If even 1× leaves the stop inside the level, skip the entry or widen `max_loss_pct`. Keep the
level in `data{}` as the audit trail.
