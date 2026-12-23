"""A list of simulations comes sorted by return unless the user names another measure, with each one's
figures; which is best is the model's read of them. A simulation is called running, never live: live
means real money. Agent chat once answered a batch with "Both simulations are live" over a "🟢 Live"
column, and the box's own reads answer `live` for a running simulation."""

import re
import unittest
from pathlib import Path

OPS = Path(__file__).resolve().parent.parent
RAW = (OPS / "SKILL.md").read_text()
SKILL = " ".join(RAW.split())
RULE = SKILL[SKILL.find("**Simulations: running, ranked by return.**"):]
RULE = RULE[:RULE.find(" `deploy.py` polls")]


class ListQuestionIsOneCall(unittest.TestCase):
    def test_the_rule_exists(self):
        self.assertTrue(RULE.startswith("**Simulations: running, ranked by return.**"), RULE[:80])

    def test_a_list_question_is_one_simulation_list_call_paged_to_the_end(self):
        self.assertIn("is ONE `simulation_list` call", RULE)
        self.assertIn('Read every page (`cursor` = `next_cursor` until it is null), then answer: page 1 is not all of them.', RULE)

    def test_a_named_measure_is_the_sort_and_the_answer_names_it(self):
        self.assertIn("`sort` (default `return`, best first;", RULE)
        for measure in ("sharpe", "max_drawdown", "win_rate", "profit_factor", "trades"):
            self.assertIn(f"`{measure}`", RULE)
        self.assertIn("say which measure ranks them", RULE)

    def test_each_ones_figures_are_quoted_and_best_is_the_models_read(self):
        self.assertIn("each `return_display`, Sharpe, max drawdown, profit factor and trades", RULE)
        self.assertIn('"Best" is your read of these.', RULE)

    def test_too_few_trades_and_start_time_are_reported(self):
        self.assertIn("name the ones with `too_few_trades` and", RULE)
        self.assertIn("give `started_at` when age matters", RULE)

    def test_no_per_wallet_loop(self):
        self.assertIn("Never write a per-wallet script or loop for these", RULE)

    def test_a_failed_read_is_never_zero_or_the_budget(self):
        self.assertIn('say "I couldn\'t read X". Never report it as 0, $0, 0 trades or the starting budget ($1,000).', RULE)
        self.assertIn("The `funded` column in status output is the funding amount, not the current value.", RULE)


class SimulationsAreRunningNotLive(unittest.TestCase):
    def test_a_simulation_is_running_and_live_means_real_money(self):
        self.assertIn('call a running Hypersim "running", never "live": "live" means real money', RULE)

    def test_box_reads_that_answer_live_are_reported_as_running(self):
        self.assertIn("`deploy.py` prints `running` for a started batch row", RULE)
        self.assertIn("(`overall`)", RULE)
        self.assertIn('say "running"', RULE)

    def test_the_batch_report_and_status_table_are_covered(self):
        self.assertIn("the message after a batch starts", RULE)
        self.assertIn("a status column", RULE)


class VersionBumped(unittest.TestCase):
    def test_skill_and_readme_versions_agree_and_moved(self):
        version = re.search(r'^  version: "([0-9.]+)"', RAW, re.M).group(1)
        readme = (OPS.parent / "README.md").read_text()
        self.assertIn(f"| [`senpi-strategy-ops`](senpi-strategy-ops/) | {version} |", readme)
        self.assertNotEqual(version, "3.34.16")
        self.assertGreaterEqual(tuple(map(int, version.split("."))), (3, 35, 11))


if __name__ == "__main__":
    unittest.main()
