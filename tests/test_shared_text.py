"""Skill rules written once in shared/ must match every region that carries them.

Fix a stale region with: python3 scripts/shared_text.py --target skills
"""
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("shared_text", ROOT / "scripts" / "shared_text.py")
st = importlib.util.module_from_spec(spec)
spec.loader.exec_module(st)

TERMS = {"_about": "a note, not a term", "list": {"skills": "simulation_public_list", "plugin": "list_public_simulations"}}
FRAGMENTS = {"paging": "- Call `{{list}}` again with `cursor`.\n"}
FILE = "# Discover\n<!-- shared:paging -->\nold text\n<!-- /shared:paging -->\nafter\n"


def test_repo_regions_match_their_fragments():
    stale, seen = st.run("skills", ROOT, check=True)
    assert seen >= 1, "no shared region found in this repo"
    assert not stale, f"stale shared text in {stale}: run python3 scripts/shared_text.py --target skills"


def test_each_target_gets_its_own_tool_name():
    assert st.render_file(FILE, FRAGMENTS, TERMS, "skills") == (
        "# Discover\n<!-- shared:paging -->\n- Call `simulation_public_list` again with `cursor`.\n"
        "<!-- /shared:paging -->\nafter\n")
    assert "`list_public_simulations`" in st.render_file(FILE, FRAGMENTS, TERMS, "plugin")


def test_rendering_twice_changes_nothing():
    once = st.render_file(FILE, FRAGMENTS, TERMS, "plugin")
    assert st.render_file(once, FRAGMENTS, TERMS, "plugin") == once


@pytest.mark.parametrize("text, fragments, needle", [
    (FILE, {"paging": "{{nope}}\n"}, "{{nope}} is not in terms.json"),
    (FILE.replace("paging", "other"), FRAGMENTS, "has no shared/other.md"),
    ("<!-- shared:paging -->\nno close\n", FRAGMENTS, "shared:paging has no close marker"),
    ("<!-- shared:paging -->\nkept\n" + FILE.split("\n", 1)[1], FRAGMENTS, "opens inside shared:paging"),
    (FILE + "<!-- /shared:paging -->\n", FRAGMENTS, "closes no open region"),
    ("<!-- shared:paging -->\nx\n<!-- /shared:other -->\n", FRAGMENTS, "/shared:other closes shared:paging"),
    (FILE, {"paging": "{{_about}}\n"}, "{{_about}} is not in terms.json"),
])
def test_bad_regions_are_refused(text, fragments, needle):
    with pytest.raises(st.SharedTextError, match=needle.replace("{", r"\{").replace(".", r"\.")):
        st.render_file(text, fragments, TERMS, "skills")
