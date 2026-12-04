#!/usr/bin/env python3
"""Fetch a strategy package by id from the remote senpi-skills repo (stdlib only).

The agent host has the lifecycle SKILLS installed, but NOT the strategy packages — those live
in the repo under strategies/<id>/. So `deploy.py <id>` fetches the package on demand: read
strategies/catalog.json, which lists every package's files with their sha256, then download and
check each file from raw.githubusercontent.com.

senpi-skills is public, so this works unauthenticated. Override repo/ref via env or pass ref=.
GITHUB_TOKEN is used if present (private repos / higher rate limit).

Boxes share egress IPs and unauthenticated api.github.com allows 60 calls an hour per IP, so the
catalog path never calls it. Everything is read at the ref's head commit, asked of git's smart-HTTP
ls-refs on github.com (not under that limit). The listing is kept in $SENPI_CATALOG_CACHE_DIR
(default ~/.cache/senpi), in the file the runtime's catalog fetch (src/deploy/batch/catalog-fetch.ts)
reads and writes too, until the head moves; with the head unknown, for ten minutes; and served
however old when catalog.json cannot be read. Only an id catalog.json lacks lists the repo tree
through api.github.com, once per fetch. While catalog.json carries no file lists at all, the listing
is the repo tree from api.github.com instead (no `catalog` key), kept ten minutes and served however
old when GitHub refuses: at most one API call every ten minutes.

  fetch_package("spider", _pkg.strategies_root())   # -> writes <root>/spider/... , returns the dir

Callers pass the ABSOLUTE durable root (_pkg.strategies_root()), never a CWD-relative path — a
package fetched into a managed skill dir is destroyed on the next skill update.
"""
# Copyright 2026 Senpi (https://senpi.ai) — Apache-2.0
import hashlib
import http.client
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

REPO = os.environ.get("SENPI_SKILLS_REPO", "Senpi-ai/senpi-skills")
REF = os.environ.get("SENPI_SKILLS_REF", "main")
TOKEN = os.environ.get("GITHUB_TOKEN", "")
LISTING_FRESH_S = 600
_SHA = re.compile(r"^[0-9a-f]{40}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


class FetchError(Exception):
    pass


class CatalogNotFound(FetchError):
    """The catalog answered and has no such strategy. Every other failure is the catalog unreachable."""


def _get(host, path, accept, timeout):
    conn = http.client.HTTPSConnection(host, timeout=timeout)
    headers = {"User-Agent": "senpi-strategy-ops", "Accept": accept}
    if TOKEN:
        headers["Authorization"] = f"Bearer {TOKEN}"
    try:
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        body = resp.read()
        return resp.status, body, {k.lower(): v for k, v in resp.getheaders()}
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def _post(host, path, headers, body, timeout):
    conn = http.client.HTTPSConnection(host, timeout=timeout)
    try:
        conn.request("POST", path, body=body, headers=headers)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def _now():
    return time.time()


def _pkt(text):
    data = text.encode()
    return f"{len(data) + 4:04x}".encode() + data


def _ls_refs_body(ref):
    return b"".join([_pkt("command=ls-refs\n"), _pkt("object-format=sha1\n"), b"0001", _pkt("peel\n"),
                     _pkt(f"ref-prefix refs/heads/{ref}\n"), _pkt(f"ref-prefix refs/tags/{ref}\n"), b"0000"])


def _parse_ls_refs(body, ref):
    """sha of refs/heads/<ref>, else of refs/tags/<ref> (peeled when annotated). ref-prefix matches
    by prefix, so refs/heads/dev-test/x also comes back for ref=dev: only the exact name counts."""
    found, pos = {}, 0
    while pos + 4 <= len(body):
        try:
            n = int(body[pos:pos + 4], 16)
        except ValueError:
            return None
        if n == 0:
            break
        if n == 1:
            pos += 4
            continue
        if n < 4 or pos + n > len(body):
            return None
        parts = body[pos + 4:pos + n].decode("utf-8", "replace").rstrip("\n").split(" ")
        pos += n
        if len(parts) >= 2 and _SHA.match(parts[0]):
            peeled = next((a[len("peeled:"):] for a in parts[2:] if a.startswith("peeled:")), None)
            found[parts[1]] = peeled if peeled and _SHA.match(peeled) else parts[0]
    return found.get(f"refs/heads/{ref}") or found.get(f"refs/tags/{ref}")


def _ref_head(repo, ref, timeout):
    """The commit ref points at, asked of git's smart-HTTP endpoint (not under the REST API limit).
    None when it cannot be told."""
    if _SHA.match(ref):
        return ref
    if not re.match(r"^[A-Za-z0-9._/-]+$", ref):
        return None
    headers = {"Git-Protocol": "version=2", "Content-Type": "application/x-git-upload-pack-request",
               "Accept": "application/x-git-upload-pack-result", "User-Agent": "git/senpi-strategy-ops"}
    try:
        status, body = _post("github.com", f"/{repo}.git/git-upload-pack", headers, _ls_refs_body(ref), timeout)
        return _parse_ls_refs(body, ref) if status == 200 else None
    except Exception:  # noqa: BLE001
        return None


def _listing_file(repo, ref):
    root = os.environ.get("SENPI_CATALOG_CACHE_DIR", "").strip() or os.path.join(Path.home(), ".cache", "senpi")
    return Path(root) / f"catalog-tree-{re.sub(r'[^A-Za-z0-9._-]', '_', f'{repo}@{ref}')}.json"


def _read_listing(path, repo, ref):
    try:
        listing = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (not isinstance(listing, dict) or listing.get("repo") != repo or listing.get("ref") != ref
            or not isinstance(listing.get("fetchedAt"), (int, float)) or not isinstance(listing.get("paths"), list)):
        return None
    if "catalog" in listing and not (isinstance(listing["catalog"], dict) and listing["catalog"]):
        return None  # an empty catalog (3.43.47 wrote one for catalog.json without files) is no listing, nor a tree listing
    return listing


def _write_listing(path, listing):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(listing), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass  # the listing still serves this fetch; the next one asks GitHub again


def _refusal(status, headers, what, repo, ref, now):
    def num(name):
        try:
            return float(headers.get(name, ""))
        except ValueError:
            return 0.0
    reset = num("x-ratelimit-reset") or (now + num("retry-after") if num("retry-after") else 0)
    head = (f"GitHub refused {what} for {repo}@{ref} (HTTP {status}: this box's address used up "
            f"GitHub's 60 unauthenticated calls for the hour)")
    if not reset:
        return f"{head}. Try again in an hour."
    at = datetime.fromtimestamp(reset, timezone.utc).strftime("%H:%M")
    minutes = max(1, -(-int(reset - now) // 60))
    return f"{head}. The limit resets at {at} UTC, in {minutes} minute{'' if minutes == 1 else 's'}; try again then."


def _catalog_from_json(raw):
    """{id: {version, files}} from catalog.json's skills[]; a record without a well-formed `files`
    list is left out, so its id falls back to the tree. None when the body is not a catalog."""
    try:
        skills = json.loads(raw).get("skills")
    except (ValueError, AttributeError):
        return None
    if not isinstance(skills, list):
        return None
    catalog = {}
    for rec in skills:
        if not isinstance(rec, dict) or not isinstance(rec.get("id"), str):
            continue
        files = rec.get("files")
        if isinstance(files, list) and files and all(
                isinstance(f, dict) and isinstance(f.get("path"), str)
                and isinstance(f.get("sha256"), str) and _SHA256.match(f["sha256"]) for f in files):
            catalog[rec["id"]] = {"version": rec.get("version"),
                                  "files": [{"path": f["path"], "sha256": f["sha256"]} for f in files]}
    return catalog


def _catalog_listing(repo, ref, timeout):
    """The listing: {repo, ref, fetchedAt, sha?, paths, catalog?} (the file the runtime's catalog
    fetch shares). Kept while the ref's head is the commit it was read at; with the head unknown,
    for ten minutes. Else catalog.json is read from raw at the head. A catalog.json with no file
    lists gives the repo tree instead (no `catalog`), kept ten minutes."""
    now = _now()
    path = _listing_file(repo, ref)
    cached = _read_listing(path, repo, ref)
    head = _ref_head(repo, ref, timeout)
    has_catalog = bool(cached) and "catalog" in cached
    fresh = bool(cached) and 0 <= now * 1000 - cached["fetchedAt"] < LISTING_FRESH_S * 1000
    if has_catalog:
        if head and cached.get("sha") == head:
            return cached
        if head is None and fresh:
            return cached
    elif fresh and (head is None or cached.get("sha") == head):
        return cached
    at = head or ref
    status, raw, headers, err = None, b"", {}, None
    try:
        status, raw, headers = _get("raw.githubusercontent.com", f"/{repo}/{at}/strategies/catalog.json",
                                    "*/*", timeout)
    except Exception as e:  # noqa: BLE001
        err = e
    catalog = _catalog_from_json(raw) if status == 200 else None
    if catalog == {}:
        if cached and not has_catalog and fresh:
            return cached  # the head moved within ten minutes: the tree listing still stands
        return _tree_listing(repo, ref, at, head, cached, path, now, timeout)
    if catalog is None:
        if cached:
            return cached
        if status in (403, 429):
            raise FetchError(_refusal(status, headers, "the strategy catalog", repo, ref, now))
        reason = err or (f"HTTP {status}" if status != 200 else "not a catalog")
        raise FetchError(f"strategy catalog unreachable for {repo}@{ref}: strategies/catalog.json "
                         f"from raw.githubusercontent.com at {at[:12]}: {reason}")
    listing = {"repo": repo, "ref": ref, "fetchedAt": int(now * 1000),
               "paths": [f"strategies/{sid}/{f['path']}" for sid, rec in catalog.items() for f in rec["files"]],
               "catalog": catalog}
    if head:
        listing["sha"] = head
    _write_listing(path, listing)
    why = ("no cached listing" if not cached else "old tree listing" if not has_catalog
           else "head unknown, listing over ten minutes old" if head is None
           else f"{ref} moved" if cached.get("sha") else "listing had no commit")
    print(f"[senpi-strategy-ops] catalog.json read at {at[:12]} ({why})", file=sys.stderr)
    return listing


def _tree_listing(repo, ref, at, head, cached, path, now, timeout):
    """The listing while catalog.json carries no file lists: the repo tree from api.github.com (one
    call), cached without `catalog`; when GitHub refuses or fails, any cached listing however old."""
    try:
        paths = _repo_tree(repo, ref, at, timeout, "catalog.json lists no files")
    except FetchError:
        if cached:
            return cached
        raise
    listing = {"repo": repo, "ref": ref, "fetchedAt": int(now * 1000), "paths": paths}
    if head:
        listing["sha"] = head
    _write_listing(path, listing)
    return listing


def _packages(paths):
    """{id: [(path under strategies/<id>/, None)]} from repo paths: no digest to check."""
    out = {}
    for p in paths:
        parts = p.split("/", 2)
        if len(parts) == 3 and parts[0] == "strategies" and parts[2]:
            out.setdefault(parts[1], []).append((parts[2], None))
    return out


def _repo_tree(repo, ref, at, timeout, why):
    """Every file path in the repo tree at `at`: one api.github.com call."""
    try:
        status, raw, headers = _get("api.github.com", f"/repos/{repo}/git/trees/{at}?recursive=1",
                                    "application/vnd.github+json", timeout)
    except Exception as e:  # noqa: BLE001
        raise FetchError(f"GitHub tree API unreachable for {repo}@{ref}: {e}")
    print(f"[senpi-strategy-ops] listed the repo tree at {at[:12]} through api.github.com "
          f"(HTTP {status}): {why}", file=sys.stderr)
    if status in (403, 429):
        raise FetchError(_refusal(status, headers, "the repo tree listing", repo, ref, _now()))
    if status != 200:
        raise FetchError(f"GitHub tree API HTTP {status} for {repo}@{ref}")
    try:
        tree = json.loads(raw).get("tree", [])
    except (ValueError, AttributeError) as e:
        raise FetchError(f"bad tree JSON from GitHub: {e}")
    return [t["path"] for t in tree if t.get("type") == "blob" and isinstance(t.get("path"), str)]


def _resolve(strategy_id, packages):
    """The package id strategy_id names: itself, else the template a fork `<username>-<template>`
    was made from. None when neither is there."""
    if strategy_id in packages:
        return strategy_id
    if "-" not in strategy_id:
        return None
    # A DEPLOYED package is normally the user's fork, named "<username>-<template>". The fork
    # exists only on that user's box; the repo only ever carries the template. So once the local
    # copy is gone — closed, or deleted by hand — "reinstall <username>-athena" has to resolve
    # to strategies/athena/, or the id reads as a package that simply does not exist.
    #
    # Match the SUFFIX against the templates the repo actually carries, rather than splitting on
    # the first "-": a Senpi username may contain hyphens ("john-doe-athena") and guessing the
    # split point gets those wrong. Longest match first so a template cannot be shadowed by a
    # shorter one that happens to be a suffix of it (athena-x vs athena).
    return next((c for c in sorted(packages, key=len, reverse=True) if strategy_id.endswith(f"-{c}")), None)


BUNDLED_CATALOG = Path(__file__).resolve().parents[2] / "senpi-strategy-discover" / "catalog.json"


def _skill_ids(raw):
    try:
        skills = json.loads(raw).get("skills")
    except (ValueError, AttributeError):
        return set()
    return {s["id"] for s in skills if isinstance(s, dict) and isinstance(s.get("id"), str)} if isinstance(skills, list) else set()


def catalog_ids(ref=None, repo=None, timeout=10):
    """The catalog's strategy ids: the cached listing however old and the catalog.json installed with
    senpi-strategy-discover, both on disk; with neither, `strategies/catalog.json` on raw. None when no
    source can be read."""
    ref, repo = ref or REF, repo or REPO
    ids = set()
    cached = _read_listing(_listing_file(repo, ref), repo, ref)
    if cached:
        ids |= set(cached["catalog"]) if isinstance(cached.get("catalog"), dict) else set()
        ids |= {p.split("/")[1] for p in cached["paths"] if p.startswith("strategies/") and p.count("/") == 2
                and p.endswith("/strategy.yaml")}
    try:
        ids |= _skill_ids(BUNDLED_CATALOG.read_bytes())
    except OSError:
        pass
    if ids:
        return ids
    try:
        status, raw, _ = _get("raw.githubusercontent.com", f"/{repo}/{ref}/strategies/catalog.json", "*/*", timeout)
    except (OSError, http.client.HTTPException):
        return None
    return (_skill_ids(raw) or None) if status == 200 else None


def catalog_record(strategy_id, ref=None, repo=None, timeout=10):
    """The record catalog.json lists for `strategy_id` (its `leverage_max`, `assets` and the rest):
    `strategies/catalog.json` on raw at the ref, else the catalog.json installed with
    senpi-strategy-discover. The cached listing is not read: it keeps only each id's files. None when no
    source lists it."""
    ref, repo = ref or REF, repo or REPO
    sources = []
    try:
        status, raw, _ = _get("raw.githubusercontent.com", f"/{repo}/{ref}/strategies/catalog.json", "*/*", timeout)
        if status == 200:
            sources.append(raw)
    except (OSError, http.client.HTTPException):
        pass
    try:
        sources.append(BUNDLED_CATALOG.read_bytes())
    except OSError:
        pass
    for raw in sources:
        try:
            skills = json.loads(raw).get("skills")
        except (ValueError, AttributeError):
            continue
        for rec in skills if isinstance(skills, list) else []:
            if isinstance(rec, dict) and rec.get("id") == strategy_id:
                return rec
    return None


def _out_path(dest_root, tree_path):
    """Local dest for a remote tree entry (strategies/<id>/...), refusing any path that escapes
    dest_root. Defense-in-depth: git won't emit `..` in tree paths, but the repo/ref this fetches
    from are env-overridable (SENPI_SKILLS_REPO/_REF)."""
    out = Path(dest_root) / tree_path[len("strategies/"):]
    try:  # relative_to+ValueError, not is_relative_to: hosts are documented Python 3.8+
        out.resolve().relative_to(Path(dest_root).resolve())
    except ValueError:
        raise FetchError(f"remote tree entry {tree_path!r} escapes the dest root — refusing")
    return out


def fetch_package(strategy_id, dest_root, ref=None, repo=None, timeout=30):
    """Download strategies/<strategy_id>/ from the remote repo into <dest_root>/<strategy_id>.

    Returns the local package Path. Raises FetchError on any network / not-found / digest failure,
    writing nothing.
    """
    ref = ref or REF
    repo = repo or REPO
    listing = _catalog_listing(repo, ref, timeout)
    at = listing.get("sha") if isinstance(listing.get("sha"), str) else ref
    catalog = listing.get("catalog")
    if isinstance(catalog, dict):
        packages = {sid: [(f["path"], f["sha256"]) for f in rec["files"]] for sid, rec in catalog.items()}
    else:
        packages = _packages(listing["paths"])
    base = _resolve(strategy_id, packages)
    if base is None and isinstance(catalog, dict):
        packages = _packages(_repo_tree(repo, ref, at, timeout, "the id is not in catalog.json"))
        base = _resolve(strategy_id, packages)
    if base is None:
        raise CatalogNotFound(
            f"strategy {strategy_id!r} not found under strategies/ on {repo}@{ref}. "
            f"A deployed package is usually a FORK named <username>-<template> and only the "
            f"template is in the repo — try the template id alone. Do not look for a GitHub "
            f"user or repo by that name: the prefix is a Senpi username.")
    # ALWAYS the id the CALLER asked for. deploy.py and close.py both rebuild this path from the id
    # they passed, so writing the template's own name instead means the package they just downloaded
    # is invisible to them — the download succeeds and the caller reports "no strategy.yaml", which
    # is both false and points away from the cause.
    dest = Path(dest_root) / strategy_id
    prefix = f"strategies/{strategy_id}/"
    downloaded = []
    for rel, digest in packages[base]:
        # The prefix is ours and only the relative tail comes from the listing, so _out_path's
        # traversal guard still governs every byte of the path it sees.
        out = _out_path(dest_root, prefix + rel)
        status, content, _ = _get("raw.githubusercontent.com",
                                  f"/{repo}/{at}/{quote(f'strategies/{base}/{rel}')}", "*/*", timeout)
        if status != 200:
            raise FetchError(f"raw fetch HTTP {status} for strategies/{base}/{rel}")
        if digest and hashlib.sha256(content).hexdigest() != digest:
            raise FetchError(
                f"strategies/{base}/{rel} at {at[:12]} does not match the sha256 catalog.json lists for it: "
                f"the catalog's file list does not match its files. Nothing was installed; try again later.")
        downloaded.append((out, content))
    for out, content in downloaded:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(content)
    if base != strategy_id:
        # Say it. The fork is the user's Make It Yours copy; handing back the pristine template
        # under the fork's name without a word means any tuning they did is silently not there.
        print(f"[senpi-strategy-ops] {strategy_id!r} is not in the repo — fetched the "
              f"{base!r} template under that name. Any local edits the fork had are "
              f"NOT in this copy.", file=sys.stderr)
    return dest
