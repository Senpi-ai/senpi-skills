# Reading a scanner replay

`senpi replay <dir>` runs the scanner over the last 4 weeks and answers one question: would it have signalled?
It exists because a scanner with a mistake looks the same as a quiet market: it runs, finds nothing, logs no
error, and never trades. Run it after `senpi validate` passes and before you quote or launch.

A package with several instances takes one replay each, one after the other. Tell the user the total before you start: 4
instances can take up to 40 minutes. If that is too long, replay the one they pick and say which you left out.

It is advice. **Never refuse, delay or re-ask for a launch because of it.** Tell the user what it found once, then
do what they choose. A user who does not want to wait for it goes straight on to the usual quote or launch.

**Report what it saw, then what you checked.** A replay shows what happened in one period on a made-up, empty account.
It does not say why, and it does not prove a bug. Call something a mistake only after you have read the code or the
tool's reply and can say which line and why. Give the dates and the pace it printed, not "4 weeks" or "every 5 minutes".

## SIGNALS

Say how many setups, over how many days, and the last one:

> "I ran it on the 28 days to today: it would have signalled 14 times, last on BTC, long, yesterday at 14:05 UTC.
> That says it can signal, not that it would have made money."

- **Few setups** (one or two in 4 weeks): say so, so a quiet first week is no surprise.
- **Very many** (dozens a day): say how often it signalled. Actual entries and fees depend on the strategy's limits and fills.
- "The replay stopped early" still counts: the signals it found are real for the dates it gives.

## NEVER SIGNALS

Two full runs, one just before each 5-minute mark and one on it, had every read answered, and no signal the runtime would
accept came out. If either is cut short, the answer is CAN'T BE REPLAYED instead. The lines say where to look:

1. **"What stopped the scans"** lists the checks in the order the code meets them. One that "stopped every scan or
   coin that reached it" is where the scan ends. `closest` is the nearest the two sides came **in this replay**: the
   value, then what it was compared with. It is not a limit on what the value can reach.
2. **"Looked for ... it is never there"** is a field the code reads in a place that did not have it.
3. **"Read ..."** gives how many candles each read returned.
4. **"can't be told"** or **"no time left"**: the follow-up run that finds the cause did not finish. The cause is
   unknown. Say that, and go on. One run with `--max-minutes 30` can find it, if the user wants to wait.

Now check the code. Three outcomes:

**It can't pass on any market, and you can show why.** Look for these, and confirm each one before you say it:

| What the replay shows | What to confirm first |
|---|---|
| A looked-for key that is never there | Call the tool once: is the key somewhere else in the reply? |
| `len(candles) < 370`, closest 144 | What the tool returns at most, the one still open included: 145 of 5m, 97 of 15m, 169 of 1h, 181 of 4h, 91 of 1d |
| `score < min_score`, closest 4 against 7 | Add up every point the scoring code can give. Only a total under 7 is a mistake |
| `time.time() > DEADLINE`, against a number like 150 | The deadline is compared with the clock, not with the time since the scan started |
| A breakout test that never passes | The high it must break includes the candle being tested |

> "It gave no signal in the 17 days I could replay. I checked why: it asks for 370 five-minute candles and the tool
> returns 145, so it stops on every scan. That's my mistake. I'm fixing it and running it again."

**It could pass, and the market did not get there.** That is a strict rule, not a bug. Say how close it came, and let them choose:

> "It gave no signal in the last 28 days. The best score was 4 and it needs 7. The code can reach 7: that takes a drop
> of 7% in an hour, and the largest was 5%. We can lower it, or keep it as a rare setup and go on. Your call."

**You can't tell.** Say what stopped it and that you don't know whether it is a mistake, and let them choose.

Never loosen a rule the user chose without asking.

## THE SCAN FAILS

There was no usable signal, and the replay gives the reason. Tell the user that reason first. It is one of these:

| It says | What to check before you edit |
|---|---|
| Scans failed, with an error and a line | Read that line. What in the past data set it off, and can it happen live? |
| Reads failed | Call the same tool once now. If it answers, the failure may be the replay's own, so don't edit for it |
| The scanner does not load | `senpi validate` shows the same. Fix the import it names |
| Every signal would be refused, with the runtime's reason and no line | Compare the signal the code returns with `signal_data_schema` and the signal fields. `senpi validate` passes when its one scan returns no signal |

> "On the past 28 days it did find setups, but the runtime would have refused every one: `score` must be a number and
> the code sends text. I checked the scanner and it does. Shall I fix that?"

If you confirm a mistake in code you wrote, fix it, validate and replay again. If you can't confirm one, say so and go on.

## CAN'T BE REPLAYED, or no result at all

This is **not** silence and **not** a bug, so never report it as "it didn't signal" or "the code is wrong". Say in one
line what the replay said, then go on to the usual quote or launch:

> "I can't replay this one: it uses open interest, and there's no history of that here. It passed its live check, so
> it's ready to simulate."

| Reason | What to do |
|---|---|
| It uses data a replay doesn't have, or its candles go back under 7 days | Go on. Do not take the read out just to make a replay work |
| It ran out of time, in either run | Go on, or once with `--max-minutes 30` if the user wants to wait |
| Memory, or it reads too much | Tell the user: a simulation of it may need a bigger memory class. Go on |
| A launch or a check started on the box | Go on, or once more when that is done |
| Hyperliquid did not answer | Go on, or once more in a few minutes |
| The command ended with an exit other than 0 | It gave no verdict. Read the error: a wrong option or path you correct once; anything else, go on |
| No `replay` command on this box | Skip the stage and say nothing about it |

**At most two more runs in all**, counting every reason on this page together. After that, tell the user what you know and go on.

## Limits to be honest about

- Its account is made up and holds no position, so rules for adding, reducing or closing are not tested.
- It scans every 5 minutes when the strategy scans faster. A slower one is rounded up to the next 5 minutes, so every 7 becomes every 10.
- 5-minute candles cover about 17 days, not 28, and so do 15- and 30-minute ones most of the time. Go by the dates it prints.
- Market names and leverage limits are today's.
