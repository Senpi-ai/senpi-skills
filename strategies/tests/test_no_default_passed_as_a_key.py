"""A number passed by position to a helper whose extra positionals are dict KEYS is a key, not a default.

mandate's scanner called `scoring._f(inputs.get("maxSlots"), 8)` against `def _f(x, *keys, default=0.0)`:
x is not a dict, so the call returned 0.0 for every input. maxSlots, maxPerClass, the anti-re-add TTL and
atrBars were all 0 and the template never traded; each tick logged "no add: held=0/0 — being inactive is
valid". Pass the default by keyword: `_f(x, default=8)`.

A call resolves to the helper it actually reaches: a bare name to the file's own function, `mod.name` to the
function in that scanners directory's `mod.py`. A file that defines its own two-argument `_f(v, d)` is fine.
"""
import ast
import glob
import os

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
STRATEGIES = os.path.join(ROOT, "strategies")


def _key_helpers(tree):
    """Top-level functions shaped `def f(x, *keys, default=...)`."""
    return {n.name for n in tree.body if isinstance(n, ast.FunctionDef) and n.args.vararg is not None
            and len(n.args.args) == 1 and any(k.arg == "default" for k in n.args.kwonlyargs)}


def _scanner_dirs():
    found = glob.glob(os.path.join(STRATEGIES, "*", "scanners")) + glob.glob(os.path.join(STRATEGIES, "*", "*", "scanners"))
    return sorted(set(found))


def test_no_scanner_passes_a_number_where_a_dict_key_goes():
    found = []
    for d in _scanner_dirs():
        trees = {}
        for path in glob.glob(os.path.join(d, "*.py")):
            with open(path, encoding="utf-8") as fh:
                try:
                    trees[os.path.basename(path)[:-3]] = (path, ast.parse(fh.read()))
                except SyntaxError:
                    continue
        for path, tree in trees.values():
            own = _key_helpers(tree)
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call) or len(node.args) < 2:
                    continue
                fn = node.func
                if isinstance(fn, ast.Name):
                    reaches = fn.id in own
                elif isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name) and fn.value.id in trees:
                    reaches = fn.attr in _key_helpers(trees[fn.value.id][1])
                else:
                    continue
                if reaches and any(isinstance(a, ast.Constant) and type(a.value) in (int, float) for a in node.args[1:]):
                    found.append(f"{os.path.relpath(path, STRATEGIES)}:{node.lineno}  {ast.unparse(node)}")
    assert not found, (
        "These calls pass a number where the helper reads a dict key, so the number is never the default and "
        "the call returns the helper's own default (0.0 for `_f`). Pass it by keyword (`default=8`):\n  "
        + "\n  ".join(found)
    )
