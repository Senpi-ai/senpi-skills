# Reading a scanner replay

`senpi replay <dir>` runs the scanner over the last 4 weeks and answers one question: would it have signalled?
It exists because a scanner with a mistake looks the same as a quiet market: it runs, finds nothing, logs no
error, and never trades. Run it after `senpi validate` passes and before you quote or launch.

It is advice. **Never refuse, delay or re-ask for a launch because of it.** Tell the user what it found once, then
do what they choose.

## SIGNALS

Say how many setups, over how many days, and the last one:

> "I ran it over the last 4 weeks: it would have signalled 14 times, last on BTC, long, yesterday at 14:05 UTC.
> That says it can trade, not that it would have made money."

- **Few setups** (one or two in 4 weeks): say so, so a quiet first week is no surprise.
- **Very many** (dozens a day): say so too. It will hit the slot and daily-entry limits, and pay fees.
- "The replay stopped early" still counts: the signals it found are real for the dates it gives.

## NEVER SIGNALS

Every read was answered and nothing came out. Find out which of the two it is before you speak:

1. **"What stopped the scans"** lists the checks in the order the code meets them. One that "stopped every scan or
   coin that reached it" is where the scan ends. `closest` shows how near it came: the value, then what it needed.
2. **"Looked for ... it is never there"** is a field the code reads in a place that does not have it. Nearly always a mistake.
3. **"Read ..."** gives how many candles each read returned. A check that needs more than that can never pass.

**The code is wrong** when a check can't pass on any market. The ones seen most:

| What the replay shows | The mistake |
|---|---|
| A looked-for key that is never there | Read one level too high or too low, or misspelled |
| `len(candles) < 370`, closest 143 | Asks for more candles than the tool returns: 5m gives 12 hours, 1h 7 days, 4h 30 days, 1d 90 days |
| `score < min_score`, closest 4 against 7, on every scan | The points can't add up to the minimum |
| `time.time() > DEADLINE`, against a number like 150 | A deadline compared with the clock, not with the time since the scan started |
| A breakout test that never passes | The high it must break includes the candle being tested |

Say it plainly, fix it, validate, replay again:

> "It never signalled in 4 weeks, and that's my mistake: it asks for 370 five-minute candles and the data only goes
> back 144, so it gives up on every scan. I'm fixing that and running it again."

Two rounds at most. If it is still silent, tell the user what stops it and let them choose.

**The rules are strict** when the check could pass and the market did not get there. Say how close it came, and let them choose:

> "It never signalled in 4 weeks. The code works: the best score was 6 and it needs 7. We can lower it to 6, or keep
> it as a rare setup and launch it as it is. Your call."

Never loosen a rule the user chose without asking.

## THE SCAN FAILS

At least one scan raised an error, or its reads failed, and there was no signal. It names the line. Fix it, validate
and replay again: the same line would fail in a live run.

## CAN'T BE REPLAYED

This is **not** silence, so never report it as "it didn't signal". Say what is missing and go on as you would have:

> "I can't replay this one: it uses open interest, and there's no history of that here. It passed its live check, so
> it's ready to simulate."

| Reason | What to do |
|---|---|
| It uses data a replay doesn't have | Go on. Do not take the read out just to make a replay work |
| It ran out of time | Go on, or once with `--max-minutes 30` if the user wants to wait |
| Memory, or it reads too much | Tell the user: a simulation of it may need a bigger memory class |
| A launch or a check started on the box | Run it again when that is done |
| Hyperliquid did not answer | Once more in a few minutes, then go on |

## Limits to be honest about

- Its account holds no position, so rules for adding, reducing or closing are not tested.
- One scan every 5 minutes, even when the strategy scans faster.
- Market names and leverage limits are today's.
- With a runtime that has no `replay` command, skip this step and say nothing about it.
