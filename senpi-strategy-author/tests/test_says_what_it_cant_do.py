"""The agent says what a strategy can't do before it designs around it, and says it in the user's words.

Both rules sit where a follow-up turn still sees them: OpenClaw 5.7 replays only the head and the tail of
a SKILL.md this long (tests/context_budget/openclaw_measure.replay_57). The rule that an import-stage run
is not the gate was already in that head, and adding text above it must not push it out. What happens
today and what to offer instead live in a reference, one read away.
"""
# Copyright 2026 Senpi (https://senpi.ai) — Apache-2.0
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL = os.path.join(HERE, "..", "SKILL.md")
REFS = os.path.join(HERE, "..", "references")
sys.path.insert(0, os.path.join(HERE, "..", "..", "tests", "context_budget"))
import openclaw_measure as om  # noqa: E402


def _flat(path):
    return " ".join(open(path, encoding="utf-8").read().split())


def test_the_replayed_head_carries_the_voice_and_the_limits():
    replayed = om.replay_57(open(SKILL, encoding="utf-8").read())
    head = " ".join(replayed.split("[... middle content omitted")[0].split())
    for needle in ("Speak as the user's Senpi agent, in plain words",
                   "Say what a strategy can't do yet before you design around it",
                   "references/what-a-strategy-cant-do-yet.md",
                   "`--stage import` is NOT the gate",
                   "it takes no `--stage` flag"):
        assert needle in head, needle


def test_the_reference_says_what_happens_and_what_to_offer():
    page = _flat(os.path.join(REFS, "what-a-strategy-cant-do-yet.md"))
    for needle in ("one position per asset", "position_already_exists", "`slots` counts positions on different assets",
                   "Every exit closes the whole position", "Leverage is set once",
                   "One full-size entry", "Leverage chosen on each entry", "The closest full-close ladder",
                   "`lock_hw_pct: 0` puts the stop at entry"):
        assert needle in page, needle


def test_the_users_word_beats_the_clock():
    d7 = _flat(SKILL).split("7. **Exit & Risk", 1)[1].split("## After the 7", 1)[0]
    assert "The user's word beats the clock" in d7
    assert "The user's word beats the clock" in _flat(os.path.join(REFS, "time-cuts-by-horizon.md"))


def test_the_references_carry_the_recipes():
    fit = _flat(os.path.join(REFS, "fitting-the-exit.md"))
    for needle in ("First read the market now", "A stop distance that changes per trade",
                   "`trigger_pct: 2 × max_loss_pct` is 2R", "offer the lock that clears it"):
        assert needle in fit, needle
    assert "No `lock_hw_pct` is 0" not in fit
    depth = _flat(os.path.join(REFS, "signal-data-does-not-bind.md"))
    assert "A level that moves per entry is set through the signal's leverage" in depth
    assert "cannot be expressed this way at all" not in depth
    assert "It has to change what the strategy does" in _flat(os.path.join(REFS, "variations.md"))
