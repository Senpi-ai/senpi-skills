#!/usr/bin/env python3
"""Fail a PR that changes skill text the Senpi plugin also carries, unless its body names the plugin PR.

The plugin (Senpi-ai/senpi-plugin) rewrites these skills for its connector tools, so nothing copies a
change across: without a line in the PR body, Claude, Codex and Cursor users keep the old rules.

  Plugin: https://github.com/Senpi-ai/senpi-plugin/pull/<n>     (one or more, on one line or several)
  Plugin: n/a <reason>          (box-only, a template, a version bump the plugin doesn't carry, ...)

A change to a mapped file that touches only its `version:` line needs no line. A `Plugin:` line inside a
fenced code block or an HTML comment is an example, not the PR's line.

Usage: check_plugin_mirror.py --base <sha> --head <sha> (--body-file F | env PR_BODY) [--no-network]
"""
import argparse, fnmatch, json, os, pathlib, re, subprocess, sys, urllib.error, urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
MAP = json.loads((ROOT / "scripts" / "plugin_mirror.json").read_text())
# [ \t], never \s: \s crosses the line end, and a bare "n/a" would take the next line as its reason.
PLUGIN_LINE = re.compile(r"^[ \t]*Plugin:[ \t]*(?P<rest>[^\n]*)$", re.IGNORECASE | re.MULTILINE)
NA = re.compile(r"^n/a\b[ \t,:;.-]*(?P<why>[^\n]*)$", re.IGNORECASE)
PR_URL = re.compile(r"https://github\.com/(?P<repo>[\w.-]+/[\w.-]+?)/pull/(?P<n>\d+)")
FENCE = re.compile(r"^[ \t]*(```|~~~)")
# GitHub hides an HTML comment, an unclosed one to the end of the body, so a Plugin: line in it isn't the PR's.
COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.S)
VERSION = re.compile(r"^\s*version:\s*\S")
FORMAT = [f"  Plugin: https://github.com/{MAP['plugin_repo']}/pull/<n>   (the plugin PR with the same rule; several are fine)",
          "  Plugin: n/a <reason>                                      (why plugin users need no change)"]


def plugin_for(path):
    for row in MAP["map"]:
        if any(fnmatch.fnmatchcase(path, g) for g in row["skills"]):
            return row["plugin"]
    return None


def version_only(diff):
    changed = [l[1:] for l in diff.splitlines()
               if l[:1] in "+-" and not l.startswith(("+++", "---"))]
    return bool(changed) and all(VERSION.match(l) for l in changed)


def outside_fences(body):
    kept, fence = [], None
    for line in (body or "").splitlines():
        m = FENCE.match(line)
        if m and fence is None:
            fence = m[1]
        elif m and m[1] == fence:
            fence = None
        elif fence is None:
            kept.append(line)
    return COMMENT.sub("", "\n".join(kept))


def plugin_lines(body):
    """Every Plugin: line outside a code fence, parsed: ('na', reason), ('pr', repo, n) or ('bad', text)."""
    out = []
    for m in PLUGIN_LINE.finditer(outside_fences(body)):
        rest = m["rest"].strip()
        na = NA.match(rest)
        if na:
            why = na["why"].strip()
            out.append(("na", why) if why else ("bad", rest))
            continue
        prs = [("pr", u["repo"], int(u["n"])) for u in PR_URL.finditer(rest)]
        out += prs or [("bad", rest)]
    return out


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


def github_state(repo, n):
    """'open', 'merged', 'closed' or 'missing' (404). Any other failure raises OSError."""
    req = urllib.request.Request(f"https://api.github.com/repos/{repo}/pulls/{n}",
                                 headers={"Accept": "application/vnd.github+json", "User-Agent": "plugin-mirror-check"})
    if os.environ.get("GITHUB_TOKEN"):
        req.add_header("Authorization", f"Bearer {os.environ['GITHUB_TOKEN']}")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            d = json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return "missing"
        raise OSError(f"HTTP {e.code}") from e
    except ValueError as e:
        raise OSError("the reply was not JSON") from e
    return "merged" if d.get("merged_at") else d["state"]


def check(changes, body, network=True, state=None):
    """Returns (ok, message lines). `state(repo, n)` reads a plugin PR; network=False skips the read."""
    if not changes:
        return True, ["No plugin-mirrored skill text changed."]
    read = state or (github_state if network else None)
    lines = ["Skill text the Senpi plugin also carries changed:"]
    lines += [f"  {p} -> {MAP['plugin_repo']} {t}" for p, t in changes]
    found = plugin_lines(body)
    bad = [f for f in found if f[0] == "bad"]
    if not found or bad:
        lines += [f"Not a Plugin line: 'Plugin: {b[1]}'" for b in bad]
        lines += ["", "Add one line to the PR body (outside a code block or HTML comment):", *FORMAT]
        return False, lines
    ok = True
    for f in found:
        if f[0] == "na":
            lines.append(f"Plugin: n/a, {f[1]}")
            continue
        _, repo, n = f
        if repo.lower() != MAP["plugin_repo"].lower():
            ok = False
            lines.append(f"Plugin: links {repo}#{n}, not a {MAP['plugin_repo']} PR.")
            continue
        if read is None:
            lines.append(f"Plugin: {repo}#{n}")
            continue
        try:
            s = read(repo, n)
        except OSError as e:
            lines.append(f"Plugin: {repo}#{n} (state not read: {e})")
            continue
        if s == "missing":
            ok = False
            lines.append(f"Plugin: {repo}#{n} does not exist. Check the number.")
        elif s == "closed":
            ok = False
            lines.append(f"Plugin: {repo}#{n} is closed without merging. Link the PR that carries it.")
        else:
            lines.append(f"Plugin: {repo}#{n} ({s})")
    if not ok:
        lines += ["", "Expected:", *FORMAT]
    return ok, lines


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
