"""A long hold carries no clock, with one exception the agent must hear where it decides.

`references/time-cuts-by-horizon.md` keeps one legitimate clock on a long book: a distant timeout as
slot recovery, for a strategy with no close scanner. SKILL.md decision 7 and section 7 of
`creating-a-strategy.md` state the no-clock rule, so they name the exception too. Without it an agent
builds a one-slot, weeks-long thesis with no clock and no close scanner, and a position that neither
locks nor stops holds the only slot for good.
"""
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL = os.path.join(HERE, "..", "SKILL.md")
CREATING = os.path.join(HERE, "..", "references", "creating-a-strategy.md")
HORIZON = os.path.join(HERE, "..", "references", "time-cuts-by-horizon.md")


def _flat(p):
    return " ".join(open(p, encoding="utf-8").read().split())


def test_the_no_clock_rule_names_slot_recovery_wherever_it_is_stated():
    assert "Slot recovery is the one legitimate use on a long book" in _flat(HORIZON)
    for path in (SKILL, CREATING):
        name, text = os.path.basename(path), _flat(path)
        stated = [m.start() for m in re.finditer(r"meant to hold carries (?:no clock|none)", text)]
        assert stated, f"{name} no longer states the no-clock rule in these words: update this test"
        for at in stated:
            nearby = text[at:at + 400]
            assert "slot recovery" in nearby and "close scanner" in nearby, (
                f"{name} says a long hold carries no clock without the slot-recovery exception: "
                f"{nearby[:160]!r}")
    # The ladder check must not call a distant slot-recovery timeout a mismatch.
    assert "a weeks-long thesis on a preset with a clock)" not in _flat(SKILL)
