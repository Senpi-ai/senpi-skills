# senpi-strategy-ops 3.30.0 — fork-first routing: dropped and reworded sentences

Strategy conversations now start in `senpi-strategy-author`: the closest template is the base the user
forks and makes their own (a lever shifted, a rule of their own); scratch when nothing fits. No skill
pitches a template by name outside that match. Each quote below is base text that left SKILL.md, with why.

>   (senpi-strategy-discover) or authoring / editing the strategy files themselves (senpi-strategy-author).

Why: Description rewritten fork-first: it is the routing surface every turn. The new description is in the frontmatter.

> cooldowns, said as a ceiling. A user who is not told reads normal silence as breakage: `shadow` took 10
> installs to 0 fills and every wallet was withdrawn. Never quote a rate off the package NAME. Detail:

Why: The example of a strategy that goes quiet named one that could not fire at all. The rule stays, without the example.

> list) — say a different name if you want one."* Then one question: *"Run it as-is, or shift one of these

Why: Reworded in place for fork-first routing; the new wording is in SKILL.md.

> question comes after the answer. Cost class is a fact beside the choice, never a discouragement; named

Why: Cost stays a true fact, said when asked, never a reason to pick a template.

> first? Say **go** and it deploys as-is."* A bare "go" / "deploy" / "yes" = as-is under their name; a status

Why: The walkthrough question now leads with the change ("What do you want to make yours …"); "go" still runs it unchanged under their name.


# senpi-strategy-ops — host prerequisites and install move to references/lifecycle.md

SKILL.md sat at the 56,000-char ceiling. The host prerequisites and the install note are setup facts for
whoever installs the skill, not rules for a chat turn, so they moved verbatim to
`references/lifecycle.md` § Host prerequisites and install. SKILL.md keeps a one-line pointer there.

> `openclaw` + the `@senpi-ai/runtime` plugin running, **new enough to carry the `senpi deploy` verb** — on a skewed box the start fails at exit `1` saying which side is behind, with **nothing dispatched**: no job, no wallet, no funds ([`references/lifecycle.md`](references/lifecycle.md) has both directions and the fix).

Why: Moved; the link to its own file became a pointer to the "Plugin skew" paragraph in the same file.

> ## Install — include the MCP helper

Why: The heading merged into the reference's "Host prerequisites and install" heading.

## Imperatives that left core

> Also `SENPI_AUTH_TOKEN` exported (the same token the MCP session uses); **Python 3 only — no PyYAML/pip needed**.

> Stdlib only, no other runtime dependencies.

Both state what the box needs installed; no chat turn acts on them.

> Private needs Advanced or Quant ($100 a month and up); public never does.

> On `PLAN_REQUIRED` say once to upgrade on senpi.ai; never retry.

> Private: Discover shows its results only, under the owner's username; public adds name, settings, chart; never wallet, positions or fills.

3.43.85: moved verbatim with the other private-simulation rules to `references/private-simulations.md`, so SKILL.md fits its 56,000 ceiling with #1272's Discover pointer. SKILL.md's rule points there and names both tools.

# senpi-strategy-ops 3.43.85 — private simulations move to references/private-simulations.md

> "Fork simulation <id>".

Why: Reworded on main by senpi-skills #1272: the description line now ends `"Fork simulation <id>"; "top simulations on Discover".`

> After their yes, the same with `--user-said-yes` for `--dry-run`, then `senpi deploy fork-status <requestId>`.

Why: Reworded on main by senpi-skills #1272: `then senpi deploy fork-status <requestId> --json, every leg.` (the text path prints only the first leg).


# senpi-strategy-ops 3.43.114 — a plan of the user's own package carries its `senpi_package` block

> **A local package** (no catalog id): `deploy.py plan <dir>` (variations as `--variant` lines: the design and every variation are one batch; `--forked-from <id>` for a `Source strategy id`), relayed, end the turn; on the yes, `deploy.py start-plan <dir> --user-said-yes` (it refuses without that plan): one plan, one yes, one `start-plan`, not one per variation; never call `senpi.deploy.startSimulation` yourself.

Why: "relayed once" now names any `senpi_package` block `plan` prints (the user's own package's files card, SIM-BUG-380). To keep SKILL.md under its ceiling, "(it refuses without that plan)" left (`start-plan` says so itself, `[E_NO_PLAN]`, with what to run) and "the design and every variation are one batch" is now "design + variations are one batch".
