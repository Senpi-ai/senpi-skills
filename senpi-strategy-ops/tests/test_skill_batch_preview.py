"""Several simulations start only after the user has seen every variation, the total budget and the
cost, and said yes. The agent once told users it could not quote a cost before a simulation existed;
the runtime's batch dry run answers it without starting anything."""

import re
import unittest
from pathlib import Path

OPS = Path(__file__).resolve().parent.parent
SKILL = " ".join((OPS / "SKILL.md").read_text().split())
VARIATIONS = SKILL[SKILL.find("**Running variations**"):SKILL.find("**A variation refused or failed")]
STEP_075 = SKILL[SKILL.find("**Step 0.75"):SKILL.find("**Step 1 ")]


class BatchIsShownWithItsCostBeforeAnyCreate(unittest.TestCase):
    def test_each_variation_is_listed_with_what_it_changes_and_its_budget(self):
        self.assertIn("every variation of the count, each with its name, what it changes", VARIATIONS)
        self.assertIn("and its budget ($1,000 when none is named, or for a replacement the replaced one's); the total budget;", VARIATIONS)

    def test_the_cost_comes_from_the_runtime_dry_run(self):
        self.assertIn("deploy.py call senpi.simulations.startBatch --params", VARIATIONS)
        self.assertIn('"dryRun":true', VARIATIONS)
        self.assertIn("`creditsPerHourAfter`", VARIATIONS)
        self.assertIn("`would_refuse`", VARIATIONS)

    def test_the_dry_run_params_are_json(self):
        params = re.search(r"startBatch --params '(\{.*?\})'", VARIATIONS).group(1)
        self.assertIn('"requestId":', params)
        self.assertIn('"budgetUsd":', params)

    def test_a_budget_per_variation_goes_in_its_variant_never_the_total(self):
        params = re.search(r"startBatch --params '(\{.*?\})'", VARIATIONS).group(1)
        self.assertIn('{"label":"<name>","budgetUsd":<its budget>,"settings":{…}}', params)
        self.assertIn("never their total as the batch's `budgetUsd`", VARIATIONS)
        self.assertIn("each row's `budgetUsd`", VARIATIONS)
        self.assertIn("except for what `plan` cannot quote (`parentId`, budgets that differ):", VARIATIONS)

    def test_every_variation_is_one_plan_and_one_yes_and_a_refusal_is_a_stop(self):
        self.assertIn("**All variations asked go in ONE `plan`, however many (50 is one plan: it splits them into "
                      "batches of 20 itself); ONE `start-plan` on the yes starts all**", VARIATIONS)
        self.assertIn("never one plan per batch, never `plan` after the yes", VARIATIONS)
        self.assertIn("`start-plan` then starts all or nothing (`E_CREDITS_SHORT`: its `Next:`)", VARIATIONS)
        self.assertNotIn("second batch", VARIATIONS)
        self.assertIn("`E_BATCH_TOO_LARGE`, `E_NO_QUOTE` or `E_NO_PLAN` = stop: never start it another way", VARIATIONS)

    def test_nothing_is_created_before_the_yes(self):
        self.assertIn("create nothing until the user says yes", VARIATIONS)
        self.assertIn("show the new batch and its cost and ask again", VARIATIONS)

    def test_no_rule_forbids_quoting_the_cost_up_front(self):
        self.assertNotIn("quote a cost only as a simulation's record shows it", SKILL)
        self.assertIn("never an estimate of your own", VARIATIONS)

    def test_a_single_simulation_takes_one_short_confirm(self):
        self.assertIn("One simulation needs no list: Step 0.75's one-message confirm.", VARIATIONS)

    def test_one_simulation_skips_the_walkthrough_for_one_message_with_its_cost(self):
        rule = STEP_075[STEP_075.find("**One simulation skips it**"):STEP_075.find("keep what they have.") + 20]
        self.assertIn("no walkthrough, no levers, no name line", rule)
        self.assertIn("Quote it with `deploy.py plan <id>`", rule)
        self.assertIn("its cost is this simulation's, never `creditsPerHourAfter`", rule)
        self.assertIn("Create nothing before the yes", rule)
        self.assertIn("A live deploy, a simulation going live and several simulations keep what they have.", rule)

    def test_the_count_is_the_count(self):
        self.assertIn("never start a base the list did not show; 5 asked = 5 simulations.", VARIATIONS)

    def test_a_package_of_several_books_counts_each_book_as_a_simulation(self):
        self.assertIn("Each book (`instances`) is its own simulation: 2 books × 5 variations = 10, so the list, the cost and the reply give both counts.", VARIATIONS)

    def test_a_refused_dry_run_starts_nothing(self):
        self.assertIn("nothing starts before the user says yes to the list, on every start path", VARIATIONS)
        self.assertLess(VARIATIONS.find("on every start path"), VARIATIONS.find("is its own package"))
        refused = VARIATIONS[VARIATIONS.find("A refused or unreadable quote"):]
        self.assertIn("starts nothing on any path", refused)
        self.assertNotIn("billed by the hour", SKILL)

    def test_the_description_holds_the_rule_for_a_refused_dry_run(self):
        description = " ".join(SKILL[SKILL.find("description:"):SKILL.find("license:")].split())
        self.assertIn("relay `deploy.py plan` as given", description)
        self.assertIn("no start (batch, `create`, fork) before \"yes\", \"simulate\", \"go\" or a tapped budget", description)

    def test_the_description_holds_the_rule_for_one_simulation_of_several_wallets(self):
        description = " ".join(SKILL[SKILL.find("description:"):SKILL.find("license:")].split())
        self.assertIn("ONE SIMULATION OR SEVERAL", description)
        self.assertIn("budget choices only from its `--budget-choices`", description)
        self.assertIn("(\"your call\" is not one)", description)
        self.assertIn("then one `deploy.py start-plan --user-said-yes` starts what it quoted.", description)


class NoBudgetNamedStartsAt1000(unittest.TestCase):
    def test_one_simulation_with_no_budget_named_confirms_1000(self):
        self.assertIn("No budget named: $1,000 for a new simulation.", STEP_075)
        self.assertNotIn("No budget named: ask for it", SKILL)

    def test_a_quote_that_fails_starts_nothing(self):
        self.assertIn("A quote that fails starts nothing: say its cost could not be read and nothing was "
                      "started.", STEP_075)
        self.assertNotIn("A refused dry run gets the same.", STEP_075)

    def test_a_package_of_several_wallets_is_quoted_and_waits_for_the_yes(self):
        rule = STEP_075[STEP_075.find("A package of several wallets"):STEP_075.find("**A local package**")]
        self.assertIn("`wallet_count` above 1", rule)
        self.assertIn("`deploy.py validate <id>`", rule)
        self.assertIn("`plan <id>`, relayed, end the turn; on the yes, `start-plan <id> --user-said-yes`", rule)
        self.assertNotIn("with no number", rule)

class SimulationsOffPitchesLive(unittest.TestCase):
    def test_every_simulate_first_rule_yields_when_simulations_are_off(self):
        self.assertIn("`[E_SIMULATIONS_OFF]`", STEP_075[:STEP_075.find("A live ask")])
        author = " ".join((OPS.parent / "senpi-strategy-author" / "SKILL.md").read_text().split())
        propose = author[author.find("**Then propose the test"):author.find("**Follow the user.**")]
        self.assertIn("`[E_SIMULATIONS_OFF]`", propose)


if __name__ == "__main__":
    unittest.main()


class LargeBatchesAreQuotedAndReportedShort(unittest.TestCase):
    """10 or 20 versions made the agent write a row per version twice (about 8 s and 4-6 s). Over 5 the
    quote is a line per group of settings and the report is counts plus what is not running."""

    QUOTE = VARIATIONS[VARIATIONS.find("**Show the batch"):VARIATIONS.find("Then ask; create nothing")]

    def test_over_five_the_quote_is_one_line_per_group_as_plan_prints_it(self):
        # How a group line is written (ranges, tuples, budgets) is `plan`'s to print, pinned in
        # test_deploy_plan.py; SKILL.md only says to relay it.
        self.assertIn("(over 5: a line per group, as `plan` prints)", self.QUOTE)

    def test_the_short_quote_still_carries_what_the_yes_needs(self):
        self.assertIn("every variation of the count, each with its name, what it changes", self.QUOTE)
        self.assertIn("its budget", self.QUOTE)
        self.assertIn("the total budget", self.QUOTE)
        self.assertIn("each runs on virtual money (never call a simulation real)", self.QUOTE)
        self.assertIn("the cost, from `deploy.py plan`", self.QUOTE)
        self.assertIn("`creditsPerHourAfter` (credits an hour for all they run after these start; ×24 a day)", VARIATIONS)
        self.assertIn("create nothing until the user says yes", VARIATIONS)

    def test_the_report_is_counts_plus_every_row_not_running(self):
        self.assertIn("relay its report as given (over 5: a count line plus each non-running row with detail)", VARIATIONS)
