# Identical copies of the control

**What a copy is.** An identical copy of control X is a run labelled `<X>-copy-<n>`, in X's group, with X's settings and X's budget, started together with what it measures. The label is the tag: the copies' spread (`copy_spread`) counts only rows labelled this way, never a row just because its `settings_diff` is empty. Keep the control's label short enough that `<X>-copy-<n>` fits in 40 characters.

Copies measure run-to-run noise: same code, settings and budget, one market window, so their spread is what entry timing and fills alone do. It is an estimate from a few runs, not a fixed band: say so. A variation is better only when its return is outside that spread, and only next to copies that started with it. A run from another time traded another market.

**In a new test plan** ("test these and show me what's noise"): add the copies as rows after the design row, `--variant "<control>-copy-2|-|identical copy"`, one row each. They start with the control and the variations, on the same yes and budget. A copy never starts without its control's row in the same plan. When credits cover only some rows, keep the control's line with any copy picked.

**After a result, or beside a running control** ("was my winner just noise?", "is lev10 real?"): `plan` refuses copies of a running control (`E_COPIES_OF_RUNNING_CONTROL`), because it would start them from the package as it is now. Never set the old run's return against new copies. Offer one new batch from the running control, quoted with the `startBatch` dry run:

- `"parentId":"simulation-<control id>"`: the control, the run started as the strategy as it is in that experiment. Find it by its id from that batch, or by a label that says so (as-is, standard, control); when labels are generic or reused (`v1`, `v2`), ask which run was the control. Never the winner: empty settings copy whichever simulation the batch starts from. Never pick it by `settings_diff`, `is_base` or sort order: the group's base can be a variation.
- `"budgetUsd"`: the control's own budget (its `budget` in `simulation_list`). Left out, the batch starts at $1,000, not the control's. Read it back from each row's `budgetUsd` and say it is the control's.
- The variants: the winner again (`<its label>-rerun`) and at least two copies (`<control>-copy-2`, `<control>-copy-3`, `"settings":{}`). The rerun's `settings` are the winner's full settings (`deploy.py call senpi.packages.get --params '{"simulationId":"simulation-<winner id>"}'`), never its `settings_diff`: when the winner is the group's base its diff is empty, and the rerun would be one more copy of the control. A winner label over 34 characters cannot take `-rerun`: ask for a short one.
- They start together, on one yes, so all of them trade the same market window. Rank them only once the rerun and at least two copies of this batch are running: a row that failed or stopped leaves the batch short.

When the quote refuses the control (stopped, or its package can't be read), say what would differ before you offer anything else: copies of the catalog strategy run its own settings, not the control's.

**Ranking them:** `simulation_list {group_id}`'s `copy_spread` counts the control and its tagged copies that traded one window, read from every simulation in the group whatever the call filters on. Quote its note, including what it left out, and compare with it only the variations in its `same_window_labels`: one inside the spread is no winner. With `copy_spread_unavailable` instead, say the spread could not be read and rank without it.
