# Identical copies of the control

Copies measure run-to-run noise. They run the control's code, settings and budget and start with it, so their spread is what entry timing and fills alone do. A variation is better only when its return is outside that spread, and only next to copies that started with it: a run from another time traded another market.

**In a new test plan** ("test these and show me what's noise"): add the copies as rows beside the design row, `--variant "<control>-copy-2|-|identical copy"`, one row each. They start with the control and the variations, on the same yes and budget.

**After a result** ("was my winner just noise?", "is lev10 real?"): never set the old run's return against new copies. Offer one new batch from the original control, quoted with the `startBatch` dry run (`plan` cannot quote a `parentId`):

- `"parentId":"simulation-<control id>"`: the group's control, the row of `simulation_list {group_id}` with no `settings_diff`. Never the winner: empty settings copy whichever simulation the batch starts from.
- No `budgetUsd`: every row starts with the control's budget. Read it back from each row's `budgetUsd` and say it is the control's.
- The variants: the winner again (`<its label>-rerun`, its `settings_diff` keys and values as `settings`) and at least two copies (`<control>-copy-2`, `<control>-copy-3`, `"settings":{}`).
- They start together, on one yes, so all of them trade the same market window.

When the quote refuses the control (stopped, or its package can't be read), say what would differ before you offer anything else: copies of the catalog strategy run its own settings, not the control's.
