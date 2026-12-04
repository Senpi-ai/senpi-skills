"""Agents fit the exit to the strategy instead of taking a preset's numbers at face value.

4 Dec 2026: two agents each proposed a strategy on a preset as written. One put a 2% stop on markets
that were moving 5-10% a day, because the skill said "copy a preset, change <=1 field". Replayed on 81
markets, fitting that stop to the markets (5% instead of 2%) cut the worst drawdown from 23% to 6.7%.
The skill now teaches the fit (references/fitting-the-exit.md) where the agent picks the exit.
"""
import os

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL = os.path.join(HERE, "..", "SKILL.md")
REF = os.path.join(HERE, "..", "references", "fitting-the-exit.md")


def _flat(p):
    return " ".join(open(p, encoding="utf-8").read().split())


def test_no_rule_tells_agents_to_keep_a_preset_unchanged():
    body = _flat(SKILL)
    assert "change ≤1 field" not in body
    assert "Never hand-roll stops — copy a preset" not in body
    refs = os.path.join(HERE, "..", "references")
    for name in ("creating-a-strategy.md", "dsl-configuration.md"):
        text = _flat(os.path.join(refs, name))
        assert "change at most one field" not in text, name
        assert "block verbatim" not in text, name
        assert "fitting-the-exit.md" in text, name


def test_the_exit_decision_teaches_the_fit():
    body = _flat(SKILL)
    d7 = body.split("7. **Exit & Risk", 1)[1].split("## After the 7", 1)[0]
    for needle in ("A preset is a shape, not an answer", "max_loss_pct ÷ stop distance",
                   "per signal when the markets move differently", "references/fitting-the-exit.md"):
        assert needle in d7, needle


def test_the_reference_carries_the_method_and_the_numbers():
    ref = _flat(REF)
    for needle in ("leverage = max_loss_pct ÷ stop distance", "emit a whole-number `leverage` on each signal",
                   "round DOWN to a whole number inside that range", "runtime raises anything under 1× to 1×",
                   "Never let the runtime move the stop inside the idea", "WITHDRAWABLE balance at that moment",
                   "Test the fit before you call it fitted", "Never invent a field"):
        assert needle in ref, needle
