#!/usr/bin/env python3
"""Render the skill rules written once in shared/ into every file that carries them.

A rule that holds for the in-app agent (this repo) and the Senpi plugin (Senpi-ai/senpi-plugin) lives
once in shared/<name>.md. Where the two name a tool differently, the fragment writes {{term}} and
shared/terms.json gives each target's word. A file carries a fragment between two markers:

  <!-- shared:<name> -->
  ...generated, never edited by hand...
  <!-- /shared:<name> -->

  --target skills   renders this repo (default root: the repo)
  --target plugin   renders a senpi-plugin checkout (--root), and writes the commit it rendered
                    from to <root>/shared-text.json, which the plugin's CI checks against
  --check           writes nothing, exits 1 if any region differs from its render

Usage: shared_text.py --target skills|plugin [--root DIR] [--check]
"""
import argparse, json, pathlib, re, subprocess, sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
SHARED = ROOT / "shared"
TARGETS = ("skills", "plugin")
REGION = re.compile(r"(<!-- shared:(?P<name>[\w-]+) -->\n)(?P<body>.*?)(<!-- /shared:(?P=name) -->)", re.S)
OPEN = re.compile(r"<!-- /?shared:([\w-]+) -->")
TERM = re.compile(r"\{\{(\w+)\}\}")
LOCK = "shared-text.json"


class SharedTextError(Exception):
    pass


def load_fragments(shared=SHARED):
    return {p.stem: p.read_text(encoding="utf-8") for p in sorted(shared.glob("*.md"))}


def load_terms(shared=SHARED):
    terms = json.loads((shared / "terms.json").read_text(encoding="utf-8"))
    for term, words in terms.items():
        if term.startswith("_"):
            continue
        missing = [t for t in TARGETS if t not in words]
        if missing:
            raise SharedTextError(f"terms.json: {term} has no word for {', '.join(missing)}")
    return terms


def render_fragment(name, text, terms, target):
    def word(m):
        if m[1] not in terms:
            raise SharedTextError(f"shared/{name}.md: {{{{{m[1]}}}}} is not in terms.json")
        return terms[m[1]][target]
    out = TERM.sub(word, text)
    return out if out.endswith("\n") else out + "\n"


def render_file(text, fragments, terms, target, where="file"):
    """The file with every shared region replaced by its render. Raises on unknown or unclosed regions."""
    def fill(m):
        if m["name"] not in fragments:
            raise SharedTextError(f"{where}: region shared:{m['name']} has no shared/{m['name']}.md")
        return m[1] + render_fragment(m["name"], fragments[m["name"]], terms, target) + m[4]
    out = REGION.sub(fill, text)
    paired = {m["name"] for m in REGION.finditer(text)}
    stray = sorted({n for n in OPEN.findall(text)} - paired)
    if stray:
        raise SharedTextError(f"{where}: shared:{', '.join(stray)} has no matching open and close marker")
    return out


def files_for(target, root):
    base = root / "skills" if target == "plugin" else root
    return sorted(p for p in base.rglob("*.md") if ".git" not in p.parts and p.parent != SHARED)


def source_commit():
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, check=True,
                          capture_output=True, text=True).stdout.strip()


def shared_dirty():
    return bool(subprocess.run(["git", "status", "--porcelain", "--", "shared"], cwd=ROOT, check=True,
                               capture_output=True, text=True).stdout.strip())


def run(target, root, check):
    """Returns (stale files, regions seen)."""
    fragments, terms = load_fragments(), load_terms()
    stale, seen = [], 0
    for path in files_for(target, root):
        text = path.read_text(encoding="utf-8")
        if "<!-- shared:" not in text and "<!-- /shared:" not in text:
            continue
        seen += len(REGION.findall(text))
        want = render_file(text, fragments, terms, target, where=str(path.relative_to(root)))
        if want != text:
            stale.append(path.relative_to(root))
            if not check:
                path.write_text(want, encoding="utf-8")
    return stale, seen


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--target", choices=TARGETS, required=True)
    ap.add_argument("--root", type=pathlib.Path)
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()
    if a.target == "plugin" and not a.root:
        sys.exit("--target plugin needs --root <senpi-plugin checkout>")
    root = (a.root or ROOT).resolve()
    try:
        stale, seen = run(a.target, root, a.check)
    except SharedTextError as e:
        sys.exit(f"shared text: {e}")
    if a.check:
        if stale:
            print("Shared skill text differs from senpi-skills shared/ in:")
            print("\n".join(f"  {p}" for p in stale))
            fix = "--target skills" if a.target == "skills" else "--target plugin --root <this checkout>"
            print(f"Edit the fragment in senpi-skills shared/, never the region, then run:\n"
                  f"  python3 scripts/shared_text.py {fix}")
            sys.exit(1)
        print(f"{seen} shared region(s) match senpi-skills shared/.")
        return
    if a.target == "plugin":
        commit = source_commit()
        (root / LOCK).write_text(json.dumps({"repo": "Senpi-ai/senpi-skills", "commit": commit}, indent=2) + "\n")
        if shared_dirty():
            print(f"warning: shared/ has uncommitted changes, so {LOCK} names a commit without them. "
                  "Commit, then run this again.", file=sys.stderr)
    print(f"{seen} shared region(s), {len(stale)} file(s) updated" + "".join(f"\n  {p}" for p in stale))


if __name__ == "__main__":
    main()
