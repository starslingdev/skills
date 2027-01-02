#!/usr/bin/env python3
"""Copy ci-secure into a repository, and check later that it is still what was copied.

Installing ci-secure as a CI gate VENDORS it: the engine, the gate and the
licence are copied into the adopter's repository and reviewed in a pull request
like any other code. Nothing is fetched and executed at CI time — a pin can be
moved or deleted in a repository the adopter does not control, and a job that
fetches and runs code is one upstream compromise away from running whatever
arrives. We ship a detector for that shape; we should not be the ones asking
people to run it.

What that buys, and what it costs: the adopter can read every line that will
judge their pull requests, and it never changes underneath them. In exchange
the copy goes stale, so this script also writes VENDORED.json — the skill
version, the source commit, and a hash per file — which turns "has anyone
edited our copy?" into a command instead of a visual diff. It does NOT
answer "is our copy current": `--verify` compares the copy against its own
manifest, never against this skill, so the recorded version is the only
staleness signal and reading it is a human step.

    vendor.py --into <repo>       copy in (or refresh), write the manifest, and
                                  PROVE the installed gate can fail
    vendor.py --verify <dir>      recompute the hashes and compare
    vendor.py --self-test <dir>   re-run that proof on an existing copy

What the manifest is NOT is a tamper seal. Anyone who can edit the vendored
gate can edit the manifest in the same commit, and no amount of hashing changes
that. It catches the accident — a local edit made to debug something, still
sitting there six months later, quietly weakening a check nobody re-read — and
the accident is the case that actually happens.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_SKILL = _HERE.parent

MANIFEST_NAME = "VENDORED.json"
VENDOR_DIRNAME = "ci-secure"

VENDORED_FILES = (
    "scripts/scan.py",
    "scripts/config.py",
    "scripts/config_facts.py",
    "scripts/gh_utils.py",
    "references/security-patterns.md",
    "scripts/vendor.py",
)

GATE_SOURCE = "scaffold/gate.py"
GATE_DEST = "scripts/gate.py"

WORKFLOW_SOURCE = "scaffold/ci-secure.yml"
WORKFLOW_DEST = ".github/workflows/ci-secure.yml"

LICENSE_DEST = "LICENSE"


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def esc(value: object) -> str:
    return (str(value).replace("%", "%25")
            .replace("\r", "%0D").replace("\n", "%0A"))


def _git(*args: str, timeout: int = 10) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(["git", *args], capture_output=True, text=True,
                          timeout=timeout, env=env)


def source_commit() -> str:
    try:
        out = _git("-C", str(_SKILL), "rev-parse", "HEAD")
    except (OSError, subprocess.SubprocessError):
        return "unknown (no git available)"
    if out.returncode != 0:
        return "unknown (not a git checkout)"
    sha = out.stdout.strip()
    try:
        status = _git("-C", str(_SKILL), "status", "--porcelain")
    except (OSError, subprocess.SubprocessError):
        return f"{sha} (working tree state unknown)"
    if status.returncode != 0:
        return f"{sha} (working tree state unknown)"
    return f"{sha}-dirty" if status.stdout.strip() else sha


def skill_version() -> str:
    sys.path.insert(0, str(_HERE))
    try:
        import config  # noqa: PLC0415
        return str(config.__version__)
    finally:
        sys.path.pop(0)


def _license_source() -> Path | None:
    for candidate in (_SKILL / "LICENSE", _SKILL.parent.parent / "LICENSE"):
        if candidate.is_file():
            return candidate
    return None


def _previously_vendored(dest: Path) -> list[str]:
    path = dest / MANIFEST_NAME
    if not path.is_file():
        return []
    try:
        return sorted(json.loads(path.read_text(encoding="utf-8"))["files"])
    except (ValueError, KeyError, TypeError):
        return []


def _refuse_a_subdirectory(repo: Path) -> None:
    try:
        out = _git("-C", str(repo), "rev-parse", "--show-toplevel")
    except (OSError, subprocess.SubprocessError):     # no git to ask
        return
    if out.returncode != 0:                           # not in a repository
        return

    root = Path(out.stdout.strip())
    if not root.name or root.resolve() == repo.resolve():
        return
    raise SystemExit(
        f"refusing to install: {repo} is inside the repository at {root}, not "
        "its root. A workflow written here is one GitHub never runs, and the "
        "install would look like it had worked. Run this again with "
        f"--into {root}")


def _refuse_a_destination_in_use(dest: Path) -> None:
    if not dest.exists():
        return
    if not dest.is_dir():
        raise SystemExit(
            f"refusing to install: {dest} already exists and is not a "
            "directory, so there is nowhere to put the vendored copy. Move it "
            "aside, then run this again.")
    intruders = sorted(path.relative_to(dest).as_posix()
                       for path in dest.rglob("*") if path.is_file())
    if not intruders:
        return
    shown = ", ".join(intruders[:5])
    more = f" (and {len(intruders) - 5} more)" if len(intruders) > 5 else ""
    raise SystemExit(
        f"refusing to install: {dest} already holds files that are not "
        f"ci-secure's - {shown}{more}. The vendored copy has to be the only "
        "thing in that directory, because the workflow re-checks it against a "
        "manifest on every run and would red on anything else it finds. Move "
        "them somewhere else, then run this again.")


def _refuse_redirected_destinations(repo: Path, dest: Path) -> None:
    root = repo.resolve()
    targets = [dest, dest / MANIFEST_NAME, dest / GATE_DEST, dest / LICENSE_DEST,
               repo / WORKFLOW_DEST, (repo / WORKFLOW_DEST).parent]
    targets += [dest / rel for rel in VENDORED_FILES]
    targets += [parent for target in list(targets)
                for parent in target.parents if repo in parent.parents]

    bad: dict[Path, str] = {}
    for target in targets:
        if target.is_symlink():
            bad.setdefault(target, "is a symlink, so writing it would write "
                                   "somewhere else")
            continue
        try:
            resolved = target.resolve()
        except OSError:                          # symlink loop, unreadable path
            bad.setdefault(target, "cannot be resolved")
            continue
        if not resolved.is_relative_to(root):
            bad.setdefault(target, "resolves outside the repository")

    if bad:
        shallowest = sorted(path for path in bad
                            if not any(other in path.parents for other in bad))
        listed = "\n  ".join(f"{path.relative_to(repo)} {bad[path]}"
                             for path in shallowest)
        raise SystemExit(
            "refusing to install: these destinations are not the plain paths "
            "they look like, so installing would write somewhere other than "
            f"where this says it writes:\n  {listed}\n"
            "A symlink on one of those paths is almost certainly not what you "
            "want under a security gate. Remove it, then run this again.")


def install(repo: Path) -> Path:
    gate = _SKILL / GATE_SOURCE
    workflow_source = _SKILL / WORKFLOW_SOURCE
    if not gate.is_file() or not workflow_source.is_file():
        raise SystemExit(
            "this looks like a VENDORED copy of ci-secure, which can verify "
            "itself but cannot install: the scaffold and the rest of the skill "
            "are not here. Run --into from an installed ci-secure skill, or ask "
            "ci-secure to refresh this copy.")

    missing = [rel for rel in VENDORED_FILES if not (_SKILL / rel).is_file()]
    if missing:                                  # pragma: no cover - defensive
        raise SystemExit(f"ci-secure is incomplete, cannot vendor: {missing}")

    licence = _license_source()
    if licence is None:                          # pragma: no cover - defensive
        raise SystemExit(
            "no LICENSE found to vendor; copying the code without it would be a "
            "licence violation, so this refuses rather than shipping one")

    dest = repo / VENDOR_DIRNAME
    _refuse_a_subdirectory(repo)
    _refuse_redirected_destinations(repo, dest)

    first_install = not (dest / MANIFEST_NAME).is_file()
    if first_install:
        _refuse_a_destination_in_use(dest)
    stale = set(_previously_vendored(dest)) - set(vendored_paths())

    for rel in VENDORED_FILES:
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(_SKILL / rel, target)
    shutil.copy2(gate, dest / GATE_DEST)
    shutil.copy2(licence, dest / LICENSE_DEST)

    resolved_dest = dest.resolve()
    for rel in sorted(stale):
        candidate = Path(rel)
        if candidate.is_absolute() or ".." in candidate.parts:
            print(f"::warning::ignoring manifest entry {esc(rel)!r}, which points "
                  "outside the vendored directory")
            continue
        old = dest / rel
        try:
            inside = old.resolve().is_relative_to(resolved_dest)
        except OSError:                          # pragma: no cover - defensive
            inside = False
        if not inside:
            print(f"::warning::ignoring manifest entry {esc(rel)!r}, which resolves "
                  "outside the vendored directory")
            continue
        if old.is_file():
            old.unlink()
            print(f"removed {esc(rel)}, which this version no longer vendors")

    write_manifest(dest)

    workflow = repo / WORKFLOW_DEST
    if not first_install:
        print("this is a refresh, so the workflow was not touched - it is "
              "yours, including where it lives. To take up template changes, "
              f"diff yours against {WORKFLOW_SOURCE} in the skill and apply "
              "what you want.")
    elif workflow.exists():
        print(f"::warning::{WORKFLOW_DEST} already existed and was NOT "
              "replaced, so nothing here runs the gate yet. Compare it "
              f"against {WORKFLOW_SOURCE} in the skill and merge what you "
              "need, or move it aside and run this again.")
    else:
        workflow.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(workflow_source, workflow)
        print(f"wrote the workflow to {WORKFLOW_DEST}")

    return dest


def vendored_paths() -> list[str]:
    return sorted([*VENDORED_FILES, GATE_DEST, LICENSE_DEST])


def write_manifest(dest: Path) -> Path:
    manifest = {
        "skill": "ci-secure",
        "skill_version": skill_version(),
        "source_commit": source_commit(),
        "source_repo": "https://github.com/starslingdev/skills",
        "files": {rel: sha256(dest / rel) for rel in vendored_paths()},
        "note": (
            "Written by the ci-secure setup you ran. `vendor.py --verify` "
            "recomputes these hashes. To update the vendored copy, ask "
            "ci-secure to refresh it. A refresh OVERWRITES the files listed "
            "here, so any hand edit to them is replaced and shows up in "
            "`git diff` — review that before you commit."
        ),
    }
    path = dest / MANIFEST_NAME
    path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8")
    return path


def verify(dest: Path) -> int:
    manifest_path = dest / MANIFEST_NAME
    if not manifest_path.is_file():
        print(f"::error::{MANIFEST_NAME} is missing from {dest} - cannot tell "
              "what this copy of ci-secure was supposed to be")
        return 1
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        recorded = manifest["files"]
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        print(f"::error::{MANIFEST_NAME} is unreadable ({esc(repr(exc))})")
        return 1
    if not isinstance(manifest, dict) or not isinstance(recorded, dict):
        print(f"::error::{MANIFEST_NAME} does not have the shape of a "
              "manifest - `files` must be a mapping of path to hash. Ask "
              "ci-secure to refresh the vendored copy, which rewrites it.")
        return 1

    drift = []
    for rel in sorted(set(vendored_paths()) - set(recorded)):
        drift.append(f"{rel}: no longer listed in {MANIFEST_NAME}, so the copy "
                     "cannot be checked against what was reviewed")
    for rel, expected in sorted(recorded.items()):
        path = dest / rel
        if not path.is_file():
            drift.append(f"{rel}: missing")
        elif sha256(path) != expected:
            drift.append(f"{rel}: modified")
    for path in dest.rglob("*"):
        rel = path.relative_to(dest).as_posix()
        if "__pycache__" in path.parts or path.suffix == ".pyc":
            drift.append(
                f"{rel}: compiled bytecode, which can override the source file "
                "verified above - delete ci-secure/**/__pycache__, and do not "
                "commit it")
            continue
        if path.is_symlink():
            drift.append(
                f"{rel}: a symlink, which a vendored copy never contains - it "
                "makes the verified path and the file that is actually read "
                "two different things")
            continue
        if not path.is_file() or rel == MANIFEST_NAME or rel in recorded:
            continue
        drift.append(f"{rel}: not in the manifest")

    if not drift:
        print(f"ci-secure vendored copy matches {MANIFEST_NAME} "
              f"(skill v{esc(manifest.get('skill_version', '?'))}, "
              f"from {esc(manifest.get('source_commit', '?'))})")
        return 0

    for item in drift:
        print(f"::error::vendored ci-secure has drifted - {esc(item)}")
    print("::error::the vendored gate is no longer the code that was reviewed. "
          "Ask ci-secure to refresh the vendored copy, then review the "
          "resulting diff, or revert the local edit.")
    return 1



SELF_TEST_TIMEOUT_S = 300

PROOF_FACT = "sec.permissions.workflow-declares"

_PROOF_WORKFLOW_UNSAFE = """\
name: ci-secure self-proof (throwaway fixture, not part of any repository)
on: [pull_request]
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: echo self-proof
"""

_PROOF_WORKFLOW_SAFE = """\
name: ci-secure self-proof (throwaway fixture, not part of any repository)
on: [pull_request]
permissions:
  contents: read
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: echo self-proof
"""

_PROOF_CODEOWNERS = ".github/ @ci-secure-self-proof\n"


def _gate_env(dest: Path, workspace: Path) -> dict:
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("GITHUB_", "CI_SECURE_"))}
    env.update({
        "GITHUB_WORKSPACE": str(workspace),
        "CI_SECURE_ENGINE": str(dest / "scripts" / "scan.py"),
        "CI_SECURE_GH_IMPOSTOR": "off",
        "CI_SECURE_GH_STRICT": "0",
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    return env


def _run_gate(dest: Path, workspace: Path):
    try:
        return subprocess.run(
            [sys.executable, str(dest / GATE_DEST)],
            capture_output=True, text=True, errors="replace",
            cwd=str(workspace), env=_gate_env(dest, workspace),
            timeout=SELF_TEST_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired):
        return None


def _write_proof_tree(root: Path, workflow: str, codeowners: str = "") -> Path:
    (root / ".github" / "workflows").mkdir(parents=True, exist_ok=True)
    (root / ".github" / "workflows" / "self-proof.yml").write_text(
        workflow, encoding="utf-8")
    if codeowners:
        (root / ".github" / "CODEOWNERS").write_text(codeowners, encoding="utf-8")
    return root


def _unproven_cause(run) -> str:
    if "PyYAML is required" in run.stdout + run.stderr:
        return ("The engine needs PyYAML and could not import it here; CI "
                "installs it.")
    if "engine failed to run" in run.stdout:
        return ("The engine could not start here - most often its own "
                "requirements are missing on this machine, which CI installs.")
    return ("The cause is not diagnosed here: the gate's own output is quoted "
            "above, and it distinguishes an engine that cannot start on this "
            "machine from a vendored copy that is broken everywhere.")


def _headline(output: str) -> str:
    for line in output.splitlines():
        if "facts pass" in line:
            return line.strip()
    return "(the gate printed no headline)"


def self_test(dest: Path) -> int:
    gate = dest / GATE_DEST
    if not gate.is_file():
        print(f"::error::self-proof: no gate at {gate}, so there is nothing to "
              "prove. This copy is not a working install.")
        return 1

    try:
        with tempfile.TemporaryDirectory(prefix="ci-secure-self-proof-") as tmp:
            unsafe = _write_proof_tree(Path(tmp) / "unsafe",
                                       _PROOF_WORKFLOW_UNSAFE,
                                       _PROOF_CODEOWNERS)
            safe = _write_proof_tree(Path(tmp) / "safe", _PROOF_WORKFLOW_SAFE,
                                     _PROOF_CODEOWNERS)
            red = _run_gate(dest, unsafe)
            green = _run_gate(dest, safe)
    except OSError as exc:
        print(f"::warning::self-proof COULD NOT RUN: the throwaway fixtures "
              f"could not be created or cleaned up here ({exc!r}). The gate is "
              f"installed and UNPROVEN - re-run `vendor.py --self-test {dest}` "
              "somewhere with a usable temporary directory.")
        return 2

    if red is None or green is None:
        print("::warning::self-proof COULD NOT RUN: the gate did not finish "
              f"within {SELF_TEST_TIMEOUT_S}s, or could not be started at all. "
              "The gate is installed and UNPROVEN - re-run "
              f"`vendor.py --self-test {dest}` somewhere it can run.")
        return 2

    expected = f"ci-secure fact failed: {PROOF_FACT} -"
    if red.returncode != 0 and expected not in red.stdout:
        for line in (red.stdout + red.stderr).splitlines()[-20:]:
            print(f"gate| {line}")
        print("::warning::self-proof COULD NOT RUN: the gate went red on the "
              "throwaway vulnerable workflow, but not because a security fact "
              f"failed ({PROOF_FACT} was never reported), so it proves nothing "
              f"about the check. {_unproven_cause(red)} The gate is installed "
              f"and UNPROVEN: re-run `vendor.py --self-test {dest}` once that "
              "is resolved.")
        return 2

    if red.returncode == 0:
        for line in red.stdout.splitlines()[-20:]:
            print(f"gate| {line}")
        print("::error::self-proof FAILED: the gate passed a workflow that "
              f"fails `{PROOF_FACT}` - it declares no `permissions:` block. A "
              "gate that cannot go red is not a gate, and making this a "
              "required check would add a green tick and no protection. Do not "
              "rely on this install. The files are already on disk - including "
              f"`{WORKFLOW_DEST}`, which runs on every pull request from the "
              "next push - so revert them or ask ci-secure to refresh the copy "
              "before committing anything.")
        return 1

    if green.returncode != 0:
        for line in (green.stdout + green.stderr).splitlines()[-20:]:
            print(f"gate| {line}")
        if "ci-secure fact failed:" not in green.stdout:
            print("::warning::self-proof COULD NOT RUN: the gate went red on "
                  "the throwaway workflow with the hole CLOSED, but not "
                  "because a security fact failed, so it says nothing about "
                  f"whether this gate reds indiscriminately. "
                  f"{_unproven_cause(green)} The gate is installed and "
                  f"UNPROVEN: re-run `vendor.py --self-test {dest}` once that "
                  "is resolved.")
            return 2
        print("::error::self-proof FAILED: the gate went red on the throwaway "
              "workflow with the hole CLOSED, so its red on the vulnerable one "
              "proves nothing - a gate wedged red reds on everything, and "
              "requiring it would block every pull request. Do not rely on "
              "this install.")
        return 1

    print(f"self-proof PASSED: pointed at a throwaway workflow that fails "
          f"`{PROOF_FACT}`, the installed gate exited {red.returncode} and "
          f"named that fact; pointed at the same workflow with the hole "
          f"closed, it exited 0. The gate can fail, and it does not fail "
          "indiscriminately. Both fixtures were temporary files, now deleted - "
          "nothing was written into this repository.")
    return 0


def report_on_this_repo(dest: Path, repo: Path, proved: int = 0) -> None:
    if proved == 1:
        print("Not reporting what this gate makes of your code: it just failed "
              "its own proof, so its verdict on any repository - including a "
              "clean bill of health - is worth exactly nothing.")
        return
    if proved == 2:
        print("What the gate will say about your code is NOT KNOWN YET: the "
              "proof could not run on this machine, so a run against your tree "
              "here would fail for that same local reason and say nothing "
              "about CI.")
        return
    run = _run_gate(dest, repo)
    if run is None:
        print("::warning::the gate could not be run against this repository "
              f"within {SELF_TEST_TIMEOUT_S}s, so what it will say about your "
              "code is not known yet.")
        return
    reds = [line.split("::error::", 1)[1] for line in run.stdout.splitlines()
            if line.startswith("::error::")]
    if run.returncode != 0 and not reds:
        for line in (run.stdout + run.stderr).splitlines()[-20:]:
            print(f"gate| {line}")
        print(f"::warning::the gate exited {run.returncode} on this repository "
              "and did not report a single finding, so the scan of your code "
              "produced no usable result. Its own output is above. What it "
              "will say about your code is not known yet.")
        return
    facts = [item for item in reds if item.startswith("ci-secure fact failed:")]
    integrity = [item for item in reds if item not in facts]
    print(f"on THIS repository, blocking (no --advisory): "
          f"{_headline(run.stdout)}")
    for item in facts:
        print(f"  would block: {item}")
    if facts:
        print("  The workflow this install writes passes `--advisory`, so "
              "those are REPORTED and do not block until that flag is "
              "removed.")
    for item in integrity:
        print(f"  blocks even in --advisory mode: {item}")
    if integrity:
        print("  `--advisory` downgrades failed FACTS only. These say the scan "
              "itself could not be trusted, so they stay red - the first run "
              "of this gate on this repository will be RED until they are "
              "resolved.")



_GUARD_DOCS = ("CLAUDE.md", "AGENTS.md", "CONTRIBUTING.md",
               ".github/CONTRIBUTING.md", "docs/CONTRIBUTING.md")
_GUARD_DOC_BYTES = 400_000
_GUARD_LINE_CHARS = 2_000
_GUARD_CONVENTION = re.compile(
    r"guard\w*\b[^\n]{0,60}\bregist"           # "every guard ... registered"
    r"|regist\w*\b[^\n]{0,60}\bguard\b"        # "register ... guard"
    r"|\bguard:[a-z][\w-]*",                   # a `guard:verify`-style task
    re.IGNORECASE)


def guard_convention_notice(repo: Path) -> list[str]:
    notices = []
    for rel in _GUARD_DOCS:
        path = repo / rel
        if not path.is_file() or path.is_symlink():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")[
                :_GUARD_DOC_BYTES]
        except OSError:                          # pragma: no cover - defensive
            continue
        for number, line in enumerate(text.splitlines(), 1):
            if len(line) > _GUARD_LINE_CHARS:
                continue
            if _GUARD_CONVENTION.search(line):
                quote = line.strip()
                clipped = quote[:160] + ("..." if len(quote) > 160 else "")
                notices.append(f"{rel}:{number}: {esc(clipped)}")
                break                            # one quote per file is enough
    return notices


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--into", metavar="REPO",
                       help="repository root to vendor ci-secure into")
    group.add_argument("--verify", metavar="DIR",
                       help="vendored ci-secure directory to check")
    group.add_argument("--self-test", metavar="DIR", dest="self_test",
                       help="prove an installed gate can fail, against "
                            "throwaway fixtures; writes nothing")
    args = parser.parse_args(argv)

    if args.verify:
        return verify(Path(args.verify).resolve())

    if args.self_test:
        dest = Path(args.self_test).resolve()
        outcome = self_test(dest)
        report_on_this_repo(dest, dest.parent, outcome)
        return outcome

    repo = Path(args.into).resolve()
    dest = install(repo)
    print(f"vendored ci-secure into {dest}")

    for notice in guard_convention_notice(repo):
        print(f"::warning::a line here reads like a guard-registration "
              f"convention, and if it is one, the ci-secure gate has NOT been "
              f"registered with it - {notice}")

    outcome = self_test(dest)
    report_on_this_repo(dest, repo, outcome)
    return 1 if outcome == 1 else 0


if __name__ == "__main__":
    sys.exit(main())
