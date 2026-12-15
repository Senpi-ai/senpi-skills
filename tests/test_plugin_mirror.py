import importlib.util, pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("check_plugin_mirror", ROOT / "scripts" / "check_plugin_mirror.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

CHANGE = [("senpi-strategy-ops/references/control-copies.md", "skills/senpi-simulations")]


def test_every_mapped_glob_matches_a_file():
    for row in m.MAP["map"]:
        for g in row["skills"]:
            if g.startswith("shared/") and not (ROOT / "shared").is_dir():
                continue  # shared/ arrives with the write-once PR (#1337); checked once it is on main
            assert list(ROOT.glob(g)), f"{g} matches nothing: the map has drifted from the repo"


def test_mapping():
    assert m.plugin_for("senpi-strategy-ops/references/control-copies.md") == "skills/senpi-simulations"
    assert m.plugin_for("quant-desk/references/scoring.md") == "skills/senpi-quant-desk"
    assert m.plugin_for("senpi-strategy-ops/scripts/deploy.py") is None
    assert m.plugin_for("senpi-trading-runtime/SKILL.md") is None


def test_version_bump_alone_needs_no_line():
    assert m.version_only('-  version: "2.63.0"\n+  version: "2.64.0"\n')
    assert not m.version_only('-  version: "2.63.0"\n+  version: "2.64.0"\n+- a new rule\n')


def test_missing_line_fails():
    ok, out = m.check(CHANGE, "## Why\nNo plugin line here.", network=False)
    assert not ok and any("Plugin: n/a <reason>" in l for l in out)


def test_bare_na_fails():
    assert not m.check(CHANGE, "Plugin: n/a", network=False)[0]


def test_na_with_reason_passes():
    assert m.check(CHANGE, "Plugin: n/a box-only deploy.py flag", network=False)[0]


def test_plugin_pr_passes():
    assert m.check(CHANGE, "## Why\nPlugin: https://github.com/Senpi-ai/senpi-plugin/pull/69\n", network=False)[0]


def test_other_repo_link_fails():
    assert not m.check(CHANGE, "Plugin: https://github.com/Senpi-ai/senpi-skills/pull/1", network=False)[0]


def test_no_mapped_change_passes_without_line():
    assert m.check([], "", network=False)[0]


PLUGIN = "https://github.com/Senpi-ai/senpi-plugin/pull/"


def states(table):
    """A stand-in for the GitHub read: {n: 'open'|'merged'|'closed'|'missing'}, or an OSError for a network failure."""
    def read(repo, n):
        v = table[n]
        if isinstance(v, Exception):
            raise v
        return v
    return read


# Blocker: a bare n/a must not take the next line as its reason.
def test_bare_na_followed_by_sections_fails():
    assert not m.check(CHANGE, "## Why\nPlugin: n/a\n\n## Scope\nstuff", network=False)[0]


def test_na_reason_stays_on_its_line():
    ok, out = m.check(CHANGE, "Plugin: n/a, box-only flag\n\n## Scope\nstuff", network=False)
    assert ok and any(l.endswith("box-only flag") for l in out)


# Nit 1: the walkthrough carries the live-cost rule the plugin mirrors.
def test_walkthrough_is_mapped():
    assert m.plugin_for("senpi-strategy-ops/references/walkthrough.md") == "skills/senpi-simulations"


# Nit 2: a typo'd plugin PR number fails; only a network error passes.
def test_missing_plugin_pr_fails():
    assert not m.check(CHANGE, f"Plugin: {PLUGIN}9999", state=states({9999: "missing"}))[0]


def test_network_error_passes_with_note():
    ok, out = m.check(CHANGE, f"Plugin: {PLUGIN}69", state=states({69: OSError("timed out")}))
    assert ok and any("not read" in l for l in out)


def test_closed_unmerged_fails():
    assert not m.check(CHANGE, f"Plugin: {PLUGIN}50", state=states({50: "closed"}))[0]


# Nit 3: several plugin PRs, trailing punctuation or /files, and the format on failure.
def test_two_prs_on_one_line_pass():
    ok, out = m.check(CHANGE, f"Plugin: {PLUGIN}69 and {PLUGIN}70", state=states({69: "open", 70: "open"}))
    assert ok and any("#69" in l for l in out) and any("#70" in l for l in out)


def test_two_plugin_lines_pass():
    assert m.check(CHANGE, f"Plugin: {PLUGIN}69\nPlugin: {PLUGIN}70.", state=states({69: "open", 70: "merged"}))[0]


def test_one_bad_pr_of_two_fails():
    assert not m.check(CHANGE, f"Plugin: {PLUGIN}69, {PLUGIN}9999", state=states({69: "open", 9999: "missing"}))[0]


def test_trailing_dot_and_files_pass():
    assert m.check(CHANGE, f"Plugin: {PLUGIN}69/files.", state=states({69: "open"}))[0]


def test_malformed_line_prints_format():
    ok, out = m.check(CHANGE, "Plugin: see plugin 69", network=False)
    assert not ok and any(f"Plugin: {PLUGIN}<n>" in l for l in out)


# Nit 4: a Plugin: line inside a fenced code block is an example, not the PR's line.
def test_fenced_line_does_not_count():
    body = "## Why\nThe check wants this line:\n```\nPlugin: n/a box-only\n```\n"
    assert not m.check(CHANGE, body, network=False)[0]


def test_tilde_fence_does_not_count():
    assert not m.check(CHANGE, "~~~md\nPlugin: n/a box-only\n~~~\n", network=False)[0]


def test_shared_fragments_and_terms_need_a_line():
    assert m.plugin_for("shared/copy-spread.md") and m.plugin_for("shared/terms.json")
    assert not m.check([("shared/terms.json", m.plugin_for("shared/terms.json"))], "## Why", network=False)[0]


def test_line_inside_html_comment_does_not_count():
    assert not m.check(CHANGE, "## Why\n<!--\nPlugin: n/a box-only\n-->\n", network=False)[0]
    assert not m.check(CHANGE, "<!-- Plugin: n/a box-only -->", network=False)[0]
    assert not m.check(CHANGE, "<!-- unclosed\nPlugin: n/a box-only\n", network=False)[0]
    assert m.check(CHANGE, "<!-- template note -->\nPlugin: n/a box-only\n", network=False)[0]


def test_non_json_reply_is_a_clean_note(monkeypatch):
    import io

    class Reply(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    monkeypatch.setattr(m.urllib.request, "urlopen", lambda *a, **k: Reply(b"<html>proxy</html>"))
    ok, out = m.check(CHANGE, f"Plugin: {PLUGIN}73")
    assert ok and any("not JSON" in l for l in out)
