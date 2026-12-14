"""Four authoring mistakes that tick clean and do nothing, all shipped in December 2026 on authored packages
that ran as simulations for days:

- reading `positions` (or an entry time) off strategy_get_clearinghouse_state, whose reply is
  `{main|xyz: {assetPositions: [{position: {...}}]}}` — the scanner never saw a position;
- writing a state or journal file into the package folder — a sim runs the package read-only,
  PermissionError(13) on every write;
- a hardcoded strategy id — the user's LIVE strategy, read from a sim;
- reading `inputs["require_trend_filter"]` while runtime.yaml sets `requireTrendFilter` — the variant that
  changed the setting ran exactly like control."""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from validate_strategy import (  # noqa: E402
    clearinghouse_shape_bugs, input_spelling_offenders, package_dir_writes, scanner_code, strategy_id_literals)

_CH = 'ch = ctx.senpi_mcp.call_tool("strategy_get_clearinghouse_state", {})\n'


class ClearinghouseShape(unittest.TestCase):
    def test_positions_key_is_reported(self):
        src = _CH + 'held = ch.get("data", {}).get("positions", [])\n'
        assert clearinghouse_shape_bugs(src) == ["positions"]

    def test_through_a_helper_and_a_loop(self):
        """The shipped shape: a helper returns the reply in a tuple; a loop walks main/xyz."""
        src = ('def _state(ctx):\n'
               '    d = ctx.senpi_mcp.call_tool("strategy_get_clearinghouse_state", {})\n'
               '    return 1.0, d\n'
               'def scan(inputs, ctx):\n'
               '    bank, data = _state(ctx)\n'
               '    for k in ("main", "xyz"):\n'
               '        dex = data.get(k, {}) or {}\n'
               '        for p in dex.get("positions", []):\n'
               '            pass\n')
        assert clearinghouse_shape_bugs(src) == ["positions"]

    def test_mixed_reads_on_the_reply_still_report_positions(self):
        """`xyz.assetPositions` beside `main.positions` does not hide the bad read."""
        src = _CH + 'a = ch["main"].get("positions", [])\nb = ch["xyz"].get("assetPositions", [])\n'
        assert clearinghouse_shape_bugs(src) == ["positions"]

    def test_positions_on_another_reply_or_a_local_dict_is_left_alone(self):
        src = (_CH + 'a = ch["main"].get("assetPositions", [])\n'
               'trader = ctx.senpi_mcp.call_tool("discovery_get_trader_state", {})\n'
               't = trader.get("positions", [])\nmine = {"positions": []}\nm = mine["positions"]\n')
        assert clearinghouse_shape_bugs(src) == []

    def test_entry_time_through_a_helper_parameter_is_reported(self):
        src = (_CH + 'def age(pos):\n    return pos.get("entryTime")\n'
               'for ap in ch["main"]["assetPositions"]:\n    age(ap.get("position", {}))\n')
        assert clearinghouse_shape_bugs(src) == ["entryTime"]

    def test_entry_time_from_another_tool_is_left_alone(self):
        src = _CH + 'd = call_tool("execution_get_open_position_details", {})\net = d.get("entryTime")\n'
        assert clearinghouse_shape_bugs(src) == []

    def test_no_clearinghouse_call_no_finding(self):
        assert clearinghouse_shape_bugs('x = trader.get("positions", [])\n') == []


    def test_a_dict_the_scanner_builds_with_that_key_is_left_alone(self):
        src = _CH + 'book = {"positions": ch["main"]["assetPositions"]}\nfor p in book["positions"]:\n    pass\n'
        assert clearinghouse_shape_bugs(src) == []

    def test_the_keyword_call_form_is_recognised(self):
        src = 'ch = ctx.senpi_mcp.call_tool(name="strategy_get_clearinghouse_state", args={})\nx = ch["positions"]\n'
        assert clearinghouse_shape_bugs(src) == ["positions"]


    def test_the_tool_name_in_an_unrelated_keyword_is_not_a_call(self):
        src = 'b = load_fixture(label="strategy_get_clearinghouse_state")\nx = b["positions"]\n'
        assert clearinghouse_shape_bugs(src) == []

class PackageDirWrites(unittest.TestCase):
    def test_state_file_next_to_file_is_reported(self):
        src = ('import os, json\n'
               '_STATE = os.path.join(os.path.dirname(__file__), "state.json")\n'
               'def save(s):\n'
               '    tmp = _STATE + ".tmp"\n'
               '    with open(tmp, "w") as f:\n'
               '        json.dump(s, f)\n')
        assert package_dir_writes(src) == [5]

    def test_append_write_text_and_path_open_are_reported(self):
        src = ('import os\nfrom pathlib import Path\n'
               'PKG = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))\n'
               'LOG = os.path.join(PKG, "journal.jsonl")\n'
               'def j(x):\n    open(LOG, "a").write(x)\n'
               'def k(x):\n    Path(PKG, "k.txt").write_text(x)\n'
               'def m(x):\n    (Path(__file__).resolve().parent / "m.txt").open("w").write(x)\n')
        assert package_dir_writes(src) == [6, 8, 10]

    def test_reading_the_package_and_writing_a_temp_dir_is_left_alone(self):
        """puffin: HERE is read for fixtures; state goes to the temp dir."""
        src = ('import os, tempfile\n'
               'HERE = os.path.dirname(os.path.abspath(__file__))\n'
               'BOOK = os.path.join(HERE, "book.csv")\n'
               'rows = open(BOOK).read()\n'
               'path = os.path.join(tempfile.gettempdir(), "s", "state.json")\n'
               'with open(path, "w") as fh:\n    fh.write(rows)\n')
        assert package_dir_writes(src) == []

    def test_a_name_taken_from_file_in_a_temp_dir_is_left_alone(self):
        src = ('import tempfile\nfrom pathlib import Path\n'
               'p = Path(tempfile.gettempdir()) / (Path(__file__).stem + ".json")\n'
               'p.write_text("{}")\nopen(p, "w").close()\n')
        assert package_dir_writes(src) == []


    def test_the_file_path_itself_and_a_stored_path_are_reported(self):
        src = ('from pathlib import Path\n'
               'Path(__file__).with_suffix(".json").write_text("{}")\n'
               'p = Path(__file__)\n'
               '(p.parent / "s.json").write_text("{}")\n')
        assert package_dir_writes(src) == [2, 4]

    def test_the_folder_name_in_a_temp_dir_is_left_alone(self):
        src = ('import tempfile\nfrom pathlib import Path\n'
               'p = Path(tempfile.gettempdir()) / Path(__file__).parent.name\np.write_text("x")\n')
        assert package_dir_writes(src) == []


class StrategyIdLiteral(unittest.TestCase):
    _ID = "0f0e0d0c-1111-4222-8333-444455556666"

    def test_an_id_constant_and_an_id_argument_are_reported(self):
        src = f'_STRATEGY_ID = "{self._ID}"\ncall_tool("ratchet_stop_list", {{"strategyId": _STRATEGY_ID}})\n'
        assert strategy_id_literals(src) == [self._ID]
        assert strategy_id_literals(f'call("ratchet_stop_list", {{"strategyId": "{self._ID}"}})\n') == [self._ID]
        assert strategy_id_literals(f'get(strategy_id="{self._ID}")\n') == [self._ID]

    def test_a_uuid_that_is_not_a_strategy_id_is_left_alone(self):
        src = f'# old id {self._ID}\nCACHE_NS = "{self._ID}"\nk = {{"namespace": "{self._ID}"}}\n'
        assert strategy_id_literals(src) == []


    def test_an_alias_passed_as_the_strategy_id_is_reported(self):
        src = f'TARGET = "{self._ID}"\nstrategy_get(strategy_id=TARGET)\n'
        assert strategy_id_literals(src) == [self._ID]

    def test_a_uuid_name_that_never_reaches_a_strategy_id_argument_is_left_alone(self):
        assert strategy_id_literals(f'strategy_id_cache_namespace = "{self._ID}"\n') == []


class InputSpelling(unittest.TestCase):
    def test_snake_read_of_a_camel_setting_is_reported(self):
        src = 'req = inputs.get("require_trend_filter", True)\n'
        assert input_spelling_offenders(src, {"requireTrendFilter", "minScore"}) == [
            ("require_trend_filter", "requireTrendFilter")]

    def test_same_spelling_and_undeclared_optional_keys_are_left_alone(self):
        src = 'a = inputs.get("minScore", 7)\nb = inputs.get("lookback", 20)\n'
        assert input_spelling_offenders(src, {"minScore"}) == []

    def test_a_non_string_yaml_key_does_not_crash(self):
        assert input_spelling_offenders('a = inputs.get("x", 1)\n', {1, "y"}) == []

    def test_each_scanner_is_compared_with_its_own_inputs_and_path(self):
        """A sibling scanner's `require_x` must not hide (or invent) this one's typo; a scanner registered
        outside scanners/ is still checked."""
        with tempfile.TemporaryDirectory() as t:
            pkg = Path(t)
            (pkg / "scanners").mkdir()
            (pkg / "signals").mkdir()
            (pkg / "scanners" / "scan.py").write_text('a = inputs.get("require_x", True)\n')
            (pkg / "signals" / "close.py").write_text('b = inputs.get("require_x", True)\n')
            (pkg / "runtime.yaml").write_text(
                "scanners:\n"
                "  - {name: a, type: external_scanner, path: ./scanners, entrypoint: scan.py,"
                " inputs: {require_x: true}}\n"
                "  - {name: b, type: external_scanner, path: ./signals, entrypoint: close.py,"
                " inputs: {requireX: true}}\n")
            files, outside = scanner_code(pkg)
            code = {str(f.relative_to(pkg.resolve())): d for f, d in files.items()}
            assert outside == []
            assert code == {"scanners/scan.py": [{"require_x"}], "signals/close.py": [{"requireX"}]}
            assert input_spelling_offenders('a = inputs.get("require_x", True)\n', code["scanners/scan.py"]) == []
            assert input_spelling_offenders('b = inputs.get("require_x", True)\n', code["signals/close.py"]) == [
                ("require_x", "requireX")]


    def test_two_entrypoints_in_one_folder_each_use_their_own_inputs(self):
        with tempfile.TemporaryDirectory() as t:
            pkg = Path(t)
            (pkg / "scanners").mkdir()
            (pkg / "scanners" / "scan.py").write_text('a = inputs.get("require_x", True)\n')
            (pkg / "scanners" / "close.py").write_text('b = inputs.get("require_x", True)\n')
            (pkg / "scanners" / "helper.py").write_text('c = inputs.get("require_x", True)\n')
            (pkg / "runtime.yaml").write_text(
                "scanners:\n"
                "  - {name: a, type: external_scanner, path: ./scanners, entrypoint: scan.py, inputs: {requireX: true}}\n"
                "  - {name: b, type: external_scanner, path: ./scanners, entrypoint: close.py, inputs: {require_x: true}}\n")
            files, _ = scanner_code(pkg)
            code = {f.name: d for f, d in files.items()}
            assert input_spelling_offenders("a = inputs.get('require_x')", code["scan.py"]) == [("require_x", "requireX")]
            assert input_spelling_offenders("b = inputs.get('require_x')", code["close.py"]) == []
            # a helper both scanners run is wrong for scanner a
            assert input_spelling_offenders("c = inputs.get('require_x')", code["helper.py"]) == [("require_x", "requireX")]

    def test_a_path_outside_the_package_is_reported_not_raised(self):
        with tempfile.TemporaryDirectory() as t, tempfile.TemporaryDirectory() as other:
            pkg = Path(t)
            (Path(other) / "scan.py").write_text("x = 1\n")
            (pkg / "runtime.yaml").write_text(
                f"scanners:\n  - {{name: a, type: external_scanner, path: {other}, entrypoint: scan.py}}\n")
            files, outside = scanner_code(pkg)
            assert files == {} and outside == [f"a: {other}"]


    def test_an_escaping_entrypoint_and_symlink_are_reported_not_raised(self):
        with tempfile.TemporaryDirectory() as t, tempfile.TemporaryDirectory() as other:
            pkg = Path(t)
            (pkg / "scanners").mkdir()
            (Path(other) / "scan.py").write_text("x = 1\n")
            (pkg / "scanners" / "link.py").symlink_to(Path(other) / "scan.py")
            (pkg / "runtime.yaml").write_text(
                f"scanners:\n  - {{name: a, type: external_scanner, path: ./scanners, entrypoint: {other}/scan.py}}\n")
            files, outside = scanner_code(pkg)
            assert files == {} and len(outside) == 3  # the entrypoint, the symlink (as scanner file and module)

if __name__ == "__main__":
    unittest.main()
