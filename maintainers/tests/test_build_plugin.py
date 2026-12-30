"""The plugin build ships what the skills need, and nothing a directory refuses."""
from __future__ import annotations

import importlib.util
import json
import struct
import subprocess
import zipfile
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location(
    "build_plugin", _REPO / "maintainers" / "plugin" / "build_plugin.py")
bp = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(bp)


@pytest.fixture(scope="module")
def source() -> dict[str, bytes]:
    """What is staged, which is HEAD in CI and the pending commit in a pre-commit hook."""
    staged = subprocess.run(["git", "-C", str(_REPO), "write-tree"], check=True,
                            capture_output=True, text=True).stdout.strip()
    return bp.read_commit(staged)


def _edit(source: dict[str, bytes], file: str, changes: dict) -> dict[str, bytes]:
    path = bp.SOURCE + file
    return {**source, path: json.dumps({**json.loads(source[path]), **changes}).encode()}


@pytest.mark.parametrize("target", bp.TARGETS)
def test_the_committed_plugin_is_accepted(source, target):
    assert bp.problems(bp.plugin_tree(source, target), target) == []


@pytest.mark.parametrize("target", bp.TARGETS)
def test_it_holds_every_skill_and_no_development_files(source, target):
    tree = bp.plugin_tree(source, target)
    skills = {path.split("/")[1] for path in source if path.startswith("skills/")}
    assert skills and {p.split("/")[1] for p in tree if p.startswith("skills/")} == skills
    dev = {p for p in tree if p.split("/")[2:3] in (["tests"], ["evals"])}
    assert dev == set(bp.KEPT)
    assert not [p for p in tree if p.startswith(("maintainers/", ".github/"))]
    assert all(tree[p] == bp.tag_signup(source[p]) for p in tree if p.startswith("skills/"))


@pytest.mark.parametrize("link, expected", [
    (b'"https://runners.starsling.dev/login"', b'"' + bp.SIGNUP + b'"'),
    (b"(https://runners.starsling.dev/login?source=ci-speedup).", b"(" + bp.SIGNUP + b")."),
    (bp.SIGNUP, bp.SIGNUP),
    (b"https://runners.starsling.dev/login/callback", b"https://runners.starsling.dev/login/callback"),
    (b"https://runners.starsling.dev/login?next=/x", b"https://runners.starsling.dev/login?next=/x"),
])
@pytest.mark.parametrize("target", bp.TARGETS)
def test_signup_links_say_they_came_from_the_plugin(source, target, link, expected):
    path = "skills/ci-speedup/references/signup.json"
    tree = bp.plugin_tree({**source, path: bp.Executable(link)}, target)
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
    for tree in (claude, openai):
        assert tree["LICENSE"] == source["LICENSE"]
        assert tree["README.md"] == source[bp.SOURCE + "LISTING.md"]
    assert claude[".claude-plugin/icon.png"] == openai["assets/icon.png"] != b""


def test_the_icon_fits_both_directories(source):
    icon = source[bp.SOURCE + "assets/icon.png"]
    width, height = struct.unpack(">II", icon[16:24])
    assert width == height and 512 <= width <= 2048 and len(icon) < 2 * 1024 * 1024


@pytest.mark.parametrize("path", [
    "skills/ci-score/SKILL.md", "skills/ci-secure/references/ci-gate.md", "maintainers/plugin/LISTING.md"])
def test_a_link_into_a_left_out_file_is_refused(source, path):
    broken = {**source, path: source[path] + b"\nSee [the tests](tests/conftest.py).\n"}
    found = bp.problems(bp.plugin_tree(broken, "claude"), "claude")
    shipped = "README.md" if path.endswith("LISTING.md") else path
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
    ("plugin.json", {"description": "x" * 1025}, "description is over"),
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
    """A repository with one skill and an `origin` to release to."""
    _git(tmp_path, "init", "-q", "--bare", "origin.git")
    repo = tmp_path / "repo"
    keep = {p: d for p, d in source.items()
            if not p.startswith("skills/") or p in bp.KEPT or p.endswith("/SKILL.md")}
    for path in [p for p in keep if p.endswith("/SKILL.md")]:
        name = path.split("/")[1]
        keep[path] = f"---\nname: {name}\ndescription: d\n---\nBody\n".encode()
    keep["skills/ci-secure/scripts/run.py"] = bp.Executable(b"pass\n")
    keep[bp.SOURCE + "tests-are-not-shipped.txt"] = b"x"
    bp.write_folder(keep, repo)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "remote", "add", "origin", str(tmp_path / "origin.git"))
    _git(repo, "add", "-f", ".")
    _git(repo, "commit", "-qm", "base")
    return repo


def test_a_release_commit_holds_only_the_plugin_and_moves_nothing(small_repo):
    tree = bp.plugin_tree(bp.read_commit("HEAD", small_repo), "claude")
    before = _git(small_repo, "for-each-ref"), _git(small_repo, "status", "--porcelain")
    first = bp.commit_build(tree, "HEAD", small_repo)
    assert (_git(small_repo, "for-each-ref"), _git(small_repo, "status", "--porcelain")) == before
    names = _git(small_repo, "ls-tree", "-r", "--name-only", first).splitlines()
    assert sorted(names) == sorted(tree)
    assert _git(small_repo, "ls-tree", first, "skills/ci-secure/scripts/run.py").startswith("100755")
    assert _git(small_repo, "rev-list", "--count", first) == "1"

    _git(small_repo, "push", "-q", "origin", f"{first}:refs/heads/{bp.BRANCH}")
    with pytest.raises(bp.BuildError, match="already released"):
        bp.commit_build(tree, "HEAD", small_repo)
    path = ".claude-plugin/plugin.json"
    newer = {**tree, path: json.dumps({**json.loads(tree[path]), "version": "99.0.0"}).encode()}
    second = bp.commit_build(newer, "HEAD", small_repo)
    assert _git(small_repo, "rev-parse", f"{second}^") == first


def test_the_command_builds_the_asked_commit_and_refuses_a_bad_one(small_repo, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(bp.read_commit, "__defaults__", (small_repo,))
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
