#!/usr/bin/env python3
"""The AI-credits rules are resident in senpi-account-status/SKILL.md — the meter is explained, never
read, while the plan catalog IS published and the end of the free-credit milestones is stated — tiers
carry no benefit and are never brought up, the router can find the credits and tier questions from
the frontmatter, the shape the skill documents is the shape the engine returns, and the version the
README advertises is the version the skill carries."""
# Copyright 2026 Senpi (https://senpi.ai) — Apache-2.0
import json
import re
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SKILL = REPO / "senpi-account-status" / "SKILL.md"
NOTES = REPO / "senpi-account-status" / "references" / "presentation-notes.md"
FIXTURE = REPO / "senpi-account-status" / "tests" / "fixtures" / "status_fixture.json"
README = REPO / "README.md"
SECTION = "## AI credits — the usage meter"
PLANS = "## Plans & free credits"
RULES = "## Golden rules"
FREE_CREDITS = "**Free credits"


def _split(path):
    """(frontmatter, body) — the body is everything after the closing `---`."""
    text = path.read_text(encoding="utf-8")
    m = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    return (m.group(1), text[m.end():]) if m else ("", text)


def _flat(text):
    """Prose needles must survive a re-wrap: collapse every run of whitespace to one space."""
    return re.sub(r"\s+", " ", text)


def _section(body, heading=SECTION):
    start = body.find(heading)
    assert start >= 0, f"SKILL.md lost its {heading!r} section"
    rest = body[start + len(heading):]
    end = rest.find("\n## ")
    return rest if end < 0 else rest[:end]


def _free_credits(body):
    """The free-credits paragraph: from its bold lead-in to the end of the Plans section."""
    plans = _section(body, PLANS)
    start = plans.find(FREE_CREDITS)
    assert start >= 0, "the Plans section lost its free-credits paragraph"
    return plans[start:]


class PlanFieldOnlyWhenLimitsComeFromAPlan(unittest.TestCase):
    def test_the_limits_section_says_plan_is_present_only_for_a_plan_source(self):
        section = _flat(_section(_split(SKILL)[1], "## Strategy limits"))
        for needle in (
            "`limits.plan` is present only when the limits come from a plan (`source: \"plan\"`); "
            "never infer the user's subscription from `limits`.",
            "A `0%` fee means a paid plan or credits; name no plan you didn't read.",
        ):
            self.assertIn(needle, section, needle)


class CreditsAreTheUsageMeter(unittest.TestCase):
    def test_the_section_and_its_rules_are_in_the_body(self):
        body = _flat(_split(SKILL)[1])
        self.assertIn(SECTION, body)
        for needle in (
            "I can't read your balance from here",
            "the whole conversation is re-sent each turn",
            "cannot be traded, withdrawn, deposited into a strategy, or moved anywhere",
            '"chatting is free"',
            "depends on your plan",
        ):
            self.assertIn(needle, body, needle)

    def test_the_never_say_column_carries_the_four_failure_modes(self):
        section = _flat(_section(_split(SKILL)[1]))
        self.assertIn("| Say | Never say |", section)
        for needle in (
            '"chatting is free"',
            "plan size you did not read",
            "tradable or withdrawable",
            "Blaming a shrinking meter on trading losses",
        ):
            self.assertIn(needle, section, needle)

    def test_a_strategy_question_and_any_language_land_on_the_meter(self):
        # "credits" asked about a strategy, or in another language, is still the AI-credit meter: the
        # runtime ticks without a model call, the agent's own crons are what spend, and an unclear
        # "credits" is asked about rather than read as funding or leverage
        section = _flat(_section(_split(SKILL)[1]))
        for needle in (
            "ticks without a model call",
            "decision_mode: llm",
            "each firing is a full model call",
            "does my strategy use credits?",
            "in any language",
            "unless the user says leverage, a loan or funding",
            "a wallet or strategy balance offered as proof about credits",
        ):
            self.assertIn(needle, section, needle)
        self.assertIn("does my strategy use credits?", _flat(_split(SKILL)[0]))

    def test_no_plan_size_or_dollar_amount_in_the_section(self):
        # plan sizes change; the text says "depends on your plan" and never carries a figure
        section = _flat(_section(_split(SKILL)[1]))
        self.assertNotIn("$", section)
        self.assertIsNone(re.search(r"\b\d[\d,]*\s*credits\b", section), "a plan size crept in")

    def test_the_router_can_find_the_credits_questions(self):
        frontmatter = _split(SKILL)[0]
        desc = re.search(r"description: >-\n((?:  .*(?:\n|$))+)", frontmatter).group(1)
        for needle in ("credits", "meter", "bubble"):
            self.assertIn(needle, desc, needle)

    def test_readme_row_matches_the_skill_version(self):
        if not README.is_file():
            self.skipTest("README not present (installed skill layout)")
        version = re.search(r'version: "([0-9.]+)"', SKILL.read_text(encoding="utf-8")).group(1)
        self.assertIn(f"| [`senpi-account-status`](senpi-account-status/) | {version} |",
                      README.read_text(encoding="utf-8"))


class PlansAndFreeCreditsArePublished(unittest.TestCase):
    """The catalog is the half of this that IS quotable — a user asking what a plan costs gets the
    table, not a shrug at the meter. The figures come from the subscription card, so the rules that
    survive a price change (no rollover, instant upgrade, the user's own page wins) matter as much
    as the numbers."""

    def test_the_three_open_plans_and_the_cycle_rules_are_in_the_table(self):
        section = _flat(_section(_split(SKILL)[1], PLANS))
        for plan in ("Pro (default)", "Advanced", "Quant"):
            self.assertIn(plan, section, plan)
        for needle in (
            "Every plan includes every model",
            "no rollover, no overage",
            "Upgrading is instant",
            "takes effect at the next renewal",
            "Payment is web only",
        ):
            self.assertIn(needle, section, needle)

    def test_the_plan_table_carries_the_published_prices(self):
        # the figures are the point of the section: an agent is told to quote this table, so a price
        # that drifts is quoted at the user. A plan's credits are not in it: they come from the
        # subscription page, in credits, never as a dollar amount.
        section = _section(_split(SKILL)[1], PLANS)
        for row in (
            "| Plan | Price | Points per $1 volume | Running at once | New strategies per cycle |",
            "| Pro (default) | $50 | 1.5 | 10 | 40 |",
            "| Advanced | $100 | 2 | 25 | 100 |",
            "| Quant | $200 | 3 | no limit | no limit |",
        ):
            self.assertIn(row, section, row)
        self.assertIn("quote them only from the subscription page", _flat(section))

    def test_no_dollar_amount_of_credit_anywhere(self):
        text = _flat(SKILL.read_text(encoding="utf-8"))
        for stale in re.findall(r"\$\d+ (?:\(\+\d+%\) )?credits?|\| \$\d+ \(\+\d+%\) \|", text):
            self.fail(f"a dollar amount of credit: {stale!r}")
        self.assertNotIn("$25 credits", text)

    def test_starter_is_closed_to_new_subscribers_not_offered(self):
        # Starter ($25) is closed to new subscribers: the table offers only open plans, and one
        # sentence keeps the agent right for a user who already holds it. Same sentence as the MCP
        # overview resource's plan table; the two are copies.
        section = _section(_split(SKILL)[1], PLANS)
        rows = [line for line in section.splitlines() if line.startswith("|")]
        self.assertEqual(
            [r.split("|")[1].strip() for r in rows[2:]],
            ["Pro (default)", "Advanced", "Quant"],
        )
        self.assertNotIn("$25 |", section)
        self.assertIn(
            "Starter ($25 a month, 1 point per $1 volume, 3 running at once, 8 new per cycle) "
            "is closed to new subscribers; people already on it keep it and can upgrade, but cannot "
            "return to it after leaving.",
            _flat(section),
        )

    def test_the_zero_fee_lists_name_starter_for_holders_only(self):
        # a Starter holder is still on a paid plan and pays no Senpi fee, so the fee rule keeps them,
        # but only as people already on it, never as a plan to pick
        for path in (SKILL, REPO / "senpi-improve-trades" / "SKILL.md"):
            text = _flat(path.read_text(encoding="utf-8"))
            self.assertNotIn("(Starter, Pro, Advanced, Quant)", text, path)
            self.assertIn("(Pro, Advanced, Quant, and Starter for people already on it)", text, path)
        if README.is_file():
            self.assertNotIn("Starter/Pro/Advanced/Quant", README.read_text(encoding="utf-8"))

    def test_the_trial_figure_stays_unpublished(self):
        # plan prices are fixed and quotable; the trial grant has moved more than once, so the
        # catalog may carry every plan number and still no trial number
        section = _flat(_section(_split(SKILL)[1], PLANS))
        self.assertIn("Never quote a trial credit figure", section)
        self.assertIn("open positions are NOT auto-closed", section)
        self.assertIn("expires **14 days", section)   # the one trial number that IS published

    def test_a_lapsed_plan_pauses_the_strategies_too(self):
        # "a running strategy uses no credits" was read as "a strategy needs no plan": agents told
        # users no subscription was needed, and the strategies stopped when the trial ended
        section = _flat(_section(_split(SKILL)[1], PLANS))
        for needle in (
            "A lapsed plan pauses everything, not just chat",
            "a renewal payment fails and the plan ends",
            "every strategy on it stops",
            "a stop-loss already resting on the exchange still triggers",
            "never tell them a subscription is not needed",
        ):
            self.assertIn(needle, section, needle)
        self.assertIn('"no subscription is needed"', _flat(_section(_split(SKILL)[1])))  # Never say
        self.assertIn("what happens when my trial ends?", _flat(_split(SKILL)[0]))  # the router finds it

    def test_running_out_of_credits_stops_chat_and_simulations_not_the_agent(self):
        # at zero credits AI chat stops and simulations pause; on an active plan the agent and its live
        # strategies keep running
        text = _flat(_split(SKILL)[1]).lower()
        for stale in (
            "also stops the agent",
            "strategies that run on the agent stop",
            "running out of credits stops the strategies",
            "no stop moves",
            "running out of credits does not stop a live strategy.",
        ):
            self.assertNotIn(stale, text, stale)
        for needle in (
            "at 100% ai chat and simulations stop",
            "on an active plan your agent and strategies keep trading",
            "top up or upgrade to restart ai chat now, or wait for renewal on <date>",
            "ratchet stops run on senpi's backend, so they keep trailing even while the agent is paused",
            "paused simulations stay paused until the user resumes them",
            "when `credits.remaining` is 0",
        ):
            self.assertIn(needle, text, needle)

    def test_the_keep_trading_assurance_is_only_for_an_active_plan(self):
        # an account with no plan that runs out of bought credits lapses: the agent and its strategies
        # pause. The engine cannot see the plan, so the agent never promises trading from a balance alone
        text = _flat(_split(SKILL)[1]).lower()
        for needle in (
            "what happens to the agent depends on the plan, which you cannot see",
            "without a plan (pay as you go), running out pauses the agent and its strategies",
            "never promise that strategies keep trading from the balance alone",
            "without a plan, your agent and strategies pause until you buy credits or subscribe",
            "running out of credits does not stop a live strategy on an active plan",
        ):
            self.assertIn(needle, text, needle)
        self.assertNotIn("\"at 100% ai chat and simulations stop. your agent and strategies keep trading", text)
        self.assertIn("**on an active plan, out of credits stops chat and simulations, not the agent.**", text)

    def test_a_lapse_is_paused_only_once_the_credits_are_gone(self):
        # a lapsed plan with credits left stays entitled; the pause comes when they run out
        text = _flat(_split(SKILL)[1]).lower()
        for needle in (
            "and no credits are left, senpi pauses the agent",
            "the agent needs an active plan or credits left",
            "subscribing, buying credits, a successful renewal or an upgrade brings the agent",
        ):
            self.assertIn(needle, text, needle)

    def test_the_balance_rule_is_written_once(self):
        body = _flat(_split(SKILL)[1])
        self.assertEqual(body.count("answer with `credits.remaining` as a number of credits"), 1)
        self.assertNotIn("the balance is read", body)
        self.assertNotIn('question runs the engine and answers from `credits`', body)

    def test_credits_are_answered_in_credits_from_the_engine(self):
        section = _flat(_section(_split(SKILL)[1]))
        for needle in (
            "answer with `credits.remaining` as a number of credits",
            "the time left when `hours_left` is present",
            "Never convert it to dollars",
            "When `credits.available` is false",
            "never invent a number",
            "Credits also pay for running Hypersims",
        ):
            self.assertIn(needle, section, needle)
        self.assertNotIn("You cannot read the balance", section)
        self.assertIn("how many credits do I have?", _flat(_split(SKILL)[0]))

    def test_no_dollar_framing_or_plan_capacity_and_top_ups_exist(self):
        body = _flat(_split(SKILL)[1] + _split(SKILL)[0]).lower()
        for stale in ("plan capacity", "$1 of credit", "no top-ups", "never read"):
            self.assertNotIn(stale, body, stale)
        plans = _flat(_section(_split(SKILL)[1], PLANS))
        self.assertIn("Credits can also be bought on the subscription page", plans)
        self.assertIn("quote packs only from that page", plans)


class FreeCreditMilestonesHaveEnded(unittest.TestCase):
    """2026-10-26: every free-credit milestone ended, the $15 subscribe bonus included, and the
    "Unlock Free AI Credits" card shows nothing. A table left in the skill is a promise of credit the
    user never gets."""

    def test_every_milestone_is_named_as_ended(self):
        free = _flat(_free_credits(_split(SKILL)[1]))
        for needle in (
            "milestones ended on 2026-10-26",
            "your first strategy, funding a wallet, the trading-volume ladder and the "
            "first-subscription bonus",
            "None of them pays any more",
            'the "Unlock Free AI Credits" card shows nothing',
            'Its "Deploy your agent" row went with it',
            "was never a milestone",
        ):
            self.assertIn(needle, free, needle)

    def test_earned_credit_stays_and_the_trial_credit_still_activates_on_deploy(self):
        free = _flat(_free_credits(_split(SKILL)[1]))
        for needle in (
            "Milestone credit already earned stays until the next renewal",
            "The trial credit still activates when the user deploys their agent",
        ):
            self.assertIn(needle, free, needle)

    def test_the_paragraph_publishes_no_ladder_and_no_dollar_figure(self):
        free = _free_credits(_split(SKILL)[1])
        self.assertNotIn("|", free, "a milestone table is back")
        self.assertNotIn("$", free, "a milestone amount is back")

    def test_no_milestone_is_offered_anywhere_in_the_skill(self):
        body = _flat(_split(SKILL)[1])
        for stale in ("Subscribe to a plan", "Launch your first strategy", "Not retroactive",
                      "across 2 milestones", "Milestone | Free credits",
                      "never lands in Balances as USDC"):
            self.assertNotIn(stale, body, stale)

    def test_the_router_still_finds_the_milestone_and_free_credit_questions(self):
        desc = _flat(_split(SKILL)[0])
        for needle in ("where are my milestone credits?", "how do I get free credits?"):
            self.assertIn(needle, desc, needle)


class TheFeeFollowsThePlan(unittest.TestCase):
    """From 2026-10-26 a paid plan pays no Senpi trading fee. The skill states no nonzero Senpi fee
    anywhere: for any other account the agent quotes the fee the engine returns, never a rate from
    memory."""

    def test_the_catalog_states_the_paid_plan_fee(self):
        section = _flat(_section(_split(SKILL)[1], PLANS))
        for needle in (
            "No Senpi trading fee on any paid plan",
            "only Hyperliquid's own exchange fees",
            "quote its own `fee.pct` from the engine",
        ):
            self.assertIn(needle, section, needle)
        self.assertNotIn("start at 0.05% on every plan", section)

    def test_no_nonzero_senpi_fee_is_quoted(self):
        for path in (SKILL, NOTES):
            text = path.read_text(encoding="utf-8")
            for rate in ("0.025%", "0.03%", "0.05%"):
                self.assertNotIn(rate, text, f"{path.name} quotes {rate}")

    def test_the_standing_answer_quotes_the_fee_the_data_returns(self):
        body = _flat(_split(SKILL)[1])
        self.assertIn("Quote `fee.pct` as returned.", body)
        self.assertNotIn("the flat free rate without one", body)
        self.assertIn("the Senpi trading fee (none on a paid plan or while the account holds credits)",
                      _flat(_split(SKILL)[0]))

    def test_a_fee_the_backend_could_not_read_is_never_said_as_zero(self):
        body = _flat(_split(SKILL)[1])
        self.assertIn("`null` when the backend could not read it: say the fee could not be read right now, "
                      "never `0%` and never a rate.", body)

    def test_the_presentation_notes_quote_the_same_field(self):
        notes = _flat(NOTES.read_text(encoding="utf-8"))
        self.assertIn("Quote `fee.pct` as returned", notes)

    # "Never state a rate from memory" made agents refuse to give the published no-plan fee at all.
    def test_the_no_plan_fee_is_quoted_from_the_senpi_mcp(self):
        body = _flat(_split(SKILL)[1])
        notes = _flat(NOTES.read_text(encoding="utf-8"))
        rule = "quote the flat fee in the Senpi MCP's fee rule"
        for name, text in (("rules", _flat(_section(_split(SKILL)[1], RULES))),
                           ("plans", _flat(_section(_split(SKILL)[1], PLANS))), ("notes", notes)):
            self.assertIn(rule, text, name)
        self.assertNotIn("never state a rate from memory", body)
        self.assertIn("in the same reply, never an offer to look it up", _flat(_section(_split(SKILL)[1], PLANS)))
        self.assertNotIn("tenths of a bp", body)


class ReferralsPayAShareOfSpend(unittest.TestCase):
    """Referrals pay 15% of a referred friend's monthly Senpi spend for their first 12 months (the
    senpi.ai/referrals program), not a share of the builder fee, and they do earn: the interim
    "referrals earn nothing new" line is gone."""

    def test_the_catalog_states_the_referral_share(self):
        section = _flat(_section(_split(SKILL)[1], PLANS))
        for needle in (
            "Referrals pay 15% of a referred friend's monthly Senpi spend, for their first 12 months",
            "not from their trading",
            "$15 a month × 12 months = $180",
            # Payout is TBD: without this the agent falls back on the old daily-USDC payout.
            "How and when the share is paid out is not announced yet: if asked, say so, and never "
            "describe a payout schedule, token or threshold for it.",
        ):
            self.assertIn(needle, section, needle)

    def test_no_file_says_referrals_earn_nothing(self):
        for path in (SKILL, NOTES):
            text = _flat(path.read_text(encoding="utf-8"))
            self.assertNotIn("earn nothing", text, path.name)
            self.assertNotIn("builder fee on referred", text, path.name)

    def test_the_router_finds_the_referral_question(self):
        self.assertIn("how do referrals work?", _flat(_split(SKILL)[0]))


class TiersCarryNoBenefit(unittest.TestCase):
    """Loyalty tiers carry no benefit for now. The agent does not bring them up, never suggests
    reaching one, and answers a question about one with a single sentence."""

    TIER_WORDS = ("loyalty", "next_tier", "points_to_next", "fee_discount_pct", "get_loyalty_tiers",
                  "maintenance", "demoted", "previous_tier", "Mandatory closing",
                  "break down what it takes", "Bronze", "Legend")

    def test_the_rule_is_a_golden_rule(self):
        rules = _flat(_section(_split(SKILL)[1], RULES))
        for needle in (
            "Tiers carry no benefit right now: no fee change, nothing unlocked.",
            "Do not bring tiers up.",
            "Never suggest reaching, keeping or regaining a tier",
            "never close with a next-tier offer",
            "say tiers carry no benefit right now",
            "Points still accrue at the plan multiplier and still set leaderboard rank.",
        ):
            self.assertIn(needle, rules, needle)

    def test_a_standing_answer_is_points_rank_the_fee_and_referral(self):
        notes = _flat(NOTES.read_text(encoding="utf-8"))
        self.assertIn("A standing answer is points, rank, the fee and referral", notes)
        self.assertIn("never a closing offer about one", notes)

    def test_neither_file_still_carries_the_tier_story(self):
        for path in (SKILL, NOTES):
            text = _flat(path.read_text(encoding="utf-8")).lower()
            for word in self.TIER_WORDS:
                self.assertNotIn(word.lower(), text, f"{path.name}: {word}")
            self.assertNotIn("next tier", text, f"{path.name}: next tier")

    def test_only_the_golden_rule_mentions_a_tier(self):
        body = _split(SKILL)[1]
        rest = body.replace(_section(body, RULES), "")
        self.assertEqual([line for line in rest.splitlines() if "tier" in line.lower()], [])

    def test_the_router_still_finds_the_tier_questions(self):
        desc = _flat(_split(SKILL)[0])
        for needle in ("what's my rank/tier?", "where did my tier go?"):
            self.assertIn(needle, desc, needle)


class StrategyLimitsComeFromTheEngine(unittest.TestCase):
    """2026-10-29: the engine reads MCP `strategy_get_limits`, so the skill answers "what are my limits"
    with the user's own plan, usage and reset time. Plan limits change and some accounts have none
    (grandfathered, override), so a number from memory is wrong for someone; the section says where every
    figure comes from and what a null means."""

    LIMITS = "## Strategy limits"

    def _limits(self):
        return _flat(_section(_split(SKILL)[1], self.LIMITS))

    def test_the_section_reads_the_engines_limits(self):
        section = self._limits()
        for needle in (
            "`limits` is MCP `strategy_get_limits`",
            "When a limit is enforced, lead with `limits.summary`",
            "`running` of `maxRunning`",
            "`starts` of `maxStarts` new this cycle",
            "`startsResetAt`",
            "Their own usage and limits come from this live read, never from memory",
            "Another plan's limits are a catalog question: quote the \"Plans & free credits\" table as written",
        ):
            self.assertIn(needle, section, needle)

    def test_unlimited_accounts_say_no_limits(self):
        section = self._limits()
        for needle in (
            "A `null` limit is no limit, never 0",
            '`source: "grandfathered"`',
            "their account predates strategy limits, so none apply",
            'Both limits `null` (some `source: "override"` accounts): no limits apply to their account',
            'the card says "no strategy limits apply" at most',
            "`enforced: false`",
            "not enforced right now",
            "Leave limits off the card and do not raise them; when asked, say limits are not enforced right now",
        ):
            self.assertIn(needle, section, needle)

    def test_the_standing_card_shows_limits_only_when_one_is_enforced(self):
        card = _flat(_section(_split(SKILL)[1], "## Output contract"))
        for needle in (
            "**Strategy limits** — only when a limit is enforced: `limits.summary`, usage and the reset time",
            'No limits apply (grandfathered, or both limits `null`): one line at most, "no strategy limits apply"',
            "`enforced: false` or `limits: {}`: leave it off",
            "Full detail only when asked",
        ):
            self.assertIn(needle, card, needle)

    def test_the_counting_rules_are_stated(self):
        section = self._limits()
        for needle in (
            "every wallet is one strategy",
            "a PAUSED strategy counts as running",
            "closing frees a running slot, never a start",
            "only a strategy that ends FAILED uses no start",
            "the browser extension's own wallet never counts",
        ):
            self.assertIn(needle, section, needle)

    def test_an_unread_limit_is_said_never_guessed(self):
        section = self._limits()
        for needle in (
            "`limits: {}` with a `strategy_get_limits failed` warning",
            "Leave limits off the card and say nothing about it unless the user asked about their limits",
            "If they did, run the engine once more at most (not when the warning says `NOT_FOUND`)",
            "say their limits couldn't be read right now",
            "Deploys never wait on this read: the runtime and strategy-manager still enforce the limits",
        ):
            self.assertIn(needle, section, needle)

    def test_no_limit_figure_is_written_down(self):
        self.assertIsNone(re.search(r"\b\d+ (running|new) strateg", self._limits()))

    def test_the_plan_is_no_longer_called_invisible(self):
        plans = _flat(_section(_split(SKILL)[1], PLANS))
        self.assertNotIn("You cannot see the user's plan, trial or renewal dates", plans)
        for needle in (
            "`limits.plan` is present only when the limits come from a plan",
            'its absence says nothing: never conclude "no plan" from `limits`',
            '`source: "trial"` means a trial; `limits: {}` means the read failed',
            "You cannot see trial or renewal dates",
        ):
            self.assertIn(needle, plans, needle)

    def test_the_router_finds_the_limits_questions(self):
        front = _flat(_split(SKILL)[0])
        self.assertIn('"what are my strategy limits?"', front)
        self.assertIn('"when can I start a new strategy?"', front)
        self.assertIn('"what are the strategy limits on the paid plans?"', front)


class PlanLimitsAreCatalogFacts(unittest.TestCase):
    """2026-11-04: asked "what are the strategy limits on the paid plans", the agent refused because the
    plan table had no limit columns, then called a trial a "Pro trial" and its allowance "per 30-day
    billing cycle" with the reset 14 days out. The table now carries the limits, a trial is a free
    trial, and a trial's window is the trial."""

    def _plans(self):
        return _flat(_section(_split(SKILL)[1], PLANS))

    def _limits(self):
        return _flat(_section(_split(SKILL)[1], "## Strategy limits"))

    def test_the_free_trial_line_and_the_prelimit_accounts_sentence(self):
        plans = self._plans()
        for needle in (
            "Free trial: 1 running at once, 3 new strategies during the 14-day trial.",
            'Accounts that predate strategy limits (`source: "grandfathered"`) have none on any plan, '
            "and the user's own `limits` read always wins for them.",
        ):
            self.assertIn(needle, plans, needle)

    def test_other_plans_limits_are_answered_from_the_table_not_refused(self):
        limits = self._limits()
        for needle in (
            '**"What are the limits on Pro / the paid plans?"** is a catalog question: answer from that '
            "table, no engine run.",
            "Their own limits or usage",
            "never a number of your own",
        ):
            self.assertIn(needle, limits, needle)
        catalog = _flat(_section(_split(SKILL)[1]))
        self.assertIn("what are the strategy limits on the paid plans\" are **catalog** questions", catalog)

    def test_a_trial_is_a_free_trial_never_a_plan_trial(self):
        limits = self._limits()
        for needle in (
            'A free trial** is a `source: "trial"` read. Call it the **free trial**, never "Pro trial" or '
            '"<plan> trial", and never pair it with a plan name ("Free trial — Pro plan", "trial of Pro"). '
            'When quoting `summary`, say "free trial".',
        ):
            self.assertIn(needle, limits, needle)
        self.assertIn('Always "free trial", never "Pro trial" or a plan beside it.', self._plans())

    def test_a_trials_allowance_covers_the_trial_not_a_cycle(self):
        self.assertIn(
            "Its new-strategy allowance covers the 14-day trial, never a \"per billing cycle\" or 30-day "
            "count, and `startsResetAt` is when the trial ends, not a reset.",
            self._limits(),
        )

    def test_no_skill_text_calls_the_trial_by_a_plan_name(self):
        for path in REPO.glob("*/SKILL.md"):
            text = _flat(path.read_text(encoding="utf-8"))
            for hit in re.findall(r"[^.]*\b(?:Pro|Advanced|Quant|Starter) trial\b[^.]*", text):
                self.assertRegex(hit, r"never|Never", f"{path.parent.name}: {hit.strip()}")


class TheSkillDocumentsTheEnginesOutput(unittest.TestCase):
    """The agent reads the shape from SKILL.md and the values from status.py. When the two drift, it
    narrates fields that are not there."""

    def _engine_output(self):
        scripts = str(REPO / "senpi-account-status" / "scripts")
        if scripts not in sys.path:
            sys.path.insert(0, scripts)
        import status
        return status.run(status._FixtureClient(json.loads(FIXTURE.read_text(encoding="utf-8"))))

    def test_the_documented_sections_are_the_returned_sections_in_order(self):
        documented = re.search(r"Returns `\{([^}]*)\}`", _split(SKILL)[1]).group(1)
        self.assertEqual(documented.split(", "), list(self._engine_output()))

    def test_the_documented_credits_fields_are_the_returned_ones(self):
        body = _split(SKILL)[1]
        documented = re.search(r"- `credits` — ([^\n]*(?:\n  [^\n]*)*)", body).group(1)
        fields = re.findall(r"`(\w+)`", documented)
        out = self._engine_output()["credits"]
        self.assertEqual([f for f in fields if f in out], list(out))

    def test_the_documented_fee_and_points_fields_are_the_returned_ones(self):
        body = _split(SKILL)[1]
        out = self._engine_output()
        fee = re.search(r"- `fee` — `(\w+)` \+ `(\w+)`", body)
        self.assertEqual(list(fee.groups()), list(out["fee"]))
        points = re.search(r"- `points` — ([^\n]*(?:\n  [^\n]*)*)", body).group(1)
        documented = re.findall(r"`(\w+)`", points)
        self.assertEqual([f for f in out["points"] if f != "found"], documented)


if __name__ == "__main__":
    unittest.main()
