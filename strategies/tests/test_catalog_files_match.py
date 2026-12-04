"""catalog.json's per-strategy `files` list is what boxes download from raw.githubusercontent.com and
check byte for byte. A file added, removed or edited without regenerating the catalog makes every
fetch of that strategy refuse, so the list has to match the repo.

Run: python3 -m pytest strategies/tests/test_catalog_files_match.py -q
"""
import json
import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "senpi-trading-runtime", "scripts"))

import gen_catalog  # noqa: E402

REGEN = "run `python3 senpi-trading-runtime/scripts/gen_catalog.py` and commit catalog.json"


def _first_difference(listed, actual):
    listed, actual = {f["path"]: f["sha256"] for f in listed}, {f["path"]: f["sha256"] for f in actual}
    for path in sorted(set(listed) | set(actual)):
        if path not in actual:
            return f"{path} is listed but not in the repo"
        if path not in listed:
            return f"{path} is in the repo but not listed"
        if listed[path] != actual[path]:
            return f"{path} has sha256 {actual[path]} but catalog.json lists {listed[path]}"
    return None


def test_every_catalog_file_list_matches_the_repo():
    with open(os.path.join(ROOT, "strategies", "catalog.json"), encoding="utf-8") as f:
        skills = json.load(f)["skills"]
    blobs = gen_catalog._git_blobs(ROOT)
    stale = []
    for s in skills:
        diff = _first_difference(s.get("files") or [], gen_catalog.package_files(s["id"], blobs, ROOT))
        if diff:
            stale.append(f"strategies/{s['id']}: {diff}")
    assert not stale, f"catalog.json file lists are stale; {REGEN}:\n  " + "\n  ".join(stale)
