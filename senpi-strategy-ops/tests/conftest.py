import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import mcp_client  # noqa: E402

SIMULATIONS_ON = ["strategy_list", "strategy_create_custom_strategy", "strategy_create_simulation_strategy"]


@pytest.fixture(autouse=True)
def _own_catalog_cache(tmp_path_factory, monkeypatch):
    """_fetch keeps the catalog listing in ~/.cache/senpi by default: each test gets its own."""
    monkeypatch.setenv("SENPI_CATALOG_CACHE_DIR", str(tmp_path_factory.mktemp("catalog-cache")))


@pytest.fixture(autouse=True)
def _catalog_ids_unread(monkeypatch):
    """No test reads the catalog's ids from raw: none is known unless a test names them."""
    import _fetch
    monkeypatch.setattr(_fetch, "catalog_ids", lambda *a, **k: None)


@pytest.fixture(autouse=True)
def _simulations_on(monkeypatch):
    """The account's Senpi MCP lists the simulation create unless a test says otherwise: no test reads the network."""
    monkeypatch.setattr(mcp_client.MCPClient, "list_tools", lambda self, *a, **k: list(SIMULATIONS_ON), raising=False)
