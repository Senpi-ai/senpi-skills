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
    assert "paper trading modernized for the AI era" in reference
    assert "Only the exchange is simulated" in reference
    assert "https://senpi.ai/resources/learn/how-simulated-orders-fill-on-senpi" in reference


def test_a_proposed_test_of_a_catalog_strategy_passes_the_control():
    # The plan adds the strategy as it is only for the user's own package: on a catalog id it is a row
    # the agent passes, in the engine's own syntax.
    assert re.search(r'^DESIGN_ROW_SETTING = "-"$', _read("senpi-strategy-ops/scripts/deploy.py"), re.M)
    row = '--variant "Control|-|the strategy as it is"'
    assert row in _read("senpi-strategy-author/SKILL.md")
    assert row in _read("senpi-strategy-author/references/variations.md")
