import hashlib
import json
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
def _catalog_json_unread(monkeypatch):
    """No test reads strategies/catalog.json from raw: a catalog record comes from the catalog.json installed
    with senpi-strategy-discover unless a test serves one. Every other raw read goes to the real _get."""
    import _fetch
    sent = _fetch._get

    def get(host, path, *a, **k):
        if path.endswith("/strategies/catalog.json"):
            raise OSError("no network in tests")
        return sent(host, path, *a, **k)
    monkeypatch.setattr(_fetch, "_get", get)


@pytest.fixture(autouse=True)
def _simulations_on(monkeypatch):
    """The account's Senpi MCP lists the simulation create unless a test says otherwise: no test reads the network."""
    monkeypatch.setattr(mcp_client.MCPClient, "list_tools", lambda self, *a, **k: list(SIMULATIONS_ON), raising=False)


VENUE_MAX_LEVERAGE = 50


@pytest.fixture(autouse=True)
def _venue_listed(monkeypatch):
    """Hyperliquid lists every coin the catalog names, each at 50x max leverage, unless a test says otherwise:
    no test reads the network. A read that names `fields` gets only those fields per row, as the tool answers
    it. Every other MCP tool goes to the real client."""
    catalog = json.loads((Path(__file__).resolve().parents[2] / "strategies" / "catalog.json").read_text())
    coins = {c for s in catalog["skills"] for c in s.get("assets") or []} | {"BTC", "ETH", "SOL"}
    rows = [{"name": c, "max_leverage": VENUE_MAX_LEVERAGE, "is_delisted": False} for c in sorted(coins)]
    sent = mcp_client.MCPClient.mcp_call

    def mcp_call(self, tool, timeout=12, **arguments):
        if tool == "market_list_instruments" and arguments.get("fields"):
            kept = [{k: r[k] for k in ("name", *arguments["fields"])} for r in rows]
            return {"data": {"count": len(kept), "total_matched": len(kept), "truncated": False, "instruments": kept}}
        if tool == "market_list_instruments":
            return {"data": {"per_dex": {}, "instruments": list(rows)}}
        return sent(self, tool, timeout, **arguments)
    monkeypatch.setattr(mcp_client.MCPClient, "mcp_call", mcp_call)


@pytest.fixture(autouse=True)
def _credits_unread(monkeypatch):
    """No test reads the account's credits: the balance is unknown unless a test names it."""
    import deploy
    monkeypatch.setattr(deploy, "_credits_balance", lambda: None)


@pytest.fixture(autouse=True)
def _no_head_lookup(monkeypatch):
    """No test reaches github.com's git endpoint: the head stays unknown unless a test serves it."""
    import _fetch

    def refuse(*a, **k):
        raise OSError("no network in tests")
    monkeypatch.setattr(_fetch, "_post", refuse)


REPO = "Senpi-ai/senpi-skills"


class FakeGitHub:
    """github.com ls-refs, raw.githubusercontent.com and api.github.com for one repo.

    `commits` maps a commit sha to {repo path: bytes}; `heads` maps a ref to its commit. catalog.json
    at a commit lists every strategies/<id>/ in it with real sha256s, except the ids in `uncataloged`;
    with `no_files`, its records carry no file lists (senpi-skills main before the generator wrote them).
    `served` overrides the bytes raw serves for a path. Every request lands in `calls`."""

    def __init__(self, files, sha="a" * 40):
        self.commits = {sha: dict(files)}
        self.heads = {"main": sha}
        self.uncataloged = set()
        self.no_files = False
        self.served = {}
        self.head_fails = False
        self.catalog_status = 200
        self.tree_status, self.tree_headers = 200, {}
        self.now = 1_000_000.0
        self.calls = []

    def move(self, ref, sha, files=None):
        self.commits[sha] = dict(files if files is not None else self.commits[self.heads[ref]])
        self.heads[ref] = sha

    def _files(self, at):
        return self.commits.get(self.heads.get(at, at), {})

    def catalog(self, at):
        skills = {}
        for path, body in sorted(self._files(at).items()):
            _, sid, rel = path.split("/", 2)
            if sid not in self.uncataloged:
                skills.setdefault(sid, []).append({"path": rel, "sha256": hashlib.sha256(body).hexdigest()})
        return json.dumps({"skills": [{"id": s, "version": "1.0.0", **({} if self.no_files else {"files": f})}
                                      for s, f in skills.items()]}).encode()

    def get(self, host, path, accept, timeout):
        self.calls.append((host, path))
        if host == "api.github.com":
            at = path.split("/git/trees/", 1)[1].split("?", 1)[0]
            if self.tree_status != 200:
                return self.tree_status, b'{"message":"API rate limit exceeded"}', self.tree_headers
            return 200, json.dumps({"tree": [{"type": "blob", "path": p} for p in self._files(at)]}).encode(), {}
        assert host == "raw.githubusercontent.com"
        at, rel = path[len(f"/{REPO}/"):].split("/", 1)
        if rel == "strategies/catalog.json":
            return (200, self.catalog(at), {}) if self.catalog_status == 200 else (self.catalog_status, b"", {})
        files = self._files(at)
        if rel not in files:
            return 404, b"404: Not Found", {}
        return 200, self.served.get(rel, files[rel]), {}

    def post(self, host, path, headers, body, timeout):
        assert host == "github.com" and path == f"/{REPO}.git/git-upload-pack"
        assert "Authorization" not in headers and headers["Git-Protocol"] == "version=2"
        if self.head_fails:
            raise OSError("down")
        out = b""
        for ref, sha in self.heads.items():
            line = f"{sha} refs/heads/{ref}\n".encode()
            out += f"{len(line) + 4:04x}".encode() + line
        return 200, out + b"0000"

    def api_calls(self):
        return [p for h, p in self.calls if h == "api.github.com"]

    def catalog_reads(self):
        return [p for h, p in self.calls if p.endswith("/strategies/catalog.json")]

    def file_reads(self):
        return [p for h, p in self.calls if h == "raw.githubusercontent.com" and not p.endswith("/catalog.json")]


@pytest.fixture
def github_with(monkeypatch):
    """github_with({repo path: bytes}) -> a FakeGitHub serving them, wired into _fetch."""
    import _fetch

    def make(files):
        gh = FakeGitHub(files)
        monkeypatch.setattr(_fetch, "_get", gh.get)
        monkeypatch.setattr(_fetch, "_post", gh.post)
        monkeypatch.setattr(_fetch, "_now", lambda: gh.now)
        return gh
    return make
