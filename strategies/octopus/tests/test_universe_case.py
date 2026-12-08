"""Regression: the universe keeps the venue's exact symbol. kPEPE is listed as `kPEPE`;
`KPEPE` does not exist, so every candle read for it was refused as an unknown ticker."""
import importlib
import os
import sys
import types

import pytest

PKG = os.path.join(os.path.dirname(__file__), "..")


def _load(leg):
    d = os.path.join(PKG, leg, "scanners")
    sys.path.insert(0, d)
    for name in ("scan", "scoring"):
        sys.modules.pop(name, None)
    try:
        return importlib.import_module("scan")
    finally:
        sys.path.remove(d)
        for name in ("scan", "scoring"):
            sys.modules.pop(name, None)


def _inst(name, vol):
    return {"name": name, "max_leverage": 10,
            "context": {"markPx": "1.1", "prevDayPx": "1.0", "dayNtlVlm": str(vol)}}


@pytest.mark.parametrize("leg", ["long", "short"])
def test_mixed_case_symbol_reaches_universe_as_listed(leg):
    scan = _load(leg)
    board = [_inst("BTC", 1e9), _inst("kPEPE", 5e8), _inst("ETH", 8e8)]
    ctx = types.SimpleNamespace(senpi_mcp=types.SimpleNamespace(
        call_tool=lambda tool, args: {"data": {"instruments": board}}))
    universe = scan._build_universe(scan._get_universe_meta(ctx), 40, 0.0)
    assert universe == ["BTC", "ETH", "kPEPE"]
