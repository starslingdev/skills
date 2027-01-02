def check_cache_framing_matches_distribution(report: str, findings_path: Path | None) -> Check:
    name = "cache finding's framing matches its measured hit-rate distribution"
    if findings_path is None:
        return Check(name, True, "no --findings to inspect", skipped=True)
    dists, stamped = _pole_cache_dists(findings_path)
    if dists is None:
        return Check(name, True, "findings unreadable", skipped=True)
    if not stamped:
        return Check(name, True, "findings predate the cache-distribution probe "
                     "(no data_sources.cache_dist_probe) — framing guard not applicable",
                     skipped=True)
    bad, checked = [], 0
    for wf, check, body in _pole_header_sections(report):
        cd = dists.get((_wf_base(_strip_line_suffix(wf)), _cmp_name(check)))
        if cd is None:
            continue
        checked += 1
        stamped_v = cd.get("verdict")
        rederived = _vr_cache_verdict(cd)
        if stamped_v != rederived:
            bad.append(f"`{wf}` ▸ {check}: engine stamped verdict {stamped_v!r} but its own "
                       f"values re-derive {rederived!r}")
            continue
        if rederived in ("miss-tail", "mostly-warm", "insufficient"):
            problems = []
            if any(_VR_BIGGEST_LEVER in ln and any(rx.search(ln) for rx in _VR_CACHE_CLAIM_RES)
                   for ln in body.splitlines()):
                problems.append("still labels a cache claim BIGGEST LEVER")
            if re.search(r"cache-key churn", body):
                problems.append("still frames it as cache-key churn")
            if rederived != "insufficient" and _VR_CACHE_CONTEXT_MARKER not in body:
                problems.append("missing the cache-context caveat marker")
            if problems:
                bad.append(f"`{wf}` ▸ {check} (measured {rederived}): " + ", ".join(problems))
    if bad:
        return Check(name, False,
                     "cache pole framing contradicts its measured distribution: " + "; ".join(bad))
    if checked == 0:
        return Check(name, True, "no cache pole with a distribution in this report", skipped=True)
    return Check(name, True, f"all {checked} cache pole(s) framed to match their distribution")


def check_cache_sizing_guards(report: str, findings_path: Path | None) -> Check:
    name = "cache savings pass budget, invalidation and transfer-cost guards"
    if findings_path is None:
        return Check(name, True, "no --findings to inspect", skipped=True)
    try:
        data = _as_dict(json.loads(findings_path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError):
        return Check(name, True, "findings unreadable", skipped=True)
    data = _as_dict(data)
    findings = [f for f in _as_list(data.get("findings")) if isinstance(f, dict)]
    guarded = [f for f in findings if isinstance(f.get("cache_sizing_guard"), dict)]
    cache_patterns = {"OPT4", "OPT6", "OPT9", "OPT61", "OPT62", "OPT96", "OPT101"}
    missing = [
        f for f in findings
        if (str(f.get("pattern") or "") in cache_patterns
            or str(_as_dict(f.get("cache_dist")).get("fix_key") or "")
            in {"dependency-cache", "buildx-no-cache"})
        and not isinstance(f.get("cache_sizing_guard"), dict)
        and (((_num(f.get("wall_clock_p50_s")) or 0.0) > 0)
             or ((_num(f.get("runner_min_saving")) or 0.0) > 0))
    ]
    if missing:
        ids = ", ".join(str(f.get("id") or "?") for f in missing[:8])
        return Check(name, False, f"credited cache finding(s) lack a sizing guard: {ids}")
    if not guarded:
        return Check(name, True, "no cache sizing guards stamped", skipped=True)
    bad = []
    for finding in guarded:
        guard = _as_dict(finding.get("cache_sizing_guard"))
        checks = _as_dict(guard.get("checks"))
        if set(checks) != {"budget", "invalidation", "economics"}:
            bad.append(f"{finding.get('id')}: guard does not carry exactly three checks")
            continue
        statuses = {key: str(_as_dict(value).get("status") or "")
                    for key, value in checks.items()}
        if any(value not in {"passed", "failed", "not_measured"}
               for value in statuses.values()):
            bad.append(f"{finding.get('id')}: invalid check status {statuses}")
            continue
        expected_status = ("passed" if all(v == "passed" for v in statuses.values())
                           else "failed" if any(v == "failed" for v in statuses.values())
                           else "not_measured")
        if guard.get("status") != expected_status:
            bad.append(f"{finding.get('id')}: stamped {guard.get('status')!r}, "
                       f"three checks re-derive {expected_status!r}")
        budget = _as_dict(checks.get("budget"))
        usage, proposed = budget.get("usage_bytes"), budget.get("proposed_bytes")
        expected_budget = "not_measured"
        if isinstance(usage, (int, float)):
            if usage > 11 * 1024 ** 3:
                expected_budget = "not_measured"
            elif usage >= 9 * 1024 ** 3:
                expected_budget = "failed"
            elif isinstance(proposed, (int, float)):
                expected_budget = (
                    "failed" if usage + proposed > 10 * 1024 ** 3 else "passed")
        if statuses["budget"] != expected_budget:
            bad.append(f"{finding.get('id')}: budget status disagrees with stored bytes")
        invalidation = _as_dict(checks.get("invalidation"))
        rate = invalidation.get("invalidation_rate")
        if isinstance(rate, (int, float)) and "sampled_prs" in invalidation:
            if (rate >= 0.5) != (statuses["invalidation"] == "failed"):
                bad.append(f"{finding.get('id')}: invalidation status disagrees with stored rate")
        elif statuses["invalidation"] in {"passed", "failed"}:
            if not (isinstance(rate, (int, float))
                    and isinstance(invalidation.get("sampled_runs"), int)):
                bad.append(f"{finding.get('id')}: measured invalidation lacks raw terms")
        economics = _as_dict(checks.get("economics"))
        terms = [economics.get(key) for key in
                 ("hit_rate", "saving_s", "restore_s", "save_s")]
        if all(isinstance(value, (int, float)) for value in terms):
            hit, saving, restore, save = (float(value) for value in terms)
            expected = (-restore - (1 - hit) * save
                        if finding.get("cache_path_consumed") is False
                        else hit * saving - restore - (1 - hit) * save)
            if (expected > 0) != (statuses["economics"] == "passed"):
                bad.append(f"{finding.get('id')}: transfer-cost status disagrees with stored terms")
        elif statuses["economics"] in {"passed", "failed"}:
            bad.append(f"{finding.get('id')}: measured transfer cost lacks raw terms")
        credited = ((isinstance(finding.get("wall_clock_p50_s"), (int, float))
                     and finding.get("wall_clock_p50_s") > 0)
                    or (isinstance(finding.get("runner_min_saving"), (int, float))
                        and finding.get("runner_min_saving") > 0))
        if expected_status != "passed" and credited:
            bad.append(f"{finding.get('id')}: cache saving remains credited after {expected_status}")
        details = [str(_as_dict(value).get("detail") or "")
                   for value in checks.values() if _as_dict(value).get("status") != "passed"]
        marker = ("all three cache sizing checks passed" if expected_status == "passed"
                  else next((detail for detail in details if detail), ""))
        if marker and marker not in report:
            bad.append(f"{finding.get('id')}: report omits cache guard disclosure {marker!r}")
    return Check(name, not bad, "; ".join(bad[:8]) if bad else
                 f"{len(guarded)} cache saving guard(s) re-derived")




def _vr_pole_frequencies(per_pr: list[list[tuple[str, float]]],
                         candidates: "set[str] | None" = None) -> dict[str, int]:
    freq: dict[str, int] = {}
    for pr in per_pr:
        scoped = [(nm, d) for nm, d in pr if candidates is None or nm in candidates]
        if not scoped:
            continue
        mx = max(d for _, d in scoped)
        for nm, d in scoped:
            if d == mx:
                freq[nm] = freq.get(nm, 0) + 1
    return freq


def _vr_per_pr_count(cp: dict) -> int:
    counts = [cp.get("sampled_pr_count"), cp.get("populations_n")]
    return max([v for v in counts if isinstance(v, int) and not isinstance(v, bool)]
               + [len(_as_list(cp.get("chain_facts"))), len(_as_list(cp.get("populations")))])


def _vr_per_pr_data_present(cp: dict) -> bool:
    return _vr_per_pr_count(cp) >= _VR_RARE_PRESENCE_MIN_PR


def _vr_chain_fact_poles(cp: dict, candidates: "set[str] | None"
                         ) -> tuple[dict[str, int], int, int]:
    lower: dict[str, int] = {}
    undetermined = n = 0
    for e in _as_list(cp.get("chain_facts")):
        n += 1
        spans = e.get("member_spans_s") if isinstance(e, dict) else None
        ru = e.get("runner_up_s") if isinstance(e, dict) else None
        if (not isinstance(spans, dict) or not isinstance(ru, (int, float))
                or isinstance(ru, bool) or not math.isfinite(ru) or ru < 0):
            undetermined += 1
            continue
        if any(not isinstance(v, (int, float)) or isinstance(v, bool)
               or not math.isfinite(v) or v < 0 for v in spans.values()):
            undetermined += 1
            continue
        scoped = {str(k): round(float(v), 1) for k, v in spans.items()
                  if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0
                  and (candidates is None or str(k) in candidates)}
        top = max(scoped.values(), default=0.0)
        if not scoped or top <= round(float(ru), 1):
            undetermined += 1
            continue
        for k, v in scoped.items():
            if v == top:
                lower[k] = lower.get(k, 0) + 1
    return lower, undetermined, n


def check_headline_pole_actually_gates(report: str, findings_path: Path | None) -> Check:
    name = "headline critical-path check is an actual recurring gate"
    if findings_path is None:
        return Check(name, True, "no --findings to re-derive the gate from", skipped=True)
    try:
        data = _as_dict(json.loads(findings_path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError) as e:
        return Check(name, True, f"findings unreadable: {e}", skipped=True)
    cp = _as_dict(data.get("pr_critical_path"))
    headline = cp.get("critical_path_check")
    if not isinstance(headline, str) or not headline:
        return Check(name, True, "no headline critical_path_check (static-only / no spine)",
                     skipped=True)
    required = {str(c) for c in _as_list(data.get("required_checks"))}
    if str(headline) in required:
        return Check(name, True, f"headline `{headline}` is a required check (gates by definition)")
    ranked_rows = [c for c in _as_list(cp.get("checks")) if isinstance(c, dict)]
    ranked = {str(c.get("name") or c.get("check")) for c in ranked_rows
              if c.get("required_reachable") is not False}
    per_pr = _populations_per_pr(cp)
    pole_basis = _vr_pole_basis(cp)
    if pole_basis is not None and len(pole_basis) >= _VR_RARE_PRESENCE_MIN_PR:
        every = {str(c.get("name") or c.get("check")) for c in ranked_rows}
        freq, und, n_pr, basis = (_vr_pole_basis_frequencies(pole_basis, ranked or every or None),
                                  0, len(pole_basis), "pole_basis")
    elif len(per_pr) >= _VR_RARE_PRESENCE_MIN_PR:
        freq, und, n_pr, basis = _vr_pole_frequencies(per_pr, ranked or None), 0, len(per_pr), \
            "populations"
    else:
        freq, und, n_pr = _vr_chain_fact_poles(cp, ranked or None)
        basis = "chain_facts"
    if n_pr < _VR_RARE_PRESENCE_MIN_PR:
        if _vr_per_pr_data_present(cp):
            return Check(name, False,
                         "per-PR data present but not readable: the run sampled "
                         f"{cp.get('sampled_pr_count')} PR(s) with "
                         f"{len(_as_list(cp.get('chain_facts')))} chain fact(s), yet only "
                         f"{len(per_pr)} population(s) and {n_pr} chain fact(s) — the "
                         "headline's recurrence can't be re-derived, so this check would otherwise "
                         "skip on exactly the run that has the data")
        return Check(name, True, f"only {n_pr} PR population(s) (< {_VR_RARE_PRESENCE_MIN_PR}) "
                     "— pole frequency is noise on this sample", skipped=True)
    missing = max(0, _vr_per_pr_count(cp) - n_pr)
    und += missing
    n_pr += missing
    hf = freq.get(str(headline), 0)
    hf_hi = hf + und
    real_gates = sorted((n for n, c in freq.items() if c >= _VR_POLE_RECUR_FLOOR),
                        key=lambda n: -freq[n])
    span = f"{hf}/{n_pr}" if not und else f"{hf}-{hf_hi}/{n_pr}"
    via = f" (from {basis}" + (f"; {und} PR(s) whose slowest check the facts can't pin" if und
                               else "") + ")"
    if hf_hi < _VR_POLE_RECUR_FLOOR and real_gates:
        top = [(n, freq[n]) for n in real_gates[:3]]
        return Check(name, False,
                     f"headline `{headline}` is the actual slowest job (the merge gate) on only "
                     f"{span} sampled PRs{via}, yet genuine recurring gate(s) exist and were "
                     f"passed over: {', '.join(f'{n} (gates {c})' for n, c in top)}. The headline is "
                     "not the gate — this is the phantom-gate class.")
    if hf >= _VR_POLE_RECUR_FLOOR:
        return Check(name, True,
                     f"headline `{headline}` is the actual gate on {span} sampled PRs{via} "
                     f"(>= floor {_VR_POLE_RECUR_FLOOR})")
    others = (ranked | set(freq)) - {str(headline)}
    could_gate = (any(freq.get(c, 0) + und >= _VR_POLE_RECUR_FLOOR for c in others)
                  or (not ranked and und >= _VR_POLE_RECUR_FLOOR))
    if hf_hi < _VR_POLE_RECUR_FLOOR and not could_gate:
        return Check(name, True,
                     f"headline `{headline}` gates {span} PRs{via}; no check reaches the "
                     f"recurrence floor ({_VR_POLE_RECUR_FLOOR}) on this fragmented sample, so the "
                     "slowest-overall headline is the honest best available")
    return Check(name, False,
                 f"per-PR data present but not readable: headline `{headline}` gates {span} PRs"
                 f"{via}, and the undetermined PRs decide whether it is a recurring gate — the "
                 "verdict can't be re-derived from the stamped per-PR data")


def check_pole_counts_match_the_pole_basis(report: str, findings_path: Path | None) -> Check:
    name = "stamped pole counts match the finish-time pole basis"
    if findings_path is None:
        return Check(name, True, "no --findings to re-derive pole counts from", skipped=True)
    try:
        data = _as_dict(json.loads(findings_path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError) as e:
        return Check(name, True, f"findings unreadable: {e}", skipped=True)
    cp = _as_dict(data.get("pr_critical_path"))
    if cp.get("required_check_ladder") is not None or "**Required checks by median finish time**" in report:
        ladder_check = check_required_check_ladder(report, findings_path)
        if not ladder_check.ok:
            return ladder_check
    basis = _vr_pole_basis(cp)
    if basis is None:
        return Check(name, True, "findings predate the stamped pole basis", skipped=True)
    rows = [c for c in _as_list(cp.get("checks")) if isinstance(c, dict)]
    names = {str(c.get("name") or c.get("check") or "") for c in rows}
    freq = _vr_pole_basis_frequencies(basis)
    bad = [f"`{nm}` pole_n={c.get('pole_n')} but the pole basis gives {freq.get(nm, 0)}"
           for c in rows
           for nm in [str(c.get("name") or c.get("check") or "")]
           if int(_num(c.get("pole_n")) or 0) != freq.get(nm, 0)]
    stray = sorted(set(freq) - names)
    if stray:
        bad.append(f"pole basis credits check(s) absent from checks[]: {', '.join(stray[:5])}")
    if bad:
        return Check(name, False, "; ".join(bad[:6]))
    return Check(name, True, f"all {len(rows)} pole count(s) re-derive from "
                 f"{len(basis)} per-PR pole-basis row(s)")


_VR_REQUIRED_LADDER_MAX_CHECKS = 3
_VR_REQUIRED_LADDER_TIE_MIN_S = 10
_VR_REQUIRED_LADDER_TIE_FRACTION = 0.10


_VR_LADDER_SAMPLE_RE = re.compile(
    r"Measured from the first required check's start on (\d+) PR\(s\) that ran every "
    r"required check\.")
_VR_LADDER_TIE_RE = re.compile(
    r"\*\*Near-tied poles\.\*\* (.+?) finishes just (\d+\.\d)s before the first check")
_VR_LADDER_LATE_RE = re.compile(
    r"^\*\*Non-required checks that end after the required set:\*\* (.*?)"
    r"(?: and (\d+) more)?\.$", re.M)
_VR_LADDER_LATE_ITEM_RE = re.compile(r"(.+?) \(\+(\d+\.\d)s, (\d+) PRs\)(?:, |$)")


def _vr_ladder_name(cell: str) -> str:
    cell = cell.strip().replace("&#124;", "|")
    if len(cell) >= 2 and cell[0] == "`" and cell[-1] == "`":
        cell = cell[1:-1]
    return _cmp_name(cell)


def _vr_ladder_printed(report: str) -> tuple[Any, ...]:
    block = report.split("**Required checks by median finish time**", 1)[1]
    block = block.split("\n\n**", 3)
    table = next((part for part in block if "| Required check |" in part), "")
    rows = []
    for line in table.splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split(" | ")]
        if len(cells) != 4 or cells[0] in {"Required check", "---"} or set(cells[0]) <= {"-", ":"}:
            continue
        rows.append((_vr_ladder_name(cells[0]), cells[1], cells[2].replace("—", "-"),
                     cells[3]))
    sample = _VR_LADDER_SAMPLE_RE.search(report)
    tie = _VR_LADDER_TIE_RE.search(report)
    return (int(sample[1]) if sample else None, rows,
            (_vr_ladder_name(tie[1]), tie[2]) if tie else None)


def _vr_ladder_expected(checks: list[dict[str, Any]], count: int, tied: bool) -> tuple[Any, ...]:
    rows = [(_cmp_name(row["check"]), f'{row["median_finish_s"]:.1f}s',
             f'{row["gap_s"]:.1f}s' if row["gap_s"] is not None else "-",
             f'{row["last_n"] / count:.0%}') for row in checks]
    tie = (_cmp_name(checks[1]["check"]), f'{checks[1]["gap_s"]:.1f}') if tied else None
    return count, rows, tie


def _vr_late_printed(report: str) -> tuple[list[tuple[str, str, int]], int]:
    match = _VR_LADDER_LATE_RE.search(report)
    if match is None:
        return [], 0
    items = [(_vr_ladder_name(item[1]), item[2], int(item[3]))
             for item in _VR_LADDER_LATE_ITEM_RE.finditer(match[1])]
    return items, int(match[2] or 0)


def check_required_check_ladder(report: str, findings_path: Path | None) -> Check:
    name = "required-check ladder and realizable savings re-derive from matched PRs"
    if findings_path is None:
        return Check(name, True, "no findings", skipped=True)
    try:
        data = _as_dict(json.loads(findings_path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return Check(name, False, "cannot read findings")
    cp = _as_dict(data.get("pr_critical_path"))
    ladder = cp.get("required_check_ladder")
    if ladder is None:
        if "**Required checks by median finish time**" in report:
            return Check(name, False, "ladder has no matched PR evidence")
        return Check(name, True, "no matched required-check ladder", skipped=True)
    required = set(_as_list(data.get("required_checks")))
    optional = set(_as_list(cp.get("dropped_non_required_checks")))
    ladder = _as_dict(ladder)
    rows = _as_list(ladder.get("finish_rows"))
    if (not cp.get("spine_required_scoped") or not required or not rows
            or len(rows) != ladder.get("sample_n")
            or any(not isinstance(row, dict) or not required <= row.keys()
                   or not row.keys() <= (required | optional)
                   or any(not isinstance(time, (int, float)) or _num(time) is None
                          or (check in required and time < 0)
                          for check, time in row.items())
                   for row in rows)):
        return Check(name, False, "ladder lacks complete required-check finish rows")
    ends = {check: round(statistics.median(row[check] for row in rows), 1)
            for check in required}
    ordered = sorted(ends, key=lambda check: (-ends[check], check))
    max_ends = [max(row[check] for check in required) for row in rows]
    expected = []
    for index, check in enumerate(ordered[:_VR_REQUIRED_LADDER_MAX_CHECKS]):
        end = ends[check]
        gap = None if not index else round(ends[ordered[index - 1]] - end, 1)
        count = sum(row[check] == last for row, last in zip(rows, max_ends))
        expected.append({"check": check, "median_finish_s": end, "gap_s": gap, "last_n": count})
    if expected != ladder.get("checks"):
        return Check(name, False, "ladder order, gaps or last-finish counts disagree with PRs")
    tied = len(expected) > 1 and expected[1]["gap_s"] < max(
        _VR_REQUIRED_LADDER_TIE_MIN_S, _VR_REQUIRED_LADDER_TIE_FRACTION * expected[0]["median_finish_s"])
    if tied != ladder.get("tied") or tied != ("**Near-tied poles.**" in report):
        return Check(name, False, "required-check tie disclosure disagrees with finish times")
    if "**Required checks by median finish time**" not in report:
        return Check(name, False, "matched required checks have no rendered ladder")
    if _vr_ladder_printed(report) != _vr_ladder_expected(expected, len(rows), tied):
        return Check(name, False, "printed ladder cells disagree with the matched PRs")
    late = []
    for check in optional:
        samples = [row[check] - end for row, end in zip(rows, max_ends) if check in row]
        if samples and (gap := round(statistics.median(samples), 1)) > 0:
            late.append({"check": check, "median_after_required_s": gap, "observed_n": len(samples)})
    late.sort(key=lambda row: (-row["median_after_required_s"], row["check"]))
    has_late = "**Non-required checks that end after the required set:**" in report
    if late != ladder.get("late_optional") or bool(late) != has_late:
        return Check(name, False, "late non-required check disclosure disagrees with PRs")
    if has_late and _vr_late_printed(report) != (
            [(_cmp_name(row["check"]), f'{row["median_after_required_s"]:.1f}',
              row["observed_n"]) for row in late[:4]], max(len(late) - 4, 0)):
        return Check(name, False, "printed late non-required checks disagree with PRs")
    joint = _as_dict(data.get("joint_scenario_inputs"))
    solo = (joint.get("topology") == "independent_concurrent"
            and set(_as_list(joint.get("check_names"))) == required and len(ordered) > 1)
    caps = ({check: (round(ends[ordered[0]] - ends[ordered[1]], 1) if check == ordered[0]
                     else 0.0) for check in sorted(required)} if solo else {})
    if ladder.get("solo_caps", {}) != caps:
        return Check(name, False, "single-check caps disagree with the independent finish times")
    by_name = {_cmp_name(check): cap for check, cap in caps.items()}
    ceilings = [(check, clock) for clock, check in _CEILING_HEADLINE_RE.findall(report)]
    ceilings += [(check, clock) for _, check, body in _pole_header_sections(report)
                 for clock in re.findall(
                     r"What a change here can buy \(wall-clock\):\*\*\s*up to\s*\*\*~"
                     r"([0-9hms :]+?)\*\*", body)]
    for check, clock in ceilings:
        cap = by_name.get(_cmp_name(check))
        seconds = _parse_clock_to_s(clock)
        if cap is not None and seconds is not None and seconds > cap + 0.5:
            return Check(name, False, f"`{check}` claims ~{clock}, above its {cap:.1f}s "
                         "required-check cap")
    pattern = re.compile(
        r"Raw step saving estimate: (\d+(?:\.\d+)?)s\. "
        r"Realizable merge-wait saving: (\d+(?:\.\d+)?)s\. .*? "
        r"sets the (\d+(?:\.\d+)?)s limit\. <!-- ci-speedup:required-check-saving (f\d+) -->")
    rendered = [(fid, float(raw), float(saved), float(cap))
                for raw, saved, cap, fid in pattern.findall(report)]
    wanted = []
    bmf = _VR_BMF_MARKER_RE.search(report)
    budget = _VR_BUDGET_RE.search(report)
    admitted = {id(finding) for finding, _, _ in _vr_budget_admissions(
        data, float(budget[2]))[0]} if budget else set()
    for finding in _as_list(_vr_dedupe_findings(data).get("findings")):
        if not isinstance(finding, dict) or not finding.get("required_check_saving"):
            continue
        stamp = _as_dict(finding["required_check_saving"])
        raw = _num(stamp.get("raw_step_s"))
        saved = _num(finding.get("wall_clock_p50_s"))
        check = stamp.get("check")
        cap = caps.get(check)
        next_check = ordered[1] if len(ordered) > 1 and check == ordered[0] else ordered[0]
        if (not solo or cap is None or stamp.get("next_check") != next_check
                or raw is None or saved is None or not 0 <= saved <= min(raw, cap)
                or stamp.get("cap_s") != cap):
            return Check(name, False, "a finding exceeds its realizable required-check cap")
        if (finding.get("advisory") or ((not bmf or bmf[1] != "true")
                and _vr_bmf_held_back(finding) and id(finding) not in admitted)):
            continue
        fid = finding.get("id")
        if not isinstance(fid, str) or re.fullmatch(r"f\d+", fid) is None:
            return Check(name, False, "a capped finding lacks a reportable ID")
        wanted.append((fid, round(raw, 1), round(saved, 1), cap))
    if sorted(rendered) != sorted(wanted):
        return Check(name, False, "printed savings disagree with the realizable required-check cap")
    return Check(name, True, f"{len(rows)} matched PRs and {len(wanted)} bounded findings")


_RATE_DERIVED_DOLLAR_RE = re.compile(
    r"\$\s?-?\d|\busd\b|\bdollars?\b|\bcents?\b", re.IGNORECASE)
_SANCTIONED_PRICING_PHRASE = "multiply by your runner's per-minute rate to get dollars"
_BACKTICK_SPAN_RE = re.compile(r"`[^`]*`")


_VR_OPT81_MIN_SAMPLES_PER_LABEL = 8
_VR_OPT81_MIN_GAP_S = 30.0
_VR_OPT81_MIN_GAP_FRAC = 0.25
_VR_OPT81_DOWNSIZE_MIN_SAMPLES_PER_LABEL = 5
_VR_OPT81_DOWNSIZE_MAX_ABS_DELTA_FRAC = 0.05
_VR_OPT81_DOWNSIZE_SAME_SPEED = (
    "same speed on a smaller runner size: about the same runner-minutes, billed at "
    "the smaller size's lower rate")
_VR_OPT81_DOWNSIZE_UNSIZED_REASON = (
    "ci-speedup does not price runners; the smaller size bills at a lower "
    "per-minute rate")
_VR_OPT81_DOWNSIZE_COST_EFFECT = (
    f"runner-cost saving: unsized ({_VR_OPT81_DOWNSIZE_UNSIZED_REASON})")
_VR_OPT81_PRICING_RE = re.compile(
    r"price[ _]ratio|rate ratio|rate card|runner_cost_frac|price_source|price_read|"
    r"actions-runner-pricing|docs\.github\.com/en/billing|\$\s?\d|\d\s?USD", re.I)
_VR_OPT81_COVERED_FRAC = 0.5
_VR_OPT81_CACHE_LEVER_MIN_S = 30.0
_VR_OPT81_CHEAPER_STRUCTURAL = frozenset({"OPT70", "OPT71", "OPT72", "OPT73", "OPT74",
                                           "OPT78"})
_VR_OPT81_PRESTART_PATTERNS = frozenset({"OPT43", "OPT97"})
_VR_OPT81_DISCLOSURE = (
    "The publisher of this skill sells CI runners. This finding compares your own "
    "runs on runner classes you already use (A1), or names a class of lever and asks "
    "you to benchmark before believing any number (A2); it never prices a runner.")
_VR_OPT81_RUNNER_CLASSES = (
    (re.compile(r"^starsling-(ubuntu|linux)(?:(?:-[\w.]+)+?(-(?P<size>\d+))?)?$", re.I),
     "starsling", "linux"),
    (re.compile(r"^starsling-windows(?:(?:-[\w.]+)+?(-(?P<size>\d+))?)?$", re.I),
     "starsling", "windows"),
    (re.compile(r"^starsling-macos(?:(?:-[\w.]+)+?(-(?P<size>\d+))?)?$", re.I),
     "starsling", "macos"),
    (re.compile(r"^ubuntu-(latest|\d{2}\.\d{2})(-arm)?-(?P<size>\d+)-?cores?$", re.I),
     "github-larger", "linux"),
    (re.compile(r"^windows-(latest|\d{4}|11)(-arm)?-(?P<size>\d+)-?cores?$", re.I),
     "github-larger", "windows"),
    (re.compile(r"^macos-(latest|\d+)-(?P<size>x?large)$", re.I), "github-larger", "macos"),
    (re.compile(r"^ubuntu-slim$", re.I), "github-slim", "linux"),
    (re.compile(r"^ubuntu-(latest|\d{2}\.\d{2})(-arm)?$", re.I),
     "github-standard", "linux"),
    (re.compile(r"^windows-(latest|\d{4}|11-arm)$", re.I), "github-standard", "windows"),
    (re.compile(r"^macos-(latest|\d+)(-intel)?$", re.I), "github-standard", "macos"),
)
_VR_OPT81_RUNNER_ARCH = (
    (re.compile(r"(^|-)arm(64)?(-|$)", re.I), "arm64"),
    (re.compile(r"^macos-(latest|\d+)-xlarge$", re.I), "arm64"),
    (re.compile(r"^macos-(latest|\d+)-(large|intel)$", re.I), "x64"),
    (re.compile(r"^macos-([0-9]|1[0-3])$", re.I), "x64"),
    (re.compile(r"^macos-(latest|\d+)$", re.I), "arm64"),
)
_VR_OPT81_NUMBER_RE = re.compile(
    r"(?<![\w-])\d+(?:\.\d+)?\s*(?:s|sec|secs|seconds|m|min|mins|minutes|h|hours|%)"
    r"(?![\w-])|runner-min|~\s*\d|\$\s*\d", re.I)
_VR_OPT81_INSTALL_SENTENCE = "installing the StarSling GitHub app"
_VR_OPT81_LOG_CHECKED = "no log-level lever matched this pole's log"
_VR_OPT81_RUNNER_MIN_LINE = "**Runner-minute effect:**"
_VR_OPT81_RUNNER_COST_LINE = "**Runner-cost effect:**"


_VR_OPT81_RUNNER_MIN_UNKNOWN = (
    "unknown: a different runner class bills differently and this audit carries no "
    "rate table")
_VR_OPT81_CODE_SPAN_RE = re.compile(r"`[^`\n]*`")


def _vr_opt81_number_in(text: str) -> "re.Match[str] | None":
    return _VR_OPT81_NUMBER_RE.search(_VR_OPT81_CODE_SPAN_RE.sub("``", text or ""))


def _vr_opt81_label_arch(tok: str) -> str:
    for rx, arch in _VR_OPT81_RUNNER_ARCH:
        if rx.search(tok):
            return arch
    return "x64"


def _vr_opt81_numeric_size_rank(rc: "tuple[str, str, str, str] | None") -> "int | None":
    if rc is None or not str(rc[3]).isdigit():
        return None
    value = int(rc[3])
    return value if value > 0 else None


_VR_OPT81_DOWNSIZE_PINNED_ROUTE_RE = re.compile(
    r"(?<![a-z0-9])(pin(ned)?|frozen|freeze|compat(ibility)?|legacy|release[sd]?|"
    r"publish(ing)?|deploy(s|ment)?)(?![a-z0-9])", re.I)


def _vr_opt81_size_stripped_label(label: object) -> "str | None":
    out: list[str] = []
    for tok in str(label or "").split():
        for rx, _cls, _os in _VR_OPT81_RUNNER_CLASSES:
            m = rx.match(tok)
            if m:
                if m.groupdict().get("size"):
                    tok = tok[:m.start("size")] + "<size>" + tok[m.end("size"):]
                break
        out.append(tok.lower())
    return " ".join(sorted(out)) or None


def _vr_opt81_runner_class(label: object) -> "tuple[str, str, str, str] | None":
    toks = [t for t in str(label or "").split() if t]
    if not toks:
        return None
    found: set = set()
    for tok in toks:
        for rx, cls, os_ in _VR_OPT81_RUNNER_CLASSES:
            m = rx.match(tok)
            if m:
                size = str(m.groupdict().get("size") or "").lower()
                found.add((cls, os_, _vr_opt81_label_arch(tok), size))
                break
    if "self-hosted" in {t.lower() for t in toks} and not any(
            f[0] == "starsling" for f in found):
        return None
    if len(found) != 1:
        return None
    return next(iter(found))


def _vr_opt81_utc(value: str):
    from datetime import datetime, timezone
    if not value:
        return None
    try:
        t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo is not None else t.replace(tzinfo=timezone.utc)


def _vr_opt81_step_sha(names: list) -> str:
    import hashlib
    return hashlib.sha256("\n".join(str(n) for n in names).encode("utf-8")).hexdigest()[:16]


def _vr_opt81_toks(s: str) -> frozenset:
    return frozenset(t for t in re.split(r"[^a-z0-9]+", (s or "").lower()) if t)


def _opt81_a1_rederived(f: dict, data: "dict | None" = None) -> list[str]:
    fid = str(f.get("id") or "?")
    fr = _as_dict(f.get("faster_runner"))
    if fr.get("kind") == "opt81_downsize":
        return _opt81_downsize_rederived(f)
    out: list[str] = []
    rows = [r for r in _as_list(fr.get("rows")) if isinstance(r, dict)]
    by_label: dict[str, list[dict]] = {}
    for r in rows:
        by_label.setdefault(str(r.get("label") or ""), []).append(r)
    slow, fast = _as_dict(fr.get("slow")), _as_dict(fr.get("fast"))
    ls, lf = str(slow.get("label") or ""), str(fast.get("label") or "")
    if set(by_label) != {ls, lf} or ls == lf:
        return [f"OPT81 {fid}: the stamped rows carry labels {sorted(by_label)}, not the "
                f"two compared labels `{ls}` and `{lf}`"]
    p50: dict[str, float] = {}
    for side, lb in (("slow", ls), ("fast", lf)):
        durs = [_num(r.get("duration_s")) for r in by_label[lb]]
        if any(d is None or d <= 0 for d in durs):
            out.append(f"OPT81 {fid}: a `{lb}` row has no positive duration")
            continue
        n = len(durs)
        st = slow if side == "slow" else fast
        if st.get("n") != n:
            out.append(f"OPT81 {fid}: {side} n is {st.get('n')!r}, the rows give {n}")
        if n < _VR_OPT81_MIN_SAMPLES_PER_LABEL:
            out.append(f"OPT81 {fid}: `{lb}` has {n} sample(s), below the "
                       f"{_VR_OPT81_MIN_SAMPLES_PER_LABEL} the comparison requires")
        p = round(_vr_percentile([float(d) for d in durs], 50), 1)
        p50[side] = p
        if abs((_num(st.get("p50_s")) or -1.0) - p) > 0.05:
            out.append(f"OPT81 {fid}: {side} p50_s {st.get('p50_s')!r} does not "
                       f"re-derive (the rows give {p})")
        rc = _vr_opt81_runner_class(lb)
        if rc is None:
            out.append(f"OPT81 {fid}: `{lb}` cannot be classified by size, so it "
                       "cannot be compared")
        elif (st.get("class"), st.get("os"), st.get("arch"), st.get("size")) != rc:
            out.append(f"OPT81 {fid}: `{lb}` is stamped {st.get('class')}/{st.get('os')}/"
                       f"{st.get('arch')}/{st.get('size')!r} but classifies as "
                       f"{rc[0]}/{rc[1]}/{rc[2]}/{rc[3]!r}")
    if out:
        return out
    cs, cf = _vr_opt81_runner_class(ls), _vr_opt81_runner_class(lf)
    if cs[1] != cf[1]:
        out.append(f"OPT81 {fid}: `{ls}` and `{lf}` run different operating systems")
    if cs[2] != cf[2]:
        out.append(f"OPT81 {fid}: `{ls}` and `{lf}` use different processor "
                   f"architectures ({cs[2]}, {cf[2]}); the gap would measure the "
                   "architecture, not the runner")
    if (cs[0], cs[3]) == (cf[0], cf[3]):
        out.append(f"OPT81 {fid}: `{ls}` and `{lf}` are the same runner class "
                   f"({cs[0]}); that is an image-version comparison")
    names = [str(n) for n in _as_list(fr.get("step_names"))]
    sha = _vr_opt81_step_sha(names)
    if fr.get("step_list_sha") != sha:
        out.append(f"OPT81 {fid}: step_list_sha does not match the stamped step names")
    if any(r.get("step_list_sha") != sha for r in rows):
        out.append(f"OPT81 {fid}: not every compared run executed the same step list")
    if p50["slow"] <= p50["fast"]:
        out.append(f"OPT81 {fid}: `{ls}` is stamped slower but its median is not")
    gap = round(p50["slow"] - p50["fast"], 1)
    floor = round(max(_VR_OPT81_MIN_GAP_S, _VR_OPT81_MIN_GAP_FRAC * p50["slow"]), 1)
    if abs((_num(fr.get("gap_s")) or -1.0) - gap) > 0.05:
        out.append(f"OPT81 {fid}: gap_s {fr.get('gap_s')!r} does not re-derive ({gap})")
    if abs((_num(fr.get("floor_s")) or -1.0) - floor) > 0.05:
        out.append(f"OPT81 {fid}: floor_s {fr.get('floor_s')!r} does not re-derive ({floor})")
    if gap < floor:
        out.append(f"OPT81 {fid}: the {gap}s gap is below its {floor}s floor")
    for key, want in (("min_samples_per_label", _VR_OPT81_MIN_SAMPLES_PER_LABEL),
                      ("min_gap_s", _VR_OPT81_MIN_GAP_S),
                      ("min_gap_frac", _VR_OPT81_MIN_GAP_FRAC)):
        if _num(fr.get(key)) != float(want):
            out.append(f"OPT81 {fid}: stamped {key} {fr.get(key)!r} is not {want}")
    ids = {lb: {r.get("run_id") for r in by_label[lb] if r.get("run_id") is not None}
           for lb in (ls, lf)}
    shared = ids[ls] & ids[lf]
    matrix = bool(shared) and 2 * len(shared) >= min(len(ids[ls]), len(ids[lf]))
    if fr.get("runner_matrix") is not matrix:
        out.append(f"OPT81 {fid}: runner_matrix {fr.get('runner_matrix')!r} does not "
                   f"re-derive from the rows' run ids ({matrix})")
    spans: dict[str, tuple] = {}
    for lb in (ls, lf):
        ts = [_vr_opt81_utc(str(r.get("at") or "")) for r in by_label[lb]]
        spans[lb] = (None, None) if (not ts or None in ts) else (min(ts), max(ts))
    if not matrix:
        (s0, s1), (f0, f1) = spans[ls], spans[lf]
        if None in (s0, s1, f0, f1) or not (s0 <= f1 and f0 <= s1):
            out.append(f"OPT81 {fid}: `{ls}` and `{lf}` ran in different periods (or "
                       "a run time is missing), so the gap is not a runner comparison")
    for side, lb in (("slow", ls), ("fast", lf)):
        st = slow if side == "slow" else fast
        lo, hi = spans[lb]
        if lo is not None and (_vr_opt81_utc(str(st.get("first_run_at") or "")) != lo
                               or _vr_opt81_utc(str(st.get("last_run_at") or "")) != hi):
            out.append(f"OPT81 {fid}: {side} first_run_at/last_run_at do not re-derive "
                       "from the rows")
    pre = _num(fr.get("credited_pre_cascade_s"))
    n_slow, n_fast = len(by_label[ls]), len(by_label[lf])
    if pre is None or pre < 0 or pre > gap + 0.05:
        out.append(f"OPT81 {fid}: credited_pre_cascade_s {fr.get('credited_pre_cascade_s')!r} "
                   f"exceeds the measured {gap}s gap")
    elif pre > 0 and matrix:
        out.append(f"OPT81 {fid}: wall-clock pre-credited on a runner matrix (both legs "
                   "run in every run)")
    elif pre > 0 and not (fr.get("job_is_workflow_long_pole") is True
                          and n_slow > n_fast):
        out.append(f"OPT81 {fid}: wall-clock pre-credited on a job that is not its "
                   "workflow's long pole on the slower label (strictly more runs on "
                   "the slower label)")
    elif pre > 0:
        pole_label = str(fr.get("pole_runner_label") or "")
        timing = _as_dict(_as_dict(_as_dict(_as_dict(data).get("per_workflow_timing"))
                                   .get(str(f.get("workflow_file") or "")))
                          .get("job_runner"))
        job = str(fr.get("job") or "")
        if pole_label != ls:
            out.append(f"OPT81 {fid}: wall-clock pre-credited, but the stamped pole "
                       f"label `{pole_label}` is not the slower label `{ls}`; the gap "
                       "does not describe the population the pole's median is "
                       "measured on")
        elif job in timing and str(timing[job]) != ls:
            out.append(f"OPT81 {fid}: wall-clock pre-credited, but per_workflow_timing "
                       f"measures the pole on `{timing[job]}`, not the slower label "
                       f"`{ls}`; the gap does not describe that population")
    wc = _num(f.get("wall_clock_p50_s")) or 0.0
    if wc > (pre or 0.0) + 0.05:
        out.append(f"OPT81 {fid}: wall_clock_p50_s {wc} exceeds its pre-cascade credit")
    if f.get("runner_min_saving") is not None:
        out.append(f"OPT81 {fid}: an A1 finding carries a runner-minute saving; a "
                   "different runner class bills differently and none may be stated")
    return out


def _opt81_downsize_rederived(f: dict) -> list[str]:
    fid = str(f.get("id") or "?")
    fr = _as_dict(f.get("faster_runner"))
    out: list[str] = []
    rows = [r for r in _as_list(fr.get("rows")) if isinstance(r, dict)]
    by_label: dict[str, list[dict]] = {}
    for row in rows:
        by_label.setdefault(str(row.get("label") or ""), []).append(row)
    large, small = _as_dict(fr.get("large")), _as_dict(fr.get("small"))
    ll, sl = str(large.get("label") or ""), str(small.get("label") or "")
    if set(by_label) != {ll, sl} or ll == sl:
        return [f"OPT81 {fid}: the stamped rows carry labels {sorted(by_label)}, not "
                f"the large and small labels `{ll}` and `{sl}`"]

    stats: dict[str, tuple[float, tuple]] = {}
    for side, label, stamp in (("large", ll, large), ("small", sl, small)):
        durations = [_num(row.get("duration_s")) for row in by_label[label]]
        if any(value is None or value <= 0 for value in durations):
            out.append(f"OPT81 {fid}: a `{label}` row has no positive duration")
            continue
        n = len(durations)
        if n < _VR_OPT81_DOWNSIZE_MIN_SAMPLES_PER_LABEL:
            out.append(f"OPT81 {fid}: `{label}` has {n} sample(s), below the "
                       f"{_VR_OPT81_DOWNSIZE_MIN_SAMPLES_PER_LABEL} required")
        if stamp.get("n") != n:
            out.append(f"OPT81 {fid}: {side} n is {stamp.get('n')!r}, rows give {n}")
        median = round(_vr_percentile([float(value) for value in durations], 50), 1)
        if abs((_num(stamp.get("p50_s")) or -1.0) - median) > 0.05:
            out.append(f"OPT81 {fid}: {side} p50_s does not re-derive ({median})")
        rc = _vr_opt81_runner_class(label)
        if rc is None:
            out.append(f"OPT81 {fid}: `{label}` cannot be classified")
            continue
        if (stamp.get("class"), stamp.get("os"), stamp.get("arch"),
                stamp.get("size")) != rc:
            out.append(f"OPT81 {fid}: {side} runner classification does not re-derive")
        stats[side] = (median, rc)
    if out or set(stats) != {"large", "small"}:
        return out

    large_p50, large_rc = stats["large"]
    small_p50, small_rc = stats["small"]
    large_rank, small_rank = (_vr_opt81_numeric_size_rank(large_rc),
                              _vr_opt81_numeric_size_rank(small_rc))
    if (large_rc[:3] != small_rc[:3] or large_rank is None or small_rank is None
            or small_rank >= large_rank):
        out.append(f"OPT81 {fid}: labels are not two explicit ascending sizes of one "
                   "runner class and platform")
    if fr.get("runner_matrix"):
        out.append(f"OPT81 {fid}: a size matrix (both sizes in every run) is never a "
                   "downsize candidate")
    if _vr_opt81_size_stripped_label(ll) != _vr_opt81_size_stripped_label(sl):
        out.append(f"OPT81 {fid}: `{ll}` and `{sl}` are two images, not two sizes of "
                   "one image")
    if _VR_OPT81_DOWNSIZE_PINNED_ROUTE_RE.search(str(fr.get("job") or "")) or \
            _VR_OPT81_DOWNSIZE_PINNED_ROUTE_RE.search(
                str(fr.get("workflow_file") or "").rsplit("/", 1)[-1]):
        out.append(f"OPT81 {fid}: a pinned, frozen, compatibility or release route "
                   "is never a downsize candidate")
    if fr.get("large_size_rank") != large_rank or fr.get("small_size_rank") != small_rank:
        out.append(f"OPT81 {fid}: stamped runner size ranks do not re-derive")
    delta_frac = ((small_p50 - large_p50) / large_p50
                  if large_p50 > 0 else float("inf"))
    if abs(delta_frac) > _VR_OPT81_DOWNSIZE_MAX_ABS_DELTA_FRAC + 0.00005:
        out.append(f"OPT81 {fid}: the smaller runner is {delta_frac:.1%} apart, above "
                   f"the {_VR_OPT81_DOWNSIZE_MAX_ABS_DELTA_FRAC:.0%} limit")
    if abs((_num(fr.get("slowdown_frac")) or 0.0) - round(delta_frac, 4)) > 0.00005:
        out.append(f"OPT81 {fid}: slowdown_frac does not re-derive")
    if _num(fr.get("max_abs_delta_frac")) != _VR_OPT81_DOWNSIZE_MAX_ABS_DELTA_FRAC:
        out.append(f"OPT81 {fid}: max_abs_delta_frac is not the verifier's limit")
    if _num(fr.get("min_samples_per_label")) != \
            float(_VR_OPT81_DOWNSIZE_MIN_SAMPLES_PER_LABEL):
        out.append(f"OPT81 {fid}: min_samples_per_label is not the verifier's limit")

    names = [str(name) for name in _as_list(fr.get("step_names"))]
    sha = _vr_opt81_step_sha(names)
    if fr.get("step_list_sha") != sha or any(
            row.get("step_list_sha") != sha for row in rows):
        out.append(f"OPT81 {fid}: compared runs did not execute the same stamped steps")

    effect = _as_dict(f.get("runner_cost_effect"))
    if effect != {"direction": "unsized", "reason": _VR_OPT81_DOWNSIZE_UNSIZED_REASON}:
        out.append(f"OPT81 {fid}: a downsize's runner-cost effect must be unsized "
                   f"(\"{_VR_OPT81_DOWNSIZE_UNSIZED_REASON}\"), never a price or a "
                   f"sized fraction ({effect!r})")
    if f.get("runner_min_unsized_reason") != _VR_OPT81_DOWNSIZE_UNSIZED_REASON:
        out.append(f"OPT81 {fid}: runner_min_unsized_reason is missing or altered, so "
                   "the group heading would read `no bill saving`")
    for field in ("evidence", "size_note"):
        text = str(f.get(field) or "")
        if _VR_OPT81_DOWNSIZE_COST_EFFECT not in text:
            out.append(f"OPT81 {fid}: its {field} does not state "
                       f"\"{_VR_OPT81_DOWNSIZE_COST_EFFECT}\"")
    if _VR_OPT81_DOWNSIZE_SAME_SPEED not in str(f.get("evidence") or "").lower():
        out.append(f"OPT81 {fid}: its evidence does not state "
                   f"\"{_VR_OPT81_DOWNSIZE_SAME_SPEED}\"")
    m = _VR_OPT81_PRICING_RE.search(json.dumps(f, sort_keys=True, default=str))
    if m:
        out.append(f"OPT81 {fid}: a downsize finding carries a price (`{m.group(0)}`); "
                   "ci-speedup never prices a runner")
    if _as_dict(fr.get("runner_cost_effect")) != effect:
        out.append(f"OPT81 {fid}: the stamped runner-cost effects disagree")
    if "runner_minute_effect" in f or "runner_minute_effect" in fr:
        out.append(f"OPT81 {fid}: downsize advice states a runner-minute effect; its "
                   "saving is a runner-cost (price) difference")
    if (_num(f.get("wall_clock_p50_s")) or 0.0) != 0.0:
        out.append(f"OPT81 {fid}: downsize advice must not credit merge wait")
    if f.get("runner_min_saving") is not None:
        out.append(f"OPT81 {fid}: downsize advice carries a monthly runner-minute claim")
    return out


def _opt81_a2_rederived(f: dict, data: dict) -> list[str]:
    fid = str(f.get("id") or "?")
    fr = _as_dict(f.get("faster_runner"))
    out: list[str] = []
    if (_num(f.get("wall_clock_p50_s")) or 0.0) > 0:
        out.append(f"OPT81 {fid}: an A2 advisory carries wall_clock_p50_s > 0")
    if f.get("runner_min_saving") is not None:
        out.append(f"OPT81 {fid}: an A2 advisory carries a runner_min_saving")
    if not f.get("advisory"):
        out.append(f"OPT81 {fid}: an A2 advisory is not marked advisory")
    if _vr_opt81_number_in(str(f.get("evidence") or "")):
        out.append(f"OPT81 {fid}: an A2 advisory's evidence states a number")
    rc = _vr_opt81_runner_class(fr.get("runner_label"))
    if rc is None or rc[0] != "github-standard":
        out.append(f"OPT81 {fid}: A2 fires only on a standard GitHub-hosted label, not "
                   f"`{fr.get('runner_label')}`")
    job = str(fr.get("job") or "")
    wf = _wf_base(str(f.get("workflow_file") or ""))
    jt = _vr_opt81_toks(job)
    timing = _as_dict(_as_dict(data.get("per_workflow_timing")).get(
        str(f.get("workflow_file") or "")))
    job_p50 = _num(_as_dict(timing.get("job_p50")).get(job)) or 0.0
    for g in _as_list(data.get("findings")):
        if not isinstance(g, dict) or g is f or g.get("pattern") == "OPT81":
            continue
        if _wf_base(str(g.get("workflow_file") or "")) != wf:
            continue
        if not any(str(j) == job or _vr_opt81_toks(str(j)) == jt
                   for j in _as_list(g.get("affected_jobs"))):
            continue
        pat = str(g.get("pattern") or "")
        if pat in _VR_OPT81_CHEAPER_STRUCTURAL:
            out.append(f"OPT81 {fid}: {pat} already addresses `{job}`, so the "
                       "last-resort advisory must not fire")
        if pat == "OPT24":
            out.append(f"OPT81 {fid}: a sharding finding already addresses `{job}`")
        wc = _num(g.get("wall_clock_p50_s")) or 0.0
        if (pat not in _VR_OPT81_PRESTART_PATTERNS and not g.get("advisory")
                and job_p50 > 0
                and wc >= _VR_OPT81_COVERED_FRAC * job_p50):
            out.append(f"OPT81 {fid}: {pat} already credits {wc}s on `{job}`, at least "
                       "half its median")
        if pat == "OPT79" and wc >= _VR_OPT81_CACHE_LEVER_MIN_S:
            out.append(f"OPT81 {fid}: a net-negative cache already addresses `{job}`")
    for r in _as_list(data.get(_VR_OPT79_UNCREDITED_DOC_KEY)):
        if not isinstance(r, dict):
            continue
        if _wf_base(str(r.get("workflow_file") or "")) != wf:
            continue
        rj = str(r.get("job") or "")
        if not (rj == job or _vr_opt81_toks(rj) == jt):
            continue
        if (_num(r.get("waste_s")) or 0.0) >= _VR_OPT81_CACHE_LEVER_MIN_S:
            out.append(f"OPT81 {fid}: a net-negative cache ({r.get('waste_s')}s per "
                       f"hit) already addresses `{job}`")
    return out


def _opt81_rendered_block(report: str, fid: str) -> "tuple[int, str]":
    anchor = f'<a id="opt81-{re.sub(r"[^A-Za-z0-9_.:-]+", "_", fid)}"></a>'
    n = report.count(anchor)
    if not n:
        return 0, ""
    start = report.index(anchor) + len(anchor)
    nxt = [i for i in (report.find('<a id="', start), report.find("\n## ", start))
           if i >= 0]
    return n, report[start:min(nxt) if nxt else len(report)]


def check_opt81_runner_comparison_rederived(report: str,
                                            findings_path: Path | None) -> Check:
    name = "OPT81 runner-class comparisons re-derive and carry the publisher disclosure"
    data, err = _load_findings_doc(findings_path)
    if err:
        return Check(name, True, err, skipped=True)
    found = [f for f in _as_list(data.get("findings"))
             if isinstance(f, dict) and f.get("pattern") == "OPT81"]
    if "<!-- ci-speedup:bmf enabled=false " in report:
        dollar_mark = _VR_BUDGET_RE.search(report)
        priced_admissions = set()
        if dollar_mark and dollar_mark[1] == "dollar":
            admitted, _, _ = _vr_budget_admissions(data, float(dollar_mark[2]))
            priced_admissions = {id(row) for row, _, _ in admitted}
        found = [f for f in found if id(f) in priced_admissions
                 or _as_dict(f.get("faster_runner")).get("kind") == "opt81_downsize"]
    if not found:
        if '<a id="opt81-' in report:
            return Check(name, False, "the report renders an OPT81 card, but the run "
                         "recorded no OPT81 finding")
        return Check(name, True, "no OPT81 findings")
    bad: list[str] = []
    for f in found:
        fid = str(f.get("id") or "?")
        fr = _as_dict(f.get("faster_runner"))
        half = fr.get("half")
        if fr.get("disclosure") != _VR_OPT81_DISCLOSURE:
            bad.append(f"OPT81 {fid}: the stamped disclosure is missing or altered")
        if half == "A1":
            bad.extend(_opt81_a1_rederived(f, data))
            if _VR_OPT81_DISCLOSURE not in str(f.get("evidence") or ""):
                bad.append(f"OPT81 {fid}: the evidence does not carry the disclosure")
        elif half == "A2":
            bad.extend(_opt81_a2_rederived(f, data))
        else:
            bad.append(f"OPT81 {fid}: neither the measured (A1) nor the advisory (A2) half")
            continue
        n, block = _opt81_rendered_block(report, fid)
        if n != 1:
            bad.append(f"OPT81 {fid}: rendered {n} time(s), not exactly once")
            continue
        card, _sep, fence = block.partition("```text")
        price = (_PRICING.quote_runner_move(f, data, classify=_vr_opt81_runner_class)
                 if _PRICING is not None and data.get("runner_pricing_version") == 1 else None)
        disclosure = _VR_OPT81_DISCLOSURE
        if price is not None:
            disclosure = disclosure.replace(
                "it never prices a runner.",
                "prices use published GitHub rates for the verified runner SKUs.")
            for line in _PRICING.move_cost_lines(price):
                if line not in card or line not in fence:
                    bad.append(f"OPT81 {fid}: its price or break-even time does not rederive")
        if disclosure not in card:
            bad.append(f"OPT81 {fid}: its rendered card does not carry the disclosure line")
        held = "advisory held back" in block
        if not held and disclosure not in fence:
            bad.append(f"OPT81 {fid}: its agent prompt does not carry the disclosure line")
        if half == "A1":
            downsize = fr.get("kind") == "opt81_downsize"
            s = _as_dict(fr.get("large") if downsize else fr.get("slow"))
            q = _as_dict(fr.get("small") if downsize else fr.get("fast"))
            for st in (s, q):
                want = f"at p50 {(_num(st.get('p50_s')) or 0):.0f}s"
                if want not in block:
                    bad.append(f"OPT81 {fid}: the card does not state `{want}` for "
                               f"`{st.get('label')}`")
            line_key = (_VR_OPT81_RUNNER_COST_LINE if downsize
                        else _VR_OPT81_RUNNER_MIN_LINE)
            rm_lines = [ln for ln in card.splitlines() if line_key in ln]
            if downsize:
                want_effect = f"{_VR_OPT81_DOWNSIZE_COST_EFFECT}."
                pm = _VR_OPT81_PRICING_RE.search(block)
                if pm:
                    bad.append(f"OPT81 {fid}: the downsize card or prompt carries a "
                               f"price (`{pm.group(0)}`); ci-speedup never prices a "
                               "runner")
                if _VR_OPT81_DOWNSIZE_SAME_SPEED not in card.lower():
                    bad.append(f"OPT81 {fid}: the downsize card does not state "
                               f"\"{_VR_OPT81_DOWNSIZE_SAME_SPEED}\"")
                if any(_VR_OPT81_RUNNER_MIN_LINE in ln for ln in card.splitlines()):
                    bad.append(f"OPT81 {fid}: the downsize card states a runner-minute "
                               "effect; its saving is a runner-cost difference")
            else:
                want_effect = ("the billed-minute distributions are shown with their "
                               "separate runner rates." if price is not None else
                               f"{_VR_OPT81_RUNNER_MIN_UNKNOWN}.")
            if len(rm_lines) != 1 or rm_lines[0].split(line_key, 1)[1] \
                    .strip() != want_effect:
                bad.append(f"OPT81 {fid}: the A1 card's "
                           f"{'runner-cost' if downsize else 'runner-minute'} line must say only "
                           f"\"{want_effect}\" ({rm_lines!r})")
        elif not held:
            can_run = _as_dict(f.get("faster_runner")).get("starsling_can_run") is not False
            if not can_run and _VR_OPT81_INSTALL_SENTENCE in block:
                bad.append(f"OPT81 {fid}: the A2 recipe names StarSling for a job it "
                           "has no runner for")
            if can_run and _VR_OPT81_INSTALL_SENTENCE not in block:
                bad.append(f"OPT81 {fid}: the A2 recipe omits the app-install prerequisite")
            if _VR_OPT81_LOG_CHECKED not in block:
                bad.append(f"OPT81 {fid}: the A2 card renders without its log-level "
                           "check having passed")
            m = _vr_opt81_number_in(_vr_strip_runner_cost_rule(block))
            if m:
                bad.append(f"OPT81 {fid}: the A2 card states a number (`{m.group(0)}`)")
    return Check(name, not bad,
                 f"{len(found)} OPT81 finding(s) re-derived and paired with the disclosure"
                 if not bad else "; ".join(bad[:6]))


_TRIAL_RARE_RE = re.compile(
    r"\*\*(?:Rarely the merge gate|Opt-in / rare|Required · path-conditional)")


def _dashless(text: str) -> str:
    return re.sub("[\u2012-\u2015\u2212]", "-", text)


def check_starsling_trial_suggestion(report: str, findings_path: Path | None) -> Check:
    name = "the StarSling trial is suggested exactly where the findings support it"
    data, err = _load_findings_doc(findings_path)
    if err:
        return Check(name, True, err, skipped=True)
    if _TRIAL is None:
        return Check(name, True, "the trial module is unavailable", skipped=True)
    offers = _TRIAL.trial_offers(data, classify=_vr_opt81_runner_class)
    want = {_TRIAL.anchor(o): "\n".join(
        _TRIAL.offer_lines(o, classify=_vr_opt81_runner_class)).strip() for o in offers}
    shown = re.findall(r'<a id="(starsling-trial-[^"]*)"></a>', report)
    bad = [f"`{a}` is suggested, but the findings do not support it"
           for a in shown if a not in want]
    bad += [f"`{a}` renders {shown.count(a)} times" for a in set(shown) if shown.count(a) > 1]
    bad += [f"`{a}` was reworded or its figures changed"
            for a in shown if a in want and want[a] not in report]
    sections = re.split(r'(?m)^<a id="pole-\d+"></a>$', report)[1:]
    top = []
    for section in sections:
        heading = section.lstrip().split("\n", 1)[0]
        for offer in offers:
            title = (f"`{Path(offer['workflow_file']).name}` ▸ "
                     f"`{_dashless(_strip_scope(offer['check']))}`")
            if title not in heading:
                continue
            if _TRIAL.anchor(offer) not in section:
                bad.append(f"{title} qualifies for a trial, but its section has none")
            if not top and not _TRIAL_RARE_RE.search(section):
                top = [f"> {_TRIAL.headline(offer)}"]
    heads = [ln for ln in report.splitlines() if ln.startswith("> **Also worth trying:**")]
    if heads != top:
        bad.append("the Bottom line does not carry the first suggested trial, once")
    return Check(name, not bad, "; ".join(bad[:6]) or f"{len(shown)} trial(s) suggested")


def check_no_rate_derived_dollars(report: str, findings_path: Path | None = None) -> Check:
    name = "no rate-derived dollars on the minutes surfaces"
    data, err = _load_findings_doc(findings_path)
    allowed = set()
    capacity_prices = Counter()
    if not err and _PRICING is not None and data.get("runner_pricing_version") == 1:
        ranked = _tier2_visible_ranked(data)
        sections = {fid: _nonfence_markdown_lines(body)
                    for fid, _, body in _tier2_marker_sections(report)}
        for i, finding in enumerate(ranked, 1):
            line = _tier2_expected_capacity_line(finding, data)
            if line and "$" in line and line in sections.get(_tier2_id(finding, i), []):
                capacity_prices[line] += 1
        budget = _VR_BUDGET_RE.search(report)
        monthly = _vr_dollar_basis(data)
        admitted_ids = set()
        if monthly is not None and budget and budget[1] == "dollar":
            percent = float(budget[2])
            admitted, used, limit = _vr_budget_admissions(data, percent)
            admitted_ids.update(id(finding) for finding, _, _ in admitted)
            allowed.add(f"Runner-dollar budget: ${used:.2f} of ${limit:.2f} per month used "
                        f"({_vr_budget_number(percent)}% of ${float(monthly):.2f} measured monthly "
                        "compute valued at published GitHub rates).")
            if admitted:
                allowed.add("## Runner-dollar budget admissions")
            for finding, cost, samples in admitted:
                fid = re.sub(r"[^A-Za-z0-9_.:-]+", "_",
                             str(finding.get("id") or finding.get("pattern") or "finding"))
                sign = "-" if cost < 0 else "+" if cost > 0 else ""
                allowed.add(f"| `{fid}` | {sign}${abs(cost):.4f}/mo "
                            f"(estimate from {samples} sampled runs) |")
        bmf = "<!-- ci-speedup:bmf enabled=true " in report
        for finding in _as_list(data.get("findings")):
            if (isinstance(finding, dict) and finding.get("pattern") == "OPT81"
                    and (bmf or id(finding) in admitted_ids)):
                quote = _PRICING.quote_runner_move(finding, data, classify=_vr_opt81_runner_class)
                if quote is not None:
                    allowed.update("- " + line for line in _PRICING.move_cost_lines(quote))
    if not err and _TRIAL is not None:
        for offer in _TRIAL.trial_offers(data, classify=_vr_opt81_runner_class):
            allowed.update(_TRIAL.offer_lines(offer, classify=_vr_opt81_runner_class))
            allowed.add(f"> {_TRIAL.headline(offer)}")
    if not err and _PRICING is not None:
        allowed.update(
            _PRICING.fork_compute_exposure_line(f, data, classify=_vr_opt81_runner_class)
            for f in _as_list(data.get("findings"))
            if isinstance(f, dict) and f.get("pattern") == "OPT126"
            and isinstance(f.get("personal_fork_actions"), dict))
    hits: list[str] = []
    for line in _nonfence_markdown_lines(report):
        if line in allowed:
            continue
        if capacity_prices[line] > 0:
            capacity_prices[line] -= 1
            continue
        scrubbed = _BACKTICK_SPAN_RE.sub("", line)
        scrubbed = scrubbed.replace(_SANCTIONED_PRICING_PHRASE, "")
        if _RATE_DERIVED_DOLLAR_RE.search(scrubbed):
            hits.append(line.strip()[:100])
    if hits:
        return Check(name, False,
                     "rate-derived dollar/USD token(s) on a minutes surface: "
                     + " | ".join(hits[:4]))
    return Check(name, True, "no rate-derived dollar tokens on the minutes surfaces")


_VR_DEFAULT_BRANCH_PUSH_SAMPLE_MAX = 10
_VR_PUSH_LABEL_WIDTH = 33


def _vr_push_label(name: str) -> str:
    clean = _strip_scope(name)
    return (clean if len(clean) <= _VR_PUSH_LABEL_WIDTH
            else clean[:_VR_PUSH_LABEL_WIDTH - 1] + "…")


def check_default_branch_push_lane_isolated(
        report: str, findings_path: Path | None = None) -> Check:
    name = "default-branch push lane is isolated"
    data, err = _load_findings_doc(findings_path)
    if err:
        return Check(name, True, err, skipped=True)
    lane = _as_dict(data.get("default_branch_push_lane"))
    if not lane:
        return Check(name, True, "no default-branch push lane stamped", skipped=True)

    failures: list[str] = []
    marker = "<!-- ci-speedup:default-branch-push-lane -->"
    marker_n = report.count(marker)
    start = report.find(marker)
    end = report.find("\n---", start + len(marker)) if start >= 0 else -1
    block = report[start:end if end >= 0 else len(report)] if start >= 0 else ""
    summary_block = block.split("### 🔬 Slowest push-job drill", 1)[0]
    if marker_n != 1:
        failures.append(f"push-lane marker rendered {marker_n} times, not once")
    if "After merge, not a merge gate" not in block:
        failures.append("the lane title does not say `After merge, not a merge gate`")

    finding_details = re.findall(
        r"<details>\s*<summary><strong>OPT\d+\b.*?</details>",
        report, re.DOTALL)
    for details in finding_details:
        if "**Where:**" in details and "**Activity:**" not in details:
            failures.append("a finding group omits its workflow activity")
            break

    non_pr_events = {
        "release", "workflow_dispatch", "repository_dispatch", "schedule", "push", "tag"
    }
    lane_groups: dict[str, set[str]] = {}
    for finding in _as_list(data.get("findings")):
        if not isinstance(finding, dict):
            continue
        duplicate = _as_dict(finding.get("opt12_duplicate_test_work"))
        rows = [
            row for row in _as_list(duplicate.get("rows"))
            if isinstance(row, dict)
        ]
        if duplicate and rows:
            duplicate_seconds: list[float] = []
            wall_seconds: list[float] = []
            same_workflow = duplicate.get("same_workflow") is True
            for row in rows:
                duplicate_s = _num(row.get("duplicate_s"))
                producer_s = _num(row.get("producer_completion_s"))
                wall_s = _num(row.get("workflow_run_wall_s"))
                if duplicate_s is None or producer_s is None or wall_s is None:
                    failures.append("a duplicate-test sizing row is incomplete")
                    continue
                expected_wall = 0.0 if same_workflow else max(0.0, duplicate_s - producer_s)
                if abs(wall_s - expected_wall) > 0.001:
                    failures.append(
                        f"duplicate-test workflow_run wall {wall_s:g}s != {expected_wall:g}s")
                duplicate_seconds.append(duplicate_s)
                wall_seconds.append(expected_wall)
            if duplicate_seconds:
                expected_duplicate = round(statistics.median(duplicate_seconds), 3)
                expected_wall = round(statistics.median(wall_seconds), 3)
                if _num(duplicate.get("duplicate_p50_s")) != expected_duplicate:
                    failures.append("duplicate-test p50 duration was not re-derived from rows")
                if _num(duplicate.get("workflow_run_wall_p50_s")) != expected_wall:
                    failures.append("duplicate-test workflow_run wall p50 was not re-derived")
                pushes = int(_num(duplicate.get("pushes_30d")) or 0)
                if pushes != int(_num(lane.get("pushes_30d")) or 0):
                    failures.append("duplicate-test push count drifted from the push lane")
                expected_minutes = (
                    round(math.ceil(expected_duplicate / 60.0) * pushes, 1)
                    if pushes > 0 else None)
                if _num(duplicate.get("runner_min_saving")) != expected_minutes:
                    failures.append("duplicate-test stamped runner minutes were not re-derived")
                if _num(finding.get("runner_min_saving")) != expected_minutes:
                    failures.append("duplicate-test finding runner minutes were not re-derived")
        lanes = sorted({str(value) for value in _as_list(finding.get("workflow_lanes"))})
        if not lanes or not set(lanes) <= non_pr_events:
            continue
        push_scopes = {
            str(value) for value in _as_list(finding.get("workflow_push_scopes"))
        }
        if ("push" in lanes
                and (not push_scopes
                     or not push_scopes <= {"tag_only", "default_branch_only"})):
            continue
        wall = _num(finding.get("wall_clock_p50_s")) or 0.0
        if wall > 0:
            failures.append("a non-PR lane finding retains merge-gate wall-clock credit")
        lane_groups.setdefault(str(finding.get("pattern") or ""), set()).update(lanes)
    for pattern, lanes in lane_groups.items():
        ordered = sorted(lanes)
        label = ", ".join(ordered).replace("_", " ")
        label += " lane only" if len(ordered) == 1 else " lanes"
        grouped_lanes = sorted({
            str(value)
            for finding in _as_list(data.get("findings"))
            if isinstance(finding, dict) and finding.get("pattern") == pattern
            for value in _as_list(finding.get("workflow_lanes"))
            if str(value)
        })
        grouped_label = ", ".join(grouped_lanes).replace("_", " ")
        grouped_label += " lane only" if len(grouped_lanes) == 1 else " lanes"
        matching_groups = [
            details for details in finding_details
            if (not pattern or f"<strong>{pattern} -" in details)
        ]
        push_route = any(
            isinstance(finding, dict)
            and finding.get("pattern") == pattern
            and finding.get("lane") == "push"
            for finding in _as_list(data.get("findings")))
        if (not any(
                label in details or grouped_label in details
                for details in matching_groups)
                and not (push_route and f"**Catalog route:** {pattern}." in block)):
            failures.append(
                f"report omits the static finding group's {label} tag")

    held_back = "<!-- ci-speedup:bmf enabled=false " in report
    unsized_patterns = sorted({
        str(f.get("pattern") or "")
        for f in _as_list(data.get("findings"))
        if isinstance(f, dict) and f.get("runner_min_unsized_reason")
        and not _num(f.get("runner_min_saving"))
        and not (held_back and _vr_bmf_held_back(f))
    } - {""})
    for pattern in unsized_patterns:
        if any(line.startswith(f"<summary><strong>{pattern} - ")
               and "no bill saving" in line for line in report.splitlines()):
            failures.append(f"{pattern} group heading reads `no bill saving` for an "
                            "unsized saving")

    cap = int(_num(lane.get("sample_cap")) or 0)
    sampled = int(_num(lane.get("sampled_push_count")) or 0)
    if cap != _VR_DEFAULT_BRANCH_PUSH_SAMPLE_MAX:
        failures.append(
            f"sample cap {cap} != pinned cap {_VR_DEFAULT_BRANCH_PUSH_SAMPLE_MAX}")
    if sampled < 0 or sampled > _VR_DEFAULT_BRANCH_PUSH_SAMPLE_MAX:
        failures.append(f"sampled_push_count {sampled} exceeds the bounded cohort")
    zero_line = "no eligible completed pushes to the default branch were sampled"
    status = str(lane.get("status") or "")
    if status in {"default_branch_unknown", "run_list_incomplete"}:
        disclosure = {
            "default_branch_unknown": "default branch could not be determined",
            "run_list_incomplete": "push run-list coverage was incomplete",
        }[status]
        if disclosure not in summary_block:
            failures.append(f"{status} lane lacks its coverage disclosure")
        if zero_line in block.lower():
            failures.append("unknown push coverage is rendered as a factual zero")
        return Check(
            name, not failures,
            "; ".join(failures) if failures else f"{status} is disclosed, not zeroed")
    if status != "complete":
        if status != "frequency_incomplete":
            failures.append(f"push lane has unknown collection status {status!r}")
    pushes_30d = int(_num(lane.get("pushes_30d")) or 0)
    push_word = "push" if pushes_30d == 1 else "pushes"
    frequency_line = ((f"At least {pushes_30d} {push_word} to the default branch"
                       if status == "frequency_incomplete" else
                       f"{pushes_30d} {push_word} to the default branch in the last 30 days"))
    if frequency_line not in summary_block:
        failures.append("push lane omits its 30-day default-branch frequency")
    rare = lane.get("rare") is True
    if status == "frequency_incomplete" and rare:
        failures.append("an incomplete push frequency is marked rare")
    elif status == "complete" and rare != (pushes_30d < 8):
        failures.append("push lane rare stamp disagrees with its 30-day frequency")
    if rare and "rare" not in summary_block.lower():
        failures.append("rare push lane lacks its uncredited disclosure")
    if sampled == 0:
        if zero_line not in block.lower():
            failures.append("an empty eligible push cohort lacks its explicit zero line")
        return Check(
            name, not failures,
            "; ".join(failures) if failures else "zero-push lane is explicit and isolated")

    facts = [
        fact for fact in _as_list(lane.get("facts"))
        if isinstance(fact, dict) and fact.get("partial") is not True
        and (_num(fact.get("wall_s")) or 0) > 0
    ]
    if not facts:
        unavailable = "no complete commit-wide timing fact was available" in block
        if not unavailable:
            failures.append("sampled pushes have neither complete facts nor a coverage line")
        return Check(
            name, not failures,
            "; ".join(failures) if failures else
            "pushes sampled; shared commit-wall facts were unavailable and disclosed")

    def percentile(values: list[float], pct: float) -> float:
        values = sorted(values)
        k = (len(values) - 1) * pct / 100.0
        lo, hi = int(k), min(int(k) + 1, len(values) - 1)
        return values[lo] + (values[hi] - values[lo]) * (k - lo)

    walls = [float(fact["wall_s"]) for fact in facts]
    p50, p90 = percentile(walls, 50), percentile(walls, 90)
    if abs((_num(lane.get("p50_s")) or 0.0) - p50) > 0.11:
        failures.append("lane p50 stamp drifted from its complete commit facts")
    if abs((_num(lane.get("p90_s")) or 0.0) - p90) > 0.11:
        failures.append("lane p90 stamp drifted from its complete commit facts")
    if f"p50 **{_fmt_clock(p50)}**" not in block:
        failures.append("lane does not render its re-derived p50")
    if f"p90 **{_fmt_clock(p90)}**" not in block:
        failures.append("lane does not render its re-derived p90")

    typical = min(facts, key=lambda fact: abs(float(fact["wall_s"]) - p50))
    slowest = _as_dict(typical.get("slowest_job"))
    next_job = _as_dict(typical.get("next_longest_job"))
    for label, job in (("slowest", slowest), ("next-longest", next_job)):
        job_name = str(job.get("name") or "")
        if not job_name or f"`{_vr_push_label(job_name)}`" not in block:
            failures.append(f"lane omits the representative {label} job")

    projection = next((
        _as_dict(value) for key, value in typical.items()
        if str(key).startswith("projection_") and isinstance(value, dict)
    ), {})
    if projection:
        speedup = _num(projection.get("job_speedup")) or 0.0
        wall = float(typical["wall_s"])
        slow_s = _num(slowest.get("duration_s")) or 0.0
        next_s = _num(next_job.get("duration_s")) or 0.0
        if speedup <= 0 or slow_s <= 0:
            failures.append("lane projection lacks a positive speedup and slowest job")
        else:
            chain_s = _num(typical.get("slowest_chain_span_s"))
            if chain_s is not None and chain_s > slow_s:
                unchanged = max(wall - max(chain_s, next_s), 0.0)
                expected_s = round(max(
                    0.0, unchanged + max(
                        chain_s - slow_s + slow_s / speedup, next_s)), 1)
            else:
                expected_s = round(max(
                    0.0, wall - slow_s + max(slow_s / speedup, next_s)), 1)
            expected_multiple = round(wall / expected_s, 2) if expected_s > 0 else 0.0
            if abs((_num(projection.get("projected_s")) or 0.0) - expected_s) > 0.11:
                failures.append("projected push wall drifted from the next-job floor")
            if abs((_num(projection.get("multiple")) or 0.0) - expected_multiple) > 0.011:
                failures.append("projected push multiple drifted from the bounded wall")
            rendered = (
                f"projects to **{_fmt_clock(expected_s)}** "
                f"(**{expected_multiple:.2f}x**)")
            if rendered not in block:
                failures.append("lane omits its re-derived bounded projection")

    drill = _as_dict(lane.get("drill"))
    if drill:
        drill_job = str(drill.get("job") or "")
        drill_wf = str(drill.get("workflow_file") or "")
        slow_name = str(slowest.get("name") or "")
        slow_wf = str(slowest.get("workflow_file") or "")
        if drill_job != slow_name or drill_wf != slow_wf:
            failures.append("push drill does not belong to the representative slowest job")
        drill_projection = _as_dict(drill.get("projection"))
        if (_as_dict(drill.get("leaf")).get("uncredited") is True
                and ((_num(drill_projection.get("credited_s")) or 0.0) > 0.0
                     or (_num(drill_projection.get("cause_ceiling_s")) or 0.0) > 0.0)):
            failures.append("push drill credits a saving its uncredited leaf never measured")
        pattern = str(drill.get("pattern") or "")
        route = str(drill.get("catalog_route") or pattern)
        if route:
            if f"**Catalog route:** {route}." not in block:
                failures.append("push drill omits its catalog route")
            finding_ids = {
                str(value) for value in _as_list(drill.get("finding_ids")) if str(value)
            }
            if not finding_ids and drill.get("finding_id"):
                finding_ids.add(str(drill["finding_id"]))
            push_findings = [
                row for row in _as_list(data.get("findings"))
                if isinstance(row, dict)
                and str(row.get("id") or "") in finding_ids
            ]
            if len(push_findings) != len(finding_ids):
                failures.append("push drill finding ids do not resolve uniquely")
            if pattern:
                drill_aliases = {drill_job, _matrix_base(_cmp_name(drill_job))}
                workflow_jobs = _as_dict(
                    _as_dict(data.get("workflow_job_graph")).get(drill_wf))
                for job_id, info in workflow_jobs.items():
                    declared_name = str(_as_dict(info).get("name") or job_id)
                    if (_matrix_base(_cmp_name(declared_name))
                            == _matrix_base(_cmp_name(drill_job))):
                        drill_aliases.update({str(job_id), declared_name})
                routed_ids = {
                    str(row.get("id") or "")
                    for row in _as_list(data.get("findings"))
                    if isinstance(row, dict)
                    and row.get("lane") == "push"
                    and row.get("pattern") == pattern
                    and (str(_as_dict(drill.get("leaf")).get("fix_key") or "")
                         != "eslint-no-cache"
                         or str(row.get("opt9_tool") or "").lower() == "eslint")
                    and str(row.get("workflow_file") or "") == drill_wf
                    and any(
                        str(job) in drill_aliases
                        or _matrix_base(_cmp_name(str(job))) in {
                            _matrix_base(_cmp_name(alias)) for alias in drill_aliases
                        }
                        for job in _as_list(row.get("affected_jobs")))
                }
                if finding_ids != routed_ids:
                    failures.append(
                        "push drill does not bind every matching lane finding")
            for finding in push_findings:
                if pattern and finding.get("pattern") != pattern:
                    failures.append("push drill finding disagrees with its catalog pattern")
                if str(finding.get("workflow_file") or "") != drill_wf:
                    failures.append("push drill finding belongs to another workflow")
                if finding.get("lane") != "push":
                    failures.append("push-lane finding lacks `lane: push`")
                if (_num(finding.get("wall_clock_p50_s")) or 0.0) != 0.0:
                    failures.append("push-lane finding retains merge-gate wall-clock credit")
                if int(_num(finding.get("tier")) or 0) == 1:
                    failures.append("push-lane finding is stamped as Tier 1")
                stamped_projection = _as_dict(finding.get("push_lane_projection"))
                expected_projected = _num(projection.get("projected_s")) or 0.0
                expected_potential = max(float(typical["wall_s"]) - expected_projected, 0.0)
                if abs((_num(stamped_projection.get("projected_s")) or 0.0)
                       - expected_projected) > 0.11:
                    failures.append("push finding projection drifted from the shared helper")
                magnitude = _as_dict(_as_dict(drill.get("leaf")).get("magnitude"))
                if _as_dict(drill.get("leaf")).get("uncredited") is True:
                    expected_cause = 0.0
                elif magnitude.get("unit") == "s":
                    expected_cause = _num(magnitude.get("value"))
                else:
                    expected_cause = expected_potential
                expected_cause = (expected_cause if expected_cause is not None
                                  else expected_potential)
                if abs((_num(stamped_projection.get("cause_ceiling_s")) or 0.0)
                       - expected_cause) > 0.11:
                    failures.append("push finding cause ceiling drifted from measured work")
                expected_credit = 0.0 if rare else min(expected_potential, expected_cause)
                if abs((_num(stamped_projection.get("credited_s")) or 0.0)
                       - expected_credit) > 0.11:
                    failures.append("push finding credit disagrees with lane frequency")
                prompt = str(finding.get("agent_prompt") or "")
                if "changes the wait after merge, not the merge gate" not in prompt:
                    failures.append("push finding prompt does not isolate after-merge wait")
                if rare and not prompt.startswith(f"{pushes_30d} {push_word}"):
                    failures.append("rare push finding prompt does not open with its push count")
        elif drill.get("catalog_status") == "log_unavailable":
            if "the representative log was unavailable" not in block:
                failures.append("push drill omits its unavailable-log disclosure")
        elif "no pattern matched the representative log" not in block:
            failures.append("unmatched push drill omits its no-pattern disclosure")
        log_fetch_count = int(_num(lane.get("log_fetch_count")) or 0)
        if log_fetch_count not in {0, 1}:
            failures.append("push drill fetched more than one representative log")

    cp = _as_dict(data.get("pr_critical_path"))
    merge_waits = [
        value for value in (
            _num(cp.get("critical_path_s")), _num(cp.get("p50_s")),
            *[_num(pole.get("p50_s")) for pole in _as_list(cp.get("poles"))
              if isinstance(pole, dict)])
        if value is not None and value > 0
    ]
    lane_clock_is_distinct = (
        not merge_waits or all(abs(value - p50) > 0.11 for value in merge_waits))
    before_lane = report[:start] if start >= 0 else report
    contents_at = before_lane.find("## 📋 Contents")
    pole_at = before_lane.find('<a id="pole-')
    headline = before_lane[:contents_at if contents_at >= 0 else len(before_lane)]
    contents = (before_lane[contents_at:pole_at if pole_at >= 0 else len(before_lane)]
                if contents_at >= 0 else "")
    score_lines = "\n".join(
        line for line in before_lane.splitlines()
        if re.search(r"\bscore\b", line, re.IGNORECASE))
    tier1_sections = re.findall(
        r"(?ims)^##[^\n]*Tier\s*1[^\n]*\n(.*?)(?=^##\s|\Z)", before_lane)
    push_patterns = {
        str(finding.get("pattern") or "")
        for finding in _as_list(data.get("findings"))
        if isinstance(finding, dict) and finding.get("lane") == "push"
    }
    push_only_patterns = {
        pattern for pattern in push_patterns if pattern and all(
            not isinstance(finding, dict)
            or finding.get("pattern") != pattern
            or finding.get("lane") == "push"
            for finding in _as_list(data.get("findings")))
    }
    if any(
            re.search(rf"\b{re.escape(pattern)}\b", section)
            for section in tier1_sections for pattern in push_only_patterns):
        failures.append("post-merge push finding leaked into Tier 1")
    bottom_line = next(
        (line for line in headline.splitlines() if "**Bottom line.**" in line), "")
    if any(pattern and pattern in bottom_line for pattern in push_patterns):
        failures.append("post-merge push finding leaked into the Bottom line")
    if lane_clock_is_distinct and _fmt_clock(p50) in headline:
        failures.append("post-merge push timing leaked into the merge-gate headline")
    if lane_clock_is_distinct and _fmt_clock(p50) in contents:
        failures.append("post-merge push timing leaked into the ranked critical-path spine")
    if lane_clock_is_distinct and _fmt_clock(p50) in score_lines:
        failures.append("post-merge push timing leaked into a score")
    if isinstance(cp.get("default_branch_push_lane"), dict):
        failures.append("push lane is nested inside the merge-gate critical path")

    return Check(
        name, not failures,
        "; ".join(failures[:8]) if failures else
        f"{len(facts)} complete push fact(s) re-derived outside the merge-gate spine")


def check_minority_gate_tails(report: str, findings_path: Path | None = None) -> Check:
    name = "minority slow tails on merge-blocking checks are re-derived"
    if findings_path is None or not Path(findings_path).exists():
        return Check(name, True, "no findings JSON", skipped=True)
    try:
        data = _as_dict(json.loads(Path(findings_path).read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError):
        return Check(name, True, "findings JSON is unreadable", skipped=True)
    cp = _as_dict(data.get("pr_critical_path"))
    stamped = [
        (str(c.get("name") or ""), _as_dict(c.get("minority_tail")))
        for c in _as_list(cp.get("checks"))
        if isinstance(c, dict) and isinstance(c.get("minority_tail"), dict)
    ]
    if not stamped:
        return Check(name, True, "no minority gate tails stamped", skipped=True)
    if not cp.get("spine_required_scoped"):
        return Check(name, False,
                     "a minority tail is stamped outside a confirmed required/needs closure")
    required = {str(check) for check in _as_list(data.get("required_checks"))}
    confirmed = {
        str(pole.get("check") or "")
        for pole in _as_list(cp.get("poles"))
        if isinstance(pole, dict) and pole.get("required_reachable") is True
    } | required

    def percentile(values: list[float], pct: float) -> float:
        values = sorted(values)
        k = (len(values) - 1) * pct / 100.0
        lo, hi = int(k), min(int(k) + 1, len(values) - 1)
        return values[lo] + (values[hi] - values[lo]) * (k - lo)

    failures: list[str] = []
    for check_name, tail in stamped:
        if check_name not in confirmed:
            failures.append(
                f"`{check_name}` is not confirmed required or needs-reachable")
        observations = [
            (_num(row.get("duration_s")), str(row.get("url") or ""))
            for row in _as_list(tail.get("observations"))
            if isinstance(row, dict) and _num(row.get("duration_s")) is not None
        ]
        durations = [float(d) for d, _url in observations if d is not None and d > 0]
        if not durations:
            failures.append(f"`{check_name}` has no positive stamped observations")
            continue
        p50 = percentile(durations, 50)
        p90 = percentile(durations, 90)
        slow = [(d, url) for d, url in observations if d is not None and d >= p90]
        share = 100.0 * len(slow) / len(durations)
        example = str(tail.get("example_url") or "")
        clean_name = _strip_scope(check_name)
        marker_id = re.sub(r"[^A-Za-z0-9._-]+", "-", clean_name).strip("-") or "check"
        if marker_id != clean_name:
            marker_id += "-" + hashlib.sha256(clean_name.encode("utf-8")).hexdigest()[:8]
        marker = f"<!-- minority-gate-tail:{marker_id} -->"
        if p90 < 600.0 or p90 < 3.0 * p50:
            failures.append(f"`{check_name}` does not meet the p90 tail threshold")
        if abs((_num(tail.get("p50_s")) or 0.0) - p50) > 0.11:
            failures.append(f"`{check_name}` p50 stamp drifted from observations")
        if abs((_num(tail.get("p90_s")) or 0.0) - p90) > 0.11:
            failures.append(f"`{check_name}` p90 stamp drifted from observations")
        if int(_num(tail.get("tail_n")) or 0) != len(slow):
            failures.append(f"`{check_name}` tail count drifted from observations")
        if abs((_num(tail.get("tail_share_pct")) or 0.0) - share) > 0.11:
            failures.append(f"`{check_name}` tail share drifted from observations")
        if not example or example not in {url for _d, url in slow if url}:
            failures.append(f"`{check_name}` example is not one of its slow-tail runs")
        start = report.find(marker)
        next_start = report.find("<!-- minority-gate-tail:", start + len(marker))
        block = report[start:next_start if next_start >= 0 else len(report)] if start >= 0 else ""
        share_text = f"{share:.0f}" if float(share).is_integer() else f"{share:.1f}"
        if (not block or _fmt_clock(p90) not in block or example not in block
                or f"~{share_text}% of PRs" not in block):
            failures.append(f"`{check_name}` stamped tail is not rendered with its p90 and link")
        if "No saving is credited" not in block:
            failures.append(f"`{check_name}` tail lacks the no-saving disclosure")
    return Check(name, not failures,
                 "; ".join(failures[:6]) if failures
                 else f"{len(stamped)} minority gate tail(s) re-derived")


def check_split_job_prompts_preserve_gate(report: str) -> Check:
    name = "job-split prompts preserve required checks"
    if "<!-- ci-speedup:split-job-checklist=v1 -->" not in report:
        return Check(name, True, "report predates the job-split checklist", skipped=True)
    bodies = re.findall(
        r"^#### 🤖 Prompt for your coding agent[^\n]*\n\s*```text\n(.*?)\n```",
        report, flags=re.MULTILINE | re.DOTALL)
    split_signals = (
        "REQUIRED-CHECK CHECKLIST FOR A JOB SPLIT",
        "into its own sibling job",
        "only then add shards or jobs",
        "Go list-then-run recipe:",
        "Optional --bmf wall-clock recipe: shard the test run",
        "moving the step to its own job",
    )
    failures = []
    checked = 0
    for index, body in enumerate(bodies, 1):
        if not any(signal in body for signal in split_signals):
            continue
        checked += 1
        gate_lines = [line for line in body.splitlines()
                      if line.startswith("- Add the new checks to the required set")]
        if len(gate_lines) != 1 or not all(
                term in gate_lines[0] for term in ("ruleset", "branch protection", "admin")):
            failures.append(f"prompt {index} omits the administrator's required-check update")
    return Check(name, not failures,
                 "; ".join(failures) if failures else f"{checked} job-split prompt(s) checked")


def check_job_adding_prompts_state_runner_minute_effect(
        report: str, findings_path: Path | None = None) -> Check:
    name = "job-adding prompts state their runner-minute effect"
    blocks = re.findall(
        r"#### 🤖 Prompt for your coding agent\s*\n\s*```text\n(.*?)\n```",
        report,
        flags=re.DOTALL,
    )
    failures: list[str] = []
    for index, body in enumerate(blocks, 1):
        known_shard = "Pattern: OPT24 " in body or "Pattern: OPT25 " in body
        machine = ("Pattern: OPT81 " in body or "Pattern: OPT81 (" in body)
        structural = ("structural catalog pattern" in body
                      or "Structural cost context:" in body)
        isolated = ("unique schema, database or prefix" in body
                    or "isolated tests concurrently inside this one job" in body)
        job_expanding = "Concurrency order:" in body
        if not (known_shard or machine or structural or isolated or job_expanding):
            continue
        expected_prefix = "Runner cost effect:" if machine else "Runner-minute effect:"
        cost_lines = [line for line in body.splitlines()
                      if line.startswith(expected_prefix)]
        if len(cost_lines) != 1:
            failures.append(
                f"prompt {index} has {len(cost_lines)} runner-minute effect lines"
            )
        if known_shard:
            lines = body.splitlines()
            order_lines = [i for i, line in enumerate(lines)
                           if line.startswith("Concurrency order:")]
            cost_line = next((i for i, line in enumerate(lines)
                              if line.startswith("Runner-minute effect:")), -1)
            shard_actions = [i for i, line in enumerate(lines)
                             if not line.startswith("Concurrency order:")
                             and re.search(
                                 r"(?i)\b(?:add|raise|increase|split)\w*\b[^.]*"
                                 r"\b(?:shards?|jobs?)\b",
                                 line,
                             )]
            targets = [cost_line, *shard_actions]
            if (len(order_lines) != 1 or any(target < 0 for target in targets)
                    or any(order_lines[0] >= target for target in targets)):
                failures.append(
                    f"prompt {index} does not put OPT88/in-job concurrency before shards"
                )
            if "OPT88" not in body:
                failures.append(f"prompt {index} does not name OPT88")
            if "repeat checkout and setup" not in body or "bill each job" not in body:
                failures.append(f"prompt {index} omits the per-job setup/billing cost")
        if isolated and "runner minutes go down" not in body:
            failures.append(f"prompt {index} does not say in-job runner minutes go down")
    return Check(
        name,
        not failures,
        "; ".join(failures[:6]) if failures
        else f"{len(blocks)} coding-agent prompt(s) checked",
    )


def check_wall_clock_runner_minute_effects(
        report: str, findings_path: Path | None) -> Check:
    name = "wall-clock fixes state a signed runner-minute effect"
    if findings_path is None or not findings_path.exists():
        return Check(name, True, "findings JSON unavailable", skipped=True)
    try:
        data = json.loads(findings_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return Check(name, True, "findings JSON unreadable", skipped=True)
    failures: list[str] = []
    data = _as_dict(data)
    effect_schema = data.get("runner_minute_effect_schema") == 1
    findings = [f for f in _as_list(data.get("findings")) if isinstance(f, dict)]
    priced_amounts: list[float] = []
    go_per_run_floors: set[int] = set()
    for finding in findings:
        pattern = str(finding.get("pattern") or "")
        if pattern not in {"OPT24", "OPT25"}:
            continue
        if pattern == "OPT24" and finding.get("go_dominant_package"):
            measured = _num(finding.get("go_shard_extra_runner_s"))
            if measured is not None:
                go_per_run_floors.add(int(round(measured)))
        if finding.get("mutable_shard_timings_static"):
            if (finding.get("runner_min_saving") is not None
                    or finding.get("wall_clock_p50_s") is not None
                    or not finding.get("runner_min_unsized_reason")):
                failures.append("OPT25 timing pin must carry no credited saving and name why")
            continue
        if finding.get("positional_splitter_static"):
            continue  # reassigns tests within existing shard jobs; adds no job
        effect = _as_dict(finding.get("runner_minute_effect"))
        if not effect and not effect_schema:
            continue  # legacy recorded artifact predating signed-effect stamps
        direction = effect.get("direction")
        if direction == "neutral" and pattern == "OPT25":
            if finding.get("opt25_case") == "split-leg":
                failures.append("OPT25 split-leg adds a job but is stamped neutral")
            elif not str(effect.get("reason") or "").strip():
                failures.append("OPT25 neutral effect has no reason")
            continue
        if direction not in {"added_cost", "unsized"}:
            failures.append(f"{pattern} has no signed or explicitly unsized effect")
            continue
        if direction == "unsized":
            if not str(effect.get("reason") or "").strip():
                failures.append(f"{pattern} unsized effect has no reason")
            continue
        floor = _num(effect.get("setup_floor_s"))
        runs = _num(effect.get("runs_per_month"))
        amount = _num(effect.get("runner_min_per_month"))
        shards = _num(effect.get("assumed_shards"))
        expected = (floor * (shards - 1) * runs / 60.0
                    if None not in (floor, runs, shards) else None)
        if (expected is None or amount is None or expected <= 0
                or abs(amount - round(expected, 3)) > 0.0005):
            failures.append(f"{pattern} added cost does not re-derive from floor*(N-1)*runs")
        elif amount > 0:
            priced_amounts.append(amount)
        if pattern == "OPT24" and finding.get("go_dominant_package"):
            per_run = _num(finding.get("go_shard_extra_runner_s"))
            if per_run is None or floor is None or abs(per_run - floor) > 0.05:
                failures.append(
                    "OPT24 Go per-run cost and monthly cost use different setup floors")
    displayed_go_costs = {
        int(round(seconds))
        for text in re.findall(
            r"Runner-minute effect: added cost of ~([^\n.]+) per run for the "
            r"assumed two-shard split",
            report,
        )
        if (seconds := _parse_clock_to_s(text)) is not None
    }
    for displayed in displayed_go_costs - go_per_run_floors:
        failures.append(
            f"displayed OPT24 Go per-run cost {_fmt_clock(displayed)} does not "
            "match its monthly setup floor")
    displayed_costs = [float(value) for value in re.findall(
        r"Runner-minute effect:\s*\+([0-9]+(?:\.[0-9]+)?)\s+runner-min/month",
        report,
    )]
    effect_scale = 1000
    reachable_costs = 1
    for value in priced_amounts:
        reachable_costs |= reachable_costs << int(round(value * effect_scale))
    for amount in displayed_costs:
        units = int(round(amount * effect_scale))
        if units <= 0 or not (reachable_costs >> units) & 1:
            failures.append(
                f"displayed +{amount:g} runner-min/month is not backed by signed findings")
    if "fix_key=emulated-image-compile" in report:
        prompt = report[report.find("fix_key=emulated-image-compile"):]
        if ("Runner-minute effect: saving" not in prompt
                and "Runner-minute effect: not sized" not in prompt):
            failures.append("emulated-image wall-clock lever has no sized/unsized effect")
        jobs: dict[tuple[str, str], list[float]] = {}
        for row in _as_list(_as_dict(data.get("runner_minute_spine")).get("rows")):
            if not isinstance(row, dict):
                continue
            key = (str(row.get("workflow_file") or ""), str(row.get("job_name") or ""))
            acc = jobs.setdefault(key, [0.0, 0.0])
            acc[0] += _num(row.get("effective_monthly_job_volume")) or 0.0
            acc[1] += _num(row.get("completed_billable_equiv_min_per_month")) or 0.0
        num = r"([0-9]+(?:\.[0-9]+)?(?:e[+-]?[0-9]+)?)"
        saving_re = re.compile(
            rf"Runner-minute effect: saving ~{num} runner-min/month; modeled as "
            rf"{num}s emulated minus {num}s native compile for each of ([0-9]+) "
            rf"foreign architecture\(s\), across {num} runs/month, and capped at "
            rf"the job's measured compute \({num} runner-min/month\)\.")
        if re.search(r"Runner-minute effect:\s*saving\s+~", prompt) and not \
                saving_re.search(prompt):
            failures.append("emulated-image saving does not state its derivation")

        def _close(a: float, b: float) -> bool:
            return abs(a - b) <= max(0.05, 1e-5 * max(abs(a), abs(b)))

        for m in saving_re.finditer(prompt):
            shown, emu, nat, arches, volume, cap = (
                float(m.group(1)), float(m.group(2)), float(m.group(3)),
                int(m.group(4)), float(m.group(5)), float(m.group(6)))
            if not any(_close(volume, v) and _close(cap, c) for v, c in jobs.values()):
                failures.append("emulated-image saving cap/volume match no measured "
                                "cost-spine job")
            want = min((emu - nat * arches) * volume / 60.0, cap)
            if nat <= 0 or arches <= 0 or want <= 0 or not _close(shown, round(want, 1)):
                failures.append("emulated-image saving does not re-derive from emulated "
                                "minus native seconds, runs and measured compute")
    zero_effects = [float(value) for value in re.findall(
        r"Runner-minute effect:\s*\+?([0-9]+(?:\.[0-9]+)?)\b", report)]
    if any(value == 0 for value in zero_effects):
        failures.append("report contains a bare zero runner-minute effect")
    return Check(name, not failures,
                 "; ".join(failures[:8]) if failures
                 else "signed/unsized runner-minute effects re-derived")
def check_commit_queue_work_credit(report: str, findings_path: Path | None,
                                   report_path: Path | None = None) -> Check:
    name = "code findings stay within commit work and never claim runner queue"
    if findings_path is None:
        return Check(name, True, "no --findings to inspect", skipped=True)
    try:
        data = _as_dict(json.loads(findings_path.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        return Check(name, False, f"could not read findings JSON: {exc}")
    clock = _as_dict(_as_dict(data.get("pr_critical_path")).get("commit_wall_clock"))
    commits = _as_list(clock.get("facts")) or _as_list(clock.get("commits"))
    if not commits:
        return Check(name, True, "no per-commit queue/work stamp", skipped=True)

    import datetime as _queue_dt

    def _ts(value: object) -> float | None:
        text = str(value or "").strip()
        if not text:
            return None
        try:
            return _queue_dt.datetime.fromisoformat(
                text.replace("Z", "+00:00")).timestamp()
        except (TypeError, ValueError):
            return None

    def _queue_code_claim(text: str) -> str | None:
        code_word = re.compile(
            r"(?i)\b(?:code|workflow|cache|test|build|shard(?:ing)?|parallel\w*)\b")
        queue_word = re.compile(
            r"(?i)\b(?:runner[- ]pickup\s+)?queue(?:\s+(?:time|wait|seconds?))?\b")
        action = (
            r"(?:cut|cuts|cutting|reduce|reduces|reducing|reduced|remove|removes|"
            r"removing|removed|save|saves|saving|saved|halve|halves|halving|halved|"
            r"shorten|shortens|shortening|shortened|eliminate|eliminates|eliminating|"
            r"eliminated)")
        positive = re.compile(
            rf"(?i)\b{action}\b[^.!?\n]{{0,60}}\b(?:runner[- ]pickup\s+)?queue\b"
            rf"|\b(?:runner[- ]pickup\s+)?queue\b[^.!?\n]{{0,40}}"
            rf"\b(?:is|gets?|would\s+be|can\s+be)\s+{action}\b")
        denial = re.compile(
            rf"(?i)\b(?:does\s+not|do\s+not|cannot|can't|never|won't)\b"
            rf"[^.!?\n]{{0,50}}\b(?:claim|{action})\w*\b[^.!?\n]{{0,50}}\bqueue\b"
            r"|\b(?:runner[- ]pickup\s+)?queue\b[^.!?\n]{0,25}"
            r"\b(?:remains?|stays?|is|are)\b[^.!?\n]{0,15}"
            r"\b(?:unchanged|intact|untouched|unaffected)\b"
            r"|\b(?:work|code)\b[^.!?\n]{0,30}\bnot\s+(?:the\s+)?queue\b")
        return next((
            sentence.strip()
            for sentence in re.split(r"(?<=[.!?])\s+|\n+", text)
            if code_word.search(sentence) and queue_word.search(sentence)
            and positive.search(sentence) and not denial.search(sentence)
        ), None)

    queue_values: list[float] = []
    work_values: list[float] = []
    wall_values: list[float] = []
    share_values: list[float] = []
    mismatches: list[str] = []
    for raw in commits:
        fact = _as_dict(raw)
        if fact.get("partial") is True:
            continue
        try:
            wall = float(fact.get("commit_wall_s")
                         if fact.get("commit_wall_s") is not None
                         else fact.get("wall_s"))
        except (TypeError, ValueError):
            continue
        start = _ts(fact.get("created_at"))
        if start is None or wall < 0:
            continue
        end = start + wall
        queued: list[tuple[float, float]] = []
        running: list[tuple[float, float]] = []
        starts: list[float] = []
        for raw_job in _as_list(fact.get("jobs")):
            job = _as_dict(raw_job)
            js = _ts(job.get("started_at"))
            if js is None:
                continue
            js = min(max(js, start), end)
            starts.append(js)
            jq = _ts(job.get("queued_at") or job.get("created_at")
                     or fact.get("created_at"))
            if jq is not None:
                jq = min(max(jq, start), end)
                if js > jq:
                    queued.append((jq, js))
            jc = _ts(job.get("completed_at"))
            if jc is not None:
                jc = min(max(jc, start), end)
                if jc > js:
                    running.append((js, jc))
        if starts and min(starts) > start:
            queued.append((start, min(starts)))
        points = sorted({start, end, *(v for iv in queued + running for v in iv)})
        queue = 0.0
        for left, right in zip(points, points[1:]):
            if (right > left
                    and any(a < right and b > left for a, b in queued)
                    and not any(a < right and b > left for a, b in running)):
                queue += right - left
        queue = min(max(queue, 0.0), wall)
        work = wall - queue
        label = str(fact.get("sha") or "?")[:12]
        for key, expected in (("queue_s", queue), ("work_s", work)):
            try:
                stamped = float(fact.get(key))
            except (TypeError, ValueError):
                mismatches.append(f"{label} {key} is missing/non-numeric")
                continue
            if abs(stamped - expected) > 0.11:
                mismatches.append(
                    f"{label} {key} {stamped:g}s != re-derived {expected:g}s")
        queue_values.append(queue)
        work_values.append(work)
        wall_values.append(wall)
        if wall > 0:
            share_values.append(queue / wall)

    queue_claim = _queue_code_claim(report)
    if not work_values:
        if commits and all(_as_dict(raw).get("partial") is True for raw in commits):
            if queue_claim is not None:
                return Check(name, False,
                             "report says a code/config change cuts runner queue")
            return Check(name, True, "all per-commit observations are partial",
                         skipped=True)
        return Check(name, False, "commit-wall stamp has no complete, re-derivable observations")
    work_p50 = statistics.median(work_values)
    queue_p50 = statistics.median(queue_values)
    wall_p50 = statistics.median(wall_values)
    share_p50 = statistics.median(share_values) if share_values else 0.0
    displayed_work = max(wall_p50 - min(queue_p50, wall_p50), 0.0)
    credited_work = min(work_p50, displayed_work)
    expected_aggregates = (() if clock.get("representative") is False else (
        ("work_p50_s", work_p50),
        ("queue_p50_s", queue_p50),
        ("p50_s", wall_p50),
        ("queue_share_p50", share_p50),
        ("n", float(len(work_values))),
    ))
    for key, expected in expected_aggregates:
        try:
            stamped = float(clock.get(key))
        except (TypeError, ValueError):
            mismatches.append(f"{key} is missing/non-numeric")
            continue
        if abs(stamped - expected) > 0.11:
            mismatches.append(f"{key} {stamped:g}s != re-derived {expected:g}s")

    runner_pool = {"OPT43", "OPT97"}
    findings = [f for f in _as_list(data.get("findings")) if isinstance(f, dict)]
    bad_credit: list[str] = []
    code_savings: list[float] = []
    for finding in findings:
        if str(finding.get("pattern") or "") in runner_pool:
            continue
        try:
            saving = float(finding.get("wall_clock_p50_s"))
        except (TypeError, ValueError):
            continue
        if (saving > 0 and not finding.get("off_spine")
                and not finding.get("advisory") and not finding.get("spine_rare")):
            code_savings.append(saving)
        if (clock.get("representative") is not False
                and saving > credited_work + 0.11):
            bad_credit.append(
                f"{finding.get('id') or finding.get('pattern') or '?'} credits "
                f"{saving:g}s above {credited_work:g}s work on the typical full wait")

    text_failures: list[str] = []
    if queue_p50 > 0 and clock.get("representative") is not False:
        bottom = next((line for line in report.splitlines()
                       if line.startswith("> **Bottom line.**")), "")
        if _fmt_clock(wall_p50) not in bottom:
            text_failures.append("Bottom line omits the full per-commit wait")
        if f"~{_fmt_clock(queue_p50)} of it waiting for a runner" not in bottom:
            text_failures.append("Bottom line omits the runner-queue share")
        if f"({queue_p50 / wall_p50:.0%})" not in bottom:
            text_failures.append("Bottom line omits the runner-queue percentage")
        if f"the remaining **~{_fmt_clock(displayed_work)}** is work" not in bottom:
            text_failures.append("Bottom line omits the coherent work remainder")
        saving = min(max(code_savings, default=0.0), credited_work, wall_p50)
        if saving > 0 and wall_p50 > saving:
            expected_multiple = f"{wall_p50 / (wall_p50 - saving):.2f}x"
            if expected_multiple not in bottom:
                text_failures.append(
                    f"Bottom line omits full-wait projection {expected_multiple}")

    if queue_claim is not None:
        text_failures.append("report says a code/config change cuts runner queue")

    failures = mismatches + bad_credit + text_failures
    return Check(
        name, not failures,
        "; ".join(failures[:8]) if failures else
        f"{len(work_values)} commit(s) re-derived; code credit <= {credited_work:g}s work")


def check_unconfirmed_checks_have_no_direct_credit_or_gate_framing(
        report: str, findings_path: Path | None) -> Check:
    name = "unconfirmed checks carry no direct credit or critical-path framing"
    if findings_path is None:
        return Check(name, True, "no findings JSON", skipped=True)
    try:
        data = _as_dict(json.loads(findings_path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError):
        return Check(name, True, "findings JSON is unreadable", skipped=True)
    cp = _as_dict(data.get("pr_critical_path"))
    rows = [
        row for row in _as_list(cp.get("checks"))
        if isinstance(row, dict) and row.get("required_reachable") is False
    ]
    if not rows:
        return Check(name, True, "no unconfirmed checks", skipped=True)

    measured = {
        (Path(str(row.get("workflow_file") or "")).name,
         _cmp_name(str(row.get("name") or row.get("check") or "")))
        for row in _as_list(cp.get("checks")) if isinstance(row, dict)
    }

    def _matches_unconfirmed(wf: str, job: str) -> bool:
        for row in rows:
            row_wf = Path(str(row.get("workflow_file") or "")).name
            target = _cmp_name(str(row.get("name") or row.get("check") or ""))
            if wf != row_wf:
                continue
            if job == target:
                return True
            distinct = job != target and (wf, job) in measured and (wf, target) in measured
            if ((_matrix_base(target) == job or _matrix_base(job) == target)
                    and not distinct):
                return True
        return False
    failures: list[str] = []
    forbidden = re.compile(
        r"critical-path check|on the critical path|sits on the critical path|"
        r"becomes the gate|it gates until|wall-clock figure applies|"
        r"What a change here can buy \(wall-clock\)",
        re.IGNORECASE)
    for finding in _as_list(data.get("findings")):
        if not isinstance(finding, dict):
            continue
        wf = Path(str(finding.get("workflow_file") or "")).name
        wall = _num(finding.get("wall_clock_p50_s")) or 0.0
        job_field = ("wall_clock_affected_jobs"
                     if wall > 0 and isinstance(finding.get("wall_clock_affected_jobs"), list)
                     else "affected_jobs")
        jobs = [str(job) for job in _as_list(finding.get(job_field)) if str(job)]
        if finding.get("job"):
            jobs.append(str(finding.get("job")))
        if not any(_matches_unconfirmed(wf, _cmp_name(job)) for job in jobs):
            continue
        if (wall > 0 or finding.get("realization") == "direct"
                or int(_num(finding.get("tier")) or 0) == 1):
            failures.append(
                f"{finding.get('pattern') or finding.get('id')} has direct credit "
                f"(wall={wall:g}, realization={finding.get('realization')}, "
                f"tier={finding.get('tier')})")
        public_text = " ".join(str(finding.get(field) or "") for field in (
            "title", "evidence", "measured_signal", "size_note", "agent_prompt"))
        if forbidden.search(public_text):
            failures.append(
                f"{finding.get('pattern') or finding.get('id')} uses critical-path wording")

    unconfirmed_names = {_cmp_name(str(row.get("name") or row.get("check") or ""))
                         for row in rows}
    toc = _section(report, "📋 Contents")
    if "**🐌 Critical path**" in toc:
        failures.append("Contents places unconfirmed checks under Critical path")
    for _wf, check, body in _pole_header_sections(report):
        if _cmp_name(check) not in unconfirmed_names:
            continue
        if "could not confirm this check blocks merging" not in body.lower():
            failures.append(f"rendered pole `{check}` omits the unconfirmed-gate reason")
        if forbidden.search(body):
            failures.append(f"rendered pole `{check}` uses critical-path wording")

    return Check(
        name, not failures,
        "; ".join(failures[:8]) if failures
        else f"{len(rows)} unconfirmed check(s) stayed uncredited and conditionally framed")


def check_queue_runner_label_evidence(report: str,
                                      findings_path: Path | None) -> Check:
    name = "OPT43 runner-label evidence matches its structured stamp"
    data, error = _load_findings_doc(findings_path)
    if error:
        return Check(name, True, error, skipped=True)
    findings = [
        finding for finding in _as_list(data.get("findings"))
        if isinstance(finding, dict) and finding.get("pattern") == "OPT43"
        and _as_list(finding.get("queue_by_runner_label"))
        and not finding.get("advisory")
        and (_num(finding.get("wall_clock_p50_s")) or 0.0) > 0.0
    ]
    if not findings:
        return Check(name, True, "no OPT43 runner-label evidence", skipped=True)

    def clock(value: object) -> str:
        seconds = _num(value)
        return _fmt_clock(seconds) if seconds is not None else "-"

    failures: list[str] = []
    for finding in findings:
        fid = str(finding.get("id") or "?")
        workflow = _flatten_cell(str(finding.get("workflow_file") or "unknown workflow"))
        if f"**Runner-label queue/work for `{workflow}` " not in report:
            failures.append(f"{fid} runner-label table does not name its workflow")
        for raw in _as_list(finding.get("queue_by_runner_label")):
            row = _as_dict(raw)
            label = _flatten_cell(str(row.get("runner_label") or ""))
            n = int(_num(row.get("n")) or 0)
            work_n = int(_num(row.get("work_n")) or 0)
            censored_n = int(_num(row.get("censored_n")) or 0)
            if n == 0 and (row.get("queue_p50_s") is not None
                           or row.get("queue_p95_s") is not None):
                failures.append(f"{fid} `{label}` has exact percentiles with no exact samples")
            if work_n == 0 and row.get("work_p50_s") is not None:
                failures.append(f"{fid} `{label}` has a work median with no work samples")
            expected = (
                f"| `{label}` | {n} | {clock(row.get('queue_p50_s'))} | "
                f"{clock(row.get('queue_p95_s'))} | {work_n} | "
                f"{clock(row.get('work_p50_s'))} | {censored_n} |"
            )
            if expected not in report:
                failures.append(f"{fid} `{label}` table row is absent or differs from its stamp")
        censored = sum(
            int(_num(_as_dict(row).get("censored_n")) or 0)
            for row in _as_list(finding.get("queue_by_runner_label")))
        if censored and "runnable-to-cancelled time is a censored lower bound" not in report:
            failures.append(f"{fid} omits the censored queue disclosure")

        comparison = _as_dict(finding.get("queue_label_comparison"))
        jobs = [str(job) for job in _as_list(finding.get("affected_jobs")) if str(job)]
        job = _flatten_cell(jobs[0] if jobs else str(finding.get("job") or "unknown job"))
        if comparison.get("unavailable"):
            expected_comparison = (
                f"**Runner-label comparison for `{job}`:** comparison unavailable.")
        else:
            slow = _flatten_cell(str(comparison.get("slow_label") or ""))
            lower = _flatten_cell(str(comparison.get("lower_label") or ""))
            expected_comparison = (
                f"**Runner-label comparison for `{job}`:** `{slow}` queued at p50 "
                f"{clock(comparison.get('slow_queue_p50_s'))}, while `{lower}` "
                f"queued at p50 {clock(comparison.get('lower_queue_p50_s'))}."
            )
        if expected_comparison not in report:
            failures.append(f"{fid} runner-label comparison is absent or differs from its stamp")

    return Check(
        name, not failures,
        "; ".join(failures[:8]) if failures
        else f"{len(findings)} OPT43 runner-label finding(s) match their stamps")


_VR_NO_BILL_SAVING = "no bill saving"
_VR_GROUP_HEADING_RE = re.compile(r"^<summary><strong>(OPT\d+) - ")
_VR_UNSIZED_STATEMENT_RE = re.compile(r"runner-minute saving:? unsized\b(?P<rest>.*)$",
                                      re.IGNORECASE)
_VR_NO_EFFECT_CLAIM_RE = re.compile(
    r"\bneutral\b|\bno bill saving\b|\bno runner-minute saving\b", re.IGNORECASE)


def runner_min_effect_unsized(finding: dict) -> bool:
    rm = finding.get("runner_min_saving")
    if isinstance(rm, (int, float)) and not isinstance(rm, bool):
        return False
    return not str(finding.get("runner_min_no_effect_reason") or "").strip()


def no_bill_heading_violations(findings: list, report: str) -> list[str]:
    by_pattern: dict[str, list[dict]] = {}
    for f in findings:
        if isinstance(f, dict) and not f.get("advisory"):
            by_pattern.setdefault(str(f.get("pattern") or ""), []).append(f)
    out: list[str] = []
    for line in report.splitlines():
        m = _VR_GROUP_HEADING_RE.match(line)
        if not m or _VR_NO_BILL_SAVING not in line:
            continue
        unsized = [f for f in by_pattern.get(m.group(1), [])
                   if runner_min_effect_unsized(f)]
        if unsized:
            fid = unsized[0].get("id") or "?"
            reason = str(unsized[0].get("runner_min_unsized_reason") or "").strip()
            out.append(f"{m.group(1)} group heading reads `no bill saving` but "
                       f"finding {fid} is unsized "
                       + (f"({reason})" if reason else
                          "and carries no runner_min_unsized_reason"))
    return out


def unsized_statement_violations(report: str) -> list[str]:
    out: list[str] = []
    for line in report.splitlines():
        m = _VR_UNSIZED_STATEMENT_RE.search(line)
        if m and _VR_NO_EFFECT_CLAIM_RE.search(m.group("rest")):
            out.append("an unsized runner-minute saving is also described as neutral "
                       f"or absent: {line.strip()[:160]}")
    return out


def check_no_bill_heading_for_unsized_saving(report: str, findings_path) -> Check:
    name = "an unsized runner-minute saving never reads `no bill saving` or neutral"
    try:
        data = json.loads(Path(findings_path).read_text())
    except (OSError, TypeError, ValueError):
        return Check(name, True, "findings JSON unavailable", skipped=True)
    findings = _as_list(_as_dict(data).get("findings"))
    problems = (no_bill_heading_violations(findings, report)
                + unsized_statement_violations(report))
    return Check(name, not problems, "; ".join(problems[:8]) if problems
                 else f"{len(findings)} finding(s): no unsized saving reads `no bill saving`")


_VR_BMF_MARKER_RE = re.compile(
    r"<!-- ci-speedup:bmf enabled=(true|false) held=(\d+) -->")
_VR_DEFAULT_MINUTE_BUDGET_PERCENT = 5.0
_VR_NUM = r"[0-9][0-9,]*(?:\.[0-9]+)?"
_VR_RUNNER_COST_RULE_RE = re.compile(
    r"Runner-dollar budget for this fix: apply the shared budget in the report\.\s+"
    rf"The shared budget is {_VR_NUM}% of measured monthly "
    rf"(?:compute: \${_VR_NUM} per month, \${_VR_NUM} of it used by the admitted findings"
    rf"|runner minutes: \+{_VR_NUM} runner-min/mo, \+{_VR_NUM} of it used by the "
    r"admitted findings|runner cost)\.\s+"
    r"Estimate dollars per run before and after using billed minutes\s+and a confirmed "
    r"runner rate\. Stop and ask the owner before shipping a change that\s+would exceed "
    r"the shared budget or whose cost cannot be established\.")


def _vr_strip_runner_cost_rule(text: str) -> str:
    return _VR_RUNNER_COST_RULE_RE.sub(" ", text)


_VR_BUDGET_STAMP_TOLERANCE = 0.0005 + 1e-9  # report-defaults: internal
_VR_BUDGET_RE = re.compile(
    r"<!-- ci-speedup:(minute|dollar)-budget percent=([0-9]+(?:\.[0-9]+)?) "
    r"used=([0-9]+(?:\.[0-9]+)?) limit=([0-9]+(?:\.[0-9]+)?) "
    r"admitted=(\d+) -->")


def _vr_bmf_held_back(finding: dict) -> bool:
    effect = _as_dict(finding.get("runner_minute_effect"))
    direction = str(effect.get("direction") or "").lower()
    per_run = _num(effect.get("runner_min_per_run"))
    per_month = _num(effect.get("runner_min_per_month"))
    if direction in {"added", "added_cost", "cost", "increase"}:
        return True
    if ((per_run is not None and per_run > 0)
            or (per_month is not None and per_month > 0)):
        return direction not in {"saving", "saved", "neutral"}
    pattern = str(finding.get("pattern") or "")
    if (pattern == "OPT24" and (_num(_as_dict(finding.get("selection_sized_shards")).get(
            "sample_runner_min_saved")) or 0) > 0):
        return False
    if pattern in {"OPT24", "OPT97"}:
        return True
    if pattern == "OPT83":
        return _as_dict(finding.get("independent_steps")).get("kind") == "opt83_separate_jobs"
    if pattern == "OPT81":
        return _as_dict(finding.get("faster_runner")).get("kind") != "opt81_downsize"
    if pattern == "OPT25":
        case = finding.get("opt25_case")
        if case is None:
            return str(finding.get("title") or "") == "Matrix Leg Imbalance"
        return case == "split-leg"
    if pattern == "OPT21":
        extra = _num(_as_dict(finding.get("opt21_edge_sizing")).get(
            "extra_runner_min_per_run"))
        return extra is not None and extra > 0
    return False


def _vr_bmf_has_held_option(finding: dict) -> bool:
    return (str(finding.get("pattern") or "") == "OPT89"
            and not _vr_bmf_held_back(finding))


_VR_BMF_HELD_LEAVES = frozenset({
    "cargo-test-shard", "android-emulator-shard", "playwright-parallel",
    "pytest-no-xdist", "benchmark-serial-reruns", "gradle-test-parallelism",
    "lighthouse-serial-audits",
})
_VR_BMF_CROSS_JOB_RE = re.compile(
    r"(?i)\b(?:shard|split|parallelis|parallelliz|spread|move)\w*\b[^.;]*"
    r"\b(?:jobs?|runners?|matrix|emulators)\b")
_VR_BMF_DELIVER_RE = re.compile(r"\nDELIVER & VERIFY\n((?:- .*\n?)+)")
_VR_BMF_ADDED_COST_RE = re.compile(r"Runner-minute effect of [^:\n]+: added cost")
_VR_BMF_UNSCOPED_ADDED_COST = "Runner-minute effect: added cost"


def _vr_bmf_pattern_block(report: str, pattern: str) -> str:
    match = re.search(
        rf"<details>\s*<summary><strong>{re.escape(pattern)} - .*?</details>",
        report,
        re.DOTALL,
    )
    return match.group(0) if match else ""


def _vr_bmf_disclosure(count: int) -> str:
    if count == 1:
        return ("1 wall-clock lever held back because it adds runner minutes or "
                "changes to an unpriced runner; rerun with `--bmf` to show it.")
    return (f"{count} wall-clock levers held back because they add runner minutes or "
            "change to an unpriced runner; rerun with `--bmf` to show them.")


def _vr_budget_total(data: dict) -> float | None:
    totals = _as_dict(_as_dict(data.get("runner_minute_spine")).get("totals"))
    value = _num(totals.get("completed_billable_equiv_min_per_month"))
    if value is None:
        value = _num(totals.get("billable_equiv_min_per_month"))
    return value if value is not None and value > 0 else None


def _vr_budget_cost(finding: dict, data: dict) -> float | None:
    effect = _as_dict(finding.get("runner_minute_effect"))
    monthly = _num(effect.get("runner_min_per_month"))
    if monthly is None:
        per_run = _num(effect.get("runner_min_per_run"))
        if per_run is None:
            per_run = _num(_as_dict(finding.get("opt21_edge_sizing")).get(
                "extra_runner_min_per_run"))
        volume = _num(_as_dict(data.get("per_workflow_monthly_volume")).get(
            str(finding.get("workflow_file") or "")))
        if per_run is not None and per_run > 0 and volume is not None and volume > 0:
            monthly = per_run * volume
    return monthly if monthly is not None and monthly > 0 else None


def _vr_budget_samples(finding: dict, data: dict) -> int | None:
    effect = _as_dict(finding.get("runner_minute_effect"))
    direct = _num(effect.get("sampled_runs"))
    if (direct is None and _num(effect.get("runner_min_per_month")) is None
            and _num(effect.get("runner_min_per_run")) is None):
        direct = _num(_as_dict(finding.get("opt21_edge_sizing")).get(
            "dependency_sampled_runs"))
    if direct is not None and direct > 0:
        return int(direct)
    wf = str(finding.get("workflow_file") or "")
    values = []
    for row in _as_list(_as_dict(data.get("runner_minute_spine")).get("rows")):
        if not isinstance(row, dict) or str(row.get("workflow_file") or "") != wf:
            continue
        value = _num(row.get("sampled_workflow_run_count"))
        if value is not None and value > 0:
            values.append(int(value))
    return max(values) if values else None


def _vr_budget_labels(finding: dict, data: dict) -> set[str]:
    wf = str(finding.get("workflow_file") or "")
    jobs = {str(v) for v in _as_list(finding.get("affected_jobs"))}
    labels = set()
    for row in _as_list(_as_dict(data.get("runner_minute_spine")).get("rows")):
        if not isinstance(row, dict) or str(row.get("workflow_file") or "") != wf:
            continue
        name = str(row.get("job_name") or "")
        if name in jobs or any(name.startswith(job + " (") for job in jobs):
            label = str(row.get("runner_label") or "").strip()
            if label:
                labels.add(label)
    return labels


def _vr_budget_queued_pool(finding: dict, data: dict) -> bool:
    if str(finding.get("pattern") or "") == "OPT97":
        return True
    wf = str(finding.get("workflow_file") or "")
    jobs = {str(v) for v in _as_list(finding.get("affected_jobs"))}
    own = _vr_budget_labels(finding, data)
    for other in _as_list(data.get("findings")):
        if not isinstance(other, dict) or str(other.get("pattern") or "") not in {
                "OPT43", "OPT97"}:
            continue
        same_wf = str(other.get("workflow_file") or "") == wf
        if same_wf and jobs & {str(v) for v in _as_list(other.get("affected_jobs"))}:
            return True
        queued = _vr_budget_labels(other, data)
        for label in _as_list(_as_dict(other.get("single_slot_queue")).get("labels")):
            if str(label).strip():
                queued.add(str(label).strip())
        slow = str(_as_dict(other.get("queue_label_comparison")).get("slow_label") or "")
        if slow.strip():
            queued.add(slow.strip())
        if not queued:
            if same_wf:
                return True
            continue
        if not own or own & queued:
            return True
    return False


def _vr_dollar_basis(data: dict):
    return (_PRICING.measured_monthly_value(data, classify=_vr_opt81_runner_class)
            if _PRICING is not None else None)


def _vr_budget_admissions(data: dict, percent: float) -> tuple[list[tuple[dict, float, int]], float, float]:
    monthly_dollars = _vr_dollar_basis(data)
    total = _vr_budget_total(data) if monthly_dollars is None else float(monthly_dollars)
    if total is None or not math.isfinite(percent) or percent <= 0:
        return [], 0.0, 0.0
    limit = total * percent / 100.0
    candidates = []
    for index, finding in enumerate(_as_list(data.get("findings"))):
        if not isinstance(finding, dict) or not _vr_bmf_held_back(finding):
            continue
        if _vr_budget_queued_pool(finding, data):
            continue
        saved = _num(finding.get("wall_clock_p50_s"))
        if saved is None or saved <= 0:
            continue
        if finding.get("pattern") == "OPT81":
            move = (_PRICING.quote_runner_move(finding, data, classify=_vr_opt81_runner_class)
                    if monthly_dollars is not None else None)
            if move is None:
                continue
            cost, samples = float(move.monthly_delta), move.comparison_samples
        else:
            cost, samples = _vr_budget_cost(finding, data), _vr_budget_samples(finding, data)
            if cost is not None and monthly_dollars is not None:
                quoted = _PRICING.quote_other_added_minutes(
                    finding, data, cost, classify=_vr_opt81_runner_class)
                cost = None if quoted is None else float(quoted)
        if cost is not None and samples is not None:
            candidates.append((saved / cost if cost > 0 else math.inf, index, finding, cost, samples))
    admitted = []
    used = 0.0
    for _efficiency, _index, finding, cost, samples in sorted(
            candidates, key=lambda row: (-row[0], row[1])):
        extra = max(0.0, cost)
        if used + extra <= limit + 1e-9:
            admitted.append((finding, cost, samples))
            used += extra
    return admitted, used, limit


def _vr_budget_number(value: float) -> str:
    return f"{value:,.3f}".rstrip("0").rstrip(".")


def check_bmf_runner_minute_filter(report: str, findings_path) -> Check:
    name = "default report holds back runner-minute-adding wall-clock levers"
    markers = list(_VR_BMF_MARKER_RE.finditer(report))
    try:
        data = json.loads(Path(findings_path).read_text())
    except (OSError, TypeError, ValueError):
        data = None
    held = ([f for f in _as_list(_as_dict(data).get("findings"))
             if isinstance(f, dict) and _vr_bmf_held_back(f)]
            if data is not None else [])
    held_options = ([f for f in _as_list(_as_dict(data).get("findings"))
                     if isinstance(f, dict) and _vr_bmf_has_held_option(f)]
                    if data is not None else [])
    if not markers:
        if held or held_options:
            return Check(name, False,
                         f"{len(held) + len(held_options)} lever(s) the default mode holds back, "
                         "but the report carries no bmf mode marker")
        return Check(name, True, "legacy report has no bmf mode marker", skipped=True)
    if len(markers) != 1:
        return Check(name, False, f"expected one bmf mode marker, found {len(markers)}")
    if data is None:
        return Check(name, True, "findings JSON unavailable", skipped=True)
    enabled = markers[0].group(1) == "true"
    stamped = int(markers[0].group(2))
    budget_markers = list(_VR_BUDGET_RE.finditer(report))
    admitted: list[tuple[dict, float, int]] = []
    budget_bad: list[str] = []
    allowance_re = re.compile(r"The shared budget is [0-9]+(?:\.[0-9]+)?% of measured "
                              r"monthly runner cost\.")
    if budget_markers:
        if len(budget_markers) != 1:
            budget_bad.append(f"expected one runner-budget marker, found {len(budget_markers)}")
        elif enabled:
            budget_bad.append("--bmf report carries a default budget marker")
        else:
            axis, percent_value, used_value, limit_value, admitted_count = budget_markers[0].groups()
            monthly_dollars = _vr_dollar_basis(data)
            if axis != ("minute" if monthly_dollars is None else "dollar"):
                budget_bad.append("runner-budget currency does not match the measured cost basis")
            percent = float(percent_value)
            admitted, used, limit = _vr_budget_admissions(data, percent)
            if abs(float(used_value) - used) > _VR_BUDGET_STAMP_TOLERANCE:
                budget_bad.append("runner-budget used total does not rederive")
            if abs(float(limit_value) - limit) > _VR_BUDGET_STAMP_TOLERANCE:
                budget_bad.append("runner-budget limit does not rederive")
            if int(admitted_count) != len(admitted):
                budget_bad.append("runner-budget admitted count does not rederive")
            if axis == "dollar":
                allowance = (f"The shared budget is {_vr_budget_number(percent)}% of measured "
                             f"monthly compute: ${limit:.2f} per month, "
                             f"${used:.2f} of it used by the admitted findings.")
            else:
                allowance = (f"The shared budget is {_vr_budget_number(percent)}% of measured "
                             f"monthly runner minutes: +{_vr_budget_number(limit)} "
                             f"runner-min/mo, +{_vr_budget_number(used)} of it used by "
                             "the admitted findings.")
            allowance_re = re.compile(re.escape(allowance))
            if axis == "dollar" and monthly_dollars is not None:
                summary = (f"Runner-dollar budget: ${used:.2f} of ${limit:.2f} per month used "
                           f"({_vr_budget_number(percent)}% of ${float(monthly_dollars):.2f} measured monthly "
                           "compute valued at published GitHub rates).")
            else:
                total = _vr_budget_total(data)
                summary = (f"Runner-minute budget: +{_vr_budget_number(used)} of "
                           f"+{_vr_budget_number(limit)} runner-min/mo used "
                           f"({_vr_budget_number(percent)}% of "
                           f"{_vr_budget_number(total or 0.0)} measured runner-min/mo).")
            if report.count(summary) != 1:
                budget_bad.append("runner-budget used summary is missing or duplicated")
            for finding, cost, samples in admitted:
                fid = re.sub(r"[^A-Za-z0-9_.:-]+", "_",
                             str(finding.get("id") or finding.get("pattern") or "finding"))
                if axis == "dollar":
                    sign = "-" if cost < 0 else "+" if cost > 0 else ""
                    wording = f"{sign}${abs(cost):.4f}/mo"
                else:
                    wording = f"+{_vr_budget_number(cost)} runner-min/mo"
                row = f"| `{fid}` | {wording} (estimate from {samples} sampled runs) |"
                if report.count(row) != 1:
                    budget_bad.append(f"admitted finding {fid} lacks its signed cost")
    if data.get("runner_pricing_version") == 1:
        bodies = re.findall(
            r"^#### 🤖 Prompt for your coding agent[^\n]*\n\s*```text\n(.*?)\n```",
            report, flags=re.MULTILINE | re.DOTALL)
        for number, body in enumerate(bodies, 1):
            if not all(phrase in body for phrase in (
                    "Runner-dollar budget for this fix", "before and after", "ask the owner")):
                budget_bad.append(f"prompt {number} has no complete runner-cost rule")
            elif not allowance_re.search(" ".join(body.split())):
                budget_bad.append(f"prompt {number} does not state the shared budget "
                                  "that rederives from the report")
    admitted_ids = {id(finding) for finding, _cost, _samples in admitted}
    leaves = [key for key in _VR_LEAF_CROWN_RE.findall(report)
              if key in _VR_BMF_HELD_LEAVES]
    held_after_budget = [f for f in held if id(f) not in admitted_ids]
    expected = 0 if enabled else len(held_after_budget) + len(held_options) + len(leaves)
    bad = budget_bad
    if stamped != expected:
        bad.append(f"marker says {stamped} held, expected {expected}")
    if expected and report.count(_vr_bmf_disclosure(expected)) != 1:
        bad.append("the one-line held-back disclosure is missing or duplicated")
    if not enabled:
        for f in held_after_budget:
            fid = re.sub(r"[^A-Za-z0-9_.:-]+", "_", str(f.get("id") or "x"))
            pattern = str(f.get("pattern") or "")
            if pattern == "OPT83" and f'<a id="opt83-{fid}"></a>' in report:
                bad.append(f"held OPT83 {fid} still renders a recommendation card")
            if pattern == "OPT81" and f'<a id="opt81-{fid}"></a>' in report:
                bad.append(f"held OPT81 {fid} still renders a recommendation card")
            evidence = str(f.get("evidence") or "").strip()
            if len(evidence) >= 40 and evidence in report:
                bad.append(f"held {pattern} {fid} still renders its evidence")
        for pattern in ("OPT24", "OPT97"):
            if (any(str(f.get("pattern")) == pattern for f in held_after_budget)
                    and f"<strong>{pattern} - " in report):
                bad.append(f"held {pattern} still renders a recommendation card")
        opt89 = _vr_bmf_pattern_block(report, "OPT89")
        if opt89 and "shard the test run across native runners" in opt89:
            bad.append("held OPT89 native-runner sharding still renders")
        for match in _VR_BMF_DELIVER_RE.finditer(report):
            for sentence in re.split(r"(?<=[.;])\s+", match.group(1)):
                if _VR_BMF_CROSS_JOB_RE.search(sentence) and "`--bmf`" not in sentence:
                    bad.append("a default prompt delivers a cross-job split: "
                               + sentence.strip()[:80])
    else:
        for pattern in ("OPT89", "OPT97"):
            block = _vr_bmf_pattern_block(report, pattern)
            if not block:
                continue
            if not _VR_BMF_ADDED_COST_RE.search(block):
                bad.append(f"{pattern} --bmf recipe has no signed added runner-minute cost")
            if _VR_BMF_UNSCOPED_ADDED_COST in block:
                bad.append(f"{pattern} --bmf added cost is not scoped to its job-adding option")
            if "No runner-minute saving" in block:
                bad.append(f"{pattern} --bmf recipe claims no runner-minute saving")
    return Check(name, not bad, "; ".join(bad) if bad else
                 ("--bmf recommendations enabled" if enabled
                  else f"{expected} runner-minute-adding lever(s) held back"))


_TEAMS_PREFIX = "**Teams that made this fix:**"
_TEAMS_CATALOG = re.compile(
    r"^(- )?\*\*Catalog \(background \+ fix recipe\):\*\* \S+#(opt\d+)--\S*$")
_TEAMS_DASHES = re.compile("[\u2014\u2013\u2012\u2015\u2212]")


def _team_line_at(lines: list[str], i: int) -> bool:
    return lines[i].startswith(_TEAMS_PREFIX) or lines[i].startswith("- " + _TEAMS_PREFIX)


def _without_team_lines(report: str) -> str:
    lines = report.split("\n")
    out: list[str] = []
    for i, line in enumerate(lines):
        if _team_line_at(lines, i):
            if not line.startswith("- ") and out and out[-1] == "":
                out.pop()
            continue
        out.append(line)
    return "\n".join(out)


def _expected_team_line(rows: list[dict]) -> str | None:
    md = lambda t: re.sub(r"([\\\[\]*])", r"\\\1", t)
    rows = [r for r in rows if isinstance(r, dict) and r.get("company") and r.get("playbook")]
    if not rows:
        return None
    lead = next((r for r in rows if r.get("result")), None)
    text = _TEAMS_PREFIX
    if lead:
        source = f" ([source]({lead['source']}))" if lead.get("source") else ""
        result = md(lead["result"]).rstrip()
        text += (f" **{md(lead['company'])}**, [{md(lead.get('title', ''))}]"
                 f"({lead.get('technique', lead['playbook'])}){source}: {result}")
        if not result.endswith((".", "!", "?")):
            text += "."
    others: dict[str, str] = {}
    for r in rows:
        if not lead or r["company"] != lead["company"]:
            others.setdefault(r["company"], r["playbook"])
    names = [f"[{md(n)}]({u})" for n, u in sorted(others.items(), key=lambda kv: kv[0].casefold())]
    if len(names) > 5:
        names = names[:5] + [f"{len(others) - 5} more"]
    if names:
        text += (" Also: " if lead else " ") + ", ".join(names) + "."
    return text


def check_team_lines(report: str) -> Check:
    name = "teams named under a finding come from the shipped map, results word for word"
    lines = report.split("\n")
    found = [i for i in range(len(lines)) if _team_line_at(lines, i)]
    if not found:
        return Check(name, True, "no teams line in this report")
    path = Path(__file__).resolve().parents[1] / "references" / "pattern-companies.json"
    try:
        patterns = json.loads(path.read_text(encoding="utf-8"))["patterns"]
    except (OSError, ValueError, KeyError, TypeError):
        return Check(name, False, f"{len(found)} teams line(s) but no readable {path.name}")
    norm = lambda t: _TEAMS_DASHES.sub("-", t)
    bad: list[str] = []
    for i in found:
        line = lines[i]
        bullet = line.startswith("- ")
        j = i - 1 if bullet else i - 2
        m = _TEAMS_CATALOG.match(lines[j]) if j >= 0 else None
        if not m or (not bullet and lines[i - 1] != ""):
            bad.append(f"line {i + 1}: not directly under a catalog link")
            continue
        pid = m.group(2).upper()
        expected = _expected_team_line(patterns.get(pid) or [])
        if expected is None:
            bad.append(f"line {i + 1} ({pid}): the shipped map names no team for {pid}")
        elif norm(line[2:] if bullet else line) != norm(expected):
            bad.append(f"line {i + 1} ({pid}): differs from the line the shipped map supports")
    return Check(name, not bad,
                 f"{len(found)} teams line(s) match the shipped map" if not bad else "; ".join(bad))


def run_checks(report, report_path, findings_path, skill_repo, clone=None):
    teams = check_team_lines(report)
    report = _without_team_lines(report)
    return [teams,
        check_primary_section_present(report, findings_path),
        check_static_only_banner_matches_ci_shape(report, findings_path),
        check_headline_names_wall_clock(report),
        check_commit_wall_clock_projection(report, findings_path),
        check_headline_followup(report, findings_path),
        check_pole_anchors_resolve(report),
        check_rca_hands_off_never_prescribes(report),
        check_job_adding_prompts_state_runner_minute_effect(report, findings_path),
        check_split_job_prompts_preserve_gate(report),
        check_wall_clock_runner_minute_effects(report, findings_path),
        check_measured_cause_matches_rendered_timeline(report),
        check_secondary_step_observations(report, findings_path),
        check_skip_family_prompts_carry_pending_caveat(report),
        check_also_noticed_count_honest(report),
        check_no_bill_heading_for_unsized_saving(report, findings_path),
        check_bmf_runner_minute_filter(report, findings_path),
        check_coverage_disclosed(report, findings_path),
        check_pr_sample_stop_reason(report, findings_path),
        check_run_list_gaps_named(report, findings_path),
        check_timing_source_row(report, findings_path),
        check_required_check_advice_proof(report, findings_path),
        check_prefetch_plan_consumed(report, findings_path),
        check_cost_spine_shallow_disclosed(report, findings_path),
        check_date_matches_filename(report, report_path),
        check_no_typographic_dashes(report),
        check_pr_lifecycle_block(report, findings_path),
        check_fences_balanced(report),
        check_no_domain_leakage(report),
        check_skill_commit_provenance(report, skill_repo),
        check_rendered_patterns_exist(report, findings_path),
        check_windows_setup_guidance(report, findings_path),
        check_data_driven_have_signal(findings_path),
        check_opt13_build_in_script_provenance(findings_path),
        check_opt106_runtime_loader_provenance(findings_path),
        check_test_schema_build(report, findings_path),
        check_speed_poles_complete(report, findings_path),
        check_non_pr_step_drill_source(report, findings_path),
        check_unexplained_spend_rows(report, findings_path),
        check_aggregation_gate_poles_never_prescribe(report, findings_path),
        check_pole_drill_belongs_to_its_job(report, findings_path),
        check_pole_audit_link_reference_resolves(report),
        check_gap_fill_evidence_grounded(report, findings_path),
        check_start_delay_stages_match_findings(report, findings_path),
        check_no_root_cause_pole_is_gap_filled(report),
        check_dropped_check_not_framed_on_path(report, findings_path),
        check_demoted_pole_not_framed_typical_gate(report, findings_path),
        check_unconfirmed_checks_have_no_direct_credit_or_gate_framing(
            report, findings_path),
        check_headline_slowest_matches_stamp(report, findings_path, report_path),
        check_headline_floor_presence_reconciled(report, findings_path),
        check_headline_presence_causal_only_when_minority(report, findings_path),
        check_opt21_edge_sizing_rederived(report, findings_path),
        check_headline_chain_matches_stamp(report, findings_path, report_path),
        check_aggregate_total_ge_largest_member(report, findings_path, report_path),
        check_headline_wait_within_makespan(report, findings_path, report_path),
        check_commit_queue_work_credit(report, findings_path, report_path),
        check_queue_runner_label_evidence(report, findings_path),
        check_headline_basis_excludes_fileless(report, findings_path, report_path),
        check_saving_within_measured_compute(report, findings_path),
        check_saving_carries_measured_basis(report, findings_path),
        check_claims_cover_framing_vocabulary(report, report_path),
        check_tier2_neutrality_derived(report, findings_path, report_path),
        check_tier2_measured_basis(report, findings_path),
        check_opt79_uncredited_rows_rederived(report, findings_path),
        check_opt82_type_aware_lint_uncredited(report, findings_path),
        check_opt124_release_build_targets_uncredited(report, findings_path),
        check_opt83_parallel_steps(report, findings_path),
        check_opt84_tool_swap(report, findings_path),
        check_opt79_findings_rederived(report, findings_path),
        check_opt81_runner_comparison_rederived(report, findings_path),
        check_starsling_trial_suggestion(report, findings_path),
        check_tier2_total_deoverlapped(report, findings_path, report_path),
        check_no_timing_endpoint_citation(report, report_path),
        check_tier2_claims_derivation_basis(report, findings_path, report_path),
        check_tier2_headline_matches_stamp(report, findings_path, report_path),
        check_tier2_savings_rows_backed_by_cost_spine(report, findings_path),
        check_opt64_minimum_sample(report, findings_path),
        check_opt108_comment_saving_rederived(report, findings_path),
        check_runner_minute_spine_contract(report, findings_path),
        check_cost_spine_contents_count_matches_table(report, findings_path),
        check_cost_spine_runner_host_split(report, findings_path),
        check_drill_log_capture_relation(report, findings_path),
        check_no_rate_derived_dollars(report, findings_path),
        check_default_branch_push_lane_isolated(report, findings_path),
        check_minority_gate_tails(report, findings_path),
        check_opt80_tail_lines(report, findings_path),
        check_opt80_tail_withheld_reasons(report, findings_path),
        check_structural_pole_has_measured_step(findings_path),
        check_step_cited_within_job_window(findings_path),
        check_stamped_decomposition_within_job(findings_path),
        check_declared_timelines_readable(findings_path),
        check_pole_omitted_steps_line(report, findings_path),
        check_structural_step_category_not_payload_binned_as_build(findings_path),
        check_detector_leaf_agrees_with_dominant_category(report, findings_path),
        check_pole_ceiling_within_cooccurrence(report, findings_path),
        check_recoverable_within_wait(report, findings_path, report_path),        # issue #66 fix 2
        check_config_era_boundary(report, findings_path, report_path),            # issue #66 fix 1
        check_era_enumeration_bound(report, findings_path, report_path),           # issue #69
        check_era_disclosure_matches_enumeration(report, findings_path, report_path),  # issue #74
        check_era_chain_spine_bound_to_kept_era(report, findings_path, report_path),  # issue #80
        check_cluster_lever_ceiling_escapes_sibling(report, findings_path),
        check_headline_consumes_stamped_cluster_ceiling(report, findings_path),
        check_headline_lever_is_presence_eligible(report, findings_path),
        check_headline_cluster_lever_on_spine(report, findings_path),               # issue #114
        check_headline_wait_is_divergence_correct(report, findings_path, report_path),  # issue #115
        check_spine_heavy_check_disclosed(report, findings_path),
        check_workflow_gate_frequency_matches(report, findings_path),
        check_gate_frequency_confidence(report, findings_path),
        check_gate_sample_coverage(report, findings_path),
        check_pole_groups_and_bottom_agree(report, findings_path),
        check_bimodal_pole_one_states_modes_and_slow_win(report, findings_path),
        check_pole_not_reframed_as_hygiene(report, findings_path),
        check_toc_also_noticed_label_honest(report),
        check_cache_claim_backed_by_distribution(report, findings_path),
        check_cache_framing_matches_distribution(report, findings_path),
        check_cache_sizing_guards(report, findings_path),
        check_headline_pole_actually_gates(report, findings_path),
        check_pole_counts_match_the_pole_basis(report, findings_path),
    ]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Verify a ci-speedup report's invariants.")
    p.add_argument("--report", required=True, type=Path)
    p.add_argument("--findings", type=Path, help="findings JSON the report came from")
    p.add_argument("--skill-repo", type=Path, help="skill git checkout, to check commit provenance")
    p.add_argument("--clone", type=Path, help="(accepted for compatibility; unused by the RCA report)")
    args = p.parse_args(argv)

    report = args.report.read_text(encoding="utf-8")
    checks = run_checks(report, args.report, args.findings, args.skill_repo, args.clone)

    failed = 0
    for c in checks:
        tag = "SKIP" if c.skipped else ("PASS" if c.ok else "FAIL")
        if not c.skipped and not c.ok:
            failed += 1
        print(f"{tag}  {c.name}" + (f"  - {c.detail}" if c.detail else ""))
    print()
    if failed:
        print(f"❌ {failed} check(s) failed")
        claims = args.report.name + ".claims.json"
        if not args.report.with_name(claims).exists():
            print(f"{claims} is not beside the report, and some checks fail without it. If "
                  "this is a saved copy, check the original in the session folder instead.")
        return 1
    print("✅ all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
