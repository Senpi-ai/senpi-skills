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
    assert "**After the replay and the exit preview, ask for the yes through `ask_user_question` when it is in your tools**" in flat
    assert '`question` "Build `<id>` as specced?"' in flat
    assert '`build` "Build it" (description "Write and test it")' in flat
    assert '`change` "Change something" (description "Tell me what to change")' in flat
    assert "`allow_text: true` (they type the change or their own name); without it, ask in one line of text and end your turn." in flat
    assert ('A user who leaves every choice to you ("decide the rest yourself", "decide everything") '
            "skips the 7 questions, never this yes.") in flat
    assert 'get an explicit "yes" (on the card when `ask_user_question` is in your tools' in flat


def test_nothing_pushes_past_the_spec_yes():
    """'You pick' and 'keep moving' read as permission to build without the yes (dev, 12-16: the agent
    built and validated a package nobody confirmed)."""
    flat = " ".join(SKILL.split())
    assert "then replay the spec and get the yes before you build." in flat
    assert "keep moving, except step 1: after the replay, wait for the yes." in flat
    confirm = flat[flat.index("1. **Confirm the spec.**"):flat.index("2. **Scaffold.**")]
    assert confirm.index("EXIT PREVIEW") < confirm.index("ask for the yes through `ask_user_question`")
