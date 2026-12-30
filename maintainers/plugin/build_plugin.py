#!/usr/bin/env python3
"""Build the StarSling plugin from the skills in this repository.

    python3 maintainers/plugin/build_plugin.py --target claude --out DIR
    python3 maintainers/plugin/build_plugin.py --target openai --zip FILE

One plugin holds every skill under `skills/`. The build reads a commit
(`--rev`, default HEAD), never the working tree, so an uncommitted or ignored
file cannot ship. RELEASING.md says how the output reaches each directory.
"""
from __future__ import annotations

import argparse
import io
import json
import posixpath
import re
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SOURCE = "maintainers/plugin/"
TARGETS = ("claude", "openai")

# Left out of every skill: a person who installs the plugin never runs these.
DEV_DIRS = ("tests", "evals")
# The exceptions, each named by the skill's own SKILL.md.
KEPT = (
    "skills/ci-score/evals/prompt-routing.json",
    "skills/ci-secure/tests/verify_report.py",
    "skills/ci-speedup/tests/verify_report.py",
)

# Claude's directory refuses a file over 5 MiB. Past the other two limits it
# holds the version for a human reviewer, so those are reported, not refused.
MAX_FILE = 5 * 1024 * 1024
HOLD_FILE = 256 * 1024
HOLD_COUNT = 512
_IMAGES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".ttf", ".otf", ".woff", ".woff2")

# OpenAI's limits for a final directory submission.
MAX_LISTING_NAME = 30
MAX_DESCRIPTION = 1024
MAX_LONG_DESCRIPTION = 4000
MAX_PROMPTS = 3
MAX_PROMPT = 128
MAX_IDENTITY = 64

_LINK = re.compile(r"\]\((?!https?:|#|mailto:)([^)\s]+)\)")
_FENCE = re.compile(r"^ {0,3}(```+|~~~+).*?^ {0,3}\1", re.M | re.S)
_CODE = re.compile(r"(`+)(?!`).+?(?<!`)\1(?!`)", re.S)


class BuildError(Exception):
    pass


def read_commit(rev: str, repo: Path = REPO) -> dict[str, bytes]:
    """Every file the plugin is built from, as committed at `rev`."""
    archive = subprocess.run(
        ["git", "-C", str(repo), "archive", "--format=tar", rev, "--",
         "skills", "LICENSE", SOURCE.rstrip("/")],
        check=True, capture_output=True).stdout
    files: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        for member in tar:
            if member.isdir():
                continue
            if not member.isfile():
                raise BuildError(f"{member.name} is a link; a plugin ships regular files only")
            handle = tar.extractfile(member)
            assert handle is not None
            files[member.name] = handle.read()
    return files


def ships(path: str) -> bool:
    parts = path.split("/")
    if parts[0] != "skills" or len(parts) < 3:
        return False
    return path in KEPT or parts[2] not in DEV_DIRS


def codex_manifest(manifest: dict, interface: dict) -> dict:
    shared = {key: value for key, value in manifest.items() if key != "displayName"}
    return {**shared, "skills": "./skills/", "interface": interface}


def _json(value: dict) -> bytes:
    return (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode()


def plugin_tree(source: dict[str, bytes], target: str) -> dict[str, bytes]:
    """The plugin folder for `target`, as {path: content}."""
    missing = [path for path in KEPT if path not in source]
    if missing:
        raise BuildError("KEPT names files that no longer exist: " + ", ".join(missing))
    tree = {path: data for path, data in source.items() if ships(path)}
    tree["LICENSE"] = source["LICENSE"]
    tree["README.md"] = source[SOURCE + "LISTING.md"]
    manifest = json.loads(source[SOURCE + "plugin.json"])
    icon = source[SOURCE + "assets/icon.png"]
    if target == "claude":
        tree[".claude-plugin/plugin.json"] = _json(manifest)
        tree[".claude-plugin/icon.png"] = icon
    else:
        interface = json.loads(source[SOURCE + "openai-interface.json"])
        tree[".codex-plugin/plugin.json"] = _json(codex_manifest(manifest, interface))
        tree["assets/icon.png"] = icon
    return tree


def broken_links(tree: dict[str, bytes]) -> list[str]:
    """Relative Markdown links that lead to nothing inside the plugin."""
    folders = {path.rsplit("/", i)[0] for path in tree for i in range(1, path.count("/") + 1)}
    found = []
    for path, data in sorted(tree.items()):
        # History describes the repository as it was, tests included.
        if (not path.endswith(".md") or path.endswith("/CHANGELOG.md")
                or "/changelog.d/" in path):
            continue
        text = _CODE.sub("", _FENCE.sub("", data.decode("utf-8")))
        for link in _LINK.findall(text):
            goal = posixpath.normpath(
                posixpath.join(posixpath.dirname(path), link.split("#", 1)[0]))
            if goal not in tree and goal not in folders:
                found.append(f"{path} links to {link}")
    return found


def skill_field(text: str, name: str) -> str:
    """A front matter value, folded to one line. Enough for name and description."""
    front = text.split("\n---", 1)[0]
    match = re.search(rf"^{name}:[ ]*(?:>-?|\|-?)?[ ]*(.*(?:\n[ ]+.*)*)", front, re.M)
    return " ".join(match[1].split()) if match else ""


def problems(tree: dict[str, bytes], target: str) -> list[str]:
    """What a directory would refuse, plus links that broke in packaging."""
    found = broken_links(tree)
    found += [f"{path} is over 5 MiB" for path, data in tree.items() if len(data) > MAX_FILE]
    folder = ".claude-plugin" if target == "claude" else ".codex-plugin"
    manifest = json.loads(tree[f"{folder}/plugin.json"])
    if not re.fullmatch(r"\d+\.\d+\.\d+", manifest["version"]):
        found.append(f"version {manifest['version']!r} is not MAJOR.MINOR.PATCH")
    if len(manifest["description"]) > MAX_DESCRIPTION:
        found.append(f"description is over {MAX_DESCRIPTION} characters")
    skills = sorted({path.split("/")[1] for path in tree if path.startswith("skills/")})
    for skill in skills:
        text = tree.get(f"skills/{skill}/SKILL.md", b"").decode("utf-8")
        name, description = skill_field(text, "name"), skill_field(text, "description")
        if name != skill:
            found.append(f"skills/{skill}/SKILL.md is missing or named {name!r}")
        if not 0 < len(description) <= MAX_DESCRIPTION:
            found.append(f"{skill}: description must be 1 to {MAX_DESCRIPTION} characters")
        if len(f"{manifest['name']}:{skill}") > MAX_IDENTITY:
            found.append(f"{manifest['name']}:{skill} is over {MAX_IDENTITY} characters")
    if target == "openai":
        ui = manifest["interface"]
        for key in ("displayName", "shortDescription"):
            if not 0 < len(ui[key]) <= MAX_LISTING_NAME:
                found.append(f"interface.{key} must be 1 to {MAX_LISTING_NAME} characters")
        if len(ui["longDescription"]) > MAX_LONG_DESCRIPTION:
            found.append(f"interface.longDescription is over {MAX_LONG_DESCRIPTION} characters")
        prompts = ui["defaultPrompt"]
        if len(prompts) > MAX_PROMPTS or any(len(p) > MAX_PROMPT for p in prompts):
            found.append(f"interface.defaultPrompt allows {MAX_PROMPTS} prompts of "
                         f"{MAX_PROMPT} characters")
        for key in ("composerIcon", "logo"):
            if ui[key].removeprefix("./") not in tree:
                found.append(f"interface.{key} names a file that is not in the plugin")
    return found


def reviewer_holds(tree: dict[str, bytes]) -> list[str]:
    """What makes Claude's directory hold a version for a human reviewer."""
    held = [f"{path} is {len(data) // 1024} KiB (limit 256)"
            for path, data in sorted(tree.items())
            if len(data) > HOLD_FILE and not path.endswith(_IMAGES)]
    if len(tree) > HOLD_COUNT:
        held.append(f"{len(tree)} files (limit {HOLD_COUNT})")
    return held


def write_folder(tree: dict[str, bytes], out: Path) -> None:
    if out.exists() and any(out.iterdir()):
        raise BuildError(f"{out} is not empty")
    for path, data in tree.items():
        goal = out / path
        goal.parent.mkdir(parents=True, exist_ok=True)
        goal.write_bytes(data)


def write_zip(tree: dict[str, bytes], out: Path) -> None:
    """The same commit always gives the same bytes: fixed order and dates."""
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(tree):
            entry = zipfile.ZipInfo(path, (2020, 1, 1, 0, 0, 0))
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.external_attr = 0o644 << 16
            archive.writestr(entry, tree[path])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--target", choices=TARGETS, required=True)
    parser.add_argument("--rev", default="HEAD", help="commit to build from (default HEAD)")
    output = parser.add_mutually_exclusive_group(required=True)
    output.add_argument("--out", type=Path, help="write the plugin into this empty folder")
    output.add_argument("--zip", type=Path, help="write the plugin as a ZIP file")
    args = parser.parse_args(argv)
    try:
        tree = plugin_tree(read_commit(args.rev), args.target)
        found = problems(tree, args.target)
        if found:
            raise BuildError("not built:\n  " + "\n  ".join(found))
        if args.out:
            write_folder(tree, args.out)
        else:
            write_zip(tree, args.zip)
    except BuildError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as error:
        print(f"error: {error.stderr.decode(errors='replace').strip()}", file=sys.stderr)
        return 1
    size = sum(map(len, tree.values())) / 1024 / 1024
    print(f"built {args.target} plugin: {len(tree)} files, {size:.1f} MiB -> {args.out or args.zip}")
    if args.target == "claude":
        for line in reviewer_holds(tree):
            print(f"a reviewer will check: {line}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
