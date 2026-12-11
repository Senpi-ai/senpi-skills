"""Four authoring mistakes that tick clean and do nothing, all shipped in December 2026 on authored packages
that ran as simulations for days:

- reading `positions` (or an entry time) off strategy_get_clearinghouse_state, whose reply is
  `{main|xyz: {assetPositions: [{position: {...}}]}}` — the scanner never saw a position;
- writing a state or journal file next to `__file__` — a sim runs the package read-only, PermissionError(13)
  on every write;
- a hardcoded strategy id — the user's LIVE strategy, read from a sim;
- reading `inputs["require_trend_filter"]` while runtime.yaml sets `requireTrendFilter` — the
  variant that changed the setting ran exactly like control."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from validate_strategy import (  # noqa: E402
    clearinghouse_shape_bugs, input_spelling_offenders, package_dir_writes, strategy_id_literals)

_CH = 'ch = ctx.senpi_mcp.call_tool("strategy_get_clearinghouse_state", {})\n'


class ClearinghouseShape(unittest.TestCase):
    def test_positions_key_is_reported(self):
        src = _CH + 'held = ch.get("data", {}).get("positions", [])\n'
        assert clearinghouse_shape_bugs(src) == ["positions"]

    def test_asset_positions_clears_it(self):
        """A file that reads assetPositions may read `positions` off another tool's reply."""
        src = _CH + 'a = ch["main"].get("assetPositions", [])\nt = trader.get("positions", [])\n'
        assert clearinghouse_shape_bugs(src) == []

    def test_entry_time_is_reported(self):
        src = _CH + 'for ap in ch["main"]["assetPositions"]:\n    et = ap["position"].get("entryTime")\n'
        assert clearinghouse_shape_bugs(src) == ["entryTime"]

    def test_entry_time_from_open_position_details_is_left_alone(self):
        src = _CH + 'd = call("execution_get_open_position_details", {})\net = d.get("entryTime")\n'
        assert clearinghouse_shape_bugs(src) == []

    def test_no_clearinghouse_call_no_finding(self):
        assert clearinghouse_shape_bugs('x = trader.get("positions", [])\n') == []


class PackageDirWrites(unittest.TestCase):
    def test_state_file_next_to_file_is_reported(self):
        src = ('import os, json\n'
               '_STATE = os.path.join(os.path.dirname(__file__), "state.json")\n'
               'def save(s):\n'
               '    tmp = _STATE + ".tmp"\n'
               '    with open(tmp, "w") as f:\n'
               '        json.dump(s, f)\n')
        assert package_dir_writes(src) == [5]

    def test_append_mode_and_path_write_text_are_reported(self):
        src = ('import os\nfrom pathlib import Path\n'
               'PKG = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))\n'
               'LOG = os.path.join(PKG, "journal.jsonl")\n'
               'def j(x):\n    open(LOG, "a").write(x)\n'
               'def k(x):\n    Path(PKG, "k.txt").write_text(x)\n')
        assert package_dir_writes(src) == [6, 8]

    def test_reading_the_package_and_writing_a_temp_dir_is_left_alone(self):
        """puffin: HERE is read for fixtures; state goes to the temp dir."""
        src = ('import os, tempfile\n'
               'HERE = os.path.dirname(os.path.abspath(__file__))\n'
               'BOOK = os.path.join(HERE, "book.csv")\n'
               'rows = open(BOOK).read()\n'
               'path = os.path.join(tempfile.gettempdir(), "s", "state.json")\n'
               'with open(path, "w") as fh:\n    fh.write(rows)\n')
        assert package_dir_writes(src) == []


class StrategyIdLiteral(unittest.TestCase):
    def test_a_uuid_literal_is_reported(self):
        assert strategy_id_literals('_STRATEGY_ID = "0f0e0d0c-1111-4222-8333-444455556666"\n') == [
            "0f0e0d0c-1111-4222-8333-444455556666"]

    def test_no_literal_no_finding(self):
        assert strategy_id_literals('call("ratchet_stop_list", {"strategyWalletAddress": ctx.wallet})\n') == []


class InputSpelling(unittest.TestCase):
    def test_snake_read_of_a_camel_setting_is_reported(self):
        src = 'req = inputs.get("require_trend_filter", True)\n'
        assert input_spelling_offenders(src, {"requireTrendFilter", "minScore"}) == [
            ("require_trend_filter", "requireTrendFilter")]

    def test_same_spelling_and_undeclared_optional_keys_are_left_alone(self):
        src = 'a = inputs.get("minScore", 7)\nb = inputs.get("lookback", 20)\n'
        assert input_spelling_offenders(src, {"minScore"}) == []


if __name__ == "__main__":
    unittest.main()
