"""Match native rule timing to the job API time for that exact step."""
from __future__ import annotations

from collections.abc import Iterable
import json
import math
import re
import shlex
from typing import Any

from secret_redaction import redact_secrets

from . import CollectedRuns, Pattern

MIN_STEP_SHARE = 0.5
_ANCHOR = "opt123-one-lint-rule-dominates"  # report-defaults: internal
_FIX = "profile-slow-lint-rule"  # report-defaults: internal
_TITLE = "One lint rule dominates the captured step"  # report-defaults: internal
_HEADER = re.compile(r"^Rule\s*\|\s*Time \(ms\)\s*\|\s*Relative\s*$")  # report-defaults: internal
_DIVIDER = re.compile(r"^\s*:-+\|-+:\|-+:\s*$")  # report-defaults: internal
_ROW = re.compile(r"^\s*([@A-Za-z0-9_./-]+)\s*\|\s*(\d+\.\d+)\s*\|\s*(\d+\.\d+)%\s*$")  # report-defaults: internal
_LINTER = re.compile(r"^(?:TIMING=[A-Za-z0-9]+\s+)?(?:(?:npx|pnpm exec|bunx)\s+)?(eslint|oxlint)(?:\s|$)")  # report-defaults: internal
_INELIGIBLE = re.compile(r"[$`;&|<>]|(?:^|\s)--(?:rule|no-config-lookup|help|version)(?:[=\s]|$)")  # report-defaults: internal


_OX_HEADER = re.compile(r"^Rule\s+Time \(ms\)\s+Relative\s+Calls\s+Source$")  # report-defaults: internal
_OX_DIVIDER = re.compile(r"^-+(?:\s+-+){4}$")  # report-defaults: internal
_OX_ROW = re.compile(
    r"^([@A-Za-z0-9_./-]+)\s+(\d+\.\d+)\s+(\d+\.\d+)%\s+"
    r"\d+\s+(native|js-plugin|type-aware)$"
)  # report-defaults: internal


def _timed_rules(body: list[str], tool: str) -> list[tuple[str, float]] | None:
    if tool == "oxlint":
        header, divider, row_re = _OX_HEADER, _OX_DIVIDER, _OX_ROW
        if body.count("Rule timings:") != 1:
            return None
    else:
        header, divider, row_re = _HEADER, _DIVIDER, _ROW
    headers = [i for i, line in enumerate(body) if header.fullmatch(line)]
    if len(headers) != 1:
        return None
    i = headers[0] + 1
    if i == len(body) or not divider.fullmatch(body[i]):
        return None
    rows = []
    names = set()
    for line in body[i + 1:]:
        row = row_re.fullmatch(line)
        if row is None:
            break
        name, milliseconds, relative, *source = row.groups()
        if source and source != ["native"]:
            return None
        seconds = float(milliseconds) / 1000
        if name in names or not math.isfinite(seconds) or not 0 <= float(relative) <= 100:
            return None
        names.add(name)
        rows.append((name, seconds))
    return rows or None


def detect(context: CollectedRuns) -> Iterable[dict[str, Any]]:
    from blocking_path import _clean_log, _log_step_sections, _test_result_replay_share
    from collect_runs import _new_finding
    from .opt115_dominant_test_file import _timeline_names
    from .opt118_dom_environment import _read

    if context.log_dir is None:
        return
    for entry in context.pole_logs:
        log_file, steps_file = entry.get("file"), entry.get("steps_file")
        if not isinstance(log_file, str) or not isinstance(steps_file, str):
            continue
        raw = _read(context.log_dir, context.log_dir / log_file, limit=None)
        timeline = _read(context.log_dir, context.log_dir / steps_file)
        if not raw or not timeline or (_test_result_replay_share(raw) or {}).get("replayed"):
            continue
        source = json.loads(timeline)
        if source.get("job_id") != entry.get("job_id"):
            continue
        lines = _clean_log(raw)
        groups = _log_step_sections(lines)
        for command, first, last in groups:
            if (not (linter := _LINTER.match(command)) or _INELIGIBLE.search(command)
                    or sum(group[0] == command for group in groups) != 1):
                continue
            names = _timeline_names(context.workflows.get(entry.get("workflow_file")),
                                    str(entry.get("job") or ""), command)
            captured = [row["dur_s"] for row in source["steps"]
                        if row.get("name") in names and row.get("dur_s")]
            if len(captured) != 1:
                continue
            elapsed = captured[0]
            body = lines[first + 1:last]
            tool = linter[1]
            header = _HEADER if tool == "eslint" else _OX_HEADER
            if not any(header.fullmatch(line) for line in body):
                entry["detector_lint_rule_profile_missing"] = tool
                continue
            try:
                args = shlex.split(command)
            except ValueError:
                continue
            threads = [args[index + 1] if argument == "--threads" and index + 1 < len(args)
                       else argument.split("=", 1)[1] if "=" in argument else ""
                       for index, argument in enumerate(args)
                       if argument == "--threads" or argument.startswith("--threads=")]
            if tool == "oxlint" and threads != ["1"]:
                # Oxlint accumulates rule durations across worker threads.
                continue
            if tool == "eslint" and any(arg.startswith("--concurrency") for arg in args):
                continue
            profile = _timed_rules(body, tool)
            if not profile:
                continue
            rule, seconds = max(profile, key=lambda row: row[1])
            if sum(value for _, value in profile) > elapsed or seconds < elapsed * MIN_STEP_SHARE:
                continue
            label = redact_secrets(rule)
            display = "ESLint" if tool == "eslint" else "Oxlint"
            evidence = (
                f"{display} reported {seconds:g}s for `{label}`, "
                f"{seconds / elapsed:.0%} of the captured {display} step ({elapsed:g}s). "
                "Profile the rule on representative files before narrowing its file scope "
                "or rewriting it, and verify the same lint policy."
            )
            row = _new_finding("OPT123", "MEDIUM", _TITLE, entry["workflow_file"], entry["job"],
                               evidence, _FIX, _ANCHOR, 0, realization="none")
            reason = "the timing table measures the existing rule, not the effect of changing it"
            row.update(sizing_basis="measured", runner_min_unsized_reason=reason,
                       wall_clock_unsized_reason=reason, lint_rule_timing={
                           "tool": tool, "rule": label, "rule_s": seconds, "step_s": elapsed,
                       })
            entry["detector_lint_rule_observation"] = True
            yield row
            break


PATTERN = Pattern(id="OPT123", kind="log", detect=detect, sizing={"model": "measured"})
