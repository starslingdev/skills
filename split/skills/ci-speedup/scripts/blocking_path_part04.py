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
    rows = doc.setdefault("analysis_dispositions", [])
    if any(str(row.get("key") or "") == key for row in rows if isinstance(row, dict)):
        return
    rows.append({"key": key, "check": check, "status": status, "reason": reason})
    print(f"ci-speedup: --analysis {key or '<unbound>'} {status}"
          + (f" for {check}" if check else "") + f": {reason}", file=sys.stderr)


def _report_unmatched_analysis_dispositions(doc: dict[str, Any],
                                            analyses: dict[str, Any]) -> None:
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
    return Path(__file__).resolve().parent.parent


def _skill_scripts_tree_sha(scripts_dir: Path | str | None = None) -> str | None:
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
    try:
        r = subprocess.run(
            ["git", "-C", str(_skill_root()), "ls-files", "--error-unmatch",
             "scripts/blocking_path.py"],
            capture_output=True, text=True, timeout=10)
        return r.returncode == 0
    except (FileNotFoundError, subprocess.SubprocessError):
        return False


def _gaps_root_default() -> Path | None:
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
