#!/usr/bin/env python3
"""Build the StarSling plugin from the skills in this repository.

    python3 maintainers/plugin/build_plugin.py --target claude --out DIR
    python3 maintainers/plugin/build_plugin.py --target claude --commit
    python3 maintainers/plugin/build_plugin.py --target openai --zip FILE

One plugin is built from the skills under `skills/`. `claude_version.py` and
`openai_version.py` say what each directory's copy leaves out. The build reads a commit
(`--rev`, default HEAD), never the working tree, so an uncommitted or ignored
file cannot ship. RELEASING.md says how the output reaches each directory.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import posixpath
import re
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

import yaml

import claude_version
import openai_version

REPO = Path(__file__).resolve().parents[2]
SOURCE = "maintainers/plugin/"
TARGETS = ("claude", "openai")
# The branch Claude's directory follows. It holds only the built plugin.
BRANCH = "plugin"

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
_VERSION = re.compile(r"(0|[1-9][0-9]*)[.](0|[1-9][0-9]*)[.](0|[1-9][0-9]*)")

_LINK = re.compile(r"\]\((?!https?:|#|mailto:)([^)\s]+)\)")
_FENCE = re.compile(r"^ {0,3}(```+|~~~+).*?^ {0,3}\1", re.M | re.S)
# A code span never crosses a blank line, so one stray backtick cannot hide the
# links in the rest of the file.
_CODE = re.compile(r"(?<!`)(`+)(?!`)(?:(?!\n[ \t]*\n).)+?(?<!`)\1(?!`)", re.S)

# StarSling counts signups by the link's `source` word. The plugin's copies of
# the signup link carry its own word, whatever word the plain skill's link has.
_SIGNUP = re.compile(
    rb"https://runners\.starsling\.dev/login(?:\?source=[A-Za-z0-9_-]+)?(?![A-Za-z0-9_/?&=-])")
SIGNUP = b"https://runners.starsling.dev/login?source=starsling-plugin"


class BuildError(Exception):
    pass


class Executable(bytes):
    """A file whose executable bit is set: some skills run their scripts by path."""


def resolve_commit(rev: str, repo: Path) -> str:
    resolved = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "--end-of-options", f"{rev}^{{commit}}"],
        check=True, capture_output=True).stdout
    return resolved.decode("ascii").strip()


def release_version(value: str) -> tuple[int, int, int]:
    match = _VERSION.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise BuildError(f"version {value!r} is not MAJOR.MINOR.PATCH")
    major, minor, patch = match.groups()
    return int(major), int(minor), int(patch)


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
            kind = Executable if member.mode & 0o100 else bytes
            files[member.name] = kind(handle.read())
    return files


def ships(path: str) -> bool:
    parts = path.split("/")
    if parts[0] != "skills" or len(parts) < 3:
        return False
    return path in KEPT or parts[2] not in DEV_DIRS


def tag_signup(data: bytes) -> bytes:
    """`data` with every StarSling signup link marked as coming from the plugin."""
    return type(data)(_SIGNUP.sub(SIGNUP, data))


def codex_manifest(manifest: dict, interface: dict) -> dict:
    shared = {key: value for key, value in manifest.items() if key != "displayName"}
    # The skills run local programs, which OpenAI lists as "Desktop only".
    return {**shared, "skills": "./skills/", "interface": interface,
            "requires_local_executor": True}


def _json(value: dict) -> bytes:
    return (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode()


def plugin_tree(source: dict[str, bytes], target: str) -> dict[str, bytes]:
    """The plugin folder for `target`, as {path: content}."""
    missing = [path for path in KEPT if path not in source]
    if missing:
        raise BuildError("KEPT names files that no longer exist: " + ", ".join(missing))
    tree = {path: tag_signup(data) for path, data in source.items() if ships(path)}
    tree["LICENSE"] = source["LICENSE"]
    tree["README.md"] = source[SOURCE + "LISTING.md"]
    manifest = json.loads(source[SOURCE + "plugin.json"])
    icon = source[SOURCE + "assets/icon.png"]
    if target == "claude":
        try:
            tree = claude_version.claude_tree(tree)
        except (SyntaxError, ValueError) as error:
            raise BuildError(f"claude_version.py: {error}") from None
        tree["README.md"] = source[SOURCE + "claude-listing.md"]
        tree[".claude-plugin/plugin.json"] = _json(manifest)
        tree[".claude-plugin/icon.png"] = icon
    else:
        try:
            tree = openai_version.openai_tree(tree)
        except openai_version.EditError as error:
            raise BuildError(str(error)) from None
        interface = json.loads(source[SOURCE + "openai-interface.json"])
        manifest["description"] = interface.pop("description")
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


def skill_header(text: str) -> dict:
    """A SKILL.md's front matter, or {} when there is none to read."""
    match = re.match(r"---\n(.*?)\n---\n", text, re.S)
    try:
        header = yaml.safe_load(match[1]) if match else None
    except yaml.YAMLError:
        header = None
    return header if isinstance(header, dict) else {}


def problems(tree: dict[str, bytes], target: str) -> list[str]:
    """What a directory would refuse, plus links that broke in packaging."""
    found = broken_links(tree)
    found += [f"{path} is over 5 MiB" for path, data in tree.items() if len(data) > MAX_FILE]
    folder = ".claude-plugin" if target == "claude" else ".codex-plugin"
    manifest = json.loads(tree[f"{folder}/plugin.json"])
    try:
        release_version(manifest["version"])
    except BuildError as error:
        found.append(str(error))
    if len(manifest["description"]) > MAX_DESCRIPTION:
        found.append(f"description is over {MAX_DESCRIPTION} characters")
    skills = sorted({path.split("/")[1] for path in tree if path.startswith("skills/")})
    for skill in skills:
        header = skill_header(tree.get(f"skills/{skill}/SKILL.md", b"").decode("utf-8"))
        name, description = header.get("name"), header.get("description")
        if name != skill:
            found.append(f"skills/{skill}/SKILL.md is missing or named {name!r}")
        if not isinstance(description, str) or not 0 < len(description) <= MAX_DESCRIPTION:
            found.append(f"{skill}: description must be 1 to {MAX_DESCRIPTION} characters")
        if len(f"{manifest['name']}:{skill}") > MAX_IDENTITY:
            found.append(f"{manifest['name']}:{skill} is over {MAX_IDENTITY} characters")
    if target == "openai":
        found += openai_version.offers(tree)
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


def oversize(tree: dict[str, bytes]) -> str | None:
    """Why Claude's directory would time out on this package. This stops a release, not
    other builds, so a larger one can still be tried in the portal."""
    total = sum(map(len, tree.values()))
    if total <= claude_version.MAX_TOTAL:
        return None
    return (f"the plugin is {total / 1e6:.2f} MB, over the "
            f"{claude_version.MAX_TOTAL / 1e6:.2f} MB that Claude's directory is known to check in time")


def _mode(data: bytes) -> int:
    return 0o755 if isinstance(data, Executable) else 0o644


def write_folder(tree: dict[str, bytes], out: Path) -> None:
    if out.exists() and any(out.iterdir()):
        raise BuildError(f"{out} is not empty")
    for path, data in tree.items():
        goal = out / path
        goal.parent.mkdir(parents=True, exist_ok=True)
        goal.write_bytes(data)
        goal.chmod(_mode(data))


def write_zip(tree: dict[str, bytes], out: Path) -> None:
    """The same commit always gives the same bytes: fixed order and dates."""
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(tree):
            entry = zipfile.ZipInfo(path, (2020, 1, 1, 0, 0, 0))
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.external_attr = _mode(tree[path]) << 16
            archive.writestr(entry, tree[path])


def commit_build(tree: dict[str, bytes], rev: str, repo: Path = REPO) -> str:
    """Commit the plugin on top of origin's release branch, and return the commit.

    Moves no branch and touches neither the index nor the working tree: nothing
    is released until someone pushes the commit.
    """
    def git(*args: str, env: dict[str, str] | None = None, check: bool = True) -> str:
        return subprocess.run(["git", "-C", str(repo), *args], check=check,
                              capture_output=True, env=env).stdout.decode().strip()

    source = resolve_commit(rev, repo)
    version = json.loads(tree[".claude-plugin/plugin.json"])["version"]
    building = release_version(version)
    # Ask the remote, so a stale local copy of the branch cannot be built on.
    listed = git("ls-remote", "origin", f"refs/heads/{BRANCH}")
    parent = listed.split()[0] if listed else None
    if parent:
        git("fetch", "--quiet", "origin", f"refs/heads/{BRANCH}")
        live = json.loads(git("show", f"{parent}:.claude-plugin/plugin.json"))["version"]
        released = release_version(live)
        if building == released:
            raise BuildError(f"version {version} is already released; raise it in plugin.json")
        if building < released:
            raise BuildError(f"version {version} is older than released version {live}; "
                             "raise it in plugin.json")
    with tempfile.TemporaryDirectory() as scratch:
        folder = Path(scratch, "plugin")
        write_folder(tree, folder)
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(scratch, "index"))}
        git("-c", "core.autocrlf=false", "-c", "core.fileMode=true",
            f"--work-tree={folder}", "add", "--all", "--force", str(folder), env=env)
        built = git("write-tree", env=env)
    return git("commit-tree", built, *(["-p", parent] if parent else []),
               "-m", f"Plugin {version}", "-m", f"Built from {source}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--target", choices=TARGETS, required=True)
    parser.add_argument("--rev", default="HEAD", help="commit to build from (default HEAD)")
    output = parser.add_mutually_exclusive_group(required=True)
    output.add_argument("--out", type=Path, help="write the plugin into this empty folder")
    output.add_argument("--zip", type=Path, help="write the plugin as a ZIP file")
    output.add_argument("--commit", action="store_true",
                        help=f"commit the plugin for the {BRANCH} branch, without pushing it")
    args = parser.parse_args(argv)
    if args.commit and args.target != "claude":
        parser.error("--commit is for the claude target")
    try:
        source = resolve_commit(args.rev, REPO)
        tree = plugin_tree(read_commit(source, REPO), args.target)
        found = problems(tree, args.target)
        if found:
            raise BuildError("not built:\n  " + "\n  ".join(found))
        too_big = oversize(tree) if args.target == "claude" else None
        if args.commit and too_big:
            raise BuildError(f"not built:\n  {too_big}")
        if args.commit:
            made = f"commit {commit_build(tree, source, REPO)}"
        elif args.out:
            write_folder(tree, args.out)
            made = str(args.out)
        else:
            write_zip(tree, args.zip)
            made = str(args.zip)
    except (BuildError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as error:
        print(f"error: {error.stderr.decode(errors='replace').strip()}", file=sys.stderr)
        return 1
    size = sum(map(len, tree.values())) / 1024 / 1024
    print(f"built {args.target} plugin: {len(tree)} files, {size:.1f} MiB -> {made}")
    if args.target == "claude":
        if too_big:
            print(f"too big to release: {too_big}")
        for line in reviewer_holds(tree):
            print(f"a reviewer will check: {line}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
