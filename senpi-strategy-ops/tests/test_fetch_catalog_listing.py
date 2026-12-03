"""The catalog listing is GitHub's tree API, and unauthenticated that is 60 calls an hour per IP.

A conditional request answered 304 still counts against that limit, so the listing is kept on the
box until the ref's head commit moves (asked of git's smart-HTTP endpoint, which the limit does not
count), or ten minutes when the head cannot be read, in the same file the runtime's catalog fetch
uses. When GitHub refuses, an older listing is used; with none, the error says when the limit resets.

Run: python3 -m pytest senpi-strategy-ops/tests/test_fetch_catalog_listing.py -q
"""
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "scripts"))

import _fetch  # noqa: E402

TREE = {"tree": [
    {"type": "blob", "path": "strategies/hawk/strategy.yaml"},
    {"type": "blob", "path": "strategies/hawk/main/runtime.yaml"},
]}
RESET = 1795613511  # 13:31:51 UTC


class Remote:
    def __init__(self):
        self.tree_status = 200
        self.tree_headers = {}
        self.listings = 0
        self.now = 1_000_000.0
        self.calls = []

    def get(self, host, path, accept, timeout):
        self.calls.append((host, path))
        if host == "api.github.com":
            self.listings += 1
            body = json.dumps(TREE).encode() if self.tree_status == 200 else b'{"message":"API rate limit exceeded"}'
            return self.tree_status, body, self.tree_headers
        return 200, b"x: 1\n", {}


@pytest.fixture
def remote(monkeypatch):
    r = Remote()
    monkeypatch.setattr(_fetch, "_get", r.get)
    monkeypatch.setattr(_fetch, "_now", lambda: r.now)
    return r


def test_ten_fetches_inside_ten_minutes_list_the_catalog_once(tmp_path, remote):
    for i in range(10):
        assert (_fetch.fetch_package("hawk", tmp_path / str(i)) / "strategy.yaml").exists()
        remote.now += 30
    assert remote.listings == 1
    remote.now += 600
    _fetch.fetch_package("hawk", tmp_path / "later")
    assert remote.listings == 2


def test_a_refusal_uses_the_last_listing_however_old(tmp_path, remote):
    _fetch.fetch_package("hawk", tmp_path / "a")
    remote.now += 86_400
    remote.tree_status, remote.tree_headers = 403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(RESET)}
    assert (_fetch.fetch_package("hawk", tmp_path / "b") / "strategy.yaml").exists()
    assert remote.listings == 2


@pytest.mark.parametrize("status", [403, 429])
def test_a_refusal_with_no_listing_says_when_the_limit_resets(tmp_path, remote, status):
    remote.tree_status, remote.tree_headers = status, {"x-ratelimit-reset": str(RESET)}
    remote.now = RESET - 42 * 60
    with pytest.raises(_fetch.FetchError) as e:
        _fetch.fetch_package("hawk", tmp_path)
    assert f"HTTP {status}" in str(e.value)
    assert "resets at 13:31 UTC, in 42 minutes" in str(e.value)


def test_the_listing_file_is_the_one_the_runtime_reads(tmp_path, remote):
    """Same directory, name and fields as senpi-trading-runtime src/deploy/batch/catalog-fetch.ts."""
    _fetch.fetch_package("hawk", tmp_path)
    f = os.path.join(os.environ["SENPI_CATALOG_CACHE_DIR"], "catalog-tree-Senpi-ai_senpi-skills_main.json")
    listing = json.load(open(f))
    assert listing == {"repo": "Senpi-ai/senpi-skills", "ref": "main", "fetchedAt": 1_000_000_000,
                       "paths": ["strategies/hawk/strategy.yaml", "strategies/hawk/main/runtime.yaml"]}


A, B = "a" * 40, "b" * 40


def ls_refs_reply(*refs):
    out = b""
    for line in refs:
        data = (line + "\n").encode()
        out += f"{len(data) + 4:04x}".encode() + data
    return out + b"0000"


class Git:
    """github.com's git-upload-pack: serves `refs`, records request bodies."""
    def __init__(self):
        self.refs = [f"{A} refs/heads/main"]
        self.fail = False
        self.bodies = []

    def post(self, host, path, headers, body, timeout):
        assert host == "github.com" and path == "/Senpi-ai/senpi-skills.git/git-upload-pack"
        assert "Authorization" not in headers and headers["Git-Protocol"] == "version=2"
        self.bodies.append(body)
        if self.fail:
            raise OSError("down")
        return 200, ls_refs_reply(*self.refs)


@pytest.fixture
def git(monkeypatch):
    g = Git()
    monkeypatch.setattr(_fetch, "_post", g.post)
    return g


def api_calls(remote):
    return [c for c in remote.calls if c[0] == "api.github.com"]


def test_an_unchanged_head_makes_no_api_call_after_the_first_listing(tmp_path, remote, git):
    _fetch.fetch_package("hawk", tmp_path / "a")
    remote.now += 86_400
    assert (_fetch.fetch_package("hawk", tmp_path / "b") / "strategy.yaml").exists()
    assert len(api_calls(remote)) == 1
    assert api_calls(remote)[0][1] == f"/repos/Senpi-ai/senpi-skills/git/trees/{A}?recursive=1"


def test_a_moved_head_lists_once_and_downloads_at_the_new_commit(tmp_path, remote, git, capsys):
    _fetch.fetch_package("hawk", tmp_path / "a")
    git.refs = [f"{B} refs/heads/main"]
    capsys.readouterr()
    _fetch.fetch_package("hawk", tmp_path / "b")
    assert [p for h, p in api_calls(remote)] == [f"/repos/Senpi-ai/senpi-skills/git/trees/{x}?recursive=1" for x in (A, B)]
    raws = [p for h, p in remote.calls if h == "raw.githubusercontent.com"]
    assert raws[-1].startswith(f"/Senpi-ai/senpi-skills/{B}/strategies/hawk/")
    assert raws[0].startswith(f"/Senpi-ai/senpi-skills/{A}/")
    assert f"read from GitHub at {B[:12]}" in capsys.readouterr().err


def test_a_served_listing_says_nothing(tmp_path, remote, git, capsys):
    _fetch.fetch_package("hawk", tmp_path / "a")
    capsys.readouterr()
    _fetch.fetch_package("hawk", tmp_path / "b")
    assert capsys.readouterr().err == ""


def test_a_failed_head_lookup_falls_back_to_ten_minutes(tmp_path, remote, git):
    git.fail = True
    _fetch.fetch_package("hawk", tmp_path / "a")
    remote.now += 300
    _fetch.fetch_package("hawk", tmp_path / "b")
    assert remote.listings == 1
    remote.now += 600
    _fetch.fetch_package("hawk", tmp_path / "c")
    assert remote.listings == 2
    assert api_calls(remote)[0][1] == "/repos/Senpi-ai/senpi-skills/git/trees/main?recursive=1"


def test_a_listing_without_a_commit_is_listed_once_then_served(tmp_path, remote, git):
    git.fail = True
    _fetch.fetch_package("hawk", tmp_path / "a")
    git.fail = False
    remote.now += 86_400
    _fetch.fetch_package("hawk", tmp_path / "b")
    _fetch.fetch_package("hawk", tmp_path / "c")
    assert remote.listings == 2


def test_a_refusal_with_a_cached_listing_serves_it_even_when_the_head_moved(tmp_path, remote, git):
    _fetch.fetch_package("hawk", tmp_path / "a")
    git.refs = [f"{B} refs/heads/main"]
    remote.tree_status = 403
    assert (_fetch.fetch_package("hawk", tmp_path / "b") / "strategy.yaml").exists()
    raws = [p for h, p in remote.calls if h == "raw.githubusercontent.com"]
    assert raws[-1].startswith(f"/Senpi-ai/senpi-skills/{A}/")


def test_the_listing_records_its_commit_and_the_strategy_dirs(tmp_path, remote, git, monkeypatch):
    tree = {"tree": TREE["tree"] + [{"type": "tree", "path": "strategies/hawk", "sha": "c" * 40},
                                    {"type": "tree", "path": "strategies/hawk/main", "sha": "d" * 40}]}
    monkeypatch.setattr(remote, "get", lambda h, p, a, t: (200, json.dumps(tree).encode(), {}) if h == "api.github.com" else (200, b"x", {}))
    monkeypatch.setattr(_fetch, "_get", remote.get)
    _fetch.fetch_package("hawk", tmp_path)
    f = os.path.join(os.environ["SENPI_CATALOG_CACHE_DIR"], "catalog-tree-Senpi-ai_senpi-skills_main.json")
    listing = json.load(open(f))
    assert listing["sha"] == A and listing["dirs"] == {"strategies/hawk": "c" * 40}


def test_a_commit_ref_is_its_own_head(tmp_path, remote, git):
    _fetch.fetch_package("hawk", tmp_path, ref=B)
    assert git.bodies == []
    assert api_calls(remote)[0][1].endswith(f"/trees/{B}?recursive=1")


def test_the_ls_refs_request_is_well_formed(git):
    _fetch._ref_head("Senpi-ai/senpi-skills", "dev", 5)
    body = git.bodies[0].decode()
    assert body == ("0014command=ls-refs\n0017object-format=sha1\n00010009peel\n"
                    "001eref-prefix refs/heads/dev\n001dref-prefix refs/tags/dev\n0000")


def test_a_prefix_matched_branch_is_not_mistaken_for_the_ref(git):
    git.refs = [f"{B} refs/heads/dev-test/cos1", f"{B} refs/heads/dev2", f"{A} refs/heads/dev"]
    assert _fetch._ref_head("Senpi-ai/senpi-skills", "dev", 5) == A
    git.refs = [f"{B} refs/heads/dev-test/cos1"]
    assert _fetch._ref_head("Senpi-ai/senpi-skills", "dev", 5) is None


def test_a_tag_uses_its_peeled_commit_and_a_branch_wins_over_a_tag(git):
    git.refs = [f"{B} refs/tags/v1 peeled:{A}"]
    assert _fetch._ref_head("Senpi-ai/senpi-skills", "v1", 5) == A
    git.refs = [f"{B} refs/tags/v1", f"{A} refs/heads/v1"]
    assert _fetch._ref_head("Senpi-ai/senpi-skills", "v1", 5) == A
