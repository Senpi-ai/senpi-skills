# Fit-the-exit replay, 4 Dec 2026

This folder reproduces the worked example in
[`senpi-strategy-author/references/fitting-the-exit.md`](../../../senpi-strategy-author/references/fitting-the-exit.md).
It replays one entry rule four times. Every run uses the same `let_winners_run` rungs in ROE; the runs differ in the stop and the leverage that sets it.

```bash
python3 replay.py
```

The first run fetches public data from Hyperliquid into `./hl-data`, which takes about 15 minutes. Later runs read
from that folder. To use another folder, pass it as the only argument. The script uses the standard library only.

Output from the inputs read on 4 Dec 2026:

```
59 markets with at least 1,500 hourly bars
  stop  trades    result  closed-trade DD  exit
  2.0%     199    +35.2%           -22.6%  the preset as written, 4x
  5.0%     112    +36.4%            -6.0%  fitted, 3x at 15% ROE
  3.0%     167    +11.5%           -15.9%  tighter, 5x at 15% ROE
  7.5%      89     -6.2%           -12.2%  looser, 2x at 15% ROE
```

## Inputs

- **Markets.** The 61 Hyperliquid perps, crypto and `xyz:` stock perps alike, with at least $10M of 24-hour volume
  on 4 Dec 2026. They are listed in `replay.py`. xyz:ANT and xyz:SOXS have fewer than 1,500 hourly bars, which
  leaves 59.
- **Candles.** Hourly bars from the public info API (`candleSnapshot`), 10 May 14:00 to 4 Dec 14:00 UTC.
  - The 4 Dec 14:00 bar was still forming when the study read it, so it is dropped.
  - If a market moves more than 40% in one bar (a split or relisting), its history is cut at that bar.
- **Funding.** Each market's own average hourly rate over the 60 days to 4 Dec 14:00 UTC (`fundingHistory`, 1,440
  rates), charged for every hour a trade is held. A long pays a positive rate and a short receives it.

## Assumptions

- **Entry.** A 4-hour bar closes outside the prior 24 hours' range (6 bars), either on a squeeze bar or within
  the 3 bars after one. A squeeze bar needs both of these:
  - Bollinger width (20 bars, 2 standard deviations) within 5% of its 7-day low;
  - ATR14 at most 0.8× its median over the prior 30 days.

  The entry is at the next hourly open. Each market is replayed one trade at a time, so its next signal is
  looked for only after the previous one exits, whether or not the portfolio took that trade.
- **Exit.**
  - **Stop:** `max_loss_pct ÷ leverage` from entry.
  - **Rungs:** each rung is a gain in ROE and the share of the best gain it locks: 20% → 25%, 30% → 40%,
    50% → 60%, 75% → 75%, 100% → 85%.
  - **How bars are read:** hourly highs and lows. Inside a bar, the stop is checked before the rungs. A bar that
    opens through the stop fills at its open.
  - **Time limit:** a trade still open after 240 hours closes at that bar's close. This applies to the replay
    only; the template has no time cut.
- **Costs.** A round trip costs 0.11% on crypto and 0.04% on stock perps (taker fees plus slippage). Funding is
  added as described above.
- **Portfolio.** At most 4 positions, 3 on one side, and one per market. Each trade risks 1% of the current
  account at its stop, so gains and losses compound.
- **Drawdown.** The account moves only when a trade closes, so the drawdown reported is closed-trade drawdown.
  Open positions are not marked to market: a loss that recovers before the trade closes does not show.

## Runs on a later date

Hyperliquid serves only its last 5,000 hourly candles. A run before about 6 Dec 21:00 UTC fetches the same bars
and prints the table above exactly. After that, the oldest days are no longer available, so the replay starts
later than 10 May and loses its earliest trades.

Starting the replay 3, 7, 14 or 30 days later changes the returns: the fitted stop made +29.6% to +45.0%. The
finding holds in every one of those runs:
- The fitted stop's worst closed-trade drawdown was 5.6% each time, against 6.0% in the full run.
- The preset's worst closed-trade drawdown stayed between 17.4% and 22.6%.
- The tighter and the looser stops both made less than the fitted one.
