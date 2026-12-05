"""Agents fit the exit to the strategy instead of taking a preset's numbers at face value.

4 Dec 2026: two agents each proposed a strategy on a preset as written. One put a 2% stop on markets
that were moving 5-10% a day, because the skill said "copy a preset, change <=1 field". Replayed on 59
markets, fitting that stop to the markets (5% instead of 2%) cut the worst closed-trade drawdown from
23% to 6%.
The skill now teaches the fit (references/fitting-the-exit.md) where the agent picks the exit.
"""
import os

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL = os.path.join(HERE, "..", "SKILL.md")
REF = os.path.join(HERE, "..", "references", "fitting-the-exit.md")
REFS = os.path.join(HERE, "..", "references")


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


def test_the_example_follows_the_rule_above_it():
    """4 Dec review: the example rounded 1.6x UP to 2x right under "round DOWN"."""
    ref = _flat(REF)
    assert "Round down to 1×: the stop is now 8% from entry, beyond the 5% level" in ref
    assert "set `max_loss_pct: 5` at 1× and size from 5%" in ref
    assert "Use 2× with `max_loss_pct: 10`" not in ref


def test_the_units_bounds_and_sources_are_spelled_out():
    ref = _flat(REF)
    for needle in ("from 1× up to the market's maximum",
                   "`marginPct × max_loss_pct ÷ 100` percent of the balance",
                   "`margin_pct` in `runtime.yaml`",
                   "With a fixed margin (`margin_per_slot`, or `budget` ÷ `slots`)",
                   "Keep every rung's floor above the round trip's fees",
                   "`weak_peak_cut.min_value` is ROE too",
                   "A scanner cannot read the `exit:` block",
                   "Set `catalog.leverage_max`",
                   "senpi-trading-runtime/references/scan-contract.md"):
        assert needle in ref, needle


def test_the_worked_example_keeps_its_numbers_and_says_what_they_measure():
    ref = _flat(REF)
    for row in ("| The preset as written, 4× | 2% | +35% | −23% |",
                "| Stop fitted to the markets, 3× at 15% ROE | 5% | +36% | −6% |",
                "| Tighter | 3% | +12% | −16% |",
                "| Looser | 7.5% | −6% | −12% |"):
        assert row in ref, row
    assert "Worst closed-trade drawdown" in ref
    assert "The entry rule and the rungs in ROE were the same in every row" in ref


def test_the_decision_bounds_the_leverage_and_the_lookup_row_points_at_the_fit():
    body = _flat(SKILL)
    d7 = body.split("7. **Exit & Risk", 1)[1].split("## After the 7", 1)[0]
    assert "rounded down to a whole number from 1× to the market's maximum" in d7
    assert "copy the fields and structure; fit the numbers to the strategy" in body


def test_no_reference_tells_agents_to_change_one_field_or_quotes_preset_numbers():
    for name in ("creating-a-strategy.md", "dsl-configuration.md", "variations.md", "signal-data-does-not-bind.md"):
        text = _flat(os.path.join(REFS, name))
        for phrase in ("change at most one field", "one field changed", "the one field you change",
                       "name a DSL preset, don't hand-roll"):
            assert phrase not in text, (name, phrase)
    # Preset numbers live in dsl-presets.yaml only: a second copy drifted from it once already.
    text = _flat(os.path.join(REFS, "creating-a-strategy.md"))
    for stale in ("none until +10%", "Shape (max-loss", "-25% · none until +15%"):
        assert stale not in text, stale
