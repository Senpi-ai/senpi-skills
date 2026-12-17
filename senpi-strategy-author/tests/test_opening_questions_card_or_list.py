"""The opening questions use the question card when the tool is in the session's tools, a numbered list otherwise."""
# Copyright 2026 Senpi (https://senpi.ai) — Apache-2.0
import os

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL = open(os.path.join(HERE, "..", "SKILL.md"), encoding="utf-8").read()
REF = open(os.path.join(HERE, "..", "references", "opening-questions.md"), encoding="utf-8").read()


def test_skill_covers_both_paths_in_one_passage():
    flat = " ".join(SKILL.split())
    assert "With `ask_user_question` in your tools, ask each through it, one call per question" in flat
    assert "`allow_text: true`" in flat
    assert "without it, ask as a short numbered list" in flat


def test_reference_covers_both_paths():
    flat = " ".join(REF.split())
    assert "**With `ask_user_question` in your tools**" in flat
    assert "`allow_text: true`" in flat
    assert "**Without it**" in flat
    assert "short numbered list" in flat
    assert "## 1. What matters most to you?" in REF
    assert "## 2. How hands-on do you want to be?" in REF


def test_each_of_the_7_decisions_uses_the_card_when_offered():
    flat = " ".join(SKILL.split())
    assert "through `ask_user_question` when it is in your tools, one call per decision, `allow_text: true`," in flat
    assert "at most 6 options: offer the 5 or 6 that fit the idea and leave the rest to the text answer" in flat


def test_the_spec_confirm_uses_the_card_when_offered():
    """The yes to the spec is a choice the user taps when the card is in the session, and deciding every
    choice for them never skips it."""
    flat = " ".join(SKILL.split())
    assert "**Ask for the yes through `ask_user_question` when it is in your tools**, after the replay" in flat
    assert '`question` "Build `<id>` as specced?"' in flat
    assert '`build` "Build it"' in flat
    assert '`change` "Change something"' in flat
    assert "`allow_text: true` (they type the change or their own name); without it, ask in one line of text." in flat
    assert '("decide the rest yourself") skips the questions, never this yes.' in flat
    assert 'get an explicit "yes" (on the card when `ask_user_question` is in your tools' in flat
