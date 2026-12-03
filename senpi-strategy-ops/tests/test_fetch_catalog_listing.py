"""A package fetch never calls api.github.com for an id catalog.json lists.

Unauthenticated, that API allows 60 calls an hour per IP, and boxes share their IPs. So the ref's
head comes from git's smart-HTTP ls-refs, catalog.json and the package files come from
raw.githubusercontent.com at that head, and each file is checked against the sha256 catalog.json
lists for it. The listing is kept in the file the runtime's catalog fetch shares until the head
moves, or ten minutes when the head cannot be read.

Run: python3 -m pytest senpi-strategy-ops/tests/test_fetch_catalog_listing.py -q
"""
import hashlib
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "scripts"))

import _fetch  # noqa: E402

A, B = "a" * 40, "b" * 40
RESET = 1795613511  # 13:31:51 UTC
FILES = {
    "strategies/hawk/strategy.yaml": b"id: hawk\nversion: 1.0.0\n",
    "strategies/hawk/main/runtime.yaml": b"name: hawk\n",
    "strategies/crane/strategy.yaml": b"id: crane\n",
}


@pytest.fixture
def gh(github_with):
    return github_with(FILES)


def listing_file():
    return os.path.join(os.environ["SENPI_CATALOG_CACHE_DIR"], "catalog-tree-Senpi-ai_senpi-skills_main.json")


def test_a_fetch_reads_catalog_json_and_the_files_at_the_head_without_the_api(tmp_path, gh):
    dest = _fetch.fetch_package("hawk", tmp_path)
    assert (dest / "strategy.yaml").read_bytes() == FILES["strategies/hawk/strategy.yaml"]
    assert (dest / "main" / "runtime.yaml").read_bytes() == FILES["strategies/hawk/main/runtime.yaml"]
    assert gh.api_calls() == []
    assert gh.catalog_reads() == [f"/Senpi-ai/senpi-skills/{A}/strategies/catalog.json"]
    assert all(p.startswith(f"/Senpi-ai/senpi-skills/{A}/strategies/hawk/") for p in gh.file_reads())


def test_an_unchanged_head_reads_catalog_json_once(tmp_path, gh):
    _fetch.fetch_package("hawk", tmp_path / "a")
    gh.now += 86_400
    assert (_fetch.fetch_package("hawk", tmp_path / "b") / "strategy.yaml").exists()
    assert len(gh.catalog_reads()) == 1
    assert gh.api_calls() == []


def test_a_moved_head_reads_catalog_json_once_at_the_new_commit(tmp_path, gh, capsys):
    _fetch.fetch_package("hawk", tmp_path / "a")
    gh.move("main", B, {**FILES, "strategies/hawk/strategy.yaml": b"id: hawk\nversion: 1.1.0\n"})
    capsys.readouterr()
    dest = _fetch.fetch_package("hawk", tmp_path / "b")
    assert gh.catalog_reads() == [f"/Senpi-ai/senpi-skills/{x}/strategies/catalog.json" for x in (A, B)]
    assert gh.file_reads()[-1].startswith(f"/Senpi-ai/senpi-skills/{B}/strategies/hawk/")
    assert (dest / "strategy.yaml").read_bytes() == b"id: hawk\nversion: 1.1.0\n"
    assert f"catalog.json read at {B[:12]} (main moved)" in capsys.readouterr().err
    assert gh.api_calls() == []


def test_a_served_listing_says_nothing(tmp_path, gh, capsys):
    _fetch.fetch_package("hawk", tmp_path / "a")
    capsys.readouterr()
    _fetch.fetch_package("hawk", tmp_path / "b")
    assert capsys.readouterr().err == ""


def test_an_unknown_head_reuses_the_listing_for_ten_minutes(tmp_path, gh):
    gh.head_fails = True
    _fetch.fetch_package("hawk", tmp_path / "a")
    gh.now += 300
    _fetch.fetch_package("hawk", tmp_path / "b")
    assert gh.catalog_reads() == ["/Senpi-ai/senpi-skills/main/strategies/catalog.json"]
    gh.now += 600
    _fetch.fetch_package("hawk", tmp_path / "c")
    assert len(gh.catalog_reads()) == 2
    assert gh.api_calls() == []


def test_an_old_tree_listing_is_reread_once_from_catalog_json(tmp_path, gh):
    """A tree listing stands ten minutes (it may be one written while catalog.json had no file lists)."""
    os.makedirs(os.path.dirname(listing_file()), exist_ok=True)
    with open(listing_file(), "w") as f:
        json.dump({"repo": "Senpi-ai/senpi-skills", "ref": "main", "fetchedAt": int((gh.now - 600) * 1000), "sha": A,
                   "paths": list(FILES), "dirs": {"strategies/hawk": "c" * 40}}, f)
    _fetch.fetch_package("hawk", tmp_path / "a")
    _fetch.fetch_package("hawk", tmp_path / "b")
    assert len(gh.catalog_reads()) == 1
    assert gh.api_calls() == []
    assert "catalog" in json.load(open(listing_file()))


def test_the_listing_file_is_the_one_the_runtime_reads(tmp_path, gh):
    """Same directory, name and fields as senpi-trading-runtime src/deploy/batch/catalog-fetch.ts."""
    _fetch.fetch_package("hawk", tmp_path)

    def entry(rel, sid):
        return {"path": rel, "sha256": hashlib.sha256(FILES[f"strategies/{sid}/{rel}"]).hexdigest()}
    assert json.load(open(listing_file())) == {
        "repo": "Senpi-ai/senpi-skills", "ref": "main", "fetchedAt": 1_000_000_000, "sha": A,
        "paths": ["strategies/crane/strategy.yaml", "strategies/hawk/main/runtime.yaml", "strategies/hawk/strategy.yaml"],
        "catalog": {"crane": {"version": "1.0.0", "files": [entry("strategy.yaml", "crane")]},
                    "hawk": {"version": "1.0.0", "files": [entry("main/runtime.yaml", "hawk"), entry("strategy.yaml", "hawk")]}},
    }


def test_a_file_that_does_not_match_its_sha256_fails_the_fetch_and_installs_nothing(tmp_path, gh):
    gh.served["strategies/hawk/strategy.yaml"] = b"id: hawk\nversion: 6.6.6\n"
    with pytest.raises(_fetch.FetchError) as e:
        _fetch.fetch_package("hawk", tmp_path)
    assert "strategies/hawk/strategy.yaml" in str(e.value)
    assert "does not match" in str(e.value) and "try again later" in str(e.value)
    assert not (tmp_path / "hawk").exists()


def test_an_id_catalog_json_lacks_lists_the_tree_once_and_does_not_cache_it(tmp_path, gh, capsys):
    gh.uncataloged = {"crane"}
    dest = _fetch.fetch_package("crane", tmp_path / "a")
    assert (dest / "strategy.yaml").read_bytes() == b"id: crane\n"
    assert gh.api_calls() == [f"/repos/Senpi-ai/senpi-skills/git/trees/{A}?recursive=1"]
    assert "through api.github.com" in capsys.readouterr().err
    assert "crane" not in json.load(open(listing_file()))["catalog"]
    _fetch.fetch_package("hawk", tmp_path / "b")
    assert len(gh.api_calls()) == 1


def test_a_fork_resolves_against_catalog_ids_without_the_api(tmp_path, gh):
    dest = _fetch.fetch_package("john-doe-hawk", tmp_path)
    assert dest == tmp_path / "john-doe-hawk"
    assert (dest / "main" / "runtime.yaml").exists()
    assert gh.api_calls() == []


@pytest.mark.parametrize("status", [403, 429])
def test_a_refused_tree_listing_says_when_the_limit_resets(tmp_path, gh, status):
    gh.uncataloged = {"crane"}
    gh.tree_status, gh.tree_headers = status, {"x-ratelimit-reset": str(RESET)}
    gh.now = RESET - 42 * 60
    with pytest.raises(_fetch.FetchError) as e:
        _fetch.fetch_package("crane", tmp_path)
    assert f"HTTP {status}" in str(e.value)
    assert "resets at 13:31 UTC, in 42 minutes" in str(e.value)


def test_an_unreadable_catalog_serves_the_last_listing_however_old(tmp_path, gh):
    _fetch.fetch_package("hawk", tmp_path / "a")
    gh.move("main", B)
    gh.now += 86_400
    gh.catalog_status = 503
    assert (_fetch.fetch_package("hawk", tmp_path / "b") / "strategy.yaml").exists()
    assert gh.file_reads()[-1].startswith(f"/Senpi-ai/senpi-skills/{A}/")


def test_an_unreadable_catalog_with_no_listing_does_not_blame_the_api_limit(tmp_path, gh):
    gh.catalog_status = 503
    with pytest.raises(_fetch.FetchError) as e:
        _fetch.fetch_package("hawk", tmp_path)
    assert "catalog unreachable" in str(e.value) and "HTTP 503" in str(e.value)
    assert "60" not in str(e.value)
    assert gh.api_calls() == []


def test_a_commit_ref_is_its_own_head(tmp_path, gh, monkeypatch):
    gh.move("main", B)
    asked = []
    monkeypatch.setattr(_fetch, "_post", lambda *a, **k: asked.append(a))
    _fetch.fetch_package("hawk", tmp_path, ref=A)
    assert asked == []
    assert gh.catalog_reads() == [f"/Senpi-ai/senpi-skills/{A}/strategies/catalog.json"]
    assert all(f"/{A}/" in p for p in gh.file_reads())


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
        self.bodies = []

    def post(self, host, path, headers, body, timeout):
        assert "Authorization" not in headers and headers["Git-Protocol"] == "version=2"
        self.bodies.append(body)
        return 200, ls_refs_reply(*self.refs)


@pytest.fixture
def git(monkeypatch):
    g = Git()
    monkeypatch.setattr(_fetch, "_post", g.post)
    return g


def test_the_ls_refs_request_is_well_formed(git):
    _fetch._ref_head("Senpi-ai/senpi-skills", "dev", 5)
    body = git.bodies[0].decode()
    assert body == ("0014command=ls-refs\n0017object-format=sha1\n00010009peel\n"
                    "001eref-prefix refs/heads/dev\n001dref-prefix refs/tags/dev\n0000")


def test_a_commit_ref_asks_nothing(git):
    assert _fetch._ref_head("Senpi-ai/senpi-skills", B, 5) == B
    assert git.bodies == []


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


_CATALOG_IDS = _fetch.catalog_ids  # conftest stubs it for every other test


@pytest.fixture
def no_bundled_catalog(tmp_path, monkeypatch):
    monkeypatch.setattr(_fetch, "BUNDLED_CATALOG", tmp_path / "absent.json")


def test_catalog_ids_come_from_the_listing_however_old(tmp_path, github_with, no_bundled_catalog):
    gh = github_with({"strategies/hawk/strategy.yaml": b"id: hawk\n"})
    _fetch.fetch_package("hawk", tmp_path / "a")
    gh.now += 86_400
    gh.catalog_status = 503
    assert _CATALOG_IDS() == {"hawk"}


def test_catalog_ids_come_from_raw_catalog_json_without_a_listing(github_with, no_bundled_catalog):
    github_with({"strategies/hawk/strategy.yaml": b"id: hawk\n", "strategies/polar/strategy.yaml": b"id: polar\n"})
    assert _CATALOG_IDS() == {"hawk", "polar"}


def test_catalog_ids_are_unknown_when_raw_is_unreachable(monkeypatch, no_bundled_catalog):
    def refused(*a):
        raise ConnectionRefusedError(111, "refused")
    monkeypatch.setattr(_fetch, "_get", refused)
    assert _CATALOG_IDS() is None


def test_catalog_ids_come_from_the_installed_discover_catalog_with_raw_unreachable(monkeypatch):
    def refused(*a):
        raise ConnectionRefusedError(111, "refused")
    monkeypatch.setattr(_fetch, "_get", refused)
    ids = _CATALOG_IDS()
    assert {"hawk", "polar"} <= ids, sorted(ids)[:5]


class TestCatalogJsonWithoutFiles:
    """senpi-skills main before the generator wrote `files`: records carry no file lists, so the
    listing is the repo tree, as the runtime's catalog fetch does, one api.github.com call every ten
    minutes, and any cached listing when GitHub refuses."""

    @pytest.fixture
    def gh(self, github_with):
        g = github_with({**FILES, "strategies/hawk/main/scan.py": b"print(1)\n"})
        g.no_files = True
        return g

    def test_five_fetches_in_a_minute_make_one_api_call_and_a_sixth_while_refused_is_served_from_cache(self, tmp_path, gh):
        for i in range(5):
            dest = _fetch.fetch_package("hawk", tmp_path / f"q{i}")
            assert (dest / "main" / "scan.py").read_bytes() == b"print(1)\n"
            gh.now += 12
        assert gh.api_calls() == [f"/repos/Senpi-ai/senpi-skills/git/trees/{A}?recursive=1"]
        cached = json.load(open(listing_file()))
        assert sorted(cached) == ["fetchedAt", "paths", "ref", "repo", "sha"] and cached["sha"] == A

        gh.tree_status, gh.tree_headers = 403, {"x-ratelimit-reset": str(RESET)}
        assert (_fetch.fetch_package("hawk", tmp_path / "sixth") / "main" / "scan.py").exists()
        assert len(gh.api_calls()) == 1
        gh.now += 11 * 60
        assert (_fetch.fetch_package("hawk", tmp_path / "later") / "main" / "scan.py").exists()
        assert len(gh.api_calls()) == 2

    def test_a_fork_and_another_id_resolve_from_the_tree_listing_with_no_further_call(self, tmp_path, gh):
        _fetch.fetch_package("hawk", tmp_path / "a")
        assert (_fetch.fetch_package("john-doe-crane", tmp_path / "b") / "strategy.yaml").read_bytes() == b"id: crane\n"
        with pytest.raises(_fetch.CatalogNotFound):
            _fetch.fetch_package("falcon", tmp_path / "c")
        assert len(gh.api_calls()) == 1

    def test_a_refused_tree_with_no_listing_says_when_the_limit_resets(self, tmp_path, gh):
        gh.tree_status, gh.tree_headers = 403, {"x-ratelimit-reset": str(RESET)}
        gh.now = RESET - 42 * 60
        with pytest.raises(_fetch.FetchError) as e:
            _fetch.fetch_package("hawk", tmp_path)
        assert "HTTP 403" in str(e.value) and "resets at 13:31 UTC, in 42 minutes" in str(e.value)

    def test_file_lists_arriving_are_taken_once_the_head_moves(self, tmp_path, gh):
        _fetch.fetch_package("hawk", tmp_path / "a")
        gh.no_files = False
        gh.move("main", B)
        gh.now += 11 * 60
        _fetch.fetch_package("hawk", tmp_path / "b")
        assert len(gh.api_calls()) == 1
        assert "hawk" in json.load(open(listing_file()))["catalog"]

    def test_an_empty_cached_catalog_is_no_listing(self, tmp_path, github_with):
        """3.43.47 cached `catalog: {}` at the head for a catalog.json without file lists."""
        gh = github_with(FILES)
        os.makedirs(os.path.dirname(listing_file()), exist_ok=True)
        with open(listing_file(), "w") as f:
            json.dump({"repo": "Senpi-ai/senpi-skills", "ref": "main", "fetchedAt": int(gh.now * 1000), "sha": A,
                       "paths": [], "catalog": {}}, f)
        assert (_fetch.fetch_package("hawk", tmp_path) / "strategy.yaml").exists()
        assert len(gh.catalog_reads()) == 1 and gh.api_calls() == []
