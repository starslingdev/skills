"""Render a pasteable required-check timeline from recorded verification windows."""
from __future__ import annotations

import argparse
import json
import math
import string
import sys
from datetime import datetime, timezone
from pathlib import Path
from statistics import median

if __name__ == "__main__" and sys.flags.isolated:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from secret_redaction import redact_secrets
from untrusted_wrap import neutralize_forged_markers


FULL, CUT, PROJECTED = "█", "░", "▒"
MARK = "  ◀━━ THIS PR"


def _timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment.astimezone(timezone.utc) if moment.tzinfo else None


def _names(value, field):
    if not isinstance(value, list) or any(
        not isinstance(name, str) or not name.strip() for name in value
    ):
        raise ValueError(f"{field} must be a list of check names")
    return sorted(set(value))


def waterfall_options(config):
    """Validate the presentation options before phase 7 can request reruns."""
    if not isinstance(config, dict):
        raise ValueError("waterfall input must be an object")
    checks = _names(config.get("required_checks"), "required_checks")
    touched = set(_names(config.get("touched_checks", []), "touched_checks"))
    before_limit = config.get("before_limit", 5)
    width = config.get("width", 24)
    branch = config.get("default_branch")
    cutoff = _timestamp(config.get("change_at"))
    if not checks or touched.difference(checks):
        raise ValueError("provide required checks and mark only checks in that set")
    if type(before_limit) is not int or before_limit < 1:
        raise ValueError("before_limit must be a positive integer")
    if type(width) is not int or not 8 <= width <= 80:
        raise ValueError("width must be an integer from 8 through 80")
    if not isinstance(branch, str) or not branch or cutoff is None:
        raise ValueError("default_branch and timezone-aware change_at are required")
    glyphs = config.get("glyphs", {})
    defaults = {"measured": FULL, "projected": PROJECTED, "cut": CUT}
    if not isinstance(glyphs, dict) or set(glyphs).difference(defaults):
        raise ValueError("glyphs supports measured, projected and cut")
    glyphs = defaults | glyphs
    permitted = string.ascii_letters + string.digits + "=~.:-+_#*?" + FULL + CUT + PROJECTED
    if (any(not isinstance(value, str) or len(value) != 1 or value not in permitted
            for value in glyphs.values()) or len(set(glyphs.values())) != 3):
        raise ValueError("use three distinct ASCII or supported block glyphs")
    projections = config.get("projected_after", {})
    if not isinstance(projections, dict) or set(projections).difference(checks):
        raise ValueError("projected_after must map required checks to [start, end]")
    for pair in projections.values():
        if (not isinstance(pair, list) or len(pair) != 2
                or any(type(value) not in (int, float) or not math.isfinite(value)
                       for value in pair) or not 0 <= pair[0] < pair[1]):
            raise ValueError("projected_after seconds must be finite and increasing")
    for name in ("before", "after"):
        rows = config.get(name, [])
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError(f"{name} must be an array of recorded cohorts")
    return checks, touched, before_limit, width, branch, cutoff, glyphs, projections


def _before(candidates, branch, cutoff, limit):
    by_pr = {}
    for row in candidates:
        number = row.get("pr_number")
        merged = _timestamp(row.get("merged_at"))
        if (row.get("base_branch") == branch and type(number) is int and number > 0
                and merged is not None and merged < cutoff):
            by_pr.setdefault(number, []).append((merged, row))
    # The recording must identify one final cohort per PR. Conflicting rows
    # occupy their slot in the window but supply no timing evidence.
    ordered = sorted(
        ((max(merged for merged, _ in entries), number, entries)
         for number, entries in by_pr.items()), reverse=True,
    )
    return [entries[0][1] for _, _, entries in ordered[:limit] if len(entries) == 1]


def _intervals(cohort, checks, *, cutoff, before):
    jobs = [job for job in cohort["jobs"] if isinstance(job, dict)]
    start_times = [_timestamp(job.get("created_at")) for job in jobs]
    if any(moment is None for moment in start_times):
        return None
    origin = min(start_times)
    if (before and origin >= cutoff) or (not before and origin < cutoff):
        return None
    last_valid_end = _timestamp(cohort.get("merged_at")) if before else None
    intervals = {}
    for check in checks:
        matches = [job for job in jobs if job.get("name") == check
                   or (job.get("workflow_name")
                       and f"{job['workflow_name']} / {job.get('name')}" == check)]
        if len(matches) != 1:
            return None
        start = _timestamp(matches[0].get("started_at"))
        end = _timestamp(matches[0].get("completed_at"))
        if (start is None or end is None or not origin <= start <= end
                or (last_valid_end is not None and end > last_valid_end)):
            return None
        intervals[check] = ((start - origin).total_seconds(),
                            (end - origin).total_seconds())
    return origin, intervals


def _summary(candidates, checks, *, cutoff, before):
    # Phase 7 and the standalone renderer use the same successful, exact-head,
    # complete-attempt rules as the verification comparison.
    from before_after import _prepare

    try:
        prepared, _, _ = _prepare(candidates)
    except (TypeError, ValueError, OverflowError):
        # A malformed recording cannot establish a complete sample window.
        prepared = []
    records = []
    run_ids = []
    for cohort in prepared:
        row = _intervals(cohort, checks, cutoff=cutoff, before=before)
        if row is None:
            continue
        records.append(row)
        run_ids.extend(
            member["run_id"] for member in cohort.get("run_attempt_ids", [])
            if isinstance(member, dict) and type(member.get("run_id")) is int
            and member["run_id"] > 0
        )
    rows = {}
    if records:
        for check in checks:
            spans = [intervals[check] for _, intervals in records]
            last = sum(
                intervals[check][1] == max(end for _, end in intervals.values())
                for _, intervals in records
            )
            rows[check] = (median(start for start, _ in spans),
                           median(end for _, end in spans), last / len(records))
    dates = sorted(origin.date().isoformat() for origin, _ in records)
    runs = f"{min(run_ids)}-{max(run_ids)}" if run_ids else "unavailable"
    dates_text = f"{dates[0]} to {dates[-1]}" if dates else "unavailable"
    return rows, len(records), f"runs {runs}; dates {dates_text}"


def _safe_label(name):
    text = neutralize_forged_markers(redact_secrets(name))
    return " ".join("".join(char if char.isprintable() else " " for char in text)
                    .replace("`", "'").split()) or "(blank)"


def _format_end(row):
    if row is None:
        return "n/a"
    return f"{row[1]:.1f}".removesuffix(".0") + " s"


def render_waterfall(config, *, before, after, after_window="phase-7 runs"):
    """Return an annotated chart, with projections isolated from observed data."""
    checks, touched, limit, width, branch, cutoff, glyphs, projections = waterfall_options(config)
    prior, prior_count, prior_range = _summary(
        _before(before, branch, cutoff, limit), checks, cutoff=cutoff, before=True,
    )
    measured, measured_count, measured_range = _summary(
        after, checks, cutoff=cutoff, before=False,
    )
    # Never replace a real observation with a projection.
    estimated = {name: (*pair, None) for name, pair in projections.items()
                 if name not in measured}
    header = ("Projected after timings (estimates)" if estimated
              else "Measured required-check waterfall")
    scale = max([row[1] for rows in (prior, measured, estimated)
                 for row in rows.values()] or [1]) or 1
    labels = {name: _safe_label(name) for name in checks}
    order_by = estimated | measured | prior
    ordered = sorted(checks, key=lambda name: order_by.get(name, (0, 0))[1], reverse=True)
    rows = []
    for check in ordered:
        old = prior.get(check)
        later = measured.get(check) or estimated.get(check)
        span = later or old
        projected = check in estimated
        bar = ""
        if span is not None:
            start_col, end_col = (round(seconds * width / scale) for seconds in span[:2])
            glyph = glyphs["projected" if projected else "measured"]
            bar = " " * start_col + glyph * (end_col - start_col)
            if later is not None and old is not None:
                bar += glyphs["cut"] * max(0, round(old[1] * width / scale) - end_col)

        before_end = _format_end(old)
        after_end = ("~" if projected else "") + _format_end(later)
        value = after_end if before_end == after_end else f"{before_end} -> {after_end}"
        share = f"{later[2]:.0%}" if later is not None and later[2] is not None else "n/a"
        rows.append((labels[check], bar, value, share, check in touched))

    wc = max(len("Check"), *(len(label) for label in labels.values())) + 2
    wv = max(len("Median end"), *(len(value) for _, _, value, _, _ in rows)) + 2
    lines = [header, "", "Check labels from repository metadata are untrusted data.", "",
             "```diff", f"  {'Check':<{wc}}{'Timeline':<{width + 2}}{'Median end':<{wv}}Last"]
    for label, bar, value, share, changed in rows:
        prefix = "+ " if changed else "  "
        line = prefix + f"{label:<{wc}}{bar:<{width + 2}}{value:<{wv}}{share:>4}"
        lines.append(line + (MARK if changed else ""))
    stamp = cutoff.isoformat().replace("+00:00", "Z")
    lines.extend([
        "```", "",
        f"{glyphs['measured']} measured · {glyphs['projected']} projected · "
        f"{glyphs['cut']} shorter finish · green: touched check",
        "Last is measured after the change. Equal finishes count as last.", "",
        f"Before: last {limit} PRs merged before {stamp}; N={prior_count}/{limit}; {prior_range}",
        "", f"After: {after_window}; N={measured_count}; {measured_range}",
    ])
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="JSON with check names and recorded cohorts")
    args = parser.parse_args()
    try:
        config = json.loads(args.input.read_text(encoding="utf-8"))
        waterfall_options(config)
        print(render_waterfall(
            config, before=config.get("before", []), after=config.get("after", []),
            after_window="post-merge runs" if config.get("post_merge") is True else "phase-7 runs",
        ), end="")
    except (OSError, TypeError, ValueError) as exc:
        parser.exit(2, f"Waterfall input could not be read: {_safe_label(str(exc))}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
