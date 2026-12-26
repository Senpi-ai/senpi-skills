# hyperodds-outcomes: fields and where they come from

The script reads two public queries from `https://api.usehyperodds.com` over tRPC GET:

- `markets.list` with `{"q": "<UNDERLYING>"}`: every listed market whose title, deployer or
  underlying matches. The script keeps rows whose `subcategory` equals the underlying exactly
  (a search for `CL` also matches "Champions League"), whose `status` is `open`, whose `role` is
  not `fallback` (the "Other" outcome of a question, which has no book), and whose `kind` is a
  price market: `price_binary`, `price_touch` or `price_bucket`. Markets settling within 10 minutes
  are left out as decided (they leave the API seconds after settling) and counted in
  `skipped_settling_soon`.
- `markets.get` with `{"outcome": <id>}`, batched ten to a request: one market's settlement rules,
  fair-line sources, book and question. At most 20 a run. `markets` reads the rows it shows.
  `implied` reads, in order: markets whose title gave no level, the two nearest the level at each
  settlement time (a range bucket with its whole question), the touch markets it returns, then the
  rest of each time, nearest first.

The open-source Python client (https://github.com/usehyperodds/hyperodds-python) and the MCP server
(`https://api.usehyperodds.com/mcp`, documented at https://usehyperodds.com/docs/mcp) read the same data.

## What the script accepts from the API

Every field it reads is checked for type where it is read. A listing row with a field of another
type (a time that is not whole epoch milliseconds, a probability outside 0 to 1, a title that is not
text) is left out, with one warning naming the count. A listing that is not a list of objects, a
listing whose rows all fail, or a `market` answer in another shape exits `3`, as does an API that
refuses a request (`BAD_REQUEST`): inputs are checked before they are sent.

Text from the API (titles, rule texts, notes, void rules, source labels, deployer names) arrives on
one line, control and format characters removed, cut to 300 characters with a closing `…`. Lists
are capped: 8 fair flags, 6 fair sources, 3 book levels a side, 12 buckets a question.

## Market types

| `type` | API `kind` | Question | Probability is |
|---|---|---|---|
| `above_at` | `price_binary` | Is the price above `level` at `settles_utc`? Equal is No, except on Hyperliquid's recurring markets (`settled_by: protocol`, `rules.threshold.inclusive: true`), where equal is Yes. | P(price > level at that time) |
| `touch_by` | `price_touch` | Does the price trade at or through `level` before `settles_utc`, from either side? | P(touch before the deadline) |
| `range_at` | `price_bucket` | Is the price inside `range` [lo, hi) at `settles_utc`? `null` is open-ended. | P(price in the bucket) |

`settles_utc` is the API's `timing.settles` (a price time) or `timing.by` (a deadline).

## Prices and the fair line

- `bid`, `ask`: best prices for the `Yes` side, 0 to 1 (`summary.bid`, `summary.ask`).
- `mid`: `summary.mid`, reported only when `ask - bid <= 0.10` (`book_tradable`), the spread
  Hyperodds ranks its own edges on. A book quoting 0.01 / 0.99 has a mid of 0.50 that reflects no
  view.
- `book_age_s`: seconds from the book's exchange time (`summary.bookTs`) to the read.
- `fair`: Hyperodds' fair line, `summary.fair.p`; `null` when Hyperodds has no line for the market.
  `fair_method`:
  - `options`: Deribit's options surface for the underlying at that time.
  - `realized-vol`: realized volatility of the Hyperliquid perp (`fair_single_source: true`).
  - `blend`: both of the above.
  - `consensus`: matched Polymarket and Kalshi quotes (not used by price markets).
- `fair_confidence`: 0 to 1, from the API. Hyperodds trusts a line for its own rankings at 0.5 or
  more with `fair_single_source: false`.
- `fair_flags` (`summary.fair.flags`): why the confidence was lowered.
  - `realized-vol-only`: no options surface; the line rests on the settlement perp's realized
    volatility alone.
  - `mostly-realized-vol`: realized volatility carries more than half the weight.
  - `far-from-listed-expiry`: no listed options expiry within 7 days of the settlement time.
  - `strike-outside-surface`: the level lies outside the strikes the options surface quotes.
  - `venue-disagreement`: Deribit and another options venue disagree on the line.
  - `unobserved-level`: the market settles on an outside feed within a day, its level is close to
    the price, and the gap between that feed and the perp has not been measured.
  - `touch-model`: a touch line, modelled from the volatility surface.
  - `single-source`: one quote sets the line.
  - Others (`last-session-vol`, `trading-hours`, `options-closed`, `proxy-vol`, `normalized`) are
    quoted as given.
- `volume_24h`: contracts traded in the last 24 hours, each worth $1 at settlement.

## Settlement

- `rules_read`: true when the market's rules (`markets.get`) were read. A row or answer with
  `rules_read: false` has no `perp` and no `settlement_source`, and its `level` or `range` comes
  from the title.
- `perp`: the Hyperliquid perp in the settlement source (`rules.source` of `hl-trade:`, `hl-mark:`,
  `hl-candle:` or `hl-recurring:` followed by the symbol, such as `hl-trade:xyz:CL`). `null` only
  for a market that settles on an outside feed, such as `chainlink:BTC/USD`.
- `settlement_source`: `rules.sourceText` and the measuring window (`rules.window.seconds`), for
  example "the Hyperliquid BTC perp trade, 90 s window". An outside feed carries its provider's name
  from `rules.source` (`chainlink:`, `pyth:`, `nbbo:`, `lighter-rh-mark:`), as in "Chainlink
  BTC/USD (fixed early target), 60 s window". In an `implied` answer with
  `combined_hl_sources: true` it is a list, one entry per Hyperliquid price the answer joins.
- `settled_by`: `deployer` (the deployer's key posts the result) or `protocol` (Hyperliquid's
  recurring markets settle themselves). `settlement_risk` (`low`, `medium`, `high`) and, in
  `market`, the deployer's HYPE stake (rounded) and the median delay of its past settlements come
  from `summary.settlementRisk`.
- `void_rule` (in `market`, from `rules.voidRule`): what happens when the market cannot settle as
  written.
  - `source-fallback`: if the perp is delisted first, its price at delisting counts.
  - `50-50`: when no verifiable price exists 24 hours after the settlement time, each side pays
    0.50 a share. Markets that settle on an outside feed (Chainlink, or a stock's NBBO) carry it.
  - `no`: a touch market not touched by its deadline settles No.
  - `protocol`: Hyperliquid settles its recurring markets on schedule.

## Counts and the coin

- `open_markets`: open price markets on the underlying, after the 10-minute cut and the dex filter
  below. `matched`: those left after `--by` and `--type`. `shown`: rows returned.
- `selected_by`: the `--sort` that chose the rows. `volume` (the default) takes the most traded
  market at each settlement time, then the next most traded at each, and so on; `settling` takes
  the soonest to settle.
- `settlement_times`: each settlement time among the matched markets, soonest first, with its count
  of markets; at most 16 are listed.
- A dex-prefixed coin (`xyz:CL`) keeps only markets that settle on that perp; only the rules tell
  `BTC` from `xyz:BTC`. With a prefix, `markets` reads the rules of up to 20 matched markets before
  choosing rows. Markets known to settle elsewhere are left out, with a warning. When none of the
  markets whose rules were read settles on that perp, every market is left out, the counts are 0,
  and `hint` names the coin to use instead (`"use --coin BTC"`).

## `market`

- `found: false`: no market has that id; nothing else is returned.
- `status`: `open` (trading, before its settlement time); `awaiting` (past its settlement time,
  result not posted); `settled`; `removed` (taken down by its deployer). Any but `open` adds
  `status_note`, and `result` names the winning side once the API has it (`summary.settledSide`).
- `sides`: the two side labels, `Yes` and `No` unless the deployer named them.
- `fair`: `p`, `band` (`summary.fair.lo` to `hi`), `method`, `confidence`, `single_source`, `flags`
  and `sources` (each with `from`, `what`, `p`, `weight`, `age_s`).
- `book`: `bid`, `ask`, `mid`, `tradable`, `age_s`, and `bids` / `asks` as `[price, contracts]`, the
  three best levels a side.
- `question` (a range market): the question's title and every bucket with its `fair`, `bid`, `ask`.

## How `implied` reads a level

At each settlement time the markets are grouped by what they settle on: the perp, or the outside
feed. Markets on one perp share a group whichever Hyperliquid price they settle on (trade, mark, or
a candle close), since those differ by basis points; the answer then has `combined_hl_sources: true`.
An outside feed never joins another source. Each group gives its own answer, busiest (24h volume)
first, and groups are never blended.

A market whose rules were not read joins no group: it answers alone, and only when it is listed at
the level asked (`how: exact`, `rules_read: false`, with a warning). A time where no market's rules
were read and none is listed at the level gives no answer, and a warning says so.

Within a group, the curve P(price > x) comes from:

1. `above_at` markets: one point per listed level, the most traded market where two deployers list
   the same level.
2. `range_at` questions: at each bucket boundary b, the sum of the buckets at or above b, used only
   when every bucket of the question has a value.

Then at the level asked: `exact` at a listed point; `interpolated` linearly between the nearest
points either side; `at_most` above the highest point and `at_least` below the lowest, because the
curve falls as the level rises. Nothing is extrapolated. `--below` reports 1 - P(above) with the
bounds swapped. The fair curve and the market curve (tradable mids only) are read separately; either
is `null` when it has no point.

Settlement times: with `--by`, the last one on or before it (`vs_by: on_or_before`) and the first
one after it (`vs_by: after`). Without `--by`, every one up to 8 (with more, the time with the most
markets on each UTC day), and no `vs_by`.

Touch markets are not interpolated: the touch probability peaks at the current price and falls on
both sides, and the script does not read the current price. It returns the markets at the level,
or at the nearest level on each side. With `--by`, a deadline after the date asked is an upper
bound on a touch by that date (`vs_by: upper_bound`), and an earlier deadline a lower bound
(`lower_bound`). Against the current price, a touch row nearer to it than the level asked is an
upper bound for that level, and one farther away a lower bound.

## Limits

- Hyperodds lists HIP-4 markets on a few underlyings at a time (on 7 Dec 2026: BTC, ETH, HYPE, SOL,
  ZEC, several xyz equities and indices, GOLD, SILVER and CL). A coin with no market returns an
  empty list.
- Output is capped at 12,000 characters; `truncated` counts entries dropped to fit: rows in
  `markets`, touch rows then answers in `implied`, and in `market` the longest list first.
- A run ends within 8.5 s: the client stops reading at 8 s, and a wall-clock alarm (SIGALRM,
  available on the Linux agent boxes) cuts off a server that drips its answer a byte at a time.
- The API allows 30 requests a second per IP. One run makes one to three requests, which count as
  up to 21 calls against that limit: each market in a batched read counts as one.
