"""Every number in references/explaining-the-exit.md must be derivable from dsl-presets.yaml.

references/dsl-configuration.md drifted from dsl-presets.yaml in the same directory and spent weeks
teaching ladders the presets had already banned. Prose has no compiler; this is one.

Engine (senpi-trading-runtime src/dsl/engine/floors.ts):
  active rung = highest tier whose trigger_pct <= ROE   (tierIndexFromPrice)
  floor ROE   = high-water ROE x lock_hw_pct / 100      (computeTierFloor)
"""
import pathlib
import re
import subprocess

import pytest
import yaml

_REFS = pathlib.Path(__file__).resolve().parents[1] / "references"
_GUIDE = (_REFS / "explaining-the-exit.md").read_text(encoding="utf-8")
_PRESETS = yaml.safe_load((_REFS / "dsl-presets.yaml").read_text(encoding="utf-8"))["presets"]
_WORKED = "let_winners_run"  # the preset the template is worked in


def _tiers(name):
    return [(t["trigger_pct"], t["lock_hw_pct"])
            for t in _PRESETS[name]["dsl_preset"]["phase2"]["tiers"]]


def test_every_number_in_the_template_comes_from_the_preset():
    """The rungs, the 'nothing locked below N%' line, and the max-loss floor."""
    rungs = [(float(a), float(b)) for a, b in
             re.findall(r"Up ([\d.]+)% . your stop moves to \*\*\+([\d.]+)%\*\*", _GUIDE)]
    assert rungs, "no 'Up N% -> your stop moves to +M%' lines found — template gone or reworded"

    for up, promised in rungs:
        active = max((lock for trig, lock in _tiers(_WORKED) if up >= trig), default=None)
        assert active is not None, f"template claims a stop at +{up:g}% but no tier has fired there"
        assert up * active / 100 == pytest.approx(promised), (
            f"template says 'up {up:g}% -> stop at +{promised:g}%'; {_WORKED} gives "
            f"+{up * active / 100:g}%. Re-derive from dsl-presets.yaml."
        )

    first = _tiers(_WORKED)[0][0]
    assert re.search(rf"Below \+{first}% . nothing is locked in", _GUIDE), \
        f"{_WORKED}'s first tier is +{first}%; the 'Below +N%' line disagrees"

    max_loss = _PRESETS[_WORKED]["dsl_preset"]["phase1"]["max_loss_pct"]
    shown = re.search(r"only floor is the \*\*.(\d+)% max loss\*\*", _GUIDE)
    assert shown and int(shown.group(1)) == int(max_loss), \
        f"template shows {shown and shown.group(1)}% max loss; {_WORKED} carries {max_loss}%"


@pytest.mark.parametrize("name", sorted(_PRESETS))
def test_the_time_cut_table_names_every_cut_and_its_real_duration(name):
    """The durations are what the agent reads out to the user, so they are the payload.

    Shipped with two wrong rows — mean_reversion's 2h weak_peak_cut written as 6h (copied from
    balanced), and scalp's 45m dead_weight_cut written as 8h, longer than its own 90m
    hard_timeout — under a none-vs-some check that could not see either.
    """
    dsl = _PRESETS[name]["dsl_preset"]
    live = {k: dsl[k]["interval_in_minutes"]
            for k in ("hard_timeout", "weak_peak_cut", "dead_weight_cut")
            if isinstance(dsl.get(k), dict) and dsl[k].get("enabled")}
    row = re.search(rf"^\| `{re.escape(name)}` \| (.+?) \|$", _GUIDE, re.M)
    assert row, f"{name} has no row in the time-cut table"
    text = row.group(1)

    if not live:
        assert text.strip() == "none", f"table says {name} is '{text.strip()}' but it has no cuts"
        return

    for cut, minutes in live.items():
        m = re.search(rf"`{cut} (\d+(?:\.\d+)?)([mh])`", text)
        assert m, f"{name} row must name `{cut} <duration>`; got '{text}'"
        shown = float(m.group(1)) * (60 if m.group(2) == "h" else 1)
        assert shown == minutes, \
            f"{name} row says {cut} is {m.group(1)}{m.group(2)}; preset has {minutes}min"
    for cut in set(("hard_timeout", "weak_peak_cut", "dead_weight_cut")) - set(live):
        assert f"`{cut} " not in text, f"{name} row names {cut}, but the preset does not enable it"


# Every doc an agent copies a config out of, the preset file itself (the "one home", unguarded by a
# *.md glob), AND every shipped package. The docs are where the rot lived, but a breakeven rung in a
# runtime.yaml is where it would cost someone money.
_ROOT = _REFS.parents[1]


def _repo_files():
    """Tracked files only — what this repo actually ships, per git rather than per directory listing.

    rglob also descended into gitignored scratch checkouts under .claude/, where a local `git
    worktree` is a whole second copy of this repo: 156 phantom parameterisations on files nobody is
    shipping, 8 of them permanently red. Always-red trains people to skim past the colour, and this
    guard only works if someone reads it.
    """
    try:
        listed = subprocess.run(
            ["git", "ls-files", "-z"], cwd=_ROOT,
            check=True, capture_output=True, text=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return _ROOT.rglob("*")  # no usable git: over-collect rather than silently guard nothing
    return (_ROOT / rel for rel in listed.split("\0") if rel)


_COPYABLE = sorted(
    p for p in _repo_files()
    if p.is_file()
    and ((p.suffix in (".md", ".yaml")
          and (p.name == "dsl-presets.yaml" or p.parent.name == "references"))
         or (p.name == "runtime.yaml" and p.relative_to(_ROOT).parts[0] == "strategies"))
)

# Scoped to fenced yaml blocks so PROSE may name a banned pattern in order to ban it.
# senpi-portfolio/references/dsl.md explains what `lock_hw_pct: 0` means; documenting the rule is not
# breaking it, and a bare substring check fails that file.
_YAML_BLOCK = re.compile(r"```ya?ml\n(.*?)```", re.S)
_BREAKEVEN = re.compile(r"(?:lock_hw_pct|lock_r):\s*0(\.0+)?\b")
# Indent-anchored: capture only the lines nested UNDER this phase1, so a sibling
# `phase2: {enabled: true}` at the same indent is not swallowed into the match. The \1
# backreference is load-bearing — without it the naive version matches that sibling in the
# real presets file and fails CI on a clean tree (Sarvesh hit exactly that).
# The whitespace-only alternative is load-bearing: _config_text strips comments to BLANK lines,
# and every shipped runtime.yaml explains the trailing-off decision between `phase1:` and
# `enabled:`. Requiring \S on every line ended the capture at the first stripped comment, so
# phase1 came back '' for 129 of 134 packages and the check silently passed on all of them.
_PHASE1 = re.compile(
    r"^([ \t]*)phase1:[ \t]*(?:#[^\n]*)?"
    r"(\{[^}]*\}|(?:\n(?:\1[ \t]+\S[^\n]*|[ \t]*))*)", re.M)
_ENABLED_TRUE = re.compile(r"\benabled:\s*true\b", re.I)
# Deliberate exceptions to the trailing ban, each with its reason; anything else that turns phase-1
# trailing on still fails.
_TRAILING_ON = {
    # Athena 2.0.0 is the fork Jason runs live, promoted to the default (20 Nov 2026). Phalanx trails
    # 4.50% of price behind the best price until the first rung arms at +2.00%, under a 6.00% hard
    # stop: a reversing trade closes 2.5-4.5% below entry instead of at the stop, accepting that some
    # trades that would have recovered are cut. strategies/athena/tests/test_arm_sizing.py pins it.
    "strategies/athena/phalanx/runtime.yaml",
}


def _config_text(path):
    """The parts an agent would copy: fenced yaml in a doc, or a .yaml file minus its comments.

    Comments are stripped for the same reason markdown is narrowed to fenced blocks — the preset
    file's own header states the ban ("No tier may carry `lock_hw_pct: 0`"), and a checker that
    cannot tell a rule from a violation makes writing the rule down a CI failure.
    """
    body = path.read_text(encoding="utf-8")
    if path.suffix != ".yaml":
        return "\n".join(_YAML_BLOCK.findall(body))
    return "\n".join(re.sub(r"#.*$", "", line) for line in body.splitlines())


# 134 packages all ship a file called runtime.yaml, most under a dir called main — an id of
# "main/runtime.yaml81" tells a reader nothing. Name the package.
@pytest.mark.parametrize("doc", _COPYABLE, ids=lambda p: str(p.relative_to(_ROOT)))
def test_no_copyable_config_teaches_a_dropped_default(doc):
    """`lock_hw_pct: 0` exits flat and still pays fees; `phase1.enabled: true` ratchets a winning
    trade into a loss. Both were dropped across 129 instances, the preset file says so, and three
    separate docs kept teaching them because nothing checked."""
    text = _config_text(doc)
    assert not _BREAKEVEN.search(text), \
        f"{doc.name} has a `lock_hw_pct: 0` rung — exits flat, still pays fees, dropped fleet-wide"
    if doc.relative_to(_ROOT).as_posix() in _TRAILING_ON:
        return
    assert not any(_ENABLED_TRUE.search(block) for _, block in _PHASE1.findall(text)), \
        f"{doc.name} has `phase1.enabled: true` — trailing is off fleet-wide (ratchets into a loss)"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))


def test_the_breakeven_guard_sees_the_rung_written_in_r():
    assert _BREAKEVEN.search("- { trigger_r: 1, lock_r: 0 }")
    assert _BREAKEVEN.search("- { trigger_pct: 10, lock_hw_pct: 0 }")
    assert not _BREAKEVEN.search("- { trigger_r: 2, lock_r: 1 }")
