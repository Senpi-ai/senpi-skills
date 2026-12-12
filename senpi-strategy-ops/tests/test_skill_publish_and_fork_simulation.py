"""Discover lists other users' public simulations, and its Fork button opens a chat with "Fork simulation
<id> for me". Simulations are public from their start and an Advanced or Quant ($100 a month and up) owner can make
one private, or all of them with one switch (Discover then shows its results only); a lower plan gets one upgrade
message and no retry. A fork runs only after the forker's yes to
its quote, and a simulation that cannot be forked says why. The box reads only the first 8,000 characters
of a SKILL.md on its first read, so these rules must sit inside them."""

import re
import sys
import unittest
from pathlib import Path

OPS = Path(__file__).resolve().parent.parent
REPO = OPS.parent
RAW = (OPS / "SKILL.md").read_text()
FIRST_READ = 8_000
HEAD = " ".join(RAW[: RAW.find("\n---\n", 4)].split())
START = "**Public simulations and forks.**"
RULE_AT = RAW.find(START)
RULE_RAW = RAW[RULE_AT:RAW.find("\n", RULE_AT)]
RULE = " ".join(RULE_RAW.split())
PRIVATE = " ".join((OPS / "references" / "private-simulations.md").read_text().split())


class TheRulesAreInTheFirstRead(unittest.TestCase):
    def test_the_rule_ends_inside_the_first_8000_characters(self):
        self.assertGreaterEqual(RULE_AT, 0, "the public-simulations rule is gone")
        self.assertLessEqual(RULE_AT + len(RULE_RAW), FIRST_READ)

    def test_the_description_routes_both_asks_here(self):
        self.assertIn('"make my simulation private"; "keep my simulations private"; "make my simulation public";', HEAD)
        self.assertIn('"Fork simulation <id>"; "top simulations on Discover".', HEAD)


class Publish(unittest.TestCase):
    def test_simulations_are_public_from_their_start_and_never_offered_as_a_publish(self):
        self.assertIn("Every simulation shows on Discover from its start; never offer to publish one.", RULE)

    def test_hide_and_show_call_the_tool_with_ids_or_the_group(self):
        self.assertIn('"Make <sim / group> private" → `simulation_set_public` `public` false, "make it public" or '
                      '"show it again" → true (`ids`, or `groupId` = `identity.group.id` from `strategy_list {simulation: true}`)', PRIVATE)

    def test_publishing_is_free_so_it_takes_no_quote(self):
        self.assertIn("free, no quote.", RULE)

    def test_the_answer_says_what_is_shown_and_what_never_is(self):
        self.assertIn("Private: Discover shows its results only, under the owner's username; public adds name, "
                      "settings, chart; never wallet, positions or fills.", PRIVATE)
        self.assertNotIn("anonymous", RULE)
        self.assertNotIn("anonymous", PRIVATE)


class Private(unittest.TestCase):
    def test_private_is_a_plan_feature_named_with_its_price_and_public_never_is(self):
        self.assertIn("Private needs Advanced or Quant ($100 a month and up); public never does.", PRIVATE)

    def test_the_account_switch_is_flipped_on_for_all_asks_and_off_for_new_ones(self):
        self.assertIn('"Keep my sims private" → `simulation_set_private_default` `on` true '
                      "(all private, new ones too)", PRIVATE)
        self.assertIn('"stop making new ones private" → false (publishes nothing; old ones: '
                      "`simulation_set_public` true).", PRIVATE)

    def test_the_private_ones_are_told_from_the_list(self):
        self.assertIn("`simulation_list` `is_public` false = private.", PRIVATE)

    def test_the_plan_refusal_is_said_once_with_the_upgrade_pointer_and_never_retried(self):
        self.assertIn("On `PLAN_REQUIRED` say once to upgrade on senpi.ai; never retry.", PRIVATE)

    def test_every_tool_the_rule_names_is_a_tool_hl_mcp_lists(self):
        for tool in ("simulation_set_public", "simulation_set_private_default", "simulation_list"):
            self.assertIn(f"`{tool}`", RULE + " " + PRIVATE)

    def test_a_private_or_public_ask_reads_the_reference_then_calls_the_tools(self):
        self.assertIn('Private or public ("make <sim / group> private", "keep my sims private", "make it public"): read '
                      "[`references/private-simulations.md`](references/private-simulations.md), then `simulation_set_public` "
                      "or `simulation_set_private_default`; free, no quote.", RULE)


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
                      "`senpi deploy fork-status <requestId> --json`, every leg.", RULE)
        self.assertLess(RULE.find("--dry-run"), RULE.find("--user-said-yes"))

    def test_a_change_asked_for_on_a_fork_is_said_not_applied(self):
        self.assertIn('"… and change X" is not applied: say so.', RULE)


class DiscoverList(unittest.TestCase):
    """A user asked for the top 10 simulations on Discover; with no route the agent said it could not see Discover
    and listed copy-trading strategies, a live-money product, as "Discover top strategies"."""

    def test_the_description_routes_a_discover_question_here(self):
        self.assertIn('"Fork simulation <id>"; "top simulations on Discover".', HEAD)

    def test_a_discover_question_reads_the_reference_then_calls_the_public_list_never_copy_trading(self):
        self.assertIn("read [`references/discover-list.md`](references/discover-list.md), then `simulation_public_list`; "
                      "never copy-trading strategies.", RULE)

    def test_the_list_rule_sits_before_the_fork_rule(self):
        self.assertLess(RULE.find("simulation_public_list"), RULE.find("--dry-run"))

    def test_the_reference_gets_direction_paging_and_strategy_rows_right(self):
        ref = (REPO / "senpi-strategy-ops" / "references" / "discover-list.md").read_text()
        self.assertIn("`max_drawdown`, where best (smallest drawdown) is `asc`, so its worst is `desc`", ref)
        self.assertIn("`next_cursor`", ref)
        self.assertIn("`median_simulation`", ref)
        self.assertIn("`asset` is case-sensitive", ref)
        self.assertIn("`fork_blocked_reason`", ref)

    def test_a_coin_or_strategy_in_the_question_is_sent_as_a_filter(self):
        ref = (REPO / "senpi-strategy-ops" / "references" / "discover-list.md").read_text()
        self.assertIn("A coin in the question (\"top BTC sims\") is `asset`, a catalog strategy is `strategy`: send them, "
                      "never pick rows out of an unfiltered page yourself.", ref)

    def test_the_reference_carries_the_query_into_every_page(self):
        ref = (REPO / "senpi-strategy-ops" / "references" / "discover-list.md").read_text()
        self.assertIn("call again with the same arguments plus `cursor`", ref)
        self.assertIn("`CURSOR_MISMATCH`", ref)

    def test_private_rows_keep_their_rank_and_are_never_forked(self):
        ref = (REPO / "senpi-strategy-ops" / "references" / "discover-list.md").read_text()
        self.assertIn("Keep its rank and show its owner and results as private, results only.", ref)
        self.assertIn("It has no `id`: never read, quote or fork it.", ref)
        self.assertIn("An `is_you: true` row is the user's own: say so, never offer it as a fork.", ref)

    def test_the_total_is_total_count_never_a_sum_of_the_buckets(self):
        ref = (REPO / "senpi-strategy-ops" / "references" / "discover-list.md").read_text()
        self.assertIn("The total is `total_count` (strategy rows under `group_by` `strategy`).", ref)
        self.assertIn("Never add `traded` and `never_traded` for a total", ref)

    def test_forks_dedupe_legs_quote_partial_starts_and_report_every_leg(self):
        ref = (REPO / "senpi-strategy-ops" / "references" / "discover-list.md").read_text()
        self.assertIn("Two picked rows whose ids share one `legs` list are one fork: keep one.", ref)
        self.assertIn("Say each fork starts on its own, so one can start and use credits while another is refused.", ref)
        self.assertIn("`senpi deploy fork-status <requestId> --json` for each, and report every leg in `rows`", ref)
        self.assertIn("Read `strategy_list {simulation: true}` for the fork before starting it again.", ref)


class TheHeadKeepsBothRules(unittest.TestCase):
    """The box reads 8,000 characters first and a 5.7 follow-up turn replays only a head and a tail, so the
    hard-stop answer must sit in the first read and the Step 0.75 header inside the replayed head."""

    def test_the_hard_stop_answer_is_in_the_first_read(self):
        self.assertLess(RAW.index('"Hard stop?" Yes:'), FIRST_READ)

    def test_step_075_header_is_in_the_replayed_head(self):
        sys.path.insert(0, str(REPO / "tests" / "context_budget"))
        import openclaw_measure
        mode, head, _ = openclaw_measure.replay_57_layout(RAW)
        header = "**Step 0.75 — the walkthrough (REQUIRED before a live deploy's budget question).**"
        self.assertEqual(mode, "head+tail")
        self.assertLessEqual(RAW.index(header) + len(header), head)


class VersionBumped(unittest.TestCase):
    def test_skill_and_readme_versions_agree_and_are_above_dev(self):
        version = re.search(r'^  version: "([0-9.]+)"', RAW, re.M).group(1)
        readme = (OPS.parent / "README.md").read_text()
        self.assertIn(f"| [`senpi-strategy-ops`](senpi-strategy-ops/) | {version} |", readme)
        self.assertGreaterEqual(tuple(map(int, version.split("."))), (3, 37, 1))


if __name__ == "__main__":
    unittest.main()
