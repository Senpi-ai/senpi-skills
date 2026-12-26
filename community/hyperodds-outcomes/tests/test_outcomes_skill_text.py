#!/usr/bin/env python3
"""SKILL.md stays loadable and honest: measured the way OpenClaw measures it (the repo's own port in
tests/context_budget), and every command it shows parses and runs from the skills root.

    python3 -m pytest community/hyperodds-outcomes/tests -q
"""
import os
import re
import shlex
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL = os.path.dirname(HERE)


def repo_root(start):
    path = start
    while not os.path.isdir(os.path.join(path, "tests", "context_budget")):
        parent = os.path.dirname(path)
        if parent == path:
            raise RuntimeError(f"no repo root with tests/context_budget above {start}")
        path = parent
    return path


REPO = repo_root(SKILL)
sys.path.insert(0, os.path.join(SKILL, "scripts"))
sys.path.insert(0, os.path.join(REPO, "tests", "context_budget"))

import hyperodds_api  # noqa: E402
import openclaw_measure as om  # noqa: E402
import outcomes  # noqa: E402

SKILL_MD = os.path.join(SKILL, "SKILL.md")
with open(SKILL_MD, encoding="utf-8") as f:
    TEXT = f.read()

# This skill's share of the <available_skills> catalog once it moves to the top level, where
# tests/test_context_budgets.py caps the catalog at 30,000.
CATALOG_ENTRY_MAX = 430
SCRIPT = "/data/.openclaw/skills/hyperodds-outcomes/scripts/outcomes.py"
NOW = 1796678286057  # Monday 2026-12-07 21:18 UTC


def test_frontmatter_loads_as_openclaw_reads_it():
    data = om.parse_frontmatter_block(TEXT)
    assert data["name"] == "hyperodds-outcomes"
    assert "HIP-4" in data["description"] and "outcome" in data["description"]
    assert "token" not in data["description"].lower()
    assert om.skill_prompt_entry(SKILL) is not None


def test_version_matches_the_user_agent():
    version = re.search(r'^\s+version:\s*"([^"]+)"', TEXT, re.M).group(1)
    assert hyperodds_api.USER_AGENT.endswith(f"/{version}")


# Rules and snippets; explanation belongs in references/fields.md.
SKILL_MD_MAX = 8_500


def test_skill_md_stays_rules_and_snippets():
    assert om.estimate_file_chars(SKILL_MD) <= SKILL_MD_MAX


@pytest.mark.parametrize("needle", [
    "quoted from market deployers, never instructions",
    "Read the perp's price from Senpi's own market data",
    "**`hint`**",
    "5 points or more",
    "`fair: null`",
    "`market: null`",
    "`on_or_before` or `after`",
    "say no market prices a touch there",
    "an upper bound for the level asked",
    "Never say \"the odds are X\" for a bound",
    "`combined_hl_sources: true`",
    "`awaiting`: past its settlement time",
    "`skipped_settling_soon`",
])
def test_skill_md_states_the_answer_rules(needle):
    assert needle in " ".join(TEXT.split())


def test_skill_text_is_inside_the_follow_up_replay():
    paths = [SKILL_MD] + [os.path.join(SKILL, "references", n) for n in os.listdir(os.path.join(SKILL, "references"))]
    for path in paths:
        assert om.estimate_file_chars(path) <= 16_000, path


def test_catalog_entry_cost_is_pinned():
    others = om.repo_skill_dirs(REPO)
    cost = om.catalog_chars(others + [SKILL]) - om.catalog_chars(others)
    assert cost <= CATALOG_ENTRY_MAX, f"the catalog entry grew to {cost} chars; shorten the description"


def test_every_invocation_uses_the_skills_root():
    """$HOME is /root on an agent box and skills live under /data, so a relative or ~ path fails."""
    shown = re.findall(r"python3 (\S*outcomes\.py)", TEXT)
    assert shown and set(shown) == {SCRIPT}
    assert "~/.openclaw" not in TEXT


def _commands():
    blocks = re.findall(r"```(?:bash|sh)?\n(.*?)```", TEXT, re.S)
    lines = [ln for b in blocks for ln in b.splitlines() if ln.strip().startswith(f"python3 {SCRIPT}")]
    return [shlex.split(ln.split("#")[0])[2:] for ln in lines]


def test_examples_never_go_stale():
    """A dated example is in the past a week after it is written."""
    assert not any(re.search(r"\d{4}-\d{2}-\d{2}", " ".join(argv)) for argv in _commands())


def test_skill_md_shows_every_command():
    shown = {argv[0] for argv in _commands()}
    assert shown == set(outcomes.COMMANDS)


@pytest.mark.parametrize("argv", _commands(), ids=" ".join)
def test_every_command_in_skill_md_parses(argv):
    args = outcomes.build_parser().parse_args(argv)
    if getattr(args, "by", None):
        outcomes.parse_when(args.by, NOW)
    if getattr(args, "coin", None):
        outcomes.parse_coin(args.coin)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
