# Identical copies of the control

Copies measure run-to-run noise. They run the control's code, settings and budget and start with it, so their spread is what entry timing and fills alone do. A variation is better only when its return is outside that spread, and only next to copies that started with it: a run from another time traded another market.

**In a new test plan** ("test these and show me what's noise"): add the copies as rows beside the design row, `--variant "<control>-copy-2|-|identical copy"`, one row each. They start with the control and the variations, on the same yes and budget.

**After a result** ("was my winner just noise?"): never set the old run's return against new copies. Offer one new batch from the original control, quoted with the `startBatch` dry run (`plan` cannot quote a `parentId`):

- `"parentId":"simulation-<control id>"`: the control, the row started as the strategy as it is (its label says so: as-is, standard, control). Never the winner: empty settings copy whichever simulation the batch starts from. The group's base, the row `settings_diff` is measured from, can be a variation: when the control's row shows a `settings_diff` and the winner's shows none, the diff reads backwards, so go by the label.
- `"budgetUsd"`: the control's own budget (its `budget` in `simulation_list`). Left out, the batch starts at $1,000, not the control's. Read it back from each row's `budgetUsd` and say it is the control's.
- The variants: the winner again (`<its label>-rerun`, its `settings_diff` keys and values as `settings`) and at least two copies (`<control>-copy-2`, `<control>-copy-3`, `"settings":{}`).
- They start together, on one yes, so all of them trade the same market window.

When the quote refuses the control (stopped, or its package can't be read), say what would differ before you offer anything else: copies of the catalog strategy run its own settings, not the control's.

**Ranking them:** `simulation_list {group_id}`'s `copy_spread` covers only the identical copies that started together. Quote its note, and compare with it only the variations in its `same_window_labels`: one inside the spread is no winner.

A plan cannot start a copy later. When the user asks for one, say plainly that copies start together with what they measure, and quote them that way only if they want it.
