#!/usr/bin/env python3
"""Scaffold the `no-run-history` eval fixture (issue #644).

    scaffold.py <empty sandbox dir> <aux dir>

Writes a git checkout with no remote: a Node project whose one workflow,
`checks.yml`, runs lint, typecheck and format as three jobs that each check out
and install before a single command. It prints `EVAL_GH_SIGNED_OUT=1`, so the
eval runner gives the session a `gh` that is installed but not signed in and
no GitHub token. No run history can be read, and the skill answers from the
workflow files. Maintainer harness only.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

_JOB = """  {name}:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-node@v4
        with: {{node-version: 22}}
      - run: npm ci
      - run: npm run {script}
"""

_WORKFLOW = ("name: checks\non: [pull_request]\npermissions:\n  contents: read\njobs:\n"
             + "".join(_JOB.format(name=n, script=s) for n, s in (
                 ("lint", "lint"), ("typecheck", "typecheck"), ("format", "format:check"))))

_PACKAGE = {"name": "checks-demo", "version": "1.0.0", "private": True,
            "scripts": {"lint": "eslint .", "typecheck": "tsc --noEmit",
                        "format:check": "prettier --check ."}}

_LOCK = {"name": "checks-demo", "version": "1.0.0", "lockfileVersion": 3,
         "requires": True, "packages": {"": {"name": "checks-demo", "version": "1.0.0"}}}


def _git(sandbox: Path, *args: str) -> None:
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "eval",
           "GIT_AUTHOR_EMAIL": "eval@example.invalid", "GIT_COMMITTER_NAME": "eval",
           "GIT_COMMITTER_EMAIL": "eval@example.invalid"}
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        env.pop(key, None)
    subprocess.run(["git", "-C", str(sandbox), *args], check=True, env=env,
                   capture_output=True, text=True)


def main(sandbox: Path, aux: Path) -> None:
    wf = sandbox / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "checks.yml").write_text(_WORKFLOW, encoding="utf-8")
    (sandbox / "package.json").write_text(json.dumps(_PACKAGE, indent=2) + "\n", encoding="utf-8")
    (sandbox / "package-lock.json").write_text(json.dumps(_LOCK, indent=2) + "\n",
                                               encoding="utf-8")
    _git(sandbox, "init", "-q", "-b", "main")
    _git(sandbox, "add", ".github/workflows/checks.yml", "package.json", "package-lock.json")
    _git(sandbox, "commit", "-q", "-m", "checks")
    print("EVAL_GH_SIGNED_OUT=1")


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))
