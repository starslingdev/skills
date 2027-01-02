#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

_SEVERITIES = ("HIGH", "MEDIUM", "LOW", "MANUAL")

THE_TEN = frozenset({
    "P14.7", "P14.9", "P14.10", "P14.11", "P14.14",
    "P14.15", "P14.18", "P14.19", "P14.24", "P14.25",
})


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""
    skipped: bool = False



def _header_value(report: str, field: str) -> str | None:
    m = re.search(
        rf"^\|\s*(?:\*\*)?{re.escape(field)}(?:\*\*)?\s*\|\s*(.*?)\s*\|\s*$",
        report, re.MULTILINE,
    )
    return m.group(1) if m else None


_HEADLINE_TOTAL_RE = re.compile(
    r"^##\s+Critical findings:\s*\*\*(\d+)\*\*", re.MULTILINE
)


def _findings_total(report: str) -> int | None:
    m = _HEADLINE_TOTAL_RE.search(report)
    return int(m.group(1)) if m else None


def _severity_counts(cell: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for sev in _SEVERITIES:
        m = re.search(rf"{sev}:\s*([0-9]+)", cell)
        if m:
            out[sev] = int(m.group(1))
    return out


def _split_counts(text: str) -> dict[str, int]:
    return {
        sev: int(n)
        for n, sev in re.findall(r"([0-9]+)\s+(HIGH|MEDIUM|LOW|MANUAL)", text)
    }



def check_findings_total_matches_breakdown(report: str) -> Check:
    name = "headline findings total == sum of severity breakdown (by occurrence)"
    total = _findings_total(report)
    breakdown = _header_value(report, "Severity breakdown (by occurrence)")
    if total is None:
        return Check(name, False, "no `## Critical findings: **N**` headline")
    if breakdown is None:
        if total == 0:
            return Check(name, True, "zero findings, no breakdown row", skipped=True)
        return Check(name, False, "no `Severity breakdown (by occurrence)` header row")
    counts = _severity_counts(breakdown)
    s = sum(counts.values())
    ok = s == total
    return Check(name, ok, f"{total} == {' + '.join(f'{v}' for v in counts.values())} = {s}"
                 if ok else f"Findings={total} but breakdown sums to {s} ({counts})")


def check_group_splits_sum_to_count(report: str) -> Check:
    name = "each group's per-severity split sums to its occurrence count"
    bad: list[str] = []
    n_checked = 0
    for m in re.finditer(
        r"\*\*Occurrences:\*\*\s*([0-9]+)\s+occurrence.*?\(([^)]*(?:HIGH|MEDIUM|LOW)[^)]*)\)",
        report,
    ):
        count = int(m.group(1))
        split = _split_counts(m.group(2))
        if not split:
            continue
        n_checked += 1
        if sum(split.values()) != count:
            bad.append(f"{count} != {split} (={sum(split.values())})")
    if n_checked == 0:
        return Check(name, True, "no mixed-severity groups with a split", skipped=True)
    return Check(name, not bad, f"{n_checked} split group(s) consistent" if not bad
                 else "; ".join(bad))


def check_finding_anchors_resolve(report: str) -> Check:
    name = "every #finding-N reference resolves to an anchor"
    refs = set(re.findall(r"#(finding-[0-9]+)\b", report))
    anchors = set(re.findall(r'<a\s+id="(finding-[0-9]+)"', report))
    missing = sorted(refs - anchors)
    return Check(name, not missing,
                 f"{len(refs)} refs, all resolve" if not missing
                 else f"referenced but no anchor: {', '.join(missing)}")


def check_chain_anchors_resolve(report: str) -> Check:
    name = "every #chain-* reference resolves to an appendix anchor"
    refs = set(re.findall(r"#(chain-[a-z0-9-]+)\)", report))
    anchors = set(re.findall(r'<a\s+id="(chain-[a-z0-9-]+)"', report))
    missing = sorted(refs - anchors)
    return Check(name, not missing,
                 f"{len(refs)} vector ref(s), all resolve" if not missing
                 else f"referenced but no anchor: {', '.join(missing)}")


def check_anchor_precedes_its_heading(report: str) -> Check:
    name = "every finding anchor precedes its heading (jumps land on the title)"
    bad: list[str] = []
    for m in re.finditer(r'<a\s+id="(finding-\d+)"></a>\s*\n\s*\n(.*)', report):
        anchor_id, next_line = m.group(1), m.group(2)
        if not next_line.startswith("## "):
            bad.append(anchor_id)
    anchors = re.findall(r'<a\s+id="finding-\d+"></a>', report)
    if not anchors:
        return Check(name, True, "no finding anchors", skipped=True)
    return Check(name, not bad,
                 f"all {len(anchors)} anchor(s) precede their heading" if not bad
                 else f"anchor(s) not followed by a `## ` heading: {bad}")


def check_no_broken_definition_rows(report: str) -> Check:
    name = "no finding-detail bullet spills a bare continuation line"
    lines = report.splitlines()
    bad: list[str] = []
    in_fence = False
    for i, line in enumerate(lines):
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if not re.match(r"^- \*\*[^*]+:\*\* ", line):
            continue
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if nxt.strip() and not re.match(r"^(- |\s|#|<|\||>|_|\*)", nxt):
            bad.append(nxt[:60])
    return Check(name, not bad,
                 "every detail bullet is self-contained" if not bad
                 else f"{len(bad)} bare continuation line(s): {bad[:3]}")


_CATALOG_DOCUMENTED_PATHS = frozenset({"/tmp/.buildx-cache"})


def check_no_absolute_scratch_paths(report: str) -> Check:
    name = "no absolute tmp/scratch path referenced in the report's prose"
    hits: list[str] = []
    in_fence = False
    for line in report.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence or re.match(r"^\|\s*(?:\*\*)?Repository(?:\*\*)?\s*\|", line):
            continue
        hits += [
            h for h in re.findall(r"(?:/private)?/(?:tmp|var/folders)/[^\s`)]*", line)
            if h not in _CATALOG_DOCUMENTED_PATHS
        ]
    return Check(name, not hits, "clean" if not hits
                 else f"{len(hits)} scratch path(s) referenced: {hits[:3]}")


_LEAD_IN_TAIL_RE = re.compile(
    r"\b(options|preference|follows|below|following|steps|remediations|"
    r"file type)\b[)\]]*\.\s+See \[",
    re.IGNORECASE,
)


def check_no_fragment_fix_summary(report: str) -> Check:
    name = "no fix summary is a bare lead-in fragment"
    hits = _LEAD_IN_TAIL_RE.findall(report)
    return Check(name, not hits, "clean" if not hits
                 else f"{len(hits)} fix summary/summaries name no actual fix "
                      f"(lead-in clause only): {hits[:3]}")


_ABSOLUTE_CATALOG_LINK_RE = re.compile(
    r"https?://[^\s)]*security-patterns\.md[^\s)]*"
)

_CATALOG_LINK_TARGET_RE = re.compile(
    r"\]\(([^)]*security-patterns\.md[^)]*)\)"
)


_CATALOG_PUBLIC_PREFIX = ("https://github.com/starslingdev/skills/blob/main/"
                          "skills/ci-secure/references/security-patterns.md")


def check_catalog_links_are_published(report: str, catalog_url: str | None = None) -> Check:
    name = "catalog links point at the published catalog (or --catalog-url)"
    if catalog_url:
        return Check(name, True, f"--catalog-url was passed ({catalog_url})",
                     skipped=True)
    targets = _CATALOG_LINK_TARGET_RE.findall(report)
    targets += [
        h for h in _ABSOLUTE_CATALOG_LINK_RE.findall(report)
        if not any(h in t for t in targets)
    ]
    bad = [t for t in targets if not t.startswith(_CATALOG_PUBLIC_PREFIX)]
    return Check(name, not bad, "clean" if not bad
                 else f"{len(bad)} catalog link(s) not on the published "
                      f"main-branch path: {bad[:2]}")


_CATALOG_FILE = (Path(__file__).resolve().parent.parent
                 / "references" / "security-patterns.md")


def _heading_slug(text: str) -> str:
    s = re.sub(r"[^\w\- ]", "", text.strip().lower())
    return s.replace(" ", "-")


def check_catalog_anchors_are_live(
    report: str, catalog_file: Path | None = None
) -> Check:
    name = "every catalog link anchor matches a real heading in the catalog"
    path = catalog_file or _CATALOG_FILE
    anchors = sorted({
        m.group(1)
        for m in re.finditer(r"security-patterns\.md#([A-Za-z0-9_-]+)", report)
    })
    if not anchors:
        return Check(name, True, "no catalog anchors in the report", skipped=True)
    try:
        catalog = path.read_text(encoding="utf-8")
    except OSError as e:
        return Check(name, False, f"could not read the catalog at {path}: {e}")
    live = {
        _heading_slug(m.group(1))
        for m in re.finditer(r"^#{1,6}\s+(.*?)\s*$", catalog, re.MULTILINE)
    }
    dead = [a for a in anchors if a not in live]
    return Check(name, not dead,
                 f"{len(anchors)} anchor(s) all resolve to a catalog heading"
                 if not dead
                 else f"{len(dead)} anchor(s) match no catalog heading: "
                      f"{dead[:3]}")


def check_no_dangling_colon_before_link(report: str) -> Check:
    name = "no dangling colon before 'See [' (fix-summary lead-in bug)"
    hits = re.findall(r":\s+See \[", report)
    return Check(name, not hits, "clean" if not hits
                 else f"{len(hits)} fix summaries end with a dangling colon before 'See ['")


def check_coverage_row_consistent(report: str) -> Check:
    name = "Coverage row present and consistent with the gap banner"
    cov = _header_value(report, "Coverage")
    if cov is None:
        return Check(name, False, "no `Coverage` header row")
    has_banner = "Incomplete coverage" in report
    is_complete = "complete" in cov.lower() and "partial" not in cov.lower()
    if is_complete and has_banner:
        return Check(name, False, "Coverage says complete but an Incomplete-coverage banner is present")
    if not is_complete and not has_banner:
        return Check(name, False, "Coverage says PARTIAL but no Incomplete-coverage banner is present")
    return Check(name, True, f"Coverage={'complete' if is_complete else 'PARTIAL'}, banner={'yes' if has_banner else 'no'}")


def check_scanned_date_present(report: str, report_path: Path | None) -> Check:
    name = "Scanned (UTC) provenance row carries a well-formed date"
    date_cell = _header_value(report, "Scanned")
    if not date_cell:
        return Check(name, False, "no `Scanned` provenance row")
    got = re.match(r"\s*(\d{4}-\d{2}-\d{2})\b", date_cell)
    if not got:
        return Check(name, False, f"`Scanned` row carries no date: {date_cell!r}")
    if report_path is not None:
        fn = re.search(r"(\d{4}-\d{2}-\d{2})", report_path.name)
        if fn and fn.group(1) != got.group(1):
            return Check(name, False,
                         f"header Scanned {got.group(1)!r} != the date in the "
                         f"filename {fn.group(1)!r}")
    return Check(name, True, got.group(1))


_BANNER_RE = re.compile(
    r"^CI Secure\s+(\d+) critical finding(?:s)?\s+▏(\d+) of (\d+) vectors hit▕\s+"
    r"(\d+) workflows?\s+·\s+impostor check (.+?)\s*$",
    re.MULTILINE,
)
_CHAIN_ROW_RE = re.compile(r"^\|\s*(✅|🟥|🟧|⬜|📄|⚠️)\s*\|\s*`(P[\d.]+)`", re.MULTILINE)


def check_banner_present_and_consistent(report: str) -> Check:
    name = "banner present and consistent (findings, vectors hit, impostor state)"
    m = _BANNER_RE.search(report)
    if not m:
        return Check(name, False, "no `CI Secure … vectors hit …` banner line")
    shown, hit, total, workflows, impostor = (
        int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)),
        m.group(5),
    )
    problems: list[str] = []
    total_findings = _findings_total(report)
    if total_findings is None:
        problems.append(
            "no `## Critical findings: **N**` headline to compare the banner against")
    elif total_findings != shown:
        problems.append(
            f"banner says {shown} finding(s) but the headline says {total_findings}")
    if total != len(THE_TEN):
        problems.append(f"banner claims {total} vectors, not {len(THE_TEN)}")
    rows = _CHAIN_ROW_RE.findall(report)
    if not rows:
        problems.append("no vector-status table to reconcile the vectors-hit count against")
    else:
        hit_rows = sum(1 for mark, _pid in rows if mark not in ("✅", "⚠️"))
        if hit_rows != hit:
            problems.append(
                f"banner says {hit} vector(s) hit but the vector-status table "
                f"marks {hit_rows}")
        if len(rows) != len(THE_TEN):
            problems.append(
                f"vector-status table lists {len(rows)} vectors, not {len(THE_TEN)}")
    if impostor not in ("ran", "partial", "SKIPPED", "not recorded"):
        problems.append(f"banner impostor state {impostor!r} is not one of the "
                        "four honest states")
    return Check(name, not problems,
                 f"{shown} finding(s), {hit}/{total} vectors hit, {workflows} "
                 f"workflow(s), impostor {impostor}"
                 if not problems else "; ".join(problems))


def check_vector_status_table_covers_the_ten(report: str) -> Check:
    name = "vector-status table lists all ten vectors (clean ones included)"
    rows = _CHAIN_ROW_RE.findall(report)
    if not rows:
        return Check(name, False, "no vector-status table in the report")
    listed = {pid for _mark, pid in rows}
    missing = sorted(THE_TEN - listed)
    extra = sorted(listed - THE_TEN)
    problems = []
    if missing:
        problems.append(f"vectors with no status row: {missing}")
    if extra:
        problems.append(f"rows for vectors outside the manifest: {extra}")
    return Check(name, not problems,
                 f"all {len(THE_TEN)} vectors have a status row"
                 if not problems else "; ".join(problems))


def check_no_duplicate_occurrences(report: str) -> Check:
    name = "no exact-duplicate occurrences within a finding (dedup intact)"
    bad: list[str] = []
    for m in re.finditer(r"Occurrences \((\d+)\):\n((?:- .*\n?)+)", report):
        declared = int(m.group(1))
        bullets = [b for b in m.group(2).splitlines() if b.startswith("- ")]
        if len(bullets) != len(set(bullets)):
            dupes = sorted({b for b in bullets if bullets.count(b) > 1})
            bad.append(f"duplicate occurrence bullet(s): {dupes[:3]}")
        if declared != len(bullets):
            bad.append(f"declared {declared} occurrences but listed {len(bullets)}")
    return Check(name, not bad, "no duplicate/under-counted occurrence lists" if not bad
                 else "; ".join(bad))



def check_skill_commit_provenance(report: str, skill_repo: Path | None) -> Check:
    name = "report's skill commit matches the skill checkout (provenance)"
    m = re.search(r"skill commit `([0-9a-f]+)(-dirty)?`", report)
    if not m:
        vm = re.search(r"skill v([0-9]+\.[0-9]+\.[0-9]+) — commit unknown", report)
        if vm:
            return Check(
                name, True,
                f"installed skill v{vm.group(1)} — no git commit, version-stamped",
                skipped=True,
            )
        return Check(name, False,
                     "no `skill commit` or version stamp recorded in the Scanner row")
    recorded, dirty = m.group(1), bool(m.group(2))
    if skill_repo is None:
        note = "recorded " + recorded + ("-dirty" if dirty else "")
        return Check(name, True, note + " (no --skill-repo to compare)", skipped=True)
    try:
        head = subprocess.run(
            ["git", "-C", str(skill_repo), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=10,
        ).stdout.strip()
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return Check(name, True, "git unavailable", skipped=True)
    ok = head.startswith(recorded) or recorded.startswith(head)
    detail = f"recorded {recorded}{'-dirty' if dirty else ''} vs HEAD {head}"
    if ok and dirty:
        detail += " — recorded with uncommitted changes (provenance flagged, good)"
    return Check(name, ok, detail)


def check_against_findings_json(report: str, findings_path: Path | None) -> Check:
    name = "headline findings total matches the findings JSON occurrence count"
    if findings_path is None:
        return Check(name, True, "no --findings to compare", skipped=True)
    try:
        data = json.loads(findings_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return Check(name, False, f"could not read findings JSON: {e}")
    raw = data.get("findings") or []
    seen, deduped = set(), 0
    for f in raw:
        key = (f.get("source", "ci-secure"), f.get("pattern", ""),
               f.get("workflow_file", ""), f.get("line", 0), (f.get("evidence") or "").strip())
        if key not in seen:
            seen.add(key)
            deduped += 1
    total = _findings_total(report)
    if total is None:
        return Check(name, False, "no `## Critical findings: **N**` headline")
    ok = total == deduped
    return Check(name, ok, f"report {total} == deduped JSON {deduped}" if ok
                 else f"report headline={total} but deduped JSON has {deduped} "
                      f"(raw {len(raw)})")


def _git_modified_files(clone: Path) -> set[str] | None:
    try:
        r = subprocess.run(
            ["git", "-C", str(clone), "diff", "--name-only", "HEAD"],
            capture_output=True, text=True, timeout=15,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    return {ln.strip() for ln in r.stdout.splitlines() if ln.strip()}


def _finding_pattern_map(report: str) -> dict[str, str]:
    return {
        m.group(2): m.group(1)
        for m in re.finditer(
            r"^\|\s*[^|✅⚠️]*\|\s*`(P[\d.]+)`\s*—\s*\[[^\]]*\]\(#finding-(\d+)\)",
            report, re.MULTILINE,
        )
    }


def check_clone_fixes(
    report: str, findings_path: Path | None, clone: Path | None,
) -> Check:
    name = "report's recorded fixes match the files changed in the clone"
    if clone is None:
        return Check(name, True, "no --clone to cross-check", skipped=True)
    modified = _git_modified_files(clone)
    if modified is None:
        return Check(name, True, "clone is not a git repo / git unavailable", skipped=True)

    occ_by_pattern: dict[str, set[str]] = {}
    if findings_path:
        try:
            data = json.loads(findings_path.read_text(encoding="utf-8"))
            for f in data.get("findings") or []:
                occ_by_pattern.setdefault(f.get("pattern", ""), set()).add(
                    f.get("workflow_file", ""))
        except (OSError, ValueError):
            pass

    pat_map = _finding_pattern_map(report)
    accounted: set[str] = set()
    problems: list[str] = []
    for m in re.finditer(
        r"^## (?!#)\s*(PARTIALLY FIXED|FIXED)\s+—.*?Finding\s+(\d+)", report, re.MULTILINE,
    ):
        kind, n = m.group(1), m.group(2)
        files = occ_by_pattern.get(pat_map.get(n, ""), set())
        accounted |= files
        if files and kind == "FIXED" and (files - modified):
            problems.append(
                f"Finding {n} ({pat_map.get(n)}) marked FIXED but these "
                f"occurrence files are unchanged in the clone: {sorted(files - modified)}")
    fa = re.search(r"^##\s+Fixes applied(.*?)(?:\n##\s|\Z)", report, re.S | re.MULTILINE)
    if fa:
        accounted |= set(re.findall(r"\.github/workflows/[\w./-]+\.ya?ml", fa.group(1)))
    unaccounted = {f for f in modified if f.endswith((".yml", ".yaml"))} - accounted
    if unaccounted:
        problems.append(
            f"{len(unaccounted)} workflow file(s) changed in the clone but not "
            f"recorded as a fix in the report (FIXED heading or `## Fixes "
            f"applied`): {sorted(unaccounted)[:6]}")
    return Check(name, not problems,
                 "every FIXED finding's files changed and every changed file is recorded"
                 if not problems else "; ".join(problems))


def check_scope_honesty_line(report: str) -> Check:
    name = "scope-honesty line present (critical-only, not comprehensive)"
    needle = "Critical exploit-chain checks only"
    ok = needle in report and "not a comprehensive audit" in report
    return Check(name, ok, "present" if ok else f"missing the verbatim scope line ({needle!r} …)")


def check_gh_impostor_status_line(report: str) -> Check:
    name = "impostor-SHA (P14.11) ran/partial/skipped status rendered honestly"
    if "P14.11" not in report:
        return Check(name, False, "no P14.11 status anywhere in the report")
    skipped = re.search(r"P14\.11[^\n]*(SKIPPED|skipped)", report)
    ran = re.search(r"P14\.11[^\n]*(ran|verified|PARTIAL|partial)", report)
    if not (skipped or ran):
        return Check(name, False,
                     "P14.11 mentioned but no ran / PARTIAL / SKIPPED state stated")
    green_unverified = [
        ln.strip() for ln in report.splitlines()
        if "✅" in ln and re.search(r"UNVERIFIED|INCONCLUSIVE", ln)
    ]
    if green_unverified:
        return Check(name, False,
                     "unverified/inconclusive pin rendered with ✅ (reads as "
                     f"checked-and-clean): {green_unverified[:2]}")
    state = "skipped, loudly" if skipped else "ran/partial"
    return Check(name, True, state)


def check_catalog_manifest_complete(findings_path: Path | None) -> Check:
    name = "scan evaluated all ten catalog vectors (no silently dropped entry)"
    if findings_path is None:
        return Check(name, True, "no --findings to compare", skipped=True)
    try:
        data = json.loads(findings_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return Check(name, False, f"could not read findings JSON: {e}")
    evaluated = data.get("catalog_patterns_evaluated")
    if evaluated is None:
        return Check(name, True, "findings JSON carries no "
                     "`catalog_patterns_evaluated`", skipped=True)
    got = set(evaluated)
    missing = sorted(THE_TEN - got)
    extra = sorted(got - THE_TEN)
    if missing or extra:
        parts = []
        if missing:
            parts.append(f"never evaluated: {missing}")
        if extra:
            parts.append(f"not in the ten-vector manifest: {extra}")
        return Check(name, False, "; ".join(parts))
    return Check(name, True, f"all {len(THE_TEN)} vectors evaluated")


_FINDING_HEADING_RE = re.compile(
    r"^## (?!#)(?:(?:PARTIALLY )?FIXED — )?(?:\S+ )?Finding \d+", re.M)


def _rendered_finding_sections(report: str) -> str:
    starts = [m.start() for m in _FINDING_HEADING_RE.finditer(report)]
    if not starts:
        return ""
    bounds = starts[1:] + [len(report)]
    chunks = []
    for start, stop in zip(starts, bounds):
        chunk = report[start:stop]
        body_at = chunk.find("\n") + 1
        tail = re.search(r"^## (?!#)", chunk[body_at:], re.M) if body_at else None
        if tail:
            chunk = chunk[: body_at + tail.start()]
        chunks.append(chunk)
    return "\n".join(chunks)


def check_every_group_rendered(report: str, findings_path: Path | None) -> Check:
    name = "every findings-JSON group has a rendered section (no trimming)"
    if findings_path is None:
        return Check(name, True, "no --findings to compare", skipped=True)
    try:
        data = json.loads(findings_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return Check(name, False, f"could not read findings JSON: {e}")
    patterns = {f.get("pattern") for f in (data.get("findings") or [])}
    sections = _rendered_finding_sections(report)
    missing = sorted(
        p for p in patterns
        if p and f"`{p}`" not in sections and p not in sections
    )
    return Check(name, not missing,
                 f"all {len(patterns)} group(s) rendered" if not missing
                 else f"groups missing from the report: {missing}")


_SCENARIO_HEADINGS = (
    "What this workflow does",
    "Why ci-secure flagged it",
    "What would have to go wrong first",
    "What an attacker could do then",
    "Verdict",
    "How to close it",
)
_ATTACKER_HEADING = "What an attacker could do then"


def _finding_section_bodies(report: str) -> list[str]:
    joined = _rendered_finding_sections(report)
    starts = [m.start() for m in _FINDING_HEADING_RE.finditer(joined)]
    return [joined[a:b] for a, b in zip(starts, starts[1:] + [len(joined)])]


def _h4_body(section: str, heading: str) -> str | None:
    m = re.search(rf"^#### {re.escape(heading)}[ \t]*$", section, re.M)
    if not m:
        return None
    rest = section[m.end():]
    nxt = re.search(r"^#{2,4} ", rest, re.M)
    return (rest[: nxt.start()] if nxt else rest).strip()


def check_scenarios_on_rendered_findings(report: str) -> Check:
    name = "every rendered finding has a repo-specific scenario"
    sections = _finding_section_bodies(report)
    n_findings = len(sections)
    if n_findings == 0:
        return Check(name, True, "zero findings (first-class clean report)", skipped=True)
    missing = 0
    not_specific = 0
    for sec in sections:
        bodies = [_h4_body(sec, h) for h in _SCENARIO_HEADINGS]
        attacker = bodies[_SCENARIO_HEADINGS.index(_ATTACKER_HEADING)]
        if not attacker:
            missing += 1
            continue
        if "catalog description" in attacker or not all(bodies):
            not_specific += 1
    if missing:
        return Check(name, False,
                     f"{missing} of {n_findings} finding(s) have no "
                     f"'{_ATTACKER_HEADING}' section")
    if not_specific == n_findings:
        return Check(name, False,
                     f"all {n_findings} finding(s) lack the repo-specific "
                     "sections (the catalog's generic description, or a "
                     "scenario without every plain section) — not one "
                     "repo-specific scenario was written")
    tail = (f" ({not_specific} lack the repo-specific sections)"
            if not_specific else "")
    return Check(name, True,
                 f"{n_findings - not_specific} of {n_findings} finding(s) "
                 f"carry every plain section{tail}")


def _cell_text(value: object) -> str:
    return " ".join(str(value or "").split()).replace("|", "\\|")


def check_no_scanner_internal_markers(report: str) -> Check:
    name = "no scanner-internal marker reaches the report"
    banned = [
        ("\x00", "the opaque-directory sentinel (a NUL byte)"),
        ("\\u0000", "an escaped NUL"),
        ("\x00wd:", "the opaque-directory prefix"),
        ("$SUBST", "the command-substitution stand-in"),
        ("$SELF_REPO", "the self-repository stand-in"),
    ]
    hits = [why for token, why in banned if token in report]
    if re.search(r"\$EXPR\d", report):
        hits.append("an expression stand-in (`$EXPRn`)")
    if hits:
        return Check(name, False, "; ".join(hits))
    return Check(name, True, "clean")


def check_no_rendered_security_score(report: str) -> Check:
    name = "no aggregate security score is rendered in the report"
    banned = [
        ("Security score", "the score line"),
        ("/100", "a score out of 100"),
        ("scored facts pass", "a passed/scored ratio"),
        ("scored config facts", "a scored-facts framing"),
    ]
    hits = [why for token, why in banned if token in report]
    return Check(name, not hits, "clean — no aggregate rendered" if not hits
                 else f"the report renders {', '.join(hits)}")


def check_config_hygiene_facts_rendered(
    report: str, findings_path: Path | None
) -> Check:
    name = "every config hygiene fact in the findings JSON is rendered"
    if findings_path is None:
        return Check(name, True, "no --findings to compare", skipped=True)
    try:
        data = json.loads(findings_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return Check(name, False, f"could not read findings JSON: {e}")
    if "security_score" not in data:
        return Check(name, True, "no config facts in the JSON", skipped=True)
    score = data.get("security_score")
    if not isinstance(score, dict):
        return Check(name, False,
                     f"`security_score` is a {type(score).__name__}, not an "
                     "object")
    if "## 🧰 Config hygiene checks" not in report:
        return Check(name, False, "the JSON carries config facts but the "
                                  "report has no hygiene-checks section")
    facts = score.get("facts") if isinstance(score.get("facts"), list) else []
    if not facts:
        if "Nothing here was checked" not in report:
            return Check(name, False,
                         "the JSON carries a config-facts block with no facts "
                         "but the report never states that nothing was "
                         "checked")
    missing = [
        f.get("fact_id") for f in facts
        if isinstance(f, dict) and _cell_text(f.get("fact")) not in report
    ]
    if missing:
        return Check(name, False,
                     f"fact(s) not rendered: {', '.join(map(str, missing))}")
    return Check(name, True, f"{len(facts)} hygiene row(s) rendered")


_ALLOWED_H2 = (
    re.compile(r"^## Critical findings: \*\*\d+\*\*"),
    re.compile(r"^## 🔗 Vector map"),
    re.compile(r"^## 🧰 Config hygiene checks"),
    re.compile(r"^## 📖 What each vector checks"),
    re.compile(r"^## ⚙️ Methodology"),
    re.compile(r"^## 🗄️ Data sources"),
    re.compile(r"^## Fixes applied"),
    re.compile(
        r"^## (?:FIXED — |PARTIALLY FIXED — )?(?:🟥|🟧|⬜|📄) ?Finding \d+:"
    ),
)


def check_source_fences_quote_only_source(report: str) -> Check:
    name = "```yaml evidence fences quote only numbered source lines"
    gutter = re.compile(r"\d+:(?: |$)")
    bad: list[str] = []
    fence: list[str] | None = None
    for raw in report.splitlines():
        line = raw.strip()
        if fence is None:
            if line == "```yaml":
                fence = []
            continue
        if line == "```":
            if any(gutter.match(ln) for ln in fence):
                bad += [ln[:110] for ln in fence if not gutter.match(ln)]
            fence = None
            continue
        if line:
            fence.append(line)
    if bad:
        return Check(
            name, False,
            f"{len(bad)} non-source line(s) inside a yaml evidence fence — "
            f"first: {bad[0]!r}",
        )
    return Check(name, True, "every fenced evidence line carries a gutter")


def check_no_forged_headings(report: str) -> Check:
    name = "no forged `## ` headings outside the known-heading set"
    bad: list[str] = []
    in_fence = False
    for line in report.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if line.startswith("## ") and not any(p.match(line) for p in _ALLOWED_H2):
            bad.append(line[:70])
    return Check(name, not bad,
                 "all `## ` headings are renderer-emitted" if not bad
                 else f"{len(bad)} forged heading(s): {bad[:3]}")


def run_checks(
    report: str, report_path: Path | None,
    findings_path: Path | None, skill_repo: Path | None,
    clone: Path | None = None,
    catalog_url: str | None = None,
) -> list[Check]:
    return [
        check_findings_total_matches_breakdown(report),
        check_group_splits_sum_to_count(report),
        check_finding_anchors_resolve(report),
        check_chain_anchors_resolve(report),
        check_anchor_precedes_its_heading(report),
        check_no_broken_definition_rows(report),
        check_no_absolute_scratch_paths(report),
        check_no_dangling_colon_before_link(report),
        check_no_fragment_fix_summary(report),
        check_catalog_links_are_published(report, catalog_url),
        check_catalog_anchors_are_live(report),
        check_coverage_row_consistent(report),
        check_scanned_date_present(report, report_path),
        check_no_duplicate_occurrences(report),
        check_skill_commit_provenance(report, skill_repo),
        check_against_findings_json(report, findings_path),
        check_clone_fixes(report, findings_path, clone),
        check_scope_honesty_line(report),
        check_gh_impostor_status_line(report),
        check_catalog_manifest_complete(findings_path),
        check_every_group_rendered(report, findings_path),
        check_scenarios_on_rendered_findings(report),
        check_banner_present_and_consistent(report),
        check_vector_status_table_covers_the_ten(report),
        check_no_rendered_security_score(report),
        check_no_scanner_internal_markers(report),
        check_config_hygiene_facts_rendered(report, findings_path),
        check_no_forged_headings(report),
        check_source_fences_quote_only_source(report),
    ]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Verify a ci-secure report's invariants.")
    p.add_argument("--report", required=True, type=Path)
    p.add_argument("--findings", type=Path, help="findings JSON the report came from")
    p.add_argument("--skill-repo", type=Path, help="skill git checkout, to check commit provenance")
    p.add_argument("--clone", type=Path, help="audited repo checkout, to confirm recorded fixes actually changed files")
    p.add_argument("--catalog-url", type=str, default=None,
                   help="the --catalog-url the report was rendered with, if any")
    args = p.parse_args(argv)

    report = args.report.read_text(encoding="utf-8")
    checks = run_checks(report, args.report, args.findings, args.skill_repo,
                        args.clone, args.catalog_url)

    failed = 0
    for c in checks:
        if c.skipped:
            tag = "SKIP"
        elif c.ok:
            tag = "PASS"
        else:
            tag = "FAIL"
            failed += 1
        print(f"{tag}  {c.name}" + (f"  — {c.detail}" if c.detail else ""))
    print()
    if failed:
        print(f"❌ {failed} check(s) failed")
        return 1
    print("✅ all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
