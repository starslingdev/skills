#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

_DIR = Path(__file__).resolve().parent


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run ci-secure's scan and write one findings JSON.",
    )
    parser.add_argument("--root", required=True, help="Repo root to scan.")
    parser.add_argument("--out", required=True, type=Path, help="Findings JSON path.")
    parser.add_argument("--repo", default=None, help="owner/repo for the dormancy lookup and the API-gated config facts.")
    parser.add_argument(
        "--gh-impostor", choices=["auto", "on", "off"], default="auto",
        help="Pass-through to scan.py's GitHub API lookups (the impostor-SHA "
             "check and the P14.24 release-immutability lookup).",
    )
    parser.add_argument("--catalog", default=None, help="Override catalog path.")
    args = parser.parse_args(argv)

    run_start = time.time()

    try:
        args.out.unlink(missing_ok=True)
    except OSError as e:
        print(f"ERROR: cannot clear {args.out}: {e}", file=sys.stderr)
        return 1

    scan_cmd = [
        sys.executable, str(_DIR / "scan.py"),
        "--root", args.root, "--gh-impostor", args.gh_impostor,
    ]
    if args.repo:
        scan_cmd += ["--repo", args.repo]
    if args.catalog:
        scan_cmd += ["--catalog", args.catalog]
    scan = subprocess.run(scan_cmd, stdout=subprocess.PIPE, text=True)
    if scan.returncode == 2:
        print(
            f"ERROR: scan.py exited 2 — invalid argument, not a coverage "
            f"failure. Fix the flag reported in the stderr above and re-run.",
            file=sys.stderr,
        )
        return scan.returncode
    if scan.returncode != 0:
        print(
            f"ERROR: scan.py exited {scan.returncode} — coverage failure, not a "
            f"clean repo. Surface the stderr above and stop; do not render.",
            file=sys.stderr,
        )
        return scan.returncode
    try:
        data = json.loads(scan.stdout or "")
        if not isinstance(data, dict) or not isinstance(data.get("findings"), list):
            raise ValueError("missing `findings` array")
    except (json.JSONDecodeError, ValueError) as e:
        print(
            f"ERROR: scan.py exited 0 but produced unparseable/empty findings "
            f"({e}) — coverage failure, not a clean repo. Stop; do not render.",
            file=sys.stderr,
        )
        return 1

    timings = data.get("timings") if isinstance(data.get("timings"), dict) else {}
    timings["scripted_end_epoch"] = round(time.time(), 3)
    timings["scripted_total_s"] = round(time.time() - run_start, 2)
    data["timings"] = timings

    tmp = args.out.with_name(args.out.name + ".partial")
    try:
        tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        tmp.replace(args.out)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass

    groups = sorted({f.get("pattern", "?") for f in data["findings"]})
    sys.stdout.write(json.dumps(groups) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
