"""Each fixed closing offer goes on the question card when the app offers ask_user_question, and stays
the same text everywhere else (old app builds, agent MCP sessions), so no surface loses its closer."""
# Copyright 2026 Senpi (https://senpi.ai) — Apache-2.0
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent


def _flat(name):
    return " ".join((REPO / name / "SKILL.md").read_text(encoding="utf-8").split())


CLOSERS = [
    (
        "senpi-smart-money",
        ['`question` "What next?"', '`positions` "Check my positions against smart money"',
         '`strategy` "Set up a strategy on this"', '`mirror` "Find a trader to mirror"'],
        "**Without it**, write it out verbatim:",
        "> **3. Want me to find one of these smart-money traders to mirror directly?**",
    ),
    (
        "senpi-market-pulse",
        ['`question` "What do you want to do next?"', '`signals_sweep` "Full Senpi Signals sweep"',
         '`positions` "Check my positions"', '`plan_strategy` "Plan a strategy"'],
        "**Without it**, print it exactly like this, the heading bold and the three items numbered:",
        "> 1. Want the full Senpi Signals sweep?",
    ),
    (
        "senpi-trader-research",
        ['`question` "What next?"', '`mirror` "Set up the mirror"', '`explore` "Explore first"'],
        "**Without it**, end with these two as a real numbered list",
        "> 1. **Set up the mirror**",
    ),
]


@pytest.mark.parametrize("skill,card,fallback,text", CLOSERS, ids=[c[0] for c in CLOSERS])
def test_closer_uses_the_card_when_offered_and_keeps_its_text_otherwise(skill, card, fallback, text):
    flat = _flat(skill)
    assert "ask_user_question" in flat
    assert "do not also write" in flat
    for fragment in card:
        assert fragment in flat, fragment
    assert "`allow_text: true`" in flat
    assert fallback in flat
    assert text in flat
    assert flat.index(card[0]) < flat.index(fallback) < flat.index(text)


def test_portfolio_ctas_go_on_one_card_in_mandatory_closing_and_its_contract_copy():
    """Portfolio sits at its 56,000-char ceiling, so its card rule is one sentence in "Mandatory
    closing" (the CTA block output-contract.md repeats word for word), right before the text CTAs."""
    rule = "With `ask_user_question` in your tools, ask both CTAs on one card (`allow_text: true`); else as text:"
    for path in ("senpi-portfolio/SKILL.md", "senpi-portfolio/references/output-contract.md"):
        flat = " ".join((REPO / path).read_text(encoding="utf-8").split())
        block = flat[flat.index("Then the two CTAs. CTA 1 and CTA 2 are about managed wallets only"):]
        assert rule in block, path
        assert block.index(rule) < block.index("> **1. Want me to rebalance or adjust any of these positions?**")
