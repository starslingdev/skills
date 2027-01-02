#!/usr/bin/env python3
"""Blank-slate, data-first answer to ONE question: why is the merge slow?

For each of the repo's heaviest workflows (which run in parallel on a PR) it
renders an ASCII drill-down waterfall - each level zooms into the slowest bar of
the level above, the connector hanging off that bar - then a PROMPT the user
hands to their own coding agent. ci-speedup does NOT prescribe the fix: it stops
at the measured root cause and points the agent at the tool's official docs.

    long pole  ->  its slowest step  ->  (with --log) the step's internals
    ->  the root cause  ->  a prompt (root cause + doc links) for your agent.

Level 1 (the concurrent checks/jobs) comes from the findings JSON (P50). Level 2
(one job's steps) is drawn as a SEQUENTIAL TIMELINE from one representative run's
real per-step start/end (`--steps`) - steps run one after another, unlike the
level-1 jobs which run at the same time. The deeper levels parse that same run's
raw log (`--log`), so level-2 and the drill stay on one coherent run. Without a
`--steps` timeline the step level falls back to P50 bars sorted by duration.

    python3 blocking_path.py --in FINDINGS.json \
        --log e2e=PRISMA_JOB.log --steps e2e=PRISMA_JOB.steps.json \
        --log ci=CI_TEST_JOB.log --steps ci=CI_TEST_JOB.steps.json [--out REPORT.md]
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import re
import math
import shlex
import subprocess
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Literal, NamedTuple

_DIR = Path(__file__).resolve().parent
if str(_DIR) not in sys.path:
    sys.path.insert(0, str(_DIR))

import pr_lifecycle
import runner_trial
from detectors import PATTERNS as _REGISTERED_PATTERNS, registered_mapping
from installed_skill import release_suffix
from pattern_companies import add_team_lines as _add_team_lines  # same-skill module; teams behind each pattern
from secret_redaction import redact_secrets as _redact_secrets
from sling_source import timing_source_cell as _timing_source_cell

import claims  # same-skill module; typed claims layer (increment 1: headline family)
from gate_frequency_contract import (
    GATE_BOOKKEEPING_CUTOFF_S as _GATE_BOOKKEEPING_CUTOFF_S,
    GATE_INTERVAL_Z as _GATE_INTERVAL_Z,
    GATE_MIN_COUNT_FOR_RANKING as _GATE_MIN_COUNT_FOR_RANKING,
    POLE_HOLDS_UP_MIN_COUNT as _POLE_HOLDS_UP_MIN_COUNT,
)
import untrusted_wrap as uw  # same-skill module; BEGIN/END untrusted-log marking (#29)
from pr_sample_contract import (
    pr_sample_is_mostly_partial,
    pr_sample_stop_reason_label,
)
from shell_prefix import SHELL_PREFIX_SRC  # same-skill module; one source for three detectors
from workflow_steps import (  # same-skill module; step walker
    parallel_steps_disclosure, parallel_steps_used, parallel_steps_used_for)

_INFRA_FAILURE_SIGNATURES = {
    "lost-runner": r"the runner has received a shutdown signal|lost communication with the server|the hosted runner[^\n]*\blost\b|\binterrupted\b[^\n]*\b(?:spot|preemptible) (?:instance|vm)\b",
    "oom": r"^##\[error\]Process completed with exit code 137\b",
    "browser-crash": r"\bbrowser has crashed\b|\bTarget crashed\b|\bBrowser closed unexpectedly\b|\bbrowser has disconnected\b|^Error: browserType\.launch:[^\n]*(?:crashed|closed|disconnected)",
    "network": r"\b(?:ECONNRESET|ETIMEDOUT|EAI_AGAIN)\b|\b(?:HTTP|status(?: code)?)\b[^\n]{0,40}\b(?:502|503)\b|\b(?:502|503)\b\W{0,3}(?:Bad Gateway|Service Unavailable)",
}

_INFRA_INSTALL_STEP = r"\b(?:install(?:ing|ation)?|fetch(?:ing)?|download(?:ing)?|checkout)\b|\bnpm\s+ci\b|^set up job$"
_INFRA_TEST_STEP = r"\b(?:tests?|specs?|e2e|pytest|jest|vitest|playwright|cypress)\b"


def _classify_infra_failure(log: str, step_name: str) -> str | None:
    install = bool(re.search(_INFRA_INSTALL_STEP, step_name.strip(), re.I)
                   and not re.search(_INFRA_TEST_STEP, step_name, re.I))
    for line in log.splitlines():
        if re.search(r"\bassert|\bexpected\b|\breceived\b", line, re.I) and not re.search(
                r"runner has received a shutdown signal", line, re.I):
            continue
        for kind, signature in _INFRA_FAILURE_SIGNATURES.items():
            if kind == "network" and not install:
                continue
            if re.search(signature, line.strip(), re.I):
                return kind
    return None


_LBLW = 33
_BARW = 22
_DURW = 7
_PCTW = 4
_CORELEN = 3 + _LBLW + 2 + _BARW + 2 + _DURW + 2 + _PCTW
_MARKCOL = _CORELEN + 2
_TOP_WORKFLOWS = 5  # render the long pole of this many distinct workflows (matches the
_ALSO_NOTICED_CAP = 12  # max residual hygiene patterns shown in the "Also noticed" appendix
_TIER2_CAP = 12  # max promoted runner-minute findings shown before the residual appendix
_RUNNER_MINUTE_SPINE_CAP = 12  # max cost-spine rows rendered before a hidden-row disclosure
_GATE_COVERAGE_ROWS_CAP = 12  # max per-check gate coverage rows before a hidden-row disclosure
_UNEXPLAINED_SPEND_TOP_N = 5
_HIERARCHY_GLOSSARY = (
    "A **workflow** is one YAML file under `.github/workflows/`; a run of it executes "
    "its **jobs** in parallel (each on its own runner); each job runs its **steps** in "
    "sequence.")
_RARE_PRESENCE_MIN_PR = 6
_RARE_PRESENCE_FRAC = 0.5
_POLE_RECUR_FLOOR = 2

def _gate_interval(count: int, total: int) -> tuple[float, float]:
    if total <= 0:
        return 0.0, 100.0
    p = count / total
    z2 = _GATE_INTERVAL_Z ** 2
    den = 1.0 + z2 / total
    centre = (p + z2 / (2.0 * total)) / den
    margin = (_GATE_INTERVAL_Z / den) * math.sqrt(
        p * (1.0 - p) / total + z2 / (4.0 * total * total))
    return max(0.0, 100.0 * (centre - margin)), min(100.0, 100.0 * (centre + margin))


def _gate_order_supported(counts: list[int], total: int, cp: dict[str, Any]) -> bool:
    if int(cp.get("sample_distinct_days") or 0) <= 1:
        return False
    positive = [count for count in counts if count > 0]
    if positive and min(positive) < int(cp.get(
            "gate_min_count_for_ranking") or _GATE_MIN_COUNT_FOR_RANKING):
        return False
    intervals = sorted((_gate_interval(count, total) for count in positive), reverse=True)
    return all(intervals[i][0] > intervals[i + 1][1]
               for i in range(len(intervals) - 1))
_MAG_WIDE_REL = 0.25
_CHAIN_MAKESPAN_DIVERGENCE_PCT = 25.0

_DASH_GLYPHS = ("—", "–", "‒", "―", "−")  # em, en, figure, horizontal bar, minus

_SEVERITY_ORDER = {"HIGH": 0, "MEDIUM": 1, "LOW": 2, "MANUAL": 3}
_STRUCTURAL_PATTERNS = frozenset(
    {"OPT70", "OPT71", "OPT72", "OPT73", "OPT74", "OPT75"})
_GENERIC_STRUCTURAL_PATTERNS = frozenset({"OPT71", "OPT75"})


def _specific_structural(structural: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [f for f in structural
            if str(f.get("pattern", "")) not in _GENERIC_STRUCTURAL_PATTERNS]
_WAIT_PATTERNS = frozenset({"OPT43", "OPT97"})


def _is_tier2_finding(f: dict[str, Any]) -> bool:
    return (not f.get("advisory")
            and f.get("sizing_basis") == "measured"
            and isinstance(f.get("tier2_neutrality"), dict)
            and bool(f.get("tier2_neutrality"))
            and (_num(f.get("runner_min_saving")) or 0.0) > 0
            and _opt64_held(f) is None)


def _is_tier2_superseded(f: dict[str, Any]) -> bool:
    return bool(str(f.get("tier2_superseded_by") or "").strip())


def _is_wait_finding(f: dict[str, Any]) -> bool:
    return (str(f.get("pattern", "")) in _WAIT_PATTERNS and not f.get("advisory")
            and not f.get("_bmf_held_back")
            and (_num(f.get("wall_clock_p50_s")) or 0) > 0)


def _is_pole_structural(f: dict[str, Any]) -> bool:
    is_struct = (bool(f.get("structural"))
                 or str(f.get("pattern", "")) in _STRUCTURAL_PATTERNS)
    if not is_struct:
        return False
    if str(f.get("pattern", "")) == "OPT73":
        return not ((_num(f.get("runner_min_saving")) or 0.0) > 0
                    or (_num(f.get("wall_clock_p50_s")) or 0.0) > 0)
    return True


_CATALOG_REPO = "starslingdev/skills"
_CATALOG_PATH = "skills/ci-speedup/references/optimization-patterns.md"
_DEFAULT_CATALOG_BRANCH = "main"
_TEST_SELECTION_SAFETY = (
    "Before relying on a scoped test selector, qualify it against the full suite. "
    "Read the installed references/test-selection-safety.md or see "
    f"https://github.com/{_CATALOG_REPO}/blob/{_DEFAULT_CATALOG_BRANCH}/"
    "skills/ci-speedup/references/test-selection-safety.md"
)


def _num(v: Any) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _as_dict(v: Any) -> dict:
    return v if isinstance(v, dict) else {}


def _as_list(v: Any) -> list:
    return v if isinstance(v, list) else []


def _clock(seconds: float | None) -> str:
    s = int(round(seconds or 0))
    if s < 60:
        return f"{s}s"
    return f"{s // 60}m {s % 60:02d}s"


def _count_noun(n: Any, noun: str) -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def _mmss(seconds: float | None) -> str:
    s = int(round(seconds or 0))
    return f"{s // 60}:{s % 60:02d}"


def _pct_disp(x: float) -> str:
    return f"{x:.0f}%" if abs(x - round(x)) < 0.05 else f"{x:.1f}%"


def _clean_label(s: str) -> str:
    return _fence_safe(re.sub(r"^@[^ /]+/", "", s)).replace("`", "'")


_FENCE_RUN_RE = re.compile(r"`{3,}")
_FENCE_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def _defuse_backtick_runs(s: str) -> str:
    return _FENCE_RUN_RE.sub(lambda m: "'" * len(m.group(0)), s)


def _fence_safe(s: object) -> str:
    s = _FENCE_CTRL_RE.sub("", str(s))
    s = re.sub(r"[\r\n]+", " ", s)
    return _redact_secrets(_defuse_backtick_runs(s))


def _also_card_holds(also_lines: list[str], pattern: str, where: str) -> bool:
    text = "\n".join(also_lines)
    return any(f"<strong>{pattern} - " in block and where in block
               for block in text.split("<details>"))


def _predecessor_lever_name(lever: dict[str, Any], stage: dict[str, Any],
                            finding: dict[str, Any]) -> str:
    title = _clean_label(_flatten_cell(str(finding.get("title") or lever["pattern"])))
    where = f"on `{_clean_label(str(stage['job']))}`"
    if lever.get("edge_to"):
        where = (f"on the `{_clean_label(str(stage['job']))}` → "
                 f"`{_clean_label(str(lever['edge_to']))}` edge")
    return f"{title} {where}"


def _evidence_fence(ev: list[str]) -> list[str]:
    safe = [_fence_safe(e) for e in ev]
    return ["```text", *uw.wrap_untrusted_block(safe), "```"]


def _safe_span(s: object) -> str:
    return "`" + _fence_safe(s).replace("`", "'") + "`"


def _fence_body(lines: list[str]) -> str:
    return "\n".join(_fence_safe(l) for l in lines)


def _lbl(s: str) -> str:
    s = _clean_label(s)
    return s if len(s) <= _LBLW else s[: _LBLW - 1] + "…"


def _matrix_base_raw(name: str) -> str | None:
    m = re.match(r"^(.*\S)\s*\((?:[^()]|\([^()]*\))*\)\s*$", name)
    return m.group(1).strip() if m and m.group(1).strip() else None


def _matrix_base(name: str) -> str | None:
    base = _matrix_base_raw(_clean_label(name))
    return base.lower() if base is not None else None


def _same_matrix(a: str, b: str,
                 wf_a: str | None = None, wf_b: str | None = None) -> bool:
    if wf_a and wf_b and _wf_base(wf_a) != _wf_base(wf_b):
        return False
    ta = [t for t in re.split(r"[^a-z0-9]+", _clean_label(a).lower()) if t]
    tb = [t for t in re.split(r"[^a-z0-9]+", _clean_label(b).lower()) if t]
    if not ta or not tb or ta == tb:
        return ta == tb and bool(ta)
    ba, bb = _matrix_base(a), _matrix_base(b)
    if ba is not None and bb is not None:
        return ba == bb
    if abs(len(ta) - len(tb)) > 1:
        return False
    if len(ta) == len(tb) >= 3 and sum(1 for x, y in zip(ta, tb) if x != y) == 1:
        return True
    pre = suf = 0
    for x, y in zip(ta, tb):
        if x == y:
            pre += 1
        else:
            break
    for x, y in zip(reversed(ta), reversed(tb)):
        if x == y:
            suf += 1
        else:
            break
    return pre >= 2 or suf >= 2


_FLOOR_NEAR_UNIVERSAL_FRAC = 0.8

_FLOOR_COOCCUR_MAJORITY_FRAC = 0.5


def _check_name(c: dict[str, Any]) -> str:
    return str(c.get("name") or c.get("check") or "")


def _check_p50(c: dict[str, Any]) -> float:
    return _num(c.get("p50_s")) or 0.0


def _eff_floor_s(c: dict[str, Any]) -> float:
    bi = c.get("bimodal")
    hi = _num(bi.get("high_p50_s")) if isinstance(bi, dict) else None
    return max(_check_p50(c), hi or 0.0)


def _floor_key(s: Any) -> str:
    return _clean_label(str(s or "")).strip().lower()


def _pole_cooccurrence(cp: dict[str, Any], pole_name: str) -> tuple[dict[str, int], int]:
    target = _floor_key(pole_name)
    cooccur: dict[str, int] = {}
    n_gating = 0
    for entry in cp.get("populations") or []:
        try:
            _share, cks = entry
            pos = [(str(nm), float(p)) for nm, p in cks if float(p) > 0]
        except (TypeError, ValueError):
            continue
        if not pos:
            continue
        winner = max(pos, key=lambda kv: kv[1])[0]
        if _floor_key(winner) != target:
            continue
        n_gating += 1
        for k in {_floor_key(nm) for nm, _p in pos}:
            cooccur[k] = cooccur.get(k, 0) + 1
    return cooccur, n_gating


def _pole_per_pr_floor(cp: dict[str, Any], pole_name: str,
                       own_names: set[str] | None = None) -> dict[str, Any] | None:
    targets = {_floor_key(name) for name in (own_names or {pole_name})}
    rows: list[dict[str, Any]] = []
    unknown_n = 0
    incomplete_n = 0
    total_n = 0
    populations = cp.get("populations") or []
    completeness = cp.get("population_check_runs_complete") or []
    completion_aligned = (
        isinstance(completeness, list) and len(completeness) == len(populations))
    for pop_idx, entry in enumerate(populations):
        try:
            _share, checks = entry
            positive = [(str(name), float(duration)) for name, duration in checks
                        if float(duration) > 0]
        except (TypeError, ValueError):
            continue
        own = [duration for name, duration in positive if _floor_key(name) in targets]
        if not own:
            if positive:
                sibling, floor_s = max(positive, key=lambda item: item[1])
                total_n += 1
                rows.append({
                    "saving_s": 0.0,
                    "sibling": sibling,
                    "floor_s": floor_s,
                    "before_s": 0.0,
                    "target_ran": False,
                })
            continue
        total_n += 1
        siblings = [(name, duration) for name, duration in positive
                    if _floor_key(name) not in targets]
        if not siblings:
            if completion_aligned and completeness[pop_idx] is True:
                before_s = max(own)
                rows.append({
                    "saving_s": before_s,
                    "sibling": "",
                    "floor_s": 0.0,
                    "before_s": before_s,
                    "target_ran": True,
                    "single_check": True,
                })
            else:
                unknown_n += 1
                if completion_aligned:
                    incomplete_n += 1
            continue
        sibling, floor_s = max(siblings, key=lambda item: item[1])
        before_s = max(own)
        rows.append({
            "saving_s": max(before_s - floor_s, 0.0),
            "sibling": sibling,
            "floor_s": floor_s,
            "before_s": before_s,
            "target_ran": True,
        })
    if total_n <= 0:
        return None
    return {
        "total_n": total_n,
        "unknown_n": unknown_n,
        "incomplete_n": incomplete_n,
        "completion_known": completion_aligned,
        "rows": rows,
        "max_saving_s": max((float(row["saving_s"]) for row in rows), default=0.0),
    }


def _floor_qualifies(c: dict[str, Any], cooccur: dict[str, int] | None, gating_n: int,
                     denom: int) -> bool:
    if cooccur and gating_n:
        return cooccur.get(_floor_key(_check_name(c)), 0) > gating_n * _FLOOR_COOCCUR_MAJORITY_FRAC
    if not denom or c.get("present_on") is None:
        return True
    return int(c.get("present_on") or 0) >= denom * _FLOOR_NEAR_UNIVERSAL_FRAC


def _binding_floor(candidates: list[dict[str, Any]], cooccur: dict[str, int] | None = None,
                   gating_n: int = 0) -> dict[str, Any] | None:
    if not candidates:
        return None
    denom = max((int(c.get("present_on") or 0) for c in candidates), default=0)
    universal = [c for c in candidates if _floor_qualifies(c, cooccur, gating_n, denom)]
    return max(universal or candidates, key=_eff_floor_s)


def _binding_floor_s(candidates: list[dict[str, Any]], cooccur: dict[str, int] | None = None,
                     gating_n: int = 0) -> float:
    b = _binding_floor(candidates, cooccur, gating_n)
    return _eff_floor_s(b) if b else 0.0


def _floor_candidate(candidates: list[dict[str, Any]], cooccur: dict[str, int] | None = None,
                     gating_n: int = 0) -> dict[str, Any] | None:
    if not candidates:
        return None
    denom = max((int(c.get("present_on") or 0) for c in candidates), default=0)

    def _valid(c: dict[str, Any]) -> bool:
        if not str(c.get("workflow_file") or ""):   # managed/external: not a pole, not a floor
            return False
        return _floor_qualifies(c, cooccur, gating_n, denom)

    valid = [c for c in candidates if _valid(c)]
    if valid:
        return max(valid, key=_eff_floor_s)
    has_meta = any(c.get("workflow_file") or c.get("present_on") is not None for c in candidates)
    if has_meta:
        return None
    return max(candidates, key=_eff_floor_s)


def _floor_note(pole: dict[str, Any],
                candidates: list[dict[str, Any]]) -> list[str]:
    if (pole.get("job_timing_unavailable")
            or pole.get("required_reachable") is False):
        return []
    pole_name = _clean_label(str(pole.get("check", "")))
    pole_p = _num(pole.get("p50_s")) or 0.0
    _tw = _num(pole.get("_typical_wait_s")) or 0.0
    cooccur, gating_n = pole.get("_cooccur"), int(pole.get("_gating_n") or 0)
    others = [c for c in candidates if _clean_label(_check_name(c)) != pole_name]
    floor_next = _floor_candidate(others, cooccur, gating_n)
    binding = _binding_floor(others, cooccur, gating_n)
    binding_s = _eff_floor_s(binding) if binding else 0.0

    def _per_pr_split_note(max_saving: float,
                           evidence: dict[str, Any] | None = None) -> str:
        exact = evidence if isinstance(evidence, dict) else pole.get("_per_pr_floor")
        if isinstance(exact, dict):
            rows = [row for row in (exact.get("rows") or []) if isinstance(row, dict)]
            total = int(exact.get("total_n") or 0)
            unknown_n = int(exact.get("unknown_n") or 0)
            incomplete_n = int(exact.get("incomplete_n") or 0)
            if total <= 0 or max_saving < 0:
                return ""
            zero = [row for row in rows if (_num(row.get("saving_s")) or 0.0) <= 0]
            single = [row for row in rows
                      if (_num(row.get("saving_s")) or 0.0) > 0
                      and row.get("single_check") is True]
            positive = [row for row in rows
                        if (_num(row.get("saving_s")) or 0.0) > 0
                        and row.get("single_check") is not True]
            clauses: list[str] = []
            if zero:
                blockers = {_clean_label(str(row.get("sibling") or "")) for row in zero}
                blockers.discard("")
                where = (f" where `{next(iter(blockers))}` runs"
                         if (len(blockers) == 1
                             and all(row.get("target_ran") is not False for row in zero))
                         else " where another check runs longer")
                clauses.append(f"0 on {len(zero)} of {total} PRs{where}")
            if positive:
                by_cap: dict[float, int] = {}
                for row in positive:
                    cap = round(_num(row.get("saving_s")) or 0.0, 1)
                    by_cap[cap] = by_cap.get(cap, 0) + 1
                for cap, count in sorted(by_cap.items()):
                    other = "the other " if zero and len(zero) + count == total else ""
                    clauses.append(f"up to {_clock(cap)} on {other}{count} of {total} PRs")
            if single:
                by_cap: dict[float, int] = {}
                for row in single:
                    cap = round(_num(row.get("saving_s")) or 0.0, 1)
                    by_cap[cap] = by_cap.get(cap, 0) + 1
                for cap, count in sorted(by_cap.items()):
                    other = "the other " if zero and len(zero) + count == total else ""
                    clauses.append(
                        f"up to {_clock(cap)} on {other}{count} of {total} PRs "
                        "where it was the only check")
            if incomplete_n:
                clauses.append(
                    f"unknown on {incomplete_n} of {total} PRs with an incomplete check-runs read")
            legacy_unknown_n = unknown_n - incomplete_n
            if legacy_unknown_n:
                clauses.append(
                    f"unknown on {legacy_unknown_n} of {total} PRs with a missing sibling observation")
            return " Per-PR split: " + "; ".join(clauses) + "." if clauses else ""
        if not isinstance(cooccur, dict) or gating_n <= 0 or max_saving < 0:
            return ""
        total = max((int(c.get("present_on") or 0) for c in candidates), default=0)
        if total <= 0 or gating_n > total:
            return ""
        clauses: list[str] = []
        zero_n = total - gating_n
        if zero_n:
            blockers = [
                c for c in others
                if (_eff_floor_s(c) >= pole_p
                    and max(int(c.get("present_on") or 0)
                            - int(cooccur.get(_floor_key(_check_name(c)), 0)), 0) >= zero_n)
            ]
            blocker = max(blockers, key=_eff_floor_s) if blockers else None
            where = (f" where `{_clean_label(_check_name(blocker))}` runs"
                     if blocker is not None else " where another check runs longer")
            clauses.append(f"0 on {zero_n} of {total} PRs{where}")
        observed_n = (cooccur.get(_floor_key(_check_name(floor_next)), 0)
                      if floor_next is not None else 0)
        observed_n = min(max(int(observed_n), 0), gating_n)
        if observed_n:
            other = "the other " if zero_n + observed_n == total else ""
            clauses.append(f"up to {_clock(max_saving)} on {other}{observed_n} of {total} PRs")
        unknown_n = gating_n - observed_n
        if unknown_n:
            clauses.append(f"unknown on {unknown_n} of {total} PRs with a missing sibling observation")
        return " Per-PR split: " + "; ".join(clauses) + "." if clauses else ""
    pole_wf = str(pole.get("workflow_file") or "")
    legs = [c for c in candidates
            if _same_matrix(pole_name, _check_name(c), pole_wf,
                            str(c.get("workflow_file") or ""))]
    non_legs = [c for c in others
                if not _same_matrix(pole_name, _check_name(c), pole_wf,
                                    str(c.get("workflow_file") or ""))]
    floor_m = _floor_candidate(non_legs, cooccur, gating_n)
    if (len(legs) >= 2 and floor_m is not None
            and not isinstance(pole.get("_chain_member"), dict)
            and binding_s <= pole_p + 0.5):
        addr_leg = max(pole_p - binding_s, 0.0)
        addr_m = max(pole_p - _binding_floor_s(non_legs, cooccur, gating_n), 0.0)
        matrix_exact = pole.get("_per_pr_matrix_floor")
        if isinstance(matrix_exact, dict):
            addr_m = min(addr_m, max(_num(matrix_exact.get("max_saving_s")) or 0.0, 0.0))
        if addr_m <= 0:
            return []
        return [
            f"> **What a change here can buy (wall-clock):** this job's matrix legs run "
            f"in parallel, so speeding **this one leg** saves only ~{_clock(addr_leg)} "
            f"(the next leg, `{_clean_label(_check_name(floor_next))}`, is "
            f"{_clock(_eff_floor_s(floor_next))}). Because the legs share one job config, a "
            f"change that speeds *every* leg at once drops the whole matrix toward the next "
            f"check, `{_clean_label(_check_name(floor_m))}` ({_clock(_eff_floor_s(floor_m))}), "
            f"for up to **~{_clock(addr_m)}** of merge wait."
            + _recoverable_reconciliation(addr_m, _tw)
            + _per_pr_split_note(addr_m, matrix_exact), ""]
    exact_floor = pole.get("_per_pr_floor")
    if (isinstance(exact_floor, dict) and pole_p > 0
            and not isinstance(pole.get("_chain_member"), dict)
            and exact_floor.get("completion_known") is True):
        exact_max = _required_ladder_capped(
            pole, max(_num(exact_floor.get("max_saving_s")) or 0.0, 0.0))
        has_unknown = int(exact_floor.get("unknown_n") or 0) > 0
        if binding_s >= pole_p and (exact_max > 0 or has_unknown):
            lead = (f"up to **~{_clock(exact_max)}** on the sampled PRs where this "
                    "check gates"
                    if exact_max > 0 else
                    "unknown on sampled PRs whose check-runs read was incomplete")
            return [
                "> **What a change here can buy (wall-clock):** " + lead
                + "; the ceiling varies by PR because the concurrent check set varies."
                + _per_pr_split_note(exact_max, exact_floor), ""]
    if pole_p <= 0 or binding_s >= pole_p or floor_next is None:
        return []
    ch = pole.get("_chain_member")
    if isinstance(ch, dict):
        win_s = _num(ch.get("win_s")) or 0.0
        win = max(min(win_s, pole_p), 0.0)
        stage, chain_len = int(ch.get("stage") or 0), int(ch.get("len") or 0)
        label = str(ch.get("label") or "gate")
        _members = {_clean_label(str(m)) for m in (ch.get("members") or [])}
        _conc = [c for c in others if _clean_label(_check_name(c)) not in _members]
        _cfloor = _floor_candidate(_conc, cooccur, gating_n)
        _cfloor_s = _eff_floor_s(_cfloor) if _cfloor else 0.0
        floor_line = ""
        if _cfloor is not None and 0.0 < _cfloor_s < pole_p:
            floor_line = (f" Separately, the slowest concurrent check is "
                          f"`{_clean_label(_check_name(_cfloor))}` (~{_clock(_cfloor_s)} on the PRs "
                          "this chain gates), which runs alongside the chain and independently caps "
                          "the merge wall-clock.")
        if win <= 0:
            return [
                f"> **What a change here can buy (wall-clock):** ~0s for now - this "
                f"check is stage {stage}/{chain_len} of the {label} gate chain "
                "(`needs:` serializes it), but a competing path of comparable length "
                "gates the merge just behind the chain, so time cut here alone buys "
                "~nothing until that path also drops; the saving is runner-minutes, "
                "not wall-clock." + floor_line, ""]
        cap_via = ("the chain's measured headroom before the next-longest competing "
                   "path gates instead" if win_s <= pole_p
                   else "this job's own span (a stage can't give back more time than "
                        "it runs)")
        return [
            f"> **What a change here can buy (wall-clock):** up to **~{_clock(win)}** - "
            f"this check is stage {stage}/{chain_len} of the {label} gate chain and "
            f"`needs:` serializes the members, so time cut here comes 1:1 off the "
            f"chain wait; {cap_via} caps it there, below which further savings are "
            "runner-minutes, not wall-clock."
            + _recoverable_reconciliation(win, _tw) + floor_line, ""]
    addr_leg = _required_ladder_capped(pole, max(pole_p - binding_s, 0.0))
    if addr_leg <= 0:
        return []
    split_note = _per_pr_split_note(addr_leg)
    if _eff_floor_s(binding) > _eff_floor_s(floor_next) + 0.5:
        cap_name = _clean_label(_check_name(binding))
        return [
            f"> **What a change here can buy (wall-clock):** up to **~{_clock(addr_leg)}** — a "
            f"concurrent check with no workflow file to speed up here, `{cap_name}` "
            f"({_clock(binding_s)}), caps it there; below that the gate is that check, not this "
            "job." + _recoverable_reconciliation(addr_leg, _tw) + split_note, ""]
    return [
        f"> **What a change here can buy (wall-clock):** up to **~{_clock(addr_leg)}** — "
        f"it gates until it drops to the next concurrent check, "
        f"`{_clean_label(_check_name(floor_next))}` ({_clock(_eff_floor_s(floor_next))}); below "
        "that the gate moves and further savings are runner-minutes, not wall-clock."
        + _recoverable_reconciliation(addr_leg, _tw) + split_note, ""]


_AGG_GATE_TRIVIAL_S = 30.0


def _agg_job_produces_check(job_name: str, is_matrix: bool, check: str) -> bool:
    if not job_name:
        return False
    if job_name == check:
        return True
    if "${{" in job_name:
        parts = re.split(r"\$\{\{.*?\}\}", job_name)
        if not any(p.strip() for p in parts):
            return False  # degenerate all-placeholder template
        return bool(re.match("^" + ".+?".join(re.escape(p) for p in parts) + "$", check))
    if is_matrix:
        return bool(re.match("^" + re.escape(job_name) + r"(?: \(.*\))?$", check))
    return False


def _pole_job_node(pole: dict[str, Any],
                   job_graph: dict[str, Any] | None) -> dict[str, Any] | None:
    jobs = _as_dict(_as_dict(job_graph).get(str(pole.get("workflow_file") or "")))
    if not jobs:
        return None
    jid = str(pole.get("job") or "")
    check = str(pole.get("check") or "")
    if jid in jobs:
        job_node = _as_dict(jobs[jid])
        if _agg_job_produces_check(str(job_node.get("name") or jid),
                                   bool(job_node.get("matrix")), check):
            return job_node
    cands = [_as_dict(m) for k, m in jobs.items()
             if _agg_job_produces_check(str(_as_dict(m).get("name") or k),
                                        bool(_as_dict(m).get("matrix")), check)]
    return cands[0] if len(cands) == 1 else None


def _advisory_required_status(pole: dict[str, Any],
                              required_checks: Any,
                              required_checks_complete: bool) -> str:
    if not required_checks_complete:
        return "unknown"
    required = {str(check) for check in _as_list(required_checks)}
    return "required" if str(pole.get("check") or "") in required else "not-required"


_SECONDARY_STEP_LIMIT = 3
_SECONDARY_STEP_MIN_SHARE = 0.05


def _secondary_step_observations(pole: dict[str, Any]) -> list[str]:
    job_p50 = _num(pole.get("job_p50_s")) or 0
    if not math.isfinite(job_p50) or job_p50 <= 0 or not pole.get("dominant_step"):
        return []
    ranked = sorted((step for step in _as_list(pole.get("steps"))
                     if isinstance(step, dict) and step.get("step")),
                    key=lambda step: (-(_num(step.get("p50_s")) or 0), str(step["step"])))
    names = {id(step): str(step["step"]) for step in ranked}
    work = [step for step in ranked if not _NON_WORK_STEP_RE.match(names[id(step)])
            and not _CONTROL_STEP_NAME_RE.match(names[id(step)])]
    pool = work or [step for step in ranked if not _CONTROL_STEP_NAME_RE.match(names[id(step)])]
    lever = {id(step) for step in pool if step.get("category") == pole.get("dominant_category")}
    if not lever:
        return []
    rows = []
    for step in ranked[:_SECONDARY_STEP_LIMIT]:
        seconds = _num(step.get("p50_s")) or 0
        if (id(step) in lever or _CONTROL_STEP_NAME_RE.match(names[id(step)])
                or not math.isfinite(seconds)
                or not job_p50 * _SECONDARY_STEP_MIN_SHARE <= seconds <= job_p50):
            continue
        if step.get("category") == "install":
            hypothesis = "the cache state may change dependency install time."
            experiment = ("compare the same lockfile and runner with a verified cache hit "
                          "and a miss, measuring this step on both.")
        else:
            hypothesis = "one operation within this step may account for most of its time."
            experiment = ("time the operations separately on the same commit, inputs and "
                          "runner, then repeat to see which one consistently accounts for the time.")
        rows.append(
            f"- **Unexplained duration** {_safe_span(_flatten_cell(str(step['step'])))} "
            f"takes {seconds:g}s at p50 ({seconds / job_p50:.0%} of the job p50). "
            f"Hypothesis: {hypothesis} Experiment: {experiment}"
        )
    return rows + [""] if rows else []


def _advisory_job_line(pole: dict[str, Any],
                       job_graph: dict[str, Any] | None,
                       required_status: str = "unknown") -> str:
    node = _pole_job_node(pole, job_graph)
    if not node or node.get("continue_on_error") is not True:
        return ""
    base = ("> **Declared advisory: this job sets `continue-on-error: true`.** Its failure "
            "does not fail the workflow run, so the run can pass on a PR where this job "
            "failed. That is run-scoped only: the job still reports its own check-run "
            "conclusion.")
    if required_status == "required":
        status = (" The readable required-check set includes this check, so it can still "
                  "block a merge.")
    elif required_status == "not-required":
        status = (" The readable required-check set excludes this check, so this job cannot "
                  "block the merge as a required status.")
    else:
        status = (" Required-check status is unavailable or partial, so a branch rule may "
                  "still require it and it can still block a merge; confirm it is not a "
                  "required check before changing its trigger.")
    return base + status + " The timings below are measured the same either way."


def _agg_gate_shape(pole: dict[str, Any], job_graph: dict[str, Any] | None,
                    checks: list[dict[str, Any]],
                    timeline: dict[str, Any] | None = None) -> dict[str, Any] | None:
    head_s, _ = _pole_headline(pole)
    if head_s > _AGG_GATE_TRIVIAL_S:
        return None
    wf = str(pole.get("workflow_file") or "")
    jobs = _as_dict(_as_dict(job_graph).get(wf))
    if not jobs:
        return None  # no scanned graph for this workflow — the shape is unknowable
    check = str(pole.get("check") or "")
    jid = str(pole.get("job") or "")
    if jid not in jobs:
        cands = [k for k, meta in jobs.items()
                 if _agg_job_produces_check(str(_as_dict(meta).get("name") or k),
                                            bool(_as_dict(meta).get("matrix")), check)]
        if len(cands) != 1:
            return None  # unresolvable or ambiguous identity — never guess
        jid = cands[0]
    needs_of = {k: [str(n) for n in _as_list(_as_dict(m).get("needs"))]
                for k, m in jobs.items()}
    depended_on = {n for ns in needs_of.values() for n in ns}
    if jid in depended_on:
        return None  # something `needs:` it — a chain stage, not a terminal sink
    closure: set[str] = set()
    frontier = list(needs_of.get(jid) or [])
    while frontier:
        n = frontier.pop()
        if n in closure or n not in jobs:
            continue
        closure.add(n)
        frontier.extend(needs_of.get(n) or [])
    if len(closure) < 2:
        return None
    non_terminal = {k for k in jobs if k in depended_on}
    if not non_terminal <= closure:
        return None
    _step_durs = [_num(_as_dict(s).get("dur_s"))
                  for s in _as_list(_as_dict(timeline).get("steps"))]
    _step_durs += [_num(_as_dict(s).get("p50_s")) for s in _as_list(pole.get("steps"))]
    if any((d or 0.0) > _AGG_GATE_TRIVIAL_S for d in _step_durs):
        return None  # it does substantive work of its own
    slowest: dict[str, Any] | None = None
    unmeasured: list[str] = []
    for j in sorted(closure):
        meta = _as_dict(jobs.get(j))
        nm = str(meta.get("name") or j)
        matched = [_as_dict(c) for c in checks
                   if str(_as_dict(c).get("workflow_file") or "") == wf
                   and _agg_job_produces_check(nm, bool(meta.get("matrix")),
                                               _check_name(_as_dict(c)))]
        if not matched:
            unmeasured.append(nm)
            continue
        top = max(matched, key=lambda c: _pole_headline(c)[0])
        if slowest is None or _pole_headline(top)[0] > _pole_headline(slowest)[0]:
            slowest = top
    if slowest is None:
        return None
    return {"job_id": jid, "upstream": sorted(closure), "slowest": slowest,
            "unmeasured": unmeasured,
            "steps_known": bool(_as_list(_as_dict(timeline).get("steps"))
                                or _as_list(pole.get("steps")))}


_SEV_HIGH_S = 300.0
_SEV_MED_S = 120.0


def _severity_dot(p50_s: Any) -> str:
    s = _num(p50_s) or 0.0
    if s >= _SEV_HIGH_S:
        return "🔴"
    if s >= _SEV_MED_S:
        return "🟠"
    return "🟡"


def _pole_headline(pole: dict[str, Any]) -> tuple[float, str]:
    p50 = _num(pole.get("p50_s")) or 0.0
    bi = pole.get("bimodal")
    if isinstance(bi, dict):
        hi, lo, frac = (_num(bi.get("high_p50_s")), _num(bi.get("low_p50_s")),
                        _num(bi.get("slow_frac")))
        if hi and lo and frac and hi > p50 * 1.15 and p50 <= (lo + hi) / 2:
            caveat = (f"_Bimodal: **~{_clock(hi)}** on ~{round(frac * 100)}% of runs "
                      f"(shown here - the drill is one of those), **~{_clock(lo)}** on "
                      f"the rest. The P50 ({_clock(p50)}) sits on the fast mode, so its "
                      f"P50 ranking under-states this gate._")
            return hi, caveat
    return p50, ""


def _bimodal_slow_mode_story(pole: dict[str, Any]) -> str:
    bi = pole.get("bimodal")
    exact = pole.get("_per_pr_floor")
    if not isinstance(bi, dict) or not isinstance(exact, dict):
        return ""
    low = _num(bi.get("low_p50_s"))
    high = _num(bi.get("high_p50_s"))
    frac = _num(bi.get("slow_frac"))
    slow_min = _num(bi.get("slow_min_s"))
    p50 = _num(pole.get("p50_s")) or 0.0
    if not low or not high or not frac or not slow_min or high <= low:
        return ""
    if high <= p50 * 1.15 or p50 > (low + high) / 2:
        return ""
    rows = [row for row in (exact.get("rows") or []) if isinstance(row, dict)]
    ran_rows = [row for row in rows
                if row.get("target_ran") is not False
                and (_num(row.get("before_s")) or 0.0) > 0.0]
    slow_rows = [row for row in ran_rows
                 if (_num(row.get("before_s")) or 0.0) >= slow_min]
    slow_ceilings = [float(saving) for row in slow_rows
                     if (saving := _num(row.get("saving_s"))) is not None]
    if not slow_ceilings:
        return ""
    slow_pct = round(len(slow_rows) / len(ran_rows) * 100)
    fast_pct = 100 - slow_pct
    slow_win = _median(slow_ceilings)
    if slow_win <= 0:
        return ""
    all_sampled = len(ran_rows) == int(exact.get("total_n") or 0)
    lead = (f"{slow_pct}% of sampled PRs wait"
            if all_sampled else
            f"Of sampled PRs where this check ran, {slow_pct}% wait")
    return (
        f"{lead} about **{_clock(high)}** on this check; "
        f"the other {fast_pct}% wait about **{_clock(low)}**. The slow-mode win is "
        f"about **{_clock(slow_win)}** (median of the measured per-PR ceilings)."
    )


def _tl_name(s: dict[str, Any]) -> str:
    return str(s.get("name") or s.get("step") or "")


def _check_step_collision(pole: dict[str, Any],
                          timeline: dict[str, Any] | None = None) -> tuple[str, str]:
    check = _clean_label(str(pole.get("check", ""))).strip()
    if not check:
        return "", ""
    dom = _clean_label(str(pole.get("dominant_step") or "")).strip()
    if not dom:
        return "", ""
    tl_steps = (timeline or {}).get("steps") or []
    raw_names = ([_tl_name(s) for s in tl_steps] if tl_steps
                 else [_tl_name(s) for s in (pole.get("steps") or [])])
    cl = check.casefold()
    for raw in raw_names:
        nm = _clean_label(str(raw)).strip()
        if nm and nm.casefold() == cl and nm.casefold() != dom.casefold():
            return nm, (dom or nm)
    return "", ""


def _required_ladder_capped(pole: dict[str, Any], saving_s: float) -> float:
    cap = _num(pole.get("_required_ladder_cap"))
    return saving_s if cap is None else max(min(saving_s, cap), 0.0)


def _pole_addressable(pole: dict[str, Any],
                      candidates: list[dict[str, Any]]) -> float:
    return _required_ladder_capped(pole, _pole_addressable_uncapped(pole, candidates))


def _pole_addressable_uncapped(pole: dict[str, Any],
                               candidates: list[dict[str, Any]]) -> float:
    if pole.get("job_timing_unavailable"):
        return 0.0
    pole_name = _clean_label(str(pole.get("check", "")))
    pole_p = _num(pole.get("p50_s")) or 0.0
    cooccur, gating_n = pole.get("_cooccur"), int(pole.get("_gating_n") or 0)
    others = [c for c in candidates if _clean_label(_check_name(c)) != pole_name]
    binding_s = _binding_floor_s(others, cooccur, gating_n)
    if pole_p <= 0 or binding_s >= pole_p or _floor_candidate(others, cooccur, gating_n) is None:
        return 0.0
    ch = pole.get("_chain_member")
    if isinstance(ch, dict):
        return max(min(_num(ch.get("win_s")) or 0.0, pole_p), 0.0)
    exact = pole.get("_per_pr_floor")
    if isinstance(exact, dict) and int(exact.get("total_n") or 0) > 0:
        aggregate = max(pole_p - binding_s, 0.0)
        observed_max = max(_num(exact.get("max_saving_s")) or 0.0, 0.0)
        return min(aggregate, observed_max)
    return max(pole_p - binding_s, 0.0)


def _is_credited_cluster_lever(f: dict[str, Any]) -> bool:
    return (isinstance(f, dict)
            and f.get("cluster_floor_lever") is True
            and not f.get("off_spine")
            and (_num(f.get("wall_clock_p50_s")) or 0.0) > 0.0)


def _headline_cluster_lever(
        findings: list[dict[str, Any]]) -> tuple[float, dict[str, Any] | None]:
    best_s, best = 0.0, None
    for f in findings:
        if not _is_credited_cluster_lever(f):
            continue
        wc = _num(f.get("wall_clock_p50_s")) or 0.0
        if wc > best_s:
            best_s, best = wc, f
    return best_s, best


_CLUSTER_STEP_RE = re.compile(r"`([^`]+)`")


def _cluster_headline_bottom_line(
        wait_dur: str, secs: float, f: dict[str, Any]) -> list[str]:
    wf = _wf_base(str(f.get("workflow_file") or ""))
    n_legs = len([j for j in (f.get("affected_jobs") or []) if str(j).strip()])
    m = _CLUSTER_STEP_RE.search(str(f.get("evidence") or ""))
    step = f"the `{m.group(1)}` step" if m else "a shared step"
    concurrent = f.get("cluster_legs_concurrent") is not False
    if concurrent:
        legs = f"{n_legs} concurrent legs" if n_legs >= 2 else "concurrent legs"
        mech = (f"recurs across the {legs} of `{wf}`, so one shared-config fix lowers the "
                "whole matrix cluster in lockstep (the per-leg headroom is far smaller "
                "because a sibling leg otherwise gates)")
    else:
        stages = (f"{n_legs} sequential (`needs:`-chained) stages" if n_legs >= 2
                  else "sequential (`needs:`-chained) stages")
        mech = (f"recurs across the {stages} of `{wf}`, so one shared-config fix lowers "
                "every stage; because they run serially the per-stage savings compound on "
                "the critical path")
    return [
        f"> **Bottom line.** A typical PR waits **{wait_dur}** for all checks to finish. "
        f"The biggest single measured win is **~{_clock(secs)}** — {step} {mech}. "
        "See the **OPT73** entry under [Also noticed](#also-noticed) for the "
        "measured step, evidence, and fix recipe.", ""]


def _bar(secs: float | None, mx: float) -> str:
    secs = secs or 0.0
    if mx <= 0 or secs <= 0:
        return " " * _BARW
    n = max(1, min(_BARW, round(secs / mx * _BARW)))
    return "█" * n + " " * (_BARW - n)


def _core(label: str, secs: float | None, mx: float, dur_str: str | None,
          pct_str: str = "") -> str:
    if dur_str is not None:
        dur = dur_str
    elif isinstance(secs, (int, float)):
        dur = _clock(secs)
    else:
        dur = ""
    return (f"   {_lbl(label):<{_LBLW}}  {_bar(secs, mx)}  "
            f"{dur:>{_DURW}}  {pct_str:>{_PCTW}}")


def _emit_level(out: list[str], rows: list[tuple[str, float | None, str | None]],
                header_below: str | None, blocker_note: str = "",
                mark: bool = True, pct_of: str = "",
                scale_to: float | None = None, mark_idx: int = 0,
                pct_denom: float | None = None) -> None:
    vals = [s for _l, s, _d in rows if isinstance(s, (int, float))]
    mx = max(vals, default=0.0)
    denom = (sum(vals) if pct_of == "sum" else mx) if pct_of else 0.0
    if pct_denom is not None:
        denom = pct_denom
    has_next = header_below is not None
    if not 0 <= mark_idx < len(rows):
        mark_idx = 0
    for i, (label, secs, dur_str) in enumerate(rows):
        pct_str = (f"{round(100 * secs / denom)}%"
                   if denom and isinstance(secs, (int, float)) else "")
        if scale_to is not None and denom and isinstance(secs, (int, float)):
            dur_str = _clock(secs / denom * scale_to)
        line = _core(label, secs, mx, dur_str, pct_str)
        if i == mark_idx and mark:
            line += " ◀┐" if has_next else (f" ◀  {blocker_note}" if blocker_note else " ◀")
        elif has_next and i > mark_idx:
            line += "  │"
        out.append(line if (has_next and i >= mark_idx) else line.rstrip())
    if has_next:
        out.append("   ┌" + "─" * (_MARKCOL - 4) + "┘")
        out.append("")
        out.append(f"   ▼ {header_below}")
        out.append("")



def _clean_log(text: str) -> list[str]:
    return [re.sub(r"\x1b\[[0-9;]*m", "", re.sub(r"^\S+Z ", "", l))
            for l in text.splitlines()]


def _gradle_build_secs(joined: str) -> float | None:
    m = re.search(r"^.*BUILD SUCCESSFUL in (.+?)\s*$", joined, re.MULTILINE)
    if not m:
        return None
    total, found = 0.0, False
    for val, unit in re.findall(r"([\d.]+)\s*(ms|h|m|s)", m.group(1)):
        found = True
        total += {"h": 3600.0, "m": 60.0, "s": 1.0, "ms": 0.001}[unit] * float(val)
    return total if found else None


def _turbo_time_secs(s: str) -> float | None:
    total, found = 0.0, False
    for val, unit in re.findall(r"([\d.]+)\s*(ms|h|m|s)", s):
        found = True
        total += {"h": 3600.0, "m": 60.0, "s": 1.0, "ms": 0.001}[unit] * float(val)
    return total if found else None


_PARTIAL_MISS_FLOOR_PCT = 40.0

_CSS_PARSE_MIN_ERRORS = 100
_CSS_PARSE_MIN_WALL_S = 15.0
_JSDOM_CSS_PARSE_ERROR = re.compile(r"^\s*(?:Error:\s*)?Could not parse CSS stylesheet\s*$")

_BUILDX_COLD_WALL_FLOOR_S = 60.0
_BUILDX_MIN_WORK_STEPS = 2
_BUILDX_COMPILE_OPERATION_RE = re.compile(
    r"\b(?:cargo|go)\s+build\b|\bcmake\s+--build\b|\bdotnet\s+(?:build|publish)\b|"
    r"\b(?:npm|pnpm|yarn)\s+(?:run\s+)?build\b|\bmake(?:\s|$)", re.IGNORECASE)

_PYTEST_SERIAL_WALL_FLOOR_S = 120.0
_PYTEST_MIN_ITEMS = 8

_CARGO_MIN_BINARIES = 4
_CARGO_SERIAL_WALL_FLOOR_S = 120.0

_BENCH_RERUNS_FLOOR = 5

_ANDROID_MIN_MODULES = 3
_ANDROID_CONNECTED_WALL_FLOOR_S = 120.0

_GRADLE_TEST_WALL_FLOOR_S = 300.0

_LHCI_AUDITS_FLOOR = 20
_LHCI_MIN_AUDITS_PER_URL = 2
_LHCI_RUNNING_RE = re.compile(
    r"^[ \t]{0,8}Running Lighthouse (\d{1,4}) time\(s\) on (\S{1,2048})")
_LHCI_PASS_DONE_RE = re.compile(r"^[ \t]{0,8}Done running Lighthouse!")
_LHCI_ASSERT_RE = re.compile(
    r"^[ \t]{0,8}Checking assertions against \d{1,6} URL\(s\), \d{1,7} total run\(s\)")
_LHCI_CMD_RE = re.compile(
    r"(?:\blhci|@lhci/cli(?:@[\w.\-]{1,40})?)[ \t]{1,8}(?:autorun|collect)\b")
_LHCI_PASS_NAME_RE = re.compile(
    r"--(?:config|collect\.settings\.preset|settings\.preset)[= ]([^\s;&|]{1,200})")
_LHCI_CONFIG_EXT_RE = re.compile(r"\.(?:json|js|cjs|mjs|yml|yaml)$")
_LHCI_LOOPBACK_ORIGIN_RE = re.compile(
    r"^https?://(?:localhost|127\.0\.0\.1|\[::1\])(?::\d{1,5})?(?=/|$)", re.IGNORECASE)


def _lhci_page_key(url: str) -> str:
    return _LHCI_LOOPBACK_ORIGIN_RE.sub("", url) or "/"


def _lhci_pass_tag(flag_value: str) -> str:
    tag = flag_value.strip("'\"").rsplit("/", 1)[-1].lstrip(".")
    tag = _LHCI_CONFIG_EXT_RE.sub("", tag)
    if tag.startswith("lighthouserc"):
        tag = tag[len("lighthouserc"):].lstrip(".")
    return tag


def _lhci_section_commands(lines: list[str], start: int, end: int) -> list[str]:
    out: list[str] = []
    prev_line, prev_cmd = -2, ""
    for i in range(start, min(end, len(lines))):
        line = lines[i]
        cmd = line[len("##[group]Run "):] if line.startswith("##[group]Run ") else line
        cmd = cmd.strip()
        if not _LHCI_CMD_RE.search(cmd):
            continue
        if not (i == prev_line + 1 and cmd == prev_cmd):
            out.append(cmd)
        prev_line, prev_cmd = i, cmd
    return out


def _lighthouse_audit_leaf(lines: list[str]) -> dict[str, Any] | None:
    passes: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    for i, line in enumerate(lines):
        if line.startswith("##[group]Run "):
            cur = None
            continue
        if "Lighthouse" not in line:
            continue
        running = _LHCI_RUNNING_RE.match(line)
        if running:
            page = _lhci_page_key(running.group(2))
            if cur is not None and any(url == page for url, _n, _i in cur["urls"]):
                cur = None
            if cur is None:
                cur = {"urls": [], "start": i}
            cur["urls"].append((page, int(running.group(1)), i))
        elif _LHCI_PASS_DONE_RE.match(line):
            if cur is not None:
                cur["end"] = i
                passes.append(cur)
            cur = None
    total = sum(n for p in passes for _url, n, _i in p["urls"])
    urls = {url for p in passes for url, _n, _i in p["urls"]}
    if (not passes or total < _LHCI_AUDITS_FLOOR
            or total < _LHCI_MIN_AUDITS_PER_URL * len(urls)):
        return None
    sections = [(s, e) for _cmd, s, e in _log_step_sections(lines)]
    tags: dict[int, str] = {}
    for s, e in sections:
        inside = [k for k, p in enumerate(passes) if s <= p["start"] < e]
        commands = _lhci_section_commands(lines, s, e)
        if not inside or len(commands) != len(inside):
            continue
        for k, cmd in zip(inside, commands):
            named = _LHCI_PASS_NAME_RE.search(cmd)
            if named:
                tags[k] = _lhci_pass_tag(named.group(1))
    rows: list[tuple[str, float | None, str | None]] = []
    for k, p in enumerate(passes):
        audits = sum(n for _url, n, _i in p["urls"])
        counts = sorted({n for _url, n, _i in p["urls"]})
        runs_txt = str(counts[0]) if len(counts) == 1 else f"{counts[0]}-{counts[-1]}"
        label = f"pass {k + 1}: {len(p['urls'])} URLs x {runs_txt} runs"
        if tags.get(k):
            label += f" ({tags[k]})"
        rows.append((label, float(audits), str(audits)))
    rows.sort(key=lambda row: -(row[1] or 0.0))
    n_pass, n_url = len(passes), len(urls)
    runs_all = sorted({n for p in passes for _url, n, _i in p["urls"]})
    uniform = (len(runs_all) == 1
               and all(len(p["urls"]) == n_url for p in passes)
               and n_pass * n_url * runs_all[0] == total)
    if uniform:
        shape = f"{n_pass} collect pass(es) x {n_url} URL(s) x {runs_all[0]} run(s) per URL"
    else:
        shape = f"{n_pass} collect pass(es) over {n_url} distinct URL(s)"
    repeat = total - n_url
    evidence: list[str] = []
    for k, p in enumerate(passes[:2]):
        evidence.append(lines[p["urls"][0][2]].strip())
        nxt = passes[k + 1]["start"] if k + 1 < len(passes) else len(lines)
        evidence += [lines[q].strip() for q in range(p["end"], nxt)
                     if _LHCI_ASSERT_RE.match(lines[q])][:1]
    evidence += [line.strip() for line in lines
                 if not line.startswith("##[group]") and _LHCI_CMD_RE.search(line)][:1]
    return {
        "fix_key": "lighthouse-serial-audits",
        "unit_label": f"Lighthouse CI runs {total} full page audits in this job, one "
                      f"after another - {shape}",
        "magnitude": {"label": "audits beyond the first per URL (repeat runs and repeat "
                               "passes), as a share of all Lighthouse audits",
                      "value": round(100 * repeat / total, 2), "unit": "%"},
        "deeper": [
            {"rows": rows,
             "blocker_note": f"{total} full page audits ({shape}), one after another - "
                             f"{repeat} re-audit an already-audited URL - BIGGEST LEVER",
             "pct_of": "sum"},
        ],
        "evidence": evidence,
        "search": ["Running Lighthouse", "Done running Lighthouse!", "numberOfRuns"],
    }

_ESLINT_CMD = re.compile(
    r"(?:"
    r"^\s*[$>]\s*(?:\S*/)?"                                       # `$ eslint`, `> path/eslint`
    r"|^\s*\[[Cc]ommand\](?:\S*/)?"                               # `[command]/usr/bin/eslint …`
    r"|^\s*(?:npx|bunx|pnpm|yarn|bun)\s+(?:exec\s+|run\s+|x\s+|dlx\s+)?(?:\S*/)?"  # JS runner
    r")"
    r"eslint(?=\s|$)(.*)$"
)


_LIFECYCLE_BUILD_FLOOR_S = 30.0
_INSTALL_STEP_RE = re.compile(r"\b(pnpm|npm|yarn|bun)\s+(?:install|ci|i)\b")
_LIFECYCLE_MARK_RE = re.compile(
    r"(?:\b(?:prepare|postinstall)\$|^\s*[.>]\s+\S+@\S+\s+(?:prepare|postinstall)\b)")
_EXPLICIT_BUILD_RE = re.compile(
    r"\b(?:turbo(?:\s+run)?\s+build|(?:pnpm|yarn|bun)(?:\s+run)?\s+build|npm\s+run\s+build)\b")

_CACHE_LEAF_KEYS = frozenset({
    "turbo-remote-cache", "turbo-partial-cache", "buildx-no-cache",
    "install-lifecycle-build", "dependency-cache",
})


def _log_step_sections(lines: list[str]) -> list[tuple[str, int, int]]:
    marks = [i for i, l in enumerate(lines) if l.startswith("##[group]")]
    out: list[tuple[str, int, int]] = []
    for k, i in enumerate(marks):
        m = re.match(r"##\[group\]Run (.+)", lines[i])
        if not m:
            continue
        end = marks[k + 1] if k + 1 < len(marks) else len(lines)
        out.append((m.group(1).strip(), i, end))
    return out


def _bun_workspace_queue_leaf(text: str) -> dict[str, Any] | None:
    if "Exited with code " not in text or "bun test v" not in text:
        return None
    from scan import _bun_workspace_test

    lines = _clean_log(text)
    raw = text.splitlines()
    event = re.compile(
        r"(?P<package>\S+) test: (?P<message>bun test v[\d.]+(?: .*)?"
        r"|Exited with code \d+|Skipped|Signaled with code \S+)$")
    for command, first, last in _log_step_sections(lines):
        if not _bun_workspace_test(command):
            continue
        section = lines[first + 1:last]
        if "##[endgroup]" not in section:
            continue
        endgroup = first + 1 + section.index("##[endgroup]")
        echo = lines[first + 1:endgroup]
        shell = next((i for i, line in enumerate(echo) if line.startswith("shell:")),
                     len(echo))
        if [line.strip() for line in echo[:shell] if line.strip()] != [command]:
            continue
        starts, finishes = {}, {}
        for index in range(endgroup + 1, last):
            match = event.fullmatch(lines[index].strip())
            if match is None:
                continue
            when = _cache_path_stamp(raw[index].split(" ", 1)[0])
            package, message = match["package"], match["message"]
            if when is None or message.startswith(("Skipped", "Signaled")):
                break
            if message.startswith("bun test "):
                if package in starts or package in finishes:
                    break
                starts[package] = when
            else:
                if (message != "Exited with code 0" or package not in starts
                        or package in finishes or when <= starts[package]):
                    break
                finishes[package] = when
        else:
            if len(starts) < 2 or starts.keys() != finishes.keys():
                continue
            ordered = sorted(starts, key=starts.__getitem__)
            if all(finishes[left] <= starts[right]
                   for left, right in zip(ordered, ordered[1:])):
                return {
                    "fix_key": "bun-workspace-queue",
                    "unit_label": "Bun workspace test output starts after the previous package exits",
                    "magnitude": None,
                    "uncredited": True,
                    "deeper": [],
                    "search": ["bun", "--filter", "Exited with code"],
                }
    return None


def _within_job_duplicate_leaf(lines: list[str]) -> dict[str, Any] | None:
    package_re = re.compile(
        r"^\s*>\s+(@?[^@\s]+(?:/[^@\s]+)?)@\S+\s+build\s+(\S+)\s*$",
        re.IGNORECASE)
    output_re = re.compile(r"^\s*((?:dist|build|out)/[^\s]+)", re.IGNORECASE)

    def _runtime_from_line(line: str) -> str | None:
        patterns = (
            r"\bnvm\s+use\s+v?(\d+(?:\.\d+){0,2})\b",
            r"\bnode-version\s*:\s*['\"]?v?(\d+(?:\.\d+){0,2})\b",
            r"\b(?:Now using\s+)?node\s+(?:version\s+)?v(\d+(?:\.\d+){1,2})\b",
            r"^\s*v(\d+(?:\.\d+){1,2})\s*$",
        )
        if match := next((m for pattern in patterns
                          if (m := re.search(pattern, line, re.IGNORECASE))), None):
            return f"node={match.group(1).casefold()}"
        return None

    def _test_scope(command: str) -> str | None:
        try:
            tokens = shlex.split(command)
        except ValueError:
            return None
        for index, token in enumerate(tokens):
            option, separator, inline = token.partition("=")
            if option in {"--filter", "-F", "--workspace", "-w", "--cwd", "--dir"}:
                value = inline if separator else (
                    tokens[index + 1] if index + 1 < len(tokens) else "")
                return f"{option}={value}" if value else None
        return "repo-root"

    def _test_occurrences(
        group_lines: list[str], inherited_runtime: str | None, fallback_scope: str | None,
    ) -> tuple[list[tuple[tuple[str, str], float, str, str]], str | None]:
        out: list[tuple[tuple[str, str], float, str, str]] = []
        files = tests = tap_tests = tap_pass = suites = jest_tests = None
        runtime = inherited_runtime
        scope = fallback_scope
        for line in group_lines:
            runtime = _runtime_from_line(line) or runtime
            if m := re.match(
                r"^\s*>\s+(@?[^@\s]+(?:/[^@\s]+)?)@\S+\s+\S+\s+(\S+)\s*$",
                line, re.IGNORECASE,
            ):
                directory = m.group(2).replace("\\", "/").rstrip("/")
                scope = f"package={m.group(1)}; dir={directory}"
            if m := re.search(r"\bTest Files\s+(\d+)\s+passed\s+\((\d+)\)", line,
                              re.IGNORECASE):
                files = f"{m.group(1)}/{m.group(2)}"
            if m := re.search(r"^\s*Tests\s+(\d+)\s+passed\s+\((\d+)\)", line,
                              re.IGNORECASE):
                tests = f"{m.group(1)}/{m.group(2)}"
            if m := re.search(r"^\s*#\s*tests\s+(\d+)\s*$", line, re.IGNORECASE):
                tap_tests = m.group(1)
            if m := re.search(r"^\s*#\s*pass\s+(\d+)\s*$", line, re.IGNORECASE):
                tap_pass = m.group(1)
            if m := re.search(r"^\s*Test Suites:\s+.*?(\d+)\s+total\s*$", line,
                              re.IGNORECASE):
                suites = m.group(1)
            if m := re.search(r"^\s*Tests:\s+.*?(\d+)\s+total\s*$", line,
                              re.IGNORECASE):
                jest_tests = m.group(1)

            seconds: float | None = None
            if m := re.search(r"\bDuration\s+([\d.]+)s\b", line, re.IGNORECASE):
                seconds = float(m.group(1))
            elif m := re.search(r"^\s*#\s*duration_ms\s+([\d.]+)\s*$", line,
                                re.IGNORECASE):
                seconds = float(m.group(1)) / 1000.0
            elif m := re.search(
                    r"^\s*Time:\s+([\d.]+)\s*s(?:,\s*estimated\s+[\d.]+\s*s)?\s*$", line,
                                re.IGNORECASE):
                seconds = float(m.group(1))
            if seconds is None:
                continue
            signature = None
            if files is not None and tests is not None:
                signature = ("vitest", f"files={files}; tests={tests}")
            elif tap_tests is not None and tap_pass is not None:
                signature = ("tap", f"tests={tap_tests}; pass={tap_pass}")
            elif suites is not None and jest_tests is not None:
                signature = ("jest", f"suites={suites}; tests={jest_tests}")
            if signature is not None and runtime is not None and scope is not None:
                out.append((signature, seconds, runtime, scope))
            files = tests = tap_tests = tap_pass = suites = jest_tests = None
        return out, runtime

    def _build_occurrences(
        group_lines: list[str], inherited_runtime: str | None,
    ) -> tuple[list[tuple[tuple[str, str], float, str]], str | None]:
        out: list[tuple[tuple[str, str], float, str]] = []
        package = directory = output = None
        runtime = inherited_runtime
        for line in group_lines:
            runtime = _runtime_from_line(line) or runtime
            if m := package_re.match(line):
                package, directory = m.group(1), m.group(2).replace("\\", "/")
                output = None
                continue
            if (m := output_re.match(line)) and package is not None and output is None:
                output = m.group(1).replace("\\", "/").split("/", 1)[0]
                continue
            if (m := re.search(r"\bbuilt in\s+([\d.]+)s\b", line, re.IGNORECASE)):
                if (package is not None and directory is not None and output is not None
                        and runtime is not None):
                    out.append(((package, f"{directory.rstrip('/')}/{output}"),
                                float(m.group(1)), runtime))
                package = directory = output = None
        return out, runtime

    rows: list[dict[str, Any]] = []
    active_runtime: str | None = None
    for command, start, end in _log_step_sections(lines):
        group_lines = lines[start + 1:end]
        active_runtime = _runtime_from_line(command) or active_runtime
        scope = _test_scope(command)
        test_rows, test_runtime = _test_occurrences(group_lines, active_runtime, scope)
        for occurrence, (signature, seconds, runtime, test_scope) in enumerate(test_rows, 1):
            rows.append({"kind": "test", "signature": signature,
                         "command": f"{command} [test {occurrence}]",
                         "runtime": runtime, "scope": test_scope,
                         "seconds": seconds})
        build_rows, build_runtime = _build_occurrences(group_lines, active_runtime)
        for occurrence, (signature, seconds, runtime) in enumerate(build_rows, 1):
            rows.append({"kind": "build", "signature": signature,
                         "command": f"{command} [build {occurrence}]",
                         "runtime": runtime, "scope": signature,
                         "seconds": seconds})
        active_runtime = build_runtime or test_runtime or active_runtime

    for later_index, later in enumerate(rows[1:], 1):
        for earlier in rows[:later_index]:
            if (earlier["kind"] != later["kind"]
                    or earlier["signature"] != later["signature"]
                    or earlier["runtime"] != later["runtime"]
                    or earlier["scope"] != later["scope"]):
                continue
            kind = later["kind"]
            if kind == "test":
                fix_key = "within-job-duplicate-test"
            else:
                fix_key = "within-job-duplicate-build"
            signature = "; ".join(later["signature"])
            return {
                "fix_key": fix_key,
                "unit_label": (f"the same {kind} completion signature appears in two "
                               "job invocations"),
                "magnitude": {
                    "label": f"later repeated {kind} wall (upper bound)",
                    "value": round(later["seconds"], 2),
                    "unit": "s",
                },
                "deeper": [{
                    "rows": [(earlier["command"], earlier["seconds"], None),
                             (later["command"], later["seconds"], None)],
                    "blocker_note": (f"both steps print the same {kind} signature; the "
                                     "later summary duration is only an upper bound"),
                    "pct_of": "sum",
                }],
                "evidence": [f"Run {earlier['command']}", signature,
                             f"Run {later['command']}", signature],
                "search": ["Test Files", "Tests", "# tests", "built in"],
            }
    return None


def _install_build_section(lines: list[str], min_secs: float = _LIFECYCLE_BUILD_FLOOR_S):
    best: tuple[float, str, int, int, int, int, int] | None = None  # (secs, cmd, s, e, hit, total, cidx)
    for _cmd, _s, _e in _log_step_sections(lines):
        if not _INSTALL_STEP_RE.search(_cmd) or "--ignore-scripts" in _cmd:
            continue
        if re.search(r"&&|\|\||;|\|\s*\S", _cmd):
            continue
        _eg = next((k for k in range(_s + 1, _e) if lines[k].startswith("##[endgroup]")), _e)
        if _EXPLICIT_BUILD_RE.search("\n".join(lines[_s:_eg])):
            continue
        if not any(_LIFECYCLE_MARK_RE.search(lines[_i]) for _i in range(_s, _e)):
            continue
        _blocks: list[tuple[int, int, float, int]] = []
        for _i in range(_s, _e):
            _m = re.search(r"Cached:\s+(\d+) cached, (\d+) total", lines[_i])
            if not _m:
                continue
            for _nxt in lines[_i + 1:min(_i + 4, _e)]:
                _tm = re.search(r"\bTime:\s+(\S+)", _nxt)
                if _tm:
                    _t = _turbo_time_secs(_tm.group(1))
                    if _t is not None:
                        _blocks.append((int(_m.group(1)), int(_m.group(2)), _t, _i))
                    break
        if not _blocks:
            continue
        _hit, _total, _secs, _cidx = max(_blocks, key=lambda b: b[2])
        if best is None or _secs > best[0]:
            best = (_secs, _cmd, _s, _e, _hit, _total, _cidx)
    if best is None or best[0] < min_secs:
        return None
    _secs, _cmd, _s, _e, _hit, _total, _cidx = best
    return (_cmd, _s, _e, _hit, _total, _secs, _cidx)


_DEPENDENCY_CACHE_MISS_RE = re.compile(
    r"Cache not found for input keys|\bcache is not found\b", re.I)
_DEPENDENCY_CACHE_SAVED_RE = re.compile(
    r"Cache saved successfully|Cache saved with (?:the )?key")
_CACHE_SIZE_RE = re.compile(
    r"(?:cache|archive)\s+size\s*:\s*~?([0-9]+(?:\.[0-9]+)?)\s*(B|KB|MB|GB)\b", re.I)
_CACHE_RESTORE_SECONDS_RE = re.compile(
    r"cache\s+restored\s+in\s+([0-9]+(?:\.[0-9]+)?)\s*(?:s|sec(?:ond)?s?)\b", re.I)
_CACHE_SAVE_SECONDS_RE = re.compile(
    r"cache\s+saved\s+in\s+([0-9]+(?:\.[0-9]+)?)\s*(?:s|sec(?:ond)?s?)\b", re.I)
_OBSERVATION_ONLY_LEAVES = frozenset({"dependency-cache", "cache-effective-path-mismatch"})

_GO_TEST_RESULT_RE = re.compile(
    r"^(?:ok|FAIL)\s+\S+(?:\s+(?:\(cached\)|[0-9]+(?:\.[0-9]+)?s))?"
    r"(?:\s+coverage:\s+(?:[0-9]+(?:\.[0-9]+)?%\s+of\s+statements|"
    r"\[no statements\]))?$", re.I)
_BAZEL_TEST_RESULT_RE = re.compile(
    r"^\S.*\b(?:PASSED|FAILED)\b(?:\s+in\s+[0-9]+(?:\.[0-9]+)?s)?$", re.I)
_GRADLE_TEST_RESULT_RE = re.compile(
    r"^> Task \S*test(?:\s+(?:FROM-CACHE|UP-TO-DATE|SKIPPED|FAILED))?$", re.I)
_TURBO_TEST_RESULT_RE = re.compile(
    r"^(?:[^:\s]+:)*[^:\s]*test[^:\s]*:\s+cache\s+"
    r"(?:hit, replaying logs|miss, executing)\b", re.I)


def _test_result_replay_share(text: str | None) -> dict[str, Any] | None:
    if not text:
        return None
    cached = total = 0
    for line in _clean_log(text):
        if _GO_TEST_RESULT_RE.search(line):
            total += 1
            cached += "(cached)" in line.casefold()
        elif _BAZEL_TEST_RESULT_RE.search(line):
            total += 1
            cached += bool(re.search(
                r"\(cached\)\s+(?:PASSED|FAILED)\b", line, re.I))
        elif _GRADLE_TEST_RESULT_RE.search(line):
            total += 1
            cached += "FROM-CACHE" in line.upper()
        elif _TURBO_TEST_RESULT_RE.search(line):
            total += 1
            cached += "cache hit, replaying logs" in line.casefold()
    if not total:
        return None
    share = cached / total
    return {
        "cached_lines": cached,
        "test_result_lines": total,
        "share": share,
        "replayed": share > 0.5,
    }


def _catalog_leaf(leaf: dict[str, Any] | None) -> dict[str, Any] | None:
    if leaf is not None and leaf.get("fix_key") in _OBSERVATION_ONLY_LEAVES:
        return None
    return leaf


def _cache_state_of_log(text: str | None, fix_key: str | None) -> dict[str, Any] | None:
    if not text or not fix_key:
        return None
    lines = _clean_log(text)
    joined = "\n".join(lines)
    def _transfer() -> dict[str, float]:
        out: dict[str, float] = {}
        sizes = []
        units = {"B": 1 / 1024 ** 3, "KB": 1 / 1024 ** 2,
                 "MB": 1 / 1024, "GB": 1}
        for match in _CACHE_SIZE_RE.finditer(joined):
            sizes.append(float(match.group(1)) * units[match.group(2).upper()])
        if sizes:
            out["cache_size_gb"] = round(sum(sizes), 6)
        restores = [float(m.group(1)) for m in _CACHE_RESTORE_SECONDS_RE.finditer(joined)]
        saves = [float(m.group(1)) for m in _CACHE_SAVE_SECONDS_RE.finditer(joined)]
        if restores:
            out["restore_s"] = sum(restores)
        if saves:
            out["save_s"] = sum(saves)
        vertices: dict[str, str] = {}
        buildkit: dict[str, list[float]] = {"restore_s": [], "save_s": []}
        for line in lines:
            start = re.search(r"^#(\d+)\s+(.+)$", line)
            if start:
                label = start.group(2).lower()
                if "importing cache" in label:
                    vertices[start.group(1)] = "restore_s"
                elif "exporting cache" in label or "preparing build cache for export" in label:
                    vertices[start.group(1)] = "save_s"
            done = re.search(r"^#(\d+)\s+DONE\s+([0-9]+(?:\.[0-9]+)?)s\b", line, re.I)
            if done and done.group(1) in vertices:
                buildkit[vertices[done.group(1)]].append(float(done.group(2)))
        for key, measured in buildkit.items():
            if measured:
                out[key] = out.get(key, 0.0) + sum(measured)
        return out

    def _with_transfer(state: dict[str, Any]) -> dict[str, Any]:
        return {**state, **_transfer()}
    if fix_key == "dependency-cache":
        misses = sum(bool(_DEPENDENCY_CACHE_MISS_RE.search(line)) for line in lines)
        hits = sum("Cache restored from key" in line for line in lines)
        if not hits + misses:
            return None
        return _with_transfer({"miss_pct": 100.0 * misses / (hits + misses),
                "cold": hits == 0, "remote_off": False, "restore_count": hits + misses,
                "saved": any(_DEPENDENCY_CACHE_SAVED_RE.search(line) for line in lines)})
    if fix_key in ("turbo-remote-cache", "turbo-partial-cache", "install-lifecycle-build"):
        if fix_key == "install-lifecycle-build":
            sec = _install_build_section(lines, min_secs=0.0)
            if sec is None:
                return None
            _cmd, _s, _e, _hit, _total, _secs, _cidx = sec
            _miss = (100.0 * (_total - _hit) / _total) if _total else 0.0
            _ro = "Remote caching disabled" in "\n".join(lines[_s:_e])
            return _with_transfer({"miss_pct": round(_miss, 2),
                    "cold": _ro or (_total > 0 and _hit == 0), "remote_off": _ro})
        lo, hi = 0, len(lines)
        blocks: list[tuple[int, int, float | None]] = []
        for _i in range(lo, hi):
            _m = re.search(r"Cached:\s+(\d+) cached, (\d+) total", lines[_i])
            if not _m:
                continue
            _secs: float | None = None
            for _nxt in lines[_i + 1:min(_i + 4, hi)]:
                _tm = re.search(r"\bTime:\s+(\S+)", _nxt)
                if _tm:
                    _secs = _turbo_time_secs(_tm.group(1))
                    break
            blocks.append((int(_m.group(1)), int(_m.group(2)), _secs))
        remote_off = "Remote caching disabled" in "\n".join(lines[lo:hi])
        if not blocks:
            activity = (joined.count("cache miss, executing")
                        + joined.count("cache bypass, force executing"))
            if remote_off or activity > 5:
                return _with_transfer({"miss_pct": 100.0, "cold": True, "remote_off": remote_off})
            return None
        timed = [b for b in blocks if b[2] is not None]
        hit, total, _ = (max(timed, key=lambda b: b[2]) if timed
                         else max(blocks, key=lambda b: b[1] - b[0]))
        rebuilt = total - hit
        miss_pct = (100.0 * rebuilt / total) if total else 0.0
        return _with_transfer({"miss_pct": round(miss_pct, 2),
                "cold": remote_off or (total > 0 and hit == 0),
                "remote_off": remote_off})
    if fix_key == "buildx-no-cache":
        work = len(re.findall(r"#\d+ \[[^\]]+\] (?:RUN|FROM|COPY|ADD) ", joined))
        if work == 0:
            return None
        cached = len(re.findall(r"^\s*#\d+ CACHED\b", joined, re.MULTILINE))
        return _with_transfer({"miss_pct": round(100.0 * max(work - cached, 0) / work, 2),
                "cold": cached == 0, "remote_off": False})
    return None


_NO_ISOLATE_FLAG_RE = re.compile(r"--no-isolate\b|--isolate=false\b")


def _isolation_lever_available(
    iso: dict[str, Any] | None, joined: str,
) -> "tuple[bool, str]":
    if not isinstance(iso, dict):
        return False, ("no vitest config was found to confirm per-file isolation "
                       "is still on (the scan supplied no config fact) — re-run "
                       "the scan to restore it")
    if iso.get("error"):
        return False, (f"the config reader failed ({iso.get('error')}), so "
                       "isolation could not be checked")
    if iso.get("isolation_opt_out"):
        ev = [str(e) for e in (iso.get("opt_out_evidence") or [])]
        where = ev[0].split(": ", 1)[0].replace("`", "'") if ev else ""
        return False, ("the repo already opts out of per-file isolation"
                       + (f" (first at `{where}`)" if where else ""))
    if _NO_ISOLATE_FLAG_RE.search(joined):
        return False, ("the repo already opts out of per-file isolation (this run "
                       "passes the opt-out flag)")
    if iso.get("vm_pool"):
        return False, ("the suite runs on a vm pool, where vitest cannot turn "
                       "per-file isolation off")
    if iso.get("unreadable"):
        return False, ("a vitest config could not be read, so an existing opt-out "
                       "cannot be ruled out")
    if iso.get("unresolved_imports"):
        return False, ("a vitest config pulls settings from a module this read "
                       "could not follow, so an existing opt-out cannot be ruled out")
    if iso.get("isolate_unresolved"):
        uv = [str(e) for e in (iso.get("isolate_unresolved") or [])]
        where = uv[0].split(": ", 1)[0].replace("`", "'") if uv else ""
        return False, ("a vitest config sets `isolate` to a value this read could "
                       "not resolve" + (f" (first at `{where}`)" if where else "")
                       + ", so an existing opt-out cannot be ruled out")
    if iso.get("truncated", True):
        return False, ("the config search could not cover the whole repo, so an "
                       "existing opt-out cannot be ruled out")
    cfgs = [str(c) for c in (iso.get("configs") or [])]
    if not iso.get("readable") or not cfgs:
        return False, ("no vitest config was found to confirm per-file isolation "
                       "is still on")
    if str(iso.get("verdict", "unknown")) != "isolation_on":
        return False, ("the scan's config fact does not confirm per-file "
                       f"isolation is still on (verdict: "
                       f"{iso.get('verdict', 'unknown')})")
    n = len(cfgs)
    if n > 1:
        listed = ", ".join(cfgs[:4]) + (f", … ({n} in total)" if n > 4 else "")
        scope = f"none of the {n} vitest config files read set `isolate: false`"
        tail = f"; read: {listed}"
    else:
        scope = f"`{cfgs[0]}` does not set `isolate: false`"
        tail = ""
    return True, ("(read from the repo's vitest config, not this log) "
                  f"{scope} — per-file isolation is vitest's default, so it is "
                  "still in effect" + tail)


_CACHE_PATH_WARNING = ("Path Validation Error: Path(s) specified in the action for caching "
                       "do(es) not exist, hence no cache is being saved.")
_CACHE_PATH_WARNING_LINES = frozenset({"[warning]" + _CACHE_PATH_WARNING,
                                       "##[warning]" + _CACHE_PATH_WARNING})


_CACHE_PATH_STAMP_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})$")


def _cache_path_stamp(value: Any) -> datetime | None:
    m = _CACHE_PATH_STAMP_RE.match(str(value or "").strip())
    if not m:
        return None
    zone = "+00:00" if m.group(3) == "Z" else m.group(3)
    try:
        return datetime.fromisoformat(
            f"{m.group(1)}.{(m.group(2) or '0')[:6].ljust(6, '0')}{zone}")
    except ValueError:
        return None


_VENDORED_LIBRARY_PATH_RE = re.compile(
    r"(?:^|/)(?P<root>contrib|third_party|vendor|external)/"
    r"(?P<library>[A-Za-z0-9_.+-]+)(?:/|$)")


def _vendored_lib_build_leaf(text: str) -> dict[str, Any] | None:
    stamped: list[tuple[datetime, str, str]] = []
    for raw in text.splitlines():
        stamp, sep, message = raw.partition(" ")
        when = _cache_path_stamp(stamp)
        if sep and when is not None:
            stamped.append((when, message.strip(), raw.strip()))
    if len(stamped) < 2:
        return None

    sections = _log_step_sections([message for _when, message, _raw in stamped])
    if not sections:
        return None
    entering = re.compile(r"\bEntering directory\s+['\"](?P<path>[^'\"]+)['\"]")
    leaving = re.compile(r"\bLeaving directory\s+['\"](?P<path>[^'\"]+)['\"]")
    completed = re.compile(r"\btouch\s+(?P<path>\S+/\.stamp\.[^/\s]+\.build)\b")
    candidates: list[tuple[float, dict[str, Any]]] = []
    for _command, section_start, section_end in sections:
        section = stamped[section_start:section_end]
        if len(section) < 2:
            continue
        visits: dict[str, list[dict[str, Any]]] = {}
        intervals: list[tuple[str, datetime, datetime, str, str]] = []
        for when, message, raw in section:
            start = entering.search(message)
            if start and (path := _VENDORED_LIBRARY_PATH_RE.search(
                    start.group("path"))):
                key = f"{path.group('root')}/{path.group('library')}"
                visits.setdefault(key, []).append({
                    "path": start.group("path").rstrip("/"),
                    "when": when,
                    "raw": raw,
                    "completed": False,
                })
                continue
            leave = leaving.search(message)
            if leave and (path := _VENDORED_LIBRARY_PATH_RE.search(
                    leave.group("path"))):
                key = f"{path.group('root')}/{path.group('library')}"
                stack = visits.get(key, [])
                leaving_path = leave.group("path").rstrip("/")
                for index in range(len(stack) - 1, -1, -1):
                    if stack[index]["path"] == leaving_path:
                        stack.pop(index)
                        break
                continue
            finish = completed.search(message)
            if not finish or not (path := _VENDORED_LIBRARY_PATH_RE.search(
                    finish.group("path"))):
                continue
            key = f"{path.group('root')}/{path.group('library')}"
            stack = visits.get(key, [])
            begun = next((visit for visit in reversed(stack)
                          if not visit["completed"]), None)
            if begun is not None and when > begun["when"]:
                begun["completed"] = True
                intervals.append((key, begun["when"], when, begun["raw"], raw))
        if not intervals:
            continue
        intervals.sort(key=lambda row: row[1])
        if any(intervals[index][2] > intervals[index + 1][1]
               for index in range(len(intervals) - 1)):
            continue
        step_end = (stamped[section_end][0]
                    if section_end < len(stamped) else section[-1][0])
        step_wall = (step_end - section[0][0]).total_seconds()
        built_wall = sum((ended - started).total_seconds()
                         for _key, started, ended, _start_raw, _end_raw in intervals)
        if step_wall <= 0 or built_wall / step_wall < 0.5:
            continue
        per_library: dict[str, float] = {}
        for key, started, ended, _start_raw, _end_raw in intervals:
            per_library[key] = per_library.get(key, 0.0) + (
                ended - started).total_seconds()
        rows = [(key, round(seconds, 1), None)
                for key, seconds in per_library.items()]
        rows.sort(key=lambda row: (-row[1], row[0]))
        candidates.append((built_wall, {
            "unit_label": f"{len(rows)} vendored libraries built from source in sequence",
            "magnitude": {"label": "vendored library build share", "unit": "%",
                          "value": round(100 * built_wall / step_wall, 1)},
            "deeper": [{"rows": rows, "blocker_note": "", "pct_of": "sum"}],
            "evidence": [intervals[0][3], intervals[0][4]],
            "search": ["Entering directory", ".stamp.", rows[0][0]],
        }))
    if not candidates:
        return None
    leaf = {"fix_key": "vendored-lib-build",
            **max(candidates, key=lambda item: item[0])[1]}
    return leaf


def _cache_path_warnings(text: str, steps: dict[Any, dict]) -> dict[Any, str]:
    windows = {}
    for key, step in steps.items():
        start = _cache_path_stamp((step or {}).get("started_at"))
        end = _cache_path_stamp((step or {}).get("completed_at"))
        if start is not None and end is not None:
            windows[key] = (start.replace(microsecond=0),
                            end.replace(microsecond=0) + timedelta(seconds=1))
    stamps = []
    for line in text.splitlines():
        stamp, _, message = line.partition(" ")
        if message.strip() in _CACHE_PATH_WARNING_LINES:
            when = _cache_path_stamp(stamp)
            if when is not None:
                stamps.append((when, message.strip()))
    hits = {key: {i for i, (when, _m) in enumerate(stamps) if lo <= when < hi}
            for key, (lo, hi) in windows.items()}
    out = {}
    for key, mine in hits.items():
        if not mine:
            continue
        group = {k for k, other in hits.items() if other & mine}
        exclusive = any(all(i not in hits[k] for k in group - {key}) for i in mine)
        if exclusive or len(set().union(*(hits[k] for k in group))) >= len(group):
            out[key] = stamps[min(mine)][1]
    return out


def _cache_path_leaf(cache_path_sample: dict[str, Any] | None) -> dict[str, Any] | None:
    admitted = (cache_path_sample or {}).get("admitted") or []
    if not admitted:
        return None
    evidence, context = [], []
    for item in admitted:
        evidence.extend(item["evidence"])
        context.append(f"Cache `{item['step']}` path: `{item['path']}`; "
                       f"missing in all {item['runs']} sampled successful save attempts.")
        if item.get("likely_directory"):
            context.append(f"Likely real directory: `{item['likely_directory']}`.")
        context.extend(item.get("not_read", []))
    return {"fix_key": "cache-effective-path-mismatch", "magnitude": None,
            "unit_label": "cache paths never saved in the successful-run sample",
            "deeper": [], "evidence": list(dict.fromkeys(evidence)),
            "config_fact": " ".join(context)}


def _buildx_nodes(lines: list[str]) -> tuple[str, list[dict[str, str]]]:
    in_nodes = False
    nodes: list[dict[str, str]] = []
    nodes_header = ""
    awaiting_platform = False
    complete_blocks: list[tuple[str, list[dict[str, str]]]] = []

    def finish_block() -> None:
        nonlocal in_nodes
        if (in_nodes and nodes_header and nodes
                and all(node["platforms"] for node in nodes)):
            complete_blocks.append((nodes_header, [dict(node) for node in nodes]))
        in_nodes = False

    for line in lines:
        if re.search(r"\bNodes:\s*$", line):
            finish_block()
            in_nodes = True
            nodes_header = line
            nodes = []
            awaiting_platform = False
            continue
        if not in_nodes:
            continue
        if re.search(r"##\[(?:group|endgroup)\]", line, re.IGNORECASE):
            finish_block()
            continue
        if re.search(r"#\d+\s+\[[^\]]+\]\s+(?:FROM|RUN|COPY|ADD)\b", line,
                     re.IGNORECASE):
            finish_block()
            break
        if re.match(r"^Name:\s+\S+", line):
            nodes.append({"name": line, "platforms": "", "native": ""})
            awaiting_platform = True
            continue
        platform = re.search(r"\bPlatforms:\s*(.*)$", line)
        if awaiting_platform and platform and nodes:
            detected = [
                item.strip().lower()
                for item in platform.group(1).split(",")
                if item.strip().lower().startswith("linux/")
                and not item.strip().endswith("*")
            ]
            nodes[-1]["platforms"] = line
            nodes[-1]["native"] = detected[0] if detected else ""
            awaiting_platform = False
            continue
        if re.search(r"^\s*[A-Za-z][A-Za-z0-9 ._#/-]*:\s*.*$", line):
            continue
        if not line.strip():
            continue
        finish_block()
    finish_block()
    return complete_blocks[-1] if complete_blocks else ("", [])


def _buildx_single_node(
    lines: list[str],
) -> tuple[str, list[str]] | None:
    nodes_header, nodes = _buildx_nodes(lines)
    if len(nodes) != 1 or not nodes[0]["native"]:
        return None
    node = nodes[0]
    evidence = [line for line in (
        nodes_header, node["name"], node["platforms"],
    ) if line]
    return node["native"], evidence


def _platform_family(platform: str) -> str:
    arch = platform.lower().removeprefix("linux/")
    if arch.startswith(("amd64", "x86_64")):
        return "amd64"
    if arch.startswith(("arm64", "arm/", "aarch64")):
        return "arm"
    return arch.split("/", 1)[0]


_EMULATED_COMPILE_RE = re.compile(
    r"(?:^|&&|\|\||[;|]|\bthen\b|\bdo\b)\s*"
    r"(?:--mount=[^\s;&|]+\s+)*"
    + SHELL_PREFIX_SRC +
    r"(?:go\s+(?:build|install)|xx-go\b|cargo\s+(?:build|install)|"
    r"cargo\s+chef\s+cook|xx-cargo\b|(?:npm|pnpm|yarn)\s+(?:run\s+)?build|"
    r"cmake\s+(?:--build|-G)|ninja(?:\s|$)|meson\s+compile|node-gyp\b|"
    r"pip\s+wheel\b|(?:\./)?mvnw?\b[^\n;&|]*\b(?:compile|package|install)\b|"
    r"dotnet\s+(?:build|publish)|"
    r"gradle\w*\s+.*\bbuild|make(?:\s|$))", re.IGNORECASE | re.MULTILINE)


def _emulated_image_compile_leaf(lines: list[str]) -> dict[str, Any] | None:
    compile_re = _EMULATED_COMPILE_RE
    source_install_re = re.compile(
        r"(?:SKIP\w*PREBUILT\w*\s*=\s*(?:1|true)|"
        r"npm_config_build_from_source\s*=\s*(?:1|true)).*\bnpm\s+(?:ci|install)\b",
        re.IGNORECASE)
    operations: dict[str, tuple[str, str, str]] = {}
    cold_operations: set[str] = set()
    durations: list[tuple[str, float, str, str, str]] = []
    cold_durations: list[float] = []
    source_scopes: set[tuple[str, str]] = set()
    for line in lines:
        cold_header = re.search(
            r"#(\d+)\s+\[[^\]]+\]\s+(?:FROM|RUN|COPY|ADD)\b",
            line, re.IGNORECASE)
        if cold_header:
            cold_operations.add(cold_header.group(1))
        instruction = re.search(
            r"#(\d+)\s+\[linux/([^\s\]]+)\s*([^\]]*)\]\s+"
            r"(ARG|ENV|RUN)\s+(.+)", line, re.IGNORECASE)
        if instruction:
            arch = instruction.group(2).lower()
            stage = re.sub(r"(?:^|\s)\d+/\d+\s*$", "", instruction.group(3)).strip()
            scope = (arch, stage)
            keyword = instruction.group(4).upper()
            command = instruction.group(5)
            if keyword in {"ARG", "ENV"}:
                flag = re.search(
                    r"(?:SKIP\w*PREBUILT\w*|npm_config_build_from_source)"
                    r"\s*(?:=|\s)\s*['\"]?([^\s'\"]+)", command, re.IGNORECASE)
                if flag:
                    if flag.group(1).lower() in {"1", "true", "yes", "on"}:
                        source_scopes.add(scope)
                    else:
                        source_scopes.discard(scope)
                continue
        match = re.search(r"#(\d+)\s+\[linux/([^\s\]]+)\s*([^\]]*)\]\s+RUN\s+(.+)", line)
        if match:
            stage = re.sub(r"(?:^|\s)\d+/\d+\s*$", "", match.group(3)).strip()
            command = match.group(4)
            source_install = (source_install_re.search(command)
                              or ((match.group(2).lower(), stage) in source_scopes
                                  and re.search(r"\bnpm\s+(?:ci|install)\b",
                                                command, re.IGNORECASE)))
            kind = "install" if source_install else "compile"
            if kind == "install" or compile_re.search(command):
                operations[match.group(1)] = (match.group(2).lower(), line, kind)
                continue
        done = re.search(r"#(\d+)\s+DONE\s+(\d+(?:\.\d+)?)s\b", line)
        if done and done.group(1) in operations:
            arch, header, kind = operations.pop(done.group(1))
            durations.append((arch, float(done.group(2)), header, line, kind))
        if done and done.group(1) in cold_operations:
            cold_operations.discard(done.group(1))
            cold_durations.append(float(done.group(2)))
    builder = _buildx_single_node(lines)
    raw_buildx = any(
        re.search(r"\bdocker\s+buildx\s+build\b|docker/build-push-action@", line,
                  re.IGNORECASE)
        for line in lines)
    nodes_header, builder_nodes = _buildx_nodes(lines)
    incomplete_topology = bool(
        nodes_header
        and (not builder_nodes or any(not node["native"] for node in builder_nodes)))
    builder_unconfirmed = bool(
        builder is None
        and (incomplete_topology or (raw_buildx and not nodes_header)))
    if builder is None and not builder_unconfirmed:
        return None
    native_platform, builder_evidence = (
        builder if builder is not None else ("linux/amd64", []))
    native_family = _platform_family(native_platform)
    native = sum(seconds for arch, seconds, _header, _done, _kind in durations
                 if _platform_family(f"linux/{arch}") == native_family)
    emulated_compile = sum(seconds for arch, seconds, _header, _done, kind in durations
                           if _platform_family(f"linux/{arch}") != native_family
                           and kind == "compile")
    emulated_install = sum(seconds for arch, seconds, _header, _done, kind in durations
                           if _platform_family(f"linux/{arch}") != native_family
                           and kind == "install")
    foreign_by_arch: dict[str, float] = {}
    for arch, seconds, _header, _done, _kind in durations:
        if _platform_family(f"linux/{arch}") != native_family:
            foreign_by_arch[arch] = foreign_by_arch.get(arch, 0.0) + seconds
    emulated = emulated_compile + emulated_install
    total = native + emulated
    all_cold = sum(cold_durations)
    if (emulated <= 0 or all_cold <= 0 or emulated / all_cold < 0.50
            or (native > 0 and any(
                seconds / native < 2.0 for seconds in foreign_by_arch.values()))):
        return None
    if builder_unconfirmed:
        if native <= 0:
            return None
        ordered_durations = sorted(
            durations,
            key=lambda row: (
                _platform_family(f"linux/{row[0]}") != native_family,
                row[1],
            ),
            reverse=True,
        )
        topology_evidence = [nodes_header] if nodes_header else []
        topology_evidence.extend(
            value for node in builder_nodes
            for value in (node["name"], node["platforms"]) if value)
        return {
            "fix_key": "emulated-image-compile",
            "unit_label": (
                "foreign-platform compilation dominates the cold build, but "
                "the topology did not establish a native platform for every builder "
                "node — check the builder nodes"),
            "magnitude": None,
            "deeper": [],
            "uncredited": True,
            "evidence": ([
                item for _arch, _seconds, header, done, _kind in ordered_durations
                for item in (header, done)
            ][:6] + topology_evidence)[:8],
            "search": ["docker buildx inspect --bootstrap", "Nodes:", "Platforms:"],
            "builder_topology_unconfirmed": True,
        }
    share = round(100 * emulated / total)
    rows = []
    if native > 0:
        rows.append((f"native {native_platform} compile/install", native, None))
    if emulated_compile > 0:
        rows.append(("foreign-architecture compile", emulated_compile, None))
    if emulated_install > 0:
        rows.append(("foreign-architecture emulated install", emulated_install, None))
    scope = "foreign-only" if native <= 0 else f"{share}% of measured compile/install time"
    leaf: dict[str, Any] = {
        "fix_key": "emulated-image-compile",
        "unit_label": (f"native compile/install {native:g}s; foreign-architecture "
                       f"compile/install {emulated:g}s ({scope})"),
        "magnitude": {"label": "emulated compile/install seconds", "unit": "s",
                      "value": round(emulated, 3)},
        "native_compile_s": round(native, 3),
        "foreign_arches": len(foreign_by_arch),
        "deeper": [{"rows": rows,
                    "blocker_note": (f"foreign-architecture work is {scope}"),
                    "pct_of": "sum"}],
        "evidence": (builder_evidence + [
            item for _arch, _seconds, header, done, _kind in durations
            for item in (header, done)
        ])[:8],
        "search": ["docker/build-push-action", "BUILDPLATFORM", "TARGETARCH"],
    }
    if re.search(r"(?:docker\s+buildx\s+build\b[^\n]*|build-push-action[^\n]*)"
                 r".*(?:^|\s)--no-cache(?:\s|$)", "\n".join(lines), re.MULTILINE):
        leaf["config_fact"] = (
            "The measured build command explicitly includes `--no-cache`; treat that "
            "flag as an intentional cache bypass to confirm, and do not infer layer-cache "
            "advice from this run.")
    return leaf


_RUNTIME_TS_LOADER_COMMAND_RE = re.compile(
    r"^(?:##\[group\]Run\s+|##\[command\]|[>$+]\s+)?(?:"
    r"(?:npx\s+|pnpm\s+(?:exec\s+)?|yarn\s+|bunx\s+)?(?:tsx|ts-node(?:-esm)?)(?=\s|$)|"
    r"node\b[^\n]*(?:--loader(?:=|\s+)|--import(?:=|\s+))"
    r"(?:tsx|ts-node(?:/esm)?|jiti)\b)",
    re.IGNORECASE,
)
_RUNTIME_TS_LOADER_PROFILE_RE = re.compile(
    r"^CI_SPEEDUP_RUNTIME_TS_PROFILE_V1\s+"
    r"loader=(?P<loader>jiti|tsx|ts-node)\s+"
    r"self_ms=(?P<value>\d+(?:\.\d+)?)\s+"
    r"profile=(?P<profile>\S+\.cpuprofile)\s+"
    r"sha256=(?P<sha256>[0-9a-f]{64})$",
    re.IGNORECASE,
)
_OPT106_MIN_PROFILE_S = 30.0
_OPT106_MIN_JOB_SHARE = 0.2


def _runtime_ts_loader_leaf(
    lines: list[str], job_duration_s: float | None,
) -> dict[str, Any] | None:
    if not isinstance(job_duration_s, (int, float)) or job_duration_s <= 0:
        return None
    segments: list[list[str]] = []
    segment: list[str] = []
    for line in lines:
        if line.startswith("##[group]Run ") and segment:
            segments.append(segment)
            segment = []
        segment.append(line)
    if segment:
        segments.append(segment)
    pair: tuple[str, re.Match[str]] | None = None
    for rows in segments:
        command = next((line.strip() for line in rows
                        if _RUNTIME_TS_LOADER_COMMAND_RE.match(line.strip())), None)
        match = next((_RUNTIME_TS_LOADER_PROFILE_RE.match(line.strip()) for line in rows
                      if _RUNTIME_TS_LOADER_PROFILE_RE.match(line.strip())), None)
        if command is not None and match is not None:
            pair = (command, match)
            break
    if pair is None:
        return None
    command, match = pair
    value = float(match.group("value"))
    seconds = value / 1000.0
    if (seconds < _OPT106_MIN_PROFILE_S
            or seconds > float(job_duration_s)
            or seconds / float(job_duration_s) < _OPT106_MIN_JOB_SHARE):
        return None
    return {
        "fix_key": "runtime-ts-transpilation",
        "unit_label": (f"the runtime TypeScript loader accounts for "
                       f"{seconds:g}s of profiled self time"),
        "magnitude": {"label": "profiled runtime TypeScript loader self time",
                      "value": round(seconds, 2), "unit": "s"},
        "deeper": [],
        "evidence": [command, match.group(0)],
        "search": ["--loader", "--import", "CI_SPEEDUP_RUNTIME_TS_PROFILE_V1"],
        "loader": match.group("loader").lower(),
        "profile_s": round(seconds, 2),
        "profile_artifact": match.group("profile"),
        "profile_sha256": match.group("sha256").lower(),
    }


_VITEST_PHASE_TIME = r"([0-9]+(?:\.[0-9]+)?)(ms|s|m)"


def _vitest_duration(line: str) -> dict[str, float | None] | None:
    phase = _VITEST_PHASE_TIME
    pattern = (
        rf"\bDuration +{phase} \(transform {phase}, setup {phase}, (?:import|collect) {phase}, "
        rf"tests {phase}"
        rf"(?:, environment {phase}(?:, [a-z]+ {phase})*\))?"
    )
    match = re.search(pattern, line)
    if not match:
        return None
    names = ("duration", "transform", "setup", "import", "tests", "environment")
    parts = iter(match.groups())
    scale = {"ms": 0.001, "s": 1.0, "m": 60.0}
    return {name: float(value) * scale[unit] if value is not None else None
            for name, (value, unit) in zip(names, zip(parts, parts))}


def _pytest_startup_split(text: str,
                          lines: list[str]) -> tuple[dict[str, Any] | None, bool]:
    from pytest_startup import split

    return split(text, lines, _cache_path_stamp)


def _pytest_withheld_leaf(
        pytest_split: tuple[dict[str, Any] | None, bool]) -> dict[str, Any] | None:
    measured, recognized = pytest_split
    if measured is not None or not recognized:
        return None
    return {
        "fix_key": "pytest-startup-bound",
        "unit_label": "OPT78 withheld: the pytest session or collection boundary "
                      "could not be read with timestamps from the measured test step",
        "deeper": [],
    }


def _pytest_startup_leaf(pytest_split: tuple[dict[str, Any] | None, bool],
                         iso: dict[str, Any] | None) -> dict[str, Any] | None:
    from pytest_startup import OPT78_STARTUP_FLOOR_S

    measured = pytest_split[0]
    if measured is None:
        return None
    startup, tests = measured["startup"], measured["tests"]
    if startup <= OPT78_STARTUP_FLOOR_S or startup <= tests:
        return None
    notes = _as_dict((iso or {}).get("pytest")).get("notes") or []
    return {
        "fix_key": "pytest-startup-collection",
        "unit_label": f"pytest startup and collection observed at {startup:.1f}s, "
                      f"followed by {tests:.1f}s of tests",
        "evidence": measured["evidence"],
        "config_fact": "Pytest config clues: " + " · ".join(notes) if notes else "",
        "magnitude": {"label": "pytest startup and collection", "value": round(startup, 1),
                      "unit": "s"},
        "deeper": [{"rows": [("startup and collection", startup, None),
                              ("run the tests", tests, None)],
                     "blocker_note": "Observed startup is an uncredited ceiling on any saving.",
                     "pct_of": "sum"}],
    }


def _parse_log(text: str,
               iso: dict[str, Any] | None = None,
               cache_path_sample: dict[str, Any] | None = None,
               job_duration_s: float | None = None,
               dominant_category: str | None = None) -> dict[str, Any] | None:
    cache_leaf = _cache_path_leaf(cache_path_sample)
    if cache_leaf is not None:
        return cache_leaf
    lines = _clean_log(text)
    joined = "\n".join(lines)

    runtime_ts_loader = _runtime_ts_loader_leaf(lines, job_duration_s)
    if runtime_ts_loader is not None:
        return runtime_ts_loader

    files = [(i, m.group(1), float(m.group(3)) / 1000.0)
             for i, l in enumerate(lines)
             if (m := re.search(r"[✓✗❯]\s+(\S+\.(?:test|spec)\.[tj]sx?)\s+\((\d+)"
                                r"\s+tests?[^)]*\)\s+([\d.]+)ms", l))]
    migs = [(i, float(m.group(1)) / 1000.0) for i, l in enumerate(lines)
            if (m := re.search(r"Total Migration Time:\s*([\d.]+)ms", l))]
    mper = 0.0
    prev_idx = slow_idx = -1
    slow_name, slow_secs = "", 0.0
    if files and migs:
        files.sort(key=lambda f: -f[2])  # slowest first
        slow_idx, slow_name, slow_secs = files[0]
        prev_idx = max((i for i, _n, _s in files if i < slow_idx), default=-1)
        own_migs = [s for i, s in migs if prev_idx < i <= slow_idx]
        cand = max(own_migs) if own_migs else 0.0
        if cand >= 60 and not (slow_secs and cand / slow_secs < 0.15):
            mper = cand
    if mper:
        tests = max(slow_secs - mper, 0.0)
        sect = [l.strip() for i, l in enumerate(lines) if prev_idx < i <= slow_idx]
        ev = [l for l in sect if "MIGRATIONS completed successfully" in l][:2]
        ev += [l for l in sect if "Total Migration Time:" in l
               and (m := re.search(r"([\d.]+)ms", l)) and float(m.group(1)) > 60_000][:2]
        return {
            "fix_key": "prisma-migrate-once",
            "unit_label": f"{len(files)} test files run in parallel "
                          "(you wait for the slowest)",
            "evidence": ev,
            "search": [slow_name, "Total Migration Time:"],
            "magnitude": {"label": "DB-migration share of the slowest test file",
                          "value": round(100 * mper / slow_secs, 2) if slow_secs else 0.0,
                          "unit": "%"},
            "deeper": [
                {"rows": [(n, s, None) for _i, n, s in files], "blocker_note": "",
                 "pct_of": "max"},
                {"header": f"Level 4 — inside `{slow_name}`: migrations vs test work "
                           "(these run in sequence)",
                 "rows": [("DB migrations  (re-run per test group)", mper, None),
                          ("actual test work", tests, None)],
                 "blocker_note": "BIGGEST LEVER (serial - runs before the tests)",
                 "pct_of": "sum"},
            ],
        }

    pkgs: list[tuple[str, float]] = []
    cur: str | None = None
    tr = im = te = 0.0
    for l in lines:
        if (mr := re.search(r"RUN  v\S+ .*/packages/([\w.-]+)", l)):
            cur = mr.group(1)
        if (md := _vitest_duration(l)):
            tr += md["transform"]; im += md["import"]; te += md["tests"]
            pkgs.append((cur or "?", md["duration"]))
            cur = None
    istanbul = "coverage.provider=istanbul" in joined or "coverage-istanbul" in joined
    compile_load = tr + im
    if pkgs and istanbul:
        pkgs.sort(key=lambda p: -p[1])
        rows = [(n, s, None) for n, s in pkgs[:7]]
        if len(pkgs) > 7:
            rows.append((f"…{len(pkgs) - 7} more packages", None, ""))
        total = compile_load + te
        ev = [l.strip() for l in lines if "coverage.provider=istanbul" in l][:1]
        ev += [l.strip() for l in lines if "Coverage enabled with istanbul" in l][:1]
        ev += [l.strip() for l in lines
               if re.search(r"Duration .*transform .*import .*tests", l)][:2]
        return {
            "fix_key": "vitest-v8-coverage",
            "unit_label": f"{len(pkgs)} packages ran vitest+istanbul coverage this run "
                          "(others were turbo-cached; slowest shown)",
            "evidence": ev,
            "search": [pkgs[0][0], "Coverage enabled with istanbul"],
            "magnitude": {"label": "compile+instrument share of test work",
                          "value": round(100 * compile_load / total, 2) if total else 0.0,
                          "unit": "%"},
            "deeper": [
                {"rows": rows, "blocker_note": "", "pct_of": "max"},
                {"header": "Level 4 — the step's wall split by each phase's share of "
                           "the packages' SUMMED worker time (transform/import exceed "
                           "wall because files run on parallel threads, so these "
                           "seconds are the wall apportioned by share, not measured "
                           "directly)",
                 "rows": [("transform + import (compile/instrument/load)", compile_load,
                           None),
                          ("actual test assertions", te, None)],
                 "blocker_note": "BIGGEST MEASURED PHASE - compile/instrument/load "
                                 "dominates the summed worker time in this run",
                 "pct_of": "sum", "scale_to_step": True},
            ],
        }

    vd = sorted(
        ((m["duration"], m["transform"], m["import"], m["tests"], i)
         for i, line in enumerate(lines) if (m := _vitest_duration(line))),
        key=lambda x: -x[0])
    from pytest_startup import OPT78_STARTUP_FLOOR_S

    if vd and not istanbul:
        wall, tr, im, te, d_idx = vd[0]
        if (im + tr) > te and im > OPT78_STARTUP_FLOOR_S and te > 0:
            total = tr + im + te
            _iso_ok, _iso_line = _isolation_lever_available(iso, joined)
            ev = [lines[d_idx].strip()]
            config_fact = (_iso_line if _iso_ok else
                           "OPT78 withheld: " + _iso_line)
            prev_d = max((j for _w, _t, _i, _e, j in vd if j < d_idx), default=-1)
            own_run = max((j for j in range(d_idx - 1, -1, -1)
                           if re.search(r"(?:^|\s)RUN\s+v?\d", lines[j])), default=-1)
            floor = max(prev_d, own_run)
            tf = next((lines[j].strip() for j in range(d_idx - 1, floor, -1)
                       if re.search(r"Test Files +\d+ (?:passed|failed|skipped)\b",
                                    lines[j])), None)
            if tf:
                ev.append(tf)
            if _iso_ok:
                fix_key = "vitest-isolate-pool"
                note = ("BIGGEST LEVER (OPT78, HIGH RISK) - caused by per-file "
                        "isolation re-importing the app for each test file")
            else:
                fix_key = "vitest-import-bound"
                note = ("BIGGEST SHARE - loading the module graph; the isolation "
                        f"lever (OPT78) was withheld: {_iso_line}")
            return {
                "fix_key": fix_key,
                "unit_label": f"the slowest vitest project ({_clock(wall)} wall) - "
                              "where that wall goes (import vs tests vs transform)",
                "evidence": ev,
                "config_fact": config_fact,
                "search": ["Test Files ", "(transform "],
                "magnitude": {"label": "import share of the vitest run",
                              "value": round(100 * im / total, 2) if total else 0.0,
                              "unit": "%"},
                "deeper": [
                    {"rows": [("import (load module graph per file)", im, None),
                              ("tests (run assertions)", te, None),
                              ("transform (compile)", tr, None)],
                     "blocker_note": note,
                     "pct_of": "sum", "scale_to_secs": wall},
                ],
            }

    if vd and not istanbul:
        d_order = sorted(j for *_x, j in vd)
        css_idx = [i for i, l in enumerate(lines) if _JSDOM_CSS_PARSE_ERROR.match(l)]
        banners = [i for i, l in enumerate(lines) if re.search(r"(?:^|\s)RUN\s+v?\d", l)]
        best = None
        for pos, d_idx in enumerate(d_order):
            floor = max([d_order[pos - 1] if pos else -1,
                         *(b for b in banners if b < d_idx)])
            run_css = [i for i in css_idx if floor < i < d_idx]
            m = _vitest_duration(lines[d_idx])
            env = m["environment"] or 0.0
            if (len(run_css) >= _CSS_PARSE_MIN_ERRORS
                    and m["duration"] >= _CSS_PARSE_MIN_WALL_S
                    and m["tests"] > 0
                    and m["tests"] >= max(m["transform"], m["setup"], m["import"], env)
                    and (best is None or m["duration"] > best[0]["duration"])):
                best = (m, d_idx, run_css, floor)
        if best is not None:
            m, d_idx, run_css, floor = best
            wall = m["duration"]
            env = m["environment"] or 0.0
            ev = [lines[d_idx].strip(), lines[run_css[0]].strip()]
            tf = next((lines[j].strip() for j in range(d_idx - 1, floor, -1)
                       if re.search(r"Test Files +\d+ (?:passed|failed|skipped)\b",
                                    lines[j])), None)
            if tf:
                ev.append(tf)
            rows = [("tests (jsdom parses HTML and CSS here)", m["tests"], None)]
            if env:
                rows.append(("environment (DOM setup)", env, None))
            rows += [("import (load module graph per file)", m["import"], None),
                     ("transform (compile)", m["transform"], None)]
            return {
                "fix_key": "vitest-jsdom-css-parse",
                "unit_label": f"the slowest CSS-parse-flooded vitest run "
                              f"({_clock(wall)} wall, {len(run_css)} "
                              "`Could not parse CSS stylesheet` errors)",
                "evidence": ev,
                "search": ["Could not parse CSS stylesheet", "(transform "],
                "magnitude": {"label": "wall of the CSS-parse-flooded vitest run "
                                       "(upper bound)",
                              "value": round(wall, 2), "unit": "s"},
                "deeper": [
                    {"rows": rows,
                     "blocker_note": (f"{len(run_css)} jsdom `Could not parse CSS "
                                      "stylesheet` errors in this run; jsdom does "
                                      "not time CSS parsing apart from the tests"),
                     "pct_of": "sum", "scale_to_secs": wall},
                ],
            }

    pytest_split = _pytest_startup_split(text, lines)
    pytest_leaf = _pytest_startup_leaf(pytest_split, iso)
    if pytest_leaf is not None:
        return pytest_leaf

    pw = re.findall(r"playwright test (\S+\.spec\.[tj]sx?)", joined)
    if len(pw) >= 2:
        ev = [l.strip() for l in lines
              if re.search(r"playwright test \S+\.spec\.[tj]sx?", l)][:4]
        return {"fix_key": "playwright-parallel", "unit_label": "", "deeper": [],
                "magnitude": None, "evidence": ev, "search": ["playwright test"]}

    _sec = _install_build_section(lines)
    if _sec is not None:
        _cmd, _s, _e, _hit, _total, _secs, _cidx = _sec
        _pm = _INSTALL_STEP_RE.search(_cmd).group(1)
        _rebuilt = _total - _hit
        ev = [lines[_s].strip()]
        ev += [lines[_i].strip() for _i in range(_s, _e)
               if _LIFECYCLE_MARK_RE.search(lines[_i])][:1]
        ev += [lines[_i].strip() for _i in range(max(_s, _cidx - 1), min(_e, _cidx + 4))
               if re.match(r"\s*(Tasks|Cached|Time):\s", lines[_i])][:3]
        note = (f"{_clock(_secs)} of turbo build runs INSIDE `{_pm} install` via a "
                f"lifecycle script ({_hit}/{_total} packages cached) - build work runs "
                "during dependency install")
        return {
            "fix_key": "install-lifecycle-build",
            "unit_label": f"dependency install runs a build via a lifecycle script - "
                          f"{_clock(_secs)} of build inside `{_pm} install`",
            "magnitude": {"label": "build run by lifecycle scripts during dependency install",
                          "value": round(_secs, 1), "unit": "s"},
            "deeper": [
                {"rows": [("lifecycle build (inside install)", _secs, _clock(_secs)),
                          ("restored from cache", _hit, str(_hit)),
                          ("rebuilt packages", _rebuilt, str(_rebuilt))],
                 "blocker_note": note, "pct_of": None},
            ],
            "evidence": ev,
            "search": ["prepare", "Cached:", "--ignore-scripts"],
        }

    turbo_blocks: list[tuple[int, int, float | None, int]] = []
    for _i, _l in enumerate(lines):
        _m = re.search(r"Cached:\s+(\d+) cached, (\d+) total", _l)
        if not _m:
            continue
        _secs: float | None = None
        for _nxt in lines[_i + 1:_i + 4]:               # the block's own `Time:` line
            _tm = re.search(r"\bTime:\s+(\S+)", _nxt)
            if _tm:
                _secs = _turbo_time_secs(_tm.group(1))
                break
        turbo_blocks.append((int(_m.group(1)), int(_m.group(2)), _secs, _i))
    summaries = [(h, t) for h, t, _s, _idx in turbo_blocks]
    remote_off = "Remote caching disabled" in joined
    activity = (joined.count("cache miss, executing")
                + joined.count("cache bypass, force executing"))
    chosen_idx: int | None = None
    if turbo_blocks:
        timed = [b for b in turbo_blocks if b[2] is not None]
        hit, total, _secs, chosen_idx = (
            max(timed, key=lambda b: b[2])              # the slowest (gating) invocation
            if timed else
            max(turbo_blocks, key=lambda b: b[1] - b[0]))  # fallback: most rebuilt
    else:
        hit, total = 0, activity
    rebuilt = total - hit

    def _turbo_ev() -> list[str]:
        ev = [l.strip() for l in lines if "Remote caching disabled" in l][:1]
        ev += [l.strip() for l in lines if "cache miss, executing" in l
               or "cache bypass, force executing" in l][:3]
        if chosen_idx is not None:
            ev += [l.strip() for l in lines[max(0, chosen_idx - 1):chosen_idx + 4]
                   if re.match(r"\s*(Tasks|Cached|Time):\s", l)][:3]
        else:
            ev += [l.strip() for l in lines
                   if re.match(r"\s*(Tasks|Cached|Time):\s", l)][:3]
        return ev

    if hit == 0 and rebuilt >= 2 and (remote_off or activity > 5):
        note = f"{hit}/{total} cached" + (" · Remote caching DISABLED" if remote_off
                                          else "") + " - BIGGEST LEVER"
        return {
            "fix_key": "turbo-remote-cache",
            "unit_label": f"turbo builds {total} packages - cache status",
            "magnitude": {"label": "packages rebuilt from scratch (cache-miss)",
                          "value": round(100 * rebuilt / total, 2) if total else 0.0,
                          "unit": "%"},
            "deeper": [
                {"rows": [("rebuilt (cache miss)", rebuilt, str(rebuilt)),
                          ("restored from cache", hit, str(hit))],
                 "blocker_note": note, "pct_of": "sum"},
            ],
            "evidence": _turbo_ev(),
            "search": ["cache miss, executing", "cache bypass, force executing", "Cached:"],
        }
    if summaries and hit > 0 and rebuilt > 0:
        miss_pct = (100 * rebuilt / total) if total else 0.0
        if miss_pct >= _PARTIAL_MISS_FLOOR_PCT:
            note = (f"{hit}/{total} cached - {miss_pct:.0f}% rebuilt despite caching ON "
                    "(cache-key churn?) - BIGGEST LEVER")
            return {
                "fix_key": "turbo-partial-cache",
                "unit_label": f"turbo builds {total} packages - {hit} cached, "
                              f"{rebuilt} rebuilt",
                "magnitude": {"label": "packages rebuilt despite caching ON (cache-miss)",
                              "value": round(miss_pct, 2), "unit": "%"},
                "deeper": [
                    {"rows": [("rebuilt (cache miss)", rebuilt, str(rebuilt)),
                              ("restored from cache", hit, str(hit))],
                     "blocker_note": note, "pct_of": "sum"},
                ],
                "evidence": _turbo_ev(),
                "search": ["cache miss, executing", "Cached:"],
            }

    emulated_leaf = _emulated_image_compile_leaf(lines)
    if emulated_leaf is not None:
        return emulated_leaf

    buildx_cmd = bool(re.search(r"docker buildx build\b", joined)
                      or re.search(r"build-push-action", joined))
    cache_restore = bool(re.search(r"--cache-from\b", joined)
                         or re.search(r"^\s*cache-from:\s*\S", joined, re.MULTILINE))
    cache_export = bool(re.search(r"--cache-to\b", joined)
                        or re.search(r"^\s*cache-to:\s*\S", joined, re.MULTILINE))
    if buildx_cmd and not cache_restore:
        done_s: dict[str, float] = {}
        for n, s in re.findall(r"#(\d+) DONE ([\d.]+)s", joined):
            try:
                done_s[n] = float(s)
            except ValueError:
                continue
        work_headers = re.findall(
            r"#(\d+) \[([^\]]+)\] (RUN|FROM|COPY|ADD) (.*)", joined)
        work_steps = [(done_s[n], stage.strip(), kind, n)
                      for n, stage, kind, _rest in work_headers if done_s.get(n)]
        unpaired = sum(1 for n, _stage, _kind, _rest in work_headers if not done_s.get(n))
        cached = len(re.findall(r"^\s*#\d+ CACHED\b", joined, re.MULTILINE))
        cold_wall = sum(secs for secs, _stage, _kind, _n in work_steps)
        if (cached == 0 and len(work_steps) >= _BUILDX_MIN_WORK_STEPS
                and cold_wall >= _BUILDX_COLD_WALL_FLOOR_S):
            work_steps.sort(key=lambda w: -w[0])
            slow_secs, slow_stage, slow_kind, slow_n = work_steps[0]
            slow_header_pos = next(
                (i for i, (n, _stage, _kind, _rest) in enumerate(work_headers)
                 if n == slow_n), len(work_headers))
            slow_rest = next((rest for n, _stage, _kind, rest in work_headers
                              if n == slow_n), "")
            slow_stage_base = slow_stage.split()[0] if slow_stage else ""
            whole_context_before_slowest = any(
                i < slow_header_pos and kind in {"COPY", "ADD"}
                and stage.split()[0] == slow_stage_base
                and re.search(r"(?:^|\s)\.\s+\.\s*$", rest.strip())
                for i, (_n, stage, kind, rest) in enumerate(work_headers)
            ) and slow_kind == "RUN" and bool(_BUILDX_COMPILE_OPERATION_RE.search(slow_rest))
            ev = [l.strip() for l in lines
                  if re.search(r"docker buildx build\b", l)][:1]
            ev += [l.strip() for l in lines
                   if re.search(rf"#{slow_n} \[[^\]]+\] (RUN|FROM|COPY|ADD) ", l)][:1]
            ev += [l.strip() for l in lines
                   if re.search(rf"#{slow_n} DONE [\d.]+s", l)][:1]
            ev += [l.strip() for l in lines
                   if re.search(r"#\d+ DONE [\d.]+s", l) and l.strip() not in ev][-2:]
            if unpaired:
                ev.append(f"⚠ {unpaired} build layer(s) had no DONE line (truncated/"
                          "mangled log) - cold wall may be undercounted")
            rows = [(f"{stage}  ({kind.lower()})", secs, None)
                    for secs, stage, kind, _n in work_steps[:6]]
            if len(work_steps) > 6:
                tail = sum(secs for secs, _s, _k, _n in work_steps[6:])
                rows.append((f"…{len(work_steps) - 6} more cold layers", tail, None))
            leaf = {
                "fix_key": "buildx-no-cache",
                "unit_label": f"docker buildx rebuilds {len(work_steps)} layers from "
                              "scratch every run "
                              + ("- cache is EXPORTED (`--cache-to`) but never imported "
                                 "(`--cache-from`), so nothing restores"
                                 if cache_export else
                                 "(no persistent cache - all cold)"),
                "magnitude": {"label": "slowest cold layer's share of the cold-build wall",
                              "value": round(100 * slow_secs / cold_wall, 2)
                              if cold_wall else 0.0, "unit": "%"},
                "deeper": [
                    {"rows": rows,
                     "blocker_note": f"{slow_stage} is {round(100 * slow_secs / cold_wall)}% "
                                     "of the cold build - BIGGEST LEVER",
                     "pct_of": "sum"},
                ],
                "evidence": ev,
                "search": ["docker buildx build", "DONE", "--mount=type=cache"],
            }
            if whole_context_before_slowest:
                leaf["whole_context_before_slowest"] = True
            return leaf

    xdist_installed = bool(re.search(r"\bxdist-\d", joined)
                           or re.search(r"\bpytest-xdist\b", joined))
    xdist_active = bool(
        re.search(r"\[gw\d+\]", joined)
        or re.search(r"\bcreated:\s*\d+/\d+\s+workers?\b", joined)
        or re.search(r"(?m)^\s*\d+\s+workers?\s+\[\d+\s+item", joined)
        or re.search(r"(?m)^.*\bpytest\b.*\s-n[ =]?(?:auto|\d+)\b", joined)
        or re.search(r"(?m)^.*\bpytest\b.*--numprocesses\b", joined))
    if xdist_installed and not xdist_active:
        m_items = re.search(r"collected (\d+) items?", joined)
        m_sum = re.search(r"(\d+) passed[^\n]*? in ([\d.]+)s", joined)
        if m_items and m_sum:
            n_items, wall = int(m_items.group(1)), float(m_sum.group(2))
            if n_items >= _PYTEST_MIN_ITEMS and wall >= _PYTEST_SERIAL_WALL_FLOOR_S:
                ev = [l.strip() for l in lines if re.search(r"\bxdist-\d", l)][:1]
                ev += [l.strip() for l in lines
                       if re.search(r"collected \d+ items?", l)][:1]
                ev += [l.strip() for l in lines
                       if re.search(r"\d+ passed[^\n]*? in [\d.]+s", l)][:1]
                return {"fix_key": "pytest-no-xdist", "unit_label": "", "deeper": [],
                        "magnitude": None, "evidence": ev,
                        "search": ["xdist", "collected", "passed", "-n auto"]}

    def _cached(tail: str) -> bool:
        return bool(re.search(r"--cache(?![\w-])", tail))
    hits = [(l, m.group(1)) for l in lines if (m := _ESLINT_CMD.search(l))]
    uncached = [l for l, tail in hits
                if not _cached(tail) and not tail.rstrip().endswith("\\")]
    if uncached:
        return {"fix_key": "eslint-no-cache", "unit_label": "", "deeper": [],
                "magnitude": None, "evidence": [l.strip() for l in uncached[:2]],
                "search": ["eslint", "--cache", ".eslintcache"]}

    duplicate_work = _within_job_duplicate_leaf(lines)
    if duplicate_work is not None:
        return duplicate_work

    cargo_groups = [
        (command, lines[start + 1:end])
        for command, start, end in _log_step_sections(lines)
    ]

    def _cargo_repo_path(path: str) -> bool:
        normalized = path.replace("\\", "/")
        if normalized.startswith(("./", "../", "/repo/", "/workspace/",
                                  "/github/workspace/")):
            return True
        return bool(re.search(
            r"/(?:work|_work|a)/([^/]+)/\1(?:/|$)", normalized, re.IGNORECASE))

    def _cargo_command_context(command: str) -> tuple[str, ...] | None:
        try:
            tokens = shlex.split(command)
        except ValueError:
            return None
        if any(token in {";", "&&", "||", "|"} for token in tokens):
            return None
        cargo_index = next((index for index, token in enumerate(tokens)
                            if token == "cargo" or token.endswith("/cargo")), None)
        if cargo_index is None:
            return None
        prefix = tokens[:cargo_index]
        if any(token not in {"env", "command"} and "=" not in token
               for token in prefix):
            return None
        environment = sorted(
            token for token in prefix
            if re.match(
                r"^(?:CARGO_TARGET_DIR|CARGO_BUILD_TARGET|RUSTFLAGS|"
                r"CARGO_ENCODED_RUSTFLAGS|RUSTC|RUSTC_WRAPPER|"
                r"RUSTC_WORKSPACE_WRAPPER)=", token))
        tail = tokens[cargo_index + 1:]
        toolchain = tail.pop(0) if tail and tail[0].startswith("+") else ""
        if not tail or tail[0] not in {"test", "build", "check", "clippy"}:
            return None
        subcommand = tail.pop(0)
        valued = {
            "--target", "--target-dir", "--features", "--profile", "--test",
            "--bench", "--bin", "--example", "--config", "--manifest-path",
        }
        switches = {
            "--all-features", "--no-default-features", "--lib", "--bins",
            "--tests", "--benches", "--examples", "--all-targets",
        }
        context: list[str] = [f"toolchain={toolchain}", f"subcommand={subcommand}",
                              *environment]
        index = 0
        while index < len(tail):
            token = tail[index]
            option, separator, inline = token.partition("=")
            if option in valued:
                if separator:
                    value = inline
                elif index + 1 < len(tail):
                    index += 1
                    value = tail[index]
                else:
                    return None
                if option == "--features":
                    value = ",".join(sorted(part for part in re.split(r"[,\s]+", value)
                                             if part))
                context.append(f"{option}={value}")
            elif token in switches:
                context.append(token)
            index += 1
        return tuple(sorted(context))

    def _cargo_selected_packages(command: str) -> set[str] | None:
        try:
            tokens = shlex.split(command)
        except ValueError:
            return None
        cargo_index = next((index for index, token in enumerate(tokens)
                            if token == "cargo" or token.endswith("/cargo")), None)
        if cargo_index is None:
            return None
        selected: set[str] = set()
        tail = tokens[cargo_index + 1:]
        index = 0
        while index < len(tail):
            token = tail[index]
            if token == "--":
                break
            option, separator, inline = token.partition("=")
            if option in {"-p", "--package"}:
                if separator:
                    value = inline
                elif index + 1 < len(tail):
                    index += 1
                    value = tail[index]
                else:
                    return None
                if value:
                    selected.add(value.split("@", 1)[0])
            elif token.startswith("-p") and not token.startswith("--"):
                selected.add(token[2:].split("@", 1)[0])
            index += 1
        return selected or None

    def _cargo_package_selected(name: str, selectors: set[str]) -> bool:
        return any(fnmatch.fnmatchcase(name, selector) for selector in selectors)

    def _cargo_builds_test_harness(context: tuple[str, ...]) -> bool:
        return ("subcommand=test" in context
                or any(axis in {"--tests", "--benches", "--all-targets"}
                       or axis.startswith(("--test=", "--bench="))
                       for axis in context))

    def _cargo_group(group: tuple[str, list[str]]) -> dict[str, Any] | None:
        command, group_lines = group
        context = _cargo_command_context(command)
        if context is None:
            return None
        selected_packages = _cargo_selected_packages(command)
        crates: dict[tuple[str, str, str], str] = {}
        for group_line in group_lines:
            match = re.search(
                r"\bCompiling\s+(\S+)\s+v(\S+)\s+\(([^)]+)\)", group_line)
            if match is None:
                continue
            path = match.group(3)
            if (not _cargo_repo_path(path)
                    or re.search(r"(?:\.cargo/registry|registry/src|/git/checkouts/)",
                                 path, re.IGNORECASE)):
                continue
            key = (match.group(1), match.group(2), path)
            crates[key] = group_line.strip()
        finished = next((
            match for group_line in group_lines
            if (match := re.search(
                r"Finished\s+(?:`(?P<quoted>[^`]+)`\s+profile|"
                r"(?P<plain>dev|test|release|bench))\s+\[[^\]]+\]\s+"
                r"target\(s\)\s+in\s+(?P<duration>"
                r"(?:\d+(?:\.\d+)?\s*[hms]\s*)+)",
                group_line, re.IGNORECASE))
        ), None)
        if not crates or finished is None:
            return None
        parts = re.findall(r"(\d+(?:\.\d+)?)\s*([hms])",
                           finished.group("duration"), re.IGNORECASE)
        seconds = sum(float(value) * {"h": 3600, "m": 60, "s": 1}[unit.casefold()]
                      for value, unit in parts)
        return {"command": command, "context": context, "crates": crates,
                "selected_packages": selected_packages,
                "profile": (finished.group("quoted") or finished.group("plain")).casefold(),
                "seconds": seconds,
                "finished": next(line.strip() for line in group_lines
                                 if finished.group(0) in line)}

    compiled = [row for group in cargo_groups if (row := _cargo_group(group)) is not None]
    for later_index, later in enumerate(compiled[1:], 1):
        if later["selected_packages"] is None:
            continue
        for earlier in compiled[:later_index]:
            earlier_selected = earlier["selected_packages"] or set()
            later_crates = set(later["crates"])
            if _cargo_builds_test_harness(later["context"]):
                later_crates = {
                    key for key in later_crates
                    if (not _cargo_package_selected(key[0], later["selected_packages"])
                        or _cargo_package_selected(key[0], earlier_selected))
                }
            repeated = sorted(set(earlier["crates"]) & later_crates)
            if (not repeated or not later_crates <= set(earlier["crates"])
                    or earlier["profile"] != later["profile"]
                    or earlier["context"] != later["context"]):
                continue
            names = [key[0] for key in repeated]
            return {
                "fix_key": "cargo-double-compile",
                "unit_label": (f"{len(repeated)} local Cargo crate(s) compile again in a "
                               f"second `{later['profile']}`-profile step"),
                "magnitude": {"label": "second Cargo step wall (upper bound)",
                              "value": round(later["seconds"], 2), "unit": "s"},
                "deeper": [{
                    "rows": [(earlier["command"], earlier["seconds"], None),
                             (later["command"], later["seconds"], None)],
                    "blocker_note": (f"the second step recompiles {', '.join(names[:3])} "
                                     "with the same observable Cargo context; its full "
                                     "wall is only an upper bound"),
                    "pct_of": "sum",
                }],
                "evidence": [
                    f"Run {earlier['command']}",
                    earlier["crates"][repeated[0]],
                    f"Run {later['command']}",
                    later["crates"][repeated[0]],
                    later["finished"],
                ],
                "search": ["Compiling", "Finished", "--package", "--features"],
            }

    cargo_compile_s: float | None = None
    for l in lines:
        if match := re.search(
                r"Finished\s+(?:`[^`]+`\s+profile|[^\n]*?target\(s\))[^\n]*?\bin\s+"
                r"((?:\d+(?:\.\d+)?\s*[hms]\s*)+)", l, re.IGNORECASE):
            parts = re.findall(r"(\d+(?:\.\d+)?)\s*([hms])", match.group(1), re.IGNORECASE)
            scale = {"h": 3600.0, "m": 60.0, "s": 1.0}
            cargo_compile_s = sum(float(value) * scale[unit.lower()]
                                  for value, unit in parts)
            break
    cargo_bins: list[tuple[str, float]] = []
    cur_bin: str | None = None
    for l in lines:
        if (mh := re.search(r"^\s*Running\s+(.+?)\s+\(target/", l)):
            cur_bin = mh.group(1).strip()
        elif (md := re.search(r"^\s*Doc-tests\s+(\S+)", l)):
            cur_bin = f"Doc-tests {md.group(1)}"
        elif (mt := re.search(r"test result: ok\.\s+\d+ passed;.*?finished in "
                              r"([\d.]+)s", l)):
            secs = float(mt.group(1))
            if secs > 0:  # the `0 passed … 0.00s` empty-binary line is not real work
                cargo_bins.append((cur_bin or "?", secs))
            cur_bin = None
    if len(cargo_bins) >= _CARGO_MIN_BINARIES:
        cargo_total = sum(s for _n, s in cargo_bins)
        if cargo_total >= _CARGO_SERIAL_WALL_FLOOR_S:
            cargo_bins.sort(key=lambda b: -b[1])
            slow_name, slow_secs = cargo_bins[0]
            rows = [(n, s, None) for n, s in cargo_bins[:6]]
            if len(cargo_bins) > 6:
                tail = sum(s for _n, s in cargo_bins[6:])
                rows.append((f"…{len(cargo_bins) - 6} more test binaries", tail, None))
            ev = [l.strip() for l in lines
                  if re.search(r"^\s*Running\s+.+\(target/", l)][:1]
            ev += [l.strip() for l in lines
                   if re.search(r"test result: ok\..*finished in [\d.]+s", l)][:2]
            leaf = {
                "fix_key": "cargo-test-shard",
                "unit_label": f"{len(cargo_bins)} `cargo test` binaries run serially in "
                              "one job (slowest first)",
                "magnitude": {"label": "slowest test binary's share of the serial test wall",
                              "value": round(100 * slow_secs / cargo_total, 2)
                              if cargo_total else 0.0, "unit": "%"},
                "deeper": [
                    {"rows": rows,
                     "blocker_note": f"{_lbl(slow_name)} is "
                                     f"{round(100 * slow_secs / cargo_total)}% of the "
                                     "serial test wall - BIGGEST LEVER",
                     "pct_of": "sum"},
                ],
                "evidence": ev,
                "search": ["test result: ok.", "finished in", "Running"],
            }
            if cargo_compile_s is not None:
                leaf["pre_test_floor_s"] = round(cargo_compile_s, 2)
            return leaf

    bench_runs = [int(m.group(1)) for l in lines
                  if re.search(r"\bbench", l, re.IGNORECASE)
                  and (m := re.search(r"--(?:runs|iterations|samples|repeat)[ =](\d+)", l))]
    if bench_runs:
        n_runs = max(bench_runs)
        if n_runs >= _BENCH_RERUNS_FLOOR:
            ev = [l.strip() for l in lines
                  if re.search(r"\bbench", l, re.IGNORECASE)
                  and re.search(r"--(?:runs|iterations|samples|repeat)[ =]\d+", l)][:2]
            return {
                "fix_key": "benchmark-serial-reruns",
                "unit_label": f"the benchmark reruns its whole op suite {n_runs}x in "
                              "sequence (one cold run + warm reruns per op)",
                "magnitude": {"label": "serial reruns of every benchmarked op (--runs)",
                              "value": n_runs, "unit": "x"},
                "deeper": [],
                "evidence": ev,
                "search": ["--runs", "benchmark"],
            }

    android_modules = sorted({
        mm.group(1) for l in lines
        if (mm := re.match(r"> Task (:[\w.\-]+(?::[\w.\-]+)*):connected\w*AndroidTest\b", l))})
    gradle_wall = _gradle_build_secs(joined)
    if (len(android_modules) >= _ANDROID_MIN_MODULES and gradle_wall
            and gradle_wall >= _ANDROID_CONNECTED_WALL_FLOOR_S):
        ev = [l.strip() for l in lines if re.search(r"gradlew\b.*connected", l)][:1]
        ev += [l.strip() for l in lines
               if re.match(r"> Task :[\w.\-]+(?::[\w.\-]+)*:connected\w*AndroidTest\b", l)][:2]
        ev += [l.strip() for l in lines if "BUILD SUCCESSFUL in" in l][:1]
        return {
            "fix_key": "android-emulator-shard",
            "unit_label": f"{len(android_modules)} modules run instrumentation tests "
                          "serially on one emulator (no device-level parallelism)",
            "magnitude": None,
            "deeper": [],
            "evidence": ev,
            "search": ["connectedCheck", "connectedAndroidTest", "BUILD SUCCESSFUL in"],
        }

    jvm_test_modules = sorted({
        mm.group(1) for l in lines
        if (mm := re.match(r"> Task (:[\w.\-]+(?::[\w.\-]+)*):test(?:\w*UnitTest)?\b", l))})
    if (jvm_test_modules and not android_modules and gradle_wall
            and gradle_wall >= _GRADLE_TEST_WALL_FLOOR_S):
        ev = [l.strip() for l in lines if re.search(r"gradlew\b.*:test\b", l)][:1]
        ev += [l.strip() for l in lines
               if re.match(r"> Task :[\w.\-]+(?::[\w.\-]+)*:test(?:\w*UnitTest)?\b", l)][:2]
        ev += [l.strip() for l in lines if "BUILD SUCCESSFUL in" in l][:1]
        return {
            "fix_key": "gradle-test-parallelism",
            "unit_label": "the JVM test suite runs as serial, un-sharded Gradle `:test` "
                          "task(s) (no fork/shard parallelism)",
            "magnitude": None,
            "deeper": [],
            "evidence": ev,
            "search": [":test", "BUILD SUCCESSFUL in", "maxParallelForks"],
        }

    lighthouse_leaf = _lighthouse_audit_leaf(lines)
    if lighthouse_leaf is not None:
        return lighthouse_leaf
    dependency_state = _cache_state_of_log(text, "dependency-cache")
    vendored_build_leaf = _vendored_lib_build_leaf(text)
    dependency_hit_leaf = None
    if dependency_state:
        dependency_hit_leaf = {
            "fix_key": "dependency-cache",
            "unit_label": "dependency cache restore results",
            "magnitude": {"label": "dependency cache misses", "unit": "%",
                          "value": dependency_state["miss_pct"]},
            "deeper": [],
            "evidence": [line for line in lines if _DEPENDENCY_CACHE_MISS_RE.search(line)
                         or "Cache restored from key" in line][:3],
            "search": ["Cache not found for input keys", "cache is not found",
                       "Cache restored from key"],
        }
    if (dependency_state and dependency_state["miss_pct"] > 0
            and vendored_build_leaf is None):
        return dependency_hit_leaf
    startup_profiles = (
        (
            "pytest",
            re.compile(
                r"^\+\s+(?:(?:python(?:3(?:\.\d+)?)?)\s+-m\s+)?"
                r"pytest\s+(?P<id>.+?)\s*$",
                re.I,
            ),
            re.compile(r"^(?:collecting\b|collected\s+\d+\s+items?\b)", re.I),
            re.compile(
                r"^(?:=+\s*)?\d+\s+(?:passed|failed|errors?|skipped)\b"
                r".*\bin\s+\d",
                re.I,
            ),
            False,
            None,
            "test process",
            None,
            "per-invocation-startup",
        ),
        (
            "cargo test binary",
            re.compile(
                r"^Running\s+(?P<id>(?:unittests\s+\S+|tests/\S+))\s+"
                r"\([^)]*\)$",
                re.I,
            ),
            re.compile(r"^running\s+\d+\s+tests?\b", re.I),
            re.compile(r"^test result:\s+(?:ok|FAILED)\.", re.I),
            False,
            None,
            "test binary",
            None,
            "per-invocation-startup",
        ),
        (
            "verification script",
            re.compile(
                r"^Process started:\s*verification\s+(?P<id>\S.+?)\s*$", re.I),
            re.compile(r"^Checking verification:\s*(?P<id>\S.+?)\s*$", re.I),
            re.compile(
                r"^Verification (?:passed|failed):\s*(?P<id>\S.+?)\s*$", re.I),
            True,
            None,
            "verification process",
            None,
            "per-invocation-startup",
        ),
        (
            "tool",
            re.compile(r"^Tool process started:\s*(?P<owner>[\w.-]+)\s+"
                       r"category=(?P<category>build|scan)\s+"
                       r"item=(?P<id>\S+)\s*$", re.I),
            re.compile(r"^Tool ready:\s*(?P<owner>[\w.-]+)\s+"
                       r"category=(?P<category>build|scan)\s+"
                       r"item=(?P<id>\S+)\s*$", re.I),
            re.compile(r"^Tool process finished:\s*(?P<owner>[\w.-]+)\s+"
                       r"category=(?P<category>build|scan)\s+"
                       r"item=(?P<id>\S+)\s*$", re.I),
            True,
            "owner",
            "tool process",
            "category",
            "per-item-{category}-startup",
        ),
        (
            "worker-pool case",
            re.compile(r"^Worker pool started:\s*(?P<owner>[\w.-]+)\s+"
                       r"case=(?P<id>\S+)\s*$", re.I),
            re.compile(r"^Worker pool ready:\s*(?P<owner>[\w.-]+)\s+"
                       r"case=(?P<id>\S+)\s*$", re.I),
            re.compile(r"^Worker pool stopped:\s*(?P<owner>[\w.-]+)\s+"
                       r"case=(?P<id>\S+)\s*$", re.I),
            True,
            "owner",
            "worker pool",
            None,
            "per-case-worker-pool-startup",
        ),
    )
    timestamped: list[tuple[datetime, str, str]] = []
    for raw in text.splitlines():
        stamp, sep, message = raw.partition(" ")
        when = _cache_path_stamp(stamp)
        if sep and when is not None:
            timestamped.append((when, message.strip(), raw.strip()))

    isolation_re = re.compile(
        r"\b(?:crash[-_ ]isolation|fork[-_ ]per[-_ ]test|per[-_ ]case[-_ ]isolation|"
        r"isolate(?:d|ion)?[-_ ](?:case|process|worker))\b"
        r"|\bisolate\s*[:=]\s*true\b|(?<![\w-])--(?:isolate|forked)\b", re.I)
    per_image_re = re.compile(
        r"\b(?:trivy\s+image|grype\b|docker\s+scan|scan(?:ning)?[-_ ](?:an?[-_ ])?image|"
        r"container[-_ ]image[-_ ]scan)\b", re.I)
    if not isolation_re.search(joined):
        trace_line_re = re.compile(r"^(?:\+|>)\s*(?P<command>\S.*)$")
        command_rows: list[tuple[int, datetime, list[str], str]] = []
        for line_i, (when, message, raw) in enumerate(timestamped):
            command = trace_line_re.match(message)
            if command is None:
                continue
            try:
                argv = shlex.split(command.group("command"), posix=True)
            except ValueError:
                continue
            if (len(argv) < 2 or any(token in {"&&", "||", ";", "|"}
                                     for token in argv)):
                continue
            command_rows.append((line_i, when, argv, raw))
        by_prefix: dict[tuple[str, ...], list[tuple[int, datetime, str, str]]] = {}
        for line_i, when, argv, raw in command_rows:
            by_prefix.setdefault(tuple(argv[:-1]), []).append(
                (line_i, when, argv[-1], raw))
        candidates = [
            (prefix, rows) for prefix, rows in by_prefix.items()
            if len(rows) >= 10
            and len({target for _i, _when, target, _raw in rows}) == len(rows)
        ]
        if candidates:
            prefix, rows = max(candidates, key=lambda item: len(item[1]))
            command_text = " ".join(prefix)
            gaps = [(later[1] - earlier[1]).total_seconds()
                    for earlier, later in zip(rows, rows[1:])]
            startups: list[float] = []
            for pos, (line_i, started, _target, _raw) in enumerate(rows):
                next_i = rows[pos + 1][0] if pos + 1 < len(rows) else len(timestamped)
                first = next((when for when, message, _raw in
                              timestamped[line_i + 1:next_i]
                              if not trace_line_re.match(message)), None)
                if first is None or first < started:
                    break
                startups.append((first - started).total_seconds())
            if (gaps and all(gap > 0 for gap in gaps)
                    and len(startups) == len(rows)
                    and not re.search(r"\bpytest\b", command_text, re.I)
                    and not per_image_re.search(command_text)):
                iteration_median = _median(gaps)
                startup_median = _median(startups)
                count = len(rows)
                if (startup_median >= iteration_median * 0.5
                        and count * startup_median >= 20):
                    category = (dominant_category
                                if dominant_category in {"build", "scan"}
                                else "build" if re.search(
                                    r"\b(?:build|compile|package|bundle)\b", command_text, re.I)
                                else "scan" if re.search(
                                    r"\b(?:scan|lint|check|analy[sz]e)\b", command_text, re.I)
                                else None)
                    if category is not None:
                        cap_match = re.search(
                            r"\bbatch(?:[-_ ](?:size|cap))?\s*[:=]\s*(\d+)\b", joined,
                            re.I)
                        cap = int(cap_match.group(1)) if cap_match else None
                        removable = ((count - math.ceil(count / cap))
                                     if cap and cap > 0 else count - 1)
                        modeled = round(removable * startup_median, 2)
                        return {
                            "fix_key": f"per-item-{category}-startup",
                            "unit_label": (
                                f"{count} serial invocations repeat one command with a "
                                f"different final argument; median startup (trace to "
                                f"first output) is {startup_median:g}s of a "
                                f"{iteration_median:g}s interval"),
                            "magnitude": {
                                "label": "modeled repeated process ceiling",
                                "value": modeled,
                                "unit": "s",
                            },
                            "deeper": [],
                            "evidence": [rows[0][3], rows[1][3],
                                         f"{count} repeated invocations; median startup "
                                         f"{startup_median:g}s; median interval "
                                         f"{iteration_median:g}s"],
                            "search": [_fence_safe(command_text), "repeated invocation",
                                       "batch"],
                            "iteration_count": count,
                            "process_kind": "tool process",
                            "startup_median_s": round(startup_median, 2),
                            "iteration_median_s": round(iteration_median, 2),
                            "modeled_saving_s": modeled,
                            **({"batch_cap": cap} if cap else {}),
                        }

    pool_start_re = re.compile(
        r"^(?:Starting\s+worker\s+pool|Worker\s+pool\s+(?:starting|started))"
        r"(?:\s+(?P<owner>[\w.-]+))?\s+for\s+(?:test\s+)?case\s+(?P<id>\S+)\s*$",
        re.I)
    pool_ready_re = re.compile(
        r"^Worker\s+pool\s+ready(?:\s+(?P<owner>[\w.-]+))?\s+for\s+"
        r"(?:test\s+)?case\s+(?P<id>\S+)\s*$",
        re.I)
    pool_done_re = re.compile(
        r"^(?:(?:Closing|Stopping|Stopped)\s+worker\s+pool|"
        r"Worker\s+pool\s+(?:closed|stopped))(?:\s+(?P<owner>[\w.-]+))?\s+"
        r"for\s+(?:test\s+)?case\s+(?P<id>\S+)\s*$", re.I)
    if not isolation_re.search(joined):
        starts = [(i, when, m.group("owner") or "worker-pool", m.group("id"), raw)
                  for i, (when, message, raw) in enumerate(timestamped)
                  if (m := pool_start_re.match(message))]
        if (len(starts) >= 10 and len({row[3] for row in starts}) == len(starts)
                and len({row[2] for row in starts}) == 1):
            startups: list[float] = []
            iterations: list[float] = []
            measurements: list[tuple[str, str, str]] = []
            for pos, (line_i, started, owner, identity, boundary_raw) in enumerate(starts):
                next_i = starts[pos + 1][0] if pos + 1 < len(starts) else len(timestamped)
                window = timestamped[line_i + 1:next_i]
                ready = next(((when, raw) for when, message, raw in window
                              if ((m := pool_ready_re.match(message))
                                  and (m.group("owner") or "worker-pool") == owner
                                  and m.group("id") == identity)), None)
                done = next(((when, raw) for when, message, raw in window
                             if ((m := pool_done_re.match(message))
                                 and (m.group("owner") or "worker-pool") == owner
                                 and m.group("id") == identity)), None)
                if ready is None or done is None or not (started < ready[0] <= done[0]):
                    break
                startups.append((ready[0] - started).total_seconds())
                iterations.append((done[0] - started).total_seconds())
                measurements.append((boundary_raw, ready[1], done[1]))
            if len(measurements) == len(starts):
                startup_median = _median(startups)
                iteration_median = _median(iterations)
                count = len(iterations)
                if (startup_median >= iteration_median * 0.5
                        and count * startup_median >= 20):
                    modeled = round((count - 1) * startup_median, 2)
                    pool_fix_key = "per-case-worker-pool-startup"
                    return {
                        "fix_key": pool_fix_key,
                        "unit_label": (
                            f"{count} serial cases each start and close `{starts[0][2]}`; "
                            f"median pool startup is {startup_median:g}s"),
                        "magnitude": {"label": "modeled repeated pool startup ceiling",
                                      "value": modeled, "unit": "s"},
                        "deeper": [],
                        "evidence": [*measurements[0],
                                     f"{count} measured pool lifecycles; median startup "
                                     f"{startup_median:g}s"],
                        "search": ["worker pool", "startup", "final teardown"],
                        "iteration_count": count,
                        "process_kind": "worker pool",
                        "startup_median_s": round(startup_median, 2),
                        "iteration_median_s": round(iteration_median, 2),
                        "modeled_saving_s": modeled,
                    }
    startup_leaf: dict[str, Any] | None = None
    for (profile_name, boundary_re, work_re, done_re, bind_identity,
         owner_group, process_kind, category_group, fix_key_template) in startup_profiles:
        boundaries = [
            (line_i, when, match.group("id"),
             match.group(owner_group) if owner_group else None,
             match.group(category_group).lower() if category_group else None, raw)
            for line_i, (when, message, raw) in enumerate(timestamped)
            if (match := boundary_re.match(message))
        ]
        if len(boundaries) < 10 or len({row[2] for row in boundaries}) != len(boundaries):
            continue
        if owner_group and len({row[3] for row in boundaries}) != 1:
            continue
        if category_group and len({row[4] for row in boundaries}) != 1:
            continue
        startups: list[float] = []
        iterations: list[float] = []
        measurements: list[tuple[str, str, str]] = []
        work_messages: list[str] = []
        complete = True
        for pos, (line_i, started, identity, owner, category,
                  boundary_raw) in enumerate(boundaries):
            next_line = (boundaries[pos + 1][0]
                         if pos + 1 < len(boundaries) else len(timestamped))
            next_started = (boundaries[pos + 1][1]
                            if pos + 1 < len(boundaries) else None)
            window = timestamped[line_i + 1:next_line]
            work_row = next(((when, message, raw, match)
                             for when, message, raw in window
                             if (match := work_re.match(message))), None)
            done_row = next(((when, raw, match) for when, message, raw in window
                             if (match := done_re.match(message))), None)
            if work_row is None or done_row is None:
                complete = False
                break
            work, work_message, work_raw, work_match = work_row
            done, done_raw, done_match = done_row
            if (bind_identity
                    and (work_match.group("id") != identity
                         or done_match.group("id") != identity)):
                complete = False
                break
            if (owner_group
                    and (work_match.group(owner_group) != owner
                         or done_match.group(owner_group) != owner)):
                complete = False
                break
            if (category_group
                    and (work_match.group(category_group).lower() != category
                         or done_match.group(category_group).lower() != category)):
                complete = False
                break
            if (not (started < work <= done)
                    or (next_started is not None
                        and (next_started < started or done > next_started))):
                complete = False
                break
            startups.append((work - started).total_seconds())
            iterations.append((done - started).total_seconds())
            measurements.append((boundary_raw, work_raw, done_raw))
            work_messages.append(work_message)
        if not complete:
            continue
        startup_median = _median(startups)
        iteration_median = _median(iterations)
        count = len(iterations)
        if (startup_median < iteration_median * 0.5
                or count * startup_median < 20):
            continue
        modeled = round((count - 1) * startup_median, 2)
        collection_completion_only = all(
            re.match(r"^collected\s+\d+\s+items?\b", message, re.IGNORECASE)
            for message in work_messages
        )
        startup_leaf = {
            "fix_key": "per-invocation-startup",
            "unit_label": ((
                f"{count} serial {profile_name} iterations each launch a fresh "
                "process; collection completion is the first observable work marker, "
                "so removable startup is not separately measurable"
            ) if collection_completion_only else (
                f"{count} serial {profile_name} iterations each launch a fresh "
                f"process; median startup is {startup_median:g}s of a "
                f"{iteration_median:g}s iteration"
            )),
            "magnitude": (None if collection_completion_only else
                          {"label": "modeled repeated process startup",
                           "value": modeled, "unit": "s"}),
            "deeper": [],
            "evidence": [
                *measurements[0],
                (f"{count} measured intervals: median boundary-to-work "
                 f"{startup_median:g}s; median boundary-to-completion "
                 f"{iteration_median:g}s"),
            ],
            "search": ["process boundary", "startup", "run concurrently"],
            "iteration_count": count,
            "process_kind": process_kind,
            "startup_median_s": round(startup_median, 2),
            "iteration_median_s": round(iteration_median, 2),
            "modeled_saving_s": None if collection_completion_only else modeled,
        }
        resolved_fix_key = fix_key_template.format(category=category or "")
        if resolved_fix_key != startup_leaf["fix_key"]:
            startup_leaf["fix_key"] = resolved_fix_key
        break
    if startup_leaf is not None:
        return startup_leaf
    isolated_start = re.compile(
        r"^(?:START|RUN|BEGIN)\s+"
        r"(?P<node>(?P<file>\S+\.(?:py|[cm]?[jt]sx?))::\S+)$",
        re.IGNORECASE,
    )
    isolation_marker = re.compile(
        r"\b(?:(?:schema|database|db|prefix)(?:[_ -]?name)?\s*[:=]\s*"
        r"(?P<assigned>[A-Za-z0-9_.-]+)|"
        r"creat(?:e|es|ed|ing)\s+"
        r"(?P<created>(?:schema|database|db|prefix)[_.-][A-Za-z0-9_.-]+))",
        re.IGNORECASE,
    )
    stamped_tests: list[tuple[datetime, str, str, str]] = []
    for raw in text.splitlines():
        stamp, sep, message = raw.partition(" ")
        when = _cache_path_stamp(stamp)
        if sep and when is not None:
            stamped_tests.append((when, message.strip(), raw.strip(), stamp))
    isolated_test_leaf: dict[str, Any] | None = None
    starts = [(i, when, m.group("file"), m.group("node"), raw)
              for i, (when, message, raw, _stamp) in enumerate(stamped_tests)
              if (m := isolated_start.match(message))]
    if (len(starts) >= 4 and len({row[2] for row in starts}) == 1
            and len({row[3] for row in starts}) == len(starts)):
        durations: list[float] = []
        markers: list[str] = []
        evidence: list[str] = []
        complete = True
        for pos, (line_i, started, _file, node, raw) in enumerate(starts):
            next_line = starts[pos + 1][0] if pos + 1 < len(starts) else len(stamped_tests)
            next_started = starts[pos + 1][1] if pos + 1 < len(starts) else None
            window = stamped_tests[line_i + 1:next_line]
            completion = next(((offset, when) for offset, (when, message, _raw, _stamp)
                               in enumerate(window)
                               if re.match(r"^(?:PASS|OK|DONE)\s+" + re.escape(node) + r"$",
                                           message, re.IGNORECASE)), None)
            if completion is None:
                complete = False
                break
            completion_offset, ended = completion
            marker_window = window[:completion_offset]
            found = [(m.group("assigned") or m.group("created")).casefold()
                     for _when, message, _raw, _stamp in marker_window
                     if (m := isolation_marker.search(message))]
            if (ended <= started or (next_started is not None and ended > next_started)
                    or len(set(found)) != 1):
                complete = False
                break
            durations.append((ended - started).total_seconds())
            markers.append(found[0])
            if len(evidence) < 2:
                evidence.extend([raw, next(
                    row for _when, message, row, _stamp in marker_window
                    if isolation_marker.search(message)
                )])
        if complete and len(set(markers)) == len(markers) and min(durations) > 0:
            summed = sum(durations)
            span = (starts[-1][1] + timedelta(seconds=durations[-1])
                    - starts[0][1]).total_seconds()
            if (summed >= 120 and max(durations) <= min(durations) * 1.05
                    and span <= summed * 1.05 + 1):
                isolated_test_leaf = {
                    "fix_key": "test-isolated-serial",
                    "unit_label": f"{len(starts)} isolated tests in one file run "
                                  "strictly in sequence on a near-identical timer",
                    "magnitude": None,
                    "deeper": [],
                    "evidence": evidence[:4],
                    "search": ["schema", "concurrent", "shared state"],
                }
    pytest_done = re.compile(
        r"^(?P<node>(?P<file>\S+\.py)::\S+)\s+"
        r"(?:PASSED|OK)\b(?:\s+\[\s*\d+%\])?",
        re.IGNORECASE,
    )
    pytest_node = re.compile(
        r"^(?P<node>(?P<file>\S+\.py)::\S+?)(?:\s+.*)?$",
        re.IGNORECASE,
    )
    pytest_outcome = re.compile(
        r"^PASSED(?:\s+\[\s*\d+%\])?\s*$", re.IGNORECASE)
    pytest_command = re.compile(r"(?:^|\s)(?:python\s+-m\s+)?pytest\b.*(?:^|\s)-v\b",
                                re.IGNORECASE)
    completions = [
        (i, when, m.group("file"), m.group("node"), raw)
        for i, (when, message, raw, _stamp) in enumerate(stamped_tests)
        if (m := pytest_done.match(message))
    ]
    summary_failed = any(
        re.search(r"\b\d+\s+(?:failed|errors?)\b", message, re.IGNORECASE)
        for _when, message, _raw, _stamp in stamped_tests
    )
    passed_totals = [
        int(match.group(1))
        for _when, message, _raw, _stamp in stamped_tests
        if (match := re.search(r"\b(\d+)\s+passed\b", message, re.IGNORECASE))
    ]
    if not summary_failed and passed_totals:
        completed_nodes = {row[3] for row in completions}
        split_completions: list[tuple[int, datetime, str, str, str]] = []
        node_rows = [
            (i, when, m.group("file"), m.group("node"), raw)
            for i, (when, message, raw, _stamp) in enumerate(stamped_tests)
            if (m := pytest_node.match(message))
        ]
        for pos, (line_i, _started, test_file, node, node_raw) in enumerate(node_rows):
            if node in completed_nodes:
                continue
            stop = node_rows[pos + 1][0] if pos + 1 < len(node_rows) else len(stamped_tests)
            outcomes = [
                (i, when, raw) for i, (when, message, raw, _stamp)
                in enumerate(stamped_tests[line_i + 1:stop], start=line_i + 1)
                if pytest_outcome.match(message)
            ]
            outcome = outcomes[-1] if outcomes else None
            if outcome is not None:
                split_completions.append(
                    (outcome[0], outcome[1], test_file, node,
                     f"{node_raw} … {outcome[2]}")
                )
                completed_nodes.add(node)
        if max(passed_totals) >= len(completions) + len(split_completions):
            completions.extend(split_completions)
    completions.sort(key=lambda row: row[0])
    if (len(completions) >= 4
            and len({row[2] for row in completions}) == 1
            and len({row[3] for row in completions}) == len(completions)):
        command = next(
            ((i, when, raw) for i, (when, message, raw, _stamp)
             in enumerate(stamped_tests[:completions[0][0]])
             if pytest_command.search(message)),
            None,
        )
        interval_markers: list[str] = []
        if command is not None:
            previous_line = command[0]
            previous_when = command[1]
            for line_i, completed_when, _file, _node, _raw in completions:
                found = {
                    (match.group("assigned") or match.group("created")).casefold()
                    for marker_when, message, _marker_raw, _marker_stamp
                    in stamped_tests[previous_line + 1:line_i]
                    if previous_when <= marker_when <= completed_when
                    if (match := isolation_marker.search(message))
                }
                if len(found) != 1:
                    interval_markers = []
                    break
                interval_markers.append(next(iter(found)))
                previous_line = line_i
                previous_when = completed_when
        if (command is not None and len(interval_markers) == len(completions)
                and len(set(interval_markers)) == len(interval_markers)):
            boundaries = [command[1], *(row[1] for row in completions)]
            durations = [
                (boundaries[i + 1] - boundaries[i]).total_seconds()
                for i in range(len(completions))
            ]
            comparable = durations[1:]
            if (min(durations) > 0 and sum(comparable) >= 120
                    and max(comparable) <= min(comparable) * 1.05):
                isolated_test_leaf = {
                    "fix_key": "test-isolated-serial",
                    "unit_label": f"{len(completions)} isolated pytest tests in one file "
                                  "run strictly in sequence on a near-identical timer",
                    "magnitude": None,
                    "deeper": [],
                    "evidence": [command[2], completions[0][4], completions[-1][4]],
                    "search": ["pytest -v", "schema", "concurrent", "shared state"],
                    "test_count": len(completions),
                }

    vitest_done = re.compile(
        r"^[\s✓✔··]*"
        r"(?P<file>\S+\.(?:test|spec)\.[cm]?[jt]sx?)\s+>\s+(?P<title>.+?)\s+"
        r"(?P<duration>\d+(?:\.\d+)?)\s*(?P<unit>ms|s)\s*$",
        re.IGNORECASE,
    )
    vitest_rows: list[tuple[float, str, str, datetime, str]] = []
    for when, message, raw, _stamp in stamped_tests:
        match = vitest_done.match(message)
        if match is None:
            continue
        duration = float(match.group("duration"))
        if match.group("unit").casefold() == "ms":
            duration /= 1000.0
        test_name = match.group("title").rsplit(" > ", 1)[-1].strip()
        vitest_rows.append((duration, match.group("file"), raw, when, test_name))
    by_file: dict[str, list[tuple[float, str, datetime, str]]] = {}
    for duration, test_file, raw, when, test_name in vitest_rows:
        by_file.setdefault(test_file, []).append((duration, raw, when, test_name))
    source_isolation = (iso or {}).get("isolated_test_files") or {}
    for test_file, rows in by_file.items():
        markers = source_isolation.get(test_file.removeprefix("./")) or {}
        matched_markers = [markers.get(row[3]) for row in rows]
        if (any(marker is None for marker in matched_markers)
                or len(set(str(marker).casefold() for marker in matched_markers))
                != len(rows)):
            continue
        inferred_start = min(
            row[2] - timedelta(seconds=row[0]) for row in rows)
        measured_span = (
            max(row[2] for row in rows) - inferred_start).total_seconds()
        summed_runtime = sum(row[0] for row in rows)
        if not (summed_runtime * 0.95 <= measured_span <= summed_runtime * 1.2 + 1):
            continue
        completion_order = sorted(rows, key=lambda row: row[2])
        if any(
            current[2] - timedelta(seconds=current[0])
            < previous[2] - timedelta(seconds=1)
            for previous, current in zip(completion_order, completion_order[1:])
        ):
            continue
        ordered = sorted(rows, key=lambda row: row[0], reverse=True)
        cohort = ordered[:4]
        durations = [row[0] for row in cohort]
        if (len(cohort) == 4 and min(durations) > 0 and sum(durations) >= 120
                and max(durations) <= min(durations) * 1.05):
            isolated_test_leaf = {
                "fix_key": "test-isolated-serial",
                "unit_label": f"{len(cohort)} long isolated Vitest tests in one file "
                              "run strictly in sequence on a near-identical timer",
                "magnitude": None,
                "deeper": [],
                "evidence": [
                    f"source proof: {test_file} maps every logged test to a distinct "
                    "schema/prefix setup call",
                    *(row[1] for row in cohort[:2]),
                ],
                "search": [test_file, "describe.concurrent", "maxConcurrency"],
                "test_count": len(rows),
                "isolation_basis": "test source",
            }
    if isolated_test_leaf is not None:
        return isolated_test_leaf
    stamped: list[tuple[datetime, str, str]] = []
    for raw in text.splitlines():
        stamp, sep, message = raw.partition(" ")
        when = _cache_path_stamp(stamp)
        if sep and when is not None:
            stamped.append((when, message.strip(), raw.strip()))
    loop_command = re.compile(
        r"^(?:\+\s+)?(?P<command>(?:\./|/)?[\w./-]*(?:test|spec)[\w./-]*)"
        r"\s+(?P<file>(?:tests?|specs?)/\S+)$", re.IGNORECASE)
    starts = [(i, when, m.group("command"), m.group("file"), raw)
              for i, (when, message, raw) in enumerate(stamped)
              if (m := loop_command.match(message))]
    by_command: dict[str, list[tuple[int, datetime, str, str]]] = {}
    for i, when, command, test_file, raw in starts:
        by_command.setdefault(command, []).append((i, when, test_file, raw))
    for command_starts in by_command.values():
        if len(command_starts) < 10 or len({x[2] for x in command_starts}) < 10:
            continue
        intervals: list[tuple[datetime, datetime]] = []
        complete = True
        for pos, (line_i, started, test_file, _raw) in enumerate(command_starts):
            next_line = (command_starts[pos + 1][0]
                         if pos + 1 < len(command_starts) else len(stamped))
            ended = next((when for when, message, _line in stamped[line_i + 1:next_line]
                          if (test_file in message and re.search(
                              r"\b(?:done|complete(?:d)?|finish(?:ed)?|passed|ok)\b",
                              message, re.IGNORECASE))
                          or re.search(r"^real\s+\d", message, re.IGNORECASE)), None)
            if ended is None or ended <= started:
                complete = False
                break
            intervals.append((started, ended))
        if not complete:
            continue
        if any(intervals[i][1] > intervals[i + 1][0]
               for i in range(len(intervals) - 1)):
            continue
        summed = sum((ended - started).total_seconds() for started, ended in intervals)
        span = (intervals[-1][1] - intervals[0][0]).total_seconds()
        observed_span = (stamped[-1][0] - stamped[0][0]).total_seconds()
        if (summed <= 0 or span > summed * 1.10 + 2
                or observed_span > summed * 1.10 + 2):
            continue
        return {
            "fix_key": "test-loop-serial",
            "unit_label": f"{len(command_starts)} test files run serially through one "
                          "shell test runner",
            "magnitude": None,
            "deeper": [],
            "evidence": [x[3] for x in command_starts[:2]],
            "search": ["test loop", "parallel", "OPT88"],
        }
    if vendored_build_leaf is not None:
        return vendored_build_leaf
    workspace_queue = _bun_workspace_queue_leaf(text)
    if workspace_queue is not None:
        return workspace_queue
    pytest_withheld_leaf = _pytest_withheld_leaf(pytest_split)
    if pytest_withheld_leaf is not None:
        return pytest_withheld_leaf
    if dependency_hit_leaf is None and (guard := _registered_log_guard(lines, text)):
        return guard
    return dependency_hit_leaf


def _registered_log_guard(lines: list[str], text: str | None = None) -> dict[str, Any] | None:
    for pattern in _REGISTERED_PATTERNS.values():
        if pattern.log_guard is not None and (guard := pattern.log_guard(lines)):
            return guard
        if (text is not None and pattern.raw_log_guard is not None
                and (guard := pattern.raw_log_guard(text))):
            return guard
    return None



_OPT70_HISTORY_GUIDANCE = (
    "- When the job only lists changed files, try `fetch-depth: 2` and "
    "`git diff --no-renames --name-only HEAD^1 HEAD` on a `pull_request` that tests the default merge commit "
    "(no explicit `head.sha` checkout). Verify `git rev-list --parents -n 1 HEAD` lists exactly "
    "two parents. Keep both paths of a rename. Verify that the selector accepts an explicit "
    "pair of commits and nothing later needs "
    "older history. The PR must target the branch the selector compares against. A stacked PR "
    "compared against the default branch still needs the merge base. Before switching, "
    "compare both changed-file lists on several recent PRs, including a rename, a lockfile change, "
    "and a PR whose base branch has moved. If any condition fails or the lists disagree, "
    "use the merge-base path with blobless history (`filter: blob:none`). "
    "Fetch the PR head and target branch into comparison refs and resolve their `git merge-base`. "
    "Keep the existing checkout for tests, including GitHub's synthetic merge commit. "
    "Never switch the tested ref to get comparison history. "
    "The blob filter does not undo a shallow checkout. "
    "Alternatively, fetch both refs shallowly and use `git fetch --deepen=<n>` in steps. "
    "Use unfiltered `fetch-depth: 0` only as the full-history fallback. "
    "`fetch-depth: 1` alone can break changed-only selectors. "
    "If the fetch or merge-base resolution ultimately fails, fail the job or run the full "
    "suite; never select nothing."
)


_NO_WEAKENING_LINES = [
    "NEVER BUY SPEED BY CHECKING LESS",
    "- The commit that merges must still be verified by exactly what verifies",
    "  it today. Unless the finding above IS that reduction, do not: delete or",
    "  narrow matrix legs so fewer configurations are tested; add",
    "  `continue-on-error`, `|| true`, or any other exit-code suppression;",
    "  narrow or remove a required status check, or change a job so a required",
    "  check stops reporting; skip tests behind a path/branch filter that do",
    "  cover the change; or cut test counts, timeouts, or retries in a way",
    "  that weakens the signal rather than the cost.",
    "- Not running a check against a change it cannot fail on is NOT checking",
    "  less, and several catalog fixes work exactly that way: a `paths:` /",
    "  `paths-ignore:` filter, a draft or job-level `if:`, changed-scope test",
    "  selection. Those stay in bounds as long as the commit that merges is",
    "  still verified by every check its own change could fail - follow the",
    "  guardrail on the catalog recipe where this prompt links one, because",
    "  that is the half it exists to protect.",
    "- A pipeline that finishes sooner because it verifies less is a",
    "  regression, not a win. If that is the only way to make this faster, say",
    "  so and stop.",
]

_CONCURRENCY_ORDER_LINE = (
    "Concurrency order: First use OPT88 to measure and fill the existing job's idle "
    "cores; only then add shards or jobs. Before adding workers, confirm that they "
    "cannot interfere through a shared external server."
)
_SHARD_RUNNER_MINUTE_LINE = (
    "Runner-minute effect: With safe in-job concurrency, runner minutes go down because "
    "the same job finishes sooner. Extra shard jobs repeat checkout and setup and bill "
    "each job; N shards also add roughly (N−1) × the measured pre-test floor in runner "
    "minutes. Measure compile and setup before adding jobs."
)


def _runner_minute_amount(value: float) -> str:
    return f"{value:.3f}".rstrip("0").rstrip(".")


def _finding_runner_minute_effect_line(finding: dict[str, Any]) -> str:
    effect = finding.get("runner_minute_effect")
    if (not isinstance(effect, dict) and str(finding.get("pattern") or "") == "OPT25"
            and not _bmf_held_back(finding)):
        effect = {"direction": "neutral",
                  "reason": "rebalancing moves the same test work between the legs "
                            "that already run"}
    if isinstance(effect, dict) and effect.get("direction") == "neutral":
        reason = str(effect.get("reason") or "").strip()
        return ("Runner-minute effect: roughly level"
                + (f"; {reason}" if reason else "")
                + ". Adding shard jobs instead would repeat checkout and setup and "
                  "bill each job.")
    if not isinstance(effect, dict) or effect.get("direction") == "unsized":
        reason = (effect or {}).get("reason") if isinstance(effect, dict) else None
        tail = f" ({reason})" if reason else ""
        return ("Runner-minute effect: not sized" + tail
                + "; extra shard jobs repeat checkout and setup and bill each job.")
    if effect.get("direction") == "added_cost":
        amount = _num(effect.get("runner_min_per_month")) or 0.0
        shards = int(_num(effect.get("assumed_shards")) or 2)
        floor = _num(effect.get("setup_floor_s")) or 0.0
        runs = int(_num(effect.get("runs_per_month")) or 0)
        return (
            f"Runner-minute effect: +{_runner_minute_amount(amount)} runner-min/month "
            "added cost; assumes "
            f"{shards} shards and a measured {floor:g}s repeated setup floor across "
            f"{runs} runs/month; scales as (N−1) with N shards."
        )
    return "Runner-minute effect: not sized."


def _group_runner_minute_effect_line(findings: list[dict[str, Any]]) -> str:
    splitters = [f for f in findings if f.get("positional_splitter_static")
                 or f.get("mutable_shard_timings_static")]
    shard_findings = [
        finding for finding in findings
        if finding.get("pattern") in {"OPT24", "OPT25"}
        and finding not in splitters
    ]
    if not shard_findings and splitters:
        reason = _flatten_cell(str(splitters[0].get("runner_min_unsized_reason")
                                   or "not measured"))
        return (f"Runner-minute effect: saving not sized ({reason}); the fix keeps "
                "the existing shard jobs and adds none.")
    if shard_findings:
        findings = shard_findings
    sized = [f for f in findings
             if isinstance(f.get("runner_minute_effect"), dict)
             and f["runner_minute_effect"].get("direction") == "added_cost"]
    if not sized:
        return _finding_runner_minute_effect_line(findings[0])
    amount = sum(_num(f["runner_minute_effect"].get("runner_min_per_month")) or 0.0
                 for f in sized)
    runs = sorted({int(_num(f["runner_minute_effect"].get("runs_per_month")) or 0)
                   for f in sized})
    floors = sorted({_num(f["runner_minute_effect"].get("setup_floor_s")) or 0.0
                     for f in sized})
    unsized = [f for f in findings if f not in sized
               and _as_dict(f.get("runner_minute_effect")).get("direction") != "neutral"]
    detail = (f"a measured {floors[0]:g}s repeated setup floor across {runs[0]} runs/month"
              if len(floors) == len(runs) == 1
              else f"{len(sized)} measured repeated setup floors")
    label = "measured subtotal" if unsized else "added cost"
    unknown = (f"; {len(unsized)} additional split"
               f"{'s are' if len(unsized) != 1 else ' is'} not sized"
               if unsized else "")
    return (f"Runner-minute effect: +{_runner_minute_amount(amount)} runner-min/month "
            f"{label}; assumes "
            f"2 shards and {detail}; extra shard jobs repeat checkout and setup and bill "
            f"each job; scales as (N−1) with N shards{unknown}.")


def _emulated_runner_minute_effect_line(
        doc: dict[str, Any], pole: dict[str, Any], leaf: dict[str, Any]) -> str:
    if (leaf.get("fix_key") != "emulated-image-compile"
            or leaf.get("builder_topology_unconfirmed") is True):
        return "Runner-minute effect: not sized; builder topology is unconfirmed."
    magnitude = _num((leaf.get("magnitude") or {}).get("value"))
    wf = str(pole.get("workflow_file") or "")
    job = str(pole.get("job") or pole.get("check") or "")
    rows = [row for row in ((doc.get("runner_minute_spine") or {}).get("rows") or [])
            if str(row.get("workflow_file") or "") == wf
            and str(row.get("job_name") or "") == job]
    if magnitude is None or not rows:
        return "Runner-minute effect: not sized; no measured cost-spine row."
    volume = sum(_num(row.get("effective_monthly_job_volume")) or 0.0 for row in rows)
    measured = sum(
        _num(row.get("completed_billable_equiv_min_per_month")) or 0.0
        for row in rows)
    if volume <= 0 or measured <= 0:
        return "Runner-minute effect: not sized; measured monthly compute is unavailable."
    native = _num(leaf.get("native_compile_s"))
    arches = int(_num(leaf.get("foreign_arches")) or 0)
    if native is None or native <= 0 or arches <= 0:
        return ("Runner-minute effect: not sized; no native compile was measured to "
                "subtract from the emulated seconds.")
    per_run = magnitude - native * arches
    if per_run <= 0:
        return ("Runner-minute effect: not sized; the native compile per foreign "
                "architecture is as long as the emulated work.")
    modeled = per_run * volume / 60.0
    saving = round(min(modeled, measured), 1)
    return (f"Runner-minute effect: saving ~{saving:g} runner-min/month; modeled as "
            f"{magnitude:g}s emulated minus {native:g}s native compile for each of "
            f"{arches} foreign architecture(s), across {volume:g} runs/month, and "
            f"capped at the job's measured compute ({measured:g} runner-min/month).")
_MACHINE_RUNNER_MINUTE_LINE = (
    "Runner cost effect: A faster machine can reduce elapsed runner minutes, while "
    "each runner class bills at its own rate; compare both elapsed minutes and billed cost."
)
_RELOCATION_RUNNER_MINUTE_LINE = (
    "Runner-minute effect: If the structural fix moves work to added jobs or machines, "
    "duplicated checkout and setup raise runner minutes; moving the same work without "
    "duplication is roughly level, and removing measured work lowers them."
)

_JOB_EXPANDING_LEAVES = frozenset({
    "playwright-parallel", "pytest-no-xdist", "test-isolated-serial",
    "test-loop-serial", "cargo-test-shard", "benchmark-serial-reruns",
    "android-emulator-shard", "gradle-test-parallelism",
})
_SPLIT_JOB_CHECKLIST = (
    "REQUIRED-CHECK CHECKLIST FOR A JOB SPLIT",
    "- Add the new checks to the required set in the branch's ruleset or branch "
    "protection when moving work that gates merges. A repository admin must make "
    "that change. Keep the original check protecting merges during the transition.",
    "- If the workflow uses an aggregator, update its `needs:` to include every "
    "new job. Keep its required name and propagate each job's failure, skip or cancellation.",
    "- Size each new job for its own workload. Measure CPU and memory on a suitable "
    "runner before carrying over the original job's runner size.",
    "- Measure each new setup floor as added runner-minute cost, including checkout, "
    "install and repeated setup. Include that cost in the before-and-after comparison.",
)
_SPLIT_PROMPT_SIGNALS = (
    _SPLIT_JOB_CHECKLIST[0],
    "into its own sibling job",
    "only then add shards or jobs",
    "Go list-then-run recipe:",
    "Optional --bmf wall-clock recipe: shard the test run",
    "moving the step to its own job",
)  # report-defaults: internal
_VERIFICATION_BAR_LINES = [
    "VERIFICATION BAR",
    "- A scoped local run is pre-flight only. Call the change verified only after "
    "the repository's own CI gate passes on the pushed branch, or after exactly "
    "the commands that gate CI pass on the change.",
    "- State the pole's observed range beside the predicted saving. Do not open a "
    "pull request when the predicted saving is smaller than that range.",
]


