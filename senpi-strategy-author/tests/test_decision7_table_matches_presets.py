"""SKILL.md decision 7's preset table must say what dsl-presets.yaml ships.

The agent picks the exit from that table, so its stop, first rung and clocks are the payload.
An agent once offered `balanced` as "a tighter stop" for a weeks-long thesis: it has the same −8% stop
as `let_winners_run` plus a 72h timeout. The table is how the agent sees that; a wrong row would
teach the opposite.
"""
import pathlib
import re

import pytest
import yaml

_HERE = pathlib.Path(__file__).resolve().parents[1]
_SKILL = (_HERE / "SKILL.md").read_text(encoding="utf-8")
_FILE = yaml.safe_load((_HERE / "references" / "dsl-presets.yaml").read_text(encoding="utf-8"))
_PRESETS = _FILE["presets"]
_ROW = re.compile(r"^\s*\| `([a-z_]+)`([^|]*)\| [^|]+ \| [−-]([\d.]+)% · \+([\d.]+)% \| ([^|]+) \|$", re.M)
_CLOCK = {"weak-peak": "weak_peak_cut", "dead-weight": "dead_weight_cut", "timeout": "hard_timeout"}
_UNIT = {"m": 1, "h": 60, "d": 1440}
_ROWS = {m.group(1): m for m in _ROW.finditer(_SKILL)}


def test_every_preset_has_one_row_and_no_row_is_invented():
    assert sorted(_ROWS) == sorted(_PRESETS)
    assert len(_ROW.findall(_SKILL)) == len(_PRESETS)


@pytest.mark.parametrize("name", sorted(_PRESETS))
def test_row_matches_the_preset(name):
    row, dsl = _ROWS[name], _PRESETS[name]["dsl_preset"]
    assert float(row.group(3)) == dsl["phase1"]["max_loss_pct"], f"{name}: stop"
    assert float(row.group(4)) == dsl["phase2"]["tiers"][0]["trigger_pct"], f"{name}: first rung"
    live = {k: dsl[k]["interval_in_minutes"] for k in _CLOCK.values()
            if isinstance(dsl.get(k), dict) and dsl[k].get("enabled")}
    cell = row.group(5).strip()
    shown = {} if cell == "none" else {
        _CLOCK[label]: int(n) * _UNIT[unit]
        for label, n, unit in (re.fullmatch(r"([a-z-]+) (\d+)([mhd])", c.strip()).groups() for c in cell.split("·"))
    }
    assert shown == live, f"{name}: table says {cell!r}, preset has {live}"


def test_the_row_marked_default_is_the_file_default():
    marked = [name for name, row in _ROWS.items() if "default" in row.group(2)]
    assert marked == [_FILE["default"]]
