def _spine_job_identities(graph: dict, wf: str, job: str,
                          base: Callable[[str], str]) -> list[str]:
    b = base(job)
    out = [b] if b else []
    jobs_in_wf = _as_dict(_as_dict(graph).get(wf))
    names: dict[str, int] = {}
    for jid, info in jobs_in_wf.items():
        nm = base(_as_dict(info).get("name") or jid)
        if nm:
            names[nm] = names.get(nm, 0) + 1
    for jid, info in jobs_in_wf.items():
        nm = base(_as_dict(info).get("name") or jid)
        if names.get(nm, 0) > 1:
            continue  # collision: this display name identifies more than one job — no alias.
        for alias in ((nm,) if base(jid) == b else ((base(jid),) if nm == b else ())):
            if alias and alias not in out:
                out.append(alias)
    return out


_FAILURE_WASTE_PATTERNS = frozenset({"OPT35", "OPT46", "OPT48", "OPT57", "OPT64"})


def _measured_compute_basis_for(f: dict) -> str:
    if str(f.get("pattern") or "") in _FAILURE_WASTE_PATTERNS:
        return "all_runs"
    if f.get("sizing_basis") == "measured":
        return "all_runs"
    cert = f.get("tier2_neutrality")
    if isinstance(cert, dict) and cert:
        return "all_runs"
    return "completed"


def check_saving_within_measured_compute(report: str, findings_path: Path | None) -> Check:
    name = "each finding's runner-minute saving is within its jobs' measured compute"
    if not findings_path:
        return Check(name, True, "no findings path", skipped=True)
    data, err = _load_findings_doc(findings_path)
    if err:
        return Check(name, True, err, skipped=True)
    spine = _as_dict(data.get("runner_minute_spine"))
    rows = _as_list(spine.get("rows"))
    if not rows or spine.get("render_ready") is not True:
        return Check(name, True, "no render-ready runner-minute cost spine — no measured compute to "
                     "bound against", skipped=True)

    def _base(job: str) -> str:
        return _cmp_name(re.sub(r"\s*\([^()]*\)\s*$", "", str(job or "")).strip())

    graph = _as_dict(data.get("workflow_job_graph"))

    def _identities(wf: str, job: str) -> list[str]:
        return _spine_job_identities(graph, wf, job, _base)

    def _templated_in_wf(wf: str, b: str) -> bool:
        for jid, info in _as_dict(graph.get(wf)).items():
            if _base(jid) == b and _job_name_is_templated(info):
                return True
        return False

    split = spine.get("measured_compute_basis") == "completed_job_runs_only"
    continue_on_error: set[tuple[str, str]] = set()
    for gwf, gjobs in graph.items():
        for jid, info in _as_dict(gjobs).items():
            info = _as_dict(info)
            if info.get("continue_on_error") is True:
                continue_on_error.add((str(gwf), _base(jid)))
                continue_on_error.add((str(gwf), _base(str(info.get("name") or jid))))
    compute: dict[tuple[str, str], float] = {}
    compute_all: dict[tuple[str, str], float] = {}
    unsplit: set[tuple[str, str]] = set()
    for r in rows:
        r = _as_dict(r)
        wf = str(r.get("workflow_file") or "")
        jb = _base(r.get("job_name") or "")
        bill = _num(r.get("billable_equiv_min_per_month")) or 0.0
        completed = _num(r.get("completed_billable_equiv_min_per_month")) if split else None
        if completed is None:
            status = str(r.get("status_filter") or "").strip()
            if split or (status and status != "success") or (wf, jb) in continue_on_error:
                unsplit.add((wf, jb))
            completed = bill
        if wf and jb:
            compute[(wf, jb)] = compute.get((wf, jb), 0.0) + completed
            compute_all[(wf, jb)] = compute_all.get((wf, jb), 0.0) + bill

    checked = 0
    uncovered: list[str] = []
    partial: list[str] = []
    failures: list[str] = []
    for f in _as_list(data.get("findings")):
        f = _as_dict(f)
        saving = _num(f.get("runner_min_saving"))
        if saving is None or saving <= 0:
            continue
        wf = str(f.get("workflow_file") or "")
        jobs = [str(j) for j in _as_list(f.get("affected_jobs")) if str(j).strip()]
        if not jobs:
            continue
        every_run = _measured_compute_basis_for(f) == "all_runs"
        matched = 0
        distinct = 0
        bound_c = bound_a = 0.0
        seen: set[str] = set()
        mixed: list[str] = []
        for j in jobs:
            b = _base(j)
            if not b:
                continue
            cands = _identities(wf, j)
            key = next(((wf, c) for c in cands if (wf, c) in compute), None)
            ident = key[1] if key else b
            if ident in seen:
                continue
            seen.add(ident)
            distinct += 1
            if key:
                matched += 1
                bound_c += compute[key]
                bound_a += compute_all[key]
                if key in unsplit:
                    mixed.append(j)
            elif not _templated_in_wf(wf, b):
                alt = [(compute_all[k] if every_run else v, k)
                       for k, v in compute.items() if k[1] == b]
                if alt:
                    matched += 1
                    _best, best_key = max(alt)
                    bound_c += compute[best_key]
                    bound_a += compute_all[best_key]
                    if best_key in unsplit:
                        mixed.append(j)
        if mixed and not every_run:
            failures.append(
                f"finding `{f.get('pattern', '?')}` is bounded by measured compute for {mixed} that "
                "may include timed-out, cancelled or killed job runs (a pre-split cost-spine row "
                "sampled from all run conclusions, or from a job marked continue-on-error) — "
                "measured compute counts completed job runs; re-run the collector so each row "
                "stamps `completed_billable_equiv_min_per_month`")
            continue
        all_excluded = (not every_run) and matched > 0 and bound_c <= 0 < bound_a
        if all_excluded:
            failures.append(
                f"finding `{f.get('pattern', '?')}` credits {saving:g} min/mo of runner-time but "
                f"every sampled run of its affected job(s) {jobs} was excluded from measured "
                "compute (timed out, cancelled, or failed at or past the 6-hour default "
                "timeout); a saving on those jobs must render unsized")
            continue
        bound = bound_a if every_run else bound_c
        if matched == 0:
            uncovered.append(f"{f.get('pattern', '?')}({', '.join(jobs[:2])})")
            continue
        if matched < distinct:
            partial.append(f"{f.get('pattern', '?')}({matched}/{distinct} jobs)")
        checked += 1
        if saving > bound * 1.02 + 0.1:
            what = ("billable compute across every sampled run" if every_run
                    else "billable compute from completed job runs")
            failures.append(
                f"finding `{f.get('pattern', '?')}` credits {saving:g} min/mo of runner-time but its "
                f"affected job(s) {jobs} measure only {round(bound, 1):g} min/mo of {what} in the "
                "cost spine — a fix cannot save more minutes than the jobs consume (the saving "
                "model overstates the job's measured cost)")
    if failures:
        more = f" (+{len(failures) - 6} more)" if len(failures) > 6 else ""
        return Check(name, False, f"{len(failures)} refused: " + "; ".join(failures[:6]) + more)
    detail = f"{checked} credited saving(s) within measured compute"
    if partial:
        detail += (f"; {len(partial)} bounded on the resolved job subset only "
                   f"(partial coverage): {', '.join(partial[:4])}")
    if uncovered:
        detail += (f"; {len(uncovered)} finding(s) had no affected job in the cost spine "
                   f"(coverage gap, not bounded): {', '.join(uncovered[:4])}")
    if checked == 0:
        why = ("no credited runner-minute savings to bound" if not uncovered
               else f"could not bound any credited saving — {detail}")
        return Check(name, True, why, skipped=True)
    return Check(name, True, detail)


_FRAMING_VOCABULARY = (
    "slowest check a typical PR waits on",
    "slowest check a PR waits on",
    "slowest a PR waits on",
    "wall-clock-neutral runner spend",
    "wall-clock-neutral runner capacity",
    "machine-derived proof",
    "modeled bill opportunities remain",
    "modeled runner-minute opportunities remain",
)


def _spans_exact(haystack: str, needle: str) -> list[tuple[int, int]]:
    spans, start = [], 0
    while needle:
        i = haystack.find(needle, start)
        if i == -1:
            break
        spans.append((i, i + len(needle)))
        start = i + 1
    return spans


def _framing_spans(report: str, template: str) -> list[tuple[int, int]]:
    words = template.split()
    if not words:
        return []
    pattern = re.compile(r"\s+".join(re.escape(w) for w in words), re.IGNORECASE)
    return [(m.start(), m.end()) for m in pattern.finditer(report)]


def check_claims_cover_framing_vocabulary(report: str, report_path: Path | None = None) -> Check:
    name = "every 'slowest ... waits on' framing phrase is a registered claim"
    manifest = _load_claims(report_path)
    if not manifest or "slowest_gate_framing" not in _as_list(manifest.get("families_migrated")):
        return Check(name, True,
                     "no claims manifest declaring the slowest_gate_framing family (manifest-less "
                     "or pre-007 artifact) — coverage meta-guard not applicable; the text-parsing "
                     "guards still cover this report", skipped=True)
    claim_spans: list[tuple[int, int]] = []
    for c in _as_list(manifest.get("claims")):
        if isinstance(c, dict):
            claim_spans.extend(_spans_exact(report, str(c.get("rendered", ""))))
    n_occ, uncovered = 0, []
    for tmpl in _FRAMING_VOCABULARY:
        for (s, e) in _framing_spans(report, tmpl):
            n_occ += 1
            if not any(cs <= s and e <= ce for (cs, ce) in claim_spans):
                line = report.count("\n", 0, s) + 1
                uncovered.append(f"line {line}: {report[s:e]!r} (phrase {tmpl!r})")
    if uncovered:
        return Check(name, False,
                     f"{len(uncovered)} framing phrase occurrence(s) are NOT backed by any "
                     "registered claim (an unregistered 'slowest ... waits on' sentence shipped, "
                     "or a manifest lost a framing claim): " + "; ".join(uncovered[:6]))
    return Check(name, True,
                 f"all {n_occ} framing phrase occurrence(s) across {len(_FRAMING_VOCABULARY)} "
                 "template(s) are backed by a registered claim's rendered sentence")



_TIER2_MARKER_RE = re.compile(
    r"<!--\s*ci-speedup:tier2-finding\s+id=([^\s]+)\s+pattern=(OPT\d+)\s*-->")
_RUNNER_MINUTE_SPINE_MARKER_RE = re.compile(
    r"<!--\s*ci-speedup:runner-minute-spine(?:\s+[\s\S]*?)?-->",
    re.IGNORECASE)
_RUNNER_MINUTE_SPINE_HIDDEN_RE = re.compile(
    r"\+(\d+)\s+more\s+runner-minute\s+rows?\s+hidden",
    re.IGNORECASE)
_RUNNER_MINUTE_SPINE_VISIBLE_SURFACE_RE = re.compile(
    r"(?im)^(?:#{1,6}\s+.*(?:cost\s+spine|where\s+runner\s+minutes\s+go)|"
    r"\|\s*total\s*\|(?:[^|\n]*\|){6}\s*[-\d])")
_RUNNER_MINUTE_SPINE_REQUIRED_HEADERS = {
    "workflow": "workflow_file",
    "job": "job_name",
    "runner": "runner_label",
    "event": "event_scope",
    "status": "status_filter",
    "attempt": "attempt_filter",
    "volume": "volume_filter",
    "raw min/mo": "raw_compute_runner_min_per_month",
    "rounded-up min/mo": "billable_equiv_min_per_month",
    "share": "share_of_all_row_total",
}
_VR_RUNNER_MINUTE_SPINE_CAP = 12
_VR_TIER2_CAP = 12
_TIER2_TOPLEVEL_STAMP_KEYS = ("events_by_wf", "repo_visibility")


def _num(v: object) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        out = float(v)
        return out if math.isfinite(out) else None
    try:
        out = float(str(v))
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _load_findings_doc(findings_path: Path | None) -> tuple[dict, str | None]:
    if findings_path is None:
        return {}, "no --findings to inspect"
    try:
        data = json.loads(findings_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        return {}, f"findings unreadable: {e}"
    return _as_dict(data), None


def check_required_check_advice_proof(report: str, findings_path: Path | None) -> Check:
    name = "required-check advice is backed by both protection reads"
    data, error = _load_findings_doc(findings_path)
    if error:
        return Check(name, True, error, skipped=True)
    expected = (
        data.get("required_checks_complete") is True
        and data.get("required_checks_rulesets_read") is True
        and data.get("required_checks_classic_read") is True)
    stamped = data.get("required_checks_advice_complete")
    if (stamped is True) != expected:
        return Check(
            name, False,
            "required_checks_advice_complete does not equal the conjunction of "
            "complete, rulesets-read, and classic-read evidence")
    if not expected and "OPT71 recipe (c)" in report:
        return Check(
            name, False,
            "the report authorizes the off-PR recipe without both protection reads")
    empty_complete = expected and data.get("required_checks") == []
    empty_line = "No required checks are configured" in report
    unreadable_line = "Required checks were unreadable" in report
    if empty_complete and (not empty_line or unreadable_line):
        return Check(
            name, False,
            "a complete empty protection read is not rendered as configured-empty")
    if not empty_complete and empty_line:
        return Check(
            name, False,
            "the report claims no required checks without a complete empty read")
    return Check(
        name, True,
        "the advice stamp and configured-empty label agree with both source reads")


_VR_OPT64_MIN_RETRIED_RUNS = 3


def _vr_opt64_hold_reason(f: dict) -> str | None:
    if str(f.get("pattern") or "") != "OPT64" or f.get("advisory"):
        return None
    stamp = _as_dict(f.get("rerun_sample"))
    n = stamp.get("retried_runs")
    valid = lambda value: isinstance(value, int) and not isinstance(value, bool) and value >= 0
    if valid(n):
        passed, unsettled = stamp.get("passed_on_retry"), stamp.get("unsettled_on_retry")
        known = valid(passed) and valid(unsettled) and passed + unsettled <= n
    else:
        n = len(_as_list(_as_dict(_as_dict(f.get("measured_evidence")).get("table")).get("rows")))
        known = False
    if not known:
        if n < _VR_OPT64_MIN_RETRIED_RUNS:
            return f"rests on {n} retried run(s), below the minimum of {_VR_OPT64_MIN_RETRIED_RUNS}"
        return "retry outcomes are unavailable or invalid; re-collect before crediting a saving"
    runs = f"{n} retried run{'s' if n != 1 else ''}"
    if passed > 0:
        return f"in {passed} of {runs} the dominant job passed on the retry (flaky signal)"
    if unsettled > 0:
        return f"in {unsettled} of {runs} the dominant job did not fail again on the retry"
    if n < _VR_OPT64_MIN_RETRIED_RUNS:
        return f"rests on {runs}, below the minimum of {_VR_OPT64_MIN_RETRIED_RUNS}"
    return None


def check_opt64_minimum_sample(report: str, findings_path: Path | None) -> Check:
    name = "OPT64 is ranked only on enough retried runs"
    ranked = [fid for fid, pat in _tier2_markers(report) if pat == "OPT64"]
    if not ranked:
        return Check(name, True, "no ranked OPT64 row", skipped=True)
    data, err = _load_findings_doc(findings_path)
    if err:
        return Check(name, False, f"ranked OPT64 row(s) {ranked} but {err}")
    by_id = {_tier2_id(f, idx): f for idx, f in enumerate(_as_list(data.get("findings")), 1)
             if isinstance(f, dict)}
    bad = []
    for fid in ranked:
        f = by_id.get(fid)
        if f is None:
            bad.append(f"{fid}: no such finding")
            continue
        why = _vr_opt64_hold_reason(f)
        if why:
            bad.append(f"{fid}: {why}")
    return Check(name, not bad, "; ".join(bad) if bad
                 else f"{len(ranked)} ranked OPT64 row(s) meet the minimum sample")


_VR_OPT108_SHORT_RUN_S = 30.0
_VR_OPT108_MIN_PRICED_RUNS = 3


def _vr_opt108_problems(f: dict) -> list[str]:
    fid = str(f.get("id") or "OPT108")
    m = _as_dict(f.get("comment_runner_measurement"))
    saving = _num(f.get("runner_min_saving"))
    wall = _num(f.get("wall_clock_p50_s"))
    if wall:
        return [f"{fid}: comment runs do not gate a merge, but wall_clock_p50_s={wall}"]
    if m.get("status") != "measured":
        if saving is not None:
            return [f"{fid}: runner_min_saving={saving} without a measured "
                    "comment-run sample"]
        return []
    sampled = _num(m.get("sampled_runs")) or 0
    comment = _num(m.get("comment_runs")) or 0
    short = _num(m.get("short_success_runs")) or 0
    monthly = _num(m.get("workflow_runs_30d")) or 0
    mean_short = _num(m.get("mean_short_billable_min")) or 0
    mean_affected = _num(m.get("affected_mean_billable_min")) or 0
    cap = _num(m.get("affected_compute_min_30d"))
    bad = []
    if _num(m.get("short_floor_s")) != _VR_OPT108_SHORT_RUN_S:
        bad.append(f"{fid}: short_floor_s={m.get('short_floor_s')}, expected "
                   f"{_VR_OPT108_SHORT_RUN_S}")
    if (_num(m.get("priced_runs")) or 0) < _VR_OPT108_MIN_PRICED_RUNS:
        bad.append(f"{fid}: priced_runs={m.get('priced_runs')} is below "
                   f"{_VR_OPT108_MIN_PRICED_RUNS}")
    affected = {
        str(name) for name in _as_list(f.get("affected_jobs")) if str(name).strip()
    }
    sized = {
        str(name) for name in _as_list(m.get("sized_affected_jobs"))
        if str(name).strip()
    }
    if not sized or not sized.issubset(affected):
        bad.append(
            f"{fid}: sized_affected_jobs={sorted(sized)} is not a non-empty "
            f"subset of affected_jobs={sorted(affected)}")
    if not (0 < short <= comment <= sampled):
        bad.append(f"{fid}: short={short}, comment={comment}, sampled={sampled} "
                   "is not 0 < short <= comment <= sampled")
        return bad
    want_cap = round(monthly * mean_affected, 1)
    if cap is None or abs(cap - want_cap) > max(0.11, 0.001 * want_cap):
        bad.append(f"{fid}: affected_compute_min_30d={cap}, re-derived {want_cap}")
    want = round(min(monthly * short / sampled * mean_short, want_cap), 1)
    if saving is None or abs(saving - want) > max(0.11, 0.001 * want):
        bad.append(f"{fid}: runner_min_saving={saving}, re-derived {want}")
    elif cap is not None and saving > cap + 0.11:
        bad.append(f"{fid}: runner_min_saving={saving} exceeds the affected jobs' "
                   f"measured {cap} runner-min per 30 days")
    return bad


def check_opt108_comment_saving_rederived(report: str, findings_path: Path | None) -> Check:
    name = "OPT108 comment-run saving re-derives and stays within measured compute"
    data, err = _load_findings_doc(findings_path)
    if err:
        return Check(name, True, err, skipped=True)
    rows = [f for f in _as_list(data.get("findings"))
            if isinstance(f, dict) and f.get("pattern") == "OPT108"]
    if not rows:
        return Check(name, True, "no OPT108 finding", skipped=True)
    bad = [msg for f in rows for msg in _vr_opt108_problems(f)]
    return Check(name, not bad, "; ".join(bad) if bad
                 else f"{len(rows)} OPT108 finding(s) re-derived")


def _tier2_findings(data: dict) -> list[dict]:
    return [f for f in _as_list(data.get("findings"))
            if isinstance(f, dict)
            and not f.get("advisory")
            and _vr_opt64_hold_reason(f) is None
            and f.get("sizing_basis") == "measured"
            and isinstance(f.get("tier2_neutrality"), dict)
            and bool(f.get("tier2_neutrality"))
            and (_num(f.get("runner_min_saving")) or 0.0) > 0
            and _tier2_source_rows_cover_saving(f, _tier2_spine_source_rows(f, data))
            and _tier2_opt64_group_cover_ok(f, data)]


def _has_tier2_stamp_surface(data: dict) -> bool:
    for f in _as_list(data.get("findings")):
        if isinstance(f, dict) and ("sizing_basis" in f or "tier2_neutrality" in f):
            return True
    return False


def _has_tier2_top_level_surface(data: dict) -> bool:
    return any(k in data for k in _TIER2_TOPLEVEL_STAMP_KEYS)


def _has_positive_runner_min_candidate(data: dict) -> bool:
    return any(isinstance(f, dict)
               and not f.get("advisory")
               and _vr_opt64_hold_reason(f) is None
               and not str(f.get("tier2_superseded_by") or "").strip()
               and (_num(f.get("runner_min_saving")) or 0.0) > 0
               for f in _as_list(data.get("findings")))


def _tier2_ranked(data: dict) -> list[dict]:
    return sorted(_tier2_findings(data),
                  key=lambda f: (-(_num(f.get("runner_min_saving")) or 0.0),
                                 str(f.get("pattern", "")),
                                 str(f.get("id", ""))))


def _tier2_visible_ranked(data: dict) -> list[dict]:
    return _tier2_ranked(data)[:_VR_TIER2_CAP]


def _tier2_has_modeled_value(data: dict) -> bool:
    return any(isinstance(f, dict)
               and not f.get("advisory")
               and not str(f.get("tier2_superseded_by") or "").strip()
               and f.get("sizing_basis") != "measured"
               and (_num(f.get("runner_min_saving")) or 0.0) > 0
               for f in _as_list(data.get("findings")))


def _close(got: object, want: float, tol: float = 0.011) -> bool:
    val = _num(got)
    return val is not None and abs(val - want) <= tol


def _split_markdown_row(line: str) -> list[str]:
    raw = str(line).strip()
    if raw.startswith("|"):
        raw = raw[1:]
    if raw.endswith("|"):
        raw = raw[:-1]
    cells: list[str] = []
    cell: list[str] = []
    i = 0
    while i < len(raw):
        ch = raw[i]
        if ch == "\\" and i + 1 < len(raw) and raw[i + 1] == "|":
            cell.append("|")
            i += 2
            continue
        if ch == "|":
            cells.append("".join(cell))
            cell = []
        else:
            cell.append(ch)
        i += 1
    cells.append("".join(cell))
    return [_strip_runner_spine_cell(cell) for cell in cells]


def _strip_runner_spine_cell(cell: object) -> str:
    text = str(cell).strip()
    if len(text) >= 2 and text.startswith("`") and text.endswith("`"):
        return text[1:-1].strip()
    return text


def _visible_markdown_lines(text: str) -> list[str]:
    no_comments = re.sub(r"<!--[\s\S]*?-->", "", str(text or ""))
    out: list[str] = []
    in_fence = False
    for line in no_comments.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            continue
        if not in_fence and not line.startswith(("    ", "\t")):
            out.append(line)
    return out


def _nonfence_markdown_lines(text: str) -> list[str]:
    no_comments = re.sub(r"<!--[\s\S]*?-->", "", str(text or ""))
    out: list[str] = []
    fence: "tuple[str, int] | None" = None

    def _run(stripped: str, ch: str) -> int:
        n = 0
        while n < len(stripped) and stripped[n] == ch:
            n += 1
        return n

    for line in no_comments.splitlines():
        stripped = line.lstrip()
        if fence is None:
            for ch in ("`", "~"):
                n = _run(stripped, ch)
                if n >= 3:
                    fence = (ch, n)
                    break
            else:
                out.append(line)
        else:
            ch, opened = fence
            run_length = _run(stripped, ch)
            if run_length >= opened and not stripped[run_length:].strip():
                fence = None
    return out


def _markdown_separator(cells: list[str]) -> bool:
    return bool(cells) and all(re.fullmatch(r":?-{3,}:?", c.strip()) for c in cells)


def _runner_spine_rendered_null(cell: object) -> bool:
    text = _strip_render_artifacts(str(cell)).strip().lower()
    return text in {"", "-", "null", "none", "n/a"}


def _runner_spine_render_num(cell: object, *, percent_allowed: bool = False) -> float | None:
    text = _strip_render_artifacts(str(cell)).strip()
    if _runner_spine_rendered_null(text):
        return None
    pct = text.endswith("%")
    if pct and not percent_allowed:
        return None
    text = text.rstrip("%").replace("$", "").replace(",", "").strip()
    val = _num(text)
    if val is None:
        return None
    return val / 100.0 if pct else val


def _runner_spine_key_from_row(row: dict) -> tuple[str, str, str, str, str, str, str]:
    return (
        str(row.get("workflow_file") or ""),
        str(row.get("job_name") or ""),
        str(row.get("runner_label") or ""),
        str(row.get("event_scope") or ""),
        str(row.get("status_filter") or ""),
        str(row.get("attempt_filter") or ""),
        str(row.get("volume_filter") or ""),
    )


def _runner_spine_visible_sort_key(row: dict) -> tuple:
    billable = _num(_as_dict(row).get("billable_equiv_min_per_month")) or 0.0
    raw = _num(_as_dict(row).get("raw_compute_runner_min_per_month")) or 0.0
    return (-billable, -raw, _runner_spine_key_from_row(_as_dict(row)))


def _visible_runner_minute_spine_table_count(report: str) -> int:
    count = 0
    for line in _visible_markdown_lines(report):
        if not line.strip().startswith("|"):
            continue
        headers = {h.lower() for h in _split_markdown_row(line)}
        if set(_RUNNER_MINUTE_SPINE_REQUIRED_HEADERS).issubset(headers):
            count += 1
    return count


def _visible_runner_minute_spine_surface_count(report: str) -> int:
    return sum(1 for line in _visible_markdown_lines(report)
               if _RUNNER_MINUTE_SPINE_VISIBLE_SURFACE_RE.search(line))


def _parse_runner_minute_spine_table(
    report: str,
) -> tuple[list[dict], dict | None, int | None, str | None]:
    marker = _RUNNER_MINUTE_SPINE_MARKER_RE.search(report or "")
    if not marker:
        return [], None, None, None
    section = report[marker.end():]
    next_heading = re.search(r"^##\s+", section, re.MULTILINE)
    if next_heading:
        section = section[:next_heading.start()]
    lines = _visible_markdown_lines(section)
    table_idx = next((i for i, line in enumerate(lines) if line.strip().startswith("|")), None)
    if table_idx is None or table_idx + 1 >= len(lines):
        return [], None, None, "rendered cost-spine marker has no visible markdown table"
    headers = [h.lower() for h in _split_markdown_row(lines[table_idx])]
    separator = _split_markdown_row(lines[table_idx + 1])
    if not _markdown_separator(separator):
        return [], None, None, "rendered cost-spine table is missing a separator row"
    if len(separator) != len(headers):
        return [], None, None, "rendered cost-spine table separator width does not match headers"
    if len(headers) != len(set(headers)):
        return [], None, None, "rendered cost-spine table has duplicate columns"
    expected_headers = set(_RUNNER_MINUTE_SPINE_REQUIRED_HEADERS)
    missing = [h for h in _RUNNER_MINUTE_SPINE_REQUIRED_HEADERS if h not in headers]
    if missing:
        return [], None, None, (
            f"rendered cost-spine table missing columns: {', '.join(missing)}")
    extra = [h for h in headers if h not in expected_headers]
    if extra:
        return [], None, None, (
            f"rendered cost-spine table has extra columns: {', '.join(extra)}")
    idx = {h: headers.index(h) for h in headers}
    rendered: list[dict] = []
    total: dict | None = None
    total_count = 0
    table_end_idx = len(lines)
    for row_idx, line in enumerate(lines[table_idx + 2:], table_idx + 2):
        if not line.strip().startswith("|"):
            table_end_idx = row_idx
            break
        cells = _split_markdown_row(line)
        if len(cells) != len(headers):
            return [], None, None, "rendered cost-spine table row width does not match headers"
        row = {
            source_key: cells[idx[header]]
            for header, source_key in _RUNNER_MINUTE_SPINE_REQUIRED_HEADERS.items()
        }
        if str(row.get("workflow_file") or "").lower() == "total":
            total_count += 1
            if total_count > 1:
                return [], None, None, "rendered cost-spine table has duplicate Total rows"
            non_total_cells = [
                row.get("job_name"), row.get("runner_label"),
                row.get("event_scope"), row.get("status_filter"), row.get("attempt_filter"),
                row.get("volume_filter"),
            ]
            if any(str(cell or "").strip() for cell in non_total_cells):
                return [], None, None, "rendered cost-spine Total row has non-empty metadata cells"
            total = row
        else:
            if total is not None:
                return [], None, None, "rendered cost-spine Total row must be final"
            rendered.append(row)
    if not rendered:
        return [], total, None, "rendered cost-spine table has no data rows"
    hidden_count: int | None = None
    trailing_lines = lines[table_end_idx:]
    first_trailing = next((line.strip() for line in trailing_lines if line.strip()), "")
    if first_trailing:
        hidden_match = _RUNNER_MINUTE_SPINE_HIDDEN_RE.fullmatch(first_trailing)
        hidden_count = int(hidden_match.group(1)) if hidden_match else None
        if hidden_count is None and any(
                _RUNNER_MINUTE_SPINE_HIDDEN_RE.search(line) for line in trailing_lines):
            return [], None, None, "rendered cost-spine hidden-row disclosure is not adjacent to the table"
    return rendered, total, hidden_count, None


def _rendered_number_problem(label: str, got_cell: object, want: object, *,
                             tol: float = 0.011,
                             percent_allowed: bool = False) -> str | None:
    got = _runner_spine_render_num(got_cell, percent_allowed=percent_allowed)
    expected = _num(want)
    if expected is None:
        return None if _runner_spine_rendered_null(got_cell) else f"{label} should render as null"
    if got is None or abs(got - expected) > tol:
        return f"{label} does not match source"
    return None


_SPINE_UNFINISHED_REASONS = ("timed_out", "cancelled", "kill_window")


def _spine_split_monthly(row_billable: float, completed_sampled: int,
                         excluded_sampled: int) -> tuple[float, float]:
    total = completed_sampled + excluded_sampled
    if total <= 0:
        return 0.0, 0.0
    return (round(row_billable * completed_sampled / total, 3),
            round(row_billable * excluded_sampled / total, 3))


def _spine_row_completed_split(row: dict, occurrence_n: float, mean_billed: float,
                               positive_n: float | None) -> dict:
    problems: list[str] = []
    completed_n = row.get("completed_occurrence_count")
    completed_sampled = row.get("completed_sampled_billable_min")
    excluded_n = row.get("excluded_unfinished_occurrence_count")
    excluded_sampled = row.get("excluded_unfinished_sampled_billable_min")
    reasons = row.get("excluded_unfinished_by_reason")
    ints = (completed_n, completed_sampled, excluded_n, excluded_sampled)
    empty = {"completed_month": 0.0, "excluded_runs": 0, "excluded_sampled": 0,
             "excluded_month": 0.0, "by_reason": {r: 0 for r in _SPINE_UNFINISHED_REASONS}}
    if (not all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in ints)
            or not isinstance(reasons, dict) or set(reasons) != set(_SPINE_UNFINISHED_REASONS)
            or not all(isinstance(v, int) and not isinstance(v, bool) and v >= 0
                       for v in reasons.values())):
        return dict(empty, problems=[
            "completed / excluded job-run split missing or not whole counts"])
    if completed_n + excluded_n != occurrence_n:
        problems.append("completed_occurrence_count + excluded_unfinished_occurrence_count "
                        "does not equal sampled_job_occurrence_count")
    if sum(reasons.values()) != excluded_n:
        problems.append("excluded_unfinished_by_reason does not add up to "
                        "excluded_unfinished_occurrence_count")
    if abs(mean_billed * occurrence_n - (completed_sampled + excluded_sampled)) > (
            0.0005 * occurrence_n + 1e-6):
        problems.append("completed_sampled_billable_min + excluded_unfinished_sampled_billable_min "
                        "does not match the row's sampled billable minutes")
    if ((excluded_n == 0 and excluded_sampled != 0)
            or (completed_n == 0 and completed_sampled != 0)):
        problems.append("sampled billable minutes stamped on a half with no job runs")
    if positive_n is not None and positive_n >= occurrence_n and (
            completed_sampled < completed_n or excluded_sampled < excluded_n):
        problems.append("a half bills fewer minutes than it has job runs, though every sampled "
                        "run had a positive span (each bills at least one minute)")
    row_billable = _num(row.get("billable_equiv_min_per_month")) or 0.0
    completed_month, excluded_month = _spine_split_monthly(
        row_billable, completed_sampled, excluded_sampled)
    if not _close(row.get("completed_billable_equiv_min_per_month"), completed_month):
        problems.append("completed_billable_equiv_min_per_month does not rederive (measured "
                        "compute leaves out timed-out, cancelled and killed runs)")
    if (_num(row.get("completed_billable_equiv_min_per_month")) or 0.0) > row_billable + 0.0005:
        problems.append("completed_billable_equiv_min_per_month exceeds the row's "
                        "billable_equiv_min_per_month")
    if not _close(row.get("excluded_unfinished_billable_equiv_min_per_month"), excluded_month):
        problems.append("excluded_unfinished_billable_equiv_min_per_month does not rederive")
    return {"problems": problems, "completed_month": completed_month,
            "excluded_runs": excluded_n, "excluded_sampled": excluded_sampled,
            "excluded_month": excluded_month, "by_reason": dict(reasons)}


def _measured_compute_footnote(spine: dict) -> str:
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


def _spine_carries_split_facts(spine: dict) -> bool:
    if "excluded_unfinished" in spine or "completed_billable_equiv_min_per_month" in _as_dict(
            spine.get("totals")):
        return True
    return any(isinstance(r, dict) and any(k.startswith(("completed_", "excluded_unfinished_"))
                                           for k in r)
               for r in _as_list(spine.get("rows")))


def check_runner_minute_spine_contract(report: str, findings_path: Path | None) -> Check:
    name = "runner-minute cost spine source block is re-derivable"
    marker_count = len(_RUNNER_MINUTE_SPINE_MARKER_RE.findall(report or ""))
    rendered = marker_count > 0
    visible_spine_table_count = _visible_runner_minute_spine_table_count(report)
    visible_spine_surface_count = _visible_runner_minute_spine_surface_count(report)
    unmarked_visible = (
        visible_spine_table_count > (1 if rendered else 0) or
        (not rendered and visible_spine_surface_count > 0))
    visible_surface = rendered or visible_spine_table_count > 0 or visible_spine_surface_count > 0
    data, err = _load_findings_doc(findings_path)
    if err:
        if visible_surface:
            return Check(name, False,
                         f"rendered cost-spine marker/table without readable findings JSON: {err}")
        return Check(name, True, err, skipped=True)
    has_spine = "runner_minute_spine" in data
    spine = data.get("runner_minute_spine")
    if not isinstance(spine, dict):
        if has_spine:
            return Check(name, False, "runner_minute_spine source block is not an object")
        if visible_surface:
            return Check(
                name, False,
                "rendered cost-spine marker/table without runner_minute_spine source block")
        return Check(name, True, "no runner_minute_spine block and no rendered cost spine", skipped=True)
    rows_raw = spine.get("rows")
    totals_raw = spine.get("totals")
    render_ready = spine.get("render_ready")
    problems: list[str] = []
    if not isinstance(rows_raw, list):
        problems.append("runner_minute_spine.rows must be a list")
        rows: list = []
    elif not rows_raw and (
            render_ready is True or str(spine.get("coverage_scope") or "") !=
            "sampled_workflows_in_play_with_job_data"):
        problems.append(
            "runner_minute_spine.rows must be non-empty unless explicit coverage is blocked")
        rows: list = []
    else:
        rows = rows_raw
    if not isinstance(totals_raw, dict):
        problems.append("runner_minute_spine.totals must be an object")
        totals = {}
    else:
        totals = totals_raw
    rendered_rows: list[dict] = []
    rendered_total: dict | None = None
    rendered_hidden_count: int | None = None
    render_parse_error: str | None = None
    if rendered:
        if render_ready is not True:
            problems.append("rendered cost-spine marker is blocked while render_ready is not true")
        else:
            (rendered_rows, rendered_total, rendered_hidden_count,
             render_parse_error) = (
                _parse_runner_minute_spine_table(report))
    if marker_count > 1:
        problems.append("multiple runner-minute-spine markers are not allowed")
    if unmarked_visible:
        problems.append("visible cost-spine surface is missing the runner-minute-spine marker")
    if spine.get("schema_version") != 1:
        problems.append(f"schema_version={spine.get('schema_version')!r}")
    if str(spine.get("source") or "") != "jobs_api_sampled_runs":
        problems.append(f"source={spine.get('source')!r}")
    coverage_scope = str(spine.get("coverage_scope") or "")
    if coverage_scope not in {
            "sampled_workflows_with_job_data",
            "sampled_workflows_in_play_with_job_data",
    }:
        problems.append(f"coverage_scope={spine.get('coverage_scope')!r}")
    if not rendered and render_ready is not False:
        problems.append("render_ready must be false until rendered cells are round-tripped")
    if render_ready is False and not str(spine.get("render_blocker") or "").strip():
        problems.append("render_blocker is required while render_ready is false")
    if str(spine.get("extrapolation_basis") or "") != (
            "sampled_job_occurrence_fraction_x_all_status_30d_workflow_volume"):
        problems.append(f"extrapolation_basis={spine.get('extrapolation_basis')!r}")
    if str(spine.get("attempt_coverage") or "") != "latest_and_prior":
        problems.append(f"attempt_coverage={spine.get('attempt_coverage')!r}")
    stamped_prior_count = spine.get("prior_attempt_row_count")
    if bool(spine.get("prior_attempts_included")) != (
            isinstance(stamped_prior_count, int) and stamped_prior_count > 0):
        problems.append(
            "prior_attempts_included must equal prior_attempt_row_count > 0 "
            "(derived fact: it states what the sample contains, PR-S2)")
    repo_visibility = str(spine.get("repo_visibility") or data.get("repo_visibility") or "").lower()
    if repo_visibility not in {"public", "private", "internal"}:
        repo_visibility = ""
    seen: set[tuple[str, str, str, str, str, str, str]] = set()
    source_rows_by_key: dict[tuple[str, str, str, str, str, str, str], dict] = {}
    row_workflows: set[str] = set()
    latest_attempt_row_count = 0
    prior_attempt_row_count = 0
    total_raw = total_billed = 0.0
    basis_stamp = spine.get("measured_compute_basis")
    split_basis = basis_stamp is not None
    if split_basis and basis_stamp != "completed_job_runs_only":
        problems.append(f"measured_compute_basis={basis_stamp!r}")
    if not split_basis and _spine_carries_split_facts(spine):
        problems.append("completed / excluded split facts are present without "
                        "measured_compute_basis — the split cannot be trusted unstamped")
    total_completed = excluded_month = 0.0
    excluded_runs = excluded_sampled = 0
    excluded_reasons = {r: 0 for r in _SPINE_UNFINISHED_REASONS}
    for idx, raw_row in enumerate(rows, 1):
        row = _as_dict(raw_row)
        key = _runner_spine_key_from_row(row)
        if not all(key):
            problems.append(f"row {idx}: incomplete identity {key!r}")
        elif key in seen:
            problems.append(f"row {idx}: duplicate identity {key!r}")
        seen.add(key)
        source_rows_by_key[key] = row
        row_workflows.add(key[0])
        if key[3] not in {"all-events", "sampled-scope", "pull_request", "pull_request_target",
                          "merge_group", "push", "schedule"}:
            problems.append(f"row {idx}: event_scope={key[3]!r}")
        if key[4] not in {"success", "all-status"}:
            problems.append(f"row {idx}: status_filter={key[4]!r}")
        if key[5] not in {"latest", "prior"}:
            problems.append(f"row {idx}: attempt_filter={key[5]!r}")
        if key[5] == "latest":
            latest_attempt_row_count += 1
        if key[5] == "prior":
            prior_attempt_row_count += 1
        if key[5] == "latest" and key[4] != "success":
            problems.append(f"row {idx}: latest rows must use status_filter='success'")
        if key[5] == "prior" and key[4] != "all-status":
            problems.append(f"row {idx}: prior rows must use status_filter='all-status'")
        if key[6] != "all-status":
            problems.append(f"row {idx}: volume_filter={key[6]!r}")
        sample_start = str(row.get("sample_window_start") or "").strip()
        sample_end = str(row.get("sample_window_end") or "").strip()
        if not sample_start or not sample_end:
            problems.append(f"row {idx}: sample window start/end required")
        elif sample_start > sample_end:
            problems.append(f"row {idx}: sample_window_start after sample_window_end")
        workflow_n = _num(row.get("sampled_workflow_run_count"))
        occurrence_n = _num(row.get("sampled_job_occurrence_count"))
        monthly = _num(row.get("workflow_30d_volume"))
        mean_s = _num(row.get("mean_sampled_compute_seconds"))
        mean_billed = _num(row.get("mean_sampled_billable_equiv_minutes"))
        if (workflow_n is None or workflow_n <= 0 or occurrence_n is None or occurrence_n <= 0
                or monthly is None or monthly < 0 or mean_s is None or mean_s < 0
                or mean_billed is None or mean_billed < 0):
            problems.append(f"row {idx}: invalid numeric basis")
            continue
        occurrence_fraction = occurrence_n / workflow_n
        effective_monthly = monthly * occurrence_fraction
        raw_min = (mean_s / 60.0) * effective_monthly
        billed_min = mean_billed * effective_monthly
        pos_occ = _num(row.get("sampled_positive_duration_occurrence_count"))
        if pos_occ is None or pos_occ < 0 or pos_occ > occurrence_n:
            problems.append(
                f"row {idx}: sampled_positive_duration_occurrence_count "
                f"{row.get('sampled_positive_duration_occurrence_count')!r} outside "
                f"[0, {occurrence_n:g}]")
        elif (mean_s > 0) and pos_occ <= 0:
            problems.append(
                f"row {idx}: positive mean compute seconds but zero positive-duration "
                f"occurrences (billing floor is unverifiable)")
        elif round(mean_billed * occurrence_n) < pos_occ:
            problems.append(
                f"row {idx}: sampled billable minutes below the per-occurrence "
                f"1-minute floor ({round(mean_billed * occurrence_n):g} < {pos_occ:g})")
        if mean_billed + 0.011 < mean_s / 60.0:
            problems.append(
                f"row {idx}: mean_sampled_billable_equiv_minutes below duration lower bound")
        if not _close(row.get("occurrence_fraction"), round(occurrence_fraction, 3)):
            problems.append(f"row {idx}: occurrence_fraction does not rederive")
        if not _close(row.get("effective_monthly_job_volume"), round(effective_monthly, 3)):
            problems.append(f"row {idx}: effective_monthly_job_volume does not rederive")
        if not _close(row.get("raw_compute_runner_min_per_month"), round(raw_min, 3)):
            problems.append(f"row {idx}: raw_compute_runner_min_per_month does not rederive")
        if not _close(row.get("billable_equiv_min_per_month"), round(billed_min, 3)):
            problems.append(f"row {idx}: billable_equiv_min_per_month does not rederive")
        if split_basis:
            split = _spine_row_completed_split(row, occurrence_n, mean_billed, pos_occ)
            problems.extend(f"row {idx}: {p}" for p in split["problems"])
            total_completed += split["completed_month"]
            excluded_runs += split["excluded_runs"]
            excluded_sampled += split["excluded_sampled"]
            excluded_month += split["excluded_month"]
            for reason, n in split["by_reason"].items():
                excluded_reasons[reason] += n
        total_raw += round(raw_min, 3)
        total_billed += round(billed_min, 3)
    if not _close(totals.get("row_count"), float(len(rows)), 0.0):
        problems.append("totals.row_count does not match rows")
    if not _close(totals.get("raw_compute_runner_min_per_month"), round(total_raw, 3)):
        problems.append("totals.raw_compute_runner_min_per_month does not rederive")
    if not _close(totals.get("billable_equiv_min_per_month"), round(total_billed, 3)):
        problems.append("totals.billable_equiv_min_per_month does not rederive")
    if str(totals.get("percentage_denominator") or "") != "all_rows_billable_equiv_min_per_month":
        problems.append("totals.percentage_denominator is not all-row billable minutes")
    if split_basis:
        if not _close(totals.get("completed_billable_equiv_min_per_month"),
                      round(total_completed, 3)):
            problems.append("totals.completed_billable_equiv_min_per_month does not rederive")
        excluded = _as_dict(spine.get("excluded_unfinished"))
        if (excluded.get("job_run_count") != excluded_runs
                or excluded.get("sampled_billable_min") != excluded_sampled
                or excluded.get("by_reason") != excluded_reasons
                or not _close(excluded.get("billable_equiv_min_per_month"),
                              round(excluded_month, 3))):
            problems.append("excluded_unfinished does not rederive from the rows' excluded "
                            "job runs")
        if rendered and render_ready is True:
            footnote = _measured_compute_footnote(spine)
            marker = _RUNNER_MINUTE_SPINE_MARKER_RE.search(report or "")
            section = report[marker.end():] if marker else ""
            nxt = re.search(r"^##\s+", section, re.MULTILINE)
            section = section[:nxt.start()] if nxt else section
            if footnote not in section:
                problems.append(
                    "cost-spine footnote does not state the stamped measured-compute basis "
                    f"(expected: {footnote!r})")
    if spine.get("latest_attempt_row_count") != latest_attempt_row_count:
        problems.append("latest_attempt_row_count does not match rows")
    if spine.get("prior_attempt_row_count") != prior_attempt_row_count:
        problems.append("prior_attempt_row_count does not match rows")
    complete_flag = spine.get("complete_repo_coverage")
    if coverage_scope == "sampled_workflows_with_job_data":
        if complete_flag is not False:
            problems.append("complete_repo_coverage must be false for sampled-only coverage")
    elif coverage_scope == "sampled_workflows_in_play_with_job_data":
        workflow_coverage = _as_dict(spine.get("workflow_coverage"))
        omitted_raw = workflow_coverage.get("omitted_workflows")
        unknown_raw = workflow_coverage.get("unknown_volume_workflows")
        triaged_raw = workflow_coverage.get("triaged_workflows_included")
        if not isinstance(omitted_raw, list):
            problems.append("workflow_coverage.omitted_workflows must be a list")
        if not isinstance(unknown_raw, list):
            problems.append("workflow_coverage.unknown_volume_workflows must be a list")
        if not isinstance(triaged_raw, list):
            problems.append("workflow_coverage.triaged_workflows_included must be a list")
        omitted_workflows = [str(wf) for wf in _as_list(omitted_raw)]
        unknown_volume_workflows = [str(wf) for wf in _as_list(unknown_raw)]
        triaged_included = [str(wf) for wf in _as_list(triaged_raw)]
        workflow_count = _num(workflow_coverage.get("workflow_count"))
        row_workflow_count = _num(workflow_coverage.get("row_workflow_count"))
        fetch_failures = _num(workflow_coverage.get("job_fetch_failures"))
        data_sources = _as_dict(data.get("data_sources"))
        has_ds_fetch_failures = "cost_spine_job_fetch_failures" in data_sources
        ds_fetch_failures = (
            _num(data_sources.get("cost_spine_job_fetch_failures"))
            if has_ds_fetch_failures else None)
        volumes_raw = data.get("per_workflow_monthly_volume")
        volume_by_wf = volumes_raw if isinstance(volumes_raw, dict) else {}
        finding_workflows = sorted({
            str(f.get("workflow_file") or "")
            for f in _as_list(data.get("findings"))
            if isinstance(f, dict) and _is_workflow_file(str(f.get("workflow_file") or ""))
        })
        positive_volume_workflows = sorted(
            str(wf) for wf, volume in volume_by_wf.items()
            if (isinstance(volume, int) and not isinstance(volume, bool) and volume > 0))
        expected_unknown_volume = sorted(
            str(wf) for wf, volume in volume_by_wf.items()
            if (not (isinstance(volume, int) and not isinstance(volume, bool))
                or volume < 0))
        expected_omitted = sorted(set(positive_volume_workflows) - row_workflows)
        expected_row_workflow_count = len(set(positive_volume_workflows) & row_workflows)
        if str(workflow_coverage.get("scope") or "") != "positive_30d_workflows_in_play":
            problems.append("workflow_coverage.scope is not positive_30d_workflows_in_play")
        if not isinstance(volumes_raw, dict):
            problems.append("per_workflow_monthly_volume is required for workflow coverage")
        missing_finding_workflows = sorted(
            wf for wf in finding_workflows if wf not in volume_by_wf)
        if missing_finding_workflows:
            problems.append(
                "per_workflow_monthly_volume missing finding-backed workflow")
        if any(wf not in volume_by_wf for wf in row_workflows):
            problems.append("runner_minute_spine row workflow missing from per_workflow_monthly_volume")
        if (workflow_count is None or workflow_count < 0 or
                int(workflow_count) != workflow_count):
            problems.append("workflow_coverage.workflow_count must be a non-negative integer")
        elif int(workflow_count) != len(positive_volume_workflows):
            problems.append("workflow_coverage.workflow_count does not match per_workflow_monthly_volume")
        valid_row_workflow_count = True
        if (row_workflow_count is None or row_workflow_count < 0 or
                int(row_workflow_count) != row_workflow_count):
            problems.append("workflow_coverage.row_workflow_count must be a non-negative integer")
            valid_row_workflow_count = False
        elif row_workflow_count > len(row_workflows):
            problems.append("workflow_coverage.row_workflow_count exceeds row workflows")
        elif int(row_workflow_count) != expected_row_workflow_count:
            problems.append("workflow_coverage.row_workflow_count does not match row workflows")
        if (fetch_failures is None or fetch_failures < 0 or
                int(fetch_failures) != fetch_failures):
            problems.append("workflow_coverage.job_fetch_failures must be a non-negative integer")
        if not has_ds_fetch_failures:
            problems.append("data_sources.cost_spine_job_fetch_failures is required")
        elif fetch_failures is not None:
            if (ds_fetch_failures is None or ds_fetch_failures < 0 or
                    int(ds_fetch_failures) != ds_fetch_failures):
                problems.append("data_sources.cost_spine_job_fetch_failures must be a non-negative integer")
            elif int(ds_fetch_failures) != int(fetch_failures):
                problems.append(
                    "workflow_coverage.job_fetch_failures does not match data_sources")
        if sorted(omitted_workflows) != expected_omitted:
            problems.append("workflow_coverage.omitted_workflows does not match rows and volume")
        if sorted(unknown_volume_workflows) != expected_unknown_volume:
            problems.append("workflow_coverage.unknown_volume_workflows does not match volume gaps")
        if any(wf in row_workflows for wf in omitted_workflows):
            problems.append("workflow_coverage.omitted_workflows contains workflow with rows")
        if (workflow_count is not None and row_workflow_count is not None and
                valid_row_workflow_count and int(workflow_count) <
                int(row_workflow_count)):
            problems.append("workflow_coverage.workflow_count is less than row_workflow_count")
        if (workflow_count is not None and row_workflow_count is not None and
                valid_row_workflow_count and int(workflow_count) !=
                int(row_workflow_count) + len(omitted_workflows)):
            problems.append("workflow_coverage counts do not reconcile with omitted_workflows")
        expected_complete = (
            workflow_count is not None and row_workflow_count is not None and
            fetch_failures is not None and not omitted_workflows and
            not unknown_volume_workflows and int(fetch_failures) == 0 and
            int(row_workflow_count) == int(workflow_count) and
            int(workflow_count) == len(positive_volume_workflows) and
            int(row_workflow_count) == expected_row_workflow_count)
        if not isinstance(complete_flag, bool):
            problems.append("complete_repo_coverage must be boolean")
        elif complete_flag != expected_complete:
            problems.append("complete_repo_coverage does not match workflow_coverage")
        if any(wf not in row_workflows for wf in triaged_included):
            problems.append("triaged_workflows_included contains workflow without rows")
    if complete_flag is True and render_ready is not True:
        problems.append("complete_repo_coverage requires render_ready true")
    if render_ready is True and complete_flag is not True:
        problems.append("render_ready true requires complete_repo_coverage")
    share_denominator = _num(totals.get("billable_equiv_min_per_month")) or 0.0
    for idx, row in enumerate(rows, 1):
        billed = _num(_as_dict(row).get("billable_equiv_min_per_month"))
        expected_share = (
            billed / share_denominator
            if share_denominator > 0 and billed is not None else 0.0)
        if not _close(_as_dict(row).get("share_of_all_row_total"),
                      round(expected_share, 3), tol=0.0005):
            problems.append(f"row {idx}: share_of_all_row_total does not rederive")
    if rendered and render_ready is True:
        if render_parse_error:
            problems.append(render_parse_error)
        else:
            rendered_seen: set[tuple[str, str, str, str, str, str, str]] = set()
            rendered_keys: list[tuple[str, str, str, str, str, str, str]] = []
            for idx, rendered_row in enumerate(rendered_rows, 1):
                key = _runner_spine_key_from_row(rendered_row)
                if key in rendered_seen:
                    problems.append(f"rendered row {idx}: duplicate identity {key!r}")
                    continue
                rendered_seen.add(key)
                rendered_keys.append(key)
                source_row = source_rows_by_key.get(key)
                if source_row is None:
                    problems.append(f"rendered row {idx}: no matching source row {key!r}")
                    continue
                comparisons = [
                    ("raw min/mo", rendered_row.get("raw_compute_runner_min_per_month"),
                     source_row.get("raw_compute_runner_min_per_month"), 0.011),
                    ("billable min/mo", rendered_row.get("billable_equiv_min_per_month"),
                     source_row.get("billable_equiv_min_per_month"), 0.011),
                    ("share", rendered_row.get("share_of_all_row_total"),
                     source_row.get("share_of_all_row_total"), 0.0005),
                ]
                for label, got, want, tol in comparisons:
                    problem = _rendered_number_problem(f"rendered row {idx}: {label}", got, want,
                                                       tol=tol,
                                                       percent_allowed=(label == "share"))
                    if problem:
                        problems.append(problem)
            expected_visible_keys = [
                _runner_spine_key_from_row(_as_dict(row))
                for row in sorted(rows, key=_runner_spine_visible_sort_key)[
                    :min(len(rows), _VR_RUNNER_MINUTE_SPINE_CAP)]
            ]
            if rendered_keys != expected_visible_keys:
                problems.append("rendered cost-spine rows do not match the sorted visible source rows")
            hidden = len(rows) - len(rendered_seen)
            if hidden < 0:
                problems.append("rendered cost-spine table has more rows than the source block")
            elif hidden > 0:
                if rendered_hidden_count != hidden:
                    problems.append(
                        f"rendered cost-spine table hides {hidden} row(s) without disclosure")
            elif rendered_hidden_count is not None:
                problems.append("rendered cost-spine table discloses hidden rows but none are hidden")
            if rendered_total is None:
                problems.append("rendered cost-spine table missing Total row")
            else:
                total_comparisons = [
                    ("total raw min/mo", rendered_total.get("raw_compute_runner_min_per_month"),
                     totals.get("raw_compute_runner_min_per_month"), 0.011),
                    ("total billable min/mo", rendered_total.get("billable_equiv_min_per_month"),
                     totals.get("billable_equiv_min_per_month"), 0.011),
                    ("total share", rendered_total.get("share_of_all_row_total"), 1.0, 0.0005),
                ]
                for label, got, want, tol in total_comparisons:
                    problem = _rendered_number_problem(label, got, want, tol=tol,
                                                       percent_allowed=(label == "total share"))
                    if problem:
                        problems.append(problem)
    if problems:
        return Check(name, False, "; ".join(problems[:12]))
    return Check(name, True, f"runner_minute_spine rows re-derived ({len(rows)} row(s))")


_SPINE_CONTENTS_COUNT_RE = re.compile(
    r"(?:backed by a (\d+)-row cost spine|"
    r"\*\*Runner-minute cost spine\*\* [-—] (\d+) workflow/job rows?)"
    r"(?: \(\+(\d+) more runner-minute rows? hidden\))?")
_SPINE_GLUED_HIDDEN_RE = re.compile(
    r"^\|[^\n]*\n\+\d+\s+more\s+runner-minute\s+rows?\s+hidden", re.MULTILINE)


def check_cost_spine_contents_count_matches_table(report: str,
                                                  findings_path: Path | None) -> Check:
    name = "cost-spine Contents count matches the rows the table shows"
    if not _RUNNER_MINUTE_SPINE_MARKER_RE.search(report or ""):
        return Check(name, True, "no rendered cost spine", skipped=True)
    rows, _total, hidden, err = _parse_runner_minute_spine_table(report)
    if err:
        return Check(name, True, f"cost-spine table unparsed ({err}); the spine "
                     "contract check reports it", skipped=True)
    hidden = hidden or 0
    problems: list[str] = []
    for m in _SPINE_CONTENTS_COUNT_RE.finditer(report or ""):
        stated = int(m.group(1) or m.group(2))
        stated_hidden = int(m.group(3) or 0)
        if stated != len(rows) or stated_hidden != hidden:
            problems.append(
                f"Contents says {m.group(0)!r} but the table shows {len(rows)} row(s) "
                f"with {hidden} hidden")
    marker = _RUNNER_MINUTE_SPINE_MARKER_RE.search(report)
    if marker and _SPINE_GLUED_HIDDEN_RE.search(report[marker.end():]):
        problems.append("the hidden-row line directly follows the table, so GitHub renders "
                        "it as a table row; separate it with a blank line")
    if problems:
        return Check(name, False, "; ".join(problems))
    return Check(name, True, f"Contents and table agree: {len(rows)} shown, {hidden} hidden")


_DRILL_LOG_FETCHED_RE = re.compile(
    r"pole jobs' raw logs, fetched \*\*([^*]+)\*\*"
    r"(?: \((the same capture as|the same day as|newer than|older than) "
    r"the critical-path audit above\))?")


def _vr_capture_time(value: str):
    import datetime as _vdt
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = _vdt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_vdt.timezone.utc)
    return parsed, bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", text))


def check_drill_log_capture_relation(report: str, findings_path: Path | None) -> Check:
    name = "drill-log fetch time is compared truthfully with the audit's scan time"
    m = _DRILL_LOG_FETCHED_RE.search(report or "")
    if not m:
        return Check(name, True, "no drill-log provenance line rendered", skipped=True)
    data, err = _load_findings_doc(findings_path)
    if err:
        return Check(name, True, err, skipped=True)
    import datetime as _vdt
    cap, scan = _vr_capture_time(m.group(1)), _vr_capture_time(str(data.get("scanned_at") or ""))
    if cap is None or scan is None:
        expected = None
    elif cap[1] or scan[1]:
        cd = cap[0].astimezone(_vdt.timezone.utc).date()
        sd = scan[0].astimezone(_vdt.timezone.utc).date()
        expected = ("the same day as" if cd == sd else
                    "newer than" if cd > sd else "older than")
    else:
        expected = ("the same capture as" if cap[0] == scan[0] else
                    "newer than" if cap[0] > scan[0] else "older than")
    if m.group(2) != expected:
        return Check(name, False,
                     f"logs fetched {m.group(1)!r}, audit scanned "
                     f"{data.get('scanned_at')!r}: the line says {m.group(2)!r}, "
                     f"expected {expected!r}")
    return Check(name, True, f"relation {expected!r} matches the timestamps")


_VR_GITHUB_HOSTED_LABEL_RE = re.compile(
    r"^(?:ubuntu-(?:latest|slim|(?:18|20|22|24|26)\.04)(?:-arm)?|"
    r"windows-(?:latest|2019|2022|2025)(?:-vs2026)?|windows-11(?:-vs2026)?-arm|"
    r"macos-(?:latest|11|12|13|14|15|26)(?:-(?:intel|large|xlarge))?|xcode-27)$",
    re.IGNORECASE)


def _vr_is_github_hosted_label(label: object) -> bool:
    toks = str(label or "").split()
    if not toks or any(t.lower() == "self-hosted" for t in toks):
        return False
    return all(_VR_GITHUB_HOSTED_LABEL_RE.match(t) for t in toks)


def _vr_spine_host_note(spine: dict) -> str:
    rows = [_as_dict(r) for r in _as_list(spine.get("rows"))]
    hosted = sum(_num(r.get("billable_equiv_min_per_month")) or 0.0
                 for r in rows if _vr_is_github_hosted_label(r.get("runner_label")))
    other_rows = [r for r in rows if not _vr_is_github_hosted_label(r.get("runner_label"))]
    other = sum(_num(r.get("billable_equiv_min_per_month")) or 0.0 for r in other_rows)
    labels = sorted({str(r.get("runner_label") or "").strip() or "unknown runner"
                     for r in other_rows})
    total = _num(_as_dict(spine.get("totals")).get("billable_equiv_min_per_month"))
    total = hosted + other if total is None else total
    shown = ", ".join(
        "`" + lb.replace("\r", " ").replace("\n", " ").replace("|", "\\|").strip() + "`"
        for lb in labels[:4])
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
    if len(other_rows) == len(rows):
        return lead + (f"None of the {total:.3f} min/mo ran on GitHub-hosted runner labels "
                       f"({shown}).") + custom + not_billed
    return lead + (f"{hosted:.3f} of the {total:.3f} min/mo ran on GitHub-hosted runner labels "
                   f"and {other:.3f} on labels not recognised as GitHub-hosted ({shown}).") + custom + not_billed


def check_cost_spine_runner_host_split(report: str, findings_path: Path | None) -> Check:
    name = "cost spine names the minutes on runners GitHub does not host"
    marker = _RUNNER_MINUTE_SPINE_MARKER_RE.search(report or "")
    if not marker:
        return Check(name, True, "no rendered cost spine", skipped=True)
    data, err = _load_findings_doc(findings_path)
    if err:
        return Check(name, False, f"rendered cost spine without readable findings JSON: {err}")
    spine = data.get("runner_minute_spine")
    if not isinstance(spine, dict):
        return Check(name, False, "rendered cost spine without a runner_minute_spine block")
    section = report[marker.end():]
    nxt = re.search(r"^##\s+", section, re.MULTILINE)
    section = section[:nxt.start()] if nxt else section
    problems: list[str] = []
    if re.search(r"\|\s*billable min/mo\s*\|", section, re.IGNORECASE):
        problems.append("the minutes column is headed Billable, but it counts every runner")
    expected = _vr_spine_host_note(spine)
    if expected not in section:
        problems.append(f"runner-host sentence missing or not re-derivable (expected: "
                        f"{expected!r})")
    if problems:
        return Check(name, False, "; ".join(problems))
    return Check(name, True, "runner-host split re-derived from the spine rows")


def _text_from_json(v: object) -> str:
    if isinstance(v, dict):
        return " ".join(_text_from_json(x) for x in v.values())
    if isinstance(v, list):
        return " ".join(_text_from_json(x) for x in v)
    return str(v or "")


def _post_completion_waste_corroborated(f: dict) -> bool:
    cert = _as_dict(f.get("tier2_neutrality"))
    me = _as_dict(f.get("measured_evidence"))
    table = _as_dict(me.get("table"))
    signal = str(f.get("measured_signal") or "").lower()
    ref = str(cert.get("ref") or "").lower()
    evidence_text = _text_from_json(me).lower()
    headers = [str(h).lower() for h in _as_list(table.get("headers"))]
    rows = _as_list(table.get("rows"))
    pat = str(f.get("pattern") or "")
    if pat == "OPT46":
        return (
            "superseded" in signal
            and "remainder" in signal
            and "same head_branch" in ref
            and "newer run started before" in ref
            and "timestamp overlap" in ref
            and any("overlapping" in h and "run" in h for h in headers)
            and bool(rows)
            and "remainder" in evidence_text
            and "cancellation cause" in evidence_text
            and "inference" in evidence_text)
    if pat == "OPT35":
        return (
            "fail-fast:false" in signal
            and "post-failure" in signal
            and "first failed shard" in ref
            and "sibling shard" in ref
            and any("post-failure" in h and "min" in h for h in headers)
            and bool(rows)
            and "diagnostic matrices" in evidence_text
            and "first failed" in evidence_text)
    if pat == "OPT64":
        return (
            "run_attempt>1" in signal
            and "filter=all" in signal
            and "filter=latest" in signal
            and "dominant failing job" in signal
            and "run_attempt>1" in ref
            and "filter=all" in ref
            and "filter=latest" in ref
            and "dominant failing job" in ref
            and any("prior attempt" in h and "min" in h for h in headers)
            and bool(rows)
            and "prior attempt" in evidence_text
            and "latest attempt" in evidence_text
            and "ambiguous ties" in evidence_text)
    if pat == "OPT57":
        return (
            "near-default timeout burn" in signal
            and "successful p99" in signal
            and "failed/timed-out" in ref
            and "successful p99" in ref
            and any("default-timeout" in h and "burn" in h for h in headers)
            and bool(rows)
            and "360 minute default" in evidence_text
            and "timeout-minutes" in evidence_text
            and "p99" in evidence_text)
    return False


def _vr_opt36_glob_matches(path: str, pattern: str) -> bool:
    path, pattern = path.lstrip("/"), pattern.strip().lstrip("/")
    if not path or not pattern or any(char in pattern for char in "{}["):
        return False
    out: list[str] = []
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "*":
            if index + 1 < len(pattern) and pattern[index + 1] == "*":
                index += 2
                if index < len(pattern) and pattern[index] == "/":
                    out.append("(?:.*/)?")
                    index += 1
                else:
                    out.append(".*")
                continue
            out.append("[^/]*")
        elif char == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(char))
        index += 1
    return re.fullmatch("".join(out), path) is not None


def _vr_opt36_ignored(path: str, patterns: list[str]) -> bool:
    ignored = False
    for raw in patterns:
        pattern = raw.strip()
        negated = pattern.startswith("!")
        if negated:
            pattern = pattern[1:]
        if _vr_opt36_glob_matches(path, pattern):
            ignored = not negated
    return ignored


def _vr_opt36_unchanged_inputs_valid(f: dict) -> bool:
    stamp = _as_dict(f.get("opt36_unchanged_inputs"))
    pairs = [row for row in _as_list(stamp.get("pairs")) if isinstance(row, dict)]
    patterns = [str(value) for value in _as_list(stamp.get("paths_ignore"))
                if isinstance(value, str) and value]
    if not pairs:
        return False
    same_head = excluded_only = 0
    for row in pairs:
        base, head = str(row.get("base") or ""), str(row.get("head") or "")
        paths = row.get("changed_paths")
        if not base or not head or not isinstance(paths, list):
            return False
        if row.get("kind") == "same_head":
            same_head += 1
            if base != head or paths:
                return False
        elif row.get("kind") == "excluded_only":
            excluded_only += 1
            if base == head or not patterns or not all(
                    isinstance(path, str) and _vr_opt36_ignored(path, patterns)
                    for path in paths):
                return False
        else:
            return False
    effect = _as_dict(f.get("runner_minute_effect"))
    return (stamp.get("same_head_pairs") == same_head
            and stamp.get("excluded_only_pairs") == excluded_only
            and effect.get("direction") == "saving"
            and abs((_num(effect.get("runner_min_per_month")) or -1.0)
                    - (_num(f.get("runner_min_saving")) or -2.0)) < 0.001)


def _non_pr_event_corroborated(f: dict, data: dict) -> bool:
    cert = _as_dict(f.get("tier2_neutrality"))
    subset = {str(e) for e in _as_list(f.get("tier2_run_subset_events")) if str(e)}
    if not subset or subset & _VR_DEVELOPER_EVENTS:
        return False
    wf = str(f.get("workflow_file") or "")
    wf_events = set(str(e) for e in _as_list(_as_dict(data.get("events_by_wf")).get(wf)) if str(e))
    if not wf_events:
        wf_events = set(str(e) for e in _as_list(
            _as_dict(_as_dict(data.get("per_workflow_timing")).get(wf)).get("events")) if str(e))
    if not wf_events or not subset.issubset(wf_events):
        return False
    signal = str(f.get("measured_signal") or "").lower()
    ref = str(cert.get("ref") or "").lower()
    me = _as_dict(f.get("measured_evidence"))
    evidence_text = _text_from_json(me).lower()
    table = _as_dict(me.get("table"))
    rows = _as_list(table.get("rows"))
    has_unchanged_stamp = isinstance(f.get("opt36_unchanged_inputs"), dict)
    legacy_same_head = (not has_unchanged_stamp and "same-head_sha" in signal
                        and "same-head_sha" in evidence_text)
    unchanged_inputs = has_unchanged_stamp and _vr_opt36_unchanged_inputs_valid(f)
    return (
        str(f.get("pattern")) == "OPT36"
        and subset == {"schedule"}
        and "event=schedule" in signal
        and "event=schedule" in ref
        and "schedule" in ref
        and (legacy_same_head or unchanged_inputs)
        and bool(rows))


def _tier2_id(f: dict, fallback: int) -> str:
    raw = str(f.get("id") or f"{f.get('pattern', 'tier2')}-{fallback}")
    return re.sub(r"[^A-Za-z0-9_.:-]+", "_", raw)


def _tier2_markers(report: str) -> list[tuple[str, str]]:
    return [(m.group(1), m.group(2)) for m in _TIER2_MARKER_RE.finditer(report)]


def _tier2_duplicate_marker_ids(markers: list[tuple[str, str]]) -> list[str]:
    counts: dict[str, int] = {}
    for fid, _pat in markers:
        counts[fid] = counts.get(fid, 0) + 1
    return sorted(fid for fid, count in counts.items() if count > 1)


def _tier2_marker_sections(report: str) -> list[tuple[str, str, str]]:
    matches = list(_TIER2_MARKER_RE.finditer(report))
    out: list[tuple[str, str, str]] = []
    for idx, match in enumerate(matches):
        if idx + 1 < len(matches):
            end = matches[idx + 1].start()
        else:
            tail = re.search(r"\n## (?!🟢 Runner saving \d)", report[match.end():])
            end = match.end() + tail.start() if tail else len(report)
        out.append((match.group(1), match.group(2), report[match.start():end]))
    return out


def _tier2_body_for_marker(report: str, fid: str) -> str:
    bodies = [body for marker_id, _pat, body in _tier2_marker_sections(report)
              if marker_id == fid]
    return bodies[0] if len(bodies) == 1 else ""


def _fmt_runner_min(value: float | None) -> str:
    if value is None or value == 0:
        return "-"
    return _fmt_tier2_saved_min(value)


def _fmt_tier2_saved_min(value: float | None) -> str:
    if value is None or value == 0:
        return "-"
    v = abs(value)
    if v < 0.95:
        return f"{v:.1f} min/mo"
    return f"{v:,.0f} min/mo"


def _flatten_cell(text: str) -> str:
    return _redact_secrets(_defuse_backtick_runs(
        re.sub(r"\s+", " ", str(text)).replace("|", "\\|").strip()))


def _strict_job_p50(job: str, job_p50: dict) -> float | None:
    if job in job_p50:
        return _num(job_p50.get(job))
    prefix = job + " ("
    legs = [str(k) for k in job_p50 if str(k).startswith(prefix)]
    if not legs:
        return None
    best = min(legs, key=lambda n: (-(_num(job_p50.get(n)) or 0.0), n))
    return _num(job_p50.get(best))


def _below_floor_margin(f: dict, data: dict) -> float | None:
    wf = str(f.get("workflow_file") or "")
    crit = _as_dict(_as_dict(data.get("per_workflow_timing")).get(wf))
    floor = _num(crit.get("floor_p50"))
    job_p50 = _as_dict(crit.get("job_p50"))
    jobs = [str(j) for j in _as_list(f.get("affected_jobs")) if str(j)]
    if floor is None or floor <= 0 or not jobs:
        return None
    vals = [_strict_job_p50(j, job_p50) for j in jobs]
    vals = [v for v in vals if v is not None and v > 0]
    if not vals:
        return None
    own = max(vals)
    if own >= floor:
        return None
    return round(floor - own, 1)


def _below_long_pole_margin(f: dict, data: dict) -> tuple[float | None, list[str]]:
    wf = str(f.get("workflow_file") or "")
    crit = _as_dict(_as_dict(data.get("per_workflow_timing")).get(wf))
    lp_job = str(crit.get("long_pole_job") or "")
    lp = _num(crit.get("long_pole_p50"))
    job_p50 = _as_dict(crit.get("job_p50"))
    jobs = [str(j) for j in _as_list(f.get("affected_jobs")) if str(j)]
    if not lp_job or lp is None or lp <= 0 or not jobs:
        return None, [f"per_workflow_timing records no long pole for {wf!r}, so "
                      "the below-the-long-pole margin cannot be re-derived"]
    if lp_job in jobs:
        return None, [f"`{lp_job}` IS the workflow's long pole: a below-the-long-pole "
                      "proof cannot be claimed for the job that sets the merge gate"]
    vals = [_strict_job_p50(j, job_p50) for j in jobs]
    vals = [v for v in vals if v is not None and v > 0]
    if not vals:
        return None, ["per_workflow_timing records no p50 for the credited job"]
    floor = _num(crit.get("floor_p50"))
    if (floor is not None and floor > 0
            and round(round(floor, 1) - round(max(vals), 1), 1) > 0):
        return None, [f"the credited job ({max(vals)}s) is below the workflow cluster "
                      f"floor ({floor}s): its proof is below_cluster_floor, and the "
                      "below_long_pole certificate would be false: the check keeps "
                      "the two certificates apart"]
    margin = round(round(lp, 1) - round(max(vals), 1), 1)
    if margin < _VR_OPT79_POLE_MIN_HEADROOM_S:
        return None, [f"the credited job ({max(vals)}s) is not at least "
                      f"{_VR_OPT79_POLE_MIN_HEADROOM_S}s shorter than the long pole "
                      f"`{lp_job}` ({lp}s): a job within the tie cutoff of the slowest "
                      "job is a co-pole and carries no below-the-long-pole proof"]
    return margin, []


def _tier2_below_long_pole_problems(f: dict, data: dict) -> list[str]:
    pat = str(f.get("pattern") or "")
    if pat != "OPT79":
        return [f"{_VR_OPT79_PROOF_BELOW_LONG_POLE} is OPT79's certificate, claimed "
                f"by {pat!r}"]
    want, problems = _opt79_net_negative_cache_rederived(f, data)
    got = _num(_as_dict(f.get("tier2_neutrality")).get("margin_s"))
    if got is None or want is None or abs(got - want) > 0.11:
        problems = problems + [f"below-long-pole margin {got!r} != re-derived {want!r}"]
    wf = str(f.get("workflow_file") or "")
    crit = _as_dict(_as_dict(data.get("per_workflow_timing")).get(wf))
    lp_job = str(crit.get("long_pole_job") or "")
    stamped = _as_dict(f.get("cache_net_negative")).get("workflow_gates_pull_requests")
    if isinstance(stamped, bool):
        ev = _opt79_sampled_events_problem(data, wf, stamped)
        if ev:
            problems = problems + [ev]
    gates_pr = stamped is not False
    graph_recorded = bool(_as_dict(_as_dict(data.get("workflow_job_graph")).get(wf)))
    for job in (str(j) for j in _as_list(f.get("affected_jobs")) if str(j)):
        if not gates_pr:
            break
        chained = _vr_opt79_needs_chain(data, wf, job, lp_job)
        if chained is None and graph_recorded:
            problems = problems + [
                f"the recorded job graph for {wf!r} cannot resolve `{job}` or the "
                f"long pole `{lp_job}`, so no `needs:` chain is unproved and "
                f"{_VR_OPT79_PROOF_BELOW_LONG_POLE} cannot be credited"]
        if chained:
            problems = problems + [
                f"`{job}` is in a `needs:` chain with the long pole `{lp_job}`: "
                "shrinking it may shorten the merge wait, so it is not "
                f"{_VR_OPT79_PROOF_BELOW_LONG_POLE}"]
    return problems


def _vr_opt79_below_long_pole_off_merge_gate(f: dict, data: dict) -> bool:
    if _as_dict(f.get("cache_net_negative")).get("workflow_gates_pull_requests") is False:
        return True
    wf = str(f.get("workflow_file") or "")
    lp_job = str(_as_dict(_as_dict(data.get("per_workflow_timing")).get(wf))
                 .get("long_pole_job") or "")
    jobs = [str(j) for j in _as_list(f.get("affected_jobs")) if str(j)]
    return bool(jobs) and all(
        _vr_opt79_needs_chain(data, wf, j, lp_job) is False for j in jobs)


def _rounding_waste_min(durations: list[float]) -> int:
    vals = [float(d) for d in durations if isinstance(d, (int, float)) and d > 0]
    if len(vals) < 2:
        return 0
    return max(0, int(sum(math.ceil(d / 60.0) for d in vals)
                      - math.ceil(sum(vals) / 60.0)))


_VR_OPT57_DEFAULT_TIMEOUT_MIN = 360.0
_VR_OPT57_NEAR_DEFAULT_TIMEOUT_S = 0.95 * _VR_OPT57_DEFAULT_TIMEOUT_MIN * 60.0
_VR_OPT57_DEFAULT_KILL_CEILING_S = (_VR_OPT57_DEFAULT_TIMEOUT_MIN + 15.0) * 60.0
_VR_OPT57_MIN_TIMEOUT_S = 15.0 * 60.0
_VR_OPT57_TIMEOUT_BUFFER_S = 10.0 * 60.0
_VR_OPT57_TIMEOUT_MULTIPLIER = 1.5
_VR_OPT57_MIN_SUCCESS_SAMPLES = 3


def _opt57_recommended_timeout_s(p99_s: float) -> float:
    target = max(
        _VR_OPT57_MIN_TIMEOUT_S,
        p99_s + _VR_OPT57_TIMEOUT_BUFFER_S,
        p99_s * _VR_OPT57_TIMEOUT_MULTIPLIER,
    )
    return float(math.ceil(target / 60.0) * 60)


def _opt57_timeout_rederived(f: dict) -> list[str]:
    burn = _as_dict(f.get("timeout_default_burn"))
    problems: list[str] = []
    if burn.get("kind") != "opt57_timeout_default_burn":
        return ["missing opt57_timeout_default_burn evidence"]
    samples = [_as_dict(s) for s in _as_list(burn.get("samples"))]
    job_key = str(burn.get("job_key") or "").strip()
    affected = [str(j).strip() for j in _as_list(f.get("affected_jobs")) if str(j).strip()]
    monthly = _num(burn.get("monthly_volume"))
    denom = _num(burn.get("sample_denominator"))
    p99_s = _num(burn.get("successful_duration_p99_s"))
    success_n = _num(burn.get("successful_duration_samples"))
    rec_min = _num(burn.get("recommended_timeout_minutes"))
    default_min = _num(burn.get("default_timeout_minutes"))
    if not samples:
        problems.append("no timeout samples")
    if not job_key:
        problems.append("timeout_default_burn.job_key is missing")
    elif affected != [job_key]:
        problems.append(f"affected_jobs {affected!r} != timeout_default_burn.job_key {job_key!r}")
    if monthly is None or monthly <= 0:
        problems.append(f"monthly_volume={burn.get('monthly_volume')!r}")
    if denom is None or denom <= 0:
        problems.append(f"sample_denominator={burn.get('sample_denominator')!r}")
    if default_min != _VR_OPT57_DEFAULT_TIMEOUT_MIN:
        problems.append(f"default_timeout_minutes {default_min!r} != 360")
    if success_n is None or success_n < _VR_OPT57_MIN_SUCCESS_SAMPLES:
        problems.append(f"successful_duration_samples={burn.get('successful_duration_samples')!r}")
    if p99_s is None or p99_s <= 0:
        problems.append(f"successful_duration_p99_s={burn.get('successful_duration_p99_s')!r}")
    if rec_min is None or rec_min <= 0:
        problems.append(f"recommended_timeout_minutes={burn.get('recommended_timeout_minutes')!r}")
    rec_s = (rec_min or 0.0) * 60.0
    if p99_s is not None and rec_min is not None and rec_min > 0:
        expected_rec_s = _opt57_recommended_timeout_s(p99_s)
        if abs(rec_s - expected_rec_s) > 0.01:
            problems.append(
                f"recommended_timeout_minutes {rec_min!r} != p99-backed "
                f"{expected_rec_s / 60.0:.0f}")
        if rec_s <= p99_s:
            problems.append("recommended timeout is not above successful p99")
        if rec_s >= _VR_OPT57_NEAR_DEFAULT_TIMEOUT_S:
            problems.append("recommended timeout approaches the default timeout")

    recomputed_waste_s = 0.0
    sample_run_ids: list[str] = []
    for i, sample in enumerate(samples, 1):
        conclusion = str(sample.get("conclusion") or "").lower()
        if conclusion not in {"failure", "timed_out"}:
            problems.append(f"sample {i}: conclusion {conclusion!r} is not failed/timed_out")
        dur = _num(sample.get("duration_s"))
        if dur is None or dur < _VR_OPT57_NEAR_DEFAULT_TIMEOUT_S:
            problems.append(f"sample {i}: duration {dur!r} below near-default threshold")
            continue
        if dur > _VR_OPT57_DEFAULT_KILL_CEILING_S:
            problems.append(
                f"sample {i}: duration {dur!r} is beyond the default-timeout kill "
                f"ceiling {_VR_OPT57_DEFAULT_KILL_CEILING_S:g}s — not runner time an "
                "explicit timeout could cut")
            continue
        waste = max(0.0, dur - rec_s)
        got_waste = _num(sample.get("waste_s"))
        if got_waste is None or abs(got_waste - waste) > 0.11:
            problems.append(f"sample {i}: waste_s {got_waste!r} != {round(waste, 3)}")
        recomputed_waste_s += waste
        rid = str(sample.get("run_id") or "").strip()
        if rid:
            sample_run_ids.append(rid)

    occurrence_n = _num(burn.get("sampled_timeout_occurrences"))
    if occurrence_n is None or int(occurrence_n) != len(samples):
        problems.append(f"sampled_timeout_occurrences {occurrence_n!r} != {len(samples)}")
    sampled_burn_min = round(recomputed_waste_s / 60.0, 1)
    claimed_burn_min = _num(burn.get("sampled_timeout_burn_min"))
    if claimed_burn_min is None or abs(claimed_burn_min - sampled_burn_min) > 0.11:
        problems.append(f"sampled_timeout_burn_min {claimed_burn_min!r} != {sampled_burn_min}")
    claimed_run_ids = sorted(str(r) for r in _as_list(burn.get("run_ids")) if str(r))
    if claimed_run_ids != sorted(set(sample_run_ids)):
        problems.append("timeout_default_burn.run_ids do not match sample run IDs")
    if monthly is not None and denom is not None and denom > 0:
        expected_scale = monthly / denom
        scale = _num(burn.get("scale"))
        if scale is None or abs(scale - expected_scale) > 0.00001:
            problems.append(f"scale {scale!r} != {expected_scale:.6f}")
        expected_rm = round(sampled_burn_min * expected_scale, 1)
        raw_top = (_num(f.get("runner_min_saving")) or 0.0) + (
            _num(f.get("runner_min_overlap_s")) or 0.0)
        burn_rm = _num(burn.get("runner_min_saving"))
        if abs(raw_top - expected_rm) > 0.11:
            problems.append(
                f"runner_min_saving+overlap {round(raw_top, 3)!r} != re-derived {expected_rm}")
        if burn_rm is None or abs(burn_rm - expected_rm) > 0.11:
            problems.append(
                f"timeout_default_burn.runner_min_saving {burn_rm!r} != re-derived {expected_rm}")
    return problems


def _opt65_rounding_rederived(f: dict, data: dict) -> tuple[float | None, list[str]]:
    rw = _as_dict(f.get("rounding_waste"))
    problems: list[str] = []
    if rw.get("kind") != "opt65_billing_rounding":
        return None, ["missing opt65_billing_rounding evidence"]
    samples = _as_list(rw.get("samples"))
    monthly = _num(rw.get("monthly_volume"))
    denom = _num(rw.get("sampled_successful_run_count"))
    sampled_waste_claim = _num(rw.get("sampled_waste_min"))
    if not samples:
        problems.append("no rounding samples")
    if monthly is None or monthly <= 0:
        problems.append(f"monthly_volume={rw.get('monthly_volume')!r}")
    if denom is None or denom <= 0:
        problems.append(f"sampled_successful_run_count={rw.get('sampled_successful_run_count')!r}")
    recomputed_waste = 0
    credited_jobs: set[str] = set()
    sample_jobs: list[list[str]] = []
    for i, sample in enumerate(samples, 1):
        s = _as_dict(sample)
        durations = [_num(d) for d in _as_list(s.get("durations_s"))]
        if any(d is None or d <= 0 for d in durations):
            problems.append(f"sample {i}: invalid durations")
            continue
        dur_vals = [float(d) for d in durations if d is not None]
        jobs = [str(j) for j in _as_list(s.get("jobs")) if str(j)]
        if len(jobs) != len(dur_vals) or len(jobs) < 3:
            problems.append(f"sample {i}: jobs/durations shape mismatch")
            continue
        waste = _rounding_waste_min(dur_vals)
        got_waste = _num(s.get("waste_min"))
        if got_waste is None or abs(got_waste - waste) > 0.01:
            problems.append(f"sample {i}: waste {got_waste!r} != {waste}")
        recomputed_waste += waste
        credited_jobs.update(jobs)
        sample_jobs.append(jobs)
    if sampled_waste_claim is None or abs(sampled_waste_claim - recomputed_waste) > 0.01:
        problems.append(f"sampled_waste_min {sampled_waste_claim!r} != {recomputed_waste}")
    if monthly is not None and denom is not None and denom > 0:
        expected_rm = round(recomputed_waste * monthly / denom, 1)
        rm = _num(f.get("runner_min_saving"))
        rw_rm = _num(rw.get("runner_min_saving"))
        if rm is None or abs(rm - expected_rm) > 0.11:
            problems.append(f"runner_min_saving {rm!r} != re-derived {expected_rm}")
        if rw_rm is None or abs(rw_rm - expected_rm) > 0.11:
            problems.append(f"rounding_waste.runner_min_saving {rw_rm!r} != re-derived {expected_rm}")
    if sorted(credited_jobs) != sorted(str(j) for j in _as_list(f.get("affected_jobs")) if str(j)):
        problems.append("affected_jobs do not match credited rounding jobs")
    if sorted(credited_jobs) != sorted(str(j) for j in _as_list(rw.get("credited_jobs")) if str(j)):
        problems.append("rounding_waste.credited_jobs do not match credited sample jobs")

    wf = str(f.get("workflow_file") or "")
    crit = _as_dict(_as_dict(data.get("per_workflow_timing")).get(wf))
    floor = _num(crit.get("floor_p50"))
    job_p50 = _as_dict(crit.get("job_p50"))
    if floor is None or floor <= 0:
        problems.append("missing floor_p50")
        return None, problems
    max_combined = 0.0
    for jobs in sample_jobs:
        vals = [_strict_job_p50(j, job_p50) for j in jobs]
        if any(v is None or v <= 0 for v in vals):
            problems.append("credited sample job lacks strict p50")
            continue
        max_combined = max(max_combined, sum(float(v) for v in vals if v is not None))
    if max_combined <= 0 or max_combined >= floor:
        problems.append(f"combined credited leg p50 {round(max_combined, 1)!r} is not below floor {floor!r}")
        return None, problems
    claimed_combined = _num(rw.get("max_combined_leg_p50_s"))
    if claimed_combined is None or abs(claimed_combined - round(max_combined, 1)) > 0.11:
        problems.append(f"max_combined_leg_p50_s {claimed_combined!r} != {round(max_combined, 1)}")
    return round(floor - max_combined, 1), problems


def _opt77_consolidation_rederived(f: dict, data: dict) -> tuple[float | None, list[str]]:
    sc = _as_dict(f.get("setup_consolidation"))
    problems: list[str] = []
    if sc.get("kind") != "opt77_repeated_setup":
        return None, ["missing opt77_repeated_setup evidence"]
    per_job = _as_dict(sc.get("per_job"))
    jobs = [str(j) for j in _as_list(sc.get("credited_jobs")) if str(j)]
    monthly = _num(sc.get("monthly_volume"))
    denom = _num(sc.get("sampled_successful_run_count"))
    occurrences = _num(sc.get("occurrences"))
    if len(jobs) < 3:
        problems.append(f"only {len(jobs)} credited job(s); at least 3 required")
    if sorted(jobs) != sorted(str(j) for j in _as_list(f.get("affected_jobs")) if str(j)):
        problems.append("affected_jobs do not match credited consolidation jobs")
    if monthly is None or monthly <= 0:
        problems.append(f"monthly_volume={sc.get('monthly_volume')!r}")
    if denom is None or denom <= 0:
        problems.append(f"sampled_successful_run_count={sc.get('sampled_successful_run_count')!r}")
    if occurrences is None or occurrences <= 0:
        problems.append(f"occurrences={sc.get('occurrences')!r}")
    if (occurrences is not None and denom is not None
            and occurrences > denom):
        problems.append(
            f"occurrences {occurrences} exceeds the {denom} sampled run(s) it counts")
    setups: list[float] = []
    usefuls: list[float] = []
    shared = [str(x) for x in _as_list(sc.get("shared_setup_steps")) if str(x).strip()]
    if not shared:
        problems.append(
            "shared_setup_steps missing or empty - cannot show the credited jobs "
            "re-pay the same setup prefix rather than merely sharing a runner")
    for job in jobs:
        entry = _as_dict(per_job.get(job))
        s = _num(entry.get("setup_p50_s"))
        u = _num(entry.get("useful_work_p50_s"))
        if s is None or s <= 0 or u is None or u < 0:
            problems.append(f"{job}: missing setup/useful-work p50")
            continue
        if s + 0.011 < 0.5 * (s + u):
            problems.append(f"{job}: setup {s} does not dominate useful work {u}")
        own = [str(x) for x in _as_list(entry.get("setup_steps"))]
        if not own:
            problems.append(f"{job}: no per-job setup_steps to check the grouping against")
        elif own != shared:
            problems.append(
                f"{job}: measured setup prefix {own!r} is not the credited "
                f"shared prefix {shared!r}")
        setups.append(float(s))
        usefuls.append(float(u))
    if not setups or len(setups) != len(jobs):
        return None, problems
    removed = len(jobs) - 1
    if _num(sc.get("removed_setup_payments")) != removed:
        problems.append(f"removed_setup_payments {sc.get('removed_setup_payments')!r} != {removed}")
    setup_p50 = min(setups)
    if abs((_num(sc.get("setup_p50_s")) or -1.0) - round(setup_p50, 1)) > 0.11:
        problems.append(f"setup_p50_s {sc.get('setup_p50_s')!r} != {round(setup_p50, 1)}")
    projected = round(max(setups) + max(usefuls), 1)
    claimed_projected = _num(sc.get("projected_consolidated_p50_s"))
    if claimed_projected is None or abs(claimed_projected - projected) > 0.11:
        problems.append(
            f"projected_consolidated_p50_s {claimed_projected!r} != {projected}")
    if monthly is not None and denom is not None and denom > 0 and occurrences:
        expected_rm = round(
            float(occurrences) * removed * setup_p50 / 60.0 * monthly / denom, 1)
        rm = _num(f.get("runner_min_saving"))
        if rm is None or abs(rm - expected_rm) > 0.11:
            problems.append(f"runner_min_saving {rm!r} != re-derived {expected_rm}")
        inner_rm = _num(sc.get("runner_min_saving"))
        if inner_rm is None or abs(inner_rm - (rm if rm is not None else expected_rm)) > 0.11:
            problems.append(
                f"setup_consolidation.runner_min_saving {sc.get('runner_min_saving')!r} "
                f"!= the finding's {rm!r}")
        expected_sampled = round(float(occurrences) * removed * setup_p50, 3)
        sampled = _num(sc.get("sampled_saved_s"))
        if sampled is None or abs(sampled - expected_sampled) > 0.11:
            problems.append(
                f"sampled_saved_s {sc.get('sampled_saved_s')!r} != {expected_sampled}")
        expected_scale = round(float(monthly) / float(denom), 6)
        scale = _num(sc.get("scale"))
        if scale is None or abs(scale - expected_scale) > 0.001:
            problems.append(f"scale {sc.get('scale')!r} != {expected_scale}")
    wf = str(f.get("workflow_file") or "")
    crit = _as_dict(_as_dict(data.get("per_workflow_timing")).get(wf))
    all_p50 = _as_dict(crit.get("job_p50"))
    if not all_p50:
        problems.append("missing job_p50")
        return None, problems
    member = {str(j) for j in jobs}
    tag = sc.get("group_is_the_whole_workflow")
    if tag is not None and tag is not True and tag is not False:
        problems.append(
            f"group_is_the_whole_workflow {tag!r} is not true or false - a "
            "stamp this arm cannot read decides which gate the finding was "
            "measured against")
    declared_record = [str(k) for k in _as_list(crit.get("declared_job_keys"))]
    declared_stamp = [str(k) for k in _as_list(sc.get("workflow_declared_job_keys"))]
    if declared_record and sorted(declared_stamp) != sorted(declared_record):
        problems.append(
            f"workflow_declared_job_keys {sorted(declared_stamp)!r} != the "
            f"{sorted(declared_record)!r} this workflow declares")
    if tag is True:
        declared = declared_record or declared_stamp
        credited_keys = {str(k) for k in _as_list(sc.get("credited_job_keys"))}
        if not declared:
            problems.append("group_is_the_whole_workflow with no declared job keys "
                            "stamped - the claim cannot be re-derived")
            return None, problems
        outside_declared = sorted(set(declared) - credited_keys)
        if outside_declared:
            problems.append(
                f"group_is_the_whole_workflow but the workflow also declares "
                f"{outside_declared!r}, which are not credited members")
        outside_sampled = sorted(k for k in all_p50 if str(k) not in member)
        if outside_sampled:
            problems.append(
                f"group_is_the_whole_workflow but the sampled runs also carried "
                f"{outside_sampled!r}")
        per_job = _as_dict(sc.get("per_job"))
        if {str(k) for k in per_job} != member:
            problems.append(
                f"group_is_the_whole_workflow but per_job names "
                f"{sorted(str(k) for k in per_job)!r}, not the credited members "
                f"{sorted(member)!r} - the gate cannot be re-derived")
            return None, problems
        measured: list[float] = []
        for _k in sorted(member):
            _m = _num(all_p50.get(_k))
            if _m is None or _m <= 0:
                problems.append(
                    f"group_is_the_whole_workflow but member {_k!r} has no "
                    f"measured job_p50 ({all_p50.get(_k)!r}) - the gate the group "
                    "sets today cannot be re-derived")
                return None, problems
            measured.append(float(_m))
        gate_today = round(max(measured), 1)
        claimed_gate = _num(sc.get("gate_today_p50_s"))
        if claimed_gate is None or abs(claimed_gate - gate_today) > 0.11:
            problems.append(
                f"gate_today_p50_s {sc.get('gate_today_p50_s')!r} != {gate_today}")
        component_max = max(
            ((_num(_as_dict(per_job.get(_k)).get("setup_p50_s")) or 0.0)
             + (_num(_as_dict(per_job.get(_k)).get("useful_work_p50_s")) or 0.0))
            for _k in sorted(member))
        if projected + 0.11 < round(component_max, 1):
            problems.append(
                f"projected consolidated job {projected} is below the largest "
                f"member's own setup + useful work ({round(component_max, 1)}) - "
                "the stamped medians are not coherent")
        if sc.get("remaining_tallest_job") is not None:
            problems.append("group_is_the_whole_workflow but a remaining tallest job "
                            "is named - there is no job outside the group")
        if sc.get("remaining_tallest_p50_s") is not None:
            problems.append("group_is_the_whole_workflow but a remaining tallest p50 "
                            "is stamped - there is no job outside the group")
        if projected > gate_today + 0.11:
            problems.append(
                f"projected consolidated job {projected} is ABOVE the {gate_today} "
                "gate the group sets today - consolidating would lengthen the merge")
            return None, problems
        return round(gate_today - projected, 1), problems
    if sc.get("gate_today_p50_s") is not None:
        problems.append(
            f"group_is_the_whole_workflow is false but gate_today_p50_s "
            f"{sc.get('gate_today_p50_s')!r} is stamped - the comparison is "
            "against the tallest remaining job, not a gate the group sets itself")
    eligible_names = [str(x) for x in _as_list(sc.get("remaining_eligible_jobs"))]
    excluded_names = set(_as_dict(sc.get("remaining_excluded_jobs")))
    outside = {str(k) for k in all_p50 if str(k) not in member}
    if not eligible_names:
        problems.append("remaining_eligible_jobs missing - the tallest-remaining "
                        "job was not shown to be chosen from a stated set")
        return None, problems
    stray = [n for n in eligible_names if n in member or n not in all_p50]
    if stray:
        problems.append(
            f"remaining_eligible_jobs names {sorted(stray)!r}, which are credited "
            "group members or absent from job_p50")
    unaccounted = outside - set(eligible_names) - excluded_names
    if unaccounted:
        problems.append(
            f"jobs outside the credited group neither credited as eligible nor "
            f"excluded with a reason: {sorted(unaccounted)!r}")
    remaining = [(float(_num(all_p50.get(n)) or 0.0), n) for n in eligible_names
                 if (_num(all_p50.get(n)) or 0.0) > 0]
    if not remaining:
        problems.append("no job outside the credited group to measure against")
        return None, problems
    tallest_p50, tallest_job = max(remaining)
    claimed_job = str(sc.get("remaining_tallest_job") or "")
    if claimed_job != tallest_job:
        problems.append(
            f"remaining_tallest_job {claimed_job!r} != re-derived {tallest_job!r}")
    claimed_tall = _num(sc.get("remaining_tallest_p50_s"))
    if claimed_tall is None or abs(claimed_tall - round(tallest_p50, 1)) > 0.11:
        problems.append(
            f"remaining_tallest_p50_s {claimed_tall!r} != {round(tallest_p50, 1)}")
    if projected >= tallest_p50:
        problems.append(
            f"projected consolidated job {projected} is not below the tallest "
            f"remaining job {tallest_job!r} at {tallest_p50}")
        return None, problems
    return round(tallest_p50 - projected, 1), problems



_VR_OPT79_STAMP_KEYS = (
    "kind",
    "job",
    "runner_label",
    "cache_ref",
    "restore_step", "install_step", "post_step",
    "per_run",
    "hits", "misses", "classified_runs", "ambiguous_runs",
    "occurrences_on_other_runner",
    "hit_path_p50_s", "miss_path_p50_s", "waste_s",
    "waste_floor_s", "hit_share",
    "job_runs", "sampled_successful_run_count",
    "monthly_volume", "effective_monthly_volume",
    "runner_min_saving",
)
_VR_OPT79_CREDITED_KIND = "opt79_net_negative_cache"
_VR_OPT79_UNCREDITED_KIND = "opt79_uncredited_pole_cache"
_VR_OPT79_UNCREDITED_DOC_KEY = "opt79_uncredited_pole_caches"
_VR_OPT79_POLE_KIND = "opt79_pole_net_negative_cache"
_VR_OPT79_BUILDKIT_KIND = "opt79_buildkit_export"
_VR_OPT79_PROOF_BELOW_LONG_POLE = "below_long_pole"
_VR_OPT79_POLE_SIZING_KEYS = (
    "waste_s",
    "long_pole_job", "long_pole_p50_s",
    "next_tallest_job", "floor_p50_s",
    "headroom_s", "raw_wall_clock_s",
    "capped_by_next_tallest_job",
)
_VR_OPT79_POLE_MIN_HEADROOM_S = 1.0
_VR_OPT79_UNCREDITED_REASON_PHRASES: dict[str, str] = {
    "pole_tied_with_next_job": "it is tied with the next-tallest job",
    "pole_merge_wait_zeroed_by_cross_check":
        "the cross-checks found no merge wait it can shorten",
    "pole_workflow_off_merge_gating_spine":
        "the pull request can merge without waiting for this job",
    "job_in_a_needs_chain_with_the_long_pole":
        "it runs in a `needs:` chain with the slowest job",
}
_VR_OPT79_REASON_NEEDS_CHAIN = "job_in_a_needs_chain_with_the_long_pole"


def _vr_opt79_needs_chain(data: dict, wf: str, job: str,
                          long_pole_job: str) -> bool | None:
    jobs = _as_dict(_as_dict(data.get("workflow_job_graph")).get(wf))
    if not jobs or not job or not long_pole_job:
        return None

    def _base(v: str) -> str:
        return re.sub(r"\s*\([^)]+\)\s*$", "", v).strip()

    def _keys(target: str) -> set[str]:
        out: set[str] = set()
        for k, m in jobs.items():
            nm = _as_dict(m).get("name")
            cand = nm if isinstance(nm, str) and nm and "${{" not in nm else k
            if _base(str(cand)) == _base(target):
                out.add(str(k))
        return out

    jk, pk = _keys(job), _keys(long_pole_job)
    if not jk or not pk:
        return None
    needs_of = {str(k): [str(n) for n in (_as_list(_as_dict(m).get("needs"))
                                          if not isinstance(_as_dict(m).get("needs"), str)
                                          else [_as_dict(m).get("needs")])]
                for k, m in jobs.items()}

    def _reaches(seed: set[str], goal: set[str]) -> bool:
        seen: set[str] = set()
        stack = list(seed)
        while stack:
            for n in needs_of.get(stack.pop(), []):
                if n in goal:
                    return True
                if n not in seen:
                    seen.add(n)
                    stack.append(n)
        return False

    return _reaches(jk, pk) or _reaches(pk, jk)


def _vr_opt79_chain_unresolved(wf: str, job: str, long_pole_job: str) -> str:
    return (f"`{job}` / long pole `{long_pole_job}` resolve to no job in "
            f"workflow_job_graph[{wf!r}]: whether they share a `needs:` chain "
            "cannot be re-derived")
_VR_OPT79_PR_EVENTS = frozenset({"pull_request", "merge_group"})


def _opt79_sampled_events_problem(data: dict, wf: str, claimed: Any) -> str | None:
    timing = _as_dict(_as_dict(data.get("per_workflow_timing")).get(wf))
    events = _as_list(timing.get("events")) or _as_list(
        _as_dict(data.get("events_by_wf")).get(wf))
    events = [str(e) for e in events if str(e)]
    if not events:
        return None
    want = bool(set(events) & _VR_OPT79_PR_EVENTS)
    if claimed is not want:
        return (f"workflow_gates_pull_requests={claimed!r} but the sampled events "
                f"{sorted(set(events))} {'include' if want else 'include no'} "
                "pull_request / merge_group run")
    return None
_VR_OPT79_MISS_RE = re.compile(
    r"cache not found for|cache miss|no cache entry|"
    r"cache is not found\b|no github actions cache found for key\b", re.I)
_VR_OPT79_HIT_RE = re.compile(
    r"cache restored from key|cache hit for|cache restored successfully|"
    r"cache hit, replaying|"
    r"cache restored from github actions cache with key\b", re.I)
_VR_OPT79_MIN_HITS = 3
_VR_OPT79_MIN_MISSES = 3
_VR_OPT79_MIN_WASTE_S = 5.0
_VR_OPT79_MIN_WASTE_FRAC = 0.20
_VR_OPT79_TAIL_MIN_FRAC = 0.25


def _opt79_block_rederived(cn: dict, *, credited: bool,
                           finding_rm: float | None) -> list[str]:
    problems: list[str] = []
    missing = [k for k in _VR_OPT79_STAMP_KEYS if k not in cn]
    if missing:
        problems.append(f"cache_net_negative is missing stamped key(s) {missing}")

    runner = str(cn.get("runner_label") or "")
    if not runner:
        problems.append("runner_label missing - the comparison cannot be shown to "
                        "have been made on one runner class")
    restore_step = " ".join(str(cn.get("restore_step") or "").split())
    for slot in ("restore_step", "install_step"):
        if not str(cn.get(slot) or "").strip():
            problems.append(f"{slot} missing - the compared step block is not stated")
    post_step = cn.get("post_step")
    if post_step is not None and not str(post_step).strip():
        problems.append("post_step missing - the compared step block is not stated")
    group_ok = {restore_step, f"Run {str(cn.get('cache_ref') or '').strip()}"}
    group_ok.discard("Run ")
    group_ok.discard("")

    rows = [r for r in _as_list(cn.get("per_run")) if isinstance(r, dict)]
    if not rows:
        return problems + ["per_run missing - no measured runs to re-derive from"]
    hit_blocks: list[float] = []
    miss_blocks: list[float] = []
    for i, r in enumerate(rows):
        status = str(r.get("status") or "")
        line = str(r.get("log_line") or "")
        label = str(r.get("runner_label") or "")
        group = " ".join(str(r.get("log_line_group") or "").split())
        parts = [_num(r.get(k)) for k in ("restore_s", "install_s", "post_s")]
        if any(v is None or v < 0 for v in parts):
            problems.append(f"per_run[{i}]: missing or negative step duration")
            continue
        block = round(sum(float(v) for v in parts if v is not None), 1)
        claimed_block = _num(r.get("block_s"))
        if claimed_block is None or abs(claimed_block - block) > 0.11:
            problems.append(
                f"per_run[{i}]: block_s {r.get('block_s')!r} != restore+install+post {block}")
        if label != runner:
            problems.append(
                f"per_run[{i}]: ran on {label!r}, not the credited runner {runner!r}")
        if group not in group_ok:
            problems.append(
                f"per_run[{i}]: quoted line is stamped to log group {group!r}, which "
                f"is not the cache restore step {restore_step!r} - a cache verdict "
                "read outside the restore step's own output is not this cache's")
            continue
        hit_line = bool(_VR_OPT79_HIT_RE.search(line))
        miss_line = bool(_VR_OPT79_MISS_RE.search(line))
        if hit_line and miss_line:
            problems.append(
                f"per_run[{i}]: quoted line matches BOTH a hit and a miss - a "
                "multi-cache run must be excluded, not credited")
            continue
        if status == "hit":
            if not hit_line:
                problems.append(
                    f"per_run[{i}]: labelled a cache hit but its quoted line is "
                    f"not a hit line: {line!r}")
                continue
            hit_blocks.append(block)
        elif status == "miss":
            if not miss_line:
                problems.append(
                    f"per_run[{i}]: labelled a cache miss but its quoted line is "
                    f"not a miss line: {line!r}")
                continue
            miss_blocks.append(block)
        else:
            problems.append(f"per_run[{i}]: unknown cache status {status!r}")

    hits, misses = len(hit_blocks), len(miss_blocks)
    if _num(cn.get("hits")) != hits:
        problems.append(f"hits {cn.get('hits')!r} != {hits} re-derived from per_run")
    if _num(cn.get("misses")) != misses:
        problems.append(f"misses {cn.get('misses')!r} != {misses} re-derived from per_run")
    if hits < _VR_OPT79_MIN_HITS:
        problems.append(f"only {hits} hit run(s); at least {_VR_OPT79_MIN_HITS} required")
    if misses < _VR_OPT79_MIN_MISSES:
        problems.append(f"only {misses} miss run(s); at least {_VR_OPT79_MIN_MISSES} required")
    classified = hits + misses
    if _num(cn.get("classified_runs")) != classified:
        problems.append(
            f"classified_runs {cn.get('classified_runs')!r} != {classified}")
    job_runs = _num(cn.get("job_runs"))
    denom = _num(cn.get("sampled_successful_run_count"))
    monthly = _num(cn.get("monthly_volume"))
    if job_runs is None or job_runs <= 0:
        problems.append(f"job_runs={cn.get('job_runs')!r}")
    if denom is None or denom <= 0:
        problems.append(f"sampled_successful_run_count={cn.get('sampled_successful_run_count')!r}")
    null_volume = (not credited and cn.get("monthly_volume") is None)
    if null_volume:
        if cn.get("effective_monthly_volume") is not None:
            problems.append(
                f"effective_monthly_volume {cn.get('effective_monthly_volume')!r} "
                "stamped on a row with no monthly volume")
    elif monthly is None or monthly <= 0:
        problems.append(f"monthly_volume={cn.get('monthly_volume')!r}")
    if job_runs is not None and denom is not None and job_runs > denom:
        problems.append(
            f"job_runs {job_runs} exceeds the {denom} sampled run(s) it counts")
    if job_runs is not None and classified > job_runs:
        problems.append(
            f"{classified} classified run(s) exceed the {job_runs} run(s) the job was "
            "observed in")
    if not hit_blocks or not miss_blocks:
        return problems

    hit_p50 = round(statistics.median(hit_blocks), 1)
    miss_p50 = round(statistics.median(miss_blocks), 1)
    if not _close(cn.get("hit_path_p50_s"), hit_p50, 0.11):
        problems.append(f"hit_path_p50_s {cn.get('hit_path_p50_s')!r} != {hit_p50}")
    if not _close(cn.get("miss_path_p50_s"), miss_p50, 0.11):
        problems.append(f"miss_path_p50_s {cn.get('miss_path_p50_s')!r} != {miss_p50}")
    waste = round(hit_p50 - miss_p50, 1)
    if not _close(cn.get("waste_s"), waste, 0.11):
        problems.append(f"waste_s {cn.get('waste_s')!r} != {waste}")
    waste_floor = round(max(_VR_OPT79_MIN_WASTE_S,
                            _VR_OPT79_MIN_WASTE_FRAC * miss_p50), 1)
    if not _close(cn.get("waste_floor_s"), waste_floor, 0.11):
        problems.append(f"waste_floor_s {cn.get('waste_floor_s')!r} != {waste_floor}")
    if waste < waste_floor:
        problems.append(
            f"hit path is only {waste}s slower than the miss path, under the "
            f"{waste_floor}s floor - the cache is not shown to be net-negative")
    amb = cn.get("ambiguous_runs")
    if not isinstance(amb, int) or isinstance(amb, bool) or amb < 0:
        problems.append(f"ambiguous_runs={amb!r} is not a non-negative count")
        amb = 0
    read = classified + amb
    hit_share = hits / float(read) if read else 0.0
    if not _close(cn.get("hit_share"), round(hit_share, 4), 0.001):
        problems.append(f"hit_share {cn.get('hit_share')!r} != {round(hit_share, 4)}")
    if hit_share < _VR_OPT79_TAIL_MIN_FRAC:
        problems.append(
            f"hit share {round(hit_share, 3)} is below the {_VR_OPT79_TAIL_MIN_FRAC} "
            "floor - a cache that rarely hits is a key problem, not a cost one")

    if not credited and cn.get("runner_min_saving") is not None:
        problems.append(
            f"a row that carries no minutes stamps runner_min_saving "
            f"{cn.get('runner_min_saving')!r}; it must carry no sizing")
    if job_runs is not None and denom is not None and denom > 0 and monthly:
        effective = round(float(monthly) * min(max(job_runs / denom, 0.0), 1.0), 3)
        if not _close(cn.get("effective_monthly_volume"), effective, 0.011):
            problems.append(
                f"effective_monthly_volume {cn.get('effective_monthly_volume')!r} != {effective}")
        if not credited:
            return problems
        expected_rm = round(waste * hit_share * effective / 60.0, 1)
        rm = finding_rm
        if rm is None or abs(rm - expected_rm) > 0.11:
            problems.append(f"runner_min_saving {rm!r} != re-derived {expected_rm}")
        inner = _num(cn.get("runner_min_saving"))
        if inner is None or abs(inner - (rm if rm is not None else expected_rm)) > 0.11:
            problems.append(
                f"cache_net_negative.runner_min_saving {cn.get('runner_min_saving')!r} "
                f"!= the finding's {rm!r}")
    return problems


def _opt79_uncredited_rows_rederived(data: dict) -> list[str]:
    out: list[str] = []
    rows = _as_list(data.get(_VR_OPT79_UNCREDITED_DOC_KEY))
    for i, row in enumerate(rows):
        cn = _as_dict(row)
        tag = f"{_VR_OPT79_UNCREDITED_DOC_KEY}[{i}]"
        if cn.get("kind") != _VR_OPT79_UNCREDITED_KIND:
            out.append(f"{tag}: kind {cn.get('kind')!r} is not "
                       f"{_VR_OPT79_UNCREDITED_KIND!r}")
            continue
        if not str(cn.get("workflow_file") or "").strip():
            out.append(f"{tag}: no workflow_file - the row cannot be placed")
        if "on_critical_path" not in cn:
            out.append(f"{tag}: no on_critical_path - the report cannot say "
                       "whether this saving is on the merge wait")
        elif cn.get("on_critical_path") is not False:
            out.append(
                f"{tag}: on_critical_path={cn.get('on_critical_path')!r} - a pole "
                "cache on a pull-request workflow is credited as a finding in this "
                "version; an uncredited row claiming the merge wait is a contract "
                "violation")
        out.extend(f"{tag}: {msg}" for msg in _opt79_uncredited_reason_problems(
            cn, _as_dict(data)))
        out.extend(f"{tag}: {msg}" for msg in _opt79_block_rederived(
            cn, credited=False, finding_rm=None))
    return out


def _opt79_uncredited_reason_problems(cn: dict, data: dict) -> list[str]:
    out: list[str] = []
    job = str(cn.get("job") or "")
    gates = cn.get("workflow_gates_pull_requests")
    ev = _opt79_sampled_events_problem(data, str(cn.get("workflow_file") or ""), gates)
    if ev:
        out.append(ev)
    lp, fl = _num(cn.get("long_pole_p50_s")), _num(cn.get("floor_p50_s"))
    jp = _num(cn.get("job_p50_s"))
    headroom = round(lp - fl, 1) if lp is not None and fl is not None else None
    lp_job = str(cn.get("long_pole_job") or "")
    lead = round(lp - jp, 1) if lp is not None and jp is not None else None
    co_pole = (bool(job) and job != lp_job and lead is not None
               and lead < _VR_OPT79_POLE_MIN_HEADROOM_S)
    is_pole = bool(job) and (job == lp_job or co_pole) and gates is True
    reason = cn.get("uncredited_reason")
    if reason is None:
        if is_pole and (headroom is None or headroom >= _VR_OPT79_POLE_MIN_HEADROOM_S):
            out.append(
                f"`{job}` is the long pole of a workflow pull requests wait on, with "
                f"{headroom!r}s of headroom and no uncredited_reason: it should have "
                "been the credited pole finding")
        elif gates is True:
            out.append(
                f"`{job}` is on a workflow pull requests wait on and names no "
                "uncredited_reason: the collector never lists such a row, and the "
                "report could only say no reason was recorded")
        if (lp_job and job and job != lp_job and lead is not None
                and lead >= _VR_OPT79_POLE_MIN_HEADROOM_S):
            out.append(
                f"`{job}` ({jp}s) is {lead}s shorter than its workflow's long pole "
                f"`{lp_job}` ({lp}s) and names no uncredited_reason: it should have "
                f"been the credited `{_VR_OPT79_PROOF_BELOW_LONG_POLE}` "
                "runner-minute finding")
        return out
    if reason not in _VR_OPT79_UNCREDITED_REASON_PHRASES:
        return out + [f"uncredited_reason {reason!r} is not one of "
                      f"{sorted(_VR_OPT79_UNCREDITED_REASON_PHRASES)}"]
    if reason == _VR_OPT79_REASON_NEEDS_CHAIN:
        if not (lp_job and job and job != lp_job and lead is not None
                and lead >= _VR_OPT79_POLE_MIN_HEADROOM_S and gates is True):
            out.append(
                f"uncredited_reason {reason!r} needs a job strictly shorter than "
                f"its long pole on a pull-request workflow: job {job!r} ({jp}s), "
                f"long_pole_job {lp_job!r} ({lp}s), workflow_gates_pull_requests "
                f"{gates!r}")
        chained = _vr_opt79_needs_chain(
            data, str(cn.get("workflow_file") or ""), job, lp_job)
        if chained is False:
            out.append(f"uncredited_reason {reason!r} but `{job}` and `{lp_job}` "
                       "share no `needs:` path in workflow_job_graph")
        elif chained is None and _as_dict(_as_dict(data.get(
                "workflow_job_graph")).get(str(cn.get("workflow_file") or ""))):
            out.append(_vr_opt79_chain_unresolved(
                str(cn.get("workflow_file") or ""), job, lp_job))
        if cn.get("uncredited_reason_detail") is not None:
            out.append(f"uncredited_reason_detail on a {reason!r} row")
        return out
    demotion = reason in ("pole_merge_wait_zeroed_by_cross_check",
                          "pole_workflow_off_merge_gating_spine")
    if not is_pole or (demotion and (job != lp_job or gates is not True)):
        out.append(f"uncredited_reason {reason!r} names a pole the row is not: job "
                   f"{job!r}, long_pole_job {cn.get('long_pole_job')!r}, "
                   f"workflow_gates_pull_requests {gates!r}")
    timing = _as_dict(_as_dict(data.get("per_workflow_timing")).get(
        str(cn.get("workflow_file") or "")))
    measured_pole = str(timing.get("long_pole_job") or "")
    if measured_pole and measured_pole != job:
        out.append(f"uncredited_reason {reason!r} on `{job}`, but "
                   f"per_workflow_timing names {measured_pole!r} as this "
                   "workflow's long pole, so the row is not its slowest job")
    if reason == "pole_tied_with_next_job":
        if headroom is None or headroom >= _VR_OPT79_POLE_MIN_HEADROOM_S:
            out.append(f"uncredited_reason {reason!r} but the headroom is {headroom!r}s "
                       f"- {_VR_OPT79_POLE_MIN_HEADROOM_S}s or more is not a tie")
    elif headroom is not None and headroom < _VR_OPT79_POLE_MIN_HEADROOM_S:
        out.append(f"uncredited_reason {reason!r} on a pole with {headroom}s of "
                   "headroom, which is a tie (pole_tied_with_next_job)")
    if reason == "pole_merge_wait_zeroed_by_cross_check":
        if not str(cn.get("uncredited_reason_detail") or "").strip():
            out.append("uncredited_reason_detail is empty: the cross-check that "
                       "zeroed the merge wait must be named")
        out.extend(_opt79_zeroed_derivation_problems(cn, lp, fl))
    else:
        if cn.get("uncredited_reason_detail") is not None:
            out.append(f"uncredited_reason_detail on a {reason!r} row")
        if cn.get("uncredited_derivation") is not None:
            out.append(f"uncredited_derivation on a {reason!r} row")
    if reason == "pole_workflow_off_merge_gating_spine":
        out.extend(_opt79_off_spine_problems(job, data))
    return out


_VR_OPT79_ASCII_SPELLINGS = (("\u2014", " - "), ("\u2013", "-"), ("\u2192", "->"),
                             ("\u2265", ">="), ("\u2264", "<="), ("\u00d7", "x"),
                             ("\u2026", "..."), ("\u2018", "'"), ("\u2019", "'"),
                             ("\u201c", '"'), ("\u201d", '"'))


def _vr_opt79_ascii(text: str) -> str:
    for a, b in _VR_OPT79_ASCII_SPELLINGS:
        text = text.replace(a, b)
    text = text.encode("ascii", "backslashreplace").decode("ascii")
    return " ".join(text.split())


def _vr_opt79_secs(v: object) -> str:
    return f"{float(v):g}s" if isinstance(v, (int, float)) and not isinstance(
        v, bool) else "?s"


def _opt79_zeroed_derivation_problems(cn: dict, lp: float | None,
                                      fl: float | None) -> list[str]:
    steps = cn.get("uncredited_derivation")
    if not isinstance(steps, list) or not steps or not all(
            isinstance(d, dict) for d in steps):
        return ["uncredited_derivation is missing or empty: a zeroed merge wait "
                "must carry the cascade steps that zeroed it"]
    out: list[str] = []
    waste = _num(cn.get("waste_s"))
    prev = (round(min(waste, lp - fl), 1)
            if waste is not None and lp is not None and fl is not None else None)
    for i, d in enumerate(steps):
        a, b = _num(d.get("from_s")), _num(d.get("to_s"))
        if a is None or b is None or b > a + 1e-9:
            out.append(f"uncredited_derivation[{i}] does not go down "
                       f"({d.get('from_s')!r} -> {d.get('to_s')!r})")
        elif prev is not None and abs(a - prev) > 0.11:
            out.append(f"uncredited_derivation[{i}] starts at {a}, not at "
                       f"{prev} (the pole's sizing or the previous step)")
        if not str(d.get("reason") or "").strip():
            out.append(f"uncredited_derivation[{i}] has no reason")
        prev = b
    last = steps[-1]
    end = _num(last.get("to_s"))
    if end is None or round(end) > 0:
        out.append(f"uncredited_derivation ends at {last.get('to_s')!r}, which "
                   "rounds to a second or more: the merge wait was not zeroed")
    want = (f"{_vr_opt79_secs(last.get('from_s'))} to "
            f"{_vr_opt79_secs(last.get('to_s'))}: "
            f"{_vr_opt79_ascii(str(last.get('reason') or ''))}")
    detail = str(cn.get("uncredited_reason_detail") or "")
    if not detail.endswith(want):
        out.append(f"uncredited_reason_detail {detail!r} does not end with the "
                   f"last cascade step {want!r}")
    return out


def _vr_opt79_toks(s: str) -> frozenset:
    return frozenset(t for t in re.split(r"[^a-z0-9]+", (s or "").lower()) if t)


def _vr_opt79_scope_prefixed(check: str, job: str) -> bool:
    c, j = check.lower(), job.lower().strip()
    if not j:
        return False
    start = 0
    while True:
        i = c.find(j, start)
        if i < 0:
            return False
        before = c[i - 1] if i > 0 else ""
        after = c[i + len(j)] if i + len(j) < len(c) else ""
        if not (before and (before.isalnum() or before in "-_")) and not (
                after and (after.isalnum() or after in "-_")):
            return True
        start = i + 1


def _opt79_off_spine_problems(job: str, data: dict) -> list[str]:
    cp = _as_dict(data.get("pr_critical_path"))
    dropped = [str(n) for n in (_as_list(cp.get("dropped_non_required_checks"))
                                + _as_list(cp.get("dropped_non_pr_checks")))]
    jt = _vr_opt79_toks(job)
    for n in dropped:
        ct = _vr_opt79_toks(n)
        if jt and (ct == jt or (jt < ct and _vr_opt79_scope_prefixed(n, job))):
            return []
    return [f"uncredited_reason 'pole_workflow_off_merge_gating_spine' but `{job}` "
            f"is not among the checks the merge-gating spine dropped "
            f"(pr_critical_path dropped_non_required_checks / dropped_non_pr_checks: "
            f"{dropped[:8]})"]


_VR_OPT79_EVIDENCE_RE = re.compile(
    r"measured a p50 of (\d+)s across (\d+) sampled run\(s\) whose log reported a "
    r"cache HIT, against (\d+)s across (\d+) run\(s\) whose log reported a MISS: "
    r"the hit path is (\d+)s SLOWER.*?The cache hit on (\d+)% of the (\d+) "
    r"run\(s\) read; over (\d+) run\(s\)/30d of this job that is ~(\d+) "
    r"runner-min/mo", re.S)
_VR_OPT79_SIGNAL_RE = re.compile(
    r"p50 cache block (\d+)s on (\d+) log-confirmed hit run\(s\) vs (\d+)s on "
    r"(\d+) log-confirmed miss run\(s\) on .*?\((\d+)s excess per hit run, hit "
    r"share ([\d.]+), (\d+) run\(s\)/30d\)")


def _read_runs(cn: dict) -> str:
    c, a = _num(cn.get("classified_runs")), _num(cn.get("ambiguous_runs"))
    return "?" if c is None or a is None else f"{c + a:.0f}"


def _opt79_prose_rederived(f: dict, cn: dict) -> list[str]:
    out: list[str] = []
    hits, misses = cn.get("hits"), cn.get("misses")
    eff = _num(cn.get("effective_monthly_volume"))
    rm = _num(f.get("runner_min_saving"))
    share = _num(cn.get("hit_share"))

    def _w(v: Any) -> str:
        n = _num(v)
        return "?" if n is None else f"{n:.0f}"

    m = _VR_OPT79_EVIDENCE_RE.search(str(f.get("evidence") or ""))
    if not m:
        out.append("evidence does not state the measured hit/miss comparison")
    else:
        want = (_w(cn.get("hit_path_p50_s")), str(hits), _w(cn.get("miss_path_p50_s")),
                str(misses), _w(cn.get("waste_s")),
                "?" if share is None else f"{share * 100:.0f}",
                _read_runs(cn), _w(eff), _w(rm))
        if m.groups() != want:
            out.append(f"evidence states {m.groups()} but the stamped block "
                       f"gives {want}")
    m = _VR_OPT79_SIGNAL_RE.search(str(f.get("measured_signal") or ""))
    if not m:
        out.append("measured_signal does not state the measured comparison")
    else:
        want = (_w(cn.get("hit_path_p50_s")), str(hits), _w(cn.get("miss_path_p50_s")),
                str(misses), _w(cn.get("waste_s")),
                "?" if share is None else f"{share:.2f}", _w(eff))
        if m.groups() != want:
            out.append(f"measured_signal states {m.groups()} but the stamped "
                       f"block gives {want}")
    table = _as_dict(_as_dict(f.get("measured_evidence")).get("table"))
    trows = [r for r in _as_list(table.get("rows")) if isinstance(r, list) and r]
    per_run = [r for r in _as_list(cn.get("per_run")) if isinstance(r, dict)]
    for status, total in (("HIT", hits), ("MISS", misses)):
        shown = [r for r in trows if str(r[0]).upper() == status]
        want_n = min(4, total) if isinstance(total, int) else None
        if len(shown) != want_n:
            out.append(f"the evidence table shows {len(shown)} {status} run(s), "
                       f"not {want_n}")
    blocks = {(str(r.get("status") or "").upper(), f"{_num(r.get('block_s')) or 0:.0f}s")
              for r in per_run}
    for r in trows:
        if len(r) > 4 and (str(r[0]).upper(), str(r[4])) not in blocks:
            out.append(f"evidence table row {r[:5]} matches no measured run")
    return out


def _opt79_net_negative_cache_rederived(f: dict, data: dict) -> tuple[float | None, list[str]]:
    cn = _as_dict(f.get("cache_net_negative"))
    if cn.get("kind") != _VR_OPT79_CREDITED_KIND:
        return None, ["missing opt79_net_negative_cache evidence"]
    job = str(cn.get("job") or "")
    problems: list[str] = []
    affected = [str(j) for j in _as_list(f.get("affected_jobs")) if str(j)]
    if affected != [job] or not job:
        problems.append(
            f"affected_jobs {affected!r} do not match the credited job {job!r}")
    problems.extend(_opt79_block_rederived(
        cn, credited=True, finding_rm=_num(f.get("runner_min_saving"))))
    problems.extend(_opt79_prose_rederived(f, cn))

    proof = str(_as_dict(f.get("tier2_neutrality")).get("proof") or "")
    if proof == _VR_OPT79_PROOF_BELOW_LONG_POLE:
        margin, why = _below_long_pole_margin(f, data)
        problems.extend(why)
        return margin, problems
    margin = _below_floor_margin(f, data)
    if margin is None:
        problems.append(
            "the credited job's p50 is not strictly below the workflow cluster "
            "floor, so wall_clock_p50_s=0 is not established")
    return margin, problems


_VR_OPT79_POLE_EVIDENCE_RE = re.compile(
    r"measured a p50 of (\d+)s across (\d+) sampled run\(s\) whose log reported a "
    r"cache HIT, against (\d+)s across (\d+) run\(s\) whose log reported a MISS: "
    r"the hit path is (\d+)s SLOWER.*?`([^`]+)` is this workflow's slowest job at "
    r"(\d+)s and its next-tallest job(?:, `([^`]*)`,)? runs (\d+)s; "
    r"(?:the audit caps the saving at that (?P<cap_gap>\d+)s gap, so up to|the "
    r"(?P<excess>\d+)s excess fits under that (?P<fit_gap>\d+)s gap, so all) "
    r"(\d+)s of (?:the excess|it) comes off "
    r"the merge wait on the (\d+)% of sampled runs where the cache hit "
    r"\((\d+) of (\d+) runs read\)", re.S)
_VR_OPT79_POLE_NOTE_RE = re.compile(
    r"capped at the (\d+)s gap between this job's duration \((\d+)s\) and "
    r"(?:`([^`]*)`|the next-tallest job)'s \((\d+)s\)")


def _opt79_hit_share_clause(cn: dict) -> str | None:
    share = _num(cn.get("hit_share"))
    counts = [cn.get(k) for k in ("hits", "misses", "ambiguous_runs")]
    if share is None or not all(isinstance(c, int) and not isinstance(c, bool)
                                for c in counts):
        return None
    hits, misses, amb = counts
    return (f"on the {share * 100:.0f}% of sampled runs where the cache hit "
            f"({hits} of {hits + misses + amb} runs read)")


def _opt79_pole_prose_rederived(f: dict, cn: dict) -> list[str]:
    out: list[str] = []
    ps = _as_dict(cn.get("pole_sizing"))

    def _w(v: Any) -> str:
        n = _num(v)
        return "?" if n is None else f"{n:.0f}"

    m = _VR_OPT79_POLE_EVIDENCE_RE.search(str(f.get("evidence") or ""))
    if not m:
        return ["evidence does not state the measured comparison, the slowest "
                "job, the next-tallest job, the capped merge-wait figure and the "
                "hit rate it applies to"]
    named = set(m.re.groupindex.values())
    got = tuple(g for i, g in enumerate(m.groups(), 1) if i not in named)
    share = _num(cn.get("hit_share"))
    counts = [cn.get(k) for k in ("hits", "misses", "ambiguous_runs")]
    read = (sum(counts) if all(isinstance(c, int) and not isinstance(c, bool)
                               for c in counts) else None)
    want = (_w(cn.get("hit_path_p50_s")), str(cn.get("hits")),
            _w(cn.get("miss_path_p50_s")), str(cn.get("misses")),
            _w(cn.get("waste_s")), str(cn.get("job") or ""),
            _w(ps.get("long_pole_p50_s")), str(ps.get("next_tallest_job") or "") or None,
            _w(ps.get("floor_p50_s")), _w(ps.get("raw_wall_clock_s")),
            "?" if share is None else f"{share * 100:.0f}", str(cn.get("hits")),
            str(read))
    if got != want:
        out.append(f"evidence states {got} but the stamped block gives {want}")
    capped_prose = m.group("cap_gap") is not None
    gap = m.group("cap_gap") if capped_prose else m.group("fit_gap")
    if gap != _w(ps.get("headroom_s")):
        out.append(f"evidence states a {gap}s gap but pole_sizing.headroom_s is "
                   f"{_w(ps.get('headroom_s'))}s")
    if not capped_prose and m.group("excess") != _w(ps.get("waste_s")):
        out.append(f"evidence states a {m.group('excess')}s excess but "
                   f"pole_sizing.waste_s is {_w(ps.get('waste_s'))}s")
    if capped_prose is not (ps.get("capped_by_next_tallest_job") is True):
        out.append(f"evidence says the saving is {'' if capped_prose else 'not '}"
                   "capped at the gap, but pole_sizing.capped_by_next_tallest_job is "
                   f"{ps.get('capped_by_next_tallest_job')!r}")
    note = str(_as_dict(f.get("measured_evidence")).get("note") or "")
    n = _VR_OPT79_POLE_NOTE_RE.search(note)
    if not n:
        out.append("the measured-evidence note does not state the gap the saving "
                   "is capped at between this job's duration and the next-tallest "
                   "job's")
    else:
        for key, said in (("headroom_s", n.group(1)), ("long_pole_p50_s", n.group(2)),
                          ("floor_p50_s", n.group(4))):
            if said != _w(ps.get(key)):
                out.append(f"the note states {said}s where pole_sizing.{key} is "
                           f"{_w(ps.get(key))}s")
        if (n.group(3) or "") != str(ps.get("next_tallest_job") or ""):
            out.append(f"the note names {n.group(3)!r} as the next-tallest job, not "
                       f"pole_sizing.next_tallest_job "
                       f"{ps.get('next_tallest_job')!r}")
    return out


def _opt79_pole_finding_rederived(f: dict, data: dict) -> list[str]:
    cn = _as_dict(f.get("cache_net_negative"))
    if cn.get("kind") != _VR_OPT79_POLE_KIND:
        return [f"an OPT79 finding with no runner-minute certificate must be kind "
                f"{_VR_OPT79_POLE_KIND!r}, not {cn.get('kind')!r}"]
    problems: list[str] = []
    job = str(cn.get("job") or "")
    affected = [str(j) for j in _as_list(f.get("affected_jobs")) if str(j)]
    if not job or affected != [job] or job != str(cn.get("long_pole_job") or ""):
        problems.append(
            f"affected_jobs {affected!r}, job {job!r} and long_pole_job "
            f"{cn.get('long_pole_job')!r} must all name the one long-pole job")
    problems.extend(_opt79_block_rederived(cn, credited=False, finding_rm=None))
    if cn.get("on_critical_path") is not True:
        problems.append(f"on_critical_path={cn.get('on_critical_path')!r}: a pole "
                        "finding is credited only because its job carries the merge wait")
    if cn.get("workflow_gates_pull_requests") is not True:
        problems.append(f"workflow_gates_pull_requests="
                        f"{cn.get('workflow_gates_pull_requests')!r}: no pull request "
                        "waits on this workflow, so there is no merge wait to credit")
    if f.get("off_spine"):
        problems.append("off_spine=True: the pull request can merge without this "
                        "job, so a pole finding there must be an uncredited row")
    ev = _opt79_sampled_events_problem(data, str(f.get("workflow_file") or ""),
                                       cn.get("workflow_gates_pull_requests"))
    if ev:
        problems.append(ev)
    if f.get("runner_min_saving") is not None:
        problems.append(f"the pole finding states runner-minutes "
                        f"{f.get('runner_min_saving')!r}; it has no runner-minute "
                        "certificate to carry them")

    ps = _as_dict(cn.get("pole_sizing"))
    missing = [k for k in _VR_OPT79_POLE_SIZING_KEYS if k not in ps]
    if missing:
        problems.append(f"pole_sizing is missing stamped key(s) {missing}")
    lp, fl = _num(cn.get("long_pole_p50_s")), _num(cn.get("floor_p50_s"))
    waste = _num(cn.get("waste_s"))
    if lp is None or fl is None or waste is None:
        return problems + ["long_pole_p50_s / floor_p50_s / waste_s not stamped - "
                           "the merge-wait figure cannot be re-derived"]
    timing = _as_dict(_as_dict(data.get("per_workflow_timing")).get(
        str(f.get("workflow_file") or "")))
    if not timing:
        problems.append(f"per_workflow_timing has no entry for "
                        f"{f.get('workflow_file')!r}: the stamped long pole and "
                        "floor cannot be checked against what the run measured")
    else:
        for key, stamped in (("long_pole_p50", lp), ("floor_p50", fl)):
            measured = _num(timing.get(key))
            if measured is not None and abs(measured - stamped) > 0.11:
                problems.append(
                    f"stamped {key}_s {stamped} != per_workflow_timing {key} "
                    f"{round(measured, 1)} (the floor/long pole the run measured)")
        if str(timing.get("long_pole_job") or job) != job:
            problems.append(f"per_workflow_timing names {timing.get('long_pole_job')!r}, "
                            f"not {job!r}, as this workflow's long pole")
        jp = _as_dict(timing.get("job_p50"))
        nxt = str(_as_dict(cn.get("pole_sizing")).get("next_tallest_job") or "")
        others = {str(k): _num(v) or 0.0 for k, v in jp.items() if str(k) != job}
        if not nxt:
            problems.append("pole_sizing.next_tallest_job is empty: the job that "
                            "caps the saving must be named")
        elif not jp:
            problems.append("per_workflow_timing records no job_p50 for this "
                            "workflow: next_tallest_job cannot be checked")
        else:
            if nxt not in others:
                problems.append(f"pole_sizing.next_tallest_job {nxt!r} is not another "
                                "job this workflow's timing measured")
            elif others[nxt] + 0.11 < max(others.values()):
                problems.append(f"pole_sizing.next_tallest_job {nxt!r} ({others[nxt]}s) "
                                "is not the tallest job other than the long pole")
    headroom = round(lp - fl, 1)
    if headroom < _VR_OPT79_POLE_MIN_HEADROOM_S:
        problems.append(f"under 1s of headroom ({lp} - {fl}): a long pole tied with "
                        "the next job sets no merge wait of its own")
    raw = round(min(waste, headroom), 1)
    for key, want in (("waste_s", waste), ("long_pole_p50_s", lp),
                      ("floor_p50_s", fl), ("headroom_s", headroom),
                      ("raw_wall_clock_s", raw)):
        if not _close(ps.get(key), want, 0.11):
            problems.append(f"pole_sizing.{key} {ps.get(key)!r} != re-derived {want}")
    if ps.get("long_pole_job") != job:
        problems.append(f"pole_sizing.long_pole_job {ps.get('long_pole_job')!r} != {job!r}")
    if ps.get("capped_by_next_tallest_job") is not (waste > headroom):
        problems.append(f"pole_sizing.capped_by_next_tallest_job "
                        f"{ps.get('capped_by_next_tallest_job')!r} but the excess "
                        f"{waste}s {'exceeds' if waste > headroom else 'is within'} "
                        f"the {headroom}s headroom")
    field = ("wall_clock_uncapped_p50_s" if "wall_clock_uncapped_p50_s" in f
             else "wall_clock_p50_s")
    sized = f.get(field)
    if not _close(sized, raw, 0.11):
        problems.append(f"{field} {sized!r} != min(waste_s {waste}, headroom "
                        f"{headroom}) = {raw}, the wall-clock the measured excess "
                        "allows")
    wc = _num(f.get("wall_clock_p50_s"))
    if wc is None or round(wc) <= 0:
        problems.append(f"wall_clock_p50_s={f.get('wall_clock_p50_s')!r}: a pole "
                        "cache with no merge wait left to credit (it rounds to "
                        "0s) must be an uncredited row, not a finding")
    deriv = f.get("wall_clock_derivation")
    if deriv is not None:
        steps = [d for d in _as_list(deriv) if isinstance(d, dict)]
        prev = _num(sized)
        if not steps:
            problems.append("wall_clock_derivation is present but empty")
        for i, d in enumerate(steps):
            a, b = _num(d.get("from_s")), _num(d.get("to_s"))
            if a is None or b is None or b > a + 1e-9:
                problems.append(f"wall_clock_derivation[{i}] does not go down "
                                f"({d.get('from_s')!r} -> {d.get('to_s')!r})")
            elif prev is not None and abs(a - prev) > 0.11:
                problems.append(f"wall_clock_derivation[{i}] starts at {a}, not at "
                                f"the previous value {prev}")
            if not str(d.get("reason") or "").strip():
                problems.append(f"wall_clock_derivation[{i}] shrinks the saving "
                                "with no reason")
            prev = b
        if steps and (prev is None or wc is None or abs(prev - wc) > 0.11):
            problems.append(f"wall_clock_derivation ends at {prev!r}, not at the "
                            f"credited wall_clock_p50_s {wc!r}")
    elif wc is not None and not _close(wc, raw, 0.11):
        problems.append(f"wall-clock {wc} differs from the sized {raw} with no "
                        "derivation recorded")
    problems.extend(_opt79_pole_prose_rederived(f, cn))
    return problems


def _opt79_finding_rederived(f: dict, data: dict) -> list[str]:
    cn = _as_dict(f.get("cache_net_negative"))
    if cn.get("kind") == _VR_OPT79_BUILDKIT_KIND:
        problems: list[str] = []
        rows = [row for row in _as_list(cn.get("runs")) if isinstance(row, dict)]
        minimum = cn.get("minimum_runs")
        floor = _num(cn.get("floor_s"))
        branch = str(cn.get("branch") or "")
        exports = [_num(row.get("export_s")) for row in rows]
        if not isinstance(minimum, int) or minimum < 2 or len(rows) < minimum:
            problems.append("BuildKit export evidence has fewer than two same-branch runs")
        if not branch:
            problems.append("BuildKit export evidence has no branch")
        if floor is None or floor < 60:
            problems.append("BuildKit export floor is below 60s")
        if any(value is None or value < (floor or 60) for value in exports):
            problems.append("a BuildKit export row is below the stamped floor")
        if any(row.get("slowest_layer_cached") is not False for row in rows):
            problems.append("a BuildKit export row does not prove the slowest layer missed")
        if exports and all(value is not None for value in exports):
            want = round(float(statistics.median(exports)), 1)
            got = _num(cn.get("export_p50_s"))
            if got is None or abs(got - want) > 0.11:
                problems.append(f"BuildKit export p50 {got!r} != re-derived {want!r}")
            monthly = _num(cn.get("monthly_volume"))
            sampled = cn.get("sampled_runs")
            if not isinstance(sampled, int) or isinstance(sampled, bool) or sampled <= 0:
                problems.append("BuildKit export sampled-run denominator is malformed")
            else:
                effective = ((monthly or 0.0) * min(len(rows) / sampled, 1.0))
                stamped_effective = _num(cn.get("effective_monthly_runs"))
                if stamped_effective is None or abs(stamped_effective - effective) > 0.011:
                    problems.append(
                        f"BuildKit effective monthly runs {stamped_effective!r} != "
                        f"re-derived {effective!r}")
                expected_rm = round(want * effective / 60.0, 1)
                got_rm = _num(f.get("runner_min_saving"))
                if got_rm is None or abs(got_rm - expected_rm) > 0.11:
                    problems.append(
                        f"BuildKit runner-minute saving {got_rm!r} != re-derived "
                        f"{expected_rm!r}")
        if _num(f.get("wall_clock_p50_s")) != 0:
            problems.append("BuildKit export finding must not claim merge-gate wall-clock")
        return problems
    cert = f.get("tier2_neutrality")
    if cert:
        out: list[str] = []
        kind = _as_dict(f.get("cache_net_negative")).get("kind")
        if kind != _VR_OPT79_CREDITED_KIND:
            out.append(f"a below-the-floor OPT79 finding must be kind "
                       f"{_VR_OPT79_CREDITED_KIND!r}, not {kind!r}")
        wc = f.get("wall_clock_p50_s")
        if _num(wc) != 0:
            out.append(f"a runner-minute-certified OPT79 finding claims wall_clock_p50_s="
                       f"{wc!r}; its certificate says the job cannot make the "
                       "workflow take longer, so it is runner-minutes only")
        if f.get("wall_clock_uncapped_p50_s") is not None:
            out.append("a runner-minute-certified OPT79 finding carries a wall-clock sizing")
        return out
    out = _opt79_pole_finding_rederived(f, data)
    return out


_VR_OPT79_POLE_MARKER_RE = re.compile(r"<!-- opt79-pole:([^ ]+) -->")


def _vr_check_is_job(check: str, job: str) -> bool:
    c = _matrix_base(_cmp_name(check))
    j = _matrix_base(_cmp_name(job))
    return bool(j) and (c == j or c.endswith("/ " + j))


def _opt79_pole_findings_rendered(report: str, poles: list[dict]) -> list[str]:
    out: list[str] = []
    marks = [(m.group(1), m.start()) for m in _VR_OPT79_POLE_MARKER_RE.finditer(report)]
    ids = [i for i, _pos in marks]
    want = {str(f.get("id") or "") for f in poles}
    for i in sorted(set(ids) - want):
        out.append(f"the report renders an OPT79 pole-cache block for {i!r}, which "
                   "is not a pole-cache finding in the run")
    for f in poles:
        fid = str(f.get("id") or "")
        hits = [pos for i, pos in marks if i == fid]
        if len(hits) != 1:
            out.append(f"{fid}: the pole-cache finding is rendered {len(hits)} time(s), "
                       "not once")
            continue
        lines = report[hits[0]:].split("\n", 2)
        plain = _strip_render_artifacts(lines[1] if len(lines) > 1 else "")
        title = _strip_render_artifacts(str(f.get("title") or ""))
        wc = _num(f.get("wall_clock_p50_s")) or 0.0
        if title not in plain or fid not in plain:
            out.append(f"{fid}: its block does not open with its title and id")
        if f"{wc:.0f}s off the merge wait" not in plain:
            out.append(f"{fid}: its block does not state the credited "
                       f"{wc:.0f}s off the merge wait")
        elif wc > 0:
            clause = _opt79_hit_share_clause(_as_dict(f.get("cache_net_negative")))
            want = f"{wc:.0f}s off the merge wait {clause}"
            if clause is None or want not in plain:
                out.append(f"{fid}: its block does not state the credited figure "
                           f"with its stamped hit rate: {want!r}")
        if "min/mo" in plain or "runner-min" in plain:
            out.append(f"{fid}: its block states runner-minutes it does not carry")
        heads = re.findall(r"(?m)^## .*$", report[:hits[0]])
        jobs = [str(j) for j in (_as_list(f.get("affected_jobs"))
                                 or ([f.get("job")] if f.get("job") else []))]
        pole_head = _pole_header_sections(heads[-1]) if heads else []
        own_pole = bool(pole_head) and any(
            _vr_check_is_job(pole_head[0][1], j) for j in jobs)
        if heads and not (own_pole
                          or heads[-1].strip() == _VR_OPT79_OFF_POLE_HEADING):
            out.append(f"{fid}: its block is not under its own long pole or its own "
                       f"off-pole heading, but under {heads[-1].strip()!r}")
    return out


_VR_OPT79_OFF_POLE_HEADING = "## 💾 Measured cache cost on a workflow's slowest job"


def check_opt79_findings_rederived(report: str, findings_path: Path | None) -> Check:
    name = "OPT79 findings re-derive by their arm, and pole caches render"
    data, err = _load_findings_doc(findings_path)
    if err:
        return Check(name, True, err, skipped=True)
    found = [f for f in _as_list(_as_dict(data).get("findings"))
             if isinstance(f, dict) and str(f.get("pattern") or "") == "OPT79"]
    if not found:
        if _VR_OPT79_POLE_MARKER_RE.search(report):
            return Check(name, False, "the report renders an OPT79 pole-cache block "
                         "but the run recorded no OPT79 finding")
        return Check(name, True, "no OPT79 findings")
    bad: list[str] = []
    for f in found:
        fid = str(f.get("id") or "?")
        bad.extend(f"{fid}: {msg}" for msg in _opt79_finding_rederived(f, _as_dict(data)))
    poles = [f for f in found if not f.get("tier2_neutrality")
             and _as_dict(f.get("cache_net_negative")).get("kind") == _VR_OPT79_POLE_KIND]
    bad.extend(_opt79_pole_findings_rendered(report, poles))
    return Check(name, not bad,
                 f"{len(found)} OPT79 finding(s) re-derived ({len(poles)} pole "
                 "cache(s) rendered)" if not bad else "; ".join(bad[:6]))


_VR_OPT80_TAIL_P95_MULTIPLE = 3.0
_VR_OPT80_TAIL_P95_ABS_S = 30.0
_VR_OPT80_MIN_TAIL_RUNS = 2
_VR_OPT80_MIN_PROVEN_TAIL_RUNS = 2
_VR_OPT80_MIN_GAP_S = 20.0
_VR_OPT80_LOG_PROBE_MAX = 4
_VR_OPT80_ARTIFACT_LOG_READ_CAP = 4
_VR_OPT80_MIN_SAMPLED_OCCURRENCES = 6
_VR_OPT80_CLEAN_LOG_OUTCOMES = frozenset({
    "tail_without_log_gap",
    "tail_pause_was_advancing_or_pre_transfer",
    "tail_pause_was_after_the_transfer_completed",
})
_VR_OPT80_UNREADABLE_LOG_OUTCOMES = frozenset({
    "tail_run_log_unavailable",
    "tail_run_step_window_unreadable",
    "log_carries_no_parseable_timestamps",
    "log_lines_without_timestamps",
    "log_carries_no_progress_vocabulary",
    "progress_lines_all_outside_step_window",
    "quoted_progress_line_is_credential_shaped",
})
_VR_OPT80_RECEIVING_RE = re.compile(
    r"Receiving objects:\s*(\d+)%(?:\s*\((\d+/\d+)\))?", re.I)
_VR_OPT80_CREDENTIAL_RE = re.compile(
    r"(gh[pousr]_[A-Za-z0-9]{16,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|x-access-token:[^\s@]+"
    r"|://[^\s/@:]+:[^\s/@]+@)")


def _vr_percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    v = sorted(values)
    k = (len(v) - 1) * pct / 100.0
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def _vr_opt80_ts(value: object) -> "float | None":
    s = str(value or "").strip().replace("Z", "+00:00")
    if not s:
        return None
    try:
        import datetime as _d
        return _d.datetime.fromisoformat(s).timestamp()
    except (TypeError, ValueError):
        return None


def _opt80_checkout_stall_rederived(f: dict) -> list[str]:
    cs = _as_dict(f.get("checkout_stall"))
    problems: list[str] = []
    if cs.get("kind") != "opt80_checkout_tail_stall":
        return ["missing opt80_checkout_tail_stall evidence"]

    per_run = [r for r in _as_list(cs.get("per_run_checkout_s")) if isinstance(r, dict)]
    durs = [_num(r.get("checkout_s")) for r in per_run]
    if not per_run or any(d is None or d < 0 for d in durs):
        return ["per_run_checkout_s missing or carries a non-numeric duration"]
    vals = [float(d) for d in durs if d is not None]

    for key, want in (("tail_p95_multiple", _VR_OPT80_TAIL_P95_MULTIPLE),
                      ("tail_p95_abs_s", _VR_OPT80_TAIL_P95_ABS_S),
                      ("min_gap_s", _VR_OPT80_MIN_GAP_S),
                      ("min_tail_runs", float(_VR_OPT80_MIN_TAIL_RUNS)),
                      ("min_proven_tail_runs", float(_VR_OPT80_MIN_PROVEN_TAIL_RUNS)),
                      ("min_sampled_occurrences",
                       float(_VR_OPT80_MIN_SAMPLED_OCCURRENCES)),
                      ("log_probe_max", float(_VR_OPT80_LOG_PROBE_MAX))):
        got = _num(cs.get(key))
        if got is None or abs(got - want) > 0.011:
            problems.append(
                f"stamped {key} {cs.get(key)!r} != the {want} this verifier "
                "enforces - the claim was computed under a different bound")

    sampled = _num(cs.get("sampled_successful_run_count"))
    occurrences = _num(cs.get("occurrences"))
    if len(per_run) < _VR_OPT80_MIN_SAMPLED_OCCURRENCES:
        problems.append(
            f"{len(per_run)} sampled occurrence(s) is below the "
            f"{_VR_OPT80_MIN_SAMPLED_OCCURRENCES} a distribution needs to have a "
            "p95 at all")
    if occurrences is None or int(occurrences) != len(per_run):
        problems.append(
            f"occurrences {cs.get('occurrences')!r} != the {len(per_run)} stamped "
            "per-run measurement(s)")
    if sampled is None or sampled <= 0:
        problems.append(
            f"sampled_successful_run_count={cs.get('sampled_successful_run_count')!r}")
    elif len(per_run) > sampled:
        problems.append(
            f"{len(per_run)} per-run measurement(s) exceed the {sampled} sampled run(s)")

    job = str(cs.get("job") or "")
    affected = [str(j) for j in _as_list(f.get("affected_jobs")) if str(j)]
    if affected != [job] or not job:
        problems.append(
            f"affected_jobs {affected!r} do not match the credited job {job!r}")
    if not str(cs.get("checkout_step") or "").strip():
        problems.append("checkout_step missing - the measured step is unidentified")
    if not str(cs.get("checkout_step_source") or "").strip():
        problems.append("checkout_step_source missing - cannot tell an "
                        "`actions/checkout` step from a local composite that wraps one")
    if not str(cs.get("runner_label") or "").strip():
        problems.append("runner_label missing - a tail across runner classes is not a stall")

    p50 = round(_vr_percentile(vals, 50), 1)
    p95 = round(_vr_percentile(vals, 95), 1)
    mean = round(sum(vals) / len(vals), 1)
    for key, want in (("p50_s", p50), ("p95_s", p95), ("mean_s", mean),
                      ("max_s", round(max(vals), 1))):
        got = _num(cs.get(key))
        if got is None or abs(got - want) > 0.11:
            problems.append(f"{key} {cs.get(key)!r} != re-derived {want}")

    threshold = round(max(_VR_OPT80_TAIL_P95_MULTIPLE * p50,
                          p50 + _VR_OPT80_TAIL_P95_ABS_S), 1)
    got_thr = _num(cs.get("tail_threshold_s"))
    if got_thr is None or abs(got_thr - threshold) > 0.11:
        problems.append(
            f"tail_threshold_s {cs.get('tail_threshold_s')!r} != re-derived {threshold}")
    if p95 + 0.11 < threshold:
        problems.append(
            f"p95 {p95} does not clear the tail threshold {threshold} - this is a "
            "duration, not a tail")
    tail_ids = {r.get("job_id") for r in per_run
                if float(_num(r.get("checkout_s")) or 0.0) >= threshold - 0.11}
    claimed_tail = {j for j in _as_list(cs.get("tail_run_job_ids"))}
    if claimed_tail != tail_ids:
        problems.append(
            f"tail_run_job_ids {sorted(map(str, claimed_tail))!r} != re-derived "
            f"{sorted(map(str, tail_ids))!r}")
    if len(tail_ids) < _VR_OPT80_MIN_TAIL_RUNS:
        problems.append(
            f"{len(tail_ids)} tail run(s) is below the {_VR_OPT80_MIN_TAIL_RUNS} required")
    if len(tail_ids) > len(per_run):
        problems.append("more tail runs than sampled occurrences")

    proven = [p for p in _as_list(cs.get("proven_tail_runs")) if isinstance(p, dict)]
    if len(proven) < _VR_OPT80_MIN_PROVEN_TAIL_RUNS:
        problems.append(
            f"{len(proven)} log-proven pause(s) is below the "
            f"{_VR_OPT80_MIN_PROVEN_TAIL_RUNS} required - a tail with no proven "
            "stall is a duration with no cause attached")
    if len(proven) > len(tail_ids):
        problems.append("more log-proven runs than tail runs")
    gaps: list[float] = []
    for p in proven:
        pid = p.get("job_id")
        if pid not in tail_ids:
            problems.append(f"log-proven run {pid!r} is not one of the tail runs")
        before, after = _as_dict(p.get("before")), _as_dict(p.get("after"))
        t0, t1 = _vr_opt80_ts(before.get("ts")), _vr_opt80_ts(after.get("ts"))
        line_a = str(before.get("line") or "").strip()
        line_b = str(after.get("line") or "").strip()
        ma = _VR_OPT80_RECEIVING_RE.search(line_a)
        mb = _VR_OPT80_RECEIVING_RE.search(line_b)
        if not ma or not mb:
            problems.append(
                f"{pid}: a quoted line is not a `Receiving objects: N%` line - "
                "only the transfer phase standing still is a stall")
        elif ma.group(1) != mb.group(1):
            problems.append(
                f"{pid}: quoted lines report {ma.group(1)}% then {mb.group(1)}% - "
                "the transfer advanced across the pause, it did not stop")
        elif ma.group(2) != mb.group(2):
            problems.append(
                f"{pid}: quoted lines report objects {ma.group(2)} then "
                f"{mb.group(2)} - the transfer advanced across the pause, it did "
                "not stop")
        elif int(ma.group(1)) >= 100:
            problems.append(
                f"{pid}: quoted pause sits at 100% - the transfer had completed, "
                "so this is local pack processing a network timeout cannot touch")
        elif str(p.get("stalled_at_pct") or "") != ma.group(1):
            problems.append(
                f"{pid}: stalled_at_pct {p.get('stalled_at_pct')!r} != the "
                f"{ma.group(1)}% the quoted lines report")
        for side, line in (("before", line_a), ("after", line_b)):
            if line and _VR_OPT80_CREDENTIAL_RE.search(line):
                problems.append(
                    f"{pid}: the quoted `{side}` line carries a credential shape "
                    "and must never have reached the report")
        if t0 is None or t1 is None:
            problems.append(
                f"{pid}: pause is not bracketed by two parseable log timestamps")
            continue
        if not line_a or not line_b:
            problems.append(f"{pid}: pause is not bracketed by two quoted log lines")
        gap = round(t1 - t0, 1)
        gaps.append(gap)
        got_gap = _num(p.get("gap_s"))
        if got_gap is None or abs(got_gap - gap) > 0.11:
            problems.append(
                f"{pid}: gap_s {p.get('gap_s')!r} != {gap} re-derived from the "
                "quoted lines' own timestamps")
        elif gap + 0.11 < _VR_OPT80_MIN_GAP_S:
            problems.append(
                f"{pid}: {gap}s pause is below the {_VR_OPT80_MIN_GAP_S}s a stall requires")
    longest = _num(cs.get("tail_run_longest_pause_s"))
    if gaps:
        want_longest = round(max(gaps), 1)
        if longest is None or abs(longest - want_longest) > 0.11:
            problems.append(
                f"tail_run_longest_pause_s {cs.get('tail_run_longest_pause_s')!r} "
                f"!= the longest re-derived pause {want_longest}")
    elif longest is not None:
        problems.append(
            "tail_run_longest_pause_s is stamped with no proven pause to derive it from")

    tail_excess = round(mean - p50, 1)
    got_excess = _num(cs.get("tail_excess_s"))
    if got_excess is None or abs(got_excess - tail_excess) > 0.11:
        problems.append(
            f"tail_excess_s {cs.get('tail_excess_s')!r} != re-derived {tail_excess}")
    if tail_excess <= 0:
        problems.append("tail excess is not positive - nothing is credited")
    if tail_excess > p95 - p50 + 0.11:
        problems.append(
            f"tail excess {tail_excess} exceeds p95-p50 {round(p95 - p50, 1)} - the "
            "credited quantity must be the mean's inflation, never the full p95")

    monthly = _num(cs.get("monthly_volume"))
    eff = _num(cs.get("effective_monthly_volume"))
    if monthly is None or monthly <= 0:
        problems.append(f"monthly_volume={cs.get('monthly_volume')!r}")
    elif sampled and sampled > 0:
        want_eff = round(float(monthly) * min(len(per_run) / float(sampled), 1.0), 3)
        if eff is None or abs(eff - want_eff) > 0.011:
            problems.append(
                f"effective_monthly_volume {cs.get('effective_monthly_volume')!r} "
                f"!= {want_eff}")
    if eff is not None:
        expected_rm = round(tail_excess * float(eff) / 60.0, 1)
        rm = _num(f.get("runner_min_saving"))
        if rm is None or abs(rm - expected_rm) > 0.11:
            problems.append(f"runner_min_saving {rm!r} != re-derived {expected_rm}")
        inner_rm = _num(cs.get("runner_min_saving"))
        if inner_rm is None or abs(inner_rm - (rm if rm is not None else expected_rm)) > 0.11:
            problems.append(
                f"checkout_stall.runner_min_saving {cs.get('runner_min_saving')!r} "
                f"!= the finding's {rm!r}")

    logs_fetched = _num(cs.get("logs_fetched"))
    if logs_fetched is None or logs_fetched > _VR_OPT80_LOG_PROBE_MAX:
        problems.append(
            f"logs_fetched {cs.get('logs_fetched')!r} is unstated or exceeds the "
            f"probe cap {_VR_OPT80_LOG_PROBE_MAX} - the log fetch must stay bounded")
    elif logs_fetched > len(tail_ids):
        problems.append("more logs fetched than there were tail runs to fetch them for")

    cert = _as_dict(f.get("tier2_neutrality"))
    margin = _num(cert.get("margin_s"))
    if margin is None or abs(margin - tail_excess) > 0.11:
        problems.append(
            f"certificate margin_s {cert.get('margin_s')!r} != the tail excess {tail_excess}")
    return problems


_VR_OPT80_TAIL_MARKER_RE = re.compile(r"<!-- opt80-tail:([^ ]+) -->")
_VR_OPT80_TAIL_PHRASE_RE = re.compile(
    r"one run in (\d+) (spends about|loses about|loses up to) (\d+)s "
    r"(?:longer on checkout, and that run's log shows the fetch stalling"
    r"|on checkout to a stalled fetch)")
_VR_OPT80_TAIL_WORDING = "spends about"
_VR_OPT80_TAIL_SCAN_RE = re.compile(
    r"one run in (\d+)\b[^\n]{0,80}?\b(\d+)\s*s(?:ec(?:onds?)?)?\b[^\n]{0,80}?checkout",
    re.IGNORECASE)


def _vr_opt80_job_rendered_as_pole(f: dict, report: str, data: dict | None = None) -> bool:
    return any(_vr_opt80_pole_is_own(f, wf, check, data)
               for wf, check, _body in _pole_header_sections(report))


def _vr_opt80_pole_is_own(f: dict, wf: str, check: str, data: dict | None = None) -> bool:
    jobs = {_cmp_name(str(j)) for j in _as_list(f.get("affected_jobs")) if str(j)}
    wf_f = str(f.get("workflow_file") or "").rsplit("/", 1)[-1]
    if wf_f and wf and wf != wf_f:
        return False
    c = _cmp_name(check)
    mapped = []
    for p in _as_list(_as_dict(_as_dict(data).get("pr_critical_path")).get("poles")):
        if (isinstance(p, dict) and p.get("check") and p.get("job")
                and _cmp_name(str(p["check"])) == c):
            p_wf = str(p.get("workflow_file") or "").rsplit("/", 1)[-1]
            if not (wf_f and p_wf and p_wf != wf_f):
                mapped.append(_cmp_name(str(p["job"])))
    if mapped:
        return any(job in jobs for job in mapped)
    return c in jobs or (" / " in c and c.split(" / ", 1)[1] in jobs)


_VR_OPT80_TAILS_HEADING = "Checkout stall tails"
_VR_OPT80_HEADING_RE = re.compile(r"(?m)^##\s.*$")


def _vr_opt80_enclosing(report: str, pos: int) -> "tuple[str, str]":
    contents = report.find("## 📋 Contents")
    heads = list(_VR_OPT80_HEADING_RE.finditer(report, 0, pos))
    if (contents != -1 and pos < contents) or not heads:
        return "head", "the headline / Bottom line (above the Contents)"
    h = heads[-1].group(0)
    if "Long pole" in h:
        return "pole", h
    if _VR_OPT80_TAILS_HEADING in h:
        return "tails", h
    if "Runner saving" in h or "Runner-minute reductions" in h:
        return "tier2", "the runner-minute section"
    return "other", h


def _vr_opt80_marker_placed(f: dict, report: str, pos: int,
                            data: dict | None = None) -> "str | None":
    kind, label = _vr_opt80_enclosing(report, pos)
    if kind == "tails":
        return None
    if kind == "pole":
        poles = _pole_header_sections(label)
        if poles and _vr_opt80_pole_is_own(f, poles[0][0], poles[0][1], data):
            return None
        return f"another job's Long pole section ({label.strip()!r})"
    return label if kind != "other" else f"the {label.strip()!r} section"


def _vr_opt80_slowest_job_can_be_a_pole(f: dict, report: str, data: dict) -> bool:
    wf_path = str(f.get("workflow_file") or "")
    events = {str(e) for e in _as_list(_as_dict(data.get("events_by_wf")).get(wf_path)) if str(e)}
    if not events:
        events = {str(e) for e in _as_list(_as_dict(_as_dict(
            data.get("per_workflow_timing")).get(wf_path)).get("events")) if str(e)}
    if events and not events & _VR_PR_VOLUME_EVENTS:
        return False
    wf_f = wf_path.rsplit("/", 1)[-1]
    return any(not wf_f or not wf or wf == wf_f
               for wf, _check, _body in _pole_header_sections(report))


def _vr_opt80_tail_rendered_off_pole(f: dict, report: str) -> bool:
    if "tail_axis" not in _as_dict(f.get("checkout_stall")):
        return False
    pos = report.find(f"<!-- opt80-tail:{f.get('id')} -->")
    return pos != -1 and _vr_opt80_enclosing(report, pos)[0] == "tails"


def _vr_opt80_tail_axis_expected(cs: dict) -> "tuple[dict | None, list[str]]":
    per_run = [r for r in _as_list(cs.get("per_run_checkout_s")) if isinstance(r, dict)]
    durs = {r.get("job_id"): _num(r.get("checkout_s")) for r in per_run}
    vals = [float(d) for d in durs.values() if d is not None]
    if not per_run or len(vals) != len(per_run):
        return None, ["per_run_checkout_s is missing or carries a non-numeric duration"]
    p50 = round(_vr_percentile(vals, 50), 1)
    threshold = round(max(_VR_OPT80_TAIL_P95_MULTIPLE * p50,
                          p50 + _VR_OPT80_TAIL_P95_ABS_S), 1)
    slow = [r.get("job_id") for r in per_run
            if float(durs[r.get("job_id")]) >= threshold]
    raw_probed = cs.get("log_probed_job_ids")
    probed = _as_list(raw_probed)
    fetched_problems: list[str] = []
    if not isinstance(raw_probed, list):
        fetched_problems.append(
            "log_probed_job_ids is missing, so which logs were fetched is unstated")
    elif (len(set(map(str, probed))) != len(probed)
          or not set(map(str, probed)) <= set(map(str, slow))):
        fetched_problems.append(
            "log_probed_job_ids are not distinct slow runs - a fetched log is "
            "fetched for a slow run only")
    elif _num(cs.get("logs_fetched")) != len(probed):
        fetched_problems.append(
            f"logs_fetched {cs.get('logs_fetched')!r} != the {len(probed)} "
            "log_probed_job_ids")
    for p in _as_list(cs.get("proven_tail_runs")):
        if isinstance(p, dict) and str(p.get("job_id")) not in set(map(str, probed)):
            fetched_problems.append(
                f"proof for {p.get('job_id')!r} is not one of the logs fetched")
    raw_outcomes = cs.get("log_probe_outcomes")
    outcomes = [o for o in _as_list(raw_outcomes) if isinstance(o, dict)]
    known = ({"proven"} | _VR_OPT80_CLEAN_LOG_OUTCOMES
             | _VR_OPT80_UNREADABLE_LOG_OUTCOMES)
    if not isinstance(raw_outcomes, list) or len(outcomes) != len(raw_outcomes):
        fetched_problems.append(
            "log_probe_outcomes is missing, so which fetched logs were read and "
            "clean is unstated")
    elif sorted(str(o.get("job_id")) for o in outcomes) != sorted(map(str, probed)):
        fetched_problems.append(
            "log_probe_outcomes do not name exactly the log_probed_job_ids")
    elif any(str(o.get("outcome")) not in known for o in outcomes):
        fetched_problems.append(
            "log_probe_outcomes carry an outcome that is neither proven, clean "
            "nor unreadable")
    elif ({str(o.get("job_id")) for o in outcomes if o.get("outcome") == "proven"}
          != {str(p.get("job_id")) for p in _as_list(cs.get("proven_tail_runs"))
              if isinstance(p, dict)}):
        fetched_problems.append(
            "log_probe_outcomes' proven logs are not the proven_tail_runs")
    if fetched_problems:
        return None, fetched_problems
    clean = sum(1 for o in outcomes
                if str(o.get("outcome")) in _VR_OPT80_CLEAN_LOG_OUTCOMES)
    probed_set = set(map(str, probed))
    proven_s: list[float] = []
    seen: set = set()
    for p in _as_list(cs.get("proven_tail_runs")):
        if not isinstance(p, dict):
            continue
        jid = p.get("job_id")
        d = durs.get(jid)
        if (jid in seen or d is None or d < threshold - 0.11
                or str(jid) not in probed_set):
            continue
        before, after = _as_dict(p.get("before")), _as_dict(p.get("after"))
        ma = _VR_OPT80_RECEIVING_RE.search(str(before.get("line") or ""))
        mb = _VR_OPT80_RECEIVING_RE.search(str(after.get("line") or ""))
        t0, t1 = _vr_opt80_ts(before.get("ts")), _vr_opt80_ts(after.get("ts"))
        if (not ma or not mb or ma.groups() != mb.groups()
                or int(ma.group(1)) >= 100 or t0 is None or t1 is None
                or round(t1 - t0, 1) + 0.11 < _VR_OPT80_MIN_GAP_S):
            continue
        seen.add(jid)
        proven_s.append(float(d))
    if not proven_s:
        return None, ["no tail run's log proves a stall, so there is no tail to state"]
    n, k = len(per_run), len(proven_s)
    m, logs_read = len(slow), len(probed)
    clean += sum(1 for o in outcomes if o.get("outcome") == "proven") - k
    counted = m - clean
    tail_p50 = round(_vr_percentile(proven_s, 50), 1)
    return {"sampled_runs": n, "slow_runs": m, "logs_read": logs_read,
            "tail_runs": k, "logs_clean": clean,
            "logs_unreadable": logs_read - k - clean, "counted_runs": counted,
            "one_in_n": int(round(n / counted)),
            "typical_checkout_p50_s": p50, "tail_checkout_p50_s": tail_p50,
            "tail_loss_s": round(tail_p50 - p50, 1)}, []


def _opt80_tail_axis_rederived(f: dict) -> list[str]:
    cs = _as_dict(f.get("checkout_stall"))
    if "tail_axis" not in cs:
        return []
    axis = cs.get("tail_axis")
    if not isinstance(axis, dict):
        return [f"tail_axis is {type(axis).__name__}, not a block"]
    problems: list[str] = []
    if cs.get("on_critical_path") is not True or axis.get("on_critical_path") is not True:
        problems.append(
            f"a tail axis is stamped on a finding whose on_critical_path is "
            f"{cs.get('on_critical_path')!r} - a stall off the merge wait has no "
            "tail line to state")
    if _num(f.get("wall_clock_p50_s")) != 0:
        problems.append(
            f"wall_clock_p50_s={f.get('wall_clock_p50_s')!r} - the tail is never a "
            "p50 quantity, so an OPT80 finding credits no wall-clock")
    want, why = _vr_opt80_tail_axis_expected(cs)
    if want is None:
        return problems + why
    for key, val in want.items():
        got = _num(axis.get(key))
        tol = 0.11 if key.endswith("_s") else 0.0
        if got is None or abs(got - float(val)) > tol:
            problems.append(f"tail_axis.{key} {axis.get(key)!r} != re-derived {val}")
    if want["tail_loss_s"] <= 0:
        problems.append("the proven tail runs' checkout is not above the typical one")
    return problems


def _vr_opt80_workflow_prefixes(wf_path: str, workflow_names: object) -> set:
    name = " ".join(str(_as_dict(workflow_names).get(wf_path) or "").split())
    if name:
        return {name}
    return {p for p in (str(wf_path), str(wf_path).rsplit("/", 1)[-1]) if p}


def _vr_opt80_check_names_job(check: str, job_key: str, node: dict,
                              wf_prefixes: "set | None" = None) -> bool:
    c = " ".join(str(check).split())
    name = " ".join(str(node.get("name") or job_key).split())
    pat = ".+?".join(re.escape(x) for x in re.split(r"\$\{\{.*?\}\}", name))
    if node.get("matrix"):
        pat += r"(?: \(.+\))?"
    cands = {c} | {c[len(p) + 3:] for p in (wf_prefixes or set())
                   if c.startswith(p + " / ")}
    for cand in cands:
        if cand == job_key or re.fullmatch(pat, cand):
            return True
        if node.get("reusable") and cand.startswith(name + " / "):
            return True
    return False


def _vr_opt80_merge_gating_problems(f: dict, data: dict) -> list[str]:
    cs = _as_dict(f.get("checkout_stall"))
    mg = _as_dict(_as_dict(cs.get("tail_axis")).get("merge_gating"))
    wf = str(f.get("workflow_file") or "")
    if not mg:
        return ["the tail axis names no required check its job gates - the merge "
                "wait is not shown to include this job"]
    if data.get("required_checks_complete") is not True:
        return ["the required-check read was not complete, so no job is shown to "
                "be on the merge-gating path"]
    if _vr_required_reachability_unresolved(data):
        return ["a required status is published by this repo's own workflow and "
                "names no job, so which jobs the merge waits on is unknown"]
    req = {str(r) for r in _as_list(data.get("required_checks"))}
    rc, rj, jk = (str(mg.get("required_check") or ""), str(mg.get("required_job") or ""),
                  str(mg.get("job_key") or ""))
    jobs = _as_dict(_as_dict(data.get("workflow_job_graph")).get(wf))
    problems: list[str] = []
    if rc not in req:
        problems.append(f"merge_gating names {rc!r}, which is not a required check")
    names = data.get("workflow_names")
    graph = _as_dict(data.get("workflow_job_graph"))
    if rj not in jobs or not _vr_opt80_check_names_job(
            rc, rj, _as_dict(jobs.get(rj)), _vr_opt80_workflow_prefixes(wf, names)):
        problems.append(f"merge_gating's required check {rc!r} is not job {rj!r} of {wf!r}")
    else:
        hits = [(str(w), str(k)) for w, wjobs in graph.items()
                for k, n in _as_dict(wjobs).items()
                if _vr_opt80_check_names_job(rc, str(k), _as_dict(n),
                                             _vr_opt80_workflow_prefixes(str(w), names))]
        if len(hits) > 1:
            problems.append(
                f"merge_gating's required check {rc!r} is ambiguous - it names "
                f"{len(hits)} jobs, so which one the merge waits on is unknown")
    job = str(cs.get("job") or "")
    node = _as_dict(jobs.get(jk))
    if jk not in jobs or " ".join(str(node.get("name") or jk).split()) != job:
        problems.append(f"merge_gating's job {jk!r} is not the finding's job {job!r}")
    closure, stack = {rj}, [rj]
    while stack:
        for dep in _as_list(_as_dict(jobs.get(stack.pop())).get("needs")):
            if str(dep) in jobs and str(dep) not in closure:
                closure.add(str(dep))
                stack.append(str(dep))
    if jk not in closure:
        problems.append(f"{jk!r} is neither the required job {rj!r} nor needed by it")
    want_basis = "required" if jk == rj else "needed_by_required"
    if str(mg.get("basis") or "") != want_basis:
        problems.append(f"merge_gating basis {mg.get('basis')!r} != {want_basis!r}")
    return problems


def _opt80_tail_axis_eligible(f: dict, data: dict) -> list[str]:
    cs = _as_dict(f.get("checkout_stall"))
    if "tail_axis" not in cs:
        return []
    wf = str(f.get("workflow_file") or "")
    job = str(cs.get("job") or (_as_list(f.get("affected_jobs")) or [""])[0])
    crit = _as_dict(_as_dict(data.get("per_workflow_timing")).get(wf))
    problems: list[str] = []
    if wf not in {str(w) for w in _as_list(data.get("declared_pr_workflows"))}:
        problems.append(
            f"a tail axis is stamped on {wf!r}, which does not declare a pull-request "
            "trigger - nothing waits on it to merge")
    scope = str(crit.get("event_scope") or "")
    if scope not in _VR_DEVELOPER_EVENTS:
        problems.append(
            f"a tail axis is stamped on {wf!r}, whose timing was not taken from pull "
            f"request runs (event_scope {scope or 'unstated'!r}) - its slowest job and "
            "checkout durations are not what a pull request waits on")
    if str(crit.get("long_pole_job") or "") != job:
        problems.append(
            f"a tail axis is stamped on {job!r}, which is not {wf!r}'s slowest job "
            f"({crit.get('long_pole_job')!r})")
    problems.extend(_vr_opt80_merge_gating_problems(f, data))
    return problems


def check_opt80_tail_lines(report: str, findings_path: Path | None) -> Check:
    name = "OPT80 tail lines re-derive and pair with their stamped blocks"
    data, err = _load_findings_doc(findings_path)
    if err:
        return Check(name, True, err, skipped=True)
    tails = [f for f in _as_list(_as_dict(data).get("findings"))
             if isinstance(f, dict) and str(f.get("pattern") or "") == "OPT80"
             and "tail_axis" in _as_dict(f.get("checkout_stall"))]
    marker_hits = list(_VR_OPT80_TAIL_MARKER_RE.finditer(report))
    marks = [(m.group(1), m.end()) for m in marker_hits]
    phrases: list[tuple[int, str | None, int, str, int]] = []
    for m in _VR_OPT80_TAIL_SCAN_RE.finditer(report):
        canon = _VR_OPT80_TAIL_PHRASE_RE.match(report, m.start())
        phrases.append((int(m.group(1)), canon.group(2) if canon else None,
                        int(m.group(2)), m.group(0), m.start()))
    if not tails:
        if marks or phrases:
            return Check(name, False,
                         "the report renders an OPT80 tail line but no finding stamps "
                         "a tail axis")
        return Check(name, True, "no OPT80 tail axis stamped")
    bad: list[str] = []
    by_id = {str(f.get("id") or ""): f for f in tails}
    spans: list[tuple[int, int]] = []
    for m in marker_hits:
        rest = report[m.end():]
        start = m.end() + len(rest) - len(rest.lstrip("\n"))
        spans.append((start, start + len(report[start:].split("\n", 1)[0])))
        f = by_id.get(m.group(1))
        where = _vr_opt80_marker_placed(f, report, m.start(), _as_dict(data)) if f else None
        if where:
            bad.append(f"{m.group(1)}: its tail line sits in {where} - it belongs in its "
                       "own job's Long pole section or the Checkout stall tails section, "
                       "never headlined or in a runner-minute card")
    for fid in by_id:
        body = _tier2_body_for_marker(report, fid)
        at = report.find(body) if body else -1
        if at != -1:
            spans.append((at, at + len(body)))
    spans += [m.span() for m in re.finditer(
        r"<summary><strong>OPT80 - .*?^</details>", report, re.S | re.M)]
    for *_rest, said, pos in phrases:
        if not any(a <= pos < b for a, b in spans):
            bad.append(f"a tail sentence {said!r} sits off its marked line, in "
                       f"{_vr_opt80_enclosing(report, pos)[1]} - it belongs on its "
                       "marked line (or inside the same finding's runner-saving "
                       "card), never headlined or summed")
    allowed: set[tuple[int, int]] = set()
    want_ids = {str(f.get("id") or "") for f in tails}
    for i in sorted({i for i, _ in marks} - want_ids):
        bad.append(f"the report renders a tail line for {i!r}, which stamps no tail axis")
    for f in tails:
        fid = str(f.get("id") or "?")
        bad.extend(f"{fid}: {msg}" for msg in _opt80_tail_axis_rederived(f))
        bad.extend(f"{fid}: {msg}" for msg in _opt80_tail_axis_eligible(f, _as_dict(data)))
        want, _why = _vr_opt80_tail_axis_expected(_as_dict(f.get("checkout_stall")))
        if want is None:
            continue
        sentence = (f"one run in {want['one_in_n']} spends about "
                    f"{want['tail_loss_s']:.0f}s longer on checkout, and that run's "
                    "log shows the fetch stalling")
        allowed.add((int(want["one_in_n"]), int(f"{want['tail_loss_s']:.0f}")))
        hits = [end for i, end in marks if i == fid]
        if len(hits) != 1:
            bad.append(f"{fid}: its tail line is rendered {len(hits)} time(s), not once")
            continue
        line = report[hits[0]:].lstrip("\n").split("\n", 1)[0]
        if sentence not in _strip_render_artifacts(line) and sentence not in line:
            bad.append(f"{fid}: the line after its marker does not state the "
                       f"re-derived {sentence!r}")
    for n, word, x, said, _pos in phrases:
        if word != _VR_OPT80_TAIL_WORDING:
            bad.append(f"the report says {said!r}, which is not the canonical tail "
                       "sentence (legacy or variant wording) - X is the median proven "
                       "run's whole checkout excess - not an upper bound, and not all "
                       "of it the proven pause; it must say 'spends about X s longer "
                       "on checkout, and that run's log shows the fetch stalling'")
        elif (n, x) not in allowed:
            bad.append(f"the report says 'one run in {n} spends about {x}s longer on "
                       "checkout', which no stamped tail axis re-derives to")
    return Check(name, not bad,
                 f"{len(tails)} tail line(s) re-derived and paired"
                 if not bad else "; ".join(bad[:6]))


_VR_OPT80_TAIL_WITHHELD_SENTENCES = {
    "not_on_pull_requests":
        "`{job}` is this workflow's slowest job; the stall is measured (longest "
        "pause {pause}s), but this workflow is not shown to run on pull requests, "
        "so no merge-wait claim is made.",
    "all_events_timing":
        "`{job}` is this workflow's slowest job; the stall is measured on "
        "all-events timing (longest pause {pause}s), with no pull-request sample, "
        "so no tail line is printed.",
    "merge_gating_unknown":
        "`{job}` is this workflow's slowest job; the stall is measured (longest "
        "pause {pause}s), but whether this job gates a merge could not be read "
        "from branch protection, so no tail line is printed.",
    "not_merge_gating":
        "`{job}` is this workflow's slowest job; the stall is measured (longest "
        "pause {pause}s), but the merge does not wait on this job, so no "
        "merge-wait claim is made.",
    "tail_not_derivable":
        "`{job}` is this workflow's slowest job; the stall is measured (longest "
        "pause {pause}s), but the proven runs yield no tail figure, so no tail "
        "line is printed.",
}
_VR_OPT80_MERGE_WAIT_CLAIM_RE = re.compile(
    r"\b(?:effect on|sits on|is on|lands on|reaches) (?:the |a |that run's )?merge wait",
    re.IGNORECASE)
_VR_OPT80_SLOWEST_JOB = "is this workflow's slowest job"


def _vr_required_reachability_unresolved(data: dict) -> bool:
    pubs = _as_dict(data.get("workflow_status_publishers"))
    posted = {str(s).strip() for p in pubs.values() if isinstance(p, dict)
              for k in ("contexts", "names") for s in _as_list(p.get(k))}
    if not posted:
        return False
    graph = _as_dict(data.get("workflow_job_graph"))
    names = data.get("workflow_names")
    for r in {str(x) for x in _as_list(data.get("required_checks"))}:
        if r.strip() not in posted:
            continue
        if not any(_vr_opt80_check_names_job(r, str(k), _as_dict(n),
                                             _vr_opt80_workflow_prefixes(str(w), names))
                   for w, wjobs in graph.items() for k, n in _as_dict(wjobs).items()):
            return True
    return False


def _vr_opt80_tail_withheld_expected(f: dict, data: dict) -> "set[str] | None":
    wf = str(f.get("workflow_file") or "")
    declared = data.get("declared_pr_workflows")
    if not isinstance(declared, list):
        return None
    if wf not in {str(w) for w in declared}:
        return {"not_on_pull_requests"}
    crit = _as_dict(_as_dict(data.get("per_workflow_timing")).get(wf))
    if str(crit.get("event_scope") or "") == "all-events":
        return {"all_events_timing"}
    if not (data.get("required_checks_complete") is True
            and _as_list(data.get("required_checks"))
            and _as_dict(_as_dict(data.get("workflow_job_graph")).get(wf))):
        return {"merge_gating_unknown"}
    if _vr_required_reachability_unresolved(data):
        return {"merge_gating_unknown"}
    graph = _as_dict(data.get("workflow_job_graph"))
    for required in _as_list(data.get("required_checks")):
        hits = [(str(w), str(k)) for w, jobs in graph.items()
                for k, node in _as_dict(jobs).items()
                if _vr_opt80_check_names_job(str(required), str(k), _as_dict(node),
                    _vr_opt80_workflow_prefixes(str(w), data.get("workflow_names")))]
        if len(hits) > 1 and any(w == wf for w, _ in hits):
            return {"merge_gating_unknown"}
    return {"not_merge_gating", "tail_not_derivable"}


def _vr_opt80_tail_withheld_problems(f: dict, data: dict) -> list[str]:
    cs = _as_dict(f.get("checkout_stall"))
    ev = str(f.get("evidence") or "")
    reason = cs.get("tail_axis_withheld_reason")
    if "tail_axis" in cs:
        return ([f"stamps a tail axis AND tail_axis_withheld_reason {reason!r}"]
                if reason is not None else [])
    problems: list[str] = []
    claim = _VR_OPT80_MERGE_WAIT_CLAIM_RE.search(ev)
    if claim:
        problems.append(
            f"claims a merge wait ({claim.group(0)!r}) with no tail axis "
            f"(withheld reason {reason!r}) - the merge is not shown to wait on "
            "this job")
    if reason is None:
        if _VR_OPT80_SLOWEST_JOB in ev:
            problems.append("renders a slowest-job sentence but stamps no "
                            "tail_axis_withheld_reason to pair it with")
        return problems
    if cs.get("on_critical_path") is not True:
        problems.append(f"stamps tail_axis_withheld_reason {reason!r} on a job "
                        "that is not its workflow's slowest")
    tmpl = _VR_OPT80_TAIL_WITHHELD_SENTENCES.get(str(reason))
    if tmpl is None:
        return problems + [f"tail_axis_withheld_reason {reason!r} is not a known reason"]
    pause = _num(cs.get("tail_run_longest_pause_s"))
    sentence = tmpl.format(job=str(cs.get("job") or ""),
                           pause=f"{float(pause or 0):.0f}")
    if sentence not in ev:
        problems.append(f"withheld reason {reason!r} but the evidence does not "
                        f"render its sentence {sentence!r}")
    allowed = _vr_opt80_tail_withheld_expected(f, data)
    if allowed is not None and reason not in allowed:
        problems.append(f"withheld reason {reason!r}, but the stamped facts give "
                        f"{' or '.join(sorted(allowed))}")
    return problems


def check_opt80_tail_withheld_reasons(report: str, findings_path: Path | None) -> Check:
    name = "OPT80 slowest-job sentence pairs with its withheld reason"
    data, err = _load_findings_doc(findings_path)
    if err:
        return Check(name, True, err, skipped=True)
    bad: list[str] = []
    if "effect on the merge wait is measured" in report:
        bad.append("the report still says \"the stall's effect on the merge wait is "
                   "measured\" - no stamped fact supports a merge-wait claim there")
    n = 0
    for f in _as_list(_as_dict(data).get("findings")):
        if not (isinstance(f, dict) and str(f.get("pattern") or "") == "OPT80"):
            continue
        n += 1
        bad.extend(f"{f.get('id') or '?'}: {p}"
                   for p in _vr_opt80_tail_withheld_problems(f, _as_dict(data)))
    return Check(name, not bad,
                 f"{n} OPT80 finding(s) checked" if not bad else "; ".join(bad[:6]))


def _opt65_suppressions_are_accounted_for(data: dict) -> list[str]:
    out: list[str] = []
    dropped = [d for d in _as_list(data.get("superseded_findings"))
               if isinstance(d, dict)]
    if not dropped:
        return out
    surviving: dict[str, set[str]] = {}
    for f in _as_list(data.get("findings")):
        if isinstance(f, dict) and str(f.get("pattern") or "") == "OPT77":
            surviving.setdefault(str(f.get("workflow_file") or ""), set()).add(
                str(f.get("id") or ""))
    for d in dropped:
        wf = str(d.get("workflow_file") or "")
        by = {str(x) for x in _as_list(d.get("superseded_by")) if str(x)}
        if not by:
            out.append(f"{d.get('id')!r}: suppressed without naming what superseded it")
        elif not (by & surviving.get(wf, set())):
            out.append(
                f"{d.get('id')!r}: suppressed by {sorted(by)!r} in {wf!r}, but no "
                "such OPT77 consolidation survives in that workflow")
    return out


def _tier2_skip_or_data(findings_path: Path | None, name: str,
                        report: str | None = None) -> tuple[Check | None, dict]:
    data, err = _load_findings_doc(findings_path)
    if err:
        return Check(name, True, err, skipped=True), {}
    markers = _tier2_markers(report or "")
    if not _has_tier2_stamp_surface(data):
        if markers:
            return Check(
                name, False,
                "rendered Tier-2 R-rows but findings JSON has no per-finding "
                "Tier-2 stamp surface; fail closed instead of compat SKIP"), data
        if _has_tier2_top_level_surface(data) and _has_positive_runner_min_candidate(data):
            return Check(
                name, False,
                "findings JSON has Tier-2 top-level stamps plus runner-minute findings "
                "but no per-finding Tier-2 stamp surface; fail closed instead of compat SKIP"), data
        return Check(name, True, "findings JSON has no Tier-2 stamps; compat SKIP", skipped=True), {}
    return None, data


def check_tier2_neutrality_derived(report: str, findings_path: Path | None,
                                   report_path: Path | None) -> Check:
    name = "Tier-2 R-rows carry re-derived wall-clock-neutral certificates"
    early, data = _tier2_skip_or_data(findings_path, name, report)
    if early:
        return early
    ranked = _tier2_ranked(data)
    visible = ranked[:_VR_TIER2_CAP]
    expected = {_tier2_id(f, i): f for i, f in enumerate(visible, 1)}
    markers = _tier2_markers(report)
    dupes = _tier2_duplicate_marker_ids(markers)
    if dupes:
        return Check(name, False, f"duplicate Tier-2 marker id(s): {dupes}")
    rendered = {fid: pat for fid, pat in markers}
    if not ranked and not rendered:
        return Check(name, True, "Tier-2 stamps present but no measured+certified finding to promote",
                     skipped=True)
    if set(rendered) != set(expected):
        return Check(name, False,
                     f"rendered R-row ids {sorted(rendered)} do not match visible eligible ids "
                     f"{sorted(expected)} (cap {_VR_TIER2_CAP}; total eligible {len(ranked)})")
    manifest = _load_claims(report_path)
    cert_claims = []
    if manifest and "runner_minutes" in _as_list(manifest.get("families_migrated")):
        cert_claims = [c for c in _as_list(manifest.get("claims"))
                       if isinstance(c, dict) and c.get("kind") == "tier2_neutrality_line"]
    claim_by_subject = {str(c.get("subject")): c for c in cert_claims}
    rendered_poles = {(_wf_base(wf), _cmp_name(check))
                      for wf, check, _body in _pole_header_sections(report)}
    bad: list[str] = []
    for idx, f in enumerate(ranked, 1):
        fid = _tier2_id(f, idx)
        visible_row = fid in expected
        cert = _as_dict(f.get("tier2_neutrality"))
        proof = str(cert.get("proof") or "")
        wc = f.get("wall_clock_p50_s")
        if wc not in (0, 0.0, None):
            bad.append(f"{fid}: wall_clock_p50_s={wc!r}")
        jobs = {_cmp_name(str(j)) for j in _as_list(f.get("affected_jobs")) if str(j)}
        whole_workflow_opt77 = (
            str(f.get("pattern") or "") == "OPT77"
            and _as_dict(f.get("setup_consolidation")).get(
                "group_is_the_whole_workflow") is True)
        unchained_below_long_pole = (
            proof == _VR_OPT79_PROOF_BELOW_LONG_POLE
            and str(f.get("pattern") or "") == "OPT79"
            and _vr_opt79_below_long_pole_off_merge_gate(f, data))
        wf_key = _wf_base(str(f.get("workflow_file") or ""))
        on_pole = bool({(wf_key, j) for j in jobs} & rendered_poles)
        if (rendered_poles and on_pole
                and proof != "checkout_tail_excess" and not whole_workflow_opt77
                and not unchained_below_long_pole):
            bad.append(f"{fid}: affected job is also rendered as a Long pole")
        if proof == "below_cluster_floor":
            got = _num(cert.get("margin_s"))
            if str(f.get("pattern") or "") == "OPT65":
                want, opt65_bad = _opt65_rounding_rederived(f, data)
                bad.extend(f"{fid}: {msg}" for msg in opt65_bad)
            elif str(f.get("pattern") or "") == "OPT79":
                want, opt79_bad = _opt79_net_negative_cache_rederived(f, data)
                bad.extend(f"{fid}: {msg}" for msg in opt79_bad)
            elif str(f.get("pattern") or "") == "OPT77":
                want, opt77_bad = _opt77_consolidation_rederived(f, data)
                bad.extend(f"{fid}: {msg}" for msg in opt77_bad)
            else:
                want = _below_floor_margin(f, data)
            if got is None or want is None or abs(got - want) > 0.11:
                bad.append(f"{fid}: below-floor margin {got!r} != re-derived {want!r}")
        elif proof == _VR_OPT79_PROOF_BELOW_LONG_POLE:
            bad.extend(f"{fid}: {msg}"
                       for msg in _tier2_below_long_pole_problems(f, data))
        elif proof == "post_completion_waste":
            if str(f.get("pattern") or "") not in {"OPT35", "OPT46", "OPT57", "OPT64"}:
                bad.append(
                    f"{fid}: unsupported post_completion_waste pattern "
                    f"{str(f.get('pattern') or '')!r} - add detector-specific "
                    "corroboration in _post_completion_waste_corroborated")
            elif str(f.get("pattern") or "") == "OPT57":
                opt57_bad = _opt57_timeout_rederived(f)
                if opt57_bad:
                    bad.extend(f"{fid}: {msg}" for msg in opt57_bad)
                elif not _post_completion_waste_corroborated(f):
                    bad.append(f"{fid}: post_completion_waste lacks stamped post-completion evidence")
            elif not _post_completion_waste_corroborated(f):
                bad.append(f"{fid}: post_completion_waste lacks stamped post-completion evidence")
        elif proof == "checkout_tail_excess":
            if str(f.get("pattern") or "") != "OPT80":
                bad.append(f"{fid}: checkout_tail_excess is OPT80's certificate, "
                           f"claimed by {str(f.get('pattern') or '')!r}")
            else:
                bad.extend(f"{fid}: {msg}"
                           for msg in _opt80_checkout_stall_rederived(f))
                claimed = _as_dict(f.get("checkout_stall")).get("on_critical_path")
                cs_job = str(_as_dict(f.get("checkout_stall")).get("job") or "")
                slowest = str(_as_dict(_as_dict(data.get("per_workflow_timing")).get(
                    str(f.get("workflow_file") or ""))).get("long_pole_job") or "")
                if claimed is not (bool(cs_job) and slowest == cs_job):
                    bad.append(
                        f"{fid}: on_critical_path={claimed!r}, but per_workflow_timing "
                        f"names {slowest or None!r} as this workflow's slowest job "
                        f"and the finding's job is {cs_job or None!r}")
                if rendered_poles:
                    on_pole = _vr_opt80_job_rendered_as_pole(f, report, data)
                    if (bool(claimed) and not on_pole
                            and not _vr_opt80_tail_rendered_off_pole(f, report)
                            and _vr_opt80_slowest_job_can_be_a_pole(f, report, data)):
                        bad.append(
                            f"{fid}: on_critical_path={claimed!r} but the job is "
                            "not rendered as a Long pole")
        elif proof == "non_pr_event":
            if not _non_pr_event_corroborated(f, data):
                bad.append(f"{fid}: non_pr_event lacks stamped event-subset evidence")
        else:
            bad.append(f"{fid}: unsupported proof {proof!r}")
        if visible_row:
            body = _tier2_body_for_marker(report, fid)
            if f"## 🟢 Runner saving {idx}: " not in body:
                bad.append(f"{fid}: rendered row lacks its '## 🟢 Runner saving "
                           f"{idx}:' header at re-derived rank {idx}")
            if "machine-derived proof" not in body:
                bad.append(f"{fid}: rendered row lacks the neutrality proof line")
            claim = claim_by_subject.get(fid)
            if not claim:
                bad.append(f"{fid}: missing tier2_neutrality_line claim")
            elif str(claim.get("rendered") or "") not in body:
                bad.append(f"{fid}: neutrality claim not bound to its R-row")
    bad.extend(_opt65_suppressions_are_accounted_for(data))
    return Check(name, not bad, f"{len(ranked)} Tier-2 certificate(s) re-derived "
                 f"({len(expected)} visible R-row(s))" if not bad
                 else "; ".join(bad[:6]))


def check_opt79_uncredited_rows_rederived(report: str,
                                          findings_path: Path | None) -> Check:
    name = "uncredited net-negative caches re-derive from their own runs"
    data, err = _load_findings_doc(findings_path)
    if err:
        return Check(name, True, err, skipped=True)
    rows = _as_list(_as_dict(data).get(_VR_OPT79_UNCREDITED_DOC_KEY))
    rendered = _VR_OPT79_UNCREDITED_HEADER_RE.search(_strip_render_artifacts(report))
    if not rows:
        if rendered:
            return Check(name, False, "the report lists caches measured "
                         "net-negative, but the run recorded none")
        return Check(name, True, "no uncredited net-negative caches")
    bad = _opt79_uncredited_rows_rederived(_as_dict(data))
    bad.extend(_opt79_uncredited_rows_rendered(report, rows))
    return Check(name, not bad,
                 f"{len(rows)} uncredited cache row(s) re-derived and rendered"
                 if not bad else "; ".join(bad[:6]))


_VR_OPT79_UNCREDITED_HEADER_RE = re.compile(
    r"(\d+) cache\(s\) measured net-negative on a job this audit cannot price")
_VR_OPT79_UNCREDITED_LINE_RE = re.compile(
    r"^> - a cache on (.+?)(?: in (\S+\.ya?ml))? measured net-negative by (\d+)s per "
    r"cache hit \((\d+) hit / (\d+) miss run\(s\) sampled\);(.*)$", re.MULTILINE)


def _opt79_uncredited_rows_rendered(report: str, rows: list) -> list[str]:
    plain = _strip_render_artifacts(report)
    out: list[str] = []
    header = _VR_OPT79_UNCREDITED_HEADER_RE.search(plain)
    if not header:
        return [f"{len(rows)} uncredited cache row(s) recorded but the report "
                "renders none of them"]
    if int(header.group(1)) != len(rows):
        out.append(f"the report states {header.group(1)} cache(s) measured "
                   f"net-negative but the run recorded {len(rows)}")
    lines: dict[tuple[str, str], tuple[tuple[int, int, int], str]] = {}
    for m in _VR_OPT79_UNCREDITED_LINE_RE.finditer(plain):
        lines.setdefault((m.group(1), m.group(2) or ""),
                         ((int(m.group(3)), int(m.group(4)), int(m.group(5))),
                          m.group(6)))
    for i, row in enumerate(rows):
        cn = _as_dict(row)
        job = str(cn.get("job") or "").strip()
        tag = f"{_VR_OPT79_UNCREDITED_DOC_KEY}[{i}]"
        if not job:
            out.append(f"{tag}: has no job name, so the report cannot list it")
            continue
        wf = str(cn.get("workflow_file") or "").strip()
        found = lines.get((job, wf))
        if found is None:
            out.append(f"{tag}: `{job}`{' in ' + wf if wf else ''} is not listed "
                       "in the report")
            continue
        got, why = found
        waste = _num(cn.get("waste_s"))
        want = (round(waste) if waste is not None else None,
                cn.get("hits"), cn.get("misses"))
        if got != want:
            out.append(f"{tag}: `{job}` renders (excess, hits, misses) {got} but "
                       f"the row carries {want}")
        says_merge_wait = ("on the merge wait" in why
                           or re.search(r"(?<!may )\bshortens the merge wait", why)
                           is not None)
        says_undeclared = "does not run on pull requests" in why
        says_unsampled = "so no measured pull request waits on it" in why
        says_no_pr = says_undeclared or says_unsampled
        if says_merge_wait != bool(cn.get("on_critical_path")):
            out.append(f"{tag}: `{job}` line {'claims' if says_merge_wait else 'omits'}"
                       f" the merge wait but on_critical_path is "
                       f"{cn.get('on_critical_path')!r}")
        no_pr = (not cn.get("on_critical_path")
                 and cn.get("workflow_gates_pull_requests") is False)
        frag = _VR_OPT79_UNCREDITED_REASON_PHRASES.get(
            str(cn.get("uncredited_reason") or ""))
        lp_job = str(cn.get("long_pole_job") or "")
        if (frag and lp_job not in ("", job)
                and cn.get("uncredited_reason") == "pole_tied_with_next_job"):
            frag = _strip_render_artifacts(
                f"is tied with `{lp_job}`, this workflow's slowest job")
        if frag and _strip_render_artifacts(frag) not in why:
            out.append(f"{tag}: `{job}` line does not state its reason "
                       f"({cn.get('uncredited_reason')!r}: {frag!r})")
        if (lp_job and lp_job != job and f"{_strip_render_artifacts(job)} is "
                "this workflow's slowest job" in why):
            out.append(f"{tag}: `{job}` line calls it this workflow's slowest job, "
                       f"but the long pole is `{lp_job}`")
        if says_no_pr != no_pr:
            out.append(f"{tag}: `{job}` line {'says' if says_no_pr else 'does not say'}"
                       " no pull request runs it, against the row's stamps")
        elif no_pr and cn.get("declares_pull_request") is True:
            n = cn.get("sampled_successful_run_count")
            want_txt = (f"none of its {n} sampled runs was a pull request, so no "
                        "measured pull request waits on it")
            if says_undeclared or want_txt not in why:
                out.append(f"{tag}: `{job}` declares pull requests but none was "
                           f"sampled; its line must say {want_txt!r}, not that the "
                           "workflow does not run on pull requests")
        elif no_pr and says_unsampled:
            out.append(f"{tag}: `{job}` line says the workflow declares pull "
                       "requests, but the row stamps declares_pull_request="
                       f"{cn.get('declares_pull_request')!r}")
    return out


_VR_OPT82_LEDGER_SENTENCE = (
    "LEDGER (required before shipping): write a rule-by-rule ledger with one row "
    "for every rule the current config enables (from `eslint --print-config`), "
    "saying where it runs after the change - the fast pass, the type-aware pass, "
    "or REPLACED BY <rule> with one line on what the replacement no longer checks "
    "and why that is acceptable here - and add a test asserting that every "
    "original rule is enabled in one of the two configs or has a REPLACED row. "
    "A rule with no row is a coverage loss and blocks the change. A REPLACED row "
    "is a deliberate, reviewed reduction in what lint checks: list each one for "
    "a human to approve before merging.")
_VR_OPT82_TARGET = r"(?:rules?|type[- ]aware|type[- ]checked|type information)"
_VR_OPT82_DISABLE_RULES_RE = re.compile(
    r"\bdisabl\w*\b[^.]{0,60}\brules?\b|\brules?\b[^.]{0,60}\bdisabl\w*"
    r"|\bdisable-?type-?checked\b"
    rf"|\bturn\w*\s+off\b[^.]{{0,60}}\b{_VR_OPT82_TARGET}"
    rf"|\bturn\w*\b[^.]{{0,60}}\b{_VR_OPT82_TARGET}\b[^.]{{0,40}}\boff\b"
    r"|\b(?:drop|dropp\w*|remov\w*|delet\w*)\b[^.]{0,60}\brules?\b"
    r"|\brules?\b[^.]{0,40}\b(?:dropped|removed|deleted)\b"
    r"|\brules?\b[^.]{0,60}\bto\s+['\"`]?off\b"
    r"|\bset\w*\b[^.]{0,60}\b['\"`]?off['\"`]?(?=[\s.,;:)]|$)"
    r"|:\s*['\"]off['\"]"
    rf"|\bmov\w*\b[^.]{{0,60}}\b{_VR_OPT82_TARGET}\b[^.]{{0,60}}"
    r"\b(?:non-?blocking|optional|advisory|informational|allowed to fail)\b",
    re.I)
_VR_OPT82_FLAG_RE = re.compile(
    r"--[\w-]+(?:=\S+|\s+'[^']*'|\s+\"[^\"]*\")?")


def _vr_opt82_instruction_text(card: str) -> str:
    kept: list[str] = []
    for ln in card.splitlines():
        s = ln.strip()
        if s.startswith(("**Evidence:**", "What ci-speedup saw:")):
            continue
        if s.startswith("(") and "eslint" in s:      # a benchmark command line
            continue
        kept.append(_VR_OPT82_FLAG_RE.sub(" ", s))
    return " ".join(" ".join(kept).split())
_VR_OPT82_CARD_RE = re.compile(
    r"<summary><strong>OPT82 - .*?</details>", re.S)
_VR_OPT82_SAVING_CLAIM_RE = re.compile(
    r"runner-min|\bsaves\b|\*\*Saving:\*\*|^\s*Saving:|"
    r"~\s*\d+(?:\.\d+)?\s*(?:s|m|min|h)\b", re.I | re.M)
_VR_OPT82_SUMMARY_METRIC = "uncredited, benchmark first"


def _opt82_card_where_keys(card: str) -> set[tuple[str, str]]:
    mw = re.search(r"^\*\*Where:\*\*\s*(.+)$", card, re.MULTILINE)
    return {_appendix_wf_job_key(wf, job)
            for wf, job in (_APPENDIX_WHERE_PAIR_RE.findall(mw.group(1)) if mw else [])}


_VR_OPT83_MIN_SHARE = 0.15
_VR_OPT83_MIN_STEP_S = 20.0
_VR_OPT83_DATABASE_MIN_OVERLAP_S = 10.0
_VR_OPT83_DATABASE_UNSIZED_LINE = ("- **Runner-minute effect:** unsized (same-runner "
                                   "overlap has not been benchmarked).")
_VR_OPT83_COMPUTE_CATEGORIES = frozenset({"build", "test", "scan", "package"})
_VR_OPT83_NOT_COMPUTE_RE = re.compile(
    r"\b(sleep|sleeping|wait|waits|waiting|wait-all|cancel)\b", re.I)
_VR_NON_WORK_STEP_RE = re.compile(
    r"^(set up job|complete job|post\b|checkout\b|set up |setup [a-z]*node"
    r"|(?:wait|wait-all|cancel)\s*$|wait for all background steps)",
    re.IGNORECASE)
_VR_OPT83_INDEPENDENCE_KEYS = (
    "no_runtime_expression",
    "no_shared_cache_or_artifact",
    "no_action_steps",
    "no_publish_deploy_or_upload",
    "no_step_output_reads",
    "no_env_output_or_path_write_read_later",
    "no_directory_change",
    "no_shared_build_tree",
    "no_order_dependent_condition",
    "no_continue_on_error",
    "no_shared_tool_state",
    "no_install_in_a_candidate",
    "no_container_or_background_server",
)
_VR_OPT83_SIZING_LABEL = ("an UPPER BOUND, not a forecast: it assumes each step keeps "
                          "its solo speed while they share one runner, and CPU, memory "
                          "or disk contention can erase it. Not credited, and not in "
                          "any total")
_VR_OPT83_RAIL = (
    "Use a `parallel:` group, where a failing step fails the job at the group's "
    "end, rather than bare `background: true`, unless every background step is "
    "covered by a `wait` or `wait-all` and none sets `continue-on-error`. Never "
    "`cancel:` a step that does real verification. Never drop, narrow or skip a "
    "step to make the group fit")
_VR_OPT83_RUNNER_CAVEAT = (
    "GitHub-hosted runners support `parallel:`. On self-hosted runners, run "
    "actions/runner 2.336.0 or later: its release notes list background steps in "
    "2.335.0 and, in 2.336.0, a fix that stops a cancelled background step from "
    "affecting the job result. It is documented for github.com and GitHub "
    "Enterprise Cloud, not GitHub Enterprise Server")
_VR_OPT83_CARD_RE = re.compile(r'<a id="opt83-([^"]+)"></a>')


def _vr_opt83_step_qualifies(name: str, category: str, p50: float,
                             job_p50: float) -> bool:
    if not name or job_p50 <= 0:
        return False
    if category not in _VR_OPT83_COMPUTE_CATEGORIES:
        return False
    if _VR_NON_WORK_STEP_RE.match(name) or _VR_OPT83_NOT_COMPUTE_RE.search(name):
        return False
    return p50 >= _VR_OPT83_MIN_STEP_S and p50 >= _VR_OPT83_MIN_SHARE * job_p50


def _vr_opt83_card_bodies(report: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for m in _VR_OPT83_CARD_RE.finditer(report):
        rest = report[m.end():]
        stop = len(rest)
        for pat in (r'<a id="', r"^## ", r"^---$"):
            n = re.search(pat, rest, re.MULTILINE)
            if n:
                stop = min(stop, n.start())
        out.setdefault(m.group(1), "")
        out[m.group(1)] += rest[:stop]
    return out


def check_opt83_parallel_steps(report: str, findings_path: Path | None) -> Check:
    name = "parallel-step findings re-derive from the pole, stay uncredited and pair with their card"
    data, err = _load_findings_doc(findings_path)
    if err:
        if findings_path is not None and _VR_OPT83_CARD_RE.search(report):
            return Check(name, False, f"the report renders an OPT83 card, but {err}")
        return Check(name, True, err, skipped=True)
    found = [f for f in _as_list(_as_dict(data).get("findings"))
             if isinstance(f, dict) and str(f.get("pattern") or "") == "OPT83"]
    if "<!-- ci-speedup:bmf enabled=false " in report:
        found = [f for f in found
                 if _as_dict(f.get("independent_steps")).get("kind")
                 != "opt83_separate_jobs"]
    cards = _vr_opt83_card_bodies(report)
    bad: list[str] = []
    counter = _as_dict(_as_dict(data).get("opt83_withheld_by_gate"))
    listed = [r for r in _as_list(_as_dict(data).get(_VR_OPT83_WITHHELD_DOC_KEY))
              if isinstance(r, dict)]
    for g in sorted(_VR_OPT83_WITHHOLD_PHRASES):
        n_listed = sum(1 for r in listed if r.get("gate") == g)
        n_counted = int(_num(counter.get(g)) or 0)
        if n_counted != n_listed:
            bad.append(f"held-back gate {g}: counted {n_counted}, listed {n_listed}")
    if not found:
        if cards:
            bad.append("the report renders an OPT83 card, but the run recorded no "
                       "OPT83 finding")
        return Check(name, not bad, "; ".join(bad) if bad
                     else "no parallel-step findings")
    poles = [p for p in _as_list(_as_dict(_as_dict(data).get("pr_critical_path"))
                                 .get("poles")) if isinstance(p, dict)]
    rendered = {(w, c) for w, c, _b in _pole_header_sections(report)}
    heads = [m.start() for m in re.finditer(r"^## ", report, re.MULTILINE)]
    ids: set[str] = set()
    for f in found:
        fid = str(f.get("id") or "?")
        cid = re.sub(r"[^A-Za-z0-9_.:-]+", "_", fid)
        ids.add(cid)
        st = _as_dict(f.get("independent_steps"))
        separate = st.get("kind") == "opt83_separate_jobs"
        database = st.get("kind") == "opt83_database_overlap"
        wc = _num(f.get("wall_clock_p50_s"))
        if wc and not separate:
            bad.append(f"{fid}: OPT83 carries wall_clock_p50_s {wc} - it is uncredited")
        if f.get("runner_min_saving") is not None:
            bad.append(f"{fid}: OPT83 carries runner_min_saving "
                       f"{f.get('runner_min_saving')!r} - it is uncredited")
        expected_basis = "measured" if separate else "uncredited"
        if f.get("sizing_basis") != expected_basis:
            bad.append(f"{fid}: OPT83 sizing_basis {f.get('sizing_basis')!r}, "
                       f"not {expected_basis!r}")
        if st.get("kind") not in {"opt83_independent_steps", "opt83_separate_jobs", "opt83_database_overlap"}:
            bad.append(f"{fid}: missing its opt83_independent_steps block")
            continue
        if not separate and not database:
            ind = _as_dict(st.get("independence"))
            missing = [k for k in _VR_OPT83_INDEPENDENCE_KEYS if ind.get(k) is not True]
            if missing:
                bad.append(f"{fid}: independence facts not stamped true: {missing}")
        wfb = Path(str(f.get("workflow_file") or "")).name
        job = str(st.get("job") or "")
        pole = next((p for p in poles if Path(str(p.get("workflow_file") or "")).name
                     == wfb and str(p.get("job") or "") == job), None)
        if pole is None:
            bad.append(f"{fid}: OPT83 on `{wfb}` ▸ `{job}`, which is not a drilled "
                       "long pole")
            continue
        job_p50 = _num(pole.get("job_p50_s")) or 0.0
        stamped = {str(_as_dict(s).get("step") or ""): _as_dict(s)
                   for s in _as_list(pole.get("steps"))}
        cand = [_as_dict(s) for s in _as_list(st.get("steps"))]
        if len(cand) < 2:
            bad.append(f"{fid}: OPT83 names {len(cand)} step(s); it needs two or more")
        names = [str(s.get("step") or "") for s in cand]
        repeated = sorted({n for n in names if names.count(n) > 1})
        if repeated:
            bad.append(f"{fid}: step(s) {repeated} named more than once")
            continue
        p50s: list[float] = []
        for s in cand:
            sn = str(s.get("step") or "")
            ps = stamped.get(sn)
            if ps is None:
                bad.append(f"{fid}: step `{sn}` is not in the pole's measured steps")
                continue
            d = _num(ps.get("p50_s")) or 0.0
            if _num(s.get("p50_s")) != d:
                bad.append(f"{fid}: step `{sn}` p50 {s.get('p50_s')!r} != the pole's "
                           f"measured {d}")
            if not database and not _vr_opt83_step_qualifies(
                    sn, str(ps.get("category") or ""), d, job_p50):
                bad.append(f"{fid}: step `{sn}` ({ps.get('category')}, {d}s of "
                           f"{job_p50}s) does not qualify as a candidate")
            p50s.append(d)
        if database:
            want = round(min(p50s[0], sum(p50s[1:])), 1) if len(p50s) in (2, 3) else 0.0
            order = [list(stamped).index(n) for n in names if n in stamped]
            if order != sorted(order):
                bad.append(f"{fid}: database overlap steps are not in workflow order")
            if (want < _VR_OPT83_DATABASE_MIN_OVERLAP_S or st.get("source") not in {"compose", "docker", "action"}
                    or (len(cand) == 3 and st.get("source") != "compose")
                    or any(d <= 0 for d in p50s) or wc is not None
                    or not f.get("runner_min_unsized_reason")):
                bad.append(f"{fid}: database overlap requires measured install and startup with no credit")
        elif separate and len(p50s) >= 2:
            moved = str(st.get("moved_step") or "")
            moved_s = next((d for name, d in zip(names, p50s) if name == moved), None)
            setup_s = _num(st.get("setup_s"))
            if moved_s is None or setup_s is None or setup_s < 0:
                bad.append(f"{fid}: separate-job moved_step/setup_s is incomplete")
                want = 0.0
            else:
                finish = round(max(sum(p50s) - moved_s, moved_s + setup_s), 1)
                want = round(sum(p50s) - finish, 1)
                if _num(st.get("parallel_finish_s")) != finish:
                    bad.append(f"{fid}: parallel_finish_s does not re-derive ({finish})")
                effect = _as_dict(f.get("runner_minute_effect"))
                expected_added = round(setup_s / 60.0, 4)
                if (effect.get("direction") != "added_cost"
                        or _num(effect.get("runner_min_per_run")) != expected_added
                        or effect.get("additional_concurrent_runners") != 1):
                    bad.append(f"{fid}: separate-job runner-minute effect does not "
                               f"re-derive (added cost {expected_added} per run)")
                if wc != want:
                    bad.append(f"{fid}: wall_clock_p50_s {wc!r} != re-derived {want}")
        else:
            want = round(sum(p50s) - max(p50s), 1) if len(p50s) >= 2 else 0.0
        if _num(st.get("ceiling_s")) != want:
            bad.append(f"{fid}: ceiling_s {st.get('ceiling_s')!r} != re-derived "
                       f"{want} (sum of the steps' p50s minus the slowest)")
        body = cards.get(cid)
        if body is None:
            bad.append(f"{fid}: OPT83 finding with no card in the report")
            continue
        if report.count(f'<a id="opt83-{cid}"></a>') != 1:
            bad.append(f"{fid}: OPT83 card rendered more than once")
        at = report.index(f'<a id="opt83-{cid}"></a>')
        h0 = max((h for h in heads if h < at), default=-1)
        h1 = min((h for h in heads if h > at), default=len(report))
        head = report[h0:report.find("\n", h0)] if h0 >= 0 else ""
        mine = {(Path(str(p.get("workflow_file") or "")).name,
                 _strip_scope(str(p.get("check") or ""))) for p in poles
                if Path(str(p.get("workflow_file") or "")).name == wfb
                and str(p.get("job") or "") == job}
        under = {(w, c) for w, c, _b in _pole_header_sections(head + "\n")}
        if mine & rendered:
            placed = bool(under & mine)
        else:
            placed = head.startswith("## ") and "Independent steps on other long poles" in head
        if not placed:
            bad.append(f"{fid}: card renders outside its pole's section (under "
                       f"{head.strip()[:80]!r})")
        sec_lo, sec_hi = max(h0, 0), h1
        for m in re.finditer(rf"opt83-{re.escape(cid)}(?![\w.:-])", report):
            if not sec_lo <= m.start() < sec_hi:
                bad.append(f"{fid}: its anchor is named outside its own section")
                break
        flat = _vr_strip_runner_cost_rule(" ".join(body.split()))
        if database:
            for text in (f"up to {want:g}s (the lesser of measured install and database time)",
                         "fail the job if the database is unhealthy",
                         _VR_OPT83_DATABASE_UNSIZED_LINE):
                if text not in flat:
                    bad.append(f"{fid}: database overlap card is missing {text}")
        elif separate:
            effect = _as_dict(f.get("runner_minute_effect"))
            added = _num(effect.get("runner_min_per_run")) or 0.0
            for need, what in (
                    (f"re-derived from measured p50s):** up to {want:.0f}s",
                     "re-derived saving"),
                    ("aggregator job's own pickup", "aggregator-pickup caveat"),
                    (f"added cost, at least +{added:.2f} runner-min per run",
                     "signed runner-minute effect"),
                    ("duplicated-setup floor", "runner-minute floor label"),
                    ("one additional concurrent runner", "runner-count effect"),
                    ("always()", "aggregator condition"),
                    ("every upstream result to be `success`", "aggregator success guard"),
                    ("keeps the required check name", "required-check guard")):
                if need not in flat:
                    bad.append(f"{fid}: separate-job card is missing {what}")
            continue
        if not database:
            bound_line = next((" ".join(ln.split()) for ln in body.splitlines()
                               if f"up to {want:.0f}s sooner" in ln), "")
            if bound_line and " ".join(_VR_OPT83_SIZING_LABEL.split()) not in bound_line:
                bad.append(f"{fid}: card is missing its label beside the upper bound")
            for need, what in ((f"up to {want:.0f}s sooner", "the upper bound"),
                               (" ".join(_VR_OPT83_SIZING_LABEL.split()), "its label"),
                               (" ".join(_VR_OPT83_RAIL.split()), "the parallel: rail"),
                               (" ".join(_VR_OPT83_RUNNER_CAVEAT.split()),
                                "the runner caveat")):
                if need not in flat:
                    bad.append(f"{fid}: card is missing {what}")
        listing = next((ln for ln in body.splitlines()
                        if ln.startswith("- **Steps that run one after another**")), "")
        listed = re.findall(r"`([^`]*)` \d", listing)
        shown = [_flatten_cell(sn) for sn in names]
        if listed != shown:
            bad.append(f"{fid}: card does not list step(s) {names} (it lists {listed})")
        unquoted = flat
        literal = set(names) | set(shown) | {
            str(st.get("job") or ""), str(st.get("yaml_job") or ""),
            Path(str(f.get("workflow_file") or "")).name}
        for nm in sorted((" ".join(x.split()) for x in literal if x.strip()),
                         key=len, reverse=True):
            unquoted = unquoted.replace(nm, " ")
        allowed = {f"{d:.0f}" for d in p50s} | {f"{want:.0f}", f"{job_p50:.0f}"}
        dur = (r"(?<![\w.])(\d+(?:\.\d+)?)\s?"
               r"(s|secs?|seconds?|m|mins?|minutes?|h|hrs?|hours?)\b")
        others = sorted({m for m, unit in re.findall(dur, unquoted, re.I)
                         if unit.lower() not in ("s", "sec", "secs", "second", "seconds")
                         or f"{float(m):.0f}" not in allowed})
        if others:
            bad.append(f"{fid}: card carries duration(s) {others} other than the "
                       f"candidate steps' p50s, the pole's {job_p50:.0f}s and the {want:.0f}s upper bound")
        claim_text = (flat.replace(_VR_OPT83_DATABASE_UNSIZED_LINE, "", 1)
                      if database else flat)
        if re.search(r"\bsaves?\b|\*\*Saving:\*\*|min/mo|runner-minute", claim_text, re.I):
            bad.append(f"{fid}: card claims a saving")
        pct = re.findall(r"(?<![\w.])\d+(?:\.\d+)?\s?%", unquoted)
        if pct:
            bad.append(f"{fid}: card carries a percentage {sorted(set(pct))}, a "
                       "saving nobody measured")
    orphans = sorted(set(cards) - ids)
    if orphans:
        bad.append(f"OPT83 card(s) with no OPT83 finding: {orphans}")
    return Check(name, not bad, "; ".join(bad) if bad
                 else f"{len(found)} OPT83 finding(s), {len(cards)} card(s) checked")


_VR_OPT84_MIN_SHARE = 0.0
_VR_OPT84_MIN_STEP_S = 20.0
_VR_OPT84_CATEGORIES = frozenset({"scan", "build"})
_VR_OPT84_INSTALL_CATEGORY = "install"
_VR_OPT84_INSTALL_MIN_SHARE = 0.15
_VR_OPT84_TEST_CATEGORY = "test"
_VR_OPT84_TEST_MIN_SHARE = 0.15
_VR_OPT84_ROWS = frozenset({"prettier", "eslint", "tsc", "install", "test", "oxlint"})
_VR_OPT84_FITS = frozenset({"drop-in", "dual-run", "deferred_to_opt82"})
_VR_OPT84_PYTHON_ROWS = {
    "pip": ("pip", "uv pip install", "https://docs.astral.sh/uv/pip/compatibility/"),
    "uv-sync": ("Python lockfile tools", "uv sync", "https://docs.astral.sh/uv/concepts/projects/sync/"),
    "ruff-lint": ("Python lint and import checks", "ruff check",
                  "https://docs.astral.sh/ruff/faq/#how-does-ruffs-linter-compare-to-flake8"),
    "ruff-format": ("Black", "ruff format --check", "https://docs.astral.sh/ruff/formatter/black/"),
    "pylint": ("pylint", "ruff check", "https://docs.astral.sh/ruff/faq/#how-does-ruff-compare-to-pylint"),
    "python-typecheck": ("Python type checkers", "ty check", "https://docs.astral.sh/ty/"),
}
_VR_OPT84_HIGH_FITS = frozenset({"drop-in", "dual-run"})
_VR_OPT84_HELD_BACK_GATES = frozenset(_VR_OPT84_WITHHOLD_PHRASES)
_VR_OPT84_VERDICT_GATES = frozenset({
    "pole_not_file_backed", "no_candidate_step", "tool_not_in_table",
    "target_already_in_use", "tsc_emits_not_in_v1", "eslint_reported_by_opt82",
    "install_swap_blocked",
})
_VR_OPT84_SIZING_LABEL = (
    "a CEILING, not a forecast: the step's own measured p50 is the most the swap "
    "can remove; the published speedup range is the catalog's, not this repo's "
    "number. Not credited, and not in any total")
_VR_OPT84_RAIL = (
    "Every rule, plugin, file set and check stays: never drop, narrow or disable "
    "one to make the swap fit, and never replace a `tsc` type-check with a tool "
    "that only strips types; when the target lacks something the repo relies on, "
    "run both tools rather than dropping it")
_VR_OPT84_BENCHMARK = (
    "Benchmark first: give the target the repo's migrated config (per its migration "
    "guide where it has one; until then the target command below runs the tool's "
    "defaults), then time "
    "both tools on the same commit and the same runner class, checking the same files "
    "with equivalent rules, before claiming a number; if the swap reformats files, "
    "ship the recipe and the bulk reformat as separate commits")
_VR_OPT84_SPLIT_UNKNOWN = (
    "The tools share one step, so how the ceiling splits between them is unknown "
    "until measured")
_VR_OPT84_TS6_ALIAS = (
    "A type-aware ESLint config in this repo calls the TypeScript compiler API, which "
    "TypeScript 7.0 does not ship: keep the `@typescript/typescript6` alias beside "
    "it for those tools")
_VR_OPT84_SUMMARY = "uncredited, benchmark first"
_VR_OPT84_INSTALL_RECIPE = (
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
_VR_OPT84_REPLACEMENT = "is the native replacement"
_VR_OPT84_TEST_REPLACEMENT = "changes both the runner and the runtime under test"
_VR_OPT84_SOURCE_NAME = {"prettier": "Prettier", "eslint": "ESLint", "tsc": "tsc",
                         "install": "npm / pnpm / Yarn install", "test": "Vitest / Jest",
                         "oxlint": "oxlint"}
_VR_OPT84_TARGET_NAME = {"prettier": "oxfmt", "eslint": "oxlint",
                         "tsc": "TypeScript 7 (`typescript@^7`)",
                         "install": "`bun install`", "test": "`bun test`",
                         "oxlint": "`bun lint`"}
_VR_OPT84_UNRANGED_ROWS = frozenset({"test", "oxlint"})
_VR_OPT84_TEST_FAILURE_CLASSES = (
    "Side-by-side failures: classify each failure that differs between the two "
    "runners as (a) a runner incompatibility (an API, mock, environment or setup "
    "the new runner handles differently), kept on the old runner in its own step "
    "until it matches, or (b) a real leak or an order dependency that the faster "
    "runner or the random order exposes (a test that asserts state before an "
    "earlier test's request has arrived, or module state shared between files). "
    "Fix (b) in the test, never by retries, longer timeouts or skips")
_VR_OPT84_OXLINT_RECIPE = (
    "Lint swap, side by side: `bun lint` reads the existing `.oxlintrc.json`, its "
    "`jsPlugins` and the inline suppressions. In a scratch copy of the tree, strip "
    "every inline suppression, run oxlint and `bun lint --no-script` there with the "
    "same flags, and diff the two problem sets by file, line and rule, not only "
    "their counts; settle every problem only one linter reports before oxlint "
    "goes. Keep `--deny-warnings` or `--max-warnings` the same on both sides, and "
    "run `bun lint --no-script --doctor` to list the configured rules Bun does not run")
_VR_OPT84_BUN_ROWS = frozenset({"oxlint", "test"})
_VR_OPT84_PRERELEASE_RAIL = (
    "Pre-release Bun: if the Bun feature this swap needs exists only in a "
    "pre-release build, pin that exact version (never a moving canary tag) for "
    "the steps that use it, keep installs and builds on the stable release, and "
    "record the files to delete (the pin and the setup it added) when a stable "
    "release catches up")
_VR_OPT84_PUBLISHED_RANGE = {
    "prettier": "~4-30×",
    "eslint": "~8-20×",
    "tsc": "8-12× (vendor-stated)",
    "install": "5-21× in CI (vendor-stated)",
    "test": "no suite-wide range established",
    "oxlint": "no published range established",
}
_VR_OPT84_DOCS_URLS = {
    "prettier": "https://oxc.rs/docs/guide/usage/formatter.html",
    "eslint": "https://oxc.rs/docs/guide/usage/linter.html",
    "tsc": "https://devblogs.microsoft.com/typescript/announcing-typescript-7-0/",
    "install": "https://bun.com/docs/pm/cli/install",
    "test": "https://bun.com/docs/test",
    "oxlint": "https://bun.com/docs/lint",
}
_VR_OPT84_MIGRATION_DOCS_URLS = {
    "prettier": "https://oxc.rs/docs/guide/usage/formatter/migrate-from-prettier.html",
    "eslint": "https://oxc.rs/docs/guide/usage/linter/migrate-from-eslint.html",
    "tsc": None,
    "install": "https://bun.com/docs/pm/lockfile",
    "test": "https://bun.com/docs/guides/test/migrate-from-jest",
    "oxlint": "https://bun.com/guides/lint/migrate-from-oxlint",
}
_VR_OPT84_TEST_WATCH_FLAGS = frozenset({"--watch", "--watchAll"})
_VR_OPT84_TEST_NO_RUN_FLAGS = frozenset({
    "--listTests", "--showConfig", "--clearCache", "--init",
    "--version", "--help", "-h", "-v"})
_VR_OPT84_VITEST_NO_RUN_COMMANDS = frozenset({"bench", "dev", "list", "related", "watch"})


def _vr_opt84_test_runs_no_suite(leaf: str) -> bool:
    try:
        toks = shlex.split(leaf)
    except ValueError:
        return True
    i = next((k for k, x in enumerate(toks)
              if x.rsplit("/", 1)[-1] in ("vitest", "jest")), None)
    if i is None:
        return True
    binary, args = toks[i].rsplit("/", 1)[-1], toks[i + 1:]
    if binary == "vitest" and not ({"run", "--run"} & set(args)):
        return True
    if binary == "vitest" and args[:1] and args[0] in _VR_OPT84_VITEST_NO_RUN_COMMANDS:
        return True
    watch = _VR_OPT84_TEST_WATCH_FLAGS | ({"-w"} if binary == "vitest" else set())
    for a in args:
        flag, eq, value = a.partition("=")
        if flag in _VR_OPT84_TEST_NO_RUN_FLAGS:
            return True
        if flag in watch and not (eq and value.lower() == "false"):
            return True
    return False


_VR_OPT84_CARD_RE = re.compile(r'<a id="opt84-([^"]+)"></a>')
_VR_OPT84_OWN_SECTION = "Tool swaps on other long poles"


def _vr_opt84_card_bodies(report: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for m in _VR_OPT84_CARD_RE.finditer(report):
        rest = report[m.end():]
        stop = len(rest)
        for pat in (r'<a id="', r"^## ", r"^---$"):
            n = re.search(pat, rest, re.MULTILINE)
            if n:
                stop = min(stop, n.start())
        out.setdefault(m.group(1), "")
        out[m.group(1)] += rest[:stop]
    return out


def _vr_opt84_fit_words(t: dict) -> str:
    n = t.get("packages")
    note = ("" if not isinstance(n, int) or isinstance(n, bool) or n < 1
            else (f"across {n} workspace package{'' if n == 1 else 's'}; "
                  "task-runner filters not applied"))
    fit = str(t.get("fit") or "")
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


_VR_OPT84_OXLINT_NATIVE_PLUGINS = frozenset({
    "@typescript-eslint", "typescript-eslint", "unicorn", "import", "import-x",
    "jsdoc", "jsx-a11y", "n", "promise", "jest", "vitest", "@vitest"})
_VR_OPT84_TS_NATIVE_MAJOR = 7


def _vr_opt84_plugin_name(p: str) -> str:
    p = p.strip()
    if p.startswith("eslint-plugin-"):
        return p[len("eslint-plugin-"):]
    if p.startswith("@") and "/eslint-plugin" in p:
        scope, _sep, rest = p.partition("/eslint-plugin")
        return scope + ("/" + rest.lstrip("-") if rest.lstrip("-") else "")
    return p


def _vr_opt84_major(spec: object) -> "int | None":
    if not isinstance(spec, str):
        return None
    if spec.strip().startswith("npm:"):
        aliased = spec.strip()[len("npm:"):]
        at = aliased.rfind("@")
        if at <= 0:
            return None
        spec = aliased[at + 1:]
    m = re.fullmatch(r"\s*(?:\^|~|=|v)?\s*(\d+)(?:\.[\dx*]+){0,2}"
                     r"(?:-[\w.]+)?\s*", spec)
    return int(m.group(1)) if m else None


def _vr_opt84_leaf_wd(t: dict) -> str:
    cmds = _as_list(t.get("benchmark_commands"))
    m = re.match(r"\(cd (.+?) && time ", str(cmds[0]) if cmds else "")
    if not m:
        return ""
    try:
        parts = shlex.split(m.group(1))
    except ValueError:
        parts = [m.group(1)]
    wd = (parts[0] if parts else "").strip().strip("/")
    return "" if wd in (".", "./") else wd.removeprefix("./")


def _vr_opt84_walk(wd: str) -> list[str]:
    out, d = [wd], wd
    while d:
        d = d.rsplit("/", 1)[0] if "/" in d else ""
        out.append(d)
    return out


