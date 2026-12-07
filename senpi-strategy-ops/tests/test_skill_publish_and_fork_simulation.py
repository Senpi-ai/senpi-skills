"""Discover lists other users' public simulations, and its Fork button opens a chat with "Fork simulation
<id> for me". Simulations are public from their start and their owner can hide one, a fork runs only after the forker's yes to
its quote, and a simulation that cannot be forked says why. The box reads only the first 8,000 characters
of a SKILL.md on its first read, so these rules must sit inside them."""

import re
import unittest
from pathlib import Path

OPS = Path(__file__).resolve().parent.parent
RAW = (OPS / "SKILL.md").read_text()
FIRST_READ = 8_000
HEAD = " ".join(RAW[: RAW.find("\n---\n", 4)].split())
START = "**Public simulations and forks.**"
RULE_AT = RAW.find(START)
RULE_RAW = RAW[RULE_AT:RAW.find("\n", RULE_AT)]
RULE = " ".join(RULE_RAW.split())


class TheRulesAreInTheFirstRead(unittest.TestCase):
    def test_the_rule_ends_inside_the_first_8000_characters(self):
        self.assertGreaterEqual(RULE_AT, 0, "the public-simulations rule is gone")
        self.assertLessEqual(RULE_AT + len(RULE_RAW), FIRST_READ)

    def test_the_description_routes_both_asks_here(self):
        self.assertIn('"hide my simulation from Discover"; "make my simulation public"; "Fork simulation <id>";', HEAD)


class Publish(unittest.TestCase):
    def test_simulations_are_public_from_their_start_and_never_offered_as_a_publish(self):
        self.assertIn("Every simulation shows on Discover from its start; never offer to publish one.", RULE)

    def test_hide_and_show_call_the_tool_with_ids_or_the_group(self):
        self.assertIn('"Hide <sim / group>" or "private" → `simulation_set_public` `public` false, "make it public" or '
                      '"show it again" → true (`ids`, or `groupId` = `identity.group.id` from `strategy_list {simulation: true}`)', RULE)

    def test_publishing_is_free_so_it_takes_no_quote(self):
        self.assertIn("free, no quote.", RULE)

    def test_the_answer_says_what_is_shown_and_what_never_is(self):
        self.assertIn("Say others see its name, settings, results and chart under an anonymous label, never its "
                      "wallet, positions or fills.", RULE)


class Fork(unittest.TestCase):
    def test_the_source_is_read_first_and_an_unforkable_one_stops(self):
        self.assertIn('"Fork simulation <id>": `simulation_public_get {id}`; `forkable` false → quote '
                      "`forkBlockedReason` and stop.", RULE)

    def test_the_fork_is_quoted_and_the_request_is_never_the_yes(self):
        self.assertIn("`senpi deploy --fork-of <id> --dry-run`", RULE)
        self.assertIn("show the quote, end the turn: the request is never the yes.", RULE)

    def test_a_refused_fork_stops_and_never_takes_another_route(self):
        self.assertIn("the request is never the yes. Refused → quote it, stop; never `create --fork-of` or a "
                      "fresh deploy.", RULE)

    def test_only_the_yes_starts_it_and_its_status_is_followed(self):
        self.assertIn("After their yes, the same with `--user-said-yes` for `--dry-run`, then "
                      "`senpi deploy fork-status <requestId>`.", RULE)
        self.assertLess(RULE.find("--dry-run"), RULE.find("--user-said-yes"))

    def test_a_change_asked_for_on_a_fork_is_said_not_applied(self):
        self.assertIn('"… and change X" is not applied: say so.', RULE)


class DiscoverList(unittest.TestCase):
    """A user asked for the top 10 simulations on Discover; with no route the agent said it could not see Discover
    and listed copy-trading strategies, a live-money product, as "Discover top strategies"."""

    def test_the_description_routes_a_discover_question_here(self):
        self.assertIn('"Fork simulation <id>"; "top simulations on Discover".', HEAD)

    def test_a_discover_question_is_one_public_list_call_never_copy_trading(self):
        self.assertIn('("top / worst simulations on Discover", "sims like the top ones") is ONE `simulation_public_list` call '
                      "(`direction` `asc` = worst), never copy-trading strategies; name `too_few_trades` rows too early to judge.", RULE)

    def test_sims_modeled_on_rows_fork_after_one_yes_and_a_blocked_row_says_why(self):
        self.assertIn("Sims like its rows: fork each forkable row (below), quotes in one message, one yes; else quote "
                      "`fork_blocked_reason`.", RULE)
        self.assertLess(RULE.find("simulation_public_list"), RULE.find("--dry-run"))


class VersionBumped(unittest.TestCase):
    def test_skill_and_readme_versions_agree_and_are_above_dev(self):
        version = re.search(r'^  version: "([0-9.]+)"', RAW, re.M).group(1)
        readme = (OPS.parent / "README.md").read_text()
        self.assertIn(f"| [`senpi-strategy-ops`](senpi-strategy-ops/) | {version} |", readme)
        self.assertGreaterEqual(tuple(map(int, version.split("."))), (3, 37, 1))


if __name__ == "__main__":
    unittest.main()
