#!/usr/bin/env python3
"""Fail a PR that changes skill text the Senpi plugin also carries, unless its body names the plugin PR.

The plugin (Senpi-ai/senpi-plugin) rewrites these skills for its connector tools, so nothing copies a
change across: without a line in the PR body, Claude, Codex and Cursor users keep the old rules.

  Plugin: https://github.com/Senpi-ai/senpi-plugin/pull/<n>
  Plugin: n/a <reason>          (box-only, a template, a version bump the plugin doesn't carry, ...)

A change to a mapped file that touches only its `version:` line needs no line.

Usage: check_plugin_mirror.py --base <sha> --head <sha> (--body-file F | env PR_BODY) [--no-network]
"""
import argparse, fnmatch, json, os, pathlib, re, subprocess, sys, urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
MAP = json.loads((ROOT / "scripts" / "plugin_mirror.json").read_text())
LINE = re.compile(r"^\s*Plugin:\s*(?:https://github\.com/(?P<repo>[\w.-]+/[\w.-]+)/pull/(?P<n>\d+)|n/a\b\s*(?P<why>.*))\s*$",
                  re.IGNORECASE | re.MULTILINE)
VERSION = re.compile(r"^\s*version:\s*\S")


def plugin_for(path):
    for row in MAP["map"]:
        if any(fnmatch.fnmatchcase(path, g) for g in row["skills"]):
            return row["plugin"]
    return None


def version_only(diff):
    changed = [l[1:] for l in diff.splitlines()
               if l[:1] in "+-" and not l.startswith(("+++", "---"))]
    return bool(changed) and all(VERSION.match(l) for l in changed)


def plugin_line(body):
    """('pr', repo, n), ('na', reason), or None. A bare 'n/a' with no reason is None."""
    m = LINE.search(body or "")
    if not m:
        return None
    if m["n"]:
        return ("pr", m["repo"], int(m["n"]))
    return ("na", m["why"].strip()) if m["why"].strip() else None


def mapped_changes(base, head):
    names = subprocess.run(["git", "diff", "--name-only", f"{base}...{head}"], cwd=ROOT,
                           check=True, capture_output=True, text=True).stdout.split()
    out = []
    for p in names:
        target = plugin_for(p)
        if not target:
            continue
        diff = subprocess.run(["git", "diff", "-U0", f"{base}...{head}", "--", p], cwd=ROOT,
                              check=True, capture_output=True, text=True).stdout
        if not version_only(diff):
            out.append((p, target))
    return out


def pr_state(repo, n):
    req = urllib.request.Request(f"https://api.github.com/repos/{repo}/pulls/{n}",
                                 headers={"Accept": "application/vnd.github+json", "User-Agent": "plugin-mirror-check"})
    if os.environ.get("GITHUB_TOKEN"):
        req.add_header("Authorization", f"Bearer {os.environ['GITHUB_TOKEN']}")
    with urllib.request.urlopen(req, timeout=20) as r:
        d = json.load(r)
    return "merged" if d.get("merged_at") else d["state"]


def check(changes, body, network=True):
    """Returns (ok, message lines)."""
    if not changes:
        return True, ["No plugin-mirrored skill text changed."]
    lines = ["Skill text the Senpi plugin also carries changed:"]
    lines += [f"  {p} -> {MAP['plugin_repo']} {t}" for p, t in changes]
    found = plugin_line(body)
    if found is None:
        lines += ["", "Add one line to the PR body:",
                  f"  Plugin: https://github.com/{MAP['plugin_repo']}/pull/<n>   (the plugin PR with the same rule)",
                  "  Plugin: n/a <reason>                                      (why plugin users need no change)"]
        return False, lines
    if found[0] == "na":
        return True, lines + [f"Plugin: n/a, {found[1]}"]
    _, repo, n = found
    if repo.lower() != MAP["plugin_repo"].lower():
        return False, lines + [f"Plugin: links {repo}#{n}, not a {MAP['plugin_repo']} PR."]
    if network:
        try:
            state = pr_state(repo, n)
        except Exception as e:  # the link is still named; a failed read must not block the PR
            return True, lines + [f"Plugin: {repo}#{n} (state not read: {e})"]
        if state == "closed":
            return False, lines + [f"Plugin: {repo}#{n} is closed without merging. Link the PR that carries it."]
        return True, lines + [f"Plugin: {repo}#{n} ({state})"]
    return True, lines + [f"Plugin: {repo}#{n}"]


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--base", required=True)
    ap.add_argument("--head", required=True)
    ap.add_argument("--body-file")
    ap.add_argument("--no-network", action="store_true")
    a = ap.parse_args()
    body = pathlib.Path(a.body_file).read_text() if a.body_file else os.environ.get("PR_BODY", "")
    ok, lines = check(mapped_changes(a.base, a.head), body, network=not a.no_network)
    print("\n".join(lines))
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
