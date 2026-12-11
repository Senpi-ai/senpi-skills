# Showing the code

The resident rule is in SKILL.md: a strategy's code is the user's to read, before a simulation starts or
any time after, and they get every file in full, never a summary in its place. This file is which copy to
read and how.

## Which copy

| They ask about | Read |
|---|---|
| A strategy that has not started (a plan they have not answered, a package just built) | its package directory, under the root `deploy.py where` prints |
| A simulation, whatever its status ("the lev3 one", "what does this Hypersim run") | that simulation's own copy, with the settings it runs: the call below |
| A strategy an outside AI uploaded that has no simulation yet (`deploy.py call senpi.packages.list`) | the same call with `"strategyId":"<id>"` in place of `simulationId` |

A simulation keeps its own copy from the moment it starts, so a later edit to the package is not in what it
runs: never show the package directory as what a simulation runs.

## A simulation's copy

```bash
deploy.py call senpi.packages.get --params '{"simulationId":"simulation-<id>"}'
```

answers its `strategyId`, its `settings` as it runs and its `files` (`path`, `bytes`). Then one call a file:

```bash
deploy.py call senpi.packages.get --params '{"simulationId":"simulation-<id>","path":"<path>"}'
```

`content` is that file's text. When `nextOffset` is not null, call again with `"offset": <nextOffset>` and
join the pages before you show the file. `E_PACKAGE_NOT_FOUND`: that simulation does not run on this agent;
say so, and never show another strategy's files in its place.

## What to show

- One line first: which strategy or simulation this is and, for a simulation, the settings it runs.
- Then every file, each under its path, in a code block, complete: `strategy.yaml`, each `runtime.yaml`,
  every file under `scanners/`. From a directory, leave out names that start with a dot and `__pycache__`;
  the call's `files` already does.
- "Export" and "download" get the same: the files in full in the chat, for them to copy out.
- An ask to see the code is not a yes to a plan. Show it, then ask the plan's question again.
- A plan of the user's own package already carries one fenced `senpi_package` block naming its base dir
  (`strategies/<dir>`), which the app shows as the package's files and the Start panel: relay it once with
  the plan, as printed. Never write one yourself, never one per variation, and none when `plan` prints none.
- The one repeat: after showing the code, when you ask the plan's question again, repeat that plan's
  `senpi_package` block exactly as `plan` printed it (it brings the Start panel back). No other repeat, and
  none when the plan printed none.
