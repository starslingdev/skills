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
    """Classify only an observed failure line; network errors require install/fetch.

    Assertion diagnostics are explicitly excluded, even when their expected value
    quotes an infrastructure signature. The caller supplies only the first failed
    step's timestamp-bounded log, not a whole job's cleanup output.
    """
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
    """Wilson 95% interval as percentages; stable for small and zero counts."""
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
    """Whether adjacent frequency estimates support a ranked order."""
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
    """The structural findings that name a cause in the job (`_GENERIC_STRUCTURAL_PATTERNS`
    removed). Empty means the pole has no structural coverage a gap-fill would duplicate."""
    return [f for f in structural
            if str(f.get("pattern", "")) not in _GENERIC_STRUCTURAL_PATTERNS]
_WAIT_PATTERNS = frozenset({"OPT43", "OPT97"})


def _is_tier2_finding(f: dict[str, Any]) -> bool:
    """A measured+certified runner-minute candidate for the Tier-2 section.

    This is the single source of truth for measured+certified candidate admission.
    Visible section rows, Contents count, bottom-line totals, and appendix exclusion
    use the stricter source-backed set, so a candidate without matching cost-spine
    rows is kept out of R-numbered savings output but still falls through to the
    residual appendix. Modeled below-floor findings and measured-but-uncertified
    findings also stay in the appendix; widening this predicate would be a
    product/faithfulness change, not a renderer tweak."""
    return (not f.get("advisory")
            and f.get("sizing_basis") == "measured"
            and isinstance(f.get("tier2_neutrality"), dict)
            and bool(f.get("tier2_neutrality"))
            and (_num(f.get("runner_min_saving")) or 0.0) > 0
            and _opt64_held(f) is None)


def _is_tier2_superseded(f: dict[str, Any]) -> bool:
    return bool(str(f.get("tier2_superseded_by") or "").strip())


def _is_wait_finding(f: dict[str, Any]) -> bool:
    """A non-advisory pre-start-wait (queue) finding WITH addressable wait — what
    `_queue_wait_block` renders AND what `render()` counts for the Contents pointer. SINGLE
    source of truth so the two can't diverge: if they did, the `#pre-start-wait` TOC link
    could point at a section that didn't render (a dead anchor). A queue finding whose
    floor-capped savable wait (`wall_clock_p50_s`) is 0 has nothing for the developer to act
    on here (e.g. a Slack-notify / deploy-staging / scheduled job that no one merge-waits on,
    or a job whose queue overlaps the gate so it adds no wall-clock) — excluding it stops the
    section over-counting (after the floor cascade most emitted OPT43s have zero savable wait;
    only the few with a positive cap belong here). Such a finding doesn't leak into the
    hygiene appendix either — `_also_noticed_block` excludes every `_WAIT_PATTERNS` finding
    unconditionally (not by saving) — and `_queue_wait_block` discloses the dropped count.
    A finding the default mode holds back (`_bmf_held_back`, e.g. OPT97's own-job move) is
    not rendered here either; `render()`'s held-back line already counts it."""
    return (str(f.get("pattern", "")) in _WAIT_PATTERNS and not f.get("advisory")
            and not f.get("_bmf_held_back")
            and (_num(f.get("wall_clock_p50_s")) or 0) > 0)


def _is_pole_structural(f: dict[str, Any]) -> bool:
    """A structural PER-POLE lever that `_also_noticed_block` must exclude because it
    is already rendered AS one of the long-pole drill-downs above (OPT70/71/72/74/75).
    These carry NO runner-minute axis, so re-listing them in the bill-ranked appendix
    would add an empty row. The ONE structural pattern that is NOT a per-pole
    annotation is the cross-cluster shared-substep floor lever (OPT73): it spans the
    whole cluster, so no single pole represents it, and it is the only structural
    pattern that carries a credited runner-minute saving. Any CREDITED OPT73
    (`runner_min_saving > 0`) is therefore owned by the 'Also noticed' bill appendix —
    where the savings methodology shows the runner-minute axis — and returns False (keep
    it). Wall-clock is deliberately NOT consulted: an on-spine OPT73 (`wall_clock > 0`)
    is still the cross-cluster lever and must stay appendix-owned, so it returns False
    too (the typical bill-only outcome, with wall-clock floored to 0, is just the common
    case — not the gate). A non-credited OPT73 and every other structural pattern
    (OPT70/71/72/74/75) returns True (exclude it; it's rendered AS the pole)."""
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
    """`{}` for any non-dict — a defensive coercion so a malformed / absent nested field
    (e.g. a pole's `cache_dist`, or its `pr`/`tail` sub-objects) reads as empty rather than
    raising when the renderer navigates it."""
    return v if isinstance(v, dict) else {}


def _as_list(v: Any) -> list:
    return v if isinstance(v, list) else []


def _clock(seconds: float | None) -> str:
    s = int(round(seconds or 0))
    if s < 60:
        return f"{s}s"
    return f"{s // 60}m {s % 60:02d}s"


def _count_noun(n: Any, noun: str) -> str:
    """`1 workflow` / `2 workflows` — pluralize a regular count-noun so provenance
    never prints `across 1 workflows`. A non-int count (e.g. None on a degraded/partial
    doc) compares unequal to 1, so it receives the plural suffix (`None workflows`)."""
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def _mmss(seconds: float | None) -> str:
    """m:ss clock for the timeline axis (0:09, 7:44, 12:38)."""
    s = int(round(seconds or 0))
    return f"{s // 60}:{s % 60:02d}"


def _pct_disp(x: float) -> str:
    """A miss-rate percent for display: whole number when it IS whole, else ONE decimal.
    A median over an even sample lands on a half (e.g. 39.5%); rounding that to a whole
    percent (40%) can cross the churn floor and read as disagreeing with a `mostly-warm`
    verdict re-derived from the true 39.5. Mirrors `_mag_line`'s local `fmtm` so every
    cache-health percent renders on the same rule (kept coupled by a self-test)."""
    return f"{x:.0f}%" if abs(x - round(x)) < 0.05 else f"{x:.1f}%"


def _clean_label(s: str) -> str:
    return _fence_safe(re.sub(r"^@[^ /]+/", "", s)).replace("`", "'")


_FENCE_RUN_RE = re.compile(r"`{3,}")
_FENCE_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def _defuse_backtick_runs(s: str) -> str:
    """Replace every run of >=3 backticks — the fenced-code-block delimiter, and the only
    backtick run that can terminate a ```text fence — with an equal-length run of ASCII
    apostrophes (visually near-identical, provably unable to close a fence). Runs of 1-2
    backticks are left intact: inside a fence they render literally and cannot close it."""
    return _FENCE_RUN_RE.sub(lambda m: "'" * len(m.group(0)), s)


def _fence_safe(s: object) -> str:
    """Make one line of repo-controlled free text safe to drop into a ```text fence (a
    waterfall label, a verbatim log/YAML evidence line): defuse >=3-backtick runs, collapse
    any embedded newline/CR run to a single space (a name/step/log line is ONE line — an
    embedded newline could otherwise become its own all-backtick line and close the fence),
    strip dangerous control chars (tab kept), and mask credential-shaped strings (#12).
    BYTE-IDENTICAL for clean single-line input (no >=3-backtick run, no newline, no control
    char, no credential shape) — every normal name/label/evidence line passes through
    unchanged. This is the ONE chokepoint every verbatim log/YAML line, every repo-controlled
    name and every agent-prompt line already flows through (directly, or via `_clean_label` /
    `_safe_span` / `_fence_body`), so the mask covers the whole class by construction instead
    of site by site."""
    s = _FENCE_CTRL_RE.sub("", str(s))
    s = re.sub(r"[\r\n]+", " ", s)
    return _redact_secrets(_defuse_backtick_runs(s))


def _also_card_holds(also_lines: list[str], pattern: str, where: str) -> bool:
    """True when the Also-noticed appendix renders a `pattern` card listing `where`, so
    a drill line may point to that card's agent prompt (#542)."""
    text = "\n".join(also_lines)
    return any(f"<strong>{pattern} - " in block and where in block
               for block in text.split("<details>"))


def _predecessor_lever_name(lever: dict[str, Any], stage: dict[str, Any],
                            finding: dict[str, Any]) -> str:
    """Plain-English name of an upstream lever (#542): the pattern's title, then where
    it sits. An OPT21 lever is the `needs:` edge out of the stage, not the stage."""
    title = _clean_label(_flatten_cell(str(finding.get("title") or lever["pattern"])))
    where = f"on `{_clean_label(str(stage['job']))}`"
    if lever.get("edge_to"):
        where = (f"on the `{_clean_label(str(stage['job']))}` → "
                 f"`{_clean_label(str(lever['edge_to']))}` edge")
    return f"{title} {where}"


def _evidence_fence(ev: list[str]) -> list[str]:
    """Render a list of verbatim log-evidence lines as a self-contained ```text fence,
    with the untrusted-content trust boundary marked STRUCTURALLY in the text (#29), on
    top of the existing per-line fence-safety + credential masking. Order matters: each
    line is made fence-safe FIRST (backtick defusal, control-char strip, credential
    masking — `_fence_safe`), THEN the whole already-safed block is wrapped in a
    per-render, nonce-bearing BEGIN/END pair with any forged marker-shaped text already
    in the log neutralized (`untrusted_wrap.wrap_untrusted_block`) — so a log line can't
    fake an early close and make text that follows it look like it's back in trusted
    territory. The one chokepoint every self-contained evidence fence in the report
    renders through (`_llm_analysis_block`, `_offcategory_note_block`, the main `render()`
    evidence block) — matches `_fence_safe`'s own one-chokepoint discipline, so a future
    evidence-rendering site can't quietly skip the wrap. NOT used by `_build_agent_prompt`,
    the one remaining site that quotes log evidence: its lines sit inside ONE larger fence
    spanning the whole agent hand-off prompt, where a second nested ```text fence isn't
    possible, so it splices `wrap_untrusted_block()`'s output in as plain inline lines
    instead. (`_build_generic_agent_prompt` needs no wrap at all — it is the no-catalog-
    match hand-off and quotes no log evidence.)"""
    safe = [_fence_safe(e) for e in ev]
    return ["```text", *uw.wrap_untrusted_block(safe), "```"]


def _safe_span(s: object) -> str:
    """An inline code span repo text cannot break out of: fence-safe the content, then map
    EVERY remaining backtick to an apostrophe so none survives to close the single-backtick
    delimiter, and wrap. Mirrors `_wf_base`'s `\\`...\\`` style; clean input -> `\\`text\\``."""
    return "`" + _fence_safe(s).replace("`", "'") + "`"


def _fence_body(lines: list[str]) -> str:
    """Join CONTENT lines of a ```text prompt fence with each line fence-safed — so any repo
    name/evidence line assembled into an agent prompt (`check`, the dominant step, verbatim
    log lines) can't emit a stray ``` that closes the fence and desyncs the verifier. Applied
    PER-LINE (never on the joined body, whose own line breaks must survive) and NEVER to the
    ``` delimiters themselves (the callers keep those outside this join). No-op on clean lines."""
    return "\n".join(_fence_safe(l) for l in lines)


def _lbl(s: str) -> str:
    s = _clean_label(s)
    return s if len(s) <= _LBLW else s[: _LBLW - 1] + "…"


def _matrix_base_raw(name: str) -> str | None:
    """The RAW trailing-paren reduction — the job name BEFORE its TRAILING
    `(matrix params)`, with NO display normalization (no `@scope/` strip, no
    lowercasing). None when the name has no trailing parenthesised params.

    GitHub names a matrix leg `<job> (<param values>)` — the parenthetical is
    always the LAST thing in the name — so this is trailing-anchored (not "up to
    the first paren"): a name with its own embedded, non-trailing parenthetical
    (e.g. `build (x) fast`) is NOT a matrix leg and returns None, while
    `test (a) (b)` peels only the outer trailing group -> `test (a)`.

    This is the CANONICAL reduction shared by both the renderer's display parser
    (`_matrix_base`, which layers scope-strip + lowercase on top) and the
    engine's key builder (`collect_runs._matrix_base_name`, which needs the raw,
    scope- and case-PRESERVING form so required-check matching keys stay
    distinct: `@a/pkg build (18)` and `@b/pkg build (18)` must not collide, and
    `Build` must not fold into `build`)."""
    m = re.match(r"^(.*\S)\s*\((?:[^()]|\([^()]*\))*\)\s*$", name)
    return m.group(1).strip() if m and m.group(1).strip() else None


def _matrix_base(name: str) -> str | None:
    """DISPLAY matrix base: the trailing-paren reduction (`_matrix_base_raw`)
    with display normalization layered on — `@scope/` stripped and lowercased —
    so matrix legs group robustly for the rendered blocking-path even when the
    param VALUES tokenise to different lengths (`tests-web (… mode)` vs
    `tests-web (… mode-redis-cluster)`), which the prefix/suffix token rule below
    can't. Returns None when the name has no trailing parenthesised params.

    NOTE: this is DISPLAY-only. The engine's required-check key builder must NOT
    scope-strip or lowercase — it uses the raw `_matrix_base_raw` directly."""
    base = _matrix_base_raw(_clean_label(name))
    return base.lower() if base is not None else None


def _same_matrix(a: str, b: str,
                 wf_a: str | None = None, wf_b: str | None = None) -> bool:
    """Are these two check names legs of the same matrix? Two cases:
    (1) BOTH are `<base> (params)` - same matrix iff the base matches (robust to
        multi-token param values; a no-params job like `test-docker-build` is NEVER
        folded into a parenthesised matrix).
    (2) otherwise, matrix legs share a long common token PREFIX or SUFFIX (e.g.
        `prisma-adapter Integration Test` / `drizzle-adapter Integration Test`),
        differing in at most one token. The length guard stops a SHORTER distinct
        check sharing a generic tail (`Integration test`) from being mistaken for a
        leg. Erring toward false-negatives is the safe direction.

    A matrix lives in ONE workflow file, so two checks from DIFFERENT workflow files
    are never legs of one matrix — even when their names are identical or share a
    base/prefix. GitHub gives same-named jobs in different workflows IDENTICAL
    check-run names (a `name: Python ${{ matrix.python }}` job in datasets-test.yml
    and another in framework-test.yml both surface as `Python 3.13`), so name
    similarity ALONE over-folds them: the report would draw two workflows' jobs as one
    matrix and claim "the legs share one job config". When BOTH `wf_a`/`wf_b` are known
    and resolve to different files, they are not a shared matrix. An unknown side
    (`None`/"") falls back to name-only matching, so every existing call site that
    passes no workflow keeps its prior behavior."""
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
    """A concurrent check's EFFECTIVE wall-clock floor contribution. A check flagged BIMODAL
    HIGH floors the merge at its SLOW mode on the slow-mode PRs even when its blended median is
    lower, so the floor - and the addressable ceiling measured above it - must use that high
    mode, not the blended p50 that under-states it (and so over-states the addressable win)."""
    bi = c.get("bimodal")
    hi = _num(bi.get("high_p50_s")) if isinstance(bi, dict) else None
    return max(_check_p50(c), hi or 0.0)


def _floor_key(s: Any) -> str:
    """The name key co-occurrence is matched on: scope-stripped (`_clean_label`) + lowercased,
    so a populations check name reconciles with a candidate's `name`/`check` regardless of an
    `@scope/` monorepo prefix or case. Shares the same normalization basis (scope-strip + case-fold)
    as the verifier's `_cmp_name`; `_cmp_name` additionally strips `` ` ``/`*` markdown, which is
    irrelevant here because these keys come from data (`populations`/`checks`), not rendered text."""
    return _clean_label(str(s or "")).strip().lower()


def _pole_cooccurrence(cp: dict[str, Any], pole_name: str) -> tuple[dict[str, int], int]:
    """For `pole_name`, how many of its GATING PRs (the PRs where it is the slowest check) each
    concurrent check also ran on, re-derived from the per-PR `populations` ground truth. Returns
    (`{floor_key: cooccur_count}`, n_gating). ({}, 0) when populations are absent or the pole is
    never a per-PR winner — callers then fall back to the legacy GLOBAL-presence floor test. This
    is the data the floor selection uses to count a sibling 'near-universal' relative to the pole
    itself, not relative to the busiest check in the whole repo."""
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
    """Exact sibling-floor evidence for ``pole_name`` from sampled PR populations.

    Each known row carries the observed pole duration, longest sibling, and the
    resulting maximum single-pole saving.  A row where the pole ran without any
    sibling is retained as unknown: absence is not evidence that the full pole
    duration is addressable.  ``None`` preserves legacy behavior when no usable
    populations contain the pole.
    """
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
    """Is concurrent check `c` 'near-universal' enough to FLOOR the merge? With per-pole
    co-occurrence (`cooccur`/`gating_n` from `populations`) the test is RELATIVE to the pole's own
    gating PRs: c co-occurs with the pole on a strict MAJORITY of them. Without it (no populations
    — a minimal/static doc or the poles-fallback `src`) it degrades to the LEGACY global-presence
    test (`present_on >= 0.8 × the most-present sibling`), so degraded inputs keep their prior
    behavior unchanged."""
    if cooccur and gating_n:
        return cooccur.get(_floor_key(_check_name(c)), 0) > gating_n * _FLOOR_COOCCUR_MAJORITY_FRAC
    if not denom or c.get("present_on") is None:
        return True
    return int(c.get("present_on") or 0) >= denom * _FLOOR_NEAR_UNIVERSAL_FRAC


def _binding_floor(candidates: list[dict[str, Any]], cooccur: dict[str, int] | None = None,
                   gating_n: int = 0) -> dict[str, Any] | None:
    """The near-every-PR concurrent sibling — INCLUDING managed/external checks (no
    `workflow_file`) — with the highest EFFECTIVE blocking time (bimodal slow mode where
    flagged). This is the check that actually CAPS the addressable win and trips the non-gate
    guard: a universal managed app review slower than the pole genuinely occupies the merge
    wall-clock even though `_floor_candidate` (file-backed) is what the reader is told to act
    toward. 'Near-every-PR' is `_floor_qualifies` — per-pole co-occurrence when populations are
    available, else the legacy global-presence test. None when there's nothing concurrent."""
    if not candidates:
        return None
    denom = max((int(c.get("present_on") or 0) for c in candidates), default=0)
    universal = [c for c in candidates if _floor_qualifies(c, cooccur, gating_n, denom)]
    return max(universal or candidates, key=_eff_floor_s)


def _binding_floor_s(candidates: list[dict[str, Any]], cooccur: dict[str, int] | None = None,
                     gating_n: int = 0) -> float:
    """The effective seconds of `_binding_floor` (0 when nothing concurrent)."""
    b = _binding_floor(candidates, cooccur, gating_n)
    return _eff_floor_s(b) if b else 0.0


def _floor_candidate(candidates: list[dict[str, Any]], cooccur: dict[str, int] | None = None,
                     gating_n: int = 0) -> dict[str, Any] | None:
    """The concurrent sibling that sets the wall-clock FLOOR: the highest EFFECTIVE blocking
    time (bimodal slow mode where flagged) among checks that ACTUALLY floor a typical PR -
    file-backed (a managed/external check the report suppresses from the long-pole list can't be
    named as the floor the reader is told to act down to) AND near-universal by `_floor_qualifies`
    (per-pole co-occurrence on a majority of the pole's gating PRs when populations exist, else the
    legacy global-presence test — a minority sibling doesn't gate the PRs it skips). Falls back to
    the raw set when the doc carries no presence/file/co-occurrence metadata (a minimal/static doc,
    or the poles fallback), so degraded inputs keep their prior floor note. None when there's
    nothing concurrent to floor against."""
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
    """How much WALL-CLOCK a fix on this pole actually buys. Cutting the gating job
    helps 1:1 only down to the next concurrent check (the floor); below that the
    gate moves and further savings are runner-minutes, not wall-clock. For a matrix
    pole the next concurrent check is usually a SIBLING LEG, so cutting one leg
    alone buys almost nothing - but a shared-config fix speeds every leg at once and
    drops the whole matrix toward the next NON-leg check. [] when there's nothing
    concurrent to floor against.

    A modal-chain MEMBER pole (render() stashes `_chain_member` — review V2 /
    OD-F2) renders the chain-stage story instead: `needs:` serializes it with its
    chain partners, so the concurrent arithmetic below would frame a serial
    predecessor as a "next leg" and overstate the win (the committed deepgram
    artifact rendered ~28s where the stamped chain headroom is 5.0s). The member's
    win is capped at the stamped chain headroom and its own span — the same bound
    `wall_clock.bound_measured_critical_path` applies to member findings. The
    suppression guards above the branch are unchanged: a pole whose note is
    suppressed today stays suppressed (cell 7), and non-members render
    byte-identically (cells 1/4)."""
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
        """Describe the measured PR populations behind this pole's ceiling.

        ``_cooccur``/``_gating_n`` come from the per-PR populations: gating_n
        counts PRs where this pole was slowest, and cooccur says which sibling
        observations exist on those PRs.  Candidate ``present_on`` counts give
        the full observed population.  A missing observation remains unknown.
        """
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
    """True iff a workflow job whose display `name:` is `job_name` (matrix-flagged iff
    `is_matrix`) produces the check-run named `check`. Mirrors the scanned check->job
    matching used elsewhere in the pipeline (exact display name; a matrix `name:` template
    with `${{ … }}` holes compiled to `.+?`; a static matrix job's `Name (leg…)` legs). An
    ENTIRELY-placeholder template is refused — a match-anything `^.+?$` would bind any
    check-run and let this gate name an unrelated check as "the slowest upstream member"."""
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
    """The scanned job-graph node for `pole`'s job, or None when the pole's identity does not
    resolve to exactly ONE job in its own workflow.

    The pole's `job` is usually the YAML key, but it may be a DISPLAY name or absent, so fall
    back to matching the check-run name against each job's name template (the same resolution
    `_agg_gate_shape` uses). An ambiguous or unresolvable identity yields None: a fact stated
    about the wrong job is worse than no fact.

    WHAT THIS DELIBERATELY DOES NOT COVER. Requiring the YAML-ID hit to also produce the
    check narrows what resolves. A pole whose check-run name is produced by a REUSABLE-WORKFLOW
    caller (`<caller> / <child>`) does not match the caller job's own name template, and neither
    does a pole whose check name simply differs from its job name. Both now resolve to None and
    get no advisory disclosure at all. That is the intended direction - the alternative is
    attaching the fact to whichever job the id happened to hit - but it means an advisory
    reusable caller is silently NOT disclosed, and closing that gap means resolving the caller
    from the `<caller> / <child>` shape, which this does not attempt."""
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
    """Return required / not-required / unknown for an advisory-job disclosure.

    An empty complete set is a real answer. A missing or partial read is unknown and
    cannot authorize changing the trigger.
    """
    if not required_checks_complete:
        return "unknown"
    required = {str(check) for check in _as_list(required_checks)}
    return "required" if str(pole.get("check") or "") in required else "not-required"


_SECONDARY_STEP_LIMIT = 3
_SECONDARY_STEP_MIN_SHARE = 0.05


def _secondary_step_observations(pole: dict[str, Any]) -> list[str]:
    """Report substantial measured steps alongside the dominant step."""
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
    """The advisory-job disclosure for `pole`, or "" when its job declares no literal
    job-level `continue-on-error: true`.

    WHY IT EXISTS. The engine ranks poles by measured wall-clock and runner minutes, which is
    blind to what a job's failure DOES. A job the report crowns as the check a PR waits on
    longest, or as the dominant share of the runner-minute bill, reads very differently once
    the reader knows the workflow run passes whether or not it succeeded. That is a fact about
    the job, and the reader needs it to decide what the measurement is worth.

    WHY IT IS WORDED THIS NARROWLY. GitHub documents `jobs.<job_id>.continue-on-error` as
    "Prevents a workflow run from failing when a job fails" - run-scoped, and silent on the
    job's own check run. The job still reports its own conclusion, so a branch protection rule
    or ruleset that requires that specific check can still block a merge. Saying the job "can
    never fail the build" or "gates nothing" would therefore be false, and this line does not
    say it.

    IT DOES NOT AGREE WITH THE SECURITY ENGINE, AND THAT IS NOT A HEDGE. The security engine
    reads this same job-level declaration on a verification job and says the arrangement
    "leaves the merge gate green whatever the tests did". This line says a rule requiring that
    check can still block a merge. On one job both cannot hold, and THIS one is the correct
    reading: the job's own check run still reports its conclusion, so a branch rule requiring
    that check still blocks. The security engine's JOB-LEVEL arm is wrong on that point - a
    pre-existing defect there, out of scope here and worth its own change. An earlier draft of
    this docstring claimed the two readings "stand together" at different strengths; they do
    not, and that claim is withdrawn.

    ROUTING STAYS OUT OF THIS LINE. This is the reader-facing disclosure. The copy-paste
    prompt may route a declared advisory job to OPT71(c), but only when the required-check
    read is complete and excludes this check; `_advisory_prompt_lines` owns that narrowly
    scoped instruction."""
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
    """The aggregation-gate shape for `pole`, or None when it doesn't match.

    ALL of the following must hold (structure first — duration alone never matches):

    (a) TRIVIAL — the check's headline P50 is <= `_AGG_GATE_TRIVIAL_S` (see above).
    (b) TERMINAL SINK COVERING ITS WORKFLOW — the pole's job is a terminal node (no job in
        the workflow `needs:` it) and its TRANSITIVE `needs:` closure contains every
        NON-terminal job in that workflow. Uncovered siblings must themselves be terminal,
        which is exactly the shape of an `if:`-conditional peer (next.js' `publishRelease`,
        `deploy-tarball`): a conditional peer sink is never something the gate could
        `needs:`, so "effectively all the other jobs" is expressed STRUCTURALLY rather than
        by reading `if:` (which the scanned graph does not carry). The closure must hold
        >= 2 jobs, so a single-parent `needs: [build]` stage — a chain member, not an
        aggregation sink — never matches.
    (c) NO SUBSTANTIVE WORK OF ITS OWN — step data is used only as a DISQUALIFIER, because
        it usually does not exist for a check like this (a 3s gate is never drilled). When
        per-step data IS present and any step exceeds the trivial threshold, the job does
        real work and the shape is refused. With no step data, (a)+(b) stand on their own
        and the rendered role line discloses that.
    (d) A NAMED, MEASURED UPSTREAM — at least one member of the `needs:` closure resolves to
        a measured check. Without one there is no honest "the real lever is over there" to
        point at, so the pole keeps today's rendering rather than trading an inert prompt
        for a contentless role line.

    Returns `{"job_id", "upstream" (job ids), "slowest" (the measured check dict),
    "unmeasured" (upstream display names with no measured check), "steps_known"}`."""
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
    """The duration a pole HEADER should show, plus a one-line caveat. For a BIMODAL
    pole the drill (timeline + verbatim) is captured from a representative SLOW run -
    `collect_runs` targets the slow mode so the drill shows WHY it's slow, not the
    fast median run. So the headline must be the slow-mode time: a `2m25s` header (the
    P50, which sits on the fast mode) over a 5m50s drill reads as a contradiction.
    The override (and its "P50 sits on the fast mode" caveat) fires ONLY when the median
    truly sits on the fast cluster (`p50 <= (lo + hi) / 2`); a job whose median already
    sits in the SLOW cluster (a strict majority of runs slow) keeps its honest p50 header
    and no caveat, so the caveat never contradicts the split it renders.
    Returns (seconds_for_header_and_severity, caveat_line) - caveat is '' for a normal
    pole whose median already reflects its one mode."""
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
    """Reader-facing mode shares and the measured slow-share ceiling.

    The split itself comes from the collector's `_bimodal_split` stamp.  The
    saving comes from the same per-PR sibling ceilings used by the ordinary
    pole sizing, restricted to observations in the stamped slow cluster.
    """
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
    """The display name of one step entry, from EITHER of the two step shapes the
    collision scan draws from — the captured representative-run TIMELINE (whose entries
    are keyed `name`, the schema `collect_runs._step_timeline` writes: `name`/`number`/
    `start_s`/`dur_s`) or the P50 STEP LIST on the pole (`pole["steps"]`, keyed `step`).
    Reads `name` first (the writer's real timeline key) then `step` (the P50 list). This
    single accessor is why `_check_step_collision` sees the real names with a captured
    timeline present (issue #92: the helper used to read only `step`, so a captured
    timeline — every drilled pole has one — scanned all-empty names and the collision
    clause never fired on a real pole). Robust to either key, so a writer-side rename of
    one can't silently blank the scan; `tests/test_blocking_path.py`'s schema-parity pin
    fails loudly if the writer's timeline key drifts out from under this reader."""
    return str(s.get("name") or s.get("step") or "")


def _check_step_collision(pole: dict[str, Any],
                          timeline: dict[str, Any] | None = None) -> tuple[str, str]:
    """Owner UX edit (2026-07-19): detect a NAME COLLISION between the pole's CHECK name
    and a rendered STEP name inside it. Example (live dogfood repo): the check `test` IS
    the 8m58s gate, yet the drill shows a small step named `Test` (31s / 6%) — read
    together they contradict ("test is the bottleneck" vs a 31s `Test` step), when the
    real dominant step is `Verify the guards…`. Returns
    `(colliding_step_display, dominant_step_display)` when some rendered step's name
    matches the check name (case-insensitive) AND that step is NOT the dominant step (so
    a disambiguation is genuinely owed); `('', '')` otherwise — no collision, or the
    shared name IS the dominant step (a legitimately name-matched bottleneck needs no
    warning). Presentation-only: nothing binds to it. The rendered step names are taken
    from the same source the waterfall prints — the representative-run timeline when one
    is captured, else the P50 step list."""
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
    """`saving_s` capped by the required-check ladder's single-check limit, which
    render() stashes on the pole when the required checks are independent."""
    cap = _num(pole.get("_required_ladder_cap"))
    return saving_s if cap is None else max(min(saving_s, cap), 0.0)


def _pole_addressable(pole: dict[str, Any],
                      candidates: list[dict[str, Any]]) -> float:
    """The required-check ladder caps `_pole_addressable_uncapped`, like `_floor_note`."""
    return _required_ladder_capped(pole, _pole_addressable_uncapped(pole, candidates))


def _pole_addressable_uncapped(pole: dict[str, Any],
                               candidates: list[dict[str, Any]]) -> float:
    """The biggest WALL-CLOCK win the executive-summary headline credits to fixing this
    pole, in seconds. The headline names ONE check ("the slowest fixable check"), so the
    figure is the CONSERVATIVE single-check floor — the headroom down to the actual
    2nd-slowest CONCURRENT check (a sibling matrix leg included). It must NOT use the
    optimistic matrix shared-config best-case (drop every leg to the next NON-leg), which
    over-promised past a concurrent sibling leg the report's own chart shows still gating
    (a 175s `main-linux py310` beside a 517s `main-windows py310`). 0.0 when nothing floors
    it, OR when the pole isn't the gate (a slower concurrent check exists) — mirroring
    `_floor_note`'s non-gate guard so the headline and the per-pole prose never disagree.
    Uses the SAME `_floor_candidate` selection (effective bimodal-high floor, file-backed +
    near-universal siblings only) as `_floor_note`, so the bottom-line win and the pole's own
    floor note quote the identical addressable ceiling. A modal-chain MEMBER pole
    (`_chain_member` stash, review V2 / OD-F2) mirrors `_floor_note`'s chain branch: the win
    is capped at the stamped chain headroom and the member's own span."""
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
    """A STAMPED, credited developer-facing cluster-floor lever (#49). Keyed on the
    PERSISTED `cluster_floor_lever` marker (collect_runs stamps it on every OPT73
    cluster construction) AND a positive `wall_clock_p50_s` — i.e. the shared-step fix
    survived the whole cascade as REAL merge-wait, not a bill-only / off-path zero. A
    legacy artifact predating the persisted flag has no marker, so this is False and the
    bottom line renders byte-identically (the guard SKIPs loud on those).

    Issue #114: crown eligibility binds to the CLUSTER's OWN presence on the gating spine,
    NOT to its workflow hosting some required check. A cluster whose jobs were DROPPED from
    the merge-gating spine carries `off_spine=True` (stamped in collect_runs by
    `_stamp_off_spine_findings` from the spine's dropped/kept check sets) — its `Run pytest`
    matrix can be the workflow's heaviest step yet never gate the merge, because the required
    checks in that same workflow are the fast hassfest/requirements/collect-info jobs
    (home-assistant/core: `ci.yaml`'s 10-leg pytest cluster is off-spine while `Check hassfest`
    is the required gate). Such a cluster is bill/throughput, not merge-wait, so it can never
    crown the typical-PR headline — mirrors the same `off_spine` exclusion the credited
    long-pole selection already applies (`verify_report`'s `credited_wc`)."""
    return (isinstance(f, dict)
            and f.get("cluster_floor_lever") is True
            and not f.get("off_spine")
            and (_num(f.get("wall_clock_p50_s")) or 0.0) > 0.0)


def _headline_cluster_lever(
        findings: list[dict[str, Any]]) -> tuple[float, dict[str, Any] | None]:
    """The biggest STAMPED credited cluster-floor lever ceiling the bottom line must not
    bury (#49), as (seconds, finding) — or (0.0, None) when none exists. A cluster-floor
    lever (OPT73) cuts a step shared across sibling legs, so its fix saves its full stamped
    `wall_clock_p50_s` of merge wait — for a concurrent matrix cluster the whole cluster
    drops in lockstep; for a `needs:`-chained SEQUENTIAL cluster the per-stage savings
    compound serially (`_cluster_headline_bottom_line` phrases each honestly). Either way
    the per-pole `_pole_addressable` / chain-headroom arithmetic can't see it — it caps at
    the next SIBLING leg (mastodon: ~36s per-leg vs a stamped 627s cluster win; electron:
    ~5m37s vs 2635s). This RE-DERIVES the same selection from the ceiling collect_runs
    already sized; it never re-computes headroom."""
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
    """The Bottom-line sentence when a stamped cluster-floor lever is the biggest single
    measured win (#49). Names the shared step (from the finding's own evidence) and the
    cluster's leg count so the headline magnitude is self-justifying, and points the
    reader at the OPT73 appendix entry for the drill. Mirrors the phrasing of the
    top-fixable branch below (a plain framing sentence, not a claim — same as the
    existing bottom-line forms). `wait_dur` is the merge-wait WALL (issue #115: makespan
    when the chain diverges, else the clamped chain total) rendered WITHOUT a leading `~`,
    so the cluster win's `**~<secs>**` stays the first tilde-clock the verifier reads."""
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
    """Render one level's bars. Each row shows its RAW duration AND, when `pct_of`
    is set, its share: `sum` (serial parts that add up to the parent) or `max`
    (parallel parts where you wait for the slowest, so the share is of the wait).
    Showing both, every level, avoids switching between raw-only and percent-only.

    `scale_to` handles levels whose measured values are SUMMED-across-workers (e.g.
    vitest transform/import, which exceed wall because files run on parallel threads):
    the displayed duration becomes share × `scale_to` (the step/project wall), so the
    parts sum to the wall and never exceed it. The % and bar (both share-based) are
    unchanged.

    `mark_idx` is the row that carries the ◀ "addressable lever" marker (and, when a
    drill follows, the connector wire down to the next level). It defaults to the
    first/longest row, but a caller passes the row of the DOMINANT CATEGORY lead so the
    chart's marker agrees with the category-aware crown the root-cause section + agent
    prompt point at — not the single longest step, which lives in a NON-dominant
    category when a multi-step phase out-aggregates it (the dominant_step-disagreement
    class). The wire hangs from `mark_idx` down; rows above it stay clean.

    `pct_denom` overrides the percentage denominator (default None keeps the exact prior
    behaviour: the denom is derived from `pct_of` — `sum` of the rows or their `max`). The
    Long pole map's level 2 passes the CHECK's own p50 (the job wall the reader just saw on
    level 1) so each step's % is its share of the check, not of the shown rows."""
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
    """Total seconds from a Gradle `BUILD SUCCESSFUL in <Xh Ym Zs>` summary, or None when
    absent. Gradle prints this once, wrapping the whole invocation, so it bounds the build
    wall a serial test step gates on. Handles every unit Gradle emits (`1h 2m 3s`,
    `17m 6s`, `45s`, `800ms`); `ms` is matched before the bare `m`/`s` so a millisecond
    tail isn't misread as minutes/seconds."""
    m = re.search(r"^.*BUILD SUCCESSFUL in (.+?)\s*$", joined, re.MULTILINE)
    if not m:
        return None
    total, found = 0.0, False
    for val, unit in re.findall(r"([\d.]+)\s*(ms|h|m|s)", m.group(1)):
        found = True
        total += {"h": 3600.0, "m": 60.0, "s": 1.0, "ms": 0.001}[unit] * float(val)
    return total if found else None


def _turbo_time_secs(s: str) -> float | None:
    """Seconds from a turbo run-summary `Time:` value (`9m48.756s`, `1m20.171s`,
    `3.013s`, `1h2m3s`). Same unit set as Gradle; `ms` is matched before the bare
    `m`/`s` so a millisecond tail isn't misread as minutes/seconds. None when nothing
    parses (so the caller can fall back to a non-time heuristic)."""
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
    """The page a `Running Lighthouse` URL audits: a loopback origin and its port removed."""
    return _LHCI_LOOPBACK_ORIGIN_RE.sub("", url) or "/"


def _lhci_pass_tag(flag_value: str) -> str:
    """The part of an lhci `--config=` or preset value that tells one pass from another,
    short enough for a drill row label: the basename without the conventional
    `lighthouserc.` prefix and config extension (`lighthouserc.mobile.json` -> `mobile`,
    `config/lhci.desktop.cjs` -> `lhci.desktop`, a `desktop` preset -> `desktop`). Empty
    when nothing distinguishing is left (a bare `lighthouserc.json`)."""
    tag = flag_value.strip("'\"").rsplit("/", 1)[-1].lstrip(".")
    tag = _LHCI_CONFIG_EXT_RE.sub("", tag)
    if tag.startswith("lighthouserc"):
        tag = tag[len("lighthouserc"):].lstrip(".")
    return tag


def _lhci_section_commands(lines: list[str], start: int, end: int) -> list[str]:
    """The distinct lhci invocations echoed inside one step section, in log order. A
    single-line `run:` prints its command twice (the `##[group]Run` header, then the echo),
    so a command equal to the one on the line before it is the same invocation."""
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
    """The `lighthouse-serial-audits` leaf (OPT103), or None. A pass is the block of
    `Running Lighthouse` lines closed by `Done running Lighthouse!`. A block with no closing
    marker (a cancelled or crashed collect) is not counted. The magnitude is the share of
    audits beyond the first per distinct URL: the repeat runs and repeat passes."""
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
    """`[(run_command, start_idx, end_idx), …]` for each `##[group]Run <cmd>` step in a
    cleaned log, the section running to the NEXT `##[group]` marker (so the step's output
    — where a turbo `Cached:`/`Time:` summary lands — is inside its own range). Used to
    tell a build that runs DURING `pnpm install` (install-lifecycle) from a build that
    runs as its own later step (plain turbo D/D2)."""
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
    """Return OPT16 evidence for wrapper-hidden repeated test/build work.

    Static workflow scanning cannot see through a package script.  Job logs can:
    compare completion signatures across invocations in GitHub Actions step groups,
    and fail closed unless the active runtime version and package scope are readable.
    The later completion duration is an upper bound because a summary can include
    nearby work.
    """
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
    """The `<pm> install` step section with the LARGEST lifecycle build (a timed turbo block), when
    that build is >= `min_secs`, or None. Returns `(cmd, s, e, hit, total, secs, cidx)` — the exact
    section + gating block. The SINGLE source of truth for both the `install-lifecycle` detector
    (which builds the leaf from it, at the `_LIFECYCLE_BUILD_FLOOR_S` firing floor) and
    `_cache_state_of_log` (which reads the per-run miss from the SAME section, `min_secs=0` so a
    WARM sibling run's small in-install build is still measured — otherwise warm runs would drop
    out and bias the distribution toward churn).

    Both callers must land on the SAME section so the per-run miss and the leaf can never diverge.
    We therefore pick the section with the MAX build time ACROSS all qualifying install steps and
    then apply the floor to that winner — NOT the first section that clears the floor. Picking
    first-over-floor let a job with two install steps diverge: the detector (floor 30s) skipped a
    sub-30s earlier step and fired on a later >=30s one, while the state reader (floor 0) returned
    the earlier step — so one run reported a well-cached gating build in its leaf yet contributed
    the earlier step's higher miss to the cross-run distribution. Argmax-then-floor makes both
    callers select the same (largest) build; they differ only on whether it clears the firing floor.

    Guards (all required): a bare `<pm> install` command (no `--ignore-scripts`); no explicit build
    command — neither a single-line `&&`/`;` chain in the header NOR (a `run: |` multi-line block)
    an explicit `pnpm build`/`turbo build` among the echoed command lines, since an explicit build
    is the author's own command, not a lifecycle script; and a real lifecycle-script marker in the
    section."""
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
    """Count narrowly recognized cached test-result lines in one job log."""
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
    """`leaf`, unless it is an observation-only leaf (then None)."""
    if leaf is not None and leaf.get("fix_key") in _OBSERVATION_ONLY_LEAVES:
        return None
    return leaf


def _cache_state_of_log(text: str | None, fix_key: str | None) -> dict[str, Any] | None:
    """Re-derive one run's cache state — `{miss_pct, cold, remote_off}` — from its log,
    for the given cache leaf. The single source of truth for the per-run miss rate the
    cross-run `cache_dist` distribution is built from (collect_runs passes this as
    `state_fn`), so every sampled run's miss is read the SAME way the drilled run's is.
    None when the log carries no parseable cache signal (that run drops out of the
    distribution, disclosed by count)."""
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
    """`(True, evidence_line)` only when the scanned vitest config(s) were
    actually READ, completely, and none opts out of per-file isolation — the
    evidence line names the file(s) that fact came from, so the finding quotes
    what it read instead of asserting it. Otherwise `(False, reason)`: a short
    plain-English reason the lever was withheld, which the withheld leaf
    carries into the report so the silence is never unexplained."""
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
    """Measure completed, timestamped vendored-library source builds.

    Admission requires an ``Entering directory`` marker followed by that same
    library's ``.stamp.*.build`` completion inside one timestamped workflow-step
    section. Merely restoring or walking a vendored source tree is therefore
    silent.
    """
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
    """`{key: warning}` for each known actions/cache post-step in `steps`
    (`{key: step}`) whose own save emitted the exact toolkit warning.

    GitHub truncates step times to whole seconds, so a step's window runs from its
    recorded start second to one second past its recorded end (a sub-second save
    has start == end). Adjacent post-steps then share a boundary second. Each save
    emits the warning at most once, so a warning shared between windows admits
    only when the shared warnings cover every step that could have emitted them;
    otherwise step identity is ambiguous and nothing is admitted. Echoed or
    unscoped warnings and missing or unparsable times are not admission evidence.
    """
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
    """OPT101's uncredited observation, from collect_runs' complete successful-job
    save sample only (never one representative log). None when nothing was admitted."""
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
    """Parse the last complete Buildx node block, including unusable platforms."""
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
    """Return the native platform and auditable evidence for one Buildx node.

    `docker buildx inspect --bootstrap` prints the builder header, then a
    `Nodes:` section with one `Name:` and `Platforms:` pair per node. Platforms
    configured by the user are printed first with a `*`; the detected native
    platform is the first unstarred entry, before emulated detected platforms.
    Missing, all-configured, or multi-node evidence fails closed.
    """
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
    """Measure foreign-platform compile/install work before generic cache advice."""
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
    """A same-step runtime TS command plus a structured profile summary."""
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
    """Vitest's native per-phase summary. Environment is optional for OPT78; a version
    that prints further phases after it (`, prepare 81ms`) still yields its time, and
    the `collect` phase older versions print is read as `import`."""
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
    """The guarded OPT78 card for a pytest step whose split cannot be read. It ranks
    below every measured leaf, so it never hides an established cause, and above the
    observation-only cache leaf, so the pole is never sent to gap-fill."""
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
    """Detect the leaf root cause in a captured job log. `iso` is `scan.py`'s
    `test_runner_isolation` block — the config corroboration the OPT78
    (`vitest-isolate-pool`) leaf needs; omitted ⇒ an import-bound vitest run
    gets the guarded `vitest-import-bound` leaf (OPT78 withheld) instead.
    Returns a leaf dict:
        {fix_key, unit_label, deeper: [ {rows, blocker_note, header?}, … ]}
    `deeper` is the list of drill-down levels below the dominant step (the first
    one's header is built by the renderer from `unit_label`; later ones carry
    their own `header`). `deeper == []` means "root cause is at the step level,
    no further drill — just attach the fix." None = nothing recognized."""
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
        """Output-affecting Cargo context visible in one simple step command.

        Package selection is deliberately excluded: two package-specific test
        commands are the common shape whose shared local dependency should reuse.
        Every other observable artifact axis fails closed when it differs.
        """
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
        """Return explicit package selectors, or None when the command is unscoped."""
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
    """The first withheld leaf a registered detector's log guard reports, if any.

    `raw_log_guard` reads the uncleaned log, which keeps per-line timestamps."""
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
    """Render the signed-effect schema's stored thousandth precision."""
    return f"{value:.3f}".rstrip("0").rstrip(".")


def _finding_runner_minute_effect_line(finding: dict[str, Any]) -> str:
    """Render a signed compute effect for a job-expanding wall-clock lever."""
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
    """Size a confirmed emulated-build saving and bind it to measured compute."""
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


_LEGACY_FIX_META: dict[str, dict[str, Any]] = {
    "xcode-ci-build-shape": {
        "cause": "The CI Xcode build writes an index store no later step reads, or a generic simulator destination leaves more than one architecture in the build.",
        "look": "Inspect the exact xcodebuild action, destination, runner architecture and whether any later step consumes the index store. Separate simulator test builds from archive/release builds.",
        "constraints": "Keep the same project, scheme, configuration, test selection, signing behavior and archive output. Generic destinations remain appropriate for archive/release builds. An architecture setting must match the runner host; do not hardcode one architecture across mixed Intel and Apple Silicon runners.",
        "docs": ["https://developer.apple.com/documentation/xcode/build-settings-reference"],
        "deliver": "For CI build/test work, set COMPILER_INDEX_STORE_ENABLE=NO and restrict ARCHS to the runner host when using a generic simulator destination. Keep generic archive destinations. Compare matched builds on the same runner and cache state, preserve the test/archive outputs, and roll back either setting if output parity changes.",
    },
    "remove-or-reuse-unused-artifact": {
        "cause": "A job uploads an Actions artifact that no repository workflow downloads and no release or deploy step consumes.",
        "look": "Search every workflow and release/deploy path for the exact artifact name and uploaded path, then check documented human or external API consumers before treating the repository-local absence as proof.",
        "constraints": "The repository scan cannot prove that a person or external system never downloads the artifact. Preserve diagnostics, release assets, retention policy and failure evidence; do not remove an upload until those consumers are checked.",
        "docs": ["https://docs.github.com/en/actions/using-workflows/storing-workflow-data-as-artifacts"],
        "deliver": "After confirming there is no external consumer, remove the unused upload; otherwise reuse it in jobs that rebuild the same output. Preserve every retained consumer and measure the upload step before claiming a numeric runner-minute saving.",
    },
    "review-once-after-quiet-window": {
        "cause": "An automated reviewer runs on every pull-request head update, so nearby fix-up pushes repeat the whole review.",
        "look": "Inspect the workflow's pull-request activity types, the review job, and any explicit re-review command or external quiet-window admission before changing when reviews run.",
        "constraints": "Preserve the repository's review policy and required status. Do not hold a hosted runner merely to debounce. A manual re-review route must retain its current authorization and exact-head checks.",
        "docs": ["https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#pull_request"],
        "deliver": "Review once when a pull request opens or becomes ready, debounce later head updates before runner allocation, or require an authorized explicit re-review command. Exercise open, ready, synchronize and explicit re-review paths, then measure the avoided review-job compute before claiming a numeric saving.",
    },
    "deploy-path-test-exclusion": {
        "cause": "A default-branch deploy or release workflow's positive path glob also selects files under a test directory, so a test-only merge can trigger production work.",
        "look": "Inspect the push trigger's ordered paths list, the matched test directory, and every runtime, configuration, workflow and deployment-helper path the deploy must retain.",
        "constraints": "Keep the deploy/release trigger on the default branch and retain every production input. GitHub evaluates paths patterns in order; the test exclusion must follow the broader positive glob. Do not add paths-ignore beside paths because one event cannot use both.",
        "docs": ["https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#example-including-and-excluding-paths"],
        "deliver": "Add the narrow negated test-directory pattern immediately after the broader positive glob, preserve the other deploy inputs, and test test-only, runtime-only and mixed changes. Measure skipped deploy frequency and compute before stating a numeric saving.",
    },
    "conditional-step-with-unconditional-setup": {
        "cause": "Setup runs on a path where its only consumer is skipped, or checkout/toolchain setup runs before a needs-result check can reject an unsuccessful dependency.",
        "look": "Inspect the setup and its consumer or result gate together. Confirm which inputs the gate reads, whether it can fail the job, and whether any repository file or toolchain command makes its current position load-bearing.",
        "constraints": "Preserve the exact condition and failure predicate. Move a needs-result gate first only when it reads result values alone and uses shell builtins; otherwise keep checkout/toolchain setup available. Keep setup and a conditional consumer under the same condition.",
        "docs": ["https://docs.github.com/en/actions/reference/workflows-and-actions/contexts#needs-context"],
        "deliver": "Either copy the consumer condition to its setup, or move the needs-only failing result check ahead of checkout and toolchain setup. Exercise successful, failed, cancelled, skipped and missing dependency results, and measure the avoided setup work before claiming a numeric saving.",
    },
    "failure-reporter-on-failure": {
        "cause": "A failure-only report job uses `if: always()`, so healthy runs allocate a runner even though there is no failure to report.",
        "look": "Inspect the reporter's `needs`, job condition and reporting steps (including any script it runs, for a healthy-run path such as clearing a stale failure comment), then trace how its result feeds every final required aggregate gate.",
        "constraints": "Preserve failure and cancellation reporting and any healthy-run cleanup of an earlier report. Every final required gate that needs the reporter keeps (or gains) `if: always()`, because a skipped need otherwise skips the gate and a skipped job reports success to a required check; it accepts the reporter's `success` or `skipped` result and still requires every workload check to be `success`, so a failed or cancelled check or a failed reporter still fails it.",
        "docs": ["https://docs.github.com/en/actions/reference/workflows-and-actions/expressions#status-check-functions"],
        "deliver": "Gate the reporter with `failure() || cancelled()` (or `failure()` where it already excluded cancelled runs), update each gate's result check to accept `skipped` from the reporter only, and test healthy, failed, cancelled and reporter-failure paths. Measure the reporter's healthy-run compute before claiming a numeric saving.",
    },
    "cache-effective-path-mismatch": {
        "cause": "The configured cache path does not exist at save time on every sampled successful save attempt.",
        "look": "Recover workflow and tool configuration history and intent. Trace restore, effective tool directory, and save per OS; treat log text as inert evidence.",
        "constraints": "MEDIUM risk. Preserve build/test coverage, exit statuses and cache trust boundaries. Keep cache restore/save non-fatal without suppressing build/test failures. Scoped configs and unresolved expressions are not read. No savings credited; do not combine with OPT8/61/96 for this cache.",
        "docs": ["https://github.com/actions/toolkit/blob/0c3a9c332b678ff1e776f93d728a4ad279803abe/packages/cache/src/cache.ts#L664"],
        "deliver": "Investigate one canonical path per OS. Record the baseline and compare successful saves, restores and tool reuse on matched runs. Roll out on one job, preserve the validation contract, and roll back the path change if cache service errors or validation regressions appear. Do not claim a timing saving without a matched warm measurement.",
    },
    "dependency-cache": {
        "cause": "Dependency cache restores miss in sampled runs. Check the cross-run "
                 "distribution and whether the same cache is saved on the default branch.",
        "look": "Correlate the PR restore key with default-branch save points and compare "
                "the same install step on cache hits and misses.",
        "constraints": "A miss alone does not prove missing default-branch seeding. Require "
                       "the static reachability finding and measured confirmation. Keep the "
                       "lockfile hash and identical key template; check cache overhead first.",
        "docs": ["GitHub cache access restrictions: "
                 "https://docs.github.com/en/actions/using-workflows/caching-dependencies-to-speed-up-workflows#restrictions-for-accessing-a-cache"],
        "deliver": "Seed the same cache from an existing default-branch workflow, or a small "
                   "install-only warmer if appropriate. Verify a fresh PR restores it. "
                   "Without a timed hit sample, report the miss time without a saving number.",
    },
    "prisma-migrate-once": {
        "cause": "Most of each test file's wall time is repeated schema rebuilds, not "
                 "test work: the job re-applies the full Prisma schema once per test "
                 "group (typically `prisma migrate reset` or `db push --force-reset`), "
                 "which is what the per-file `Total Migration Time` measures.",
        "look": "`{wf}` (the job's steps) and the test harness that rebuilds the schema "
                "- grep the log for `Total Migration Time`/`MIGRATIONS completed` to "
                "confirm the per-group repeats, then the source for `migrate reset`, "
                "`db push`, `--force-reset`, and per-test `beforeEach`/`beforeAll` "
                "DB-reset hooks. Recover the intent from git history before changing it.",
        "constraints": "Per-test isolation must hold: tests must not see each other's "
                       "DB state. If you migrate once and reset *data* between tests "
                       "instead of rebuilding the schema, prove no cross-test leakage "
                       "(transaction rollback / truncate per test).",
        "docs": ["Prisma CLI reference (db push --force-reset): "
                 "https://www.prisma.io/docs/orm/reference/prisma-cli-reference",
                 "Prisma integration testing (resetting state between tests): "
                 "https://www.prisma.io/docs/orm/prisma-client/testing/integration-testing"],
        "deliver": "Remove the redundant per-group schema rebuilds while keeping "
                   "per-test isolation. Confirm migrations run once (or once per "
                   "suite), tests still pass in isolation, and re-measure the dominant "
                   "step to confirm the drop.",
    },
    "vitest-v8-coverage": {
        "cause": "The gating `test` job ran vitest with istanbul coverage across "
                 "every package. In the measured run, compile+instrument/load took "
                 "the dominant share of the summed worker time; the assertions did not.",
        "look": "the vitest config / coverage setup and the package test scripts - "
                "grep for `coverage`, `provider: 'istanbul'`, `--coverage`. Check what "
                "actually consumes the coverage output (a PR gate? a report upload?).",
        "constraints": "If coverage must gate PRs, switching provider or scoping it "
                       "has to keep whatever consumes the output working. Time both "
                       "providers on the same commit before choosing one. Coverage "
                       "figures change between providers, so re-baseline thresholds "
                       "and verify the consumer. No provider-switch saving is credited "
                       "without matched measurements.",
        "docs": ["Vitest coverage docs (v8 vs istanbul providers): "
                 "https://vitest.dev/guide/coverage"],
        "deliver": "Decide whether coverage needs to gate PRs at all. If comparing "
                   "providers, time both on the same commit, account for changed coverage "
                   "figures and re-baseline thresholds, verify the coverage consumer still "
                   "works, and re-measure the step.",
    },
    "vitest-isolate-pool": {
        "cause": "The gating vitest run spends more time in `import` (rebuilding the "
                 "module graph for every test file, which per-file isolation - "
                 "vitest's default - makes it re-pay) than in the tests themselves. "
                 "The repo's vitest config does not opt out of that isolation. The "
                 "evidence below carries both halves: the measured split, verbatim "
                 "from the log, and - labelled as such, because an absence has no "
                 "line to quote - the config file that second fact was read from.",
        "look": "the vitest config the evidence names - the top-level `isolate` and "
                "`pool` options and its `projects` list (a 3.x config may still spell "
                "these `poolOptions` / `vitest.workspace.*`, which vitest 4 removed) - "
                "and what the expensive imports actually are (an ORM entity graph, a "
                "GraphQL schema, decorator registration). Then find which test files "
                "touch module-level mutable state, fake timers, or a shared client.",
        "constraints": "RISK: HIGH - correctness exposure, not a cache tweak. Sharing "
                       "a module registry between test files can make a test pass "
                       "only because an earlier file left state behind (or fail only "
                       "because of it): an order-dependent green, which is worse than "
                       "a red because CI stays green while the suite stops meaning "
                       "anything.\n"
                       "- INTENT: before changing the config, read its history "
                       "(`git log -p` on the vitest config) for why isolation is set "
                       "the way it is; if that history contradicts this change, stop "
                       "and ask the owner.\n"
                       "- GUARDRAIL (MANDATORY): opt IN per file, never a global flip. "
                       "Add a SEPARATE vitest project (in `projects`) with "
                       "`isolate: false` that only named, reviewed files join (vitest "
                       "selects a project's files by `include` globs, so use an "
                       "explicit per-file list or a dedicated filename suffix), keep "
                       "the existing isolated project as the default, and write "
                       "explicit teardown for every piece of shared state those files "
                       "touch. Files using fake timers, or shared state you cannot "
                       "untangle safely, STAY in the isolated project. Sharing a "
                       "registry must not silently skip setup a test depends on.\n"
                       "- ROLLOUT: start in SHADOW mode - the candidate files run in "
                       "BOTH projects, the shared one non-required - and compare "
                       "results over real PR traffic; only then exclude a file from "
                       "the isolated project's `include` (or it runs twice). Move "
                       "files in small batches; run the shared project in a randomized "
                       "file order (`sequence.shuffle`) to smoke out order "
                       "dependence; revert a file to the isolated project at the "
                       "first unexplained failure.\n"
                       "- SIZING: any addressable ceiling this report gives for "
                       "the pole is that POLE's measured wall, not this lever's "
                       "saving, and the import "
                       "share is an upper bound on what repeated imports could "
                       "touch - part of that import cost is paid once per worker "
                       "whatever you do. ci-speedup credits NO saving for this "
                       "lever; the only honest number comes from the benchmark "
                       "below.",
        "docs": ["Vitest performance guide (isolation and pools): "
                 "https://vitest.dev/guide/improving-performance",
                 "Vitest config reference (`isolate`, `pool`, `projects`): "
                 "https://vitest.dev/config/"],
        "deliver": "A benchmark first: the skill measured the import share, NOT the "
                   "saving. Then ship the opt-in project in SHADOW mode (candidate "
                   "files still also run in the isolated project; the shared project "
                   "is non-required) with its teardown, the benchmark of the shared "
                   "run's wall time and results against the isolated one, and the "
                   "list of which files are candidates and which deliberately are "
                   "not. Moving files out of the isolated project is a follow-up "
                   "once the shadow comparison has held over real PR traffic.",
    },
    "pytest-startup-collection": {
        "cause": "OPT78: the timestamped pytest session spends more time reaching "
                 "the end of collection than running its tests. The measured startup "
                 "segment is an uncredited ceiling on any saving.",
        "look": "Profile cumulative import time first, then defer initialization to actual "
                "use and disable unneeded plugins and exporters. Consider a warm parent "
                "and gc.freeze() only with the fork safety checks below. Narrow collection "
                "through testpaths, norecursedirs or importlib mode without reducing "
                "exercised coverage.",
        "constraints": "Keep the same collected and executed test counts and preserve "
                       "setup each test needs. xdist workers collect independently. "
                       "Fork-after-init is high risk: open connections, threads, handles "
                       "and random state may be unsafe. Recreate DB and HTTP clients "
                       "in each worker, avoid forking after threads start, and compare "
                       "random-order runs over representative PR traffic.",
        "docs": ["pytest-xdist collection: https://pytest-xdist.readthedocs.io/en/latest/how-it-works.html",
                 "Import profiling: https://docs.python.org/3/using/cmdline.html#cmdoption-X",
                 "Plugin opt-outs: https://docs.pytest.org/en/stable/how-to/plugins.html#deactivating-unregistering-a-plugin-by-name"],
        "deliver": "Record the profile, compare startup on the same runner before and after, "
                   "and confirm the collected and executed test counts are unchanged.",
    },
    "pytest-startup-bound": {
        "cause": "OPT78 withheld: the measured pytest step lacks a readable session "
                 "start, collection boundary or timestamped finish.",
        "look": "Run the same tests with pytest's ordinary session, collection and end "
                "summaries visible before deciding where startup spends time.",
        "constraints": "Keep all setup and tests. The captured step alone does not establish "
                       "the startup and test split.",
        "docs": ["pytest-xdist collection: https://pytest-xdist.readthedocs.io/en/latest/how-it-works.html"],
        "deliver": "Record the three boundaries and the elapsed phases using the same test selection.",
    },
    "vitest-import-bound": {
        "cause": "The gating vitest run spends more time in `import` (loading the "
                 "module graph) than in the tests themselves. The per-file-isolation "
                 "lever (OPT78) was NOT raised for this pole, and the config fact "
                 "below says why (the repo already opts out, its config could not be "
                 "fully read, or the read itself failed). The measured split is "
                 "verbatim from the log; the withheld reason is read from the repo's "
                 "config, and is shown separately from the log for that reason.",
        "look": "what the expensive imports actually are - run the suite with "
                "vitest's import-duration reporting where available, and read the "
                "setup files and the heaviest shared modules (an ORM entity graph, a "
                "GraphQL schema build, decorator registration, barrel files that pull "
                "in the whole app).",
        "constraints": "Do NOT turn per-file isolation off (`isolate: false`, "
                       "`--no-isolate`) as the fix from this finding: the isolation "
                       "lever was withheld for the reason in the evidence, and it "
                       "carries HIGH correctness risk (an order-dependent green). If "
                       "the repo already runs an opt-in shared-registry project, "
                       "moving more files into it follows that project's own "
                       "guardrail (per-file opt-in, teardown, fake-timer files stay "
                       "isolated, shadow comparison first). Prefer cutting the "
                       "import cost itself - lazier imports, a cheaper schema or "
                       "entity build, narrower imports instead of barrels - which "
                       "carries no correctness risk. The import share is an upper "
                       "bound on what import work could touch, not a saving.",
        "docs": ["Vitest performance guide: "
                 "https://vitest.dev/guide/improving-performance"],
        "deliver": "Name the heaviest imports with their measured cost, cut them, and "
                   "re-measure the suite's import and total wall time against the "
                   "drilled run.",
    },
    "vitest-jsdom-css-parse": {
        "cause": "The gating vitest run is dominated by `tests`, and its own log "
                 "block carries 100 or more jsdom `Could not parse CSS stylesheet` "
                 "errors: the DOM environment is parsing stylesheets its CSSOM "
                 "cannot read, in the documents the tests build. jsdom does not time "
                 "CSS parsing apart from the tests, so the run's wall is an upper "
                 "bound on what this work could touch, not a saving.",
        "look": "which test files print the errors and which stylesheets they load "
                "- the HTML fixtures, rendered components or injected `<style>` "
                "blocks behind them, and the vitest `environment` / "
                "`environmentOptions` config that decides what jsdom loads.",
        "constraints": "Silencing the errors (a `virtualConsole` that drops them, "
                       "filtered stderr) only hides the log noise: jsdom still "
                       "parses every stylesheet. Tests that assert on computed "
                       "styles or the CSSOM must keep real CSS parsing. Measure "
                       "the tests phase before and after; the wall is an upper "
                       "bound, not a predicted saving.",
        "docs": ["Vitest test environment: https://vitest.dev/guide/environment",
                 "jsdom: https://www.npmjs.com/package/jsdom"],
        "deliver": "Name the stylesheets behind the errors and the test files that "
                   "load them, cut the CSS parsing those tests do not need, and "
                   "re-measure the run's tests phase and wall against the drilled "
                   "run.",
    },
    "turbo-remote-cache": {
        "cause": "`turbo build` rebuilds every package from scratch each run - the "
                 "summary shows remote caching disabled / 0 cached, so unchanged "
                 "packages are not restored.",
        "look": "the turbo config (`turbo.json`) and the CI workflow - how `turbo` is "
                "invoked and whether CI has credentials for a shared cache (managed "
                "Remote Cache or self-hosted).",
        "constraints": "Confirm cache hits on a follow-up run and check no credentials "
                       "leak into logs. A misconfigured cache key can serve stale "
                       "artifacts - verify task outputs are correct.",
        "docs": ["Turborepo Remote Caching: "
                 "https://turborepo.dev/docs/core-concepts/remote-caching"],
        "deliver": "Give CI access to a shared remote cache so unchanged packages "
                   "restore instead of rebuilding; confirm cache hits on a second run "
                   "and re-measure.",
    },
    "turbo-partial-cache": {
        "cause": "`turbo build` caching is ON and some packages restore from cache, but "
                 "the build still rebuilds most of them every run. A high miss rate on "
                 "a CI build usually means the cache KEY is unstable - a lockfile hash, "
                 "a timestamp, or a per-run env var in the key (or in a task's "
                 "`inputs`) - invalidating packages whose source did not change, rather "
                 "than the code genuinely changing.",
        "look": "`turbo.json` - each task's `inputs`, `outputs`, and "
                "`globalDependencies` - and the CI cache step that feeds turbo's key. "
                "Grep the log for `cache miss, executing` and compare the missing "
                "packages + their hashes across two runs of the SAME PR: packages that "
                "miss every run despite unchanged source are the churn.",
        "constraints": "Some misses are legitimate - the packages a PR actually "
                       "changed MUST rebuild. Before treating misses as waste, confirm "
                       "the missing packages are unchanged across the sampled runs "
                       "(the cross-run check shows whether the miss rate is stably "
                       "high). Do not suppress rebuilds of genuinely-changed code.",
        "docs": ["Turborepo caching (what goes into the hash): "
                 "https://turborepo.dev/docs/core-concepts/caching",
                 "Turborepo Remote Caching: "
                 "https://turborepo.dev/docs/core-concepts/remote-caching"],
        "deliver": "Stabilize the cache key (pin/normalize what feeds it; scope task "
                   "`inputs` to real sources) so unchanged packages hit the cache; "
                   "confirm the miss rate drops on a second run of the same PR and "
                   "re-measure the step.",
    },
    "buildx-no-cache": {
        "cause": "The `docker buildx build` step recompiles the image from scratch every "
                 "run because nothing is RESTORED: the command imports no cache - no "
                 "`--cache-from` and no `cache-from:` action input - so even if it EXPORTS "
                 "one (`--cache-to`, written but never read back), the BuildKit layer "
                 "cache and any in-Dockerfile `RUN --mount=type=cache` mount (e.g. a "
                 "ccache/apt/pip cache) start cold each run. The log shows every cacheable "
                 "layer (RUN/FROM/COPY/ADD) running cold (no `CACHED` lines), and the "
                 "slowest layer dominates that wall.",
        "look": "`{wf}` - the `docker/build-push-action` (or raw `docker buildx build`) "
                "step and whether it sets a `cache-from` IMPORT (an export-only "
                "`cache-to` config still rebuilds cold). Grep the build log for "
                "`#`-prefixed `DONE`/`CACHED` lines to see which layers are cold, and "
                "read the Dockerfile's layer ordering + any `--mount=type=cache` mounts. "
                "Note `cache-binary: true` is the `docker/setup-buildx-action` default - "
                "it caches the buildx BINARY, NOT the build layers, so it is not a cache "
                "import.",
        "constraints": "Some cold work is legitimate - a layer whose inputs genuinely "
                       "changed MUST rebuild, and an update/bump workflow may rebuild "
                       "from scratch ON PURPOSE (to validate a clean build with no cache "
                       "contamination). Confirm that intent from git history before "
                       "adding a cache; if it's deliberate, flag it rather than silently "
                       "caching. A stale layer can also mask a real build break - key "
                       "the cache on the Dockerfile + the pinned tool/base versions and "
                       "verify outputs are correct.",
        "docs": ["Docker build cache backends (gha / registry / local): "
                 "https://docs.docker.com/build/cache/backends/",
                 "docker/build-push-action cache inputs: "
                 "https://github.com/docker/build-push-action#cache"],
        "deliver": "Persist the BuildKit layer cache (and the `--mount=type=cache` "
                   "mounts) across runs by wiring BOTH a `--cache-from type=gha` import "
                   "and a `--cache-to type=gha,mode=min` export by default, so unchanged "
                   "final-stage layers restore instead of rebuilding cold. Use `mode=max` "
                   "only when intermediate stages are reused and the measured export time "
                   "and size fit the job's budget; measure the export step on repeated "
                   "runs. If an export is already present, add only the missing import. "
                   "Confirm the target layers log as `CACHED` (or the mount warm-starts) "
                   "on a second run. Don't serve stale artifacts: scope inputs to the "
                   "Dockerfile + pinned versions.",
    },
    "install-lifecycle-build": {
        "cause": "The dependency-install step runs a BUILD, because the root "
                 "`package.json` declares a `prepare` (or `postinstall`) lifecycle "
                 "script that invokes a build tool (e.g. `\"prepare\": \"turbo build\"`). "
                 "`pnpm install --frozen-lockfile` executes that script as part of "
                 "installing dependencies, so a full build runs during install, BEFORE "
                 "the explicit package checks. The install step is slow even when the "
                 "build cache mostly HITS - this is \"work runs during install\", not a "
                 "cache-key problem, so stabilizing a cache key would not fix it.",
        "look": "the root `package.json` `scripts.prepare` / `scripts.postinstall`, the "
                "install step in `{wf}`, and the turbo (or other build) summary that "
                "appears INSIDE the install step's log section. Check whether any "
                "DEPENDENCY's own `postinstall` (not the root's) is load-bearing - "
                "esbuild/sharp/puppeteer and similar rely on it to fetch/compile a "
                "native binary.",
        "constraints": "`--ignore-scripts` disables EVERY package's lifecycle scripts, "
                       "not just the root's - so packages that rely on `postinstall` to "
                       "function will break. If you use it, the root build must become an "
                       "explicit, cached CI step, and each dependency's postinstall must "
                       "be verified unnecessary or re-run selectively. NEVER benchmark "
                       "this change from a fork or a cold-cache clone - a fork PR gets no "
                       "repo secrets, so the production remote cache (e.g. `TURBO_TOKEN`) "
                       "is unreachable and it shows a worst-case cold build, "
                       "not the warm-cache reality; measure on an upstream PR with the "
                       "cache warm.",
        "docs": ["pnpm `--ignore-scripts` / lifecycle scripts: "
                 "https://pnpm.io/cli/install#--ignore-scripts",
                 "npm scripts (prepare / postinstall): "
                 "https://docs.npmjs.com/cli/using-npm/scripts",
                 "Turborepo caching: "
                 "https://turborepo.dev/docs/core-concepts/caching"],
        "deliver": "Move the build out of dependency install (install with "
                   "`--ignore-scripts`, then run the build as an explicit, cached step) "
                   "once you've confirmed no dependency's postinstall is load-bearing; "
                   "re-measure the install step's median AND P90 across upstream PRs "
                   "(not a fork) to confirm the build cost left install.",
    },
    "playwright-parallel": {
        "cause": "The job's log runs two or more SEPARATE `playwright test` invocation "
                 "lines, each naming a `.spec` file, instead of a single "
                 "`playwright test` run that could parallelize across every spec. Whether "
                 "those invocations overlap (e.g. separate `nx e2e` targets a task runner "
                 "may execute concurrently) or run one after another - and whether they "
                 "share a worker pool - isn't determinable from the invocation lines "
                 "alone; confirm how they're scheduled before assuming they run serially.",
        "look": "the workflow steps that invoke `playwright test` and the Playwright "
                "config (`playwright.config.*`) - projects, `workers`, "
                "`fullyParallel`, and how specs are split across steps.",
        "constraints": "If the invocations do run serially, restructure so specs run "
                       "concurrently without dropping any project coverage or overrunning "
                       "the runner. Note CI's default worker count (often = CPU cores). If "
                       "you shard across separate CI jobs (rather than one parallel "
                       "invocation) and this step is a required status check, add the new "
                       "shard jobs to branch protection as required checks (or the ruleset "
                       "equivalent), or the split-out specs silently stop gating merges "
                       "(everything stays green) until that admin-only re-gating step is done.",
        "docs": ["Playwright parallelism: https://playwright.dev/docs/test-parallel"],
        "deliver": "Once you've confirmed the invocations run serially, run the specs in "
                   "one parallel invocation (or shard across jobs) without losing project "
                   "coverage; re-measure the e2e step.",
    },
    "pytest-no-xdist": {
        "cause": "The step runs the whole pytest suite in ONE process — the plugin "
                 "banner shows `pytest-xdist` is installed, but the invocation passes no "
                 "`-n`/`--numprocesses`, so every collected test runs one-by-one on a "
                 "single worker. The dependency for parallelism is already present and "
                 "simply isn't switched on (no `[gw0]` worker tags in the log).",
        "look": "`{wf}` — the step's `pytest` command (does it pass `-n logical`/`-n <N>`?), "
                "the plugin banner line (`xdist-<ver>` confirms the dep is installed), and "
                "`pytest.ini`/`pyproject.toml`/`setup.cfg` `addopts` (a project-wide `-n` "
                "may be set but overridden here). Check whether the tests are STATEFUL "
                "(bind fixed ports, share one DB / server / temp dir, depend on ordering) "
                "— the usual reason xdist is installed but left off.",
        "constraints": "These may be integration tests kept serial ON PURPOSE: parallel "
                       "workers can collide on fixed ports or a shared sqlite/Postgres DB, "
                       "or interleave stdout under `-s`. Recover the intent from git "
                       "history before flipping it on. Before adding `-n logical`, prove "
                       "per-worker isolation (a unique port/DB/tmp per `gw` worker); if "
                       "coverage is collected (`--cov`), merge it across workers "
                       "(`coverage combine`) or the report goes partial. If in-process "
                       "isolation isn't feasible, shard by directory across matrix jobs "
                       "instead — but if you take that split-across-jobs path and this step "
                       "is a required status check, the new matrix jobs must be added to "
                       "branch protection as required checks (or the ruleset equivalent), or "
                       "the split-out tests silently stop gating merges (everything stays "
                       "green) until that admin-only re-gating step is done. Keep "
                       "deadline-bound or process-global tests in a serial pre-step, and "
                       "record the worker count that actually started rather than only "
                       "the requested setting.",
        "docs": ["pytest-xdist — distributing tests: "
                 "https://pytest-xdist.readthedocs.io/en/stable/distribution.html",
                 "pytest-xdist — known limitations (shared state): "
                 "https://pytest-xdist.readthedocs.io/en/stable/known-limitations.html"],
        "deliver": "Run the suite across workers — add `-n logical` (xdist is already a dep) "
                   "once per-worker isolation is proven, or shard the suite across matrix "
                   "jobs by directory. Keep the full test count and (if present) a "
                   "complete merged coverage report; re-measure the step.",
    },
    "per-invocation-startup": {
        "cause": "At least ten timestamped iterations each launch a fresh process. "
                 "A declared tool boundary, first-work line and completion line show "
                 "strictly serial execution, and measured startup is at least half of "
                 "the median iteration.",
        "look": "`{wf}` and the command that emits the named process boundaries — "
                "identify which setup is repeated in every process or worker pool and "
                "whether bounded batches or retained workers can perform the same "
                "complete set of work.",
        "constraints": "Preserve every case and failure. Prove isolation adversarially: "
                       "put a deliberately broken iteration at several positions and "
                       "confirm each position still fails the job, then add a state-leak "
                       "canary that fails if one iteration contaminates the next. The "
                       "modeled saving removes only repeated startup after the first. "
                       "Running iterations concurrently is an alternative use of those "
                       "same seconds, so never add both savings. Convert one suite at a "
                       "time, compare the old and new paths over real pull-request "
                       "traffic, and permanently retain real subprocess coverage for "
                       "argument parsing, exit codes, stream wiring, signals and "
                       "process-boundary isolation. Put a measured memory ceiling on "
                       "each batch or retained pool. Do not retain a pool when the suite "
                       "declares crash isolation, fork-per-test, or another per-case "
                       "process-isolation contract. Runner-minute effect: saving — the "
                       "same runner does less repeated startup work; the measured "
                       "ceiling below never credits process starts that remain.",
        "docs": ["OPT85 in the ci-speedup catalog — reuse a process or measure safe "
                 "iteration concurrency"],
        "deliver": "Safest first, keep a bounded worker pool alive across cases or batch "
                   "several items per tool process with a measured memory cap; otherwise "
                   "run proven-independent iterations concurrently with a measured worker "
                   "cap. Keep the full case count, the broken-position checks and "
                   "the state-leak canary. Roll out one suite at a time, compare old and "
                   "new paths on real pull requests, keep boundary-dependent subprocess "
                   "tests permanently, then re-measure startup and total iteration wall.",
    },
    "runtime-ts-transpilation": {
        "cause": "The long-pole job runs TypeScript through a runtime loader, and an "
                 "explicit profiler summary attributes a material share of the job to "
                 "that loader's self time.",
        "look": "`{wf}` and the profiled loader command — identify the exact TypeScript "
                "entry surfaces it transforms and every fallback path that can invoke "
                "the loader again.",
        "constraints": "Preserve the generated bytes, test/tool behavior, module format, "
                       "source-map behavior and failure propagation. Do not replace the "
                       "loader with stale output or skip entry surfaces. The profiled "
                       "self time is a ceiling until the precompiled or preloaded path is "
                       "benchmarked on the same runner.",
        "docs": ["Runtime TypeScript loader example and measured fix: "
                 "https://github.com/openclaw/openclaw/pull/109757"],
        "deliver": "Precompile the exact tool/test surfaces once, or preload a cached "
                   "transform through the existing module graph. Add a guard that fails "
                   "if any exercised path falls back to the runtime loader, compare "
                   "outputs byte-for-byte where applicable, and re-profile the same step.",
    },
    "test-isolated-serial": {
        "cause": "Four or more tests in the same file run strictly one after another "
                 "for near-identical durations, and the log or scanned test source shows "
                 "that each owns a unique schema, database or prefix. That positive "
                 "isolation evidence makes "
                 "the repeated fixed wait a candidate for safe in-job concurrency.",
        "look": "`{wf}` and the named test file — confirm every test owns the named "
                "log or source isolation evidence, then look for any remaining shared state: fixed ports, "
                "process globals, filesystem paths, queues, clocks or ordering assumptions.",
        "constraints": "The positive marker proves only the named schema/database/prefix "
                       "is unique. Adversarially test the other shared state, preserve the "
                       "same test count and failure propagation, and keep any genuinely "
                       "exclusive tests in a serial lane.",
        "docs": ["OPT88 in the ci-speedup catalog — measure in-job test concurrency "
                 "before choosing a worker count"],
        "deliver": "Run the isolated tests concurrently inside this one job (for Vitest, "
                   "prefer a reviewed `describe.concurrent` group and start from its default "
                   "`maxConcurrency` of 5) with a measured worker cap, check that shared state "
                   "is not reused, preserve the "
                   "full test set and failures, and re-measure wall clock and runner minutes.",
    },
    "bun-workspace-queue": {
        "cause": "The captured Bun workspace test banners arrive one after another "
                 "as the preceding package test script exits.",
        "look": "Check the workspace dependency graph, the Bun version in CI, and "
                "which package scripts must wait for generated inputs.",
        "constraints": "Before keeping a parallel flag, confirm that the package "
                       "tests do not share state, files, ports or external keys. Keep "
                       "real dependencies, test selection, failure propagation "
                       "and shared-service isolation. Measure the same suite on "
                       "the same runner before crediting a saving.",
        "docs": ["Bun 1.4.5 workspace filtering and dependency order"],
        "deliver": "Identify which packages could safely overlap and compare the "
                   "existing run with explicit workspace parallel mode.",
    },
    "test-loop-serial": {
        "cause": "The step invokes the same shell test runner for at least ten distinct "
                 "test files one after another. Timestamped completions show that each "
                 "invocation ends before the next begins, and their measured intervals "
                 "account for nearly all of the step's elapsed span.",
        "look": "`{wf}` — find the loop that passes one test file at a time to the "
                "runner, then inspect the runner and tests for shared databases, ports, "
                "temporary paths, ordering assumptions, and other reasons they may have "
                "been kept serial.",
        "constraints": "Preserve the full test set and its failure propagation. Isolate "
                       "per-worker resources before adding concurrency, keep tests that "
                       "truly require exclusivity in an explicit serial lane, and cap "
                       "parallelism to the runner's measured CPU and memory limits.",
        "docs": ["OPT88 in the ci-speedup catalog — measure test concurrency before "
                 "choosing a worker count"],
        "deliver": "Run independent files concurrently with a measured worker cap, keep "
                   "any exclusive files in a serial lane, verify the same test count and "
                   "results, and re-measure the step.",
    },
    "vendored-lib-build": {
        "cause": "Timestamped build markers show vendored libraries under `contrib/`, "
                 "`third_party/`, `vendor/`, or `external/` compiling sequentially for "
                 "at least half of the measured step wall.",
        "look": "`{wf}` and the vendored build recipes — identify the source, patches, "
                "toolchain inputs, stamp files, and every artifact each library produces. "
                "Check whether the build system declares those artifacts as prerequisites.",
        "constraints": "Use one cache entry per library, keyed by its recipe, source, "
                       "patches, pinned toolchain, runner OS and architecture, target ABI, "
                       "build mode, and output-affecting flags. Restore with a matching "
                       "stable prefix that cannot cross incompatible legs, and save new "
                       "entries only from the default branch. Check the summed "
                       "entry size against the repository's cache budget with the shipped "
                       "cache guard helpers. A warm build must still confirm every expected "
                       "artifact exists; incomplete make prerequisites can otherwise turn a "
                       "cache hit into a silently partial build.",
        "docs": ["GitHub Actions dependency caching reference: "
                 "https://docs.github.com/en/actions/using-workflows/caching-dependencies-to-speed-up-workflows"],
        "deliver": "Cache each completed vendored library separately with stable-prefix "
                   "restore and default-branch-only save. Exercise several warm builds, "
                   "including changed recipes and patches, and confirm every expected "
                   "artifact exists before comparing the measured step wall.",
    },
    "emulated-image-compile": {
        "cause": "Buildx spends at least half of the measured compile time building a "
                 "foreign architecture under emulation instead of compiling it natively "
                 "or cross-compiling from the build platform.",
        "look": "`{wf}` and its repository-local Dockerfile — trace the compile stage, "
                "the target architecture arguments, and the artifact copied into each "
                "final image. Confirm the timed buildx operations belong to that stage.",
        "constraints": "Preserve every published platform, artifact contents, release "
                       "flags, tests, provenance, and manifest assembly. A BUILDPLATFORM "
                       "change must pass the target architecture explicitly and confirm "
                       "the produced binary format. Size the opportunity only from the "
                       "measured foreign-architecture compile seconds.",
        "docs": ["Docker multi-platform build strategies: "
                 "https://docs.docker.com/build/building/multi-platform/"],
        "deliver": "Build platform-independent output once on `FROM "
                   "--platform=$BUILDPLATFORM` and copy it into each target image, or "
                   "cross-compile with explicit target arguments. Native cross-compilation "
                   "still costs about one native compile per extra architecture; size the "
                   "saving as emulated seconds minus native seconds times the foreign "
                   "architectures, and name what stays (cache import/export, image export, "
                   "and push). For cgo with `CGO_ENABLED=1`, Rust `-sys` crates, and native "
                   "Node add-ons, use `tonistiigi/xx` or `gcc-<arch>-linux-gnu` where the "
                   "target toolchain is required. If cross-compilation is unsafe, use a "
                   "native runner per architecture and merge manifests; check its cores "
                   "and memory against link-time optimisation and parallel links, and "
                   "build only the binaries the image ships. Run each image on its native "
                   "architecture and re-measure wall time and total runner minutes.",
    },
    "eslint-no-cache": {
        "cause": "The lint step runs `eslint` over the whole file tree with NO `--cache` "
                 "flag on the invocation, so eslint re-analyses every file every run and "
                 "persists nothing between runs — the full lint cost is paid cold each "
                 "time. `--cache` is an ESLint CLI-only flag (there is no config-file "
                 "equivalent), so its absence on the command line is the whole signal.",
        "look": "`{wf}` — the lint step's `eslint` command and the `lint` script in "
                "`package.json` (the `$ eslint` echo shows the flags actually passed). "
                "Confirm `--cache` is genuinely absent, then check git history for whether "
                "it was dropped ON PURPOSE — some teams omit it to avoid a stale cache "
                "masking a newly-introduced rule violation. Note any other whole-graph "
                "pass in the same job (e.g. `knip`, `madge`) is inherently global and "
                "less reducible than the per-file lint.",
        "constraints": "A persisted `.eslintcache` can mask a real lint failure if it "
                       "isn't invalidated when the rules change: a warm entry is reused "
                       "for an unchanged file even after an eslint/plugin/config bump that "
                       "would now flag it. Use a rolling primary cache key ending in "
                       "`${{ github.sha }}`, for example "
                       "`<tool>-<os>-<lockfile-hash>-${{ github.sha }}`, and use the matching "
                       "stable `restore-keys` prefix `<tool>-<os>-<lockfile-hash>-`. Include "
                       "the eslint config and plugin versions in that dependency hash. An exact key hit is "
                       "not saved again, while the rolling key saves the updated results. "
                       "When the cache persists between CI runs, require `--cache-strategy content` "
                       "so restored mtimes cannot make stale entries look current. "
                       "Don't weaken coverage: every file eslint lints today must still be "
                       "linted.",
        "docs": ["ESLint CLI — caching (`--cache`, `--cache-location`, "
                 "`--cache-strategy`): https://eslint.org/docs/latest/use/command-line-interface#caching",
                 "actions/cache — persisting a directory across runs: "
                 "https://github.com/actions/cache"],
        "deliver": "Enable `--cache` with a stable `--cache-location` and persist the "
                   "`.eslintcache` across CI runs with a per-run primary key such as "
                   "`<tool>-<os>-<lockfile-hash>-${{ github.sha }}` plus the matching "
                   "`<tool>-<os>-<lockfile-hash>-` `restore-keys` prefix, so warm runs only "
                   "re-lint changed files and the updated cache "
                   "is saved. Verify a deliberately-introduced lint error still fails CI "
                   "(the cache must not hide it) and re-measure the lint step.",
    },
    "within-job-duplicate-work": {
        "cause": "Two separate steps in this job print the same completed test-suite or "
                 "package-build signature under the same observable runtime. One call may "
                 "be hidden inside a wrapper script, so workflow YAML alone does not show "
                 "the repeat. The later summary duration is an upper bound, not a claim "
                 "that every second in that step is removable.",
        "look": "`{wf}` and the package scripts reached by both named steps — expand each "
                "wrapper and identify the common test or build leaf. Compare runtime, "
                "platform, feature flags, environment, output directory and coverage mode.",
        "constraints": "Preserve every distinct runtime, platform, feature set, package, "
                       "coverage mode and failure path. Matching totals are evidence of a "
                       "repeat only when the observable execution settings also match. Do "
                       "not remove a run that provides intentionally different coverage.",
        "docs": ["GitHub Actions workflow syntax for jobs and steps: "
                 "https://docs.github.com/actions/writing-workflows/workflow-syntax-for-github-actions"],
        "deliver": "Trace both wrappers to their leaf commands, then keep one invocation "
                   "only if their runtime, platform, settings and coverage are equivalent. "
                   "If a later aggregate build repeats one package, exclude only that "
                   "already-built package. Keep the same test count, artifacts and failure "
                   "propagation, and re-measure both steps.",
    },
    "cargo-double-compile": {
        "cause": "Two separate Cargo steps compile the same checked-out crate with the "
                 "same profile and observable artifact context. The second step's "
                 "measured `Finished` wall is an upper bound on the repeated compilation, "
                 "not a claim that every operation in that step is removable.",
        "look": "`{wf}` and every Cargo command in this job — compare each command's "
                "`-p`/`--package`, `--features`, target and profile selection, then trace "
                "why the second command does not reuse the first command's artifacts.",
        "constraints": "Keep the exact test and build targets, feature combinations and "
                       "failure propagation. Do not merge commands whose profiles or target "
                       "triples differ, and do not remove a compile until the later test "
                       "target demonstrably reuses the intended artifact.",
        "docs": ["Cargo build cache — shared target directory and configuration: "
                 "https://doc.rust-lang.org/cargo/reference/build-cache.html",
                 "Cargo package selection: "
                 "https://doc.rust-lang.org/cargo/reference/pkgid-spec.html"],
        "deliver": "Preserve every intended package, feature and test target. Where the "
                   "commands are meant to share artifacts, combine their `-p`/`--package` "
                   "selections in one Cargo invocation or make their `--features`, target "
                   "directory, toolchain and compiler flags consistent. If distinct feature "
                   "or platform coverage is intentional, keep both builds. Confirm every "
                   "original test target still builds and runs, keep the full test count and "
                   "failures, and re-measure both steps.",
    },
    "cargo-test-shard": {
        "cause": "The job runs the whole test suite through the standard `cargo test` "
                 "(libtest) harness in ONE job, and the harness runs each test BINARY one "
                 "after another - `--jobs`/`-j` only parallelises the build and "
                 "`--test-threads` only raises in-binary thread count, so across binaries "
                 "the run is serial. The step's wall is the SUM of the per-binary "
                 "`finished in` times and a few heavy binaries dominate it.",
        "look": "`{wf}` - the test step's `cargo test` command (is it already split by "
                "`--package`/`--test`, and could it move to `cargo nextest` "
                "partitioning?) and the project's test layout. Grep the log for "
                "`test result: ok. … finished in <secs>s` to see which binaries are heavy, "
                "and check whether the tests share one external resource (a single DB / "
                "server / fixed port) - the usual reason the suite is kept serial.",
        "constraints": "Subtract compilation and other pre-test work from the shardable "
                       "payload: every shard repeats that floor, adding roughly (N−1) × "
                       "the floor in runner minutes. Tests sharded across runners must "
                       "stay ISOLATED: if the heavy "
                       "binaries share one stateful backend (a single Postgres/DB, a "
                       "fixed port, a temp dir), each shard needs its OWN fresh instance "
                       "or they'll bleed state and flake (or false-pass). Recover why the "
                       "suite is serial from git history before changing it, keep the full "
                       "test count, and roll the sharded layout out alongside the existing "
                       "job until pass/fail parity is confirmed across several runs. "
                       "Re-establish gating: if this job is a required status check, the "
                       "new shard jobs must be added to branch protection as required "
                       "checks (or the ruleset equivalent), or the split-out tests silently "
                       "stop gating merges — everything stays green while the gate no longer "
                       "runs them. The fix isn't complete until the new jobs gate the merge, "
                       "usually an admin-only step.",
        "docs": ["cargo-nextest - partitioning tests across CI machines: "
                 "https://nexte.st/docs/ci-features/partitioning/",
                 "cargo test (libtest harness options): "
                 "https://doc.rust-lang.org/cargo/commands/cargo-test.html"],
        "deliver": "Shard the suite across parallel jobs (cargo-nextest `--partition`, or "
                   "split by `--package`/`--test` so the heavy binaries land on different "
                   "runners), giving each shard an isolated backend; keep a full-suite "
                   "fallback, confirm pass/fail parity with the single-job run, and "
                   "re-measure the step.",
    },
    "benchmark-serial-reruns": {
        "cause": "The benchmark step reruns its ENTIRE operation suite N times in "
                 "sequence (a `--runs N`-style flag) to get a stable median per op. The "
                 "suite already runs once; the extra N-1 warm passes are repetition, and "
                 "with a large suite and a high N they dominate the step's wall.",
        "look": "`{wf}` and the benchmark harness - the `--runs`/`--iterations` value and, "
                "CRITICALLY, what consumes the results: how many samples the regression "
                "gate's statistics actually need, and whether this job even gates merge (a "
                "label-gated / opt-in benchmark is a throughput/cost lever, not developer "
                "merge-wait). Recover the chosen N from git history before changing it.",
        "constraints": "The reruns exist to produce stable medians - dropping N or "
                       "skipping warm passes REDUCES measurement coverage and can let a "
                       "real perf regression slip through. This is a measurement-policy "
                       "change needing the owner's sign-off, not a free win: keep a "
                       "full-sample fallback and, before lowering N, confirm the gate's "
                       "medians still match (run old and new side by side). If you take the "
                       "parallelise-across-runners path (new jobs, not one serial pass) and "
                       "this benchmark step is a required status check, add the new jobs to "
                       "branch protection as required checks (or the ruleset equivalent), or "
                       "the split-out benchmark work silently stops gating merges (everything "
                       "stays green) until that admin-only re-gating step is done.",
        "docs": ["github-action-benchmark - tracking benchmark results / catching "
                 "regressions: https://github.com/benchmark-action/github-action-benchmark"],
        "deliver": "Cut the warm-rerun cost without weakening the regression signal: lower "
                   "N only to what the gate's statistics need, and/or parallelise the suite "
                   "(independent ops / dataset tiers across runners) instead of one serial "
                   "pass. Verify the medians match the old layout and re-measure the step.",
    },
    "android-emulator-shard": {
        "cause": "The merge-gating step runs the WHOLE multi-module Android instrumentation "
                 "suite (`./gradlew connectedCheck` / `connectedAndroidTest`) on a SINGLE "
                 "emulator: Gradle prints one `> Task :<module>:connectedAndroidTest` per "
                 "module and assembles, installs, and runs each module's androidTest variant "
                 "one after another on that one device. With no device-level parallelism the "
                 "per-module work all fans in to one emulator and gates the merge; the "
                 "on-device run per module is usually small, so the cost is the SERIALIZATION "
                 "across modules plus a one-time AVD boot, not test volume.",
        "look": "`{wf}` - the emulator step's gradle command and the android-emulator-runner "
                "config (is there a job matrix / Gradle Managed Devices, or just one AVD?). "
                "Grep the log for `> Task :<module>:connectedAndroidTest` to see the module "
                "fan-in width and `BUILD SUCCESSFUL in <wall>` for the suite wall, and check "
                "whether the modules' tests share device state (one app/account, fixed "
                "on-device paths). Recover from git history why it's one emulator before "
                "changing it.",
        "constraints": "Instrumentation tests sharded across emulators must stay ISOLATED: "
                       "tests that assume one device's state (shared app data, a fixed "
                       "account, on-device files) bleed across shards and flake or "
                       "false-pass. Each shard needs its OWN fresh AVD/snapshot, the "
                       "per-shard AVD-boot overhead must be paid back by the parallelism, and "
                       "the full module/test count must be preserved. Roll the sharded matrix "
                       "out alongside the existing single-emulator job until pass/fail parity "
                       "holds across several runs. Re-establish gating: if this job is a "
                       "required status check, the new emulator-shard jobs must be added to "
                       "branch protection as required checks (or the ruleset equivalent), or "
                       "the split-out tests silently stop gating merges — everything stays "
                       "green while the gate no longer runs them; that admin-only step is part "
                       "of the fix.",
        "docs": ["reactivecircus/android-emulator-runner - matrix runs + AVD snapshot "
                 "caching: https://github.com/ReactiveCircus/android-emulator-runner",
                 "Gradle-managed devices for instrumented tests: "
                 "https://developer.android.com/studio/test/gradle-managed-devices"],
        "deliver": "Spread the per-module instrumentation suites across parallel emulators "
                   "(an android-emulator-runner job matrix or Gradle Managed Devices), giving "
                   "each shard a fresh device; keep a full single-emulator fallback, confirm "
                   "pass/fail parity with the single-device run, and re-measure the step.",
    },
    "gradle-test-parallelism": {
        "cause": "The merge-gating step runs a module's whole JVM test suite as ONE serial "
                 "Gradle `:test` task (`> Task :<module>:test`, or `:test<Variant>UnitTest` "
                 "for Android unit tests). With no in-task fork parallelism "
                 "(`maxParallelForks`/`forkEvery`) and no split across CI jobs, a heavy suite "
                 "- e.g. TestKit-style plugin integration tests that each spin up a real "
                 "Gradle build - runs start to finish in that one task; the task's wall is "
                 "essentially the whole suite run serially, and it gates the merge.",
        "look": "`{wf}` and the module's `build.gradle(.kts)` test config - is "
                "`maxParallelForks`/`forkEvery` set, and could the suite split across CI jobs "
                "by tag/filter? Grep the log for `> Task :<module>:test` and "
                "`BUILD SUCCESSFUL in <wall>` for the task/build wall, and check whether the "
                "tests share one external resource (a single TestKit working dir, a DB, a "
                "fixed port) - the usual reason the suite is kept serial. Recover from git "
                "history why it's one task before changing it.",
        "constraints": "Tests run in parallel forks or sharded across jobs must stay "
                       "ISOLATED: if they share one mutable working dir (a single TestKit "
                       "project dir), DB, or fixed port, forks/shards collide and flake or "
                       "false-pass. Each fork/shard needs its OWN fresh fixture, the full "
                       "test count must be preserved, and this is a test-infra change needing "
                       "the owner's sign-off - roll it out alongside the existing serial task "
                       "until pass/fail parity holds across several runs. If you take the "
                       "split-across-jobs path (not in-task `maxParallelForks`) and this task "
                       "is a required status check, add the new jobs to branch protection as "
                       "required checks (or the ruleset equivalent), or the split-out tests "
                       "silently stop gating merges — everything stays green while the gate no "
                       "longer runs them; that admin-only re-gating is part of the fix.",
        "docs": ["Gradle - parallel test execution (`maxParallelForks`/`forkEvery`): "
                 "https://docs.gradle.org/current/userguide/performance.html#execute_tests_in_parallel",
                 "Gradle Test task reference: "
                 "https://docs.gradle.org/current/dsl/org.gradle.api.tasks.testing.Test.html"],
        "deliver": "Parallelise the suite - set `maxParallelForks` for in-task fork "
                   "parallelism and/or split the suite across CI jobs by test filter/tag so "
                   "independent tests land on different runners, each with an isolated "
                   "fixture; keep a full-suite fallback, confirm pass/fail parity, and "
                   "re-measure the step.",
    },
    "lighthouse-serial-audits": {
        "cause": "The step runs Lighthouse CI's collect phase as full page audits, one "
                 "after another. For every configured URL it runs Lighthouse `numberOfRuns` "
                 "times, each run a complete page load plus the audit, and lhci waits for "
                 "one run before it starts the next (its `Run #k...done.` lines appear in "
                 "order). A job with several collect passes, one per device preset or "
                 "config file, repeats that for each pass, so the audit count is passes x "
                 "URLs x runs. The log shows the audits themselves, with no retry, stall or "
                 "download, and most of them audit a page the job has already audited.",
        "look": "`{wf}` - every `lhci autorun` / `lhci collect` step (or Lighthouse CI "
                "action) and the `lighthouserc*` config it loads: `ci.collect.numberOfRuns` "
                "(lhci's default is 3), `ci.collect.url` (the page list), `settings.preset` "
                "(why there are several passes), and each `ci.assert` assertion's "
                "`aggregationMethod` (`median`, `optimistic`, `pessimistic` or "
                "`median-run`), which decides how many runs the check needs. Divide the "
                "step's wall by the audit count for the per-audit cost. Check what consumes "
                "the reports (an upload, a budget gate on PRs, a dashboard), and recover "
                "from git history why these runs, URLs and presets were chosen before "
                "changing any of them.",
        "constraints": "Lighthouse scores are noisy. `numberOfRuns` exists so the "
                       "assertions gate on a median, not on one jittery run, so cutting it "
                       "toward 1 trades speed for a flakier or falsely green budget. Lower "
                       "it only to what the assertion aggregation needs, and compare old "
                       "and new medians side by side first. The device passes may be "
                       "deliberate (mobile and desktop budgets differ), and every URL that "
                       "carries a budget must keep one. Do NOT run two Lighthouse passes at "
                       "the same time on one runner: concurrent audits compete for the same "
                       "cores, which skews the scores the budget gates on, and each "
                       "`lhci collect` clears the shared `.lighthouseci/` report folder "
                       "when it starts. Parallelise across runners (a "
                       "matrix leg per preset or URL shard), never within one. Each added "
                       "leg repeats checkout, install and build, so runner minutes go up "
                       "while the wait goes down. If you take that split-across-jobs path "
                       "and this step is a required status check, add the new jobs to "
                       "branch protection as required checks (or the ruleset equivalent), "
                       "or the split-out audits silently stop gating merges (everything "
                       "stays green) until that admin-only re-gating step is done.",
        "docs": ["Lighthouse CI configuration (`collect.numberOfRuns`, `collect.url`, "
                 "`settings.preset`, assertion `aggregationMethod`): "
                 "https://googlechrome.github.io/lighthouse-ci/docs/configuration.html",
                 "Lighthouse performance scoring (why scores fluctuate between runs): "
                 "https://developer.chrome.com/docs/lighthouse/performance/performance-scoring"],
        "deliver": "Cut the audit count to what the budget check needs: fewer runs per URL "
                   "only where the assertion aggregation still holds (medians compared old "
                   "against new), and a representative URL set per preset. Move the "
                   "independent passes (device presets, URL shards) onto separate runners "
                   "so they stop running one after another. Keep every budget and "
                   "assertion gating, confirm a deliberately regressed page still fails "
                   "the check, and re-measure the step.",
    },
}

_LEGACY_FIX_META["within-job-duplicate-test"] = _LEGACY_FIX_META["within-job-duplicate-work"]
_LEGACY_FIX_META["within-job-duplicate-build"] = _LEGACY_FIX_META["within-job-duplicate-work"]
_LEGACY_FIX_META["per-item-build-startup"] = _LEGACY_FIX_META["per-invocation-startup"]
_LEGACY_FIX_META["per-item-scan-startup"] = _LEGACY_FIX_META["per-invocation-startup"]
_LEGACY_FIX_META["per-case-worker-pool-startup"] = _LEGACY_FIX_META["per-invocation-startup"]


def _with_registered_fixes(legacy: dict[str, dict[str, Any]],
                           registered: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return registered_mapping((*legacy.items(), *registered.items()))


_FIX_META = _with_registered_fixes(_LEGACY_FIX_META, registered_mapping(
    item for pattern in _REGISTERED_PATTERNS.values() for item in pattern.fix_meta.items()
))


def _fix_meta_for_leaf(leaf: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return claim-safe catalog guidance for one parsed log leaf."""
    meta = _FIX_META.get(str((leaf or {}).get("fix_key", "")))
    if not meta:
        return None
    resolved = dict(meta)
    if not _BMF_ENABLED:
        resolved.update(_BMF_LEAF_DEFAULTS.get(str((leaf or {}).get("fix_key", "")), {}))
    if (str((leaf or {}).get("fix_key") or "") == "emulated-image-compile"
            and (leaf or {}).get("builder_topology_unconfirmed") is True):
        resolved.update({
            "cause": (
                "Foreign-platform compilation dominates the measured cold build, "
                "but the topology did not establish a native platform for every builder "
                "node. The evidence does not establish whether that work ran under "
                "emulation or on a native node."
            ),
            "look": (
                "Run or rerun `docker buildx inspect --bootstrap`, start or repair any "
                "inactive node, and record a usable native platform for every node. Then "
                "trace the foreign-platform compile stage in `{wf}` and its "
                "repository-local Dockerfile."
            ),
            "constraints": (
                "Preserve every published platform, artifact, release flag, test, "
                "provenance record, and manifest. Do not size or claim a saving until "
                "every builder node has a usable native platform and the foreign work's "
                "execution topology is confirmed."
            ),
            "deliver": (
                "Run or rerun `docker buildx inspect --bootstrap` until every node reports "
                "a usable native platform. If the builder has no native node for the "
                "foreign platform, compare a build-platform stage or explicit "
                "cross-compilation against the same workload. If a native node exists, "
                "investigate that node and the cold layer instead. Do not claim emulation "
                "or a saving until the topology is confirmed."
            ),
        })
    return resolved


def _addressable_plain(pole: dict[str, Any], candidates: list[dict[str, Any]]) -> str:
    """The floor note's addressable-ceiling sentence as plain text (no blockquote /
    bold), for embedding in the agent prompt. "" when there's nothing to floor."""
    fn = _floor_note(pole, candidates)
    if not fn:
        return ""
    return (fn[0].replace("> **What a change here can buy (wall-clock):** ", "")
            .replace("**", ""))


_NON_WORK_STEP_RE = re.compile(
    r"^(set up job|complete job|post\b|checkout\b|set up |setup [a-z]*node"
    r"|(?:wait|wait-all|cancel)\s*$|wait for all background steps)",
    re.IGNORECASE)
_CONTROL_STEP_NAME_RE = re.compile(
    r"^(?:(?:wait|wait-all|cancel)\s*$|wait for all background steps)",
    re.IGNORECASE)


def _dominant_step_from_timeline(timeline: dict[str, Any] | None,
                                 cat_by_name: dict[str, str] | None = None,
                                 ) -> tuple[str, float, float] | None:
    """(name, dur_s, share) of the dominant non-setup step in a timeline, or None.
    Mirrors the dominant step the collector crowns + cross-run-checks, so an undetected
    pole's agent prompt focuses on the SAME lever the waterfall + check highlight.

    With `cat_by_name` (a step-name → category map, from the pole's own decomposition),
    the dominant step is the LEAD step of the dominant CATEGORY — the category with the
    largest aggregate duration, then its slowest step — exactly as
    `collect_runs._decompose_job_steps` / `_dominant_category_lead` crown it. Without the
    map (older/degraded doc), it falls back to the single longest step. The category rule
    prevents naming a lone big step in a non-dominant category when a multi-step phase
    out-aggregates it (the dominant_step-disagreement class)."""
    if not isinstance(timeline, dict):
        return None
    job_dur = _num(timeline.get("job_dur_s")) or 0.0
    cand = [s for s in timeline.get("steps", [])
            if _num(s.get("dur_s")) and not _NON_WORK_STEP_RE.match(str(s.get("name", "")))]
    if not cand or job_dur <= 0:
        return None
    if cat_by_name:
        def _cat(s: dict[str, Any]) -> str:
            return cat_by_name.get(str(s.get("name", "")), "other")
        agg: dict[str, float] = {}
        for s in cand:
            agg[_cat(s)] = agg.get(_cat(s), 0.0) + (_num(s.get("dur_s")) or 0.0)
        dom_cat = _cat(max(cand, key=lambda s: (agg[_cat(s)], _num(s.get("dur_s")) or 0.0)))
        dom = max((s for s in cand if _cat(s) == dom_cat),
                  key=lambda s: _num(s.get("dur_s")) or 0.0)
    else:
        dom = max(cand, key=lambda s: _num(s.get("dur_s")) or 0.0)
    d = _num(dom.get("dur_s")) or 0.0
    return str(dom.get("name", "")), d, d / job_dur


def _pole_gate_prompt_claim(check: str, wf: str, dur: str, gate_count: int, npop: int,
                            pole: dict[str, Any],
                            cs: "claims.ClaimSet | None") -> str:
    """The agent-prompt "THE GATE" line (kind=pole_gate_prompt), framed to MATCH the pole's OWN
    header so a DEMOTED pole's prompt can't re-assert the typical-gate framing its header disowns. A
    pole the header framed as a gate (the blocker / a chain member / a typical pole — `_demoted_gate_
    framing` absent or False) keeps the typical-gate line ("… P50 {dur}; its workflow gates N/npop").
    A pole the header DEMOTED (`_demoted_gate_framing` True — the caddy goreleaser-check class: pole_n
    0, present on a majority, a slower concurrent check gates ahead every PR, so the header reads
    "Rarely the merge gate") instead gets the "Rarely the merge pole" line and DROPS the workflow
    gate-count — that count is a SIBLING check's frequency (ci.yml's 20/20 is driven by the required
    `test` matrix), never this pole's, so attributing it next to a pole that's the slowest on 0/npop
    is the contradiction the header already narrates. The demoted wording stays NEUTRAL on
    throughput-vs-required (the header owns that split) so it fits every demotion variant. Both
    framing literals live lexically inside a `Claim(...)` (the source lint's requirement); only the
    selected one is registered. `cs` is None on the drill-parity direct calls, which pass no stamp and
    so take the gate branch (byte-identical to the pre-helper output). The em-dash strip mirrors
    render()'s report-wide strip so manifest<->prose stays byte-identical."""
    demoted = bool(pole.get("_demoted_gate_framing", False))
    wf = _fence_safe(wf)
    _pn = _num(pole.get("_pole_n"))
    _pres = _num(pole.get("_present"))
    _freq = f", on only {int(_pn)}/{npop} sampled PRs" if (_pn is not None and npop) else ""
    _prestxt = f" (present on {int(_pres)}/{npop})" if (_pres is not None and npop) else ""
    _confidence_fields = ({
        "gate_interval_lo": pole["_gate_interval_lo"],
        "gate_interval_hi": pole["_gate_interval_hi"],
        "sample_span_first": pole["_gate_span_first"],
        "sample_span_last": pole["_gate_span_last"],
        "gate_order_supported": pole.get("_gate_order_supported"),
    } if "_gate_interval_lo" in pole else {})
    _gate_claim = claims.Claim(
        kind="pole_gate_prompt", subject=check,
        fields={"dur": dur, "gate_count": gate_count, "npop": npop, "demoted": False,
                **_confidence_fields},
        rendered=_strip_emdashes(
            f"Slowest check a typical PR waits on: P50 {dur}"
            + (f"; its workflow `{wf}` gates {gate_count}/{npop} sampled PRs"
               f"{pole.get('_gate_frequency_suffix') or ''}."
               if gate_count and npop else ".")))
    _demoted_claim = claims.Claim(
        kind="pole_gate_prompt", subject=check,
        fields={"dur": dur, "gate_count": gate_count, "npop": npop, "demoted": True},
        rendered=_strip_emdashes(
            f"Rarely the merge pole - the actual slowest check a PR waits on{_freq}{_prestxt}: "
            f"P50 {dur}. A slower concurrent check usually gates ahead, so speeding it helps only "
            "the PRs where it IS the pole, not typical merge-wait."))
    _unconfirmed_claim = claims.Claim(
        kind="pole_gate_prompt", subject=check,
        fields={"dur": dur, "required_reachable": False},
        rendered=_strip_emdashes(
            f"Could not confirm this check blocks merging: P50 {dur}. Treat it as "
            "uncredited until repository policy confirms that it gates the merge."))
    _chain = pole.get("_chain_member") if isinstance(pole.get("_chain_member"), dict) else None
    _chain_claim = None
    if _chain and _chain.get("merge_dur"):
        _chain_claim = claims.Claim(
            kind="pole_gate_prompt", subject=check,
            fields={"dur": dur, "stage": int(_chain.get("stage") or 0),
                    "chain_len": int(_chain.get("len") or 0),
                    "merge_dur": str(_chain.get("merge_dur")), "npop": npop},
            rendered=_strip_emdashes(
                f"Stage {int(_chain.get('stage') or 0)}/{int(_chain.get('len') or 0)} of the "
                f"`needs:` gate chain (chain P50 {_chain.get('merge_dur')}); this stage: P50 {dur}. "
                "Its time ADDS on the gate path - the chain, not this single stage, is what a "
                "typical PR waits on."))
    _claim = (_unconfirmed_claim if pole.get("required_reachable") is False else
              _chain_claim or (_demoted_claim if demoted else _gate_claim))
    return cs.add(_claim) if cs is not None else _claim.rendered


_TIMING_SPREAD_VERSION = 1


def _timing_spread_sentence(pole: dict[str, Any]) -> str:
    """The pole's descriptive-spread sentence, or '' when there is nothing honest to say."""
    ts = pole.get("timing_spread")
    if not isinstance(ts, dict) or ts.get("version") != _TIMING_SPREAD_VERSION:
        return ""
    cov = str(ts.get("coverage") or "")
    sel = ts.get("selection") or {}
    n = int(ts.get("n") or 0)
    if cov == "unavailable":
        why = str(ts.get("unavailable_reason") or "no comparable observations were retained")
        return f"Observed duration spread unavailable for this check: {why}."
    lo, med, hi = (_num(ts.get("min_s")), _num(ts.get("median_s")), _num(ts.get("max_s")))
    if lo is None or med is None or hi is None:
        return ""
    if cov == "single_observation":
        head = (f"One observed run at {_clock(med)} - a single observation, "
                "not a spread.")
    elif cov == "constant_in_sample":
        head = (f"Across {n} comparable sampled runs this check took {_clock(med)} every "
                "time - constant in this sample. That describes these runs only; it is "
                "not proof that future runs do not vary.")
    else:
        head = (f"Across {n} comparable sampled runs this check took {_clock(lo)} to "
                f"{_clock(hi)} (median {_clock(med)}). That describes the observed "
                "sample, not uncertainty in a future speedup.")
    parts = [head]
    scope = str(sel.get("runner_scope") or "")
    others = [str(x) for x in (ts.get("other_runner_labels") or [])]
    if scope and scope != "all-runners" and others:
        _where = ("runs whose payload named no runner" if scope == "?"
                  else f"{_safe_span(scope)} runs")
        parts.append(f"Measured on {_where} only; runs on "
                     f"{', '.join(_safe_span(o) for o in others)} are a "
                     "separate population and are not folded into this range.")
    era = str(sel.get("config_era") or "")
    if era and era != "all_sampled":
        parts.append(f"Scoped to the `{era}`-change configuration era, the era this "
                     "workflow's sample was narrowed to.")
    modes = ts.get("modes")
    if isinstance(modes, list) and len(modes) == 2:
        f_m, s_m = modes[0], modes[1]
        parts.append(
            f"Two modes in this sample, kept separate: {f_m.get('n')} run(s) from "
            f"{_clock(_num(f_m.get('min_s')))} to {_clock(_num(f_m.get('max_s')))} and "
            f"{s_m.get('n')} run(s) from {_clock(_num(s_m.get('min_s')))} to "
            f"{_clock(_num(s_m.get('max_s')))}.")
    return " ".join(parts)


def _timing_spread_report_lines(pole: dict[str, Any]) -> list[str]:
    """The pole-section rendering of the sentence above (italic prose, then a blank)."""
    s = _timing_spread_sentence(pole)
    return [f"_{s}_", ""] if s else []


def _timing_spread_prompt_lines(pole: dict[str, Any]) -> list[str]:
    """The SAME sentence as a THE GATE bullet in that pole's agent prompt. The prompt is
    built to be pasted on its own, so a fact the report gives the reader reaches the agent
    only if it is repeated here - and it must be the identical sentence, not a paraphrase."""
    s = _timing_spread_sentence(pole)
    return [f"- {s}"] if s else []


_SHARD_FLOOR_VERSION = 1


def _shard_floor_sentence(pole: dict[str, Any]) -> str:
    """The descriptive fixed-floor sentence stamped by collection."""
    stamp = pole.get("shard_floor")
    if not isinstance(stamp, dict) or stamp.get("version") != _SHARD_FLOOR_VERSION:
        return ""
    floor = _num(stamp.get("floor_s"))
    divided = _num(stamp.get("divided_work_s"))
    shards = stamp.get("n_shards")
    parts = [str(item) for item in stamp.get("fixed_parts") or []
             if str(item) in {"checkout", "setup", "install", "browser", "build"}]
    if floor is None or divided is None or not isinstance(shards, int) or shards < 2:
        return ""
    fixed = f" ({', '.join(parts)})" if parts else ""
    sentence = (
        f"Each of the {shards} shards pays ~{_clock(floor)}{fixed} before its "
        f"first unit of divided work; the remaining ~{_clock(divided)} is the "
        "work that splits.")
    in_step = _num(stamp.get("in_step_floor_s"))
    if in_step is not None and in_step > 0:
        sentence += (
            f" The divided-work step also spends ~{_clock(in_step)} compiling or "
            "collecting before its first result.")
    return sentence + " Observed on the sampled runs, not a shard-count recommendation."


def _shard_floor_report_lines(pole: dict[str, Any]) -> list[str]:
    sentence = _shard_floor_sentence(pole)
    return [f"_{sentence}_", ""] if sentence else []


def _shard_floor_prompt_lines(pole: dict[str, Any]) -> list[str]:
    sentence = _shard_floor_sentence(pole)
    return [f"- {sentence}"] if sentence else []


def _advisory_prompt_lines(pole: dict[str, Any]) -> list[str]:
    """The advisory-job bullet for the agent prompt's THE GATE section, or `[]`.

    The prompt is built to be pasted on its own, so a fact the reader gets from the report
    body reaches the agent only if it is repeated in here. Stamped onto the pole by the
    renderer (`_advisory_declared`) rather than re-derived, so the bullet and the report's
    own disclosure can never disagree about which poles are advisory. Same strength as that
    disclosure. A complete required-check read that excludes the check unlocks one narrowly
    scoped route: OPT71(c), keeping the job and its advisory declaration while moving it off
    the PR trigger. The shared no-weakening rail remains unchanged."""
    if not pole.get("_advisory_declared"):
        return []
    status = str(pole.get("_advisory_required_status") or "unknown")
    disclosure = ("- Declared advisory: this job sets `continue-on-error: true`, so its "
                  "failure does not fail the workflow run. The job still reports its own "
                  "check-run conclusion. The timings are measured the same either way.")
    if status == "required":
        return [disclosure,
                "- The readable required-check set includes this check, so keep it on the "
                "PR path; the advisory declaration is context, not permission to verify less."]
    if status != "not-required":
        return [disclosure,
                "- Required-check status is unavailable or partial: confirm it is not a "
                "required check before changing its trigger. Do not route or de-scope it "
                "from this evidence."]
    return [
        "- decide first whether this job is meant to gate; if it is, make its failures fail "
        "the job instead of moving it.",
        disclosure,
        "- Route this declared advisory, non-required check to OPT71 recipe (c): make it "
        "advisory-async by running it after merge or on a schedule and still publishing its "
        "result.",
        "- Before moving it, enumerate every consumer of the job and its outputs. If it "
        "feeds a required aggregator, treat it as a gate and follow the decide-first rule.",
        "- Why this is safe: moving a job that cannot block the merge off the PR trigger "
        "changes what the developer waits on, not what verifies the merge.",
        "- Scoped advisory exception: this check may be moved off the PR trigger.",
        "- Never delete the job. Never remove its `continue-on-error` while moving it.",
    ]


def _build_agent_prompt(leaf: dict[str, Any] | None, pole: dict[str, Any],
                        candidates: list[dict[str, Any]], run_url: str | None,
                        repo: str, sha: str | None, gate_count: int,
                        npop: int, timeline: dict[str, Any] | None = None,
                        structural: list[dict[str, Any]] | None = None,
                        data_driven: list[dict[str, Any]] | None = None,
                        *, cs: "claims.ClaimSet | None" = None,
                        cross_run_rendered: bool = False,
                        opt79: list[dict[str, Any]] | None = None,
                        opt82: list[dict[str, Any]] | None = None,
                        opt123: bool = False) -> str:
    """Assemble the per-pole agent prompt from the MEASURED context + the per-cause
    static block. Self-contained: pasted alone it gives the agent the gate, the
    drill, the cause + verbatim evidence, the addressable wall-clock ceiling, where
    to look, the failure mode to guard, the docs, and what to deliver - without
    prescribing the fix. When no catalog pattern matched the job's log (`leaf` is None
    / unknown fix_key), it still hands off a GENERIC prompt focused on the dominant
    step from the timeline - so every pole gets an actionable prompt, not a dead end.
    A pole can have no log `leaf` yet still match a STRUCTURAL catalog pattern
    (OPT70–75, rendered AS the pole) or a DATA-DRIVEN catalog pattern (e.g. OPT24,
    rendered in the 'Also noticed' appendix) - pass those finding lists through so the
    generic prompt names the matched pattern instead of falsely claiming no catalog match."""
    meta = _fix_meta_for_leaf(leaf)
    if not meta:
        return _build_generic_agent_prompt(
            pole, candidates, run_url, repo, sha, gate_count, npop, timeline,
            structural, data_driven, cs=cs, cross_run_rendered=cross_run_rendered,
            opt79=opt79, opt82=opt82, opt123=opt123)
    if (str((leaf or {}).get("fix_key") or "") == "buildx-no-cache"
            and (leaf or {}).get("whole_context_before_slowest") is True):
        meta.update({
            "cause": (
                "The whole build context is copied before the slowest cold compile "
                "layer. Any source change invalidates that layer, so a layer export "
                "cannot make the measured compile reusable."
            ),
            "look": (
                "`{wf}` and its Dockerfile — inspect the whole-context `COPY . .` or "
                "`ADD . .` before the measured compile, then identify the dependency "
                "manifests and compiler caches that can be isolated from source churn."
            ),
            "deliver": (
                "Copy dependency manifests first and install dependencies before copying "
                "the changing source tree; use `RUN --mount=type=cache` for compiler and "
                "package-manager state. If the compile still dominates, build natively "
                "or cross-compile outside emulation. Rebuild after a source-only change "
                "and re-measure the compile layer."
            ),
        })
    wf = _wf_base(pole.get("workflow_file", ""))
    check = _clean_label(str(pole.get("check", "")))
    dur = _clock(_num(pole.get("p50_s")))
    sha7 = (sha or "")[:7]
    rid = run_url.rstrip("/").rsplit("/", 1)[-1] if run_url else ""
    gate = _pole_gate_prompt_claim(check, wf, dur, gate_count, npop, pole, cs)

    out = [f"starslingdev/ci-speedup measured where the time goes below but does NOT "
           "prescribe the fix - investigate it in the repo and apply a safe change.",
           "",
           f"REPO: {repo}" + (f" (audited at commit {sha7})" if sha7 else ""),
           "",
           "THE GATE",
           f"- Workflow `{wf}`, job `{check}`.",
           f"- {gate}",
           *_advisory_prompt_lines(pole),
           *_timing_spread_prompt_lines(pole),
           *_shard_floor_prompt_lines(pole),
           ""]

    if leaf.get("runner_minute_effect_line"):
        out += [str(leaf["runner_minute_effect_line"]), ""]

    fix_key = str((leaf or {}).get("fix_key", ""))
    if fix_key in _JOB_EXPANDING_LEAVES:
        out += [*_bmf_concurrency_lines(), ""]
        if _BMF_ENABLED:
            out += [*_SPLIT_JOB_CHECKLIST, ""]
    elif structural and not leaf.get("runner_minute_effect_line"):
        out += ["Structural cost context: This pole also matched a structural catalog "
                "pattern; account for its job or machine movement separately.",
                _RELOCATION_RUNNER_MINUTE_LINE, ""]
    if any(f.get("pattern") == "OPT70" for f in structural or []):
        out += [_OPT70_HISTORY_GUIDANCE, ""]

    _bi = pole.get("bimodal")
    _slow_drill = isinstance(_bi, dict) and _num(_bi.get("high_p50_s"))
    _rep = ("representative of the slow mode" if _slow_drill else "closest to the P50")
    wtg = ["WHERE THE TIME GOES"
           + (f" (representative run {rid}, {_rep})" if rid else "")]
    if leaf.get("unit_label"):
        wtg.append(f"- {leaf['unit_label']}.")
    mg = leaf.get("magnitude")
    if isinstance(mg, dict) and mg.get("value") is not None:
        unit = str(mg.get("unit", ""))
        v = mg["value"]
        vs = f"{v:.0f}%" if unit == "%" else f"{v}{unit}"
        _val = ("(validated across runs in the cross-run check above)"
                if cross_run_rendered else "(measured in the drilled run)")
        wtg.append(f"- Load-bearing magnitude - {mg.get('label', '')}: ~{vs} {_val}.")
    out += wtg + [""]

    out += ["THE MEASURED CAUSE", f"- {meta['cause']}"]
    ev = (leaf.get("evidence") or [])[:2]
    if ev:
        safe = [_fence_safe(e) for e in ev]
        out += ["  Verbatim from the run:"] + [f"    {line}"
                                                for line in uw.wrap_untrusted_block(safe)]
    cf = str(leaf.get("config_fact") or "").strip()
    if cf:
        out += ["  One fact read from the repo's config (not from the log):",
                f"    {_fence_safe(cf)}"]
    out += [""]

    addr = _addressable_plain(pole, candidates)
    if addr:
        out += ["WHAT'S ADDRESSABLE (wall-clock ceiling - don't over-promise)",
                f"- {addr}", ""]

    constraints = [f"- {meta['constraints']}"]
    if any(f.get("pattern") == "OPT70" for f in structural or []):
        constraints.append(f"- {_TEST_SELECTION_SAFETY}")
    if fix_key in {
        "per-invocation-startup", "per-item-build-startup",
        "per-item-scan-startup", "per-case-worker-pool-startup",
    }:
        modeled = _num(leaf.get("modeled_saving_s"))
        runs = pole.get("workflow_runs_30d")
        if modeled is not None and isinstance(runs, int) and not isinstance(runs, bool):
            monthly = modeled * runs / 60.0
            leaf.pop("runner_min_unsized_reason", None)
            constraints.append(
                f"- runner-minute saving: at most {monthly:.1f}/month "
                f"({modeled:g}s measured ceiling x {runs} workflow runs in 30 days).")
        else:
            reason = ("the repeated-startup interval is not separately measurable"
                      if modeled is None else
                      "the workflow's 30-day run count is unavailable")
            leaf["runner_min_unsized_reason"] = reason
            constraints.append(f"- runner-minute saving: unsized ({reason}).")
    if fix_key == "cargo-test-shard" and _num(leaf.get("pre_test_floor_s")) is not None:
        _floor = float(leaf["pre_test_floor_s"])
        constraints.append(
            f"- Measured pre-test compile floor: {_clock(_floor)}. Every added shard "
            + ("repeats that floor; partition only the test work after it and include "
               "the repeated compile in the runner-minute comparison." if _BMF_ENABLED
               else "repeats that floor."))
    _cd = _as_dict(pole.get("cache_dist"))
    if _cd.get("verdict") in ("miss-tail", "mostly-warm"):
        _med = _num(_as_dict(_cd.get("pr")).get("upstream_median"))
        _mtxt = f" (upstream median miss ~{_pct_disp(_med)})" if _med is not None else ""
        constraints.append(
            f"- Cache context: across sampled PRs the cache mostly HITS{_mtxt}; the drilled "
            "run is a cache-miss-heavy minority. Size the win on the miss-heavy tail, not the "
            "whole job, and benchmark on an upstream PR with the cache warm — NEVER a fork or "
            "cold clone (a fork PR gets no repo secrets, so a secrets-gated remote cache is "
            "unreachable to it, and it cannot restore an upstream branch's own cache scope — "
            "its miss is a worst case, not the warm steady state you are sizing against).")
    out += ["WHERE TO LOOK", f"- {meta['look'].format(wf=wf)}", "",
            "CONSTRAINTS / FAILURE MODE TO GUARD"] + constraints + [
            "", "READ FIRST"] + [f"- {d}" for d in meta["docs"]] + [
            "", *_NO_WEAKENING_LINES,
            "", *_VERIFICATION_BAR_LINES,
            "", "DELIVER & VERIFY", f"- {meta['deliver']}"]
    return ("#### 🤖 Prompt for your coding agent\n\n```text\n"
            + _fence_body(out) + "\n```\n")


def _dd_where(patterns: "tuple[str, ...] | list[str]", entry: bool = False) -> str:
    """Where a pole's data-driven catalog match renders. OPT81 renders at its own
    pole (never in the Also-noticed appendix), so a pointer to the appendix would
    send the reader to a finding that is not there."""
    pats = set(patterns or ())
    appendix = ("its entry in the **Also noticed** section below" if entry
                else "the **Also noticed** section below")
    if "OPT81" not in pats:
        return appendix
    card = "its **OPT81** runner-class card below this pole's prompt"
    if pats == {"OPT81"}:
        return card
    return f"{appendix} (and {card})"


def _build_generic_agent_prompt(pole: dict[str, Any],
                                candidates: list[dict[str, Any]], run_url: str | None,
                                repo: str, sha: str | None, gate_count: int,
                                npop: int, timeline: dict[str, Any] | None,
                                structural: list[dict[str, Any]] | None = None,
                                data_driven: list[dict[str, Any]] | None = None,
                                *, cs: "claims.ClaimSet | None" = None,
                                cross_run_rendered: bool = False,
                                opt79: list[dict[str, Any]] | None = None,
                                opt82: list[dict[str, Any]] | None = None,
                                opt123: bool = False) -> str:
    """The hand-off for a pole with no log-level catalog detector match: ci-speedup
    measured WHERE the time goes (the gate, the dominant step + its share) but no log
    detector named the sub-cause, so it points the agent at that step to investigate -
    still a complete, self-contained prompt, just without a catalog-specific cause/docs.
    EXCEPTION: a pole can match a non-log catalog pattern without any log `leaf` — a
    STRUCTURAL one (OPT70–75, rendered AS the pole above) or a DATA-DRIVEN one (e.g. OPT24,
    rendered in the 'Also noticed' appendix). When `structural` OR `data_driven` is non-empty
    the prompt names that matched pattern and points at where it renders, instead of falsely
    asserting `NO CATALOG PATTERN MATCHED` while that pattern renders alongside — the same
    contradiction the spine waterfall (`data_driven_present`) already suppresses."""
    struct_pats = sorted({str(f.get("pattern", "")) for f in (structural or [])
                          if f.get("pattern")})
    dd_pats = sorted({str(f.get("pattern", "")) for f in (data_driven or [])
                      if f.get("pattern")})
    dd_saves_wall_clock = any(_saves_wall_clock(f) for f in (data_driven or []))
    opt79_minor = bool(opt79) and not _opt79_pole_covers(opt79)
    opt79 = _opt79_pole_covers(opt79)
    wf = _wf_base(pole.get("workflow_file", ""))
    check = _clean_label(str(pole.get("check", "")))
    dur = _clock(_num(pole.get("p50_s")))
    sha7 = (sha or "")[:7]
    rid = run_url.rstrip("/").rsplit("/", 1)[-1] if run_url else ""
    _cat_by_name = {str(s.get("step", "")): str(s.get("category", ""))
                    for s in (pole.get("steps") or []) if s.get("step")}
    dom = _dominant_step_from_timeline(timeline, _cat_by_name or None)
    gate = _pole_gate_prompt_claim(check, wf, dur, gate_count, npop, pole, cs)
    non_pr = _as_dict(pole.get("non_pr_step_drill"))
    if non_pr:
        events = ", ".join(_fence_safe(event) for event in non_pr["events"])
        out = [
            "ci-speedup measured this gate from sampled PR check-runs "
            "and does NOT prescribe the fix.",
            "",
            "THE GATE",
            f"- Workflow `{wf}`, check `{check}`.",
            f"- {gate}",
            "",
            "STEP TIMING SOURCE",
            f"- The step breakdown comes from non-PR runs ({events}).",
            "- Treat it as context. Collect PR-event job timing before attributing "
            "the same step duration or a saving to the PR gate.",
            "",
            *_NO_WEAKENING_LINES,
            "",
            *_VERIFICATION_BAR_LINES,
        ]
        return ("#### 🤖 Prompt for your coding agent\n\n```text\n"
                + _fence_body(out) + "\n```\n")
    if pole.get("job_timing_unavailable"):
        reason = str(pole.get("job_timing_unavailable") or "").strip()
        out = [
            "starslingdev/ci-speedup measured this gate from sampled PR check-runs but "
            "does NOT prescribe the fix - no developer-facing workflow job timing was "
            "available, so step timing is intentionally withheld.",
            "",
            f"REPO: {repo}" + (f" (audited at commit {sha7})" if sha7 else ""),
            "",
            "THE GATE",
            f"- Workflow `{wf}`, check `{check}`.",
            f"- {gate}",
            *_advisory_prompt_lines(pole),
            *_timing_spread_prompt_lines(pole),
            *_shard_floor_prompt_lines(pole),
            "",
            "WHAT IS MISSING",
            f"- {reason}" if reason else (
                "- No sampled workflow job for this check ran on a developer-facing "
                "event, so the report did not borrow push/schedule step timings."),
            "",
            "NEXT STEP",
            "- Capture this workflow on a pull_request, pull_request_target, or "
            "merge_group run and rerun ci-speedup before changing workflow steps. "
            "Once developer-event job timing exists, optimize the measured dominant "
            "step from the refreshed report.",
            "",
            *_NO_WEAKENING_LINES,
            "",
            *_VERIFICATION_BAR_LINES,
        ]
        return ("#### 🤖 Prompt for your coding agent\n\n```text\n"
                + _fence_body(out) + "\n```\n")
    if struct_pats:
        lead = (f"starslingdev/ci-speedup measured where the time goes below but does NOT "
                f"prescribe the fix - a structural catalog pattern "
                f"({', '.join(struct_pats)}) matched this pole (see the **structural "
                f"root-cause** section above for the measured lever + its risk axis); the "
                f"dominant step below is where that lever's time is spent.")
    elif dd_pats == ["OPT81"]:
        lead = ("starslingdev/ci-speedup measured where the time goes below but does NOT "
                "prescribe the fix - a measured runner-class comparison (OPT81) matched "
                "this pole: the same job ran faster on another runner class this "
                "repository already uses (see its **OPT81** card below this prompt).")
    elif dd_pats:
        lead = (f"starslingdev/ci-speedup measured where the time goes below but does NOT "
                f"prescribe the fix - a data-driven catalog pattern "
                f"({', '.join(dd_pats)}) matched this pole (see "
                f"{_dd_where(dd_pats)} for the measured lever + its fix recipe); the dominant "
                f"step below is where that lever's time is spent.")
    elif opt79:
        lead = ("starslingdev/ci-speedup measured where the time goes below but does NOT "
                "prescribe the fix - a measured catalog pattern (OPT79, a cache that "
                "costs more than it saves) matched this pole (see its **Measured cache "
                "cost** block above for the measured comparison + its fix recipe).")
    elif opt82:
        lead = ("starslingdev/ci-speedup measured where the time goes below but does NOT "
                "prescribe the fix - a catalog pattern (OPT82, lint builds the "
                "whole type graph; uncredited) matched this pole's lint step (see its card in the **Also "
                "noticed** section below for the rules, the benchmark and the ledger).")
    elif opt123:
        lead = ("ci-speedup measured where the time goes below but does NOT "
                "prescribe the fix - a catalog observation (OPT123, one lint rule "
                "dominates the captured step; uncredited) matched this pole's lint step "
                "(see its **Catalog observation - OPT123** block above).")
    else:
        lead = ("starslingdev/ci-speedup measured where the time goes below but does NOT "
                "prescribe the fix - and for this job its detectors found no known "
                "root-cause pattern, so investigate the dominant step in the repo.")
    out = [lead,
           "",
           f"REPO: {repo}" + (f" (audited at commit {sha7})" if sha7 else ""),
           "",
           "THE GATE",
           f"- Workflow `{wf}`, job `{check}`.",
           f"- {gate}",
           *_advisory_prompt_lines(pole),
           *_timing_spread_prompt_lines(pole),
           *_shard_floor_prompt_lines(pole),
           ""]
    if "OPT24" in dd_pats or "OPT25" in dd_pats:
        out += [_bmf_concurrency_lines()[0],
                _group_runner_minute_effect_line(list(data_driven or [])), ""]
        if _BMF_ENABLED:
            out += [*_SPLIT_JOB_CHECKLIST, ""]
    elif struct_pats:
        out += [_RELOCATION_RUNNER_MINUTE_LINE, ""]
    if "OPT70" in struct_pats:
        out += [_OPT70_HISTORY_GUIDANCE, ""]
    wtg = ["WHERE THE TIME GOES" + (f" (representative run {rid})" if rid else "")]
    pole_dom = str(pole.get("dominant_step") or "")
    pole_dom_d = _num(pole.get("dominant_p50_s"))
    pole_dom_share = _num(pole.get("dominant_share"))
    if dom:
        name, d, share = dom
        _val = (", validated across runs in the cross-run check above"
                if cross_run_rendered else ", measured in the drilled run")
        wtg.append(f"- The job's time is dominated by the `{name}` step: "
                   f"~{_clock(d)} ({round(share * 100)}% of the job wall{_val}).")
    elif pole_dom and pole_dom_d:
        share_txt = (f" ({round(pole_dom_share * 100)}% of the job wall)"
                     if pole_dom_share else "")
        wtg.append(f"- The job's time is dominated by the `{pole_dom}` step: "
                   f"~{_clock(pole_dom_d)}{share_txt}, from the sampled per-step "
                   "decomposition (no single-run timeline was captured for this job).")
    else:
        wtg.append("- No per-step breakdown was captured for this job; profile its "
                   "slowest step in the repo.")
    out += wtg + [""]
    log_ref = ("open its log (the Audit link)" if _audit_links(timeline, pole, None, run_url)
               else "open its log in a recent pull-request run of this job "
                    "(no direct log link is shown here)")
    if struct_pats:
        out += ["STRUCTURAL CATALOG PATTERN MATCHED",
                f"- A structural catalog pattern ({', '.join(struct_pats)}) matched this "
                "pole - see the **structural root-cause** section above for the measured "
                "lever, its risk / guardrail / rollout, and the catalog fix recipe. The "
                f"step above is the load-bearing one that lever targets; {log_ref} to see "
                "exactly what inside it the lever reshapes.", ""]
    elif dd_pats == ["OPT81"]:
        out += ["RUNNER-CLASS COMPARISON MATCHED",
                "- A measured runner-class comparison (OPT81) matched this pole - see its "
                "**OPT81** card below this prompt for both measured medians and why some "
                "runs use the slower runner class. It is about where the job runs, not "
                "about the step above.", ""]
    elif dd_pats:
        effect = (
            "it sits ON the critical path, so it shrinks this pole's wall time"
            if dd_saves_wall_clock else
            "its repeated runner cost is measured, but no wall-clock saving is credited"
        )
        out += ["DATA-DRIVEN CATALOG PATTERN MATCHED",
                f"- A data-driven catalog pattern ({', '.join(dd_pats)}) matched this "
                f"pole - see {_dd_where(dd_pats)} for the measured lever and "
                f"its catalog fix recipe ({effect}). The step above is the load-bearing "
                "one that lever "
                f"targets; {log_ref} to see what inside it the lever reshapes.", ""]
    if "OPT70" in struct_pats:
        out += [f"- {_TEST_SELECTION_SAFETY}", ""]
    if opt79:
        out += ["MEASURED CACHE PATTERN MATCHED",
                "- OPT79 (a cache that costs more than it saves) matched this pole - "
                "see its **Measured cache cost** block above: the cache on this job "
                "measured slower on the runs where it hit than on the runs where it "
                "missed. Re-key or narrow it first and re-measure; never narrow what "
                "the install installs.", ""]
    if opt82:
        out += ["CATALOG PATTERN MATCHED (UNCREDITED)",
                "- OPT82 (lint builds the whole type graph) matched this pole's lint "
                "step, its slowest step - see its "
                "card in the **Also noticed** section below: it names the type-aware "
                "rules, the benchmark to run first and the rule ledger to keep. It is "
                "uncredited, so no saving is stated for it; benchmark before changing "
                "anything.", ""]
    if opt123:
        out += ["CATALOG OBSERVATION MATCHED (UNCREDITED)",
                "- OPT123 (one lint rule dominates the captured step) matched this "
                "pole's lint step - see its **Catalog observation - OPT123** block above "
                "for the rule and its measured share of the step. It is uncredited, so no "
                "saving is stated for it; profile the rule and remeasure the step before "
                "changing anything.", ""]
    if not struct_pats and not dd_pats and not opt79 and not opt82 and not opt123:
        out += ["NO CATALOG PATTERN MATCHED",
                "- ci-speedup's detector set didn't recognize this job's stack, so there "
                f"is no named sub-cause. The step above is the load-bearing one; {log_ref} "
                "and determine what inside it is slow (e.g. an uncached build, a serial "
                "test phase, a large install).", ""]
    if opt79_minor:
        out += ["ALSO MEASURED ON THIS JOB",
                "- A small measured cache cost (OPT79) is also shown in its **Measured "
                "cache cost** block above. It is too small to explain this job's time, "
                "so treat it as a side fix, not the cause.", ""]
    addr = _addressable_plain(pole, candidates)
    if addr:
        out += ["WHAT'S ADDRESSABLE (wall-clock ceiling - don't over-promise)",
                f"- {addr}", ""]
    look_step = f"the `{dom[0]}` step" if dom else "the dominant step"
    out += ["WHERE TO LOOK",
            f"- The `{wf}` workflow definition for {look_step}, and the tool/config it "
            "invokes (build tool, test runner, or install) - that's where its time is "
            "spent.", "",
            *_NO_WEAKENING_LINES, "", *_VERIFICATION_BAR_LINES, "",
            "DELIVER & VERIFY",
            f"- A change that cuts {look_step}'s wall time without dropping coverage; "
            "re-measure the step on a PR run to confirm the reduction."]
    return ("#### 🤖 Prompt for your coding agent\n\n```text\n"
            + _fence_body(out) + "\n```\n")


def _llm_analysis_block(a: dict[str, Any], cross_run_rendered: bool = False,
                        generic_patterns: "tuple[str, ...]" = ()) -> list[str]:
    """Render the LLM gap-fill for a pole with NO catalog detector match: a clearly
    LABELLED, log-grounded root-cause reading produced by the agent running the skill
    (see SKILL.md's gap-fill phase). The label + the cited verbatim lines keep
    provenance honest - this is the skill's LLM reading the captured log, NOT a
    measured catalog detector, so it's framed as a lead to verify. [] when empty.

    `cross_run_rendered` says whether this pole's "🔬 Cross-run check" section actually
    rendered; only then does the provenance line cite it (a singleton magnitude sample
    suppresses that section, so the citation must be suppressed too, or it dangles).

    `generic_patterns`: the generic structural pattern(s) (`_GENERIC_STRUCTURAL_PATTERNS`)
    that DID match the pole. The lead then says so, rather than claiming no pattern matched."""
    if not isinstance(a, dict):
        return []
    cause = _redact_secrets(str(a.get("cause", "")).strip())
    breakdown = a.get("breakdown") or []
    evidence = a.get("evidence") or []
    if not (cause or breakdown or evidence):
        return []
    _measured = ("the timeline + cross-run check above are measured"
                 if cross_run_rendered else "the timeline above is measured")
    _matched = (f"only the generic structural pattern {', '.join(generic_patterns)} "
                "matched this job and it names no cause inside it"
                if generic_patterns else "no catalog pattern matched this job")
    out = [f"**🤖 LLM root-cause analysis** — {_matched}, so "
           "the analysis below is the skill's LLM reading the captured job log, "
           "**grounded in the lines quoted below**. It is a strong lead to verify, "
           f"**not** a measured catalog detector - {_measured}; this cause is inferred.",
           ""]
    if cause:
        out += [cause, ""]
    if breakdown:
        out += ["**Where the time likely goes (LLM reading of the log):**", ""]
        for row in breakdown:
            if isinstance(row, (list, tuple)) and len(row) >= 2:
                out.append(_redact_secrets(f"- {row[0]} - {row[1]}"))
            else:
                out.append(_redact_secrets(f"- {row}"))
        out.append("")
    if evidence:
        out += ["**Evidence — verbatim from the captured job log:**", "",
                *_evidence_fence(evidence), ""]
    return out


def _strip_rail_echo(body: str) -> str:
    """Drop the model's own copy of the no-weakening rail from a gap-fill body.

    A line CONTAINING the rail heading counts as an echo whatever decoration carries
    it (`**…**`, `## …`, a stray trailing space), because the guarantee this buys is
    textual: once this returns, no line of the body holds the heading, so the block
    the renderer appends is the only one in the prompt — which is exactly what
    `verify_report` counts.

    What travels with the heading is ONLY the rail's own lines (matched ignoring
    line endings and trailing space, which is how a reproduced rail misses an exact
    comparison) plus blanks. A bullet the model wrote itself is not the rail and
    stays: the body is the analysis the agent works from, and a de-duplication that
    silently ate the cause, the evidence or the file to look at would buy the rail
    count at the price of the hand-off. A paraphrase left standing is harmless —
    the canonical rail follows it.
    """
    lines = body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    rail_body = {line.strip() for line in _NO_WEAKENING_LINES[1:]}
    kept: list[str] = []
    i = 0
    while i < len(lines):
        if _NO_WEAKENING_LINES[0] in lines[i]:
            i += 1
            while i < len(lines) and (not lines[i].strip()
                                      or lines[i].strip() in rail_body):
                i += 1
            continue
        kept.append(lines[i])
        i += 1
    return "\n".join(kept).rstrip("\n")


def _strip_verification_bar_echo(body: str) -> str:
    """Keep verification claims in gap-fill prompts renderer-owned.

    The gap-fill body is model output. Drop every line that tries to define
    verification, including partial or contradictory copies of the heading;
    the canonical bar is appended after this returns. Other analysis remains.
    """
    lines = body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    kept = [line for line in lines if "verif" not in line.lower()]
    return "\n".join(kept).rstrip("\n")


def _llm_agent_prompt(body: str, pole: dict[str, Any] | None = None) -> str:
    """Wrap an LLM-authored, log-tailored agent prompt (from the analysis JSON) in the
    same copy-paste block matched/generic prompts use, **prepending the standard
    no-prescription disclaimer** so a gap-fill pole hands off on the same no-prescription
    contract as a catalog pole (the load-bearing `does NOT prescribe the fix` substring;
    the lead clause is a deliberate variant, see the inline note below) — and so the
    report satisfies `verify_report`'s one-disclaimer-per-prompt
    invariant. The agent writes only the log-grounded body (SKILL.md 4a); the renderer
    owns the disclaimer, exactly as `_build_agent_prompt`/`_hygiene_prompt` embed it in
    their templates. Idempotent: a body that already carries the disclaimer (a
    hand-written prompt that included it) is not doubled, so the per-prompt count stays 1."""
    body = str(body).strip()
    if "does NOT prescribe the fix" not in body:
        body = ("ci-speedup read the captured job log but does NOT prescribe the "
                "fix - investigate it in the repo and apply a safe change.\n\n" + body)
    _adv = _advisory_prompt_lines(_as_dict(pole))
    if _adv:
        _adv_missing = [line for line in _adv
                        if not ("continue-on-error: true" in body
                                and line.startswith("- Declared advisory:"))]
        if _adv_missing:
            body = "\n".join(line.lstrip("- ") for line in _adv_missing) + "\n\n" + body
    _ts = _timing_spread_sentence(_as_dict(pole))
    if _ts and _ts not in body:
        body = _ts + "\n\n" + body
    _sf = _shard_floor_sentence(_as_dict(pole))
    if _sf and _sf not in body:
        body = _sf + "\n\n" + body
    body = _strip_verification_bar_echo(_strip_rail_echo(body))
    body = (body.rstrip("\n") + "\n\n" + "\n".join(_NO_WEAKENING_LINES)
            + "\n\n" + "\n".join(_VERIFICATION_BAR_LINES))
    return ("#### 🤖 Prompt for your coding agent\n\n```text\n"
            + _fence_body(body.split("\n")) + "\n```\n")



def _wf_base(wf: str) -> str:
    return str(wf).rsplit("/", 1)[-1]


def _job_base(name: str) -> str:
    """A job/check name with a trailing matrix `(variant)` stripped, scope-cleaned, and lowercased,
    so a finding's job (`pytest-torch`) matches a drilled pole's matrix leg
    (`pytest-torch (ubuntu-latest, 3.10)`). Used to exclude an off-path appendix finding that sits on
    a job already rendered AS a long-pole drill-down (Class A #5)."""
    return re.sub(r"\s*\([^()]*\)\s*$", "", _clean_label(str(name or ""))).strip().lower()


def _dom_index(steps: list[dict[str, Any]], dom_name: str) -> int:
    """Which step is the one we drill into - by name (exact, then case-insensitive
    contains), else the longest-running NON-BOILERPLATE step.

    The fallback excludes setup/cleanup boilerplate so an AGGREGATE dominant label
    (e.g. `Build + 2 more`, which matches no single step name) doesn't fall through
    to a long `checkout`/`Set up job`/`Post` step — that would mark a different step
    than the category-aware `dominant_step` the producer crowned. Falls back to the
    full step set only when EVERY step is boilerplate (mirrors
    collect_runs._decompose_job_steps)."""
    clean = _clean_label(dom_name).lower()
    for i, s in enumerate(steps):
        if _clean_label(str(s.get("name", ""))).lower() == clean:
            return i
    for i, s in enumerate(steps):
        if clean and clean in _clean_label(str(s.get("name", ""))).lower():
            return i
    if not steps:
        return -1
    work = [i for i, s in enumerate(steps)
            if not _NON_WORK_STEP_RE.match(_clean_label(str(s.get("name", ""))))]
    pool = work or [i for i, s in enumerate(steps) if not _CONTROL_STEP_NAME_RE.match(
        _clean_label(str(s.get("name", ""))))]
    if not pool:
        return -1
    return max(pool, key=lambda i: _num(steps[i].get("dur_s")) or 0.0)


def _dom_lead_idx(steps: list[dict[str, Any]], dom_cat: str) -> int:
    """Index (within `steps`, already duration-sorted) of the DOMINANT CATEGORY lead —
    the slowest NON-BOILERPLATE step whose `category` is `dom_cat`, i.e. the SAME step
    `collect_runs._decompose_job_steps` / `_dominant_category_lead` crowns on the pole.
    The per-step chart marks THIS row, not the single longest step (index 0), so its ◀
    "addressable lever" agrees with the root-cause section + agent prompt: when a
    multi-step phase out-aggregates one big step, the big step sits in a NON-dominant
    category and is the wrong lever (the dominant_step-disagreement class).

    Excludes boilerplate (`_NON_WORK_STEP_RE`) EXACTLY as the crown does (collect_runs
    builds its category lead over non-boilerplate steps only): without this filter a slow
    boilerplate step that happens to share `dom_cat` — e.g. "Set up job" (category
    `setup`) or "Complete job" (`other`) outranking the real work lead — would be marked
    here while the prose/prompt named the work step, re-opening the very disagreement this
    closes. Falls back to the longest step when there's no category info or no
    non-boilerplate row matches — degrading to the old behaviour rather than marking
    nothing. The fallback row is the first that is not a control step (`wait`,
    `wait-all`, `cancel`): a step that only waits is never marked the lever."""
    def _label(s: dict[str, Any]) -> str:
        return _clean_label(str(s.get("step") or s.get("name") or ""))

    if dom_cat:
        for i, s in enumerate(steps):
            if (str(s.get("category", "")) == dom_cat
                    and not _NON_WORK_STEP_RE.match(_label(s))):
                return i
    return next((i for i, s in enumerate(steps)
                 if not _CONTROL_STEP_NAME_RE.match(_label(s))), 0)


def _collapse_timeline(steps: list[dict[str, Any]], dom_idx: int,
                       job_dur: float) -> tuple[list[dict[str, Any]], int, int]:
    """Keep the steps worth a bar (>= ~1.5% of the job, or the dominant one) and
    count the rest. A real run has a dozen ~0s post/cleanup steps; drawing each as a
    sliver buries the shape. Returns (kept_steps, kept_dom_idx, n_collapsed)."""
    thresh = max(2.0, 0.015 * job_dur)
    kept: list[dict[str, Any]] = []
    kept_dom = -1
    collapsed = 0
    for i, s in enumerate(steps):
        if i == dom_idx or (_num(s.get("dur_s")) or 0.0) >= thresh:
            if i == dom_idx:
                kept_dom = len(kept)
            kept.append(s)
        else:
            collapsed += 1
    return kept, kept_dom, collapsed


def _gantt_bar(start: float, dur: float, total: float) -> str:
    """One timeline bar: `░` for the time already elapsed before the step starts,
    `█` for the step's own span, blanks after. The bar field is _BARW columns wide
    and represents [0, total] (the whole job), so a step's bar sits at the point in
    the run when it actually runs."""
    if total <= 0:
        return " " * _BARW
    lead = int(round(start / total * _BARW))
    lead = max(0, min(lead, _BARW - 1))
    blen = max(1, int(round(dur / total * _BARW)))
    blen = min(blen, _BARW - lead)
    return "░" * lead + "█" * blen + " " * (_BARW - lead - blen)


def _emit_gantt(out: list[str], steps: list[dict[str, Any]], total: float,
                dom_idx: int, has_next: bool = False) -> None:
    """Render the step timeline (execution order, offset bars). The OFFSET BAR shows
    WHEN each step runs (`░` = elapsed before it starts); the number column shows how
    long it took - its DURATION and its % of the job - consistent with the drill
    levels below (never a raw timestamp). When a drill follows (`has_next`), the
    dominant step gets the SAME connector wire the deeper levels use - `◀┐` on its
    row, `│` down the rows below it - so the arrow to the next level is drawn
    literally, exactly like level-to-level below."""
    for i, s in enumerate(steps):
        start = _num(s.get("start_s")) or 0.0
        dur = _num(s.get("dur_s")) or 0.0
        bar = _gantt_bar(start, dur, total)
        pct = f"{round(100 * dur / total)}%" if total else ""
        core = (f"   {_lbl(str(s.get('name', ''))):<{_LBLW}}  {bar}  "
                f"{_clock(dur):>{_DURW}}  {pct:>{_PCTW}}")
        if has_next and i == dom_idx:
            out.append(core + " ◀┐")
        elif has_next and i > dom_idx:
            out.append(f"{core}  │")
        elif i == dom_idx:
            out.append((core + "  ◀ the slow step (drilled into below)").rstrip())
        else:
            out.append(core.rstrip())


_OPT82_POLE_POINTER = ("(no log-level detector fired, but a **catalog pattern** (OPT82, "
                       "lint builds the whole type graph; uncredited) matched this pole's "
                       "lint step - see its card in the **Also noticed** section below.)")
_OPT123_POLE_POINTER = ("(no log-level detector fired, but a **catalog observation** (OPT123, "
                        "one lint rule dominates the captured step; uncredited) matched this "
                        "pole's lint step - see its **Catalog observation - OPT123** block "
                        "above.)")
_OFFCATEGORY_POLE_POINTER = ("(a log detector matched this job's log, but not its dominant "
                             "step - see the **Secondary observation** below; the dominant "
                             "step is the one to investigate.)")


def _stamp_job_matches(row: dict[str, Any], targets: list[str]) -> bool:
    """Whether a stamped job row (`{"job", "name"?}`) is the job behind any of
    the pole's labels: the YAML key or display name exactly or label-cleaned, a
    matrix leg of it (`test (ubuntu, 3.12)`), a display name templated with
    `${{ }}` (`Test ${{ matrix.os }}` is the check `Test ubuntu-latest`), or a
    reusable-workflow callee (`caller / build` is the job `build`)."""
    expanded: list[str] = []
    for t in targets:
        expanded.append(t)
        if " / " in t:
            expanded.append(t.rsplit(" / ", 1)[-1])
    for j in (str(row.get("job") or ""), str(row.get("name") or "")):
        if not j:
            continue
        if "${{" in j:
            parts = re.split(r"\$\{\{.*?\}\}", j)
            pat = re.compile(".+?".join(re.escape(_clean_label(x)) for x in parts),
                             re.IGNORECASE)
            if any(pat.fullmatch(_clean_label(t)) for t in expanded):
                return True
            continue
        if any(j == t or _matrix_base(t) == j.lower()
               or _clean_label(j).lower() == _clean_label(t).lower()
               for t in expanded):
            return True
    return False


_STEPS_OVERLAP_CLAUSE: dict[str, str] = {
    "group": ("This job runs some steps side by side in a `parallel:` group, so step "
              "times overlap and do not add up to the job time, and time cut from a "
              "step comes off the job only if it is on the slowest branch"),
    "background": ("This job runs some steps in the background (`background: true`), "
                   "so step times overlap and do not add up to the job time, and time "
                   "cut from a step comes off the job only if it is on the slowest branch"),
    "maybe": ("This job's workflow runs some steps side by side (a `parallel:` group or "
              "`background: true`) and this job could not be matched to its YAML, so "
              "its step times may overlap and need not add up to the job time, and time "
              "cut from a step may come off the job only if it is on the slowest branch"),
}


def _pole_steps_overlap(pole: dict[str, Any] | None,
                        doc: dict[str, Any] | None) -> str | None:
    """Whether this pole's job may run steps side by side, from the scan's
    `parallel_steps` stamp: `"group"` (a `parallel:` group, `jobs_with_groups`),
    `"background"` (`background: true`, `jobs_with_background`), `"maybe"`, or
    None (its steps run one after another, as before the syntax existed).

    Then its step times overlap: they do not add up to the job, and time cut
    from a step comes off the job only if it is on the slowest branch, so the
    step drill must not say the steps run one after another. Joined by
    `_stamp_job_matches`, never across workflow files. FAIL CLOSED: a pole in a
    workflow holding an overlapping job that matches neither that job nor one
    the stamp records as sequential (`sequential_jobs`) is `"maybe"`. A pole
    with no known workflow file cannot be pinned to a YAML job, so a name match
    there only hedges the wording (`"maybe"`), it never asserts the overlap."""
    if not isinstance(pole, dict) or not isinstance(doc, dict):
        return None
    stats = doc.get("parallel_steps")
    if not isinstance(stats, dict):
        return None
    targets = [t for t in (str(pole.get("check") or ""), str(pole.get("job") or "")) if t]

    def _rows(key: str) -> list[dict[str, Any]]:
        v = stats.get(key)
        return [r for r in v if isinstance(r, dict)] if isinstance(v, list) else []

    over = [("group", r) for r in _rows("jobs_with_groups")] + [
        ("background", r) for r in _rows("jobs_with_background")]
    if not over or not targets:
        return None
    pole_wf = str(pole.get("workflow_file") or "")
    if not pole_wf:
        return ("maybe" if any(_stamp_job_matches(r, targets) for _k, r in over)
                else None)
    here = [(k, r) for k, r in over if not _wf_conflict(pole_wf, str(r.get("path") or ""))]
    for kind, r in here:
        if _stamp_job_matches(r, targets):
            return kind
    if any(not _wf_conflict(pole_wf, str(r.get("path") or ""))
           and _stamp_job_matches(r, targets) for r in _rows("sequential_jobs")):
        return None
    return "maybe" if here else None


_NO_STEP_MEASURED_REASON = "no_step_measured_in_sample"


def _omitted_steps_note(pole: dict[str, Any]) -> str | None:
    """The one line a pole's step list carries when declared steps are left out of it:
    `skipped_steps` (GitHub skipped them on every sampled run), `unmeasured_steps` (not
    skipped, but no usable time: a placeholder start, a start outside the job, reversed
    or unparseable timestamps), `partially_measured_steps` (timed in some sampled runs
    and skipped or untimeable in others it appeared in, so timed only from the runs
    that measured them; a step absent from a run's step list is not counted) and `trimmed_steps` (timed only up to the job's end). For
    a pole whose every step was dropped, the "no step could be measured" line. None when
    nothing is left out. `verify_report._vr_omitted_steps_note` is its verbatim twin."""
    def _n(key: str) -> int:
        v = pole.get(key)
        return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) \
            and v > 0 else 0
    sk, un, tr = _n("skipped_steps"), _n("unmeasured_steps"), _n("trimmed_steps")
    pm = _n("partially_measured_steps")
    if pole.get("step_decomposition_reason") == _NO_STEP_MEASURED_REASON:
        return f"No step could be measured: {sk} skipped, {un} with no usable time."
    parts: list[str] = []
    if sk:
        parts.append(f"{sk} declared step(s) skipped on every sampled run")
    if un:
        parts.append(f"{un} with no usable time" if parts
                     else f"{un} declared step(s) with no usable time")
    out: list[str] = []
    if parts:
        out.append(" and ".join(parts) + " are not timed here")
    if pm:
        out.append(f"{pm} step(s) were timed in some sampled runs and skipped "
                   "or untimeable in others")
    if tr:
        out.append(f"{tr} step(s) ran past the job's end in some run and are timed only "
                   "up to it")
    return "(" + "; ".join(out) + ")" if out else None


def _pole_waterfall(pole: dict[str, Any], leaf: dict[str, Any] | None,
                    timeline: dict[str, Any] | None = None,
                    *args: Any, **kwargs: Any) -> list[str]:
    """`_pole_waterfall_body`, plus the line saying how many declared steps the step list
    leaves out (`_omitted_steps_note`). A pole whose every declared step was dropped, with
    no drilled timeline to draw, leads with that line in place of the step header and
    rows (an empty "every step" list would read as a job with no steps); the body's
    pointer lines (coverage gap, LLM analysis, catalog matches, the `--log` hint) and a
    Level-3 log drill still follow it."""
    non_pr = _as_dict(pole.get("non_pr_step_drill"))
    if non_pr:
        events = ", ".join(_fence_safe(event) for event in non_pr["events"])
        lines = [f"Level 2 - Step breakdown from non-PR runs ({events}).",
                 "The gate's headline still uses sampled PR check-runs.", ""]
        lines += [
            f"- {_fence_safe(step['step'])}: {_clock(_num(step['p50_s']))} median"
            for step in non_pr["steps"]
        ]
        note = _omitted_steps_note(non_pr)
        return lines + (["", note] if note else [])
    note = _omitted_steps_note(pole)
    if (pole.get("step_decomposition_reason") == _NO_STEP_MEASURED_REASON
            and not pole.get("steps") and not pole.get("job_timing_unavailable")
            and not ((timeline or {}).get("steps"))):
        return ([note] if note else []) + _pole_waterfall_body(
            pole, leaf, timeline, *args, steps_dropped=True, **kwargs)
    lines = _pole_waterfall_body(pole, leaf, timeline, *args, **kwargs)
    if note and not pole.get("job_timing_unavailable"):
        lines += ["", note]
    return lines


def _pole_waterfall_body(pole: dict[str, Any], leaf: dict[str, Any] | None,
                         timeline: dict[str, Any] | None = None,
                    log_present: bool = False,
                    analysis_present: bool = False,
                    structural_present: bool = False,
                    data_driven_present: bool = False,
                    data_driven_on_path: bool = True,
                     data_driven_patterns: "tuple[str, ...] | list[str]" = (),
                     opt79_present: bool = False,
                     opt82_present: bool = False,
                     opt123_present: bool = False,
                     offcategory_present: bool = False,
                     steps_overlap: "str | None" = None,
                     steps_dropped: bool = False,
                     generic_structural: "tuple[str, ...]" = ()) -> list[str]:
    """The ASCII waterfall for one pole (no code fence): the blocking job's steps,
    then - when a log was captured - the dominant step's internals down to the
    root cause.

    With a captured `timeline` (one representative run's real per-step start/end),
    the step level is drawn as a sequential TIMELINE - steps run one after another,
    each bar offset to when it actually starts - making explicit that steps (unlike
    the concurrent jobs in level 1) do not overlap. Without one it falls back to
    P50 bars sorted by duration.

    `steps_overlap` (`_pole_steps_overlap`): the job runs, or may run, some steps
    side by side, so the "one after another / sums to the job / comes straight
    off the wall-clock" lead is replaced by its honest form
    (`_STEPS_OVERLAP_CLAUSE`).

    `data_driven_on_path` mirrors the appendix: a data-driven catalog match on a pole the spine
    DEMOTES as opt-in/rare (`spine_rare`) is still catalog coverage (never a gap), but the
    "no gap — see Also noticed" pointer must NOT claim the pole "sits ON the critical path"
    while the spine footnote demotes it (the paradedb `Test pg_search` double-framing).

    `steps_dropped` (`_pole_waterfall`, a pole whose every step was dropped): no step
    header and no step rows, only the pointer lines and a Level-3 log drill.

    `generic_structural`: the pole's only catalog matches are these generic structural
    patterns (`_GENERIC_STRUCTURAL_PATTERNS`) and a log was captured, so it reads as the
    coverage gap it is (the phase-4a trigger), naming the pattern that did match.

    `offcategory_present`: a log detector matched but was demoted off-category
    (ARCHITECTURE §12.4b), so the pole is not a coverage gap and render declines a
    gap-fill for it; the body points at the secondary observation instead."""
    _gen = ", ".join(generic_structural)
    _gap_filled_note = (
        f"(only the generic structural pattern {_gen} matched this pole, and it names no "
        "cause inside the job - see the **LLM root-cause analysis** below, which reads the "
        "captured log directly.)" if _gen else
        "(no catalog pattern matched this job's log - see the **LLM root-cause analysis** "
        "below, which reads the captured log directly.)")
    _gap_open_note = (
        "(captured this job's log but matched no known root-cause pattern"
        + (f" (only the generic structural pattern {_gen} below matched, and it names no "
           "cause inside the job)" if _gen else "")
        + " — no drill-down available; this is a coverage gap, not a clean job. The "
        "detector set may need extending for this stack.)")
    if _cache_path_leaf(pole.get("cache_path_sample")) is not None:
        _gap_open_note = _gap_open_note[:-1] + (" The cache save-path observation (OPT101) "
                                                "below is uncredited and does not explain it.)")
    _dd_where_wf = _dd_where(data_driven_patterns, entry=True)
    _dd_tail = ("flagged as sitting ON the critical path.)" if data_driven_on_path
                else "flagged as opt-in / rare — its fix helps the minority of PRs that run "
                     "it, not the typical merge path.)")
    wf_base = _wf_base(pole.get("workflow_file", ""))
    steps = sorted((pole.get("steps") or []),
                   key=lambda s: -(_num(s.get("p50_s")) or 0.0))
    step_total = sum(_num(s.get("p50_s")) or 0.0 for s in steps)
    job_total = _num(pole.get("p50_s")) or step_total
    if pole.get("job_timing_unavailable"):
        reason = str(pole.get("job_timing_unavailable") or "").strip()
        return [
            "Level 2 - workflow-job drill withheld for this PR check-run gate.",
            "",
            f"- The check-run P50 is {_clock(job_total)} across sampled PRs.",
            "- Developer-facing workflow job timing was unavailable, so ci-speedup did "
            "not borrow push/schedule step timings for this pole.",
            *( [f"- {reason}"] if reason else [] ),
            "- Re-run after a pull_request, pull_request_target, or merge_group job "
            "sample exists to capture the dominant step before optimizing."
        ]
    dom_p50 = _num(pole.get("dominant_p50_s")) or (
        _num(steps[0].get("p50_s")) if steps else 0.0) or 0.0
    dom = _fence_safe(str(pole.get("dominant_step")
                          or (steps[0].get("step", "step") if steps else "step")))
    dom_dur = _clock(dom_p50)
    dom_pct = round(100 * dom_p50 / step_total) if step_total else 0
    deeper = leaf["deeper"] if leaf else None

    tl_steps = (timeline or {}).get("steps") or []
    if tl_steps:
        tl_dur = _num(timeline.get("job_dur_s")) or sum(
            (_num(s.get("start_s")) or 0.0) + (_num(s.get("dur_s")) or 0.0)
            for s in tl_steps[-1:]) or 1.0
        has_drill = bool(deeper)
        dom_idx = _dom_index(tl_steps, dom) if has_drill else -1
        kept, kept_dom, collapsed = _collapse_timeline(tl_steps, dom_idx, tl_dur)
        _bi = pole.get("bimodal")
        _rep2 = ("a representative of its slow mode" if (isinstance(_bi, dict)
                 and _num(_bi.get("high_p50_s"))) else "the run closest to the typical "
                 "(P50) time")
        _steps_phrase = ("its **steps** (not checks) run one after another"
                         if _check_step_collision(pole, timeline)[0]
                         else "its steps run **one after another**")
        if steps_overlap:
            _steps_noun = ("its **steps** (not checks)"
                           if _check_step_collision(pole, timeline)[0] else "its steps")
            lines = [
                f"Level 2 — inside that one job, {_steps_noun} on this run - {_rep2} "
                f"(← {_mmss(0)} job start … {_mmss(tl_dur)} → ; `░` = time already "
                f"elapsed, `█` = the step running; job wall **{_clock(tl_dur)}**). "
                f"{_STEPS_OVERLAP_CLAUSE.get(steps_overlap, _STEPS_OVERLAP_CLAUSE['maybe'])}:",
                ""]
        else:
            lines = [
                f"Level 2 — inside that one job, {_steps_phrase} "
                f"(← {_mmss(0)} job start … {_mmss(tl_dur)} → ; `░` = time already elapsed, "
                f"`█` = the step running) and sum to the job's **{_clock(tl_dur)}** wall "
                f"time on this run - {_rep2}. Because "
                "they're sequential, time cut from any step comes straight off the job's "
                "wall-clock (and off the merge wait, down to the next concurrent check):", ""]
        check_p50 = _num(pole.get("p50_s")) or 0.0
        if check_p50 and tl_dur - check_p50 > max(20.0, 0.08 * check_p50):
            lines += [f"({_clock(check_p50)} is this check's **P50 across "
                      f"PRs** (the check-gate clock); this is **one representative run** whose job wall is "
                      f"{_clock(tl_dur)} — they differ from run-to-run variance and "
                      "because the job clock includes setup/teardown the check-gate "
                      "excludes.)", ""]
        _emit_gantt(lines, kept, tl_dur, kept_dom, has_next=has_drill)
        if collapsed:
            thr = max(2.0, 0.015 * (_num(tl_dur) or 0.0))
            note = (f"   (+{collapsed} setup/cleanup steps of {_clock(thr)} or less "
                    "not shown)")
            lines.append(f"{note:<{_CORELEN}}  │" if has_drill else note)
        if has_drill and 0 <= dom_idx < len(tl_steps):
            lines.append("   ┌" + "─" * (_MARKCOL - 4) + "┘")
            dom_real = _num(tl_steps[dom_idx].get("dur_s")) or 0.0
            lines += ["", f"   ▼ Level 3 — inside `{_lbl(dom)}`: {leaf['unit_label']}",
                      ""]
            for i, lvl in enumerate(deeper):
                last = i == len(deeper) - 1
                scale = lvl.get("scale_to_secs")
                if scale is None and lvl.get("scale_to_step"):
                    scale = dom_real
                _emit_level(lines, lvl["rows"],
                            header_below=None if last else deeper[i + 1]["header"],
                            blocker_note=lvl["blocker_note"] if last else "",
                            pct_of=lvl.get("pct_of", ""), scale_to=scale)
        elif log_present and leaf is None and structural_present:
            lines += ["", "   (no log-level detector fired, but a **structural catalog "
                      "pattern** matched this pole - see the **structural root-cause** "
                      "below; the dominant step is the addressable lever.)"]
        elif log_present and leaf is None and data_driven_present:
            lines += ["", "   (no log-level detector fired, but a measured **catalog "
                      "pattern** matched this pole - see " + _dd_where_wf + ", " + _dd_tail]
        elif log_present and leaf is None and opt79_present:
            lines += ["", "   (no log-level detector fired, but a measured **catalog "
                      "pattern** (OPT79, a cache that costs more than it saves) matched this "
                      "pole - see its **Measured cache cost** block below.)"]
        elif log_present and leaf is None and opt82_present:
            lines += ["", "   " + _OPT82_POLE_POINTER]
        elif log_present and leaf is None and opt123_present:
            lines += ["", "   " + _OPT123_POLE_POINTER]
        elif log_present and leaf is None and offcategory_present:
            lines += ["", "   " + _OFFCATEGORY_POLE_POINTER]
        elif log_present and leaf is None:
            lines += ["", "   " + (_gap_filled_note if analysis_present
                                   else _gap_open_note)]
        return lines

    TOP = 6
    rows2: list[tuple[str, float | None, str | None]] = [
        (str(s.get("step", "")), _num(s.get("p50_s")), None) for s in steps[:TOP]]
    tail = steps[TOP:]
    if tail:
        tail_sum = sum(_num(s.get("p50_s")) or 0.0 for s in tail)
        rows2.append((f"…{len(tail)} smaller steps (setup, cache, post, …)", tail_sum,
                      f"~{_clock(tail_sum)}"))
    gap = step_total and abs(step_total - job_total) > max(3.0, 0.04 * job_total)
    if steps_overlap:
        _clause = _STEPS_OVERLAP_CLAUSE.get(steps_overlap, _STEPS_OVERLAP_CLAUSE["maybe"])
        recon = "; " + _clause[0].lower() + _clause[1:]
    else:
        recon = (f" — each step's P50 is measured on its own, so they sum to "
                 f"~{_clock(step_total)} vs the job's own {_clock(job_total)} P50; "
                 "read the bars as proportions, not an exact sum" if gap else
                 "; they run in sequence and roughly add up to the job")
    lines = ([] if steps_dropped else
             [f"Where the job's ~{_clock(job_total)} goes - every step, slowest "
              f"first{recon}:", ""])
    if not deeper:
        if not steps_dropped:
            _emit_level(lines, rows2, header_below=None,
                        mark_idx=_dom_lead_idx(steps[:TOP],
                                               str(pole.get("dominant_category", ""))))
        if structural_present and leaf is None:
            lines += ["", "(no log-level detector fired, but a **structural catalog "
                      "pattern** matched this pole - see the **structural root-cause** "
                      "below; the dominant step is the addressable lever.)"]
        elif data_driven_present and leaf is None:
            lines += ["", "(no log-level detector fired, but a measured **catalog "
                      "pattern** matched this pole - see " + _dd_where_wf + ", " + _dd_tail]
        elif opt79_present and leaf is None:
            lines += ["", "(no log-level detector fired, but a measured **catalog "
                      "pattern** (OPT79, a cache that costs more than it saves) matched this "
                      "pole - see its **Measured cache cost** block below.)"]
        elif opt82_present and leaf is None:
            lines += ["", _OPT82_POLE_POINTER]
        elif opt123_present and leaf is None:
            lines += ["", _OPT123_POLE_POINTER]
        elif offcategory_present and leaf is None and log_present:
            lines += ["", _OFFCATEGORY_POLE_POINTER]
        elif not log_present:
            _target = "this job" if steps_dropped else f"`{dom}`"
            lines += ["", f"(no captured log for this job — run with `--log "
                      f"{wf_base.split('.')[0]}=<job log>` to drill into {_target}.)"]
        elif leaf is None and analysis_present:
            lines += ["", _gap_filled_note]
        elif leaf is None:
            lines += ["", _gap_open_note]
        return lines
    if steps_dropped:
        deeper = [dict(lvl) for lvl in deeper]
        for lvl in deeper:
            if lvl.get("scale_to_secs") is None and lvl.get("scale_to_step"):
                _lvl_no = str(lvl.get("header", "")).split(" — ", 1)[0] or "Level 4"
                lvl["header"] = (f"{_lvl_no} — each phase's share of the summed worker "
                                 "time; the step's own time is unknown (no step was "
                                 "measured), so the shares are shown without seconds")
                lvl["rows"] = [(lb, s, "") for lb, s, _d in lvl["rows"]]
        deeper[0]["header"] = f"Level 3 — inside this job's log: {leaf['unit_label']}"
        lines += ["", f"   ▼ {deeper[0]['header']}", ""]
    else:
        deeper[0]["header"] = f"Level 3 — inside `{_lbl(dom)}`: {leaf['unit_label']}"
        _emit_level(lines, rows2, header_below=deeper[0]["header"])
    for i, lvl in enumerate(deeper):
        last = i == len(deeper) - 1
        scale = lvl.get("scale_to_secs")
        if scale is None and lvl.get("scale_to_step"):
            scale = None if steps_dropped else dom_p50
        _emit_level(lines, lvl["rows"],
                    header_below=None if last else deeper[i + 1]["header"],
                    blocker_note=lvl["blocker_note"] if last else "",
                    pct_of=lvl.get("pct_of", ""), scale_to=scale)
    return lines


def _audit_links(timeline: dict[str, Any] | None, pole: dict[str, Any],
                 leaf: dict[str, Any] | None, run_url: str | None,
                 log_present: bool = True, analysis_present: bool = False,
                 catalog_covered: bool = False) -> list[str]:
    """A deep-link audit trail so the drill is verifiable: representative run → its
    job → the dominant step's log. GitHub only anchors to the STEP (not a log line),
    and that step's log is long, so the note tells the reader to search it for the
    verbatim evidence (shown below) rather than implying it's at the top. [] when
    there's no job URL to anchor to.

    With no log-detector `leaf`, "no known root-cause pattern matched" is said ONLY for a
    real coverage gap (a captured log, no catalog coverage, no gap-fill yet): verify_report
    fails that phrase without a gap-fill analysis, so it must not appear on a pole whose
    cause a non-log catalog pattern names (`catalog_covered`), on a filled pole
    (`analysis_present`), or on a pole with no captured log to fill from."""
    if not isinstance(timeline, dict):
        return []
    job_url = str(timeline.get("job_url") or "")
    run = str(run_url or timeline.get("run_url") or "")
    if not job_url and not run:
        return []
    rid = run.rstrip("/").rsplit("/", 1)[-1] if run else ""
    check = _clean_label(str(pole.get("check", "")))
    dom = str(pole.get("dominant_step") or "")
    cl = _clean_label(dom).lower()
    num = None
    for s in timeline.get("steps") or []:
        nm = _clean_label(str(s.get("name", ""))).lower()
        if cl and (nm == cl or cl in nm) and s.get("number") is not None:
            num = s.get("number")
            break
    parts: list[str] = []
    if rid and run:
        parts.append(f"run [{rid}]({run})")
    if job_url:
        parts.append(f"[the `{_lbl(check)}` job]({job_url})")
    if job_url and num is not None:
        parts.append(f"[the `{_lbl(dom)}` step]({job_url}#step:{num}:1)")
    if not parts:
        return []
    terms = [f"`{t}`" for t in ((leaf or {}).get("search") or []) if t]
    if terms:
        how = (" — GitHub anchors to the step, not a log line, so **expand the step** "
               "and search (Ctrl-F) for " + " and ".join(terms)
               + " (the bars above are plain-English labels for these log lines).")
    elif leaf is not None:
        how = " — open the step and search for the **🔬 Evidence** lines below."
    elif analysis_present:
        how = (" — open the step and search for the verbatim lines the **LLM root-cause "
               "analysis** below quotes.")
    elif catalog_covered:
        how = (" — open the step to inspect its log directly (the catalog pattern that "
               "matched this pole is not read from this log, so there is no specific log "
               "line to search for).")
    elif not log_present:
        how = (" — open the step to inspect its log directly (no job log was captured for "
               "this run, so there is no specific callout to search for).")
    else:
        how = (" — open the step to inspect its log directly (no known root-cause "
               "pattern matched, so there is no specific callout to search for).")
    return ["**🔗 Audit:** " + " → ".join(parts) + how, ""]


_RUN_LIST_SKIP_DETECTORS = frozenset(
    {"OPT35", "OPT36", "OPT46", "OPT47", "OPT57", "OPT64"})


def _detectors_skipped_lines(doc: dict[str, Any]) -> list[str]:
    """Name every workflow whose detectors could NOT be evaluated, and say so as
    UNKNOWN — never as clean.

    A detector that was skipped emits no finding, and a finding that never appears
    reads exactly like a finding that looked and found nothing. `collect_runs` refuses
    to size the run-elimination family against a laundered empty run list (that would
    report "0 superseded runs of 0 runs sampled" off a gh timeout), but the refusal is
    only honest if the reader is TOLD. The generic gh-failure note cannot do this job:
    it says a few runs are absent and the P50s are marginally thinner, which is a
    different — and here simply false — failure. So this is its own named bullet, keyed
    off `data_sources.detectors_skipped`, listing the workflow and the detectors.

    Deliberately ADDITIVE (a separate bullet, its own data key, no shared state with
    the gh-error note) so it composes with, rather than fights, the coverage-note
    rewrite in PR #212."""
    ds = doc.get("data_sources") or {}
    skipped = ds.get("detectors_skipped")
    if not isinstance(skipped, list) or not skipped:
        return []
    out: list[str] = []
    for entry in skipped:
        if not isinstance(entry, dict):
            continue
        wf = str(entry.get("workflow") or "")
        dets = [str(d) for d in (entry.get("detectors") or [])]
        if not wf or not dets:
            continue
        reason = str(entry.get("reason") or "its run list could not be fetched")
        if _RUN_LIST_SKIP_DETECTORS.intersection(dets):
            unmeasured = ("re-run waste, superseded runs, double-triggers and "
                          "schedule burn on this workflow are unmeasured here")
        else:
            unmeasured = ("whatever these detectors would have found on this "
                          "workflow is unmeasured here")
        out.append(
            f"> - ⚠️ **`{_wf_base(wf)}`: {'/'.join(dets)} did not run.** These detectors "
            f"were NOT evaluated for this workflow — {reason}. Their absence from this "
            f"report is **UNKNOWN, not clean**: {unmeasured}, not measured-at-zero.")
    return out


def _yaml_skew_lines(doc: dict[str, Any]) -> list[str]:
    """Name the workflow-YAML branch skew, when the checkout the detectors parsed is on
    a different commit line than the branch the sampled runs came from.

    The dirty check (`<sha>-dirty`) catches UNCOMMITTED edits only. A clean checkout on
    a feature branch, or a `main` that hasn't been pulled in weeks, is not dirty — the
    stamped sha is true — and yet every `on:`/matrix/timeout signal was read from YAML
    that produced none of the timings. That is a fact about the report."""
    ds = doc.get("data_sources") or {}
    skew = ds.get("workflow_yaml_skew")
    if not isinstance(skew, dict) or not skew.get("reason"):
        return []
    return [f"> - ⚠️ **Workflow YAML / run-sample branch skew:** {skew['reason']}. The "
            "detectors parsed the checkout's YAML, while every timing comes from runs "
            "of the default branch — so a trigger, matrix or timeout changed since this "
            "checkout is measured but not parsed (or parsed but not measured). Re-run "
            "from a current default-branch checkout if that matters here."]


def _parse_capture_time(value: str) -> tuple[datetime, bool] | None:
    """(aware datetime, date_only) for an ISO-8601 timestamp or date, else None."""
    text = str(value or "").strip()
    if not text:
        return None
    date_only = bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", text))
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed, date_only


def _capture_relation(captured_at: str, scanned_at: str) -> str:
    """How the drill logs' fetch time relates to the audit's scan time: "the same capture
    as", "newer than" or "older than" ("the same day as" when either side is a bare date
    and the dates match). Empty when either side can't be parsed, so nothing is claimed.
    2026-11-03 dogfood: the line said "newer than" for two identical timestamps, which is
    the normal case (run.py passes the scan time as --captured-at)."""
    cap, scan = _parse_capture_time(captured_at), _parse_capture_time(scanned_at)
    if cap is None or scan is None:
        return ""
    (c, c_date), (s, s_date) = cap, scan
    if c_date or s_date:
        cd, sd = c.astimezone(timezone.utc).date(), s.astimezone(timezone.utc).date()
        if cd == sd:
            return "the same day as"
        return "newer than" if cd > sd else "older than"
    if c == s:
        return "the same capture as"
    return "newer than" if c > s else "older than"


def _pr_sample_job_list_budget_line(doc: dict[str, Any]) -> str:
    """Return the bounded PR-sample job-list read disclosure, when stamped."""
    cp = doc.get("pr_critical_path") or {}
    reads = cp.get("sample_job_list_reads")
    cap = cp.get("sample_job_list_read_cap")
    if not isinstance(reads, int) or not isinstance(cap, int):
        return ""
    cap_note = "; cap reached" if cp.get("sample_job_list_cap_hit") else ""
    return f"> - **PR-sample job-list reads:** {reads} of at most {cap}{cap_note}."


def _configured_empty_protection_line(doc: dict[str, Any]) -> str:
    """Describe a proven empty required-check configuration, on every render path."""
    if not (doc.get("required_checks_complete") is True
            and doc.get("required_checks_rulesets_read") is True
            and doc.get("required_checks_classic_read") is True
            and doc.get("required_checks") == []):
        return ""
    return (
        "> - **No required checks are configured** — the repository's readable "
        "ruleset and classic branch-protection configuration contains no required "
        "status checks, so 'gate' here means the **slowest check on a typical PR** "
        "(observed), not a merge requirement.")


def _gate_window_span(elapsed_s: float) -> str:
    days = elapsed_s / (24 * 60 * 60)
    return (f"{days * 24:.1f} hours" if days < 1
            else f"{math.floor(days * 10) / 10:.1f} days")


def _gate_sample_window_note(cp: dict[str, Any]) -> str:
    """Warn on the data-basis row when the retained PR gate sample is short.

    The window is the time between the earliest and latest trigger times of the
    sampled PR commits' newest completed PR runs (`sample_span_first` to
    `sample_span_last`), so the sentence names exactly those runs."""
    coverage = _as_dict(cp.get("gate_sample_coverage"))
    elapsed = _num(coverage.get("elapsed_s"))
    short_days = _num(coverage.get("short_window_days"))
    if elapsed is None or elapsed < 0 or not short_days:
        return ""
    if elapsed / (24 * 60 * 60) >= short_days:
        return ""
    return (" — ⚠️ **Short sample window:** the newest PR runs on the sampled commits "
            f"were triggered within {_gate_window_span(elapsed)} of one another, under "
            f"{_count_noun(int(short_days), 'day')}. The gate frequencies describe "
            "that window only.")


def _gate_check_sample_table(cp: dict[str, Any]) -> list[str]:
    """Per-check coverage: how often each gating check finished last, and on how
    many sampled PR commits it ran at all. Most-often-last first, capped at
    `_GATE_COVERAGE_ROWS_CAP` rows with the hidden count disclosed."""
    if not cp.get("gate_sample_coverage"):
        return []
    total = cp.get("check_present_n_pr")
    minimum = cp.get("gate_min_count_for_ranking")
    if type(total) is not int or total <= 0 or type(minimum) is not int or minimum <= 0:
        return []
    eligible = []
    for check in cp.get("checks") or []:
        if check.get("required_reachable") is False:
            continue
        present = check.get("present_on")
        last = check.get("pole_n")
        if (type(present) is not int or type(last) is not int
                or not 0 <= last <= present <= total):
            continue
        eligible.append((check, present, last))
    if not eligible:
        return []
    eligible.sort(key=lambda row: -row[2])
    rows = []
    for check, present, last in eligible[:_GATE_COVERAGE_ROWS_CAP]:
        label = _flatten_cell(_clean_label(str(check.get("name") or "")))
        confidence = (f"low confidence: ran on fewer than {minimum} commits"
                      if present < minimum else "")
        rows.append(f"> | `{label}` | {last / total:.0%} ({last}/{total}) "
                    f"| {present}/{total} | {confidence} |")
    hidden = len(eligible) - len(rows)
    tail = ([f"> _+{_count_noun(hidden, 'more check')} not shown; "
             "each finished last no more often than the rows above._"]
            if hidden else [])
    return [">", "> | Check | Finishes last | Sampled PR commits that ran it | Coverage |",
            "> | --- | ---: | ---: | --- |", *rows, *([">"] + tail if tail else []), ">"]


def _provenance_block(doc: dict[str, Any], repo: str, captured_at: str) -> list[str]:
    """Spell out WHERE the numbers come from: levels 1–2 are P50 from the committed
    ci-speedup audit (its own sample size + window + gate-sample completeness);
    the deeper levels + cross-run samples are job logs fetched separately."""
    ds = doc.get("data_sources") or {}
    cp = doc.get("pr_critical_path") or {}
    _pv_chs = cp.get("chain_summary") or {}
    _pv_modal = [str(m) for m in (_pv_chs.get("modal_chain") or [])]
    scanned = str(doc.get("scanned_at") or "")[:10]
    runs, jobs, wfs = ds.get("runs_sampled"), ds.get("jobs_sampled"), ds.get("workflows_analyzed")
    cutoff = ds.get("sampled_runs_created_before")
    spr, tgt = cp.get("sampled_pr_count"), cp.get("sample_target")
    complete = cp.get("sample_complete", True)
    fetched = cp.get("sample_fetched")
    fetch_failures = cp.get("sample_fetch_failures") or 0
    evaluated = fetched - fetch_failures if fetched else fetched
    out = ["> **Where this data comes from**", ">"]
    win = f", created ≤ {str(cutoff)[:10]}" if cutoff else " (latest runs at scan time)"
    out.append(f"> - **Critical path + step P50:** the committed ci-speedup "
               f"audit of `{repo}`, scanned **{scanned}** — P50 over "
               f"**{_count_noun(runs, 'run')} / {_count_noun(jobs, 'job')}** across "
               f"{_count_noun(wfs, 'workflow')}{win}.")

    def _ds_count(count_key: str, list_key: str) -> int:
        value = ds.get(count_key)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        items = ds.get(list_key)
        return len(items) if isinstance(items, list) else 0

    calls = ds.get("gh_query_count")
    cost_s = (doc.get("timings") or {}).get("scripted_total_s")
    if calls:
        cost = f"**{calls} gh API call(s)**"
        if cost_s:
            cost += f" in ~{_clock(cost_s)}"
        errs = ds.get("gh_error_count") or 0
        if errs:
            cost += f" ({errs} failed — see the coverage note)"
        shallow = ds.get("shallow_runs")
        deep = _ds_count("deepened_workflows", "full_depth_workflows")
        cost_deep = _ds_count("cost_deepened_workflow_count", "cost_deepened_workflows")
        mx, capped = ds.get("max_runs"), ds.get("shallow_capped")
        cand = ds.get("pole_candidates") or 0
        converged = ds.get("deepen_converged") is not False
        if capped and (deep or cost_deep):
            how = f"adaptive sampling — a {shallow}-run shallow pass over every workflow"
            if deep:
                how += (f", then {deep} of {cand} PR-gating pole candidate(s) deepened "
                        f"to {mx} runs")
            elif cand:
                how += (f"; the rendered PR-gating poles fit within {shallow} runs "
                        "(full-depth, nothing to deepen)")
            else:
                how += "; no PR-gating pole workflow was deepened"
            if cost_deep:
                how += (f", plus {cost_deep} bill-pole workflow candidate(s) deepened "
                        f"to {mx} runs for the runner-minute source block")
            if deep and converged:
                how += (" (the gate, drill-set, and floor are full-depth; other "
                        "finding-level values may still rest on the shallow sample)")
            elif deep:
                how += (" (some PR-gating workflows were deepened, but convergence did "
                        "not prove the gate/floor full-depth)")
            else:
                how += " (wall-clock finding values still follow the shallow/deepened split)"
            if not converged:
                how += " — ⚠️ deepen did not fully converge; treat the ranking as a floor"
        elif capped and cand:
            how = (f"adaptive sampling — a {shallow}-run shallow pass; the rendered PR-gating "
                   f"poles fit within {shallow} runs (full-depth, nothing to deepen), while "
                   "other workflows stayed at the shallow sample")
        elif capped:
            how = (f"⚠️ a {shallow}-run shallow pass over every workflow; **none** ranked as "
                   f"a PR-gating pole, so nothing was deepened to {mx} — every P50 rests on "
                   "the shallow sample")
        else:
            how = "one jobs fetch per sampled run (fetched concurrently)"
        out.append(f"> - **Data-collection cost:** {cost} — {how}.")
    _unconsumed = ds.get("prefetch_unconsumed") or 0
    if _unconsumed:
        out.append(f"> - **⚠️ Prefetch drift:** {_unconsumed} gh response(s) were fetched "
                   "but never consumed — a fetch plan disagreed with its call site. The "
                   "measured data below is unaffected (the same calls were still made and "
                   "read), but the run paid for extra API calls; please report this.")
    _triaged = ds.get("triaged_fast_workflows") or []
    if _triaged:
        _shown = ", ".join(f"`{_wf_base(w)}`" for w in _triaged[:4])
        _more = f" +{len(_triaged) - 4} more" if len(_triaged) > 4 else ""
        out.append(f"> - **Fast workflows triaged (no job fetch):** {len(_triaged)} "
                   f"workflow(s) whose slowest sampled run finished under the long-pole "
                   f"floor — {_shown}{_more}. They can't hold the merge pole, so their "
                   "jobs weren't fetched (saving calls); their off-path hygiene/queue "
                   "figures are run-list-only, not job-level.")
    stop_reason_code = str(cp.get("sample_stop_reason") or (
        "target_met" if complete else "candidates_exhausted"))
    stop_reason = pr_sample_stop_reason_label(stop_reason_code)
    partial_commits = cp.get("sample_partial_count")
    distinct_days = cp.get("sample_distinct_days")
    min_distinct_days = cp.get("sample_min_distinct_days")
    unreliable = (
        (isinstance(partial_commits, int) and isinstance(spr, int)
         and pr_sample_is_mostly_partial(partial_commits, spr))
        or (isinstance(distinct_days, int)
            and isinstance(min_distinct_days, int)
            and distinct_days < min_distinct_days))
    heading = ("PR gate sample (ordering withheld)" if unreliable
               else "Which checks gate (the critical-path ordering)")
    overshoot = isinstance(spr, int) and isinstance(tgt, int) and spr > tgt
    sample_population = (f"{spr} PRs sampled (minimum target {tgt})" if overshoot
                         else f"{spr}/{tgt} sampled PRs")
    sample_status = (f"{spr} PRs sampled (minimum target {tgt})" if overshoot
                     else f"{spr} of {tgt} PRs sampled")
    gate = (f"> - **{heading}:** measured from **{sample_population}** — "
            f"**{sample_status}: {stop_reason}**")
    if unreliable:
        reasons = []
        if (isinstance(partial_commits, int) and isinstance(spr, int)
                and pr_sample_is_mostly_partial(partial_commits, spr)):
            reasons.append(f"{partial_commits}/{spr} sampled commits are partial")
        if (isinstance(distinct_days, int)
                and isinstance(min_distinct_days, int)
                and distinct_days < min_distinct_days):
            reasons.append(f"the sample spans only {distinct_days} distinct day(s)")
        gate += (" — ⚠️ **gate frequency and pole order are unreliable** because "
                 + " and ".join(reasons))
    if not complete:
        short_reasons = {
            "fetch_failures": "some candidate or check-run history was unreadable",
            "page_cap": "the bounded candidate-page walk stopped before reaching the target",
            "job_list_cap": "the bounded job-list read budget stopped before reaching the target",
            "era_door": "older PRs from a different workflow configuration were excluded",
            "candidates_exhausted": "the visible candidate history contained too few qualifying PRs",
            "required_suite_empty": "no commit ran every observable required check",
            "required_checks_unobservable": "the required checks were not present in Actions job lists",
        }
        gate += (f" — ⚠️ **short sample** ({short_reasons.get(stop_reason_code, 'the sample target was not reached')}), "
                 "so the gate ordering here is a floor, not the full picture")
    elif (evaluated and spr and evaluated >= spr * 3
          and not cp.get("required_suite_unsatisfiable")):
        gate += (f" — scanned **{evaluated} recent PRs** to find {spr} that ran the "
                 "full required suite, so it spans more PRs than the kept count alone "
                 "suggests")
    out.append(gate + ".")
    out.extend(_gate_check_sample_table(cp))
    if len(_pv_modal) >= 2:
        _pv_label = " → ".join(f"`{m}`" for m in _pv_modal)
        out.append(f"> - **Gate chain:** the headline gate is the {_pv_label} "
                   "chain (`needs:`-serialized — members' times ADD); the "
                   "report's per-check orderings rank individual checks by their "
                   "own time.")
    if fetch_failures:
        out.append(f"> - ⚠️ **{fetch_failures} PR check-run fetch(es) failed** "
                   "(coverage gap — a gh error/timeout or rate-limiting, more likely "
                   "on the deeper walk); those PRs are excluded from the gate sample, "
                   "not laundered into 'ran nothing / clean'.")
    jobs_ff = ds.get("jobs_fetch_failures") or 0
    if jobs_ff:
        out.append(f"> - ⚠️ **{jobs_ff} run job-timing fetch(es) failed** "
                   "(coverage gap — a gh error/timeout, more likely under the "
                   "concurrent per-run jobs sampling); those runs are excluded from "
                   "the level-1–2 P50 sample, not laundered into 'ran no jobs / clean'.")
    budget = _as_dict(ds.get("request_budget"))
    if budget.get("reduced"):
        out.append(f"> - **REST quota reduced the sample:** at most "
                   f"{budget.get('max_runs')} runs per workflow and "
                   f"{budget.get('pr_job_list_read_cap')} PR job-list reads "
                   f"within {budget.get('rest_request_budget')} reserved core requests.")
    out += _detectors_skipped_lines(doc)
    out += _yaml_skew_lines(doc)
    if cp.get("sample_stop_reason") == "required_suite_empty":
        out.append("> - ⚠️ **No complete observable required suite** — completed PR "
                   "commits were present, but no commit ran every observable required "
                   "check. The sample stays empty rather than falling back to unrelated "
                   "jobs while claiming required-suite scope.")
    elif cp.get("required_suite_unsatisfiable"):
        out.append("> - ⚠️ **No file-backed required gate** — the required checks were "
                   "read, but they were not observable in the sampled Actions job lists "
                   "(a CLA bot, enterprise CI, label-gated e2e, or mergeability gate), "
                   "so their per-commit presence and timing could not be established. The spine "
                   "is the measured **PR-floor** — the file-backed work a normal PR "
                   "runs — not the branch-protection gate.")
    elif _configured_empty_protection_line(doc):
        out.append(_configured_empty_protection_line(doc))
    elif cp.get("sample_job_list_scoped"):
        if cp.get("sample_partial_count"):
            out.append("> - ⚠️ **Required-suite coverage comes from run/job lists** — this "
                       "population excludes commits known to have skipped an observable "
                       "required check. Commits with failed job-list reads remain partial "
                       "and unverified rather than being called clean; the reliability "
                       "label above reflects their share. Required checks absent from all "
                       "job lists are named separately.")
        else:
            out.append("> - ⚠️ **Required-suite coverage comes from run/job lists** — this "
                       "representative population avoids one check-run request per commit, "
                       "and includes only completed PR commits where every observable "
                       "required check ran. Required checks absent from the job lists are "
                       "named separately and excluded from that suite test; gate frequency "
                       "is observed from the resulting scoped population.")
    elif cp.get("required_suite_scoped") is False:
        out.append("> - ⚠️ **Required checks were unreadable** (no admin / branch "
                   "protection 404), so 'gate' here means the **slowest check on a "
                   "typical PR** (observed), not a *confirmed required* check. Slow "
                   "checks that run on only a minority of PRs are shown as a footnote, "
                   "not the headline.")
    job_list_budget = _pr_sample_job_list_budget_line(doc)
    if job_list_budget:
        out.append(job_list_budget)
    dropped = cp.get("dropped_non_pr_checks") or []
    if dropped:
        shown = ", ".join(f"`{_clean_label(n)}`" for n in dropped[:4])
        more = f" +{len(dropped) - 4} more" if len(dropped) > 4 else ""
        out.append(f"> - **Excluded from the gate:** {len(dropped)} check(s) that run "
                   f"only on push/schedule (not PRs) - {shown}{more}. Their check-runs "
                   "ride along on sampled commits but the developer never waits on them "
                   "to merge.")
    dropped_nr = cp.get("dropped_non_required_checks") or []
    if ladder := cp.get("required_check_ladder"):
        named_late = {row["check"] for row in ladder.get("late_optional") or []}
        dropped_nr = [name for name in dropped_nr if name not in named_late]
    if dropped_nr:
        shown = ", ".join(f"`{_clean_label(n)}`" for n in dropped_nr[:4])
        more = f" +{len(dropped_nr) - 4} more" if len(dropped_nr) > 4 else ""
        out.append(f"> - **Narrowed to merge-blocking checks:** {len(dropped_nr)} "
                   f"non-required check(s) excluded from the critical path - {shown}"
                   f"{more}. They run on PRs but aren't required and nothing required "
                   "`needs:` them, so speeding them moves no time-to-merge (they remain "
                   "in the findings JSON + any off-path hygiene).")
    timed = _as_dict(_as_dict(doc.get("pr_lifecycle")).get("outside_actions")).get("names") or []
    unobs = [n for n in cp.get("required_checks_unobservable") or [] if n not in timed]
    if unobs:
        shown = ", ".join(f"`{_clean_label(n)}`" for n in unobs[:4])
        more = f" +{len(unobs) - 4} more" if len(unobs) > 4 else ""
        out.append(f"> - ⚠️ **Status-only required check(s) excluded from the suite test:** "
                   f"{shown}{more} — absent from the sampled Actions job lists (for example "
                   "a GitHub-App commit status or external gate), so this bounded job-list "
                   "sample cannot establish their per-commit presence or timing. The "
                   "gate was measured on the **observable** required subset; these aren't on "
                   "the critical path and aren't confirmed satisfied here, just unmeasurable.")
    repo_pub = cp.get("required_checks_repo_published") or []
    if repo_pub:
        shown = ", ".join(f"`{_clean_label(n)}`" for n in repo_pub[:4])
        more = f" +{len(repo_pub) - 4} more" if len(repo_pub) > 4 else ""
        out.append(f"> - ⚠️ **Required status posted by this repo's own workflow:** "
                   f"{shown}{more} — a workflow here publishes it as a commit status, so it "
                   "is not an outside gate, but which checks it waits on isn't traced. The "
                   "gate shown in this report is the slowest check on a typical PR (a best "
                   "guess), and no "
                   "check is labelled non-required on its account.")
    if captured_at:
        relation = _capture_relation(captured_at, str(doc.get("scanned_at") or ""))
        relation = f" ({relation} the critical-path audit above)" if relation else ""
        out.append(f"> - **Step internals + cross-run checks (the per-pole drill-downs):** the "
                   f"pole jobs' raw logs, fetched **{captured_at}**{relation}. Each "
                   "drill-down is **one representative "
                   "run** of that job - the one closest to its typical time (for a "
                   "bimodal job, a representative of the slow mode the drill explains), "
                   "linked + labelled per pole - and the **Cross-run check** validates "
                   "the load-bearing magnitude (median + range) across several runs.")
    out.append("")
    return out


def _median(xs: list[float]) -> float:
    s = sorted(xs)
    n = len(s)
    if not n:
        return 0.0
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2.0


def _iqr(xs: list[float]) -> float:
    """Inter-quartile range = median of the upper half − median of the lower half.
    Robust to a single outlier, unlike max−min — which is the whole point once a
    widened sample is in hand (a tight cluster + one stray must not read as 'wide')."""
    s = sorted(xs)
    n = len(s)
    if n < 4:
        return max(s) - min(s) if s else 0.0
    return _median(s[(n + 1) // 2:]) - _median(s[: n // 2])


def _bimodal_note(checks: list[dict[str, Any]], gate_p50: float | None = None,
                  slow_ranked_names: set[str] | None = None) -> list[str]:
    """Surface checks whose duration is BIMODAL and whose median landed on the FAST
    mode — so the level-1 bar (a P50) under-states them and the P50 ranking can drop
    them below the spine even though they are a long gate on a large share of PRs.
    `collect_runs` attaches `bimodal: {low_p50_s, high_p50_s, slow_frac, ...}` to a
    check from its uncapped job sample. [] when no shown check is fast-median bimodal.

    A `gate_p50` materiality threshold keeps the note to checks whose SLOW mode is a
    genuinely long gate (>= half the headline gate) — not a 2m job that's bimodal
    only between 70s and 135s."""
    material = 0.5 * gate_p50 if gate_p50 else 0.0
    rows: list[tuple[str, float, float, float, float]] = []
    for c in checks:
        bi = c.get("bimodal")
        if not isinstance(bi, dict):
            continue
        lo, hi, frac = _num(bi.get("low_p50_s")), _num(bi.get("high_p50_s")), _num(bi.get("slow_frac"))
        p50 = _num(c.get("p50_s"))
        if not lo or not hi or not frac or p50 is None:
            continue
        if p50 > (lo + hi) / 2:
            continue
        if hi < material:
            continue
        rows.append((_clean_label(str(c.get("name", ""))), p50, lo, hi, frac))
    if not rows:
        return []
    out = ["> **⚠️ Bimodal gates (P50 hides a frequent slow mode).** Contents rows "
           "display the slow mode when one of these checks is ranked there; checks outside "
           "Contents can otherwise be easy to miss:"]
    for name, p50, _lo, hi, frac in rows:
        if name in (slow_ranked_names or set()):
            out.append(
                f"> - `{name}` — Contents displays slow mode **~{_clock(hi)}**; P50 is "
                f"**{_clock(p50)}**. The slow mode occurs on ~{round(frac * 100)}% of PRs.")
        else:
            out.append(f"> - `{name}` — P50 only **{_clock(p50)}**, but **~{_clock(hi)}** on "
                       f"~{round(frac * 100)}% of PRs; on those it is among the slowest gates "
                       "(median-ranked low, so easy to miss).")
    out.append("")
    return out


def _match_key(d: dict[str, Any], wf_base: str, check: str = "") -> Any:
    """Match a per-pole --log/--steps/--mag KEY to a pole. An EXACT workflow-stem
    match wins (key `ci` binds `ci.yml`, never `lint-ci.yml`); otherwise the longest
    substring key that appears in the pole's JOB/check name OR its workflow filename.
    Matching the JOB name (not just the workflow) is what lets two poles in the SAME
    workflow get distinct logs - e.g. keys `tests-web` and `docker` each bind their own
    `pipeline.yml` job. Order-independent; None when nothing matches."""
    wf_stem = wf_base.split(".")[0]
    exact = [v for k, v in d.items() if k == wf_stem]
    if exact:
        return exact[0]
    hay = (check + " " + wf_base).lower()
    cands = [(len(k), v) for k, v in d.items() if k and k.lower() in hay]
    return max(cands, key=lambda kv: kv[0])[1] if cands else None


_BIGGEST_LEVER = " - BIGGEST LEVER"
_CHURN_HINT = " (cache-key churn?)"
_CACHE_CONTEXT_MARKER = "<!-- ci-speedup:cache-context -->"

_CACHE_VERDICT_SENTENCE = {
    "cold": "The cache is cold across sampled runs — every run rebuilds, so this is a "
            "broad wall-clock lever.",
    "churn": "The miss rate is high across sampled runs, not just the drilled one — the "
             "cache key looks unstable (churn).",
    "miss-tail": "Most sampled PRs hit the cache; the miss cost falls on a cache-miss-heavy "
                 "minority — this helps those runs, not the typical warm run.",
    "mostly-warm": "The cache mostly HITS across sampled PRs — the drilled run is a "
                   "minority slow mode, so the cache is not the dominant lever here.",
    "insufficient": "Too few sampled runs exposed a cache summary to judge the hit rate "
                    "across runs.",
}
_CACHE_CAVEAT = (
    "⚠ **Cache-context caveat:** this saving applies to cache-miss-heavy runs, not the "
    "typical warm-cache run — size and benchmark any fix on an upstream PR with the "
    "production cache warm, never from a fork or a cold clone.")


def _apply_cache_dist(leaf: dict[str, Any] | None,
                      cache_dist: dict[str, Any] | None) -> dict[str, Any] | None:
    """Reframe a cache leaf IN PLACE to match its measured cross-run distribution
    (`cache_dist.verdict`), so a mostly-warm cache can't render as a top miss/churn lever
    off the single (slow-mode) drilled run. Keyed ONLY off the re-derivable verdict:

      cold / churn  → leaf untouched (the drilled miss IS the typical case); the
                      lifecycle leaf, which hard-codes no lever, gains "BIGGEST LEVER".
      miss-tail     → strip the "BIGGEST LEVER" label + the "(cache-key churn?)" hint,
                      disclose the drilled run is the miss-heavy minority.
      mostly-warm   → strip both + reframe the note around the warm median.
      insufficient  → strip both + disclose the single-run basis (fewer than 2 upstream runs
                      exposed a cache summary, so the drilled run's native churn/lever framing is
                      NOT cross-run grounded and must not ship as if it were).
      absent (no `cache_dist` field, or a dict with no `verdict`) → no-op (backward compatible
                      with pre-cache_dist findings).

    The caveat + machine marker are emitted by `_cache_health_block`, not here."""
    if not leaf or not isinstance(cache_dist, dict):
        return leaf
    if leaf.get("fix_key") not in _CACHE_LEAF_KEYS:
        return leaf
    if leaf.get("fix_key") == "dependency-cache":
        recommendation = (cache_dist.get("recommendation", "check this")
                          if cache_dist.get("static_confirmed") else "check this")
        leaf["unit_label"] = "dependency cache: " + recommendation
        return leaf
    verdict = cache_dist.get("verdict")
    deeper = leaf.get("deeper") or []
    if verdict in ("cold", "churn"):
        if leaf.get("fix_key") == "install-lifecycle-build":
            for d in deeper:
                note = d.get("blocker_note")
                if note and _BIGGEST_LEVER.strip() not in note:
                    d["blocker_note"] = note + _BIGGEST_LEVER
        return leaf
    if verdict == "insufficient":
        for d in deeper:
            note = d.get("blocker_note")
            if not note:
                continue
            note = note.replace(_BIGGEST_LEVER, "").replace(_CHURN_HINT, "")
            note += (" - basis: a single sampled run's log; too few runs exposed a cache summary "
                     "to establish the cross-run hit rate, so this may not be the typical run")
            d["blocker_note"] = note
        return leaf
    if verdict in ("miss-tail", "mostly-warm"):
        med = _num(_as_dict(cache_dist.get("pr")).get("upstream_median"))
        for d in deeper:
            note = d.get("blocker_note")
            if not note:
                continue
            note = note.replace(_BIGGEST_LEVER, "").replace(_CHURN_HINT, "")
            if verdict == "mostly-warm":
                note += " - but the cache mostly HITS across sampled PRs"
                if med is not None:
                    note += f" (median miss {_pct_disp(med)})"
            else:
                note += " - drilled run is from the miss-heavy minority (see cache health below)"
            d["blocker_note"] = note
    return leaf


def _cache_health_block(cache_dist: dict[str, Any] | None) -> list[str]:
    """Render the "Cache health across runs/events" block from a pole's stamped
    `cache_dist`: the PR-bucket miss median (fork runs excluded + labelled), the push
    (default-branch) miss median or a "no push runs" note, the miss-heavy tail
    prevalence, and the one-line verdict. For a demoted verdict (miss-tail / mostly-warm)
    it also emits the cache-context caveat + the machine marker verify_report requires.
    [] when the pole carries no cache_dist (backward compatible) OR the verdict is `insufficient`
    (too few runs exposed a summary to judge — the leaf framing was left unchanged, so there is
    nothing measured to disclose here)."""
    if not isinstance(cache_dist, dict):
        return []
    verdict = cache_dist.get("verdict")
    if verdict in (None, "insufficient"):
        return []   # nothing measured to disclose; leaf framing was left unchanged
    pr = _as_dict(cache_dist.get("pr"))
    out = ["**🗃️ Cache health across runs/events**", ""]
    med = _num(pr.get("upstream_median"))
    rng = pr.get("upstream_range")
    up_n = pr.get("upstream_n")
    up_n = up_n if isinstance(up_n, int) else pr.get("n")
    no_summary_n = pr.get("no_summary_n") or 0
    fork_n = pr.get("fork_n") or 0
    pr_line = "- Pull requests: "
    if med is not None:
        pr_line += f"median miss **{_pct_disp(med)}**"
        if isinstance(rng, list) and len(rng) == 2:
            pr_line += f" (range {_pct_disp(_num(rng[0]) or 0.0)}–{_pct_disp(_num(rng[1]) or 0.0)})"
        pr_line += f" across {up_n} sampled run(s)"
    else:
        pr_line += "no upstream run exposed a cache summary"
    if fork_n:
        pr_line += (f"; {fork_n} fork-PR run(s) excluded from the median "
                    "(a fork PR gets no repo secrets and cannot restore an upstream branch's "
                    "own cache scope, so it can run colder than upstream)")
    if no_summary_n:
        pr_line += f"; {no_summary_n} run(s) exposed no cache summary"
    out.append(pr_line)
    push = cache_dist.get("push")
    if isinstance(push, dict):
        pmed = _num(push.get("median"))
        p_err = push.get("errors") or 0
        if pmed is not None:
            out.append(f"- Default branch (push): median miss **{_pct_disp(pmed)}** across "
                       f"{push.get('n')} probed run(s)")
        elif p_err:
            out.append(f"- Default branch (push): unknown — {p_err} log fetch(es) failed "
                       "(cache-on-main not measured)")
        else:
            out.append("- Default branch (push): probed runs exposed no cache summary")
    else:
        out.append(f"- Default branch (push): "
                   f"{cache_dist.get('push_reason') or 'no push runs sampled'}")
    tail = _as_dict(cache_dist.get("tail"))
    prev = _num(tail.get("prevalence_max"))
    if prev:
        out.append(f"- Miss-heavy runs are at most ~{prev * 100:.0f}% of qualifying PR "
                   "runs (duration-bound estimate)")
    out += ["", _CACHE_VERDICT_SENTENCE.get(verdict, "")]
    if verdict in ("miss-tail", "mostly-warm"):
        out += ["", _CACHE_CAVEAT, "", _CACHE_CONTEXT_MARKER]
    out.append("")
    return out



_LEAF_STEP_CATEGORY: dict[str, str | frozenset[str]] = {
    "dependency-cache": "install",
    "cache-effective-path-mismatch": "install",
    "prisma-migrate-once": "test",
    "vitest-v8-coverage": "test",
    "vitest-isolate-pool": "test",
    "vitest-import-bound": "test",
    "vitest-jsdom-css-parse": "test",
    "pytest-startup-collection": "test",
    "pytest-startup-bound": "test",
    "playwright-parallel": "test",
    "pytest-no-xdist": "test",
    "per-invocation-startup": "test",
    "per-item-build-startup": "build",
    "per-item-scan-startup": "scan",
    "per-case-worker-pool-startup": "test",
    "test-isolated-serial": "test",
    "test-loop-serial": "test",
    "bun-workspace-queue": "test",
    "vendored-lib-build": "build",
    "emulated-image-compile": "build",
    "within-job-duplicate-test": "test",
    "within-job-duplicate-build": "build",
    "cargo-double-compile": frozenset({"build", "scan", "test"}),
    "cargo-test-shard": "test",
    "benchmark-serial-reruns": "test",
    "android-emulator-shard": "test",
    "gradle-test-parallelism": "test",
    "lighthouse-serial-audits": frozenset({"scan", "test"}),
    "runtime-ts-transpilation": frozenset({"scan", "test"}),
    "eslint-no-cache": "scan",
    "turbo-remote-cache": "build",
    "turbo-partial-cache": "build",
    "buildx-no-cache": "build",
    "install-lifecycle-build": "install",
}
_HIGH_RISK_LEAVES: dict[str, str] = {
    "vitest-isolate-pool": "a HIGH-risk change (OPT78, per-file test isolation)",
    "pytest-startup-collection": "an uncredited OPT78 startup observation",
}
_LEAF_DOMINANT_STEP_TOKEN: dict[str, "re.Pattern[str]"] = {
    "eslint-no-cache": re.compile(r"lint", re.IGNORECASE),
    "lighthouse-serial-audits": re.compile(r"lighthouse|lhci", re.IGNORECASE),
}
_LEAF_CROWN_MARKER = "<!-- ci-speedup:leaf-crown fix_key={fk} -->"
_OFFCATEGORY_MARKER = "<!-- ci-speedup:offcategory-leaf -->"


def _offcategory_leaf(leaf: dict[str, Any] | None, pole: dict[str, Any]) -> bool:
    """True when `leaf`'s target step-category CONTRADICTS the pole's measured
    `dominant_category` (or the dominant step is a sibling tool the leaf does not address),
    so the leaf must not crown the pole's cause or pin its ceiling. Fails OPEN (False) when
    the leaf's category is unknown or the pole carries no decomposition — never demote
    without a measured contradiction to point at."""
    if not leaf:
        return False
    fk = str(leaf.get("fix_key", ""))
    category = _LEAF_STEP_CATEGORY.get(fk)
    if category is None:
        return False
    categories = {category} if isinstance(category, str) else category
    dom_cat = pole.get("dominant_category")
    if not isinstance(dom_cat, str) or not dom_cat:
        return False
    if dom_cat not in categories:
        return True
    tok = _LEAF_DOMINANT_STEP_TOKEN.get(fk)
    if tok is not None:
        dom_step = str(pole.get("dominant_step") or "")
        if dom_step and not tok.search(dom_step):
            return True
    return False


def _demote_offcategory_leaf(
    leaf: dict[str, Any] | None, pole: dict[str, Any],
) -> "tuple[dict[str, Any] | None, dict[str, Any] | None]":
    """Split a crowning leaf from a DEMOTED one. `(leaf, None)` keeps the crown; `(None,
    leaf)` when `_offcategory_leaf` fires — the caller renders the second element as a
    secondary observation instead of the pole's MEASURED CAUSE."""
    if leaf is not None and leaf.get("fix_key") in {"dependency-cache", "cache-effective-path-mismatch"}:
        return None, leaf
    if leaf is not None and _offcategory_leaf(leaf, pole):
        return None, leaf
    return leaf, None


def _derive_pole_leaf(
    pole: dict[str, Any], owner_key: str | None, logs: dict[str, str],
    iso: dict[str, Any] | None = None,
    job_duration_s: float | None = None,
) -> "tuple[str | None, dict[str, Any] | None, dict[str, Any] | None]":
    """The ONE leaf-derivation pipeline a pole's log runs through — captured here so the
    Long pole map (which drills the descent pole = pole 1 up top) and the per-pole loop
    below share the IDENTICAL `(log_text, leaf, offcat_leaf)` result, never two forks that
    could disagree. Mirrors the loop verbatim: bind by the pole's OWN owner key (an undrilled
    pole owns none → no log), parse, reconcile the cache-hit distribution, then split off an
    off-category leaf. Pure over its inputs, so calling it twice on the same pole is exact."""
    if pole.get("non_pr_step_drill"):
        return None, None, None
    log_text = logs.get(owner_key) if owner_key is not None else None
    leaf = (_parse_log(log_text, iso, job_duration_s=job_duration_s,
                       dominant_category=str(pole.get("dominant_category") or ""))
            if log_text else None)
    if (leaf is not None and leaf.get("fix_key") == "dependency-cache"
            and (pole.get("cache_dist") or {}).get("fix_key") != "dependency-cache"):
        leaf = None
    leaf = _apply_cache_dist(leaf, pole.get("cache_dist"))
    leaf, offcat_leaf = _demote_offcategory_leaf(leaf, pole)
    return log_text, leaf, offcat_leaf


def _offcategory_note_block(leaf: dict[str, Any], pole: dict[str, Any]) -> list[str]:
    """Render a demoted off-category leaf as a labelled secondary observation (never a
    silent drop): what matched, why it is NOT the measured cause (the pole's dominant
    measured step is different work the leaf's fix does not touch), and the verbatim
    evidence. Carries `_OFFCATEGORY_MARKER` so verify_report can recognize the demotion."""
    dom_step = _fence_safe(str(pole.get("dominant_step") or "the dominant step"))
    dom_cat = str(pole.get("dominant_category") or "")
    fk = str(leaf.get("fix_key", ""))
    category = _LEAF_STEP_CATEGORY.get(fk, "")
    cat = category if isinstance(category, str) else "/".join(sorted(category))
    out = [_OFFCATEGORY_MARKER, "",
           "**🔎 Secondary observation — not the measured cause.** A log detector matched "
           f"`{fk}` (a `{cat}` fix) in this job's log, but the pole's measured dominant work "
           f"is the `{dom_step}` step (`{dom_cat}`), which this fix does not address — so it "
           "is not crowned as the cause and is not credited the pole's wall-clock ceiling. "
           "Address the dominant step above first, then treat this as a smaller, separate "
           "cleanup."]
    if fk == "cache-effective-path-mismatch":
        out[-1] = ("**OPT101: Cache and build use different directories - check this.** "
                   "The configured paths were absent at every sampled successful save attempt; "
                   "no savings credited. A wrong path that exists on the runner is not detected.")
    if fk == "dependency-cache":
        out[-1] = ("**🔎 Dependency cache — check this.** Restore outcomes alone do not "
                   "prove missing default-branch seeding. Only a matching OPT96 finding "
                   "with timed hit and miss samples can claim a saving; this observation "
                   "does not inherit the install step's wall-clock ceiling.")
    if fk in _HIGH_RISK_LEAVES:
        out[-1] = out[-1].replace(
            "then treat this as a smaller, separate cleanup.",
            f"and do not treat this as a quick cleanup: it is {_HIGH_RISK_LEAVES[fk]}, "
            "and applying it needs that pattern's guardrail and rollout (see the catalog).")
    if fk in {"pytest-startup-collection", "pytest-startup-bound"}:
        out += ["", _fence_safe(leaf["unit_label"]) + "."]
    ev = leaf.get("evidence") or []
    if ev:
        out += ["", *_evidence_fence(ev)]
    cf = str(leaf.get("config_fact") or "").strip()
    if cf:
        label = ("Cache configuration and sampled save evidence" if fk == "cache-effective-path-mismatch"
                 else "One fact read from the repo's config (not from the log)")
        out += ["", f"{label}: {cf}"]
    if fk == "cache-effective-path-mismatch":
        meta = _FIX_META[fk]
        out += ["", "#### 🤖 Prompt for your coding agent", "", "```text",
                "ci-speedup does NOT prescribe the fix.",
                "Pattern: OPT101 - Cache and build use different directories (uncredited).",
                _fence_safe(f"Where: {_wf_base(str(pole.get('workflow_file') or ''))} "
                            f"(job `{pole.get('job') or pole.get('check') or ''}`)."),
                meta["cause"], _fence_safe(str(leaf.get("config_fact", ""))), meta["look"],
                meta["constraints"], *meta["docs"], meta["deliver"],
                *_NO_WEAKENING_LINES, "", *_VERIFICATION_BAR_LINES, "```"]
    out.append("")
    return out


def _mag_line(mag: dict[str, Any] | None, leaf: dict[str, Any] | None) -> list[str]:
    """A one-line cross-run check on the load-bearing magnitude: the typical value +
    its spread across the sampled runs, so the single drilled run's number isn't
    taken on faith. The CATEGORICAL root cause is stable run-to-run; this is how much
    the quantity moves. [] when there's no scalar magnitude (e.g. a sequencing
    finding) or fewer than 2 runs to compare."""
    if not mag or not isinstance(mag, dict):
        return []
    excluded = mag.get("replayed_result_logs_excluded")
    excluded_n = excluded if isinstance(excluded, int) and excluded > 0 else 0
    exclusion = (
        f"**Replayed-result exclusion:** {excluded_n} fetched sibling "
        f"log{'s were' if excluded_n != 1 else ' was'} left out of this cross-run "
        "magnitude baseline because most recognized test results were replayed from cache."
    ) if excluded_n else ""
    entries = [x for x in (mag.get("values") or []) if _num(x.get("value")) is not None]
    vals = [_num(x.get("value")) for x in entries]
    if len(vals) < 2:
        return [exclusion, ""] if exclusion else []
    unit = str(mag.get("unit", ""))
    fmt = (lambda x: f"{x:.0f}%") if unit == "%" else (lambda x: _clock(x))
    fmtm = ((lambda x: f"{x:.0f}%" if abs(x - round(x)) < 0.05 else f"{x:.1f}%")
            if unit == "%" else (lambda x: _clock(x)))
    n = len(vals)
    med, lo, hi = _median(vals), min(vals), max(vals)
    this = _num(mag.get("this_run"))
    label = str(mag.get("label", "the key magnitude"))
    centre = (f"median **{fmtm(med)}**" if n >= 5
              else f"**{fmt(this if this is not None else med)}** in the drilled run")
    outliers = sum(1 for v in vals if med and abs(v - med) > _MAG_WIDE_REL * med)
    if this is not None and this > 0 and med <= this * 0.01:
        verdict = ("the per-run samples did not line up with the drilled value, so this "
                   "magnitude is NOT cross-run validated")
        tail = ("⚠ Per-run samples below disagree with the drilled value — treat the "
                "magnitude as single-run until this resolves:")
        out = [f"**🔬 Cross-run check** — {label}: {centre}, {n} runs sampled, range "
               f"{fmt(lo)}–{fmt(hi)} ({verdict}). {tail}", ""]
        for x in entries:
            url = str(x.get("run_url", ""))
            rid = url.rstrip("/").rsplit("/", 1)[-1]
            tag = " — drilled above" if x.get("drilled") else ""
            if x.get("fork"):
                tag += " — fork PR (no repo secrets; can't reach upstream branch caches)"
            out.append(f"- [run {rid}]({url}) — {fmt(_num(x.get('value')))}{tag}")
        if exclusion:
            out += ["", exclusion]
        out.append("")
        return out
    if n >= 5:
        wide = (_iqr(vals) / med > _MAG_WIDE_REL) if med else False
        if wide:
            verdict = "a genuinely wide spread — the payoff varies run to run"
        elif outliers:
            plural = "s" if outliers != 1 else ""
            verdict = (f"{n - outliers} of {n} runs cluster near {fmtm(med)}; the "
                       f"{fmt(lo)}–{fmt(hi)} range comes from {outliers} outlier "
                       f"run{plural}, so the number is effectively stable")
        else:
            verdict = "a tight spread, so the number is stable across runs"
    else:
        wide = ((hi - lo) / med > _MAG_WIDE_REL) if med else False
        verdict = ("a tight spread, so the number is stable across runs" if not wide
                   else "a wide spread, so the payoff varies run to run")
    if mag.get("kind") == "step-wall":
        verdict = verdict.replace("the payoff varies run to run",
                                  "the step's wall time varies run to run (often "
                                  "cache- or retry-sensitive)")
        tail = "This is the dominant step's own wall time, measured per run:"
    else:
        tail = "The categorical cause is the same in every run:"
    out = [f"**🔬 Cross-run check** — {label}: {centre}, {n} runs sampled, range "
           f"{fmt(lo)}–{fmt(hi)} ({verdict}). {tail}", ""]
    for x in entries:
        url = str(x.get("run_url", ""))
        rid = url.rstrip("/").rsplit("/", 1)[-1]
        tag = " — drilled above" if x.get("drilled") else ""
        if x.get("fork"):
            tag += " — fork PR (no repo secrets; can't reach upstream branch caches)"
        out.append(f"- [run {rid}]({url}) — {fmt(_num(x.get('value')))}{tag}")
    if exclusion:
        out += ["", exclusion]
    out.append("")
    return out


def _select_render_poles(doc: dict[str, Any], poles: list[dict[str, Any]]) -> tuple[
        list[dict[str, Any]], list[dict[str, Any]]]:
    """Choose the exact bounded set both the collector drills and the report shows.

    This uses only already-collected facts, including actual gate frequency and
    aggregation-gate dependencies; choosing the same count by median is not enough.
    The second result retains matrix siblings for structural-finding accounting.
    """
    cp = doc.get("pr_critical_path") or {}
    checks = cp.get("checks") or []
    counts, present, n = _gate_counts(cp)
    if not n and checks and all(c.get("present_on") is not None for c in checks):
        denominator = int(cp.get("check_present_n_pr") or 0)
        if denominator:
            present = {str(c.get("name", "")): int(c.get("present_on") or 0)
                       for c in checks}
            n = denominator
    required = {str(c) for c in (doc.get("required_checks") or [])}
    reachability = {str(c.get("name", "")): c.get("required_reachable") for c in checks}
    frequencies = {str(c.get("name", "")): c.get("pole_n") for c in checks}
    have_frequencies = bool(frequencies) and all(v is not None for v in frequencies.values())

    def typical_name(name: str) -> bool:
        if reachability.get(name) is False:
            return False
        if name in required:
            return True
        if have_frequencies:
            return (int(cp.get("check_present_n_pr") or 0) < _RARE_PRESENCE_MIN_PR
                    or int(frequencies.get(name) or 0) >= _POLE_RECUR_FLOOR)
        return n < _RARE_PRESENCE_MIN_PR or present.get(name, 0) > n * _RARE_PRESENCE_FRAC

    def key(p):
        return str(p.get("check", "")), str(p.get("workflow_file") or "")

    def own_rank(p):
        name = key(p)[0]
        return n + 1 if name in required else counts.get(name, 0)

    file_poles = [p for p in poles if str(p.get("workflow_file") or "").endswith(
        (".yml", ".yaml")) and p.get("job")]
    upstream_rank: dict[tuple[str, str], int] = {}
    upstream_frequency: dict[tuple[str, str], int] = {}
    upstream_typical: set[tuple[str, str]] = set()
    for p in file_poles:
        shape = _agg_gate_shape(p, doc.get("workflow_job_graph"), list(checks))
        if shape:
            upstream = (_check_name(shape["slowest"]), str(
                shape["slowest"].get("workflow_file") or p.get("workflow_file") or ""))
            upstream_rank[upstream] = max(upstream_rank.get(upstream, 0), own_rank(p))
            if have_frequencies:
                upstream_frequency[upstream] = max(
                    upstream_frequency.get(upstream, 0),
                    int(frequencies.get(key(p)[0]) or 0))
            if typical_name(key(p)[0]):
                upstream_typical.add(upstream)

    def typical(p):
        return typical_name(key(p)[0]) or key(p) in upstream_typical

    def impact(p):
        return max(_num(p.get("p50_s")) or 0.0,
                   _num((p.get("bimodal") or {}).get("high_p50_s")) or 0.0)

    file_poles = sorted((p for p in file_poles if typical(p)), key=lambda p: (
        -max(own_rank(p), upstream_rank.get(key(p), 0)), -(_num(p.get("p50_s")) or 0.0))) + sorted(
            (p for p in file_poles if not typical(p)), key=lambda p: -(_num(p.get("p50_s")) or 0.0))
    matrices: list[dict[str, Any]] = []
    for p in file_poles:
        if not any(_same_matrix(key(p)[0], key(q)[0], key(p)[1], key(q)[1]) for q in matrices):
            matrices.append(p)
    if not matrices:
        return [], file_poles
    if have_frequencies:
        for p in matrices:
            inherited_counts = [
                count for upstream, count in upstream_frequency.items()
                if _same_matrix(key(p)[0], upstream[0], key(p)[1], upstream[1])
            ]
            inherited_count = max(inherited_counts, default=0)
            count = max(int(frequencies.get(key(p)[0]) or 0),
                        inherited_count)
            p["_display_gate_count"] = count
            p["_upstream_gate_member"] = bool(inherited_counts)
            if reachability.get(key(p)[0]) is False:
                p["_pole_group"] = "unconfirmed"
            else:
                p["_pole_group"] = (
                    "holds-up" if (count >= _POLE_HOLDS_UP_MIN_COUNT
                                   or (n > 0 and count == n)) else "rare-last")
        holds_up = sorted((p for p in matrices if p["_pole_group"] == "holds-up"),
                          key=lambda p: -_pole_headline(p)[0])
        rare_last = sorted((p for p in matrices if p["_pole_group"] == "rare-last"),
                           key=lambda p: -_pole_headline(p)[0])
        unconfirmed = sorted((p for p in matrices if p["_pole_group"] == "unconfirmed"),
                             key=lambda p: -_pole_headline(p)[0])
        selected = [*holds_up, *rare_last, *unconfirmed]
        return selected[:_TOP_WORKFLOWS], file_poles
    typical_rest = sorted((p for p in matrices[1:] if typical(p)), key=lambda p: -impact(p))
    rare_rest = sorted((p for p in matrices[1:] if not typical(p)), key=lambda p: -impact(p))
    selected = [matrices[0], *typical_rest, *rare_rest]
    if any(p.get("required_reachable") is False for p in selected):
        selected = ([p for p in selected if p.get("required_reachable") is not False]
                    + [p for p in selected if p.get("required_reachable") is False])
    return selected[:_TOP_WORKFLOWS], file_poles


_POLE_BASIS_RULE = "finish_last_measured_p95_v1"


def _pole_percentile(values: list[float], pct: float) -> float:
    """Verbatim copy of `collect_runs._percentile` (linear interpolation; empty -> 0.0)."""
    if not values:
        return 0.0
    v = sorted(values)
    k = (len(v) - 1) * pct / 100.0
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def _finish_times(spans: dict[str, float],
                  offsets: "dict[str, float] | None") -> dict[str, float]:
    """Verbatim copy of `collect_runs._finish_times`, pinned equal by a test: each check's
    clipped span + its start offset rebased on the earliest start among `spans`' positive-span
    checks (no offset = 0), 0.1s-rounded."""
    offs = offsets or {}
    timed = [offs[c] for c, v in spans.items() if c in offs and v > 0]
    base = min(timed, default=0.0)
    return {c: round(v + (offs[c] - base if c in offs and v > 0 else 0.0), 1)
            for c, v in spans.items()}


def _late_reruns(row: dict[str, Any]) -> set[str]:
    """Verbatim copy of `collect_runs._late_reruns`: a re-run attempt that started once every
    first-attempt check on the PR had finished sits out that PR's competition."""
    spans = row.get("spans_s") or {}
    offs = row.get("offsets_s") or {}
    retried = set(row.get("retried") or {})
    first_ends = [offs[c] + v for c, v in spans.items() if c not in retried and c in offs]
    if not retried or not first_ends:
        return set()
    last_end = max(first_ends)
    return {c for c in retried if c in spans and c in offs and offs[c] >= last_end}


def _pole_basis_winners(rows: list[dict[str, Any]]) -> list[list[str]]:
    """Verbatim copy of `collect_runs._pole_basis_winners` (with `_pole_percentile`): per PR,
    every check that finishes last, P95-clipped, late re-runs out, every check competing."""
    late = [_late_reruns(row) for row in rows]
    by_check: dict[str, list[float]] = {}
    for row, drop in zip(rows, late):
        for c, v in (row.get("spans_s") or {}).items():
            if c not in drop:
                by_check.setdefault(c, []).append(float(v))
    p95 = {c: _pole_percentile(vals, 95) for c, vals in by_check.items()}
    out: list[list[str]] = []
    for row, drop in zip(rows, late):
        kept = {c: round(min(float(v), p95[c]), 1)
                for c, v in (row.get("spans_s") or {}).items() if c not in drop}
        if not kept:
            out.append([])
            continue
        fin = _finish_times(kept, row.get("offsets_s"))
        mx = max(fin.values())
        out.append([c for c in kept if fin[c] == mx])
    return out


def _pole_basis_of(cp: dict[str, Any]) -> "list[dict[str, Any]] | None":
    """The stamped `pole_basis.per_pr` rows, or None for older findings (the populations rule).
    Rows keep only finite positive spans and finite non-negative offsets."""
    raw = cp.get("pole_basis")
    if not isinstance(raw, dict) or raw.get("rule") != _POLE_BASIS_RULE:
        return None
    rows = raw.get("per_pr")
    if not isinstance(rows, list):
        return None

    def _num(v: Any) -> bool:
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)

    out: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        spans = {str(k): float(v) for k, v in (row.get("spans_s") or {}).items()
                 if _num(v) and v > 0}
        if not spans:
            continue
        out.append({
            "spans_s": spans,
            "offsets_s": {str(k): float(v) for k, v in (row.get("offsets_s") or {}).items()
                          if _num(v) and v >= 0},
            "retried": {str(k): v for k, v in (row.get("retried") or {}).items()
                        if isinstance(v, int) and not isinstance(v, bool) and v > 1},
        })
    return out


def _gate_counts(cp: dict[str, Any]) -> tuple[dict[str, int], dict[str, int], int]:
    """How often each check is the one that FINISHES LAST on a sampled PR (the actual pole) and
    how often it is PRESENT at all. Read from the collector's stamped `pole_basis` (measured job
    time + start offset, P95 clip, late re-runs out, every check competing); older findings
    without it keep the per-PR populations rule (slowest p50-capped span, unconfirmed checks out).
    Returns (pole_count, present_count, n_populations). A slow check that only
    runs on a few PRs has a low pole_count and must NOT be crowned over a check
    that gates almost every PR. When full populations were unnecessary, use the
    collector's per-check `pole_n`/`present_on` stamps and shared denominator.
    ({}, {}, 0) only when neither complete representation is recorded."""
    pole_count: dict[str, int] = {}
    present: dict[str, int] = {}
    basis = _pole_basis_of(cp)
    if basis is not None:
        for row, winners in zip(basis, _pole_basis_winners(basis)):
            for nm in row["spans_s"]:
                present[nm] = present.get(nm, 0) + 1
            if winners:
                pole_count[winners[0]] = pole_count.get(winners[0], 0) + 1
        return pole_count, present, len(basis)
    unconfirmed = {
        str(c.get("name", "")) for c in (cp.get("checks") or [])
        if isinstance(c, dict) and c.get("required_reachable") is False
    }
    n = 0
    for entry in cp.get("populations") or []:
        try:
            _share, cks = entry
            pos = [(str(nm), float(p)) for nm, p in cks
                   if float(p) > 0 and str(nm) not in unconfirmed]
        except (TypeError, ValueError):
            continue
        if not pos:
            continue
        n += 1
        for nm, _p in pos:
            present[nm] = present.get(nm, 0) + 1
        winner = max(pos, key=lambda kv: kv[1])[0]
        pole_count[winner] = pole_count.get(winner, 0) + 1
    if n == 0:
        checks = [row for row in (cp.get("checks") or []) if isinstance(row, dict)]
        denom = int(cp.get("check_present_n_pr") or 0)
        if denom and checks and all(row.get("pole_n") is not None for row in checks):
            pole_count = {
                str(row.get("name") or ""): int(row.get("pole_n") or 0)
                for row in checks
                if str(row.get("name") or "") not in unconfirmed
            }
            present = {
                str(row.get("name") or ""): int(row.get("present_on") or 0)
                for row in checks
                if str(row.get("name") or "") not in unconfirmed
            }
            n = denom
    return pole_count, present, n


def _population_typical_floor(cp: dict[str, Any]) -> float | None:
    """The POPULATION-WEIGHTED typical merge wait: the median over sampled PRs of each
    PR's critical-path MAXIMUM (the slowest check that PR actually ran). When a slow check
    runs on only a FRACTION of PRs, its full conditional p50 overstates what a TYPICAL
    (median) PR waits for "all checks to finish" — the PRs that don't run it finish sooner.
    The median of the per-PR maxima recorded in `populations` is the faithful universal
    floor for that case. Returns None when too few per-PR populations were recorded to form
    a stable median (mirrors the `_RARE_PRESENCE_MIN_PR` presence floor used elsewhere), so
    a repo with no per-PR populations keeps the slowest concurrent check's p50 as the floor."""
    maxima: list[float] = []
    for entry in cp.get("populations") or []:
        try:
            _share, cks = entry
            vals = [float(p) for _nm, p in cks if float(p) > 0]
        except (TypeError, ValueError):
            continue
        if vals:
            maxima.append(max(vals))
    if len(maxima) < _RARE_PRESENCE_MIN_PR:
        return None
    return _median(maxima)


def _toc_block(pole_wfs: list[dict[str, Any]], wf_gate: dict[str, int],
               npop: int, also_count: int | None = None,
               pr_floor: bool = False, queue_count: int = 0,
               queue_aggregate: bool = False,
               also_on_path: bool = False,
               runner_spine_count: int = 0,
               tier2_toc: "dict[str, Any] | None" = None,
               top_is_gate: bool = False) -> list[str]:
    """The report's Contents: the merge-gating long poles (each linking to its
    `#pole-N` drill-down), then a one-line "Pre-start wait" pointer when `queue_count`
    > 0, then a one-line pointer to the off-path "Also noticed" hygiene. `also_count`
    is None until the hygiene appendix is wired in (Phase 2); a 0 renders no hygiene
    line. `queue_count` is the number of pre-start-wait findings; a measured commit
    aggregate gets its own wording through `queue_aggregate`. `pr_floor` swaps the
    "gate your merge" framing for the PR-floor one so the
    TOC doesn't contradict the demotion banner. [] when there's nothing to list."""
    if not pole_wfs:
        return []
    grouped = all(p.get("_pole_group") in {"holds-up", "rare-last", "unconfirmed"}
                  for p in pole_wfs)
    has_unconfirmed = any(p.get("required_reachable") is False for p in pole_wfs)
    all_confirmed_are_rare = (grouped and not any(
        p.get("_pole_group") == "holds-up" for p in pole_wfs))
    intro = ("the file-backed workflows that set your PR-floor (no file-backed required "
             "gate exists)" if pr_floor else
             "the measured PR checks, with unconfirmed merge blockers labelled explicitly"
             if has_unconfirmed else "the checks that gate your merge")
    if all_confirmed_are_rare and not pr_floor and not has_unconfirmed:
        intro = "measured conditional last-finishers, without calling a rare row a merge gate"
    heading = "Measured checks" if has_unconfirmed else "Critical path"
    lines = ["## 📋 Contents", "",
             f"**🐌 {heading}** — {intro}, each linking to its long-pole drill-down "
             "(waterfall → biggest lever → agent prompt):", ""]
    last_group = ""
    for i, p in enumerate(pole_wfs, 1):
        group = str(p.get("_pole_group") or "")
        if grouped and group != last_group:
            if last_group:
                lines.append("")
            if group == "holds-up":
                lines += [
                    "**Checks that hold up most PRs** - finished last on at least "
                    f"{_POLE_HOLDS_UP_MIN_COUNT} sampled PRs; longest first:", ""]
            elif group == "rare-last":
                lines += [
                    "**Long but rarely the last to finish** - finished last on fewer than "
                    f"{_POLE_HOLDS_UP_MIN_COUNT} sampled PRs; longest first, with why:", ""]
            else:
                lines += [
                    "**Could not confirm these checks block merging** - longest first; "
                    "kept visible without crowning one as the gate:", ""]
            last_group = group
        check = _lbl(_clean_label(str(p.get("check", ""))))
        head_s, _ = _pole_headline(p)
        dur = _clock(head_s)
        p50_dur = _clock(_num(p.get("p50_s")) or 0.0)
        gc = wf_gate.get(str(p.get("workflow_file", "")), 0)
        wf_base = _wf_base(p.get("workflow_file", ""))
        if p.get("required_reachable") is False:
            gates = " · could not confirm it blocks merging"
        elif p.get("_demoted_gate_framing"):
            gates = " · rarely the merge pole"
        elif gc and npop:
            gates = (f" · `{wf_base}` gates {gc}/{npop} PRs"
                     + str(p.get("_gate_frequency_suffix") or ""))
        else:
            gates = ""
        _gate_tag = " (the gate)" if (top_is_gate and i == 1) else ""
        if grouped and npop:
            own_count = int(p.get("_display_gate_count") or 0)
            frequency = f" · finishes last on {own_count}/{npop} PRs"
            if group == "rare-last":
                present = int(p.get("_present") or 0)
                reason = (
                    "feeds the terminal `needs:` gate"
                    if p.get("_upstream_gate_member") else
                    "runs in the measured `needs:` chain"
                    if p.get("_chain_member") else
                    "ran on few PRs" if present <= npop * _RARE_PRESENCE_FRAC else
                    "a slower check usually ran alongside")
                frequency += f" · {reason}"
            lead = (f"Slow mode {dur} (P50 {p50_dur})"
                    if abs(head_s - (_num(p.get("p50_s")) or 0.0)) > 0.5
                    else f"P50 {p50_dur}")
        else:
            frequency = ""
            lead = dur
        lines.append(f"{i}. {_severity_dot(head_s)} [{check}]"
                     f"(#pole-{i}) - {lead}{_gate_tag}{frequency}{gates}")
    lines.append("")
    if queue_count:
        qp = "s" if queue_count != 1 else ""
        lines += [f"**⏳ Pre-start wait** — {queue_count} job{qp} wait{'' if qp else 's'} "
                  "in queue before starting (developer wall-clock the spine above doesn't "
                  "capture): [see below](#pre-start-wait).", ""]
    elif queue_aggregate:
        lines += ["**⏳ Pre-start wait** — runner queue measured across sampled commits "
                  "(developer wall-clock before or between jobs): "
                  "[see below](#pre-start-wait).", ""]
    if tier2_toc and tier2_toc.get("rows"):
        spine_part = (f", backed by a {_spine_count_phrase(runner_spine_count, '-row cost spine')}"
                      if runner_spine_count else "")
        lines += [f"**💸 Runner-minute reductions** — ~{tier2_toc['total_min']} of "
                  f"measured, merge-safe runner-minute savings{spine_part}: "
                  "[section](#runner-minute-reductions).", ""]
        for idx, title, min_str in tier2_toc["rows"]:
            lines.append(f"{idx}. 🟢 [{title}](#r-{idx}) — {min_str}")
        if tier2_toc.get("overflow"):
            lines += ["", f"*… +{tier2_toc['overflow']} more (not shown; "
                          "kept in the findings JSON)*"]
        lines.append("")
    elif runner_spine_count:
        row_plural = "s" if min(runner_spine_count, _RUNNER_MINUTE_SPINE_CAP) != 1 else ""
        rows_phrase = _spine_count_phrase(runner_spine_count, f" workflow/job row{row_plural}")
        lines += [f"**Runner-minute cost spine** — {rows_phrase} showing where sampled "
                  "runner minutes go: "
                  "[see below](#runner-minute-reductions).", ""]
    if also_count:
        plural = "s" if also_count != 1 else ""
        if also_on_path:
            lines += [f"**🧹 Also noticed** — {also_count} finding{plural} (mostly off-path "
                      "runner-minute savings; **one or more flagged DO sit on the critical path** "
                      "and cut wall-clock): [see below](#also-noticed).", ""]
        else:
            lines += [f"**🧹 Also noticed** — {also_count} additional hygiene finding{plural} "
                      "kept outside the neutral runner-minute section (modeled/uncertified, "
                      "mostly ~0 wall-clock), below the critical path: "
                      "[see below](#also-noticed).", ""]
    return lines


_PARTIAL_MINOR_KINDS = frozenset({"sample_thinned"})
_PARTIAL_SEVERE_KINDS = frozenset({"workflow_missing", "collection_failed"})
_PARTIAL_NOT_MEASURED_KINDS = frozenset({"static_only", "gh_unavailable"})
_SAMPLE_GAP_KEYS = ("run_list_fetch_failures", "job_fetch_failures")


def _sample_gap_workflows(ds: dict[str, Any]) -> list[str]:
    """Every workflow named in either gap list, deduped and sorted."""
    out: set[str] = set()
    for k in _SAMPLE_GAP_KEYS:
        gaps = ds.get(k)
        if not isinstance(gaps, list):
            continue
        for g in gaps:
            if isinstance(g, dict) and g.get("workflow_file"):
                out.add(str(g["workflow_file"]))
    return sorted(out)


def _derived_partial_kind(ds: dict[str, Any]) -> str:
    """The effective severity key for a `data_sources` dict — the stamped
    `partial_kind` when there is one, else derived from the DATA by the same rule the
    collector uses (never guessed from the reason's prose). "" means coverage is clean.

    The derivation exists only for docs that predate the stamp (the committed worked
    examples); `collect()` now stamps the key on every exit."""
    if ds.get("auth_interrupted") is True:
        return "collection_failed"
    kind = ds.get("partial_kind")
    if kind:
        return str(kind)
    if _sample_gap_workflows(ds):
        return "workflow_missing"
    errs = ds.get("gh_error_count")
    if isinstance(errs, int) and not isinstance(errs, bool) and errs:
        return "sample_thinned"
    return ""


def _measurement_is_broken(ds: dict[str, Any]) -> bool:
    """True when an EMPTY critical path is a hole in the data, not a quiet repo.

    THE cardinal rule of this disclosure, and the one that was violated: a report with
    no measured spine must never tell a reader whose collection just FAILED that they
    have "an archived, brand-new, or low-activity repo". That is a confident WRONG
    diagnosis of a broken fetch, and it invites exactly the wrong conclusion ("my CI is
    quiet") — the honest note lives 50 lines further down in the Data Sources footer,
    which is not where the headline takeaway is formed.

    Reachable without anything exotic: sustained 5xx / timeouts on the run-list
    endpoints wipe every workflow out of the sample and stamp `workflow_missing`, NOT
    `collection_failed`. Branching the banner on `collection_failed` alone (as it once
    did) closed this for exactly ONE of the five kinds.

    So the test is INVERTED — anything that is not explicitly "the gh pass never ran"
    (`static_only` / `gh_unavailable`, which the report already announces up top) counts
    as a broken measurement, INCLUDING a merely thinned sample: with no spine at all,
    even one failed call means we cannot tell a quiet repo from a fetch that lost the
    runs. A new severity key added to the collector therefore defaults to the LOUD
    banner, which is the safe direction to be wrong in."""
    kind = _derived_partial_kind(ds)
    return bool(kind) and kind not in _PARTIAL_NOT_MEASURED_KINDS


def _coverage_note(ds: dict[str, Any]) -> str:
    """The report's partial-coverage sentence, rendered at the severity the DATA says.

    Three things this must not do, each of which it used to do:

    1. Staple a MINIMIZING suffix onto every reason. "…so a few runs/jobs are absent
       from the sample - the P50s are over marginally fewer runs" is true of a handful
       of failed calls and FALSE of a total collection failure, whose own reason says
       "NO workflow could be measured". The report contradicted its own disclosure and
       downgraded a whole-repo gap to a rounding error. Severity now comes from
       `partial_kind` (data), never from string-matching the reason (prose).
    2. Render NOTHING when `gh_error_count` is 0 but a reason is set — reachable
       whenever the gap isn't a failed call (an aborted collection, a malformed body).
       The note is now keyed on the REASON's presence.
    3. Leave the sample-gap lists unrendered. A workflow whose run-list fetch failed —
       or whose per-run JOB fetches ALL failed — is MISSING from the sample, and the
       critical path is then computed from the survivors, so if the vanished one was
       the merge gate the headline is confidently WRONG. Those workflows are NAMED
       here, always. `verify_report`'s `check_run_list_gaps_named` fails any report
       that doesn't."""
    reason = str(ds.get("partial_reason") or "").strip()
    errs = ds.get("gh_error_count")
    errs = errs if isinstance(errs, int) and not isinstance(errs, bool) else 0
    missing = _sample_gap_workflows(ds)
    if not reason and errs:
        reason = f"{errs} gh API call(s) failed during collection"
    if not reason:
        return ""
    kind = _derived_partial_kind(ds)
    unnamed = [w for w in missing if w not in reason]
    named_part = ""
    if unnamed:
        named_part = (" Workflows MISSING from the sample (their run-list fetch failed, "
                      "so they are absent, not empty): "
                      + ", ".join(f"`{w}`" for w in unnamed) + ".")
    if kind in _PARTIAL_MINOR_KINDS:
        return (f" **Note:** {reason}, so a few runs/jobs are absent from the sample - "
                "the P50s are over marginally fewer runs than the totals above."
                + named_part)
    if kind in _PARTIAL_SEVERE_KINDS:
        return (f" **⚠️ Partial coverage - this audit is INCOMPLETE.** {reason}."
                f"{named_part} Anything the sections above do not mention was not "
                "necessarily absent - it may simply never have been measured.")
    return f" **Note:** {str(reason).rstrip('.')}.{named_part}"


_OPT77_WITHHELD_DOC_KEY = "opt77_withheld_candidates"
_OPT79_WITHHELD_DOC_KEY = "opt79_withheld_candidates"
_OPT80_WITHHELD_DOC_KEY = "opt80_withheld_candidates"
_OPT81_WITHHELD_DOC_KEY = "opt81_withheld_candidates"
_OPT82_WITHHELD_DOC_KEY = "opt82_withheld_candidates"
_OPT83_WITHHELD_DOC_KEY = "opt83_withheld_candidates"
_OPT84_WITHHELD_DOC_KEY = "opt84_withheld_candidates"
_OPT84_STEP_VERDICTS_DOC_KEY = "opt84_step_verdicts"
_PARALLEL_STEPS_WITHHELD_DOC_KEY = "parallel_steps_withheld_candidates"
_OPT24_WITHHELD_DOC_KEY = "opt24_withheld_candidates"
class WithheldRow(NamedTuple):
    """One pattern's whole registration in the held-back disclosure.

    `entry_shape` is the field that used to be missing, and its absence was
    not visible: both this renderer and `verify_report` hard-branched on
    `key == _OPT77_WITHHELD_DOC_KEY` to decide whether an entry names one job
    or a whole group. A fourth group-shaped pattern would therefore have been
    rendered job-shaped — `(unnamed job)` for every candidate — by both twins
    alike, so the two agreed and nothing went red. The shape is registered
    here instead, and both twins dispatch on it."""

    doc_key: str
    label: str      # the Data sources row's first cell
    noun: str       # what the count counts
    feeds: str      # the "Used for" cell
    entry_shape: Literal["job", "group", "step"]


_WITHHELD_ROWS: tuple[WithheldRow, ...] = (
    WithheldRow(_OPT79_WITHHELD_DOC_KEY, "cache hit/miss verdicts",
                "candidate cache(s)",
                "Why a candidate cache produced no finding and no uncredited line",
                "job"),
    WithheldRow(_OPT77_WITHHELD_DOC_KEY, "repeated-setup: held back",
                "candidate job group(s)",
                "Why a group of small jobs sharing one setup produced no finding",
                "group"),
    WithheldRow(_OPT80_WITHHELD_DOC_KEY, "checkout stall: held back",
                "candidate checkout(s)",
                "Why a checkout with a slow tail produced no finding",
                "job"),
    WithheldRow(_OPT81_WITHHELD_DOC_KEY, "runner class: held back",
                "candidate job(s)",
                "Why a job that ran on more than one runner label, or a long pole "
                "whose step timings could not be read, produced no runner-class "
                "finding",
                "job"),
    WithheldRow(_OPT82_WITHHELD_DOC_KEY, "type-aware lint: held back",
                "candidate lint job(s)",
                "Why a slow lint job with type-aware ESLint produced no finding",
                "job"),
    WithheldRow(_OPT83_WITHHELD_DOC_KEY, "independent steps: held back",
                "candidate long pole(s)",
                "Why a long pole whose compute steps run one after another produced "
                "no parallel-steps finding",
                "job"),
    WithheldRow(_OPT84_WITHHELD_DOC_KEY, "tool swap: held back",
                "candidate long pole step(s)",
                "Why a slow step on a long pole that may run a tool with a native "
                "drop-in produced no tool-swap finding",
                "step"),
    WithheldRow(_OPT24_WITHHELD_DOC_KEY, "test sharding: held back",
                "candidate test job(s)",
                "Why a long Go test job already split by matrix -run/-skip filters "
                "produced no sharding finding",
                "job"),
    WithheldRow(_PARALLEL_STEPS_WITHHELD_DOC_KEY, "parallel steps: held back",
                "candidate lever(s)",
                "Why a lever priced from step times on a job that runs steps side by "
                "side claims no saving",
                "job"),
)

_OPT77_WITHHOLD_PHRASES: dict[str, str] = {
    "no_yaml_jobs":
        "the workflow file could not be read, so which jobs depend on which was unknown",
    "needs_graph_undecidable":
        "which jobs wait on which could not be fully traced, so merging them "
        "could not be shown safe",
    "group_never_ran_complete_in_one_sampled_run":
        "the sampled runs never had every job in the group run together, so the "
        "saving could not be measured",
    "collapsing_the_whole_workflow_would_lengthen_the_merge_gate":
        "every job the workflow declares is in the group, so the group sets "
        "the pull-request wait itself, and collapsing it into one job would "
        "make that wait longer",
    "no_job_outside_the_group_runs_often_enough_to_measure_against":
        "other jobs exist, but none ran often enough in the sampled runs to show "
        "that merging these would not make the pipeline slower",
    "a_job_the_workflow_file_does_not_declare_ran_with_the_group":
        "every job the workflow file declares is in the group, but the sampled "
        "runs also carried a job it does not declare, so what would be left "
        "after merging could not be established",
}
_OPT80_WITHHOLD_PHRASES: dict[str, str] = {
    "fewer_than_the_minimum_tail_runs":
        "too few slow checkouts in the sampled runs to tell a stall from a one-off",
    "retry_configuration_could_not_be_read":
        "the checkout's retry and timeout settings could not be read from the workflow",
    "tail_run_has_no_log_to_fetch":
        "the slow runs had no log to read (still running or skipped)",
    "tail_run_step_window_unreadable":
        "the slow runs' checkout step times could not be read, so their logs "
        "could not be checked",
    "tail_run_log_unavailable":
        "the slow runs' logs could not be retrieved (most likely expired)",
    "log_carries_no_parseable_timestamps":
        "the slow runs' logs carry no timestamps, so a pause could not be measured",
    "log_lines_without_timestamps":
        "too much of the slow runs' logs lacks timestamps to trust a pause measurement",
    "progress_lines_all_outside_step_window":
        "the slow runs' logs show fetch progress only outside the checkout "
        "step's own time window",
    "log_carries_no_progress_vocabulary":
        "the slow runs' logs show no fetch progress lines (most likely because "
        "progress output is switched off)",
    "quoted_progress_line_is_credential_shaped":
        "the only log evidence looked like a credential and was discarded",
    "no_tail_run_log_was_probed":
        "no slow run's log was read",
    "tail_run_past_the_log_probe_budget":
        "there were more slow runs than the audit reads logs for, and the rest "
        "were never read",
}
_OPT81_WITHHOLD_PHRASES: dict[str, str] = {
    "runner_label_not_classifiable_by_size":
        "a runner label could not be classified by size (a self-hosted or custom "
        "label), so no runner-class comparison could be made",
    "fewer_than_min_samples_on_two_labels":
        "the job ran on more than one runner label, but not often enough on two "
        "of them to compare their medians",
    "more_than_two_qualifying_runner_labels":
        "the job ran often enough on three or more runner labels, so there is no "
        "single pair to compare",
    "step_lists_differ":
        "the job did not run the same steps on both runner labels, so it is not "
        "the same job on both",
    "not_interleaved":
        "the two labels ran in different periods (a runner switch), so the gap "
        "could come from code changes made in between, not the runner",
    "a2_dominant_step_unresolved":
        "the long pole's step timings could not be read, so whether its time is "
        "compute could not be established",
}
_OPT82_WITHHOLD_PHRASES: dict[str, str] = {
    "lint_step_uses_runtime_expression":
        "the lint step's command or working directory is only known when the "
        "workflow runs",
    "lint_delegated_to_unread_tool":
        "the lint step hands lint to another tool or action (such as turbo, nx, "
        "lerna, make, Next.js or a node script) whose own configuration this "
        "audit did not read",
    "package_json_unreadable":
        "the package.json that defines the lint step's script could not be read",
    "type_aware_lint_scan_missing":
        "the repository scan behind this report carries no ESLint config read, "
        "so whether lint builds the type graph is unknown",
    "eslint_config_walk_incomplete":
        "the audit stopped reading the repository's folders before the lint "
        "job's directory, so a nearer ESLint config may have been missed",
    "eslint_config_lookup_ambiguous":
        "a nested ESLint config below the lint job's directory may apply, "
        "depending on the ESLint version",
    "shared_config_unfollowable":
        "the lint config extends a package this audit did not read",
    "config_import_unfollowed":
        "the ESLint config imports a local file this audit could not read",
    "type_aware_rule_without_parser_setting":
        "the ESLint config turns on a type-aware rule but sets type-aware "
        "parsing somewhere this audit did not read",
    "lint_script_unresolvable":
        "the lint step runs a package script this audit could not trace to the "
        "command it runs",
    "lint_step_cd_untraceable":
        "the lint step changes directory (`cd`) to a place this audit could not "
        "follow, so which ESLint config applies is unknown",
    "type_aware_config_reader_failed":
        "the ESLint config reader failed, so whether lint builds the type graph "
        "is unknown",
    "no_eslint_config_found":
        "no ESLint config was found for the lint job's directory, so whether it "
        "builds the type graph is unknown",
    "eslint_config_unreadable":
        "an ESLint config the lint job uses could not be read",
    "type_aware_setting_unresolvable":
        "the ESLint config sets type-aware parsing from a value only known when "
        "it runs",
    "rule_setting_unresolvable":
        "the ESLint config sets a type-aware rule from a value only known when "
        "it runs",
    "no_enumerable_type_aware_rule":
        "type-aware parsing is on, but no type-aware rule could be named from "
        "the config",
}
_OPT83_WITHHOLD_PHRASES: dict[str, str] = {
    "pole_step_timings_unavailable":
        "the long pole's per-step timings could not be read, so which steps "
        "run one after another is unknown",
    "workflow_yaml_unavailable":
        "the long pole's workflow file could not be read, so whether its steps "
        "depend on each other is unknown",
    "pole_job_not_matched_in_yaml":
        "the long pole could not be matched to one job in its workflow file",
    "job_has_an_unreadable_parallel_group":
        "some of the job's steps sit in a parallel step group that could not be "
        "read, so whether the steps depend on each other could not be told",
    "pole_step_entries_unreadable":
        "the long pole's per-step records could not be read (a step with no "
        "name or category, or one name twice), so which steps qualify is unknown",
    "pole_workflow_ambiguous":
        "the long pole's check is produced by more than one workflow file, so "
        "which file's steps ran is unknown",
    "measured_step_not_matched_in_yaml":
        "a qualifying step could not be matched to exactly one step in the "
        "workflow file, so the steps' order is unknown",
    "background_is_an_expression":
        "a step up to the last of them sets `background:` with an expression, so "
        "whether it runs alongside them is only known when the workflow runs",
    "step_uses_runtime_expression":
        "a step's command, settings or working directory is only known when "
        "the workflow runs",
    "siblings_share_a_cache_or_artifact":
        "two of the steps use the same cache or artifact",
    "sibling_is_an_action":
        "one of the steps is an action whose effects (files, environment, "
        "outputs) this audit did not read",
    "candidate_publishes_deploys_or_uploads":
        "a step publishes, deploys or uploads, which relies on the steps beside "
        "it having passed first",
    "sibling_reads_another_siblings_output":
        "one step reads another step's outputs, so they must run in order",
    "sibling_writes_env_output_or_path":
        "a step writes GITHUB_ENV, GITHUB_OUTPUT or GITHUB_PATH that a later step "
        "could read",
    "step_changes_directory":
        "a step changes directory, so which files it touches could not be told",
    "siblings_share_a_build_tree":
        "a step builds into the same directory another step works in, so one "
        "may read what the other writes",
    "step_condition_depends_on_order":
        "a step carries an `if:` condition, whose outcome can depend on the "
        "steps before it",
    "candidate_has_continue_on_error":
        "a step is allowed to fail (`continue-on-error`), which changes what a "
        "failing step does to the job once the steps run side by side",
    "siblings_share_tool_state":
        "the steps share a service container, the Docker daemon, or one tool's "
        "output folder or coverage file, so they could collide",
    "candidate_runs_an_install":
        "a step installs dependencies, which the other steps read while it "
        "writes them",
    "job_starts_a_container_or_background_server":
        "the job starts a container or a background server that the steps "
        "would all use at once",
    "separate_job_matrix_job":
        "the steps cannot share one runner, and the job is a matrix, so a sibling "
        "job would repeat its setup in every cell and its added cost per run could "
        "not be stated",
    "separate_job_later_step_may_read_moved_output":
        "the steps cannot share one runner, and a later step or a job output may "
        "read what a moved step writes, so moving it to its own job could drop "
        "that check",
    "separate_job_prerequisite_unclassified":
        "the steps cannot share one runner, and a step before them is not setup, "
        "checkout or install, so what a sibling job would have to repeat is "
        "unmeasured",
}
_OPT84_WITHHOLD_PHRASES: dict[str, str] = {
    "python_config_unreadable": "a Python config or requirements input could not be fully read",
    "pole_workflow_ambiguous":
        "the long pole's check is produced by more than one workflow file, so "
        "which file's step ran is unknown",
    "pole_step_entries_unreadable":
        "the long pole's per-step records could not be read (a step with no "
        "name or category, or one name twice), so which step is slow is unknown",
    "pole_step_timings_unavailable":
        "the long pole's per-step timings could not be read, so which step is "
        "slow is unknown",
    "workflow_yaml_unavailable":
        "the long pole's workflow file could not be read, so what the slow step "
        "runs is unknown",
    "pole_job_not_matched_in_yaml":
        "the pole's job could not be tied to one job in its workflow file (a job "
        "produced through a reusable workflow call, or a matrix job whose name is "
        "an expression, for example), so the step's command could not be read",
    "measured_step_not_matched_in_yaml":
        "the slow step could not be matched to exactly one step in the workflow "
        "file, so what it runs is unknown",
    "command_has_expression":
        "the slow step's command, settings or working directory is only known "
        "when the workflow runs",
    "command_changes_directory":
        "the slow step changes directory, so which project's tools it runs is "
        "unknown",
    "script_unresolvable":
        "the slow step runs a script this audit could not follow to the tool it "
        "calls",
    "delegated_script_unresolved":
        "the slow step hands off to a task runner whose target scripts this "
        "audit could not resolve",
    "package_json_unreadable":
        "the package.json the slow step's scripts come from could not be read",
    "candidate_is_an_action":
        "the slow step is an action, and what it runs is inside the action",
    "eslint_config_unreadable":
        "the ESLint config the slow step uses could not be fully read, so "
        "whether the faster linter covers its rules is unknown",
    "typescript_version_unreadable":
        "the TypeScript version could not be read, so whether the repo is "
        "already on the native compiler is unknown",
    "typescript_project_unreadable":
        "the TypeScript project configuration or one of its bases could not "
        "be resolved, so whether tsc only checks types is unknown",
    "working_directory_unknown":
        "the slow step's working directory could not be placed inside the "
        "checkout, so which package.json applies is unknown",
    "install_layout_unreadable":
        "the package-manager files (package.json, .yarnrc.yml, .npmrc or "
        "pnpm-workspace.yaml) of the install's directory or one above it were not "
        "read, so whether bun is already in use or can replace the installer is "
        "unknown",
    "type_aware_lint_scan_missing":
        "the scan that wrote this findings file recorded no lint-tooling read, so "
        "the step's tools could not be checked",
    "type_aware_config_reader_failed":
        "the scan's lint-tooling reader failed, so the step's tools could not be "
        "checked",
}
_OPT84_STEP_VERDICT_PHRASES: dict[str, str] = {
    "tool_not_in_table": "the step does not match a tool swap in the table",
    "target_already_in_use": "the replacement tool is already in use",
    "tsc_emits_not_in_v1": "tsc emits files or uses an unsupported type-check command",
    "eslint_reported_by_opt82": "the type-aware lint finding already covers this ESLint step",
    "install_swap_blocked":
        "the install uses Yarn Plug'n'Play or a pnpm install hook the replacement does not carry",
}
_PARALLEL_STEPS_WITHHOLD_PHRASES: dict[str, str] = {
    "dominant_step_runs_inside_a_parallel_group":
        "the job's slowest steps run side by side with other steps (in a "
        "parallel step group or in the background), so their times overlap and "
        "cutting one does not come straight off the job; no saving is claimed",
}
_OPT24_WITHHOLD_PHRASES: dict[str, str] = {
    "go_matrix_partition_unverified":
        "the job already splits go test across matrix legs with -run or -skip "
        "filters, but whether every test runs in exactly one leg could not be "
        "verified from the workflow and the checkout, so no sharding advice is given",
}
_WITHHELD_PHRASES_BY_KEY: dict[str, dict[str, str]] = {
    _OPT24_WITHHELD_DOC_KEY: _OPT24_WITHHOLD_PHRASES,
    _OPT77_WITHHELD_DOC_KEY: _OPT77_WITHHOLD_PHRASES,
    _PARALLEL_STEPS_WITHHELD_DOC_KEY: _PARALLEL_STEPS_WITHHOLD_PHRASES,
    _OPT80_WITHHELD_DOC_KEY: _OPT80_WITHHOLD_PHRASES,
    _OPT81_WITHHELD_DOC_KEY: _OPT81_WITHHOLD_PHRASES,
    _OPT82_WITHHELD_DOC_KEY: _OPT82_WITHHOLD_PHRASES,
    _OPT83_WITHHELD_DOC_KEY: _OPT83_WITHHOLD_PHRASES,
    _OPT84_WITHHELD_DOC_KEY: _OPT84_WITHHOLD_PHRASES,
}
_WITHHELD_UNMAPPED_PHRASE = "a reason this report has no plain-English wording for"
_WITHHELD_JOBS_SHOWN = 5
_WITHHELD_SHAPE_BY_KEY: dict[str, str] = {r.doc_key: r.entry_shape
                                          for r in _WITHHELD_ROWS}
_WITHHELD_MODAL_LEAD = "most commonly, "
_WITHHELD_TIED_LEAD = "equally often, "


_WITHHELD_CELL_ESCAPES = ("\\", "|", "[", "]", "(", ")", "_", "<", ">", "`",
                          "*", "&", "~")


def _withheld_cell_text(text: object) -> str:
    """Repo-controlled text (a job or workflow name) made safe for one table
    cell: whitespace and newlines collapsed, then each of
    `\\` `|` `[` `]` `(` `)` `_` `<` `>` `` ` `` `*` `&` `~` backslash-escaped
    (`\\` first, see above) so a name cannot split the row, open a code span,
    or turn itself into a link — and so that two names differing only in
    punctuation stay two names. Enumerated, not "every markdown-active
    character": that claim was wider than the list kept. `verify_report`
    carries a byte-identical transform, pinned equal by a coupling test."""
    out = re.sub(r"\s+", " ", str(text)).strip()
    for _ch in _WITHHELD_CELL_ESCAPES:
        out = out.replace(_ch, "\\" + _ch)
    return out


def _withheld_entries(rows: list[dict[str, Any]], key: str) -> list[str]:
    """The distinct, sorted entries of one withheld-candidate list. An OPT77
    entry is a group ("lint + test in ci.yml"); an OPT79 / OPT80 entry is a job,
    qualified with its workflow file only when two workflows share the job
    name, so the two stay tellable apart.

    The `(unnamed job)` / `"a group"` fallbacks below are UNREACHABLE from any
    real detector path — every recording site is guarded, by an explicit
    `ctx.get("job")` on OPT79's pre-probe exit and structurally everywhere else
    (candidate names are built from a list that skips blanks) — and
    `verify_report` fails a run that produces one outright. They are kept
    deliberately, because the renderer's job is to always produce a report,
    even from a document a bug has malformed, and an entry rendered as an empty
    string is worse than one rendered as a visible marker.

    What the test behind that claim checks, exactly: every way the collector's
    withheld-candidate lists can be written to is an append of a dict literal
    whose name field is bound to a non-empty expression, and OPT79's
    pre-probe site — the one name that is not structurally non-empty — sits
    under a condition that tests it, located by walking that function's own
    conditions. A site that recorded a row some other way (built elsewhere and
    passed in by variable) would be caught as an unrecognised shape, but a
    name that is non-empty in the source and empty at runtime is beyond it."""
    def _wf(r: dict[str, Any]) -> str:
        return str(r.get("workflow_file") or "").replace("\\", "/").rsplit("/", 1)[-1]

    out: set[str] = set()
    if _WITHHELD_SHAPE_BY_KEY.get(key) == "group":
        for r in rows:
            jobs = r.get("jobs")
            names = sorted(
                _withheld_cell_text(str(j).strip() or "(unnamed job)")
                for j in jobs) if isinstance(jobs, list) and jobs else [
                    _withheld_cell_text(r.get("group") or "a group")]
            wf = _wf(r)
            out.add(" + ".join(names) + (f" in {_withheld_cell_text(wf)}" if wf else ""))
        return sorted(out)
    wfs_of: dict[str, set[str]] = {}
    for r in rows:
        wfs_of.setdefault(str(r.get("job") or "").strip(), set()).add(_wf(r))
    for r in rows:
        raw = str(r.get("job") or "").strip()
        wf = _wf(r)
        shown = _withheld_cell_text(raw or "(unnamed job)")
        shown = (f"{_withheld_cell_text(wf)} / {shown}"
                 if len(wfs_of[raw]) > 1 and wf else shown)
        steps = r.get("steps")
        if (_WITHHELD_SHAPE_BY_KEY.get(key) == "step" and isinstance(r.get("step"), str)
                and r["step"].strip()):
            steps = [r["step"]]
        if isinstance(steps, list) and steps:
            shown += " (" + " + ".join(_withheld_cell_text(x) for x in steps) + ")"
        out.add(shown)
    return sorted(out)


def _withheld_candidates_line(doc: dict[str, Any] | None, key: str,
                              noun: str) -> str | None:
    """`N <noun> held back (<jobs>): <plain-English reason>.` from one of the
    collector's withheld-candidate lists, or None when nothing was held back.
    N counts every entry; the reason is the commonest gate's phrase (ties go to
    the alphabetically first gate); at most `_WITHHELD_JOBS_SHOWN` entries are
    named, then ", and K more". `verify_report` re-derives the whole line.

    The count and the named entries cover EVERY candidate, but the reason is
    only the commonest gate's. Printed flat, the sentence asserts that reason
    of every job it names — untrue as soon as a second gate contributed, and
    the reader has no way to see it. So the reason is prefixed with
    `_WITHHELD_MODAL_LEAD` whenever more than one distinct gate is
    represented, with `_WITHHELD_TIED_LEAD` when the top two gates held back
    the same number (there is no commonest one to report, and saying "most
    commonly" of a tie is simply false), and left unhedged only when one gate
    accounts for the whole list."""
    rows = [r for r in ((doc or {}).get(key) or []) if isinstance(r, dict)]
    if key == _OPT84_WITHHELD_DOC_KEY and doc is not None and _OPT84_STEP_VERDICTS_DOC_KEY in doc:
        rows += [r for r in (doc.get(_OPT84_STEP_VERDICTS_DOC_KEY) or [])
                 if isinstance(r, dict)]
        if not rows:
            return None
        reasons = _OPT84_WITHHOLD_PHRASES | _OPT84_STEP_VERDICT_PHRASES
        entries = set()
        for r in rows:
            wf, job, step = (_withheld_cell_text(_fence_safe(r.get(field) or ""))
                             for field in ("workflow_file", "job", "step"))
            where = f"{wf} / {job}" if wf else job
            if step:
                where += f" ({step})"
            reason = reasons.get(str(r.get("gate")), _WITHHELD_UNMAPPED_PHRASE)
            entries.add(f"{where}: {reason}")
        ordered = sorted(entries)
        shown = "; ".join(ordered[:_WITHHELD_JOBS_SHOWN])
        if len(ordered) > _WITHHELD_JOBS_SHOWN:
            shown += f", and {len(ordered) - _WITHHELD_JOBS_SHOWN} more"
        return f"{len(ordered)} {noun} held back: {shown}."
    if not rows:
        return None
    counts: dict[str, int] = {}
    for r in rows:
        g = str(r.get("gate") or "unknown")
        counts[g] = counts.get(g, 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    top = ranked[0][0]
    entries = _withheld_entries(rows, key)
    jobs = ", ".join(entries[:_WITHHELD_JOBS_SHOWN])
    if len(entries) > _WITHHELD_JOBS_SHOWN:
        jobs += f", and {len(entries) - _WITHHELD_JOBS_SHOWN} more"
    phrase = _WITHHELD_PHRASES_BY_KEY.get(key, {}).get(
        top, _WITHHELD_UNMAPPED_PHRASE)
    lead = ""
    if len(ranked) > 1:
        lead = (_WITHHELD_TIED_LEAD if ranked[1][1] == ranked[0][1]
                else _WITHHELD_MODAL_LEAD)
    return f"{len(entries)} {noun} held back ({jobs}): {lead}{phrase}."


def _opt96_unresolved_line(doc: dict[str, Any]) -> str:
    """The OPT96 held-back disclosure: PR cache readers the scan could not decide
    (a save it cannot read may seed them). Not a coverage gap: every workflow
    file was scanned. "" when nothing was held back."""
    entries = [e for e in (doc.get("opt96_unresolved") or []) if isinstance(e, dict)]
    if not entries:
        return ""
    names = []
    for e in entries:
        if e.get("job"):
            wf = str(e.get("workflow_file") or "").rsplit("/", 1)[-1]
            names.append(_flatten_cell(f"`{e['job']}` in `{wf}`"))
    names = list(dict.fromkeys(names))
    shown = ", ".join(names[:5]) + (f", and {len(names) - 5} more" if len(names) > 5 else "")
    reasons = "; ".join(dict.fromkeys(_flatten_cell(str(e.get("reason") or "")) for e in entries))
    lead = f"{len(names)} cache reader(s) held back ({shown})" if names else "held back"
    return f"{lead}: {reasons}."


def _opt98_report_block(doc: dict[str, Any]) -> list[str]:
    """Uncredited repeated-validation evidence stays visible even on drilled poles."""
    findings = [f for f in doc.get("findings", []) if f.get("pattern") == "OPT98"]
    if not findings:
        return []
    out = ["## Repeated merge validation", ""]
    catalog = _build_catalog_url(doc.get("skill_commit_sha"))
    for finding in findings:
        wf = finding.get("workflow_file")
        out += [f"### OPT98: {finding.get('title', 'Repeated validation')}" + (f" — `{wf}`" if wf else ""), "",
                str(finding.get("evidence", "")), "",
                "No wall-clock or runner-minute saving is credited.", "",
                *_hygiene_prompt("OPT98", str(finding.get("title", "")), [finding],
                                 _catalog_anchor(catalog, [finding]))]
    return out


_OPT97_ROW_ENTRIES = 5


def _opt97_capacity_cells(doc: dict[str, Any]) -> tuple[str, str, str]:
    """(check-this, held-back, fetch) cells for OPT97's Data sources rows."""
    notes = [n for n in (doc.get("opt97_notes") or []) if isinstance(n, dict)]

    def where(n: dict[str, Any]) -> str:
        return (f"{_withheld_cell_text(n.get('workflow_file', ''))} / "
                f"{_withheld_cell_text(n.get('job', ''))}")

    def capped(parts: list[str]) -> str:
        extra = len(parts) - _OPT97_ROW_ENTRIES
        return "; ".join(parts[:_OPT97_ROW_ENTRIES]) + (
            f"; +{extra} more in findings JSON" if extra > 0 else "")
    check = [f"{where(n)}: competition not measured "
             f"({_withheld_cell_text(n.get('detail') or 'not read')})"
             for n in notes if n.get("reason") == "competition not measured"]
    held = [f"{where(n)}: too few samples "
            f"({_withheld_cell_text(n.get('samples', 0))}; minimum 15)"
            for n in notes if n.get("reason") == "too few samples"]
    held += [f"{_withheld_cell_text(n.get('workflow_file', ''))}: "
             f"{_withheld_cell_text(n.get('unresolved', 0))} of "
             f"{_withheld_cell_text(n.get('jobs', 0))} sampled jobs not matched to one YAML job"
             for n in notes if n.get("reason") == "unresolved jobs"]
    calls = doc.get("opt97_competition_calls")
    fetch = ""
    if isinstance(calls, dict) and calls.get("populations"):
        fetch = (f"{calls.get('run_pages', 0)} run-list pages and {calls.get('job_lists', 0)} "
                 f"job lists read for {calls.get('populations')} candidate population(s); "
                 "at most 3 pages and 60 job lists each")
    return (capped(check) if check else "", capped(held) if held else "", fetch)


def _timing_source_row(doc: dict[str, Any]) -> "tuple[str, str, str] | None":
    """The Data sources row naming where each run-timing family came from: sling
    (when installed, signed in and able to read the repository) or gh. Rendered
    from fixed family labels only, never from sling or gh text. None for a
    findings file written before the `timing_sources` stamp existed."""
    sources = doc.get("timing_sources")
    if not isinstance(sources, dict):
        return None
    return ("Timing source", _timing_source_cell(sources),
            "Where each run-timing family came from")


def _data_sources_footer(doc: dict[str, Any], repo: str,
                         lead: "list[str] | None" = None) -> list[str]:
    """A structured Data Sources table at the foot of the report - which tiers ran,
    their coverage, and what each fed. `lead` (owner UX edit 2026-07-19) is the prose
    provenance block ("Where this data comes from"), now consolidated HERE as the
    section's lead block instead of rendering after the Contents; it explains the
    level-by-level scopes above the at-a-glance audit table. Ported from report.py's
    `_data_sources_block`."""
    ds = doc.get("data_sources") or {}
    sha = doc.get("commit_sha")
    skill_sha = doc.get("skill_commit_sha")
    scanned_at = str(doc.get("scanned_at") or "")
    dirty = "-dirty" if doc.get("skill_tree_dirty") else ""
    if isinstance(skill_sha, str) and skill_sha.startswith("installed:"):
        skill_part = f" (skill build `{skill_sha}`)" + release_suffix(doc.get("skill_release"))
    else:
        _tree = _skill_scripts_tree_sha()
        _prov = f"skill commit `{skill_sha[:7]}{dirty}`" if skill_sha else ""
        if skill_sha and _tree:
            _prov += f", scripts tree `{_tree}`"
        skill_part = f" ({_prov})" if _prov else ""
    short_sha = sha[:7] if sha else "no-sha"
    tiers = ds.get("tiers_run") or []
    rows: list[tuple[str, str, str]] = [
        (f"ci-speedup static scan{skill_part}",
         f"All `.github/workflows/*.yml` under the analyzed tree ({short_sha})",
         "Static pattern detection (full OPT catalog)")]
    if "gh-timing" in tiers:
        runs, jobs = ds.get("runs_sampled"), ds.get("jobs_sampled")
        cov = (f"{_count_noun(runs, 'run') if isinstance(runs, int) else '? runs'} / "
               f"{_count_noun(jobs, 'job') if isinstance(jobs, int) else '? jobs'} sampled")
        rows.append(("gh runs/jobs API (timestamps)", cov,
                     "Critical-path + per-step P50"))
    else:
        rows.append(("gh runs/jobs API (timestamps)", "not run",
                     "gh could not start (the reason is in the Note)"
                     if ds.get("partial_kind") == "gh_unavailable" else
                     "Pass `--repo owner/repo` (with `gh`) to sample run/job timing"))
    if "job-logs" in tiers or "logs" in tiers:
        logs_n = ds.get("logs_fetched")
        if not isinstance(logs_n, int):
            logs_n = len((doc.get("data_bundle") or {}).get("logs") or [])
        rows.append(("job logs",
                     f"{logs_n} job log(s) sampled" if logs_n else "none",
                     "Step internals + cross-run magnitude (deeper levels)"))
    else:
        rows.append(("job logs", "not run",
                     "Sampled only for a slow pole worth log-level inspection"))
    _timing_row = _timing_source_row(doc)
    if _timing_row is not None:
        rows.append(_timing_row)
    _probe = ds.get("cache_probe_logs")
    if isinstance(_probe, dict) and isinstance(_probe.get("probed"), int) \
            and _probe["probed"] > 0:
        _pn = _probe["probed"]
        _rn = _probe.get("returned")
        _rn = _rn if isinstance(_rn, int) else 0
        cov = (f"{_pn} job log(s) read" if _rn == _pn
               else f"{_rn} of {_pn} job log(s) returned content")
        _pl = _probe.get("planned")
        if isinstance(_pl, int) and _pl > _pn:
            cov += f" ({_pn} of {_pl} planned)"
        _bud = _probe.get("budget")
        if isinstance(_bud, int) and _bud > 0:
            cov += f" (capped at {_bud} for the repository)"
        rows.append(("cache hit/miss log probe", cov,
                     "Splitting a cached job's runs into cache hits and misses"))
    _compile_probe = ds.get("shard_compile_probe_logs")
    if isinstance(_compile_probe, dict) \
            and isinstance(_compile_probe.get("planned"), int) \
            and _compile_probe["planned"] > 0:
        _planned = _compile_probe["planned"]
        _returned = _compile_probe.get("returned")
        _returned = _returned if isinstance(_returned, int) else 0
        cov = (f"{_planned} job log(s) read" if _returned == _planned
               else f"{_returned} of {_planned} job log(s) returned content")
        rows.append(("test compile log probe", cov,
                     "Separating repeated pre-test compilation from shardable test work"))
    _yaml_src = ds.get("workflow_yaml_source")
    if isinstance(_yaml_src, dict) and (_yaml_src.get("checkout") or _yaml_src.get("api")):
        _co = int(_yaml_src.get("checkout") or 0)
        _api = int(_yaml_src.get("api") or 0)
        _parts = []
        if _co:
            _parts.append(f"{_co} from the analyzed checkout")
        if _api:
            _parts.append(f"{_api} from the gh contents API (default branch HEAD)")
        rows.append(("workflow YAML", " / ".join(_parts),
                     "`on:` triggers, matrix/shard axes, job timeouts (detector inputs)"))
    _par = parallel_steps_disclosure(doc.get("parallel_steps"))
    if _par:
        rows.append(("Parallel steps", _par,
                     parallel_steps_used_for(doc.get("parallel_steps"))))
    _jest_coverage = doc.get("jest_coverage_notes")
    if isinstance(_jest_coverage, list):
        _notes = sorted({str(row.get("note")) for row in _jest_coverage
                         if isinstance(row, dict) and row.get("note")})
        if _notes:
            rows.append(("Jest coverage configuration", _flatten_cell("; ".join(_notes)),
                         "Provider comparison guidance; no saving credited without "
                         "matched measurements"))
    for _row in _WITHHELD_ROWS:
        _wline = _withheld_candidates_line(doc, _row.doc_key, _row.noun)
        if _wline:
            rows.append((_row.label, _wline, _row.feeds))
    _queue = ds.get("merge_queue") or {}
    _queue_limits = [_queue[k] for k in ("branch_rule", "merged_prs") if _queue.get(k)]
    if _queue.get("unmeasured_workflows"):
        _queue_limits.append("queue/PR timing not measured for " + ", ".join(_queue["unmeasured_workflows"]))
    if _queue.get("unreadable_workflows"):
        _queue_limits.append("workflow configuration not readable for " + ", ".join(_queue["unreadable_workflows"]))
    if _queue.get("static_unknown"):
        _queue_limits.append("queue scope not settled for " + ", ".join(_queue["static_unknown"]))
    if _queue.get("thin_samples"):
        _queue_limits.append("too few queue/PR runs for " + ", ".join(_queue["thin_samples"]))
    if _queue.get("pr_runs_differ"):
        _queue_limits.append("PR runs differ from queue runs for " + ", ".join(_queue["pr_runs_differ"]))
    if _queue_limits:
        rows.append(("Merge queue", _flatten_cell("; ".join(_queue_limits)), "Repeated validation; unavailable evidence is not an all-clear"))
    _opt96_line = _opt96_unresolved_line(doc)
    if _opt96_line:
        rows.append(("cache seeding: held back", _opt96_line,
                     "Why a PR cache restore with no visible default-branch save "
                     "produced no OPT96 finding"))
    _check, _held, _calls = _opt97_capacity_cells(doc)
    if _check:
        rows.append(("single-slot capacity: check this", _check,
                     "OPT97 populations whose queue met the thresholds but whose competing "
                     "jobs could not be counted; no finding was made"))
    if _held:
        rows.append(("single-slot capacity: held back", _held,
                     "OPT97 queue versus in-flight correlation; runner-label populations "
                     "need 15 samples and one YAML job per sampled job"))
    if _calls:
        rows.append(("single-slot capacity: competition fetch", _calls,
                     "Counting every competing job in flight (all runs, any status) for OPT97"))
    out = [*_opt98_report_block(doc), "## 🗄️ Data sources", ""]
    if lead:
        out += lead
    out += ["| Source | Coverage | Used for |", "| --- | --- | --- |"]
    for src, cov, used in rows:
        out.append(f"| {src} | {cov} | {used} |")
    out.append("")
    queries = ds.get("gh_query_count")
    qpart = (f" {queries} gh API queries were made."
             if isinstance(queries, int) and queries else "")
    epart = _coverage_note(ds)
    cutoff = ds.get("sampled_runs_created_before")
    freshness = (f", created ≤ {str(cutoff)[:10]}" if cutoff
                 else " over a rolling 30-day window at scan time")
    out.append(f"**Data freshness.** Analyzer ran at `{scanned_at}`; workflow YAML is "
               f"read from the analyzed tree at commit `{short_sha}`. Timing and "
               f"activity counts reflect the sampled runs{freshness}.{qpart}{epart}")
    out.append("")
    out += _bill_scope_era_note(doc)
    return out


def _strip_emdashes(report: str) -> str:
    """Flatten every typographic dash to an ASCII hyphen at the render boundary,
    preserving spacing (' — ' -> ' - ')."""
    for glyph in _DASH_GLYPHS:
        report = report.replace(glyph, "-")
    return report


def _build_catalog_url(skill_sha: str | None) -> str:
    if not skill_sha or skill_sha.startswith("installed:"):
        ref = _DEFAULT_CATALOG_BRANCH
    else:
        ref = skill_sha
    return f"https://github.com/{_CATALOG_REPO}/blob/{ref}/{_CATALOG_PATH}"


def _starsling_footer() -> list[str]:
    """The publisher attribution that closes every report (matches the legacy
    report.py reports)."""
    return ["", "---", "", "Generated by [StarSling](https://starsling.dev) 💫"]


def _run_window(end_iso: str) -> str:
    """The 30-day sampling window as `start → end`, derived from the window's end
    date (the pin, else scan time). Falls back to a plain label if unparseable."""
    end = (end_iso or "")[:10]
    try:
        start = date.fromisoformat(end) - timedelta(days=30)
        return f"{start.isoformat()} → {end} (30-day window)"
    except ValueError:
        return "rolling 30-day window at scan time"


def _checkout_freshness_cell(doc: dict[str, Any]) -> str:
    """Which tree the static scan read, when it was not simply the user's checkout
    (issue #561). run.py fetches the default branch and scans a clean copy of its tip
    when the checkout is behind, ahead or dirty; when the fetch fails it scans the
    checkout as it stands, which must not read as current. Counts and the branch name
    only: no local file names reach the report."""
    fresh = doc.get("checkout_freshness")
    if not isinstance(fresh, dict):
        return ""
    branch = str(fresh.get("default_branch") or "")
    remote_name = str(fresh.get("remote") or "origin")
    remote = f"`{remote_name}/{branch}`" if branch else "the remote default branch"
    if fresh.get("status") == "tip":
        parts = []
        if isinstance(fresh.get("behind"), int) and fresh["behind"]:
            parts.append(f"{fresh['behind']} commit(s) behind")
        if isinstance(fresh.get("ahead"), int) and fresh["ahead"]:
            parts.append(f"{fresh['ahead']} local commit(s) ahead")
        dirty = fresh.get("dirty_count")
        if isinstance(dirty, int) and dirty:
            parts.append(f"{dirty} uncommitted change(s)")
        why = (", ".join(parts)) if parts else "on a different commit"
        return (f"the fetched tip of {remote}, which is what CI runs; the local checkout "
                f"({why}) was not modified")
    if fresh.get("status") == "unverified":
        return (f"⚠️ {remote} could not be fetched or compared, so the local checkout "
                "was audited as it stands and may be behind what CI runs")
    return ""


def _metadata_table(doc: dict[str, Any], repo: str) -> list[str]:
    """A compact, scannable header table of what the audit is anchored on: the
    audited commit (so file/line refs have a home), the runs analyzed + their
    window, the PR gate sample, and the audit's own provenance."""
    ds = doc.get("data_sources") or {}
    cp = doc.get("pr_critical_path") or {}
    sha = str(doc.get("commit_sha") or "")
    skill = str(doc.get("skill_commit_sha") or "")
    dirty = "-dirty" if doc.get("skill_tree_dirty") else ""
    scanned = str(doc.get("scanned_at") or "")[:10]
    runs, jobs = ds.get("runs_sampled"), ds.get("jobs_sampled")
    wfs = ds.get("workflows_analyzed")
    cutoff = ds.get("sampled_runs_created_before")
    spr, tgt = cp.get("sampled_pr_count"), cp.get("sample_target")

    wf_dirty = "-dirty" if doc.get("workflows_tree_dirty") else ""
    commit = (f"[`{sha[:7]}{wf_dirty}`](https://github.com/{repo}/commit/{sha}) — file & "
              "line references are anchored to this tree" if sha else "—")
    if sha and wf_dirty:
        commit += (" — **uncommitted workflow edits were present**: the YAML analyzed is "
                   "the working tree, not this commit, while the timings are this "
                   "branch's runs")
    rows = [("Audited commit", commit)]
    checkout = _checkout_freshness_cell(doc)
    if checkout:
        rows.append(("Checkout", checkout))
    if isinstance(runs, int) and isinstance(jobs, int):
        wf_part = f" across {_count_noun(wfs, 'workflow')}" if isinstance(wfs, int) else ""
        rows.append(("Runs analyzed",
                     f"{_count_noun(runs, 'run')} / {_count_noun(jobs, 'job')}{wf_part}"))
    rows.append(("Runs window", _run_window(str(cutoff) if cutoff else scanned)))
    if isinstance(spr, int) and isinstance(tgt, int):
        reason = pr_sample_stop_reason_label(cp.get("sample_stop_reason") or (
            "target_met" if cp.get("sample_complete", True)
            else "candidates_exhausted"))
        span_first = str(cp.get("sample_span_first") or "")[:10]
        span_last = str(cp.get("sample_span_last") or "")[:10]
        span = (f"; {span_first} to {span_last}"
                if span_first and span_last else "")
        sample_size = (f"{spr} PRs sampled (minimum target {tgt})"
                       if spr > tgt else f"{spr} of {tgt} PRs sampled")
        budget = ""
        reads = cp.get("sample_job_list_reads")
        cap = cp.get("sample_job_list_read_cap")
        if isinstance(reads, int) and isinstance(cap, int):
            budget = f"; {reads}/{cap} job-list reads"
        goal = ""
        if cp.get("sample_min_elapsed_days") is not None:
            goal = f"; minimum elapsed window: {cp['sample_min_elapsed_days']} days"
        warning = _gate_sample_window_note(cp)
        rows.append(("PR gate sample", f"{sample_size}: {reason}{span}{goal}{budget}{warning}"))
    if skill.startswith("installed:"):
        skill_part = f" · ci-speedup skill build `{skill}`" + release_suffix(doc.get("skill_release"))
    elif skill:
        link = f"[`{skill[:7]}{dirty}`](https://github.com/{_CATALOG_REPO}/commit/{skill})"
        skill_part = f" · ci-speedup skill commit {link}"
    else:
        skill_part = ""
    rows.append(("Audit", f"ran {scanned}{skill_part}" if scanned else "—"))

    out = [f"| Repository | `{repo}` |", "| :--- | :--- |"]
    out += [f"| **{k}** | {v} |" for k, v in rows]
    out.append("")
    return out


def _detector_observations(entry: dict[str, Any]) -> tuple[str, ...]:
    """Read multiple observations while keeping older single-ID captures usable."""
    observations = entry.get("detector_step_observations")
    ids = [entry.get("detector_step_observation")]
    if isinstance(observations, list):
        ids.extend(observations)
    return tuple(dict.fromkeys(value for value in ids if isinstance(value, str) and value))


def _flatten_cell(text: str) -> str:
    """A markdown table cell can't contain a raw newline or an unescaped pipe — and a
    >=3-backtick run in the repo evidence text that flows through here (structural /
    workflow-YAML `evidence`) would break out of a ```text fence elsewhere in the report
    AND desync `verify_report`'s fence split, so defuse it here too. No-op on clean cells.

    This is the THIRD untrusted-text sink (with `_fence_safe` and `_llm_analysis_block`):
    the appendix `**Evidence:**` lines and the Tier-2 / structural rows quote workflow-YAML
    verbatim through here WITHOUT going through `_fence_safe`, and a hardcoded token in a
    workflow file is the most likely place a credential is quoted from — so mask here too
    (#12). Masking is a no-op on clean cells, so the byte-identity contract holds."""
    return _redact_secrets(_defuse_backtick_runs(
        re.sub(r"\s+", " ", str(text)).replace("|", "\\|").strip()))


def _dedupe_findings(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse exact-duplicate occurrences (same source/pattern/file/line/evidence),
    preserving order, so the appendix's occurrence counts aren't inflated by two
    detectors firing on the same line. Ported from report.py."""
    seen: set[tuple[str, str, str, Any, str]] = set()
    out: list[dict[str, Any]] = []
    for f in findings:
        key = (f.get("source", "ci-speedup"), f.get("pattern", ""),
               f.get("workflow_file", ""), f.get("line", 0),
               (f.get("evidence") or "").strip())
        if key in seen:
            continue
        seen.add(key)
        out.append(f)
    return out


_OPT64_MIN_RETRIED_RUNS = 3


def _opt64_retry_counts(f: dict[str, Any]) -> tuple[int, int | None]:
    """Return the run count and non-failing retry count; None means unknown outcomes.

    Legacy evidence rows can establish sample size, but carry no retry conclusions.
    Missing or malformed outcome counts cannot certify that every retry failed.
    """
    stamp = _as_dict(f.get("rerun_sample"))
    n = stamp.get("retried_runs")
    valid = lambda value: isinstance(value, int) and not isinstance(value, bool) and value >= 0
    if valid(n):
        passed, unsettled = stamp.get("passed_on_retry"), stamp.get("unsettled_on_retry")
        if valid(passed) and valid(unsettled) and passed + unsettled <= n:
            return n, passed + unsettled
        return n, None
    table = _as_dict(_as_dict(f.get("measured_evidence")).get("table"))
    return len(_as_list(table.get("rows"))), None


def _opt64_held(f: dict[str, Any]) -> dict[str, Any] | None:
    """An advisory copy of a non-advisory OPT64 finding that misses the minimum
    sample or retried a flaky job, else None. Advisory means what it means for
    OPT48: not ranked, no credited saving, kept out of the report."""
    if str(f.get("pattern") or "") != "OPT64" or f.get("advisory"):
        return None
    retried, passed = _opt64_retry_counts(f)
    if passed == 0 and retried >= _OPT64_MIN_RETRIED_RUNS:
        return None
    runs = f"{retried} retried run{'s' if retried != 1 else ''}"
    why = (f"in {passed} of {runs} the job did not fail again on the retry"
           if passed is not None and passed > 0 else
           f"this rests on {runs}; a ranked saving needs at least {_OPT64_MIN_RETRIED_RUNS}"
           if retried < _OPT64_MIN_RETRIED_RUNS else
           "retry outcomes are unavailable or invalid; re-collect before crediting a saving")
    return {**f, "advisory": True, "runner_min_saving": None,
            "size_note": f"advisory, uncredited: {why}"}


def _admitted_findings(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The findings every report surface reads: exact duplicates collapsed, and
    an OPT64 below its minimum sample (or on a flaky retry) held to advisory.
    Copies, never the doc's own dicts, so the findings JSON is untouched."""
    return [_opt64_held(f) or f for f in _dedupe_findings(findings)]


def _coverage_gap_banner(scan_incomplete: list[dict[str, Any]] | None) -> list[str]:
    """A prominent warning when the static scan couldn't read/parse some workflow
    file - an unscanned file must never read as clean. [] when coverage is complete.
    Ported from report.py."""
    scan_incomplete = scan_incomplete or []
    if not scan_incomplete:
        return []
    n_files = len({str(e.get("path") or e.get("workflow_file") or "?")
                   for e in scan_incomplete if isinstance(e, dict)})
    lines = ["> [!WARNING]",
             f"> **Incomplete coverage - {n_files} workflow file(s) could "
             "not be statically scanned.** These files are **not** known to be clean - "
             "fix the cause and re-run before relying on this report.", ">",
             "> _Static scan could not read/parse:_"]
    for entry in scan_incomplete:
        wf = entry.get("path") or entry.get("workflow_file") or "?"
        lines.append(f"> - **{wf}**: {entry.get('reason', 'unknown')}")
    lines.append("")
    return lines


def _pr_floor_fallback_banner(doc: dict[str, Any], cp: dict[str, Any]) -> list[str]:
    """A prominent demotion banner when the spine is the PR-FLOOR fallback, not a
    file-backed required gate. Fires whenever collect_runs set `gate_kind ==
    "pr_floor_fallback"`, which happens two ways: (1) the required suite was readable
    but external/managed and ran on no sampled PR, so the recency-sampled file-backed
    poles are demoted IN PLACE; or (2) no file-backed pole exists at all, so the spine
    is SYNTHESIZED from per-workflow timing. Makes the demotion unmistakable so the
    PR-floor is never misread as the branch-protection gate. [] for a normal
    gate-scoped report."""
    if cp.get("gate_kind") != "pr_floor_fallback":
        return []
    rc = [str(c) for c in (doc.get("required_checks") or [])]
    unsat = bool(cp.get("required_suite_unsatisfiable"))
    degraded = unsat and (not cp.get("sample_complete")
                          or bool(cp.get("sample_fetch_failures")))
    if rc:
        shown = ", ".join(f"`{c}`" for c in rc[:5])
        more = f" (+{len(rc) - 5} more)" if len(rc) > 5 else ""
        if degraded:
            ff = cp.get("sample_fetch_failures") or 0
            why = (f"{ff} fetch failure(s)" if ff else "a short sample")
            gate_clause = (f"This repo's {len(rc)} branch-protection required check(s) — "
                           f"{shown}{more} — did not appear on any sampled PR, but the "
                           f"sample was degraded ({why}), so this may be a coverage gap "
                           "rather than a confirmed external/managed gate — re-run on a "
                           "fuller window before treating the gate as external.")
        else:
            ran_clause = ", and none ran on the sampled PRs" if unsat else ""
            gate_clause = (f"This repo's {len(rc)} branch-protection required check(s) — "
                           f"{shown}{more} — are external/managed: none maps to a workflow "
                           f"file here{ran_clause}.")
    else:
        gate_clause = ("No file-backed required check could be resolved (the required "
                       "suite is external/managed or was unreadable).")
    return ["> [!IMPORTANT]",
            "> **No file-backed required gate — the spine below is the measured "
            f"PR-floor.** {gate_clause} So there is no required-check critical path to "
            "drill. Instead, the long poles below are the **file-backed workflows that "
            "actually run on a normal PR** — the work that sets the developer's merge "
            "wait — ranked by their long-pole job. This is the PR-floor, **not** the "
            "branch-protection gate (which runs outside this repo's workflows); treat "
            "the figures as the PR-floor accordingly.", ""]


_OPT79_UNCREDITED_DOC_KEY = "opt79_uncredited_pole_caches"
_OPT79_POLE_KIND = "opt79_pole_net_negative_cache"


def _is_opt79_pole_finding(f: dict[str, Any]) -> bool:
    """OPT79's wall-clock arm, identified by its stamped kind — never by
    `wall_clock_p50_s > 0`, which the cross-check cascade may have zeroed."""
    return (str(f.get("pattern") or "") == "OPT79"
            and isinstance(f.get("cache_net_negative"), dict)
            and f["cache_net_negative"].get("kind") == _OPT79_POLE_KIND)


def _opt79_pole_for(pole: dict[str, Any],
                    findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """OPT79 pole-cache finding(s) on THIS drilled pole. They render AT the pole
    (`_opt79_pole_block`) rather than in the appendix: the finding's whole claim
    is that its excess sits on this job's share of the merge wait, and its
    credited figure is routinely below `_WALL_CLOCK_LONG_POLE_FLOOR_S` (it is
    capped at the headroom to the next-tallest job), which would otherwise drop
    it as a valueless pole-job row. Same join as `_structural_for_pole`: the
    job against the pole's check/job, never across workflows."""
    targets = [t for t in (str(pole.get("check", "")), str(pole.get("job", ""))) if t]
    if not targets:
        return []
    pole_wf = str(pole.get("workflow_file") or "")
    out: list[dict[str, Any]] = []
    for f in findings:
        if f.get("advisory") or not _is_opt79_pole_finding(f):
            continue
        if _wf_conflict(pole_wf, str(f.get("workflow_file") or "")):
            continue
        routed_jobs = (f.get("wall_clock_affected_jobs")
                       if ((f.get("wall_clock_p50_s") or 0) > 0
                           and isinstance(f.get("wall_clock_affected_jobs"), list))
                       else f.get("affected_jobs"))
        jobs = [str(j) for j in (routed_jobs or []) if str(j)]
        if any(j == t or _same_matrix(j, t) or _matrix_base(t) == j
               or _matrix_base(j) == t for j in jobs for t in targets):
            out.append(f)
    return out


def _opt79_pole_covers(findings: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """The OPT79 pole-cache findings that count as catalog COVER for their pole -
    the ones whose credited saving clears the same magnitude rule every other
    non-log join uses (`_saves_wall_clock`, i.e. `_WALL_CLOCK_LONG_POLE_FLOOR_S`).
    Only those suppress the gap-fill / gap capture and replace the "no catalog
    pattern matched" / coverage-gap wording. A smaller one (e.g. 8s on a 255s
    pole) still renders its block at the pole, but it does not explain the pole,
    so the pole is still treated as a coverage gap."""
    return [f for f in (findings or []) if _saves_wall_clock(f)]


def _opt82_lint_is_dominant(pole: dict[str, Any], f: dict[str, Any]) -> bool:
    """True when the OPT82 finding's lint step is the pole's dominant step (names
    compared stripped and case-folded). A missing name on either side is False:
    unproven cover keeps the pole's gap analysis rather than hiding it."""
    lint = str((f.get("type_aware_lint") or {}).get("lint_step") or "").strip().casefold()
    dom = str(pole.get("dominant_step") or "").strip().casefold()
    return bool(lint) and lint == dom


def _opt82_pole_for(pole: dict[str, Any],
                    findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """OPT82 (lint builds the whole type graph) finding(s) on THIS drilled pole's
    job whose lint step IS the pole's dominant step. Each one is catalog COVER
    for the pole: it names the cause of the step the pole's time goes to, so
    the pole must not read as a coverage gap or feed the gap loop.
    The dominant-step gate is load-bearing: OPT82 fires on a lint job at 60s or
    more, or on a workflow's slowest job, whatever share of the job lint takes,
    so a slow test job with a 5s lint step carries it too. There it names
    nothing about the slow step, and treating it as cover would hide a real
    gap behind a lint card (`_opt82_lint_is_dominant`).
    Unlike OPT79 (`_opt79_pole_covers`) no magnitude gates the cover: OPT82 is
    uncredited BY DESIGN (it carries no saving to clear a floor with), and its
    claim is the named cause, not a number. Its card stays in Also noticed
    (`_also_noticed_block` keeps it on a pole job), so the pole only points
    there. Same join as `_opt79_pole_for`: the job against the pole's
    check/job, never across workflows."""
    targets = [t for t in (str(pole.get("check", "")), str(pole.get("job", ""))) if t]
    if not targets:
        return []
    pole_wf = str(pole.get("workflow_file") or "")
    out: list[dict[str, Any]] = []
    for f in findings:
        if f.get("advisory") or str(f.get("pattern") or "") != "OPT82":
            continue
        if not _opt82_lint_is_dominant(pole, f):
            continue
        if _wf_conflict(pole_wf, str(f.get("workflow_file") or "")):
            continue
        jobs = [str(j) for j in (f.get("affected_jobs") or []) if str(j)]
        if any(j == t or _same_matrix(j, t) or _matrix_base(t) == j
               or _matrix_base(j) == t for j in jobs for t in targets):
            out.append(f)
    return out


def _opt79_hit_share_text(cn: Any) -> str:
    """The merge-wait figure is the time PER CACHE HIT, so it is stated beside
    the measured hit rate: "on the 50% of sampled runs where the cache hit (4 of
    8 runs read)". Built from the stamped `hit_share`, `hits`, `misses` and
    `ambiguous_runs`; empty when any is missing (the verifier then fails the
    block for not stating it)."""
    cn = cn if isinstance(cn, dict) else {}
    share = _num(cn.get("hit_share"))
    counts = [cn.get(k) for k in ("hits", "misses", "ambiguous_runs")]
    if share is None or not all(isinstance(c, int) and not isinstance(c, bool)
                                for c in counts):
        return ""
    hits, misses, amb = counts
    return (f"on the {share * 100:.0f}% of sampled runs where the cache hit "
            f"({hits} of {hits + misses + amb} runs read)")


def _opt79_pole_block(findings: list[dict[str, Any]], catalog_url: str) -> list[str]:
    """Render OPT79's pole-cache finding(s) inside the pole drill. One block per
    finding, opened by a `<!-- opt79-pole:<id> -->` marker `verify_report` pairs
    with the finding: the title, the id and the credited merge-wait seconds must
    appear in the block that follows it. Runner-minutes are deliberately absent.
    The block text is shared with `_opt79_off_pole_block`."""
    out: list[str] = []
    for f in findings:
        fid = str(f.get("id") or "")
        title = _flatten_cell(f.get("title") or "OPT79")
        wc = _num(f.get("wall_clock_p50_s")) or 0.0
        risk = str(f.get("risk", "")).strip().upper()
        risk_s = f" - risk **{risk}**" if risk else ""
        gain = f"up to **{wc:.0f}s** off the merge wait"
        share = _opt79_hit_share_text(f.get("cache_net_negative"))
        if share:
            gain += f" {share}"
        out += [f"<!-- opt79-pole:{fid} -->",
                f"**💾 Measured cache cost - OPT79 · {title}** (`{fid}`) - {gain}"
                f"{risk_s}", "",
                "A cache on this job measured slower on the runs where it HIT than "
                "on the runs where it MISSED. The saving is wall-clock on this pole, "
                "capped at the headroom to the next-tallest job; no runner-minutes "
                "are stated for it.", ""]
        ev = str(f.get("evidence") or "").strip()
        if ev:
            out.append(f"- **What ci-speedup measured:** {_flatten_cell(ev)}")
        steps = [d for d in (f.get("wall_clock_derivation") or [])
                 if isinstance(d, dict) and str(d.get("reason") or "").strip()]
        if steps:
            why = "; ".join(
                f"{_num(d.get('from_s')) or 0:.0f}s to {_num(d.get('to_s')) or 0:.0f}s: "
                f"{_flatten_cell(str(d.get('reason')))}" for d in steps)
            out.append(f"- **Why the figure is lower than the evidence's:** {why}")
        for label, key in (("Guardrail", "guardrail"), ("Rollout", "rollout")):
            val = str(f.get(key) or "").strip()
            if val:
                out.append(f"- **{label}:** {_flatten_cell(val)}")
        anchor = f.get("fix_recipe_anchor")
        url = f"{catalog_url}#{anchor}" if anchor else catalog_url
        out += [f"- **Catalog (background + fix recipe):** {url}", ""]
    return out


def _opt79_off_pole_block(findings: list[dict[str, Any]], catalog_url: str,
                          rendered: set[str] | None = None,
                          drilled: bool = True) -> list[str]:
    """OPT79 pole-cache findings whose job is NOT a drilled pole (e.g. the slowest
    job of a second pull-request workflow, or any in a static-only report). They
    render the same marked block as at a pole, never as an appendix row: the
    appendix's bill-saving summary would read "no bill saving" for a figure that
    is merge-wait seconds, and `verify_report` requires one marked block per
    pole-cache finding. `rendered` holds the ids already rendered at a pole."""
    done = rendered or set()
    rest = [f for f in findings
            if not f.get("advisory") and _is_opt79_pole_finding(f)
            and str(f.get("id") or "") not in done]
    if not rest:
        return []
    return [f'<a id="{_OPT79_OFF_POLE_ANCHOR}"></a>', "",
            "## 💾 Measured cache cost on a workflow's slowest job", "",
            "Each job below is the slowest job of a workflow that runs on pull "
            "requests; "
            + ("its cache cost is not shown at a long pole above." if drilled else
               "this report drilled no long pole, so its cache cost is stated here."),
            "",
            *_opt79_pole_block(rest, catalog_url)]


_OPT79_OFF_POLE_ANCHOR = "cache-cost-off-poles"


def _opt79_off_pole_toc_entry(count: int) -> list[str]:
    """The Contents pointer to the off-pole cache section ([] for none)."""
    if count <= 0:
        return []
    plural = "s" if count != 1 else ""
    return [f"**💾 Measured cache cost** - {count} job{plural} whose cache measured "
            "slower on the runs where it hit than on the runs where it missed: "
            f"[see below](#{_OPT79_OFF_POLE_ANCHOR}).", ""]


def _opt79_uncredited_row_is_renderable(r: Any) -> bool:
    """A row the uncredited block can state: a job name, a numeric excess and
    integer hit/miss populations. Anything else would render as "by ?s" or
    "None hit" — a measurement line with no measurement in it — so it is not
    rendered, and `verify_report` fails on the count it no longer matches."""
    if not isinstance(r, dict) or not str(r.get("job") or "").strip():
        return False
    waste = r.get("waste_s")
    if isinstance(waste, bool) or not isinstance(waste, (int, float)):
        return False
    return all(isinstance(r.get(k), int) and not isinstance(r.get(k), bool)
               for k in ("hits", "misses"))


_OPT79_HELD_BACK_REASONS: dict[str, str] = {
    "job_has_an_unreadable_parallel_group":
        "some of the job's steps sit in a parallel step group that could not be "
        "read, so whether a cache feeds an install could not be told",
    "cache_is_saved_by_a_separate_step":
        "the cache is saved by its own separate step, so one restore-and-save "
        "measurement can't cover it",
    "setup_cache_input_is_an_unevaluated_expression":
        "whether a setup step turns its cache on depends on a value that is "
        "only known while the job runs",
    "job_declares_more_than_one_cache_restore_step":
        "the job restores more than one cache, so one hit/miss verdict can't "
        "price it",
    "setup_action_cache_default_depends_on_repository_files":
        "whether a setup step's built-in cache is on depends on package.json, "
        "which could not be read reliably",
    "cache_action_is_not_one_this_pattern_measures":
        "the job's only cache belongs to a tool that manages its own cache, "
        "which this check does not measure",
    "cache_step_has_no_renderable_name":
        "the cache step has no name to look its time up by",
    "install_step_also_runs_non_install_commands":
        "the install step also runs other commands, so its time is not just "
        "the install",
    "cache_and_install_run_in_the_same_parallel_group":
        "the cache and the install run side by side in one parallel step "
        "group, so the restore does not happen before the install",
    "cache_restore_runs_in_a_parallel_group_or_background":
        "the cache restore runs side by side with other steps (in a parallel "
        "step group or in the background), so restore-then-install is not one "
        "sequential block and its saving could not be priced",
    "install_runs_in_a_parallel_group_or_background":
        "the install runs side by side with other steps (in a parallel step "
        "group or in the background), so its time does not simply follow the "
        "cache restore and could not be priced",
    "no_install_step_after_the_cache_step":
        "no dependency install follows the cache, so the cache is not shown to "
        "speed anything up",
    "first_step_after_cache_is_not_a_recognised_install":
        "the first step after the cache is not a recognised dependency install, "
        "so the cache may be feeding a different step",
    "cache_path_names_no_known_package_store":
        "the cache does not clearly hold a package manager's downloads, so it "
        "is not shown to serve the install",
    "install_package_manager_does_not_match_cache":
        "the install uses a different package manager than the one the cache "
        "holds, so the cache does not serve it",
    "step_display_name_is_ambiguous_within_the_job":
        "two steps in the job share the cache or install step's name, so their "
        "times can't be told apart",
    "runner_label_not_one_known_billed_label":
        "the job's machine type is not one this report can price",
    "beyond_the_per_workflow_candidate_log_budget":
        "the workflow has more candidate caches than the per-workflow log "
        "budget covers, and this one was not reached",
    "restore_step_never_measured_in_any_occurrence":
        "the cache's restore step never showed a time in any sampled run, so "
        "its cost could not be measured",
    "post_step_never_measured_in_any_occurrence":
        "the cache's save step never showed a time in any sampled run, so the "
        "cost of saving could not be measured",
    "population_truncated_by_unread_logs":
        "too many of the sampled runs' logs could not be read to tell how often "
        "the cache hits",
    "population_truncated_by_excluded_runs":
        "too many sampled runs had to be set aside (unreadable cache line, "
        "another runner, or step times that did not measure) to compare a hit "
        "against a miss",
    "population_truncated_by_unmeasurable_step_times":
        "too many sampled runs had a cache, install or save step whose time did "
        "not measure (a placeholder start, a start outside its job, timestamps "
        "that did not parse, a step that never completed, or an install that "
        "measured 0 s) to compare a hit against a miss",
    "fewer_than_min_hit_runs_classified":
        "too few sampled runs hit the cache to compare a hit against a miss",
    "fewer_than_min_miss_runs_classified":
        "too few sampled runs missed the cache to compare a miss against a hit",
    "no_monthly_volume":
        "the job's monthly run count was unknown, so its saving could not be "
        "sized",
    "credited_runner_minutes_round_to_zero":
        "the measured saving rounds down to zero runner-minutes a month",
    "neutrality_margin_not_positive":
        "the job is about as slow as its workflow's slowest jobs, so removing "
        "the cache could not be shown to leave the pull-request wait unchanged",
    "needs_chain_with_the_long_pole_unresolved":
        "the workflow file could not show whether this job waits on, or is "
        "waited on by, its slowest job, so removing the cache could not be "
        "shown to leave the pull-request wait unchanged",
}
_WITHHELD_PHRASES_BY_KEY[_OPT79_WITHHELD_DOC_KEY] = _OPT79_HELD_BACK_REASONS


_OPT79_UNCREDITED_REASON_PHRASES: dict[str, str] = {
    "pole_tied_with_next_job":
        "it is tied with the next-tallest job{floor}, so shrinking it moves no "
        "merge wait",
    "pole_merge_wait_zeroed_by_cross_check":
        "the cross-checks found no merge wait it can shorten: {detail}",
    "pole_workflow_off_merge_gating_spine":
        "the pull request can merge without waiting for this job, so its excess "
        "is not part of the merge wait",
    "job_in_a_needs_chain_with_the_long_pole":
        "it runs in a `needs:` chain with the slowest job, so shrinking it "
        "may shorten the merge wait, which this version does not size",
}


def _opt79_uncredited_block(doc: dict[str, Any] | None) -> list[str]:
    """Caches MEASURED to cost more than they save that the audit declined to
    size (five cases, listed below) — stated, with no number attached.

    These are not findings and never enter a total: no runner-minutes, no
    wall-clock claim, no neutrality certificate, no Tier-2 row. The measurement
    is as real as a credited one; what is missing is the sizing.

    Five ways in (`uncredited_reason` names all but the first). Every other
    job strictly shorter than its workflow's long pole is credited
    runner-minutes (below the cluster floor, or at/above it and below the long
    pole), on any workflow; the untied, un-zeroed, on-spine long pole of a
    pull-request workflow is a credited wall-clock finding rendered at its pole
    (`_opt79_pole_block`) or in the off-pole block (`_opt79_off_pole_block`).
    What is left:

      1. the long pole (or a job tied with it) of a workflow no pull request
         runs (`workflow_gates_pull_requests` false): no merge gate at all, the
         saving is pure runner-minutes. When the YAML declares a pull_request
         trigger (`declares_pull_request` true) the line says "none of its N
         sampled runs was a pull request", never that the workflow does not run
         on pull requests;
      2. the PR long pole TIED with the next-tallest job (headroom under 1.0s,
         `_OPT79_POLE_MIN_HEADROOM_S`; a job tied with the long pole is a
         co-pole, stamped the same way and named beside the job it ties): no
         merge wait moves;
      3. the pole zeroed by the cross-checks to a figure that rounds to 0s
         (`pole_merge_wait_zeroed_by_cross_check`, with
         `uncredited_reason_detail` and `uncredited_derivation`): `collect()`
         demotes it via `_opt79_demote_uncredited_poles`;
      4. the pole off the merge-gating spine
         (`pole_workflow_off_merge_gating_spine`), demoted the same way;
      5. a job shorter than the long pole of a pull-request workflow but in a
         `needs:` chain with it (`job_in_a_needs_chain_with_the_long_pole`):
         the chain's sum is the merge wait, so shrinking it may shorten that
         wait, which this version does not size.

    The renderer words cases 2-4 as "`X` is this workflow's slowest job, but
    ..." (a co-pole reads "`X` is tied with `Y`, this workflow's slowest job"),
    case 1 by its two no-PR wordings, and case 5 as "`X` is not this
    workflow's slowest job". `verify_report` fails a row that claims the merge
    wait, and a row with no reason that should have been credited. The block
    says only what the stamps support: never a merge wait or a merge gate on a
    workflow that has none.

    Rendered beside `_dropped_unprovable_banner`, its nearest precedent: a
    measured fact deliberately kept out of the numbers and shown anyway. [] when
    there is nothing to say."""
    rows = [r for r in ((doc or {}).get(_OPT79_UNCREDITED_DOC_KEY) or [])
            if _opt79_uncredited_row_is_renderable(r)]
    if not rows:
        return []
    _zeroed = "pole_merge_wait_zeroed_by_cross_check"
    n_zeroed = sum(1 for r in rows if r.get("uncredited_reason") == _zeroed)
    if n_zeroed == len(rows):
        lead = ("listed with no number because the cross-checks left no merge "
                "wait for shrinking them to shorten:")
        tail = ("only the cross-checks, not the measurement, keep the win off "
                "the merge wait here.")
    elif n_zeroed:
        lead = ("listed with no number - each line says why (this version "
                "cannot size some; the cross-checks sized others at no merge "
                "wait):")
        tail = "no size of the win is credited here."
    else:
        lead = ("listed with no number because this version cannot size what "
                "shrinking them is worth:")
        tail = "only the size of the win is unstated here."
    lines = ["> [!NOTE]",
             f"> **{len(rows)} cache(s) measured net-negative on a job this audit "
             f"cannot price.** Measured the same way as the credited ones, and {lead}",
             ">"]
    for r in rows:
        job = str(r.get("job") or "")
        wf = str(r.get("workflow_file") or "")
        waste = r.get("waste_s")
        hits, misses = r.get("hits"), r.get("misses")
        waste_txt = f"{float(waste):.0f}s"
        where = f" in `{wf}`" if wf else ""
        reason = _OPT79_UNCREDITED_REASON_PHRASES.get(
            str(r.get("uncredited_reason") or ""))
        if reason is not None:
            floor = r.get("floor_p50_s")
            detail = str(r.get("uncredited_reason_detail") or "").strip().rstrip(".;")
            clause = reason.format(
                floor=(f" ({float(floor):.0f}s)"
                       if isinstance(floor, (int, float)) else ""),
                detail=detail or "no reason was recorded")
            lp_job = str(r.get("long_pole_job") or "")
            lp_p50 = r.get("long_pole_p50_s")
            credit = ("**not credited**." if r.get("uncredited_reason") == _zeroed
                      else "**not credited** in this version.")
            if (lp_job not in ("", job)
                    and r.get("uncredited_reason") == "pole_tied_with_next_job"):
                lp_txt = (f" ({float(lp_p50):.0f}s)"
                          if isinstance(lp_p50, (int, float)) else "")
                why = (f"`{job}` is tied with `{lp_job}`, this workflow's slowest "
                       f"job{lp_txt}, so neither job alone sets the merge wait; "
                       f"{credit}")
            else:
                why = f"`{job}` is this workflow's slowest job, but {clause}; {credit}"
        elif (r.get("workflow_gates_pull_requests") is False
              and r.get("declares_pull_request") is True):
            n = r.get("sampled_successful_run_count")
            n_txt = f"{n} " if isinstance(n, int) and not isinstance(n, bool) else ""
            why = (f"`{job}` runs in a workflow that declares pull requests, but "
                   f"none of its {n_txt}sampled runs was a pull request, so no "
                   "measured pull request waits on it; the saving is "
                   "runner-minutes only and is **not credited** in this version.")
        elif r.get("workflow_gates_pull_requests") is False:
            why = (f"`{job}` runs in a workflow that does not run on pull "
                   "requests, so no pull request waits on it; the saving is "
                   "runner-minutes only and is **not credited** in this version.")
        else:
            why = (f"`{job}` carries no recorded reason it could not be "
                   "priced; **not credited** in this version.")
        if str(r.get("uncredited_reason") or "") == "job_in_a_needs_chain_with_the_long_pole":
            lp_job = str(r.get("long_pole_job") or "")
            pole = f" (`{lp_job}` is)" if lp_job else ""
            why = (f"`{job}` is not this workflow's slowest job{pole}, but "
                   f"{reason}; **not credited** in this version.")
        lines.append(
            f"> - a cache on `{job}`{where} measured net-negative by {waste_txt} "
            f"per cache hit ({hits} hit / {misses} miss run(s) sampled); {why}")
    lines += [">", "> Re-keying or narrowing such a cache is the same fix as the "
              f"credited ones; {tail}", ""]
    return lines


def _dropped_unprovable_banner(dropped: list[dict[str, Any]] | None) -> list[str]:
    """A note naming cache findings the `--with-logs` admission gate removed (the
    logs couldn't prove the cacheable work runs). Kept VISIBLE so the drop is
    re-checkable, never silent. [] when none. Ported from report.py."""
    dropped = dropped or []
    if not dropped:
        return []
    lines = ["> [!NOTE]",
             f"> **{len(dropped)} cache finding(s) were dropped after log review.** The "
             "static scan flagged these, but `--with-logs` could not prove the cacheable "
             "work actually runs (no cache line and no install/build activity in the "
             "sampled job logs), so they are **not** counted below - listed here so the "
             "drop is visible and re-checkable, not silent:", ">"]
    for d in dropped:
        jobs = d.get("affected_jobs") or []
        job_str = f" [{', '.join(str(j) for j in jobs)}]" if jobs else ""
        lines.append(f"> - `{d.get('id', '?')}` ({d.get('pattern', '?')}){job_str}: "
                     f"{d.get('reason', 'unprovable from logs')}")
    lines.append("")
    return lines


def _fmt_runner_min(value: float | None) -> str:
    if value is None or value == 0:
        return "—"
    return _fmt_tier2_saved_min(value)


def _fmt_tier2_saved_min(value: float | None) -> str:
    if value is None or value == 0:
        return "—"
    v = abs(value)
    if v < 0.95:
        return f"{v:.1f} min/mo"
    return f"{v:,.0f} min/mo"


def _rmin_of(ms: list[dict[str, Any]]) -> float:
    return sum(_num(m.get("runner_min_saving")) or 0.0 for m in ms)


def _sev_of(ms: list[dict[str, Any]]) -> str:
    return min((m.get("severity", "MANUAL") for m in ms),
               key=lambda s: _SEVERITY_ORDER.get(s, 99), default="MANUAL")


def _group_by_pattern_ranked(
        findings: list[dict[str, Any]]) -> list[tuple[str, list[dict[str, Any]]]]:
    """Collapse findings into (pattern, members) pairs. A group carrying a CREDITED
    wall-clock saving (OPT24 sharding the long pole) sorts FIRST — it is a critical-path
    speed lever, not bill-only hygiene, and such a group has `rm=0`, which would otherwise
    sink it to the bottom of the bill ranking and (on a repo with many hygiene patterns)
    past `_ALSO_NOTICED_CAP` into the hidden "+N more" tail. Sorting it first means it leads
    the section and — as long as wall-clock levers stay far fewer than `_ALSO_NOTICED_CAP`
    (12), which holds today — is never the row suppressed by the cap. The rest are ranked by
    cloud-bill saving desc (then severity, then pattern id). Used by the off-path appendix.

    Grouping is by pattern id EXCEPT for OPT73, OPT77, OPT79 and OPT82, each of which is
    keyed by its own identity (pattern + workflow + jobs).

    OPT73 (the cross-cluster shared-substep floor lever): each finding is a DISTINCT
    lever — its own shared step, its own cluster of jobs in its own workflow, its own
    evidence and magnitude — not a fungible occurrence of one fix recipe applied at N
    spots. Folding them by pattern would render one row whose evidence is only the first
    leg's and whose size is the MAX leg's wall-clock, hiding the smaller legs' evidence
    and over-sizing them.

    OPT77 (repeated fixed setup) is the same shape for the same reason: the detector
    groups by runner label AND setup prefix, so ONE workflow can carry two
    consolidations — a row of Node checks and a row of Python checks are two separate
    edits. Folded by pattern they rendered one row whose runner-minutes SUM both groups
    while the embedded copy-paste agent prompt names only the first group's jobs: the
    combined saving advertised beside a partial job list, which is exactly the failure
    the OPT73 case was added for.

    OPT79 (a cache that costs more than it saves) is per JOB: one workflow can carry two
    net-negative caches, each with its own measured hit/miss comparison, its own runner
    class and its own re-key-or-remove edit. Folded by pattern, one job's evidence would
    be advertised beside both jobs' minutes.

    OPT82 (lint builds the whole type graph) is per lint JOB: each carries its own
    configs, its own named type-aware rules, its own ceiling and its own benchmark
    command (run from its own working directory). Its prompt is built from ONE
    finding's evidence block, so folded by pattern a second lint job's rules, config
    and benchmark never reached the reader.

    Distinct levers therefore render as their own rows; identical ones (same workflow +
    same jobs) still fold. The displayed `pat` stays the bare pattern id."""
    groups: dict[Any, list[dict[str, Any]]] = {}
    display: dict[Any, str] = {}
    order: list[Any] = []
    for f in findings:
        pat = str(f.get("pattern", "") or "?")
        key: Any = pat
        if f.get("artifact_download_tail") or f.get("artifact_duplicate_content"):
            key = (pat, str(f.get("fix_strategy") or ""))
        elif pat in ("OPT73", "OPT77", "OPT79", "OPT82"):
            key = (pat, str(f.get("workflow_file", "")),
                   tuple(f.get("affected_jobs") or ()))
        if key not in groups:
            groups[key] = []
            display[key] = pat
            order.append(key)
        groups[key].append(f)
    return sorted(((display[k], groups[k]) for k in order),
                  key=lambda kv: (0 if _group_saves_wall_clock(kv[1]) else 1,
                                  -_rmin_of(kv[1]),
                                  _SEVERITY_ORDER.get(_sev_of(kv[1]), 99), kv[0]))


def _catalog_anchor(catalog_url: str, members: list[dict[str, Any]]) -> str:
    """Deep link into the catalog at the pattern's exact section. `fix_recipe_anchor`
    (e.g. `opt33--no-draft-pr-gating-on-expensive-jobs`) IS the GitHub heading anchor,
    so this lands on the background + fix recipe, not the 1,400-line file's top."""
    anchor = next((m.get("fix_recipe_anchor") for m in members
                   if m.get("fix_recipe_anchor")), "")
    return f"{catalog_url}#{anchor}" if anchor else catalog_url


def _occ_loc(m: dict[str, Any], *, code: bool = True, lead_job: str | None = None) -> str:
    """One occurrence's location: `workflow.yml:line (job)`. `code=False` for inside
    a code fence (the agent prompt), where backticks would render literally.

    `lead_job` overrides the displayed job (default `affected_jobs[0]`). The appendix passes
    the ON-PATH (non-spine-rare) leg for a finding it frames "sits ON the critical path", so a
    multi-leg cluster finding never LEADS its `**Where:**` with a spine-rare-demoted sibling leg
    that the footnote calls opt-in — which the reader would read as that leg being on-path (the
    tauri `test (macos-latest)` double-framing). It must be one of the finding's own jobs."""
    wf = _wf_base(m.get("workflow_file", ""))
    line = m.get("line")
    jobs = m.get("affected_jobs") or []
    lead = lead_job if lead_job else (jobs[0] if jobs else None)
    job = f" ({lead})" if lead else ""
    loc = f"{wf}:{line}" if line else wf
    return f"`{loc}`{job}" if code else f"{loc}{job}"


def _wall_clock_driver(members: list[dict[str, Any]]) -> dict[str, Any]:
    """The member whose `wall_clock_p50_s` IS the group's displayed `~max wall-clock`
    magnitude (argmax). The displayed magnitude and the evidence quoted beside it MUST be
    sourced from this same member — otherwise a group's headline (one on-path job's
    ~3m09s) and its evidence (a different, possibly 0s, off-path job that merely happened
    to be listed first) describe two jobs that don't reconcile, and the row reads as
    self-contradictory. `members` is non-empty at every call site."""
    return max(members, key=lambda m: _num(m.get("wall_clock_p50_s")) or 0.0)


def _group_evidence(members: list[dict[str, Any]], *,
                    prefer: dict[str, Any] | None = None,
                    compose: bool = False) -> str:
    """The evidence string to display for a pattern group. When `prefer` is given (the
    member that drives the displayed magnitude — e.g. the max-wall-clock job for a
    wall-clock lever), quote ITS evidence so the headline magnitude and the evidence
    describe the SAME job. Fall back to the first member carrying an evidence string only
    when the driver itself has none (so a driver without evidence still shows the group's
    available evidence rather than nothing).

    With `compose=True` (and no usable `prefer`), COMPOSE the evidence from the DISTINCT
    per-member evidence of the members shown in "Where" (the first 8, matching the render
    cap), joined in display order. This is for BILL-ONLY groups, whose displayed magnitude
    is an aggregate over ALL members and whose "Where" lists EVERY member's job: the old
    single-member 'first with evidence' fallback named only the FIRST member's jobs, so a
    multi-member bill-only group left the other members' jobs in "Where" unexplained AND
    dropped their evidence (e.g. an OPT12 row aggregating two distinct preamble clusters
    showed only the first cluster's). Composing keeps evidence and the listed locations in
    agreement — the bill-only analogue of the `prefer` guard for wall-clock levers.

    With neither `prefer` nor `compose`, this is the historical 'first member with
    evidence' behaviour (a single-member or fully-fungible group where any member's
    evidence is representative)."""
    if prefer is not None:
        pe = str(prefer.get("evidence") or "").strip()
        if pe:
            return _fence_safe(pe)
    if compose:
        seen: set[str] = set()
        parts: list[str] = []
        for m in members[:8]:  # mirror the 8-member "Where" cap so evidence ⇔ locations
            e = str(m.get("evidence") or "").strip()
            if e and e not in seen:
                seen.add(e)
                parts.append(e)
        return _fence_safe("; ".join(parts))
    return _fence_safe(
        next((str(m.get("evidence")).strip() for m in members if m.get("evidence")), ""))


def _tier2_ranked(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted((f for f in findings if _is_tier2_finding(f)),
                  key=lambda f: (-(_num(f.get("runner_min_saving")) or 0.0),
                                 str(f.get("pattern", "")),
                                 str(f.get("id", ""))))


def _tier2_id(f: dict[str, Any], fallback: int) -> str:
    raw = str(f.get("id") or f"{f.get('pattern', 'tier2')}-{fallback}")
    return re.sub(r"[^A-Za-z0-9_.:-]+", "_", raw)


_TIER2_SHORT_TITLE_MAX = 44


def _tier2_short_title(f: dict[str, Any]) -> str:
    """Compact per-row label for the glanceable Contents rows (OD12-rev1): the
    catalog title minus its trailing parenthetical qualifier, capped at a word
    boundary. Display-only - the FULL catalog title still renders on the row's
    'Runner capacity' body line, and nothing re-derives from this label."""
    t = _flatten_cell(str(f.get("title") or f.get("pattern") or ""))
    t = re.sub(r"\s*\([^()]*\)\s*$", "", t).strip() or t
    if len(t) <= _TIER2_SHORT_TITLE_MAX:
        return t
    cut = t[:_TIER2_SHORT_TITLE_MAX].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return (cut or t[:_TIER2_SHORT_TITLE_MAX]) + "…"


def _tier2_cert_summary(f: dict[str, Any]) -> str:
    cert = f.get("tier2_neutrality") if isinstance(f.get("tier2_neutrality"), dict) else {}
    proof = str(cert.get("proof") or "unknown")
    ref = str(cert.get("ref") or "").strip()
    margin = _num(cert.get("margin_s"))
    if proof == "below_cluster_floor" and margin is not None:
        msg = f"`below_cluster_floor` with {_clock(margin)} margin"
    elif proof == "below_long_pole" and margin is not None:
        msg = (f"`below_long_pole` with {_clock(margin)} margin - shorter than "
               "the workflow's slowest job, so shrinking it cannot make the "
               "workflow take longer")
    elif proof == "post_completion_waste":
        msg = "`post_completion_waste` - compute burned after the run signal is already decided"
    elif proof == "checkout_tail_excess" and margin is not None:
        msg = (f"`checkout_tail_excess` - {_clock(margin)} of stalled-fetch tail "
               "removed from the average run; no job runtime on the merge gate "
               "changes and no check is renamed")
    elif proof == "non_pr_event":
        events = f.get("tier2_run_subset_events")
        ev = ", ".join(str(e) for e in events) if isinstance(events, list) else "non-PR"
        msg = f"`non_pr_event` - `{ev}` runs do not gate a PR merge"
    else:
        msg = f"`{proof}`"
    if ref:
        msg += f" ({_flatten_cell(ref)})"
    return msg



def _opt80_tail_axis_of(f: dict[str, Any]) -> dict[str, Any] | None:
    cs = f.get("checkout_stall")
    if str(f.get("pattern") or "") != "OPT80" or not isinstance(cs, dict):
        return None
    axis = cs.get("tail_axis")
    return axis if isinstance(axis, dict) else None


def _opt80_tail_for(pole: dict[str, Any],
                    findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """OPT80 findings carrying a tail axis on THIS drilled pole, never across
    workflows. OPT80's affected job is ONE exact runtime name, so the join is
    exact, the same way the verifier makes it: on the pole's stamped `job`,
    else on its check whole or with ONLY the workflow-name prefix (the first
    ` / ` segment) stripped. A sibling matrix leg (`test (1)` vs `test (2)`) or
    a sibling compound name is a different job."""
    job = str(pole.get("job") or "")
    if job:
        targets = {job}
    else:
        check = str(pole.get("check") or "")
        targets = {check} if check else set()
        if " / " in check:
            targets.add(check.split(" / ", 1)[1])
    if not targets:
        return []
    pole_wf = str(pole.get("workflow_file") or "")
    out: list[dict[str, Any]] = []
    for f in findings:
        if f.get("advisory") or _opt80_tail_axis_of(f) is None:
            continue
        if _wf_conflict(pole_wf, str(f.get("workflow_file") or "")):
            continue
        jobs = {str(j) for j in (f.get("affected_jobs") or []) if str(j)}
        if jobs & targets:
            out.append(f)
    return out


def _cache_sizing_guard_block(doc: dict[str, Any] | None) -> list[str]:
    """Show cache opportunities whose budget, lifetime or transfer math was checked."""
    rows = []
    for finding in ((doc or {}).get("findings") or []):
        guard = finding.get("cache_sizing_guard") if isinstance(finding, dict) else None
        if not isinstance(guard, dict):
            continue
        checks = guard.get("checks") if isinstance(guard.get("checks"), dict) else {}
        details = [str(v.get("detail")) for v in checks.values()
                   if isinstance(v, dict) and v.get("status") != "passed" and v.get("detail")]
        if guard.get("status") == "passed":
            details = ["all three cache sizing checks passed"]
        credited = ((isinstance(finding.get("wall_clock_p50_s"), (int, float))
                     and finding.get("wall_clock_p50_s") > 0)
                    or (isinstance(finding.get("runner_min_saving"), (int, float))
                        and finding.get("runner_min_saving") > 0))
        rows.append((str(finding.get("title") or finding.get("pattern") or "Cache opportunity"),
                     str(guard.get("status") or "not_measured"), details, credited))
    if not rows:
        return []
    out = ["---", "", "## Cache sizing checks", ""]
    for title, status, details, credited in rows:
        label = "credited" if status == "passed" and credited else "check this - uncredited"
        out += [f"- **{_clean_label(title)}** - {label}: "
                + "; ".join(_clean_label(detail) for detail in details)]
    out.append("")
    return out


def _opt80_tail_count_sentence(axis: dict[str, Any]) -> str:
    """What "one run in N" stands on, from the stamped counts: m of n sampled
    runs were slow, L of their logs were read - k show the stall, u could not
    be read, d are clean. Only a clean log is left out of N; a slow run whose
    log was unreadable, or not read at all (the probe cap bounds cost, it is
    not a finding), is counted."""
    n = int(_num(axis.get("sampled_runs")) or 0)
    k = int(_num(axis.get("tail_runs")) or 0)
    m = int(_num(axis.get("slow_runs")) or k)
    read = int(_num(axis.get("logs_read")) or k)
    u = int(_num(axis.get("logs_unreadable")) or 0)
    d = int(_num(axis.get("logs_clean"))
            if _num(axis.get("logs_clean")) is not None else max(read - k - u, 0))
    out = (f"{m} of {n} sampled runs had a slow checkout; logs were read for "
           f"{read} of those: {k} show the fetch standing still, {u} unreadable, "
           f"{d} clean.")
    counted = [f"the {k} proven run{'' if k == 1 else 's'}"]
    if u:
        counted.append(f"the {u} slow run{'' if u == 1 else 's'} whose "
                       f"log{'' if u == 1 else 's'} could not be read")
    if m > read:
        r = m - read
        counted.append(f"the {r} slow run{'' if r == 1 else 's'} whose "
                       f"log{' was' if r == 1 else 's were'} not read")
    out += " N counts " + (counted[0] if len(counted) == 1 else
                           ", ".join(counted[:-1]) + " and " + counted[-1])
    if d:
        out += (f"; the {d} clean log{'' if d == 1 else 's'} "
                f"{'is' if d == 1 else 'are'} left out")
    return out + "."


def _opt80_tail_block(findings: list[dict[str, Any]], catalog_url: str) -> list[str]:
    """One marked tail line per finding. The sentence is a hand-copied f-string
    of the collector's `_opt80_tail_phrase` shape, rebuilt here from the stamped
    block; it is kept in sync by `verify_report.py`'s regex, not by sharing code."""
    out: list[str] = []
    for f in findings:
        axis = _opt80_tail_axis_of(f) or {}
        fid = str(f.get("id") or "")
        n = int(_num(axis.get("one_in_n")) or 0)
        loss = _num(axis.get("tail_loss_s")) or 0.0
        k = int(_num(axis.get("tail_runs")) or 0)
        sampled = int(_num(axis.get("sampled_runs")) or 0)
        tail_p50 = _num(axis.get("tail_checkout_p50_s")) or 0.0
        typ = _num(axis.get("typical_checkout_p50_s")) or 0.0
        jobs = [str(j) for j in (f.get("affected_jobs") or []) if str(j)]
        job = _flatten_cell(jobs[0]) if jobs else "this job"
        wf = _wf_base(str(f.get("workflow_file") or ""))
        anchor = f.get("fix_recipe_anchor")
        url = f"{catalog_url}#{anchor}" if anchor else catalog_url
        out += [f"<!-- opt80-tail:{fid} -->",
                f"> **⏱️ Checkout stall tail (OPT80, `{fid}`):** on `{job}` in "
                f"`{_flatten_cell(wf)}`, one run in {n} spends about {loss:.0f}s longer "
                f"on checkout, and that run's log shows the fetch stalling. "
                + _opt80_tail_count_sentence(axis)
                + f" The {k} proven runs' median "
                f"checkout is {tail_p50:.0f}s against a typical {typ:.0f}s. This is a "
                "separate tail figure: the typical run never stalls, so it is not part "
                "of the typical merge wait and is never added to any total. Fix "
                f"recipe: {url}", ""]
    return out


def _opt80_off_pole_tail_block(findings: list[dict[str, Any]], catalog_url: str,
                               rendered: set[str] | None = None,
                               drilled: bool = True) -> list[str]:
    """Tail lines whose job is NOT a drilled pole (the slowest job of another
    pull-request workflow, or any in a static-only report). `rendered` holds the
    ids already shown at a pole; each finding's line renders exactly once.
    `drilled` is False on the static-only render, which drills no pole, so the
    heading must not point at "the long poles drilled above"."""
    done = rendered or set()
    rest = [f for f in findings
            if not f.get("advisory") and _opt80_tail_axis_of(f) is not None
            and str(f.get("id") or "") not in done]
    if not rest:
        return []
    where = ("but not one of the long poles drilled above." if drilled else
             "and this report drilled no long pole, so its tail is stated here.")
    return ["---", "", f'<a id="{_OPT80_TAILS_ANCHOR}"></a>', "",
            "## ⏱️ Checkout stall tails on a workflow's slowest job", "",
            "Each job below is the slowest job of a workflow that runs on pull "
            f"requests, {where}", "",
            *_opt80_tail_block(rest, catalog_url)]


_OPT80_TAILS_ANCHOR = "checkout-stall-tails"


def _opt80_tails_toc_entry(count: int) -> list[str]:
    """The Contents pointer to the off-pole tails section ([] for none)."""
    if count <= 0:
        return []
    plural = "s" if count != 1 else ""
    return [f"**⏱️ Checkout stall tails** - {count} job{plural} whose stalled runs "
            "take longer on checkout (a separate tail figure, never added to any "
            f"total): [see below](#{_OPT80_TAILS_ANCHOR}).", ""]


def _tier2_unpromoted_accounting(findings: list[dict[str, Any]],
                                 promoted: list[dict[str, Any]]) -> dict[str, int]:
    """Classify every positive-saving finding the lead's tail must account for.

    Replaces `_tier2_unpromoted_runner_min_count` (PR-P1, closes G1's labeling half).
    That counter called everything "unmeasured" — including OPT47, the demo repo's
    largest MEASURED lever — and counted measured+certified-but-source-unbacked
    findings (the OPT64 class) NOWHERE, because it excluded `_is_tier2_finding`
    candidates wholesale. The lead must account for 100% of positive-saving findings
    by basis and reason (the remediation plan's §5 exit criterion, item 1).

    Buckets, per eligible finding (not advisory / tier2-superseded / wait-pattern /
    per-pole structural annotation, positive `runner_min_saving`), minus the
    promoted set:
      no_source     — measured + certified, but no matching render-ready
                      `runner_minute_spine` rows (kept in the appendix by the
                      PR-34 source-backing gate; D3-rev1's accounting condition)
      cert_deferred — measured, but no neutrality certificate (OPT47 today)
      modeled       — heuristic-sized; never promotes (§5.2)
      structural    — OPT73, the ONE structural pattern that carries a credited
                      runner-minute saving (see `_is_pole_structural`); sized by
                      the shared-step methodology, not the Tier-2 stamp
      other         — anything unclassifiable. Rendered VISIBLY when nonzero, and
                      `verify_report` fails the artifact: an unaccountable finding
                      is the bug class this function exists to end, never a
                      silent drop."""
    promoted_ids = {id(f) for f in promoted}
    out = {"no_source": 0, "cert_deferred": 0, "modeled": 0, "structural": 0, "other": 0}
    for f in findings:
        if (f.get("advisory") or _is_tier2_superseded(f)
                or str(f.get("pattern", "")) in _WAIT_PATTERNS
                or str(f.get("pattern", "")) in _PER_POLE_STRUCTURAL_PATTERNS
                or (_num(f.get("runner_min_saving")) or 0.0) <= 0
                or id(f) in promoted_ids):
            continue
        basis = f.get("sizing_basis")
        if _is_tier2_finding(f):
            out["no_source"] += 1
        elif basis == "measured":
            out["cert_deferred"] += 1
        elif basis == "modeled":
            out["modeled"] += 1
        elif str(f.get("pattern", "")) == "OPT73":
            out["structural"] += 1
        else:
            out["other"] += 1
    return out


def _tier2_unpromoted_tail(acct: dict[str, int]) -> str:
    """The lead's rendered accounting tail; segments render only when nonzero."""
    measured = acct["no_source"] + acct["cert_deferred"]
    segs = []
    if measured:
        reasons = []
        if acct["no_source"]:
            reasons.append(f"{acct['no_source']} without source rows")
        if acct["cert_deferred"]:
            reasons.append(f"{acct['cert_deferred']} certificate-deferred")
        segs.append(f"{measured} measured item(s) ({', '.join(reasons)})")
    if acct["modeled"]:
        segs.append(f"{acct['modeled']} modeled item(s)")
    if acct["structural"]:
        segs.append(f"{acct['structural']} structural shared-step item(s)")
    if acct["other"]:
        segs.append(f"{acct['other']} other item(s)")
    if not segs:
        return ""
    return "; not promoted: " + " · ".join(segs) + "; see Also noticed"


def _renderable_runner_minute_spine(doc: dict[str, Any]) -> dict[str, Any] | None:
    spine = doc.get("runner_minute_spine")
    if not isinstance(spine, dict) or spine.get("render_ready") is not True:
        return None
    rows = spine.get("rows")
    totals = spine.get("totals")
    if not isinstance(rows, list) or not rows or not isinstance(totals, dict):
        return None
    return spine


def _runner_minute_spine_row_count(doc: dict[str, Any]) -> int:
    spine = _renderable_runner_minute_spine(doc)
    rows = spine.get("rows") if spine else None
    return len(rows) if isinstance(rows, list) else 0


def _spine_hidden_rows_line(hidden: int) -> str:
    """The table's hidden-row disclosure, shared by the table and the Contents line so
    the two always say the same thing."""
    return f"+{hidden} more runner-minute row{'' if hidden == 1 else 's'} hidden"


def _spine_count_phrase(row_count: int, noun: str) -> str:
    """`<shown><noun>`, plus the hidden-row disclosure when the table caps the rows.
    The Contents line counts what the table SHOWS (2026-11-03 dogfood: "a 13-row cost
    spine" over a 12-row table), and names the rest exactly as the table does."""
    shown = min(row_count, _RUNNER_MINUTE_SPINE_CAP)
    hidden = row_count - shown
    phrase = f"{shown}{noun}"
    return f"{phrase} ({_spine_hidden_rows_line(hidden)})" if hidden > 0 else phrase


_GITHUB_HOSTED_LABEL_RE = re.compile(
    r"^(?:ubuntu-(?:latest|slim|(?:18|20|22|24|26)\.04)(?:-arm)?|"
    r"windows-(?:latest|2019|2022|2025)(?:-vs2026)?|windows-11(?:-vs2026)?-arm|"
    r"macos-(?:latest|11|12|13|14|15|26)(?:-(?:intel|large|xlarge))?|xcode-27)$",
    re.IGNORECASE)


def _is_github_hosted_label(label: object) -> bool:
    """A spine row's runner label (the space-joined, sorted jobs-API `labels[]`) names a
    GitHub-hosted runner: every label is a GitHub image label and none is `self-hosted`."""
    toks = str(label or "").split()
    if not toks or any(t.lower() == "self-hosted" for t in toks):
        return False
    return all(_GITHUB_HOSTED_LABEL_RE.match(t) for t in toks)


def _spine_runner_host_split(spine: dict[str, Any]) -> tuple[float, float, float, list[str]]:
    """(GitHub-hosted, other, total) rounded-up min/mo and the other runner labels,
    from every source row (shown and hidden). Verify_report rebuilds the same split."""
    hosted = other = 0.0
    other_labels: set[str] = set()
    for row in spine.get("rows") or []:
        row = _as_dict(row)
        minutes = _num(row.get("billable_equiv_min_per_month")) or 0.0
        label = str(row.get("runner_label") or "").strip()
        if _is_github_hosted_label(label):
            hosted += minutes
        else:
            other += minutes
            other_labels.add(label or "unknown runner")
    total = _num(_as_dict(spine.get("totals")).get("billable_equiv_min_per_month"))
    return hosted, other, (hosted + other if total is None else total), sorted(other_labels)


def _spine_runner_host_note(spine: dict[str, Any]) -> str:
    """What the rounded-up column is, and how much of it ran on runners GitHub does not
    host (2026-11-03 dogfood: a "Billable" column counted `starsling-ubuntu-24.04`
    minutes GitHub never bills). Minutes only, no rates."""
    hosted, other, total, labels = _spine_runner_host_split(spine)
    shown = ", ".join(f"`{_spine_identity_cell(lb)}`" for lb in labels[:4])
    if len(labels) > 4:
        shown += f" +{len(labels) - 4} more"
    lead = ("Rounded-up min/mo rounds each job up to a whole minute, the way per-minute "
            "runner billing counts it. ")
    custom = (" A GitHub larger runner with a custom name is not recognised and "
              "counts here too.")
    not_billed = (" GitHub bills only the runners it hosts, so minutes on a self-hosted or "
                  "third-party runner are not on the GitHub bill.")
    if not labels:
        return lead + f"All {total:.3f} min/mo ran on GitHub-hosted runner labels."
    if not any(_is_github_hosted_label(_as_dict(r).get("runner_label"))
               for r in spine.get("rows") or []):
        return lead + (f"None of the {total:.3f} min/mo ran on GitHub-hosted runner labels "
                       f"({shown}).") + custom + not_billed
    return lead + (f"{hosted:.3f} of the {total:.3f} min/mo ran on GitHub-hosted runner labels "
                   f"and {other:.3f} on labels not recognised as GitHub-hosted ({shown}).") + custom + not_billed


def _spine_identity_cell(value: object) -> str:
    return str(value or "").replace("\r", " ").replace("\n", " ").replace("|", "\\|").strip()


def _spine_text_cell(value: object) -> str:
    return _flatten_cell(str(value or ""))


def _spine_num_cell(value: object) -> str:
    if isinstance(value, bool):
        return "-"
    val = _num(value)
    return "-" if val is None else f"{val:.3f}"


def _spine_share_cell(value: object) -> str:
    if isinstance(value, bool):
        return "-"
    val = _num(value)
    return "-" if val is None else f"{val * 100.0:.3f}%"


def _runner_minute_spine_sort_key(row: dict[str, Any]) -> tuple:
    row = _as_dict(row)
    billable = _num(row.get("billable_equiv_min_per_month")) or 0.0
    raw = _num(row.get("raw_compute_runner_min_per_month")) or 0.0
    identity = (
        str(row.get("workflow_file") or ""),
        str(row.get("job_name") or ""),
        str(row.get("runner_label") or ""),
        str(row.get("event_scope") or ""),
        str(row.get("status_filter") or ""),
        str(row.get("attempt_filter") or ""),
        str(row.get("volume_filter") or ""),
    )
    return (-billable, -raw, identity)


def _runner_minute_spine_table_row(row: dict[str, Any]) -> str:
    cells = [
        _spine_identity_cell(row.get("workflow_file")),
        _spine_identity_cell(row.get("job_name")),
        _spine_identity_cell(row.get("runner_label")),
        _spine_text_cell(row.get("event_scope")),
        _spine_text_cell(row.get("status_filter")),
        _spine_text_cell(row.get("attempt_filter")),
        _spine_text_cell(row.get("volume_filter")),
        _spine_num_cell(row.get("raw_compute_runner_min_per_month")),
        _spine_num_cell(row.get("billable_equiv_min_per_month")),
        _spine_share_cell(row.get("share_of_all_row_total")),
    ]
    return "| " + " | ".join(cells) + " |"


def _runner_minute_spine_block(doc: dict[str, Any]) -> list[str]:
    spine = _renderable_runner_minute_spine(doc)
    if spine is None:
        return []
    rows = sorted((_as_dict(row) for row in spine.get("rows") or []),
                  key=_runner_minute_spine_sort_key)
    totals = _as_dict(spine.get("totals"))
    shown, hidden = rows[:_RUNNER_MINUTE_SPINE_CAP], rows[_RUNNER_MINUTE_SPINE_CAP:]
    lines = [
        "<!-- ci-speedup:runner-minute-spine -->",
        "### Cost spine: where runner minutes go",
        "",
        ("All figures are runner-minutes; multiply by your runner's per-minute "
         "rate to get dollars."),
        "",
        "| Workflow | Job | Runner | Event | Status | Attempt | Volume | Raw min/mo | Rounded-up min/mo | Share |",
        "| --- | --- | --- | --- | --- | --- | --- | ---: | ---: | ---: |",
    ]
    lines += [_runner_minute_spine_table_row(row) for row in shown]
    lines.append(
        "| Total |  |  |  |  |  |  | "
        f"{_spine_num_cell(totals.get('raw_compute_runner_min_per_month'))} | "
        f"{_spine_num_cell(totals.get('billable_equiv_min_per_month'))} | 100.000% |")
    if hidden:
        lines += ["", _spine_hidden_rows_line(len(hidden))]
    lines += ["", _spine_runner_host_note(spine)]
    footnote = _measured_compute_footnote(spine)
    if footnote:
        lines += ["", footnote]
    lines.append("")
    return lines


def _graph_keys_for_job(graph: dict[str, Any], job_name: str) -> set[str]:
    """YAML job keys whose display name (`name:` or key) produces the measured job
    name: exact, a matrix leg `<name> (...)`, or a `${{ }}`-templated name."""
    keys: set[str] = set()
    for key, spec in graph.items():
        display = str((spec.get("name") if isinstance(spec, dict) else None) or key).strip()
        if "${{" in display:
            rx = "^" + ".+".join(re.escape(part) for part in
                                 re.split(r"\$\{\{.*?\}\}", display)) + "$"
            hit = re.match(rx, job_name) is not None
        else:
            hit = job_name == display or job_name.startswith(display + " (")
        if hit:
            keys.add(str(key))
    return keys


def _unexplained_spend_lines(doc: dict[str, Any],
                             findings: list[dict[str, Any]],
                             pole_jobs: set[tuple[str, str]] | None = None) -> list[str]:
    """Top cost rows with no finding of any kind attached, plus none drilled as a
    long pole. Static findings name YAML job keys while cost rows carry measured
    display names, so a row resolves to its keys through `workflow_job_graph`. A
    finding naming a job that is neither a graph key nor a measured job name could
    be any unresolved row, so it covers every row that resolved to no key (fail closed: never call a row
    unexplained when a finding may sit on it)."""
    spine = _renderable_runner_minute_spine(doc)
    if spine is None:
        return []
    by_workflow: dict[str, list[dict[str, Any]]] = {}
    for finding in findings:
        if isinstance(finding, dict):
            by_workflow.setdefault(_wf_base(str(finding.get("workflow_file") or "")),
                                   []).append(finding)
    graphs = _as_dict(doc.get("workflow_job_graph"))
    measured: dict[str, set[str]] = {}
    for row in spine["rows"]:
        name = str(_as_dict(row).get("job_name") or "")
        if name:
            measured.setdefault(_wf_base(str(_as_dict(row).get("workflow_file") or "")),
                                set()).update({name, _matrix_base_raw(name) or name})
    top = sorted((_as_dict(row) for row in spine["rows"]),
                 key=_runner_minute_spine_sort_key)[:_UNEXPLAINED_SPEND_TOP_N]
    lines = []
    for row in top:
        workflow, job = (str(row.get(field) or "") for field in ("workflow_file", "job_name"))
        minutes = _num(row.get("billable_equiv_min_per_month"))
        if not workflow or not job or minutes is None or minutes <= 0:
            continue
        if (_wf_base(workflow), _job_base(job)) in (pole_jobs or set()):
            continue
        graph = _as_dict(graphs.get(workflow))
        keys = _graph_keys_for_job(graph, job)
        names = {job, _matrix_base_raw(job) or job, *keys}
        for finding in by_workflow.get(_wf_base(workflow), []):
            jobs = {str(j) for j in _as_list(finding.get("affected_jobs")) if str(j)}
            if finding.get("job"):
                jobs.add(str(finding["job"]))
            unresolved = jobs - set(graph) - measured.get(_wf_base(workflow), set())
            if not jobs or jobs & names or (not keys and unresolved):
                break
        else:
            runner = _flatten_cell(str(row.get("runner_label") or ""))
            event = _flatten_cell(str(row.get("event_scope") or ""))
            lines.append(f"- `{_flatten_cell(workflow)}` ▸ `{_flatten_cell(job)}` "
                         f"({runner}, {event}): **large and unexplained** at "
                         f"{minutes:.3f} rounded-up runner min/mo.")
    if not lines:
        return []
    return ["### Unexplained spend", "",
            "These top cost rows have no attached finding. Their minutes come from "
            "the cost table and carry no saving estimate.", "", *lines, ""]


def _measured_compute_footnote(spine: dict[str, Any]) -> str:
    """The basis line under the cost-spine table: measured compute counts completed
    job runs, names the timed-out, cancelled and killed runs it leaves out (count,
    reasons, minutes), says when job downloads failed, and says which savings use
    which basis. Built only from stamped facts; `verify_report` rebuilds the same
    sentence from findings.json (`_measured_compute_footnote` there is a MIRROR). A
    pre-split artifact renders no footnote."""
    if str(spine.get("measured_compute_basis") or "") != "completed_job_runs_only":
        return ""
    totals = _as_dict(spine.get("totals"))
    excluded = _as_dict(spine.get("excluded_unfinished"))
    reasons = _as_dict(excluded.get("by_reason"))
    completed = _num(totals.get("completed_billable_equiv_min_per_month")) or 0.0
    count = int(_num(excluded.get("job_run_count")) or 0)
    failures = int(_num(_as_dict(spine.get("workflow_coverage")).get("job_fetch_failures"))
                   or 0)
    text = f"Measured compute counts completed job runs: {completed:.3f} min/mo."
    if count > 0:
        sampled = int(_num(excluded.get("sampled_billable_min")) or 0)
        monthly = _num(excluded.get("billable_equiv_min_per_month")) or 0.0
        one = count == 1
        parts = [f"{int(_num(reasons.get(key)) or 0)} {label}" for key, label in (
            ("timed_out", "timed out"), ("cancelled", "cancelled"),
            ("kill_window", "failed at or past the 6-hour default timeout"))
                 if int(_num(reasons.get(key)) or 0) > 0]
        text += (f" {count} timed-out, cancelled or killed job run{'' if one else 's'} "
                 f"({', '.join(parts)}; {sampled} sampled min, {monthly:.3f} min/mo) "
                 f"{'is' if one else 'are'} excluded because no speed fix removes "
                 f"{'it' if one else 'them'}; the cost-spine rows and Total still count "
                 f"{'its' if one else 'their'} minutes.")
    else:
        text += " No timed-out, cancelled or killed job run was found in the sample."
    if failures > 0:
        text += (f" {failures} job download{'' if failures == 1 else 's'} failed, so the "
                 f"runs in {'it' if failures == 1 else 'them'} were not checked.")
    return text + (" Failed, neutral and other finished runs count. Modeled savings are "
                   "capped at measured compute and derived savings are computed "
                   "from it; measured savings and failure-waste findings are checked "
                   "against every sampled run instead. Savings on jobs whose every sampled "
                   "run was excluded are shown unsized.")


def _tier2_source_job_name(value: object) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip())


def _tier2_source_rows_matching_jobs(rows: list[dict[str, Any]],
                                     jobs: list[str]) -> list[dict[str, Any]]:
    matched: list[dict[str, Any]] = []
    seen: set[int] = set()
    for job in jobs:
        affected = _tier2_source_job_name(job)
        if not affected:
            continue
        exact = [
            row for row in rows
            if _tier2_source_job_name(row.get("job_name")) == affected
        ]
        candidates = exact or [
            row for row in rows
            if _matrix_base_raw(_tier2_source_job_name(row.get("job_name"))) == affected
        ]
        for row in candidates:
            ident = id(row)
            if ident not in seen:
                seen.add(ident)
                matched.append(row)
    return matched


def _tier2_source_job_candidates(f: dict[str, Any]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()

    def add(value: object) -> None:
        name = _tier2_source_job_name(value)
        if name and name not in seen:
            seen.add(name)
            out.append(name)

    for job in _as_list(f.get("affected_jobs")):
        add(job)
    add(f.get("rerun_dominant_job"))
    burn = _as_dict(f.get("timeout_default_burn"))
    add(burn.get("job_template"))
    add(burn.get("job_key"))
    for sample in _as_list(burn.get("samples")):
        add(_as_dict(sample).get("job_name"))
    return out


def _tier2_required_source_filters(f: dict[str, Any]) -> dict[str, str] | None:
    filters: dict[str, str] = {
        "status_filter": "success",
        "attempt_filter": "latest",
        "volume_filter": "all-status",
    }
    pat = str(f.get("pattern") or "")
    if pat == "OPT64" or f.get("rerun_dominant_job"):
        filters.update({
            "status_filter": "all-status",
            "attempt_filter": "prior",
            "volume_filter": "all-status",
        })
    explicit = _as_dict(f.get("runner_minute_source_filter"))
    for key in ("event_scope", "status_filter", "attempt_filter", "volume_filter"):
        value = str(explicit.get(key) or f.get(key) or "").strip()
        if value:
            if key in filters and filters[key] != value:
                return None
            filters[key] = value
    return filters


def _tier2_row_matches_required_filters(row: dict[str, Any],
                                        filters: dict[str, str]) -> bool:
    return all(str(row.get(key) or "").strip() == expected
               for key, expected in filters.items())


def _tier2_spine_source_rows(f: dict[str, Any], doc: dict[str, Any]) -> list[dict[str, Any]]:
    spine = _renderable_runner_minute_spine(doc)
    if spine is None:
        return []
    wf = str(f.get("workflow_file") or "").strip()
    if not wf:
        return []
    wide_opt64 = str(f.get("pattern") or "") == "OPT64"
    rows = [
        _as_dict(row)
        for row in _as_list(spine.get("rows"))
        if str(_as_dict(row).get("workflow_file") or "").strip() == wf
    ]
    filters = _tier2_required_source_filters(f)
    if filters is None:
        return []
    if filters:
        rows = [row for row in rows if _tier2_row_matches_required_filters(row, filters)]
    jobs = _tier2_source_job_candidates(f)
    if wide_opt64:
        dominant = _tier2_source_job_name(f.get("rerun_dominant_job"))
        if not dominant or not _tier2_source_rows_matching_jobs(rows, [dominant]):
            return []
        return sorted(rows, key=_runner_minute_spine_sort_key)
    if jobs:
        rows = _tier2_source_rows_matching_jobs(rows, jobs)
    return sorted(rows, key=_runner_minute_spine_sort_key)


def _tier2_opt64_group_cover_ok(f: dict[str, Any], findings: list[dict[str, Any]],
                                doc: dict[str, Any]) -> bool:
    """R1's no-double-count guard: sibling OPT64 findings on one workflow all
    bind to the SAME wide prior-attempt row set, so covering each sibling
    individually is not enough — their combined claim must fit the shared
    cover once. If it does not, NONE of the siblings is source-backed
    (order-independent fail-close: no sibling is cherry-picked)."""
    if str(f.get("pattern") or "") != "OPT64":
        return True
    rows = _tier2_spine_source_rows(f, doc)
    if not rows:
        return False
    wf = str(f.get("workflow_file") or "").strip()
    sibs = [g for g in findings
            if isinstance(g, dict)
            and str(g.get("pattern") or "") == "OPT64"
            and str(g.get("workflow_file") or "").strip() == wf
            and not g.get("advisory") and _opt64_held(g) is None
            and g.get("sizing_basis") == "measured"
            and isinstance(g.get("tier2_neutrality"), dict)
            and bool(g.get("tier2_neutrality"))
            and (_num(g.get("runner_min_saving")) or 0.0) > 0]
    claimed = sum(_num(g.get("runner_min_saving")) or 0.0 for g in sibs)
    tol = 0.011 + 0.05 * len(sibs)
    raw_total = sum(_num(row.get("raw_compute_runner_min_per_month")) or 0.0
                    for row in rows)
    if claimed > raw_total + tol:
        return False
    return True


def _tier2_source_rows_cover_saving(f: dict[str, Any], rows: list[dict[str, Any]]) -> bool:
    saving = _num(f.get("runner_min_saving")) or 0.0
    if saving <= 0 or not rows:
        return False
    if str(f.get("pattern") or "") == "OPT65":
        source_billable = sum(
            _num(row.get("billable_equiv_min_per_month")) or 0.0 for row in rows)
        if saving > source_billable + 0.011:
            return False
    else:
        source_raw = sum(_num(row.get("raw_compute_runner_min_per_month")) or 0.0 for row in rows)
        if saving > source_raw + 0.011:
            return False
    return True


def _tier2_source_backed_ranked(findings: list[dict[str, Any]],
                                doc: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for f in _tier2_ranked(findings):
        rows = _tier2_spine_source_rows(f, doc)
        if (_tier2_source_rows_cover_saving(f, rows)
                and _tier2_opt64_group_cover_ok(f, findings, doc)):
            out.append(f)
    return out


def _is_tier2_source_backed_finding(f: dict[str, Any], doc: dict[str, Any]) -> bool:
    if not _is_tier2_finding(f):
        return False
    return (_tier2_source_rows_cover_saving(f, _tier2_spine_source_rows(f, doc))
            and _tier2_opt64_group_cover_ok(
                f, _admitted_findings(list(doc.get("findings") or [])), doc))


def _tier2_source_line(f: dict[str, Any], doc: dict[str, Any]) -> str:
    rows = _tier2_spine_source_rows(f, doc)
    wf = str(f.get("workflow_file") or "").strip() or "unknown workflow"
    if not rows:
        return ("**Source block:** no matching render-ready `runner_minute_spine` row for "
                f"`{_flatten_cell(wf)}`; re-run with complete "
                "cost-spine coverage before treating this savings row as source-backed.")
    raw = sum(_num(row.get("raw_compute_runner_min_per_month")) or 0.0 for row in rows)
    billable = sum(_num(row.get("billable_equiv_min_per_month")) or 0.0 for row in rows)
    plural = "s" if len(rows) != 1 else ""
    if str(f.get("pattern") or "") == "OPT64":
        head = (f"matched {len(rows)} prior-attempt row{plural} for "
                f"`{_flatten_cell(wf)}`")
    else:
        head = (f"matched {len(rows)} row{plural} for `{_flatten_cell(wf)}`")
    why = ("" if str(f.get("pattern") or "") == "OPT65" else
           " The saving is credited in raw minutes; the rounded-up figure rounds each "
           "job up to a whole minute.")
    return (f"**Source block:** `runner_minute_spine` {head}; "
            "current measured cost spine for those rows is "
            f"{raw:.3f} raw min/mo, {billable:.3f} rounded-up min/mo.{why}")


def _has_tier2_stamp_surface(findings: list[dict[str, Any]]) -> bool:
    return any("sizing_basis" in f or "tier2_neutrality" in f for f in findings)


def _tier2_has_modeled_value(findings: list[dict[str, Any]]) -> bool:
    return _has_tier2_stamp_surface(findings) and any(not f.get("advisory")
               and not _is_tier2_superseded(f)
               and not _is_tier2_finding(f)
               and f.get("sizing_basis") != "measured"
               and (_num(f.get("runner_min_saving")) or 0.0) > 0
               for f in findings)


def _tier2_measured_table(f: dict[str, Any]) -> list[str]:
    me = f.get("measured_evidence") if isinstance(f.get("measured_evidence"), dict) else {}
    out: list[str] = []
    table = me.get("table") if isinstance(me.get("table"), dict) else {}
    headers = [str(h) for h in (table.get("headers") or [])]
    rows = table.get("rows") if isinstance(table.get("rows"), list) else []
    if headers and rows:
        out += ["| " + " | ".join(_flatten_cell(h) for h in headers) + " |",
                "| " + " | ".join("---" for _ in headers) + " |"]
        for row in rows:
            cells = list(row) if isinstance(row, list) else [row]
            cells = (cells + [""] * len(headers))[:len(headers)]
            out.append("| " + " | ".join(_flatten_cell(str(c)) for c in cells) + " |")
    note = str(me.get("note") or "").strip()
    if note:
        if out:
            out.append("")
        out.append(f"_{_flatten_cell(note)}_")
    return out


def _tier2_measured_summary(f: dict[str, Any]) -> str:
    """The one measured-mechanism sentence for a promoted R-row - the single source
    for what the old card said twice (identical "Waste mechanism" and "Evidence"
    fields)."""
    me = f.get("measured_evidence") if isinstance(f.get("measured_evidence"), dict) else {}
    return _flatten_cell(str(me.get("summary") or f.get("evidence")
                             or f.get("title") or f.get("pattern") or "").strip())


def _tier2_capacity_line(f: dict[str, Any], doc: dict[str, Any]) -> str:
    from runner_pricing import runner_capacity_line

    rows = _tier2_spine_source_rows(f, doc) if doc.get("runner_pricing_version") == 1 else []
    if any(not _tier2_source_rows_matching_jobs(rows, [job])
           for job in _as_list(f.get("affected_jobs"))):
        rows = []
    minutes = _num(f.get("runner_min_saving"))
    return runner_capacity_line(minutes, _fmt_tier2_saved_min(minutes), rows,
                                doc.get("repo_visibility"), rounded=f.get("pattern") == "OPT65")


def _tier2_rounding_savings(findings: list[dict[str, Any]]) -> float:
    return sum(_num(f.get("runner_min_saving")) or 0.0
               for f in findings if f.get("pattern") == "OPT65")


def _tier2_section_lead(
        promoted: list[dict[str, Any]],
        acct: dict[str, int],
        cs: "claims.ClaimSet") -> list[str]:
    from runner_pricing import CAPACITY_PRICE_NOTE

    total_min = sum(_num(f.get("runner_min_saving")) or 0.0 for f in promoted)
    naive_min = total_min + sum(_num(f.get("runner_min_overlap_s")) or 0.0 for f in promoted)
    count = len(promoted)
    extra = _tier2_unpromoted_tail(acct)
    rounding = _tier2_rounding_savings(promoted)
    first = promoted[0]
    sentence = cs.add(claims.Claim(
        kind="tier2_section_lead",
        subject=_tier2_id(first, 1),
        fields={
            "raw_min": round(total_min, 3),
            "naive_min": round(naive_min, 3),
            "count": count,
            "not_promoted_measured_no_source": acct["no_source"],
            "not_promoted_measured_cert_deferred": acct["cert_deferred"],
            "not_promoted_modeled": acct["modeled"],
            "not_promoted_structural": acct["structural"],
            "not_promoted_other": acct["other"],
            "derivation_basis": "jobs_api_timestamps",
        },
        rendered=(
            (("These findings reduce rounded runner minutes without touching your merge gate; "
              if rounding == total_min else
              "These findings reduce runner time and rounded minutes without touching your merge gate; "
              if rounding else
              "These findings free wall-clock-neutral runner capacity without touching your "
              "merge gate; ")
             + "each R-numbered finding carries a machine-derived proof it cannot slow a PR."))))
    rounding_note = (f" Of that total, {_fmt_tier2_saved_min(rounding)} comes from job-by-job rounding. "
                     "Job runtime stays the same for those rows." if rounding else "")
    totals = (f"**{_fmt_tier2_saved_min(total_min)} credited after de-overlap** "
              f"(naive sum {_fmt_tier2_saved_min(naive_min)}; {count} neutral "
              f"finding{'s' if count != 1 else ''}{extra}).{rounding_note} "
              f"Prices use published rates. {CAPACITY_PRICE_NOTE}")
    return [f"> {sentence}", f"> {totals}", ""]


def _tier2_block(findings: list[dict[str, Any]], catalog_url: str,
                 cs: "claims.ClaimSet", doc: dict[str, Any] | None = None) -> list[str]:
    spine_lines = _runner_minute_spine_block(doc or {})
    promoted_all = _tier2_source_backed_ranked(findings, doc or {})
    if not promoted_all and not spine_lines:
        return []
    shown, rest = promoted_all[:_TIER2_CAP], promoted_all[_TIER2_CAP:]
    acct = _tier2_unpromoted_accounting(findings, promoted_all)
    heading = (
        "## Runner-minute reductions (wall-clock-neutral)"
        if promoted_all else "## Runner-minute cost spine")
    lines = ['<a id="runner-minute-reductions"></a>', "", heading, ""]
    lines += spine_lines
    if not promoted_all:
        return lines
    lines += _tier2_section_lead(promoted_all, acct, cs)
    for idx, f in enumerate(shown, 1):
        pat = str(f.get("pattern") or "?")
        title = _flatten_cell(str(f.get("title") or pat))
        rmin = _num(f.get("runner_min_saving")) or 0.0
        rng = f.get("runner_min_range_s")
        range_s = ""
        if isinstance(rng, list) and len(rng) == 2:
            lo, hi = _num(rng[0]), _num(rng[1])
            if lo is not None and hi is not None and hi != lo:
                range_s = (f" (sensitivity range: {_fmt_tier2_saved_min(lo)} to "
                           f"{_fmt_tier2_saved_min(hi)})")
        fid = _tier2_id(f, idx)
        url = _catalog_anchor(catalog_url, [f])
        loc = _occ_loc(f)
        cert_line = cs.add(claims.Claim(
            kind="tier2_neutrality_line",
            subject=fid,
            fields={
                "proof": (f.get("tier2_neutrality") or {}).get("proof"),
                "margin_s": (f.get("tier2_neutrality") or {}).get("margin_s"),
                "derivation_basis": "jobs_api_timestamps",
                "pattern": pat,
            },
            rendered=f"machine-derived proof: {_tier2_cert_summary(f)}."))
        role = ("**The largest merge-safe runner-minute saving measured on this "
                "repo.**" if idx == 1 else
                f"**The #{idx} merge-safe runner-minute saving measured on this "
                "repo, by size.**")
        lines += [f"<!-- ci-speedup:tier2-finding id={fid} pattern={pat} -->",
                  f'<a id="r-{idx}"></a>',
                  "",
                  f"## 🟢 Runner saving {idx}: {loc} - "
                  f"{_fmt_tier2_saved_min(rmin)}",
                  "",
                  role,
                  ""]
        evidence_table = _tier2_measured_table(f)
        if evidence_table:
            lines += [*evidence_table, ""]
        scope = "Rounding waste" if pat == "OPT65" else "Runner capacity"
        lines += [f"**⚙️ {scope} - {pat} · {title}** - risk **{_sev_of([f])}**",
                  "",
                  f"- **What ci-speedup measured:** {_tier2_measured_summary(f)}{range_s}",
                  f"- **Why this can't slow your merge:** {cert_line}",
                  f"- {_tier2_source_line(f, doc or {})}",
                  _tier2_capacity_line(f, doc or {})]
        overlap_s = _num(f.get("runner_min_overlap_s")) or 0.0
        if overlap_s > 0:
            note = str(f.get("tier2_overlap_note") or "duplicate sampled run credit displaced")
            lines.append(f"- **De-overlap:** {_fmt_runner_min(overlap_s)} moved out of this "
                         f"row before totals. {_flatten_cell(note)}")
        for label, key in (("Risk", "risk"), ("Guardrail", "guardrail"),
                           ("Rollout", "rollout")):
            val = str(f.get(key) or "").strip()
            if val:
                lines.append(f"- **{label}:** {_flatten_cell(val)}")
        lines += [f"- **Catalog (background + fix recipe):** {url}", "",
                  *_hygiene_prompt(pat, title, [f], url, tier2=True),
                  ""]
    if rest:
        lines += ["> [!TIP]",
                  f"> **+{len(rest)} more wall-clock-neutral runner-minute finding(s) not "
                  "shown** - lower ranked, kept in the findings JSON.", ""]
    return lines


def _tier2_bottom_line(findings: list[dict[str, Any]],
                       cs: "claims.ClaimSet",
                       doc: dict[str, Any] | None = None) -> list[str]:
    promoted = _tier2_source_backed_ranked(findings, doc or {})
    if promoted:
        total_min = sum(_num(f.get("runner_min_saving")) or 0.0 for f in promoted)
        count = len(promoted)
        top = promoted[0]
        value = f"{_fmt_tier2_saved_min(total_min)} of wall-clock-neutral runner minutes"
        rounding = _tier2_rounding_savings(promoted)
        rounding_note = (f"; including {_fmt_tier2_saved_min(rounding)} from job-by-job rounding"
                         if rounding else "")
        return [cs.add(claims.Claim(
            kind="tier2_headline",
            subject=_tier2_id(top, 1),
            fields={"raw_min": round(total_min, 3),
                    "count": count, "derivation_basis": "jobs_api_timestamps"},
            rendered=_strip_emdashes(
                f"> **After the gate.** {value} is recoverable "
                f"({count} neutral finding{'s' if count != 1 else ''}{rounding_note}; "
                "none can slow a merge)."))), ""]
    if _tier2_has_modeled_value(findings):
        return [cs.add(claims.Claim(
            kind="tier2_headline",
            subject="unpromoted-modeled",
            fields={"promoted_count": 0, "derivation_basis": "jobs_api_timestamps"},
            rendered=_strip_emdashes(
                "> **After the gate.** modeled runner-minute opportunities remain in Also "
                "noticed - not promoted: unmeasured."))), ""]
    return []


_PENDING_CAVEAT_PATTERNS = frozenset(
    {"OPT32", "OPT33", "OPT34", "OPT39", "OPT40", "OPT47"})

_PENDING_CAVEAT_LINES = [
    "CAVEAT - the required-status 'Pending' landmine: if ANY check this",
    "workflow produces is a required status check, do NOT skip it via",
    "paths:/branches: filters, [skip ci], or by removing/narrowing a trigger",
    "event - a workflow that no longer fires leaves its",
    "required check 'Pending' and the PR can never merge (official guidance:",
    "do not use path/branch filtering on required workflows). The",
    "documented-safe shape is a job-level `if:` - a skipped job reports",
    "Success and satisfies the gate. The no-op twin-workflow trick (same",
    "workflow AND job name, inverse filter) is a community-known workaround,",
    "NOT in current GitHub docs. Treat required-status UNKNOWN as required:",
    "if branch protection/rulesets are not readable, assume every check this",
    "workflow produces may be required.",
]


def _tier2_guardrail_sentence(f: dict[str, Any]) -> str:
    """The per-finding GUARDRAIL sentence from the detector's measured-evidence
    note (e.g. OPT46's "verify this is NOT a deploy/release/publish workflow"),
    verbatim from "GUARDRAIL" to the note's end — detector-authored fact, never
    renderer-invented prose. Empty when the note carries none."""
    note = str(_as_dict(f.get("measured_evidence")).get("note") or "")
    idx = note.find("GUARDRAIL")
    return note[idx:].strip() if idx >= 0 else ""


def _opt98_task(members: list[dict[str, Any]]) -> list[str]:
    """The OPT98 prompt's task lines: the up-to-date case's fix is a merge queue;
    the re-proving case names the workflow and jobs to scope."""
    if any((m.get("merge_queue") or {}).get("case") == "strict" for m in members):
        return ["Replace the require-up-to-date branch rule with a merge queue: add a",
                "merge_group trigger to every required workflow, confirm the required",
                "checks report on merge_group runs, then turn the queue on and the",
                "up-to-date requirement off."]
    lines = []
    for m in members:
        lines += [f"Workflow: {m.get('workflow_file')}",
                  f"Jobs: {', '.join(str(j) for j in m.get('affected_jobs') or [])}"]
    return lines + ["Investigate the queue base, affected-only execution and main-written caches.",
                    "Use the full suite when affected-set resolution fails and compare scoped",
                    "and full results in parallel before adopting scoping."]


def _opt105_prompt(title: str, members: list[dict[str, Any]], url: str,
                   locs: str) -> list[str]:
    """The hook-reuse hand-off keeps the safe recipe and opt-in trust guards local."""
    evidence = _group_evidence(members, compose=True)
    wall = max((_num(member.get("wall_clock_p50_s")) or 0.0) for member in members)
    wall_text = (f"~{_clock(wall)} of merge wait" if wall > 0
                 else "no credited merge-wait saving")
    unsized = next((str(m.get("runner_min_unsized_reason") or "").strip()
                    for m in members
                    if not isinstance(_num(m.get("runner_min_saving")), (int, float))), None)
    if unsized is not None:
        runner_text = f"runner-minute saving: unsized ({unsized or 'not measured'})"
    else:
        runner_text = f"runner-minute saving: at most {_rmin_of(members):,.0f}/month"
    body = [
        "ci-speedup measured the pattern below but does NOT prescribe the fix -",
        "investigate it in the repo and apply a safe change.",
        "ci-speedup measured local-hook work repeated in pull-request CI.",
        f"Pattern: OPT105 - {title}.",
        f"Where: {locs}.",
        f"What ci-speedup saw: {evidence}",
        f"Measured saving ceiling: {wall_text}; {runner_text}.",
        "",
        "DEFAULT - input-keyed reuse (CI remains authoritative): make the second",
        "proof cheap using tsc --incremental with cached .tsbuildinfo, eslint",
        "--cache with a persisted cache file, changed-file tests (--changedSince),",
        "or a remote Turborepo/Nx task cache. Key reuse on source/config inputs,",
        "the lockfile, and tool versions; any changed input or miss runs the full",
        "check in CI.",
        "For actions/cache tool-result state, use a rolling primary key like",
        "<tool>-<os>-<lockfile-hash>-${{ github.sha }} with the matching restore-keys",
        "prefix <tool>-<os>-<lockfile-hash>-, plus an explicit cache budget/retention.",
        "",
        "Optional opt-in only - a commit-trailer skip changes the trust model. If the owner",
        "chooses it, bind the trailer to the commit tree hash, lockfile, and tool",
        "versions; honour it only on a branch in the same repository, never a fork;",
        "and keep the full suite on the merge queue or default branch so the merge",
        "gate still proves the work. A trailer can be written by hand and the hook",
        "can be bypassed with --no-verify, so this is an explicit trust decision.",
        "Do not credit the trailer recipe for the full merge-gate run it retains.",
        "",
        "Read the catalog entry and recover the hook/workflow history and intent:",
        f"  {url}",
        "",
        *_NO_WEAKENING_LINES,
        "",
        *_VERIFICATION_BAR_LINES,
        "",
        "Confirm every matched command and cache input in this repository before",
        "changing it; state the invalidation and trust guardrails before shipping.",
    ]
    return ["#### 🤖 Prompt for your coding agent", "", "```text",
            *[_fence_safe(line) for line in body], "```"]


def _hygiene_prompt(pat: str, title: str, members: list[dict[str, Any]],
                    url: str, *, wait: bool = False, saves_wc: bool = False,
                    tier2: bool = False,
                    lead_job: "Callable[[dict[str, Any]], str | None] | None" = None
                    ) -> list[str]:
    """A per-pattern, copy-paste agent prompt for an off-path hygiene finding - same
    RCA-hands-off contract as the spine poles (measured cause + locations + the
    catalog recipe link; never a prescribed diff).

    `wait=True` reframes the saving line for the pre-start-wait family (OPT43): the
    cost is developer WALL-CLOCK wait-to-start, NOT a runner-bill cut - so the embedded
    prompt matches its "Pre-start wait" section instead of re-asserting the off-path
    "~0 wall-clock" framing the section exists to correct.

    `saves_wc=True` reframes for a finding that carries a CREDITED wall-clock saving
    (`wall_clock_p50_s > 0` survived the cross-workflow cascade, so the named job IS the
    slowest concurrent check — on the merge-gating critical path; OPT24 'Long Test Job
    Without Sharding' is the canonical case, but OPT28 / a credited OPT73 reach here too).
    Its catalog fix CUTS developer wall-clock — the opposite of the bill-only '~0
    wall-clock' framing — so the prompt says so WITHOUT naming a pattern-specific remedy
    (sharding is OPT24's; naming it would mis-prescribe OPT28/OPT73 and break the
    no-prescription rule). When the saving line quotes ONE member's wall-clock, the "What
    ci-speedup saw" evidence must come from that SAME member, or the prompt's magnitude and
    its evidence describe two different jobs."""
    locs = "; ".join(_occ_loc(m, code=False,
                              lead_job=lead_job(m) if lead_job else None)
                     for m in members[:8])
    if len(members) > 8:
        locs += f"; +{len(members) - 8} more (see findings JSON)"
    if pat == "OPT98":
        evidence = "\n".join(str(m.get("evidence", "")) for m in members)
        body = ["ci-speedup measured the pattern below but does NOT prescribe the fix -",
                "investigate it in the repo and apply a safe change.", "",
                "ci-speedup measured repeated merge validation:", evidence,
                "No wall-clock or runner-minute saving is credited.",
                "Read git log and the workflow's history and intent before changing policy;",
                "an intent-contradicting change requires owner sign-off.",
                *_opt98_task(members),
                "Keep every required check on the merged result; never drop checks.",
                f"Catalog context: {url}", "",
                *_NO_WEAKENING_LINES, "", *_VERIFICATION_BAR_LINES]
        return ["#### 🤖 Prompt for your coding agent", "", "```text",
                *[_fence_safe(line) for line in body], "```", ""]
    if pat == "OPT82":
        return _opt82_prompt(title, members, url, locs)
    if pat == "OPT105":
        return _opt105_prompt(title, members, url, locs)
    selection = [member for member in members if member.get("selection_sized_shards")]
    if selection:
        from detectors.opt24_selection_sized_shards import HANDOFF

        selection_locs = "; ".join(_occ_loc(member, code=False) for member in selection[:8])
        body = [
            "ci-speedup measured the pattern below but does NOT prescribe the fix -",
            "investigate it in the repo and apply a safe change.",
            f"Where: {selection_locs}.",
            _group_evidence(selection, compose=True),
            *[member["size_note"] for member in selection[:8]],
            "Interrogate the target file's history & intent before changing its checks.",
            *HANDOFF,
            f"Catalog context: {url}",
            "",
            *_NO_WEAKENING_LINES,
            "",
            *_VERIFICATION_BAR_LINES,
        ]
        adaptive = ["#### 🤖 Prompt for your coding agent", "", "```text",
                    *[_fence_safe(line) for line in body], "```", ""]
        other = [member for member in members if not member.get("selection_sized_shards")]
        if not other:
            return adaptive
        return adaptive + _hygiene_prompt(
            pat, str(other[0].get("title") or pat), other, url, wait=wait,
            saves_wc=_group_saves_wall_clock(other), tier2=tier2, lead_job=lead_job)
    opt9_measure = [m for m in members if m.get("opt9_measure_before_after") is True]
    workflow_builds = [m for m in members if m.get("opt13_workflow_build")]
    prefer: dict[str, Any] | None = None
    if workflow_builds:
        saving = ("Saving: benchmark the replacement before crediting wall-clock or "
                  "runner-minute savings. The measured intervals are ceilings.")
    elif pat == "OPT128":
        saving = "The durability change is unbenchmarked. No wall-clock or runner-minute saving is credited."
    elif pat == "OPT9" and len(opt9_measure) == len(members):
        saving = ("Saving: uncredited - compiler build-state and generated-output "
                  "cache overhead can cancel the avoided work. Measure before and "
                  "after on the same workload before crediting seconds.")
    elif pat == "OPT126":
        saving = ("The usage estimate describes exposure. No reduction in runner minutes "
                  "or developer wait is credited.")
    elif wait:
        saving = ("Cost: developer WALL-CLOCK wait before the job starts (queue / "
                  "wait-to-start) - NOT a runner-bill saving and NOT off the critical "
                  "path. For a `needs:`-gated job it is measured from when its last "
                  "needed upstream job completed, so upstream run time is not counted.")
    elif tier2:
        rmin = _rmin_of(members)
        cert = _tier2_cert_summary(members[0])
        effect = ("from per-job rounding; job runtime stays the same"
                  if pat == "OPT65" else "of runner capacity reclaimed without changing merge wait")
        saving = f"Saving: {_fmt_tier2_saved_min(rmin)} {effect}. Neutrality certificate: {cert}."
        guardrail = _tier2_guardrail_sentence(members[0])
        if guardrail:
            saving += f"\n{guardrail}"
    elif saves_wc:
        prefer = _wall_clock_driver(members)
        wc = _num(prefer.get("wall_clock_p50_s")) or 0.0
        wc_str = f"~{_clock(wc)}" if wc else "measurable"
        saving = (f"Saving: developer WALL-CLOCK ({wc_str}) - this job is a long pole ON "
                  "the merge-gating critical path, so its catalog fix shortens the merge "
                  "wait. NOT a runner-bill cut, and NOT off the critical path.")
    else:
        rmin = _rmin_of(members)
        bill = (f"~{rmin:,.0f} runner-min/mo" if rmin
                else "no measured runner-min saving")
        wc = max((_num(m.get("wall_clock_p50_s")) or 0.0) for m in members)
        if 0 < wc < _WALL_CLOCK_LONG_POLE_FLOOR_S:
            saving = (f"Saving: {bill}; the measured developer wall-clock saving "
                      f"(~{_clock(wc)}) is below the long-pole threshold, so it is NOT "
                      "credited as a merge-gating long pole - treat it as a minor cleanup, "
                      "not a merge-wait win.")
        elif unsized := members[0].get("wall_clock_unsized_reason"):
            saving = f"Saving: {bill}; merge-wait effect unsized ({unsized})."
        elif pat in {"OPT24", "OPT25"} and not rmin:
            saving = ("Saving: none credited - off the merge-gating critical path, so "
                      "~0 developer wall-clock, and the split adds runner minutes "
                      "rather than cutting the bill.")
        else:
            saving = (f"Saving: {bill} - off the merge-gating critical path, so ~0 developer "
                      "wall-clock.")
    ev = _group_evidence(members, prefer=prefer,
                         compose=(not wait and not saves_wc and not tier2))
    proof = ("confirmed the configuration" if pat == "OPT126" else "measured the pattern")
    body = [f"ci-speedup {proof} below but does NOT prescribe the fix -",
            "investigate it in the repo and apply a safe change.", "",
            f"Pattern: {pat} - {title}.",
            f"Where: {locs}."]
    if ev:
        body.append(f"What ci-speedup saw: {ev}")
    if any(isinstance(member.get("real_timer_cadence"), dict) for member in members):
        body.extend((
            "Trace the named tests and their direct imports to the interval or timeout that "
            "drives the observed cadence.",
            "Inject the clock or cadence for tests. Keep the production default, deadline "
            "assertions, and workload unchanged. Reset clock state after each test.",
            "Confirm the wait with a profile or controlled timing comparison before claiming savings.",
        ))
    if pat == "OPT122":
        from detectors.opt122_overlap_setup_io import SETUP_IO_RAILS

        body.extend(SETUP_IO_RAILS)
    if pat == "OPT127":
        from detectors.opt127_localhost_ipv6_fallback import LOCALHOST_RAILS

        body.extend(LOCALHOST_RAILS)
    if workflow_builds:
        for recipe in dict.fromkeys(str(m["fix_strategy"]) for m in workflow_builds):
            body.append(recipe)
    if any(member.get("opt13_workspace_source") for member in members):
        from detectors.workspace_source import WORKSPACE_SOURCE_RAILS

        body.extend(WORKSPACE_SOURCE_RAILS)
    if wait and pat == "OPT43":
        comparisons = [
            member.get("queue_label_comparison")
            for member in members
            if isinstance(member.get("queue_label_comparison"), dict)
        ]
        named = next((item for item in comparisons
                      if not item.get("unavailable")), None)
        if named is not None:
            body.append(
                "Runner-label comparison: the affected label "
                f"`{named.get('slow_label')}` queued at p50 "
                f"{_clock(_num(named.get('slow_queue_p50_s')) or 0)}, while "
                f"`{named.get('lower_label')}` queued at p50 "
                f"{_clock(_num(named.get('lower_queue_p50_s')) or 0)}. Investigate "
                "the measured label difference; OPT81 separately owns same-job "
                "runner-speed comparisons."
            )
        else:
            body.append("Runner-label comparison: comparison unavailable.")
        body.append(
            "Queue wait alone does not show that fewer jobs or shards would help; "
            "preserve the job graph and verification coverage while investigating."
        )
    if opt9_measure and len(opt9_measure) != len(members):
        body.append(
            "Compiler build-state and generated-output occurrences in this group "
            "are uncredited: measure before and after on the same workload before "
            "crediting seconds."
        )
    if pat in {"OPT24", "OPT25"}:
        budget_admitted = bool(members) and all(
            member.get("_minute_budget_admitted") for member in members)
        body.append(_bmf_concurrency_lines(budget_admitted)[0])
        go_member = next(
            (member for member in members if member.get("go_dominant_package")),
            None,
        )
        if pat == "OPT24" and go_member is not None:
            package = str(go_member["go_dominant_package"])
            extra = _num(go_member.get("go_shard_extra_runner_s"))
            body.append(
                f"Go list-then-run recipe: List the tests in `{package}` with "
                "`go test -list` using the same build tags and flags (`-race`, "
                "`-tags`) as the run, partition every listed test exactly once, and "
                f"run each part against `{package}` only with an anchored `-run` "
                "regex in two matrix legs. Run every other package the step tests in "
                "exactly one leg, unfiltered. Keep the required check name on an "
                "`always()` aggregate job that rejects every non-success result. For "
                "coverage, write and upload one atomic profile per shard, merge only "
                "after every shard succeeds, and apply the unchanged threshold."
            )
            if extra is not None:
                body.append(
                    f"Runner-minute effect: added cost of ~{_clock(extra)} per run for "
                    "the assumed two-shard split. Extra shard jobs repeat checkout and "
                    "setup and bill each job; here the second runner repeats the "
                    "measured floor outside the Go package test time."
                )
            else:
                reason = str(go_member.get("go_shard_extra_runner_unsized_reason")
                             or "the repeated floor is not measured")
                body.append(
                    "Runner-minute effect: added cost per run for the assumed "
                    f"two-shard split, unsized ({reason}). Extra shard jobs repeat "
                    "checkout and setup and bill each job; the second runner also "
                    "repeats compilation."
                )
        elif _BMF_ENABLED or budget_admitted:
            body.append(_group_runner_minute_effect_line(members))
        else:
            body.append(_bmf_concurrency_lines()[1])
        if (pat == "OPT24" and (_BMF_ENABLED or budget_admitted or go_member is not None)
                or pat == "OPT25" and (_BMF_ENABLED or budget_admitted)):
            body += ["", *_SPLIT_JOB_CHECKLIST, ""]
    if pat == "OPT25":
        guidance_members = [prefer] if prefer is not None else members[:8]
        for member in guidance_members:
            if not member.get("shard_family"):
                continue  # legacy unstructured findings have no new family guidance
            note = str((member.get("measured_evidence") or {}).get("note") or "").strip()
            if note:
                body.append(f"Investigate this measured shard diagnosis: {note}")
        timing_pins = [m for m in members if m.get("mutable_shard_timings_static")]
        if timing_pins:
            body.append(f"Fix recipe (safest first): {timing_pins[0]['fix_strategy']}")
            if len(timing_pins) == len(members):
                saving = f"Saving: {timing_pins[0]['size_note']}."
        positional = [m for m in members if m.get("positional_splitter_static")]
        if positional:
            recipe = str(positional[0].get("fix_strategy") or "").strip()
            if recipe:
                body.append(f"Fix recipe (safest first): {recipe}")
            if len(positional) == len(members):
                note = str(positional[0].get("size_note") or "").strip()
                saving = f"Saving: {note}." if note else "Saving: unsized."
    if pat == "OPT126":
        from detectors.opt126_personal_fork_actions import FORK_ACTIONS_RAILS

        body.extend(FORK_ACTIONS_RAILS)
    if pat == "OPT89" and _BMF_ENABLED:
        body += [
            "Optional --bmf wall-clock recipe: shard the test run across native "
            "runners only after the build-once handoff is working and the remaining "
            "native test phase is still the measured bottleneck.",
            _bmf_added_cost_line(
                "the sharding option",
                "the repeated checkout/setup floor and chosen shard count were not measured"),
            *_SPLIT_JOB_CHECKLIST,
        ]
    if pat == "OPT128":
        from detectors.opt128_disposable_postgres_durability import POSTGRES_DURABILITY_RAILS

        body.extend(POSTGRES_DURABILITY_RAILS)
    if pat == "OPT97" and _BMF_ENABLED:
        body.append(_bmf_added_cost_line(
            "moving the step to its own job",
            "the new job's checkout and setup duration were not measured"))
        body += ["", *_SPLIT_JOB_CHECKLIST, ""]
    if pat == "OPT131":
        body += [
            "Verify the default branch fills the same cache. Keep the key, paths and"
            " restore keys, and confirm a PR still restores a compatible archive.",
            "Use actions/cache/restore on pull requests and save only on the default"
            " branch. For setup-action caches, preserve the equivalent restore and"
            " switch off its implicit PR save.",
            "If no compatible default-branch writer exists, address cache seeding"
            " (OPT96) first. Review cache permissions separately with ci-secure.",
        ]
    if pat == "OPT125":
        body += [
            "Before removing anything, confirm that the merge queue is required and",
            "cannot be bypassed, and that nothing reads the default-branch run: a",
            "deployment, a release, a status badge, a commit status or a cache that",
            "pull requests restore. Keep the jobs listed above as staying.",
            "Leave the merge-queue run complete. If the queue is ever turned off, the",
            "default-branch run must come back in the same change.",
        ]
    for member in members:
        if member.get("artifact_download_tail"):
            body.append(str(member["guardrail"]))
    if pat == "OPT130":
        from detectors.opt130_playwright_ui_login import LOGIN_REUSE_RAILS

        body.extend(LOGIN_REUSE_RAILS)
    if pat == "OPT132":
        from detectors.opt132_workspace_publish import PUBLISH_RAILS

        body.extend(PUBLISH_RAILS)
    body += [saving, "",
             "Read the catalog entry (background, fix recipe, and guardrail):",
             f"  {url}", ""]
    if pat in _PENDING_CAVEAT_PATTERNS:
        body += _PENDING_CAVEAT_LINES + [""]
    _bar = (_VERIFICATION_BAR_LINES if saves_wc
            else [line for line in _VERIFICATION_BAR_LINES
                  if not line.startswith("- State the pole's observed range")])
    body += _NO_WEAKENING_LINES + [""] + _bar + [
        "",
        "Do: confirm the pattern at each location above, recover the intent from git",
        "history, and apply the catalog's fix recipe where it is safe. State the",
        "failure mode and how you have guarded it before shipping.",
    ]
    return ["#### 🤖 Prompt for your coding agent", "", "```text",
            *[_fence_safe(l) for l in body], "```"]


_OPT82_LEDGER_SENTENCE = (
    "LEDGER (required before shipping): write a rule-by-rule ledger with one row "
    "for every rule the current config enables (from `eslint --print-config`), "
    "saying where it runs after the change - the fast pass, the type-aware pass, "
    "or REPLACED BY <rule> with one line on what the replacement no longer checks "
    "and why that is acceptable here - and add a test asserting that every "
    "original rule is enabled in one of the two configs or has a REPLACED row. "
    "A rule with no row is a coverage loss and blocks the change. A REPLACED row "
    "is a deliberate, reviewed reduction in what lint checks: list each one for "
    "a human to approve before merging.")


def _opt82_split_scope_lines(tal: dict[str, Any]) -> list[str]:
    """Where the type-aware pass of step (b) may run, from the collector's
    `merge_group_workflows` stamp. With a merge queue the PR pass may lint an
    explicit changed-file list because the full pass still gates the merge on
    the queue. Without one (or with no stamp) a scoped PR pass would leave the
    full pass running only after merge, so it stays a required whole-tree PR
    check. Never ESLint's `--cache` on the type-aware pass: typescript-eslint
    documents that the cache does not track cross-file type dependencies."""
    mq = [str(p) for p in _as_list(tal.get("merge_group_workflows")) if p]
    no_cache = [
        "      Do NOT use ESLint's `--cache` for the type-aware pass: the cache",
        "      does not track cross-file type dependencies (typescript-eslint's",
        "      FAQ says not to use it with typed linting), so a cached file can",
        "      pass after a change elsewhere breaks its types.",
    ]
    if mq:
        return [
            f"      This repo has a merge queue (`merge_group` in {', '.join(mq)}),",
            "      so on pull requests the type-aware pass may lint only the",
            "      changed files, as an explicit list (e.g. `git diff --name-only",
            "      --diff-filter=ACMR <base>...HEAD -- '*.ts' '*.tsx'` passed to",
            "      `eslint <files>`), or only touched packages (catalog OPT70).",
            *no_cache,
            "      The full type-aware pass over the whole tree must run as a",
            "      required check on the merge queue (make sure the lint workflow",
            "      triggers on `merge_group`) and on the default branch. Every",
            "      rule still runs somewhere before code merges.",
        ]
    return [
        "      This repo shows no merge queue (no sampled workflow declares",
        "      `merge_group`), so the type-aware pass must stay a REQUIRED",
        "      pull-request check over the whole tree: it may run as its own",
        "      parallel job for wall clock, but never scoped to changed files.",
        "      Scoped on the PR, the whole-tree pass would only run after merge,",
        "      and a type error a change causes in an unchanged file would merge",
        "      unchecked.",
        *no_cache,
    ]


def _opt82_prompt(title: str, members: list[dict[str, Any]], url: str,
                  locs: str) -> list[str]:
    """The OPT82 agent prompt: the measured fact, the SIZING ceiling and the
    benchmark to run FIRST, the named type-aware rules each with the rewrite
    QUESTION (never the answer), the fix order, the ledger requirement and the
    shared rail. It never tells the agent to switch rules off as the fix; the
    only place rules go off is the benchmark's timing run, which is labelled as
    never committed."""
    m = members[0]
    tal = _as_dict(m.get("type_aware_lint"))
    rules = [str(_as_dict(r).get("rule") or "") for r in _as_list(tal.get("rules"))]
    rules = [r for r in rules if r]
    bench = _as_dict(tal.get("benchmark_commands"))
    ceiling = _num(tal.get("ceiling_s"))
    basis = ("the lint step" if tal.get("ceiling_basis") == "lint_step"
             else "the whole lint job (its lint step was not separately measured)")
    configs = ", ".join(str(c) for c in _as_list(tal.get("configs")) if c) or "the config"
    ev = _group_evidence(members, compose=True)
    body = ["ci-speedup measured the pattern below but does NOT prescribe the fix -",
            "investigate it in the repo and apply a safe change.", "",
            f"Pattern: OPT82 - {title}.",
            f"Where: {locs}."]
    if ev:
        body.append(f"What ci-speedup saw: {ev}")
    body += [
        "",
        (f"SIZING: uncredited. {basis[0].upper() + basis[1:]} measured "
         f"{(ceiling or 0):.0f}s at p50; that is the CEILING on what changing lint can "
         "save, not a forecast, and no saving is credited."),
        "Run this benchmark FIRST, on the runner type CI uses, and report both",
        "timings before changing anything (both runs cold, no --cache):",
        f"  {bench.get('as_ci_runs_it') or '(the lint command as CI runs it)'}",
        f"  {bench.get('without_type_information') or '(the same command without type information)'}",
        "The second command runs the same lint without type information and",
        "without the rules below, for that timing run ONLY; it is a measurement,",
        "never a change to commit. This audit read the rules from the config's",
        "source text and may have missed one: before timing, list the type-aware",
        "rules actually in effect with `npx eslint --print-config <a linted file>`",
        "and add any rule missing below to the second command's timing-only list,",
        "or that run fails for want of type information instead of timing.",
        "If the two timings are close, stop: type",
        "information is not what makes this lint slow, and this finding does not",
        "apply.",
        "For scale: Linear rewrote their custom type-aware rules to work on the",
        "syntax tree alone (step (a) below), which let their ESLint run without",
        "TypeScript, and reported cutting API lint time 68% and full-repository",
        "lint time 55% - their result, not a forecast for this repo:",
        "  https://linear.app/now/ci-bottleneck-reworked",
        "",
        f"Type-aware rules {configs} turns on (read from the config text; confirm",
        "the full enabled set with `npx eslint --print-config <a linted file>`):",
        *[f"  - {r}" for r in rules],
        "For EACH rule above, answer before changing anything: does a syntax-only",
        "rule catch the same problems in THIS codebase? (typescript-eslint",
        "documents, per rule, whether it extends a core ESLint rule.)",
        "",
        "Fix order:",
        "  (a) REWRITE: where a syntax-only rule covers the same check here, move",
        "      the check to it, rule by rule, and say why for each.",
        "  (b) SPLIT into two passes: a fast syntax-only pass on every run (it",
        "      may use `--cache`, catalog OPT9), and a type-aware pass restricted",
        "      to exactly the type-aware rules left after (a), via a second config.",
        *_opt82_split_scope_lines(tal),
        "  (c) A native type-aware linter (tsgolint via oxlint's type-aware mode)",
        "      only when the remaining rule set is one it supports, under",
        "      OPT84's tool-swap table and its no-weakening rail (catalog OPT84).",
        "Risk: MEDIUM - a rule that ends up in neither pass is a silent coverage",
        "loss, and a type-aware pass scoped to changed files can miss a type",
        "error a change causes in an unchanged file; only a full type-aware pass",
        "that still gates the merge catches it.",
        _OPT82_LEDGER_SENTENCE,
        "",
        "Read the catalog entry (background, fix recipe, and guardrail):",
        f"  {url}", "",
    ]
    body += _NO_WEAKENING_LINES + [""] + _VERIFICATION_BAR_LINES + [
        "",
        "Do: run the benchmark first and report it, recover the intent of the lint",
        "config from git history, answer the per-rule question, then apply (a)",
        "and (b) with the ledger. State the failure mode and how you have guarded",
        "it before shipping.",
    ]
    return ["#### 🤖 Prompt for your coding agent", "", "```text",
            *[_fence_safe(l) for l in body], "```"]


def _commit_wait_bottom_line(commit_clock: dict[str, Any],
                             findings: list[dict[str, Any]]) -> str:
    """Full developer wait with a coherent queue/work decomposition."""
    wall = _num(commit_clock.get("p50_s")) or 0.0
    queue = _num(commit_clock.get("queue_p50_s")) or 0.0
    if wall <= 0 or queue <= 0:
        return ""
    queue = min(queue, wall)
    work = wall - queue
    eligible = [
        ((_num(f.get("wall_clock_p50_s")) or 0.0), f)
        for f in findings
        if (str(f.get("pattern") or "") not in {"OPT43", "OPT97"}
            and not f.get("off_spine") and not f.get("advisory")
            and not f.get("spine_rare"))
    ]
    saving, saving_f = max(eligible, key=lambda pair: pair[0],
                           default=(0.0, None))
    saving = min(max(saving, 0.0), work)
    bottom = (
        f"> **Bottom line.** The full developer wall is **{_clock(wall)}**: "
        "a typical PR waits from workflow creation until the commit's last job "
        f"finishes, including **~{_clock(queue)} of it waiting for a runner** "
        f"({queue / wall:.0%}); the remaining **~{_clock(work)}** is work.")
    if saving > 0 and wall > saving:
        projected = wall - saving
        lever = ""
        if (saving_f and str(saving_f.get("pattern") or "") == "OPT73"
                and saving_f.get("cluster_floor_lever") is True):
            wf = _wf_base(str(saving_f.get("workflow_file") or ""))
            lever = f" **OPT73** in `{wf}`" if wf else " **OPT73**"
        bottom += (
            f" The biggest credited code finding{lever} removes **~{_clock(saving)}** "
            f"of work, reducing the full wait to **~{_clock(projected)} "
            f"({wall / projected:.2f}x)**; it does not claim the queue seconds.")
    return bottom


def _commit_wall_disclosure_lines(commit_clock: dict[str, Any]) -> list[str]:
    """Render the verifier-pinned per-commit wait even when no pole resolves."""
    p50 = _num(commit_clock.get("p50_s"))
    p90 = _num(commit_clock.get("p90_s"))
    facts = [f for f in (commit_clock.get("facts") or []) if isinstance(f, dict)]

    def duration(seconds: float) -> str:
        whole = max(0, round(seconds))
        hours, rem = divmod(whole, 3600)
        minutes, secs = divmod(rem, 60)
        return (f"{hours}h {minutes:02d}m {secs:02d}s" if hours
                else f"{minutes}m {secs:02d}s")

    lines: list[str] = []
    if p50 is not None and p90 is not None:
        complete = [f for f in facts if _num(f.get("wall_s")) is not None]
        basis = (min(complete, key=lambda f: abs(
            (_num(f.get("wall_s")) or 0.0) - p50)) if complete else None)
        p4 = basis.get("projection_4x") if isinstance(basis, dict) else None
        clause = ""
        if isinstance(p4, dict):
            projected = _num(p4.get("projected_s"))
            multiple = _num(p4.get("multiple"))
            if projected is not None and multiple is not None:
                clause = (
                    " At the sampled p50 commit, a 4x speedup to its slowest job "
                    f"projects to **{duration(projected)}** (**{multiple:.2f}x**).")
                median = _num(commit_clock.get("median_projection_multiple"))
                worst = commit_clock.get("worst_commit") or {}
                worst_wall = _num(worst.get("wall_s")) if isinstance(worst, dict) else None
                worst_sha = (str(worst.get("sha") or "")[:7]
                             if isinstance(worst, dict) else "")
                worst_wf = (str(worst.get("workflow_file") or "")
                            if isinstance(worst, dict) else "")
                if median is not None:
                    clause += f" Across commits, the median projection is **{median:.2f}x**."
                if worst_wall is not None and worst_sha:
                    held = (f"; `{_wf_base(worst_wf)}` holds its slowest job"
                            if median is not None and median < multiple / 2.0 and worst_wf
                            else "")
                    clause += (
                        f" The worst sampled commit is `{worst_sha}` at "
                        f"**{duration(worst_wall)}**{held}.")
        lines.append(
            "> **Per-commit PR wait:** p50 "
            f"**{duration(p50)}**, p90 **{duration(p90)}**, from the earliest "
            "workflow run created to the last job completed across every workflow "
            "on that commit." + clause)
    partial = [f for f in facts if f.get("partial") is True]
    if partial:
        missing = sorted({str(wf) for f in partial
                          for wf in (f.get("missing_workflows") or []) if wf})
        reruns = sorted({str(wf) for f in partial
                         for wf in (f.get("rerun_workflows") or []) if wf})
        reasons = []
        if missing:
            reasons.append("missing " + ", ".join(
                f"`{_clean_label(wf)}`" for wf in missing))
        if reruns:
            reasons.append("re-run " + ", ".join(
                f"`{_clean_label(wf)}`" for wf in reruns))
        lines.append(
            f"> {len(partial)} sampled commit(s) were partial"
            + (f" ({'; '.join(reasons)})" if reasons else "")
            + "; their observed spans were excluded from these percentiles.")
    if commit_clock.get("representative") is False and facts:
        complete_count = sum(_num(f.get("wall_s")) is not None for f in facts)
        lines.append(
            f"> **Typical wait withheld:** {complete_count} of {len(facts)} sampled "
            "commits were complete. Because the complete subset is a minority, it "
            "is not representative enough to publish a typical per-commit wait.")
    return lines


_WORKFLOW_LANE_EVENTS = frozenset({
    "branch_protection_rule", "check_run", "check_suite", "create", "delete",
    "deployment", "deployment_status", "discussion", "discussion_comment",
    "fork", "gollum", "issue_comment", "issues", "label", "merge_group",
    "milestone", "page_build", "project", "project_card", "project_column",
    "public", "pull_request", "pull_request_review",
    "pull_request_review_comment", "pull_request_target", "push", "registry_package",
    "release", "repository_dispatch", "schedule", "status", "tag", "watch",
    "workflow_call", "workflow_dispatch", "workflow_run",
})


def _workflow_activity_line(ms: list[dict[str, Any]]) -> str:
    """Render each workflow's activity once, even when a pattern has many hits."""
    by_workflow: dict[str, list[dict[str, Any]]] = {}
    for index, finding in enumerate(ms):
        key = str(finding.get("workflow_file") or f"<unknown:{index}>")
        activity = finding.get("workflow_activity")
        if isinstance(activity, dict):
            by_workflow.setdefault(key, []).append(activity)
        else:
            by_workflow.setdefault(key, [])
    measured: list[dict[str, Any]] = []
    unknown = 0
    for activities in by_workflow.values():
        candidates = [
            activity for activity in activities
            if (isinstance(activity.get("runs_30d"), int)
                and not isinstance(activity.get("runs_30d"), bool))
        ]
        if candidates:
            measured.append(max(candidates, key=lambda a: int(a["runs_30d"])))
        else:
            unknown += 1
    if not measured:
        return "**Activity:** not measured."
    runs = sum(int(activity["runs_30d"]) for activity in measured)
    latest = max(
        (_flatten_cell(str(activity.get("last_run") or "")[:10])
         for activity in measured), default="")
    recent = f" · most recent {latest}" if latest else ""
    missing = (f" · not measured for {unknown} workflow"
               f"{'s' if unknown != 1 else ''}" if unknown else "")
    return f"**Activity:** {runs} runs in 30 days{recent}{missing}."


def _workflow_lane_line(ms: list[dict[str, Any]]) -> str | None:
    lanes = sorted({
        str(lane)
        for finding in ms for lane in (finding.get("workflow_lanes") or [])
        if str(lane) in _WORKFLOW_LANE_EVENTS
    })
    if not lanes:
        return None
    label = ", ".join(lanes).replace("_", " ")
    suffix = " lane only" if len(lanes) == 1 else " lanes"
    line = f"**Lane:** {label}{suffix}."
    if all(finding.get("non_pr_lane") is True for finding in ms):
        line = line[:-1] + "; no merge-gate wall-clock credit."
    return line


def _queue_runner_label_lines(finding: dict[str, Any]) -> list[str]:
    """Render OPT43's descriptive per-label queue/work distribution."""
    rows = [row for row in (finding.get("queue_by_runner_label") or [])
            if isinstance(row, dict) and row.get("runner_label")]
    if not rows:
        return []
    workflow = _flatten_cell(str(finding.get("workflow_file") or "unknown workflow"))
    out = [
        f"**Runner-label queue/work for `{workflow}` "
        "(one maximum per workflow run and runner label):**",
        "",
        "| Runner label | Queue runs | Queue p50 | Queue p95 | Work runs | Work p50 | Censored |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    def clock(value: object) -> str:
        number = _num(value)
        return _clock(number) if number is not None else "-"

    for row in sorted(rows, key=lambda item: str(item.get("runner_label"))):
        out.append(
            f"| `{_flatten_cell(str(row.get('runner_label') or ''))}` | "
            f"{int(_num(row.get('n')) or 0)} | "
            f"{clock(row.get('queue_p50_s'))} | "
            f"{clock(row.get('queue_p95_s'))} | "
            f"{int(_num(row.get('work_n')) or 0)} | "
            f"{clock(row.get('work_p50_s'))} | "
            f"{int(_num(row.get('censored_n')) or 0)} |"
        )
    censored = sum(int(_num(row.get("censored_n")) or 0) for row in rows)
    out += ["", "Each workflow run contributes at most one observation per label; "
            "when several jobs use that label, the table uses that run's maximum."]
    if censored:
        out.append(
            f"{censored} run-label observation{'s' if censored != 1 else ''} "
            "include a job cancelled before runner pickup; runnable-to-cancelled "
            "time is a censored lower bound on queue wait and is excluded from "
            "the exact percentiles."
        )
    return out


def _queue_runner_label_comparison_lines(finding: dict[str, Any]) -> list[str]:
    comparison = finding.get("queue_label_comparison")
    jobs = [str(job) for job in (finding.get("affected_jobs") or []) if str(job)]
    job = _flatten_cell(jobs[0] if jobs else str(finding.get("job") or "unknown job"))
    if isinstance(comparison, dict) and not comparison.get("unavailable"):
        slow = _flatten_cell(str(comparison.get("slow_label") or ""))
        lower = _flatten_cell(str(comparison.get("lower_label") or ""))
        return [
            f"**Runner-label comparison for `{job}`:** `{slow}` queued at p50 "
            f"{_clock(_num(comparison.get('slow_queue_p50_s')) or 0)}, while "
            f"`{lower}` queued at p50 "
            f"{_clock(_num(comparison.get('lower_queue_p50_s')) or 0)}. "
            "This is descriptive runner-label evidence; OPT81 separately owns same-job "
            "runner-speed comparisons.",
        ]
    return [f"**Runner-label comparison for `{job}`:** comparison unavailable."]


def _queue_wait_block(findings: list[dict[str, Any]], catalog_url: str,
                      shallow_note: str = "",
                      commit_clock: dict[str, Any] | None = None) -> list[str]:
    """Pre-start WALL-CLOCK wait (queue time). A PR waits in queue before its jobs
    start running — developer wall-clock the critical-path spine (job start → finish)
    doesn't capture, and NOT a runner-minute saving — so it gets its own section rather
    than the bill-savings appendix. Grouped by pattern; each a `<details>` with the
    worst-queued jobs ranked by P90 wait, evidence, the catalog fix recipe, and an agent
    prompt. [] when neither a queue-wait finding nor a commit queue split exists."""
    wait = [f for f in findings if _is_wait_finding(f)]
    commit_clock = commit_clock if isinstance(commit_clock, dict) else {}
    queue_p50 = _num(commit_clock.get("queue_p50_s")) or 0.0
    wall_p50 = _num(commit_clock.get("p50_s")) or 0.0
    work_p50 = max(wall_p50 - min(queue_p50, wall_p50), 0.0)
    if not wait and queue_p50 <= 0:
        return []
    dropped = sum(1 for f in findings
                  if str(f.get("pattern", "")) in _WAIT_PATTERNS and not f.get("advisory")
                  and not ((_num(f.get("wall_clock_p50_s")) or 0) > 0))
    by_pat: dict[str, list[dict[str, Any]]] = {}
    for f in wait:
        by_pat.setdefault(str(f.get("pattern", "")), []).append(f)
    groups = sorted(by_pat.items(),
                    key=lambda kv: -max((_num(m.get("wall_clock_p50_s")) or 0)
                                        for m in kv[1]))
    lines = ['<a id="pre-start-wait"></a>', "",
             "## ⏳ Pre-start wait (queue time)", ""]
    if queue_p50 > 0:
        lines += [
            "> Runner-pickup time is developer wait, separate from the work jobs perform. "
            "Usually it points to runner-pool saturation or a restrictive concurrency group. "
            "Queue findings below are ranked by savable wait (the floor-capped addressable "
            "part; each finding's evidence quotes the raw P90 queue). **Note:** for a "
            "`needs:`-gated job the *wait-to-start* is measured from when its last needed "
            "upstream job completed, so upstream run time is never counted as queue.", ""]
    else:
        lines += [
            "> Time a PR waits in queue **before its jobs start running** — developer "
            "wall-clock the critical-path spine above does **not** capture (the spine "
            "measures each job from start to finish). Usually runner-pool saturation or "
            "a restrictive concurrency group. Ranked by savable wait (the floor-capped "
            "addressable part; each finding's evidence quotes the raw P90 queue). **Note:** "
            "for a `needs:`-gated job the *wait-to-start* is measured from when its last "
            "needed upstream job completed, so upstream run time is never counted as queue.", ""]
    if queue_p50 > 0 and wall_p50 > 0:
        share = queue_p50 / wall_p50
        lines += [
            f"> Across {int(commit_clock.get('n') or 0)} sampled commits, the typical "
            f"developer wait is **{_clock(wall_p50)}**: **~{_clock(queue_p50)} waiting "
            f"for a runner** ({share:.0%}) and **~{_clock(work_p50)} of work**.",
            "",
        ]
    if shallow_note:
        lines += [f"> ⚠️ _{shallow_note}_", ""]
    if dropped:
        plural = "s" if dropped != 1 else ""
        lines += [f"> _{dropped} more queue finding{plural} ha{'ve' if dropped != 1 else 's'} "
                  "no addressable wait (queue overlaps the gate, or a job no one merge-waits "
                  "on) — kept in the findings JSON, omitted here._", ""]
    for pat, ms in groups:
        ms = sorted(ms, key=lambda m: -(_num(m.get("wall_clock_p50_s")) or 0))
        title = _flatten_cell(ms[0].get("title") or pat)
        worst = _num(ms[0].get("wall_clock_p50_s")) or 0
        n = len(ms)
        wfs = len({m.get("workflow_file", "") for m in ms if m.get("workflow_file")})
        occ = f"{n} across {wfs} wf" if wfs else f"{n} occurrence"
        url = _catalog_anchor(catalog_url, ms)
        ev = next((str(m.get("evidence")).strip() for m in ms if m.get("evidence")), "")
        locs = ", ".join(_occ_loc(m) for m in ms[:8])
        if len(ms) > 8:
            locs += f", +{len(ms) - 8} more"
        lines += ["<details>",
                  f"<summary><strong>{pat} - {title}</strong> · worst savable wait "
                  f"{_clock(worst)} · {_sev_of(ms)} · {occ}</summary>", "",
                  f"**Where:** {locs}"]
        lines.append(_workflow_activity_line(ms))
        lane_line = _workflow_lane_line(ms)
        if lane_line:
            lines.append(lane_line)
        if ev:
            lines.append(f"**Evidence:** {_flatten_cell(ev)}")
        by_workflow: dict[str, list[dict[str, Any]]] = {}
        for member in ms:
            if member.get("queue_by_runner_label"):
                by_workflow.setdefault(str(member.get("workflow_file") or ""), []).append(member)
        for workflow_members in by_workflow.values():
            label_lines = _queue_runner_label_lines(workflow_members[0])
            if label_lines:
                lines += ["", *label_lines]
            for member in workflow_members:
                lines += ["", *_queue_runner_label_comparison_lines(member)]
        lines += [f"**Catalog (background + fix recipe):** {url}", "",
                  *_hygiene_prompt(pat, title, ms, url, wait=True), "", "</details>", ""]
    return lines



_OPT81_DISCLOSURE = (
    "The publisher of this skill sells CI runners. This finding compares your own "
    "runs on runner classes you already use (A1), or names a class of lever and asks "
    "you to benchmark before believing any number (A2); it never prices a runner.")
_OPT81_PRICED_DISCLOSURE = _OPT81_DISCLOSURE.replace(
    "it never prices a runner.",
    "prices use published GitHub rates for the verified runner SKUs.")
_OPT81_PRICED_MINUTE_EFFECT = (
    "the billed-minute distributions are shown with their separate runner rates")
_OPT81_DOWNSIZE_SAME_SPEED = (
    "same speed on a smaller runner size: about the same runner-minutes, billed at "
    "the smaller size's lower rate")
_OPT81_DOWNSIZE_COST_EFFECT = (
    "runner-cost saving: unsized (ci-speedup does not price runners; the smaller size "
    "bills at a lower per-minute rate)")
_OPT81_RUNNER_MIN_UNKNOWN = (
    "unknown: a different runner class bills differently and this audit carries no "
    "rate table")
_OPT81_A2_OPTION_LARGER_PARTS = (
    "Option 1, a larger GitHub-hosted runner (same vendor):",
    "an organisation admin creates the larger runner first (this needs a paid "
    "GitHub plan, and larger runners are billed per minute even where standard "
    "runners are free; on macOS the larger sizes are GitHub-defined labels such as "
    "`macos-14-xlarge`). Then change only the job's `runs-on` to that runner's name "
    "on a branch and run the benchmark there. A runner name the organisation "
    "chooses cannot be classified by size by this audit unless it follows GitHub's "
    "`<image>-<N>core(s)` naming.")
_OPT81_A2_OPTION_STARSLING_PARTS = (
    "Option 2, StarSling runners:",
    "the benchmark can only be run after installing the StarSling GitHub app on the "
    "repository; the audit has no StarSling measurement for this job.")
_OPT81_A2_OPTION_LARGER = " ".join(_OPT81_A2_OPTION_LARGER_PARTS)
_OPT81_A2_OPTION_STARSLING = " ".join(_OPT81_A2_OPTION_STARSLING_PARTS)
_OPT81_A2_LOG_CHECKED = "no log-level lever matched this pole's log"
_OPT81_A2_HELD_NO_LOG = ("advisory held back: this pole's log was not read, so the "
                         "log-level check did not run")
_OPT81_A2_HELD_UNROUTED = ("advisory held back: its pole is not one of the long poles "
                           "this report renders")
_OPT81_A2_BENCHMARK = (
    "Benchmark required: run the job on the candidate runner beside its current label "
    "for several runs on a branch, compare the medians, and switch only if the "
    "measured result says so. This audit attaches no number to either option.")


def _opt81_half(f: dict[str, Any]) -> str:
    fr = f.get("faster_runner") if isinstance(f.get("faster_runner"), dict) else {}
    return str(fr.get("half") or "")


def _opt81_findings(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [f for f in findings if str(f.get("pattern", "")) == "OPT81"
            and _opt81_half(f) in ("A1", "A2") and not f.get("_bmf_held_back")]


def _opt81_for_pole(pole: dict[str, Any],
                    findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The OPT81 findings whose job IS this pole (same workflow file; the job or
    check name exact, or the unexpanded matrix base of this pole's leg)."""
    targets = [t for t in (str(pole.get("check", "")), str(pole.get("job", ""))) if t]
    pole_wf = str(pole.get("workflow_file") or "")
    out = []
    for f in _opt81_findings(findings):
        if not pole_wf or _wf_conflict(pole_wf, str(f.get("workflow_file") or "")):
            continue
        jobs = [str(j) for j in (f.get("affected_jobs") or []) if str(j)]
        if any(j == t or _matrix_base(t) == j or _matrix_base(j) == t
               for j in jobs for t in targets):
            out.append(f)
    return out


def _opt81_holding_leaf(leaf: "dict[str, Any] | None",
                        offcat_leaf: "dict[str, Any] | None") -> "dict[str, Any] | None":
    """The log leaf that holds the A2 advisory back, if any. A leaf demoted
    off-category (issue #16) still matched the pole's own log, so it is a
    cheaper lever than a different or larger runner class even though it is not
    the dominant work."""
    return _catalog_leaf(leaf if leaf is not None else offcat_leaf)


def _opt81_leaf_name(leaf: dict[str, Any]) -> str:
    """A matched log leaf's name, for the advisory's held-back note."""
    return str(leaf.get("fix_key") or leaf.get("kind") or leaf.get("pattern")
               or "a log-level lever")


def _opt81_evidence(f: dict[str, Any]) -> str:
    """The finding's evidence without its trailing disclosure: every card and
    prompt states the disclosure once, on its own line, so it is not repeated."""
    text = str(f.get("evidence") or "").replace(_OPT81_DISCLOSURE, "").strip()
    if f.get("_runner_move_quote") is not None:
        text = text.replace(_OPT81_RUNNER_MIN_UNKNOWN, _OPT81_PRICED_MINUTE_EFFECT)
    return _fence_safe(text)


def _opt81_levers_checked(fr: dict[str, Any]) -> list[tuple[str, str]]:
    """The finding's stamped `cheaper_levers_checked`, rendered literally: each
    lever (with the patterns it examined) and its outcome. The log-level entry is
    stamped as pending because that sub-gate runs at render time; a full A2 card
    renders only after it passed, so it reads as passed here, and it is added when
    the engine did not stamp it, because the card always ran it."""
    out: list[tuple[str, str]] = []
    saw_log = False
    for c in fr.get("cheaper_levers_checked") or []:
        if not isinstance(c, dict):
            continue
        lever = _flatten_cell(str(c.get("lever") or ""))
        pats = [str(x) for x in (c.get("patterns") or []) if str(x) and str(x) not in lever]
        if pats:
            lever += f" ({', '.join(pats)})"
        why = _flatten_cell(str(c.get("why") or ""))
        if lever.lower().startswith("log-level"):
            saw_log, why = True, _OPT81_A2_LOG_CHECKED
        out.append((lever, why))
    if not saw_log:
        out.append(("log-level leaves", _OPT81_A2_LOG_CHECKED))
    return out


def _opt81_starsling_can_run(fr: dict[str, Any]) -> bool:
    """False when the collector stamped that StarSling has no runner for this job
    (Windows, macOS, ARM, or a personal account). Older documents carry no stamp."""
    return fr.get("starsling_can_run") is not False


def _opt81_prompt(f: dict[str, Any], url: str,
                  held_back_by: str | None = None) -> list[str]:
    if held_back_by in {"test-loop-serial", "pytest-no-xdist"}:
        return ["A bigger runner will not help a sequential step: it runs on one core; "
                "run the work in parallel first. Measure the safe worker count with "
                f"[OPT88]({url}#opt88--test-concurrency-is-a-guess-not-a-measurement)."]
    half = _opt81_half(f)
    fr = f["faster_runner"]
    job = str(fr.get("job") or "")
    wf = _wf_base(str(f.get("workflow_file") or ""))
    if half == "A1":
        pattern = (f"Pattern: OPT81 - {_flatten_cell(str(f.get('title') or 'OPT81'))}"
                   " (measured).")
    else:
        pattern = ("Pattern: OPT81 (advisory) - a different or larger runner class is "
                   "the last lever this audit can name; benchmark required.")
    body = ["ci-speedup measured the pattern below but does NOT prescribe the fix -",
            "investigate it in the repo and apply a safe change.", "",
            pattern,
            f"Where: {wf} ({job}).",
            f"What ci-speedup saw: {_opt81_evidence(f)}"]
    body += ["", _MACHINE_RUNNER_MINUTE_LINE]
    if half == "A1" and fr.get("kind") == "opt81_downsize":
        body += ["", "Do: downsize only the ordinary routes for this job to the "
                 "smaller label already measured here, keeping every step and all "
                 "work coverage. Retain pinned, frozen, compatibility and release "
                 "routes on their required runner. Before switching, verify memory "
                 "headroom, reliability and latency on the same workload."]
    elif half == "A1":
        body += ["", "Do: find out why some runs of this job use the slower label (a fork "
                 "pull request, an event or a matrix condition can select it on "
                 "purpose); if nothing requires it, move the job to the faster label it "
                 "already uses, keeping every step it runs today. Check the cost with "
                 "whoever pays for CI first: the two classes bill differently. If this "
                 "is a matrix whose legs differ in more than their runner (an include: "
                 "leg, a tool version), the gap is not the runner's alone."]
    else:
        names = "; ".join(lv for lv, _why in _opt81_levers_checked(fr))
        body += ["", "This is the last option the audit can name for this job: none of "
                 f"the cheaper levers it checks for fired here ({names}). Before "
                 "benchmarking a different or larger runner class, check whether the dominant step can be "
                 "cached or split; this audit did not prove it cannot.",
                 _OPT81_A2_OPTION_LARGER,
                 *([_OPT81_A2_OPTION_STARSLING] if _opt81_starsling_can_run(fr) else []),
                 _OPT81_A2_BENCHMARK]
    priced = f.get("_runner_move_quote")
    disclosure = _OPT81_DISCLOSURE
    if priced is not None:
        from runner_pricing import move_cost_lines

        body += ["", *move_cost_lines(priced)]
        disclosure = _OPT81_PRICED_DISCLOSURE
    body += ["", "Read the catalog entry (background, fix recipe, and guardrail):",
             f"  {url}", "", *_NO_WEAKENING_LINES, "", *_VERIFICATION_BAR_LINES,
             "", disclosure]
    return ["#### 🤖 Prompt for your coding agent", "", "```text",
            *[_fence_safe(l) for l in body], "```"]


def _opt81_card(f: dict[str, Any], catalog_url: str,
                held_back_by: str | None = None, *, log_read: bool = True,
                unrouted: bool = False) -> list[str]:
    """One OPT81 finding as an anchored card. An A2 advisory renders in full only
    after its render-time log-level sub-gate PASSED; otherwise it is a one-line
    held-back note that still carries the disclosure:
    - `held_back_by` (a matched log-leaf kind): a cheaper lever matched the pole's
      own log, so a different or larger runner class is not the next move;
    - `log_read=False`: the pole's log was not read, so the check could not run
      (fail closed, never as if it had passed);
    - `unrouted=True`: its pole is not a rendered long pole, so there is no log
      check and no pole section to anchor the advisory to."""
    half = _opt81_half(f)
    fr = f["faster_runner"]
    priced = f.get("_runner_move_quote")
    disclosure = _OPT81_PRICED_DISCLOSURE if priced is not None else _OPT81_DISCLOSURE
    fid = re.sub(r"[^A-Za-z0-9_.:-]+", "_", str(f.get("id") or "x"))
    anchor = f'<a id="opt81-{fid}"></a>'
    title = _flatten_cell(str(f.get("title") or "OPT81"))
    url = f"{catalog_url}#{f.get('fix_recipe_anchor')}" if f.get(
        "fix_recipe_anchor") else catalog_url
    job = _flatten_cell(str(fr.get("job") or ""))
    if half == "A2" and held_back_by:
        if held_back_by in {"test-loop-serial", "pytest-no-xdist"}:
            reason = " ".join(_opt81_prompt(f, catalog_url, held_back_by))
            return [anchor, "",
                    f"**🏎️ OPT81 runner-class advisory held back** for `{job}`: "
                    f"{reason}", "", f"_{disclosure}_", ""]
        return [anchor, "",
                f"**🏎️ OPT81 runner-class advisory held back** for `{job}`: a log-level "
                f"lever (`{_flatten_cell(held_back_by)}`) matched this pole's own log, "
                "and acting on it is cheaper than a different or larger runner class. "
                "Act on that first.",
                "", f"_{disclosure}_", ""]
    if half == "A2" and (unrouted or not log_read):
        why = _OPT81_A2_HELD_UNROUTED if unrouted else _OPT81_A2_HELD_NO_LOG
        return [anchor, "", f"**🏎️ OPT81 for `{job}`:** runner-class {why}.",
                "", f"_{disclosure}_", ""]
    out = [anchor, ""]
    if half == "A1":
        out += [f"**🏎️ OPT81 · {title}** - measured from runs this repository already "
                "made", ""]
        if fr.get("kind") == "opt81_downsize":
            large, small = fr.get("large") or {}, fr.get("small") or {}
            out += [f"- **Finding:** {_OPT81_DOWNSIZE_SAME_SPEED}.",
                    f"- **Measured:** `{job}` ran {large.get('n')} time(s) on "
                    f"`{_flatten_cell(str(large.get('label')))}` at p50 "
                    f"{_num(large.get('p50_s')) or 0:.0f}s and {small.get('n')} "
                    f"time(s) on the smaller `{_flatten_cell(str(small.get('label')))}` "
                    f"at p50 {_num(small.get('p50_s')) or 0:.0f}s, with the same "
                    "steps on both.",
                    f"- **Runner-cost effect:** {_OPT81_DOWNSIZE_COST_EFFECT}.",
                    "- **Merge wait:** not credited; no wall-clock credit for a "
                    "same-speed downsize.",
                    "- **Guardrail:** downsize only ordinary routes; retain pinned, "
                    "frozen, compatibility and release routes, and verify memory, "
                    "reliability, work coverage and latency."]
        else:
            s, q = fr.get("slow") or {}, fr.get("fast") or {}
            out += [f"- **Measured:** `{job}` ran {s.get('n')} time(s) on "
                    f"`{_flatten_cell(str(s.get('label')))}` at p50 "
                    f"{_num(s.get('p50_s')) or 0:.0f}s and {q.get('n')} time(s) on "
                    f"`{_flatten_cell(str(q.get('label')))}` at p50 "
                    f"{_num(q.get('p50_s')) or 0:.0f}s, with the same steps on both: "
                    f"{_num(fr.get('gap_s')) or 0:.0f}s faster at the median on "
                    f"`{_flatten_cell(str(q.get('label')))}`.",
                    "- **Runner-minute effect:** "
                    f"{_OPT81_PRICED_MINUTE_EFFECT if priced else _OPT81_RUNNER_MIN_UNKNOWN}."]
            if priced is not None:
                from runner_pricing import move_cost_lines

                out.extend(f"- {line}" for line in move_cost_lines(priced))
            wc = _num(f.get("wall_clock_p50_s")) or 0.0
            if wc > 0:
                out.append(f"- **Merge wait:** this job is on the merge-gating path; the "
                           f"credited wall-clock is {_clock(wc)} after the critical-path "
                           "floors.")
            else:
                derivation = [d for d in (f.get("wall_clock_derivation") or [])
                              if isinstance(d, dict) and d.get("reason")]
                why = (str(derivation[-1]["reason"]) if derivation
                       else str(fr.get("credit_reason") or ""))
                why = re.sub(r";\s*runner-minute \(bill\) saving only\s*$", "", why)
                out.append(f"- **Merge wait:** not credited ({_flatten_cell(why)}).")
    else:
        out += ["**🏎️ OPT81 · a different or larger runner class, the last lever this "
                "audit can name for this pole** - advisory, benchmark required, no "
                "number attached", ""]
        out += [f"- **What ci-speedup saw:** {_flatten_cell(_opt81_evidence(f))}"]
        out.append("- **Cheaper levers checked (none fired):** " + "; ".join(
            f"{lv}: {why}" for lv, why in _opt81_levers_checked(fr)) + ".")
        lead1, rest1 = _OPT81_A2_OPTION_LARGER_PARTS
        lead2, rest2 = _OPT81_A2_OPTION_STARSLING_PARTS
        out += [f"- **{lead1}** {rest1}",
                *([f"- **{lead2}** {rest2}"] if _opt81_starsling_can_run(fr) else []),
                f"- {_OPT81_A2_BENCHMARK}"]
        if f.get("guardrail"):
            out.append(f"- **Guardrail:** {_flatten_cell(str(f['guardrail']))}")
        if f.get("rollout"):
            out.append(f"- **Rollout:** {_flatten_cell(str(f['rollout']))}")
    out += [f"- **Catalog (background + fix recipe):** {url}", "",
            f"_{disclosure}_", "", *_opt81_prompt(f, url), ""]
    return out


def _opt81_unrouted_block(findings: list[dict[str, Any]], catalog_url: str) -> list[str]:
    """OPT81 findings whose job is not a rendered pole. Their own section, so a
    measured runner-class gap is never dropped and never dressed as hygiene. An
    A2 advisory here is only a held-back line: the render-time log-level check
    needs the pole's drilled log, and there is no pole section to anchor it."""
    if not findings:
        return []
    out = ['<a id="runner-class"></a>', "",
           "## 🏎️ Runner class comparisons", "",
           "> OPT81 findings whose job is not one of the long poles above: a "
           "comparison measured from runs this repository already made, or a "
           "runner-class advisory held back. Not part of any total above.", ""]
    for f in findings:
        out += _opt81_card(f, catalog_url, unrouted=True)
    return out


_OPT83_SIZING_LABEL = ("an UPPER BOUND, not a forecast: it assumes each step keeps "
                       "its solo speed while they share one runner, and CPU, memory "
                       "or disk contention can erase it. Not credited, and not in "
                       "any total")
_OPT83_RAIL = (
    "Use a `parallel:` group, where a failing step fails the job at the group's "
    "end, rather than bare `background: true`, unless every background step is "
    "covered by a `wait` or `wait-all` and none sets `continue-on-error`. Never "
    "`cancel:` a step that does real verification. Never drop, narrow or skip a "
    "step to make the group fit")
_OPT83_RUNNER_CAVEAT = (
    "GitHub-hosted runners support `parallel:`. On self-hosted runners, run "
    "actions/runner 2.336.0 or later: its release notes list background steps in "
    "2.335.0 and, in 2.336.0, a fix that stops a cancelled background step from "
    "affecting the job result. It is documented for github.com and GitHub "
    "Enterprise Cloud, not GitHub Enterprise Server")
_OPT83_BENCHMARK = (
    "Benchmark first: on a branch, rewrite only these steps as one `parallel:` "
    "group, compare the job's wall time over the next sampled runs against the "
    "serial form, and keep the change only if the measured gain holds")
_OPT83_SUMMARY = "uncredited, benchmark first"


def _opt83_findings(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [f for f in findings if str(f.get("pattern", "")) == "OPT83"
            and isinstance(f.get("independent_steps"), dict)
            and not f.get("_bmf_held_back")]


def _opt83_for_pole(pole: dict[str, Any],
                    findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The OPT83 findings whose job IS this pole: same workflow file and the
    pole's own job (OPT83 is stamped from that pole, so the join is exact)."""
    pole_wf = str(pole.get("workflow_file") or "")
    job = str(pole.get("job") or "")
    if not pole_wf or not job:
        return []
    return [f for f in _opt83_findings(findings)
            if _wf_base(str(f.get("workflow_file") or "")) == _wf_base(pole_wf)
            and str(f["independent_steps"].get("job") or "") == job]


def _opt83_prompt(f: dict[str, Any], url: str) -> list[str]:
    st = f["independent_steps"]
    wf = _wf_base(str(f.get("workflow_file") or ""))
    job = str(st.get("job") or "")
    steps = [s for s in st.get("steps") or [] if isinstance(s, dict)]
    names = ", ".join(f"`{s.get('step')}`" for s in steps)
    ceiling = _num(st.get("ceiling_s")) or 0.0
    if st.get("kind") == "opt83_separate_jobs":
        effect = f.get("runner_minute_effect") or {}
        added = _num(effect.get("runner_min_per_run")) or 0.0
        moved = _flatten_cell(str(st.get("moved_step") or ""))
        body = ["ci-speedup measured the pattern below but does NOT prescribe the fix -",
                "investigate it in the repo and apply a safe change.", "",
                f"Where: {wf} (job `{job}`, YAML job `{st.get('yaml_job')}`).",
                f"What ci-speedup saw: {_flatten_cell(str(f.get('evidence') or ''))}", "",
                f"Move `{moved}` unchanged into its own sibling job so it runs beside "
                "the remaining work. Keep every setup and verification command.",
                "Add one final aggregator job with `if: always()` and `needs:` on every "
                "sibling. It must fail unless every upstream `result` is `success`, and "
                "it must keep the required check name that branch protection expects.",
                "", *_SPLIT_JOB_CHECKLIST, "",
                f"Merge-wait reduction (re-derived from measured p50s): up to "
                f"{ceiling:.0f}s; the aggregator job's own pickup comes off it. "
                f"Runner-minute effect: added cost, at least +{added:.2f} runner-min "
                "per run (duplicated-setup floor; the aggregator job and per-job "
                "minute rounding add more), with one additional concurrent runner.",
                "Roll out on the same commits and keep the split only if the measured "
                "wall-clock gain holds and the added runner cost is accepted.", "",
                "Read the catalog entry (background, fix recipe, and guardrail):",
                f"  {url}", "", *_NO_WEAKENING_LINES, "", *_VERIFICATION_BAR_LINES]
        return ["#### 🤖 Prompt for your coding agent (OPT83)", "", "```text",
                *[_fence_safe(line) for line in body], "```"]
    body = ["ci-speedup measured the pattern below but does NOT prescribe the fix -",
            "investigate it in the repo and apply a safe change.", "",
            f"Pattern: OPT83 - {_flatten_cell(str(f.get('title') or 'OPT83'))} "
            f"({_OPT83_SUMMARY}).",
            f"Where: {wf} (job `{job}`, YAML job `{st.get('yaml_job')}`).",
            f"What ci-speedup saw: {_flatten_cell(str(f.get('evidence') or ''))}",
            "",
            "FIRST, re-check independence in the workflow and the scripts each step "
            "runs (the audit read only the YAML):",
            f"- no step among {names} reads another's `steps.<id>.outputs`, or what "
            "another writes to GITHUB_ENV, GITHUB_OUTPUT or GITHUB_PATH (inside a "
            "group, outputs are visible only after the group ends; assume the same "
            "of the environment and path);",
            "- no two of them write the same files, cache, lockfile, coverage or "
            "build-output directory, and none reads a file another one writes;",
            "- no two of them use the same service container, port, database or "
            "Docker image;",
            "- none publishes, deploys or uploads, or relies on another having "
            "succeeded first; inside a group the default `if: success()` ordering "
            "between them is gone;",
            "- the runner has the CPU and memory to run them all at once (a step "
            "that already uses every core gains nothing by sharing them).",
            "If any of these fails, stop and say which.",
            "",
            f"{_OPT83_BENCHMARK}. The audit's {ceiling:.0f}s is {_OPT83_SIZING_LABEL}.",
            "",
            "The change: move exactly these steps, unchanged and in the same order, "
            "into one `parallel:` group in the job, keeping every step before and "
            "after it where it is. Each step keeps its own log.",
            f"{_OPT83_RAIL}.",
            f"Runner: {_OPT83_RUNNER_CAVEAT}.",
            "",
            "Read the catalog entry (background, fix recipe, and guardrail):",
            f"  {url}", "", *_NO_WEAKENING_LINES, "", *_VERIFICATION_BAR_LINES]
    return ["#### 🤖 Prompt for your coding agent (OPT83)", "", "```text",
            *[_fence_safe(l) for l in body], "```"]


def _opt83_card(f: dict[str, Any], catalog_url: str) -> list[str]:
    """One OPT83 finding as an anchored card: the candidate steps, why they look
    independent, the labelled upper bound, the rail, the runner caveat, and its
    own prompt. No other duration renders here."""
    st = f["independent_steps"]
    fid = re.sub(r"[^A-Za-z0-9_.:-]+", "_", str(f.get("id") or "x"))
    title = _flatten_cell(str(f.get("title") or "OPT83"))
    url = f"{catalog_url}#{f.get('fix_recipe_anchor')}" if f.get(
        "fix_recipe_anchor") else catalog_url
    job = _flatten_cell(str(st.get("job") or ""))
    wf = _wf_base(str(f.get("workflow_file") or ""))
    steps = [s for s in st.get("steps") or [] if isinstance(s, dict)]
    listing = " · ".join(f"`{_flatten_cell(str(s.get('step')))}` "
                         f"{_num(s.get('p50_s')) or 0:.0f}s" for s in steps)
    ceiling = _num(st.get("ceiling_s")) or 0.0
    if st.get("kind") == "opt83_database_overlap":
        recipe = {
            "compose": ("Start the service before install with `docker compose up -d <db>`. "
                        "Run `docker compose up --wait <db>` after install and before tests. "
                        "`--wait` waits for health only when the service has a health check: "
                        "if it has none, add a `healthcheck` that probes the database "
                        "(for example `pg_isready`), or keep a bounded readiness probe "
                        "after the wait. Moving it to job-level `services:` with equivalent "
                        "settings and a health check is the alternative."),
            "docker": ("Move the detached database start before install. "
                       "Keep a bounded health check immediately before tests. "
                       "Moving it to job-level `services:` with equivalent settings and a "
                       "health check is the alternative."),
            "action": ("Check whether the database can use job-level `services:` with "
                       "equivalent settings, or start it detached before install and "
                       "wait for health immediately before tests."),
        }.get(st.get("source"), "")
        prompt = [
            "ci-speedup measured the pattern below but does NOT prescribe the fix -",
            "investigate it in the repo and apply a safe change.", "",
            "Re-check that dependency installation and database startup are independent.",
            "Read the workflow and install lifecycle hooks for outputs, files or mounts "
            "used by the database, and for install hooks that use the database.",
            recipe, "Keep the same tests and fail the job if the database is unhealthy.",
            "Compare the wait step and total job time over the same commits.",
            f"Read the pattern and its guardrails at {url}.",
            "", *_NO_WEAKENING_LINES, "", *_VERIFICATION_BAR_LINES,
        ]
        return [
            f'<a id="opt83-{fid}"></a>', "",
            f"**🔀 OPT83 · {title}** - risk **MEDIUM** · {_OPT83_SUMMARY}", "",
            f"- **Where:** `{wf}` ▸ `{job}`",
            f"- **Steps that run one after another** (workflow order, p50): {listing}",
            f"- **Overlap ceiling:** up to {ceiling:g}s (the lesser of measured install and database time).",
            "- **Runner-minute effect:** unsized (same-runner overlap has not been benchmarked).",
            f"- **Catalog (background + fix recipe):** {url}", "",
            "#### 🤖 Prompt for your coding agent (OPT83)", "", "```text",
            *[_fence_safe(line) for line in prompt], "```", "",
        ]
    if st.get("kind") == "opt83_separate_jobs":
        setup = _num(st.get("setup_s")) or 0.0
        moved = _flatten_cell(str(st.get("moved_step") or ""))
        effect = f.get("runner_minute_effect") or {}
        added = _num(effect.get("runner_min_per_run")) or 0.0
        out = [f'<a id="opt83-{fid}"></a>', "",
               f"**🔀 OPT83 · {title}** - risk **{_flatten_cell(str(f.get('risk') or 'MEDIUM'))}**",
               "", f"- **Where:** `{wf}` ▸ `{job}`",
               f"- **Steps that run one after another** (workflow order, p50): {listing}",
               f"- **Change:** move `{moved}` unchanged to one sibling job and run it "
               "beside the remaining work; add an `always()` aggregator that requires "
               "every upstream result to be `success` and keeps the required check name.",
               f"- **Merge-wait reduction (re-derived from measured p50s):** up to "
               f"{ceiling:.0f}s (serial candidate sum minus the slower of the remaining "
               f"job and the moved step plus {setup:.0f}s measured setup; the "
               "aggregator job's own pickup comes off it).",
               f"- **Runner-minute effect:** added cost, at least +{added:.2f} "
               "runner-min per run (duplicated-setup floor; the aggregator job and "
               "per-job minute rounding add more); one additional concurrent runner."]
        if f.get("guardrail"):
            out.append(f"- **Guardrail:** {_flatten_cell(str(f['guardrail']))}")
        if f.get("rollout"):
            out.append(f"- **Rollout:** {_flatten_cell(str(f['rollout']))}")
        out += [f"- **Catalog (background + fix recipe):** {url}", "",
                *_opt83_prompt(f, url), ""]
        return out
    out = [f'<a id="opt83-{fid}"></a>', "",
           f"**🔀 OPT83 · {title}** - risk **{_flatten_cell(str(f.get('risk') or 'MEDIUM'))}**"
           f" · {_OPT83_SUMMARY}", "",
           f"- **Where:** `{wf}` ▸ `{job}`",
           f"- **Steps that run one after another** (workflow order, p50): {listing}",
           "- **Why they look independent** (read from the workflow file, never from "
           "the timings): no step reads another's `steps.<id>.outputs`; none writes "
           "GITHUB_ENV, GITHUB_OUTPUT or GITHUB_PATH for a later one; no two share a "
           "cache, an artifact, a build tree or a service container, or runs the "
           "same Cargo, Maven, Gradle, .NET, sbt, Swift, Mix or Xcode build or "
           "coverage tool in one folder; none installs dependencies; none "
           "publishes, deploys or uploads; no step up to "
           "the last of them runs Docker, Podman or Compose, and none before them "
           "runs in the background; none changes directory, runs a "
           "`${{ }}` expression or carries a step-level `if:`; none is allowed to fail "
           "(`continue-on-error`); none is an action.",
           f"- **SIZING:** up to {ceiling:.0f}s sooner (the steps' p50s summed, minus "
           f"the slowest) - {_OPT83_SIZING_LABEL}.",
           f"- **{_OPT83_BENCHMARK}.**",
           f"- **Rail:** {_OPT83_RAIL}."]
    if f.get("guardrail"):
        out.append(f"- **Guardrail:** {_flatten_cell(str(f['guardrail']))}")
    if f.get("rollout"):
        out.append(f"- **Rollout:** {_flatten_cell(str(f['rollout']))}")
    out += [f"- **Runner:** {_OPT83_RUNNER_CAVEAT}.",
            f"- **Catalog (background + fix recipe):** {url}", "",
            *_opt83_prompt(f, url), ""]
    return out


def _opt83_unrouted_block(findings: list[dict[str, Any]], catalog_url: str) -> list[str]:
    """OPT83 findings whose pole is not one of the rendered long poles: their own
    section, so a finding is never dropped and never dressed as hygiene."""
    if not findings:
        return []
    out = ['<a id="parallel-steps"></a>', "",
           "## 🔀 Independent steps on other long poles", "",
           "> OPT83 findings on a drilled long pole that is not rendered above. "
           "Uncredited, benchmark first, and not part of any total.", ""]
    for f in findings:
        out += _opt83_card(f, catalog_url)
    return out


_OPT84_SIZING_LABEL = (
    "a CEILING, not a forecast: the step's own measured p50 is the most the swap "
    "can remove; the published speedup range is the catalog's, not this repo's "
    "number. Not credited, and not in any total")
_OPT84_RAIL = (
    "Every rule, plugin, file set and check stays: never drop, narrow or disable "
    "one to make the swap fit, and never replace a `tsc` type-check with a tool "
    "that only strips types; when the target lacks something the repo relies on, "
    "run both tools rather than dropping it")
_OPT84_BENCHMARK = (
    "Benchmark first: give the target the repo's migrated config (per its migration "
    "guide where it has one; until then the target command below runs the tool's "
    "defaults), then time "
    "both tools on the same commit and the same runner class, checking the same files "
    "with equivalent rules, before claiming a number; if the swap reformats files, "
    "ship the recipe and the bulk reformat as separate commits")
_OPT84_SPLIT_UNKNOWN = (
    "The tools share one step, so how the ceiling splits between them is unknown "
    "until measured")
_OPT84_TS6_ALIAS = (
    "A type-aware ESLint config in this repo calls the TypeScript compiler API, which "
    "TypeScript 7.0 does not ship: keep the `@typescript/typescript6` alias beside "
    "it for those tools")
_OPT84_SUMMARY = "uncredited, benchmark first"
_OPT84_INSTALL_RECIPE = (
    "Install swap, side by side: on the same commit and runner class, install once "
    "with the current package manager and once with `bun install` (set up with "
    "`oven-sh/setup-bun` at a pinned `bun-version`, 1.2 or later for the text "
    "`bun.lock`), each into a fresh `node_modules` (every workspace package's "
    "too), and run the test suite against each install, in whichever job runs it; "
    "keep the old lockfile until both pass. Before the old installer goes, list "
    "what else still uses it (`actions/setup-node` `cache:`, `pnpm/action-setup`, "
    "other workflows, the `packageManager` field, Dockerfiles and deploy settings, "
    "the dependency-update bot) and move each one; then commit `bun.lock` with the "
    "`package.json` changes the migration made, switch CI to `bun ci`, and delete "
    "the old lockfile in its own commit")
_OPT84_TEST_RECIPE = (
    "Test runner swap, side by side: Bun changes the runtime under test. Keep the "
    "existing Vitest or Jest imports where Bun supports them. Run both runners on "
    "the same commits and compare file counts, test counts, skips and failures "
    "before removing the old runner. Check mocking and hoisting, fake timers, "
    "snapshots, DOM environments, setupFiles, workspace projects and coverage "
    "output. Keep incompatible files on the old runner in their own step until "
    "they match. If files share module state, reset state after every file and "
    "randomize file order to surface leaks (OPT78)")
_OPT84_TEST_REPLACEMENT = "changes both the runner and the runtime under test"
_OPT84_TEST_FAILURE_CLASSES = (
    "Side-by-side failures: classify each failure that differs between the two "
    "runners as (a) a runner incompatibility (an API, mock, environment or setup "
    "the new runner handles differently), kept on the old runner in its own step "
    "until it matches, or (b) a real leak or an order dependency that the faster "
    "runner or the random order exposes (a test that asserts state before an "
    "earlier test's request has arrived, or module state shared between files). "
    "Fix (b) in the test, never by retries, longer timeouts or skips")
_OPT84_OXLINT_RECIPE = (
    "Lint swap, side by side: `bun lint` reads the existing `.oxlintrc.json`, its "
    "`jsPlugins` and the inline suppressions. In a scratch copy of the tree, strip "
    "every inline suppression, run oxlint and `bun lint --no-script` there with the "
    "same flags, and diff the two problem sets by file, line and rule, not only "
    "their counts; settle every problem only one linter reports before oxlint "
    "goes. Keep `--deny-warnings` or `--max-warnings` the same on both sides, and "
    "run `bun lint --no-script --doctor` to list the configured rules Bun does not run")
_OPT84_BUN_ROWS = frozenset({"oxlint", "test"})
_OPT84_PRERELEASE_RAIL = (
    "Pre-release Bun: if the Bun feature this swap needs exists only in a "
    "pre-release build, pin that exact version (never a moving canary tag) for "
    "the steps that use it, keep installs and builds on the stable release, and "
    "record the files to delete (the pin and the setup it added) when a stable "
    "release catches up")
_OPT84_REPLACEMENT = "is the native replacement"
_OPT84_DOCS_URLS: dict[str, str] = {
    "prettier": "https://oxc.rs/docs/guide/usage/formatter.html",
    "eslint": "https://oxc.rs/docs/guide/usage/linter.html",
    "tsc": "https://devblogs.microsoft.com/typescript/announcing-typescript-7-0/",
    "install": "https://bun.com/docs/pm/cli/install",
    "test": "https://bun.com/docs/test",
    "oxlint": "https://bun.com/docs/lint",
}
_OPT84_MIGRATION_DOCS_URLS: dict[str, "str | None"] = {
    "prettier": "https://oxc.rs/docs/guide/usage/formatter/migrate-from-prettier.html",
    "eslint": "https://oxc.rs/docs/guide/usage/linter/migrate-from-eslint.html",
    "tsc": None,
    "install": "https://bun.com/docs/pm/lockfile",
    "test": "https://bun.com/docs/guides/test/migrate-from-jest",
    "oxlint": "https://bun.com/guides/lint/migrate-from-oxlint",
}
_OPT84_SOURCE_NAME = {"prettier": "Prettier", "eslint": "ESLint", "tsc": "tsc",
                      "install": "npm / pnpm / Yarn install", "test": "Vitest / Jest",
                      "oxlint": "oxlint"}
_OPT84_TARGET_NAME = {"prettier": "oxfmt", "eslint": "oxlint",
                      "tsc": "TypeScript 7 (`typescript@^7`)",
                      "install": "`bun install`", "test": "`bun test`",
                      "oxlint": "`bun lint`"}
_OPT84_UNRANGED_ROWS = frozenset({"test", "oxlint"})


def _opt84_findings(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [f for f in findings if str(f.get("pattern", "")) == "OPT84"
            and isinstance(f.get("tool_swap"), dict)]


def _opt84_for_pole(pole: dict[str, Any],
                    findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The OPT84 findings stamped from this pole: same workflow file basename and
    the pole's own job, and, when the finding carries the `pole_check` it was
    stamped from, that check too (matrix legs can share one job; without it the
    first pole with the job would take every leg's card)."""
    pole_wf = str(pole.get("workflow_file") or "")
    job = str(pole.get("job") or "")
    if not pole_wf or not job:
        return []
    check = str(pole.get("check") or "")
    return [f for f in _opt84_findings(findings)
            if _wf_base(str(f.get("workflow_file") or "")) == _wf_base(pole_wf)
            and str(f["tool_swap"].get("job") or "") == job
            and str(f["tool_swap"].get("pole_check") or "") in ("", check)]


def _opt84_norm_cmd(cmd: str) -> str:
    """A command in the engine's shlex-joined form, so a step that resolves to
    itself (re-quoted or re-spaced) compares equal; unparsable quoting falls
    back to whitespace-collapsed text."""
    try:
        return shlex.join(shlex.split(cmd))
    except ValueError:
        return " ".join(cmd.split())


def _opt84_packages_note(t: dict[str, Any]) -> str:
    """The task-runner expansion note, from the stamped `packages` count alone:
    the engine never carries it in `fit_reasons` (non-empty only on a dual-run)."""
    n = t.get("packages")
    if not isinstance(n, int) or isinstance(n, bool) or n < 1:
        return ""
    return (f"across {n} workspace package{'' if n == 1 else 's'}; "
            "task-runner filters not applied")


def _opt84_fit_words(t: dict[str, Any]) -> str:
    """The fit in a few words: drop-in, run both (with the stamped reasons), or
    OPT82 first, plus the workspace-packages note on a task-runner expansion,
    whatever the fit."""
    fit = str(t.get("fit") or "")
    note = _opt84_packages_note(t)
    reasons = [_flatten_cell(str(r)) for r in t.get("fit_reasons") or [] if r]
    if fit == "dual-run":
        why = "; ".join(reasons)
        words = "run both" + (f": {why}" if why else "")
    elif fit == "drop-in":
        words = "drop-in"
    elif fit == "deferred_to_opt82":
        words = "see OPT82 first: its type-aware rules are that finding's to settle"
    else:
        words = _flatten_cell(fit) or "unknown"
    return words + (f"; {note}" if note else "")


def _opt84_bench_pairs(tools: list[dict[str, Any]]) -> list[str]:
    """Each tool's stamped `before` vs `after` benchmark command pair."""
    out = []
    for t in tools:
        cmds = t.get("benchmark_commands")
        if isinstance(cmds, list) and len(cmds) >= 2 and cmds[0] and cmds[1]:
            out.append(f"`{_flatten_cell(str(cmds[0]))}` vs `{_flatten_cell(str(cmds[1]))}`")
    return out


def _opt84_card(f: dict[str, Any], catalog_url: str) -> list[str]:
    """One OPT84 finding as a short anchored card: the step and what it runs, each
    tool's native replacement and its fit, the catalog's published range and the target's
    docs, the labelled ceiling, one rail and one benchmark line. No prompt block:
    the reader's agent is pointed at the docs, not handed a migration script."""
    ts = f["tool_swap"]
    fid = re.sub(r"[^A-Za-z0-9_.:-]+", "_", str(f.get("id") or "x"))
    title = _flatten_cell(str(f.get("title") or "OPT84"))
    url = f"{catalog_url}#{f.get('fix_recipe_anchor')}" if f.get(
        "fix_recipe_anchor") else catalog_url
    wf = _wf_base(str(f.get("workflow_file") or ""))
    job = _flatten_cell(str(ts.get("job") or ""))
    step = _flatten_cell(str(ts.get("step") or ""))
    p50 = _num(ts.get("step_p50_s")) or 0.0
    job_p50 = _num(ts.get("job_p50_s")) or 0.0
    share = _num(ts.get("share")) or 0.0
    ceiling = _num(ts.get("ceiling_s")) or 0.0
    cmd = _flatten_cell(str(ts.get("command") or ""))
    leaves = [_flatten_cell(str(x)) for x in ts.get("resolved_leaves") or [] if x]
    runs = f"It runs `{cmd}`" + (
        ", which resolves to " + " · ".join(f"`{x}`" for x in leaves) + "."
        if leaves and [_opt84_norm_cmd(x) for x in leaves] != [_opt84_norm_cmd(cmd)]
        else ".")
    tools = [t for t in ts.get("tools") or [] if isinstance(t, dict)]
    out = [f'<a id="opt84-{fid}"></a>', "",
           f"**🧰 OPT84 · {title}** - risk **{_flatten_cell(str(f.get('risk') or 'MEDIUM'))}**"
           f" · {_OPT84_SUMMARY}", "",
           f"- **Where:** `{wf}` ▸ `{job}` ▸ step `{step}`: {p50:.0f}s at the median, "
           f"{share * 100:.0f}% of this {job_p50:.0f}s job. {runs}"]
    from python_tool_swap import PYTHON_ROWS

    for t in tools:
        row = str(t.get("row") or "")
        if row in PYTHON_ROWS:
            source, target, docs = PYTHON_ROWS[row]
            fit = str(t.get("fit") or "")
            wording = ("is lockfile migration guidance" if fit == "recipe-only"
                       else "is a benchmark candidate")
            fit_text = "" if fit == "recipe-only" else f" fit: {_opt84_fit_words(t)}."
            out.append(f"- **{source} → {target}:** runs `{_flatten_cell(str(t['leaf_command']))}`. "
                       f"{target} {wording}.{fit_text} docs: {docs}")
            for note in t.get("python_notes") or []:
                out.append(f"  - {_flatten_cell(note)}.")
            continue
        src = _OPT84_SOURCE_NAME.get(row) or _flatten_cell(str(t.get("source_tool") or row))
        tgt = _OPT84_TARGET_NAME.get(row) or _flatten_cell(str(t.get("target") or ""))
        rng = t.get("published_range")
        rng = (_flatten_cell(rng) if isinstance(rng, str) and rng.strip()
               else "not stamped")
        mig = t.get("migration_docs_url")
        vue = row == "tsc" and any(".vue files" in reason
                                  for reason in t.get("fit_reasons") or [])
        replacement = ("is a benchmark candidate with Vue-compatible tooling"
                       if vue else _OPT84_REPLACEMENT)
        if row == "test":
            replacement = _OPT84_TEST_REPLACEMENT
        publication = (rng if row in _OPT84_UNRANGED_ROWS else
                       f"published range {rng}, the catalog's number, not this repo's")
        line = (f"- **{src} → {tgt}:** runs "
                f"`{_flatten_cell(str(t.get('leaf_command') or ''))}`; {tgt} "
                f"{replacement} ({publication}); fit: {_opt84_fit_words(t)}; "
                f"docs: {_flatten_cell(str(t.get('docs_url') or ''))}"
                + (f"; migration guide: {_flatten_cell(mig)}"
                   if isinstance(mig, str) and mig.strip() else ""))
        if row == "tsc" and t.get("typescript6_alias_needed"):
            line += f". {_OPT84_TS6_ALIAS}."
        out.append(line)
    ceil_line = (f"- **Ceiling:** {ceiling:.0f}s, this step's measured p50 - "
                 f"{_OPT84_SIZING_LABEL}.")
    if len(tools) > 1:
        ceil_line += f" {_OPT84_SPLIT_UNKNOWN}."
    bench = _opt84_bench_pairs(tools)
    if any(str(t.get("row") or "") == "install" for t in tools):
        out.append(f"- **{_OPT84_INSTALL_RECIPE}.**")
    if any(t.get("row") == "test" for t in tools):
        out.append(f"- **{_OPT84_TEST_RECIPE}.**")
        out.append(f"- **{_OPT84_TEST_FAILURE_CLASSES}.**")
    if any(t.get("row") == "oxlint" for t in tools):
        out.append(f"- **{_OPT84_OXLINT_RECIPE}.**")
    if any(t.get("row") in _OPT84_BUN_ROWS for t in tools):
        out.append(f"- **{_OPT84_PRERELEASE_RAIL}.**")
    monthly_ceiling = _num(f.get("runner_min_saving_ceiling"))
    if monthly_ceiling is not None and monthly_ceiling > 0:
        minute_effect = (f"runner-minute saving: at most {monthly_ceiling:.1f} min/mo "
                         f"(step median × {ts['workflow_runs_30d']} workflow runs in 30 days; "
                         "assuming one step per run; uncredited ceiling)")
    else:
        reason = f.get("runner_min_unsized_reason") or (
            "the 30-day workflow run count is unavailable")
        minute_effect = f"runner-minute saving: unsized ({_flatten_cell(str(reason))})"
    out += [ceil_line,
            f"- **Runner minutes:** {minute_effect}.",
            f"- **Rail:** {_OPT84_RAIL}.",
            f"- **{_OPT84_BENCHMARK}.**" + (f" {'; '.join(bench)}." if bench else ""),
            f"- **Catalog:** {url}", ""]
    return out


def _opt84_unrouted_block(findings: list[dict[str, Any]], catalog_url: str) -> list[str]:
    """OPT84 findings whose pole is not one of the rendered long poles: their own
    section, so a finding is never dropped and never dressed as hygiene."""
    if not findings:
        return []
    out = ['<a id="tool-swaps"></a>', "",
           "## 🧰 Tool swaps on other long poles", "",
           "> OPT84 findings on a drilled long pole that is not rendered above. "
           "Uncredited, benchmark first, and not part of any total.", ""]
    for f in findings:
        out += _opt84_card(f, catalog_url)
    return out


def _also_noticed_block(findings: list[dict[str, Any]],
                        catalog_url: str,
                        shallow_note: str = "",
                        pole_jobs: set[tuple[str, str]] | None = None,
                        doc: dict[str, Any] | None = None,
                        spine_rare_names: set[str] | None = None) -> tuple[list[str], int]:
    """The residual hygiene appendix: modeled/uncertified catalog hygiene + bill-only
    cluster-floor findings that are not promoted to the measured spine or Tier 2,
    grouped by pattern and ranked by cloud-bill saving. Each is a COLLAPSED `<details>` block carrying its locations,
    evidence, a deep link to the catalog fix recipe, and its own copy-paste agent
    prompt - actionable like the spine poles, but folded so the section stays
    scannable. Advisory findings, pre-start-wait findings (their own §), and the
    structural PER-POLE levers (OPT70/71/72/74/75 — rendered AS the poles above) are
    excluded; the cross-cluster floor lever (OPT73) is NOT a per-pole annotation and,
    when bill-only, carries the runner-minute axis the methodology shows here, so it
    is kept (see `_is_pole_structural`).
    A VALUELESS finding (no bill AND no wall-clock saving — the OPT24 "~0 everything" profile) whose
    jobs are ALL drilled long poles is also excluded (Class A #5): the pole headlines that job as the
    single biggest lever, so re-listing it as an "Also noticed · minor cleanup, ~0 wall-clock" row
    directly contradicts the headline. The exclusion is NARROW on purpose — a finding carrying a real
    saving on EITHER axis (a credited OPT73 cross-cluster floor, an OPT33/OPT45 bill lever) is a
    legitimate appendix entry on a different axis from the pole's wall-clock and is KEPT, and a finding
    that also touches a NON-pole job is kept so its other jobs stay disclosed.
    Source-backed Tier-2 findings are excluded because their own section owns
    them; source-unbacked measured+certified candidates fall through here with a
    note instead of silently disappearing.
    Returns (lines, n_groups, any_wc_lever) — the 3rd flag is True when a shown finding is a
    credited wall-clock lever that sits ON the critical path (so the TOC pointer must not blanket-
    label the section off-path, Class A #7); ([], 0, False) when there's nothing off-path."""
    pole_jobs = pole_jobs or set()
    tier2_doc = doc
    doc = doc or {}
    unexplained = _unexplained_spend_lines(doc, findings, pole_jobs)
    rare_names = spine_rare_names or set()

    def _framing_name(value: Any) -> str:
        out = re.sub(r"[*]", "", _clean_label(str(value)))
        for dash in ("—", "–", "‒", "―", "−"):
            out = out.replace(dash, "-")
        return out.strip().lower()

    cp = doc.get("pr_critical_path") or {}
    dropped_names = {
        _framing_name(n)
        for n in ((cp.get("dropped_non_pr_checks") or [])
                  + (cp.get("dropped_non_required_checks") or []))
        if _framing_name(n)
    }
    matrix_legs: dict[str, set[str]] = {}
    matrix_bare: dict[str, set[str]] = {}
    for wf, row in (doc.get("per_workflow_timing") or {}).items():
        wf_name = _wf_base(str(wf))
        for job in ((row or {}).get("job_p50") or {}):
            name = _framing_name(job)
            if not name:
                continue
            matrix_bare.setdefault(name, set()).add(wf_name)
            match = re.match(r"^(.+?)\s*\(.*\)$", name)
            if match:
                matrix_legs.setdefault(match.group(1).strip(), set()).add(wf_name)
    matrix_homonyms = {
        name: workflows - matrix_bare.get(name, set())
        for name, workflows in matrix_legs.items()
        if workflows - matrix_bare.get(name, set())
    }
    def _job_is_hard_dropped(finding: dict[str, Any], job: Any) -> bool:
        name = _framing_name(job)
        wf_name = _wf_base(str(finding.get("workflow_file") or ""))
        return (name in dropped_names
                and wf_name not in matrix_homonyms.get(name, set()))

    render_findings: list[dict[str, Any]] = []
    for source in findings:
        if source.get("_bmf_held_back"):
            continue
        finding = dict(source)
        jobs = finding.get("affected_jobs") or (
            [finding.get("job")] if finding.get("job") else [])
        if jobs and all(_job_is_hard_dropped(finding, job) for job in jobs):
            finding["off_spine"] = True
        render_findings.append(finding)
    findings = render_findings

    def _job_is_spine_rare(job: str) -> bool:
        return any(job == n or _matrix_base(n) == job or _matrix_base(job) == n
                   for n in rare_names)

    def _lead_job(m: dict[str, Any], on_path: bool) -> str | None:
        jobs = [str(j) for j in (m.get("affected_jobs") or []) if str(j)]
        if not jobs:
            return None
        if on_path and (rare_names or dropped_names):
            for j in jobs:
                if rare_names and _job_is_spine_rare(j):
                    continue
                if dropped_names and _job_is_hard_dropped(m, j):
                    continue
                return j
        return jobs[0]

    def _tier2_owned_here(f: dict[str, Any]) -> bool:
        if tier2_doc is None:
            return _is_tier2_finding(f)
        return _is_tier2_source_backed_finding(f, doc)

    def _source_unbacked_tier2_here(f: dict[str, Any]) -> bool:
        return (tier2_doc is not None
                and _is_tier2_finding(f)
                and not _is_tier2_source_backed_finding(f, doc))

    def _on_pole_job(f: dict[str, Any]) -> bool:
        if f.get("non_pr_lane") is True or f.get("disposable_postgres"):
            return False
        if (f.get("mutable_shard_timings_static") or f.get("opt17_health_interval")
                or f.get("docker_build_context") or f.get("artifact_download_tail")
                or f.get("artifact_duplicate_content") or f.get("selection_sized_shards")):
            return False
        if str(f.get("pattern") or "") == "OPT32":
            measurement = f.get("path_filter_measurement")
            if isinstance(measurement, dict):
                if measurement.get("status") == "unmeasured":
                    return False
                sampled = measurement.get("sampled_prs")
                skipped = measurement.get("would_skip_prs")
                rate = measurement.get("hit_rate")
                stamp_ok = (
                    isinstance(sampled, int) and not isinstance(sampled, bool) and sampled > 0
                    and isinstance(skipped, int) and not isinstance(skipped, bool)
                    and 0 <= skipped <= sampled
                    and isinstance(rate, (int, float)) and not isinstance(rate, bool)
                    and math.isclose(float(rate), round(skipped / sampled, 4), abs_tol=5e-5)
                )
                modeled_ok = (
                    skipped == 0
                    or (f.get("runner_min_unrealizable") is True
                        and (_num(f.get("runner_min_unrealizable_s")) or 0.0) > 0)
                )
                if stamp_ok and modeled_ok and f.get("runner_min_saving") is None:
                    return False
        if (_num(f.get("runner_min_saving")) or 0.0) > 0 or _saves_wall_clock(f):
            return False
        if (_num(f.get("modeled_step_saving_ceiling_s")) or 0.0) > 0:
            return False
        if str(f.get("pattern", "")) in {"OPT13", "OPT82", "OPT106"}:
            return False
        jobs = f.get("affected_jobs") or ([f.get("job")] if f.get("job") else [])
        if not jobs:
            return False
        wfb = _wf_base(str(f.get("workflow_file") or ""))
        return all((wfb, _job_base(str(j))) in pole_jobs for j in jobs)

    elig = [f for f in findings
            if not f.get("advisory") and not _is_pole_structural(f)
            and not _is_tier2_superseded(f)
            and not _tier2_owned_here(f)                          # Tier-2-owned → own section
            and str(f.get("pattern", "")) not in _WAIT_PATTERNS  # → its own §
            and str(f.get("pattern", "")) != "OPT81"             # → its pole / own §
            and str(f.get("pattern", "")) != "OPT83"             # → its pole / own §
            and str(f.get("pattern", "")) != "OPT84"             # → its pole / own §
            and str(f.get("pattern", "")) != "OPT98"             # → uncredited validation section
            and not _on_pole_job(f)                               # valueless + all-pole-job → already AS a pole (#5)
            and not _is_opt79_pole_finding(f)]                    # OPT79 pole cache → its own block (at its pole, or `_opt79_off_pole_block`)
    if not elig:
        if not unexplained:
            return [], 0, False
        lines = ['<a id="also-noticed"></a>', "", "## 🧹 Also noticed - residual hygiene", ""]
        if shallow_note:
            lines += [f"> ⚠️ _{shallow_note}_", ""]
        return lines + unexplained, 0, False
    ranked = _group_by_pattern_ranked(elig)
    shown, rest = ranked[:_ALSO_NOTICED_CAP], ranked[_ALSO_NOTICED_CAP:]
    def _uncapped_group(group: tuple[str, list[dict[str, Any]]]) -> bool:
        pat, members = group
        if any(m.get("selection_sized_shards") for m in members):
            return True
        return any(m.get("non_pr_lane") is True
                   or m.get("opt17_health_interval")
                   or m.get("disposable_postgres")
                   or (_num(m.get("modeled_step_saving_ceiling_s")) or 0.0) > 0
                   or m.get("artifact_download_tail")
                   or m.get("artifact_duplicate_content")
                   for m in members) or pat in {"OPT82", "OPT126"} or (
            pat == "OPT32" and any(
                isinstance(m.get("path_filter_measurement"), dict)
                and m["path_filter_measurement"].get("status") == "unmeasured"
                for m in members))

    shown += [g for g in rest if _uncapped_group(g)]
    rest = [g for g in rest if not _uncapped_group(g)]
    any_wc_lever = any(_group_frames_on_path(ms) for _pat, ms in shown)
    promoted_patterns = {
        str(f.get("pattern", ""))
        for f in findings
        if _tier2_owned_here(f)
    }
    blurb = ("> These findings stay outside the wall-clock-neutral runner-minute section "
             "because they are modeled, uncertified, advisory-by-shape, missing source-spine "
             "backing, or below that section's measured admission gate. Most do **not** sit on the merge-gating "
             "critical path above, so fixing them removes little or no developer wall-clock "
             "- but they can still cut runner-minutes. **Expand any finding** for its "
             "locations, evidence, the catalog fix recipe, and a copy-paste agent prompt; "
             "exact per-occurrence lines + evidence also live in the findings JSON.")
    if any_wc_lever:
        blurb = ("> Most of these stay outside the wall-clock-neutral runner-minute section "
                 "and do **not** sit on the merge-gating critical path above, so fixing them "
                 "removes little or no developer wall-clock. **One or more exceptions are "
                 "flagged inline** with a **Wall-clock** note: those DO sit on the critical "
                 "path and their fix cuts developer wall-clock (shown first). **Expand any "
                 "finding** for its locations, evidence, the catalog fix recipe, and a "
                 "copy-paste agent prompt; exact per-occurrence lines + evidence also live "
                 "in the findings JSON.")
    lines = ['<a id="also-noticed"></a>', "",
             "## 🧹 Also noticed - residual hygiene", "",
             blurb, ""]
    if shallow_note:
        lines += [f"> ⚠️ _{shallow_note}_", ""]
    for pat, ms in shown:
        title = _flatten_cell(ms[0].get("title") or pat)
        rmin = _rmin_of(ms)
        unsized = next((str(m.get("runner_min_unsized_reason")) for m in ms
                        if m.get("runner_min_unsized_reason")), "")
        bill = (_fmt_runner_min(rmin) if rmin
                else f"runner-minute saving: unsized ({_flatten_cell(unsized)})"
                if unsized else "no bill saving")
        n = len(ms)
        wfs = len({m.get("workflow_file", "") for m in ms if m.get("workflow_file")})
        occ = f"{n} across {wfs} wf" if wfs else f"{n} occurrence"
        url = _catalog_anchor(catalog_url, ms)
        saves_wc = _group_saves_wall_clock(ms)
        on_path = _group_frames_on_path(ms)
        locs = ", ".join(_occ_loc(m, lead_job=_lead_job(m, on_path)) for m in ms[:8])
        if len(ms) > 8:
            locs += f", +{len(ms) - 8} more"
        if saves_wc:
            driver = _wall_clock_driver(ms)
            wc = _num(driver.get("wall_clock_p50_s")) or 0.0
            summary_metric = f"~{_clock(wc)} wall-clock"
            ev = _group_evidence(ms, prefer=driver)
        elif pat in {"OPT13", "OPT82"}:
            summary_metric = "uncredited, benchmark first"
            ev = _group_evidence(ms, compose=True)
        elif pat == "OPT106":
            summary_metric = "unsized, measure the loader share first"
            ev = _group_evidence(ms, compose=True)
        elif pat == "OPT32":
            modeled = sum(_num(m.get("runner_min_unrealizable_s")) or 0.0 for m in ms)
            summary_metric = (f"{_fmt_runner_min(modeled)} modeled upper bound"
                              if modeled > 0 else bill)
            ev = _group_evidence(ms, compose=True)
        else:
            summary_metric = bill
            ev = _group_evidence(ms, compose=True)
        lines += ["<details>",
                  f"<summary><strong>{pat} - {title}</strong> · {summary_metric} · "
                  f"{_sev_of(ms)} · {occ}</summary>", "",
                  f"**Where:** {locs}"]
        lines.append(_workflow_activity_line(ms))
        lane_line = _workflow_lane_line(ms)
        if lane_line:
            lines.append(lane_line)
        for member in ms:
            if (_num(member.get("modeled_step_saving_ceiling_s")) or 0.0) > 0:
                lines.append("**Modeled step:** " + _flatten_cell(member["size_note"]))
            if member.get("personal_fork_actions"):
                from runner_pricing import fork_compute_exposure_line

                lines.append(fork_compute_exposure_line(member, doc))
            if member.get("selection_sized_shards"):
                lines.append("**Modeled shard setup:** " + _flatten_cell(member["size_note"]))
            schema = _as_dict(member.get("test_schema_build"))
            if schema.get("start_line") and schema.get("end_line"):
                lines += ["", "**Schema-build boundaries (captured log):**", "",
                          *_evidence_fence([schema["start_line"], schema["end_line"]]), ""]
                lines.append("**Review options:** " + _flatten_cell(member["fix_strategy"]))
        has_source_unbacked_tier2 = any(_source_unbacked_tier2_here(m) for m in ms)
        cert_classes = sorted({str((m.get("tier2_neutrality") or {}).get("proof") or "")
                               for m in ms if _source_unbacked_tier2_here(m)} - {""})
        cert_line = (f" Their computed neutrality certificate(s) "
                     f"(`{'`, `'.join(cert_classes)}`) are stamped in findings.json "
                     "and re-derived by verify_report." if cert_classes else "")
        has_cert_deferred_tier2 = any(
            tier2_doc is not None
            and m.get("sizing_basis") == "measured"
            and not isinstance(m.get("tier2_neutrality"), dict)
            and not m.get("advisory")
            and (_num(m.get("runner_min_saving")) or 0.0) > 0 for m in ms)
        if pat in promoted_patterns:
            residual = ("modeled, uncertified, or source-unbacked"
                        if has_source_unbacked_tier2 else "modeled or uncertified")
            lines.append("**Tier-2 note:** measured wall-clock-neutral instances of this "
                         "same pattern are promoted above; this appendix row shows only "
                         f"the remaining {residual} instance(s).")
        elif has_source_unbacked_tier2:
            lines.append("**Tier-2 note:** measured wall-clock-neutral instance(s) of "
                         "this pattern did not have matching render-ready "
                         "`runner_minute_spine` source rows, so they are kept here "
                         "instead of rendered as source-backed savings cards."
                         + cert_line)
        elif has_cert_deferred_tier2:
            lines.append("**Tier-2 note:** measured, but its wall-clock-neutrality "
                         "certificate is deferred (no proof class covers it yet), so "
                         "it is not promotion-eligible; the sizing itself comes from "
                         "sampled run history, not a heuristic.")
        if saves_wc and on_path:
            lines.append("**Wall-clock:** unlike the other findings in this section, this "
                         "one **sits ON the merge-gating critical path** (a long pole) — "
                         "its catalog fix **cuts developer wall-clock**, it is not a "
                         "bill-only cleanup. See the spine above and this pattern's "
                         "catalog recipe below for the remedy.")
            if pat in {"OPT24", "OPT25"}:
                lines.append("**" + _group_runner_minute_effect_line(ms) + "**")
        elif saves_wc:
            lines.append("**Wall-clock:** this job carries a real wall-clock saving, but the "
                         "spine demotes it as **opt-in / rare** — it runs on only a minority "
                         "of sampled PRs, so a typical PR doesn't wait on it (see the spine's "
                         "opt-in footnote above). Its fix cuts wall-clock on the PRs that DO "
                         "run it, not on the typical merge path.")
        elif _increases_wall_clock(ms[0]):
            lines.append("**Wall-clock:** this saves runner-minutes but its fix is "
                         "**wall-clock-negative** (build-once-then-fan-out adds a serial "
                         "gate), so it lengthens the merge wait. Treat it as a bill "
                         "saving, not a speed win.")
        if pat == "OPT32":
            unmeasured = next((m.get("path_filter_measurement") for m in ms
                               if isinstance(m.get("path_filter_measurement"), dict)
                               and m["path_filter_measurement"].get("status") == "unmeasured"),
                              None)
            if isinstance(unmeasured, dict):
                reason = str(unmeasured.get("reason") or "unknown reason")
                lines.append(f"**Measurement:** hit rate not measured ({reason}).")
        if ev:
            lines.append(f"**Evidence:** {_flatten_cell(ev)}")
        lines += [f"**Catalog (background + fix recipe):** {url}", "",
                  *_hygiene_prompt(pat, title, ms, url, saves_wc=saves_wc,
                                   lead_job=lambda m: _lead_job(m, on_path)),
                  "", "</details>", ""]
    if rest:
        n_rest = sum(len(ms) for _p, ms in rest)
        lines += ["> [!TIP]",
                  f"> **+{len(rest)} more hygiene pattern(s) ({n_rest} occurrence(s)) "
                  "not shown** - lower bill saving, kept in the findings JSON so nothing "
                  "is dropped.", ""]
    return lines + unexplained, len(ranked), any_wc_lever


_WALL_CLOCK_LONG_POLE_FLOOR_S = 30.0


def _saves_wall_clock(f: dict[str, Any]) -> bool:
    """True when the finding carries a CREDITED wall-clock saving large enough to be a
    long pole — `wall_clock_p50_s` survived the cross-workflow cascade as a value at or
    above `_WALL_CLOCK_LONG_POLE_FLOOR_S`, which only happens when the named job is the
    slowest concurrent check (i.e. it sits ON the merge-gating critical path; the cascade
    floors an off-path workflow's saving to 0). OPT24 ('Long Test Job Without Sharding')
    is the canonical case: sharding the long pole cuts wall-clock with no runner-minute
    saving, so it lands in the bill-ranked appendix with rm=0 — but it is emphatically NOT
    off-path / ~0 wall-clock, and the appendix must not claim so. The post-cascade value
    is the gate (NOT `wall_clock_uncapped_p50_s`, which is also set on a finding the
    cascade floored to 0 precisely BECAUSE it is off the critical path).

    The magnitude floor matters because the cascade bounds against concurrent checks, not
    against the spine's rare/conditional-presence demotion: a rare or path-conditional job
    can keep a small positive saving while the spine demotes it as opt-in. A sub-floor
    saving (a sub-second rounding artifact, or a few seconds on such a demoted job) is NOT
    a long pole and must not be labeled as sitting ON the critical path — that would
    contradict the report's own spine footnote.

    `off_spine` (stamped in `collect_runs` from the spine's dropped-check sets, by
    `(workflow_file, job)` identity — encord §6 Cause 2) is the harder gate the magnitude
    floor can't enforce: a non-required job that is its OWN workflow's long pole survives the
    concurrency cascade with a large `wall_clock_p50_s` while being excluded from a
    required-scoped spine (512s ≫ 30s). Such a finding is never a long pole on the
    merge-gating path, so decline it regardless of magnitude.

    This is the CREDITED-MAGNITUDE / catalog-COVERAGE predicate: `_data_driven_for_pole`
    and `_catalog_covers` gate on it to decide whether a catalog detector already covers a
    pole (so it's NOT a coverage gap and must not trigger the phase-4a gap-fill / gap-capture /
    detector-draft loop). It therefore does NOT — and must not — consult `spine_rare`: a
    presence-demoted (opt-in/rare) job that ran on only a MINORITY of sampled PRs keeps its full
    multi-minute `wall_clock_p50_s` (paradedb `Test pg_search …` ~22m31s on 8/20 PRs) and IS
    genuinely catalog-covered — declining it here would manufacture a false coverage gap. The
    separate `spine_rare` demotion — the spine footnote's "a typical PR doesn't wait on it" — is
    a RENDER-only FRAMING judgment; it's enforced by `_frames_on_path`, the appendix's on-path
    gate, so the appendix never claims a rare job "sits ON the merge-gating critical path" while
    the footnote demotes it, WITHOUT touching this coverage gate."""
    if f.get("off_spine"):
        return False
    return (_num(f.get("wall_clock_p50_s")) or 0.0) >= _WALL_CLOCK_LONG_POLE_FLOOR_S


def _group_saves_wall_clock(ms: list[dict[str, Any]]) -> bool:
    """True when ANY member of a pattern group carries a credited wall-clock saving.
    Group members can arrive in any order, and the summary metric is `max(... for m in ms)`,
    so the wall-clock framing (ranking, blurb, per-row note) must inspect every member —
    not just `ms[0]` — to stay consistent with that max."""
    return any(_saves_wall_clock(m) for m in ms)


def _frames_on_path(f: dict[str, Any]) -> bool:
    """Whether the 'Also noticed' appendix may frame this finding as sitting ON the
    merge-gating critical path: it carries a credited wall-clock magnitude (`_saves_wall_clock`)
    AND is NOT `spine_rare`. This is the ONLY place the `spine_rare` demotion is enforced —
    deliberately DECOUPLED from `_saves_wall_clock` (the credited-magnitude / catalog-COVERAGE
    gate). A presence-demoted (opt-in/rare) job keeps its full multi-minute `wall_clock_p50_s`
    and stays catalog-covered (no false coverage gap, no wasted gap-fill / gap-capture /
    detector-draft), but the spine footnote demotes it as "a typical PR doesn't wait on it", so
    the appendix must not ALSO claim it "sits ON the merge-gating critical path" (the paradedb
    `Test pg_search` double-framing). For a NON-rare finding `_frames_on_path == _saves_wall_clock`,
    so existing appendix behavior is unchanged."""
    return _saves_wall_clock(f) and not f.get("spine_rare")


def _group_frames_on_path(ms: list[dict[str, Any]]) -> bool:
    """`_frames_on_path` over a pattern group — see `_group_saves_wall_clock` for why every
    member is inspected, not just `ms[0]`."""
    return any(_frames_on_path(m) for m in ms)


def _stamp_spine_rare(findings: list[dict[str, Any]],
                      checks: list[dict[str, Any]],
                      is_opt_in_rare: Callable[[str], bool]) -> None:
    """Stamp `spine_rare=True` on each finding whose job maps ONLY to spine checks the spine
    demotes as OPT-IN / RARE — the class whose level-1 footnote reads "a typical PR doesn't wait
    on it". The appendix on-path gate `_frames_on_path` then declines them, so the "Also noticed"
    appendix never frames such a job "sits ON the merge-gating critical path" while the spine
    demotes the SAME job as opt-in (the paradedb `Test pg_search` double-framing). The stamp is
    read ONLY by `_frames_on_path` (render-time framing), never by `_saves_wall_clock` — so a
    rare job with a real OPT24 stays catalog-covered and never manufactures a false coverage gap.

    `is_opt_in_rare(check_name)` is the renderer's OWN opt-in test — `not _typical_check(name)`
    AND present on a MINORITY of sampled PRs — so the stamp is the exact complement of the
    demotion the spine renders and can never disagree. The PRESENCE-minority clause is what
    keeps a FREQUENCY-demoted matrix leg that is present on EVERY PR (requests `build (…)`,
    `pole_n` 0 but on 11/11 PRs) OFF this stamp: its matrix IS on the critical path every PR, so
    an OPT73/OPT24 across it legitimately cuts wall-clock (a TRUE on-path claim). Opt-in demotion
    is a RENDER-time judgment over `pr_critical_path`, which is why this is stamped here
    (mirroring how `collect_runs._stamp_off_spine_findings` stamps `off_spine` where the
    dropped/kept sets are known) rather than in the data layer.

    KEPT-GUARD (mirrors `_stamp_off_spine_findings`): a finding is stamped only when its job
    matches an OPT-IN/RARE check AND matches NO non-opt-in check — a job that also maps to a
    typical/present check is genuinely on the typical path, so demoting it would wrongly strip
    the legitimate "sits ON the critical path" framing from a finding whose matrix DOES gate a
    typical PR.

    Matching is by NAME — exact, or unexpanded matrix base<->rendered leg — NOT by
    (workflow, job) identity, because the spine footnote demotes a check NAME ("`X` … a typical
    PR doesn't wait on it") and the reader can't distinguish which workflow's `X` a later
    "sits ON the critical path" note is about. So it must NOT use `_same_matrix` (which folds
    two DISTINCT sibling legs — `test (macos-latest)` vs `test (windows-latest)` — under one
    matrix base: a finding on the exact RARE leg would then wrongly match its TYPICAL sibling
    and the KEPT-GUARD would decline the stamp, leaving the rare leg framed on-path — the
    tauri `test (macos-latest)` contradiction). And it must NOT skip a `_wf_conflict`: a finding
    on `test (macos-latest)` in `test-cli-js.yml` collides by NAME with the rare
    `test (macos-latest)` the footnote demotes (recorded against `test-android.yml`), so it too
    must be demoted or the appendix double-frames the same NAME the footnote calls opt-in.
    Base<->leg matching still lets an UNEXPANDED-base finding (`test`) match BOTH legs, so the
    KEPT-GUARD correctly keeps it on-path when a sibling leg is typical. Over-stamping under this
    NAME rule can only make the appendix MORE conservative (drop an on-path claim for a name the
    footnote already demotes) — it can never manufacture the opposite contradiction — which is
    exactly the reader-facing consistency the `check_dropped_check_not_framed_on_path` invariant
    enforces."""
    named = [(str(c.get("name", "")), str(c.get("workflow_file") or ""))
             for c in checks if str(c.get("name", ""))]
    if not named:
        return

    def _hits(f: dict[str, Any]) -> list[str]:
        jobs = [str(j) for j in (f.get("affected_jobs") or []) if str(j)]
        if f.get("job"):
            jobs.append(str(f.get("job")))
        if not jobs:
            return []
        out: list[str] = []
        for cname, _cwf in named:
            if any(j == cname or _matrix_base(cname) == j or _matrix_base(j) == cname
                   for j in jobs):
                out.append(cname)
        return out

    for f in findings:
        hits = _hits(f)
        if hits and all(is_opt_in_rare(n) for n in hits):
            f["spine_rare"] = True


def _increases_wall_clock(f: dict[str, Any]) -> bool:
    """True when the fix ADDS developer wait (serial-gate / build-once-then-fan-out
    rewrites) - it saves runner-minutes but is wall-clock-NEGATIVE. The 'Also noticed'
    appendix flags this so a bill saving isn't mistaken for a speed win. Ported from
    report.py."""
    if f.get("wall_clock_negative"):
        return True
    return "wall-clock-negative" in (f.get("size_note") or "").lower()


def _wf_conflict(wf_a: str, wf_b: str) -> bool:
    """True when both workflow files are KNOWN and resolve to DIFFERENT files.

    A finding from one workflow must not anchor a pole in another even when their
    check names collide — GitHub gives same-named jobs in different workflows
    IDENTICAL check-run names (a `name: Python ${{ matrix.python }}` job in both
    datasets-test.yml and framework-test.yml both surface as `Python 3.13`), so a
    per-pole join keyed on the name alone (`j == t`, `_same_matrix`, base↔leg) would
    attach datasets-test's finding to framework-test's pole. The poles no longer
    fold (`_same_matrix` takes the workflow file), so without this guard BOTH poles
    render and the finding mis-attributes to the wrong one. An unknown side
    (`""`/None) returns False, so the join falls back to name-only matching —
    preserving reusable-workflow behaviour where a finding's file may be the caller,
    not the producer."""
    return bool(wf_a and wf_b and _wf_base(wf_a) != _wf_base(wf_b))


def _structural_for_pole(pole: dict[str, Any],
                         findings: list[dict[str, Any]],
                         spine_checks: list[dict[str, Any]] | None = None
                         ) -> list[dict[str, Any]]:
    """The structural-track findings (OPT70–75, `structural: true`) routed to THIS pole.
    The structural track is rendered AS the pole (ARCHITECTURE §11) and is excluded from
    the off-path 'Also noticed' appendix precisely because the pole represents it — so
    the renderer MUST join it back here, or the finding (its risk + guardrail + rollout)
    renders nowhere AND the pole falsely reads as a coverage gap. The join is on the
    finding's `affected_jobs` against the pole's check/job — exact, OR base↔leg expansion
    (the finding names the unexpanded matrix base of which this pole is a rendered leg, or
    vice-versa). It deliberately does NOT fold a DISTINCT sibling matrix leg (a different
    rendered check with its own bar/dominant step): that produced a false "it IS this pole"
    render (lancedb/lancedb), so it mirrors how collect_runs routes a structural finding to
    its critical-path check rather than name-folding across the whole matrix base. A finding
    from a DIFFERENT workflow file never joins (`_wf_conflict`), so a cross-workflow
    check-name collision (`Python 3.13` in two workflows) can't mis-attribute either.

    TWO MEASURED CHECKS ARE NEVER A BASE AND ITS LEG. `spine_checks` (the measured spine,
    `pr_critical_path.checks`) names every check-run the sample saw. When the finding's job
    and the pole's check are BOTH measured check-runs of their own in this workflow, they are
    two distinct checks that merely look like `<base> (<params>)` — `test` and `test
    (self-hosted)` on starslingdev/skills, a verdict job and the suite it needs — so the
    base↔leg fold is refused and each card renders only under the pole it names. A real
    matrix base is never a check-run of its own (GitHub reports only the legs), so the
    legitimate fold is untouched."""
    targets = [t for t in (str(pole.get("check", "")), str(pole.get("job", ""))) if t]
    if not targets:
        return []
    pole_wf = str(pole.get("workflow_file") or "")
    measured = {str(_as_dict(c).get("name") or "") for c in (spine_checks or [])
                if not _wf_conflict(pole_wf, str(_as_dict(c).get("workflow_file") or ""))}
    measured.discard("")

    def _distinct_checks(a: str, b: str) -> bool:
        return a != b and a in measured and b in measured

    out: list[dict[str, Any]] = []
    for f in findings:
        if not (f.get("structural")
                or str(f.get("pattern", "")) in _STRUCTURAL_PATTERNS):
            continue
        if _wf_conflict(pole_wf, str(f.get("workflow_file") or "")):
            continue  # a different workflow's finding can't anchor this pole (name collision)
        if not _is_pole_structural(f):
            continue
        jobs = [str(j) for j in (f.get("affected_jobs") or []) if str(j)]
        if not jobs:
            continue  # an unrouted structural finding can't anchor to a pole
        if any(j == t or ((_matrix_base(t) == j or _matrix_base(j) == t)
                          and not _distinct_checks(j, t))
               for j in jobs for t in targets):
            out.append(f)
    return out


def _collapsed_sibling_structural(
        rep: dict[str, Any],
        rendered_poles: list[dict[str, Any]],
        file_poles: list[dict[str, Any]],
        findings: list[dict[str, Any]],
        spine_checks: list[dict[str, Any]] | None = None
        ) -> list[tuple[str, dict[str, Any]]]:
    """Structural levers (OPT70/71/72/74/75) carried by a matrix SIBLING leg that
    `by_matrix` COLLAPSED into `rep`. One representative pole is rendered per matrix
    (the slowest leg); the faster legs are dropped from `rendered_poles`. Because
    `_structural_for_pole` deliberately does NOT fold a distinct sibling leg (it would
    render a false "it IS this pole") AND `_also_noticed_block` excludes every per-pole
    structural lever (`_is_pole_structural`), a finding that names ONLY a collapsed leg
    routes to NEITHER the rendered pole NOR the appendix — it survives only in
    findings.json. That is a silent drop. This returns `(leg_name, finding)` pairs so the
    representative pole can ANNOTATE them (carrying the leg's OWN already-computed
    numbers), never inventing a saving. Faithful guards: the leg must genuinely share
    `rep`'s matrix base + workflow (`_same_matrix`), must have been collapsed out (not
    rendered as its own pole), and the finding must not already render at any pole."""
    rep_check = str(rep.get("check", ""))
    rep_wf = str(rep.get("workflow_file", ""))
    rep_targets = {t for t in (rep_check, str(rep.get("job", ""))) if t}
    already = {id(f) for q in rendered_poles
               for f in _structural_for_pole(q, findings, spine_checks)}
    rendered_checks = {str(q.get("check", "")) for q in rendered_poles}
    out: list[tuple[str, dict[str, Any]]] = []
    seen: set[int] = set()
    for leg in file_poles:
        leg_check = str(leg.get("check", ""))
        if leg_check in rep_targets or leg_check in rendered_checks:
            continue  # the rep itself, or a leg that survived as its own rendered pole
        if not _same_matrix(leg_check, rep_check,
                            str(leg.get("workflow_file", "")), rep_wf):
            continue  # not a sibling of this representative's matrix
        for f in _structural_for_pole(leg, findings, spine_checks):
            if id(f) in already or id(f) in seen:
                continue
            seen.add(id(f))
            out.append((_clean_label(leg_check), f))
    return out


_PER_POLE_STRUCTURAL_PATTERNS = _STRUCTURAL_PATTERNS - {"OPT73"}


def _undisclosed_pole_structural(
        findings: list[dict[str, Any]],
        rendered_poles: list[dict[str, Any]],
        file_poles: list[dict[str, Any]],
        spine_checks: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Per-pole structural levers (OPT70/71/72/74/75) that render NOWHERE in the markdown.

    A per-pole structural finding is rendered AS its home pole (`_structural_for_pole`) or
    annotated at a representative when a sibling leg collapsed into it
    (`_collapsed_sibling_structural`); it is deliberately excluded from the off-path appendix
    (`_is_pole_structural`). But collect_runs routes the top `_STRUCTURAL_TOP_N` (5)
    critical-path checks into structural candidates while the renderer shows only the top
    `_TOP_WORKFLOWS` (2) poles — so a finding on a check ranked 3rd–5th, in a workflow with NO
    rendered pole, joins neither path and survives only in findings.json. That is a silent
    drop, which this skill forbids. Returning those findings lets the renderer DISCLOSE a
    count (mirroring the appendix's "+N more … kept in the findings JSON"), converting a
    silent drop into a visible one. This also covers the cross-workflow-collision case
    `_wf_conflict` now (correctly) excludes from a foreign pole — previously that finding
    rendered under the WRONG pole; now it is disclosed honestly instead.

    The renderer PARTITIONS the returned levers for disclosure: a FILE-BACKED one (real
    `.yml` workflow_file) is disclosed as "below the rendered poles"; one with a name-stub
    workflow_file (a managed/fileless check like Greptile/Socket, or an unresolved file —
    collect_runs' `check_name.split(' ')[0]` fallback) is disclosed separately as
    "managed/unresolved" so it is NEVER silently dropped from the count. Rendered poles are
    excluded by the workflow-aware finding-IDENTITY set (`_structural_for_pole` /
    `_collapsed_sibling_structural`) — NOT by a name match, which could drop a real
    file-backed lever whose check name collides with a rendered pole in a DIFFERENT workflow."""
    rendered: set[int] = set()
    for p in rendered_poles:
        for f in _structural_for_pole(p, findings, spine_checks):
            rendered.add(id(f))
        for _leg, f in _collapsed_sibling_structural(
                p, rendered_poles, file_poles, findings, spine_checks):
            rendered.add(id(f))
    out: list[dict[str, Any]] = []
    for f in findings:
        if id(f) in rendered:
            continue
        if str(f.get("pattern", "")) not in _PER_POLE_STRUCTURAL_PATTERNS:
            continue  # not a per-pole lever (appendix-owned, OPT73, or non-structural)
        if not [j for j in (f.get("affected_jobs") or []) if str(j)]:
            continue  # unrouted — can't anchor a pole; not this disclosure's concern
        out.append(f)
    return out


def _is_real_workflow_path(wf: str) -> bool:
    """True for a genuine repo-rooted workflow path (`.github/workflows/x.yml`), False for
    the name-stub a structural finding gets when its file couldn't be resolved
    (`check_name.split(' ')[0]` — a managed/fileless or cross-file-ambiguous check)."""
    wf = (wf or "").strip()
    return ("/" in wf) and wf.endswith((".yml", ".yaml"))


def _data_driven_for_pole(pole: dict[str, Any],
                          findings: list[dict[str, Any]], *,
                          include_modeled_step: bool = False) -> list[dict[str, Any]]:
    """The DATA-DRIVEN catalog finding(s) (e.g. OPT24 'Long Test Job Without Sharding')
    routed to THIS pole that carry a CREDITED wall-clock saving — i.e. the cross-workflow
    cascade kept `wall_clock_p50_s > 0`, which only happens when the named job is the
    slowest concurrent check, so the finding sits ON the merge-gating critical path. Such a
    finding renders in 'Also noticed' with a 'this one sits ON the critical path … See the
    spine above' note (`_saves_wall_clock`), so the SPINE must acknowledge it back — without
    this join the pole falsely reads as a coverage gap ('no catalog pattern matched') and
    gets routed into the phase-4a LLM gap-fill + the gap-capture loop, even though a
    deterministic catalog detector fired squarely on it. Unlike the structural track these
    findings are NOT re-rendered AS the pole (they live in the appendix), so this join only
    suppresses the false gap; it never duplicates their body. A bill-only / off-path
    data-driven finding (wall-clock floored to 0) makes no spine claim and is NOT joined.
    Also excluded: `advisory` findings and pre-start-wait (`_WAIT_PATTERNS`, own section)
    findings, neither of which makes a spine claim. Structural findings have their own join
    (`_structural_for_pole`) and are excluded here.
    KNOWN GAP (follow-up): a *credited on-spine* OPT73 (`wall_clock > 0`) is appendix-owned
    by `_is_pole_structural` (returns False) yet is still excluded here by the blanket
    `_STRUCTURAL_PATTERNS` skip, so it has neither per-pole join. If such a finding routes to
    a single no-`leaf` pole it can still read as a coverage gap — narrow (OPT73 conceptually
    spans a cluster, and the typical bill-only OPT73 floors wall-clock to 0 and is correctly
    not joined), tracked separately rather than widened here to avoid mislabeling OPT73 as
    'data-driven' in the prompt.
    The join is on `affected_jobs` vs the pole's check/job — exact, same-matrix leg, OR the
    unexpanded matrix base (a finding routed to job id `pytest-torch` covers the rendered
    leg `pytest-torch (ubuntu-latest, 3.10)`). A finding from a DIFFERENT workflow file
    never joins (`_wf_conflict`), so a cross-workflow check-name collision (`Python 3.13` in
    two workflows) can't mis-attribute a credited finding to the wrong pole.
    EXCEPTION, OPT81: a credited OPT81 finding is not an appendix finding; it renders AT
    its pole as its own card and is excluded from Also noticed. So it joins on
    `_opt81_for_pole`'s rule (exact job, or the unexpanded matrix base; never a sibling
    leg), the same rule that places the card, so `_dd_where`'s "card below this pole's
    prompt" pointer always names a card that renders there."""
    targets = [t for t in (str(pole.get("check", "")), str(pole.get("job", ""))) if t]
    if not targets:
        return []
    pole_wf = str(pole.get("workflow_file") or "")

    def _job_targets_pole(j: str, t: str) -> bool:
        return (j == t or _same_matrix(j, t)
                or _matrix_base(t) == j or _matrix_base(j) == t)

    out: list[dict[str, Any]] = []
    for f in findings:
        if f.get("_bmf_held_back"):
            continue
        if f.get("advisory"):
            continue
        if _wf_conflict(pole_wf, str(f.get("workflow_file") or "")):
            continue  # a different workflow's finding can't anchor this pole (name collision)
        if (f.get("structural")
                or str(f.get("pattern", "")) in _STRUCTURAL_PATTERNS):
            continue  # the structural track has its own join (_structural_for_pole)
        if str(f.get("pattern", "")) in _WAIT_PATTERNS:
            continue  # pre-start wait has its own section
        if _is_opt79_pole_finding(f):
            continue  # rendered AT the pole (`_opt79_pole_for`), never in the appendix
        if (not _saves_wall_clock(f)
                and not (include_modeled_step and
                         (_num(f.get("modeled_step_saving_ceiling_s")) or 0.0) > 0)
                and _as_dict(f.get("runner_minute_effect")).get("direction")
                != "added_cost"):
            continue  # credited wall-clock or sized added runner minutes claim the pole
        jobs = [str(j) for j in (f.get("affected_jobs") or []) if str(j)]
        if not jobs:
            continue  # an unrouted finding can't anchor to a pole
        if str(f.get("pattern", "")) == "OPT81":
            if _opt81_for_pole(pole, [f]):
                out.append(f)
            continue
        if any(_job_targets_pole(j, t) for j in jobs for t in targets):
            out.append(f)
    return out


def _windows_setup_guidance(f: dict[str, Any], catalog_url: str) -> str:
    """Optional manual benchmark pointer; never changes routing or sizing."""
    if f.get("pattern") != "OPT72":
        return ""
    samples = f.get("runner_labels")
    if not isinstance(samples, list) or not samples:
        return ""
    for labels in samples:
        if not isinstance(labels, list) or not any(
                re.fullmatch(r"windows(?:-[a-z0-9.]+)*", str(label), re.I)
                for label in labels):
            return ""
        if any(re.match(r"(?:ubuntu|macos|linux)(?:-|$)", str(label), re.I)
               for label in labels):
            return ""
    step = str((f.get("decomposition") or {}).get("dominant_step") or "")
    if re.search(r"setup-dotnet|dotnet\s+workload\s+install|install\s+\.net\s+workloads?|^(?:setup|set\s+up|install)\s+\.net(?:\s+\d+(?:\.\d+)*(?:\.x)?)?(?:\s+sdk)?\s*$", step, re.I):
        target, anchor, label = ("OPT94", "opt94--the-net-sdk-can-reconcile-unrelated-machine-wide-workloads",
                                 "isolated .NET SDK setup")
    elif re.search(r"(?:nuget|dotnet)\s+restore|restore\s+(?:nuget|\.net)(?:\s+packages)?", step, re.I):
        target, anchor, label = ("OPT93", "opt93--nuget-restores-to-a-slower-disk-on-windows-runners",
                                 "NuGet cache placement")
    else:
        return ""
    return (f"- **Windows setup benchmark:** [{target}]({catalog_url}#{anchor}) "
            f"describes a manual benchmark for {label}; no additional credit is assigned.")


def _structural_block(findings: list[dict[str, Any]],
                      catalog_url: str) -> list[str]:
    """Render the structural-track finding(s) (OPT70–75) routed to this pole - LOUD, as
    SKILL.md / the OPT75 catalog TL;DR require. Because the structural track IS the pole,
    these findings are excluded from the hygiene appendix; if they didn't render here
    they'd render nowhere. Each carries the non-negotiable risk axis (risk + guardrail +
    rollout + failure mode) so the lever is never handed over as a safe quick win."""
    out: list[str] = []
    for f in findings:
        pat = str(f.get("pattern", ""))
        title = _flatten_cell(f.get("title") or pat)
        risk = str(f.get("risk", "")).strip().upper()
        risk_s = f" - risk **{risk}**" if risk else ""
        framing = (
            "A measured **structural** observation on a check that ci-speedup could not "
            "confirm blocks merging. No direct merge-wait saving is credited; use this "
            "lever only if repository policy confirms the check gates the merge. It carries "
            "a risk profile - review the guardrail and rollout before shipping:"
            if f.get("required_reachable") is False else
            "A measured **structural** lever on the critical path (it IS this pole, so "
            "it's not repeated in the off-path appendix). It carries a risk profile - "
            "review the guardrail and rollout before shipping:"
        )
        out += [f"**📐 Structural root-cause — {pat} · {title}**{risk_s}", "",
                framing, ""]
        ev = str(f.get("evidence") or "").strip()
        if ev:
            out.append(f"- **What ci-speedup measured:** {_flatten_cell(ev)}")
        if f.get("guardrail"):
            out.append(f"- **Guardrail:** {_flatten_cell(str(f['guardrail']))}")
        if f.get("rollout"):
            out.append(f"- **Rollout:** {_flatten_cell(str(f['rollout']))}")
        if f.get("failure_mode"):
            out.append(f"- **Failure mode:** {_flatten_cell(str(f['failure_mode']))}")
        guidance = _windows_setup_guidance(f, catalog_url)
        if guidance:
            out.append(guidance)
        anchor = f.get("fix_recipe_anchor")
        url = f"{catalog_url}#{anchor}" if anchor else catalog_url
        out += [f"- **Catalog (background + fix recipe):** {url}", ""]
    return out


def _sibling_structural_annotation(
        pairs: list[tuple[str, dict[str, Any]]],
        catalog_url: str) -> list[str]:
    """Annotate this representative pole with structural levers carried by matrix sibling
    legs that COLLAPSED into it (`_collapsed_sibling_structural`). The pole renders only
    the slowest leg of its matrix; a faster sibling's lever — excluded from both the
    per-pole render and the off-path appendix — would otherwise vanish from the markdown
    (it survives only in findings.json). The lever is NOT re-derived: it carries the
    sibling finding's OWN measured numbers/labels, clearly attributed to that leg so the
    reader never mistakes it for this pole's own cause."""
    out: list[str] = []
    for leg, f in pairs:
        pat = str(f.get("pattern", ""))
        title = _flatten_cell(f.get("title") or pat)
        risk = str(f.get("risk", "")).strip().upper()
        risk_s = f" - risk **{risk}**" if risk else ""
        out += [f"**📐 Sibling matrix leg `{leg}` also carries a structural lever — "
                f"{pat} · {title}**{risk_s}", "",
                f"This pole renders the slowest leg of its matrix; the faster sibling leg "
                f"`{leg}` carries its OWN structural lever, surfaced here so it isn't "
                f"dropped (the measured numbers below are that leg's, not this pole's). "
                f"It carries a risk profile - review the guardrail and rollout before "
                f"shipping:", ""]
        ev = str(f.get("evidence") or "").strip()
        if ev:
            out.append(f"- **What ci-speedup measured (sibling leg):** {_flatten_cell(ev)}")
        if f.get("guardrail"):
            out.append(f"- **Guardrail:** {_flatten_cell(str(f['guardrail']))}")
        if f.get("rollout"):
            out.append(f"- **Rollout:** {_flatten_cell(str(f['rollout']))}")
        if f.get("failure_mode"):
            out.append(f"- **Failure mode:** {_flatten_cell(str(f['failure_mode']))}")
        guidance = _windows_setup_guidance(f, catalog_url)
        if guidance:
            out.append(guidance)
        anchor = f.get("fix_recipe_anchor")
        url = f"{catalog_url}#{anchor}" if anchor else catalog_url
        out += [f"- **Catalog (background + fix recipe):** {url}", ""]
    return out


_MORE_STEPS_SUFFIX_RE = re.compile(r"\s+\+\s+\d+\s+more\s+\S+\s+steps?\s*$")
_CRIT_DUR_RE = re.compile(r"\((\d+)s\):")
_CRIT_SHARE_RE = re.compile(r"(\d+)%\s+of job `")


def _dominant_step_base(step: str) -> str:
    """The dominant-step name with the `+ N more <category> step(s)` category-aggregation
    suffix stripped, so two legs whose decompositions aggregate a different NUMBER of
    same-category steps still compare equal on the underlying step (issue #53)."""
    return _MORE_STEPS_SUFFIX_RE.sub("", str(step)).strip()


def _struct_identity(f: dict[str, Any]) -> "tuple[str, str, str] | None":
    """The collapse identity of a structural finding: (routed pattern id, dominant-step BASE
    name, dominant category). Two OPT75 siblings that carry the SAME lever on the SAME
    dominant step of the SAME category are duplicate boilerplate — the reader learns nothing
    new from a second full block (issue #53). Dominant CATEGORY is part of the identity by
    design: the base step name almost always fixes the category, so including it can never
    create a FALSE collapse — it only refuses to merge the pathological case where the same
    step name routed to a different cost category (genuinely different remedy framing), which
    should keep its own block. Returns None when the finding lacks a `decomposition` (no
    measured step to key on) so it can never collapse — the anti-drop full block is kept."""
    decomp = f.get("decomposition")
    if not isinstance(decomp, dict):
        return None
    step = decomp.get("dominant_step")
    if not step:
        return None
    return (str(f.get("pattern", "")),
            _dominant_step_base(str(step)),
            str(decomp.get("dominant_category") or ""))


def _leg_measure(f: dict[str, Any]) -> "tuple[str, str]":
    """The `(duration, share)` a collapsed sibling leg contributes to the compact line, as
    the SAME strings its full block's evidence displayed (`158s`, `71%`). Parses the finding's
    `evidence` first (the check p50 shown there is not a standalone field); falls back to the
    structured `decomposition` if the evidence text ever changes shape."""
    ev = str(f.get("evidence") or "")
    dm = _CRIT_DUR_RE.search(ev)
    sm = _CRIT_SHARE_RE.search(ev[dm.end():] if dm else ev)
    dur = f"{dm.group(1)}s" if dm else ""
    share = f"{sm.group(1)}%" if sm else ""
    decomp = f.get("decomposition")
    if isinstance(decomp, dict):
        jp = _num(decomp.get("job_p50_s"))
        sh = _num(decomp.get("dominant_share"))
        if not dur and jp:
            dur = f"{jp:.0f}s"
        if not share and sh is not None:
            share = f"{sh * 100:.0f}%"
    return dur, share


def _collapsed_sibling_line(pairs: list[tuple[str, dict[str, Any]]]) -> list[str]:
    """ONE compact line for the sibling legs whose lever is IDENTICAL to the pole's own
    (same routed pattern + dominant-step base + category). The pole's own structural block
    carries the guardrail/rollout/failure-mode/catalog boilerplate exactly once; repeating it
    per leg said nothing new (issue #53). Each leg still appears by name with its OWN measured
    p50 + share, so no per-leg evidence is lost — only the duplicated boilerplate is dropped."""
    parts: list[str] = []
    for leg, f in pairs:
        dur, share = _leg_measure(f)
        seg = f"`{leg}`"
        if dur and share:
            seg += f" {dur} · {share}"
        elif dur:
            seg += f" {dur}"
        elif share:
            seg += f" {share}"
        parts.append(seg)
    return ["**Sibling legs carry the same lever on the same step** — "
            + ", ".join(parts)
            + "; one fix reshapes all legs (each leg's own p50 · share shown; the "
              "guardrail, rollout, and failure mode above apply unchanged).", ""]


_STATIC_ONLY_MARKER = "<!-- ci-speedup:static-only -->"

_PR_GATING_EVENTS = frozenset({"pull_request", "pull_request_target", "merge_group"})


_CONFIG_ERA_DISCLOSED_MARKER = "measures the previous configuration"
_CONFIG_ERA_NARROWED_MARKER = "narrowed to the current configuration"
_CONFIG_ERA_THIN_MARKER = "treat these numbers as provisional"
_RUNNER_LABEL_ERA_MARKER = "runner labels changed within the sample"
_CONFIG_ERA_OTHER_CHECKS_MARKER = "not measured here"
_RECOVERABLE_RECONCILE_MARKER = "slow-mode/worst-case figure on the PRs where"
_RECONCILE_TOL_S = 1.5


def _iso_age_phrase(iso_from: str, iso_to: str = "") -> str:
    """A human '~N days/hours ago' between two ISO 8601 instants. `iso_to` defaults to the
    audit capture time (or now). 'recently' when the FROM instant can't be parsed or the delta
    is negative; an unparseable/absent TO instant falls back to render-time now (a real age
    phrase, not 'recently') — the disclosure stays honest without depending on a clean parse."""
    def _p(s: str) -> "datetime | None":
        try:
            return datetime.fromisoformat(
                str(s).replace("Z", "+00:00").replace("z", "+00:00"))
        except (ValueError, TypeError):
            return None
    a = _p(iso_from)
    if a is None:
        return "recently"
    b = _p(iso_to) if iso_to else None
    if b is None:
        b = datetime.now(timezone.utc)
    if a.tzinfo is None:
        a = a.replace(tzinfo=timezone.utc)
    if b.tzinfo is None:
        b = b.replace(tzinfo=timezone.utc)
    secs = (b - a).total_seconds()
    if secs < 0:
        return "recently"
    days = int(secs // 86400)
    if days >= 1:
        return f"~{days} day{'s' if days != 1 else ''} ago"
    hours = int(secs // 3600)
    if hours >= 1:
        return f"~{hours} hour{'s' if hours != 1 else ''} ago"
    return "less than an hour ago"


def _era_other_checks_clause(e: dict[str, Any], lead: str, tail: str) -> str:
    """Issue #69: the sentence naming the checks the OTHER configuration adds/removes — the checks
    `collect_runs._era_scope_enumeration` bound OUT of this single-era report (stamped as
    `other_era_checks` on the straddle fact). `lead` frames the direction (adds, for disclosed_pre;
    ran, for post_only) and carries `_CONFIG_ERA_OTHER_CHECKS_MARKER`; `tail` is the re-run / dropped
    coda. Returns a leading-space-prefixed clause, or "" when the fact stamps no other-era checks
    (nothing to name) or predates the #69 stamps (legacy artifact — the caller's era note still
    renders, only the naming clause is absent)."""
    names = [str(n) for n in (e.get("other_era_checks") or []) if str(n)]
    if not names:
        return ""
    listed = ", ".join(f"`{_clean_label(n)}`" for n in names)
    return f" {lead}: {listed} — {tail}."


def _era_fact_spine_relevant(e: dict[str, Any]) -> bool:
    """Issue #116: may this straddle fact carry the GLOBAL "the headline reflects the old/thin
    config" caveat — i.e. does it actually touch the PR-gating spine?

    A straddle whose workflow never gates a PR (neither a developer-timed spine check nor a canonical
    `_PR_TRIGGER_EVENTS` trigger — `pull_request` / `pull_request_target` / `merge_group`) or that
    contributed NO check to the bound enumeration (`kept_checks` + `other_era_checks` both empty)
    cannot affect the headline pole the global caveat impugns: a config change in a push-only /
    cron-only workflow measures stale runner-minutes (the bill-scope note in Data sources still
    discloses that) but does NOT make the merge-wait headline reflect the previous config.

    `collect_runs._era_stamp_spine_relevance` stamps `spine_relevant` once the enumeration is bound
    (folding a developer-timed spine check with the workflow's triggers) — trust it when present. A
    LEGACY artifact predating that stamp is
    re-derived from the enumeration sets ALREADY on the fact (issue #69+): both empty ⇒ spine-
    irrelevant ⇒ suppress. A truly pre-enumeration fact (neither set stamped) is not re-derivable, so
    default to rendering — byte-identical to pre-#116 and matching verify_report's own narrow skip."""
    sr = e.get("spine_relevant")
    if isinstance(sr, bool):
        return sr
    if "kept_checks" in e or "other_era_checks" in e:
        return bool(e.get("kept_checks") or e.get("other_era_checks"))
    return True


def _config_era_disclosure_lines(cp: dict[str, Any], captured_at: str = "") -> list[str]:
    """Issue #66: the config-era disclosure blockquote(s), rendered PROMINENTLY near the
    headline. When a workflow's sample straddled its last-change commit, the engine kept
    ONE era (never both) and stamped the fact in `pr_critical_path.config_eras`; this
    surfaces it so the reader never mistakes a retired-config measurement for the current
    one, nor a narrowed window for a full sample. Returns [] when nothing straddled (the
    byte-identical no-op). Two shapes:
      * `disclosed_pre` — the post-change sample was too thin to drill AND the pre era carried a
        gate-bearing check, so the audit measures the PREVIOUS config: a loud ⚠️ line carrying
        `_CONFIG_ERA_DISCLOSED_MARKER`.
      * `post_only_thin` — the post-change sample was too thin AND the pre era carried NO
        gate-bearing check in the sample (the gate PRs are all post-change, issue #74), so measuring
        the old config is unavailable: the audit measures the NEW config from the thin post sample,
        a loud ⚠️ line carrying `_CONFIG_ERA_THIN_MARKER` (provisional numbers).
      * `post_only` — the audit narrowed to the current config: a lighter note that the
        earlier (retired-config) runs were excluded so no drill-down blends the two."""
    stamped = [e for e in (cp.get("config_eras") or [])
               if isinstance(e, dict) and e.get("workflow_file")]
    if not stamped:
        return []
    runner_eras = [e for e in stamped if e.get("rule") == "runner_label_change"]
    eras = [e for e in stamped if e.get("rule") != "runner_label_change"]
    out: list[str] = []
    for e in runner_eras:
        counts = [x for x in (e.get("runner_label_counts") or [])
                  if isinstance(x, dict) and x.get("label")]
        if len(counts) != 2:
            continue
        wf = _clean_label(str(e.get("workflow_file") or ""))
        job = _clean_label(str(e.get("job") or "gate"))
        first, second = counts
        out += [
            f"> **`{wf}` / `{job}` {_RUNNER_LABEL_ERA_MARKER}.** The identical-workflow sample "
            f"contains `{_clean_label(str(first['label']))}` "
            f"({int(_num(first.get('count')) or 0)} runs) followed by "
            f"`{_clean_label(str(second['label']))}` "
            f"({int(_num(second.get('count')) or 0)} runs); the audit keeps both populations and "
            "discloses the runner-era split rather than treating them as one configuration.",
            ""]
    for e in eras:
        if e.get("rule") != "disclosed_pre":
            continue
        if not _era_fact_spine_relevant(e):
            continue
        wf = _clean_label(str(e.get("workflow_file")))
        ago = _iso_age_phrase(str(e.get("boundary") or ""), captured_at)
        post_n = int(_num(e.get("post_count")) or 0)
        need = int(_num(e.get("sufficiency_min")) or 0)
        multi = " (it also changed earlier in the window; this reflects the configuration in " \
                "effect just before the latest change, not a blend)" if e.get("multi_change") else ""
        adds = _era_other_checks_clause(
            e, f"The new configuration adds checks {_CONFIG_ERA_OTHER_CHECKS_MARKER}",
            "too few post-change runs to measure them yet")
        out += [
            f"> **⚠️ `{wf}` changed {ago} — this audit {_CONFIG_ERA_DISCLOSED_MARKER}.** "
            f"Only {post_n} sampled run{'s' if post_n != 1 else ''} have run since that "
            f"change (fewer than the {need} needed to measure the new config), so the "
            f"headline and every drill-down below reflect the configuration BEFORE it{multi}.{adds} "
            f"Re-run once post-change history accumulates for the current config's numbers.",
            ""]
    for e in eras:
        if e.get("rule") != "post_only_thin":
            continue
        if not _era_fact_spine_relevant(e):
            continue
        wf = _clean_label(str(e.get("workflow_file")))
        ago = _iso_age_phrase(str(e.get("boundary") or ""), captured_at)
        post_n = int(_num(e.get("post_count")) or 0)
        removes = _era_other_checks_clause(
            e, f"The previous configuration ran checks {_CONFIG_ERA_OTHER_CHECKS_MARKER}",
            "the current configuration no longer runs them")
        out += [
            f"> **⚠️ `{wf}` changed {ago} — this audit measures ONLY the new configuration on a "
            f"thin sample.** Only {post_n} sampled run{'s' if post_n != 1 else ''} have run on the "
            f"new configuration (the gate-bearing PRs are all post-change, so there is no pre-change "
            f"gate run to measure the old config) — {_CONFIG_ERA_THIN_MARKER}; re-run as post-change "
            f"history accumulates for stable numbers.{removes}",
            ""]
    for e in eras:
        if e.get("rule") != "post_only":
            continue
        wf = _clean_label(str(e.get("workflow_file")))
        ago = _iso_age_phrase(str(e.get("boundary") or ""), captured_at)
        post_n = int(_num(e.get("post_count")) or 0)
        pre_n = int(_num(e.get("pre_count")) or 0)
        removes = _era_other_checks_clause(
            e, f"The previous configuration ran checks {_CONFIG_ERA_OTHER_CHECKS_MARKER}",
            "the current configuration no longer runs them")
        out += [
            f"> **`{wf}` changed {ago} — {_CONFIG_ERA_NARROWED_MARKER}.** This audit "
            f"measures only the {post_n} run{'s' if post_n != 1 else ''} since that change; "
            f"the {pre_n} earlier run{'s' if pre_n != 1 else ''} measured the retired "
            f"configuration and were excluded so no drill-down blends the two.{removes}",
            ""]
    return out


def _bill_scope_era_note(doc: dict[str, Any]) -> list[str]:
    """Owner UX edit (2026-07-19): the config-era bill-scope methodology note. When a
    workflow's sample straddled its last-change commit, the engine partitions ONLY the PR
    critical-path spine + drill to one era; the runner-minute / cost-spine figures keep the
    FULL sample (they size total compute, not the merge wait), so they still include the
    earlier configuration and a duration-/structure-changing edit blends both layouts.
    Previously folded into the top-matter era blockquote; moved DOWN into 🗄️ Data sources
    (it's methodology, not headline). Rendered only when a straddle is stamped
    (`pr_critical_path.config_eras` non-empty); [] otherwise (byte-identical no-op)."""
    cp = doc.get("pr_critical_path") or {}
    eras = [e for e in (cp.get("config_eras") or [])
            if isinstance(e, dict) and e.get("workflow_file")
            and e.get("rule") != "runner_label_change"]
    if not eras:
        return []
    return [
        "> _The runner-minute / cost-spine figures in this report keep the full sample by "
        "design (they size total compute, not the critical path), so they still include the "
        "earlier configuration; a duration- or structure-changing edit (e.g. a shard split) "
        "blends both layouts._",
        ""]


def _fold_bottom_line(out: list[str], *blocks: list[str]) -> None:
    """Owner UX edit (2026-07-19): the top matter is metadata table → ONE Bottom-line
    blockquote → Contents, and nothing else. Every disclosure that used to render as its
    OWN blockquote between the headline and the Contents (the folded headline claim, the
    config-era caveat, the fileless/managed disclosure, the chain model-check, the "After
    the gate" runner-minute line) folds into the single Bottom-line blockquote that `out`
    already ends with. Each `block` is a list of already-`>`-prefixed markdown lines
    (its internal `""` paragraph breaks become `">"` continuations so no blank line
    splits the quote); empty/whitespace-only blocks are skipped. The Bottom-line block's
    trailing `""` terminator is popped, every block joined with a `">"` separator, and one
    `""` re-added to close the whole quote. Line TEXT is preserved byte-for-byte — the
    claims manifest matches each claim's `rendered` by exact substring and the era guards
    are text-anchored (position-independent), so every claim + verify check stays green."""
    if out and out[-1] == "":
        out.pop()
    for block in blocks:
        lines = list(block)
        while lines and lines[0] == "":
            lines.pop(0)
        while lines and lines[-1] == "":
            lines.pop()
        if not lines:
            continue
        out.append(">")  # blank-line-free separator: keeps it ONE blockquote
        for ln in lines:
            out.append(ln if ln != "" else ">")
    out.append("")


def _success_only_caveat_lines(
        doc: dict[str, Any], pole: dict[str, Any] | None) -> list[str]:
    """Qualify a successful-run headline when its default branch was materially red.

    Collection stamps one entry per workflow from the all-status page it already
    fetched. Only a threshold-qualified stamp renders; thin and healthy populations
    remain data-only so legacy reports and ordinary green repos stay byte-identical.
    """
    if not isinstance(pole, dict):
        return []
    workflow = str(pole.get("workflow_file") or "")
    by_workflow = doc.get("success_only_timing_by_workflow") or {}
    stamp = by_workflow.get(workflow) if isinstance(by_workflow, dict) else None
    if not isinstance(stamp, dict) or stamp.get("status") != "caveat":
        return []
    failed = int(_num(stamp.get("failed_runs")) or 0)
    eligible = int(_num(stamp.get("eligible_runs")) or 0)
    failure_pct = int(_num(stamp.get("failure_pct")) or 0)
    if not workflow or eligible <= 0 or failed <= 0:
        return []
    return [
        "> Measured over successful runs; "
        f"{failure_pct}% ({failed} of {eligible}) of default-branch runs of "
        f"`{_clean_label(workflow)}` failed in the window."
    ]


def _headline_followup_lines(
        doc: dict[str, Any], pole: dict[str, Any] | None,
        floors: list[dict[str, Any]], *, cluster: dict[str, Any] | None = None,
        chain: bool = False, win: float = 0.0) -> list[str]:
    """Explain the already-sized headline ceiling; never collect new timings.

    Ordinary poles reuse the exact binding-floor selection that sized their
    addressable win. Cluster fixes consume the applied cross-workflow bound,
    since sibling legs move together. A chain or population-weighted bound may
    not identify one next check: disclose that instead of fabricating a gate.
    """
    label, seconds = "", 0.0
    if cluster is not None:
        effective = _num(cluster.get("wall_clock_p50_s")) or 0.0
        for bound in reversed(cluster.get("wall_clock_derivation") or []):
            if not isinstance(bound, dict):
                continue
            if bound.get("bound") not in {"cross-workflow", "measured-critical-path"}:
                continue
            if abs((_num(bound.get("to_s")) or 0.0) - effective) > 0.05:
                continue
            match = re.search(r"floor [—-] `([^`]+)` \((\d+(?:\.\d+)?)s\)",
                              str(bound.get("reason") or ""))
            if match:
                label, seconds = match[1], float(match[2])
                if bound["bound"] == "measured-critical-path":
                    matches = [c for c in ((doc.get("pr_critical_path") or {}).get("checks") or [])
                               if _check_name(c) == label]
                    if len(matches) == 1 and matches[0].get("workflow_file"):
                        label = f"{_wf_base(str(matches[0]['workflow_file']))} / {label}"
                else:
                    matches = [t for w, t in (doc.get("per_workflow_timing") or {}).items()
                               if _wf_base(w) == label]
                    if len(matches) == 1 and matches[0].get("long_pole_job"):
                        label += f" / {matches[0]['long_pole_job']}"
                break
    elif pole is not None and not chain and win > 0:
        others = [c for c in floors if _clean_label(_check_name(c)) !=
                  _clean_label(str(pole.get("check", "")))]
        floor = _binding_floor(others, pole.get("_cooccur"), int(pole.get("_gating_n") or 0))
        if floor:
            seconds = _eff_floor_s(floor)
            name = _check_name(floor)
            workflow = str(floor.get("workflow_file") or "")
            label = f"{_wf_base(workflow)} / {name}" if workflow else name
    if label and math.isfinite(seconds) and seconds > 0:
        next_gate = f"After this fix, CI is gated by {_safe_span(_clean_label(label))} at ~{seconds:.0f} s."
    else:
        next_gate = ("The next gate is unavailable from the saved floor evidence; "
                     "re-measure all workflows after the change.")
    return [
        "> **What gates next:** " + next_gate,
        "> This projection assumes the full headline saving is realized; a smaller fix may leave the current gate in place.",
        ">",
        "> **How to check it worked**",
        ">",
        "> - **Measure:** time from the push's first job created to the last job finished, "
        "across **all** workflows the push triggers.",
        "> - **Runs:** at least 2 before and 2 after, plus one unchanged rerun as a noise control.",
        "> - **Don't** sum workflow durations, and don't average per-job ratios. "
        "Both hide a gain on the one workflow that gates.",
        "> - **Caches:** judge cache-touching fixes on the second run after the change.",
    ]


def _required_ladder_lines(cp: dict[str, Any], findings: list[dict[str, Any]]) -> list[str]:
    ladder = cp.get("required_check_ladder") or {}
    checks = ladder.get("checks") or []
    count = ladder.get("sample_n") or 0
    if not checks or not count:
        return []
    lines = ["", "**Required checks by median finish time**",
             "",
             f"Measured from the first required check's start on {count} PR(s) "
             "that ran every required check.", "",
             "| Required check | Median finish | Gap to the check above | Last on |",
             "|---|---:|---:|---:|"]
    for row in checks:
        name = _safe_span(_clean_label(row["check"])).replace("|", "&#124;")
        gap = f'{row["gap_s"]:.1f}s' if row["gap_s"] is not None else "—"
        lines.append(f'| {name} | {row["median_finish_s"]:.1f}s | {gap} | '
                     f'{row["last_n"] / count:.0%} |')
    if ladder.get("tied"):
        next_check = _safe_span(_clean_label(checks[1]["check"]))
        lines += ["", f'**Near-tied poles.** {next_check} finishes just '
                  f'{checks[1]["gap_s"]:.1f}s before the first check at the median.']
    if late := ladder.get("late_optional"):
        shown = ", ".join(
            f'{_safe_span(_clean_label(row["check"]))} '
            f'(+{row["median_after_required_s"]:.1f}s, {row["observed_n"]} PRs)'
            for row in late[:4])
        more = f" and {len(late) - 4} more" if len(late) > 4 else ""
        lines += ["", f"**Non-required checks that end after the required set:** {shown}{more}."]
    sized = [finding for finding in findings if finding.get("required_check_saving")
             and not finding.get("_bmf_held_back") and not finding.get("advisory")]
    if sized:
        lines += ["", "**Saving when changing one required check**", ""]
    for finding in sized:
        stamp = finding["required_check_saving"]
        target = _safe_span(_clean_label(stamp["check"]))
        sibling = _safe_span(_clean_label(stamp["next_check"]))
        gain = _num(finding.get("wall_clock_p50_s")) or 0.0
        fid = finding.get("id", "")
        if not re.fullmatch(r"f[0-9]+", fid):
            continue
        title = _safe_span(_clean_label(str(finding.get("title") or finding["pattern"])))
        lines.append(
            f"- {title} on {target}. Raw step saving estimate: {stamp['raw_step_s']:.1f}s. "
            f"Realizable merge-wait saving: {gain:.1f}s. {sibling} sets the "
            f"{stamp['cap_s']:.1f}s limit. <!-- ci-speedup:required-check-saving {fid} -->")
    return lines + [""]


def _recoverable_reconciliation(ceiling_s: Any, typical_wait_s: Any) -> str:
    """Issue #66 fix 2: a recoverable 'up to ~X' ceiling that EXCEEDS the headline typical
    merge wait is incoherent read alone — a fix cannot give back more than the whole wait a
    TYPICAL PR sees. Reconcile in place: the ceiling is the check's conditional/worst-case
    (slow-mode) figure on the PRs where it IS the pole, which exceeds the typical wait
    because the check runs this long on only a minority of PRs. Returns '' when the ceiling
    is within the wait (no incoherence to reconcile), or when no typical wait is known
    (`w <= 0`) — so a well-behaved report, or one with no rendered wall, is unchanged."""
    c = _num(ceiling_s) or 0.0
    w = _num(typical_wait_s) or 0.0
    if w <= 0 or c <= w + _RECONCILE_TOL_S:
        return ""
    return (f" (This is the {_RECOVERABLE_RECONCILE_MARKER} this check is the pole; it "
            f"exceeds the ~{_clock(w)} typical merge wait because the check runs this long "
            f"on only a minority of PRs — recovering it speeds those PRs, not the median.)")


def _fileless_disclosure_lines(cp: dict[str, Any]) -> list[str]:
    """Issue #12: the fileless/managed status-check disclosure blockquote, framed as PR-lifetime
    status-gating latency (NOT CI compute). Returns [] when nothing is stamped.

    Shared by EVERY render site that can carry the stamp — the measured report, the degenerate
    early-return, AND the static-only body — so the marker phrase `verify_report` binds to and the
    slowest-span format are emitted from ONE place, and no path can silently drop the disclosure
    the engine stamped (the static-only short-circuit used to). The all-fileless flag renders the
    honest degenerate line; otherwise the per-gate "disclosed, not headlined" line."""
    checks = [c for c in (cp.get("fileless_status_checks") or [])
              if isinstance(c, dict) and c.get("name")]
    if not checks:
        return []
    fl = checks[0]
    name = _lbl(_clean_label(str(fl.get("name", ""))))
    span = _clock(_num(fl.get("span_s")))
    n_more = len(checks) - 1
    more = (f" (+{n_more} more fileless status check{'s' if n_more != 1 else ''})"
            if n_more > 0 else "")
    if cp.get("all_checks_fileless"):
        return ["> **Every gating check here is fileless.** On these PRs every tracked check is a "
                "fileless/managed status check (a bot gate, a label gate, or an external app) that "
                "produces no CI workflow job — there is no CI compute to headline as the merge "
                f"wait. The slowest is `{name}` at ~{span}{more}, but that is PR-lifetime "
                "status-gating latency (how long the gate sat open on the PR), not CI wall-clock. "
                "No job-groundable check exists to crown.", ""]
    return [f"> **Fileless status gate (disclosed, not headlined).** `{name}` shows ~{span}{more}, "
            "but that span is PR-lifetime status-gating latency — how long a bot/label/external-app "
            "check sat open on the PR, not CI compute — so it is excluded from the merge-wait "
            "headline above (which measures what CI makes a typical PR wait). It is disclosed here "
            "so the wait is never hidden.", ""]


def _render_static_only(doc: dict[str, Any], captured_at: str = "",
                        cs: "claims.ClaimSet | None" = None) -> str:
    """Report body for a repo with NO measured critical path (no sampled run timing —
    an archived / brand-new / low-activity repo whose Actions history aged out, so
    `pr_critical_path.poles` is empty) but with static-scan findings present.

    Without this, `render` returned a one-line "_No measured critical path_" note and
    silently dropped every static hygiene finding (and shipped a verify-failing
    dead-end). This renders those findings honestly: a "no run history to measure"
    banner, the pre-start queue-wait section, the off-path hygiene appendix, and the
    full provenance + data-sources footer — the same building blocks the measured
    report uses, minus the (unmeasurable) spine.

    Returns "" when there is genuinely nothing static to report, so the caller can fall
    back to the one-line no-critical-path note."""
    repo = doc.get("repo", "repo")
    catalog_url = _build_catalog_url(doc.get("skill_commit_sha"))
    all_findings = _admitted_findings(list(doc.get("findings") or []))
    cs = cs or claims.ClaimSet()
    tier2_lines = _tier2_block(all_findings, catalog_url, cs, doc)
    also_lines, also_count, _also_on_path = _also_noticed_block(
        all_findings, catalog_url, doc=doc)
    queue_lines = _queue_wait_block(
        all_findings, catalog_url,
        commit_clock=(doc.get("pr_critical_path") or {}).get("commit_wall_clock"))
    incomplete = doc.get("scan_incomplete")
    cp = doc.get("pr_critical_path") or {}
    ds = doc.get("data_sources") or {}
    commit_clock = cp.get("commit_wall_clock") or {}
    commit_lines = _commit_wall_disclosure_lines(commit_clock)
    broken = _measurement_is_broken(ds)
    uncredited_lines = _opt79_uncredited_block(doc)
    cache_guard_lines = _cache_sizing_guard_block(doc)
    opt79_off_pole = _opt79_off_pole_block(all_findings, catalog_url, drilled=False)
    withheld_n = sum(1 for _r in _WITHHELD_ROWS
                     if _withheld_candidates_line(doc, _r.doc_key, _r.noun))
    withheld_n += bool(_opt96_unresolved_line(doc))
    withheld_n += bool(_opt98_report_block(doc))
    opt81_n = len(_opt81_findings(all_findings))
    parallel_n = parallel_steps_used(doc.get("parallel_steps"))
    jest_coverage_n = bool(doc.get("jest_coverage_notes"))
    if (not tier2_lines and not also_lines and not queue_lines
            and not incomplete and not broken and not uncredited_lines
            and not cache_guard_lines
            and not withheld_n and not opt79_off_pole and not opt81_n
            and not parallel_n and not jest_coverage_n and not commit_lines):
        return ""  # nothing static to say — caller keeps the one-line note

    sampled = cp.get("sampled_pr_count")
    target = cp.get("sample_target")
    runs_n = ds.get("runs_sampled")
    timed_n = runs_n if isinstance(runs_n, int) and runs_n > 0 else 0
    _no_timing = "no PR run timing" if timed_n else "no run timing"
    if isinstance(sampled, int) and isinstance(target, int) and target:
        scope = f"sampled {sampled} of {target} PRs but found {_no_timing}"
    elif isinstance(runs_n, int):
        scope = f"sampled {runs_n} runs"
    else:
        scope = "found no sampled run timing"
    _wt = doc.get("workflow_triggers")
    _wt = _wt if isinstance(_wt, dict) else {}
    _pr_gating_wfs = [str(w) for w, evs in _wt.items()
                      if isinstance(evs, list) and _PR_GATING_EVENTS.intersection(
                          str(e) for e in evs)]
    no_pr_gating = bool(_wt) and not _pr_gating_wfs
    gh_never_started = ds.get("partial_kind") == "gh_unavailable"
    _static_commit_wall = _num(commit_clock.get("p50_s")) or 0.0

    out: list[str] = [_STATIC_ONLY_MARKER, "",
                      f"# {repo} — why is the merge slow?", ""]
    out += _metadata_table(doc, repo)
    _empty_protection = _configured_empty_protection_line(doc)
    if _empty_protection:
        out += ["> **Where this data comes from**", ">", _empty_protection, ""]
    _static_stop = str(cp.get("sample_stop_reason") or "")
    if _static_stop == "required_suite_empty" and not broken:
        out += ["> [!IMPORTANT]",
                "> **No complete observable required suite.** Completed PR commits "
                "were present, but no commit ran every observable required check. "
                "The report keeps the scoped population empty rather than ranking "
                "unrelated jobs.", ""]
    _outside, _outside_leads = _outside_required_lines(doc, cp, 0.0)
    if _outside_leads:
        out += _outside
    _static_unobservable = ([] if _outside_leads else
                            cp.get("required_checks_unobservable") or [])
    if _static_unobservable:
        _shown = ", ".join(
            f"`{_clean_label(str(name))}`" for name in _static_unobservable[:4])
        _more = (f" +{len(_static_unobservable) - 4} more"
                 if len(_static_unobservable) > 4 else "")
        out += ["> [!IMPORTANT]",
                "> **Required checks are unobservable in Actions job lists:** "
                f"{_shown}{_more}. They remain required-check coverage gaps; the "
                "report does not silently drop them or claim they were timed.", ""]
    out += _coverage_gap_banner(doc.get("scan_incomplete"))
    out += _unresolved_gate_lines(doc.get("pr_critical_path") or {})
    if broken:
        _why = str(ds.get("partial_reason") or "the gh API pass failed").rstrip(".")
        _severe = _derived_partial_kind(ds) not in _PARTIAL_MINOR_KINDS
        _head = ("**Collection FAILED — this is not a quiet repo.**" if _severe else
                 "**Collection was INCOMPLETE — this may not be a quiet repo.**")
        _unnamed = [w for w in _sample_gap_workflows(ds) if w not in _why]
        _named = ""
        if _unnamed:
            _named = (" Workflows MISSING from the sample (their fetch failed, so they "
                      "are absent, not empty): "
                      + ", ".join(f"`{w}`" for w in _unnamed) + ".")
        out += ["> [!IMPORTANT]",
                f"> {_head} {_why}.{_named} ci-speedup "
                "could NOT measure the merge critical path because it could not READ the "
                "run history, so the absence of a spine below is a hole in the data, "
                "**not** evidence that your CI is fast or idle. What follows is "
                "**static-only**: workflow hygiene from pattern analysis, scoped to the "
                "**cloud bill** (runner-minutes), not measured developer wall-clock. "
                + ("A re-run can reach the same time limit on a repository this large."
                   if ds.get("time_limit_reached") else
                   "Re-run when the GitHub API is reachable again (e.g. once a rate limit "
                   "has reset) to get the measured wall-clock critical path."), ""]
    elif _static_stop == "required_suite_empty":
        pass
    elif _static_commit_wall > 0 or commit_lines:
        if commit_clock.get("representative") is False:
            _commit_banner = (
                "> **Commit timing was sampled, but the typical wait was withheld.** "
                "Too few sampled commits had complete workflow job data to publish a "
                "representative typical wait. The disclosure below keeps the incomplete "
                "sample visible without turning its minority into a headline."
            )
        else:
            _commit_banner = (
                "> **Commit-level developer wait was measured, but no per-check spine "
                "could be ranked.** The supplied commit timing still covers workflow "
                "creation through the last completed job, including runner-pickup "
                "queue. The sections below show that full wait and any static findings; "
                "individual long poles remain unavailable because no file-backed pole "
                "was resolved."
            )
        out += ["> [!IMPORTANT]",
                _commit_banner, ""]
    elif no_pr_gating:
        _timed_note = (f" It did sample **{timed_n} timed run(s)** from those non-PR "
                       "workflows — they price the runner-minute findings below."
                       if timed_n else "")
        out += ["> [!IMPORTANT]",
                "> **No PR-gating CI to measure.** None of this repo's current "
                "workflows run on `pull_request` / `pull_request_target` / "
                "`merge_group` — CI here is schedule/push/tag/release-triggered — so "
                "there is no merge critical path to rank: PRs do not wait on these "
                f"workflows.{_timed_note} What follows is **static-only**: workflow "
                "hygiene from pattern analysis, scoped to the **cloud bill** "
                "(runner-minutes), not measured developer wall-clock. If PR-triggered "
                "CI is added later, re-run to get the measured wall-clock critical "
                "path.", ""]
    elif gh_never_started:
        _why = str(ds.get("partial_reason") or "the gh data pass could not start").rstrip(".")
        out += ["> [!IMPORTANT]",
                f"> **Run history was not read.** {_why}. Nothing was measured, so the "
                "absence of a spine below says nothing about whether this repo's CI is "
                "quiet. What follows is **static-only**: workflow hygiene from pattern "
                "analysis, scoped to the **cloud bill** (runner-minutes), not measured "
                "developer wall-clock. Re-run with working gh access to get the measured "
                "wall-clock critical path.", ""]
    else:
        _why_empty = (
            f"the repo has recent Actions runs — {timed_n} sampled — but none from a "
            "PR-gating workflow in the sample window"
            if timed_n else
            "an archived, brand-new, or low-activity repo whose GitHub Actions run "
            "history aged out, or one whose recent PR runs belong to since-deleted "
            "workflows, which ci-speedup excludes")
        out += ["> [!IMPORTANT]",
                f"> **No run history to measure.** ci-speedup {scope} ({_why_empty}), "
                "so it could NOT measure the merge critical path — there is no ranked "
                "spine of what your PRs wait on, and the PR-floor fallback can't synthesize "
                "one without run timing. What follows is **static-only**: workflow hygiene "
                "from pattern analysis, scoped to the **cloud bill** (runner-minutes), not "
                "measured developer wall-clock. Re-run once the repo has recent Actions runs "
                "to get the measured wall-clock critical path.", ""]
    if broken:
        bottom = ["> **Bottom line.** The run history could NOT be read (the gh API "
                  "pass failed), so this report can't rank what a PR waits on before "
                  "the merge — and that silence is a hole in the data, not a verdict "
                  "on your CI."]
    elif _static_stop == "required_suite_empty":
        bottom = ["> **Bottom line.** Completed PR timing was available, but no commit "
                  "ran the whole observable required suite, so this report does not "
                  "rank unrelated jobs as the merge gate."]
    elif no_pr_gating:
        bottom = ["> **Bottom line.** This repo's current workflows never run on PRs, "
                  "so there is no merge wait to rank — the findings below are about "
                  "the cloud bill (runner-minutes), not developer wall-clock."]
    elif gh_never_started:
        bottom = ["> **Bottom line.** The gh data pass never started, so this report "
                  "can't rank what a PR waits on before the merge — a gap in this run, "
                  "not a verdict on your CI."]
    elif commit_clock.get("representative") is False and commit_lines:
        bottom = ["> **Bottom line.** Commit timing was sampled, but the complete "
                  "subset was not representative enough to publish a typical wait."]
    else:
        bottom = ["> **Bottom line.** No PR run timing was available, so this report "
                  "can't rank what a PR waits on before the merge."]
    _commit_bottom = _commit_wait_bottom_line(
        cp.get("commit_wall_clock") or {}, all_findings)
    if _commit_bottom:
        bottom = [_commit_bottom]
    if also_count:
        plural = "s" if also_count != 1 else ""
        _tail = ("fixing them won't change a merge wait — no workflow here gates PRs."
                 if no_pr_gating else
                 "fixing them won't measurably change merge wall-clock until there "
                 "is run timing to measure.")
        bottom.append(f" It does carry **{also_count} static hygiene finding{plural}** "
                      "below — workflow issues found by static analysis that cut the "
                      f"cloud bill (runner-minutes); {_tail}")
    if queue_lines:
        bottom.append(" A **pre-start wait (queue-time)** section is shown below too — "
                      "that IS developer wall-clock (time a PR waits before its jobs "
                      "start), measured independently of the missing critical-path spine.")
    out += ["".join(bottom), ""]
    out += _tier2_bottom_line(all_findings, cs, doc)
    if queue_lines:
        out += ["---", "", *queue_lines]
    if tier2_lines:
        out += ["---", "", *tier2_lines]
    if commit_lines:
        out += ["---", "", *commit_lines]
    out += _opt80_off_pole_tail_block(all_findings, catalog_url, drilled=False)
    if opt79_off_pole:
        out += ["---", "", *opt79_off_pole]
    _o81_lines = _opt81_unrouted_block(_opt81_findings(all_findings), catalog_url)
    if _o81_lines:
        out += ["---", "", *_o81_lines]
    _o83_lines = _opt83_unrouted_block(_opt83_findings(all_findings), catalog_url)
    if _o83_lines:
        out += ["---", "", *_o83_lines]
    _o84_lines = _opt84_unrouted_block(_opt84_findings(all_findings), catalog_url)
    if _o84_lines:
        out += ["---", "", *_o84_lines]
    if also_lines:
        out += ["---", "", *also_lines]
    out += cache_guard_lines
    out += uncredited_lines
    out += _dropped_unprovable_banner(cp.get("dropped_unprovable")
                                      or doc.get("dropped_unprovable"))
    _fileless_lines = _fileless_disclosure_lines(cp)
    if _fileless_lines:
        out += ["---", "", *_fileless_lines]
    _era_lines = _config_era_disclosure_lines(cp, captured_at)
    if _era_lines:
        out += ["---", "", *_era_lines]
    _budget_line = _pr_sample_job_list_budget_line(doc)
    out += _data_sources_footer(doc, repo, lead=[_budget_line] if _budget_line else None)
    out += _starsling_footer()
    return _strip_emdashes(_add_team_lines("\n".join(out)))


_LAST_CLAIMS: claims.ClaimSet | None = None


_OUTSIDE_LEAD_MIN_S = 60.0  # report-defaults: internal
_OUTSIDE_LEAD_MIN_SHARE = 0.1  # report-defaults: internal


def _outside_required_lines(doc: dict[str, Any], cp: dict[str, Any],
                            wait_s: float) -> tuple[list[str], bool]:
    """Required checks that are not GitHub Actions jobs (commit statuses, other apps) are
    absent from every figure below, so say when they pass if that is clearly later, and
    which could not be timed. Returns the lines and whether a time leads the report."""
    outside = _as_dict(_as_dict(doc.get("pr_lifecycle")).get("outside_actions"))
    timed = list(outside.get("names") or [])
    untimed = [n for n in dict.fromkeys([*(cp.get("required_checks_unobservable") or []),
                                         *(cp.get("required_checks_repo_published") or []),
                                         *(outside.get("rare") or [])]) if n not in timed]
    median_s = _num(outside.get("median_s")) or 0.0
    leads = median_s > wait_s + max(_OUTSIDE_LEAD_MIN_S, _OUTSIDE_LEAD_MIN_SHARE * wait_s)

    def shown(names: list[Any]) -> str:
        more = f" +{len(names) - 4} more" if len(names) > 4 else ""
        return ", ".join(f"`{_clean_label(str(n))}`" for n in names[:4]) + more

    if leads:
        rest = f" Not timed: {shown(untimed)}." if untimed else ""
        return ["> [!IMPORTANT]",
                "> **Required checks that are not GitHub Actions jobs last passed "
                f"{_clock(median_s)} after the final commit's checks started.** The clock starts when "
                "the PR was opened or marked ready, if that was later. {shown(timed)} "
                f"must pass before a merge. That is the median across {outside.get('prs')} "
                f"merged PRs (90th percentile {_clock(_num(outside.get('p90_s')) or 0.0)}); the "
                f"last to pass is usually `{_clean_label(str(outside.get('usually_last')))}`. It "
                f"can include waiting for a person or a status posted again.{rest} The figures "
                "below cover only the GitHub Actions jobs, so fixing those alone may not "
                "shorten the full wait.", ""], True
    if untimed:
        return ["> [!IMPORTANT]",
                "> **The merge wait can be longer than this report's figures.** "
                f"{shown(untimed)} must pass before a merge, but "
                f"{'are' if len(untimed) > 1 else 'is'} not among the GitHub Actions jobs this "
                "report read, so the time is not included below.", ""], False
    return [], False


def _unresolved_gate_lines(cp: dict[str, Any]) -> list[str]:
    """Keep the reason beside the gate, independent of sampling footnotes."""
    if cp.get("provenance") != "unresolved" or not cp.get("unresolved_reason"):
        return []
    return ["> **Merge gate unresolved:** " + _clean_label(str(cp["unresolved_reason"])), ""]


def _account_weekly_block(value: Any) -> list[str]:
    """Render caller-supplied account observations without inventing coverage."""
    if not isinstance(value, dict):
        return []
    weeks = [row for row in _as_list(value.get("weeks"))
             if isinstance(row, dict)]
    if not weeks:
        return []
    lines = [
        "## Account-level weekly CI",
        "",
        "> Optional account export. These totals are descriptive context, not "
        "repository-sample extrapolations.",
        "",
        "| Week starting | Runner-hours | Jobs | Merged PRs | Runner-hours / merged PR | Workload change |",
        "| :--- | ---: | ---: | ---: | ---: | :--- |",
    ]
    for row in weeks:
        per_pr = _num(row.get("runner_hours_per_merged_pr"))
        lines.append(
            f"| {_flatten_cell(str(row.get('week_start') or 'unknown'))} "
            f"| {float(_num(row.get('runner_hours')) or 0):.1f} "
            f"| {int(_num(row.get('jobs')) or 0)} "
            f"| {int(_num(row.get('merged_pull_requests')) or 0)} "
            f"| {f'{per_pr:.2f}' if per_pr is not None else 'unavailable'} "
            f"| {_flatten_cell(str(row.get('workload_change') or 'unavailable'))} |")
    lines.append("")
    paired = _as_dict(value.get("paired_comparison"))
    if paired.get("available") is True:
        effect = str(paired.get("runner_minute_effect") or "unsized")
        delta = float(_num(paired.get("runner_minute_delta")) or 0)
        before_n = int(_num(paired.get("before_n")) or 0)
        after_n = int(_num(paired.get("after_n")) or 0)
        workload = _flatten_cell(str(paired.get("workload_change") or "unstated"))
        lines += [
            "**Supplied paired-run comparison (from your export, not a "
            "ci-speedup finding, and not counted in this report's savings):** "
            f"runner-minute {effect}: {delta:.1f} per paired run, comparing "
            f"the median of {before_n} before and {after_n} after runs. "
            f"Workload change: {workload}.",
            "",
        ]
    else:
        reason = _flatten_cell(str(paired.get("reason") or "paired observations unavailable"))
        lines += [f"**Supplied paired-run comparison withheld:** {reason}.", ""]
    return lines


def _bmf_held_back(finding: dict[str, Any]) -> bool:
    """Whether this wall-clock lever can add runner use or unpriced runner cost.

    The catalog's minute-adding mechanisms are enumerated, never guessed from a
    title: OPT24 sharding (every variant), OPT83's sibling-job split, an OPT81
    move to another runner size (except a same-speed downsize), OPT25's
    split-the-slow-leg case, OPT97's own-job move, and an OPT21 edge whose
    measured dependency failures make downstream work start anyway. Levers that
    only remove work keep their treatment whatever their sizing."""
    effect = finding.get("runner_minute_effect")
    effect = effect if isinstance(effect, dict) else {}
    direction = str(effect.get("direction") or "").lower()
    per_run = _num(effect.get("runner_min_per_run"))
    per_month = _num(effect.get("runner_min_per_month"))
    if direction in {"added", "added_cost", "cost", "increase"}:
        return True
    if (per_run is not None and per_run > 0) or (per_month is not None and per_month > 0):
        return direction not in {"saving", "saved", "neutral"}
    pattern = str(finding.get("pattern") or "")
    if (pattern == "OPT24" and (_num(_as_dict(finding.get("selection_sized_shards")).get(
            "sample_runner_min_saved")) or 0) > 0):
        return False  # This plan nets a saving across the observed selection mix.
    if pattern in {"OPT24", "OPT97"}:
        return True
    if pattern == "OPT83":
        stamp = finding.get("independent_steps")
        return (isinstance(stamp, dict)
                and stamp.get("kind") == "opt83_separate_jobs")
    if pattern == "OPT81":
        runner = finding.get("faster_runner")
        runner = runner if isinstance(runner, dict) else {}
        return runner.get("kind") != "opt81_downsize"
    if pattern == "OPT25":
        case = finding.get("opt25_case")
        if case is None:  # collected before the case was stamped: the title names it
            return str(finding.get("title") or "") == "Matrix Leg Imbalance"
        return case == "split-leg"
    if pattern == "OPT21":
        edge = finding.get("opt21_edge_sizing")
        extra = _num(edge.get("extra_runner_min_per_run")) if isinstance(edge, dict) else None
        return extra is not None and extra > 0
    return False


def _bmf_has_held_option(finding: dict[str, Any]) -> bool:
    """Whether a visible finding has one optional minute-adding recipe.

    OPT89's primary build-once handoff removes duplicated compilation, so the
    finding remains useful in the default report. Its optional native-runner
    sharding route is different: each shard repeats runner setup. Count and
    suppress that one route without suppressing the whole finding. A finding
    held back as a whole is counted once, by `_bmf_held_back`.
    """
    return (str(finding.get("pattern") or "") == "OPT89"
            and not _bmf_held_back(finding))


def _bmf_added_cost_line(option: str, reason: str) -> str:
    """Fail-closed runner-minute wording for an unmeasured added job.

    The line names the one option that adds the job: the finding's other routes
    (OPT89's build-once handoff, OPT97's narrower group) add none, so an
    unscoped "added cost" would misstate the whole finding."""
    return f"Runner-minute effect of {option}: added cost, unsized ({reason})."


_BMF_HELD_REMEDY = (
    "Hold this remedy: its catalog fix adds jobs, shards or runners that repeat "
    "checkout and setup and add runner minutes, this report recommends only changes "
    "that save or preserve runner minutes, and a rerun with `--bmf` includes it. "
    "Report the measured cause to the owner and change nothing for it.")
_BMF_LEAF_DEFAULTS: dict[str, dict[str, str]] = {
    "cargo-test-shard": {
        "constraints": (
            "Every added shard repeats compilation, checkout and setup, adding roughly "
            "(N−1) × that floor in runner minutes. Keep the suite in its current job "
            "and keep the full test count."),
        "deliver": _BMF_HELD_REMEDY,
    },
    "android-emulator-shard": {
        "constraints": (
            "Every added emulator shard repeats checkout, setup and the AVD boot, adding "
            "runner minutes. Keep the suite in its current job and keep the full "
            "module and test count."),
        "deliver": _BMF_HELD_REMEDY,
    },
    "playwright-parallel": {
        "constraints": (
            "If the invocations do run serially, restructure so specs run concurrently "
            "in this job without dropping any project coverage or overrunning the "
            "runner. Note CI's default worker count (often = CPU cores). Sharding across "
            "separate CI jobs adds runner minutes and is held back in this report "
            "(`--bmf` includes it)."),
        "deliver": (
            "Once you've confirmed the invocations run serially, run the specs in one "
            "parallel invocation in this job without losing project coverage; "
            "re-measure the e2e step."),
    },
    "pytest-no-xdist": {
        "constraints": (
            "These may be integration tests kept serial ON PURPOSE: parallel workers can "
            "collide on fixed ports or a shared sqlite/Postgres DB, or interleave stdout "
            "under `-s`. Recover the intent from git history before flipping it on. "
            "Before adding `-n logical`, prove per-worker isolation (a unique "
            "port/DB/tmp per `gw` worker); if coverage is collected (`--cov`), merge it "
            "across workers (`coverage combine`) or the report goes partial. If "
            "in-process isolation isn't feasible, stop: sharding across jobs adds runner "
            "minutes and is held back in this report (`--bmf` includes it). Keep "
            "deadline-bound or process-global tests in a serial pre-step, and record "
            "the worker count that actually started rather than only the requested "
            "setting."),
        "deliver": (
            "Run the suite across workers — add `-n logical` (xdist is already a dep) "
            "once per-worker isolation is proven. Keep the full test count and (if "
            "present) a complete merged coverage report; re-measure the step."),
    },
    "benchmark-serial-reruns": {
        "constraints": (
            "The reruns exist to produce stable medians - dropping N or skipping warm "
            "passes REDUCES measurement coverage and can let a real perf regression "
            "slip through. This is a measurement-policy change needing the owner's "
            "sign-off, not a free win: keep a full-sample fallback and, before "
            "lowering N, confirm the gate's medians still match (run old and new side "
            "by side). Parallelising across runners adds runner minutes and is held "
            "back in this report (`--bmf` includes it)."),
        "deliver": (
            "Cut the warm-rerun cost without weakening the regression signal: lower N "
            "only to what the gate's statistics need. Verify the medians match the old "
            "layout and re-measure the step."),
    },
    "gradle-test-parallelism": {
        "constraints": (
            "Tests run in parallel forks must stay ISOLATED: if they share one mutable "
            "working dir (a single TestKit project dir), DB, or fixed port, forks "
            "collide and flake or false-pass. Each fork needs its OWN fresh fixture, "
            "the full test count must be preserved, and this is a test-infra change "
            "needing the owner's sign-off - roll it out alongside the existing serial "
            "task until pass/fail parity holds across several runs. Splitting the "
            "suite across CI jobs adds runner minutes and is held back in this report "
            "(`--bmf` includes it)."),
        "deliver": (
            "Parallelise the suite in this task - set `maxParallelForks` for in-task "
            "fork parallelism, each fork with an isolated fixture; keep a full-suite "
            "fallback, confirm pass/fail parity, and re-measure the step."),
    },
    "lighthouse-serial-audits": {
        "constraints": (
            "Lighthouse scores are noisy. `numberOfRuns` exists so the assertions gate "
            "on a median, not on one jittery run, so cutting it toward 1 trades speed "
            "for a flakier or falsely green budget. Lower it only to what the assertion "
            "aggregation needs, and compare old and new medians side by side first. "
            "The device passes may be deliberate (mobile and desktop budgets differ), "
            "and every URL that carries a budget must keep one. Do NOT run two "
            "Lighthouse passes at the same time on one runner: concurrent audits "
            "compete for the same cores, which skews the scores the budget gates on, "
            "and each `lhci collect` clears the shared `.lighthouseci/` report folder "
            "when it starts. Moving passes onto separate runners repeats checkout, "
            "install and build, so it adds runner minutes and is held back in this "
            "report (`--bmf` includes it)."),
        "deliver": (
            "Cut the audit count to what the budget check needs: fewer runs per URL "
            "only where the assertion aggregation still holds (medians compared old "
            "against new), and a representative URL set per preset. Keep every budget "
            "and assertion gating, confirm a deliberately regressed page still fails "
            "the check, and re-measure the step."),
    },
}
_BMF_ENABLED = True  # set per render(); True outside a render keeps helpers unchanged
_DEFAULT_MINUTE_BUDGET_PERCENT = 5.0

_CONCURRENCY_ORDER_LINE_DEFAULT = (
    "Concurrency order: Use OPT88 to measure and fill the existing job's idle cores. "
    "Before adding workers, confirm that they cannot interfere through a shared "
    "external server."
)
_SHARD_RUNNER_MINUTE_LINE_DEFAULT = (
    "Runner-minute effect: With safe in-job concurrency, runner minutes go down because "
    "the same job finishes sooner. Extra shard jobs repeat checkout and setup and bill "
    "each job, so this report holds that option back; rerun with `--bmf` to include it."
)
_OPT25_SHARD_COUNT_ALTERNATIVES = (
    re.compile(r" or raise the shard count(?= —)"),
    re.compile(r" Then raise this family's shard count\..*$", re.S),
)


def _bmf_default_view(finding: dict[str, Any]) -> dict[str, Any]:
    """A non-held finding as the default mode renders it: OPT25's raise-the-shard-
    count alternative is dropped, so only its neutral remedy is recommended."""
    if str(finding.get("pattern") or "") != "OPT25":
        return finding
    me = finding.get("measured_evidence")
    if not isinstance(me, dict) or not isinstance(me.get("note"), str):
        return finding
    note = me["note"]
    for pattern in _OPT25_SHARD_COUNT_ALTERNATIVES:
        note = pattern.sub("", note)
    if note == me["note"]:
        return finding
    view = dict(finding)
    view["measured_evidence"] = {**me, "note": note}
    return view


def _bmf_concurrency_lines(budget_admitted: bool = False) -> list[str]:
    if _BMF_ENABLED or budget_admitted:
        return [_CONCURRENCY_ORDER_LINE, _SHARD_RUNNER_MINUTE_LINE]
    return [_CONCURRENCY_ORDER_LINE_DEFAULT, _SHARD_RUNNER_MINUTE_LINE_DEFAULT]


_LEAF_CROWN_RE = re.compile(r"<!-- ci-speedup:leaf-crown fix_key=(\S+) -->")


def _minute_budget_total(doc: dict[str, Any]) -> float | None:
    totals = _as_dict(_as_dict(doc.get("runner_minute_spine")).get("totals"))
    value = _num(totals.get("completed_billable_equiv_min_per_month"))
    if value is None:
        value = _num(totals.get("billable_equiv_min_per_month"))
    return value if value is not None and value > 0 else None


def _minute_budget_cost(finding: dict[str, Any], doc: dict[str, Any]) -> float | None:
    effect = _as_dict(finding.get("runner_minute_effect"))
    monthly = _num(effect.get("runner_min_per_month"))
    if monthly is None:
        per_run = _num(effect.get("runner_min_per_run"))
        if per_run is None:
            per_run = _num(_as_dict(finding.get("opt21_edge_sizing")).get(
                "extra_runner_min_per_run"))
        volume = _num(_as_dict(doc.get("per_workflow_monthly_volume")).get(
            str(finding.get("workflow_file") or "")))
        if per_run is not None and per_run > 0 and volume is not None and volume > 0:
            monthly = per_run * volume
    return monthly if monthly is not None and monthly > 0 else None


def _minute_budget_samples(finding: dict[str, Any], doc: dict[str, Any]) -> int | None:
    effect = _as_dict(finding.get("runner_minute_effect"))
    direct = _num(effect.get("sampled_runs"))
    if (direct is None and _num(effect.get("runner_min_per_month")) is None
            and _num(effect.get("runner_min_per_run")) is None):
        direct = _num(_as_dict(finding.get("opt21_edge_sizing")).get(
            "dependency_sampled_runs"))
    if direct is not None and direct > 0:
        return int(direct)
    wf = str(finding.get("workflow_file") or "")
    rows = _as_list(_as_dict(doc.get("runner_minute_spine")).get("rows"))
    values = [int(value) for row in rows if isinstance(row, dict)
              and str(row.get("workflow_file") or "") == wf
              and (value := _num(row.get("sampled_workflow_run_count"))) is not None
              and value > 0]
    return max(values) if values else None


def _minute_budget_job_labels(finding: dict[str, Any], doc: dict[str, Any]) -> set[str]:
    """Runner labels the measured cost spine records for a finding's jobs."""
    wf = str(finding.get("workflow_file") or "")
    jobs = {str(v) for v in _as_list(finding.get("affected_jobs"))}
    labels: set[str] = set()
    for row in _as_list(_as_dict(doc.get("runner_minute_spine")).get("rows")):
        if not isinstance(row, dict) or str(row.get("workflow_file") or "") != wf:
            continue
        name = str(row.get("job_name") or "")
        if name in jobs or any(name.startswith(job + " (") for job in jobs):
            label = str(row.get("runner_label") or "").strip()
            if label:
                labels.add(label)
    return labels


def _minute_budget_queued_pool(finding: dict[str, Any], doc: dict[str, Any]) -> bool:
    """Fail closed when the proposed extra work lands on an already queued pool.

    A pool is a runner label, so OPT43/OPT97 queue evidence in another workflow
    still holds a finding whose jobs run on that label. A finding whose label is
    unknown while any pool queues, or that shares a workflow with queue evidence
    whose label is unknown, is held too."""
    if str(finding.get("pattern") or "") == "OPT97":
        return True
    wf = str(finding.get("workflow_file") or "")
    jobs = {str(v) for v in _as_list(finding.get("affected_jobs"))}
    own_labels = _minute_budget_job_labels(finding, doc)
    for other in _as_list(doc.get("findings")):
        if not isinstance(other, dict) or str(other.get("pattern") or "") not in {
                "OPT43", "OPT97"}:
            continue
        same_wf = str(other.get("workflow_file") or "") == wf
        if same_wf and jobs & {str(v) for v in _as_list(other.get("affected_jobs"))}:
            return True
        queued = _minute_budget_job_labels(other, doc)
        queued.update(str(v).strip() for v in _as_list(
            _as_dict(other.get("single_slot_queue")).get("labels")) if str(v).strip())
        slow = str(_as_dict(other.get("queue_label_comparison")).get(
            "slow_label") or "").strip()
        if slow:
            queued.add(slow)
        if not queued:
            if same_wf:
                return True
            continue
        if not own_labels or own_labels & queued:
            return True
    return False


def _minute_budget_admissions(
    doc: dict[str, Any], percent: float,
) -> tuple[list[dict[str, Any]], float, float, float | None]:
    from runner_pricing import measured_monthly_value, quote_other_added_minutes, quote_runner_move

    dollar_basis = measured_monthly_value(doc)
    in_dollars = dollar_basis is not None
    total = float(dollar_basis) if in_dollars else _minute_budget_total(doc)
    if total is None or percent <= 0:
        return [], 0.0, 0.0, total
    limit = total * percent / 100.0
    candidates = []
    for index, finding in enumerate(_as_list(doc.get("findings"))):
        if not isinstance(finding, dict) or not _bmf_held_back(finding):
            continue
        if _minute_budget_queued_pool(finding, doc):
            continue
        if str(finding.get("pattern") or "") == "OPT81":
            quote = quote_runner_move(finding, doc) if in_dollars else None
            cost = float(quote.monthly_delta) if quote else None
            samples = quote.comparison_samples if quote else None
        else:
            cost = _minute_budget_cost(finding, doc)
            if in_dollars and cost is not None:
                dollars = quote_other_added_minutes(finding, doc, cost)
                cost = float(dollars) if dollars is not None else None
            samples = _minute_budget_samples(finding, doc)
        saved = _num(finding.get("wall_clock_p50_s"))
        if cost is None or samples is None or saved is None or saved <= 0:
            continue
        efficiency = saved / cost if cost > 0 else math.inf
        candidates.append((efficiency, index, finding, cost, samples))
    admitted: list[dict[str, Any]] = []
    used = 0.0
    for _efficiency, _index, finding, cost, samples in sorted(
            candidates, key=lambda row: (-row[0], row[1])):
        addition = max(0.0, cost)
        if used + addition > limit + 1e-9:
            continue
        admitted.append({"finding": finding, "cost": cost, "samples": samples})
        used += addition
    return admitted, used, limit, total


def _budget_number(value: float) -> str:
    return f"{value:,.3f}".rstrip("0").rstrip(".")


def _budget_machine_number(value: float) -> str:
    return f"{value:.3f}".rstrip("0").rstrip(".")


def _agent_local_vitest_block(doc: dict[str, Any]) -> list[str]:
    scopes = [scope for scope in _as_list(doc.get("agent_local_vitest_loop"))
              if isinstance(scope, dict) and all(isinstance(scope.get(key), str)
                  for key in ("directory", "version", "instructions"))]
    if not scopes:
        return []
    return [
        "## Local test loop for coding agents", "",
        "Suggested addition to your agent instructions for these Vitest packages:", "",
        *(f"- `{_flatten_cell(scope['directory'])}` declares Vitest `{_flatten_cell(scope['version'])}` "
          f"and uses `{_flatten_cell(scope['instructions'])}`." for scope in scopes),
        "",
        "1. After each change, run `vitest run --since-last-run` locally to test files affected by the change.",
        "2. Run the full `vitest run` suite before finishing. A test can miss an input it has never loaded.",
        "",
        "Keep CI selection diff-based against the merge base and run the full suite in the "
        "merge queue or on pushes to the default branch. Fresh runners have no last-run state.",
        "",
        "*Unsized suggestion. It is outside the CI findings and savings totals.*",
        "",
    ]


def render(doc: dict[str, Any], *args, bmf: bool = False,
           minute_budget: float = _DEFAULT_MINUTE_BUDGET_PERCENT, **kwargs) -> str:
    """Include lifecycle context and apply the runner-minute recommendation policy."""
    from runner_pricing import measured_monthly_value, quote_runner_move

    global _BMF_ENABLED
    if not math.isfinite(minute_budget) or minute_budget < 0:
        raise ValueError("minute_budget must be a finite non-negative percentage")
    admissions, budget_used, budget_limit, budget_total = (
        ([], 0.0, 0.0, None) if bmf
        else _minute_budget_admissions(doc, minute_budget))
    admitted_ids = {id(row["finding"]) for row in admissions}
    findings = []
    held = 0
    for source in doc.get("findings") or []:
        finding = source
        if isinstance(source, dict) and not bmf:
            if _bmf_held_back(source) and id(source) not in admitted_ids:
                finding = dict(source)
                finding["_bmf_held_back"] = True
                held += 1
            else:
                finding = _bmf_default_view(source)
                if id(source) in admitted_ids:
                    finding = dict(finding)
                    finding["_minute_budget_admitted"] = True
                if _bmf_has_held_option(source):
                    held += 1
        if (doc.get("runner_pricing_version") == 1 and isinstance(source, dict)
                and source.get("pattern") == "OPT81"):
            quote = quote_runner_move(source, doc)
            if quote is not None:
                finding = {**finding, "_runner_move_quote": quote}
        findings.append(finding)
    original_findings = doc.get("findings")
    doc["findings"] = findings
    previous_mode = _BMF_ENABLED
    _BMF_ENABLED = bmf
    try:
        report = _render_core(doc, *args, **kwargs)
    finally:
        _BMF_ENABLED = previous_mode
        if original_findings is None:
            doc.pop("findings", None)
        else:
            doc["findings"] = original_findings
    if not bmf:
        held += sum(1 for key in _LEAF_CROWN_RE.findall(report)
                    if key in _BMF_LEAF_DEFAULTS)
    marker = f"<!-- ci-speedup:bmf enabled={'true' if bmf else 'false'} held={held} -->"
    if any(signal in report for signal in _SPLIT_PROMPT_SIGNALS):
        marker += "\n<!-- ci-speedup:split-job-checklist=v1 -->"
    disclosure = []
    if held:
        disclosure = [
            f"{held} wall-clock lever held back because it adds runner minutes or "
            "changes to an unpriced runner; rerun with `--bmf` to show it."
            if held == 1 else
            f"{held} wall-clock levers held back because they add runner minutes or "
            "change to an unpriced runner; rerun with `--bmf` to show them."
        ]
    budget_lines: list[str] = []
    in_dollars = measured_monthly_value(doc) is not None
    if not bmf and minute_budget > 0 and budget_total is not None:
        axis = "dollar" if in_dollars else "minute"
        marker += (f"\n<!-- ci-speedup:{axis}-budget percent={_budget_machine_number(minute_budget)} "
                   f"used={_budget_machine_number(budget_used)} limit={_budget_machine_number(budget_limit)} "
                   f"admitted={len(admissions)} -->")
        if in_dollars:
            budget_lines = [
                f"Runner-dollar budget: ${budget_used:.2f} of ${budget_limit:.2f} per month used "
                f"({_budget_number(minute_budget)}% of ${budget_total:.2f} measured monthly compute "
                "valued at published GitHub rates).",
            ]
        else:
            budget_lines = [
                f"Runner-minute budget: +{_budget_number(budget_used)} of "
                f"+{_budget_number(budget_limit)} runner-min/mo used "
                f"({_budget_number(minute_budget)}% of "
                f"{_budget_number(budget_total)} measured runner-min/mo).",
            ]
        if admissions:
            heading = "Runner-dollar" if in_dollars else "Runner-minute"
            column = "Estimated runner cost change" if in_dollars else "Added runner-minute cost"
            budget_lines += ["", f"## {heading} budget admissions", "",
                             f"| Finding | {column} |", "| :--- | ---: |"]
            for row in admissions:
                fid = _flatten_cell(str(row["finding"].get("id") or
                                        row["finding"].get("pattern") or "finding"))
                if in_dollars:
                    sign = "-" if row["cost"] < 0 else "+" if row["cost"] > 0 else ""
                    cost = f"{sign}${abs(row['cost']):.4f}/mo"
                else:
                    cost = f"+{_budget_number(row['cost'])} runner-min/mo"
                budget_lines.append(
                    f"| `{fid}` | {cost} (estimate from {row['samples']} sampled runs) |")
    if doc.get("runner_pricing_version") == 1:
        if budget_lines and in_dollars:
            allowance = (f"The shared budget is {_budget_number(minute_budget)}% of measured "
                         f"monthly compute: ${budget_limit:.2f} per month, "
                         f"${budget_used:.2f} of it used by the admitted findings.")
        elif budget_lines:
            allowance = (f"The shared budget is {_budget_number(minute_budget)}% of measured "
                         f"monthly runner minutes: +{_budget_number(budget_limit)} "
                         f"runner-min/mo, +{_budget_number(budget_used)} of it used by "
                         "the admitted findings.")
        else:
            allowance = (f"The shared budget is {_budget_number(minute_budget)}% of measured "
                         "monthly runner cost.")
        rule = (
            "Runner-dollar budget for this fix: apply the shared budget in the report. "
            f"{allowance} "
            "Estimate dollars per run before and after using billed minutes "
            "and a confirmed runner rate. Stop and ask the owner before shipping a change that "
            "would exceed the shared budget or whose cost cannot be established."
        )
        report = re.sub(
            r"(^#### 🤖 Prompt for your coding agent[^\n]*\n\s*```text\n.*?)(\n```)",
            lambda match: match[1] + "\n\n" + rule + match[2], report,
            flags=re.MULTILINE | re.DOTALL,
        )
    first, separator, rest = report.partition("\n\n")
    report = ("\n\n".join([first, marker, *disclosure, *budget_lines, rest])
              if separator else "\n\n".join(
                  [report, marker, *disclosure, *budget_lines]))
    block = pr_lifecycle.render(doc.get("pr_lifecycle"))
    first, separator, rest = report.partition("\n\n")
    report = (first + "\n\n" + block + "\n" + rest
              if separator else report + "\n\n" + block)
    appendix = _account_weekly_block(doc.get("account_weekly")) + _agent_local_vitest_block(doc)
    if appendix:
        footer = "\n\n---\n\nGenerated by"
        head, marker, tail = report.rpartition(footer)
        addition = "\n\n---\n\n" + "\n".join(appendix).rstrip()
        report = (head + addition + marker + tail
                  if marker else report + addition)
    return report


def _minority_gate_tail_block(cp: dict[str, Any]) -> list[str]:
    """Render severe minority tails on the confirmed required closure.

    This is descriptive evidence only: the typical-path headline and every
    savings calculation remain median-based and unchanged.
    """
    if not cp.get("spine_required_scoped"):
        return []
    rows: list[str] = []
    for check in _as_list(cp.get("checks")):
        if not isinstance(check, dict):
            continue
        tail = _as_dict(check.get("minority_tail"))
        p90 = _num(tail.get("p90_s"))
        share = _num(tail.get("tail_share_pct"))
        url = str(tail.get("example_url") or "")
        if p90 is None or share is None or not url:
            continue
        name = _clean_label(str(check.get("name") or "check"))
        marker_id = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-") or "check"
        if marker_id != name:
            marker_id += "-" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:8]
        share_text = f"{share:.0f}" if float(share).is_integer() else f"{share:.1f}"
        rows += [f"<!-- minority-gate-tail:{marker_id} -->",
                 f"> **⏱️ Slow tail on `{_lbl(name)}`:** on ~{share_text}% of PRs this "
                 f"check takes **{_clock(p90)}**; those PRs wait on it. "
                 f"[Example run]({url}). **No saving is credited** - this describes "
                 "the real minority wait that the median hides.", ""]
    if not rows:
        return []
    return ["## ⏱️ Slow tails on merge-blocking checks", "", *rows]


def _default_branch_push_lane_block(doc: dict[str, Any]) -> list[str]:
    """Render post-merge push timing without feeding the merge-gate spine."""
    lane = doc.get("default_branch_push_lane")
    if not isinstance(lane, dict):
        return []
    sampled = int(_num(lane.get("sampled_push_count")) or 0)
    lines = [
        "<!-- ci-speedup:default-branch-push-lane -->",
        "## 📦 After merge, not a merge gate",
        "",
    ]
    status = str(lane.get("status") or "")
    if status == "default_branch_unknown":
        return [
            *lines,
            "Push timing could not be measured because the default branch could not "
            "be determined.",
            "",
        ]
    if status == "run_list_incomplete":
        return [
            *lines,
            "Push timing could not be measured because push run-list coverage was "
            "incomplete.",
            "",
        ]
    pushes_30d = int(_num(lane.get("pushes_30d")) or 0)
    push_word = "push" if pushes_30d == 1 else "pushes"
    if status == "frequency_incomplete":
        lines += [
            f"At least {pushes_30d} {push_word} to the default branch were observed "
            "in the last 30 days; the exact frequency could not be measured.",
            "",
        ]
    else:
        lines += [
            f"{pushes_30d} {push_word} to the default branch in the last 30 days.",
            "",
        ]
    if lane.get("rare") is True:
        lines += [
            "This is a **rare** lane, so its findings are left uncredited.",
            "",
        ]
    if sampled == 0:
        return [
            *lines,
            "No eligible completed pushes to the default branch were sampled in "
            "the window.",
            "",
        ]

    facts = [
        fact for fact in (lane.get("facts") or [])
        if isinstance(fact, dict) and fact.get("partial") is not True
        and (_num(fact.get("wall_s")) or 0) > 0
    ]
    p50 = _num(lane.get("p50_s")) or 0.0
    p90 = _num(lane.get("p90_s")) or 0.0
    if not facts or p50 <= 0 or p90 <= 0:
        return [
            *lines,
            f"Sampled **{sampled}** default-branch push(es), but no complete "
            "commit-wide timing fact was available for this lane.",
            "",
        ]

    typical = min(
        facts,
        key=lambda fact: abs((_num(fact.get("wall_s")) or 0.0) - p50))
    slowest = typical.get("slowest_job") or {}
    next_job = typical.get("next_longest_job") or {}
    lines += [
        f"Across **{len(facts)}** complete sampled pushes, the full per-commit "
        f"wall is p50 **{_clock(p50)}** and p90 **{_clock(p90)}**.",
        "",
    ]
    median_multiple = _num(lane.get("median_projection_multiple")) or 0.0
    worst = lane.get("worst_commit") or {}
    worst_wall = _num(worst.get("wall_s")) or 0.0
    worst_sha = str(worst.get("sha") or "")[:7]
    worst_wf = str(worst.get("workflow_file") or "")
    if median_multiple > 0:
        lines += [
            f"The median per-commit 4x job projection is **{median_multiple:.2f}x**.",
            "",
        ]
    if worst_wall > 0 and worst_sha:
        held_by = f"; `{_wf_base(worst_wf)}` holds its slowest job" if worst_wf else ""
        lines += [
            f"The worst sampled commit is `{worst_sha}` at **{_clock(worst_wall)}**"
            f"{held_by}.",
            "",
        ]
    slow_name = str(slowest.get("name") or "")
    next_name = str(next_job.get("name") or "")
    if slow_name:
        sentence = f"The typical slowest job is `{_lbl(slow_name)}`"
        if next_name:
            sentence += f"; the next-longest independent job is `{_lbl(next_name)}`"
        lines += [sentence + ".", ""]

    projections = [
        value for key, value in typical.items()
        if str(key).startswith("projection_") and isinstance(value, dict)
    ]
    if projections:
        projection = projections[0]
        speedup = _num(projection.get("job_speedup")) or 0.0
        projected = _num(projection.get("projected_s")) or 0.0
        multiple = _num(projection.get("multiple")) or 0.0
        if speedup > 0 and projected > 0 and multiple > 0:
            lines += [
                f"Making `{_lbl(slow_name)}` **{speedup:g}x** faster projects to "
                f"**{_clock(projected)}** (**{multiple:.2f}x**) for the full push.",
                "",
            ]
    drill = lane.get("drill") or {}
    if isinstance(drill, dict) and drill.get("job"):
        drill_job = str(drill.get("job") or "")
        drill_wf = str(drill.get("workflow_file") or "")
        drill_duration = _num(drill.get("duration_s")) or 0.0
        lines += [
            "### 🔬 Slowest push-job drill",
            "",
            f"The representative pole is `{_lbl(drill_job)}` in "
            f"`{_wf_base(drill_wf)}` at **{_clock(drill_duration)}**.",
            "",
        ]
        timeline = drill.get("timeline") or {}
        timed_steps = [
            step for step in (timeline.get("steps") or [])
            if isinstance(step, dict) and (_num(step.get("dur_s")) or 0) > 0
        ]
        if timed_steps:
            lines += ["**Step timeline:**", ""]
            for step in timed_steps:
                lines.append(
                    f"- `{_flatten_cell(str(step.get('name') or 'step'))}`: "
                    f"{_clock(_num(step.get('dur_s')) or 0.0)}")
            lines.append("")
        dominant = str(drill.get("dominant_step") or "")
        if dominant:
            lines += [f"**Dominant step:** `{_flatten_cell(dominant)}`.", ""]
        route = str(drill.get("catalog_route") or drill.get("pattern") or "")
        if route:
            lines += [f"**Catalog route:** {route}.", ""]
        elif drill.get("catalog_status") == "log_unavailable":
            lines += ["**Catalog route:** the representative log was unavailable.", ""]
        else:
            lines += ["**Catalog route:** no pattern matched the representative log.", ""]
        prompt = str(drill.get("agent_prompt") or "")
        if prompt:
            lines += ["#### 🤖 Prompt for your coding agent", "", "```text",
                      *[_fence_safe(line) for line in prompt.splitlines()], "```", ""]
    lines += [
        "These runs start after merge. Their times stay out of the merge-gate "
        "Bottom line, headline, ranked spine and scores.",
        "",
    ]
    return lines


def _record_analysis_disposition(doc: dict[str, Any], key: str, check: str,
                                 status: str, reason: str) -> None:
    """Record and report exactly one outcome for a supplied ``--analysis`` key."""
    rows = doc.setdefault("analysis_dispositions", [])
    if any(str(row.get("key") or "") == key for row in rows if isinstance(row, dict)):
        return
    rows.append({"key": key, "check": check, "status": status, "reason": reason})
    print(f"ci-speedup: --analysis {key or '<unbound>'} {status}"
          + (f" for {check}" if check else "") + f": {reason}", file=sys.stderr)


def _report_unmatched_analysis_dispositions(doc: dict[str, Any],
                                            analyses: dict[str, Any]) -> None:
    """Make unbound and below-the-render-cap analysis keys loud after rendering."""
    seen = {str(row.get("key") or "") for row in doc.get("analysis_dispositions", [])
            if isinstance(row, dict)}
    for key in analyses:
        if key not in seen:
            payload = analyses[key]
            if not isinstance(payload, dict):
                reason = "the analysis JSON is not an object"
            elif payload.get("__analysis_parse_error__"):
                reason = str(payload["__analysis_parse_error__"])
            else:
                reason = "no rendered pole matched this analysis key"
            _record_analysis_disposition(
                doc, key, "", "declined", reason)


def _render_core(doc: dict[str, Any], logs: dict[str, str] | None = None,
           samples: dict[str, dict[str, Any]] | None = None,
           log_runs: dict[str, str] | None = None,
           captured_at: str = "",
           steps: dict[str, dict[str, Any]] | None = None,
           mags: dict[str, dict[str, Any]] | None = None,
           analyses: dict[str, Any] | None = None) -> str:
    global _LAST_CLAIMS
    logs = logs or {}
    samples = samples or {}
    log_runs = log_runs or {}
    steps = steps or {}
    mags = mags or {}
    analyses = analyses or {}
    if analyses:
        doc["analysis_dispositions"] = []
    cs = claims.ClaimSet()
    _LAST_CLAIMS = cs
    cp = doc.get("pr_critical_path") or {}
    push_lane_lines = _default_branch_push_lane_block(doc)

    def _with_push_lane(rendered: str) -> str:
        if not push_lane_lines:
            return rendered
        lane = "\n\n---\n\n" + "\n".join(push_lane_lines).rstrip()
        footer = "\n\n---\n\nGenerated by"
        footer_at = rendered.rfind(footer)
        if footer_at >= 0:
            return rendered[:footer_at].rstrip() + lane + rendered[footer_at:]
        return rendered.rstrip() + lane

    poles = sorted((p for p in (cp.get("poles") or []) if p.get("check")),
                   key=lambda p: -(_num(p.get("p50_s")) or 0.0))
    if not poles:
        _static = _render_static_only(doc, captured_at, cs)
        if _static:
            return _with_push_lane(_static)
        _deg_fileless_lines = _fileless_disclosure_lines(cp)
        _deg_era_lines = _config_era_disclosure_lines(cp, captured_at)
        if _deg_fileless_lines or _deg_era_lines:
            return _with_push_lane(_strip_emdashes("\n".join([
                f"# {doc.get('repo', 'repo')} — why is the merge slow?", "",
                *_unresolved_gate_lines(cp), *_deg_era_lines, *_deg_fileless_lines])))
        return _with_push_lane(_strip_emdashes("\n".join(
            _unresolved_gate_lines(cp) + ["_No measured critical path in this findings JSON._"])))
    repo = doc.get("repo", "repo")
    catalog_url = _build_catalog_url(doc.get("skill_commit_sha"))
    all_findings = _admitted_findings(list(doc.get("findings") or []))
    _ds = doc.get("data_sources") or {}
    shallow_note = ""
    _wall_shallow = _ds.get("shallow_remaining_workflow_count")
    if _wall_shallow is None:
        _wall_shallow = max(
            0, int(_ds.get("capped_workflows") or 0)
            - int(_ds.get("deepened_workflows") or 0))
    _cost_shallow = _ds.get("cost_spine_shallow_workflow_count")
    if _cost_shallow is None:
        _cost_shallow = 0
    if (_wall_shallow or 0) > 0 or (_cost_shallow or 0) > 0:
        parts = []
        if (_wall_shallow or 0) > 0:
            parts.append(
                f"{_wall_shallow} capped workflow(s) still use the shallow "
                f"{_ds.get('shallow_runs')}-run job sample for finding/queue values")
        if (_cost_shallow or 0) > 0:
            parts.append(
                f"{_cost_shallow} runner-minute source workflow(s) still use a shallow "
                f"{_ds.get('shallow_runs')}-run cost-spine sample")
        shallow_note = (
            "Approximate: computed across all workflows, but " + "; ".join(parts)
            + f". Figures can shift run-to-run; re-run with `--shallow-runs "
            f"{_ds.get('max_runs')}` to confirm exact values.")
    queue_lines = _queue_wait_block(
        all_findings, catalog_url, shallow_note,
        commit_clock=cp.get("commit_wall_clock"))
    runner_spine_count = _runner_minute_spine_row_count(doc)
    tier2_lines = _tier2_block(all_findings, catalog_url, cs, doc)

    pole_count, present, npop = _gate_counts(cp)
    if not npop:
        _checks = cp.get("checks") or []
        _pres = {str(c.get("name", "")): int(c.get("present_on") or 0) for c in _checks}
        _denom = int(cp.get("check_present_n_pr") or 0)
        _complete = all(c.get("present_on") is not None for c in _checks)
        if _pres and _denom and _complete:
            present, npop = _pres, _denom

    def _is_file_pole(p: dict[str, Any]) -> bool:
        wf = str(p.get("workflow_file") or "")
        return wf.endswith((".yml", ".yaml")) and bool(p.get("job"))

    def _gatef(p: dict[str, Any]) -> int:
        return pole_count.get(str(p.get("check", "")), 0)

    wf_gate: dict[str, int] = {}
    _gate_checks = cp.get("checks") or []
    if _gate_checks:
        for c in _gate_checks:
            wf = str(c.get("workflow_file") or "")
            if wf.endswith((".yml", ".yaml")):
                wf_gate[wf] = wf_gate.get(wf, 0) + pole_count.get(str(c.get("name", "")), 0)
    else:
        for p in poles:
            if _is_file_pole(p):
                wf = str(p.get("workflow_file", ""))
                wf_gate[wf] = wf_gate.get(wf, 0) + _gatef(p)
    if npop:
        wf_gate = {wf: min(count, npop) for wf, count in wf_gate.items()}

    _gate_span_first = str(cp.get("sample_span_first") or "")[:10]
    _gate_span_last = str(cp.get("sample_span_last") or "")[:10]
    _gate_confidence_contract = (
        "gate_min_count_for_ranking" in cp
        and "sample_distinct_days" in cp
        and bool(_gate_span_first and _gate_span_last)
    )
    for p in poles:
        wf = str(p.get("workflow_file") or "")
        count = wf_gate.get(wf, 0)
        if count and npop and _gate_confidence_contract:
            lo, hi = _gate_interval(count, npop)
            pole_lo, pole_hi = round(lo), round(hi)
            p["_gate_frequency_suffix"] = (
                f" (rough 95% interval {pole_lo}-{pole_hi}%; "
                f"{_gate_span_first} to {_gate_span_last})")
            p["_gate_interval_lo"] = pole_lo
            p["_gate_interval_hi"] = pole_hi
            p["_gate_span_first"] = _gate_span_first
            p["_gate_span_last"] = _gate_span_last

    _displayed_gate_counts: list[int] = []
    for p in poles:
        wf = str(p.get("workflow_file") or "")
        count = wf_gate.get(wf, 0)
        if _is_file_pole(p) and count > 0 and p.get("required_reachable") is not False:
            _displayed_gate_counts.append(count)
    _gate_order_is_supported = (
        _gate_order_supported(_displayed_gate_counts, npop, cp)
        if _gate_confidence_contract and npop and _displayed_gate_counts else None)
    if _gate_order_is_supported is not None:
        for p in poles:
            if "_gate_interval_lo" in p:
                p["_gate_order_supported"] = _gate_order_is_supported

    _required_names = {str(c) for c in (doc.get("required_checks") or [])}
    _required_reachability = {
        str(c.get("name", "")): c.get("required_reachable")
        for c in (cp.get("checks") or []) if isinstance(c, dict)
    }
    _pole_n = {str(c.get("name", "")): c.get("pole_n") for c in (cp.get("checks") or [])}
    _have_pole_n = bool(_pole_n) and all(v is not None for v in _pole_n.values())
    if _pole_n and not _have_pole_n and any(v is not None for v in _pole_n.values()):
        print("⚠ pr_critical_path.checks has pole_n on only SOME checks — the typical/rare split "
              "is falling back to the legacy presence rule, which can disagree with "
              "critical_path_check. Regenerate the findings with the current engine.",
              file=sys.stderr)
    _nfloor = int(cp.get("check_present_n_pr") or 0)

    def _typical_check(name: str) -> bool:
        if _required_reachability.get(name) is False:
            return False
        if name in _required_names:
            return True
        if _have_pole_n:
            if _nfloor < _RARE_PRESENCE_MIN_PR:
                return True
            return int(_pole_n.get(name) or 0) >= _POLE_RECUR_FLOOR
        if npop < _RARE_PRESENCE_MIN_PR:
            return True
        return present.get(name, 0) > npop * _RARE_PRESENCE_FRAC

    def _pole_typical(p: dict[str, Any]) -> bool:
        return (_typical_check(str(p.get("check", "")))
                or (str(p.get("check", "")), str(p.get("workflow_file") or ""))
                in _agg_upstream_typical)

    def _opt_in_rare_check(name: str) -> bool:
        if _typical_check(name):
            return False
        return npop >= _RARE_PRESENCE_MIN_PR and present.get(name, 0) <= npop * _RARE_PRESENCE_FRAC

    _stamp_spine_rare(all_findings, cp.get("checks") or [], _opt_in_rare_check)
    _spine_rare_names = {str(c.get("name", ""))
                         for c in (cp.get("checks") or [])
                         if str(c.get("name", "")) and _opt_in_rare_check(str(c.get("name", "")))}

    _agg_upstream_typical: set[tuple[str, str]] = set()
    for _ap in (p for p in poles if _is_file_pole(p)):
        _ash = _agg_gate_shape(_ap, doc.get("workflow_job_graph"),
                               list(cp.get("checks") or []))
        if not _ash:
            continue
        _ak = (_check_name(_ash["slowest"]),
               str(_ash["slowest"].get("workflow_file") or _ap.get("workflow_file") or ""))
        if _typical_check(str(_ap.get("check", ""))):
            _agg_upstream_typical.add(_ak)

    pole_wfs, file_poles = _select_render_poles(doc, poles)
    _file_all = file_poles
    for p in pole_wfs:
        cooccur, gating_n = _pole_cooccurrence(cp, str(p.get("check", "")))
        p["_cooccur"], p["_gating_n"] = cooccur, gating_n
        p["_per_pr_floor"] = _pole_per_pr_floor(cp, str(p.get("check", "")))
        p["_required_ladder_cap"] = ((cp.get("required_check_ladder") or {}).get(
            "solo_caps") or {}).get(str(p.get("check", "")))
        _pn = str(p.get("check", ""))
        _pwf = str(p.get("workflow_file") or "")
        _matrix_names = {
            str(c.get("name") or c.get("check") or "")
            for c in (cp.get("checks") or [])
            if _same_matrix(_pn, str(c.get("name") or c.get("check") or ""),
                            _pwf, str(c.get("workflow_file") or ""))
        }
        p["_per_pr_matrix_floor"] = (
            _pole_per_pr_floor(cp, _pn, _matrix_names) if len(_matrix_names) >= 2 else None)
        _pnm = str(p.get("check", ""))
        p["_pole_n"] = _pole_n.get(_pnm)
        p["_present"] = present.get(_pnm)
    pole_jobs = {(_wf_base(str(p.get("workflow_file") or "")),
                  _job_base(str(p.get("job") or p.get("check") or "")))
                 for p in pole_wfs}
    admitted_by_id = {f.get("id"): f for f in all_findings
                      if not f.get("_bmf_held_back") and not f.get("advisory")}
    predecessor_levers = {}
    for pole in pole_wfs:
        stages = (pole.get("start_delay") or {}).get("predecessors") or []
        levers = [(lever, stage, admitted_by_id[lever["finding_id"]])
                  for stage in stages for lever in stage.get("levers") or []
                  if lever["finding_id"] in admitted_by_id]
        predecessor_levers[id(pole)] = sorted(levers, key=lambda item: -item[0]["ceiling_s"])
    also_lines, also_count, also_on_path = _also_noticed_block(
        all_findings, catalog_url, shallow_note, pole_jobs, doc=doc,
        spine_rare_names=_spine_rare_names)
    fileless = sorted((p for p in poles if not _is_file_pole(p)),
                      key=lambda p: -_gatef(p))

    _have_confirmed_required_pole = any(
        p.get("required_reachable") is True for p in poles)
    _unconfirmed_required_names = {
        str(p.get("check", "")) for p in poles
        if p.get("required_reachable") is False
    } if _have_confirmed_required_pole else set()
    _headline_poles = [
        p for p in poles
        if str(p.get("check", "")) not in _unconfirmed_required_names
    ] if _unconfirmed_required_names else poles

    top_wf_freq = wf_gate.get(str(pole_wfs[0].get("workflow_file", "")), 0) if pole_wfs else 0
    top_fl_freq = _gatef(fileless[0]) if fileless else 0
    if npop and pole_wfs and top_wf_freq >= top_fl_freq:
        blocker = pole_wfs[0]
    elif npop and fileless and top_fl_freq > top_wf_freq:
        blocker = fileless[0]
    else:
        blocker = _headline_poles[0]
    blocker_is_file = _is_file_pole(blocker)

    checks = cp.get("checks") or []
    headline_checks = [
        c for c in checks
        if str(c.get("name", "")) not in _unconfirmed_required_names
    ] if _unconfirmed_required_names else checks

    def _present(name: str) -> int:
        return present.get(name, 0)

    if npop >= _RARE_PRESENCE_MIN_PR:
        typical = [c for c in headline_checks if _typical_check(str(c.get("name", "")))]
        minority_slow = [c for c in headline_checks
                         if not _typical_check(str(c.get("name", "")))
                         and (_num(c.get("p50_s")) or 0) > (_num(blocker.get("p50_s")) or 0)]
    else:
        typical, minority_slow = list(headline_checks), []
    typical.sort(key=lambda c: -(_num(c.get("p50_s")) or 0.0))
    minority_slow.sort(key=lambda c: -(_num(c.get("p50_s")) or 0.0))
    _file_check_names = {str(p.get("check", "")) for p in _file_all}

    def _ms_is_file(c: dict[str, Any]) -> bool:
        return bool(c.get("workflow_file")) or str(c.get("name", "")) in _file_check_names

    def _ms_freq_demoted(c: dict[str, Any]) -> bool:
        return _have_pole_n and _present(str(c.get("name", ""))) > npop * _RARE_PRESENCE_FRAC

    _req_scoped = cp.get("spine_required_scoped") is True

    if typical:
        src: list[dict[str, Any]] = typical
    elif headline_checks:
        src = sorted(headline_checks, key=lambda c: -(_num(c.get("p50_s")) or 0.0))
    else:  # no per-check list (minimal/static doc) - fall back to headline-eligible poles
        src = [{"name": p.get("check"), "p50_s": p.get("p50_s")}
               for p in _headline_poles]

    floor_pool = (sorted(headline_checks, key=lambda c: -(_num(c.get("p50_s")) or 0.0))
                  if headline_checks else src)

    gate_check = _clean_label(str(blocker.get("check", "")))
    nwf = len(pole_wfs)
    slowest_p50 = _num(src[0].get("p50_s")) if src else _num(blocker.get("p50_s"))
    floor_name = _clean_label(str(src[0].get("name", ""))) if src else gate_check
    floor_p50 = slowest_p50
    if src and slowest_p50 is not None and npop:
        _spresent = present.get(str(src[0].get("name", "")), 0)
        if 0 < _spresent < npop:
            _pop_floor = _population_typical_floor(cp)
            if _pop_floor is not None and _pop_floor < slowest_p50:
                floor_p50 = _pop_floor
    _makespan_p50 = _num((cp.get("chain_summary") or {}).get("makespan_p50_s")) or 0.0
    if _makespan_p50 > 0 and floor_p50 is not None and floor_p50 > _makespan_p50:
        floor_p50 = _makespan_p50
    merge_dur = _clock(floor_p50)
    slowest_dur = _clock(slowest_p50)
    for _p in pole_wfs:
        _p["_typical_wait_s"] = floor_p50
    floor_lowered = floor_p50 != slowest_p50
    gate_is_slowest = (not src) or floor_name == gate_check
    _chs = cp.get("chain_summary") or {}
    _chain_modal = [str(m) for m in (_chs.get("modal_chain") or [])]
    _chain_p50 = _num(_chs.get("chain_p50_s")) or 0.0
    chain_active = len(_chain_modal) >= 2 and _chain_p50 > 0.0
    _chain_label = " → ".join(f"`{_lbl(_clean_label(m))}`" for m in _chain_modal)
    _chain_member_p50s = [_num(c.get("p50_s")) or 0.0
                          for c in (cp.get("checks") or [])
                          if str(c.get("name", "")) in set(_chain_modal)]
    _chain_largest_member = max(_chain_member_p50s, default=0.0)
    _chain_total = _chain_p50
    if _makespan_p50 > 0 and _chain_total > _makespan_p50:
        _chain_total = _makespan_p50
    if _chain_largest_member > _chain_total:
        _chain_total = _chain_largest_member
    _dvg = _num(_chs.get("divergence_pct"))
    _chain_diverges = bool(
        chain_active and _dvg is not None and _makespan_p50 > 0
        and _dvg < -_CHAIN_MAKESPAN_DIVERGENCE_PCT
        and _makespan_p50 > _chain_total + 0.5)
    _wall_dur = (_clock(_makespan_p50) if _chain_diverges else
                 _clock(_chain_total) if chain_active else merge_dur)
    if chain_active:
        merge_dur = _clock(_chain_total)
    if chain_active:
        for p in pole_wfs:
            _rc = str(p.get("check", ""))
            if _rc in set(_chain_modal):
                p["_chain_member"] = {
                    "win_s": _num(_chs.get("chain_win_p50_s")) or 0.0,
                    "stage": _chain_modal.index(_rc) + 1,
                    "len": len(_chain_modal),
                    "label": _chain_label,
                    "merge_dur": _clock(_chain_total),
                    "members": list(_chain_modal),
                }
    withheld_poles = [p for p in pole_wfs if p.get("job_timing_unavailable")]
    all_poles_withheld = bool(pole_wfs) and len(withheld_poles) == len(pole_wfs)
    if chain_active:
        lead = cs.add(claims.Claim(
            kind="headline_chain", subject=" → ".join(_chain_modal),
            fields={"merge_dur": merge_dur, "chain_p50_s": _chain_p50,
                    "chain_wait_p50_s": round(_chain_total, 3),
                    "makespan_p50_s": round(_makespan_p50, 3) if _makespan_p50 else None,
                    "largest_member_p50_s": round(_chain_largest_member, 3),
                    "modal_n": int(_chs.get("modal_n") or 0),
                    "n": int(_chs.get("n") or 0)},
            rendered=_strip_emdashes(
                (f"**{_wall_dur} until all checks finish** — the {_chain_label} "
                 f"`needs:` chain sums to {merge_dur} of serial work, but the observed "
                 "per-PR wall is longer: queue gaps between the stages stretch it past the "
                 f"sum (the longest path on {int(_chs.get('modal_n') or 0)}/"
                 f"{int(_chs.get('n') or 0)} sampled PRs). Budget on the "
                 f"{_wall_dur} wall; the chain sum is for attribution. ")
                if _chain_diverges else
                (f"**{merge_dur} until all checks finish** — the gate is the "
                 f"{_chain_label} chain: `needs:` runs these checks one after "
                 f"another, so their times add up (the longest path on "
                 f"{int(_chs.get('modal_n') or 0)}/{int(_chs.get('n') or 0)} "
                 "sampled PRs). "))))
    elif not npop:
        lead = (f"**{merge_dur} until all checks finish.** A PR waits on the slowest "
                "concurrent check. ")
    elif gate_is_slowest and not floor_lowered:
        lead = cs.add(claims.Claim(
            kind="headline_slowest", subject=gate_check,
            fields={"merge_dur": merge_dur, "slowest_dur": slowest_dur,
                    "gate_check": gate_check, "floor_lowered": floor_lowered},
            rendered=_strip_emdashes(
                f"**{merge_dur} until all checks finish** — `{gate_check}` is the "
                "slowest check a typical PR waits on. ")))
    elif gate_is_slowest:
        _spres = present.get(str(src[0].get("name", "")), 0)
        _pres_minority = bool(npop) and _spres <= npop * _RARE_PRESENCE_FRAC
        lead = cs.add(claims.Claim(
            kind="headline_slowest", subject=gate_check,
            fields={"merge_dur": merge_dur, "slowest_dur": slowest_dur,
                    "gate_check": gate_check, "floor_lowered": floor_lowered,
                    "present": _spres, "npop": npop},
            rendered=(
                _strip_emdashes(
                    f"**{merge_dur} until all checks finish** — `{gate_check}` is the slowest "
                    f"check a typical PR waits on (~{slowest_dur}), but it ran on only "
                    f"{_spres}/{npop} sampled PRs, so a typical PR finishes in {merge_dur}. ")
                if _pres_minority else
                _strip_emdashes(
                    f"**{merge_dur} until all checks finish** — `{gate_check}` is the slowest "
                    f"check a typical PR waits on, but its ~{slowest_dur} is a conditional p50 that "
                    f"overstates the typical wait; across sampled PRs the median PR's slowest check "
                    f"finishes in {merge_dur}. "))))
    elif floor_lowered:
        lead = cs.add(claims.Claim(
            kind="headline_slowest", subject=floor_name,
            fields={"merge_dur": merge_dur, "slowest_dur": slowest_dur,
                    "floor_name": floor_name, "gate_check": gate_check,
                    "present": present.get(str(src[0].get("name", "")), 0), "npop": npop},
            rendered=_strip_emdashes(
                f"**{merge_dur} until all checks finish** — the slowest check a typical PR "
                f"waits on is `{floor_name}` (~{slowest_dur}), but it ran on only "
                f"{present.get(str(src[0].get('name', '')), 0)}/{npop} sampled PRs, so a typical "
                f"PR finishes in {merge_dur}; `{gate_check}` is the check most PRs gate on "
                "(drilled below). ")))
    else:
        lead = cs.add(claims.Claim(
            kind="headline_slowest", subject=floor_name,
            fields={"merge_dur": merge_dur, "slowest_dur": slowest_dur,
                    "floor_name": floor_name, "gate_check": gate_check},
            rendered=_strip_emdashes(
                f"**{merge_dur} until all checks finish** — the slowest check a typical PR "
                f"waits on is `{floor_name}` (~{slowest_dur}); `{gate_check}` is the check "
                "most PRs gate on (drilled below). ")))
    _ms_lead = ([c for c in minority_slow if (_num(c.get("p50_s")) or 0.0) > _chain_total]
                if chain_active else minority_slow)
    if _ms_lead:
        ms = _ms_lead[0]
        ms_name = str(ms.get("name", ""))
        ms_slow = _clock(_num(ms.get("p50_s")))
        if _ms_is_file(ms):
            _seebelow = (" See its long pole below."
                         if any(str(p.get("check", "")) == ms_name for p in pole_wfs) else "")
            if _ms_freq_demoted(ms):
                lead += cs.add(claims.Claim(
                    kind="minority_slow_note", subject=ms_name,
                    fields={"ms_slow": ms_slow, "present": present.get(ms_name, 0), "npop": npop},
                    rendered=_strip_emdashes(
                        f"(`{_clean_label(ms_name)}` is slower (~{ms_slow}) and runs on "
                        f"{present.get(ms_name, 0)}/{npop} sampled PRs, but it's rarely the "
                        "actual slowest check a PR waits on — a heavier concurrent check gates "
                        "ahead of it — so its time is throughput/cost, not merge-wait; unless "
                        f"it's a *required* status check it isn't the gate here.{_seebelow}) ")))
            elif _req_scoped:
                lead += (f"(`{_clean_label(ms_name)}` is slower (~{ms_slow}) and is a "
                         f"*required* gate, but it ran on only {present.get(ms_name, 0)}/{npop} "
                         "sampled PRs — it's path-conditional (path-filtered), so a typical PR "
                         "doesn't wait on it, though it IS the merge pole on the PRs that do "
                         f"run it.{_seebelow}) ")
            else:
                lead += (f"(`{_clean_label(ms_name)}` is slower (~{ms_slow}) but it ran on only "
                         f"{present.get(ms_name, 0)}/{npop} sampled PRs — it looks opt-in / "
                         "conditional (e.g. label-gated), so a typical PR doesn't wait on it and "
                         "its time is throughput/cost, not merge-wait; unless it's a *required* "
                         f"status check it isn't the gate here.{_seebelow}) ")
        else:
            lead += (f"(`{_clean_label(ms_name)}` is slower (~{ms_slow}) but it's an external "
                     "review check — not something a workflow change speeds up — and didn't "
                     "run on the typical sampled PR; unless it's a *required* status check it "
                     "doesn't hold up the merge, so it isn't treated as the gate here; see the "
                     "note below.) ")
    is_pr_floor = cp.get("gate_kind") == "pr_floor_fallback"
    title = (f"# {repo} — why is CI slow on a PR?" if is_pr_floor
             else f"# {repo} — why is the merge slow?")
    out: list[str] = [title, ""]
    out += _metadata_table(doc, repo)

    _limits = _as_dict(doc.get("data_sources"))
    if _limits.get("time_limit_reached") or _limits.get("request_budget_reached"):
        _limit = "time limit" if _limits.get("time_limit_reached") else "request budget"
        _unread = ("" if doc.get("required_checks") is not None else
                   " The required checks were not read, so it cannot say which checks "
                   "block a merge.")
        out += ["> [!IMPORTANT]",
                f"> **Partial data: this run reached its {_limit}.** The figures below use "
                f"only what was read by then ({cp.get('sampled_pr_count') or 0} PR(s) in the "
                f"gate sample), so a slower check may be missing.{_unread} See the coverage "
                "note under Data Sources.", ""]
    out += _coverage_gap_banner(doc.get("scan_incomplete"))
    _shown_wait = (_makespan_p50 if _chain_diverges else
                   _chain_total if chain_active else floor_p50) or 0.0
    _outside, _outside_leads = _outside_required_lines(doc, cp, _shown_wait)
    _floor_banner = _pr_floor_fallback_banner(doc, cp)
    if _outside_leads:  # the checks timed above finish later, so this work does not set the wait
        _floor_banner = [ln.replace(" — the work that sets the developer's merge wait — ",
                                    ", ") for ln in _floor_banner]
    out += _floor_banner + _outside
    out += _unresolved_gate_lines(cp)

    top_fixable = pole_wfs[0] if pole_wfs else None
    win = _pole_addressable(top_fixable, floor_pool) if top_fixable else 0.0
    _chain_win = ((_num(_chs.get("chain_win_p50_s")) or 0.0)
                  if chain_active else 0.0)
    _existing_win = (_chain_win if (chain_active and _chain_win > 0)
                     else (win if (top_fixable is not None and win > 0) else 0.0))
    _cluster_s, _cluster_f = _headline_cluster_lever(all_findings)
    if _cluster_f is not None and _cluster_s > _existing_win + 0.5:
        out += _cluster_headline_bottom_line(_wall_dur, _cluster_s, _cluster_f)
    elif _chain_diverges:
        _cw = (f" Fixing the whole chain is worth up to **~{_clock(_chain_win)}** of that wait "
               "(median of the per-PR headroom; see the drill-downs below)."
               if _chain_win > 0 else "")
        out += [f"> **Bottom line.** A typical PR waits **{_wall_dur}** — the observed per-PR "
                f"wall (p50). The {_chain_label} `needs:` chain sums to only {merge_dur} of "
                "serial work, but queue gaps between its stages stretch the real wait well past "
                f"the sum, so budget on the {_wall_dur} wall and use the chain for attribution."
                + _cw, ""]
    elif chain_active and _chain_win > 0:
        _bound = ("before the next-longest competing path gates instead "
                  if (_num(_chs.get("runner_up_p50_s")) or 0.0) > 0.0
                  else "— it is the only measured path on these PRs ")
        out += [f"> **Bottom line.** A typical PR waits **{merge_dur}** for the "
                f"{_chain_label} chain to finish — the members run in sequence, so "
                "fixing the whole chain is worth up to "
                f"**~{_clock(_chain_win)}** of merge wait {_bound}"
                "(median of the per-PR headroom; per-member headroom varies — "
                "see the drill-downs below).", ""]
    elif chain_active:
        out += [f"> **Bottom line.** A typical PR waits **{merge_dur}** for the "
                f"{_chain_label} chain to finish; a competing path of comparable "
                "length gates the merge just behind it, so shortening the chain "
                "alone buys little — the drill-downs below cover both paths.", ""]
    elif top_fixable is not None and win > 0:
        win_check = _lbl(_clean_label(str(top_fixable.get("check", ""))))
        out += [f"> **Bottom line.** A typical PR waits **{merge_dur}** for all checks "
                f"to finish. The biggest single measured win is **~{_clock(win)}** off "
                f"the slowest fixable check, `{win_check}` — see [Long pole 1]"
                "(#pole-1) for the drill-down to the biggest lever."
                + _recoverable_reconciliation(win, floor_p50), ""]
    elif nwf == 0:
        out += [f"> **Bottom line.** A typical PR waits **{merge_dur}** for all checks "
                "to finish, but every gating check is a managed/external check with no "
                "editable workflow file — there is no workflow to drill or diff.", ""]
    elif all_poles_withheld:
        out += [f"> **Bottom line.** A typical PR waits **{merge_dur}** for all checks "
                "to finish; the pole sections below keep the PR check-run gates visible "
                "and explain why step timing is withheld until a developer-event job "
                "sample exists.", ""]
    else:
        out += [f"> **Bottom line.** A typical PR waits **{merge_dur}** for all checks "
                "to finish; the per-pole drill-downs below trace where that time goes.",
                ""]
    _commit_clock = cp.get("commit_wall_clock") or {}
    _commit_wall = _num(_commit_clock.get("p50_s")) or 0.0
    _commit_queue = _num(_commit_clock.get("queue_p50_s")) or 0.0
    _queue_bottom = _commit_wait_bottom_line(_commit_clock, all_findings)
    if _queue_bottom:
        _keep_framing = bool(chain_active or nwf == 0 or all_poles_withheld)
        _prefix = "> **Bottom line.** "
        for _i in range(len(out) - 1, -1, -1):
            if out[_i].startswith("> **Bottom line.**"):
                if _keep_framing and _queue_bottom.startswith(_prefix):
                    out[_i] = out[_i].rstrip() + " " + _queue_bottom[len(_prefix):]
                else:
                    out[_i] = _queue_bottom
                break
    _confidence_notes: list[str] = []
    if _gate_order_is_supported is False:
        _confidence_notes.append(
            "**Gate-frequency confidence:** this sample's pole order is not supported - "
            "the rough intervals overlap, a positive count is below the minimum of "
            f"{int(cp.get('gate_min_count_for_ranking') or _GATE_MIN_COUNT_FOR_RANKING)}, "
            "or the sample spans only one day. Treat these poles as an unordered set.")
    _bookkeeping = [str(name) for name in (cp.get("bookkeeping_checks") or []) if str(name)]
    if _bookkeeping:
        _cutoff = int(_num(cp.get("gate_bookkeeping_cutoff_s"))
                      or _GATE_BOOKKEEPING_CUTOFF_S)
        _shown = ", ".join(f"`{_lbl(name)}`" for name in _bookkeeping[:8])
        _more = f" and {len(_bookkeeping) - 8} more" if len(_bookkeeping) > 8 else ""
        _confidence_notes.append(
            "**Short bookkeeping jobs (disclosed, excluded from developer-wait poles):** "
            + _shown + _more
            + f". Each measured under {_cutoff}s, so finishing last does not make it a "
              "meaningful merge-wait pole.")
    if _confidence_notes:
        for _i in range(len(out) - 1, -1, -1):
            if out[_i].startswith("> **Bottom line.**"):
                out[_i] += " " + " ".join(_confidence_notes)
                break
    if pole_wfs and pole_wfs[0].get("_pole_group") in {"holds-up", "rare-last"}:
        _pole_one = _lbl(_clean_label(str(pole_wfs[0].get("check", ""))))
        _pole_one_p50_s = _num(pole_wfs[0].get("p50_s")) or 0.0
        _pole_one_p50 = _clock(_pole_one_p50_s)
        _pole_one_head_s, _ = _pole_headline(pole_wfs[0])
        _pole_one_bimodal = _bimodal_slow_mode_story(pole_wfs[0])
        _pole_one_group = (
            "Checks that hold up most PRs"
            if pole_wfs[0].get("_pole_group") == "holds-up"
            else "Long but rarely the last to finish")
        for _i in range(len(out) - 1, -1, -1):
            if out[_i].startswith("> **Bottom line.**"):
                _rest = out[_i][len("> **Bottom line.**"):].lstrip()
                _duration = (
                    f"slow mode **{_clock(_pole_one_head_s)}** "
                    f"(P50 **{_pole_one_p50}**)"
                    if abs(_pole_one_head_s - _pole_one_p50_s) > 0.5
                    else f"P50 **{_pole_one_p50}**")
                out[_i] = (
                    f"> **Bottom line.** Long pole 1, `{_pole_one}`, has {_duration} "
                    f"and is the longest "
                    f"check in **{_pole_one_group}**. "
                    + (f"{_pole_one_bimodal} " if _pole_one_bimodal else "")
                    + _rest)
                break
    _lead_block = [(
        "> **Work-only drill:** " + lead
        if _commit_wall > 0 and _commit_queue > 0 else "> " + lead
    )] if lead.strip() else []
    _model_check = []
    if chain_active and _dvg is not None and abs(_dvg) > 25.0:
        _model_check = ["> *Model check:* the chain-sum wait above differs from the observed "
                        "per-PR wall of the gating checks (p50 "
                        f"~{_clock(_num(_chs.get('makespan_p50_s')))}) by "
                        f"{_dvg:+.0f}% — queue gaps between chain "
                        "stages push the wall above the sum; re-run-inflated member spans "
                        "push the sum above the wall. Budget on the observed wall; use the "
                        "chain for attribution."]
    _commit_wall_block: list[str] = []
    _commit_wall = cp.get("commit_wall_clock") or {}
    _commit_p50 = _num(_commit_wall.get("p50_s"))
    _commit_p90 = _num(_commit_wall.get("p90_s"))
    _commit_facts = [f for f in (_commit_wall.get("facts") or [])
                     if isinstance(f, dict)]

    def _commit_duration(seconds: float) -> str:
        whole = max(0, round(seconds))
        hours, rem = divmod(whole, 3600)
        minutes, secs = divmod(rem, 60)
        return (f"{hours}h {minutes:02d}m {secs:02d}s" if hours
                else f"{minutes}m {secs:02d}s")

    if _commit_p50 is not None and _commit_p90 is not None:
        _complete_commit_facts = [f for f in _commit_facts
                                  if _num(f.get("wall_s")) is not None]
        _basis = (min(_complete_commit_facts,
                      key=lambda f: abs((_num(f.get("wall_s")) or 0.0) - _commit_p50))
                  if _complete_commit_facts else None)
        _p4 = _basis.get("projection_4x") if isinstance(_basis, dict) else None
        _projection_clause = ""
        if isinstance(_p4, dict):
            _projected = _num(_p4.get("projected_s"))
            _multiple = _num(_p4.get("multiple"))
            if _projected is not None and _multiple is not None:
                _projection_clause = (
                    " At the sampled p50 commit, a 4x speedup to its slowest job "
                    f"projects to **{_commit_duration(_projected)}** "
                    f"(**{_multiple:.2f}x**).")
                _median_multiple = _num(
                    _commit_wall.get("median_projection_multiple"))
                _worst = _commit_wall.get("worst_commit") or {}
                _worst_wall = (_num(_worst.get("wall_s"))
                               if isinstance(_worst, dict) else None)
                _worst_sha = (str(_worst.get("sha") or "")[:7]
                              if isinstance(_worst, dict) else "")
                _worst_wf = (str(_worst.get("workflow_file") or "")
                             if isinstance(_worst, dict) else "")
                if _median_multiple is not None:
                    _projection_clause += (
                        " Across commits, the median projection is "
                        f"**{_median_multiple:.2f}x**.")
                if _worst_wall is not None and _worst_sha:
                    _held = ""
                    if (_median_multiple is not None
                            and _median_multiple < _multiple / 2.0 and _worst_wf):
                        _held = f"; `{_wf_base(_worst_wf)}` holds its slowest job"
                    _projection_clause += (
                        f" The worst sampled commit is `{_worst_sha}` at "
                        f"**{_commit_duration(_worst_wall)}**{_held}.")
        _commit_wall_block.append(
            "> **Per-commit PR wait:** p50 "
            f"**{_commit_duration(_commit_p50)}**, p90 "
            f"**{_commit_duration(_commit_p90)}**, from the earliest workflow run "
            "created to the last job completed across every workflow on that commit."
            + _projection_clause)
    _partial_commit_facts = [f for f in _commit_facts if f.get("partial") is True]
    if _partial_commit_facts:
        _missing_commit_workflows = sorted({
            str(wf) for f in _partial_commit_facts
            for wf in (f.get("missing_workflows") or []) if wf
        })
        _named_missing = ", ".join(f"`{_clean_label(wf)}`"
                                   for wf in _missing_commit_workflows)
        _rerun_commit_workflows = sorted({
            str(wf) for f in _partial_commit_facts
            for wf in (f.get("rerun_workflows") or []) if wf
        })
        _named_reruns = ", ".join(f"`{_clean_label(wf)}`"
                                  for wf in _rerun_commit_workflows)
        _partial_reasons = []
        if _named_missing:
            _partial_reasons.append(f"missing {_named_missing}")
        if _named_reruns:
            _partial_reasons.append(f"re-run {_named_reruns}")
        _commit_wall_block.append(
            f"> {len(_partial_commit_facts)} sampled commit(s) were partial"
            + (f" ({'; '.join(_partial_reasons)})" if _partial_reasons else "")
            + "; their observed spans were excluded from these percentiles.")
    if _commit_wall.get("representative") is False and _commit_facts:
        _complete_count = sum(
            _num(f.get("wall_s")) is not None for f in _commit_facts)
        _commit_wall_block.append(
            f"> **Typical wait withheld:** {_complete_count} of "
            f"{len(_commit_facts)} sampled commits were complete. Because the "
            "complete subset is a minority, it is not representative enough to "
            "publish a typical per-commit wait.")
    _upstream_block = []
    upstream = predecessor_levers.get(id(pole_wfs[0]), []) if pole_wfs else []
    if upstream:
        lever, stage, _ = upstream[0]
        seconds = lever["ceiling_s"]
        label = ("Largest opportunity to benchmark"
                 if seconds > max(win, _cluster_s) else "Largest upstream opportunity")
        _upstream_block = [
            f"> **{label}:** {_predecessor_lever_name(lever, stage, _)} "
            f"has {_clock(seconds)} of measured "
            "headroom on the pole's dependency path. This is a ceiling before "
            "competing checks and the replacement work are benchmarked."]
    _trial_by_job = {(o["workflow_file"], o["job"]): o
                     for o in runner_trial.trial_offers(doc, poles=pole_wfs)}
    _top_trial = next((_trial_by_job[key] for p in pole_wfs
                       if (p is blocker or not npop or _pole_typical(p)
                           or (chain_active and str(p.get("check", "")) in _chain_modal))
                       and (key := (str(p.get("workflow_file") or ""),
                                    str(p.get("job") or ""))) in _trial_by_job), None)
    _fold_bottom_line(
        out,
        _lead_block,
        [f"> {runner_trial.headline(_top_trial)}"] if _top_trial else [],
        _upstream_block,
        _model_check,
        _commit_wall_block,
        _success_only_caveat_lines(
            doc,
            next((p for p in poles
                  if _clean_label(str(p.get("check", ""))) == floor_name
                  and p.get("workflow_file")),
                 ({"workflow_file": src[0].get("workflow_file")}
                  if src and src[0].get("workflow_file") else None))),
        _config_era_disclosure_lines(cp, captured_at),
        _fileless_disclosure_lines(cp),
        _headline_followup_lines(
            doc, top_fixable, floor_pool,
            cluster=(_cluster_f if _cluster_f is not None and _cluster_s > _existing_win + 0.5 else None),
            chain=chain_active, win=win),
        _tier2_bottom_line(all_findings, cs, doc),
    )

    queue_count = sum(1 for f in all_findings if _is_wait_finding(f))
    queue_aggregate = bool((_num((cp.get("commit_wall_clock") or {}).get(
        "queue_p50_s")) or 0.0) > 0)
    _t2_ranked = _tier2_source_backed_ranked(all_findings, doc)
    tier2_count = len(_t2_ranked)
    tier2_toc = None
    if _t2_ranked:
        _t2_total = sum(_num(f.get("runner_min_saving")) or 0.0 for f in _t2_ranked)
        _t2_rows = []
        for _i, _f in enumerate(_t2_ranked[:_TIER2_CAP], 1):
            _rmin = _num(_f.get("runner_min_saving")) or 0.0
            _t2_rows.append((_i, _tier2_short_title(_f), _fmt_tier2_saved_min(_rmin)))
        _t2_overflow = max(tier2_count - _TIER2_CAP, 0)
        tier2_toc = {
            "total_min": _fmt_tier2_saved_min(_t2_total),
            "rows": _t2_rows,
            "overflow": _t2_overflow,
        }
    _chain_set = set(_chain_modal) if chain_active else set()
    for p in pole_wfs:
        _demoted_by_schema = (
            not _typical_check(str(p.get("check", "")))
            if _have_pole_n
            else (not _pole_typical(p) and p is not blocker)
        )
        p["_demoted_gate_framing"] = bool(
            npop and _demoted_by_schema
            and str(p.get("check", "")) not in _chain_set)
    _toc_lines = _toc_block(pole_wfs, wf_gate, npop, also_count, pr_floor=is_pr_floor,
                            queue_count=queue_count, queue_aggregate=queue_aggregate,
                            also_on_path=also_on_path,
                            runner_spine_count=runner_spine_count,
                            tier2_toc=tier2_toc,
                            top_is_gate=(gate_is_slowest and not chain_active))
    _toc_at = len(out)
    out += _toc_lines
    out += _required_ladder_lines(cp, all_findings)
    out += _minority_gate_tail_block(cp)

    _supplied_keys = (set(logs) | set(samples) | set(log_runs) | set(steps)
                      | set(mags) | set(analyses))
    pole_owner_keys = _pole_owner_keys(doc, poles, _supplied_keys)
    pole_log_durations: dict[int, float] = {}
    detector_step_notes: dict[int, dict[str, Any]] = {}
    lint_rule_notes: dict[int, dict[str, Any]] = {}
    for entry in (doc.get("data_bundle") or {}).get("logs") or []:
        _p = _pole_for_entry(poles, entry)
        _d = _num(entry.get("duration_s"))
        if _p is not None and (entry.get("detector_withheld_leaf")
                               or _detector_observations(entry)
                               or entry.get("detector_timer_cadence_observation")
                               or entry.get("detector_setup_io_observation")
                               or entry.get("detector_localhost_ipv6_observation")):
            detector_step_notes[id(_p)] = entry
        if _p is not None and (entry.get("detector_lint_rule_observation")
                               or entry.get("detector_lint_rule_profile_missing")):
            lint_rule_notes[id(_p)] = entry
        if _p is not None and _d is not None and _d > 0:
            pole_log_durations[id(_p)] = _d
    _pole_leaves: dict[int, tuple[str | None, dict[str, Any] | None, dict[str, Any] | None]] = {
        id(p): _derive_pole_leaf(p, pole_owner_keys.get(id(p)), logs,
                                  doc.get("test_runner_isolation"),
                                  pole_log_durations.get(id(p)))
        for p in pole_wfs}

    if src:
        if chain_active:
            _l1_lead = (f"Level 1 — checks racing on every PR — except {_chain_label}, which "
                        "run in sequence (`needs:`), so their times ADD on the gate path; the "
                        "merge waits for the slowest:")
        else:
            _l1_lead = "Level 1 — checks racing on every PR; the merge waits for the slowest:"

        def _l1_label(c: dict[str, Any]) -> str:
            nm = _clean_label(str(c.get("name", "")))
            wf = str(c.get("workflow_file") or "")
            if not wf:
                for _p in pole_wfs:
                    if (_clean_label(str(_p.get("check", ""))) == nm
                            and _p.get("workflow_file")):
                        wf = str(_p.get("workflow_file"))
                        break
            base = _wf_base(wf) if wf else ""
            return f"{nm} · {base}" if base else nm

        _l1_src = src[:9]
        def _row_minority(c: dict[str, Any]) -> bool:
            nm = str(c.get("name", ""))
            return (npop >= _RARE_PRESENCE_MIN_PR
                    and 0 < present.get(nm, 0) <= npop * _RARE_PRESENCE_FRAC)
        _l1_min = [_row_minority(c) for c in _l1_src]

        def _mark_minority(lbl: str) -> str:
            clean = _clean_label(lbl)
            if len(clean) + 2 > _LBLW:
                clean = clean[: _LBLW - 3] + "…"
            return clean + " †"

        _rows1 = [((_mark_minority(_l1_label(c)) if m else _l1_label(c)),
                   _num(c.get("p50_s")), None)
                  for c, m in zip(_l1_src, _l1_min)]
        _l1_names = [_clean_label(str(c.get("name", ""))) for c in _l1_src]

        if any(_l1_min):
            _min_clause = (" — rows marked † ran on a minority of sampled PRs (path-conditional "
                           "— they gate only the PRs that trigger them)")
            if chain_active:
                _l1_lead = (f"Level 1 — checks racing on a typical PR — except {_chain_label}, "
                            "which run in sequence (`needs:`), so their times ADD on the gate "
                            f"path; the merge waits for the slowest{_min_clause}:")
            else:
                _l1_lead = ("Level 1 — checks racing on a typical PR; the merge waits for the "
                            f"slowest{_min_clause}:")

        def _minority_legend() -> str:
            parts = [f"`{_clean_label(str(c.get('name', '')))}` ran on "
                     f"{present.get(str(c.get('name', '')), 0)}/{npop}"
                     for c, m in zip(_l1_src, _l1_min) if m]
            return ("† " + "; ".join(parts) + " sampled PRs.") if parts else ""

        _descent = pole_wfs[0] if pole_wfs else None
        _dcheck = _clean_label(str(_descent.get("check", ""))) if _descent else ""
        _d_idx = _l1_names.index(_dcheck) if _dcheck in _l1_names else None

        _l2_steps = sorted((_descent.get("steps") or []) if _descent else [],
                           key=lambda s: -(_num(s.get("p50_s")) or 0.0))[:6]
        _l2_rows = [(str(s.get("step", "")), _num(s.get("p50_s")), None) for s in _l2_steps]
        _check_p50 = (_num(_descent.get("p50_s")) if _descent else None) or 0.0
        _l2_mark = _dom_lead_idx(_l2_steps, str(_descent.get("dominant_category", ""))
                                 if _descent else "")
        _l2_ok = _descent is not None and len(_l2_rows) >= 2

        _l3 = None
        if _descent is not None:
            _dleaf = _pole_leaves.get(id(_descent), (None, None, None))[1]
            _deeper = _dleaf.get("deeper") if _dleaf else None
            if _deeper and len(_deeper[0].get("rows") or []) >= 2:
                _d0 = _deeper[0]
                _dom = str(_descent.get("dominant_step")
                           or (_l2_steps[0].get("step", "step") if _l2_steps else "step"))
                _l3_scale = _d0.get("scale_to_secs")
                if _l3_scale is None and _d0.get("scale_to_step"):
                    _l3_scale = _num(_descent.get("dominant_p50_s")) or 0.0
                _l3 = {
                    "header": f"Level 3 — inside `{_lbl(_dom)}`: {_dleaf['unit_label']}",
                    "rows": _d0["rows"],
                    "note": _d0.get("blocker_note", "") if len(_deeper) == 1 else "",
                    "pct_of": _d0.get("pct_of", "") or "",
                    "scale_to": _l3_scale,
                }

        _cascade = _l2_ok and (_d_idx is not None or len(_rows1) < 2)
        _map: list[str] = ['<a id="long-pole-map"></a>', "", "## 🗺️ Long pole map", "",
                           _HIERARCHY_GLOSSARY, "",
                           "```text"]
        if _cascade:
            _ov = _pole_steps_overlap(_descent, doc)
            _l2_lead = (f"Level 2 — inside {_dcheck}, some steps may run side by side:"
                        if _ov == "maybe" else
                        f"Level 2 — inside {_dcheck}, some steps run side by side:"
                        if _ov else
                        f"Level 2 — inside {_dcheck}, steps run one after another:")
            _fence: list[str] = []
            if len(_rows1) >= 2 and _d_idx is not None:
                _fence += [_l1_lead, ""]
                _emit_level(_fence, _rows1, header_below=_l2_lead, mark=True, mark_idx=_d_idx)
            else:
                _fence += [_l2_lead, ""]
            _emit_level(_fence, _l2_rows,
                        header_below=(_l3["header"] if _l3 else None),
                        mark=True, mark_idx=_l2_mark, pct_denom=_check_p50)
            if _l3:
                _emit_level(_fence, _l3["rows"], header_below=None, mark=True,
                            blocker_note=_l3["note"], pct_of=_l3["pct_of"],
                            scale_to=_l3["scale_to"])
            _l1_drawn = len(_rows1) >= 2 and _d_idx is not None
            _lg = _minority_legend() if _l1_drawn else ""
            _map += [*_fence, "```", "",
                     "Each ◀ marks the blocker the next level opens. Long pole 1 below drills "
                     "the marked step to its root cause and hand-off prompt."]
            _map += (["", _lg] if _lg else []) + [""]
            out += _map
        elif len(_rows1) >= 2:
            _emit_level(_map, _rows1, header_below=None, mark=True)
            _lg = _minority_legend()
            _map += ["```", "",
                     "Inside the gate, its **steps** run in sequence — each **Long pole** "
                     "finding below drills one check's steps down to the addressable lever."]
            _map += (["", _lg] if _lg else []) + [""]
            out += _map

    if minority_slow:
        def _fmt_ms(cs: list[dict[str, Any]]) -> str:
            return ", ".join(
                f"`{_clean_label(str(c.get('name','')))}` (~{_clock(_num(c.get('p50_s')))})"
                for c in cs)
        _file_ms = [c for c in minority_slow[:3] if _ms_is_file(c)]
        _ext_ms = [c for c in minority_slow[:3] if not _ms_is_file(c)]
        _file_ms_freq = [c for c in _file_ms if _ms_freq_demoted(c)]
        _file_ms_pres = [c for c in _file_ms if not _ms_freq_demoted(c)]
        notes = []
        if _file_ms_freq:
            notes.append(cs.add(claims.Claim(
                kind="minority_slow_note",
                subject=", ".join(str(c.get("name", "")) for c in _file_ms_freq),
                fields={"n": len(_file_ms_freq)},
                rendered=_strip_emdashes(
                    "workflow check(s) present on most sampled PRs but rarely the actual "
                    "slowest a PR waits on (a heavier concurrent check gates ahead of "
                    f"them): {_fmt_ms(_file_ms_freq)}"))))
        if _file_ms_pres:
            if _req_scoped:
                notes.append("*required* check(s) that ran on a minority of sampled PRs "
                             "(path-conditional — they gate only the PRs whose paths trigger "
                             f"them, where they ARE the merge pole): {_fmt_ms(_file_ms_pres)}")
            else:
                notes.append("opt-in / conditional workflow check(s) that ran on a minority of "
                             "sampled PRs (label-gated or path-filtered — a typical PR doesn't "
                             f"wait on them): {_fmt_ms(_file_ms_pres)}")
        if _ext_ms:
            notes.append("external / AI review check(s) with no workflow file to fix: "
                         f"{_fmt_ms(_ext_ms)}")
        if _req_scoped and _file_ms:
            _tail = ("The *required* check(s) gate the merge on the PRs that run them — speed "
                     "them to help those PRs.")
            if _ext_ms:
                _tail += (" The external / AI review check(s) have no workflow file to fix — "
                          "make them non-blocking rather than the long pole.")
        else:
            _tail = ("Unless one is a *required* status check it does not gate the merge — treat "
                     "it as throughput/cost (an opt-in job) or make an external check "
                     "non-blocking, rather than the long pole.")
        out += [f"> Also slower on **some** of the sampled PRs (not the typical path, not "
                f"in the Contents critical path): {'; '.join(notes)}. {_tail}", ""]

    _bimodal_poles = {
        str(p.get("check", "")): p.get("bimodal") for p in pole_wfs
        if isinstance(p.get("bimodal"), dict)
    }
    _bimodal_src: list[dict[str, Any]] = []
    for _check in src:
        _joined = dict(_check)
        if not isinstance(_joined.get("bimodal"), dict):
            _joined["bimodal"] = _bimodal_poles.get(str(_joined.get("name", "")))
        _bimodal_src.append(_joined)
    _slow_ranked_names = {
        _clean_label(str(p.get("check", ""))) for p in pole_wfs
        if abs(_pole_headline(p)[0] - (_num(p.get("p50_s")) or 0.0)) > 0.5
    }
    out += _bimodal_note(
        _bimodal_src, _num(blocker.get("p50_s")), _slow_ranked_names)

    opt81_rendered: set[int] = set()
    opt83_rendered: set[int] = set()
    opt84_rendered: set[int] = set()
    opt79_at_pole: set[str] = set()
    for i, p in enumerate(pole_wfs, 1):
        check = _clean_label(str(p.get("check", "")))
        wf_base = _wf_base(p.get("workflow_file", ""))
        head_s, bi_caveat = _pole_headline(p)
        dur = _clock(head_s)
        _raw_check = str(p.get("check", ""))
        _agg_key = pole_owner_keys.get(id(p))
        _agg = None
        if (_pole_leaves[id(p)][1] is None
                and not [f for f in _structural_for_pole(p, all_findings, cp.get("checks"))
                         if str(f.get("pattern", "")) != "OPT75"]):
            _agg = _agg_gate_shape(
                p, doc.get("workflow_job_graph"), list(checks or src),
                steps.get(_agg_key) if _agg_key is not None else None)
        if chain_active and _raw_check in set(_chain_modal) and not _agg:
            _stage = _chain_modal.index(_raw_check) + 1
            role = cs.add(claims.Claim(
                kind="pole_role_line", subject=check,
                fields={"stage": _stage, "chain_len": len(_chain_modal),
                        "dur": dur},
                rendered=_strip_emdashes(
                    f"**Stage {_stage}/{len(_chain_modal)} of the {_chain_label} "
                    f"gate chain.** `needs:` serializes it, so its {dur} ADDS to "
                    "the chain wait in the headline rather than overlapping it; "
                    "time cut here helps until the next-longest competing path "
                    "gates instead.")))
        elif _agg:
            _ag_slow = _clean_label(_check_name(_agg["slowest"]))
            _ag_dur = _clock(_pole_headline(_agg["slowest"])[0])
            _ag_tail = ""
            if _agg["unmeasured"]:
                _ag_tail += (f" ({_count_noun(len(_agg['unmeasured']), 'upstream job')} had no "
                             "measured check timing in this sample, so the slowest upstream "
                             "member could be a heavier one.)")
            if not _agg["steps_known"]:
                _ag_tail += (" (No per-step data was captured for this check; the shape is read "
                             "from its `needs:` structure and its measured P50.)")
            _ag_fields: dict[str, Any] = {}
            if chain_active and _raw_check in set(_chain_modal):
                _stage = _chain_modal.index(_raw_check) + 1
                _ag_fields = {"stage": _stage, "chain_len": len(_chain_modal)}
                _ag_tail += (f" It is stage {_stage}/{len(_chain_modal)} of the {_chain_label} "
                             f"gate chain: `needs:` serializes it after that upstream, so its "
                             f"{dur} adds to the chain wait in the headline.")
            role = cs.add(claims.Claim(
                kind="pole_role_line", subject=check,
                fields={"dur": dur, "job_id": str(_agg["job_id"]),
                        "upstream_n": len(_agg["upstream"]),
                        "upstream_slowest": _ag_slow, "upstream_dur": _ag_dur,
                        **_ag_fields},
                rendered=_strip_emdashes(
                    f"**Aggregation gate — it exists to be the single required check.** Its "
                    f"job (`{_agg['job_id']}`) runs no work of its own ({dur}); it `needs:` "
                    f"{_count_noun(len(_agg['upstream']), 'upstream job')} so one check can "
                    f"stand for all of them. So its {dur} is not the wait — the wait IS that "
                    f"`needs:` upstream, whose slowest measured member is `{_ag_slow}` "
                    f"(~{_ag_dur}). That member, not this check, is the lever."
                    + _ag_tail)))
        elif p.get("required_reachable") is False:
            role = cs.add(claims.Claim(
                kind="pole_role_line", subject=check,
                fields={"dur": dur, "required_reachable": False},
                rendered=("**Could not confirm this check blocks merging.** A sampled "
                          "workflow produced it, so it remains visible, but its display "
                          "name could not be pinned to a required job or anything that job "
                          "needs.")))
        elif p is blocker:
            if not npop:
                role = cs.add(claims.Claim(
                    kind="pole_role_line", subject=check,
                    fields={"dur": dur, "npop": npop},
                    rendered="**The slowest check a PR waits on.**"))
            elif gate_is_slowest:
                role = cs.add(claims.Claim(
                    kind="pole_role_line", subject=check,
                    fields={"dur": dur, "npop": npop},
                    rendered="**The slowest check a typical PR waits on.**"))
            else:
                _others = [c for c in floor_pool
                           if _clean_label(_check_name(c)) != gate_check]
                _bf = (_binding_floor(_others, p.get("_cooccur"),
                                      int(p.get("_gating_n") or 0))
                       if (not floor_lowered and _others) else None)
                _bf_hd, _bf_caveat = _pole_headline(_bf) if _bf is not None else (0.0, "")
                _bf_outfloors = (_bf is not None and bool(_bf_caveat)
                                 and _clean_label(_check_name(_bf)) != floor_name
                                 and _bf_hd > (slowest_p50 or 0.0) + 0.5)
                if _bf_outfloors and str(_bf.get("workflow_file") or ""):
                    _bf_name = _clean_label(_check_name(_bf))
                    _sets_floor = (f"; but `{_bf_name}`'s bimodal slow mode "
                                   f"(~{_clock(_bf_hd)}) runs longer, so it — not "
                                   f"`{floor_name}` — sets the wall-clock floor on slow-mode PRs")
                elif _bf_outfloors:
                    _bf_name = _clean_label(_check_name(_bf))
                    _sets_floor = (f"; but a concurrent check with no workflow file to speed up "
                                   f"here, `{_bf_name}` (~{_clock(_bf_hd)}), runs longer — so it, "
                                   f"not `{floor_name}`, caps the wall-clock floor on slow-mode PRs")
                else:
                    _sets_floor = "" if floor_lowered else ", which sets the wall-clock floor"
                role = (f"**The check most PRs gate on.** A typical PR waits on this most "
                        f"often; the slowest concurrent check is `{floor_name}` "
                        f"(~{slowest_dur}){_sets_floor}.")
        elif npop and not _pole_typical(p):
            _pc = present.get(str(p.get("check", "")), 0)
            if _req_scoped:
                role = (f"**Required · path-conditional — ran on {_pc}/{npop} sampled PRs.** A "
                        f"*required* gate, but only on PRs whose paths trigger it (where its "
                        f"{dur} IS the merge pole); a typical PR doesn't run it, so it's "
                        "demoted below the common gate. Speeding it helps the PRs that run it.")
            elif _have_pole_n:
                _pn = int(_pole_n.get(str(p.get("check", ""))) or 0)
                role = cs.add(claims.Claim(
                    kind="pole_role_line", subject=check,
                    fields={"pole_n": _pn, "present": _pc, "npop": npop, "dur": dur},
                    rendered=_strip_emdashes(
                        f"**Rarely the merge gate — the actual slowest check a PR waits on, on "
                        f"only {_pn}/{npop} sampled PRs.** Present on {_pc}/{npop} PRs, but a "
                        f"slower concurrent check almost always gates ahead of it, so its {dur} is "
                        "throughput/cost, not merge-wait. Speeding it helps only the PRs where it "
                        "IS the pole — it won't move typical merge-wait.")))
            else:
                role = (f"**Opt-in / rare — ran on only {_pc}/{npop} sampled PRs.** Not a check "
                        f"a typical PR waits on, so its {dur} is throughput/cost, not merge-wait. "
                        "Shown for completeness; confirm whether it's label-gated or conditional "
                        "before treating it as merge-blocking.")
        elif i == 1 and not blocker_is_file:
            bn = _clean_label(str(blocker.get("check", "")))
            role = (f"The slowest **fixable** check on a typical PR. The single slowest "
                    f"check overall is `{bn}` ({_clock(_num(blocker.get('p50_s')))}), a "
                    "managed check with no file to fix (see note above). Because that "
                    "managed check runs concurrently and is slower, cutting this pole "
                    "reduces merge wait only on the PRs where it - not the managed "
                    "check - is the actual gate; on the rest the managed check gates "
                    "and must drop first.")
        else:
            def _cn(c: dict[str, Any]) -> str:
                return _clean_label(str(c.get("name") or c.get("check") or ""))
            _pole_wf = str(p.get("workflow_file", ""))
            above = sorted(
                (c for c in src
                 if _eff_floor_s(c) > head_s and _cn(c) != check
                 and not _same_matrix(check, _cn(c),
                                      _pole_wf, str(c.get("workflow_file", "")))),
                key=lambda c: -_eff_floor_s(c))
            if above:
                lead = above[0]
                _lead_floor = _clock(_eff_floor_s(lead))
                role = cs.add(claims.Claim(
                    kind="pole_role_line", subject=_cn(lead),
                    fields={"lead_floor": _lead_floor, "dur": dur},
                    rendered=_strip_emdashes(
                        f"Runs concurrently behind `{_cn(lead)}` "
                        f"({_lead_floor}); it becomes the gate only "
                        f"once every slower concurrent check drops below {dur}.")))
            else:
                role = (f"Runs concurrently — becomes the gate once the slower checks "
                        f"above it drop below {dur}.")
        if (chain_active and _raw_check not in set(_chain_modal)
                and p.get("required_reachable") is not False):
            role += (f" Note: the {_chain_label} chain ({merge_dur}) gates the "
                     "merge ahead of this check — its wall-clock figure applies "
                     "once the chain drops below it.")
        owner_key = pole_owner_keys.get(id(p))

        def _match(d: dict[str, Any], _k: Any = owner_key) -> Any:
            return d.get(_k) if _k is not None else None

        log_text, leaf, offcat_leaf = _pole_leaves[id(p)]
        if leaf is not None and leaf.get("fix_key") == "emulated-image-compile":
            leaf = dict(leaf)
            leaf["runner_minute_effect_line"] = _emulated_runner_minute_effect_line(
                doc, p, leaf)
        sample = _match(samples)
        run_url = _match(log_runs)
        timeline = _match(steps)
        if p.get("non_pr_step_drill"):
            sample = run_url = timeline = None
        if not run_url and isinstance(timeline, dict):
            run_url = timeline.get("run_url") or None
        _coll_step, _coll_dom = _check_step_collision(p, timeline)
        if _coll_step:
            if len(_coll_dom) <= 40:
                _dom_disp = _coll_dom
            else:  # break on a word boundary so the ellipsis never cuts mid-word
                _dom_disp = (_coll_dom[:40].rsplit(" ", 1)[0] or _coll_dom[:39]) + "…"
            role += (f" (the check named `{check}`; its small `{_coll_step}` step below is "
                     f"not the bottleneck — the dominant step is `{_dom_disp}`)")
        mag = None if p.get("non_pr_step_drill") else _match(mags)
        structural = _structural_for_pole(p, all_findings, cp.get("checks"))
        data_driven = _data_driven_for_pole(p, all_findings)
        opt79_pole = _opt79_pole_for(p, all_findings)
        opt82_pole = _opt82_pole_for(p, all_findings)
        structural_specific = _specific_structural(structural)
        generic_structural = (tuple(sorted({str(f.get("pattern", "")) for f in structural}))
                              if structural and not structural_specific
                              and log_text is not None else ())
        catalog_finding = _data_driven_for_pole(p, all_findings, include_modeled_step=True)
        _catalog_covered = bool(structural_specific or catalog_finding
                                or _opt79_pole_covers(opt79_pole) or opt82_pole)
        detector_note = detector_step_notes.get(id(p), {})
        detector_note_lines: list[str] = []
        if withheld := detector_note.get("detector_withheld_leaf"):
            detector_note_lines += [
                f"**Catalog detector:** {_flatten_cell(withheld.get('unit_label', ''))}", ""]
        observations = _detector_observations(detector_note)
        for observation in observations:
            for finding in all_findings:
                if (finding.get("pattern") == observation
                        and finding.get("workflow_file") == detector_note.get("workflow_file")
                        and detector_note.get("job") in (finding.get("affected_jobs") or [])):
                    detector_note_lines += [
                        f"**Catalog observation — {observation}: {_flatten_cell(finding['title'])}**",
                        "", _flatten_cell(finding["evidence"]),
                        f"**Catalog fix recipe:** {_catalog_anchor(catalog_url, [finding])}", ""]
                    if observation == "OPT133" and (source := finding.get("first_use_download_source")):
                        detector_note_lines += [
                            "**Source location:**", "",
                            *_evidence_fence([f"{source['path']}:{source['line']}"]), ""]
                    if observation == "OPT130":
                        detector_note_lines += _hygiene_prompt(
                            observation, finding["title"], [finding],
                            _catalog_anchor(catalog_url, [finding]))
                        detector_note_lines.append("")
                    if observation != "OPT133":
                        break
        if detector_note.get("detector_timer_cadence_observation"):
            for finding in all_findings:
                proof = finding.get("real_timer_cadence")
                if (not isinstance(proof, dict)
                        or finding.get("workflow_file") != detector_note.get("workflow_file")
                        or detector_note.get("job") not in (finding.get("affected_jobs") or [])):
                    continue
                measured_rows = [
                    f"{_num(row.get('seconds')) or 0:g}s  {row.get('name', '')}"
                    for row in proof.get("tests") or [] if isinstance(row, dict)
                ]
                source_rows = [
                    f"{row.get('file', '')}:{row.get('line', '')}  {row.get('name', '')}"
                    for row in proof.get("source") or [] if isinstance(row, dict)
                ]
                detector_note_lines += [
                    "**Test timer cadence observation — OPT19**", "",
                    _flatten_cell(finding["evidence"]), "",
                    *_evidence_fence(measured_rows), "",
                ]
                if source_rows:
                    detector_note_lines += [
                        "**Possible interval in the test or a direct import**", "",
                        *_evidence_fence(source_rows), "",
                    ]
                detector_note_lines += _hygiene_prompt(
                    "OPT19", finding["title"], [finding], _catalog_anchor(catalog_url, [finding]))
                break
        if detector_note.get("detector_setup_io_observation"):
            for finding in all_findings:
                if (finding.get("pattern") == "OPT122"
                        and finding.get("workflow_file") == detector_note.get("workflow_file")
                        and detector_note.get("job") in (finding.get("affected_jobs") or [])):
                    detector_note_lines += [
                        "**Setup overlap observation — OPT122**", "",
                        _flatten_cell(finding["evidence"]), "",
                        *_hygiene_prompt("OPT122", finding["title"], [finding],
                                         _catalog_anchor(catalog_url, [finding])),
                    ]
                    break
        if detector_note.get("detector_localhost_ipv6_observation"):
            for finding in all_findings:
                if (finding.get("pattern") == "OPT127"
                        and finding.get("workflow_file") == detector_note.get("workflow_file")
                        and detector_note.get("job") in (finding.get("affected_jobs") or [])):
                    detector_note_lines += [
                        "**IPv6 loopback observation — OPT127**", "",
                        _flatten_cell(finding["evidence"]), "",
                        *_hygiene_prompt("OPT127", finding["title"], [finding],
                                         _catalog_anchor(catalog_url, [finding])),
                    ]
                    break
        _lint_rule_observed = bool(
            lint_rule_notes.get(id(p), {}).get("detector_lint_rule_observation"))
        _catalog_covered = (_catalog_covered or bool(detector_note.get("detector_withheld_leaf"))
                            or bool(observations)
                            or _lint_rule_observed)
        analysis_was_supplied = owner_key is not None and owner_key in analyses
        offered_analysis = analyses.get(owner_key) if analysis_was_supplied else None
        analysis = None
        decline_reason = ""
        if analysis_was_supplied:
            if p.get("non_pr_step_drill"):
                decline_reason = "non-PR step timings are descriptive only"
            elif _agg:
                decline_reason = "the pole is an aggregation gate with no analysis block"
            elif leaf is not None:
                decline_reason = "a log detector already names the root cause"
            elif structural_specific:
                decline_reason = (
                    "a specific structural catalog pattern already names the root cause")
            elif not generic_structural and _catalog_leaf(offcat_leaf) is not None:
                decline_reason = "a log detector matched a secondary off-category cause"
            elif not generic_structural and (
                    _opt79_pole_covers(opt79_pole) or opt82_pole or catalog_finding
                    or _lint_rule_observed):
                decline_reason = "a specific catalog finding already names the root cause"
            elif not isinstance(offered_analysis, dict):
                decline_reason = "the analysis JSON is not an object"
            elif offered_analysis.get("__analysis_parse_error__"):
                decline_reason = str(offered_analysis["__analysis_parse_error__"])
            elif not isinstance(offered_analysis.get("cause"), str) \
                    or not offered_analysis["cause"].strip():
                decline_reason = "the analysis has no non-empty cause"
            elif not isinstance(offered_analysis.get("prompt"), str) \
                    or not offered_analysis["prompt"].strip():
                decline_reason = "the analysis has no non-empty prompt"
            elif (not isinstance(offered_analysis.get("evidence"), list)
                  or not offered_analysis["evidence"]
                  or not all(isinstance(line, str) and line.strip()
                             for line in offered_analysis["evidence"])):
                decline_reason = "the analysis has no non-empty evidence lines"
            else:
                analysis = offered_analysis
        if analysis_was_supplied and analysis is None:
            _record_analysis_disposition(
                doc, str(owner_key or ""), str(p.get("check") or ""), "declined",
                decline_reason or "the pole is not eligible for gap-fill analysis")
        out.append(f'<a id="pole-{i}"></a>')
        out.append("")
        out.append(f"## {_severity_dot(head_s)} Long pole {i}: "
                   f"{_safe_span(wf_base)} ▸ {_safe_span(check)} — {dur}")
        out.append("")
        _frequency_group = {
            "holds-up": "Checks that hold up most PRs",
            "rare-last": "Long but rarely the last to finish",
            "unconfirmed": "Could not confirm this check blocks merging",
        }.get(str(p.get("_pole_group") or ""))
        if _frequency_group:
            out.append(f"**Frequency group:** {_frequency_group}.")
            out.append("")
        out.append(f"_{role}_" if not role.startswith("**") else role)
        out.append("")
        replay = p.get("replayed_test_results")
        if isinstance(replay, dict):
            cached = replay.get("cached_lines")
            total = replay.get("test_result_lines")
            if isinstance(cached, int) and isinstance(total, int) and total > 0:
                out += [
                    f"**Replayed test results:** {cached} of {total} recognized test-result "
                    "lines came from a result cache. This fetched run is excluded from the "
                    "log-derived pole drill and cross-run magnitude baseline; timing samples "
                    "whose logs were not fetched remain in the jobs-API population.",
                    "",
                ]
        _adv_required_status = _advisory_required_status(
            p, doc.get("required_checks"),
            doc.get("required_checks_advice_complete") is True)
        _adv = _advisory_job_line(
            p, doc.get("workflow_job_graph"), _adv_required_status)
        if _adv:
            out += [_adv, ""]
        p["_advisory_declared"] = bool(_adv)
        p["_advisory_required_status"] = _adv_required_status if _adv else ""
        if leaf is not None:
            out += [_LEAF_CROWN_MARKER.format(fk=str(leaf.get("fix_key", ""))), ""]
            if leaf.get("guarded_step") and leaf.get("guarded_reason"):
                out += [f"**Guarded check:** {_safe_span(leaf['guarded_step'])}. "
                        f"{_flatten_cell(leaf['guarded_reason'])}", ""]
        _bimodal_story = _bimodal_slow_mode_story(p) if i == 1 else ""
        if _bimodal_story:
            out += [f"_{_bimodal_story}_", ""]
        elif bi_caveat:
            out += [bi_caveat, ""]
        out += _timing_spread_report_lines(p)
        delay = p.get("start_delay")
        if delay:
            stages = delay["predecessors"]
            offset = _clock(delay["median_start_offset_s"])
            release = _clean_label(stages[-1]["job"])
            out += [f"Started **{offset}** after the first job began (median). "
                    f"This pole starts after `{release}` on the measured dependency path "
                    f"({delay['sample_count']} of {delay['candidate_count']} sampled runs).", ""]
            path = []
            for stage in stages:
                path.append(f"`{_clean_label(stage['job'])}` "
                            f"({_clock(stage['median_duration_s'])})")
                if stage["median_wait_after_s"]:
                    path.append(f"queue/dispatch ({_clock(stage['median_wait_after_s'])})")
            path.append(f"`{_clean_label(str(p.get('job') or ''))}`")
            out += ["→ " + " → ".join(path), ""]
            for stage in stages:
                stage_steps = stage["timeline"].get("steps") or []
                if stage_steps:
                    out += [f"- `{_clean_label(stage['job'])}` steps:", "```text",
                            " → ".join(f"{_clean_label(str(step['name']))} "
                                       f"({_clock(step['dur_s'])})"
                                       for step in stage_steps), "```", ""]
            out.append("")
            for lever, stage, finding in predecessor_levers.get(id(p), []):
                pattern = lever["pattern"]
                label = f"[{pattern}]({_catalog_anchor(catalog_url, [finding])})"
                out += [f"- {label} {_predecessor_lever_name(lever, stage, finding)}: "
                        f"up to **{_clock(lever['ceiling_s'])}** on the sampled dependency "
                        "path. Benchmark against competing checks and replacement work "
                        "before crediting a saving."]
                saving = _num(finding.get("runner_min_saving")) or 0
                extra = _num(_as_dict(finding.get("opt21_edge_sizing")).get(
                    "extra_runner_min_per_run")) or 0
                ceiling = _num(finding.get("opt13_runner_min_ceiling")) or 0
                if saving > 0:
                    runner_effect = f"runner-minute saving: {_fmt_runner_min(saving)}"
                elif extra > 0:
                    runner_effect = f"up to +{extra:g} runner-minutes per run (added cost)"
                elif ceiling > 0:
                    runner_effect = ("runner-minute saving: at most "
                                     f"{_fmt_runner_min(ceiling)} (uncredited ceiling)")
                elif finding.get("runner_min_no_effect_reason"):
                    reason = _flatten_cell(finding["runner_min_no_effect_reason"])
                    runner_effect = f"no runner-minute change ({reason})"
                else:
                    reason = _flatten_cell(finding.get("runner_min_unsized_reason")
                                           or "replacement work was not benchmarked")
                    runner_effect = f"runner-minute saving: unsized ({reason})"
                out += [f"  **Runner minutes:** {runner_effect}.",
                        f"  **Where:** {_occ_loc(finding)}"]
                if _also_card_holds(also_lines, pattern, _occ_loc(finding)):
                    out.append(f"  Agent prompt: see the {pattern} card in Also noticed.")
            if predecessor_levers.get(id(p)):
                out.append("")
        out += _shard_floor_report_lines(p)
        out += detector_note_lines
        _lint_rule = lint_rule_notes.get(id(p), {})
        if _lint_rule.get("detector_lint_rule_observation"):
            for finding in all_findings:
                if (finding.get("pattern") == "OPT123"
                        and finding.get("workflow_file") == _lint_rule.get("workflow_file")
                        and _lint_rule.get("job") in (finding.get("affected_jobs") or [])):
                    out += ["**Catalog observation - OPT123**", "",
                            _flatten_cell(finding["evidence"]),
                            f"**Catalog fix recipe:** {_catalog_anchor(catalog_url, [finding])}", ""]
                    break
        if not _agg and _advisory_required_status(
            p, doc.get("required_checks"), doc.get("required_checks_complete") is True,
        ) == "required":
            out += _secondary_step_observations(p)
        if _agg:
            _ag_wf = str(_agg["slowest"].get("workflow_file") or p.get("workflow_file") or "")
            _ag_raw = _check_name(_agg["slowest"])
            _ag_pole_i = next(
                (j for j, pw in enumerate(pole_wfs, 1)
                 if _check_name(pw) == _ag_raw
                 and str(pw.get("workflow_file") or "") == _ag_wf), None)
            if _ag_pole_i is not None:
                out += [f"**➡️ Where the wait actually is:** [Long pole {_ag_pole_i}]"
                        f"(#pole-{_ag_pole_i}) drills `{_ag_slow}` ({_ag_dur}) - the slowest "
                        "measured member of this gate's `needs:` upstream. Attack it there; "
                        "this check follows it down for free.", ""]
            else:
                out += [f"**➡️ Where the wait actually is:** `{_ag_slow}` ({_ag_dur}), the "
                        "slowest measured member of this gate's `needs:` upstream. It is not "
                        "among the long poles drilled in this report (it ranks below them, or "
                        "its own job timing wasn't sampled), so there is no step-level drill "
                        "for it here - a re-run that samples it will drill it. Attack it "
                        "there; this check follows it down for free.", ""]
            out += _opt80_tail_block(_opt80_tail_for(p, all_findings), catalog_url)
            for _o83 in _opt83_for_pole(p, all_findings):
                if id(_o83) not in opt83_rendered:
                    opt83_rendered.add(id(_o83))
                    out += _opt83_card(_o83, catalog_url)
            for _o84 in _opt84_for_pole(p, all_findings):
                if id(_o84) not in opt84_rendered:
                    opt84_rendered.add(id(_o84))
                    out += _opt84_card(_o84, catalog_url)
            continue
        out += _floor_note(p, floor_pool)
        out += _opt80_tail_block(_opt80_tail_for(p, all_findings), catalog_url)
        dd_on_path = any(not f.get("spine_rare") for f in data_driven)
        out += ["```text", *_pole_waterfall(p, leaf, timeline,
                                            log_present=log_text is not None,
                                            analysis_present=bool(analysis),
                                            structural_present=(bool(structural)
                                                                and not generic_structural),
                                            generic_structural=generic_structural,
                                            data_driven_present=bool(data_driven),
                                            data_driven_on_path=dd_on_path,
                                            data_driven_patterns=tuple(sorted(
                                                {str(f.get("pattern", ""))
                                                 for f in data_driven})),
                                            opt79_present=bool(_opt79_pole_covers(opt79_pole)),
                                            opt82_present=bool(opt82_pole),
                                            opt123_present=_lint_rule_observed,
                                            offcategory_present=(
                                                not generic_structural
                                                and _catalog_leaf(offcat_leaf) is not None),
                                            steps_overlap=_pole_steps_overlap(
                                                p, doc)),
                "```", ""]
        mag_block = _mag_line(mag, leaf)
        cross_run_rendered = bool(mag_block)
        if (leaf is not None and leaf.get("deeper") or timeline) and run_url:
            rid = run_url.rstrip("/").rsplit("/", 1)[-1]
            if mag_block and leaf is not None:
                tail = (" The **cause** below is the same across runs; the "
                        "**magnitudes** are this run's (see the cross-run check).")
            elif mag_block:
                tail = (" The dominant step's wall time is validated across runs in the "
                        "cross-run check below.")
            elif leaf is not None:
                tail = (" The **cause** below (how the steps are structured) is the "
                        "same across runs.")
            else:
                tail = ""
            _bi = p.get("bimodal")
            _slow_drill = isinstance(_bi, dict) and _num(_bi.get("high_p50_s"))
            if _slow_drill:
                _frac = _num(_bi.get("slow_frac"))
                _share = f" (~{round(_frac * 100)}% of runs)" if _frac else ""
                which = (f"the one representative of its **slow mode**{_share} — "
                         f"the mode this drill exists to explain")
            else:
                which = "the one whose duration is closest to the typical (P50) time"
            out += [f"_The timeline and the per-step times above are from **one "
                    f"representative run** — {which}, [run {rid}]({run_url})."
                    + tail + "_", ""]
        out += _audit_links(timeline, p, leaf, run_url, log_present=log_text is not None,
                            analysis_present=bool(analysis),
                            catalog_covered=(_catalog_covered
                                             or _catalog_leaf(offcat_leaf) is not None
                                             or (bool(structural)
                                                 and not generic_structural)))
        if leaf is not None and sample and sample.get("runs"):
            runs = sample["runs"]
            out.append(f"**🔬 Evidence — {sample.get('summary', '')}**")
            out.append("")
            for r in runs:
                rid = str(r.get("url", "")).rstrip("/").rsplit("/", 1)[-1]
                note = r.get("note", "")
                out.append(f"- [run {rid}]({r.get('url','')})"
                           + (f" — `{note}`" if note else ""))
            out.append("")
        out += mag_block
        out += _cache_health_block(p.get("cache_dist"))
        if leaf is not None:
            ev = leaf.get("evidence") or []
            cf = str(leaf.get("config_fact") or "").strip()
            if ev:
                lead = ("Verbatim from one of those runs' log:" if sample
                        else "**🔬 Evidence** — verbatim from the captured job log:")
                out += [lead, "", *_evidence_fence(ev), ""]
            if cf:
                out += ["**📄 One fact read from the repo's config** (not from "
                        f"the log): {cf}", ""]
        elif analysis:
            out += _llm_analysis_block(analysis, cross_run_rendered=cross_run_rendered,
                                       generic_patterns=generic_structural)
            _record_analysis_disposition(
                doc, str(owner_key or ""), str(p.get("check") or ""), "rendered",
                "the analysis block was added to this pole")
        if structural:
            out += _structural_block(structural, catalog_url)
        if opt79_pole:
            out += _opt79_pole_block(opt79_pole, catalog_url)
            opt79_at_pole.update(str(f.get("id") or "") for f in opt79_pole)
        sibling_struct = _collapsed_sibling_structural(p, pole_wfs, file_poles,
                                                       all_findings, cp.get("checks"))
        if sibling_struct:
            pole_ids = {i for i in (_struct_identity(pf) for pf in structural)
                        if i is not None}
            collapsible, distinct = [], []
            for leg, f in sibling_struct:
                ident = _struct_identity(f)
                (collapsible if (ident is not None and ident in pole_ids)
                 else distinct).append((leg, f))
            if collapsible:
                out += _collapsed_sibling_line(collapsible)
            if distinct:
                out += _sibling_structural_annotation(distinct, catalog_url)
        if analysis and str(analysis.get("prompt", "")).strip():
            prompt = _llm_agent_prompt(analysis["prompt"], p)
        else:
            _prompt_pole = dict(p)
            _volume = _as_dict(doc.get("per_workflow_monthly_volume")).get(
                str(p.get("workflow_file") or ""))
            if isinstance(_volume, int) and not isinstance(_volume, bool):
                _prompt_pole["workflow_runs_30d"] = _volume
            prompt = _build_agent_prompt(
                leaf, _prompt_pole, floor_pool, run_url, repo, doc.get("commit_sha"),
                wf_gate.get(str(p.get("workflow_file", "")), 0), npop, timeline,
                structural=structural, data_driven=data_driven, cs=cs,
                cross_run_rendered=cross_run_rendered, opt79=opt79_pole,
                opt82=opt82_pole,
                opt123=_lint_rule_observed)
        if (_lint_rule.get("detector_lint_rule_profile_missing")
                and not _lint_rule.get("detector_lint_rule_observation")):
            before_end, fence, after_end = prompt.rpartition("\n```")
            if fence:
                hint = ("Use Oxlint --debug timings --format default on the existing "
                        "invocation to collect rule work. On GitHub Actions Oxlint otherwise "
                        "picks its github formatter, which prints no timing table. Use a "
                        "one-thread diagnostic run for a step-time comparison."
                        if _lint_rule["detector_lint_rule_profile_missing"] == "oxlint" else
                        "Set TIMING=1 on the existing ESLint invocation to collect rule timings.")
                prompt = (before_end + "\n- " + hint
                          + " Keep the file set and enabled rules. Remeasure the step before "
                          "claiming a saving." + fence + after_end)
        out += [prompt, ""]
        _trial = _trial_by_job.pop((str(p.get("workflow_file") or ""),
                                    str(p.get("job") or "")), None)
        if _trial is not None:
            out += runner_trial.offer_lines(_trial)
        if offcat_leaf is not None:
            out += _offcategory_note_block(offcat_leaf, p)
        _cache_leaf = _cache_path_leaf(p.get("cache_path_sample"))
        if _cache_leaf is not None:
            out += _offcategory_note_block(_cache_leaf, p)
        for _o83 in _opt83_for_pole(p, all_findings):
            if id(_o83) in opt83_rendered:
                continue
            opt83_rendered.add(id(_o83))
            out += _opt83_card(_o83, catalog_url)
        for _o84 in _opt84_for_pole(p, all_findings):
            if id(_o84) in opt84_rendered:
                continue
            opt84_rendered.add(id(_o84))
            out += _opt84_card(_o84, catalog_url)
        _o81_leaf = _opt81_holding_leaf(leaf, offcat_leaf)
        for _o81 in _opt81_for_pole(p, all_findings):
            if id(_o81) in opt81_rendered:
                continue
            opt81_rendered.add(id(_o81))
            out += _opt81_card(
                _o81, catalog_url,
                held_back_by=_opt81_leaf_name(_o81_leaf)
                if (_o81_leaf is not None and _opt81_half(_o81) == "A2") else None,
                log_read=bool(log_text))

    undisclosed = _undisclosed_pole_structural(all_findings, pole_wfs, file_poles,
                                               cp.get("checks"))
    _below = [f for f in undisclosed
              if _is_real_workflow_path(str(f.get("workflow_file", "")))]
    _unresolved = [f for f in undisclosed
                   if not _is_real_workflow_path(str(f.get("workflow_file", "")))]
    if _below:
        _pats = ", ".join(sorted({str(f.get("pattern", "")) for f in _below}))
        out += ["> [!NOTE]",
                f"> **+{len(_below)} structural lever(s) on lower-ranked poles "
                f"({_pats}) not shown** - their home check ranks below the "
                f"{len(pole_wfs)} pole(s) rendered above, so the lever is kept in the "
                "findings JSON (with its risk/guardrail/rollout) rather than dropped.", ""]
    if _unresolved:
        _pats = ", ".join(sorted({str(f.get("pattern", "")) for f in _unresolved}))
        out += ["> [!NOTE]",
                f"> **+{len(_unresolved)} structural lever(s) on managed/unresolved checks "
                f"({_pats}) not shown** - their check has no single editable workflow file "
                "(a managed/app check, or a job defined across multiple workflows), so it "
                "isn't rendered as a pole; the lever is kept in the findings JSON.", ""]
    if push_lane_lines:
        out += ["---", "", *push_lane_lines]
    if queue_lines:
        out += ["---", "", *queue_lines]
    if tier2_lines:
        out += ["---", "", *tier2_lines]
    _tails_lines = _opt80_off_pole_tail_block(
        all_findings, catalog_url,
        set(re.findall(r"<!-- opt80-tail:([^ ]+) -->", "\n".join(out))))
    out += _tails_lines
    _also_at = next((k for k, ln in enumerate(_toc_lines)
                     if ln.startswith("**🧹 Also noticed**")), len(_toc_lines))
    if _tails_lines and _toc_lines:
        _entry = _opt80_tails_toc_entry(
            sum(1 for ln in _tails_lines if ln.startswith("<!-- opt80-tail:")))
        out[_toc_at + _also_at:_toc_at + _also_at] = _entry
        _also_at += len(_entry)
    opt79_off_pole = _opt79_off_pole_block(all_findings, catalog_url, opt79_at_pole)
    if opt79_off_pole:
        out += ["---", "", *opt79_off_pole]
        if _toc_lines:
            out[_toc_at + _also_at:_toc_at + _also_at] = _opt79_off_pole_toc_entry(
                sum(1 for ln in opt79_off_pole if ln.startswith("<!-- opt79-pole:")))
    _o81_lines = _opt81_unrouted_block(
        [f for f in _opt81_findings(all_findings) if id(f) not in opt81_rendered],
        catalog_url)
    if _o81_lines:
        out += ["---", "", *_o81_lines]
    _o83_lines = _opt83_unrouted_block(
        [f for f in _opt83_findings(all_findings) if id(f) not in opt83_rendered],
        catalog_url)
    if _o83_lines:
        out += ["---", "", *_o83_lines]
    _o84_lines = _opt84_unrouted_block(
        [f for f in _opt84_findings(all_findings) if id(f) not in opt84_rendered],
        catalog_url)
    if _o84_lines:
        out += ["---", "", *_o84_lines]
    if also_lines:
        out += ["---", "", *also_lines]
    if shallow_note and not queue_lines and not also_lines:
        out += ["---", "", f"> ⚠️ _{shallow_note}_", ""]
    out += _cache_sizing_guard_block(doc)
    out += _opt79_uncredited_block(doc)
    out += _dropped_unprovable_banner(cp.get("dropped_unprovable")
                                      or doc.get("dropped_unprovable"))
    out += _data_sources_footer(doc, repo,
                                lead=_provenance_block(doc, repo, captured_at))
    _any_bimodal = any(isinstance(p.get("bimodal"), dict)
                       and _num(p.get("bimodal", {}).get("high_p50_s"))
                       for p in pole_wfs)
    _rep_clause = ("the one closest to the P50 time (for a **bimodal** pole, a "
                   "representative of its slow mode — the mode the drill explains)"
                   if _any_bimodal else "the one closest to the P50 time")
    out.append(f"_The concurrent checks (the Contents critical path) are P50 across "
               f"sampled PRs. The per-step timeline + the drill are **one representative "
               f"run** — {_rep_clause} — so they are absolute for that run, not P50. "
               "The **categorical cause** is stable across runs; where a "
               "**Cross-run check** is shown it gives the magnitude's median + range "
               "across several runs, so the single run's number isn't taken on faith. "
               "Per-step bars are scaled within each drill._")
    out.append("")
    out.append("_The drill bars are plain-English labels for what's in the job log "
               "(e.g. a `DB migrations` bar is logged as `Total Migration Time:`). To "
               "verify any number, follow the pole's **🔗 Audit** link to the gating "
               "step, expand it, and search (Ctrl-F) for the verbatim strings the "
               "Audit line lists — GitHub anchors to the step, not an exact log line._")
    out += _starsling_footer()
    return _strip_emdashes(_add_team_lines("\n".join(out)))




def _skill_root() -> Path:
    """The skill's own directory (scripts/..); the `git -C` anchor for the maintainer-source
    and gaps-root probes. Captures no longer live here — they root at the repo root via
    `_gaps_root_default()`, kept out of the install surface."""
    return Path(__file__).resolve().parent.parent


def _skill_scripts_tree_sha(scripts_dir: Path | str | None = None) -> str | None:
    """Short git tree sha of `scripts/` at HEAD — the RENDER-time provenance token.

    Why a tree and not the commit: this repo squash-merges, which discards the branch
    commit a report was rendered from. A report generated on a branch therefore records
    a sha that vanishes at merge, and `check_skill_commit_provenance` can never confirm
    it. A squash PRESERVES the tree, so the tree sha survives the merge intact.

    Why `scripts/` and not the whole skill dir: the skill dir contains `reports/`, so
    committing a report would change the very tree that report claims to be produced
    under — a self-referential stamp that can never match.

    None when this isn't a git checkout (an installed skill) — the token is then
    omitted and the verifier falls back to commit-only provenance.

    Scope, stated plainly: this token is provenance for the MAINTAINER's committed
    worked examples. If an end user vendors this skill into their own git repo, it
    records a tree sha from THEIR repo — exactly as the existing `skill commit` token
    already records their repo's HEAD (`run.py:_git_short_sha`). Harmless: nothing
    verifies an end-user report with `--skill-repo`. Not worth a maintainer-source
    probe, which cannot tell the two apart anyway (`git ls-files` succeeds on a
    vendored copy the user committed).

    Suffixed `-dirty` when `scripts/` has uncommitted edits. This matters: `git
    rev-parse HEAD:scripts` reads the COMMITTED tree, so a report rendered from a
    dirty working tree would otherwise stamp a clean tree it was not produced by.
    The verifier refuses a dirty tree as provenance — commit `scripts/` first, then
    re-render.

    `scripts_dir` exists only so tests can drive this against a throwaway repo.

    NEVER raises. This runs on every render, in an end user's repo, and a crashed
    render is far worse than a missing provenance token. `OSError` is the catch that
    matters: `subprocess.run` raises `PermissionError` (an OSError, NOT a
    `SubprocessError`) when a `git` on PATH exists but is not executable, plus
    `NotADirectoryError` / `ENOEXEC` for a broken PATH entry."""
    scripts = Path(scripts_dir) if scripts_dir else Path(__file__).resolve().parent
    deadline = time.monotonic() + 6.0

    def _git(*args: str) -> subprocess.CompletedProcess | None:
        left = deadline - time.monotonic()
        if left <= 0:
            return None
        return subprocess.run(["git", "-C", str(scripts), *args],
                              capture_output=True, text=True, timeout=left)

    try:
        pre = _git("rev-parse", "--show-prefix")
        if pre is None or pre.returncode != 0 or not pre.stdout.strip():
            return None
        prefix = pre.stdout.strip()
        r = _git("rev-parse", "--short", f"HEAD:{prefix}")
        st = _git("status", "--porcelain", "--", ".")
    except (OSError, subprocess.SubprocessError):
        return None
    if r is None or st is None or r.returncode != 0 or st.returncode != 0:
        return None
    sha = r.stdout.strip()
    if not re.fullmatch(r"[0-9a-f]{7,40}", sha):
        return None
    dirty = bool(st.stdout.strip())
    return f"{sha}-dirty" if dirty else sha


def _is_maintainer_source() -> bool:
    """True when this skill IS the tracked monorepo source (a maintainer checkout),
    not an installed/vendored copy — `git ls-files --error-unmatch` succeeds on a
    tracked path. Mirrors SKILL.md 4c's probe so the gap signal can tell a maintainer
    to draft a detector. A symlinked install (~/.claude/skills/... → the source tree)
    resolves into the git tree and correctly reads as source."""
    try:
        r = subprocess.run(
            ["git", "-C", str(_skill_root()), "ls-files", "--error-unmatch",
             "scripts/blocking_path.py"],
            capture_output=True, text=True, timeout=10)
        return r.returncode == 0
    except (FileNotFoundError, subprocess.SubprocessError):
        return False


def _gaps_root_default() -> Path | None:
    """Where gap captures root by DEFAULT — never under the installable skill dir.

    Returns None on an installed/vendored copy, so capture is SKIPPED there: end users never
    run the gap → catalog loop, and the `skills` installer copies `skills/<name>/` recursively
    excluding only {.git, __pycache__, __pypackages__} (vercel-labs/skills `src/installer.ts`) —
    no general dotfile exclusion — so a `.ci-speedup-gaps/` under the skill would ship MBs of
    third-party job logs to every user. In a tracked-source checkout it roots at the REPO ROOT
    (`git rev-parse --show-toplevel`), OUTSIDE `skills/<name>/`, kept out of the install surface
    and gitignored. The reader (`draft_detector.py` `_GAPS_ROOT`) anchors the same repo-root path."""
    if not _is_maintainer_source():
        return None
    try:
        r = subprocess.run(
            ["git", "-C", str(_skill_root()), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=10)
        if r.returncode == 0 and r.stdout.strip():
            return Path(r.stdout.strip()) / ".ci-speedup-gaps"
    except (FileNotFoundError, subprocess.SubprocessError):
        pass
    print("ci-speedup: gap capture skipped — maintainer source detected but could not resolve "
          "the repo root (`git rev-parse --show-toplevel`).", file=sys.stderr)
    return None


def _pole_for_entry(poles: list[dict[str, Any]],
                    entry: dict[str, Any]) -> dict[str, Any] | None:
    """The critical-path pole that a drill-bundle log entry belongs to, matched by the
    EXACT (check, workflow_file) the entry carries — never a substring borrow. Falls back
    to (check, workflow basename) when the pole stores a bare filename. None if no pole
    owns the entry (then the caller uses the entry itself)."""
    ck = str(entry.get("check") or "")
    wf = str(entry.get("workflow_file") or "")
    for p in poles:
        if str(p.get("check") or "") == ck and str(p.get("workflow_file") or "") == wf:
            return p
    wb = _wf_base(wf)
    for p in poles:
        if str(p.get("check") or "") == ck and _wf_base(str(p.get("workflow_file") or "")) == wb:
            return p
    return None


def _sole_owner_pole(key: str, poles: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The single pole a `--log` KEY uniquely owns, mirroring `_match_key`'s exact-stem-
    then-substring rule but REFUSING an ambiguous borrow: a bare key like `Test` that is
    a substring of several pole names (`Test`, `Unit Tests`, `… vet, test …`) owns none of
    them. Used only in the no-`data_bundle` fallback; the primary path binds by drill-bundle
    entry so it never reaches this. None when the key matches no pole or borrows across
    several without an exact-stem tiebreak."""
    kl = key.lower()
    matches = [p for p in poles
               if kl in (str(p.get("check", "")) + " "
                         + _wf_base(str(p.get("workflow_file", "")))).lower()]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        stem = [p for p in matches
                if key == _wf_base(str(p.get("workflow_file", ""))).split(".")[0]]
        return stem[0] if len(stem) == 1 else None
    return None


def _pole_owner_keys(doc: dict[str, Any], poles: list[dict[str, Any]],
                     supplied_keys: "set[str]") -> dict[int, str]:
    """Map `id(pole)` → the single `--log/--steps/--mag` KEY that pole OWNS, so the
    renderer binds each pole to ITS OWN drill — never a workflow-stem borrow.

    R1 fix: `_match_key`'s exact-stem rule made an UNDRILLED pole sharing a workflow with a
    drilled one (e.g. `test` beside a drilled `build`, both `ci.yml`) inherit the sibling's
    log/waterfall/evidence/prompt — a hard faithfulness violation that only surfaces once
    render depth exceeds the drill depth. Binding by IDENTITY (the drill-bundle entry's own
    `(check, workflow_file)` via `_pole_for_entry`, keyed exactly as `summary._render_keys`
    emits) means a pole that wasn't drilled owns no key → it renders honestly with no
    captured log instead of borrowing. With no drill bundle (a hand-run `--log` render) each
    supplied key binds to the pole it UNIQUELY owns (`_sole_owner_pole`), which likewise
    refuses an ambiguous cross-pole borrow."""
    out: dict[int, str] = {}
    entries = (doc.get("data_bundle") or {}).get("logs") or []
    if entries:
        try:
            from summary import _render_keys  # the SAME keys the render command emitted
            keys = _render_keys(entries)
        except Exception as e:  # noqa: BLE001 — degrade to the sole-owner fallback, but loudly
            keys = []
            print(f"ci-speedup: pole-key derivation failed ({type(e).__name__}: {e}); "
                  "falling back to the uniqueness-guarded sole-owner binding for pole logs.",
                  file=sys.stderr)
        if len(keys) == len(entries):
            for key, entry in zip(keys, entries):
                if "=" in key:
                    continue  # an un-bindable key (summary flags it) — never borrow
                p = _pole_for_entry(poles, entry)
                if p is not None:
                    out[id(p)] = key
            return out
        print(f"ci-speedup: pole-key count mismatch ({len(keys)} keys vs {len(entries)} "
              "drill entries); falling back to uniqueness-guarded sole-owner binding.",
              file=sys.stderr)
    for key in supplied_keys:
        p = _sole_owner_pole(key, poles)
        if p is not None:
            out.setdefault(id(p), key)
    return out


def _gap_poles(doc: dict[str, Any],
               logs: dict[str, str]
               ) -> list[tuple[dict[str, Any], str, str, str]]:
    """The DRILLED poles whose OWN captured log matched NO catalog detector — the coverage
    gaps. Drives off the drill bundle (`data_bundle.logs`), i.e. exactly the poles the
    report renders, binding each pole to ITS OWN log by the collision-proof owner key that
    `summary._render_keys` emits (the same keys the render command used) — never a substring
    borrow. This is what stops a pole in another workflow from being flagged a gap just
    because it shares a token (`test`) with a drilled pole's log, and stops one log/analysis
    from being stamped onto several poles. Returns `[(pole, workflow_base, log_text, key), …]`
    where `key` is the pole's owning `--log/--analysis` key. The owner key is the one the
    render command (`summary._render_keys`) emits; on the SKILL.md happy path the agent runs
    that emitted command, so a pole the report shows as a gap binds here too. Falls back to a
    uniqueness-guarded `cp.poles` scan when there is no drill bundle (a hand-run render) OR
    when the render keys can't be reproduced 1:1 for the drill entries (import/derivation
    failure — surfaced loudly, never a silent under-count)."""
    cp = doc.get("pr_critical_path") or {}
    poles = list(cp.get("poles") or [])
    findings = _admitted_findings(list(doc.get("findings") or []))
    _iso = doc.get("test_runner_isolation")

    def _catalog_covers(pole: dict[str, Any]) -> bool:
        return bool(_specific_structural(_structural_for_pole(
                        pole, findings, (doc.get("pr_critical_path") or {}).get("checks")))
                    or _data_driven_for_pole(pole, findings, include_modeled_step=True)
                    or _opt79_pole_covers(_opt79_pole_for(pole, findings))
                    or _opt82_pole_for(pole, findings))

    out: list[tuple[dict[str, Any], str, str, str]] = []
    entries = (doc.get("data_bundle") or {}).get("logs") or []
    if entries:
        try:
            from summary import _render_keys  # the SAME keys the render command emitted
            keys = _render_keys(entries)
        except Exception as e:  # noqa: BLE001 — degrade to the fallback, but NEVER silently:
            keys = []
            print(f"ci-speedup: gap-key derivation failed ({type(e).__name__}: {e}); "
                  "falling back to the uniqueness-guarded pole scan — ambiguous-key gaps may "
                  "be UNDER-REPORTED. Re-run with summary.py importable to restore "
                  "collision-proof binding.", file=sys.stderr)
        if len(keys) == len(entries):
            for key, entry in zip(keys, entries):
                if "=" in key:
                    continue  # an un-bindable key (summary flags it) — never borrow
                log_text = logs.get(key)
                if (not log_text or entry.get("detector_withheld_leaf")
                        or _detector_observations(entry)
                        or entry.get("detector_lint_rule_observation")
                        or _catalog_leaf(_parse_log(
                            log_text, _iso,
                            job_duration_s=_num(entry.get("duration_s")))) is not None):
                    continue
                base = _pole_for_entry(poles, entry) or dict(entry)
                if _catalog_covers(base):
                    continue  # a catalog detector already covers it — not a gap
                pole = dict(base)
                if not pole.get("run_url") and entry.get("html_url"):
                    pole["run_url"] = entry["html_url"]
                wf_base = _wf_base(entry.get("workflow_file") or pole.get("workflow_file") or "")
                out.append((pole, wf_base, log_text, key))
            return out
    named = [p for p in poles if p.get("check")]
    for key, log_text in logs.items():
        pole = _sole_owner_pole(key, named)
        if (pole is None or not log_text
                or _catalog_leaf(_parse_log(log_text, _iso)) is not None):
            continue
        if _catalog_covers(pole):
            continue  # a catalog detector already covers it — not a gap
        wf_base = _wf_base(str(pole.get("workflow_file", "")))
        out.append((pole, wf_base, log_text, key))
    return out


def _slug(s: str) -> str:
    return re.sub(r"[^\w.-]+", "-", str(s)).strip("-") or "x"


def _capture_gap(repo: str, pole: dict[str, Any], log_text: str,
                 analysis: dict[str, Any], doc: dict[str, Any],
                 gaps_root: Path) -> Path:
    """Persist one gap to `<gaps_root>/<repo-slug>__<job-slug>/`: the captured job log,
    the gap-fill analysis JSON, and a meta.json. This is the feedstock for the gap →
    catalog loop. Local-only by contract (job logs may carry repo internals/tokens —
    `.ci-speedup-gaps/` is gitignored and never committed)."""
    job = str(pole.get("job") or pole.get("check") or "job")
    dest = gaps_root / f"{_slug(repo)}__{_slug(job)}"
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "job.log").write_text(log_text, encoding="utf-8")
    (dest / "analysis.json").write_text(
        json.dumps(analysis, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    ds = doc.get("data_sources") or {}
    meta = {
        "repo": repo,
        "workflow_file": pole.get("workflow_file"),
        "job": job,
        "dominant_step": pole.get("dominant_step"),
        "skill_commit_sha": ds.get("skill_commit_sha") or doc.get("skill_commit_sha"),
        "scanned_at": (doc.get("captured_at") or ds.get("scanned_at")
                       or doc.get("scanned_at")),
        "run_url": pole.get("run_url") or ds.get("sampled_runs_created_before"),
    }
    (dest / "meta.json").write_text(
        json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return dest


def _emit_gap_signal(doc: dict[str, Any], logs: dict[str, str],
                     analyses: dict[str, dict[str, Any]],
                     gaps_root: Path | None = None) -> None:
    """Phase 4b + the loud signal. For every coverage-gap pole: when its gap-fill
    `--analysis` is attached (the re-render), capture it to the repo-root `.ci-speedup-gaps/`
    (resolved by `_gaps_root_default()` — None on an installed copy, which skips capture
    entirely); then print a machine-readable stderr banner naming the gaps,
    what was captured, and — in maintainer source context — the draft-a-detector
    pointer (4c). No-op when there are no gaps. Best-effort: a capture I/O error
    degrades to a warning, never fails the render."""
    gaps = _gap_poles(doc, logs)
    if not gaps:
        return
    if gaps_root is None:
        gaps_root = _gaps_root_default()
    if gaps_root is None:
        return
    repo = str(doc.get("repo") or "repo")
    captured: list[Path] = []
    any_analysis = False   # was a gap-fill analysis attached (by its EXACT key) for ANY gap?
    capture_failed = False  # did an attached analysis fail to persist (OSError)?
    no_provenance: list[str] = []  # captured gaps whose meta has no scanned_at/run_url
    mis_keyed: list[tuple[dict[str, Any], str]] = []
    for pole, wf_base, log_text, key in gaps:
        a = analyses.get(key)
        if not isinstance(a, dict):
            if isinstance(_match_key(analyses, wf_base, str(pole.get("check", ""))), dict):
                mis_keyed.append((pole, key))
            continue
        any_analysis = True
        try:
            dest = _capture_gap(repo, pole, log_text, a, doc, gaps_root)
            captured.append(dest)
            if not pole.get("run_url") and not (doc.get("captured_at")
                    or (doc.get("data_sources") or {}).get("scanned_at")
                    or doc.get("scanned_at")):
                no_provenance.append(str(pole.get("job") or pole.get("check")))
        except OSError as e:
            capture_failed = True
            print(f"ci-speedup: gap capture failed for "
                  f"{pole.get('job') or pole.get('check')}: {e}", file=sys.stderr)
    jobs = ", ".join(str(p.get("job") or p.get("check")) for p, _, _, _ in gaps)
    print(f"\n⚠ ci-speedup CATALOG GAP: {len(gaps)} drilled pole(s) matched no "
          f"detector: {jobs}.", file=sys.stderr)
    if captured:
        print(f"  captured {len(captured)} gap(s) for the gap → catalog loop:",
              file=sys.stderr)
        for d in captured:
            print(f"    {d}", file=sys.stderr)
        if no_provenance:
            print("  ⚠ no scanned_at/run_url provenance for: "
                  f"{', '.join(no_provenance)} (meta.json fields are null).",
                  file=sys.stderr)
    elif any_analysis and capture_failed:
        print("  the gap-fill analysis was attached but capture to "
              "`.ci-speedup-gaps/` failed (see the error(s) above) — fix the path/"
              "permissions and re-render to capture for the catalog loop.",
              file=sys.stderr)
    else:
        print("  attach each gap pole's gap-fill analysis on re-render, keyed EXACTLY "
              "to the pole (SKILL.md phase 4a/4b):", file=sys.stderr)
        for pole, _wf, _log, key in gaps:
            print(f"    --analysis {shlex.quote(key + '=PATH')}"
                  f"   # {pole.get('job') or pole.get('check')}", file=sys.stderr)
    if mis_keyed:
        print(f"  ⚠ skipped {len(mis_keyed)} gap(s): the --analysis KEY did not EXACTLY "
              "own the pole (a loose substring can bind one analysis to several poles). "
              "Re-attach with the exact owner key:", file=sys.stderr)
        for pole, key in mis_keyed:
            print(f"    --analysis {shlex.quote(key + '=PATH')}"
                  f"   # {pole.get('job') or pole.get('check')}", file=sys.stderr)
    if _is_maintainer_source():
        if captured:
            slugs = " ".join(shlex.quote(d.name) for d in captured)
            print("  MAINTAINER (tracked source) — REQUIRED NEXT ACTION (SKILL.md phase 4c): "
                  "promote these gaps to deterministic catalog detectors before closing. Run:",
                  file=sys.stderr)
            print(f"    python3 maintainers/ci-speedup/scripts/draft_detector.py prepare {slugs}", file=sys.stderr)
            print("  hand its output to a background subagent to draft a `_parse_log` "
                  "detector + `_FIX_META` + test, then `draft_detector.py verify <slugs>` "
                  "gates it, then ask the maintainer once (maintainers/ci-speedup/MAINTAINERS.md).", file=sys.stderr)
        else:
            print("  MAINTAINER (tracked source): once the gap-fill analyses are attached and "
                  "captured (above), promote them to detectors — `python3 "
                  "maintainers/ci-speedup/scripts/draft_detector.py prepare` "
                  "(SKILL.md phase 4c / maintainers/ci-speedup/MAINTAINERS.md).",
                  file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--in", dest="in_path", required=True, type=Path)
    ap.add_argument("--out", dest="out_path", type=Path)
    ap.add_argument("--log", dest="logs", action="append", default=[],
                    metavar="KEY=PATH",
                    help="Captured raw log of a workflow's blocking job, keyed by a "
                         "substring of the workflow filename (e.g. e2e=prisma.log).")
    ap.add_argument("--sample", dest="samples", action="append", default=[],
                    metavar="KEY=PATH",
                    help="JSON {summary, runs:[{url,note}]} cross-run sample proving "
                         "the root cause is representative, keyed like --log.")
    ap.add_argument("--log-run", dest="log_runs", action="append", default=[],
                    metavar="KEY=URL",
                    help="The GitHub run URL the --log for KEY came from (the median "
                         "representative run), shown as the drill-down's source.")
    ap.add_argument("--steps", dest="steps", action="append", default=[],
                    metavar="KEY=PATH",
                    help="JSON {job, run_url, job_dur_s, steps:[{name,start_s,dur_s}]} "
                         "of the representative run's per-step timeline (execution "
                         "order + offsets), keyed like --log. Renders the step level "
                         "as a sequential timeline instead of P50 bars.")
    ap.add_argument("--mag", dest="mags", action="append", default=[],
                    metavar="KEY=PATH",
                    help="JSON {label, unit, this_run, values:[{run_url,value}]} - the "
                         "load-bearing magnitude (e.g. migration share) sampled across "
                         "several runs, keyed like --log. Renders the Cross-run check "
                         "(median + range) so the single drilled run isn't trusted alone.")
    ap.add_argument("--analysis", dest="analyses", action="append", default=[],
                    metavar="KEY=PATH",
                    help="JSON {cause, breakdown:[[label,detail]], evidence:[log lines], "
                         "prompt} - an LLM gap-fill for a pole with NO catalog match, "
                         "keyed like --log. The agent running the skill writes this from "
                         "the captured log (grounded in cited lines); it renders as a "
                         "clearly-labelled LLM analysis + tailored prompt instead of a "
                         "coverage-gap dead-end. See SKILL.md's gap-fill phase.")
    ap.add_argument("--captured-at", dest="captured_at", default="",
                    help="Date the --log/--sample data was fetched (provenance note).")
    ap.add_argument("--bmf", action="store_true",
                    help="Show wall-clock levers that add runner minutes or use an "
                         "unpriced larger runner (hidden by default).")
    ap.add_argument("--minute-budget", type=float,
                    default=_DEFAULT_MINUTE_BUDGET_PERCENT,
                    help="Maximum added runner-minutes as a percentage of measured "
                         "monthly runner minutes in the default report (default: 5; "
                         "0 restores strict holdback).")
    args = ap.parse_args(argv)
    if not math.isfinite(args.minute_budget) or args.minute_budget < 0:
        ap.error("--minute-budget must be a finite non-negative percentage")

    def _split(spec: str, flag: str) -> tuple[str, str] | None:
        if "=" not in spec:
            print(f"{flag}: ignoring malformed spec {spec!r} (expected KEY=...)",
                  file=sys.stderr)
            return None
        k, v = spec.split("=", 1)
        return k, v

    try:
        doc = json.loads(args.in_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        print(f"--in: cannot read findings JSON {args.in_path}: {e}", file=sys.stderr)
        return 1
    logs: dict[str, str] = {}
    for spec in args.logs:
        kv = _split(spec, "--log")
        if kv is None:
            continue
        try:
            logs[kv[0]] = Path(kv[1]).read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            print(f"--log: cannot read {kv[1]}: {e}", file=sys.stderr)
            return 1
    samples: dict[str, dict[str, Any]] = {}
    for spec in args.samples:
        kv = _split(spec, "--sample")
        if kv is None:
            continue
        try:
            samples[kv[0]] = json.loads(Path(kv[1]).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            print(f"--sample: cannot read/parse {kv[1]}: {e}", file=sys.stderr)
            return 1
    log_runs: dict[str, str] = {}
    for spec in args.log_runs:
        kv = _split(spec, "--log-run")
        if kv is not None:
            log_runs[kv[0]] = kv[1]
    steps: dict[str, dict[str, Any]] = {}
    for spec in args.steps:
        kv = _split(spec, "--steps")
        if kv is None:
            continue
        try:
            steps[kv[0]] = json.loads(Path(kv[1]).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            print(f"--steps: cannot read/parse {kv[1]}: {e}", file=sys.stderr)
            return 1
    mags: dict[str, dict[str, Any]] = {}
    for spec in args.mags:
        kv = _split(spec, "--mag")
        if kv is None:
            continue
        try:
            mags[kv[0]] = json.loads(Path(kv[1]).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            print(f"--mag: cannot read/parse {kv[1]}: {e}", file=sys.stderr)
            return 1
    analyses: dict[str, Any] = {}
    for spec in args.analyses:
        kv = _split(spec, "--analysis")
        if kv is None:
            continue
        try:
            analyses[kv[0]] = json.loads(Path(kv[1]).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            analyses[kv[0]] = {
                "__analysis_parse_error__": f"the analysis JSON could not be read or parsed: {e}"
            }
    md = render(doc, logs, samples, log_runs, args.captured_at, steps, mags,
                analyses=analyses, bmf=args.bmf,
                minute_budget=args.minute_budget)
    _report_unmatched_analysis_dispositions(doc, analyses)
    if args.out_path:
        args.out_path.write_text(md + "\n", encoding="utf-8")
        _claims_path = args.out_path.parent / (args.out_path.name + ".claims.json")
        _claims_path.write_text(
            json.dumps(_LAST_CLAIMS.to_json() if _LAST_CLAIMS else
                       {"claims": [], "families_migrated": []}, indent=2) + "\n",
            encoding="utf-8")
    else:
        sys.stdout.write(md + "\n")
    try:
        rendered_keys = {
            str(row.get("key") or "") for row in doc.get("analysis_dispositions", [])
            if isinstance(row, dict) and row.get("status") == "rendered"
        }
        _emit_gap_signal(doc, logs, {key: value for key, value in analyses.items()
                                     if key in rendered_keys})
    except Exception as e:  # noqa: BLE001 — never let the gap signal fail a written report
        print(f"ci-speedup: gap signal failed (report already written): {e}",
              file=sys.stderr)
    return 0


if __name__ == "__main__":
    from log_level import configure_logging  # STARSLING_LOG_LEVEL opt-in
    configure_logging()
    raise SystemExit(main())
