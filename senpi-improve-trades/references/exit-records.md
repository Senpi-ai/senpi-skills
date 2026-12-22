# Exit records — why and how a position closed, what is locked now

Guardrail 6b in `SKILL.md` is the rule: **read the record, never infer a mechanism**, label the source, and
treat `CLOSED_OFF_LADDER` as UNKNOWN. This file is the field-level detail for those reads. Read it before
explaining why or how a position closed, what is locked in now, or a `senpi explain` lifecycle.

A live review once
answered *"Exit mechanism: undetermined"* because one command timed out, while the record sat one call away.

## A CLOSED position — `senpi dsl closes --runtime <id> --json`

"Archived closes with reason and ROE". Each row is the answer *and* the details:

| field | what it tells the user |
| --- | --- |
| `closeReason` | **why it closed** (vocabulary below) |
| `phase` + `currentTierIndex` | **which rung was governing** at the close |
| `exitPrice` | **the matched fill** — the runtime's match for the exit (VWAP of the closing fills). Quote it as the matched fill, provisional until confirmed |
| `exitROE` | the ROE at that fill, from the archived entry and leverage (can differ from the venue's after a resize). `null` with a price present: give the price and say the ROE is unavailable |
| `realizedPnl` / `fees` | the venue's realized P&L for the trade, **gross, before fees**, and its open + close fees, in $. Say "before fees" and give the fees beside it |
| `lastPrice` / `currentROE` | the **last mark DSL recorded before the close** — NOT the exit. A stop fills at market, so the fill can be far past this mark. Before DSL's first poll it can still be the entry |

…plus `entryPrice` / `elapsedMinutes` / `closedAt`.

**Quote the fill, never the mark.** Example: a short whose last mark read -10% ROE and whose stop filled at
-16% ROE. Quoting the mark understates the loss by 6 ROE points.

**Where the fill comes from.** The runtime matches the archive to the venue's closed trades: an
`exchange_sl_hit` by the stop's order id when the venue history has it, otherwise by time (same coin and side,
nearest close), and every other close by time. The JSON does not say which, so call it **the matched fill**,
not a confirmed one. To confirm it, read `execution_get_closed_position_details` with `closedOrderId` **as a
string**: the stop's `slOrderId` for an `exchange_sl_hit`; for any other close, the closing order's id from
its close event (`slOrderId` is not its id). Skip the call if the selected id is unavailable. Add `simulation: true`
for a simulated strategy. Use the lookup's figures only when it returns that close; otherwise they stay
provisional. The lookup returns no ROE: if its price differs from `exitPrice`, recompute the ROE on the
archive basis — long `(price − entryPrice) / entryPrice × leverage`, short `(entryPrice − price) / entryPrice
× leverage` (say so) — or call it unavailable when `entryPrice` or `leverage` is not a positive number. Never
keep the archived `exitROE`.

**`exitPrice` is `null` or missing** (an older runtime has no field): the archive has no matched fill.
- A `dsl_deleted`, `position_increased`, `position_decreased` or `close_position_failed` row is a **DSL
  state change**, not necessarily a close: the position can still be open, so never call it an exit.
- Otherwise no single trade matched, the trade is older than the wallet's latest 100, or the history was
  unavailable (the read failed or ran past its time limit).

In every case, say the exit is unknown and give the mark only as "last mark before the close" — for a
state-change row, "the last mark DSL recorded".

`currentTierIndex` is 0-based: say **Tier N = index + 1** (index 1 is Tier 2), and -1 means the ladder never
armed (the hard stop governed), never "Tier 0".

### `closeReason` vocabulary

Translate `closeReason`, never paste the enum:
- **`exchange_sl_hit`** — the resting exchange stop fired. It fills at **market**, so expect a burst of taker
  fills at one timestamp and some overshoot past the floor. The most common DSL exit by far.
- **`dsl_breach`** — the DSL's own floor broke and the runtime closed it via `closePosition`, honouring
  `exit.order_type`.
- **`take_profit`** — the price was already past the strategy's take profit, so the runtime closed the
  position at market itself. A target reached, not a stop. When the take-profit order fills on the exchange
  instead, the app shows take profit, but the runtime's records read `manual_close`, or `closed_externally`
  (`senpi-trading-runtime/references/take-profit.md`). No field marks that fill: a `manual_close` or
  `closed_externally` at about the strategy's `take_profit_roe_pct` is likely the take profit, so do not call
  it premature or blame a tier.
- **`hard_timeout`** — the clock, regardless of PnL. OFF on penguin / pelican.
- **`weak_peak_cut`** — never reached `min_value` ROE inside the window. A **death** cut, not a profit cut.
- **`dead_weight_cut`** — stagnation cut.

**The three above are TIMERS, not reactions to price, and none is phase-scoped.** State the configured
interval and the actual hold (the worked line is in `SKILL.md` 6b).
Saying it "detected the position rolling over" or "cut early before the hard stop" invents a mechanism —
a real review did exactly that on a position whose hold time (5.03h vs a 300m timer) was the giveaway.
`weak_peak_cut`'s timer also RESETS whenever ROE clears `min_value`, so it bounds DEAD positions, not
slow ones.

## A LIVE position — `senpi dsl inspect <asset> --json`

Returns the full `DslState`, which already holds every number users ask for. Quote these rather than
computing anything:
- `floorPrice` / `tierFloorPrice` — where the stop actually is
- **`lockedProfitPct`** — what is locked in *right now* (the answer to "at what point does it lock profits")
- `highWaterRoe` / `peakROE` — the best it has seen
- `currentTierIndex` + `phase` — which rung is governing (0-based: Tier = index + 1; -1 = not armed yet)
- `distanceToNextTierPct` — how far to the next rung
- `slOrderId` / `lastSyncedFloorPrice` — the resting exchange order the floor is synced to

`DslState.leverage` is the leverage the position actually opened at (hard rule 0b).

## When the record can't be read

**If the gateway is down**, `senpi dsl closes` exits non-zero and prints *"start it with: openclaw gateway
run"*. **Say that.** An unreadable record is an unreadable record — do not fall back to guessing a mechanism
from fill shapes and present it as fact.

## `senpi explain <ASSET> --runtime <id> --json` — the lifecycle

It returns `{ok, asset, entries[]}` — the asset's events oldest-first (`position.opened` → `dsl.created` →
`dsl.tier_advanced` → `dsl.closed`/`position.closed`), threaded by `senpi.position.id`. You need the
**runtime id**, which is the key the event log is addressed by. Get it from the runtime registry
(`installed_runtimes.json`, the same source the engine reads for mandates — each entry's `id`) or from
`senpi runtime list`. A closed strategy has no ring → `explain` returns nothing; that's expected.

The event shapes behind it: `references/event-log.md`.
