#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Record an orchestrator-measured phase duration into the "
        "findings JSON timings block."
    )
    parser.add_argument(
        "--findings", required=True, type=Path,
        help="Path to the findings JSON to update in place.",
    )
    parser.add_argument(
        "--phase", required=True,
        help="Timing key to set, e.g. fixes_s.",
    )
    parser.add_argument(
        "--seconds", required=True, type=float,
        help="Wall-clock seconds the orchestrator measured for the phase.",
    )
    args = parser.parse_args(argv)

    try:
        data = json.loads(args.findings.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        print(f"ERROR: cannot read findings JSON {args.findings}: {e}", file=sys.stderr)
        return 1
    if not isinstance(data, dict):
        print(f"ERROR: findings JSON {args.findings} is not an object", file=sys.stderr)
        return 1

    timings = data.get("timings")
    if not isinstance(timings, dict):
        timings = {}
    timings[args.phase] = round(args.seconds, 2)
    data["timings"] = timings
    args.findings.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
