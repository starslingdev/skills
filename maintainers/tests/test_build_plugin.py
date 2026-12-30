"""The plugin build ships what the skills need, and nothing a directory refuses."""
from __future__ import annotations

import importlib.util
import json
import struct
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
    return bp.read_commit("HEAD")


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
    assert all(tree[p] == source[p] for p in tree if p.startswith("skills/"))


def test_each_directory_gets_its_own_manifest_and_icon(source):
    claude, openai = (bp.plugin_tree(source, target) for target in bp.TARGETS)
    assert ".codex-plugin/plugin.json" not in claude and ".claude-plugin/icon.png" in claude
    assert ".claude-plugin/plugin.json" not in openai
    a = json.loads(claude[".claude-plugin/plugin.json"])
    b = json.loads(openai[".codex-plugin/plugin.json"])
    assert (a["name"], a["version"]) == (b["name"], b["version"])


def test_the_icon_fits_both_directories(source):
    icon = source[bp.SOURCE + "assets/icon.png"]
    width, height = struct.unpack(">II", icon[16:24])
    assert width == height and 512 <= width <= 2048 and len(icon) < 2 * 1024 * 1024


def test_a_link_into_a_left_out_file_is_refused(source):
    path = "skills/ci-score/SKILL.md"
    broken = {**source, path: source[path] + b"\nSee [the tests](tests/conftest.py).\n"}
    found = bp.problems(bp.plugin_tree(broken, "claude"), "claude")
    assert found == [f"{path} links to tests/conftest.py"]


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
    ("openai-interface.json", {"logo": "./assets/gone.png"}, "logo"),
])
def test_a_field_a_directory_would_refuse_is_refused(source, name, changes, expected):
    tree = bp.plugin_tree(_edit(source, name, changes), "openai")
    assert any(expected in line for line in bp.problems(tree, "openai"))


@pytest.mark.parametrize("front, expected", [
    (b"---\nname: other\ndescription: d\n---\n", "named 'other'"),
    (b"---\nname: sling\ndescription: >-\n  " + b"x " * 600 + b"\n---\n", "description must be"),
    (b"---\nname: sling\n---\n", "description must be"),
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
