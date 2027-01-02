def _measured_billable_index(
        spine: dict[str, Any] | None, *, all_runs: bool = False
) -> "tuple[dict[tuple[str, str], float], dict[str, list[float]]] | None":
    if not isinstance(spine, dict) or spine.get("render_ready") is not True:
        return None
    rows = spine.get("rows")
    if not isinstance(rows, list):
        return None

    split = (not all_runs
             and spine.get("measured_compute_basis") == "completed_job_runs_only")

    def _bill(row: dict[str, Any]) -> float:
        v = row.get("completed_billable_equiv_min_per_month") if split else None
        if v is None:
            v = row.get("billable_equiv_min_per_month")
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0

    by_wf_job: dict[tuple[str, str], float] = {}
    by_job: dict[str, list[float]] = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        wf = str(r.get("workflow_file") or "")
        jb = _whole_run_cancel_base_key(r.get("job_name") or "")
        if not (wf and jb):
            continue
        bill = _bill(r)
        by_wf_job[(wf, jb)] = by_wf_job.get((wf, jb), 0.0) + bill
        by_job.setdefault(jb, []).append(bill)
    if not by_wf_job:
        return None
    return by_wf_job, by_job


def _templated_job_bases(job_graph: Any, wf: str) -> frozenset[str]:
    jobs = job_graph.get(wf) if isinstance(job_graph, dict) else None
    if not isinstance(jobs, dict):
        return frozenset()
    out = set()
    for jid, meta in jobs.items():
        if _job_name_is_templated(meta):
            base = _whole_run_cancel_base_key(str(jid))
            if base:
                out.add(base)
    return frozenset(out)


def _job_name_is_templated(meta: Any) -> bool:
    meta = meta if isinstance(meta, dict) else {}
    return "${{" in str(meta.get("name") or "") and not meta.get("reusable")


def _own_workflow_job_identities(job_graph: Any, wf: str, job: str) -> list[str]:
    b = _whole_run_cancel_base_key(job)
    out = [b] if b else []
    jobs = job_graph.get(wf) if isinstance(job_graph, dict) else None
    if not isinstance(jobs, dict):
        return out
    names: dict[str, int] = {}
    resolved: list[tuple[str, str]] = []
    for jid, meta in jobs.items():
        meta = meta if isinstance(meta, dict) else {}
        nm = _whole_run_cancel_base_key(str(meta.get("name") or jid))
        resolved.append((_whole_run_cancel_base_key(str(jid)), nm))
        if nm:
            names[nm] = names.get(nm, 0) + 1
    for kb, nm in resolved:
        if names.get(nm, 0) > 1:
            continue
        for alias in ((nm,) if kb == b else ((kb,) if nm == b else ())):
            if alias and alias not in out:
                out.append(alias)
    return out


def _own_workflow_billable(
        wf: str, jobs: "list[str]",
        by_wf_job: dict[tuple[str, str], float],
        job_graph: Any) -> tuple[float, int, int]:
    measured = 0.0
    matched = 0
    seen: set[str] = set()
    for j in jobs:
        cands = _own_workflow_job_identities(job_graph, wf, j)
        if not cands:
            continue
        key = next(((wf, c) for c in cands if (wf, c) in by_wf_job), None)
        ident = key[1] if key else cands[0]
        if ident in seen:
            continue
        seen.add(ident)
        if key:
            matched += 1
            measured += by_wf_job[key]
    return measured, matched, len(seen)


def _measured_billable_for_jobs(
        wf: str, jobs: "list[str]",
        by_wf_job: dict[tuple[str, str], float],
        by_job: dict[str, list[float]],
        templated: frozenset[str] = frozenset(),
        job_graph: Any = None) -> tuple[float, int, int]:
    measured = 0.0
    matched = 0
    seen: set[str] = set()
    for j in jobs:
        base = _whole_run_cancel_base_key(j)
        if not base or base in seen:
            continue
        cands = _own_workflow_job_identities(job_graph, wf, j)
        key = next(((wf, cand) for cand in cands
                    if (wf, cand) in by_wf_job), None)
        ident = key[1] if key else base
        if ident in seen:
            continue
        seen.add(ident)
        if key is not None:
            matched += 1
            measured += by_wf_job[key]
        elif base not in templated:
            alt = by_job.get(base)
            if alt:
                matched += 1
                measured += max(alt)
    return measured, matched, len(seen)


_RM_DOOR_DERIVE = "derive"                  # saving = rate x measured (OPT45 cancel model)
_RM_DOOR_CLAMP = "clamp"                    # saving = min(modeled, measured) (serial gates / OPT73)
_RM_DOOR_NOT_DERIVABLE = "not_spine_derivable"  # visible whitelist — retained, stamped, reasoned
_RM_DOOR_UNCLASSIFIED = "unclassified"      # loud sentinel — a pattern with no declared policy

_RM_DOOR_OVERRIDES: dict[str, tuple[str, str]] = {
    "OPT14": (_RM_DOOR_CLAMP,
              "repeated setup — per-run modeled credit clamped to the affected "
              "jobs' measured cost-spine billable"),
    "OPT15": (_RM_DOOR_CLAMP,
              "cross-workflow repeated build — per-run modeled credit clamped to "
              "the affected jobs' measured cost-spine billable"),
    "OPT105": (_RM_DOOR_CLAMP,
               "repeated local-hook work — measured step-time credit clamped to "
               "the affected jobs' measured cost-spine billable"),
    "OPT106": (_RM_DOOR_CLAMP,
               "profiled runtime TypeScript loader self time — measured per-run "
               "credit clamped to the affected job's measured cost-spine billable"),
    "OPT112": (_RM_DOOR_CLAMP,
               "measured same-key fresh-versus-old Go build-cache slowdown — "
               "credit clamped to the affected job's measured cost-spine billable"),
    "OPT45": (_RM_DOOR_DERIVE,
              "whole-run cancel — hit_rate x the affected jobs' measured billable"),
    "OPT29": (_RM_DOOR_DERIVE,
              "merge-queue step-level skip — hit_rate x the affected job's measured billable "
              "(only runner provisioning is wasted; the credited figure is a ceiling)"),
    "OPT77": (_RM_DOOR_NOT_DERIVABLE,
              "measured setup-prefix detector — basis is the per-job leading setup "
              "prefix measured from the jobs API steps[] timestamps (removed setup "
              "runtime), not the per-job cost spine and not an eliminated-runs slice"),
    "OPT79": (_RM_DOOR_NOT_DERIVABLE,
              "measured cache-block detector — basis is one job's restore + install "
              "+ post-save step timings split by the run log's own cache hit/miss "
              "line, not the per-job cost spine and not an eliminated-runs slice"),
    "OPT82": (_RM_DOOR_NOT_DERIVABLE,
              "uncredited type-aware lint detector — no runner-minute or wall-clock "
              "saving is credited; the lint step's measured p50 (the lint job's "
              "when the step was not separately measured) is stamped as a "
              "ceiling and the prompt requires a benchmark first"),
    "OPT83": (_RM_DOOR_NOT_DERIVABLE,
              "uncredited parallel-steps detector — no runner-minute or wall-clock "
              "saving is credited; the candidate steps' p50 sum minus the slowest is "
              "stamped as an upper bound and the prompt requires a benchmark first"),
    "OPT84": (_RM_DOOR_NOT_DERIVABLE,
              "uncredited tool-swap detector — no runner-minute or wall-clock saving "
              "is credited; the step's measured p50 is stamped as a ceiling and the "
              "card asks for a benchmark first on the same commit and runner class"),
    "OPT80": (_RM_DOOR_NOT_DERIVABLE,
              "measured checkout tail-excess detector — basis is one step's "
              "mean-minus-p50 across the sample (jobs API steps[] timestamps), "
              "proven from the tail runs' own logs; not the per-job cost spine "
              "and not an eliminated-runs slice"),
    "OPT73": (_RM_DOOR_CLAMP,
              "cluster-floor lever — modeled shared-step credit, clamped to the "
              "affected jobs' measured cost-spine billable"),
    "OPT70": (_RM_DOOR_NOT_DERIVABLE, "structural step decomposition — per-job step basis, disclosed as a decomposition estimate"),
    "OPT71": (_RM_DOOR_NOT_DERIVABLE, "structural step decomposition — per-job step basis, disclosed as a decomposition estimate"),
    "OPT72": (_RM_DOOR_NOT_DERIVABLE, "structural step decomposition — per-job step basis, disclosed as a decomposition estimate"),
    "OPT74": (_RM_DOOR_NOT_DERIVABLE, "structural step decomposition — per-job step basis, disclosed as a decomposition estimate"),
    "OPT75": (_RM_DOOR_NOT_DERIVABLE, "structural step decomposition — per-job step basis, disclosed as a decomposition estimate"),
}


def _rm_door_policy(pattern: str) -> tuple[str, str]:
    if pattern in _RM_DOOR_OVERRIDES:
        return _RM_DOOR_OVERRIDES[pattern]
    cfg = _SIZING.get(pattern)
    if cfg is None:
        return (_RM_DOOR_UNCLASSIFIED,
                f"pattern {pattern!r} credits a runner-minute saving but has no door "
                "policy — classify it in _RM_DOOR_OVERRIDES or give it a _SIZING model")
    model = cfg.get("model")
    if model == "measured" and cfg.get("cap_to_measured_compute"):
        return (_RM_DOOR_CLAMP, "measured step-based estimate capped to the affected jobs' completed compute")
    if model == "measured":
        return (_RM_DOOR_NOT_DERIVABLE,
                "measured run-elimination detector — basis is the eliminated runs / "
                "prior-attempt slice (its own gh sizing), not the per-job cost spine")
    if model in ("direct", "runner-min-only", "wall-clock-negative", "parallel-rebalance"):
        return (_RM_DOOR_NOT_DERIVABLE,
                "modeled static estimate (default_s / hit_rate), disclosed as modeled "
                "in the report's sized-of-total ratio — not a spine-billable derivation")
    return (_RM_DOOR_UNCLASSIFIED,
            f"unknown _SIZING model {model!r} for {pattern!r} — declare its door policy")


def _positive_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0


def _reground_runner_minute_savings(
        findings: list[dict[str, Any]], spine: dict[str, Any] | None,
        job_graph: Any = None) -> None:
    index = _measured_billable_index(spine)
    all_index = _measured_billable_index(spine, all_runs=True)
    _reground_whole_run_cancel_saving(findings, spine, index=index)
    spine_binds = _spine_binds(spine)

    def _unsize_no_basis(f: dict[str, Any]) -> None:
        f["runner_min_saving"] = None
        f["runner_min_basis"] = "unmeasured_no_spine_match"
        f["size_note"] = (
            (str(f.get("size_note") or "") + "; " if f.get("size_note") else "")
            + "runner-minutes not sized — no affected job resolved to a cost-spine "
            "row with measured billable compute, so there is no measured basis to "
            "bound the saving")
        f["runner_min_unsized_reason"] = _NO_SPINE_MATCH_REASON

    for f in findings:
        saving = f.get("runner_min_saving")
        if not _positive_number(saving):
            continue
        if f.get("runner_min_basis"):
            continue                      # already stamped this pass (OPT45)
        pattern = str(f.get("pattern") or "")
        policy, reason = _rm_door_policy(pattern)
        if policy == _RM_DOOR_NOT_DERIVABLE:
            f["runner_min_basis"] = "not_spine_derivable"
            f["runner_min_door_note"] = reason
            _cap_at_measured_compute(f, saving, index, job_graph, all_index=all_index)
            continue
        if policy == _RM_DOOR_UNCLASSIFIED:
            f["runner_min_basis"] = "UNCLASSIFIED_door_policy"
            f["runner_min_door_note"] = reason
            continue
        if index is None:
            if spine_binds:
                _unsize_no_basis(f)
            else:
                f["runner_min_basis"] = "unmeasured_no_spine"
            continue
        by_wf_job, by_job = index
        wf = str(f.get("workflow_file") or "")
        jobs = [str(j) for j in (f.get("affected_jobs") or []) if str(j).strip()]
        measured, matched, distinct = (_measured_billable_for_jobs(
            wf, jobs, by_wf_job, by_job, _templated_job_bases(job_graph, wf),
            job_graph)
                                       if jobs else (0.0, 0, 0))
        if matched > 0 and measured <= 0 and _all_runs_excluded(
                wf, jobs, all_index, measured, job_graph):
            _mark_all_runs_excluded(f)
            continue
        if matched == 0 or measured <= 0:
            _unsize_no_basis(f)
            continue
        if policy == _RM_DOOR_DERIVE:
            f["runner_min_basis"] = "UNCLASSIFIED_door_policy"
            f["runner_min_door_note"] = (
                f"pattern {pattern!r} declares a DERIVE door policy but reached the "
                "shared clamp loop unstamped — its derivation pre-pass did not run; "
                "wire it like OPT45's _reground_whole_run_cancel_saving")
            continue
        measured = round(measured, 1)
        if float(saving) > measured + 1e-9:
            f["runner_min_saving"] = measured
            f["runner_min_basis"] = "measured_spine_clamped"
            cov = "" if matched == distinct else f" ({matched}/{distinct} affected jobs measured)"
            f["size_note"] = (
                (str(f.get("size_note") or "") + "; " if f.get("size_note") else "")
                + f"clamped to the affected jobs' MEASURED monthly billable compute of "
                f"completed job runs ({measured:g} min/mo from the cost spine){cov} — a "
                f"fix cannot save "
                f"more minutes than the jobs consume")
        else:
            f["runner_min_basis"] = "measured_spine_billable"


def _cap_at_measured_compute(
        f: dict[str, Any], saving: float,
        index: "tuple[dict[tuple[str, str], float], dict[str, list[float]]] | None",
        job_graph: Any, all_index: Any = None) -> None:
    if index is None:
        return
    if f.get("sizing_basis") == "measured":
        return
    cert = f.get("tier2_neutrality")
    if isinstance(cert, dict) and cert:
        return
    wf = str(f.get("workflow_file") or "")
    jobs = [str(j) for j in (f.get("affected_jobs") or []) if str(j).strip()]
    if not jobs:
        return
    every_run = _measured_compute_basis_for(f) == "all_runs"
    use = all_index if (every_run and all_index is not None) else index
    by_wf_job, _by_job = use
    measured, matched, distinct = _own_workflow_billable(wf, jobs, by_wf_job, job_graph)
    figure = ("of every sampled run" if every_run else "of completed job runs")
    if (not every_run and all_index is not None and matched > 0
            and measured <= 0):
        every, a_matched, a_distinct = _own_workflow_billable(
            wf, jobs, all_index[0], job_graph)
        if a_matched > 0 and every > 0:
            _mark_all_runs_excluded(f)
            return
    measured = max(round(measured, 1), 0.0)
    if matched == 0 or float(saving) <= measured + 1e-9:
        return
    f["runner_min_saving"] = measured
    f["runner_min_basis"] = "measured_spine_clamped"
    cov = "" if matched == distinct else f" ({matched}/{distinct} affected jobs measured)"
    cap = (f"MEASURED monthly billable compute {figure} ({measured:g} min/mo from the "
           f"cost spine){cov} — a fix cannot save more minutes than the jobs consume"
           ) if measured > 0 else (
           f"MEASURED monthly billable compute {figure}, which rounds to 0 min/mo: the "
           "affected jobs measured no billable compute in the sample to that precision, so "
           f"there is no bill saving{cov}")
    f["size_note"] = (
        (str(f.get("size_note") or "") + "; " if f.get("size_note") else "")
        + f"estimate of {float(saving):g} min/mo capped at the affected jobs' " + cap)


def _round3(value: float) -> float:
    return round(float(value), 3)


def _runner_minute_spine_source_runs(
    events_jobs_by_wf: dict[str, dict[str, list[list[dict[str, Any]]]]],
    jobs_per_run_by_wf: dict[str, list[list[dict[str, Any]]]],
    wf_path: str,
) -> tuple[str, list[list[dict[str, Any]]]]:
    by_event = events_jobs_by_wf.get(wf_path) or {}
    if by_event:
        runs = [run for event in sorted(by_event) for run in by_event[event]]
        return "all-events", runs
    return "sampled-scope", list(jobs_per_run_by_wf.get(wf_path) or [])


def _spine_identity_text(value: object) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _append_runner_minute_spine_rows(
    rows: list[dict[str, Any]],
    *,
    wf_path: str,
    workflow_volume: int,
    runs: list[list[dict[str, Any]]],
    sampled_workflow_runs: int,
    event_scope: str,
    status_filter: str,
    attempt_filter: str,
    volume_filter: str,
) -> None:
    from runner_pricing import hosted_job

    if sampled_workflow_runs <= 0:
        return
    buckets: dict[tuple[str, str], dict[str, Any]] = {}
    for run_jobs in runs:
        for job in run_jobs:
            name = _spine_identity_text(job.get("name"))
            if not name:
                continue
            duration_s = _job_duration_s(job)
            billed_min = _billable_equiv_min(job)
            if duration_s is None or billed_min is None:
                continue
            if (job.get("conclusion") or "").lower() == "skipped":
                continue
            duration_s = max(float(duration_s), 0.0)
            runner_label = _job_runner_label(job)
            if not runner_label:
                continue
            key = (name, runner_label)
            bucket = buckets.setdefault(key, {
                "durations_s": [],
                "billable_min": [],
                "sample_window": [],
                "completed_billable_min": 0,
                "completed_occurrences": 0,
                "github_hosted": True,
                "other_runner_group": False,
                "excluded_billable_min": 0,
                "excluded_occurrences": 0,
                "excluded_by_reason": {r: 0 for r in _SPINE_UNFINISHED_REASONS},
            })
            bucket["durations_s"].append(float(duration_s))
            bucket["billable_min"].append(float(billed_min))
            reason = _spine_unfinished_reason(job, duration_s)
            if reason is None:
                bucket["completed_billable_min"] += int(billed_min)
                bucket["completed_occurrences"] += 1
                bucket["github_hosted"] &= hosted_job(job)
                bucket["other_runner_group"] |= bool(
                    job.get("runner_group_name") and not hosted_job(job))
            else:
                bucket["excluded_billable_min"] += int(billed_min)
                bucket["excluded_occurrences"] += 1
                bucket["excluded_by_reason"][reason] += 1
            created = str(job.get("_run_created_at") or "").strip()
            if created:
                bucket["sample_window"].append(created)
    for (job_name, runner_label), bucket in sorted(buckets.items()):
        occurrences = len(bucket["durations_s"])
        if occurrences <= 0:
            continue
        positive_duration_occurrences = sum(1 for d in bucket["durations_s"] if d > 0)
        occurrence_fraction = occurrences / sampled_workflow_runs
        effective_monthly = workflow_volume * occurrence_fraction
        mean_compute_s = _round3(sum(bucket["durations_s"]) / occurrences)
        mean_billed = _round3(sum(bucket["billable_min"]) / occurrences)
        raw_min_month = (mean_compute_s / 60.0) * effective_monthly
        billed_min_month = mean_billed * effective_monthly
        window = sorted(bucket["sample_window"])
        if not window:
            continue
        row_billable = _round3(billed_min_month)
        completed_min, excluded_min = _spine_split_monthly(
            row_billable, bucket["completed_billable_min"], bucket["excluded_billable_min"])
        rows.append({
            "workflow_file": wf_path,
            "job_name": job_name,
            "runner_label": runner_label,
            "event_scope": event_scope,
            "status_filter": status_filter,
            "attempt_filter": attempt_filter,
            "volume_filter": volume_filter,
            "sample_window_start": window[0],
            "sample_window_end": window[-1],
            "sampled_workflow_run_count": sampled_workflow_runs,
            "sampled_job_occurrence_count": occurrences,
            "sampled_positive_duration_occurrence_count": positive_duration_occurrences,
            "occurrence_fraction": _round3(occurrence_fraction),
            "workflow_30d_volume": workflow_volume,
            "effective_monthly_job_volume": _round3(effective_monthly),
            "mean_sampled_compute_seconds": mean_compute_s,
            "mean_sampled_billable_equiv_minutes": mean_billed,
            "raw_compute_runner_min_per_month": _round3(raw_min_month),
            "billable_equiv_min_per_month": row_billable,
            "completed_occurrence_count": bucket["completed_occurrences"],
            **({"github_hosted": True} if bucket["github_hosted"]
               and bucket["completed_occurrences"] else
               {"github_hosted": False} if bucket["other_runner_group"] else {}),
            "completed_sampled_billable_min": bucket["completed_billable_min"],
            "completed_billable_equiv_min_per_month": completed_min,
            "excluded_unfinished_occurrence_count": bucket["excluded_occurrences"],
            "excluded_unfinished_sampled_billable_min": bucket["excluded_billable_min"],
            "excluded_unfinished_billable_equiv_min_per_month": excluded_min,
            "excluded_unfinished_by_reason": dict(bucket["excluded_by_reason"]),
        })


_SPINE_UNFINISHED_REASONS: tuple[str, ...] = ("timed_out", "cancelled", "kill_window")


def _spine_unfinished_reason(job: dict[str, Any], duration_s: float) -> str | None:
    conclusion = str(job.get("conclusion") or "").lower()
    if conclusion in ("timed_out", "cancelled"):
        return conclusion
    if conclusion == "failure" and float(duration_s) >= _OPT57_NEAR_DEFAULT_TIMEOUT_S:
        return "kill_window"
    return None


def _spine_split_monthly(row_billable: float, completed_sampled: int,
                         excluded_sampled: int) -> tuple[float, float]:
    total = completed_sampled + excluded_sampled
    if total <= 0:
        return 0.0, 0.0
    return (_round3(row_billable * completed_sampled / total),
            _round3(row_billable * excluded_sampled / total))


def _build_runner_minute_spine(
    events_jobs_by_wf: dict[str, dict[str, list[list[dict[str, Any]]]]],
    jobs_per_run_by_wf: dict[str, list[list[dict[str, Any]]]],
    vol_by_wf: dict[str, int | None],
    repo_visibility: str | None,
    prior_attempt_jobs_by_wf: dict[str, dict[str, Any]] | None = None,
    workflows_in_play: list[str] | set[str] | None = None,
    triaged_workflows_included: list[str] | set[str] | None = None,
    coverage_fetch_failures: int = 0,
) -> dict[str, Any] | None:
    rows: list[dict[str, Any]] = []
    prior_attempt_jobs_by_wf = prior_attempt_jobs_by_wf or {}

    def _is_volume_count(value: object) -> bool:
        return isinstance(value, int) and not isinstance(value, bool)

    workflows_in_play_set = {
        str(wf) for wf in (workflows_in_play or []) if str(wf)
    }
    triaged_included = sorted({
        str(wf) for wf in (triaged_workflows_included or []) if str(wf)
    })
    for wf_path in sorted(set(events_jobs_by_wf) | set(jobs_per_run_by_wf) |
                          set(prior_attempt_jobs_by_wf)):
        workflow_volume = vol_by_wf.get(wf_path)
        if not _is_volume_count(workflow_volume) or workflow_volume < 0:
            continue
        event_scope, runs = _runner_minute_spine_source_runs(
            events_jobs_by_wf, jobs_per_run_by_wf, wf_path)
        _append_runner_minute_spine_rows(
            rows, wf_path=wf_path, workflow_volume=workflow_volume, runs=runs,
            sampled_workflow_runs=len(runs),
            event_scope=event_scope, status_filter="success", attempt_filter="latest",
            volume_filter="all-status")
        prior = prior_attempt_jobs_by_wf.get(wf_path) or {}
        prior_runs = prior.get("runs") if isinstance(prior, dict) else None
        prior_sampled_n = prior.get("sampled_workflow_run_count") if isinstance(prior, dict) else None
        if (isinstance(prior_runs, list) and _is_volume_count(prior_sampled_n)):
            _append_runner_minute_spine_rows(
                rows, wf_path=wf_path, workflow_volume=workflow_volume, runs=prior_runs,
                sampled_workflow_runs=prior_sampled_n,
                event_scope=str(prior.get("event_scope") or "all-events"),
                status_filter="all-status", attempt_filter="prior",
                volume_filter="all-status")
    if not rows and not workflows_in_play_set:
        return None
    latest_attempt_row_count = sum(1 for row in rows if row.get("attempt_filter") == "latest")
    prior_attempt_row_count = sum(1 for row in rows if row.get("attempt_filter") == "prior")
    total_raw = sum(float(r["raw_compute_runner_min_per_month"]) for r in rows)
    total_billed = sum(float(r["billable_equiv_min_per_month"]) for r in rows)
    total_completed = sum(float(r["completed_billable_equiv_min_per_month"]) for r in rows)
    excluded_unfinished = {
        "job_run_count": sum(int(r["excluded_unfinished_occurrence_count"]) for r in rows),
        "sampled_billable_min": sum(
            int(r["excluded_unfinished_sampled_billable_min"]) for r in rows),
        "billable_equiv_min_per_month": _round3(sum(
            float(r["excluded_unfinished_billable_equiv_min_per_month"]) for r in rows)),
        "by_reason": {reason: sum(int(r["excluded_unfinished_by_reason"][reason])
                                  for r in rows)
                      for reason in _SPINE_UNFINISHED_REASONS},
    }
    for row in rows:
        denom = total_billed
        row["share_of_all_row_total"] = _round3(
            float(row["billable_equiv_min_per_month"]) / denom) if denom > 0 else 0.0
    row_workflows = {str(row.get("workflow_file") or "") for row in rows}
    coverage_eligible = sorted(
        wf for wf in workflows_in_play_set
        if _is_volume_count(vol_by_wf.get(wf)) and (vol_by_wf.get(wf) or 0) > 0)
    unknown_volume = sorted(
        wf for wf in workflows_in_play_set
        if not _is_volume_count(vol_by_wf.get(wf)) or vol_by_wf.get(wf) < 0)
    omitted = sorted(set(coverage_eligible) - row_workflows)
    has_explicit_coverage = bool(workflows_in_play_set)
    complete_repo_coverage = (
        has_explicit_coverage and bool(rows) and not omitted and not unknown_volume and
        int(coverage_fetch_failures) == 0)
    coverage_scope = (
        "sampled_workflows_in_play_with_job_data"
        if has_explicit_coverage else "sampled_workflows_with_job_data")
    render_blocker = (
        "" if complete_repo_coverage else
        "rows cover sampled workflows with job data; one or more workflows in play "
        "still lack positive-volume confirmation, cost-spine job rows, or had "
        "cost-spine job-fetch failures")
    return {
        "schema_version": 1,
        "source": "jobs_api_sampled_runs",
        "coverage_scope": coverage_scope,
        "complete_repo_coverage": complete_repo_coverage,
        "render_ready": complete_repo_coverage,
        "render_blocker": render_blocker,
        "extrapolation_basis": (
            "sampled_job_occurrence_fraction_x_all_status_30d_workflow_volume"),
        "attempt_coverage": "latest_and_prior",
        "prior_attempts_included": prior_attempt_row_count > 0,
        "latest_attempt_row_count": latest_attempt_row_count,
        "prior_attempt_row_count": prior_attempt_row_count,
        "repo_visibility": repo_visibility,
        "workflow_coverage": {
            "scope": "positive_30d_workflows_in_play",
            "workflow_count": len(coverage_eligible),
            "row_workflow_count": len(row_workflows & set(coverage_eligible)),
            "omitted_workflows": omitted,
            "unknown_volume_workflows": unknown_volume,
            "triaged_workflows_included": triaged_included,
            "job_fetch_failures": int(coverage_fetch_failures),
        },
        "rows": rows,
        "measured_compute_basis": "completed_job_runs_only",
        "excluded_unfinished": excluded_unfinished,
        "totals": {
            "row_count": len(rows),
            "raw_compute_runner_min_per_month": _round3(total_raw),
            "billable_equiv_min_per_month": _round3(total_billed),
            "completed_billable_equiv_min_per_month": _round3(total_completed),
            "percentage_denominator": "all_rows_billable_equiv_min_per_month",
        },
    }



import re as _re
import statistics as _stats

_SETUP_STEP_RE = _re.compile(
    r"^(run )?(set up |setup |checkout|install|cache|restore|fetch|"
    r"docker (login|pull|compose up)|configure|init |bootstrap|"
    r"actions/(checkout|setup-[\w.-]+|cache)|"
    r"pnpm/action-setup|setup-node|setup-python|setup-go|setup-pnpm|"
    r"(npm|pnpm|yarn|bun) (ci|install|i)\b|"
    r"(pip3?|pipenv|poetry|uv) (install|sync)\b|"
    r"uv pip install\b|"
    r"python3? -m pip install\b|"
    r"bundle install\b|composer install\b|mix deps\.get\b|"
    r"go mod download\b|cargo fetch\b|mvn dependency:)",
    _re.IGNORECASE,
)
_WORK_STEP_RE = _re.compile(
    r"^(run )?(test|lint|build|type-?check|coverage|format|"
    r"vitest|jest|pytest|playwright|cypress|nextest|cargo (build|test)|"
    r"go test|npm test|pnpm (test|lint|build)|tsc|eslint|prettier)",
    _re.IGNORECASE,
)
_POST_STEP_RE = _re.compile(r"^Post[\s:]", _re.IGNORECASE)


_CHECKOUT_STEP_RE = _re.compile(r"checkout|fetch.?depth|fetch repo|clone", _re.I)


def _effective_volume(monthly_volume: int | None, n_samples: int,
                      n_runs: int) -> float:
    if not monthly_volume or n_runs <= 0:
        return 0.0
    frac = min(max(n_samples / n_runs, 0.0), 1.0)
    return monthly_volume * frac


def _classify_step(name: str) -> str:
    if _POST_STEP_RE.match(name or ""):
        return "post"
    if _SETUP_STEP_RE.match(name or ""):
        return "setup"
    if _WORK_STEP_RE.match(name or ""):
        return "work"
    return "other"


_STEP_START_SENTINEL_MAX_YEAR = 1970
_STEP_JOB_START_SLACK_S = 1.0


def _utc(t: "_dt.datetime | None") -> "_dt.datetime | None":
    if t is None:
        return None
    return t.replace(tzinfo=_dt.timezone.utc) if t.tzinfo is None else t


_SPAN_SKIPPED = "skipped"
_SPAN_UNPARSEABLE = "unparseable"
_SPAN_REVERSED = "reversed"
_SPAN_SENTINEL_START = "placeholder_start"
_SPAN_STARTED_BEFORE_JOB = "started_before_job"
_SPAN_STARTED_AFTER_JOB = "started_after_job"
_SPAN_TRIMMED = "trimmed_to_job_end"


def _step_span_verdict(step: dict[str, Any], job: dict[str, Any] | None
                       ) -> "tuple[tuple[_dt.datetime, _dt.datetime] | None, str]":
    span, why = _step_span_core(step, job)
    if why:
        logger.debug("step timing %s: job %r step %r (started_at=%s completed_at=%s)",
                     "trimmed to its job's end" if span else f"dropped ({why})",
                     str((job or {}).get("name", "")), str(step.get("name", "")),
                     step.get("started_at"), step.get("completed_at"))
    return span, why


def _step_span_core(step: dict[str, Any], job: dict[str, Any] | None
                    ) -> "tuple[tuple[_dt.datetime, _dt.datetime] | None, str]":
    if str(step.get("conclusion") or "").lower() == "skipped":
        return None, _SPAN_SKIPPED
    st = _utc(_parse_dt(step.get("started_at")))
    en = _utc(_parse_dt(step.get("completed_at")))
    if not st or not en:
        return None, _SPAN_UNPARSEABLE
    if st.year <= _STEP_START_SENTINEL_MAX_YEAR:
        return None, _SPAN_SENTINEL_START
    if en < st:
        return None, _SPAN_REVERSED
    j0 = _utc(_parse_dt((job or {}).get("started_at")))
    j1 = _utc(_parse_dt((job or {}).get("completed_at")))
    if j0 and j0.year > _STEP_START_SENTINEL_MAX_YEAR:
        if (j0 - st).total_seconds() > _STEP_JOB_START_SLACK_S:
            return None, _SPAN_STARTED_BEFORE_JOB
        if en < j0:
            return None, _SPAN_STARTED_BEFORE_JOB
        st = max(st, j0)
    why = ""
    if j1 and j1.year > _STEP_START_SENTINEL_MAX_YEAR and en > j1:
        if (en - j1).total_seconds() > _STEP_JOB_START_SLACK_S:
            why = _SPAN_TRIMMED
        en = j1
    if en < st or (why == _SPAN_TRIMMED and en <= st):
        return None, _SPAN_STARTED_AFTER_JOB
    return (st, en), why


def _step_span(step: dict[str, Any], job: dict[str, Any] | None
               ) -> "tuple[_dt.datetime, _dt.datetime] | None":
    return _step_span_verdict(step, job)[0]


def _step_duration_s(step: dict[str, Any], job: dict[str, Any] | None) -> float | None:
    span = _step_span(step, job)
    return (span[1] - span[0]).total_seconds() if span else None


def _step_durations(job: dict[str, Any]) -> list[tuple[str, float]]:
    out: list[tuple[str, float]] = []
    for s in job.get("steps") or []:
        if not isinstance(s, dict):
            continue
        d = _step_duration_s(s, job)
        if d is not None and d > 0:
            out.append((str(s.get("name", "")), d))
    return out


def _skipped_step_names(job: dict[str, Any]) -> set[str]:
    return {str(s.get("name", "")) for s in (job.get("steps") or [])
            if isinstance(s, dict) and str(s.get("conclusion") or "").lower() == "skipped"}


_SPAN_NO_USABLE_TIME = frozenset({_SPAN_UNPARSEABLE, _SPAN_REVERSED, _SPAN_SENTINEL_START,
                                  _SPAN_STARTED_BEFORE_JOB, _SPAN_STARTED_AFTER_JOB})


def _step_verdict_names(job: dict[str, Any]) -> tuple[set[str], set[str]]:
    none: set[str] = set()
    trimmed: set[str] = set()
    for s in job.get("steps") or []:
        if not isinstance(s, dict):
            continue
        _span, why = _step_span_verdict(s, job)
        if why in _SPAN_NO_USABLE_TIME:
            none.add(str(s.get("name", "")))
        elif why == _SPAN_TRIMMED:
            trimmed.add(str(s.get("name", "")))
    return none, trimmed


def _measured_decomposition(decomp: dict[str, Any] | None) -> dict[str, Any] | None:
    return decomp if decomp is not None and decomp.get("steps") else None


def _stamp_pole_decomposition(entry: dict[str, Any], decomp: dict[str, Any] | None) -> None:
    if decomp is None:
        return
    if decomp.get("steps"):
        entry["dominant_step"] = decomp["dominant_step"]
        entry["dominant_category"] = decomp["dominant_category"]
        entry["dominant_p50_s"] = decomp["dominant_p50"]
        entry["dominant_share"] = decomp["dominant_share"]
        entry["job_p50_s"] = decomp["job_p50"]
        entry["steps"] = [{"step": n, "category": c, "p50_s": round(p, 1)}
                          for n, c, p in decomp["steps"]]
    elif decomp.get("reason"):
        entry["step_decomposition_reason"] = decomp["reason"]
    for key in ("skipped_steps", "unmeasured_steps", "partially_measured_steps",
                "trimmed_steps"):
        if decomp.get(key):
            entry[key] = decomp[key]


def _non_pr_step_drill(wf_doc: dict[str, Any], job_name: str,
                       jobs: list[dict[str, Any]]) -> dict[str, Any] | None:
    events = {str(job.get("_run_event") or "") for job in jobs}
    declared = _workflow_declared_events(_wf_on(wf_doc))
    if (not events or any(not _re.fullmatch(r"[a-z_]+", event) for event in events)
            or events.intersection(_DEVELOPER_EVENTS)
            or not events <= declared or not declared.intersection(_DEVELOPER_EVENTS)):
        return None
    specs = wf_doc.get("jobs")
    match = _opt83_match_yaml_job(specs, job_name) if isinstance(specs, dict) else None
    if match is None:
        return None
    _, spec = match
    runner = spec.get("runs-on")
    if isinstance(runner, str):
        runner = [runner]
    if (not isinstance(runner, list) or not runner
            or not all(isinstance(label, str) and label for label in runner)):
        return None
    labels = set(runner)
    if any(not isinstance(job.get("labels"), list)
           or not all(isinstance(label, str) for label in job["labels"])
           or set(job["labels"]) != labels for job in jobs):
        return None
    steps = spec.get("steps")
    walk = job_walk(spec)
    if (spec.get("uses") or not isinstance(steps, list) or not walk.leaves
            or walk.malformed_reasons or walk.invalid_groups
            or any(value.get("if") is not None and not isinstance(value["if"], (str, bool))
                   for value in [spec, *walk.steps()])):
        return None
    surfaces = [runner, steps, spec.get("if"), spec.get("env"), spec.get("defaults"),
                spec.get("container"), spec.get("services"), spec.get("strategy"),
                wf_doc.get("env"), wf_doc.get("defaults")]
    runtime_context = _re.compile(
        r"\$\{\{|github\s*(?:\.|\[)\s*['\"]?(?:event|ref|head_ref|base_ref)"
        r"|\binputs\s*(?:\.|\[)"
        r"|\bGITHUB_(?:EVENT|REF|HEAD_REF|BASE_REF)\w*", _re.IGNORECASE)
    seen: set[int] = set()
    for _ in range(10_000):
        if not surfaces:
            break
        value = surfaces.pop()
        if isinstance(value, str) and runtime_context.search(value):
            return None
        if isinstance(value, (list, dict)) and id(value) not in seen:
            seen.add(id(value))
            if isinstance(value, dict):
                surfaces.extend(value.keys())
                surfaces.extend(value.values())
            else:
                surfaces.extend(value)
    else:
        return None
    sequences = {tuple(str(step.get("name") or "") for step in (job.get("steps") or [])
                       if isinstance(step, dict)) for job in jobs}
    if len(sequences) != 1:
        return None
    observed = iter(next(iter(sequences)))
    if not all(any(name == step["name"] for name in observed)
               for step in walk.steps() if step.get("name")):
        return None
    drill: dict[str, Any] = {"events": sorted(events)}
    _stamp_pole_decomposition(drill, _decompose_job_steps(jobs))
    return drill if drill.get("steps") else None


def _step_timeline(job: dict[str, Any], job_name: str,
                   job_dur_s: float) -> dict[str, Any]:
    j0 = _utc(_parse_dt(job.get("started_at")))
    if j0 is not None and j0.year <= _STEP_START_SENTINEL_MAX_YEAR:
        j0 = None
    steps: list[dict[str, Any]] = []
    for s in job.get("steps") or []:
        if not isinstance(s, dict):
            continue
        skipped = str(s.get("conclusion") or "").lower() == "skipped"
        span = _step_span({**s, "conclusion": None} if skipped else s, job)
        if span is None:
            continue
        st, en = span
        start = (st - j0).total_seconds() if j0 else 0.0
        steps.append({"name": str(s.get("name", "")),
                      "number": s.get("number"),
                      "start_s": round(max(start, 0.0), 1),
                      "dur_s": 0.0 if skipped else round((en - st).total_seconds(), 1)})
    job_url = str(job.get("html_url", ""))
    return {
        "job": job_name,
        "run_url": job_url.split("/job/")[0],
        "job_url": job_url,        # the job page - deep-linkable per step (#step:N:1)
        "job_id": job.get("id"),
        "job_dur_s": job_dur_s,
        "steps": steps,
    }


_BUILD_ARTIFACT_NOUNS = (
    r"images?|fixtures?|binar(?:y|ies)|bins?|apps?|harness(?:es)?|containers?|"
    r"artifacts?|jars?|wheels?|libs?|projects?|targets?|data|bundles?")
_BUILD_HINT = (
    r"\bbuild\b|\bcompile\b|webpack|rollup|esbuild|\bturbo\b|\bnx\b|next build|"
    r"cargo build|go build|gradle|\bbazel\b|dotnet build|\bmvn\b|transpile|\bbundle\b")
_PAYLOAD_TEST_EXEC = (
    r"\btests?\b(?![\s-]+(?:" + _BUILD_ARTIFACT_NOUNS + r"))|\bspec\b|\be2e\b|"
    r"unittest|pytest|jest|vitest|playwright|cypress|nextest|rspec|"
    r"phpunit|coverage")
_PAYLOAD_SCAN_EXEC = (
    r"\blint\b|eslint|codeql|\bsast\b|semgrep|trivy|snyk|typecheck|type.?check|"
    r"biome|ruff|clippy|sonar|lighthouse|\blhci\b")
_STEP_CATEGORY_RES: list[tuple[str, "_re.Pattern[str]"]] = [
    ("post", _re.compile(r"^Post[\s:]", _re.IGNORECASE)),
    ("checkout", _re.compile(r"checkout|fetch.?depth|git fetch|\bclone\b|sparse.?checkout", _re.IGNORECASE)),
    ("install", _re.compile(
        r"\binstall\b|npm ci|npm install|pnpm i\b|pnpm install|yarn install|"
        r"bundle install|pip install|poetry install|uv (pip |sync)|cargo fetch|"
        r"go mod (download|tidy)|restore (dependencies|deps|cache|nuget)|"
        r"download deps|cache restore|setup-node|setup-python|setup-go|setup-java|"
        r"setup-dotnet|pnpm/action-setup|actions/cache", _re.IGNORECASE)),
    ("package", _re.compile(
        r"upload\b.*\bartifacts?\b|create release|push image|docker push|"
        r"\bbundle artifact\b", _re.IGNORECASE)),
    ("test", _re.compile(
        r"(?=.*(?:" + _BUILD_HINT + r"))"
        r"(?=.*(?:" + _PAYLOAD_TEST_EXEC + r"))", _re.IGNORECASE)),
    ("scan", _re.compile(
        r"(?=.*(?:" + _BUILD_HINT + r"))"
        r"(?=.*(?:" + _PAYLOAD_SCAN_EXEC + r"))", _re.IGNORECASE)),
    ("build", _re.compile(
        r"\bbuild\b|\bcompile\b|\btsc\b|webpack|vite build|rollup|esbuild|"
        r"turbo run build|turbo build|nx (run|build)|next build|cargo build|"
        r"go build|gradle|\bbazel\b|\bmake\b|dotnet build|mvn (package|compile)|"
        r"transpile|bundle\b", _re.IGNORECASE)),
    ("test", _re.compile(
        r"\btest\b|\btests\b|\bspec\b|\be2e\b|integration|vitest|jest|pytest|"
        r"playwright|cypress|nextest|go test|cargo test|\bunit\b|unittest|coverage|"
        r"npm test|pnpm test|gradle test|rspec|phpunit", _re.IGNORECASE)),
    ("scan", _re.compile(
        r"\bscan\b|codeql|\blint\b|eslint|\baudit\b|security|sast|semgrep|"
        r"trivy|snyk|type.?check|typecheck|\btsc --noemit\b|biome|ruff|"
        r"clippy|vet\b|analyze|sonar|lighthouse|\blhci\b", _re.IGNORECASE)),
    ("package", _re.compile(
        r"\bpackage\b|docker buildx|\bpublish\b|\barchive\b|\btar\b|\bzip\b",
        _re.IGNORECASE)),
    ("setup", _re.compile(
        r"^(?:(?:set up|setup)(?:\s|$)|configure|init |bootstrap|provision|toolchain|"
        r"docker (login|pull|compose up))", _re.IGNORECASE)),
]

_SETUP_BUILD_CATEGORIES = frozenset({"checkout", "install", "build", "setup"})
_PAYLOAD_CATEGORIES = frozenset({"test", "scan", "package"})


def _step_category(name: str) -> str:
    n = name or ""
    for cat, rx in _STEP_CATEGORY_RES:
        if rx.search(n):
            return cat
    return "other"


def _slow_mode_instances(
    job_instances: list[dict[str, Any]], bimodal: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    if not bimodal:
        return job_instances
    try:
        lo = float(bimodal.get("low_p50_s"))
        hi = float(bimodal.get("high_p50_s"))
    except (TypeError, ValueError):
        return job_instances
    if hi <= lo:
        return job_instances
    mid = (lo + hi) / 2.0
    slow = [j for j in job_instances if (_job_duration_s(j) or 0.0) >= mid]
    return slow or job_instances


_CURRENT_VERSION_ANCHOR_RUNS = 3


def _current_version_steps(
    job_instances: list[dict[str, Any]],
) -> set[str] | None:
    def _key(j: dict[str, Any]) -> "_dt.datetime | None":
        return (_parse_dt(j.get("started_at")) or _parse_dt(j.get("completed_at"))
                or _parse_dt(j.get("_run_created_at")))
    dated = [(k, j) for j in job_instances if (k := _key(j)) is not None]
    if not dated:
        return None
    dated.sort(key=lambda kj: kj[0], reverse=True)            # most-recent first
    recent = dated[:_CURRENT_VERSION_ANCHOR_RUNS]             # the current-version era
    def _step_names(j: dict[str, Any]) -> set[str]:
        return {str(s.get("name", "")) for s in (j.get("steps") or []) if isinstance(s, dict)}
    _k, anchor = max(recent, key=lambda kj: (len(_step_names(kj[1])), kj[0]))
    return _step_names(anchor) or None


def _decompose_job_steps(
    job_instances: list[dict[str, Any]],
    bimodal: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    job_instances = _slow_mode_instances(job_instances, bimodal)
    current_steps = _current_version_steps(job_instances)
    by_step: dict[str, list[float]] = {}
    for j in job_instances:
        for sname, d in _step_durations(j):
            if current_steps is not None and sname not in current_steps:
                continue
            by_step.setdefault(sname, []).append(d)
    skip_runs: dict[str, int] = {}
    none_runs: dict[str, int] = {}
    seen_runs: dict[str, int] = {}
    trimmed_names: set[str] = set()
    for j in job_instances:
        measured_here = {n for n, _d in _step_durations(j)}
        skipped_here = _skipped_step_names(j)
        ran_here = {str(s.get("name", "")) for s in (j.get("steps") or [])
                    if isinstance(s, dict)
                    and str(s.get("conclusion") or "").lower() != "skipped"}
        none_here, trim_here = _step_verdict_names(j)
        trimmed_names |= trim_here
        for n in skipped_here | ran_here:
            seen_runs[n] = seen_runs.get(n, 0) + 1
            if n in measured_here:
                continue
            if n not in ran_here:
                skip_runs[n] = skip_runs.get(n, 0) + 1
            elif n in none_here:
                none_runs[n] = none_runs.get(n, 0) + 1
    names = set(seen_runs)
    if current_steps is not None:
        names &= current_steps
        trimmed_names &= current_steps
    measured_names = set(by_step)
    skipped_names = {n for n in names - measured_names
                     if skip_runs.get(n, 0) == seen_runs[n]}
    none_names = {n for n in names - measured_names - skipped_names
                  if none_runs.get(n, 0)}
    partial_names = {n for n in names & measured_names
                     if none_runs.get(n, 0) or skip_runs.get(n, 0)}
    trimmed_names &= measured_names
    counts = {"skipped_steps": len(skipped_names)}
    if none_names:
        counts["unmeasured_steps"] = len(none_names)
    if partial_names:
        counts["partially_measured_steps"] = len(partial_names)
    if trimmed_names:
        counts["trimmed_steps"] = len(trimmed_names)
    if not by_step:
        if not (skipped_names or none_names):
            return None
        return {"steps": [], "reason": "no_step_measured_in_sample",
                "skipped_steps": len(skipped_names),
                "unmeasured_steps": len(none_names)}
    steps = [
        (name, _step_category(name), _percentile(ds, 50))
        for name, ds in by_step.items()
    ]
    steps.sort(key=lambda s: -s[2])
    job_p50 = sum(p for _n, _c, p in steps)
    if job_p50 <= 0:
        return None
    sel = ([s for s in steps if not _NON_WORK_STEP_RE.match(s[0])
            and not _is_control_step_name(s[0])]
           or [s for s in steps if not _is_control_step_name(s[0])])
    if not sel:
        return None  # nothing but control steps: no step does the work
    cat_p50: dict[str, float] = {}
    for _n, c, p in sel:
        cat_p50[c] = cat_p50.get(c, 0.0) + p
    dom_cat = max(sel, key=lambda s: (cat_p50[s[1]], s[2]))[1]
    cat_steps = [s for s in sel if s[1] == dom_cat]
    dom_p50 = cat_p50[dom_cat]
    if len(cat_steps) == 1:
        dom_name = cat_steps[0][0]
    else:
        extra = len(cat_steps) - 1
        dom_name = (f"{cat_steps[0][0]} + {extra} more {dom_cat} "
                    f"step{'s' if extra != 1 else ''}")
    setup_build_s = sum(p for _n, c, p in steps if c in _SETUP_BUILD_CATEGORIES)
    payload_s = sum(p for _n, c, p in steps if c in _PAYLOAD_CATEGORIES)
    ratio = (setup_build_s / payload_s) if payload_s > 0 else float("inf")
    return {
        "dominant_step": dom_name,
        "dominant_category": dom_cat,
        "dominant_p50": round(dom_p50, 1),
        "dominant_share": round(dom_p50 / job_p50, 3),
        "setup_build_s": round(setup_build_s, 1),
        "payload_s": round(payload_s, 1),
        "redundant_ratio": (round(ratio, 2) if ratio != float("inf") else None),
        "steps": [(n, c, round(p, 1)) for n, c, p in steps],
        "job_p50": round(job_p50, 1),
        **counts,
    }


def _dominant_category_lead(named_durs: "list[tuple[str, float]]") -> "tuple[str, float] | None":
    items = [(n, d) for n, d in named_durs if isinstance(d, (int, float)) and d > 0]
    if not items:
        return None
    work = ([(n, d) for n, d in items if not _NON_WORK_STEP_RE.match(n)
             and not _is_control_step_name(n)]
            or [(n, d) for n, d in items if not _is_control_step_name(n)])
    if not work:
        return None
    cat_p50: dict[str, float] = {}
    for n, d in work:
        cat_p50[_step_category(n)] = cat_p50.get(_step_category(n), 0.0) + d
    dom_cat = _step_category(max(work, key=lambda nd: (cat_p50[_step_category(nd[0])], nd[1]))[0])
    return max((nd for nd in work if _step_category(nd[0]) == dom_cat), key=lambda nd: nd[1])


@dataclass(frozen=True)
class RequiredChecks:
    names: frozenset[str]
    complete: bool
    classic_read: bool = True
    rulesets_read: bool = True

    @property
    def advice_complete(self) -> bool:
        return self.complete and self.classic_read and self.rulesets_read


_OPT46_AGGREGATE_ADVICE = (
    " The complete required-check read shows check `{check}` is not required, so "
    "`if: ${{{{ !cancelled() }}}}` is safe here. Leave the step-level result check "
    "unchanged: the job still runs when a dependency ends failure, cancelled or "
    "skipped, so the check still rejects every result it rejects today. A "
    "required aggregate keeps `always()`: a job skipped by its `if:` "
    "reports success, so a head run cancelled without a replacement would pass "
    "with nothing validated. Runner-minute effect: saving this aggregate job's "
    "compute on cancelled runs; not sized until matched cancelled runs measure "
    "its runner allocation and compute.")


def _opt46_check_may_be_required(check: str, required: "frozenset[str] | set[str]"
                                 ) -> bool:
    for name in required:
        if (name == check or name.split(" / ")[-1] == check
                or name.startswith(f"{check} (")):
            return True
    return False


def _promote_opt46_aggregates(candidates: object,
                              required_checks: "RequiredChecks | None"
                              ) -> list[dict[str, Any]]:
    if (not isinstance(candidates, list) or required_checks is None
            or not required_checks.advice_complete):
        return []
    promoted: list[dict[str, Any]] = []
    for cand in candidates:
        if not isinstance(cand, dict):
            continue
        check = cand.get("opt46_check_context")
        if not isinstance(check, str) or not check:
            continue
        if _opt46_check_may_be_required(check, required_checks.names):
            continue
        f = dict(cand)
        f["evidence"] = (str(f.get("evidence") or "")
                         + _OPT46_AGGREGATE_ADVICE.format(check=check))
        f["opt46_required_check_status"] = "not_required"
        promoted.append(f)
    return promoted


def _ruleset_ref_in_scope(detail: dict[str, Any], branch: str | None) -> bool:
    if not branch:
        return True
    target = detail.get("target")
    if isinstance(target, str) and target != "branch":
        return False  # a tag / push ruleset can't gate a branch merge
    cond = detail.get("conditions")
    if not isinstance(cond, dict):
        return True
    ref = cond.get("ref_name")
    if not isinstance(ref, dict):
        return True
    include = ref.get("include")
    exclude = ref.get("exclude")
    if include is None and exclude is None:
        return True
    full = f"refs/heads/{branch}"

    def _hit(patterns: Any) -> bool:
        for p in patterns or []:
            if not isinstance(p, str):
                continue
            if p in ("~ALL", "~DEFAULT_BRANCH"):
                return True
            if p == full or fnmatch.fnmatch(full, p):
                return True
        return False

    if _hit(exclude):
        return False  # branch explicitly excluded from this ruleset
    if include is None:
        return True  # only excludes given, branch not among them → in scope
    include_strs = [p for p in include if isinstance(p, str)]
    if include and not include_strs:
        return True
    return _hit(include_strs)


_CLASSIC_PROTECTION_EMPTY_MESSAGES = frozenset({
    "Branch not protected",
    "Required status checks not enabled",
})


def _fetch_required_checks(
    client: "GhClient", repo: str, branch: str | None = "main",
    *, branch_rules: dict[str, Any] | None = None,
) -> RequiredChecks | None:
    from github_bulk_reads import protected_ref

    protected = protected_ref(client, repo, branch) if branch else None
    if protected is not None:
        if branch_rules is not None:
            branch_rules.update(strict=protected["strict"], merge_queue=protected["merge_queue"],
                                complete=True)
        return RequiredChecks(protected["names"], True, True, True)

    names: set[str] = set()
    strict_values: list[bool] = []
    merge_queue = False
    classic_strict_read = False
    classic_read = False
    found_any = False
    complete = True
    rulesets = client.json(f"repos/{repo}/rulesets?includes_parents=true",
                           allow_missing=True)
    rulesets_read = isinstance(rulesets, list)
    if isinstance(rulesets, list):
        for rs in rulesets:
            rid = rs.get("id") if isinstance(rs, dict) else None
            if rid is None:
                complete = False
                continue
            detail = client.json(f"repos/{repo}/rulesets/{rid}", allow_missing=True)
            if not isinstance(detail, dict):
                complete = False
                continue
            if (detail.get("enforcement") or "active") != "active":
                continue
            if not _ruleset_ref_in_scope(detail, branch):
                continue
            for rule in detail.get("rules") or []:
                if not isinstance(rule, dict):
                    continue
                if rule.get("type") == "merge_queue":
                    merge_queue = True
                if rule.get("type") == "required_status_checks":
                    policy = (rule.get("parameters") or {}).get("strict_required_status_checks_policy")
                    if isinstance(policy, bool):
                        strict_values.append(policy)
                    found_any = True
                    params = rule.get("parameters") or {}
                    for c in params.get("required_status_checks") or []:
                        if isinstance(c, dict) and c.get("context"):
                            names.add(str(c["context"]))
    elif rulesets is not None:
        complete = False
    if branch:
        protection_endpoint = (
            f"repos/{repo}/branches/{branch}/protection/required_status_checks")
        prot = client.json(
            protection_endpoint, allow_missing=True)
        classic_shape_readable = (
            isinstance(prot, dict)
            and (isinstance(prot.get("contexts"), list)
                 or isinstance(prot.get("checks"), list)
                 or isinstance(prot.get("strict"), bool)))
        if classic_shape_readable:
            classic_read = True
            if isinstance(prot.get("strict"), bool):
                strict_values.append(prot["strict"])
                classic_strict_read = True
            found_any = True
            for c in prot.get("contexts") or []:
                names.add(str(c))
            for c in prot.get("checks") or []:
                if isinstance(c, dict) and c.get("context"):
                    names.add(str(c["context"]))
        elif (prot is None
              and getattr(client, "failure_status", lambda _endpoint: None)(
                  protection_endpoint) == 404
              and getattr(client, "failure_message", lambda _endpoint: None)(
                  protection_endpoint) in _CLASSIC_PROTECTION_EMPTY_MESSAGES):
            classic_read = True
            found_any = True
    else:
        complete = False
    if branch_rules is not None:
        strict = True if any(strict_values) else (False if classic_strict_read else None)
        branch_rules.update(strict=strict, merge_queue=merge_queue,
                            complete=complete and isinstance(rulesets, list))
    if not found_any and complete:
        return None
    return RequiredChecks(
        frozenset(names), complete, classic_read, rulesets_read)


def _merge_queue_bypass(client: "GhClient", repo: str, branch: str | None) -> bool | None:
    if not branch:
        return None
    rulesets = client.json(f"repos/{repo}/rulesets?includes_parents=true", allow_missing=True)
    answers: list[bool | None] = []
    for row in rulesets if isinstance(rulesets, list) else []:
        rid = row.get("id") if isinstance(row, dict) else None
        detail = (client.json(f"repos/{repo}/rulesets/{rid}", allow_missing=True)
                  if rid is not None else None)
        if not isinstance(detail, dict):
            answers.append(None)
            continue
        if ((detail.get("enforcement") or "active") != "active"
                or not _ruleset_ref_in_scope(detail, branch)
                or not any(isinstance(rule, dict) and rule.get("type") == "merge_queue"
                           for rule in detail.get("rules") or [])):
            continue
        actors = detail.get("bypass_actors")
        answers.append(bool(actors) if isinstance(actors, list) else None)
    if False in answers:
        return False
    return True if answers and None not in answers else None


_OPT98_MIN_MERGES_PER_DAY = 30      # C1: below this the up-to-date rule is cheap
_OPT98_MIN_RUNS = 15                # C2: successful first-attempt runs per event (as OPT97)
_OPT98_REPROVE_RATIO = .8           # C2: queue median at least this share of the PR median
_OPT98_DIFFERENT_RATIO = 1.5        # C2: above this the queue runs different work, not the same
_OPT98_CHURN_SAMPLE = 30            # C1: merged-PR timelines read, at most
_OPT98_WINDOW_DAYS = 30             # C1: complete UTC days counted before the pin
_OPT98_SCOPED_RE = _re.compile(
    r"\bnx\s+affected\b|--filter[= ]?['\"]?[^\s'\"]*\[|\bturbo\b[^\n]*--affected\b"
    r"|--changed(?:Since)?\b|--only-?changed\b|\bgit\s+diff\b[^\n]*--name-only"
    r"|--remote[-_]cache|--disk[-_]cache|--build-cache\b|\bs?ccache\b"
    r"|\bTURBO_(?:TOKEN|API|REMOTE\w*)\b|\bNX_CLOUD\w*", _re.I)
_OPT98_SCOPED_ACTION_RE = _re.compile(
    r"nx-set-shas|paths-filter|changed-files|cache|setup-gradle|gradle-build-action", _re.I)
_OPT98_DEP_CACHE_RE = _re.compile(
    r"node_modules|\.npm\b|pnpm|yarn|\.cache/pip\b|pip-cache|pypoetry|\.cache/uv\b|(?:^|/)\.?venv\b"
    r"|go/pkg/mod|\.cargo/(?:registry|git)\b|\.m2\b|ms-playwright|\.bun/install|vendor/bundle"
    r"|\.nuget/packages|composer", _re.I)
_OPT98_EVENT_RE = _re.compile(
    r"github\.event_name|github\.event\.|github\.(?:base_ref|head_ref|ref_name|ref)\b"
    r"|merge_group|pull_request|\bGITHUB_(?:EVENT_NAME|EVENT_PATH|BASE_REF|HEAD_REF|REF_NAME|REF)\b")


def _opt98_text(value: Any) -> str:
    if value is None:
        return ''
    if isinstance(value, (str, int, float, bool)):
        return str(value)
    return json.dumps(value, default=str)


def _opt98_mapping(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise TypeError('mapping expected')
    return value


def _opt98_static_scope(doc: dict[str, Any]) -> tuple[str, list[str], str]:
    events = _wf_on(doc)
    if not isinstance(events, (str, dict, list)):
        raise ValueError('unreadable workflow triggers')
    if not _on_has_event(events, 'merge_group'):
        return 'none', [], ''
    if not _on_has_event(events, 'pull_request'):
        return 'queue_only', [], ''
    jobs = doc.get('jobs')
    if not isinstance(jobs, dict) or not jobs:
        raise ValueError('unreadable jobs')
    wf_env = _opt98_mapping(doc.get('env'))
    unknown: list[str] = []
    if _OPT98_SCOPED_RE.search(_opt98_text(wf_env)):
        return 'scoped', [], 'workflow env'
    if _OPT98_EVENT_RE.search(_opt98_text(list(wf_env.values()))):
        unknown.append('event-dependent workflow env')
    for jid, job in jobs.items():
        if not isinstance(job, dict):
            raise ValueError('unreadable job')
        if job.get('uses'):
            unknown.append(f'job `{jid}` calls a reusable workflow')
            continue
        job_env = _opt98_mapping(job.get('env'))
        cond = _opt98_text(job.get('if'))
        if _OPT98_EVENT_RE.search(cond):
            unknown.append(f'event-dependent condition on job `{jid}`')
        elif 'needs.' in cond:
            unknown.append(f"job `{jid}` runs only on another job's output")
        strategy = _opt98_text(job.get('strategy'))
        if '${{' in strategy and (_OPT98_EVENT_RE.search(strategy) or _re.search(r'needs\.|fromJSON', strategy, _re.I)):
            unknown.append(f'generated matrix on job `{jid}`')
        if _OPT98_SCOPED_RE.search(_opt98_text(job_env)):
            return 'scoped', [], f'job `{jid}` env'
        work = [_opt98_text(list(job_env.values()))]
        for step in job.get('steps') or []:
            if not isinstance(step, dict) or not ('run' in step or 'uses' in step):
                unknown.append(f'unrecognized step shape in job `{jid}`')
                continue
            action = str(step.get('uses') or '').split('@')[0].strip()
            with_ = _opt98_mapping(step.get('with'))
            step_env = _opt98_mapping(step.get('env'))
            run = _opt98_text(step.get('run'))
            if action.startswith('./'):
                unknown.append(f'job `{jid}` uses local action `{action}`, not read')
            if action.lower() in ('actions/cache', 'actions/cache/restore'):
                paths = with_.get('path')
                lines = [ln.strip() for ln in (paths if isinstance(paths, list) else str(paths or '').splitlines())
                         if str(ln).strip()]
                if not lines or not all(_OPT98_DEP_CACHE_RE.search(str(ln)) for ln in lines):
                    return 'scoped', [], f'job `{jid}` restores a build cache'
            elif action and _OPT98_SCOPED_ACTION_RE.search(action):
                return 'scoped', [], f'job `{jid}` uses `{action}`'
            if _OPT98_SCOPED_RE.search(' '.join((run, _opt98_text(with_), _opt98_text(step_env)))):
                return 'scoped', [], f'job `{jid}` scopes or caches its work'
            if _OPT98_EVENT_RE.search(_opt98_text(step.get('if'))):
                unknown.append(f'event-dependent condition on job `{jid}`')
            inputs = '' if action.lower() == 'actions/checkout' else _opt98_text(with_)
            work.append(' '.join((run, inputs, _opt98_text(list(step_env.values())))))
        if _OPT98_EVENT_RE.search(' '.join(work)):
            unknown.append(f'event-dependent command or input in job `{jid}`')
    if unknown:
        return 'unknown', [], '; '.join(dict.fromkeys(unknown))
    return 'full', sorted(str(k) for k in jobs), ''


def _opt98_full_suite(doc: dict[str, Any]) -> list[str]:
    status, jobs, _reason = _opt98_static_scope(doc)
    return jobs if status == 'full' else []


def _opt98_merge_volume(client: 'GhClient', repo: str, since: str,
                        until: str, *, branch: str | None = None) -> dict[str, Any]:
    from urllib.parse import quote
    if not branch:
        return {'reason': 'merge-count branch not readable'}
    query = quote(f'repo:{repo} is:pr is:merged base:{json.dumps(branch)} merged:{since}..{until}', safe='')
    data = client.json(f'search/issues?q={query}&sort=updated&order=desc&per_page=100', allow_missing=True)
    if not isinstance(data, dict) or not isinstance(data.get('total_count'), int):
        return {'reason': 'merged PR search not readable'}
    if data.get('incomplete_results') is not False:
        return {'reason': 'merged PR search incomplete'}
    start, end = _parse_dt(since), _parse_dt(until)
    if start is None or end is None or end < start:
        return {'reason': 'merged PR window invalid'}
    days = (end - start).days + 1
    return {'merges_per_day': data['total_count'] / days, 'merged_count': data['total_count'],
            'window_days': days, 'since': since, 'until': until,
            'sampled_merged_prs': [row['number'] for row in data.get('items', [])
                                  if isinstance(row, dict) and isinstance(row.get('number'), int)]}


def _opt98_rebase_churn(client: 'GhClient', repo: str, numbers: list[Any]) -> dict[str, Any]:
    from github_bulk_reads import timelines as bulk_timelines

    sample = [n for n in numbers if isinstance(n, int)][:_OPT98_CHURN_SAMPLE]
    measured = bulk_timelines(client, repo, sample)
    out = {'sampled': 0, 'unreadable': 0, 'merged_base': 0, 'force_pushed': 0,
           'updated': 0, 'truncated': 0}
    for number in sample:
        events = measured.get(number)
        if events is None:
            events = client.json(
                f'repos/{repo}/issues/{number}/timeline?per_page=100', allow_missing=True)
        if not isinstance(events, list):
            out['unreadable'] += 1
            continue
        out['sampled'] += 1
        out['truncated'] += len(events) >= 100
        rows = [e for e in events if isinstance(e, dict)]
        merged = any(e.get('event') == 'committed' and len(e.get('parents') or []) > 1 for e in rows)
        forced = any(e.get('event') == 'head_ref_force_pushed' for e in rows)
        out['merged_base'] += merged
        out['force_pushed'] += forced
        out['updated'] += merged or forced
    if not out['sampled']:
        out['reason'] = 'no merged PR timeline was readable' if sample else 'no merged PR identities'
    return out


def _opt98_queue_runs(runs_by_workflow: dict[str, Any]) -> list[str]:
    return sorted(str(path) for path, runs in (runs_by_workflow or {}).items()
                  if any(isinstance(r, dict) and r.get('event') == 'merge_group' for r in runs or []))


def _opt98_collect_volume(client: 'GhClient', repo: str, branch: str | None,
                          rules: dict[str, Any], wf_docs: dict[str, Any],
                          runs_by_workflow: dict[str, Any], created_before: str | None
                          ) -> tuple[dict[str, Any], dict[str, Any] | None]:
    if not (rules.get('strict') is True and rules.get('complete') is True
            and not rules.get('merge_queue') and not _opt82_merge_group_workflows(wf_docs)
            and not _opt98_queue_runs(runs_by_workflow)):
        return {}, None
    end = _parse_dt(_normalize_pin(created_before)) if created_before else _unpinned_now()
    if end is None:
        return {'reason': 'merged PR window not readable: the date pin did not parse'}, None
    until = (end - _dt.timedelta(days=1)).date()
    since = until - _dt.timedelta(days=_OPT98_WINDOW_DAYS - 1)
    volume = _opt98_merge_volume(client, repo, str(since), str(until), branch=branch)
    churn = None
    if volume.get('merges_per_day', 0) >= _OPT98_MIN_MERGES_PER_DAY:
        churn = _opt98_rebase_churn(client, repo, volume.get('sampled_merged_prs') or [])
    return volume, churn


def _opt98_churn_sentence(churn: dict[str, Any] | None) -> tuple[str, float | None]:
    if not churn or not churn.get('sampled'):
        reason = (churn or {}).get('reason', 'merged PR timelines were not read')
        return f'Rebase-churn share not measured: {reason}.', None
    n, updated = churn['sampled'], churn['updated']
    share = updated / n
    text = (f"{updated} of {n} sampled merged PRs ({share:.0%}) were brought up to date after opening "
            f"({churn['merged_base']} merged the base branch in, {churn['force_pushed']} force-pushed; "
            "a force-push can also be an amend); each update re-runs required CI.")
    if churn.get('unreadable'):
        text += f" {churn['unreadable']} timeline(s) not readable."
    if churn.get('truncated'):
        text += f" {churn['truncated']} timeline(s) longer than one page: a lower bound."
    return text, share


def _detect_opt98_merge_queue(*, workflows: dict[str, Any],
                             runs_by_workflow: dict[str, Any],
                             branch_rules: dict[str, Any], volume: dict[str, Any],
                             start_id: int, churn: dict[str, Any] | None = None,
                             ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    info: dict[str, Any] = {}
    findings: list[dict[str, Any]] = []
    readable = branch_rules.get('complete') is True and isinstance(branch_rules.get('strict'), bool)
    if not readable:
        info['branch_rule'] = 'branch rule not readable'
    if volume.get('reason'):
        info['merged_prs'] = volume['reason']
    queue_workflows: list[str] = []
    static: dict[str, tuple[str, list[str], str]] = {}
    for path, doc in workflows.items():
        try:
            if not isinstance(doc, dict):
                raise ValueError('unreadable workflow')
            static[path] = _opt98_static_scope(doc)
        except (TypeError, AttributeError, ValueError):
            info.setdefault('unreadable_workflows', []).append(path)
            continue
        if static[path][0] != 'none':
            queue_workflows.append(path)
    queue_present = bool(branch_rules.get('merge_queue') or queue_workflows
                         or _opt98_queue_runs(runs_by_workflow))
    c1_settled = False
    if readable and (not branch_rules['strict'] or queue_present):
        c1_settled = True
    elif readable and not info.get('unreadable_workflows'):
        if 'merges_per_day' not in volume:
            info.setdefault('merged_prs', 'merged PR count not fetched')
        else:
            c1_settled = True
    if c1_settled and branch_rules['strict'] and not queue_present \
            and volume['merges_per_day'] >= _OPT98_MIN_MERGES_PER_DAY:
        churn_text, share = _opt98_churn_sentence(churn)
        evidence = (f"Require up to date is enabled without a merge queue; {volume['merges_per_day']:.1f} "
                    f"merged PRs/day over {volume.get('window_days', _OPT98_WINDOW_DAYS)} days. {churn_text}")
        f = _new_finding('OPT98', 'MEDIUM', 'Up-to-date rule repeats validation at high volume',
                         '', '', evidence, 'merge-queue-reproving',
                         'opt98--the-merge-queue-re-proves-what-is-already-proven', start_id + 1,
                         size_note='Uncredited: rebase churn is observed, not a modeled saving.')
        f['sizing_basis'] = 'measured'
        f['merge_queue'] = {'case': 'strict', **volume, 'rebase_churn_share': share,
                            'churn': dict(churn or {})}
        findings.append(f)
    c2_settled = False
    for path, (status, jobs, reason) in static.items():
        if status == 'unknown':
            info.setdefault('static_unknown', []).append(f'{path} ({reason})')
            continue
        if status != 'full':
            c2_settled = c2_settled or status in ('scoped', 'queue_only')
            continue
        durations: dict[str, list[float]] = {'pull_request': [], 'merge_group': []}
        for run in runs_by_workflow.get(path) or []:
            event = run.get('event')
            if event not in durations or run.get('conclusion') != 'success' or run.get('run_attempt', 1) != 1:
                continue
            start, end = _parse_dt(run.get('run_started_at')), _parse_dt(run.get('updated_at'))
            if start is not None and end is not None and end > start:
                durations[event].append((end - start).total_seconds())
        n_pr, n_queue = len(durations['pull_request']), len(durations['merge_group'])
        if not n_pr or not n_queue:
            info.setdefault('unmeasured_workflows', []).append(path)
            continue
        if min(n_pr, n_queue) < _OPT98_MIN_RUNS:
            info.setdefault('thin_samples', []).append(
                f'{path} (queue {n_queue} and PR {n_pr} successful first-attempt runs; '
                f'{_OPT98_MIN_RUNS} each needed)')
            continue
        c2_settled = True
        pr, queue = (_percentile(durations[k], 50) for k in ('pull_request', 'merge_group'))
        ratio = queue / pr
        if ratio < _OPT98_REPROVE_RATIO:
            continue
        if ratio > _OPT98_DIFFERENT_RATIO:
            info.setdefault('pr_runs_differ', []).append(
                f'{path} (queue median {queue:.0f}s is {ratio:.1f}x the PR median {pr:.0f}s)')
            continue
        job_list = ', '.join(f'`{j}`' for j in jobs)
        evidence = (f'`{path}` runs the same jobs {job_list} for pull_request and merge_group without '
                    'affected-only execution or a build-cache restore; '
                    f'queue median {queue:.1f}s ({n_queue} runs), PR median {pr:.1f}s ({n_pr} runs). '
                    'Package scripts and third-party actions were not read; the matching medians are the measured proof.')
        f = _new_finding('OPT98', 'MEDIUM', 'The merge queue re-proves the full suite', path, '', evidence,
                         'merge-queue-reproving', 'opt98--the-merge-queue-re-proves-what-is-already-proven',
                         start_id + len(findings) + 1, size_note='Uncredited: affected-only savings are not modeled.')
        f['sizing_basis'] = 'measured'
        f['affected_jobs'] = list(jobs)
        f['merge_queue'] = {'case': 'reproving', 'queue_median_s': queue, 'pr_median_s': pr,
                            'queue_samples': n_queue, 'pr_samples': n_pr}
        f['guardrail'] = 'Keep every required check on the merged result; never drop checks. Scope relative to the queue base with full fallback on resolution errors.'
        findings.append(f)
    pending = any(info.get(k) for k in ('branch_rule', 'merged_prs', 'unreadable_workflows',
                                        'static_unknown', 'unmeasured_workflows', 'thin_samples'))
    if not pending:
        info['status'] = 'measured'
    elif c1_settled or c2_settled:
        info['status'] = 'partial'
    else:
        info['status'] = 'not_measured'
    return findings, info


def _matrix_base_name(job_name: str) -> str:
    import blocking_path as bp  # same-skill module; local import mirrors other call sites here
    base = bp._matrix_base_raw(job_name)
    return base if base is not None else job_name.strip()


def _detect_common_suffix_matrices(
    jobs_per_run: list[list[dict[str, Any]]],
) -> dict[str, str]:
    job_names = set()
    for run_jobs in jobs_per_run:
        for j in run_jobs:
            name = str(j.get("name", "")).strip()
            if name:
                job_names.add(name)
    if len(job_names) < 3:
        return {}
    by_suffix: dict[str, list[str]] = {}
    for name in job_names:
        toks = name.split()
        for n in range(2, min(5, len(toks))):
            suffix = " ".join(toks[-n:])
            by_suffix.setdefault(suffix, []).append(name)
    candidates = [
        (suffix, members)
        for suffix, members in by_suffix.items()
        if len(set(members)) >= 3
    ]
    if not candidates:
        return {}
    candidates.sort(key=lambda kv: (-len(kv[0].split()), -len(set(kv[1]))))
    out: dict[str, str] = {}
    used: set[str] = set()
    for suffix, members in candidates:
        new_members = [m for m in members if m not in used]
        if len(set(new_members)) < 3:
            continue
        for m in new_members:
            out[m] = suffix
            used.add(m)
    return out


def _numeric_shard_matrix_legs(
    jobs_per_run: list[list[dict[str, Any]]],
) -> set[str]:
    legs_by_base: dict[str, set[str]] = {}
    for run_jobs in jobs_per_run:
        for j in run_jobs:
            name = str(j.get("name", "")).strip()
            if not name:
                continue
            base = _matrix_base_name(name)
            if base != name:  # has a trailing (variant) parenthetical
                legs_by_base.setdefault(base, set()).add(name)

    def _to_int(tok: str) -> "int | None":
        return int(tok) if _re.fullmatch(r"\d+", tok) else None

    out: set[str] = set()
    for base, legs in legs_by_base.items():
        if len(legs) < 2:
            continue
        parsed: list[list[str]] = []
        ragged = False
        for leg in sorted(legs):
            m = _MATRIX_PARENS_RE.search(leg)
            if not m:
                ragged = True
                break
            inner = m.group(0).strip()[1:-1]  # drop the surrounding ()
            parsed.append([tok.strip() for tok in _re.split(r"[,/]", inner)])
        if ragged or not parsed:
            continue
        ncols = len(parsed[0])
        if ncols < 2 or any(len(p) != ncols for p in parsed):
            continue
        cols = [[_to_int(p[c]) for p in parsed] for c in range(ncols)]
        for c, col in enumerate(cols):
            vals = set(col)
            if None in vals or len(vals) != 1:
                continue
            n = next(iter(vals))
            if n < 2 or n < len(legs):
                continue
            for v, vcol in enumerate(cols):
                if v == c or None in vcol:
                    continue
                if len(set(vcol)) >= 2 and all(1 <= i <= n for i in vcol):
                    out.update(legs)
                    break
            if legs <= out:
                break
    return out


def _job_dur_url(j: dict[str, Any]) -> tuple[float | None, str]:
    d = _duration_s(j.get("started_at"), j.get("completed_at"))
    return d, str(j.get("html_url") or "")


def _link(seconds: float, url: str) -> str:
    return f"[{seconds:.0f}s]({url})" if url else f"{seconds:.0f}s"


def _measured_evidence(headers: list[str], rows: list[list[str]],
                       summary: str, note: str = "") -> dict[str, Any]:
    return {"summary": summary, "table": {"headers": headers, "rows": rows},
            "note": note}


def _new_finding(pat: str, severity: str, title: str, wf_path: str,
                 job_name: str, evidence: str, fix_strategy: str,
                 anchor: str, finding_idx: int,
                 wc_p50: float | None = None, rm: float | None = None,
                 size_note: str = "", realization: str = "tail",
                 measured_evidence: dict[str, Any] | None = None) -> dict[str, Any]:
    out = {
        "id": f"f{finding_idx}",
        "pattern": pat,
        "pattern_class": "data-driven",
        "severity": severity,
        "title": title,
        "workflow_file": wf_path,
        "line": 0,
        "affected_jobs": [job_name] if job_name else [],
        "workflow_activity": {},
        "evidence": evidence,
        "measured_signal": evidence,
        "fix_strategy": fix_strategy,
        "fix_recipe_anchor": anchor,
        "wall_clock_p50_s": wc_p50,
        "runner_min_saving": rm,
        "tier": 2,
        "realization": realization,
        "size_note": size_note,
    }
    if measured_evidence is not None:
        out["measured_evidence"] = measured_evidence
    return out



def _struct_anchor(opt_id: str, title: str) -> str:
    raw = f"{opt_id.lower()}--{title.lower()}"
    raw = _re.sub(r"[^\w\s-]", "", raw)
    return _re.sub(r"\s", "-", raw)


_STRUCTURAL_META: dict[str, dict[str, Any]] = {
    "OPT70": {
        "severity": "HIGH", "risk": "HIGH",
        "title": "Scope the long-pole build/test to changed targets",
        "heading": "Scope the Build/Test to Only What Changed",
        "fix_strategy": "scope-build-test-to-changed",
        "failure_mode": (
            "scoping to \"only what changed\" can MISS an undeclared/transitive "
            "dependency, silently DROP coverage (a speedup that is a regression), "
            "turn a build/import error into a FALSE PASS in an exit-code gate, and "
            "DIVERGE from the shipped artifact (unbuilt source vs dist)"),
        "guardrail": (
            "MANDATORY: run the full build/suite as a fallback on any resolution "
            "error or empty-affected-set; keep a build-error exit distinct from a "
            "test-failure exit; output-diff scoped vs full before adoption"),
        "rollout": (
            "run scoped + full in parallel for N runs (>=1-2 weeks of PRs) and "
            "compare pass/fail + coverage before adoption; after adoption keep the "
            "full job in a merge queue every change must pass, or otherwise on the "
            "default branch or a schedule"),
    },
    "OPT71": {
        "severity": "HIGH", "risk": "MEDIUM",
        "title": "Expensive non-required critical-path check (de-scope, gate, or speed up)",
        "heading": "Expensive Non-Required Check on the Critical Path",
        "fix_strategy": "expensive-non-required-check",
        "failure_mode": (
            "if the check is a real test/build VERIFICATION gate (not an advisory "
            "label/comment/preview), de-scoping it drops genuine correctness signal "
            "- the remedy is to speed it up, not turn it off; and de-scoping a "
            "check whose required-status is UNKNOWN could strand a real gate"),
        "guardrail": (
            "first classify the check: only an ADVISORY check (feeds a label / "
            "comment / preview, nothing needs: it) may be de-scoped or trigger-"
            "narrowed; a real test/build gate must be sped up instead, never "
            "turned off; never de-scope a check whose required-status is unknown"),
        "rollout": (
            "if de-scoping: narrow the trigger on a branch, watch a week of PRs, "
            "confirm no one re-requests the dropped signal; if speeding up: the "
            "cache/scope lever's rollout"),
    },
    "OPT72": {
        "severity": "MEDIUM", "risk": "MEDIUM",
        "title": "Long pole spends most of its time on setup, not the work",
        "heading": "Redundant-Work Ratio (build/install >> payload)",
        "fix_strategy": "redundant-work-ratio",
        "failure_mode": (
            "the cache path is safe but a warm-cache claim is unproven on "
            "ephemeral runners; the SCOPE path (only build what the payload needs) "
            "inherits OPT70's correctness exposure — a missed transitive dep tests "
            "against a stale build"),
        "guardrail": (
            "prefer warming the cache (removes the cost of the redundancy, not the "
            "redundancy itself — correctness unchanged); if scoping the setup "
            "instead, carry OPT70's full-build fallback + output diff"),
        "rollout": (
            "cache path: measure warm-vs-cold step time over 5 PRs; scope path: "
            "OPT70's parallel-run rollout"),
    },
    "OPT73": {
        "severity": "HIGH", "risk": "LOW",
        "title": "Shared step recurs across the cluster — fix once, lower the floor",
        "heading": "Shared Sub-Step Across Critical-Path Jobs (cluster-floor lever)",
        "fix_strategy": "shared-substep-floor",
        "failure_mode": (
            "low — caching a shared setup step changes no test/build semantics; "
            "escalates only if the shared step is a build whose cache could serve "
            "stale outputs"),
        "guardrail": (
            "make each parallel copy cheap (shared warm cache / prebuilt base "
            "image) — do NOT consolidate into one upstream job the others needs: "
            "(that adds a serial gate, OPT14/wall-clock-negative); verify the "
            "cache key captures the step's real inputs so a hit never serves stale "
            "artifacts"),
        "rollout": (
            "ship the shared cache, measure the cluster FLOOR (second-tallest job "
            "p50) before/after across 5 PRs — the win shows only when the whole "
            "cluster comes down"),
    },
    "OPT74": {
        "severity": "MEDIUM", "risk": "MEDIUM",
        "title": "Untrusted fork-PR job redoes cold work it can't cache securely",
        "heading": "Trust-Boundary-Forced Cold Work (producer/consumer split)",
        "fix_strategy": "trust-boundary-cache-split",
        "failure_mode": (
            "security-sensitive: a careless split (untrusted job WRITING the shared "
            "cache, or a trusted job CONSUMING fork-produced artifacts) is a "
            "cache-poisoning / supply-chain hole worse than the slow CI it fixes"),
        "guardrail": (
            "trusted producer (post-merge/scheduled) publishes a ref-keyed "
            "artifact; untrusted consumer restores READ-ONLY with a cold-build "
            "fallback; never let an untrusted job write a cache the trusted side "
            "reads; key by an input the consumer independently derives; validate "
            "restored content before use"),
        "rollout": (
            "stand up the trusted producer first; confirm the consumer restores "
            "warm on same-base PRs and falls back cold on a forced miss"),
    },
    "OPT75": {
        "severity": "HIGH", "risk": "MEDIUM",
        "title": "The long pole's time is one addressable step — speed it up or move it off the PR path",
        "heading": "Long Pole: Optimize or Relocate the Dominant Step",
        "fix_strategy": "decompose-inherent-cost-pole",
        "failure_mode": (
            "the dominant-step remedy ranges from LOW (cache an install) to HIGH "
            "(scope a test/build, inheriting OPT70) — the candidate carries the "
            "risk of whichever specific lever its dominant category routes to"),
        "guardrail": (
            "carry the guardrail of the routed lever (e.g. OPT70's full-suite "
            "fallback if the dominant step is a test being scoped); never present "
            "the decomposition as free; if the remedy MOVES the step out of this "
            "check, re-establish the required coverage in the SAME change - a "
            "needs: edge alone orders jobs, it does not gate merges, so the "
            "required check goes green while the moved work failed. The route "
            "that needs no admin: keep the REQUIRED CHECK NAME on a verdict job "
            "that needs: the relocated jobs, runs with always() (not "
            "!cancelled(), which a cancelled run skips) and exits non-zero unless every `needs.<job>.result` "
            "is success, treating failure, cancelled and skipped alike as a fail - "
            "a dependent skipped by a FAILED dependency reports skipped rather "
            "than failed, so always() WITHOUT propagating the results still "
            "green-lights the merge. The alternative - adding the new job's "
            "check name to branch protection or the ruleset as a required check "
            "- is admin-only and is the operator's step, never an action of this "
            "audit. Do not ship the relocation ungated while waiting on it. "
            "Moving a step off the PR path as advisory is open only to "
            "genuinely advisory work: a non-required job feeding a required "
            "aggregator is required in effect, full stop, whatever the "
            "aggregator's verdict logic does with its result, and this chains at "
            "every hop - follow the chain until it reaches a required check name "
            "or runs out. A leaky verdict is a reason to fix the verdict, never "
            "a licence to de-scope the job feeding it; the nuance can only make "
            "MORE things required, never fewer. An unknown required status is "
            "treated as required, never as permission to de-scope"),
        "rollout": (
            "the routed lever's rollout; re-measure the pole's p50 after the "
            "dominant step is attacked — the next-largest step becomes the target"),
    },
    "OPT104": {
        "severity": "MEDIUM", "risk": "LOW",
        "title": "Rust coverage loads unoptimized debug artifacts",
        "heading": "Rust Coverage Loads Unoptimized Debug Artifacts",
        "fix_strategy": "rust-coverage-profile-override",
        "failure_mode": (
            "an over-broad Cargo profile change can alter artifacts outside coverage, "
            "and removing debug information can change what a coverage tool can map"),
        "guardrail": (
            "scope the override to the artifact the coverage tests load; compare both "
            "test wall time and covered-line count on the same commit, and keep the "
            "change only when coverage is unchanged"),
        "rollout": (
            "benchmark before and after on the same runner class, confirm the cache "
            "key includes the profile settings, then sample subsequent coverage runs"),
    },
}

_STRUCT_WARM_FLOOR_S: dict[str, float] = {
    "checkout": 30.0, "install": 5.0, "setup": 5.0,
    "build": 15.0, "scan": 15.0, "package": 10.0,
}
_STRUCT_TEST_SCOPE_FRACTION = 0.5


def _new_structural_finding(
    pat: str, wf_path: str, job_name: str, finding_idx: int,
    evidence: str, measured_evidence: dict[str, Any] | None,
    size_note: str, decomp: dict[str, Any] | None = None,
    required_status: str | None = None,
    affected_jobs: list[str] | None = None,
) -> dict[str, Any]:
    meta = _STRUCTURAL_META[pat]
    out: dict[str, Any] = {
        "id": f"f{finding_idx}",
        "pattern": pat,
        "pattern_class": "structural",
        "severity": meta["severity"],
        "title": meta["title"],
        "workflow_file": wf_path,
        "line": 0,
        "affected_jobs": affected_jobs or ([job_name] if job_name else []),
        "workflow_activity": {},
        "evidence": evidence,
        "measured_signal": evidence,
        "fix_strategy": meta["fix_strategy"],
        "fix_recipe_anchor": _struct_anchor(pat, meta["heading"]),
        "wall_clock_p50_s": None,
        "runner_min_saving": None,
        "tier": 1,
        "realization": "direct",
        "size_note": size_note,
        "structural": True,
        "risk": meta["risk"],
        "guardrail": meta["guardrail"],
        "rollout": meta["rollout"],
        "failure_mode": meta["failure_mode"],
    }
    if required_status:
        out["required_status"] = required_status
    if decomp is not None:
        out["decomposition"] = {
            "dominant_step": decomp["dominant_step"],
            "dominant_category": decomp["dominant_category"],
            "dominant_p50_s": decomp["dominant_p50"],
            "dominant_share": decomp["dominant_share"],
            "redundant_ratio": decomp["redundant_ratio"],
            "job_p50_s": decomp["job_p50"],
        }
    if measured_evidence is not None:
        out["measured_evidence"] = measured_evidence
    return out


def _opt25_family(variant: str) -> str | None:
    parts = [part.strip() for part in variant.split(",")]
    candidates = []
    for i, part in enumerate(parts):
        if _re.fullmatch(
                r"(?:ubuntu|macos|windows|node(?:js)?|python|go|ruby|java|jdk|dotnet|rust)"
                r"[ _.-]*v?\d+(?:[._-]\d+)*", part, _re.IGNORECASE):
            continue
        match = _re.fullmatch(r"(.*?[A-Za-z][\w .-]*?)[ _-]*\d+[ _-]*", part)
        if not match:
            continue
        prefix = match.group(1).rstrip(" _-")
        if prefix.lower() in {"shard", "partition"}:
            continue
        candidates.append((i, prefix))
    marked = [(i, prefix) for i, prefix in candidates
              if _re.search(r"\b(?:shard|partition)\b", parts[i], _re.IGNORECASE)]
    candidates = marked or candidates
    if len(candidates) != 1:
        return None
    i, prefix = candidates[0]
    parts[i] = prefix
    return ", ".join(parts)


def _matrix_output_source(job: dict[str, Any]) -> tuple[str, str] | None:
    strategy = job.get("strategy")
    matrix = strategy.get("matrix") if isinstance(strategy, dict) else None
    if isinstance(matrix, dict):
        matrix = matrix.get("include")
    match = _re.fullmatch(
        r"\s*\$\{\{\s*fromJSON\(\s*needs\.([\w-]+)\.outputs\.([\w-]+)\s*\)\s*\}\}\s*",
        matrix, _re.IGNORECASE) if isinstance(matrix, str) else None
    return (match[1], match[2]) if match else None


def _opt25_planner_knobs(base: str, workflow_doc: dict[str, Any]) -> list[str]:
    import shlex

    jobs = workflow_doc.get("jobs") or {}
    if not isinstance(jobs, dict):
        return []
    matches = [job for key, job in jobs.items() if isinstance(job, dict)
               and (str(job.get("name", key)) == base
                    or ("${{" in str(job.get("name", ""))
                        and _matrix_base_name(str(job["name"])) == base))]
    if len(matches) != 1:
        return []
    producer = _matrix_output_source(matches[0])
    if not producer:
        return []
    producer_key, output_key = producer
    job = jobs.get(producer_key) or {}
    if not isinstance(job, dict):
        return []
    outputs = job.get("outputs") or {}
    expression = outputs.get(output_key, "") if isinstance(outputs, dict) else ""
    step_ref = _re.fullmatch(
        r"\s*\$\{\{\s*steps\.([\w-]+)\.outputs\.[\w-]+\s*\}\}\s*", str(expression))
    if not step_ref:
        return []
    knobs = []
    for step in job.get("steps") or []:
        if not isinstance(step, dict) or step.get("id") != step_ref[1]:
            continue
        run = step.get("run")
        if not isinstance(run, str):
            continue
        run = _re.sub(r"\\\r?\n", " ", run)
        try:
            source_lexer = shlex.shlex(run, posix=False, punctuation_chars="();&|<>")
            source_lexer.whitespace_split = True
            substitutions = [inner for token in source_lexer
                             if not token.startswith("'")
                             for inner in _re.findall(r"\$\(([^()]*)\)", token)]
            tokens = []
            for command in [run, *substitutions]:
                lexer = shlex.shlex(command, posix=True, punctuation_chars="();&|<>")
                lexer.whitespace_split = True
                tokens.extend(list(lexer))
        except ValueError:
            continue
        for i, token in enumerate(tokens):
            flag, sep, value = token.partition("=")
            if not _re.fullmatch(r"--(?:shards|split-shards|[\w-]+-target-seconds|shard-count)", flag):
                continue
            if not sep:
                value = tokens[i + 1] if i + 1 < len(tokens) else ""
            if _re.fullmatch(r"\d+(?:\.\d+)?", value) and float(value) > 0:
                knob = f"{flag} {value}"
                if knob not in knobs:
                    knobs.append(knob)
    return knobs


def _size_opt25_next_step(finding: dict[str, Any], ctx: WallClockContext) -> None:
    step = finding.get("next_step")
    if finding.get("pattern") != "OPT25" or not isinstance(step, dict):
        return
    if not ctx.concurrent and not ctx.pr_checks:
        return  # no measured cross-workflow floor: keep guidance qualitative
    from dataclasses import replace
    result = size_wall_clock(step["combined_raw_ceiling_s"],
                             replace(ctx, affected_jobs=tuple(step["family_jobs"])))
    first = size_wall_clock(float(finding.get("wall_clock_p50_s") or 0), ctx).effective_s
    additional = round(max(0.0, result.effective_s - first), 1)
    step["combined_wall_clock_ceiling_s"] = result.effective_s
    step["additional_wall_clock_ceiling_s"] = additional
    step["derivation"] = [dict(bound=b, from_s=a, to_s=c, reason=why)
                          for b, a, c, why in result.derivation]
    finding["measured_evidence"]["note"] += (
        f" The combined split-and-shard-count ceiling is ~{result.effective_s:.0f}s "
        f"of wall-clock, at most ~{additional:.0f}s beyond the first step, "
        "capped by the existing cross-workflow floor; this is not an extra credited saving.")


_OPT25_UNIVERSAL_HOUSEKEEPING_MAX_S = 60.0


def _detect_opt25_shard_imbalance(
    wf_path: str, jobs_per_run: list[list[dict[str, Any]]], start_idx: int,
    crit: dict[str, Any], workflow_doc: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    long_pole = (crit or {}).get("long_pole_p50", 0.0)
    suffix_base = _detect_common_suffix_matrices(jobs_per_run)
    by_base: dict[str, dict[str, list[tuple[float, str]]]] = {}
    base_sharded: dict[str, bool] = {}
    excluded_by_base: dict[str, set[str]] = {}

    def _is_preparation_step(name: str) -> bool:
        return bool(_re.search(
            r"(?i)^(?:set up|setup(?:\s|$)|complete|post |checkout|restore|"
            r"(?:post )?run actions/(?:checkout|upload-artifact)@|"
            r"save cache|install (?:dependencies|deps|packages)(?:\s|$))",
            name.strip()))

    def _is_universal_housekeeping_step(name: str) -> bool:
        return not name.strip() or bool(_re.search(
            r"(?i)^(?:(?:upload|cleanup|clean\s*up|tear\s*down)\b|"
            r"run\s+[\w.-]+/(?:setup-[\w.-]+|(?:upload|download)-artifact)@)",
            name.strip()))

    def _step_semantic_identity(step: dict[str, Any]) -> tuple[str, str, str]:
        return tuple(
            " ".join(str(step.get(field) or "").split())
            for field in ("name", "action", "run")
        )

    def _runner_added_step(step: dict[str, Any]) -> bool:
        return bool(_re.search(
            r"(?i)^(?:set up (?:job|runner)|complete (?:job|runner)|post )",
            str(step.get("name") or "").strip()))

    VersionToken = tuple[str, ...]
    VersionIdentity = tuple[VersionToken, ...]
    StepIdentity = tuple[Any, ...]

    def _version_token(step: dict[str, Any]) -> VersionToken:
        semantic = _step_semantic_identity(step)
        number = step.get("number")
        if isinstance(number, int) and not isinstance(number, bool):
            return "number", str(number), *semantic
        return "semantic", *semantic

    version_by_run: list[dict[str, VersionIdentity]] = []
    for run_jobs in jobs_per_run:
        semantic_steps_by_base: dict[str, set[VersionToken]] = {}
        for job in run_jobs:
            job_name = str(job.get("name", ""))
            matrix_base = _matrix_base_name(job_name)
            if matrix_base != job_name:
                base = matrix_base
            elif job_name in suffix_base:
                base = suffix_base[job_name]
            else:
                continue
            semantic_steps_by_base.setdefault(base, set()).update(
                _version_token(step)
                for step in job.get("steps") or []
                if isinstance(step, dict) and not _runner_added_step(step)
            )
        version_by_run.append({
            base: tuple(sorted(steps))
            for base, steps in semantic_steps_by_base.items()
        })

    def _step_identity(
        step: dict[str, Any], position: int, version: VersionIdentity,
        inferred: bool = False,
    ) -> StepIdentity:
        number = step.get("number")
        if (not inferred and isinstance(number, int)
                and not isinstance(number, bool)):
            return version, "number", number
        semantic = _step_semantic_identity(step)
        if any(semantic):
            return version, "semantic", semantic
        return version, "position", position

    def _step_seconds(step: dict[str, Any]) -> float | None:
        started = _parse_dt(step.get("started_at"))
        completed = _parse_dt(step.get("completed_at"))
        if started is None or completed is None or completed < started:
            return None
        return (completed - started).total_seconds()

    dominant_step_by_base: dict[str, StepIdentity] = {}
    step_seconds_by_base: dict[str, dict[StepIdentity, float]] = {}
    always_run_by_run: list[dict[str, set[StepIdentity]]] = []
    non_universal_steps_by_base: dict[str, set[StepIdentity]] = {}
    for run_jobs, versions in zip(jobs_per_run, version_by_run):
        active_steps_by_base: dict[str, list[dict[StepIdentity, float | None]]] = {}
        housekeeping_by_base: dict[str, list[set[StepIdentity]]] = {}
        for job in run_jobs:
            if str(job.get("conclusion") or "").lower() == "skipped":
                continue
            job_name = str(job.get("name", ""))
            matrix_base = _matrix_base_name(job_name)
            if matrix_base != job_name:
                base = matrix_base
            elif job_name in suffix_base:
                base = suffix_base[job_name]
            else:
                continue
            inferred = matrix_base == job_name
            version = versions.get(base, ())
            active = [
                (position, step)
                for position, step in enumerate(job.get("steps") or [])
                if (isinstance(step, dict)
                    and not _is_preparation_step(str(step.get("name") or ""))
                    and str(step.get("conclusion") or "").lower() != "skipped")
            ]
            active_steps_by_base.setdefault(base, []).append({
                _step_identity(step, position, version, inferred): _step_seconds(step)
                for position, step in active
            })
            housekeeping_by_base.setdefault(base, []).append({
                _step_identity(step, position, version, inferred)
                for position, step in active
                if _is_universal_housekeeping_step(str(step.get("name") or ""))
            })
        always_run_by_base: dict[str, set[StepIdentity]] = {}
        for base, active_steps in active_steps_by_base.items():
            universal = (set.intersection(*(set(steps) for steps in active_steps))
                         if active_steps else set())
            named_housekeeping = (
                set.intersection(*housekeeping_by_base[base]) if active_steps else set())
            short_universal = {
                identity for identity in universal
                if identity in named_housekeeping
                or all((steps[identity] is not None
                        and steps[identity] <= _OPT25_UNIVERSAL_HOUSEKEEPING_MAX_S)
                       for steps in active_steps)
            }
            always_run_by_base[base] = short_universal
            for steps in active_steps:
                non_universal_steps_by_base.setdefault(base, set()).update(
                    identity for identity in steps if identity not in short_universal)
        always_run_by_run.append(always_run_by_base)

    for run_jobs, versions in zip(jobs_per_run, version_by_run):
        for job in run_jobs:
            job_name = str(job.get("name", ""))
            matrix_base = _matrix_base_name(job_name)
            if matrix_base != job_name:
                base = matrix_base
            elif job_name in suffix_base:
                base = suffix_base[job_name]
            else:
                continue
            inferred = matrix_base == job_name
            version = versions.get(base, ())
            for position, step in enumerate(job.get("steps") or []):
                if (not isinstance(step, dict)
                        or _is_preparation_step(str(step.get("name") or ""))
                        or str(step.get("conclusion") or "").lower() == "skipped"):
                    continue
                started = _parse_dt(step.get("started_at"))
                completed = _parse_dt(step.get("completed_at"))
                if started is None or completed is None or completed <= started:
                    continue
                step_identity = _step_identity(step, position, version, inferred)
                seconds = (completed - started).total_seconds()
                by_step = step_seconds_by_base.setdefault(base, {})
                by_step[step_identity] = by_step.get(step_identity, 0.0) + seconds
    for base, totals in step_seconds_by_base.items():
        if totals:
            distinctive_totals = {
                identity: seconds for identity, seconds in totals.items()
                if identity in non_universal_steps_by_base.get(base, set())}
            candidates = distinctive_totals or totals
            dominant_step_by_base[base] = max(
                candidates, key=lambda identity: (candidates[identity], identity))

    for run_jobs, always_run_by_base, versions in zip(
            jobs_per_run, always_run_by_run, version_by_run):
        for j in run_jobs:
            name = str(j.get("name", ""))
            mbase = _matrix_base_name(name)
            if mbase != name:
                base = mbase
                variant = name[len(mbase):].strip().strip("()")
                sharded = bool(_SHARD_NAME_RE.search(variant))  # explicit shard/partition axis
                inferred_suffix_group = False
            elif name in suffix_base:
                base = suffix_base[name]
                sharded = False  # prefix varies → distinct packages, not shards
                inferred_suffix_group = True
            else:
                continue  # neither convention matched → not a matrix job
            version = versions.get(base, ())
            steps = [(position, step) for position, step in enumerate(j.get("steps") or [])
                     if isinstance(step, dict)]
            work_steps = [
                (position, step) for position, step in steps
                if not _is_preparation_step(str(step.get("name") or ""))]
            active_work_steps = [
                (position, step) for position, step in work_steps
                if str(step.get("conclusion") or "").lower() != "skipped"]
            dominant_identity = dominant_step_by_base.get(base)
            distinctive_active_steps = [
                step for position, step in active_work_steps
                if (_step_identity(step, position, version, inferred_suffix_group)
                    == dominant_identity
                    or _step_identity(step, position, version, inferred_suffix_group)
                    not in always_run_by_base.get(base, set()))]
            dominant_steps = [
                step for position, step in work_steps
                if _step_identity(step, position, version, inferred_suffix_group)
                == dominant_identity]
            skipped_dominant = (
                dominant_identity is not None
                and not distinctive_active_steps
                and (not dominant_steps or all(
                    str(step.get("conclusion") or "").lower() == "skipped"
                    for step in dominant_steps)))
            if (str(j.get("conclusion") or "").lower() == "skipped"
                    or skipped_dominant
                    or (work_steps and not active_work_steps)):
                excluded_by_base.setdefault(base, set()).add(name)
                continue
            d, url = _job_dur_url(j)
            if d is None or d <= 0:
                continue
            by_base.setdefault(base, {}).setdefault(name, []).append((d, url))
            base_sharded[base] = sharded if base not in base_sharded else (
                base_sharded[base] and sharded)
    out: list[dict[str, Any]] = []
    idx = start_idx
    for base, shards in by_base.items():
        if len(shards) < 2:
            continue
        medians = {n: _stats.median([d for d, _ in ds]) for n, ds in shards.items()}
        ranked = sorted(medians, key=medians.get, reverse=True)
        all_medians = medians
        families = ({n: _opt25_family(n[len(base):].strip().strip("()"))
                     for n in medians if _matrix_base_name(n) == base}
                    if base_sharded.get(base, False) else {})
        family = families.get(ranked[0])
        members = {n: d for n, d in medians.items() if families.get(n) == family}
        if family is not None and len(members) >= 2:
            medians = members
            shards = {n: shards[n] for n in medians}
            ranked = sorted(medians, key=medians.get, reverse=True)
        elif family is not None:
            continue
        slow_name, fast_name = ranked[0], ranked[-1]
        slow, fast = medians[slow_name], medians[fast_name]
        second = medians[ranked[1]]  # next-slowest leg = the new pole after a fix
        outside_name = max((n for n in all_medians if n not in medians),
                           key=all_medians.get, default=None)
        outside_s = all_medians[outside_name] if outside_name is not None else 0.0
        floor_name, floor_s = ((outside_name, outside_s) if outside_s > second
                               else (ranked[1], second))
        if fast <= 0:
            continue
        ratio = slow / fast
        thresh = 2.0 if slow >= 0.9 * long_pole else 3.0
        atomic = family is not None and slow >= 1.6 * second
        if ratio <= thresh and not atomic:
            continue
        idx += 1
        is_sharded = family is not None or base_sharded.get(base, False)
        n_samples = sum(len(v) for v in shards.values())
        rows = []
        for leg in ranked:
            samples = shards[leg]
            worst_d, worst_url = max(samples, key=lambda du: du[0])
            shown = f"[{worst_d:.0f}s]({worst_url})" if worst_url else f"{worst_d:.0f}s"
            rows.append([f"`{leg}`", f"{medians[leg]:.0f}s", str(len(samples)), shown])
        leg_word = "shard" if is_sharded else "leg"
        if is_sharded and not atomic:
            balanced = max(sum(medians.values()) / len(medians), outside_s)
            wc = round(max(slow - balanced, 0.0), 1)
            wc, cap_note = _cap_wall_clock(wc, slow_name, crit)
            title = "Shard Imbalance"
            summary = (f"Across {n_samples} sampled `{base}` runs, the slowest "
                       f"shard (`{slow_name}`, median {slow:.0f}s) is {ratio:.1f}× "
                       f"the fastest (`{fast_name}`, {fast:.0f}s). The matrix's "
                       f"wall-clock is bounded by the slowest shard.")
            note = ("Each link opens that shard's worst observed run. The legs are "
                    "interchangeable shards of one suite, so rebalance the test "
                    "distribution (timing-based splitting, e.g. pytest-split / "
                    "nextest timing data) or raise the shard count — reclaims "
                    f"~{wc:.0f}s of critical-path wall-clock.")
            size_note = f"rebalance shard distribution — saves ~{wc:.0f}s wall-clock per run"
        else:
            wc = round(max(slow - max(slow / 2.0, floor_s), 0.0), 1)
            wc, cap_note = _cap_wall_clock(wc, slow_name, crit)
            title = "Matrix Leg Imbalance"
            summary = (f"Across {n_samples} sampled `{base}` runs, the slowest leg "
                       f"(`{slow_name}`, median {slow:.0f}s) is {ratio:.1f}× the "
                       f"fastest (`{fast_name}`, {fast:.0f}s) and gates the matrix. "
                       f"These legs do DIFFERENT work, so they cannot be "
                       f"rebalanced — the slow leg is the long pole.")
            note = (f"Each link opens that leg's worst observed run. Fix: SPLIT the "
                    f"slowest leg `{slow_name}` itself (sub-shard its suite, or "
                    f"split its backends into parallel jobs) — not rebalance across "
                    f"legs. That floors at the next-slowest leg `{ranked[1]}` "
                    f"({second:.0f}s), which becomes the new pole, so the realistic "
                    f"first-step saving is ~{wc:.0f}s; split that leg next to go "
                    f"lower.")
            size_note = (f"split the slow leg `{slow_name}`; saving (~{wc:.0f}s) is "
                         f"bounded by the next-slowest leg ({second:.0f}s)")
        next_step = None
        if family is not None:
            rule = "atomic-unit" if atomic else "plain-imbalance"
            summary = (f"Family `{family}`; {rule} rule: slow/second = "
                       f"{slow / second:.2f}x (atomic-unit cutoff 1.6x); "
                       f"family mean {sum(medians.values()) / len(medians):.0f}s. " + summary)
        if atomic:
            title = "Oversized Test or File in Shard Family"
            summary = (f"Family `{family}`; atomic-unit rule: slow/second = "
                       f"{slow / second:.2f}x >= 1.6x. `{slow_name}` takes "
                       f"{slow:.0f}s; next-slowest `{ranked[1]}` takes {second:.0f}s.")
            note = ("The slow shard is one oversized test or file that the splitter "
                    "can't spread under the atomic-unit heuristic. Inspect its test timings "
                    "to confirm, then split the slow test itself (subtests or a "
                    "table-driven partition, or split the file). Adding shards or timing "
                    f"data won't help that indivisible unit. Floors at `{floor_name}` "
                    f"({floor_s:.0f}s), or the split half ({slow / 2:.0f}s), whichever is higher.")
            size_note = f"split the slow test or file; modeled saving ~{wc:.0f}s"
            rest = [medians[n] for n in ranked[1:]]
            plateau = _stats.median(rest)
            if len(rest) >= 2 and second >= slow / 2 and all(
                    0.85 * plateau <= d <= 1.15 * plateau for d in rest):
                knobs = _opt25_planner_knobs(base, workflow_doc or {})
                planner = ", ".join(f"`{knob}`" for knob in knobs) or "the repo's matrix planner"
                note += (f" Then raise this family's shard count. Its legs plateau at "
                         f"~{plateau:.0f}s, so the planner's target is the floor. "
                         f"Inspect {planner} for the knob to turn.")
                outside = max((d for n, d in all_medians.items() if n not in medians), default=0.0)
                outside = max(outside, max((d for n, d in (crit.get("job_p50") or {}).items()
                                            if n not in medians), default=0.0))
                next_step = {"family": family, "plateau_s": plateau,
                             "family_jobs": list(medians), "planner_knobs": knobs,
                             "combined_raw_ceiling_s": max(0.0, slow - max(slow / 2, outside))}
        me = {
            "summary": summary,
            "table": {"headers": [leg_word.capitalize(), "Median", "Samples",
                                  "Slowest run (job log)"], "rows": rows},
            "note": note,
        }
        if cap_note:
            size_note = f"{size_note}; {cap_note}"
        out.append(_new_finding(
            "OPT25", "MEDIUM", title, wf_path, base,
            f"{leg_word} `{slow_name}` median {slow:.0f}s vs `{fast_name}` "
            f"{fast:.0f}s — {ratio:.1f}× imbalance over {n_samples} sampled runs"
            + ("" if is_sharded else " (heterogeneous legs — split the slow leg, "
               "don't rebalance)"),
            "shard-imbalance", "opt25--shard-imbalance", idx,
            wc_p50=wc, rm=None, size_note=size_note,
            realization=("direct" if wc > 0 else "none"), measured_evidence=me,
        ))
        out[-1]["opt25_case"] = ("atomic-unit" if atomic
                                 else "rebalance" if is_sharded else "split-leg")
        out[-1]["runner_minute_effect"] = (
            {"direction": "unsized",
             "reason": "the added split job's repeated setup floor was not measured",
             "assumed_shards": 2}
            if out[-1]["opt25_case"] == "split-leg" else
            {"direction": "neutral", "reason": _OPT25_NO_RUNNER_MIN_EFFECT})
        if family is not None:
            out[-1]["shard_family"] = family
            out[-1]["evidence"] = summary
            out[-1]["measured_signal"] = summary
        if next_step is not None:
            out[-1]["next_step"] = next_step
        out[-1]["runner_min_no_effect_reason"] = _OPT25_NO_RUNNER_MIN_EFFECT
        out[-1]["legs_excluded_no_work"] = len(excluded_by_base.get(base, set()))
    return out


_OPT43_CANCELLED_RUN_PROBE_MAX = 3
_OPT25_NO_RUNNER_MIN_EFFECT = (
    "rebalancing or splitting shards moves the same test work between legs and "
    "removes no compute")


def _detect_opt43_queue_time(
    wf_path: str, jobs_per_run: list[list[dict[str, Any]]], start_idx: int,
    is_pr_workflow: bool,
    all_status_runs: list[dict[str, Any]] | None = None,
    job_graph: dict[str, dict[str, Any]] | None = None,
    cancelled_jobs_per_run: list[list[dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    run_windows: list[tuple[str, Any, Any]] = []
    for r in all_status_runs or []:
        w_start = _parse_dt(r.get("run_started_at") or r.get("created_at"))
        w_end = _parse_dt(r.get("updated_at"))
        if w_start and w_end and w_end > w_start:
            run_windows.append((_run_id(r), w_start, w_end))

    def _node_of(name: str) -> str | None:
        exact = [jid for jid, info in (job_graph or {}).items()
                 if (info.get("name") or jid) == name]
        if exact:
            return exact[0] if len(exact) == 1 else None
        for jid, info in (job_graph or {}).items():
            nm = info.get("name") or jid
            if info.get("reusable") and name.startswith(nm + " / "):
                return jid
        matches = []
        for jid, info in (job_graph or {}).items():
            nm = info.get("name") or jid
            if ((not _name_template_is_degenerate(nm) and _name_template_regex(nm).match(name))
                    or _static_matrix_leg_match(nm, bool(info.get("matrix")), name)):
                matches.append(jid)
        if matches:
            return matches[0] if len(matches) == 1 else None
        degen = [jid for jid, info in (job_graph or {}).items()
                 if not info.get("reusable")
                 and _name_template_is_degenerate(info.get("name") or jid)]
        if degen and len({tuple(sorted(job_graph[jid].get("needs") or []))
                          for jid in degen}) == 1:
            return degen[0]
        return None

    by_job: dict[str, list[tuple[float, str, int, Any, Any, str]]] = {}
    by_label_run: dict[str, dict[int, list[tuple[float, float | None, bool]]]] = {}
    sampled_runs = [(run_jobs, True) for run_jobs in jobs_per_run]
    sampled_runs.extend(
        (run_jobs, False) for run_jobs in (cancelled_jobs_per_run or []))
    for run_idx, (run_jobs, finding_sample) in enumerate(sampled_runs):
        nodes = {id(j): _node_of(str(j.get("name", ""))) for j in run_jobs} if job_graph else {}
        first_child: dict[str, tuple[Any, int]] = {}
        for j in run_jobs:
            node = nodes.get(id(j))
            if (node is None or not job_graph[node].get("reusable")
                    or str(j.get("conclusion") or "").lower() == "skipped"):
                continue
            st = _parse_dt(j.get("started_at"))
            if st is None:
                continue
            cur = first_child.get(node)
            if cur is None or st < cur[0]:
                first_child[node] = (st, id(j))
        for j in run_jobs:
            if str(j.get("conclusion") or "").lower() == "skipped":
                continue  # never ran on a runner: no queue to measure
            name = str(j.get("name", ""))
            runnable = j.get("_run_created_at") or j.get("created_at")
            if job_graph:
                node = nodes.get(id(j))
                if node is None:
                    continue  # can't tell entry from gated: exclude, never credit
                if (job_graph[node].get("reusable")
                        and (first_child.get(node) or (None, None))[1] != id(j)):
                    continue  # a later reusable child: its own `needs` are unseen
                needs = list(job_graph[node].get("needs") or [])
                if needs:
                    ends: list[Any] = []
                    for need in needs:
                        done = [_parse_dt(u.get("completed_at")) for u in run_jobs
                                if nodes.get(id(u)) == need]
                        if not done or not all(done):
                            ends = []
                            break  # upstream completion unknown: exclude the sample
                        ends.append(max(done))
                    if not ends:
                        continue
                    runnable = max(ends).isoformat()
            started_at = j.get("started_at")
            conclusion = str(j.get("conclusion") or "").lower()
            censored = (conclusion == "cancelled" and not j.get("runner_name")
                        and bool(j.get("completed_at")))
            queue_end = j.get("completed_at") if censored else started_at
            q = _duration_s(runnable, queue_end)
            label = _job_runner_label(j)
            work = (_duration_s(started_at, j.get("completed_at"))
                    if started_at and not censored else None)
            if q is not None and q >= 0:
                if finding_sample:
                    by_job.setdefault(name, []).append(
                        (q, str(j.get("html_url") or ""), run_idx,
                         _parse_dt(runnable), _parse_dt(queue_end), label))
                if label:
                    by_label_run.setdefault(label, {}).setdefault(run_idx, []).append(
                        (q, work, censored))
            elif q is not None and job_graph and q > -5:
                if finding_sample:
                    by_job.setdefault(name, []).append(
                        (0.0, str(j.get("html_url") or ""), run_idx,
                         _parse_dt(queue_end), _parse_dt(queue_end), label))
                if label:
                    by_label_run.setdefault(label, {}).setdefault(run_idx, []).append(
                        (0.0, work, censored))

    queue_by_runner_label: list[dict[str, Any]] = []
    for label, per_run in sorted(by_label_run.items()):
        queue_values: list[float] = []
        work_values: list[float] = []
        censored_lower_bounds: list[float] = []
        censored_n = 0
        for observations in per_run.values():
            exact_queue = [row[0] for row in observations if not row[2]]
            if exact_queue:
                queue_values.append(max(exact_queue))
            known_work = [row[1] for row in observations if row[1] is not None]
            if known_work:
                work_values.append(max(known_work))
            censored = [row[0] for row in observations if row[2]]
            if censored:
                censored_n += 1
                censored_lower_bounds.append(max(censored))
        row: dict[str, Any] = {
            "runner_label": label,
            "n": len(queue_values),
            "queue_p50_s": (round(float(statistics.median(queue_values)), 1)
                            if queue_values else None),
            "queue_p95_s": (round(float(_percentile(queue_values, 95)), 1)
                            if queue_values else None),
            "work_n": len(work_values),
            "work_p50_s": (round(float(statistics.median(work_values)), 1)
                           if work_values else None),
        }
        if censored_n:
            row["censored_n"] = censored_n
            row["censored_queue_lower_bound_max_s"] = round(
                max(censored_lower_bounds), 1)
        queue_by_runner_label.append(row)

    def _sibling_overlap_ratio(
        samples: list[tuple[float, str, int, Any, Any, str]],
    ) -> float | None:
        if not run_windows:
            return None
        checked = overlapped = 0
        for _q, _url, run_idx, q_start, q_end, _label in samples:
            jobs = jobs_per_run[run_idx]
            own_ids = {str(j.get("run_id")) for j in jobs if j.get("run_id") is not None}
            if not own_ids:
                continue  # can't identify the run: unattributable, not a vote
            if not (q_start and q_end) or q_end <= q_start:
                continue
            checked += 1
            for rid, w_start, w_end in run_windows:
                if rid in own_ids:
                    continue  # the sampled run's own window
                if w_start < q_end and w_end > q_start:
                    overlapped += 1
                    break
        return (overlapped / checked) if checked else None
    threshold = 60.0 if is_pr_workflow else 120.0
    out: list[dict[str, Any]] = []
    idx = start_idx
    for job_name, samples in by_job.items():
        if len(samples) < 3:
            continue
        qs = [sample[0] for sample in samples]
        p90 = _percentile(qs, 90)
        if p90 > threshold:
            idx += 1
            worst_q, worst_url, *_ = max(samples, key=lambda qu: qu[0])
            kind = "PR" if is_pr_workflow else "release/scheduled"
            overlap = _sibling_overlap_ratio(samples)
            if overlap is None:
                cause, cause_note = None, None
            elif overlap >= 0.5:
                cause = "config_controllable"
                cause_note = (f"{overlap:.0%} of queued samples overlapped an "
                              "in-flight sibling run of this workflow — a "
                              "concurrency group would have prevented the race")
            elif overlap == 0.0:
                cause = "provider_congestion"
                cause_note = ("no queued sample overlapped a sibling run of this "
                              "workflow — the wait came from outside it (account-"
                              "level concurrency cap / other workflows' load); no "
                              "change to this workflow's YAML would remove it")
            else:
                cause = "unknown"
                cause_note = (f"mixed evidence ({overlap:.0%} sibling overlap) — "
                              "cause not attributable either way")
            me = _measured_evidence(
                ["Job", "P90 queue", "Samples", "Worst queued run (job log)"],
                [[f"`{job_name}`", f"{p90:.0f}s", str(len(samples)),
                  _link(worst_q, worst_url)]],
                summary=(f"job `{job_name}` waited P90 {p90:.0f}s in queue over "
                         f"{len(samples)} sampled runs (threshold {threshold:.0f}s "
                         f"for {kind} workflows)."),
                note="Queue = time from when the job became runnable (the run "
                     "trigger, or for a `needs:`-gated job the moment its last needed "
                     "upstream job completed) to when it started on a runner — "
                     "developer wait that no step of the job itself causes. The link "
                     "opens the worst-queued run.")
            f = _new_finding(
                "OPT43", "MEDIUM", "Excessive Queue Time", wf_path, job_name,
                f"job `{job_name}` P90 queue {p90:.0f}s over {len(samples)} runs "
                f"(threshold {threshold:.0f}s for {kind} workflows)",
                "excessive-queue-time", "opt43--excessive-queue-time", idx,
                wc_p50=round(p90, 1), rm=None,
                size_note="wall-clock wait between the job becoming runnable and "
                          "starting (upstream `needs:` run time excluded)",
                realization="direct", measured_evidence=me,
            )
            if cause is not None:
                f["queue_cause"] = cause
                f["queue_cause_note"] = cause_note
            f["queue_by_runner_label"] = queue_by_runner_label
            sample_labels = {sample[5] for sample in samples if sample[5]}
            eligible = [
                row for row in queue_by_runner_label
                if row["runner_label"] in sample_labels
                and int(row.get("n") or 0) >= 3
                and row.get("queue_p50_s") is not None
            ]
            primary = (max(eligible, key=lambda row: row["queue_p50_s"])
                       if eligible else None)
            alternatives = [
                row for row in queue_by_runner_label
                if row is not primary
                and int(row.get("n") or 0) >= 3
                and row.get("queue_p50_s") is not None
            ]
            materially_lower = [
                row for row in alternatives
                if primary is not None
                and float(primary["queue_p50_s"]) >= 15.0
                and float(row["queue_p50_s"]) <= float(primary["queue_p50_s"]) * 0.5
                and float(primary["queue_p50_s"]) - float(row["queue_p50_s"]) >= 10.0
            ]
            if primary is not None and materially_lower:
                faster = min(materially_lower, key=lambda row: row["queue_p50_s"])
                f["queue_label_comparison"] = {
                    "slow_label": primary["runner_label"],
                    "slow_queue_p50_s": primary["queue_p50_s"],
                    "lower_label": faster["runner_label"],
                    "lower_queue_p50_s": faster["queue_p50_s"],
                }
            else:
                f["queue_label_comparison"] = {"unavailable": True}
            out.append(f)
    return out


def _opt97_runner_inventory(client, repo):
    doc = client.json(f"repos/{repo}/actions/runners?per_page=100", allow_missing=True)
    if not isinstance(doc, dict) or not isinstance(doc.get("runners"), list):
        return None
    count = doc.get("total_count")
    return doc["runners"] if isinstance(count, int) and count == len(doc["runners"]) else None


def _opt97_rank_correlation(xs: list[float], ys: list[float]) -> float:
    def ranks(values):
        ordered = sorted(range(len(values)), key=values.__getitem__)
        result = [0.0] * len(values)
        i = 0
        while i < len(ordered):
            end = i + 1
            while end < len(ordered) and values[ordered[end]] == values[ordered[i]]:
                end += 1
            for pos in range(i, end):
                result[ordered[pos]] = (i + end - 1) / 2
            i = end
        return result
    a, b = ranks(xs), ranks(ys)
    if not a:
        return 0.0
    ma, mb = statistics.mean(a), statistics.mean(b)
    covariance = sum((x - ma) * (y - mb) for x, y in zip(a, b))
    denominator = (sum((x - ma) ** 2 for x in a) * sum((y - mb) ** 2 for y in b)) ** .5
    return covariance / denominator if denominator else 0.0


def _opt97_job(doc: dict[str, Any], name: str) -> tuple[str, dict[str, Any]] | None:
    jobs = doc.get("jobs") or {}
    candidates = [(str(jid), job) for jid, job in jobs.items() if isinstance(job, dict)
                  and not job.get("uses") and (str(job.get("name") or jid) == name
                  or (not _name_template_is_degenerate(str(job.get("name") or jid))
                      and _name_template_regex(str(job.get("name") or jid)).fullmatch(name))
                  or _static_matrix_leg_match(str(job.get("name") or jid),
                                              bool((job.get("strategy") or {}).get("matrix"))
                                              if isinstance(job.get("strategy") or {}, dict) else False, name))]
    return candidates[0] if len(candidates) == 1 else None


_OUTPUT_MATRIX_CURRENT_HEADS: dict[str, set[str]] = {}


def _git_blob_sha(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


def _job_head_sha(job: dict[str, Any]) -> str:
    return str(job.get("head_sha") or job.get("_run_head_sha") or "")


def _static_matrix_job_names(spec: dict[str, Any]) -> set[str] | None:
    name = spec.get("name")
    key = _re.fullmatch(r"\s*\$\{\{\s*matrix\.([A-Za-z_][\w-]*)\s*\}\}\s*",
                        name) if isinstance(name, str) else None
    strategy = spec.get("strategy")
    matrix = strategy.get("matrix") if isinstance(strategy, dict) else None
    if key is None or not isinstance(matrix, dict):
        return None

    def render(value: Any) -> str | None:
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, int) or (isinstance(value, str) and "${{" not in value):
            return str(value)
        return None

    names: set[str] = set()
    values = matrix.get(key[1])
    if values is not None:
        if not isinstance(values, list) or not values:
            return None
        names.update(render(v) for v in values)
    include = matrix.get("include")
    if include is not None:
        if not isinstance(include, list):
            return None
        for entry in include:
            if not isinstance(entry, dict):
                return None
            if key[1] in entry:
                names.add(render(entry[key[1]]))
            elif values is None or set(matrix) - {key[1], "include", "exclude"}:
                return None
    return names if names and None not in names else None


def _output_named_matrix_job(job: dict[str, Any]) -> bool:
    name = job.get("name")
    return (not job.get("uses") and isinstance(name, str)
            and bool(_re.fullmatch(r"\s*\$\{\{\s*matrix\.[\w.-]+\s*\}\}\s*", name))
            and _matrix_output_source(job) is not None)


def _output_matrix_matches(
    doc: dict[str, Any], run: list[dict[str, Any]],
    current_heads: "set[str] | frozenset[str] | None",
) -> dict[int, tuple[str, dict[str, Any]]]:
    if not current_heads:
        return {}
    jobs = doc.get("jobs")
    if not isinstance(jobs, dict):
        return {}
    candidates = [(str(key), job) for key, job in jobs.items()
                  if isinstance(job, dict) and _output_named_matrix_job(job)]
    if len(candidates) != 1:
        return {}
    candidate = candidates[0]
    source = _matrix_output_source(candidate[1])
    assert source is not None
    producer, output = source
    needs = candidate[1].get("needs")
    producer_job = jobs.get(producer)
    outputs = producer_job.get("outputs") if isinstance(producer_job, dict) else None
    if (not (needs == producer or isinstance(needs, list) and producer in needs)
            or not isinstance(outputs, dict) or output not in outputs):
        return {}

    def run_id(job: dict[str, Any]) -> str:
        api_id, context_id = job.get("run_id"), job.get("_run_id")
        if api_id and context_id and str(api_id) != str(context_id):
            return ""
        return str(api_id or context_id or "")

    def claims(key: str, spec: dict[str, Any], name: str) -> bool:
        display = str(spec.get("name") or key)
        strategy = spec.get("strategy")
        if _name_template_is_degenerate(display):
            rendered = _static_matrix_job_names(spec)
            return (rendered is None or name in rendered
                    or bool(spec.get("uses")) and any(
                        name.startswith(leg + " / ") for leg in rendered))
        return (display == name
                or _name_template_regex(display).fullmatch(name) is not None
                or _static_matrix_leg_match(
                    display, isinstance(strategy, dict) and bool(strategy.get("matrix")), name)
                or bool(spec.get("uses") and name.startswith(display + " / ")))

    other_jobs = [(str(key), job) for key, job in jobs.items()
                  if str(key) != candidate[0] and isinstance(job, dict)]
    upstream = [
        job for job in run
        if job.get("conclusion") not in {"skipped", "cancelled"}
        and job.get("status") in {None, "completed"}
        and _opt97_job(doc, str(job.get("name") or "")) == (producer, producer_job)
    ]
    if len(upstream) != 1:
        return {}
    parent = upstream[0]
    parent_head = _job_head_sha(parent)
    if parent_head not in current_heads:
        return {}
    parent_run = run_id(parent)
    parent_end = _parse_dt(parent.get("completed_at"))
    if not parent_run or parent_end is None:
        return {}
    proven = {}
    for job in run:
        name = str(job.get("name") or "")
        started = _parse_dt(job.get("started_at"))
        child_attempt = job.get("run_attempt") or job.get("_run_attempt")
        parent_attempt = parent.get("run_attempt") or parent.get("_run_attempt")
        if (name and job.get("conclusion") != "skipped" and run_id(job) == parent_run
                and _job_head_sha(job) == parent_head
                and started is not None and started > parent_end
                and (child_attempt is None or parent_attempt is None
                     or child_attempt == parent_attempt)
                and not any(claims(key, spec, name) for key, spec in other_jobs)):
            proven[id(job)] = candidate
    return proven


_OPT97_SCOPED_GROUP = re.compile(
    r"github\.(?:ref|head_ref|sha|run_id|run_number|event\.number"
    r"|event\.pull_request\.(?:number|head\.(?:ref|sha)))")


def _opt97_global_group(doc: dict[str, Any], job: dict[str, Any],
                        wf_path: str = "") -> tuple[str | None, str | None, str | None]:
    level = "job" if "concurrency" in job else "workflow"
    config = job.get("concurrency") if level == "job" else doc.get("concurrency")
    if isinstance(config, str):
        group, cancel = config, False
    elif isinstance(config, dict):
        group, cancel = config.get("group"), config.get("cancel-in-progress", False)
    else:
        return None, None, None
    if (cancel is not False or not isinstance(group, str) or not group.strip()
            or _OPT97_SCOPED_GROUP.search(group)):
        return None, None, level
    key = group.strip().lower()  # GitHub concurrency groups are case-insensitive.
    if "${{" in key:
        key = f"{wf_path}::{key}"
    return key, group.strip(), level


def _opt97_intervals(wf_path, run, doc):
    matrix_matches = _output_matrix_matches(
        doc, run, _OUTPUT_MATRIX_CURRENT_HEADS.get(wf_path))
    resolved = {id(j): _opt97_job(doc, str(j.get("name", ""))) or matrix_matches.get(id(j))
                for j in run}
    out = []
    for j in run:
        if j.get("conclusion") == "skipped":
            continue
        match = resolved[id(j)]
        group = group_text = None
        ready = _parse_dt(j.get("created_at") or j.get("_run_created_at"))
        if match is not None:
            group, group_text, level = _opt97_global_group(doc, match[1], wf_path)
            if group and level == "workflow" and int(j.get("run_attempt") or 1) == 1:
                ready = _parse_dt(j.get("_run_created_at")) or ready
            needs = match[1].get("needs") or []
            needs = [needs] if isinstance(needs, str) else needs
            ends = []
            for need in needs:
                upstream = [_parse_dt(u.get("completed_at")) for u in run
                            if resolved[id(u)] and resolved[id(u)][0] == need]
                if not upstream or not all(upstream):
                    ends = []
                    break
                ends.append(max(upstream))
            if needs:
                ready = max([*ends, *([ready] if ready else [])]) if ends else None
        out.append({"job": j, "match": match, "ready": ready, "group": group,
                    "group_text": group_text,
                    "labels": tuple(sorted(str(x) for x in j.get("labels") or [] if x)),
                    "start": _parse_dt(j.get("started_at")),
                    "end": _parse_dt(j.get("completed_at"))})
    return out


def _opt97_samples(wf_path, jobs_per_run, doc, unresolved: list | None = None):
    rows = []
    for run in jobs_per_run:
        for iv in _opt97_intervals(wf_path, run, doc):
            if unresolved is not None:
                unresolved[1] += 1
            if iv["match"] is None:
                if unresolved is not None:
                    unresolved[0] += 1
                continue
            created, start, end = iv["ready"], iv["start"], iv["end"]
            if not created or not start or not end or not created <= start < end:
                continue
            rows.append({"workflow": wf_path, "job": iv["job"], "run": run,
                         "node": iv["match"][0], "config": iv["match"][1],
                         "labels": iv["labels"], "group": iv["group"],
                         "group_text": iv["group_text"],
                         "created": created, "start": start, "end": end,
                         "queue": (start - created).total_seconds(),
                         "runtime": (end - start).total_seconds()})
    return rows


def _opt97_competitors(wf_path, run, doc):
    rows = []
    for iv in _opt97_intervals(wf_path, run, doc):
        created = iv["ready"] or iv["start"]
        if created is None:
            continue
        rows.append({"id": iv["job"].get("id"), "labels": iv["labels"],
                     "group": iv["group"], "created": created, "end": iv["end"]})
    return rows


def _opt97_inflight(row, labels, rivals) -> int:
    at = row["created"]
    return sum(1 for r in rivals
               if r["created"] < at and (r["end"] is None or at < r["end"])
               and ((labels and r["labels"] == labels)
                    or (row["group"] and r["group"] == row["group"])))


_OPT97_DENSE_RUN_PAGES = 3
_OPT97_DENSE_JOB_RUNS = 60
_OPT97_DENSE_LOOKBACK = _dt.timedelta(hours=3)


def _opt97_can_share(doc, labels, group, wf_path) -> bool:
    jobs = doc.get("jobs") if isinstance(doc, dict) else None
    if not isinstance(jobs, dict):
        return True
    want = {str(x).lower() for x in labels}
    for job in jobs.values():
        if not isinstance(job, dict):
            continue
        if job.get("uses"):
            return True
        if group and _opt97_global_group(doc, job, wf_path)[0] == group:
            return True
        runs_on = job.get("runs-on")
        runs_on = [runs_on] if isinstance(runs_on, str) else runs_on
        if not isinstance(runs_on, list) or any("${{" in str(x) for x in runs_on):
            return True
        if {str(x).lower() for x in runs_on} == want:  # runs-on is never empty
            return True
    return False


def _opt97_dense_competition(client, repo, labels, group, lo, hi, *, workflow_docs,
                             known_runs, stats, cache):
    stats["populations"] += 1
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    window = (f"{lo.astimezone(_dt.timezone.utc).strftime(fmt)}.."
              f"{hi.astimezone(_dt.timezone.utc).strftime(fmt)}")
    runs = []
    for page in range(1, _OPT97_DENSE_RUN_PAGES + 1):
        endpoint = f"repos/{repo}/actions/runs?created={window}&per_page=100&page={page}"
        if endpoint not in cache:
            stats["run_pages"] += 1
            cache[endpoint] = client.json(endpoint, allow_missing=True)
        body = cache[endpoint]
        batch = body.get("workflow_runs") if isinstance(body, dict) else None
        if not isinstance(batch, list):
            return None, "the run list could not be read"
        runs.extend(r for r in batch if isinstance(r, dict))
        if len(batch) < 100:
            break
    else:
        return None, f"more than {_OPT97_DENSE_RUN_PAGES * 100} runs in the window"
    sharing = []
    for run in runs:
        path = str(run.get("path") or "").split("@")[0]
        if _opt97_can_share(workflow_docs.get(path), labels, group, path):
            sharing.append((path, run))
    if sum(1 for _, run in sharing if str(run.get("id")) not in known_runs) > _OPT97_DENSE_JOB_RUNS:
        return None, f"more than {_OPT97_DENSE_JOB_RUNS} runs could share the runners"
    rivals = []
    for path, run in sharing:
        jobs = known_runs.get(str(run.get("id")))
        if jobs is None:
            endpoint = f"repos/{repo}/actions/runs/{run.get('id')}/jobs?per_page=100"
            if endpoint not in cache:
                stats["job_lists"] += 1
                cache[endpoint] = client.json(endpoint, allow_missing=True)
                record = getattr(client, "record_job_fetch", None)
                if callable(record):
                    record(not isinstance(cache[endpoint], dict))
            body = cache[endpoint]
            jobs = body.get("jobs") if isinstance(body, dict) else None
            if not isinstance(jobs, list):
                return None, "a job list could not be read"
            total = body.get("total_count")
            if isinstance(total, int) and total > len(jobs):
                return None, "a run has more than 100 jobs"
            jobs = [dict(j) for j in jobs if isinstance(j, dict)]
            _stamp_run_context(run, jobs)
        rivals.extend(_opt97_competitors(path, jobs, workflow_docs.get(path) or {}))
    return rivals, None


_OPT97_GITHUB_RUNNER_NAME = re.compile(r"^GitHub Actions(?:\s|$)", re.I)


def _opt97_custom_group_hint(samples, labels) -> str | None:
    lowered = {str(x).strip().lower() for x in labels}
    if not lowered:
        return None
    runner_class = _opt81_runner_class(" ".join(labels))
    if runner_class is not None and runner_class[0].startswith("github-"):
        return None
    groups = {str(row["job"].get("runner_group_name") or "").strip()
              for row in samples}
    names = [str(row["job"].get("runner_name") or "").strip()
             for row in samples]
    group = next(iter(groups), "")
    if (len(groups) != 1 or not group or group.lower() == "github actions"
            or not all(names)
            or any(_OPT97_GITHUB_RUNNER_NAME.match(name) for name in names)):
        return None
    reused = sorted(name for name, n in Counter(names).items()
                    if n > 1 and name.lower() not in lowered | {group.lower()})
    if not reused:
        return None
    return (f"custom runner group `{group}` with persistent runner "
            f"`{reused[0]}` reused across sampled jobs")


def _opt97_hints(samples, labels, runner_inventory):
    hints = []
    if samples[0]["group"]:
        hints.append(f"global concurrency group `{samples[0]['group_text']}`")
    custom_group = _opt97_custom_group_hint(samples, labels)
    if custom_group:
        hints.append(custom_group)
    if runner_inventory is not None:
        for label in labels:
            matches = sum(1 for runner in runner_inventory
                          if label in {str(x.get('name', '')) if isinstance(x, dict) else str(x)
                                       for x in runner.get('labels', [])})
            if matches == 1:
                hints.append(f"label `{label}` has one repo-level runner "
                             "(org runners not visible)")
    for step in samples[0]["config"].get("steps") or []:
        if not isinstance(step, dict):
            continue
        text = str(step.get("uses", "")) + " " + str(step.get("run", ""))
        for token in ("android-emulator-runner", "xcrun simctl", "adb"):
            if re.search(r"(?<![\w-])" + re.escape(token) + r"(?![\w-])", text):
                hints.append(f"device step `{step.get('name') or token}`")
    return list(dict.fromkeys(hints))


def _detect_opt97_single_slot_queue(
    wf_path: str, jobs_per_run: list[list[dict[str, Any]]], start_idx: int,
    wf_doc: dict[str, Any], *, all_jobs_by_wf=None, workflow_docs=None,
    baseline_queue_s: float | None = None, merge_gating_jobs: set[str] | None = None,
    runner_inventory: list[dict[str, Any]] | None = None, notes: list | None = None,
    competition=None,
) -> list[dict[str, Any]]:
    unresolved = [0, 0]
    own = _opt97_samples(wf_path, jobs_per_run, wf_doc, unresolved)
    if unresolved[0] and notes is not None:
        notes.append({"workflow_file": wf_path, "reason": "unresolved jobs",
                      "unresolved": unresolved[0], "jobs": unresolved[1]})
    docs = {**(workflow_docs or {}), wf_path: wf_doc}
    pool = []
    for path, runs in (all_jobs_by_wf or {wf_path: jobs_per_run}).items():
        pool.extend(_opt97_samples(path, runs, docs.get(path, {})))
    populations = {}
    for row in own:
        populations.setdefault((row["job"].get("name", ""), row["labels"]), []).append(row)
    out = []
    for (name, labels), samples in populations.items():
        queues = [r["queue"] for r in samples]
        median, p90 = statistics.median(queues), _percentile(queues, 90)
        if median < 60 or p90 < 300:
            continue  # no queue worth explaining: never noted
        hints = _opt97_hints(samples, labels, runner_inventory)
        if "self-hosted" not in {x.lower() for x in labels} and not hints:
            continue  # hosted pool: an account's job limit explains this; OPT43 keeps it
        note = {"workflow_file": wf_path, "job": name, "labels": list(labels),
                "samples": len(samples)}
        if len(samples) < 15:
            if notes is not None:
                notes.append({**note, "reason": "too few samples"})
            continue
        created = [r["created"] for r in samples]
        rivals, why = (competition(labels, samples[0]["group"],
                                   min(created) - _OPT97_DENSE_LOOKBACK, max(created))
                       if competition is not None else (None, "no competition read"))
        if rivals is None:
            if notes is not None:
                notes.append({**note, "reason": "competition not measured", "detail": why})
            continue
        counts = [_opt97_inflight(row, labels, rivals) for row in samples]
        queue_rho = _opt97_rank_correlation(queues, counts)
        runtime_rho = _opt97_rank_correlation([r["runtime"] for r in samples], counts)
        if queue_rho < .6 or abs(runtime_rho) >= .3:
            continue
        resource = '; '.join(hints) or 'runner label set `' + ', '.join(labels) + '` (slot count unknown)'
        evidence = (f"job `{name}` median queue {median:.0f}s, P90 {p90:.0f}s across {len(samples)} samples; "
                    f"queue/in-flight rank correlation {queue_rho:.2f}, run-time/in-flight {runtime_rho:.2f} "
                    f"(in-flight counted from {len(rivals)} jobs of every run in the window). "
                    f"Likely resource: {resource}. Consistent with a one-at-a-time capacity limit; "
                    "runner utilization was not measured.")
        baseline = baseline_queue_s
        if baseline is None:
            others = [r["queue"] for r in pool
                      if not (r["workflow"] == wf_path and r["job"].get("name", "") == name
                              and r["labels"] == labels)]
            baseline = _percentile(others, 10) if others else None
        gating = merge_gating_jobs is not None and samples[0]["node"] in merge_gating_jobs
        recoverable = []
        for row in samples:
            finishes = [(job, _parse_dt(job.get("completed_at"))) for job in row["run"]
                        if job.get("conclusion") != "skipped"]
            if baseline is None or any(end is None for _, end in finishes):
                recoverable.append(0.0)
                continue
            reduction = max(0.0, row["queue"] - baseline)
            before = max(end.timestamp() for _, end in finishes)
            after = max(end.timestamp() - (reduction if job is row["job"] else 0.0)
                        for job, end in finishes)
            recoverable.append(max(0.0, before - after))
        credited = statistics.median(recoverable) if gating else 0.0
        if baseline is None:
            size_note = "repository baseline unavailable (no other sampled jobs); no wall-clock credit"
        else:
            size_note = (f"median queue above repository baseline ({baseline:.1f}s, P10 of other sampled jobs); "
                         + ('bounded by same-run job finish times including queue; existing floors still apply'
                            if gating else 'merge-gating status not established; no wall-clock credit'))
        f = _new_finding('OPT97', 'MEDIUM', 'Queue Caused by a One-at-a-Time Resource',
                         wf_path, name, evidence, 'single-slot-queue',
                         'opt97--queue-caused-by-a-one-at-a-time-resource', start_idx + len(out) + 1,
                         wc_p50=round(credited, 1), rm=None, size_note=size_note,
                         realization='direct', measured_evidence=_measured_evidence(
                             ['Job', 'Median queue', 'P90 queue', 'Samples', 'Example job'],
                             [[name, f'{median:.0f}s', f'{p90:.0f}s', str(len(samples)),
                               _link(samples[-1]['queue'], str(samples[-1]['job'].get('html_url') or ''))]],
                             evidence))
        f['single_slot_queue'] = {'queue_p50_s': median, 'queue_p90_s': p90,
                                 'baseline_queue_s': baseline, 'samples': len(samples),
                                 'queue_rank_correlation': queue_rho, 'runtime_rank_correlation': runtime_rho,
                                 'inflight_counts': counts, 'competing_jobs_read': len(rivals),
                                 'labels': list(labels), 'hints': hints,
                                 'runner_inventory': 'readable' if runner_inventory is not None else 'unknown'}
        out.append(f)
    return out


def _merge_opt97_findings(findings, new, wf_doc):
    for measured in new:
        related = set()
        for old in list(findings):
            if old.get('pattern') not in {'OPT43', 'OPT44'} or old.get('workflow_file') != measured['workflow_file']:
                continue
            jobs = set(old.get('affected_jobs') or [])
            names = set(measured['affected_jobs'])
            for name in measured['affected_jobs']:
                match = _opt97_job(wf_doc, name)
                if match:
                    names.add(match[0])
            if jobs and jobs <= names:
                findings.remove(old)
                related.add(old['pattern'])
        measured['related_patterns'] = sorted(related)
        findings.append(measured)


def _opt100_failed_step(job: dict[str, Any]) -> dict[str, Any] | None:
    steps = sorted((s for s in job.get("steps") or []
                    if s.get("conclusion") in {"failure", "timed_out"}),
                   key=lambda s: s.get("number", 0))
    return steps[0] if steps else None


def _fetch_job_annotations(client: GhClient, repo: str,
                           job: dict[str, Any]) -> list[str] | None:
    jid = job.get("id")
    if not jid:
        return None
    data = client.json(f"repos/{repo}/check-runs/{jid}/annotations?per_page=50",
                       allow_missing=True)
    if not isinstance(data, list):
        return None
    return [str(a.get("message") or "") for a in data
            if isinstance(a, dict) and a.get("annotation_level") == "failure"]


def _opt100_annotation_class(messages: list[str]) -> str | None:
    from blocking_path import _classify_infra_failure
    return _classify_infra_failure(
        "\n".join("##[error]" + " ".join(m.split()) for m in messages), "")


def _opt100_job_class(job: dict[str, Any], log: str) -> str | None:
    from blocking_path import _classify_infra_failure
    step = _opt100_failed_step(job)
    if step is None:
        return None
    start, end = _parse_dt(step.get("started_at")), _parse_dt(step.get("completed_at"))
    if start is None or end is None:
        return None
    limit = end + _dt.timedelta(seconds=1)
    lines = []
    for line in log.splitlines():
        record = _opt80_log_line(line)
        if record is None:
            continue
        when, body = record
        if start <= when < limit:
            lines.append(body)
            if body.startswith("##[error]Process completed with exit code"):
                break
    return _classify_infra_failure("\n".join(lines), str(step.get("name") or ""))


def _opt100_failure_possible(runs: list[dict[str, Any]]) -> bool:
    return sum(max(0, int(r.get("run_attempt") or 1) - 1)
               + (r.get("conclusion") in {"failure", "timed_out"}) for r in runs) >= 5


def _opt100_gating_names(jobs: list[dict[str, Any]], graph: dict[str, Any],
                         gating: dict[str, Any]) -> set[str]:
    names = set()
    for job in jobs:
        name = str(job.get("name") or "")
        matches = [key for key, node in graph.items()
                   if _opt80_check_names_job(name, key, node)]
        if len(matches) == 1 and matches[0] in gating:
            names.add(name)
    return names


def _collect_opt100(client: GhClient, repo: str, wf_path: str,
                    jobs: list[dict[str, Any]], gating_jobs: set[str] | None,
                    start_idx: int, *, complete_population: bool = True,
                    monthly_volume: int | None = None, sample_denominator: int | None = None,
                    prior_attempt_failures: int = 0, crit: dict[str, Any] | None = None
                    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if not complete_population or prior_attempt_failures:
        return [], {"incomplete_job_population": True, "unreadable_logs": 0}
    from collections import Counter
    failures = Counter(j.get("name") for j in jobs if j.get("conclusion") in {"failure", "timed_out"})
    targets = {j["id"]: j for j in jobs if j.get("id") is not None
               and failures[j.get("name")] >= 5
               and j.get("name") in (gating_jobs or set())
               and j.get("conclusion") in {"failure", "timed_out"}}
    logs: dict[Any, str | None] = {}
    annotations: dict[Any, list[str] | None] = {}
    for jid, j in targets.items():
        if _opt100_failed_step(j) is None:
            annotations[jid] = _fetch_job_annotations(client, repo, j)
        else:
            logs[jid] = _fetch_job_log(client, repo, j)
    return _detect_opt100_infra_faults(wf_path, jobs, logs, gating_jobs, start_idx,
                                      monthly_volume=monthly_volume, sample_denominator=sample_denominator,
                                      crit=crit, annotations=annotations)


def _opt100_workflow_pass(
    client: GhClient, repo: str, wf_path: str, *,
    all_runs: list[dict[str, Any]] | None,
    attempt_samples: list[tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]],
    attempt_errors: int, gate: dict[str, Any] | None, graph: dict[str, Any],
    job_memo: dict[Any, Any], monthly: int | None, crit: dict[str, Any] | None,
    next_id: int,
) -> tuple[list[dict[str, Any]], str | None, int]:
    findings: list[dict[str, Any]] = []
    skip: str | None = None
    errors = 0
    claimed: set[Any] = set()
    if all_runs is not None and gate and _opt100_failure_possible(all_runs):
        kept, errors = _gather_run_jobs(client, repo, all_runs, memo=job_memo)
        jobs: list[dict[str, Any]] = []
        for run, run_jobs in kept:
            _stamp_run_context(run, run_jobs)
            jobs.extend(run_jobs)
        for run, all_jobs, _latest in attempt_samples:
            _stamp_run_context(run, all_jobs)
            jobs.extend(all_jobs)
        new, notes = _collect_opt100(client, repo, wf_path, jobs,
                                     _opt100_gating_names(jobs, graph, gate), next_id,
                                     complete_population=not errors,
                                     monthly_volume=monthly, sample_denominator=len(all_runs),
                                     prior_attempt_failures=attempt_errors, crit=crit)
        if new:
            claimed = {rid for f in new for rid in f["infra_failures"]["retry_run_ids"]}
        elif notes.get("incomplete_job_population"):
            skip = "some job pages were unreadable, so failed jobs could not be counted"
        elif notes.get("undetermined"):
            skip = ("; ".join(notes["undetermined_jobs"])
                    + "; the unread logs could change the verdict")
        findings.extend(new)
        next_id = max(next_id, max((int(f["id"][1:]) for f in new), default=next_id))
    elif all_runs is None or gate is None:
        skip = "all-status jobs or the merge-gating job set could not be read"
    if attempt_samples and all_runs is not None:
        findings.extend(_detect_opt64_rerun_attempt_waste(
            wf_path, [x for x in attempt_samples if _run_id(x[0]) not in claimed],
            monthly, len(all_runs), next_id))
    return findings, skip, errors


def _detect_opt100_infra_faults(
    wf_path: str, jobs: list[dict[str, Any]], logs: dict[Any, str],
    gating_jobs: set[str] | None, start_idx: int, *,
    monthly_volume: int | None = None, sample_denominator: int | None = None,
    crit: dict[str, Any] | None = None,
    annotations: dict[Any, list[str] | None] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    from collections import Counter
    notes: dict[str, Any] = {"unreadable_logs": 0, "gating_unknown": gating_jobs is None,
                             "undetermined": False, "undetermined_jobs": []}
    if not gating_jobs:
        return [], notes
    unique = {j["id"]: j for j in jobs if j.get("id") is not None}
    jobs = list(unique.values())
    out = []
    run_id = lambda j: j.get("_run_id", j.get("run_id"))
    attempt = lambda j: int(j.get("run_attempt") or 1)
    for name in sorted(gating_jobs):
        population = [j for j in jobs if j.get("name") == name]
        failed = [j for j in population if j.get("conclusion") in {"failure", "timed_out"}]
        if len(failed) < 5:
            continue
        classified, unreadable = [], 0
        for j in failed:
            if _opt100_failed_step(j) is None:
                messages = (annotations or {}).get(j["id"])
                if messages is None:
                    unreadable += 1
                else:
                    classified.append((j, _opt100_annotation_class(messages)))
            elif logs.get(j["id"]):
                classified.append((j, _opt100_job_class(j, logs[j["id"]])))
            else:
                unreadable += 1
        notes["unreadable_logs"] += unreadable
        infra = [(j, kind) for j, kind in classified if kind]
        if len(infra) < 5 or len(infra) / len(failed) < .2:
            could = len(infra) + unreadable
            if unreadable and could >= 5 and could / len(failed) >= .2:
                notes["undetermined"] = True
                notes["undetermined_jobs"].append(
                    f"`{name}`: {unreadable} of {len(failed)} failed-job logs unreadable")
            continue
        classes = dict(Counter(kind for _, kind in infra))
        runner_counts = Counter(str(j.get("runner_name")) for j, _ in infra
                                if j.get("runner_name") and "self-hosted" in j.get("labels", []))
        degraded = next((n for n, count in runner_counts.most_common(1)
                         if count >= 5 and count / len(infra) >= .8), None)
        rerun_seconds, delays, claimed = 0.0, [], set()
        for j, _ in infra:
            rid, a = run_id(j), attempt(j)
            if rid is None:
                continue
            same_attempt_failures = [x for x in jobs if run_id(x) == rid and attempt(x) == a
                                     and x.get("conclusion") in {"failure", "timed_out"}]
            prior_successes = {(x.get("name"), x.get("started_at"), x.get("completed_at"))
                               for x in jobs if run_id(x) == rid and attempt(x) <= a
                               and x.get("conclusion") == "success"
                               and x.get("started_at") and x.get("completed_at")}
            ran = {x.get("name") for x in jobs if run_id(x) == rid and attempt(x) == a
                   and x.get("conclusion") not in (None, "skipped") and _job_started(x)}
            retry = [x for x in jobs if run_id(x) == rid and attempt(x) == a + 1
                     and x.get("name") in ran
                     and (x.get("name"), x.get("started_at"), x.get("completed_at"))
                     not in prior_successes]
            if len(same_attempt_failures) != 1 or not retry or (rid, a + 1) in claimed:
                continue
            claimed.add((rid, a + 1))
            rerun_seconds += sum(_job_compute_s(x) for x in retry)
            retry_starts = [_parse_dt(x.get("started_at")) for x in retry]
            retry_starts = [x for x in retry_starts if x is not None]
            end = _parse_dt(j.get("completed_at"))
            if end is not None and retry_starts:
                delays.append(max(0.0, (min(retry_starts) - end).total_seconds()))
        flaky = any(not kind and any(
            x.get("conclusion") == "success" and run_id(x) == run_id(j)
            and attempt(x) > attempt(j) for x in population) for j, kind in classified)
        prompt = ("Investigate the first failing step with sling and recover the workflow's history and intent. "
                  "Evaluate at most 2 attempts with short backoff for classified infrastructure failures only; "
                  "never retry test assertions. Count retries so increases stay visible. "
                  "Preserve every required check and flag policy changes for owner sign-off.")
        if degraded:
            prompt += f" Investigate whether runner `{degraded}` should stop receiving jobs while degraded."
        if flaky:
            prompt += " Same-commit fail-then-pass also occurred without an infra signature; consult OPT48's quarantine recipe."
        scale = monthly_volume / sample_denominator if monthly_volume and sample_denominator else None
        delay = _stats.median(delays) if delays else 0.0
        rate = len(infra) / len(population)
        wc, cap_note = _cap_wall_clock(delay * rate, name,
                                       crit if crit is not None else _critical_path([[j] for j in jobs]))
        monthly_note = (f"monthly scale {scale:.3g} yields {rerun_seconds / 60 * scale:.1f} runner-min/mo. "
                        if scale is not None else "monthly volume unavailable; no monthly credit. ")
        evidence = (f"{len(infra)} of {len(failed)} sampled failed jobs ({len(infra)/len(failed):.0%}) "
                    f"matched first-failed-step infrastructure signatures: "
                    + ", ".join(f"{k}: {v}" for k, v in sorted(classes.items()))
                    + (f"; {unreadable} of {len(failed)} failed-job logs unreadable" if unreadable else "")
                    + f". Sampled subsequent full attempts consumed {rerun_seconds / 60:.1f} runner-minutes; "
                     + monthly_note + prompt)
        title = "Infrastructure Faults Fail the Whole Run"
        f = _new_finding("OPT100", "MEDIUM", title, wf_path, name, evidence,
                         "infra-fault-retries", _catalog_anchor("OPT100", title), start_idx + len(out) + 1,
                         wc_p50=wc, rm=(rerun_seconds / 60 * scale if scale is not None else (0.0 if not rerun_seconds else None)),
                         size_note="Observed subsequent-attempt compute scaled by all-status monthly volume/sample count; raw sample minutes retained separately. Wall-clock remains subject to the existing floors.",
                         measured_evidence=_measured_evidence(
                             ["Class", "Failures", "Sampled job logs"],
                             [[k, str(v), ", ".join(
                                 f"[job]({j['html_url']})" for j, kind in infra
                                 if kind == k and j.get("html_url"))]
                              for k, v in sorted(classes.items())], evidence))
        f["sizing_basis"] = "measured"
        f["agent_prompt"] = prompt
        f["infra_failures"] = {"classes": classes, "failed_jobs": len(failed),
                               "infra_jobs": len(infra), "sampled_jobs": len(population),
                               "unreadable_logs": unreadable,
                               "degraded_runner": degraded, "flakes_observed": flaky,
                               "rerun_delay_p50_s": delay, "retry_attempts": len(claimed),
                               "sampled_rerun_minutes": rerun_seconds / 60, "monthly_scale": scale,
                               "retry_run_ids": sorted({rid for rid, _ in claimed}), "wall_clock_cap_note": cap_note}
        out.append(f)
    return out, notes


def _detect_opt48_failure_rate(
    client: GhClient, repo: str, wf_id: int, wf_path: str,
    long_pole: float, monthly_volume: int | None, start_idx: int,
    created_before: str | None = None,
) -> list[dict[str, Any]]:
    if monthly_volume is None or monthly_volume < 100:
        return []  # catalog: ignore low-volume workflows
    fail_doc = client.json(_status_count_endpoint(repo, wf_id, "failure", created_before))
    succ_doc = client.json(_status_count_endpoint(repo, wf_id, "success", created_before))
    if not isinstance(fail_doc, dict) or not isinstance(succ_doc, dict):
        return []
    fails = fail_doc.get("total_count") or 0
    succs = succ_doc.get("total_count") or 0
    total = fails + succs
    if total < 100:
        return []
    rate = fails / total
    if rate <= 0.15:
        return []
    dashboard = (f"https://github.com/{repo}/actions/metrics/performance"
                 f"?sort=failureRate%2CORDER_BY_DIRECTION_ASC")
    me = _measured_evidence(
        ["Workflow", "Failure rate (30d)", "Verify on the failure-rate dashboard"],
        [[f"`{wf_path}`", f"{rate*100:.1f}% ({fails} failed / {total} terminal runs)",
          f"[GitHub Actions → Metrics → Performance]({dashboard})"]],
        summary=(f"`{wf_path}` failed {rate*100:.1f}% of its runs over 30d "
                 f"({fails} failed / {total} terminal). This is a reliability "
                 f"signal, not a CI-config optimization — the fix is to make the "
                 f"failing tests pass reliably (or, if these are a deliberate "
                 f"policy gate, the failures are the gate working as intended)."),
        note=("Verify the rate on the linked GitHub Actions performance dashboard "
              "(sort/filter to this workflow) — that's where the failure-rate "
              "trend is shown; an individual run link can't establish a rate. "
              "Open a recent failed run from there to find the dominant failing "
              "step, which is the thing to fix."))
    f = _new_finding(
        "OPT48", "MEDIUM", "High Job-Level Failure Rate (>15% over 30d)",
        wf_path, "",
        f"workflow failed {rate*100:.1f}% of runs over 30d "
        f"({fails} failed / {total} terminal runs) — reliability signal, fix the "
        f"failing tests (not a CI-config change)",
        "high-job-level-failure-rate-15-over-30d",
        "opt48--high-job-level-failure-rate--15--over-30d-", start_idx + 1,
        wc_p50=None, rm=None,
        size_note=("reliability signal — no CI-config saving to claim; remedy is "
                   "fixing the failing tests (root-cause specific) or confirming "
                   "a deliberate policy gate"),
        realization="none", measured_evidence=me,
    )
    f["advisory"] = True
    return [f]



_COST_RUNLIST_MAX = 100  # one page of all-status runs for branch/dup grouping
_DEFAULT_BRANCH_PUSH_SAMPLE_MAX = 10
_PUSH_LANE_RARE_PER_30D = 8
_SUCCESS_ONLY_CAVEAT_MIN_RUNS = 10
_SUCCESS_ONLY_CAVEAT_FAILURE_RATE = 0.20
_MIN_TIMED_RUNS = 3  # a per-run compute mean needs ≥3 timed runs to be stable
_OPT107_BATCH_WINDOW_S = 60.0 * 60.0
_OPT107_MIN_BATCHABLE_RUNS = 2
_OPT107_MIN_BATCHABLE_SHARE = 0.25
_RELEASE_LIKE_RE = _re.compile(
    r"(release|deploy|publish|canary|promote|rollout|\bship\b|\bcd\b|gh-?pages|"
    r"\bpages\b|docker|image|registry|upload|artifact|\btag\b|sign|notari[sz]e|"
    r"provenance|goreleaser|npm-?publish|to-?prod|production)", _re.IGNORECASE)
_OPT35_SHARD_AXIS_RE = _re.compile(r"shard|partition|chunk|group[-_]?(index|num)", _re.IGNORECASE)
_FAIL_FAST_FAILURE_CONCLUSIONS = frozenset({"failure", "timed_out"})
_GHA_DEFAULT_JOB_TIMEOUT_S = 360.0 * 60.0
_OPT57_NEAR_DEFAULT_TIMEOUT_S = 0.95 * _GHA_DEFAULT_JOB_TIMEOUT_S
_OPT57_KILL_GRACE_S = 15.0 * 60.0
_OPT57_DEFAULT_KILL_CEILING_S = _GHA_DEFAULT_JOB_TIMEOUT_S + _OPT57_KILL_GRACE_S
_OPT57_TIMEOUT_BUFFER_S = 10.0 * 60.0
_OPT57_TIMEOUT_MULTIPLIER = 1.5
_OPT57_MIN_TIMEOUT_S = 15.0 * 60.0


def _superseded_count(runs: list[dict[str, Any]]) -> int:
    spans: list[tuple[str, str]] = []
    for r in runs:
        start = r.get("run_started_at") or r.get("created_at")
        end = r.get("updated_at")
        if start and end and str(start) <= str(end):
            spans.append((str(start), str(end)))
    spans.sort()
    n = 0
    for i, (_start_i, end_i) in enumerate(spans):
        if any(spans[j][0] < end_i for j in range(i + 1, len(spans))):
            n += 1
    return n


class _RemainderTally:

    __slots__ = ("superseded_n", "remainder_units", "sum_remainder_s",
                 "sum_duration_s", "skipped_missing_ts")

    def __init__(self) -> None:
        self.superseded_n = 0
        self.remainder_units = 0.0
        self.sum_remainder_s = 0.0
        self.sum_duration_s = 0.0
        self.skipped_missing_ts = 0

    def add(self, other: "_RemainderTally") -> None:
        self.superseded_n += other.superseded_n
        self.remainder_units += other.remainder_units
        self.sum_remainder_s += other.sum_remainder_s
        self.sum_duration_s += other.sum_duration_s
        self.skipped_missing_ts += other.skipped_missing_ts

    @property
    def mean_remainder_fraction(self) -> float:
        return (self.remainder_units / self.superseded_n) if self.superseded_n else 0.0


def _superseded_remainder(runs: list[dict[str, Any]]) -> _RemainderTally:
    tally = _RemainderTally()
    spans: list[tuple[str, str]] = []
    for r in runs:
        start = r.get("run_started_at") or r.get("created_at")
        end = r.get("updated_at")
        if start and end and str(start) <= str(end):
            spans.append((str(start), str(end)))
        else:
            tally.skipped_missing_ts += 1
    spans.sort()
    for i, (start_i, end_i) in enumerate(spans):
        later_starts = [spans[j][0] for j in range(i + 1, len(spans)) if spans[j][0] < end_i]
        if not later_starts:
            continue
        tally.superseded_n += 1
        cancel_at = min(later_starts)  # earliest later start < end_i
        dur = _duration_s(start_i, end_i)
        rem = _duration_s(cancel_at, end_i)
        if dur is None or dur <= 0 or rem is None:
            continue  # superseded ⇒ dur > 0; guard against a degenerate parse anyway
        rem = max(0.0, min(rem, dur))  # clamp: remainder can never exceed the run
        tally.remainder_units += rem / dur
        tally.sum_remainder_s += rem
        tally.sum_duration_s += dur
    return tally


def _run_id(run: dict[str, Any]) -> str:
    for key in ("id", "run_id", "databaseId"):
        val = run.get(key)
        if val not in (None, ""):
            return str(val)
    return ""


def _as_positive_int(value: Any) -> int | None:
    try:
        out = int(value)
    except (TypeError, ValueError):
        return None
    return out if out > 0 else None


def _run_attempt_opt(run: dict[str, Any]) -> int | None:
    return _as_positive_int(run.get("run_attempt"))


def _run_attempt(run: dict[str, Any]) -> int:
    return _run_attempt_opt(run) or 1


def _job_run_attempt(job: dict[str, Any]) -> int | None:
    return _as_positive_int(job.get("run_attempt"))


def _rerun_attempt_runs(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [r for r in runs if _run_attempt(r) > 1]


def _attempt_job_key(job: dict[str, Any]) -> str:
    name = str(job.get("name") or "").strip()
    return name


def _job_id(job: dict[str, Any]) -> str:
    for key in ("id", "databaseId"):
        val = job.get(key)
        if val not in (None, ""):
            return str(val)
    return ""


def _job_compute_s(job: dict[str, Any]) -> float:
    d = _duration_s(job.get("started_at"), job.get("completed_at"))
    return d if d is not None and d > 0 else 0.0


_ROUNDING_MIN_MATRIX_LEGS = 3
_ROUNDING_TINY_JOB_MAX_S = 60.0


def _billing_rounding_waste_min(durations_s: list[float]) -> int:
    vals = [float(d) for d in durations_s if isinstance(d, (int, float)) and d > 0]
    if len(vals) < 2:
        return 0
    per_job = sum(math.ceil(d / 60.0) for d in vals)
    consolidated = math.ceil(sum(vals) / 60.0)
    return max(0, int(per_job - consolidated))


_PER_MINUTE_BILLED_LABEL_RE = _re.compile(
    r"^(ubuntu-|windows-|macos-|starsling-)", _re.IGNORECASE)


def _billed_job_runner(job_name: str, crit: dict[str, Any]) -> str | None:
    labels = _resolve_job_runner(
        job_name, crit.get("job_runner") or {}, crit.get("job_p50") or {})
    if not labels or not _PER_MINUTE_BILLED_LABEL_RE.match(labels):
        return None
    return labels


def _occurrence_runner_label(job: dict[str, Any]) -> str | None:
    return _job_runner_label(job) or None


def _tier2_scope_event(
    crit: dict[str, Any],
    *,
    observed_events: set[str] | None = None,
    wf_doc: dict[str, Any] | None = None,
) -> str | None:
    event_scope = str(crit.get("event_scope") or "")
    if not event_scope or event_scope == "all-events":
        return None
    declared = _workflow_declared_events(_wf_on(wf_doc or {})) if wf_doc else set()
    known_events = declared or set(observed_events or ())
    if known_events and known_events <= {event_scope}:
        return None
    return event_scope


def _tier2_monthly_volume_for_scope(
    client: GhClient | None,
    repo: str | None,
    wf_id: int | None,
    crit: dict[str, Any],
    monthly_volume: int | None,
    created_before: str | None = None,
    observed_events: set[str] | None = None,
    wf_doc: dict[str, Any] | None = None,
) -> int | None:
    if _tier2_scope_event(crit, observed_events=observed_events, wf_doc=wf_doc) is None:
        return monthly_volume
    if client is not None and repo and wf_id is not None:
        return _monthly_event_volume(
            client, repo, wf_id, str(crit.get("event_scope") or ""), created_before)
    return monthly_volume


def _detect_opt65_billing_rounding_waste(
    wf_path: str,
    jobs_per_run: list[list[dict[str, Any]]],
    crit: dict[str, Any],
    monthly_volume: int | None,
    start_idx: int,
) -> list[dict[str, Any]]:
    if not monthly_volume or monthly_volume <= 0 or not jobs_per_run:
        return []
    floor = float(crit.get("floor_p50") or 0.0)
    job_p50 = crit.get("job_p50") or {}
    if floor <= 0 or not job_p50:
        return []

    observed_by_base: dict[str, set[str]] = {}
    for run_jobs in jobs_per_run:
        for job in run_jobs:
            name = str(job.get("name") or "").strip()
            if not name:
                continue
            base = _matrix_base_name(name)
            if base == name:
                continue
            observed_by_base.setdefault(base, set()).add(name)

    safe_bases: dict[str, dict[str, Any]] = {}
    for base, names in observed_by_base.items():
        if len(names) < _ROUNDING_MIN_MATRIX_LEGS:
            continue
        p50s = [float(job_p50.get(name) or 0.0) for name in names]
        if any(p <= 0 or p >= floor or p >= _ROUNDING_TINY_JOB_MAX_S for p in p50s):
            continue
        runners = {_billed_job_runner(name, crit) for name in names}
        if None in runners or len(runners) != 1:
            continue
        safe_bases[base] = {"names": names, "runner": next(iter(runners))}
    if not safe_bases:
        return []

    buckets: dict[str, dict[str, Any]] = {
        base: {
            "waste_min": 0,
            "occurrences": 0,
            "rows": [],
            "samples": [],
            "credited_jobs": set(),
            "max_combined_p50_s": 0.0,
            "runner": meta["runner"],
            "unsafe": False,
        }
        for base, meta in safe_bases.items()
    }
    for run_idx, run_jobs in enumerate(jobs_per_run, 1):
        by_name = {str(j.get("name") or "").strip(): j for j in run_jobs}
        for base, meta in safe_bases.items():
            names = meta["names"]
            expected_runner = meta["runner"]
            bucket = buckets[base]
            if bucket["unsafe"]:
                continue
            durations: list[float] = []
            present_names: list[str] = []
            unsafe_run = False
            for name in sorted(names):
                job = by_name.get(name)
                if not job:
                    continue
                dur = _job_compute_s(job)
                if dur > 0:
                    actual_runner = _occurrence_runner_label(job)
                    if dur >= _ROUNDING_TINY_JOB_MAX_S or actual_runner != expected_runner:
                        unsafe_run = True
                        break
                    durations.append(dur)
                    present_names.append(name)
            if unsafe_run:
                bucket["unsafe"] = True
                continue
            if len(durations) < _ROUNDING_MIN_MATRIX_LEGS:
                continue
            combined_p50 = sum(float(job_p50.get(name) or 0.0) for name in present_names)
            if combined_p50 <= 0 or combined_p50 >= floor:
                bucket["unsafe"] = True
                continue
            waste = _billing_rounding_waste_min(durations)
            if waste <= 0:
                continue
            bucket["waste_min"] += waste
            bucket["occurrences"] += 1
            bucket["credited_jobs"].update(present_names)
            bucket["max_combined_p50_s"] = max(
                float(bucket["max_combined_p50_s"]), combined_p50)
            shown = ", ".join(f"{d:.0f}s" for d in durations[:6])
            if len(durations) > 6:
                shown += ", ..."
            bucket["rows"].append([
                f"sample {run_idx}",
                f"{len(durations)} legs",
                f"{shown}",
                f"{waste}",
            ])
            bucket["samples"].append({
                "sample": run_idx,
                "jobs": present_names,
                "durations_s": [round(d, 3) for d in durations],
                "waste_min": waste,
            })

    scale = float(monthly_volume) / float(len(jobs_per_run))
    basis = f"{monthly_volume}/30d ÷ {len(jobs_per_run)} sampled successful run(s)"
    title = "Billing Rounding Waste from Tiny Matrix Legs"
    out: list[dict[str, Any]] = []
    for base, bucket in sorted(buckets.items(),
                              key=lambda kv: (-kv[1]["waste_min"], kv[0])):
        if bucket["unsafe"]:
            continue
        sampled_waste = int(bucket["waste_min"])
        if sampled_waste <= 0:
            continue
        credited_jobs = sorted(str(j) for j in bucket["credited_jobs"] if str(j))
        if len(credited_jobs) < _ROUNDING_MIN_MATRIX_LEGS:
            continue
        combined_p50 = round(float(bucket["max_combined_p50_s"] or 0.0), 1)
        if combined_p50 <= 0 or combined_p50 >= floor:
            continue
        margin = round(floor - combined_p50, 1)
        if margin <= 0:
            continue
        credited = round(sampled_waste * scale, 1)
        if credited <= 0:
            continue
        occurrence_n = int(bucket["occurrences"])
        evidence = (
            f"{occurrence_n} sampled `{base}` matrix run(s) had exact billing-rounding "
            f"waste: sum(ceil(job_seconds/60)) - ceil(sum(job_seconds)/60) = "
            f"{sampled_waste} sampled billable minute(s), scaled to ~{credited:.0f} "
            f"billable min/mo ({basis}). Every credited leg is a tiny same-runner "
            f"matrix leg, and each credited run's combined leg p50 stays below "
            f"the {floor:.0f}s cluster floor.")
        me = _measured_evidence(
            ["Sample", "Rounded legs", "Job durations", "Rounding waste min"],
            bucket["rows"][:6],
            summary=evidence,
            note=("Measured from jobs API started_at/completed_at timestamps with the exact "
                  "per-job billing formula sum(ceil(job_seconds/60)) - "
                  "ceil(sum(job_seconds)/60). This credits billing round-up only: "
                  "job runtime is unchanged, wall_clock_p50_s is 0, and the detector "
                  "emits only when observed occurrences are tiny, same-runner, and "
                  "their combined credited leg p50 is strictly below the workflow "
                  "cluster floor."))
        f = _new_finding(
            "OPT65", "LOW", title, wf_path, base, evidence,
            "billing-rounding-waste-from-tiny-matrix-legs",
            _catalog_anchor("OPT65", title), start_idx + len(out) + 1,
            wc_p50=0.0, rm=credited,
            size_note=("billing-rounding only — consolidating these billable minutes "
                       "does not reduce job runtime; only tiny same-runner matrix legs "
                       "whose combined p50 stays below the cluster floor are credited."),
            realization="none", measured_evidence=me)
        f["affected_jobs"] = credited_jobs
        f["sizing_basis"] = "measured"
        f["measured_signal"] = (
            "exact billing rounding delta "
            "sum(ceil(job_seconds/60))-ceil(sum(job_seconds)/60) "
            f"for matrix base `{base}` ({sampled_waste} sampled billable min; "
            f"scale {scale:.3g})")
        f["rounding_waste"] = {
            "kind": "opt65_billing_rounding",
            "matrix_base": base,
            "credited_jobs": credited_jobs,
            "sampled_waste_min": sampled_waste,
            "sampled_successful_run_count": len(jobs_per_run),
            "monthly_volume": monthly_volume,
            "scale": round(scale, 6),
            "runner_min_saving": credited,
            "max_combined_leg_p50_s": combined_p50,
            "runner_label": bucket["runner"],
            "samples": bucket["samples"],
        }
        f["tier2_neutrality"] = {
            "proof": "below_cluster_floor",
            "margin_s": margin,
            "ref": (f"per_workflow_timing[wf]: matrix base `{base}` combined "
                    f"credited leg p50 {combined_p50:.1f}s below floor_p50 {floor:.1f}s"),
        }
        f["guardrail"] = (
            "Do not merge or serialize any matrix leg that can sit on the merge gate. "
            "Apply only to off-spine tiny legs, or restructure setup/runner allocation "
            "without adding a serial `needs:` stage or lowering parallelism for the "
            "gating matrix.")
        out.append(f)
    return out



_CONSOLIDATION_MIN_JOBS = 3
_CONSOLIDATION_MIN_SETUP_SHARE = 0.5
_CONSOLIDATION_MIN_SETUP_P50_S = 10.0
_CONSOLIDATION_SUBSTANTIVE_STEP_RE = _re.compile(
    r"^([\w.-]+/[\w.-]+"
    r"|(npm|pnpm|yarn|bun) (ci|install|i)\b"
    r"|(pip3?|pipenv|poetry|uv) (install|sync)\b"
    r"|uv pip install\b|python3? -m pip install\b"
    r"|bundle install\b|composer install\b|mix deps\.get\b"
    r"|go mod download\b|cargo fetch\b|mvn dependency:"
    r"|docker (login|pull|compose up)\b)",
    _re.IGNORECASE,
)
_ACTION_REF_RE = _re.compile(r"^[\w.-]+/[\w.-]+$")


def _setup_step_identity(name: str) -> str:
    s = " ".join(str(name or "").split()).casefold()
    if s.startswith("run "):
        s = s[4:]
    kept = []
    for tok in s.split(" "):
        if tok.startswith("-"):
            if "=" in tok:
                kept.append(tok)
            continue
        if "@" in tok:
            head, _, ref = tok.partition("@")
            if _ACTION_REF_RE.match(head) and not ref.startswith("sha256:"):
                tok = head
        kept.append(tok)
    return " ".join(kept).strip()


def _leading_setup_prefix(
    job: dict[str, Any],
) -> tuple[tuple[str, ...], tuple[str, ...], float] | None:
    raw = [s for s in (job.get("steps") or []) if isinstance(s, dict)]
    if not raw:
        return None
    total = 0.0
    sig: list[str] = []
    shown: list[str] = []
    for step in raw:
        name = str(step.get("name", "") or "")
        if _classify_step(name) != "setup":
            break
        sig.append(_setup_step_identity(name))
        span, why = _step_span_verdict(step, job)
        if span is None and why != _SPAN_UNPARSEABLE:
            continue
        shown.append(" ".join(name.split()))
        d = (span[1] - span[0]).total_seconds() if span else None
        if d is not None and d > 0:
            total += d
    if total <= 0 or not any(sig):
        return None
    return (tuple(sig), tuple(shown), total)


def _consolidation_yaml_key(job_name: str, wf_doc: dict[str, Any]) -> str | None:
    jobs = wf_doc.get("jobs") if isinstance(wf_doc, dict) else None
    if not isinstance(jobs, dict):
        return None
    hits = [str(key) for key, spec in jobs.items()
            if str((spec if isinstance(spec, dict) else {}).get("name")
                   or key).strip() == job_name]
    return hits[0] if len(hits) == 1 else None


_PARALLEL_STEPS_WITHHELD_DOC_KEY = "parallel_steps_withheld_candidates"
_DOMINANT_STEP_OVERLAP_GATE = "dominant_step_runs_inside_a_parallel_group"


def _steps_overlap_in_yaml(wf_doc: dict[str, Any] | None, job_name: str,
                           step_names: "list[str] | tuple[str, ...]") -> bool:
    jobs = wf_doc.get("jobs") if isinstance(wf_doc, dict) else None
    if not isinstance(jobs, dict):
        return False
    overlapping = {str(k) for k, spec in jobs.items()
                   if any(lf.background for lf in job_walk(spec).leaves)}
    if not overlapping:
        return False
    key = _consolidation_yaml_key(job_name, wf_doc)
    if key is None:
        base = re.sub(r"\s*\(.*\)\s*$", "", job_name).strip()
        key = _consolidation_yaml_key(base, wf_doc) if base != job_name else None
    if key is None:
        return True
    if key not in overlapping:
        return False
    seq: set[str] = set()
    over: set[str] = set()
    for lf in job_walk(jobs.get(key)).leaves:
        d = _opt79_yaml_step_display(lf.step)
        if d:
            (over if lf.background else seq).add(d)
    return any(n in over or n not in seq for n in step_names)


def _consolidation_group_is_independent(keys: list[str],
                                        wf_doc: dict[str, Any]) -> str | None:
    jobs = wf_doc.get("jobs") if isinstance(wf_doc, dict) else None
    if not isinstance(jobs, dict):
        return "no_yaml_jobs"
    wanted = set(keys)

    def _parents(key: str) -> list[str] | None:
        spec = jobs.get(key)
        needs = (spec if isinstance(spec, dict) else {}).get("needs") or []
        if isinstance(needs, str):
            needs = [needs]
        out = [str(n) for n in needs]
        if any(n not in jobs for n in out):
            return None                      # dangling — undecidable, fail closed
        return out

    memo: dict[str, set[str]] = {}

    def _ancestors(key: str, seen: frozenset[str]) -> set[str] | None:
        if key in memo:
            return memo[key]
        if key in seen:
            return None                      # cycle — undecidable, fail closed
        parents = _parents(key)
        if parents is None:
            return None
        out: set[str] = set()
        for parent in parents:
            out.add(parent)
            up = _ancestors(parent, seen | {key})
            if up is None:
                return None
            out |= up
        memo[key] = out
        return out

    for key in keys:
        anc = _ancestors(key, frozenset())
        if anc is None:
            return "needs_graph_undecidable"
        if anc & (wanted - {key}):
            return "member_needs_member"
    for key in jobs:
        if key in wanted:
            continue
        anc = _ancestors(str(key), frozenset())
        if anc is None:
            return "needs_graph_undecidable"
        if anc & wanted:
            return "downstream_job_needs_a_member"
    return None


def _consolidation_yaml_setup_fingerprint(
    key: str, wf_doc: dict[str, Any],
) -> tuple[tuple[str, str, str, tuple[tuple[str, str], ...]], ...] | None:
    jobs = wf_doc.get("jobs") if isinstance(wf_doc, dict) else None
    spec = jobs.get(key) if isinstance(jobs, dict) else None
    steps = job_walk(spec).steps()
    if not steps:
        return None
    defaults = (spec.get("defaults") if isinstance(spec.get("defaults"), dict) else {}) or {}
    drun = defaults.get("run") if isinstance(defaults.get("run"), dict) else {}
    job_wd = " ".join(str((drun or {}).get("working-directory") or "").split())
    out: list[tuple[str, str, str, tuple[tuple[str, str], ...]]] = []
    for step in steps:
        if not isinstance(step, dict):
            break
        uses = str(step.get("uses") or "").strip()
        run = str(step.get("run") or "")
        if step.get("name"):
            display = str(step["name"])
        elif uses:
            display = f"Run {uses}"
        elif run.strip():
            display = "Run " + run.strip().splitlines()[0]
        else:
            break
        if _classify_step(display) != "setup":
            break
        wd = " ".join(str(step.get("working-directory") or job_wd).split())
        with_in = step.get("with") if isinstance(step.get("with"), dict) else {}
        out.append((
            _setup_step_identity(display),
            wd,
            " ".join(run.split()),
            tuple(sorted((str(k), " ".join(str(v).split()))
                         for k, v in (with_in or {}).items())),
        ))
    return tuple(out) if out else None


def _supersede_opt65_with_opt77(
    findings: list[dict[str, Any]],
    disclosure: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    claimed: dict[str, list[dict[str, Any]]] = {}
    for f in findings:
        if str(f.get("pattern") or "") != "OPT77":
            continue
        claimed.setdefault(str(f.get("workflow_file") or ""), []).append(f)
    if not claimed:
        return findings
    kept: list[dict[str, Any]] = []
    for f in findings:
        if str(f.get("pattern") or "") == "OPT65":
            wf = str(f.get("workflow_file") or "")
            jobs = {str(j) for j in (f.get("affected_jobs") or []) if str(j)}
            overlapping = [o for o in claimed.get(wf, [])
                           if jobs & {str(j) for j in (o.get("affected_jobs") or [])}]
            if jobs and overlapping:
                covered: set[str] = set()
                for o in overlapping:
                    covered |= {str(j) for j in (o.get("affected_jobs") or [])}
                if disclosure is not None:
                    disclosure.append({
                        "id": f.get("id"),
                        "pattern": "OPT65",
                        "workflow_file": wf,
                        "affected_jobs": sorted(jobs),
                        "superseded_by": [o.get("id") for o in overlapping],
                        "unreported_jobs": sorted(jobs - covered),
                        "reason": (
                            "OPT77 already reports consolidating these jobs; one "
                            "edit must render as one lever. This finding's billing "
                            "round-up minutes are real and go unreported, which "
                            "makes the total a slight UNDER-statement."),
                    })
                logger.debug(
                    "OPT65 %s %s superseded by OPT77 %s; %d job(s) outside the "
                    "overlap go unreported", wf, f.get("id"),
                    [o.get("id") for o in overlapping], len(jobs - covered))
                continue
        kept.append(f)
    return kept


_OPT77_WITHHELD_DOC_KEY = "opt77_withheld_candidates"
_OPT77_VERDICT_GATES = frozenset({
    "prefix_has_no_recognizable_shared_work",
    "member_needs_member",
    "downstream_job_needs_a_member",
    "yaml_setup_steps_differ_across_the_group",
    "setup_prefix_below_absolute_floor",
    "projected_consolidated_job_is_not_below_the_tallest_remaining_job",
    "neutrality_margin_not_positive",
    "credited_runner_minutes_round_to_zero",
})


def _detect_opt77_repeated_setup_across_small_jobs(
    wf_path: str,
    jobs_per_run: list[list[dict[str, Any]]],
    crit: dict[str, Any],
    wf_doc: dict[str, Any] | None,
    monthly_volume: int | None,
    start_idx: int,
    withheld: dict[str, int] | None = None,
    withheld_candidates: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    def _no(gate: str, **ctx: Any) -> None:
        if withheld is not None:
            withheld[gate] = withheld.get(gate, 0) + 1
        logger.debug("OPT77 %s: withheld by %s%s", wf_path, gate,
                     (" " + " ".join(f"{k}={v!r}" for k, v in ctx.items())) if ctx else "")

    def _drop_group(group_id: str, names: list[str], gate: str,
                    row: "dict[str, Any] | None" = None, **ctx: Any) -> None:
        _no(gate, group=group_id, **ctx)
        if withheld_candidates is not None and gate not in _OPT77_VERDICT_GATES:
            withheld_candidates.append({"workflow_file": wf_path, "group": group_id,
                                        "jobs": list(names), "gate": gate,
                                        **(row or {})})

    if not monthly_volume or monthly_volume <= 0 or not jobs_per_run:
        _no("no_monthly_volume_or_no_sampled_runs", monthly_volume=monthly_volume,
            sampled_runs=len(jobs_per_run))
        return []
    job_p50 = crit.get("job_p50") or {}
    doc = wf_doc if isinstance(wf_doc, dict) else {}
    if not job_p50:
        _no("no_job_p50")
        return []
    if not isinstance(doc.get("jobs"), dict):
        _no("workflow_yaml_unparsed")
        return []

    per_run: list[dict[str, tuple[float, float]]] = []
    present_per_run: list[set[str]] = []
    observed_runner: dict[str, set[str]] = {}
    observed_setup_sig: dict[str, set[tuple[str, ...]]] = {}
    observed_setup_paid: dict[str, set[str]] = {}
    collided: set[str] = set()
    for run_jobs in jobs_per_run:
        seen_in_run: set[str] = set()
        for job in run_jobs:
            nm = str(job.get("name") or "").strip()
            if nm in seen_in_run:
                collided.add(nm)
            seen_in_run.add(nm)

    if collided:
        _no("job_name_is_not_one_job", names=sorted(collided))

    for run_jobs in jobs_per_run:
        split: dict[str, tuple[float, float]] = {}
        present: set[str] = set()
        for job in run_jobs:
            name = str(job.get("name") or "").strip()
            if name:
                present.add(name)
            if not name or name in collided:
                continue
            dur = _job_compute_s(job)
            prefix = _leading_setup_prefix(job)
            if dur <= 0 or prefix is None:
                continue
            sig, shown, setup = prefix
            if setup <= 0 or setup > dur:
                continue
            split[name] = (setup, dur - setup)
            observed_runner.setdefault(name, set()).add(
                _occurrence_runner_label(job) or "")
            observed_setup_sig.setdefault(name, set()).add(sig)
            observed_setup_paid.setdefault(name, set()).update(
                _setup_step_identity(n) for n in shown)
        per_run.append(split)
        present_per_run.append(present)

    candidates: dict[str, dict[str, Any]] = {}
    for name, seen_runners in sorted(observed_runner.items()):
        setups = [s[name][0] for s in per_run if name in s]
        useful = [s[name][1] for s in per_run if name in s]
        if not setups:
            _no("job_no_measured_setup", job=name)
            continue
        p50 = float(job_p50.get(name) or 0.0)
        if p50 <= 0:
            _no("job_no_strict_p50", job=name)
            continue
        key = _consolidation_yaml_key(name, doc)
        if not key:
            _no("job_name_resolves_to_no_single_yaml_job", job=name)
            continue
        sigs = observed_setup_sig.get(name) or set()
        if len(sigs) != 1:
            _no("setup_prefix_unstable_across_runs", job=name,
                signatures=len(sigs))
            continue
        setup_sig = next(iter(sigs))
        if not setup_sig or not any(setup_sig):
            _no("setup_prefix_empty", job=name)
            continue
        declared = _billed_job_runner(name, crit)
        if not declared or seen_runners != {declared}:
            _no("runner_label_not_one_known_billed_label", job=name,
                declared=declared, observed=sorted(seen_runners))
            continue
        setup_p50 = float(_stats.median(setups))
        useful_p50 = float(_stats.median(useful))
        if setup_p50 <= 0:
            _no("job_setup_p50_not_positive", job=name)
            continue
        if setup_p50 < _CONSOLIDATION_MIN_SETUP_SHARE * (setup_p50 + useful_p50):
            _no("setup_does_not_dominate_useful_work", job=name,
                setup_p50=round(setup_p50, 1), useful_p50=round(useful_p50, 1))
            continue
        candidates[name] = {"key": key, "runner": declared, "setup_sig": setup_sig,
                            "setup_paid": observed_setup_paid.get(name, set()),
                            "setup_p50": setup_p50, "useful_p50": useful_p50}

    by_group: dict[tuple[str, tuple[str, ...]], list[str]] = {}
    for name, meta in candidates.items():
        by_group.setdefault(
            (str(meta["runner"]), tuple(meta["setup_sig"])), []).append(name)

    scale = float(monthly_volume) / float(len(jobs_per_run))
    basis = f"{monthly_volume}/30d ÷ {len(jobs_per_run)} sampled successful run(s)"
    title = "Repeated Fixed Setup Across Independent Small Jobs"
    out: list[dict[str, Any]] = []
    for (runner, setup_sig), names in sorted(by_group.items()):
        names = sorted(names)
        n_jobs = len(names)
        group_id = f"{runner}/{'+'.join(names)}"
        if n_jobs < _CONSOLIDATION_MIN_JOBS:
            _no("fewer_than_min_jobs_share_the_prefix", group=group_id, n_jobs=n_jobs)
            continue
        if not any(_CONSOLIDATION_SUBSTANTIVE_STEP_RE.match(i) for i in setup_sig):
            _drop_group(group_id, names, "prefix_has_no_recognizable_shared_work",
                        prefix=list(setup_sig))
            continue
        gate = _consolidation_group_is_independent(
            [str(candidates[n]["key"]) for n in names], doc)
        if gate is not None:
            _drop_group(group_id, names, gate)
            continue
        fingerprints = {n: _consolidation_yaml_setup_fingerprint(
            str(candidates[n]["key"]), doc) for n in names}
        resolved = {n: fp for n, fp in fingerprints.items() if fp is not None}
        if len({fp for fp in resolved.values()}) > 1:
            _drop_group(group_id, names, "yaml_setup_steps_differ_across_the_group")
            continue
        if len(resolved) < n_jobs:
            logger.debug("OPT77 %s: group %s has %d/%d members whose YAML steps "
                         "could be resolved; the input comparison covers only those",
                         wf_path, group_id, len(resolved), n_jobs)
        setup_p50 = min(float(candidates[n]["setup_p50"]) for n in names)
        if setup_p50 < _CONSOLIDATION_MIN_SETUP_P50_S:
            _drop_group(group_id, names, "setup_prefix_below_absolute_floor",
                        setup_p50=round(setup_p50, 1),
                        floor=_CONSOLIDATION_MIN_SETUP_P50_S)
            continue
        projected = round(max(float(candidates[n]["setup_p50"]) for n in names)
                          + max(float(candidates[n]["useful_p50"]) for n in names), 1)
        member_names = set(names)
        group_runs = [i for i, split in enumerate(per_run)
                      if all(name in split for name in names)]
        occurrences = len(group_runs)
        if occurrences <= 0:
            _drop_group(group_id, names, "group_never_ran_complete_in_one_sampled_run")
            continue
        observed_any: set[str] = set()
        for present in present_per_run:
            observed_any |= present
        declared_keys = {str(k) for k in (doc.get("jobs") or {})}
        member_keys = {str(candidates[n]["key"]) for n in names}
        declared_stamp = sorted(declared_keys)
        eligible: list[tuple[float, str]] = []
        excluded: dict[str, str] = {}
        for k, v in job_p50.items():
            nm = str(k)
            p50v = float(v or 0.0)
            if nm in member_names:
                continue
            if p50v <= 0:
                excluded[nm] = "no_strict_p50"
                continue
            if nm in observed_any:
                hits = sum(1 for i in group_runs if nm in present_per_run[i])
                if hits * 2 <= occurrences:
                    excluded[nm] = (f"ran in {hits}/{occurrences} of the runs where "
                                    "the whole group ran")
                    continue
            eligible.append((p50v, nm))
        whole_workflow_group = False
        gate_today: float | None = None
        tallest_job: str | None = None
        tallest_p50: float | None = None
        if not eligible:
            whole_workflow = (bool(declared_keys) and declared_keys <= member_keys
                              and len(member_keys) == len(names))
            if whole_workflow and not excluded and not (observed_any - member_names):
                measured = [float(job_p50.get(n) or 0.0) for n in names]
                gate_today = round(max(measured), 1)
                if projected > gate_today:
                    _drop_group(
                        group_id, names,
                        "collapsing_the_whole_workflow_would_lengthen_the_merge_gate",
                        projected=projected, gate_today=gate_today,
                        row={"gate_today_p50_s": gate_today,
                             "projected_consolidated_p50_s": projected})
                    continue
                whole_workflow_group = True
                margin = round(gate_today - projected, 1)
            elif whole_workflow:
                _drop_group(group_id, names,
                            "a_job_the_workflow_file_does_not_declare_ran_with_the_group",
                            excluded=excluded,
                            undeclared=sorted(observed_any - member_names))
                continue
            else:
                _drop_group(group_id, names,
                            "no_job_outside_the_group_runs_often_enough_to_measure_against",
                            excluded=excluded,
                            row={"declared_outside":
                                 sorted(declared_keys - member_keys)})
                continue
        else:
            tallest_p50, tallest_job = max(eligible)
            if projected <= 0 or projected >= tallest_p50:
                _drop_group(group_id, names,
                            "projected_consolidated_job_is_not_below_the_tallest_remaining_job",
                            projected=projected,
                            tallest=tallest_job, tallest_p50=round(tallest_p50, 1))
                continue
            margin = round(tallest_p50 - projected, 1)
            if margin <= 0:
                _drop_group(group_id, names, "neutrality_margin_not_positive")
                continue
        comparison_p50 = gate_today if whole_workflow_group else tallest_p50
        removed = n_jobs - 1
        sampled_saved_s = occurrences * removed * setup_p50
        credited = round(sampled_saved_s / 60.0 * scale, 1)
        if credited <= 0:
            _drop_group(group_id, names, "credited_runner_minutes_round_to_zero")
            continue
        rows = [[name,
                 f"{candidates[name]['setup_p50']:.0f}s",
                 f"{candidates[name]['useful_p50']:.0f}s",
                 f"{float(job_p50.get(name) or 0.0):.0f}s"]
                for name in names]
        paid = set().union(*(candidates[n]["setup_paid"] for n in names))
        shown_sig = [i for i in setup_sig if i in paid] or list(setup_sig)
        prefix_render = (" → ".join(shown_sig[:4])
                         + ("…" if len(shown_sig) > 4 else ""))
        max_useful = max(float(candidates[n]["useful_p50"]) for n in names)
        evidence = (
            f"{n_jobs} independent same-runner (`{runner}`) jobs each re-pay the same "
            f"measured setup prefix ({len(shown_sig)} step(s): {prefix_render}) "
            f"before at most {max_useful:.0f}s of useful work; the smallest "
            f"measured setup p50 across them is {setup_p50:.0f}s. Consolidating them "
            f"into one job removes {removed} setup payment(s) per run — "
            f"{sampled_saved_s / 60.0:.1f} runner-min across {occurrences} sampled "
            f"run(s), ~{credited:.0f} runner-min/mo ({basis}). The consolidated job "
            f"projects to {projected:.0f}s (setup + the slowest task, run "
            + (f"concurrently), against the {comparison_p50:.0f}s the group's "
               f"slowest member takes today — every job this workflow declares "
               f"is in the group, so the group sets the pull-request wait "
               f"itself, and consolidating it does not lengthen that wait."
               if whole_workflow_group else
               f"concurrently), {margin:.0f}s below the {comparison_p50:.0f}s "
               f"`{tallest_job}` job, which becomes this workflow's longest job "
               f"afterwards."))
        me = _measured_evidence(
            ["Job", "Setup p50", "Useful work p50", "Job p50"],
            rows[:8],
            summary=evidence,
            note=("Setup is measured from the jobs API steps[] timestamps: the leading "
                  "run of steps classified as setup (the implicit `Set up job`, "
                  "checkout, setup-* actions, dependency installs). The saving is "
                  "(N-1) x the SMALLEST setup p50 in the group — removed setup "
                  "runtime, not billing round-up — and no job runtime on the merge "
                  "gate changes, so wall_clock_p50_s is 0. "
                  f"GUARDRAIL: consolidate exactly these jobs — {', '.join(names)} — "
                  "into one job, and run their tasks CONCURRENTLY inside it. Run "
                  "sequentially the consolidated job costs setup + the SUM of the "
                  "tasks instead of setup + the slowest, which can push it past the "
                  "merge gate and make this change wall-clock-negative. Consolidating "
                  "also RENAMES the checks: if any of these jobs is a required status "
                  "check, update branch protection to require the consolidated check, "
                  "or the work silently stops gating merges. Before removing a job "
                  "key, check whether any OTHER job in the workflow lists it in "
                  "`needs:` — a dangling `needs:` reference makes the whole workflow "
                  f"fail to start. And weigh the cost this trades away: these "
                  f"{n_jobs} checks are {n_jobs} independently-red, independently "
                  "re-runnable units; one consolidated job is one red check that "
                  "re-runs everything. Finally, this grouping is derived from the "
                  "steps' names plus whatever the workflow file could be read for "
                  "(working directory, command body, action inputs); confirm the "
                  "grouped jobs' toolchains really are interchangeable before "
                  "merging them — two jobs can run the same-named step against "
                  "different runtimes."))
        f = _new_finding(
            "OPT77", "MEDIUM", title, wf_path, "", evidence,
            "repeated-fixed-setup-across-independent-small-jobs",
            _catalog_anchor("OPT77", title), start_idx + len(out) + 1,
            wc_p50=0.0, rm=credited,
            size_note=(
                "runner-minutes only — this removes repeated setup payments, not "
                "job runtime on the merge gate. The projected consolidated duration "
                f"({projected:.0f}s) assumes the {n_jobs} tasks run CONCURRENTLY "
                "inside the consolidated job; run sequentially it would instead cost "
                "setup + the SUM of the tasks, so the recipe requires intra-job "
                "concurrency. Consolidating N checks into one also collapses N "
                "independently-red, independently-re-runnable checks into one."),
            realization="none", measured_evidence=me)
        f["affected_jobs"] = names
        f["sizing_basis"] = "measured"
        f["measured_signal"] = (
            f"(N-1) x setup_p50 removed setup payments for {n_jobs} independent "
            f"`{runner}` jobs ({removed} x {setup_p50:.0f}s per run over "
            f"{occurrences} sampled run(s); scale {scale:.3g})")
        f["setup_consolidation"] = {
            "kind": "opt77_repeated_setup",
            "credited_jobs": names,
            "credited_job_keys": [str(candidates[n]["key"]) for n in names],
            "runner_label": runner,
            "shared_setup_steps": list(setup_sig),
            "removed_setup_payments": removed,
            "setup_p50_s": round(setup_p50, 1),
            "per_job": {n: {"setup_p50_s": round(float(candidates[n]["setup_p50"]), 1),
                            "useful_work_p50_s": round(float(candidates[n]["useful_p50"]), 1),
                            "setup_steps": list(candidates[n]["setup_sig"])}
                        for n in names},
            "projected_consolidated_p50_s": projected,
            **({"group_is_the_whole_workflow": True,
                "workflow_declared_job_keys": declared_stamp,
                "gate_today_p50_s": gate_today,
                "remaining_tallest_job": None,
                "remaining_tallest_p50_s": None}
               if whole_workflow_group else
               {"group_is_the_whole_workflow": False,
                "workflow_declared_job_keys": declared_stamp,
                "gate_today_p50_s": None,
                "remaining_tallest_job": tallest_job,
                "remaining_tallest_p50_s": round(float(tallest_p50 or 0.0), 1)}),
            "remaining_eligible_jobs": sorted(nm for _p, nm in eligible),
            "remaining_excluded_jobs": dict(sorted(excluded.items())),
            "occurrences": occurrences,
            "sampled_saved_s": round(sampled_saved_s, 3),
            "sampled_successful_run_count": len(jobs_per_run),
            "monthly_volume": monthly_volume,
            "scale": round(scale, 6),
            "runner_min_saving": credited,
        }
        f["tier2_neutrality"] = {
            "proof": "below_cluster_floor",
            "margin_s": margin,
            "ref": (
                (f"per_workflow_timing[wf]: projected consolidated job "
                 f"{projected:.1f}s against the {comparison_p50:.1f}s gate the "
                 f"group sets today (its slowest member's measured job_p50); "
                 f"the group is every job the workflow declares, so no "
                 f"non-credited job exists to compare against and the merge "
                 f"gate moves by {margin:.1f}s")
                if whole_workflow_group else
                (f"per_workflow_timing[wf]: projected consolidated job "
                 f"{projected:.1f}s, {margin:.1f}s below the tallest "
                 f"NON-credited job `{tallest_job}` at {comparison_p50:.1f}s "
                 f"(job_p50 minus the credited group)")),
        }
        f["guardrail"] = (
            "Consolidating checks RENAMES them. If any of these jobs is a required "
            "status check, update branch protection to require the consolidated "
            "check — otherwise the work silently stops gating merges. If the "
            "consolidation introduces a `needs:` edge, the dependent must run with "
            "always() (not !cancelled(), which a cancelled run skips) and fail explicitly, because a job skipped "
            "because its dependency failed reports as skipped, not failed. Never "
            "consolidate a job that can sit on the merge gate, never reduce what CI "
            "verifies, and run the collapsed tasks concurrently inside the new job.")
        out.append(f)
    return out




_OPT80_TAIL_P95_MULTIPLE = 3.0
_OPT80_TAIL_P95_ABS_S = 30.0
_OPT80_MIN_TAIL_RUNS = 2
_OPT80_MIN_PROVEN_TAIL_RUNS = 2
_OPT80_MIN_GAP_S = 20.0
_OPT80_MIN_SAMPLED_OCCURRENCES = 6
_OPT80_LOG_PROBE_MAX = 4

_OPT80_PROGRESS_RE = _re.compile(
    r"(Fetching the repository"
    r"|remote:\s*(Enumerating|Counting|Compressing)\s+objects"
    r"|Receiving objects:\s*\d+%)",
    _re.I)
_OPT80_RECEIVING_RE = _re.compile(
    r"Receiving objects:\s*(\d+)%(?:\s*\((\d+/\d+)\))?", _re.I)
_OPT80_LOG_LINE_RE = _re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d+)?(Z|[+-]\d{2}:\d{2})?\s+(.*)$")
_OPT80_CR_SPLIT_RE = _re.compile(r"[\r\x08]+")
_OPT80_MAX_UNTIMESTAMPED_FRACTION = 0.05
_OPT80_CREDENTIAL_RE = _re.compile(
    r"(gh[pousr]_[A-Za-z0-9]{16,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|x-access-token:[^\s@]+"
    r"|://[^\s/@:]+:[^\s/@]+@)")
_OPT80_RETRY_ENV_KEYS = ("GIT_HTTP_LOW_SPEED_LIMIT", "GIT_HTTP_LOW_SPEED_TIME")
_OPT80_RETRY_WRAPPER_RE = _re.compile(
    r"(nick-fields/retry|Wandalen/wretry|retry[-_]?action)", _re.I)
_OPT80_LOW_SPEED_ENV_RE = _re.compile(
    r"GIT_HTTP_LOW_SPEED_(LIMIT|TIME)\s*:", _re.I)
_OPT80_GIT_CONFIG_RE = _re.compile(
    r"^[ \t]*(?:[^\n#'\"]*?(?:&&|\|\||;|run:)[ \t]*)?(?:sudo[ \t]+)?"
    r"git[ \t]+config\b(?![^\n]*--(?:unset|unset-all|get|get-all|list))"
    r"[^\n]*http\.lowspeed(?:limit|time)", _re.I | _re.M)
_OPT80_LOCAL_USES_RE = _re.compile(r"['\"]?uses['\"]?:\s*['\"]?((?:\./|\$/)[^\s'\"#]+)")
_LOCAL_USES_PREFIXES = ("./", "$/")
_OPT80_CHECKOUT_USES_RE = _re.compile(r"^actions/checkout(@|$)", _re.I)


def _opt80_aware(value: "_dt.datetime | None") -> "_dt.datetime | None":
    if not isinstance(value, _dt.datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=_dt.timezone.utc)
    return value


def _opt80_log_line(line: str) -> "tuple[_dt.datetime, str] | None":
    m = _OPT80_LOG_LINE_RE.match(line)
    if not m:
        return None
    frac = (m.group(2) or "")[:7]          # "." + up to 6 digits
    ts = _parse_dt(m.group(1) + frac + (m.group(3) or "Z"))
    if ts is None:
        return None
    return ts, m.group(4).strip()


def _opt80_log_records(log: str) -> "tuple[list[tuple[_dt.datetime, str]], int, int]":
    out: list[tuple[_dt.datetime, str]] = []
    untimestamped = 0
    records = 0
    for raw in log.split("\n"):
        if not raw.strip():
            continue
        records += 1
        parsed = _opt80_log_line(raw)
        if parsed is None:
            untimestamped += 1
            continue
        ts, text = parsed
        for frag in _OPT80_CR_SPLIT_RE.split(text):
            frag = frag.strip()
            if frag:
                out.append((ts, frag))
    return out, untimestamped, records


class _Opt80CyclicAction(Exception):
    pass


def _opt80_local_action_text(root: "Path | None", ref: str,
                             _seen: "set[str] | None" = None,
                             _stack: "tuple[str, ...]" = ()) -> "str | None":
    if root is None:
        return None
    seen = _seen if _seen is not None else set()
    if ref in _stack:
        raise _Opt80CyclicAction(ref)
    if ref in seen:
        return ""
    seen.add(ref)
    base = Path(root) / ref[2:]
    try:
        root_n = os.path.normpath(os.path.abspath(root))
        if os.path.commonpath([root_n, os.path.normpath(os.path.abspath(base))]) != root_n:
            return None
    except ValueError:
        return None
    candidates = ([base] if base.suffix in (".yml", ".yaml")
                  else [base / "action.yml", base / "action.yaml"])
    text: str | None = None
    for cand in candidates:
        try:
            text = cand.read_text(encoding="utf-8", errors="replace")
            break
        except (OSError, ValueError):   # ValueError: an embedded NUL byte
            continue
    if text is None:
        return None
    parts = [text]
    for inner in _OPT80_LOCAL_USES_RE.findall(text):
        sub = _opt80_local_action_text(root, inner.split("@")[0].strip(), seen,
                                       _stack + (ref,))
        if sub is None:
            return None
        parts.append(sub)
    return "\n".join(parts)


def _opt80_checkout_step(job_spec: dict[str, Any],
                         root: "Path | None",
                         ) -> "tuple[str, str, str, dict[str, Any]] | None | str":
    if not isinstance(job_spec.get("steps"), list):
        return "job_declares_no_steps"
    walk = job_walk(job_spec)
    if walk.malformed_groups:
        return "job_has_an_unreadable_parallel_group"
    found: list[tuple[str, str, str, dict[str, Any]]] = []
    for step in walk.steps():
        uses = str(step.get("uses") or "").strip()
        if not uses:
            continue
        provenance = ""
        if _OPT80_CHECKOUT_USES_RE.match(uses):
            provenance = "actions/checkout"
        elif uses.startswith(_LOCAL_USES_PREFIXES):
            try:
                body = _opt80_local_action_text(root, uses.split("@")[0].strip())
            except _Opt80CyclicAction:
                return "local_composite_action_cyclic"
            if body is None:
                return "local_composite_action_unreadable"
            if "actions/checkout@" in body:
                provenance = f"local composite {uses}"
        if not provenance:
            continue
        display = str(step.get("name") or f"Run {uses}").strip()
        identity_source = f"Run {uses}" if "${{" in display else display
        found.append((_setup_step_identity(identity_source), display, provenance,
                      step))
    if not found:
        return None
    if len(found) > 1:
        return "job_declares_more_than_one_checkout_step"
    return found[0]


def _opt80_template_name_re(display: str) -> "_re.Pattern[str] | None":
    if "${{" not in display:
        return None
    parts = _re.split(r"\$\{\{.*?\}\}", " ".join(display.split()))
    if not "".join(parts).strip():
        return None
    return _re.compile(".+?".join(_re.escape(part) for part in parts), _re.I)


def _opt80_retry_already_configured(wf_doc: dict[str, Any], job_spec: dict[str, Any],
                                    root: "Path | None",
                                    checkout_step: "dict[str, Any] | None" = None,
                                    ) -> "bool | None":
    for env_block in (wf_doc.get("env"), job_spec.get("env")):
        if isinstance(env_block, dict) and any(
                str(k).upper() in _OPT80_RETRY_ENV_KEYS for k in env_block):
            return True
    if not isinstance(job_spec.get("steps"), list):
        return None
    for step in job_walk(job_spec).steps():
        is_checkout = checkout_step is not None and step is checkout_step
        env_reaches_checkout = is_checkout or checkout_step is None
        env_block = step.get("env")
        if env_reaches_checkout and isinstance(env_block, dict) and any(
                str(k).upper() in _OPT80_RETRY_ENV_KEYS for k in env_block):
            return True
        if _OPT80_GIT_CONFIG_RE.search(str(step.get("run") or "")):
            return True
        uses = str(step.get("uses") or "").strip()
        if is_checkout and uses and _OPT80_RETRY_WRAPPER_RE.search(uses):
            return True
        if uses.startswith(_LOCAL_USES_PREFIXES):
            try:
                body = _opt80_local_action_text(root, uses.split("@")[0].strip())
            except _Opt80CyclicAction:
                return None
            if body is None:
                return None
            if ((env_reaches_checkout and _OPT80_LOW_SPEED_ENV_RE.search(body))
                    or _OPT80_GIT_CONFIG_RE.search(body)):
                return True
            if is_checkout and _OPT80_RETRY_WRAPPER_RE.search(body):
                return True
        if is_checkout:
            break
    return False


def _opt80_stall_in_log(log: str,
                        window: "tuple[_dt.datetime, _dt.datetime] | None",
                        ) -> "tuple[dict[str, Any] | None, str | None]":
    if window is None:
        return None, "tail_run_step_window_unreadable"
    lo, hi = _opt80_aware(window[0]), _opt80_aware(window[1])
    if lo is None or hi is None:
        return None, "tail_run_step_window_unreadable"
    records, untimestamped, total = _opt80_log_records(log)
    if not records:
        return None, "log_carries_no_parseable_timestamps"
    if total and untimestamped > total * _OPT80_MAX_UNTIMESTAMPED_FRACTION:
        logger.debug("OPT80: %d of %d log records carry no timestamp (> %.0f%%)",
                     untimestamped, total, _OPT80_MAX_UNTIMESTAMPED_FRACTION * 100)
        return None, "log_lines_without_timestamps"
    events: list[tuple[_dt.datetime, str]] = []
    progress_seen = 0
    for ts, text in records:
        if not _OPT80_PROGRESS_RE.search(text):
            continue
        progress_seen += 1
        if lo <= ts <= hi:
            events.append((ts, text))
    if not events:
        if progress_seen:
            logger.debug(
                "OPT80: %d progress line(s), none inside the step window "
                "%s..%s (log spans %s..%s)", progress_seen,
                lo.isoformat(), hi.isoformat(),
                records[0][0].isoformat(), records[-1][0].isoformat())
            return None, "progress_lines_all_outside_step_window"
        return None, "log_carries_no_progress_vocabulary"
    best: dict[str, Any] | None = None
    saw_unqualified_gap = False
    saw_completed_gap = False
    for (t0, a), (t1, b) in zip(events, events[1:]):
        gap = (t1 - t0).total_seconds()
        if gap < _OPT80_MIN_GAP_S:
            continue
        pct_a = _OPT80_RECEIVING_RE.search(a)
        pct_b = _OPT80_RECEIVING_RE.search(b)
        if not (pct_a and pct_b and pct_a.group(1) == pct_b.group(1)
                and pct_a.group(2) == pct_b.group(2)):
            saw_unqualified_gap = True
            continue
        if int(pct_a.group(1)) >= 100:
            saw_completed_gap = True
            continue
        if best is not None and gap <= float(best["gap_s"]):
            continue
        best = {
            "gap_s": round(gap, 1),
            "before": {"ts": t0.isoformat().replace("+00:00", "Z"), "line": a},
            "after": {"ts": t1.isoformat().replace("+00:00", "Z"), "line": b},
            "stalled_at_pct": pct_a.group(1),
        }
    if best is not None:
        return best, None
    if saw_unqualified_gap:
        return None, "tail_pause_was_advancing_or_pre_transfer"
    if saw_completed_gap:
        return None, "tail_pause_was_after_the_transfer_completed"
    return None, "tail_without_log_gap"


_OPT80_WITHHELD_DOC_KEY = "opt80_withheld_candidates"
_OPT80_VERDICT_GATES = frozenset({
    "tail_without_log_gap",
    "tail_pause_was_advancing_or_pre_transfer",
    "tail_pause_was_after_the_transfer_completed",
    "retry_or_abort_already_configured",
    "tail_excess_not_positive",
    "credited_runner_minutes_round_to_zero",
})
_OPT80_CLEAN_LOG_OUTCOMES = frozenset({
    "tail_without_log_gap",
    "tail_pause_was_advancing_or_pre_transfer",
    "tail_pause_was_after_the_transfer_completed",
})


def _opt80_tail_axis(per_run: list[dict[str, Any]], proven: list[dict[str, Any]],
                     p50: float, slow_ids: list[Any] | None = None,
                     probed_ids: list[Any] | None = None,
                     clean_ids: list[Any] | None = None) -> dict[str, Any] | None:
    k = len(proven)
    n = len(per_run)
    slow = list(slow_ids) if slow_ids is not None else [p["job_id"] for p in proven]
    probed = (list(probed_ids) if probed_ids is not None
              else [p["job_id"] for p in proven])
    m, logs_read = len(slow), len(probed)
    clean = logs_read - k if clean_ids is None else len(clean_ids)
    if (k <= 0 or n <= 0 or clean < 0 or k + clean > logs_read
            or logs_read > m or m > n):
        return None
    counted = m - clean
    tail_p50 = round(_percentile([float(p["checkout_s"]) for p in proven], 50), 1)
    loss = round(tail_p50 - float(p50), 1)
    if loss <= 0:
        return None
    return {"sampled_runs": n, "slow_runs": m, "logs_read": logs_read,
            "tail_runs": k, "logs_clean": clean,
            "logs_unreadable": logs_read - k - clean, "counted_runs": counted,
            "one_in_n": int(round(n / counted)),
            "typical_checkout_p50_s": float(p50),
            "tail_checkout_p50_s": tail_p50,
            "tail_loss_s": loss, "on_critical_path": True}


def _opt80_workflow_prefixes(wf_path: str,
                             workflow_names: dict[str, Any] | None) -> set[str]:
    name = " ".join(str((workflow_names or {}).get(wf_path) or "").split())
    if name:
        return {name}
    return {p for p in (str(wf_path), str(wf_path).rsplit("/", 1)[-1]) if p}


def _opt80_check_names_job(check: str, job_key: str, node: dict[str, Any],
                           wf_prefixes: set[str] | None = None) -> bool:
    c = " ".join(str(check).split())
    name = " ".join(str(node.get("name") or job_key).split())
    parts = _re.split(r"\$\{\{.*?\}\}", name)
    pat = ".+?".join(_re.escape(x) for x in parts)
    if node.get("matrix"):
        pat += r"(?: \(.+\))?"
    cands = {c} | {c[len(p) + 3:] for p in (wf_prefixes or set())
                   if c.startswith(p + " / ")}
    for cand in cands:
        if cand == job_key or _re.fullmatch(pat, cand):
            return True
        if node.get("reusable") and cand.startswith(name + " / "):
            return True
    return False


def _opt80_merge_gating_jobs(
    wf_path: str,
    required_checks: "RequiredChecks | None",
    job_graph: dict[str, dict[str, dict[str, Any]]] | None,
    crit_by_wf: dict[str, dict[str, Any]],
    workflow_names: dict[str, Any] | None = None,
    status_publishers: "dict[str, dict[str, Any]] | None" = None,
) -> dict[str, dict[str, Any]] | None:
    if not (required_checks is not None and required_checks.complete
            and required_checks.names and job_graph):
        return None
    jobs = job_graph.get(wf_path) or {}
    if not jobs:
        return None
    if _required_reachability_unresolved(required_checks.names, crit_by_wf,
                                         job_graph, status_publishers):
        return None
    out: dict[str, dict[str, Any]] = {}
    anchors: list[tuple[str, str]] = []
    for r in sorted(required_checks.names):
        hits = [(w, k) for w, wjobs in job_graph.items()
                if isinstance(wjobs, dict)
                for k, n in wjobs.items()
                if _opt80_check_names_job(r, k, n if isinstance(n, dict) else {},
                                          _opt80_workflow_prefixes(w, workflow_names))]
        if len(hits) > 1:
            if any(w == wf_path for w, _k in hits):
                return None
            continue
        if not hits or hits[0][0] != wf_path:
            continue
        node = _check_to_job_node(r, job_graph, crit_by_wf)
        if node is not None and node != hits[0]:
            continue
        anchors.append((r, hits[0][1]))
    for r, jid in anchors:
        out.setdefault(jid, {"basis": "required", "required_check": r,
                             "required_job": jid, "job_key": jid})
    for r, jid in anchors:
        stack, seen = [jid], {jid}
        while stack:
            for dep in (jobs.get(stack.pop()) or {}).get("needs") or []:
                if dep in jobs and dep not in seen:
                    seen.add(dep)
                    stack.append(dep)
                    out.setdefault(dep, {"basis": "needed_by_required",
                                         "required_check": r,
                                         "required_job": jid, "job_key": dep})
    return out


def _opt80_tail_phrase(axis: dict[str, Any]) -> str:
    return (f"one run in {int(axis['one_in_n'])} spends about "
            f"{float(axis['tail_loss_s']):.0f}s longer on checkout, and that run's "
            "log shows the fetch stalling")


_OPT80_TAIL_WITHHELD_SENTENCES: dict[str, str] = {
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


def _opt80_tail_withheld_reason(is_pr: bool | None, crit: dict[str, Any],
                                merge_gating_jobs: dict[str, Any] | None,
                                gating: dict[str, Any] | None) -> str:
    if is_pr is not True:
        return "not_on_pull_requests"
    if not _crit_has_developer_timing(crit):
        return "all_events_timing"
    if merge_gating_jobs is None:
        return "merge_gating_unknown"
    if gating is None:
        return "not_merge_gating"
    return "tail_not_derivable"


def _opt80_tail_withheld_sentence(reason: str, job: str, pause_s: float) -> str:
    return _OPT80_TAIL_WITHHELD_SENTENCES[reason].format(
        job=job, pause=f"{pause_s:.0f}")


