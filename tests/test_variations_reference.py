"""The author's variations reference agrees with the engine that runs the plan, and still tells the
agent what a simulation is.

A stale limit here sends the agent into a refusal; a missing "what a simulation is" section sends it
back to guessing how a simulation fills."""
import os
import re

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel):
    with open(os.path.join(REPO, rel)) as fh:
        return fh.read()


def test_the_limit_for_a_package_of_their_own_is_the_engines():
    deploy = _read("senpi-strategy-ops/scripts/deploy.py")
    assert re.search(r"^PLAN_MAX_VARIATIONS = PLAN_MAX_SIMULATIONS - 1$", deploy, re.M)
    most = int(re.search(r"^PLAN_MAX_SIMULATIONS = (\d+)$", deploy, re.M).group(1)) - 1
    assert f"takes at most {most} in its plan" in _read("senpi-strategy-author/references/variations.md")


def test_the_agent_can_find_what_a_simulation_is():
    description = " ".join(_read("senpi-strategy-author/SKILL.md").split("\n---\n")[0].split())
    assert '"How does a simulation work?", "is it paper trading?": references/variations.md' in description
    reference = _read("senpi-strategy-author/references/variations.md")
    assert "## What a simulation is, when the user asks" in reference
    assert (
        "a simulated Hyperliquid exchange built for AI agents. It's more than paper trading."
        in " ".join(reference.split())
    )
    assert "Only the exchange is simulated" in reference
    assert "https://senpi.ai/resources/learn/how-simulated-orders-fill-on-senpi" in reference


def test_a_proposed_test_of_a_catalog_strategy_passes_the_control():
    # The plan adds the strategy as it is only for the user's own package: on a catalog id it is a row
    # the agent passes, in the engine's own syntax.
    assert re.search(r'^DESIGN_ROW_SETTING = "-"$', _read("senpi-strategy-ops/scripts/deploy.py"), re.M)
    row = '--variant "Control|-|the strategy as it is"'
    assert row in _read("senpi-strategy-author/SKILL.md")
    assert row in _read("senpi-strategy-author/references/variations.md")


def test_only_a_test_the_user_did_not_ask_for_offers_live():
    # A user who asked for simulations has chosen them: asked "simulate first, or live?" again, it
    # reads as not being listened to. The plan asks only to start unless the agent passes --or-live,
    # and both skills that run plan say when.
    assert '"--or-live"' in _read("senpi-strategy-ops/scripts/deploy.py")
    for skill in ("senpi-strategy-author/SKILL.md", "senpi-strategy-ops/SKILL.md"):
        assert "`--or-live`" in _read(skill), skill


def test_a_catalog_pick_simulated_first_gets_the_test_not_one_simulation():
    # A catalog pick goes from discover to ops without the author skill, so the rule sits on that path:
    # one sentence in discover, ops Step 0.75, and the note plan prints (pinned in ops' own plan tests),
    # which carries the how.
    discover = " ".join(_read("senpi-strategy-discover/SKILL.md").split())
    assert '"Simulate first" is that test, and you build it: `deploy.py plan <id>` alone is one simulation.' in discover
    ops = _read("senpi-strategy-ops/SKILL.md")
    assert "(as is + 3–10 variations you pick, each a `--variant`)" in ops
    assert '("simulate Hawk with $50"; "simulate it first" is the test above)' in ops
