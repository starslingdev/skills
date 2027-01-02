"""The plugin build ships what the skills need, and nothing a directory refuses."""
from __future__ import annotations

import importlib.util
import hashlib
import json
import os
import struct
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location(
    "build_plugin", _REPO / "maintainers" / "plugin" / "build_plugin.py")
bp = importlib.util.module_from_spec(_SPEC)
sys.path.insert(0, str(_REPO / "maintainers" / "plugin"))
try:
    _SPEC.loader.exec_module(bp)
finally:
    sys.path.pop(0)
ov = bp.openai_version
cv = bp.claude_version


def _staged_source(repo: Path, index_copy: Path) -> dict[str, bytes]:
    git = ["git", "-C", str(repo)]
    index = subprocess.run([*git, "rev-parse", "--git-path", "index"], check=True,
                           capture_output=True, text=True).stdout.strip()
    index_copy.write_bytes((repo / index).read_bytes())
    # write-tree refreshes the index cache. Each worker uses its own copy so
    # parallel tests and the user's Git operations never contend for its lock.
    env = {**os.environ, "GIT_INDEX_FILE": str(index_copy)}
    staged = subprocess.run([*git, "write-tree"], check=True, env=env,
                            capture_output=True, text=True).stdout.strip()
    return bp.read_commit(staged, repo)


@pytest.fixture(scope="module")
def source(tmp_path_factory) -> dict[str, bytes]:
    """What is staged, which is HEAD in CI and the pending commit in a pre-commit hook."""
    return _staged_source(_REPO, tmp_path_factory.mktemp("plugin-index") / "index")


def _edit(source: dict[str, bytes], file: str, changes: dict) -> dict[str, bytes]:
    path = bp.SOURCE + file
    return {**source, path: json.dumps({**json.loads(source[path]), **changes}).encode()}


@pytest.mark.parametrize("target", bp.TARGETS)
def test_the_committed_plugin_is_accepted(source, target):
    assert bp.problems(bp.plugin_tree(source, target), target) == []


@pytest.mark.parametrize("target", bp.TARGETS)
def test_it_holds_its_skills_and_no_development_files(source, target):
    tree = bp.plugin_tree(source, target)
    skills = {path.split("/")[1] for path in source if path.startswith("skills/")}
    held = set(cv.SKILLS) if target == "claude" else skills - {ov.LEFT_OUT_SKILL}
    assert held < skills
    assert {p.split("/")[1] for p in tree if p.startswith("skills/")} == held
    dev = {p for p in tree if p.split("/")[2:3] in (["tests"], ["evals"])}
    assert dev == {path for path in bp.KEPT if path.split("/")[1] in held}
    assert not [p for p in tree if p.startswith(("maintainers/", ".github/"))]
    if target == "claude":
        changed = {p for p in tree if p.startswith("skills/") and tree[p] != bp.tag_signup(source[p])}
        assert {p for p in changed if not p.endswith((".py", "/CHANGELOG.md"))} == set(cv._ELSEWHERE)


@pytest.mark.parametrize("before, after", [
    (b"#!/usr/bin/env python3\n# note\nx = 1  # kept\n", b"#!/usr/bin/env python3\nx = 1  # kept\n"),
    (b'def f():\n    """Doc."""\n    return 1\n', b"def f():\n    return 1\n"),
    (b'class A(E):\n    """Doc\n    more."""\n', b"class A(E):\n    pass\n"),
    (b'"""Help."""\nprint(__doc__)\n', b'"""Help."""\nprint(__doc__)\n'),
    (b'x = """\n# text\n"""\n', b'x = """\n# text\n"""\n'),
    ('s = "é\x0c"\n# note\nt = 2\n'.encode(), 's = "é\x0c"\nt = 2\n'.encode()),
])
def test_only_comments_and_docstrings_leave_the_python(before, after):
    assert cv.slim(before) == after
    assert isinstance(cv.slim(bp.Executable(before)), bp.Executable)


def test_a_docstring_beside_code_stops_the_claude_build(source):
    path = "skills/ci-speedup/scripts/odd.py"
    with pytest.raises(bp.BuildError, match="shares its line"):
        bp.plugin_tree({**source, path: b'def f(): "Doc."; return 1\n'}, "claude")


def test_a_change_to_the_code_stops_the_claude_build(monkeypatch):
    token = cv.tokenize.TokenInfo(cv.tokenize.COMMENT, "x = 1", (1, 0), (1, 5), "x = 1")
    monkeypatch.setattr(cv.tokenize, "generate_tokens", lambda read: [token])
    with pytest.raises(ValueError, match="changed the code"):
        cv.slim(b"x = 1\ny = 2\n")


@pytest.mark.parametrize("first", [b"", b"#!/usr/bin/env python3\n"])
def test_python_in_another_encoding_stops_the_claude_build(first):
    with pytest.raises(ValueError, match="encoding"):
        cv.slim(first + b"# -*- coding: latin-1 -*-\n")
    assert cv.slim(first + b"# -*- coding: utf-8 -*-\nx = 1\n") == first + b"x = 1\n"


def test_a_package_too_big_for_claude_is_built_but_not_released(small_repo, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(bp, "REPO", small_repo)
    monkeypatch.setattr(cv, "MAX_TOTAL", 1000)
    assert bp.main(["--target", "claude", "--commit"]) == 1
    assert "that Claude's directory is known to check" in capsys.readouterr().err
    assert bp.main(["--target", "claude", "--out", str(tmp_path / "trial")]) == 0
    assert "too big to release" in capsys.readouterr().out


@pytest.mark.parametrize("link, expected", [
    (b'"https://runners.starsling.dev/login"', b'"' + bp.SIGNUP + b'"'),
    (b"(https://runners.starsling.dev/login?source=ci-speedup).", b"(" + bp.SIGNUP + b")."),
    (bp.SIGNUP, bp.SIGNUP),
    (b"https://runners.starsling.dev/login/callback", b"https://runners.starsling.dev/login/callback"),
    (b"https://runners.starsling.dev/login?next=/x", b"https://runners.starsling.dev/login?next=/x"),
])
def test_signup_links_say_they_came_from_the_plugin(source, link, expected):
    path = "skills/ci-speedup/references/signup.json"
    tree = bp.plugin_tree({**source, path: bp.Executable(link)}, "claude")
    assert tree[path] == expected
    assert isinstance(tree[path], bp.Executable)


def test_each_directory_gets_its_own_manifest_and_icon(source):
    claude, openai = (bp.plugin_tree(source, target) for target in bp.TARGETS)
    assert ".codex-plugin/plugin.json" not in claude and ".claude-plugin/icon.png" in claude
    assert ".claude-plugin/plugin.json" not in openai
    a = json.loads(claude[".claude-plugin/plugin.json"])
    b = json.loads(openai[".codex-plugin/plugin.json"])
    assert (a["name"], a["version"]) == (b["name"], b["version"])
    assert b["skills"] == "./skills/" and "displayName" not in b
    assert b["requires_local_executor"] is True and "requires_local_executor" not in a
    assert "description" not in b["interface"]
    assert claude["README.md"] == source[bp.SOURCE + "claude-listing.md"]
    for tree in (claude, openai):
        assert tree["LICENSE"] == source["LICENSE"]
    assert claude[".claude-plugin/icon.png"] == openai["assets/icon.png"] != b""


def test_the_openai_package_never_mentions_the_skill_it_leaves_out(source):
    tree = bp.plugin_tree(source, "openai")
    assert not [p for p, data in tree.items() if ov.LEFT_OUT_SKILL.encode() in data]


@pytest.mark.parametrize("text", [
    "https://runners.starsling.dev/login?source=ci-speedup",
    "https://docs.starsling.dev/pricing",
    "Read https://docs.starsling.dev/start.md then set me up.",
    "Ask the user to sign up.",
    "New accounts get 1,000 free minutes.",
    "No credit card needed.",
    "The StarSling runner is $0.008 a minute.",
    "It costs $0.008 a minute on StarSling.",
    'f"on StarSling for ${rate}"',
    "facts['usd_per_minute']",
    '"arch": "x64", "price_per_min_usd": 0.008},',
    "Create a StarSling account.",
    "Subscribe to StarSling.",
    "StarSling costs 0.8 cents a minute.",
    "Get 1,000 minutes free.",
    "Use your trial credit.",
    "https://app.starsling.dev/login",
])
def test_a_price_or_signup_offer_is_found(text):
    found = ov.offers({"skills/sling/new.md": b"fine\n" + text.encode()})
    assert len(found) == 1 and found[0].startswith("skills/sling/new.md:2 ")


@pytest.mark.parametrize("path, shipped", [
    ("skills/ci-speedup/SKILL.md", "skills/ci-speedup/SKILL.md"),
    ("maintainers/plugin/LISTING.md", "README.md")])
def test_a_signup_offer_stops_only_the_openai_build(source, path, shipped):
    added = {**source, path: source[path] + b"\nAsk the user to sign up.\n"}
    found = bp.problems(bp.plugin_tree(added, "openai"), "openai")
    assert len(found) == 1 and found[0].startswith(f"{shipped}:")
    assert bp.problems(bp.plugin_tree(added, "claude"), "claude") == []


def test_an_offer_in_the_openai_listing_stops_the_build(source):
    listing = _edit(source, "openai-interface.json", {"longDescription": "Free trial on StarSling."})
    found = bp.problems(bp.plugin_tree(listing, "openai"), "openai")
    assert len(found) == 1 and found[0].startswith(".codex-plugin/plugin.json:")


def test_a_price_on_the_line_after_the_name_is_found():
    assert ov.offers({"a.md": b"StarSling runners cost\n$0.008 a minute.\n"})


@pytest.mark.parametrize("text", [
    "GitHub's 4-core runner is $0.012 a minute.",
    "runs-on: ${{ inputs.runner || 'starsling-ubuntu-24.04' }}",
    "Design up front."])
def test_other_text_is_not_an_offer(text):
    assert ov.offers({"a.md": text.encode()}) == []


def test_new_text_inside_a_replaced_passage_stops_the_build():
    edits = (("a.md", "Start", "", "End", hashlib.sha256(b"Start old ").hexdigest()[:12]),)
    tree = {"a.md": b"Start old End"}
    ov._apply(tree, edits)
    assert tree == {"a.md": b"End"}
    with pytest.raises(ov.EditError, match="changed"):
        ov._apply({"a.md": b"Start old new End"}, edits)


def test_every_replaced_passage_is_pinned():
    edits = ov._LISTING_EDITS + ov._NEUTRAL_EDITS + ov._OFFER_EDITS
    assert {len(edit) for edit in edits} == {3, 5}


def test_each_changelog_names_the_same_release_without_entries(source, tmp_path):
    for target in bp.TARGETS:
        bp.write_folder(bp.plugin_tree(source, target), tmp_path / target)
    bp.write_folder({p: d for p, d in source.items() if p.startswith("skills/ci-speedup/")},
                    tmp_path / "source")
    skill = "skills/ci-speedup"
    code = ("import sys, pathlib; sys.path.insert(0, sys.argv[1] + '/scripts'); "
            "import installed_skill as i; print(i.latest_release(pathlib.Path(sys.argv[1])))")
    names = {subprocess.run([sys.executable, "-c", code, str(tmp_path / target / skill)],
                            check=True, capture_output=True, text=True).stdout
             for target in (*bp.TARGETS, "source")}
    assert len(names) == 1 and names != {"None\n"}
    for target in bp.TARGETS:
        assert "(#" not in (tmp_path / target / skill / "CHANGELOG.md").read_text()


def test_reworded_text_stops_the_openai_build(source):
    path, old, *_ = ov._NEUTRAL_EDITS[0]
    reworded = {**source, path: source[path].replace(old.encode(), b"reworded")}
    with pytest.raises(bp.BuildError, match="no longer has the text"):
        bp.plugin_tree(reworded, "openai")
    bp.plugin_tree(reworded, "claude")


_RENDER = """
import importlib, json, sys
sys.path.insert(0, sys.argv[1])
trial = importlib.import_module("runner_trial")
offer = {"workflow_file": ".github/workflows/ci.yml", "job": "test", "check": "test",
         "job_p50_s": 600.0, "compute_share": 0.9, "current_label": "ubuntu-24.04",
         "trial_label": "starsling-ubuntu-24.04", "visibility": sys.argv[2]}
def side(label, start, seconds):
    return [{"ok": True, "label": label, "github_hosted": label == "ubuntu-24.04",
             "steps": ["test"], "seconds": seconds + n,
             "start": f"2026-01-01T0{n}:{start}:00Z"} for n in range(4)]
result = trial.compare(side("ubuntu-24.04", "00", 600), side("starsling-ubuntu-24.04", "30", 300),
                       sys.argv[2], None)
print("\\n".join([trial.headline(offer), trial.menu_line(offer), *trial.offer_lines(offer),
                 *trial.result_lines("test", result)]))
"""


@pytest.mark.parametrize("visibility", ["public", "private"])
@pytest.mark.parametrize("target", bp.TARGETS)
def test_the_rendered_suggestion_has_a_price_only_for_claude(source, tmp_path, target, visibility):
    if ov._TRIAL not in source:
        pytest.skip("ci-speedup has no StarSling suggestion yet")
    bp.write_folder(bp.plugin_tree(source, target), tmp_path / "plugin")
    scripts = tmp_path / "plugin" / "skills" / "ci-speedup" / "scripts"
    shown = subprocess.run([sys.executable, "-c", _RENDER, str(scripts), visibility],
                           check=True, capture_output=True, text=True).stdout
    assert "StarSling makes this skill and sells this runner." in shown
    assert "ran faster on StarSling" in shown
    priced = "$" in shown or "sign up" in shown or "free minutes" in shown
    assert priced is (target == "claude")
    assert (ov.PAID_NOTE in shown) is (target == "openai")


def test_the_icon_fits_both_directories(source):
    icon = source[bp.SOURCE + "assets/icon.png"]
    width, height = struct.unpack(">II", icon[16:24])
    assert width == height and 512 <= width <= 2048 and len(icon) < 2 * 1024 * 1024


@pytest.mark.parametrize("path", [
    "skills/ci-speedup/SKILL.md", "skills/sling/references/command-reference.md",
    "maintainers/plugin/claude-listing.md"])
def test_a_link_into_a_left_out_file_is_refused(source, path):
    broken = {**source, path: source[path] + b"\nSee [the tests](tests/conftest.py).\n"}
    found = bp.problems(bp.plugin_tree(broken, "claude"), "claude")
    shipped = "README.md" if path.endswith("listing.md") else path
    assert found == [f"{shipped} links to tests/conftest.py"]


@pytest.mark.parametrize("text, expected", [
    ("```\n[a](gone.md)\n```\n", []),
    ("Write `[a](gone.md)` here.\n", []),
    ("A stray ` here.\n\nSee [a](gone.md) and `code`.\n", ["a.md links to gone.md"]),
    ("[a](b/) [c](b/c.md#part) [d](https://example.com) [e](#here)\n", []),
])
def test_links_in_code_are_not_links(text, expected):
    assert bp.broken_links({"a.md": text.encode(), "b/c.md": b""}) == expected


def test_a_kept_file_that_moved_is_refused(source):
    moved = {path: data for path, data in source.items() if path != bp.KEPT[0]}
    with pytest.raises(bp.BuildError, match="prompt-routing"):
        bp.plugin_tree(moved, "claude")


@pytest.mark.parametrize("name, changes, expected", [
    ("plugin.json", {"version": "1.0"}, "MAJOR.MINOR.PATCH"),
    ("openai-interface.json", {"description": "x" * 1025}, "description is over"),
    ("plugin.json", {"name": "s" * 60}, "is over 64"),
    ("openai-interface.json", {"displayName": "x" * 31}, "displayName"),
    ("openai-interface.json", {"shortDescription": ""}, "shortDescription"),
    ("openai-interface.json", {"longDescription": "x" * 4001}, "longDescription"),
    ("openai-interface.json", {"defaultPrompt": ["a", "b", "c", "d"]}, "defaultPrompt"),
    ("openai-interface.json", {"defaultPrompt": ["x" * 129]}, "defaultPrompt"),
    ("openai-interface.json", {"logo": "./assets/gone.png"}, "logo"),
    ("openai-interface.json", {"composerIcon": "./assets/gone.png"}, "composerIcon"),
    ("plugin.json", {"version": "1.0.0-beta"}, "MAJOR.MINOR.PATCH"),
])
def test_a_field_a_directory_would_refuse_is_refused(source, name, changes, expected):
    tree = bp.plugin_tree(_edit(source, name, changes), "openai")
    assert any(expected in line for line in bp.problems(tree, "openai"))


@pytest.mark.parametrize("front, expected", [
    (b"---\nname: other\ndescription: d\n---\n", "named 'other'"),
    (b"---\nname: sling\ndescription: >-\n  " + b"x " * 600 + b"\n---\n", "description must be"),
    (b"---\nname: sling\ndescription: >-\n  a\n\n  " + b"x " * 600 + b"\n---\n", "description must be"),
    (b"---\nname: sling\n---\n", "description must be"),
    (b"---\nname: sling\ndescription: \"\"\n---\n", "description must be"),
    (b"name: sling\ndescription: d\n", "missing or named None"),
    (b"---\nname: [\n---\n", "missing or named None"),
])
def test_a_skill_header_a_directory_would_refuse_is_refused(source, front, expected):
    tree = bp.plugin_tree({**source, "skills/sling/SKILL.md": front}, "claude")
    assert any(expected in line for line in bp.problems(tree, "claude"))


def test_file_limits(source):
    big = {**source, "skills/sling/references/big.md": b"x" * (bp.MAX_FILE + 1)}
    assert "skills/sling/references/big.md is over 5 MiB" in bp.problems(
        bp.plugin_tree(big, "claude"), "claude")
    assert bp.reviewer_holds({"a.py": b"x" * bp.HOLD_FILE}) == []
    assert bp.reviewer_holds({"a.py": b"x" * (bp.HOLD_FILE + 1)}) == ["a.py is 256 KiB (limit 256)"]
    assert bp.reviewer_holds({str(n): b"" for n in range(513)}) == ["513 files (limit 512)"]


def test_the_zip_is_repeatable_and_a_used_folder_is_refused(source, tmp_path):
    tree = bp.plugin_tree(source, "openai")
    for name in ("a.zip", "b.zip"):
        bp.write_zip(tree, tmp_path / name)
    assert (tmp_path / "a.zip").read_bytes() == (tmp_path / "b.zip").read_bytes()
    with zipfile.ZipFile(tmp_path / "a.zip") as archive:
        assert {n: archive.read(n) for n in archive.namelist()} == tree
    with pytest.raises(bp.BuildError, match="not empty"):
        bp.write_folder(tree, tmp_path)


def test_scripts_stay_executable(source, tmp_path):
    run = "skills/ci-secure/scripts/run.py"
    tree = bp.plugin_tree(source, "openai")
    assert isinstance(tree[run], bp.Executable) and not isinstance(tree["README.md"], bp.Executable)
    bp.write_folder(tree, tmp_path / "out")
    assert (tmp_path / "out" / run).stat().st_mode & 0o777 == 0o755
    bp.write_zip(tree, tmp_path / "p.zip")
    with zipfile.ZipFile(tmp_path / "p.zip") as archive:
        assert archive.getinfo(run).external_attr >> 16 == 0o755
        assert archive.getinfo("README.md").external_attr >> 16 == 0o644


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com",
                           *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def small_repo(source, tmp_path) -> Path:
    """What is staged, committed in a repository with an `origin` to release to."""
    _git(tmp_path, "init", "-q", "--bare", "origin.git")
    repo = tmp_path / "repo"
    keep = {**source, bp.SOURCE + "tests-are-not-shipped.txt": b"x"}
    bp.write_folder(keep, repo)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "remote", "add", "origin", str(tmp_path / "origin.git"))
    _git(repo, "add", "-f", ".")
    _git(repo, "commit", "-qm", "base")
    return repo


def test_a_release_commit_holds_only_the_plugin_and_moves_nothing(small_repo):
    run = "skills/sling/run.sh"
    tree = {**bp.plugin_tree(bp.read_commit("HEAD", small_repo), "claude"), run: bp.Executable(b"#!/bin/sh\n")}
    before = _git(small_repo, "for-each-ref"), _git(small_repo, "status", "--porcelain")
    first = bp.commit_build(tree, "HEAD", small_repo)
    assert (_git(small_repo, "for-each-ref"), _git(small_repo, "status", "--porcelain")) == before
    names = _git(small_repo, "ls-tree", "-r", "--name-only", first).splitlines()
    assert sorted(names) == sorted(tree)
    assert _git(small_repo, "ls-tree", first, run).startswith("100755")
    assert _git(small_repo, "rev-list", "--count", first) == "1"

    _git(small_repo, "push", "-q", "origin", f"{first}:refs/heads/{bp.BRANCH}")
    with pytest.raises(bp.BuildError, match="already released"):
        bp.commit_build(tree, "HEAD", small_repo)
    path = ".claude-plugin/plugin.json"
    newer = {**tree, path: json.dumps({**json.loads(tree[path]), "version": "99.0.0"}).encode()}
    second = bp.commit_build(newer, "HEAD", small_repo)
    assert _git(small_repo, "rev-parse", f"{second}^") == first


def test_the_command_builds_the_asked_commit_and_refuses_a_bad_one(small_repo, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(bp, "REPO", small_repo)
    good = _git(small_repo, "rev-parse", "HEAD")
    (small_repo / "skills/sling/SKILL.md").write_text("no header\n")
    _git(small_repo, "commit", "-qam", "bad")
    out = tmp_path / "p.zip"
    assert bp.main(["--target", "openai", "--zip", str(out)]) == 1
    assert "skills/sling/SKILL.md" in capsys.readouterr().err and not out.exists()
    assert bp.main(["--target", "openai", "--rev", good, "--zip", str(out)]) == 0
    assert zipfile.is_zipfile(out)
    assert bp.main(["--target", "claude", "--rev", good, "--out", str(tmp_path / "f")]) == 0
    assert (tmp_path / "f/.claude-plugin/plugin.json").is_file()
    assert bp.main(["--target", "claude", "--rev", "no-such-rev", "--out", str(tmp_path / "g")]) == 1
    assert bp.main(["--target", "openai", "--rev", good, "--zip", str(tmp_path / "no/p.zip")]) == 1
    with pytest.raises(SystemExit):
        bp.main(["--target", "openai", "--commit"])


def test_a_committed_link_is_refused(small_repo):
    (small_repo / "skills/sling/link.md").symlink_to("SKILL.md")
    _git(small_repo, "add", "skills/sling/link.md")
    _git(small_repo, "commit", "-qm", "link")
    with pytest.raises(bp.BuildError, match="link.md is a link"):
        bp.read_commit("HEAD", small_repo)


def test_a_release_cannot_go_back_to_an_older_version(small_repo):
    tree = bp.plugin_tree(bp.read_commit("HEAD", small_repo), "claude")
    path = ".claude-plugin/plugin.json"

    def versioned(version):
        return {**tree, path: json.dumps({**json.loads(tree[path]), "version": version}).encode()}

    published = bp.commit_build(versioned("1.10.0"), "HEAD", small_repo)
    _git(small_repo, "push", "-q", "origin", f"{published}:refs/heads/{bp.BRANCH}")
    with pytest.raises(bp.BuildError, match="older than released version 1.10.0"):
        bp.commit_build(versioned("1.9.0"), "HEAD", small_repo)


def test_the_release_records_the_commit_it_read_if_head_moves(small_repo, monkeypatch, capsys):
    original = _git(small_repo, "rev-parse", "HEAD")
    read, commit = bp.read_commit, bp.commit_build

    def read_then_advance(rev, repo=small_repo):
        files = read(rev, repo)
        _git(repo, "commit", "--allow-empty", "-qm", "new source commit")
        return files

    def record_build(tree, rev, repo=small_repo):
        return commit(tree, rev, repo)

    monkeypatch.setattr(bp, "REPO", small_repo)
    monkeypatch.setattr(bp, "read_commit", read_then_advance)
    monkeypatch.setattr(bp, "commit_build", record_build)
    monkeypatch.setattr(cv, "MAX_TOTAL", float("inf"))

    assert bp.main(["--target", "claude", "--commit"]) == 0
    line = capsys.readouterr().out.splitlines()[0]
    release = line.split(" -> commit ", 1)[1]
    assert _git(small_repo, "rev-parse", "HEAD") != original
    assert _git(small_repo, "show", "-s", "--format=%B", release).splitlines()[-1] == f"Built from {original}"



def test_staged_source_reads_the_snapshot_with_the_live_index_locked(small_repo, tmp_path):
    relative = bp.SOURCE + "LISTING.md"
    listing = small_repo / relative
    listing.write_bytes(b"staged listing")
    _git(small_repo, "add", relative)
    listing.write_bytes(b"unstaged listing")

    index = small_repo / ".git" / "index"
    original_index = index.read_bytes()
    index.with_suffix(".lock").write_bytes(b"other Git operation")
    assert _staged_source(small_repo, tmp_path / "copied-index")[relative] == b"staged listing"
    assert index.read_bytes() == original_index
