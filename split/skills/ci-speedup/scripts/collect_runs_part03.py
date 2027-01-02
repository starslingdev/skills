def _detect_opt80_checkout_tail_stall(
    client: "GhClient",
    repo: str,
    wf_path: str,
    jobs_per_run: list[list[dict[str, Any]]],
    crit: dict[str, Any],
    wf_doc: dict[str, Any] | None,
    root: "Path | None",
    monthly_volume: int | None,
    start_idx: int,
    withheld: dict[str, int] | None = None,
    notes: dict[str, int] | None = None,
    withheld_candidates: list[dict[str, Any]] | None = None,
    is_pr: bool | None = None,
    merge_gating_jobs: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    def _no(gate: str, **ctx: Any) -> None:
        if withheld is not None:
            withheld[gate] = withheld.get(gate, 0) + 1
        logger.debug("OPT80 %s: withheld by %s%s", wf_path, gate,
                     (" " + " ".join(f"{k}={v!r}" for k, v in ctx.items())) if ctx else "")

    def _unresolved(name: str, gate: str) -> None:
        if withheld_candidates is not None and gate not in _OPT80_VERDICT_GATES:
            withheld_candidates.append(
                {"workflow_file": wf_path, "job": name, "gate": gate})

    if not monthly_volume or monthly_volume <= 0 or not jobs_per_run:
        _no("no_monthly_volume_or_no_sampled_runs", monthly_volume=monthly_volume,
            sampled_runs=len(jobs_per_run))
        return []
    doc = wf_doc if isinstance(wf_doc, dict) else {}
    if not isinstance(doc.get("jobs"), dict):
        _no("workflow_yaml_unparsed")
        return []

    sampled_runs = len(jobs_per_run)
    occurrences_by_job: dict[str, list[dict[str, Any]]] = {}
    doubled: set[str] = set()
    for run_jobs in jobs_per_run:
        seen_in_run: set[str] = set()
        for job in run_jobs:
            name = str(job.get("name") or "").strip()
            if not name:
                continue
            if name in seen_in_run:
                doubled.add(name)
            seen_in_run.add(name)
    for run_jobs in jobs_per_run:
        seen_in_run = set()
        for job in run_jobs:
            name = str(job.get("name") or "").strip()
            if not name or name in doubled or name in seen_in_run:
                continue
            seen_in_run.add(name)
            occurrences_by_job.setdefault(name, []).append(job)
    for name in sorted(doubled):
        _no("job_name_is_carried_twice_in_one_run", job=name)

    out: list[dict[str, Any]] = []
    for job_name in sorted(occurrences_by_job):
        instances = occurrences_by_job[job_name]
        key = _consolidation_yaml_key(job_name, doc)
        if not key:
            _no("job_name_resolves_to_no_single_yaml_job", job=job_name)
            continue
        job_spec = doc["jobs"].get(key)
        if not isinstance(job_spec, dict):
            _no("yaml_job_is_not_a_mapping", job=job_name)
            continue
        step_or_gate = _opt80_checkout_step(job_spec, root)
        if step_or_gate is None:
            _no("job_declares_no_actions_checkout_step", job=job_name)
            continue
        if isinstance(step_or_gate, str):
            _no(step_or_gate, job=job_name)
            continue
        want_identity, checkout_display, provenance, checkout_spec = step_or_gate
        want_template = _opt80_template_name_re(checkout_display)

        per_run: list[dict[str, Any]] = []
        step_window: dict[Any, tuple[Any, Any]] = {}
        unmatched = 0
        unparseable = 0
        not_run = 0
        observed_names: set[str] = set()
        for job in instances:
            match = None
            for step in job.get("steps") or []:
                if not isinstance(step, dict):
                    continue
                observed = str(step.get("name", "") or "")
                observed_names.add(observed)
                if (_setup_step_identity(observed) == want_identity
                        or (want_template is not None
                            and want_template.fullmatch(" ".join(observed.split())))):
                    match = step
                    break
            if match is None:
                unmatched += 1
                continue
            span, why = _step_span_verdict(match, job)
            if span is None:
                if why in (_SPAN_UNPARSEABLE, _SPAN_REVERSED):
                    unparseable += 1
                else:
                    not_run += 1
                continue
            dur = (span[1] - span[0]).total_seconds()
            job_id = job.get("id")
            if job_id is None or job_id in step_window:
                unparseable += 1
                continue
            url = str(job.get("html_url", "") or "")
            row = {"job_id": job_id,
                   "run_url": url.split("/job/")[0],
                   "checkout_s": round(float(dur), 1)}
            step_window[job_id] = span
            per_run.append(row)
        if unmatched:
            _no("checkout_step_identity_never_matched_in_steps", job=job_name,
                want=want_identity, occurrences=unmatched,
                observed=sorted(observed_names)[:12])
        if unparseable:
            _no("checkout_step_duration_unparseable", job=job_name,
                occurrences=unparseable)
        if not_run:
            _no("checkout_step_skipped_or_out_of_window", job=job_name,
                occurrences=not_run)
        if not per_run and instances:
            _no("checkout_step_measured_on_no_sampled_run", job=job_name,
                sampled_occurrences=len(instances))
            continue
        if len(per_run) < _OPT80_MIN_SAMPLED_OCCURRENCES:
            _no("fewer_sampled_occurrences_than_the_minimum", job=job_name,
                occurrences=len(per_run), minimum=_OPT80_MIN_SAMPLED_OCCURRENCES)
            continue

        runners = {(_occurrence_runner_label(j) or "") for j in instances}
        declared = _billed_job_runner(job_name, crit)
        if not declared or runners != {declared}:
            _no("runner_label_not_one_known_billed_label", job=job_name,
                declared=declared, observed=sorted(runners))
            continue

        durs = [float(r["checkout_s"]) for r in per_run]
        p50 = round(_percentile(durs, 50), 1)
        p95 = round(_percentile(durs, 95), 1)
        mean = round(sum(durs) / len(durs), 1)
        threshold = round(max(_OPT80_TAIL_P95_MULTIPLE * p50,
                              p50 + _OPT80_TAIL_P95_ABS_S), 1)
        if p95 < threshold:
            _no("checkout_duration_has_no_tail", job=job_name,
                p50=p50, p95=p95, threshold=threshold)
            continue
        for r in per_run:
            r["tail"] = bool(float(r["checkout_s"]) >= threshold)
        tail_runs = [r for r in per_run if r["tail"]]
        if len(tail_runs) < _OPT80_MIN_TAIL_RUNS:
            _no("fewer_than_the_minimum_tail_runs", job=job_name,
                tail_runs=len(tail_runs), minimum=_OPT80_MIN_TAIL_RUNS)
            _unresolved(job_name, "fewer_than_the_minimum_tail_runs")
            continue

        retry = _opt80_retry_already_configured(doc, job_spec, root, checkout_spec)
        if retry is None:
            _no("retry_configuration_could_not_be_read", job=job_name)
            _unresolved(job_name, "retry_configuration_could_not_be_read")
            continue
        if retry:
            _no("retry_or_abort_already_configured", job=job_name)
            continue

        by_id = {j.get("id"): j for j in instances}
        reasons: list[str] = []
        fetchable: list[dict[str, Any]] = []
        for r in tail_runs:
            job_obj = by_id.get(r["job_id"])
            if not job_obj or not _job_has_log(job_obj):
                reasons.append("tail_run_has_no_log_to_fetch")
                continue
            win = step_window.get(r["job_id"])
            if not win or win[0] is None or win[1] is None:
                reasons.append("tail_run_step_window_unreadable")
                continue
            fetchable.append(r)
        probe = sorted(
            fetchable,
            key=lambda r: (_opt80_aware(_parse_dt(by_id[r["job_id"]].get("started_at")))
                           or _dt.datetime.min.replace(tzinfo=_dt.timezone.utc)),
            reverse=True)[:_OPT80_LOG_PROBE_MAX]
        proven: list[dict[str, Any]] = []
        credential_shaped = 0
        outcomes: list[dict[str, Any]] = []
        for r in probe:
            log = _fetch_job_log(client, repo, by_id[r["job_id"]])
            if not log:
                reasons.append("tail_run_log_unavailable")
                outcomes.append({"job_id": r["job_id"],
                                 "outcome": "tail_run_log_unavailable"})
                continue
            stall, why = _opt80_stall_in_log(log, step_window[r["job_id"]])
            if why:
                reasons.append(why)
            if stall is None:
                outcomes.append({"job_id": r["job_id"], "outcome": why})
                continue
            if any(_OPT80_CREDENTIAL_RE.search(str(stall[side]["line"]))
                   for side in ("before", "after")):
                credential_shaped += 1
                reasons.append("quoted_progress_line_is_credential_shaped")
                outcomes.append({"job_id": r["job_id"],
                                 "outcome": "quoted_progress_line_is_credential_shaped"})
                continue
            outcomes.append({"job_id": r["job_id"], "outcome": "proven"})
            proven.append({"job_id": r["job_id"], "run_url": r["run_url"],
                           "checkout_s": r["checkout_s"], **stall})
        if len(proven) < _OPT80_MIN_PROVEN_TAIL_RUNS:
            for gate in sorted(set(reasons)) or ["no_tail_run_log_was_probed"]:
                _no(gate, job=job_name, tail_runs=len(tail_runs),
                    logs_probed=len(probe), proven=len(proven),
                    required=_OPT80_MIN_PROVEN_TAIL_RUNS)
            open_reasons = [g for g in (reasons or ["no_tail_run_log_was_probed"])
                            if g not in _OPT80_VERDICT_GATES]
            open_reasons += (["tail_run_past_the_log_probe_budget"]
                             * (len(fetchable) - len(probe)))
            if len(proven) + len(open_reasons) >= _OPT80_MIN_PROVEN_TAIL_RUNS:
                tally: dict[str, int] = {}
                for g in open_reasons:
                    tally[g] = tally.get(g, 0) + 1
                _unresolved(job_name,
                            sorted(tally.items(), key=lambda kv: (-kv[1], kv[0]))[0][0])
            continue
        if credential_shaped and notes is not None:
            notes["quoted_progress_line_is_credential_shaped"] = (
                notes.get("quoted_progress_line_is_credential_shaped", 0)
                + credential_shaped)

        tail_excess = round(mean - p50, 1)
        if tail_excess <= 0:
            _no("tail_excess_not_positive", job=job_name, mean=mean, p50=p50)
            continue
        eff_volume = round(_effective_volume(monthly_volume, len(per_run),
                                             sampled_runs), 3)
        credited = round(tail_excess * eff_volume / 60.0, 1)
        if credited <= 0:
            _no("credited_runner_minutes_round_to_zero", job=job_name)
            continue

        worst = max(proven, key=lambda p: float(p["gap_s"]))
        on_pole = str(crit.get("long_pole_job") or "") == job_name
        gating = (merge_gating_jobs or {}).get(key)
        tail_axis = (_opt80_tail_axis(per_run, proven, p50,
                                      slow_ids=[r["job_id"] for r in tail_runs],
                                      probed_ids=[r["job_id"] for r in probe],
                                      clean_ids=[o["job_id"] for o in outcomes
                                                 if o["outcome"]
                                                 in _OPT80_CLEAN_LOG_OUTCOMES])
                     if on_pole and is_pr is True
                     and _crit_has_developer_timing(crit)
                     and gating is not None else None)
        if tail_axis is not None:
            tail_axis["merge_gating"] = dict(gating)
            pole_sentence = (
                f"`{job_name}` is this workflow's slowest job on pull requests: "
                f"{_opt80_tail_phrase(tail_axis)} - a tail figure, never added to "
                "the p50 merge wait or to any total.")
        elif on_pole:
            withheld_reason = _opt80_tail_withheld_reason(
                is_pr, crit, merge_gating_jobs, gating)
            pole_sentence = _opt80_tail_withheld_sentence(
                withheld_reason, job_name, float(worst["gap_s"]))
            if notes is not None:
                note_key = f"tail_line_withheld_{withheld_reason}"
                notes[note_key] = notes.get(note_key, 0) + 1
            logger.debug("OPT80 %s: tail line for %s withheld by %s", wf_path,
                         job_name, withheld_reason)
        else:
            pole_sentence = ""
        title = "Checkout Stalls on the Tail"
        rows = [[f"[run]({p['run_url']})" if p["run_url"] else "run",
                 f"{float(p['checkout_s']):.0f}s",
                 f"{float(p['gap_s']):.0f}s",
                 f"`{p['before']['line']}`",
                 f"`{p['after']['line']}`"]
                for p in proven]
        stalled_note = (f" stuck at {worst['stalled_at_pct']}%"
                        if worst.get("stalled_at_pct") else "")
        evidence = (
            f"`{job_name}`'s checkout step (`{checkout_display}`, {provenance}) measures "
            f"{p50:.0f}s at p50 across {len(per_run)} sampled run(s) on `{declared}`, but "
            f"{p95:.0f}s at p95 and {max(durs):.0f}s at worst: {len(tail_runs)} run(s) sat at or "
            f"above {threshold:.0f}s. On {len(proven)} of those the captured checkout log "
            f"shows the fetch standing still — the longest observed pause is "
            f"{float(worst['gap_s']):.0f}s between two consecutive git progress lines"
            f"{stalled_note}. That is a stalled transfer, not a large one. The tail "
            f"excess (mean {mean:.0f}s minus p50 {p50:.0f}s = {tail_excess:.0f}s per run) is "
            f"~{credited:.0f} runner-min/mo at this job's measured run frequency. "
            f"No wall-clock is credited — the MEDIAN run never stalled, so capping the "
            f"tail cannot move the p50 merge gate. What does improve is the stalled runs "
            f"themselves, by at most the {float(worst['gap_s']):.0f}s pause quoted below "
            f"(less, once the 30s abort and the re-fetch are paid). "
            + pole_sentence)
        me = _measured_evidence(
            ["Tail run", "Checkout", "Pause", "Last progress line before the pause",
             "First progress line after it"],
            rows,
            summary=evidence,
            note=("The two 'progress line' columns are VERBATIM text from that run's own "
                  "checkout log; the 'Pause' column is DERIVED — it is the difference "
                  "between those two lines' log timestamps, not a number the log prints. "
                  "Checkout durations come from the jobs API steps[] timestamps; the "
                  "checkout step is identified from the workflow YAML, not from its "
                  "timing. Logs were fetched for tail runs only "
                  f"({len(probe)} fetched, cap {_OPT80_LOG_PROBE_MAX}), never for the "
                  "whole sample. "
                  "GUARDRAIL: apply these in order. (1) The abort and the retry are ONE "
                  "change, not two — ship them together. Set `GIT_HTTP_LOW_SPEED_LIMIT: "
                  "1000` and `GIT_HTTP_LOW_SPEED_TIME: 30` in the checkout step's `env:` "
                  "so git aborts a transfer that stays under 1 KB/s for 30s instead of "
                  "hanging, AND wrap the checkout in a retry with backoff (a retry "
                  "action, or a local composite). The abort without the retry turns the "
                  "stalled-but-succeeding runs measured above into FAILING runs; the "
                  "retry without the abort inherits the same hang and doubles the worst "
                  "case. (2) Re-measure the same step afterwards — the runs that used to "
                  "stall should now be short, not red. (3) Where the job does not need "
                  "history, a shallow, "
                  "blobless or sparse checkout shrinks what can stall at all — check "
                  "OPT28 first for whether this job reads history. (4) A persistent git "
                  "mirror on the runner removes the fetch entirely; that is a "
                  "RUNNER-SIDE capability your runner provider may or may not offer, and "
                  "is not something this change installs. "
                  "Retry and abort CAP THE DAMAGE; they do not fix the network. Expect "
                  "the tail to shorten, not to disappear, and re-measure the same step "
                  "after the change. No check is renamed, so branch protection is "
                  "untouched."))
        f = _new_finding(
            "OPT80", "MEDIUM", title, wf_path, job_name, evidence,
            "checkout-stalls-on-the-tail",
            _catalog_anchor("OPT80", title), start_idx + len(out) + 1,
            wc_p50=0.0, rm=credited,
            size_note=(
                "runner-minutes only. The saving is the TAIL EXCESS — mean minus p50 of "
                f"the checkout step ({mean:.0f}s - {p50:.0f}s = {tail_excess:.0f}s per run) — "
                "never the full p95 and never the whole step. `wall_clock_p50_s` is 0 "
                "because the MEDIAN run has no stall, so capping the tail cannot move "
                "the p50 merge gate; what improves is the tail runs' own wall-clock, by "
                f"at most the {float(worst['gap_s']):.0f}s pause observed on the worst "
                "proven run — an upper bound, stamped but deliberately not credited as a "
                "p50 saving"
                + (" — and this job IS the workflow's long pole, so that uncredited "
                   "improvement lands on the critical path." if on_pole else ".")),
            realization="none", measured_evidence=me)
        f["affected_jobs"] = [job_name]
        f["sizing_basis"] = "measured"
        f["measured_signal"] = (
            f"tail excess of the `{checkout_display}` step on `{job_name}`: mean "
            f"{mean:.0f}s - p50 {p50:.0f}s = {tail_excess:.0f}s per run over "
            f"{len(per_run)} sampled occurrence(s), {len(proven)} of them with a "
            f"log-proven fetch pause of at least {_OPT80_MIN_GAP_S:.0f}s")
        f["checkout_stall"] = {
            "kind": "opt80_checkout_tail_stall",
            "job": job_name,
            "checkout_step": checkout_display,
            "checkout_step_identity": want_identity,
            "checkout_step_source": provenance,
            "runner_label": declared,
            "sampled_successful_run_count": sampled_runs,
            "occurrences": len(per_run),
            "per_run_checkout_s": per_run,
            "p50_s": p50,
            "p95_s": p95,
            "mean_s": mean,
            "max_s": round(max(durs), 1),
            "tail_p95_multiple": _OPT80_TAIL_P95_MULTIPLE,
            "tail_p95_abs_s": _OPT80_TAIL_P95_ABS_S,
            "tail_threshold_s": threshold,
            "min_sampled_occurrences": _OPT80_MIN_SAMPLED_OCCURRENCES,
            "min_tail_runs": _OPT80_MIN_TAIL_RUNS,
            "tail_run_job_ids": [r["job_id"] for r in tail_runs],
            "min_gap_s": _OPT80_MIN_GAP_S,
            "min_proven_tail_runs": _OPT80_MIN_PROVEN_TAIL_RUNS,
            "proven_tail_runs": proven,
            "logs_fetched": len(probe),
            "log_probed_job_ids": [r["job_id"] for r in probe],
            "log_probe_outcomes": outcomes,
            "log_probe_max": _OPT80_LOG_PROBE_MAX,
            "tail_excess_s": tail_excess,
            "tail_run_longest_pause_s": round(float(worst["gap_s"]), 1),
            "on_critical_path": on_pole,
            "monthly_volume": monthly_volume,
            "effective_monthly_volume": eff_volume,
            "runner_min_saving": credited,
        }
        if tail_axis is not None:
            f["checkout_stall"]["tail_axis"] = tail_axis
        elif on_pole:
            f["checkout_stall"]["tail_axis_withheld_reason"] = withheld_reason
        f["tier2_neutrality"] = {
            "proof": "checkout_tail_excess",
            "margin_s": tail_excess,
            "ref": (f"checkout_stall: mean {mean:.1f}s - p50 {p50:.1f}s = "
                    f"{tail_excess:.1f}s tail excess over {len(per_run)} sampled "
                    f"occurrence(s); {len(proven)} log-proven pause(s), longest "
                    f"{float(worst['gap_s']):.1f}s. No job runtime on the merge gate "
                    "changes and no check is renamed."),
        }
        f["guardrail"] = (
            "A low-speed abort plus a retry CAPS a stalled fetch; it does not make the "
            "network faster, and it will not shorten a checkout that is merely large "
            "(that is OPT28's lever). Never add a retry without the abort — the retry "
            "then inherits the same hang and doubles the worst case. Do not switch the "
            "job to a shallow or sparse checkout without first confirming it reads no "
            "history and no excluded path; a job that needs history fails only later, "
            "inside the step that reads it. A persistent git mirror is a runner-side "
            "capability your provider may or may not offer — it is not part of this "
            "change. Re-measure the same step after the change and expect a shorter "
            "tail, not the absence of one.")
        out.append(f)
    return out


def _latest_attempt_jobs(run: dict[str, Any],
                         all_jobs: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
    if _jobs_truncated(all_jobs):
        return None
    attempts = [_job_run_attempt(j) for j in all_jobs]
    if any(a is None for a in attempts):
        return None
    latest_attempt = _run_attempt_opt(run)
    if latest_attempt is None:
        return None
    latest = [j for j, a in zip(all_jobs, attempts) if a == latest_attempt]
    return latest or None


def _attempt_job_samples(
    client: GhClient, repo: str,
    kept_all: list[tuple[dict[str, Any], list[dict[str, Any]]]],
    *, memo: "_JobFetchMemo | None" = None,
) -> tuple[list[tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]], int]:
    needs_fetch = [run for run, all_jobs in kept_all
                   if _latest_attempt_jobs(run, all_jobs) is None]
    latest_by_run: dict[Any, list[dict[str, Any]]] = {}
    failures = 0
    if needs_fetch:
        logger.debug("attempt-runs: %d/%d run payloads cannot decide filter=latest "
                     "(truncated page, or no run_attempt) — falling back to an "
                     "explicit filter=latest fetch",
                     len(needs_fetch), len(kept_all))
        kept_latest, failures = _gather_run_jobs(
            client, repo, needs_fetch, fetch=_fetch_run_jobs_latest_attempt,
            keep_empty=True, memo=memo)
        latest_by_run = {_run_id(run): jobs for run, jobs in kept_latest if _run_id(run)}
    out: list[tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]] = []
    for run, all_jobs in kept_all:
        latest = _latest_attempt_jobs(run, all_jobs)
        if latest is None:
            rid = _run_id(run)
            if rid not in latest_by_run:
                continue
            latest = latest_by_run[rid]
        out.append((run, all_jobs, latest))
    return out, failures


def _prior_attempt_jobs(
    run: dict[str, Any], all_jobs: list[dict[str, Any]],
    latest_jobs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if _jobs_truncated(all_jobs) or _jobs_truncated(latest_jobs):
        return []
    latest_attempt = _run_attempt(run)
    attempted = [(j, _job_run_attempt(j)) for j in all_jobs]
    if any(a is not None for _j, a in attempted):
        prior = [j for j, a in attempted if a is not None and a < latest_attempt]
        if prior:
            return prior
    latest_ids = {_job_id(j) for j in latest_jobs if _job_id(j)}
    if latest_ids:
        return [j for j in all_jobs if _job_id(j) and _job_id(j) not in latest_ids]
    return []


def _dominant_prior_failing_job(
    prior_jobs: list[dict[str, Any]], latest_jobs: list[dict[str, Any]],
) -> tuple[str, float, int] | None:
    latest_keys = {_attempt_job_key(j) for j in latest_jobs if _attempt_job_key(j)}
    if not latest_keys:
        return None
    attempts = [_job_run_attempt(j) for j in prior_jobs]
    if any(a is not None for a in attempts):
        if any(a is None for a in attempts):
            return None
        groups = [
            [j for j in prior_jobs if _job_run_attempt(j) == attempt]
            for attempt in sorted({a for a in attempts if a is not None})
        ]
    else:
        groups = [prior_jobs]

    chosen_key = ""
    total_fail_s = 0.0
    total_fail_n = 0
    for group in groups:
        fail_s_by_key: dict[str, float] = {}
        fail_n_by_key: dict[str, int] = {}
        for job in group:
            if str(job.get("conclusion") or "").lower() not in _FAIL_FAST_FAILURE_CONCLUSIONS:
                continue
            key = _attempt_job_key(job)
            dur = _job_compute_s(job)
            if not key or dur <= 0:
                continue
            fail_s_by_key[key] = fail_s_by_key.get(key, 0.0) + dur
            fail_n_by_key[key] = fail_n_by_key.get(key, 0) + 1
        if not fail_s_by_key:
            return None
        ranked = sorted(fail_s_by_key.items(), key=lambda kv: (-kv[1], kv[0]))
        key, fail_s = ranked[0]
        if fail_s <= 0:
            return None
        if len(ranked) > 1 and abs(ranked[1][1] - fail_s) < 0.001:
            return None
        if key not in latest_keys:
            return None
        if chosen_key and key != chosen_key:
            return None
        chosen_key = key
        total_fail_s += fail_s
        total_fail_n += fail_n_by_key.get(key, 0)
    if not chosen_key:
        return None
    return chosen_key, total_fail_s, total_fail_n


def _opt35_failed_workflow_runs(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        r for r in runs
        if str(r.get("conclusion") or "").lower() in _FAIL_FAST_FAILURE_CONCLUSIONS
    ]


def _opt57_scoped_workflow_runs(
    runs: list[dict[str, Any]], event_scope: str | None,
) -> list[dict[str, Any]]:
    scope = str(event_scope or "")
    if scope and scope != "all-events":
        return [r for r in runs if str(r.get("event") or "") == scope]
    return runs


def _opt57_failed_workflow_runs(
    runs: list[dict[str, Any]], event_scope: str | None,
) -> list[dict[str, Any]]:
    return _opt35_failed_workflow_runs(_opt57_scoped_workflow_runs(runs, event_scope))


def _opt57_seed_workflow_paths(
    workflow_graph: object, workflow_paths: set[str],
) -> set[str]:
    if not isinstance(workflow_graph, dict):
        return set()
    out: set[str] = set()
    for wf_path, jobs in workflow_graph.items():
        path = str(wf_path)
        if not isinstance(jobs, dict) or path not in workflow_paths:
            continue
        if any(isinstance(job, dict)
               and not job.get("timeout_minutes")
               and not job.get("matrix")
               for job in jobs.values()):
            out.add(path)
    return out


def _finding_seed_workflow_paths(
    findings: object, workflow_paths: set[str],
) -> set[str]:
    if not isinstance(findings, list):
        return set()
    out: set[str] = set()
    for finding in findings:
        if not isinstance(finding, dict):
            continue
        path = str(finding.get("workflow_file") or "")
        if path not in workflow_paths:
            path = path.replace("\\", "/")
        if path in workflow_paths or (
            path.startswith(".github/workflows/") and _wf_is_file_backed(path)
        ):
            out.add(path)
    return out


def _superseded_run_ids(runs: list[dict[str, Any]]) -> list[str]:
    spans: list[tuple[str, str, str]] = []
    for r in runs:
        start = r.get("run_started_at") or r.get("created_at")
        end = r.get("updated_at")
        rid = _run_id(r)
        if start and end and rid and str(start) <= str(end):
            spans.append((str(start), str(end), rid))
    spans.sort()
    out: list[str] = []
    for i, (_start_i, end_i, rid) in enumerate(spans):
        if any(spans[j][0] < end_i for j in range(i + 1, len(spans))):
            out.append(rid)
    return out


def _catalog_anchor(opt_id: str, title: str) -> str:
    raw = f"{opt_id.lower()}--{title.lower()}"
    raw = _re.sub(r"[^\w\s-]", "", raw)
    return _re.sub(r"\s", "-", raw)


def _wf_on(wf_doc: dict[str, Any]) -> Any:
    on = wf_doc.get("on")
    return wf_doc.get(True) if on is None else on


def _workflow_declared_events(on: Any) -> set[str]:
    if isinstance(on, str):
        return {on}
    if isinstance(on, list):
        return {str(e) for e in on if e}
    if isinstance(on, dict):
        return {str(e) for e in on if e}
    return set()


def _on_has_event(on: Any, event: str) -> bool:
    if isinstance(on, str):
        return on == event
    if isinstance(on, list):
        return event in on
    if isinstance(on, dict):
        return event in on
    return False


def _concurrency_cancels(conc: Any) -> bool:
    if not isinstance(conc, dict):
        return False
    cip = conc.get("cancel-in-progress")
    if cip is True:
        return True
    if isinstance(cip, str):
        s = cip.strip().lower()
        return s in ("true", "yes", "on") or s.startswith("${{")
    return False


def _wf_has_cancelling_concurrency(wf_doc: dict[str, Any]) -> bool:
    if _concurrency_cancels(wf_doc.get("concurrency")):
        return True
    jobs = wf_doc.get("jobs")
    if isinstance(jobs, dict):
        return any(_concurrency_cancels(j.get("concurrency"))
                   for j in jobs.values() if isinstance(j, dict))
    return False


def _wf_explicit_cancel_disabled(wf_doc: dict[str, Any]) -> bool:
    def _explicit_false(conc: Any) -> bool:
        return (isinstance(conc, dict)
                and conc.get("cancel-in-progress") is False)

    if _explicit_false(wf_doc.get("concurrency")):
        return True
    jobs = wf_doc.get("jobs")
    if isinstance(jobs, dict):
        return any(_explicit_false(j.get("concurrency"))
                   for j in jobs.values() if isinstance(j, dict))
    return False


def _wf_is_release_like(wf_path: str, wf_doc: dict[str, Any]) -> bool:
    if _RELEASE_LIKE_RE.search(wf_path or ""):
        return True
    name = wf_doc.get("name")
    return bool(isinstance(name, str) and _RELEASE_LIKE_RE.search(name))


def _opt35_matrix_axis_keys(strategy: dict[str, Any]) -> list[str]:
    matrix = strategy.get("matrix") if isinstance(strategy, dict) else None
    if not isinstance(matrix, dict):
        return []
    return [str(k) for k in matrix if k not in ("include", "exclude")]


def _opt35_matrix_is_shard_indexed(strategy: dict[str, Any]) -> bool:
    return any(_OPT35_SHARD_AXIS_RE.search(k) for k in _opt35_matrix_axis_keys(strategy))


def _opt35_shard_job_specs(wf_doc: dict[str, Any]) -> list[dict[str, str]]:
    jobs = wf_doc.get("jobs")
    if not isinstance(jobs, dict):
        return []
    out: list[dict[str, str]] = []
    for key, job in jobs.items():
        if not isinstance(job, dict):
            continue
        strategy = job.get("strategy") or {}
        if not (isinstance(strategy, dict) and strategy.get("fail-fast") is False):
            continue
        if not _opt35_matrix_is_shard_indexed(strategy):
            continue
        name = job.get("name")
        template = str(name) if isinstance(name, str) and name.strip() else str(key)
        out.append({"key": str(key), "template": template})
    return out


def _opt35_job_matches(spec: dict[str, str], job_name: str) -> bool:
    template = str(spec.get("template") or "").strip()
    key = str(spec.get("key") or "").strip()
    candidates = [c for c in (template, key) if c]
    if template and "${{" in template and _name_template_regex(template).match(job_name):
        return True
    for cand in candidates:
        if job_name == cand or job_name.startswith(cand + " ("):
            return True
        if _matrix_base_name(job_name) == cand:
            return True
    return False


def _opt57_job_matches(spec: dict[str, str], job_name: str) -> bool:
    name = str(job_name or "").strip()
    template = str(spec.get("template") or "").strip()
    key = str(spec.get("key") or "").strip()
    if not name:
        return False
    if template and "${{" in template:
        return bool(_name_template_regex(template).match(name))
    return name in {c for c in (template, key) if c}


def _opt57_timeout_job_specs(wf_doc: dict[str, Any]) -> list[dict[str, str]]:
    jobs = wf_doc.get("jobs")
    if not isinstance(jobs, dict):
        return []
    out: list[dict[str, str]] = []
    for key, job in jobs.items():
        if not isinstance(job, dict):
            continue
        if "timeout-minutes" in job:
            continue
        strategy = job.get("strategy")
        if isinstance(strategy, dict) and strategy.get("matrix"):
            continue
        name = job.get("name")
        template = str(name) if isinstance(name, str) and name.strip() else str(key)
        out.append({"key": str(key), "template": template})
    return out


def _opt57_recommended_timeout_s(p99_s: float) -> float:
    target = max(
        _OPT57_MIN_TIMEOUT_S,
        p99_s + _OPT57_TIMEOUT_BUFFER_S,
        p99_s * _OPT57_TIMEOUT_MULTIPLIER,
    )
    return float(math.ceil(target / 60.0) * 60)


def _opt57_success_durations_s(
    spec: dict[str, str], jobs_per_run: list[list[dict[str, Any]]],
) -> list[float]:
    out: list[float] = []
    for run_jobs in jobs_per_run:
        for job in run_jobs:
            name = str(job.get("name") or "").strip()
            if not name or not _opt57_job_matches(spec, name):
                continue
            conclusion = str(job.get("conclusion") or "").lower()
            if conclusion != "success":
                continue
            dur = _job_compute_s(job)
            if dur > 0:
                out.append(dur)
    return out


def _run_id_from_jobs(run_jobs: list[dict[str, Any]]) -> str:
    for j in run_jobs:
        rid = str(j.get("_run_id") or "").strip()
        if rid:
            return rid
    return ""


def _post_failure_waste_s(legs: list[dict[str, Any]]) -> tuple[float, str, list[str], str]:
    failures: list[tuple[_dt.datetime, str, dict[str, Any]]] = []
    for j in legs:
        if str(j.get("conclusion") or "").lower() not in _FAIL_FAST_FAILURE_CONCLUSIONS:
            continue
        end = _parse_dt(j.get("completed_at"))
        if end:
            failures.append((end, str(j.get("name") or ""), j))
    if not failures:
        return 0.0, "", [], ""
    fail_end, fail_name, fail_job = min(failures, key=lambda t: (t[0], t[1]))
    wasted = 0.0
    sibling_names: list[str] = []
    for j in legs:
        if j is fail_job:
            continue
        start = _parse_dt(j.get("started_at"))
        end = _parse_dt(j.get("completed_at"))
        if not (start and end and end > fail_end):
            continue
        sec = (end - max(start, fail_end)).total_seconds()
        if sec > 0:
            wasted += sec
            name = str(j.get("name") or "")
            if name:
                sibling_names.append(name)
    return wasted, fail_name, sibling_names, fail_end.isoformat()



_OPT81_MIN_SAMPLES_PER_LABEL = 8
_OPT81_MIN_GAP_S = 30.0
_OPT81_MIN_GAP_FRAC = 0.25
_OPT81_DOWNSIZE_MIN_SAMPLES_PER_LABEL = 5
_OPT81_DOWNSIZE_MAX_ABS_DELTA_FRAC = 0.05
_OPT81_DOWNSIZE_SAME_SPEED = (
    "same speed on a smaller runner size: about the same runner-minutes, billed at "
    "the smaller size's lower rate")
_OPT81_DOWNSIZE_UNSIZED_REASON = (
    "ci-speedup does not price runners; the smaller size bills at a lower "
    "per-minute rate")
_OPT81_DOWNSIZE_COST_EFFECT = (
    f"runner-cost saving: unsized ({_OPT81_DOWNSIZE_UNSIZED_REASON})")
_OPT81_DOWNSIZE_PINNED_ROUTE_RE = _re.compile(
    r"(?<![a-z0-9])(pin(ned)?|frozen|freeze|compat(ibility)?|legacy|release[sd]?|"
    r"publish(ing)?|deploy(s|ment)?)(?![a-z0-9])", _re.I)
_OPT81_COMPUTE_CATEGORIES = frozenset({"build", "test"})
from runner_trial import NON_COMPUTE_STEP_RE as _OPT81_NON_COMPUTE_STEP_RE  # noqa: E402
_OPT81_COVERED_FRAC = 0.5
_OPT81_CACHE_LEVER_MIN_S = 30.0
_OPT81_CHEAPER_STRUCTURAL = frozenset({"OPT70", "OPT71", "OPT72", "OPT73", "OPT74",
                                       "OPT78"})

_OPT81_DISCLOSURE = (
    "The publisher of this skill sells CI runners. This finding compares your own "
    "runs on runner classes you already use (A1), or names a class of lever and asks "
    "you to benchmark before believing any number (A2); it never prices a runner.")
_OPT81_RUNNER_MIN_UNKNOWN = (
    "unknown: a different runner class bills differently and this audit carries no "
    "rate table")
_OPT81_TITLE = "The Same Job Is Measurably Faster on Another Runner"
_OPT81_FIX_STRATEGY = "same-job-faster-on-another-runner"
_OPT81_WITHHELD_DOC_KEY = "opt81_withheld_candidates"
_OPT81_VERDICT_GATES = frozenset({
    "gap_below_floor",
    "different_operating_system",
    "different_architecture",
    "same_runner_class",
    "downsize_slowdown_above_limit",
    "downsize_pinned_or_compatibility_route",
    "downsize_runner_matrix",
    "a2_not_a_pull_request_workflow",
    "a2_not_on_the_merge_gating_critical_path",
    "a2_measured_runner_data_exists",
    "a2_not_on_a_standard_github_hosted_label",
    "a2_dominant_step_is_not_compute",
    "a2_dominant_step_waits_or_moves_bytes",
    "a2_cheaper_structural_lever_on_the_pole",
    "a2_credited_lever_covers_the_pole",
    "a2_sharding_lever_on_the_pole",
    "a2_cache_lever_on_the_pole",
    "a2_starsling_trial_is_suggested",
})

_OPT81_RUNNER_CLASSES: tuple[tuple["_re.Pattern[str]", str, str], ...] = (
    (_re.compile(r"^starsling-(ubuntu|linux)(?:(?:-[\w.]+)+?(-(?P<size>\d+))?)?$", _re.I),
     "starsling", "linux"),
    (_re.compile(r"^starsling-windows(?:(?:-[\w.]+)+?(-(?P<size>\d+))?)?$", _re.I),
     "starsling", "windows"),
    (_re.compile(r"^starsling-macos(?:(?:-[\w.]+)+?(-(?P<size>\d+))?)?$", _re.I),
     "starsling", "macos"),
    (_re.compile(r"^ubuntu-(latest|\d{2}\.\d{2})(-arm)?-(?P<size>\d+)-?cores?$", _re.I),
     "github-larger", "linux"),
    (_re.compile(r"^windows-(latest|\d{4}|11)(-arm)?-(?P<size>\d+)-?cores?$", _re.I),
     "github-larger", "windows"),
    (_re.compile(r"^macos-(latest|\d+)-(?P<size>x?large)$", _re.I), "github-larger", "macos"),
    (_re.compile(r"^ubuntu-slim$", _re.I), "github-slim", "linux"),
    (_re.compile(r"^ubuntu-(latest|\d{2}\.\d{2})(-arm)?$", _re.I),
     "github-standard", "linux"),
    (_re.compile(r"^windows-(latest|\d{4}|11-arm)$", _re.I), "github-standard", "windows"),
    (_re.compile(r"^macos-(latest|\d+)(-intel)?$", _re.I), "github-standard", "macos"),
)
_OPT81_RUNNER_ARCH:tuple[tuple["_re.Pattern[str]", str], ...] = (
    (_re.compile(r"(^|-)arm(64)?(-|$)", _re.I), "arm64"),
    (_re.compile(r"^macos-(latest|\d+)-xlarge$", _re.I), "arm64"),
    (_re.compile(r"^macos-(latest|\d+)-(large|intel)$", _re.I), "x64"),
    (_re.compile(r"^macos-([0-9]|1[0-3])$", _re.I), "x64"),
    (_re.compile(r"^macos-(latest|\d+)$", _re.I), "arm64"),
)
_OPT81_CLASS_DISPLAY = {
    "github-standard": "standard GitHub-hosted",
    "github-slim": "GitHub-hosted slim",
    "github-larger": "larger GitHub-hosted size",
    "starsling": "StarSling",
}


def _opt81_label_arch(tok: str) -> str:
    for rx, arch in _OPT81_RUNNER_ARCH:
        if rx.search(tok):
            return arch
    return "x64"


def _opt81_class_display(cls: str, size: str) -> str:
    base = _OPT81_CLASS_DISPLAY.get(cls, cls)
    if not size:
        return base
    return f"{base}, {size}" + (" cores" if size.isdigit() and cls == "github-larger"
                                else "")


def _opt81_runner_class(label: str | None) -> "tuple[str, str, str, str] | None":
    toks = [t for t in str(label or "").split() if t]
    if not toks:
        return None
    found: set[tuple[str, str, str, str]] = set()
    for tok in toks:
        for rx, cls, os_ in _OPT81_RUNNER_CLASSES:
            m = rx.match(tok)
            if m:
                size = str(m.groupdict().get("size") or "").lower()
                found.add((cls, os_, _opt81_label_arch(tok), size))
                break
    if "self-hosted" in {t.lower() for t in toks} and not any(
            f[0] == "starsling" for f in found):
        return None
    if len(found) != 1:
        return None
    return next(iter(found))


def _opt81_numeric_size_rank(
        runner_class: tuple[str, str, str, str]) -> int | None:
    size = runner_class[3]
    return int(size) if size.isdigit() and int(size) > 0 else None


def _opt81_size_stripped_label(label: str) -> str | None:
    out: list[str] = []
    for tok in str(label or "").split():
        for rx, _cls, _os in _OPT81_RUNNER_CLASSES:
            m = rx.match(tok)
            if m:
                if m.groupdict().get("size"):
                    tok = tok[:m.start("size")] + "<size>" + tok[m.end("size"):]
                break
        out.append(tok.lower())
    return " ".join(sorted(out)) or None


def _opt81_executed_steps(job: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for s in job.get("steps") or []:
        if not isinstance(s, dict):
            continue
        if str(s.get("conclusion") or "").lower() == "skipped":
            continue
        out.append(str(s.get("name") or ""))
    return out


def _opt81_step_sha(names: list[str]) -> str:
    import hashlib as _hashlib
    blob = "\n".join(names).encode("utf-8")
    return _hashlib.sha256(blob).hexdigest()[:16]


def _opt81_round(x: float) -> float:
    return round(float(x), 1)


def _opt81_is_runner_matrix(rows_a: list[dict[str, Any]],
                            rows_b: list[dict[str, Any]]) -> bool:
    ids_a = {r.get("run_id") for r in rows_a if r.get("run_id") is not None}
    ids_b = {r.get("run_id") for r in rows_b if r.get("run_id") is not None}
    shared = ids_a & ids_b
    return bool(shared) and 2 * len(shared) >= min(len(ids_a), len(ids_b))


def _opt81_utc(value: str) -> "_dt.datetime | None":
    t = _parse_dt(value) if value else None
    if t is not None and t.tzinfo is None:
        t = t.replace(tzinfo=_dt.timezone.utc)
    return t


def _opt81_time_span(rows: list[dict[str, Any]]) -> "tuple[str, str]":
    timed = [(_opt81_utc(str(r.get("at") or "")), str(r.get("at") or "")) for r in rows]
    if not timed or any(t is None for t, _s in timed):
        return ("", "")
    timed.sort(key=lambda ts: ts[0])
    return (timed[0][1], timed[-1][1])


def _opt81_spans_overlap(a: "tuple[str, str]", b: "tuple[str, str]") -> bool:
    a0, a1, b0, b1 = (_opt81_utc(x) for x in (*a, *b))
    if None in (a0, a1, b0, b1):
        return False
    return a0 <= b1 and b0 <= a1


def _detect_opt81_measured_runner_gap(
    wf_path: str,
    jobs_per_run: list[list[dict[str, Any]]],
    crit: dict[str, Any],
    start_idx: int,
    withheld: dict[str, int] | None = None,
    withheld_candidates: list[dict[str, Any]] | None = None,
    multi_label_jobs: "set[tuple[str, str]] | None" = None,
) -> list[dict[str, Any]]:
    def _no(gate: str, job: str | None = None, **ctx: Any) -> None:
        if withheld is not None:
            withheld[gate] = withheld.get(gate, 0) + 1
        if (job and withheld_candidates is not None
                and gate not in _OPT81_VERDICT_GATES):
            withheld_candidates.append({"workflow_file": wf_path, "job": job,
                                        "gate": gate, "half": "A1"})
        logger.debug("OPT81 A1 %s %s: withheld by %s%s", wf_path, job or "", gate,
                     (" " + " ".join(f"{k}={v!r}" for k, v in ctx.items())) if ctx else "")

    if not jobs_per_run:
        _no("no_sampled_runs")
        return []
    from runner_pricing import hosted_job

    by_job: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for run_jobs in jobs_per_run:
        for job in run_jobs or []:
            if not isinstance(job, dict):
                continue
            name = str(job.get("name") or "").strip()
            if not name:
                continue
            if str(job.get("conclusion") or "").lower() != "success":
                continue
            d = _job_duration_s(job)
            if d is None or d <= 0:
                continue
            label = _job_runner_label(job)
            if not label:
                continue
            steps = _opt81_executed_steps(job)
            by_job.setdefault(name, {}).setdefault(label, []).append({
                "run_id": job.get("run_id"),
                "job_id": job.get("id"),
                "label": label,
                "duration_s": _opt81_round(d),
                **({"github_hosted": True} if hosted_job(job) else {}),
                "step_list_sha": _opt81_step_sha(steps),
                "at": str(job.get("_run_created_at") or job.get("created_at")
                          or job.get("started_at") or ""),
                "_steps": steps,
            })

    long_pole_job = str(crit.get("long_pole_job") or "")
    out: list[dict[str, Any]] = []
    for name in sorted(by_job):
        labels = by_job[name]
        if len(labels) < 2:
            _no("job_ran_on_one_runner_label")
            continue
        if multi_label_jobs is not None:
            multi_label_jobs.add((wf_path, name))
        classified: dict[str, tuple[str, str, str, str]] = {}
        excluded: dict[str, int] = {}
        for label, rows in labels.items():
            rc = _opt81_runner_class(label)
            if rc is None:
                excluded[label] = len(rows)
                if withheld is not None:
                    withheld["unclassifiable_label_population_excluded"] = (
                        withheld.get("unclassifiable_label_population_excluded", 0) + 1)
            else:
                classified[label] = rc
        if len(classified) < 2:
            _no("runner_label_not_classifiable_by_size", name, excluded=excluded)
            continue
        standard_qualifying = sorted(
            (lb for lb in classified
             if len(labels[lb]) >= _OPT81_MIN_SAMPLES_PER_LABEL),
            key=lambda lb: (-len(labels[lb]), lb))
        downsize_qualifying = sorted(
            (lb for lb in classified
             if len(labels[lb]) >= _OPT81_DOWNSIZE_MIN_SAMPLES_PER_LABEL),
            key=lambda lb: (-len(labels[lb]), lb))
        if len(standard_qualifying) == 2:
            qualifying = standard_qualifying
        elif len(standard_qualifying) > 2:
            _no("more_than_two_qualifying_runner_labels", name,
                labels=standard_qualifying)
            continue
        elif len(downsize_qualifying) == 2:
            qualifying = downsize_qualifying
        elif len(downsize_qualifying) > 2:
            _no("more_than_two_qualifying_runner_labels", name,
                labels=downsize_qualifying)
            continue
        else:
            _no("fewer_than_min_samples_on_two_labels", name,
                n={lb: len(labels[lb]) for lb in classified})
            continue
        a, b = qualifying
        (cls_a, os_a, arch_a, size_a) = classified[a]
        (cls_b, os_b, arch_b, size_b) = classified[b]
        if os_a != os_b:
            _no("different_operating_system", name, a=a, b=b)
            continue
        if arch_a != arch_b:
            _no("different_architecture", name, a=a, b=b)
            continue
        if (cls_a, size_a) == (cls_b, size_b):
            _no("same_runner_class", name, a=a, b=b, cls=cls_a)
            continue
        matrix = _opt81_is_runner_matrix(labels[a], labels[b])
        span = {lb: _opt81_time_span(labels[lb]) for lb in (a, b)}
        if not matrix and not _opt81_spans_overlap(span[a], span[b]):
            _no("not_interleaved", name, a=span[a], b=span[b])
            continue
        shas = {r["step_list_sha"] for lb in (a, b) for r in labels[lb]}
        if len(shas) != 1:
            _no("step_lists_differ", name, distinct=len(shas))
            continue
        p50 = {lb: _percentile([r["duration_s"] for r in labels[lb]], 50)
               for lb in (a, b)}
        rank_a, rank_b = (_opt81_numeric_size_rank(classified[lb]) for lb in (a, b))
        downsize_candidate = (
            classified[a][0] == classified[b][0]
            and rank_a is not None and rank_b is not None and rank_a != rank_b
            and _opt81_size_stripped_label(a) == _opt81_size_stripped_label(b)
        )
        downsize_pair = False
        if downsize_candidate:
            small, large = (a, b) if rank_a < rank_b else (b, a)
            small_rank = rank_a if small == a else rank_b
            large_rank = rank_b if large == b else rank_a
            delta_frac = ((p50[small] - p50[large]) / p50[large]
                          if p50[large] > 0 else float("inf"))
            downsize_pair = abs(delta_frac) <= _OPT81_DOWNSIZE_MAX_ABS_DELTA_FRAC
            short = any(len(labels[lb]) < _OPT81_MIN_SAMPLES_PER_LABEL
                        for lb in (a, b))
            if not downsize_pair and short:
                _no("downsize_slowdown_above_limit", name,
                    delta_frac=round(delta_frac, 4))
                continue
            if downsize_pair and matrix:
                _no("downsize_runner_matrix", name)
                continue
            if downsize_pair and (_OPT81_DOWNSIZE_PINNED_ROUTE_RE.search(name)
                                  or _OPT81_DOWNSIZE_PINNED_ROUTE_RE.search(
                                      wf_path.rsplit("/", 1)[-1])):
                _no("downsize_pinned_or_compatibility_route", name)
                continue
        if downsize_pair:
            steps = labels[large][0]["_steps"]
            rows = [{k: v for k, v in r.items() if k != "_steps"}
                    for lb in (large, small) for r in labels[lb]]
            n_large, n_small = len(labels[large]), len(labels[small])
            cs, cm = classified[large], classified[small]
            effect = {"direction": "unsized",
                      "reason": _OPT81_DOWNSIZE_UNSIZED_REASON}
            evidence = (
                f"{_OPT81_DOWNSIZE_SAME_SPEED[:1].upper()}{_OPT81_DOWNSIZE_SAME_SPEED[1:]}"
                f". `{name}` ran the same "
                f"{len(steps)} step(s) on two explicit sizes of one runner class and "
                f"image: {n_large} successful run(s) on `{large}` at p50 "
                f"{p50[large]:.0f}s and {n_small} on the smaller `{small}` at p50 "
                f"{p50[small]:.0f}s ({abs(delta_frac):.1%} apart). Runner-minute and "
                f"cost effect: {_OPT81_DOWNSIZE_COST_EFFECT}. {_OPT81_DISCLOSURE}")
            me = _measured_evidence(
                ["Runner label", "Class", "Successful runs (n)", "p50", "Steps executed"],
                [[f"`{large}`", _opt81_class_display(cs[0], cs[3]), str(n_large),
                  f"{p50[large]:.0f}s", str(len(steps))],
                 [f"`{small}`", _opt81_class_display(cm[0], cm[3]), str(n_small),
                  f"{p50[small]:.0f}s", str(len(steps))]],
                summary=evidence,
                note=("The two interleaved distributions execute the same steps. "
                      "Downsize only ordinary routes; retain pinned, frozen, "
                      "compatibility and release routes, and verify memory, reliability, "
                      "work coverage and latency before switching."))
            f = _new_finding(
                "OPT81", "MEDIUM", "A Smaller Runner Is About as Fast", wf_path,
                name, evidence, _OPT81_FIX_STRATEGY,
                _catalog_anchor("OPT81", _OPT81_TITLE), start_idx + len(out) + 1,
                wc_p50=0.0, rm=None,
                size_note=(f"{_OPT81_DOWNSIZE_COST_EFFECT}; no wall-clock credit"),
                realization="none", measured_evidence=me)
            f["sizing_basis"] = "measured"
            f["runner_cost_effect"] = effect
            f["runner_min_unsized_reason"] = _OPT81_DOWNSIZE_UNSIZED_REASON
            f["faster_runner"] = {
                "kind": "opt81_downsize", "half": "A1", "job": name,
                "workflow_file": wf_path,
                "large": {"label": large, "class": cs[0], "os": cs[1],
                          "arch": cs[2], "size": cs[3],
                          "p50_s": _opt81_round(p50[large]), "n": n_large,
                          "first_run_at": span[large][0], "last_run_at": span[large][1]},
                "small": {"label": small, "class": cm[0], "os": cm[1],
                          "arch": cm[2], "size": cm[3],
                          "p50_s": _opt81_round(p50[small]), "n": n_small,
                          "first_run_at": span[small][0], "last_run_at": span[small][1]},
                "large_size_rank": large_rank, "small_size_rank": small_rank,
                "slowdown_frac": round(delta_frac, 4),
                "max_abs_delta_frac": _OPT81_DOWNSIZE_MAX_ABS_DELTA_FRAC,
                "min_samples_per_label": _OPT81_DOWNSIZE_MIN_SAMPLES_PER_LABEL,
                "step_list_sha": next(iter(shas)), "step_names": list(steps),
                "rows": rows, "excluded_labels": dict(sorted(excluded.items())),
                "runner_matrix": matrix, "runner_cost_effect": dict(effect),
                "disclosure": _OPT81_DISCLOSURE,
            }
            out.append(f)
            continue

        if any(len(labels[lb]) < _OPT81_MIN_SAMPLES_PER_LABEL for lb in (a, b)):
            _no("fewer_than_min_samples_on_two_labels", name,
                n={lb: len(labels[lb]) for lb in classified})
            continue
        slow, fast = (a, b) if (p50[a], a) >= (p50[b], b) else (b, a)
        if p50[slow] == p50[fast]:
            _no("gap_below_floor", name)
            continue
        gap = p50[slow] - p50[fast]
        floor = max(_OPT81_MIN_GAP_S, _OPT81_MIN_GAP_FRAC * p50[slow])
        if gap < floor:
            _no("gap_below_floor", name, gap=round(gap, 1), floor=round(floor, 1))
            continue

        is_pole = name == long_pole_job
        pole_label = str((crit.get("job_runner") or {}).get(name) or "")
        n_slow, n_fast = len(labels[slow]), len(labels[fast])
        if matrix:
            credited = 0.0
            credit_reason = ("a runner matrix: every run executes both legs; the "
                             "slower leg sets this workflow's wait, and the audit "
                             "does not know why the matrix runs both")
        elif not is_pole:
            credited = 0.0
            credit_reason = "the job is not this workflow's long pole"
        elif n_slow == n_fast:
            credited = 0.0
            credit_reason = ("the job is this workflow's long pole, but neither label "
                             "runs it more often (an exact tie), so its median is not "
                             "the slower label's")
        elif n_slow < n_fast:
            credited = 0.0
            credit_reason = ("the job is this workflow's long pole, but it already runs "
                             "on the faster label more often, so its median does not "
                             "move")
        elif slow != pole_label:
            credited = 0.0
            credit_reason = (
                f"the job is this workflow's long pole, but its median is measured on "
                f"`{pole_label or '?'}`, the label it runs on most across every run "
                f"and outcome; `{slow}` is not the population the pole's median "
                "describes, so moving its runs does not move the wait")
            if withheld is not None:
                withheld["slow_label_is_not_the_poles_population"] = (
                    withheld.get("slow_label_is_not_the_poles_population", 0) + 1)
        else:
            pre = bound_within_workflow(
                gap, WallClockContext(workflow=wf_path, crit=crit,
                                      affected_jobs=(name,)))
            credited = float(pre.value)
            credit_reason = (pre.reason or
                             "the job is this workflow's long pole and runs on the "
                             "slower label more often than on the faster one")
        credited = round(max(credited, 0.0), 1)

        steps = labels[slow][0]["_steps"]
        rows = [{k: v for k, v in r.items() if k != "_steps"}
                for lb in (slow, fast) for r in labels[lb]]
        cs, cf = classified[slow], classified[fast]
        evidence = (
            f"`{name}` ran on two runner classes in runs this repository already made: "
            f"{n_fast} successful run(s) on `{fast}` ({_opt81_class_display(cf[0], cf[3])}) "
            f"at p50 {p50[fast]:.0f}s, and {n_slow} on `{slow}` "
            f"({_opt81_class_display(cs[0], cs[3])}) at p50 {p50[slow]:.0f}s, executing the "
            f"same {len(steps)} step(s) on both. The `{fast}` runs are {gap:.0f}s "
            f"faster at the median (floor: the larger of {_OPT81_MIN_GAP_S:.0f}s and "
            f"{_OPT81_MIN_GAP_FRAC:.0%} of the slower median). Runner-minute effect: "
            f"{_OPT81_RUNNER_MIN_UNKNOWN}. {_OPT81_DISCLOSURE}")
        me = _measured_evidence(
            ["Runner label", "Class", "Successful runs (n)", "p50", "Steps executed"],
            [[f"`{slow}`", _opt81_class_display(cs[0], cs[3]), str(n_slow),
              f"{p50[slow]:.0f}s", str(len(steps))],
             [f"`{fast}`", _opt81_class_display(cf[0], cf[3]), str(n_fast),
              f"{p50[fast]:.0f}s", str(len(steps))]],
            summary=evidence,
            note=("Both distributions come from this repository's own sampled "
                  "successful runs; nothing is projected or benchmarked by the audit. "
                  "GUARDRAIL: before moving the job, find out why some runs used "
                  f"`{slow}` (a fork pull request, an event or a matrix condition can "
                  "select the label on purpose), keep every step the job runs today, "
                  "and confirm the faster class is available to every event that "
                  "runs this job. A different runner class bills differently and this "
                  "audit carries no rate table, so check the cost with whoever pays "
                  f"for CI. {_OPT81_DISCLOSURE}"))
        f = _new_finding(
            "OPT81", "MEDIUM", _OPT81_TITLE, wf_path, name, evidence,
            _OPT81_FIX_STRATEGY, _catalog_anchor("OPT81", _OPT81_TITLE),
            start_idx + len(out) + 1, wc_p50=credited, rm=None,
            size_note=(f"wall-clock: {credit_reason}; runner-minutes: "
                       f"{_OPT81_RUNNER_MIN_UNKNOWN}"),
            realization="direct" if credited > 0 else "none",
            measured_evidence=me)
        f["sizing_basis"] = "measured"
        f["faster_runner"] = {
            "kind": "opt81_measured",
            "half": "A1",
            "job": name,
            "workflow_file": wf_path,
            "slow": {"label": slow, "class": cs[0], "os": cs[1], "arch": cs[2],
                     "size": cs[3], "p50_s": _opt81_round(p50[slow]), "n": n_slow,
                     "first_run_at": span[slow][0], "last_run_at": span[slow][1]},
            "fast": {"label": fast, "class": cf[0], "os": cf[1], "arch": cf[2],
                     "size": cf[3], "p50_s": _opt81_round(p50[fast]), "n": n_fast,
                     "first_run_at": span[fast][0], "last_run_at": span[fast][1]},
            "gap_s": _opt81_round(gap),
            "floor_s": _opt81_round(floor),
            "min_gap_s": _OPT81_MIN_GAP_S,
            "min_gap_frac": _OPT81_MIN_GAP_FRAC,
            "min_samples_per_label": _OPT81_MIN_SAMPLES_PER_LABEL,
            "step_list_sha": next(iter(shas)),
            "step_names": list(steps),
            "rows": rows,
            "excluded_labels": dict(sorted(excluded.items())),
            "job_is_workflow_long_pole": is_pole,
            "pole_runner_label": pole_label,
            "runner_matrix": matrix,
            "credited_pre_cascade_s": credited,
            "credit_reason": credit_reason,
            "runner_min_saving_basis": _OPT81_RUNNER_MIN_UNKNOWN,
            "disclosure": _OPT81_DISCLOSURE,
        }
        out.append(f)
    return out


def _opt81_jobs_match(job: str, target: str) -> bool:
    return bool(job) and bool(target) and (
        job == target or _struct_toks(job) == _struct_toks(target))


def _detect_opt81_runner_size_advisory(
    wf_path: str,
    jobs_per_run: list[list[dict[str, Any]]],
    crit: dict[str, Any],
    is_pr: bool,
    poles: list[dict[str, Any]],
    findings: list[dict[str, Any]],
    opt79_uncredited: list[dict[str, Any]],
    multi_label_jobs: "set[tuple[str, str]]",
    start_idx: int,
    withheld: dict[str, int] | None = None,
    withheld_candidates: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    def _no(gate: str, job: str | None = None, **ctx: Any) -> None:
        if withheld is not None:
            withheld[gate] = withheld.get(gate, 0) + 1
        if (job and withheld_candidates is not None
                and gate not in _OPT81_VERDICT_GATES):
            withheld_candidates.append({"workflow_file": wf_path, "job": job,
                                        "gate": gate, "half": "A2"})
        logger.debug("OPT81 A2 %s %s: withheld by %s%s", wf_path, job or "", gate,
                     (" " + " ".join(f"{k}={v!r}" for k, v in ctx.items())) if ctx else "")

    name = str(crit.get("long_pole_job") or "")
    if not name or not jobs_per_run:
        _no("a2_no_long_pole")
        return []
    if not is_pr:
        _no("a2_not_a_pull_request_workflow")
        return []
    wf_base = _wf_basename(wf_path)
    on_path = any(
        _wf_basename(str(p.get("workflow_file") or "")) == wf_base
        and _opt81_jobs_match(str(p.get("job") or ""), name)
        for p in poles or [])
    if not on_path:
        _no("a2_not_on_the_merge_gating_critical_path")
        return []
    if (wf_path, name) in multi_label_jobs:
        _no("a2_measured_runner_data_exists")
        return []
    instances = [j for run in jobs_per_run for j in (run or [])
                 if isinstance(j, dict) and str(j.get("name") or "") == name]
    decomp = _measured_decomposition(_decompose_job_steps(
        instances, bimodal=(crit.get("job_bimodal") or {}).get(name)))
    if decomp is None:
        _no("a2_dominant_step_unresolved", name)
        return []
    dom_step = str(decomp.get("dominant_step") or "")
    dom_cat = str(decomp.get("dominant_category") or "")
    if dom_cat not in _OPT81_COMPUTE_CATEGORIES:
        _no("a2_dominant_step_is_not_compute", category=dom_cat)
        return []
    if _OPT81_NON_COMPUTE_STEP_RE.search(dom_step):
        _no("a2_dominant_step_waits_or_moves_bytes", step=dom_step)
        return []
    label = str((crit.get("job_runner") or {}).get(name) or "")
    rc = _opt81_runner_class(label)
    if rc is None or rc[0] != "github-standard":
        _no("a2_not_on_a_standard_github_hosted_label", label=label)
        return []

    job_p50 = float((crit.get("job_p50") or {}).get(name) or 0.0)

    def _on_job(f: dict[str, Any]) -> bool:
        if _wf_basename(str(f.get("workflow_file") or "")) != wf_base:
            return False
        return any(_opt81_jobs_match(str(j), name) for j in (f.get("affected_jobs") or []))

    others = [f for f in findings if str(f.get("pattern")) != "OPT81" and _on_job(f)]
    structural = sorted({str(f.get("pattern")) for f in others
                         if str(f.get("pattern")) in _OPT81_CHEAPER_STRUCTURAL})
    if structural:
        _no("a2_cheaper_structural_lever_on_the_pole", patterns=structural)
        return []
    best = 0.0
    best_pat = ""
    for f in others:
        if f.get("pattern") in _PRESTART_AXIS_PATTERNS or f.get("advisory"):
            continue
        try:
            s = float(f.get("wall_clock_p50_s") or 0.0)
        except (TypeError, ValueError):
            s = 0.0
        if s > best:
            best, best_pat = s, str(f.get("pattern"))
    if job_p50 > 0 and best >= _OPT81_COVERED_FRAC * job_p50:
        _no("a2_credited_lever_covers_the_pole", pattern=best_pat, saving=best)
        return []
    if any(str(f.get("pattern")) == "OPT24" for f in others):
        _no("a2_sharding_lever_on_the_pole")
        return []
    cache_hits = [f for f in others if str(f.get("pattern")) == "OPT79"
                  and float(f.get("wall_clock_p50_s") or 0.0) >= _OPT81_CACHE_LEVER_MIN_S]
    cache_hits += [r for r in (opt79_uncredited or [])
                   if isinstance(r, dict)
                   and _wf_basename(str(r.get("workflow_file") or "")) == wf_base
                   and _opt81_jobs_match(str(r.get("job") or ""), name)
                   and float(r.get("waste_s") or 0.0) >= _OPT81_CACHE_LEVER_MIN_S]
    if cache_hits:
        _no("a2_cache_lever_on_the_pole")
        return []

    has_opt75 = any(str(f.get("pattern")) == "OPT75" for f in others)
    has_opt83 = any(str(f.get("pattern")) == "OPT83" for f in others)
    has_opt84 = any(str(f.get("pattern")) == "OPT84" for f in others)
    checked = [
        {"lever": ("structural: scope, de-trigger, warm build cache, shared step, "
                   "trust-boundary cold work, per-file test isolation ("
                   + ", ".join(sorted(_OPT81_CHEAPER_STRUCTURAL)) + ")"),
         "patterns": sorted(_OPT81_CHEAPER_STRUCTURAL), "applies": False,
         "why": ("no finding of these patterns is on this job"
                 + ("; only the generic decompose lever (OPT75) applies, and it "
                    "renders first" if has_opt75 else "")
                 + ("; the uncredited independent-steps lever (OPT83) is on this "
                    "job and renders first" if has_opt83 else "")
                 + ("; the uncredited tool-swap lever (OPT84) is on this job and "
                    "renders first" if has_opt84 else ""))},
        {"lever": "a credited fix already on this job", "patterns": [],
         "applies": False,
         "why": "no finding credits wall-clock on this job at half its median or more"},
        {"lever": "sharding", "patterns": ["OPT24"], "applies": False,
         "why": "no sharding finding fired on this job"},
        {"lever": "a cache that costs more than it saves", "patterns": ["OPT79"],
         "applies": False,
         "why": "no net-negative cache measured on this job at the cache-lever bar"},
        {"lever": "log-level leaves (cache miss, isolation, shard imbalance)",
         "patterns": [], "applies": None,
         "why": ("decided when the report is rendered, against the drilled pole's "
                 "log; a matched leaf holds this advisory back")},
    ]
    evidence = (
        f"`{name}` is the merge-gating long pole of this pull-request workflow; its "
        f"dominant step `{dom_step}` is compute ({dom_cat}); it runs on the standard "
        f"GitHub-hosted label `{label}`. No cheaper lever found: no structural scope, "
        "de-trigger, cache-warm, shared-step, trust-boundary or test-isolation "
        "lever, no sharding finding, no net-negative cache, and no credited fix on "
        "this job at half its median or more; the remaining cost is compute. A "
        "different or larger runner class is the lever left (benchmark required), "
        f"and this audit attaches no number to it. {_OPT81_DISCLOSURE}")
    me = _measured_evidence(
        ["Job", "Runner label", "Class", "Dominant step", "Category"],
        [[f"`{name}`", f"`{label}`", _OPT81_CLASS_DISPLAY["github-standard"],
          f"`{dom_step}`", dom_cat]],
        summary=evidence,
        note=("GUARDRAIL: benchmark on a branch before believing any speed-up, and "
              "keep every step the job runs today. " + _OPT81_DISCLOSURE))
    f = _new_finding(
        "OPT81", "LOW", _OPT81_TITLE, wf_path, name, evidence,
        _OPT81_FIX_STRATEGY, _catalog_anchor("OPT81", _OPT81_TITLE),
        start_idx + 1, wc_p50=None, rm=None,
        size_note="advisory, uncredited: benchmark required; this audit attaches no number",
        realization="none", measured_evidence=me)
    f["advisory"] = True
    f["sizing_basis"] = "advisory"
    f["risk"] = "MEDIUM"
    f["guardrail"] = (
        "Benchmark on a branch before believing any speed-up. Keep every step the "
        "job runs today: the comparison is only meaningful if the work is identical. "
        "A different runner class bills differently; check the cost with whoever "
        "pays for CI before switching.")
    f["rollout"] = (
        "Run the job on the candidate runner on a branch for several runs beside the "
        "current label, compare the medians, and switch only the jobs the benchmark "
        "shows are faster. Keep the old label one revert away.")
    f["faster_runner"] = {
        "kind": "opt81_advisory",
        "half": "A2",
        "job": name,
        "workflow_file": wf_path,
        "runner_label": label,
        "runner_class": rc[0],
        "dominant_step": dom_step,
        "dominant_category": dom_cat,
        "benchmark_required": True,
        "cheaper_levers_checked": checked,
        "disclosure": _OPT81_DISCLOSURE,
    }
    return [f]


_OPT82_MIN_LINT_P50_S = 60.0
_OPT82_WITHHELD_DOC_KEY = "opt82_withheld_candidates"
_OPT82_VERDICT_GATES = frozenset({
    "lint_job_never_ran_in_sample",
    "lint_job_below_cost_threshold",
    "type_aware_parsing_off",
})
_OPT82_HELD_BACK_GATES = frozenset({
    "lint_script_unresolvable",
    "lint_step_cd_untraceable",
    "lint_step_uses_runtime_expression",
    "lint_delegated_to_unread_tool",
    "package_json_unreadable",
    "type_aware_lint_scan_missing",
    "type_aware_config_reader_failed",
    "eslint_config_walk_incomplete",
    "no_eslint_config_found",
    "eslint_config_unreadable",
    "eslint_config_lookup_ambiguous",
    "type_aware_setting_unresolvable",
    "shared_config_unfollowable",
    "config_import_unfollowed",
    "type_aware_rule_without_parser_setting",
    "rule_setting_unresolvable",
    "no_enumerable_type_aware_rule",
})
_OPT82_WORKFLOW_GATES = frozenset({"workflow_yaml_unparsed"})
_OPT82_DELEGATORS = frozenset({
    "turbo", "nx", "lerna", "make", "next", "run-p", "run-s", "npm-run-all",
    "npm-run-all2", "node", "moon", "rush", "wireit", "tsx", "ts-node", "ultra"})
_OPT82_ESLINT_PER_FILE_LOOKUP_MAJOR = 10
_OPT82_MAX_SCRIPT_DEPTH = 5
_OPT82_SEGMENT_SPLIT_RE = _re.compile(r"&&|\|\||;|\||\n")
_OPT82_SCOPE_FLAGS = frozenset({"--workspace", "-w", "--workspaces", "-ws",
                                "--filter", "-F", "--prefix", "-C", "--cwd",
                                "--dir", "-r", "--recursive"})
_OPT82_PM_BUILTINS = frozenset({
    "install", "i", "ci", "add", "remove", "rm", "exec", "dlx", "x", "test", "t",
    "run", "run-script", "init", "publish", "pack", "audit", "outdated", "update",
    "up", "upgrade", "link", "unlink", "why", "list", "ls", "config", "set",
    "store", "rebuild", "prune", "dedupe", "env", "info", "version", "create",
    "workspace", "workspaces", "global", "cache", "node", "help", "start",
    "--version", "-v"})
_OPT82_CACHE_FLAGS_WITH_VALUE = frozenset({"--cache-location", "--cache-strategy"})


def _opt82_tokens_and_env(segment: str) -> tuple[list[str], tuple[str, ...]]:
    import shlex
    try:
        toks = shlex.split(segment)
    except ValueError:
        toks = segment.split()
    env: list[str] = []
    while toks and _re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", toks[0]):
        env.append(toks.pop(0))     # leading `VAR=value` assignments
    return toks, tuple(env)


def _opt82_tokens(segment: str) -> list[str]:
    toks, _env = _opt82_tokens_and_env(segment)
    return toks


def _opt82_effective_env(
        inherited: "tuple[str, ...] | None", local: tuple[str, ...],
) -> "tuple[str, ...] | None":
    if inherited is None:
        return None
    values: dict[str, str] = {}
    for assignment in inherited + local:
        name, separator, value = assignment.partition("=")
        if separator:
            if "$" in value or "`" in value or value.startswith("~"):
                return None
            values[name] = value
    return tuple(f"{name}={values[name]}" for name in sorted(values))


_OPT82_EXEC_PREFIXES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("npm", "exec", "--"), "npx"), (("npm", "exec"), "npx"),
    (("pnpm", "exec"), "pnpm exec"), (("pnpm", "dlx"), "pnpm dlx"),
    (("yarn", "exec"), "yarn"), (("yarn", "dlx"), "yarn dlx"), (("bun", "x"), "bunx"),
    (("npx",), "npx"), (("bunx",), "bunx"), (("yarn",), "yarn"))
_OPT82_RUNNER_BY_PM = {"npm": "npx", "pnpm": "pnpm exec", "yarn": "yarn", "bun": "bunx"}


def _opt82_exec_call(toks: list[str], runner: str = "npx"
                     ) -> "tuple[list[str], str, str | None]":
    t = list(toks)
    call: "str | None" = None
    for prefix, r in _OPT82_EXEC_PREFIXES:
        if tuple(t[:len(prefix)]) != prefix:
            continue
        t, runner = t[len(prefix):], r
        npx = prefix[0] in ("npx", "npm")
        while t and t[0].startswith("-") and t[0] != "--":
            flag = t.pop(0)                # `npx --no-install eslint`
            if flag in ("-p", "--package") and t:
                t.pop(0)                   # its value names a package, not the command
            elif npx and flag in ("-c", "--call") and t:
                call = t.pop(0)
            elif npx and flag.startswith("--call="):
                call = flag.split("=", 1)[1]
        if t[:1] == ["--"]:
            t = t[1:]
        break
    return t, runner, call


def _opt82_eslint_args(toks: list[str]) -> "list[str] | None":
    t, _runner, _call = _opt82_exec_call(toks)
    if t and _re.fullmatch(r"eslint(?:@[\w.^~<>=*-]+)?", t[0].rsplit("/", 1)[-1]):
        return t[1:]
    return None


def _opt82_delegator(toks: list[str]) -> "str | None":
    t = list(toks)
    for prefix in (["npm", "exec", "--"], ["npm", "exec"], ["pnpm", "exec"],
                   ["pnpm", "dlx"], ["yarn", "exec"], ["yarn", "dlx"], ["bun", "x"],
                   ["npx"], ["bunx"], ["yarn"], ["pnpm"]):
        if t[:len(prefix)] == prefix:
            t = t[len(prefix):]
            while t and t[0].startswith("-") and t[0] != "--":
                t = t[1:]
            if t[:1] == ["--"]:
                t = t[1:]
            break
    name = t[0].rsplit("/", 1)[-1].split("@", 1)[0] if t else ""
    return name if name in _OPT82_DELEGATORS else None


def _opt82_cd(wd: str, target: str) -> "str | None":
    import posixpath
    import shlex
    try:
        toks = shlex.split(target)
    except ValueError:
        return None
    if len(toks) != 1 or "${{" in target:
        return None
    t = toks[0]
    if t.startswith(("/", "~", "-")) or "$" in t or "`" in t:
        return None
    p = posixpath.normpath(posixpath.join(wd, t) if wd else t)
    if p == ".":
        return ""
    if p == ".." or p.startswith("../"):
        return None
    return p


def _opt82_forwarded_args(toks: list[str], name: str) -> list[str]:
    try:
        rest = toks[toks.index(name, 1) + 1:]
    except ValueError:
        return []
    if toks[0] == "npm":
        return rest[rest.index("--") + 1:] if "--" in rest else []
    return rest[1:] if rest[:1] == ["--"] else rest


def _opt82_script_ref(toks: list[str], scripts: "dict[str, str] | None",
                      any_name: bool = False,
                      effective: "dict[str, str] | None" = None,
                      ) -> "tuple[str, bool] | None":
    if not toks:
        return None
    pm, rest = toks[0], toks[1:]
    if pm not in ("npm", "pnpm", "yarn", "bun"):
        return None
    scoped = any(r.split("=", 1)[0] in _OPT82_SCOPE_FLAGS for r in rest)
    clean: list[str] = []
    skip = False
    for r in rest:
        if skip:
            skip = False
            continue
        if r in _OPT82_SCOPE_FLAGS and r not in ("-r", "--recursive", "--workspaces", "-ws"):
            skip = True
            continue
        if not r.startswith("-"):
            clean.append(r)
    args = clean
    if not args:
        return None
    if pm == "yarn" and args[0] in ("workspace", "workspaces"):
        tail = args[2:] if args[0] == "workspace" else args[1:]
        tail = [a for a in tail if a not in ("run", "foreach")]
        return (tail[0], True) if tail else None
    if args[0] in ("run", "run-script"):
        return (args[1], scoped) if len(args) > 1 else None
    if pm == "npm" or args[0] in _OPT82_PM_BUILTINS:
        return None
    if scripts is not None and args[0] in scripts:
        return args[0], scoped
    if any_name:
        if pm == "pnpm" and args[0] in ("recursive", "m", "multi"):
            return args[0], True
        is_file = "/" in args[0] or args[0].startswith(".") or ":" in args[0] or bool(
            _re.search(r"\.(?:[cm]?[jt]sx?|sh)$", args[0]))
        if (effective is not None and not scoped and not is_file
                and args[0] not in effective):
            return None
        return args[0], scoped
    if "lint" in args[0].lower():
        return args[0], scoped
    return None


@dataclass
class ResolvedLeaves:
    leaves: list
    unresolved: list
    verdict: "tuple | None" = None
    walk_complete: bool = True
    nx_project_root: Path | None = None


def _resolve_run_leaves(cmd: str, wd: str, scripts_by_dir: dict[str, dict[str, str]],
                        scripts_unreadable: "frozenset[str]" = frozenset(), *,
                        relevant: "Callable[[str], bool] | None" = None,
                        stop: "Callable[..., tuple | None] | None" = None,
                        chain: "list[str] | None" = None, depth: int = 0,
                        runner: str = "npx",
                        walk_complete: bool = True,
                        nx_project_root: Path | None = None) -> ResolvedLeaves:
    acc = ResolvedLeaves([], [], walk_complete=walk_complete,
                         nx_project_root=nx_project_root)
    acc.verdict = _rl_walk(cmd, wd, scripts_by_dir, scripts_unreadable, relevant,
                           stop, chain, depth, runner, acc)
    return acc


_RL_NON_JS_DELEGATORS = frozenset({"make"})
_RL_SHELL_KEYWORDS = frozenset({"if", "then", "else", "elif", "do", "while",
                                "until", "!"})
_RL_TASK_RUNNER_VALUE_FLAGS: dict[str, frozenset[str]] = {
    "turbo": frozenset({"--filter", "-F", "--scope", "--ignore", "--concurrency",
                        "--cache-dir", "--output-logs", "--log-order", "--log-prefix",
                        "--env-mode", "--team", "--token", "--global-deps",
                        "--remote-cache-timeout", "--cache-workers", "--cache",
                        "--ui", "--since"}),
    "lerna": frozenset({"--scope", "--ignore", "--concurrency", "--since",
                        "--npm-client", "--profile-location"}),
    "pnpm": frozenset({"--filter", "-F", "--workspace-concurrency", "--reporter",
                       "--test-pattern", "--changed-files-ignore-pattern"}),
}


def _rl_task_runner(toks: list[str]
                    ) -> "tuple[str, list[str] | None, list[str]] | None":
    t = list(toks)
    pm = t[0] if t else ""
    for prefix in (["npm", "exec", "--"], ["npm", "exec"], ["pnpm", "exec"],
                   ["pnpm", "dlx"], ["yarn", "exec"], ["yarn", "dlx"],
                   ["bun", "x"], ["npx"], ["bunx"], ["yarn"], ["pnpm"]):
        if t[:len(prefix)] == prefix:
            t = t[len(prefix):]
            if prefix in (["yarn"], ["pnpm"]):
                break                      # a flag here is the package manager's
            while t and t[0].startswith("-") and t[0] != "--":
                t = t[1:]
            if t[:1] == ["--"]:
                t = t[1:]
            break
    tool = t[0].rsplit("/", 1)[-1].split("@", 1)[0] if t else ""
    if tool in ("turbo", "nx", "lerna"):
        rest = t[1:]
    elif pm == "pnpm" and any(a.split("=", 1)[0] in ("-r", "--recursive", "--filter",
                                                     "-F") for a in toks[1:]):
        rest, tool = list(toks[1:]), "pnpm"
    else:
        return None
    fwd: list[str] = []
    if "--" in rest:
        i = rest.index("--")
        rest, fwd = rest[:i], rest[i + 1:]
    if tool == "nx":
        if not rest or rest[0] not in ("run-many", "affected"):
            return tool, None, fwd
        tasks: list[str] = []
        grab = False
        for a in rest[1:]:
            key, eq, val = a.partition("=")
            if key in ("-t", "--target", "--targets"):
                if eq:
                    tasks += [x for x in val.split(",") if x]
                    grab = False
                else:
                    grab = True
                continue
            if a.startswith("-"):
                grab = False
                continue
            if grab:
                tasks += [x for x in a.split(",") if x]
        return tool, (tasks or None), fwd
    flags = _RL_TASK_RUNNER_VALUE_FLAGS[tool]
    pos: list[str] = []
    skip = False
    for a in rest:
        if skip:
            skip = False
            continue
        if a.startswith("-"):
            if a in flags:
                skip = True
            if tool == "pnpm" and a.split("=", 1)[0] in ("-C", "--dir", "--prefix"):
                return tool, None, fwd           # moves to another directory
            continue
        pos.append(a)
    if tool == "lerna":
        if pos[:1] != ["run"]:
            return tool, None, fwd
        pos = pos[1:]
    elif tool == "turbo":
        if pos[:1] == ["run"]:
            pos = pos[1:]
    else:                                         # pnpm -r / --filter
        if pos[:1] in (["run"], ["run-script"]):
            pos = pos[1:2]
        elif pos and pos[0] in _OPT82_PM_BUILTINS:
            return tool, None, fwd               # `exec`, `test`, `install` ...
        else:
            pos = pos[:1]
    if not pos or any(p.startswith("/") or "$" in p for p in pos):
        return tool, None, fwd
    return tool, pos, fwd


_RL_UNWALKED_DIRS = frozenset({"node_modules", "dist", "coverage", "__pycache__",
                               "build", "out", "vendor", "target"})

_OPT105_MIN_DUPLICATE_STEP_S = 20.0
_OPT105_MIN_JOB_SHARE = 0.15
_OPT105_YAML_MAX_NODES = 10_000
_OPT105_YAML_MAX_DEPTH = 100
_OPT105_HOOK_NAMES = frozenset({
    "applypatch-msg", "pre-applypatch", "post-applypatch", "pre-commit",
    "pre-merge-commit", "prepare-commit-msg", "commit-msg", "post-commit",
    "pre-rebase", "post-checkout", "post-merge", "pre-push", "pre-receive",
    "update", "proc-receive", "post-receive", "post-update",
    "reference-transaction", "push-to-checkout", "pre-auto-gc", "post-rewrite",
    "sendemail-validate", "fsmonitor-watchman", "p4-changelist",
    "p4-prepare-changelist", "p4-post-changelist", "p4-pre-submit",
    "post-index-change",
})


def _opt105_config_commands(root: "Path | None") -> list[tuple[str, str, str]]:
    if root is None:
        return []
    out: list[tuple[str, str, str]] = []
    try:
        resolved_root = root.resolve()
    except OSError:
        return []

    def _read(path: Path) -> "str | None":
        try:
            resolved = path.resolve()
            if (not resolved.is_relative_to(resolved_root)
                    or not resolved.is_file()
                    or resolved.stat().st_size > 1_000_000):
                return None
            return resolved.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return None

    def _shell_dir(name: str) -> None:
        folder = root / name
        try:
            paths = sorted(folder.iterdir()) if folder.is_dir() else []
        except OSError:
            paths = []
        for path in paths:
            if path.name not in _OPT105_HOOK_NAMES:
                continue
            text = _read(path)
            if text is None:
                continue
            lines = []
            for line in text.splitlines():
                stripped = line.strip()
                if (not stripped or stripped.startswith(("#", ". ", "source "))
                        or stripped.startswith("#!/")):
                    continue
                lines.append(stripped)
            if lines:
                out.append((path.relative_to(root).as_posix(), "\n".join(lines), ""))

    _shell_dir(".husky")
    _shell_dir(".githooks")

    def _yaml_commands(path: Path, keys: frozenset[str], *, lefthook: bool = False) -> None:
        text = _read(path)
        if text is None:
            return
        try:
            import yaml
            doc = yaml.safe_load(text)
        except Exception:  # malformed config is unknown, never a finding
            return

        rows: list[tuple[str, str, str]] = []
        seen: set[int] = set()
        visits = 0
        exceeded = False

        def _walk(value: Any, key: str = "", working_directory: str = "",
                  depth: int = 0) -> None:
            nonlocal visits, exceeded
            if exceeded:
                return
            if depth > _OPT105_YAML_MAX_DEPTH:
                exceeded = True
                return
            if isinstance(value, (dict, list)) and id(value) in seen:
                return
            if visits >= _OPT105_YAML_MAX_NODES:
                exceeded = True
                return
            visits += 1
            if isinstance(value, dict):
                identity = id(value)
                seen.add(identity)
                if lefthook and any(value.get(gate) not in (None, False)
                                    for gate in ("skip", "only")):
                    return
                local_directory = working_directory
                if lefthook and isinstance(value.get("root"), str):
                    raw_directory = str(value["root"])
                    if "${{" in raw_directory:
                        return
                    local_directory = _opt82_norm_dir(raw_directory)
                    local_directory = (_posixpath.normpath(local_directory)
                                       if local_directory else "")
                    if (local_directory == ".."
                            or local_directory.startswith("../")):
                        return
                    local_directory = "" if local_directory == "." else local_directory
                for child_key, child in value.items():
                    if (lefthook and depth == 0
                            and str(child_key) not in _OPT105_HOOK_NAMES):
                        continue
                    _walk(child, str(child_key), local_directory, depth + 1)
            elif isinstance(value, list):
                identity = id(value)
                seen.add(identity)
                for child in value:
                    _walk(child, key, working_directory, depth + 1)
            elif key in keys and isinstance(value, str) and value.strip():
                rows.append((path.relative_to(root).as_posix(), value.strip(),
                             working_directory))

        _walk(doc)
        if not exceeded:
            out.extend(rows)

    def _pre_commit_commands(path: Path) -> None:
        text = _read(path)
        if text is None:
            return
        try:
            import shlex
            import yaml
            doc = yaml.safe_load(text)
        except Exception:
            return
        repos = doc.get("repos") if isinstance(doc, dict) else None
        if not isinstance(repos, list) or len(repos) > _OPT105_YAML_MAX_NODES:
            return
        def _stages(value: Any) -> "list[str] | None":
            if isinstance(value, str):
                return [value]
            if isinstance(value, list) and all(isinstance(v, str) for v in value):
                return list(value)
            return None

        default_stages: "list[str] | None" = None
        if "default_stages" in doc:
            default_stages = _stages(doc.get("default_stages"))
            if default_stages is None:
                return
        rows: list[tuple[str, str, str]] = []
        visits = 0
        for repo in repos:
            visits += 1
            if visits > _OPT105_YAML_MAX_NODES or not isinstance(repo, dict):
                return
            hooks = repo.get("hooks")
            if not isinstance(hooks, list):
                continue
            for hook in hooks:
                visits += 1
                if visits > _OPT105_YAML_MAX_NODES:
                    return
                if not isinstance(hook, dict) or hook.get("pass_filenames") is not False:
                    continue
                stages = (_stages(hook.get("stages")) if "stages" in hook
                          else default_stages)
                if "stages" in hook and stages is None:
                    continue
                if stages is not None and all(stage == "manual" for stage in stages):
                    continue
                entry = hook.get("entry")
                args = hook.get("args", [])
                if (not isinstance(entry, str) or not entry.strip()
                        or not isinstance(args, list)
                        or not all(isinstance(arg, str) for arg in args)):
                    continue
                command = entry.strip()
                if args:
                    command += " " + shlex.join(args)
                rows.append((path.relative_to(root).as_posix(), command, ""))
        out.extend(rows)

    _yaml_commands(root / "lefthook.yml", frozenset({"run", "command"}), lefthook=True)
    _yaml_commands(root / "lefthook.yaml", frozenset({"run", "command"}), lefthook=True)
    _pre_commit_commands(root / ".pre-commit-config.yaml")
    _pre_commit_commands(root / ".pre-commit-config.yml")

    package_text = _read(root / "package.json")
    if package_text is not None:
        try:
            package = json.loads(package_text)
        except (ValueError, TypeError):
            package = None
        hooks = package.get("simple-git-hooks") if isinstance(package, dict) else None
        if isinstance(hooks, dict):
            for command in hooks.values():
                if isinstance(command, str) and command.strip():
                    out.append(("package.json#simple-git-hooks", command.strip(), ""))
    return out


def _opt105_has_unproven_scope(command: str) -> bool:
    for segment in _OPT82_SEGMENT_SPLIT_RE.split(command or ""):
        tokens = _opt82_tokens(segment.strip())
        if not tokens:
            continue
        if any(token.split("=", 1)[0] in ("--filter", "-F")
               for token in tokens):
            return True
        unwrapped, _runner, _call = _opt82_exec_call(tokens)
        if not unwrapped:
            continue
        tool = unwrapped[0].rsplit("/", 1)[-1].split("@", 1)[0]
        flags = {token.split("=", 1)[0] for token in unwrapped[1:]}
        if tool in ("turbo", "lerna") and "--scope" in flags:
            return True
        if tool == "nx" and flags.intersection({"--project", "--projects"}):
            return True
    return False


def _opt105_leaf_key(
        leaf: dict[str, Any],
) -> "tuple[str, tuple[str, ...], tuple[str, ...]] | None":
    tokens = leaf.get("tokens")
    env = leaf.get("env", [])
    if not isinstance(tokens, list) or not tokens or not all(
            isinstance(token, str) and token for token in tokens):
        return None
    if not isinstance(env, list) or not all(
            isinstance(assignment, str) and assignment for assignment in env):
        return None
    return str(leaf.get("wd") or ""), tuple(env), tuple(tokens)


def _detect_opt105_hook_duplication(
    root: "Path | None",
    wf_path: str,
    jobs_per_run: list[list[dict[str, Any]]],
    crit: dict[str, Any],
    workflow_doc: dict[str, Any],
    scan_block: "dict[str, Any] | None",
    monthly_volume: "int | None",
    start_idx: int,
    is_pr: bool = True,
) -> list[dict[str, Any]]:
    if not is_pr or not jobs_per_run or not isinstance(workflow_doc, dict):
        return []
    jobs = workflow_doc.get("jobs")
    block = scan_block if isinstance(scan_block, dict) else {}
    if not isinstance(jobs, dict) or block.get("error"):
        return []
    scripts_by_dir = {str(k): v for k, v in (block.get("package_scripts") or {}).items()
                      if isinstance(v, dict)}
    scripts_unreadable = frozenset(str(v) for v in
                                   (block.get("package_scripts_unreadable") or []))
    walk_complete = block.get("truncated") is False
    hook_key_sources: dict[
        tuple[str, tuple[str, ...], tuple[str, ...]], set[str]
    ] = {}
    for source, command, working_directory in _opt105_config_commands(root):
        if _opt105_has_unproven_scope(command):
            continue
        resolved = _resolve_run_leaves(
            command, working_directory, scripts_by_dir, scripts_unreadable,
            walk_complete=walk_complete)
        if resolved.unresolved:
            continue
        for leaf in resolved.leaves:
            key = _opt105_leaf_key(leaf)
            if key is not None:
                hook_key_sources.setdefault(key, set()).add(source)
    if not hook_key_sources:
        return []

    def _defaults_wd(value: Any) -> Any:
        defaults = value.get("defaults") if isinstance(value, dict) else None
        run = defaults.get("run") if isinstance(defaults, dict) else None
        return run.get("working-directory") if isinstance(run, dict) else None

    matched_by_job: dict[str, tuple[str, list[str], set[str]]] = {}
    for run_jobs in jobs_per_run:
        for job in run_jobs:
            job_name = str(job.get("name") or "").strip()
            if not job_name or job_name in matched_by_job:
                continue
            hit = _opt83_match_yaml_job(jobs, job_name)
            if hit is None:
                continue
            yaml_key, spec = hit
            matched_steps: list[str] = []
            matched_sources: set[str] = set()
            for leaf_step in job_walk(spec).leaves:
                step = leaf_step.step
                command = step.get("run") if isinstance(step, dict) else None
                if not isinstance(command, str) or "${{" in command:
                    continue
                raw_wd = step.get(
                    "working-directory",
                    _defaults_wd(spec) if _defaults_wd(spec) is not None
                    else _defaults_wd(workflow_doc))
                if "${{" in str(raw_wd or ""):
                    continue
                wd = _opt82_norm_dir(raw_wd)
                wd = _posixpath.normpath(wd) if wd else ""
                if wd == ".." or wd.startswith("../"):
                    continue
                wd = "" if wd == "." else wd
                resolved = _resolve_run_leaves(
                    command, wd, scripts_by_dir, scripts_unreadable,
                    walk_complete=walk_complete)
                if resolved.unresolved or _opt105_has_unproven_scope(command):
                    continue
                keys = [_opt105_leaf_key(command_leaf) for command_leaf in resolved.leaves]
                matching = [key for key in keys if key in hook_key_sources]
                if keys and None not in keys and len(matching) == len(keys):
                    display = _opt79_yaml_step_display(step)
                    if display and display not in matched_steps:
                        matched_steps.append(display)
                    for key in matching:
                        matched_sources.update(hook_key_sources[key])
            if matched_steps:
                matched_by_job[job_name] = (yaml_key, matched_steps, matched_sources)
    if not matched_by_job:
        return []

    out: list[dict[str, Any]] = []
    for job_name, (yaml_key, matched_steps, hook_sources) in matched_by_job.items():
        duplicate_samples: list[tuple[float, str]] = []
        job_samples: list[float] = []
        observed_steps: set[str] = set()
        observed_shas: set[str] = set()
        observed_prs: set[int] = set()
        for run_jobs in jobs_per_run:
            occurrence = next((job for job in run_jobs
                               if str(job.get("name") or "").strip() == job_name), None)
            if occurrence is None:
                continue
            total = _duration_s(occurrence.get("started_at"), occurrence.get("completed_at"))
            if total is None or total <= 0:
                continue
            duration_rows = _step_durations(occurrence)
            name_counts = Counter(name for name, _duration in duration_rows)
            durations = {name: duration for name, duration in duration_rows
                         if name_counts[name] == 1}
            present = [name for name in matched_steps if name in durations]
            if not present:
                continue
            duplicate = sum(durations[name] for name in present)
            if duplicate <= 0:
                continue
            duplicate_samples.append((duplicate, str(occurrence.get("html_url") or "")))
            job_samples.append(total)
            observed_steps.update(present)
            sha = str(occurrence.get("_run_head_sha") or "")
            if sha:
                observed_shas.add(sha)
            pr_number = occurrence.get("_run_pr_number")
            if isinstance(pr_number, int) and not isinstance(pr_number, bool):
                observed_prs.add(pr_number)
        if not duplicate_samples or not job_samples:
            continue
        duplicate_p50 = _percentile([value for value, _url in duplicate_samples], 50)
        job_p50 = _percentile(job_samples, 50)
        share = duplicate_p50 / job_p50 if job_p50 > 0 else 0.0
        if (duplicate_p50 < _OPT105_MIN_DUPLICATE_STEP_S
                or share < _OPT105_MIN_JOB_SHARE):
            continue
        wc, cap_note = _cap_wall_clock(duplicate_p50, job_name, crit)
        effective_volume = _effective_volume(
            monthly_volume, len(duplicate_samples), len(jobs_per_run))
        runner_minutes = (round(duplicate_p50 * effective_volume / 60.0, 1)
                          if effective_volume else None)
        population_count = len(observed_prs) or len(observed_shas)
        runs_per_pr = (len(duplicate_samples) / population_count
                       if population_count else 1.0)
        step_names = [name for name in matched_steps if name in observed_steps]
        source_text = ", ".join(f"`{source}`" for source in sorted(hook_sources))
        evidence = (
            f"Local hook configuration {source_text} runs the same resolved commands "
            f"as {len(step_names)} measured step(s) in PR job `{job_name}`. Those steps "
            f"total {duplicate_p50:.0f}s at p50 ({share * 100:.0f}% of the job) over "
            f"{len(duplicate_samples)} sampled run(s); the sample has "
            f"{runs_per_pr:.1f} workflow run(s) per PR.")
        slow_value, slow_url = max(duplicate_samples, key=lambda row: row[0])
        measured = _measured_evidence(
            ["PR job", "Repeated hook steps", "P50", "Share of job", "Samples",
             "Slowest run (job log)"],
            [[f"`{job_name}`", ", ".join(f"`{name}`" for name in step_names),
              f"{duplicate_p50:.0f}s", f"{share * 100:.0f}%",
              str(len(duplicate_samples)), _link(slow_value, slow_url)]],
            summary=evidence,
            note=("Commands were matched after resolving package scripts on both the "
                  "local-hook and workflow sides; duration comes from jobs API step "
                  "timestamps. The credited p50 is a ceiling until input-keyed reuse "
                  "is measured after adoption."))
        size_note = ("measured repeated-step p50; default input-keyed reuse keeps CI "
                     "authoritative and may leave a small cache-validation floor")
        if cap_note:
            size_note += "; " + cap_note
        finding = _new_finding(
            "OPT105", "MEDIUM", "Pull-request CI repeats work already run by a local hook",
            wf_path, job_name, evidence, "reuse-local-hook-work-by-input",
            _catalog_anchor("OPT105", "Local Hook Work Is Repeated in Pull-Request CI"),
            start_idx + len(out) + 1, wc_p50=wc, rm=runner_minutes,
            size_note=size_note, realization="direct" if wc > 0 else "none",
            measured_evidence=measured)
        finding["sizing_basis"] = "measured"
        if runner_minutes is None:
            _unsized_runner_min(finding, _NO_MONTHLY_VOLUME_REASON)
        finding["hook_duplication"] = {
            "kind": "opt105_hook_duplication",
            "yaml_job": yaml_key,
            "hook_sources": sorted(hook_sources),
            "steps": step_names,
            "duplicate_p50_s": round(duplicate_p50, 1),
            "job_p50_s": round(job_p50, 1),
            "job_share": round(share, 6),
            "sample_count": len(duplicate_samples),
            "runs_per_pr_commit": round(runs_per_pr, 3),
            "monthly_volume": effective_volume,
        }
        out.append(finding)
    return out


def _rl_effective_scripts(wd: str, scripts_by_dir: dict[str, dict[str, str]],
                          scripts_unreadable: "frozenset[str]",
                          walk_complete: bool = True,
                          ) -> "dict[str, str] | None":
    import posixpath
    d = wd or ""
    while True:
        if d in scripts_unreadable:
            return None
        s = scripts_by_dir.get(d)
        if isinstance(s, dict):
            return s
        if not d or not walk_complete or any(
                seg.startswith(".") or seg in _RL_UNWALKED_DIRS
                for seg in d.split("/")):
            return None
        d = posixpath.dirname(d)


def _rl_nx_script_target(
    root: Path, address: str, scripts_by_dir: dict[str, dict[str, str]],
) -> tuple[str, str] | None:
    match = _re.fullmatch(r"([@\w./-]+):([\w.-]+)", address)
    if match is None:
        return None
    project, target = match.groups()
    choices = []
    try:
        base = root.resolve(strict=True)
        for directory in scripts_by_dir:
            config = (base / directory / "project.json").resolve()
            if not config.is_relative_to(base):
                return None
            if not config.exists():
                continue
            if not config.is_file() or config.stat().st_size > 256 * 1024:
                return None
            config_doc = json.loads(config.read_text(encoding="utf-8"))
            if not isinstance(config_doc, dict):
                return None
            if config_doc.get("name") != project:
                continue
            if config_doc.get("root", directory) != directory:
                return None
            spec = config_doc.get("targets", {}).get(target)
            if not isinstance(spec, dict) or spec.get("executor") != "nx:run-script":
                return None
            if spec.get("configurations") or spec.get("defaultConfiguration"):
                return None
            options = spec.get("options")
            script = (options.get("script") if isinstance(options, dict)
                      and set(options) == {"script"} else None)
            if not isinstance(script, str) or script not in scripts_by_dir[directory]:
                return None
            choices.append((directory, script))
    except (OSError, ValueError, AttributeError, RuntimeError):
        return None
    return choices[0] if len(choices) == 1 else None


def _rl_nx_runs_script(root: Path, directory: str, task: str) -> bool:
    def _doc(path: Path) -> "dict | None":
        real = path.resolve()
        if not real.is_relative_to(base):
            raise ValueError("Nx config outside the checkout")
        if not real.exists():
            return None
        if not real.is_file() or real.stat().st_size > 256 * 1024:
            raise ValueError("Nx config unreadable")
        doc = json.loads(real.read_text(encoding="utf-8"))
        if not isinstance(doc, dict):
            raise ValueError("Nx config is not an object")
        return doc

    try:
        base = root.resolve(strict=True)
        nx = _doc(base / "nx.json") or {}
        if nx.get("plugins"):
            return False
        defaults = nx.get("targetDefaults") or {}
        if not isinstance(defaults, dict):
            return False
        spec = defaults.get(task)
        if isinstance(spec, dict) and {"executor", "command", "options"} & set(spec):
            return False
        pkg = _doc(base / directory / "package.json") or {}
        nx_block = pkg.get("nx")
        if nx_block is not None:
            if not isinstance(nx_block, dict) or not isinstance(nx_block.get("targets", {}), dict):
                return False
            if task in (nx_block.get("targets") or {}):
                return False
        project = _doc(base / directory / "project.json")
        if project is None:
            return True
        targets = project.get("targets", {})
        if not isinstance(targets, dict):
            return False
        spec = targets.get(task)
        if spec is None:
            return True
        options = spec.get("options") if isinstance(spec, dict) else None
        return (isinstance(spec, dict) and spec.get("executor") == "nx:run-script"
                and not spec.get("configurations") and not spec.get("defaultConfiguration")
                and isinstance(options, dict) and options == {"script": task})
    except (OSError, ValueError, AttributeError, RuntimeError):
        return False


_RL_BUN_BUILTIN_TOOLS = frozenset({"lint", "fmt"})


def _rl_walk(cmd: str, wd: str, scripts_by_dir: dict[str, dict[str, str]],
             scripts_unreadable: "frozenset[str]",
             relevant: "Callable[[str], bool] | None",
             stop: "Callable[..., tuple | None] | None",
             chain: "list[str] | None", depth: int, runner: str,
             acc: ResolvedLeaves, in_runner: "str | None" = None,
             stack: "frozenset[tuple[str, str]]" = frozenset(),
             inherited_env: "tuple[str, ...] | None" = (),
             task_selection_unknown: bool = False) -> "tuple | None":
    import shlex
    chain = list(chain or [])
    unresolvable: "tuple[str, str, list[str]] | None" = None
    lost: "str | None" = None              # an untraceable `cd` target
    rel = relevant if relevant is not None else (lambda _s: True)

    def _found(res: tuple) -> tuple:
        return ("unresolvable", f"cd {lost}".strip(), chain) if lost is not None \
            else res

    def _note(kind: str, reason: str, seg: str, tool: "str | None" = None) -> None:
        if in_runner:
            kind, tool = "delegated", in_runner
            reason = f"a package script `{in_runner}` runs: {reason}"
        acc.unresolved.append({"kind": kind, "reason": reason, "segment": seg,
                               "chain": list(chain), "tool": tool,
                               "wd": None if lost is not None else wd})

    for seg in _OPT82_SEGMENT_SPLIT_RE.split(cmd or ""):
        seg = seg.strip()
        if not seg:
            continue
        if relevant is None and _re.match(r"(?:cd|pushd|popd)(?:\s|$)", seg):
            acc.unresolved.append({"kind": "cd", "reason": "changes directory inside "
                                   "the command or a script it runs", "segment": seg,
                                   "chain": list(chain), "tool": None, "wd": wd})
            if not seg.startswith("cd"):
                lost = lost if lost is not None else seg
                continue
        if seg == "cd" or seg.startswith(("cd ", "cd\t")):
            new_wd = None if lost is not None else _opt82_cd(wd, seg[2:].strip())
            if new_wd is None:
                if lost is None and relevant is not None:
                    _note("cd", "changes to a directory this read cannot follow", seg)
                lost = lost if lost is not None else seg[2:].strip()
            else:
                wd = new_wd
            continue
        lintish = rel(seg)
        if "${{" in seg:
            if lintish:
                _note("expression", "a ${{ }} expression only known at run time", seg)
                unresolvable = unresolvable or ("unresolvable", "expression", chain)
            continue
        toks, local_env = _opt82_tokens_and_env(seg)
        effective_env = _opt82_effective_env(inherited_env, local_env)
        if relevant is None:
            while toks and toks[0] in _RL_SHELL_KEYWORDS:
                toks = toks[1:]
        rest, seg_runner, call = _opt82_exec_call(toks, runner)
        if call is not None:               # `npx -c '<command>'`
            sub = _rl_walk(call, wd, scripts_by_dir, scripts_unreadable, relevant,
                           stop, chain, depth + 1, seg_runner, acc,
                           in_runner, stack, effective_env, task_selection_unknown)
            if sub is not None and sub[0] != "unresolvable":
                return _found(sub)
            if sub is not None:
                unresolvable = unresolvable or sub
            continue
        if rest and stop is not None:
            hit = stop(rest, wd, seg_runner, chain)
            if hit is not None:
                return _found(hit)
        if (relevant is None and acc.nx_project_root is not None
                and len(rest) == 3 and rest[:2] == ["nx", "run"]
                and not in_runner and not scripts_unreadable
                and depth < _OPT82_MAX_SCRIPT_DEPTH and acc.walk_complete):
            target = _rl_nx_script_target(acc.nx_project_root, rest[2], scripts_by_dir)
            if target is not None and target not in stack:
                d, task = target
                _rl_walk(scripts_by_dir[d][task], d, scripts_by_dir, scripts_unreadable,
                         relevant, stop, chain + [f"nx run {rest[2]}"], depth + 1,
                         seg_runner, acc, "nx", stack | {target}, effective_env)
                continue
        tr = _rl_task_runner(toks) if relevant is None else None
        if tr is not None:
            tool, tasks, tr_fwd = tr
            if tasks is None or in_runner:
                _note("delegated", f"handed to `{tool}`, whose tasks this read "
                      "cannot name" if tasks is None else
                      f"hands work on to `{tool}` again", seg, tool)
                continue
            if scripts_unreadable:
                _note("package_json", "a workspace package.json could not be read, so "
                      f"which packages define the `{tool}` task is unknown", seg, tool)
                continue
            if not acc.walk_complete:
                _note("delegated", "the scan's manifest walk stopped early, so which "
                      f"packages define the `{tool}` task is unknown", seg, tool)
                continue
            if depth >= _OPT82_MAX_SCRIPT_DEPTH:
                _note("delegated", "past the script depth cap", seg, tool)
                continue
            def _wrapper(body: str, task: str, tool: str = tool) -> bool:
                for s in _OPT82_SEGMENT_SPLIT_RE.split(body or ""):
                    w = _rl_task_runner(_opt82_tokens(s.strip()))
                    if w is not None and w[0] == tool and task in (w[1] or []):
                        return True
                return False

            targets: list[tuple[str, str]] = []
            for task in tasks:
                dirs = sorted(d for d, s in scripts_by_dir.items()
                              if isinstance(s, dict) and task in s
                              and (d, task) not in stack
                              and not _wrapper(str(s[task]), task))
                if not dirs:
                    targets = []
                    _note("delegated", f"`{tool}` runs `{task}`, which no package.json "
                          "this read found defines", seg, tool)
                    break
                targets += [(d, task) for d in dirs]
            pm_runner = _OPT82_RUNNER_BY_PM.get(toks[0] if toks else "", runner)
            selector_args = rest[:rest.index("--")] if "--" in rest else rest
            selector_flags = {arg.split("=", 1)[0] for arg in selector_args[1:]
                              if arg.startswith("-")}
            unknown_selection = (
                (tool == "turbo" and bool(selector_flags))
                or (tool == "nx" and (selector_args[1:2] != ["run-many"]
                    or not selector_flags <= {"-t", "--target", "--targets", "--all"})))
            for d, task in targets:
                body = scripts_by_dir[d][task]
                script_unproven = (tool == "nx" and acc.nx_project_root is not None
                                   and not _rl_nx_runs_script(acc.nx_project_root, d, task))
                _rl_walk(body + (" " + shlex.join(tr_fwd) if tr_fwd else ""), d,
                         scripts_by_dir, scripts_unreadable, relevant, stop,
                         chain + [f"{tool} run {task} ({d or '.'})"], depth + 1,
                         pm_runner, acc, tool, stack | {(d, task)}, effective_env,
                         unknown_selection or script_unproven)
            continue
        dlg = _opt82_delegator(toks)
        if relevant is None and dlg in _RL_NON_JS_DELEGATORS:
            dlg = None
        if lintish and dlg:
            _note("delegated", f"handed to `{dlg}`, whose own configuration decides "
                  "what runs", seg, dlg)
            unresolvable = unresolvable or ("unresolvable", "delegated", chain)
            continue
        scripts = scripts_by_dir.get(wd)
        ref = _opt82_script_ref(
            toks, scripts, any_name=relevant is None,
            effective=(_rl_effective_scripts(wd, scripts_by_dir, scripts_unreadable,
                                             acc.walk_complete)
                       if relevant is None and lost is None else None))
        if (ref is not None and relevant is None and toks[:1] == ["bun"]
                and toks[1:2] == [ref[0]] and ref[0] in _RL_BUN_BUILTIN_TOOLS
                and ("--no-script" in toks or (wd, ref[0]) in stack)):
            ref = None
        if ref is None:
            if rest:
                acc.leaves.append({"command": shlex.join(rest), "tokens": list(rest),
                                   "wd": None if lost is not None else wd,
                                   "runner": seg_runner, "chain": list(chain),
                                   "env": (list(effective_env)
                                           if effective_env is not None else None),
                                   **({"task_runner": {"tool": in_runner,
                                                       **({"selection_unknown": True}
                                                          if task_selection_unknown else {})}}
                                      if in_runner else {})})
            continue
        name, scoped = ref
        lint_named = rel(name)
        body = (scripts or {}).get(name)
        if scoped or body is None or depth >= _OPT82_MAX_SCRIPT_DEPTH:
            if lint_named:
                kind = ("package_json" if (scripts is None and not scoped
                                           and wd in scripts_unreadable)
                        else "script")
                _note(kind,
                      "the package.json defining it could not be read"
                      if kind == "package_json"
                      else "scoped to another package" if scoped
                      else "not defined in this package's scripts" if body is None
                      else "past the script depth cap", seg, name)
                unresolvable = unresolvable or ("unresolvable", kind, chain)
            continue
        fwd = _opt82_forwarded_args(toks, name)
        sub = _rl_walk(body + (" " + shlex.join(fwd) if fwd else ""),
                       wd, scripts_by_dir, scripts_unreadable, relevant, stop,
                       chain + [f"{toks[0]} run {name}"], depth + 1,
                       _OPT82_RUNNER_BY_PM.get(toks[0], "npx"), acc, in_runner,
                       stack | {(wd, name)}, effective_env, task_selection_unknown)
        if sub is not None and sub[0] != "unresolvable":
            return _found(sub)
        if sub is not None and lint_named:
            unresolvable = unresolvable or sub
    return unresolvable


def _opt82_lintish(s: str) -> bool:
    return "lint" in s.lower()


def _opt82_eslint_stop(rest: list[str], wd: str, runner: str,
                       chain: list[str]) -> "tuple | None":
    import shlex
    if _re.fullmatch(r"eslint(?:@[\w.^~<>=*-]+)?", rest[0].rsplit("/", 1)[-1]):
        return ("eslint", shlex.join(["eslint", *rest[1:]]), chain,
                {"wd": wd, "runner": runner})
    return None


def _opt82_resolve_lint(cmd: str, wd: str, scripts_by_dir: dict[str, dict[str, str]],
                        chain: "list[str] | None" = None, depth: int = 0,
                        scripts_unreadable: "frozenset[str]" = frozenset(),
                        runner: str = "npx") -> "tuple | None":
    return _resolve_run_leaves(cmd, wd, scripts_by_dir, scripts_unreadable,
                               relevant=_opt82_lintish, stop=_opt82_eslint_stop,
                               chain=chain, depth=depth, runner=runner).verdict


def _opt82_norm_dir(value: Any) -> "str | None":
    if value is None:
        return ""
    s = str(value).strip()
    if "${{" in s:
        return None
    s = s.replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    s = s.strip("/")
    return "" if s in ("", ".") else s


def _opt82_config_flag(eslint_cmd: str) -> "str | None":
    toks = _opt82_tokens(eslint_cmd)
    for i, t in enumerate(toks):
        if t in ("-c", "--config") and i + 1 < len(toks):
            return toks[i + 1]
        if t.startswith("--config="):
            return t.split("=", 1)[1]
    return None


def _opt82_applicable_configs(block: dict[str, Any], wd: str, explicit: "str | None",
                              eslintrc_forced: bool = False,
                              ) -> "tuple[list[dict[str, Any]], list[str]]":
    configs = [c for c in (block.get("configs") or []) if isinstance(c, dict)]
    unreadable = [str(u) for u in (block.get("unreadable") or [])]
    import posixpath
    if explicit:
        p = posixpath.normpath(posixpath.join(wd, explicit)) if wd else \
            posixpath.normpath(explicit)
        return ([c for c in configs if c.get("path") == p],
                [u for u in unreadable if u == p])

    def _udir(u: str) -> str:
        return u.rsplit("/", 1)[0] if "/" in u else ""

    def _is_flat_name(u: str) -> bool:
        return u.rsplit("/", 1)[-1].startswith("eslint.config.")

    def _nearest(dirs: "set[str]") -> "str | None":
        d = wd
        while True:
            if d in dirs:
                return d
            if not d:
                return None
            d = d.rsplit("/", 1)[0] if "/" in d else ""

    flat_dirs = {str(c.get("dir") or "") for c in configs if c.get("format") == "flat"} | {
        _udir(u) for u in unreadable if _is_flat_name(u)}
    flat_near = None if eslintrc_forced else _nearest(flat_dirs)
    if flat_near is not None:
        return ([c for c in configs if c.get("format") == "flat"
                 and str(c.get("dir") or "") == flat_near],
                [u for u in unreadable if _is_flat_name(u) and _udir(u) == flat_near])

    rc = [c for c in configs if c.get("format") != "flat"]
    rc_unreadable = [u for u in unreadable if not _is_flat_name(u)]
    near = _nearest({str(c.get("dir") or "") for c in rc} | {_udir(u) for u in rc_unreadable})
    below = (lambda x: x != "" and (wd == "" or x.startswith(wd + "/")))
    picked = [c for c in rc
              if (near is not None and c.get("dir") == near)
              or (below(str(c.get("dir") or "")) and str(c.get("dir")) != near)]

    def _halts(cs: "list[dict[str, Any]]") -> bool:
        return any(c.get("root") for c in cs) or any(
            c.get("sets_off") and c.get("type_aware") != "on" for c in cs)

    cascade_dirs: set[str] = set()
    at_near = [c for c in rc if near is not None and c.get("dir") == near]
    if at_near:
        stop = _halts(at_near)
        d = near or ""
        while d and not stop:
            d = d.rsplit("/", 1)[0] if "/" in d else ""
            here = [c for c in rc if str(c.get("dir") or "") == d]
            cascade_dirs.add(d)
            picked += [c for c in here if c not in picked]
            stop = _halts(here)
    bad = [u for u in rc_unreadable
           if _udir(u) == near or below(_udir(u)) or _udir(u) in cascade_dirs]
    return picked, bad


def _opt82_eslint_major(block: dict[str, Any], wd: str) -> "int | None":
    versions = block.get("eslint_versions") or {}
    d = wd
    while True:
        spec = versions.get(d)
        if isinstance(spec, str):
            m = _re.match(r"\s*[\^~>=v ]*(\d+)", spec)
            return int(m.group(1)) if m else None
        if not d:
            return None
        d = d.rsplit("/", 1)[0] if "/" in d else ""


def _opt82_nested_flat_ambiguous(block: dict[str, Any], wd: str,
                                 picked: "list[dict[str, Any]]") -> bool:
    nested = [c for c in (block.get("configs") or []) if isinstance(c, dict)
              and c.get("format") == "flat" and c not in picked
              and str(c.get("dir") or "") != ""
              and (wd == "" or str(c.get("dir")).startswith(wd + "/"))]
    if not nested:
        return False
    major = _opt82_eslint_major(block, wd)
    return major is None or major >= _OPT82_ESLINT_PER_FILE_LOOKUP_MAJOR


def _opt82_walk_missed_dir(block: dict[str, Any], wd: str) -> bool:
    if not block.get("truncated"):
        return False
    dirs = [str(c.get("dir") or "") for c in (block.get("configs") or [])
            if isinstance(c, dict)]
    dirs += [(u.rsplit("/", 1)[0] if "/" in u else "")
             for u in (block.get("unreadable") or []) if isinstance(u, str)]
    if wd == "":
        return not any(d == "" for d in dirs)
    return not any(d == wd or d.startswith(wd + "/") for d in dirs)


def _opt82_benchmark_commands(eslint_cmd: str, wd: str, rules: list[str],
                              runner: str = "npx") -> dict[str, str]:
    toks = _opt82_tokens(eslint_cmd)[1:]
    kept: list[str] = []
    skip = False
    for t in toks:
        if skip:
            skip = False
            continue
        if t == "--cache":
            continue
        if t in _OPT82_CACHE_FLAGS_WITH_VALUE:
            skip = True
            continue
        if t.split("=", 1)[0] in _OPT82_CACHE_FLAGS_WITH_VALUE:
            continue
        kept.append(t)
    import shlex
    base = f"{runner} eslint" + "".join(" " + shlex.quote(t) for t in kept)
    off = (" --parser-options project:false --parser-options projectService:false"
           + "".join(f" --rule '{r}: off'" for r in rules))
    pre = f"cd {shlex.quote(wd)} && " if wd else ""
    return {"as_ci_runs_it": f"({pre}time {base})",
            "without_type_information": f"({pre}time {base}{off})"}


def _opt82_merge_group_workflows(wf_docs: dict[str, Any]) -> list[str]:
    return sorted(str(p) for p, d in (wf_docs or {}).items()
                  if isinstance(d, dict) and _on_has_event(_wf_on(d), "merge_group"))


def _detect_opt82_type_aware_lint(
    wf_path: str,
    jobs_per_run: list[list[dict[str, Any]]],
    crit: dict[str, Any],
    wf_doc: dict[str, Any] | None,
    block: dict[str, Any] | None,
    start_idx: int,
    withheld: dict[str, int] | None = None,
    withheld_candidates: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    def _no(gate: str, job: str = "", **ctx: Any) -> None:
        if withheld is not None:
            withheld[gate] = withheld.get(gate, 0) + 1
        if (withheld_candidates is not None and gate in _OPT82_HELD_BACK_GATES
                and job):
            withheld_candidates.append(
                {"workflow_file": wf_path, "job": job, "gate": gate})
        logger.debug("OPT82 %s: withheld by %s%s", wf_path, gate,
                      (" " + " ".join(f"{k}={v!r}" for k, v in ctx.items()))
                      if ctx else "")

    doc = wf_doc if isinstance(wf_doc, dict) else {}
    jobs = doc.get("jobs")
    if not isinstance(jobs, dict):
        _no("workflow_yaml_unparsed")
        return []
    scan_missing = not isinstance(block, dict)
    tal: dict[str, Any] = block if isinstance(block, dict) else {}
    scripts_by_dir = {str(k): v for k, v in (tal.get("package_scripts") or {}).items()
                      if isinstance(v, dict)}
    scripts_unreadable = frozenset(str(d) for d in
                                   (tal.get("package_scripts_unreadable") or []))
    job_p50: dict[str, float] = dict(crit.get("job_p50") or {})
    long_pole = str(crit.get("long_pole_job") or "")
    wf_defaults = ((doc.get("defaults") or {}).get("run") or {}) \
        if isinstance(doc.get("defaults"), dict) else {}
    out: list[dict[str, Any]] = []
    for key in sorted(jobs, key=str):
        spec = jobs.get(key)
        if not isinstance(spec, dict) or not isinstance(spec.get("steps"), list):
            continue
        job_defaults = ((spec.get("defaults") or {}).get("run") or {}) \
            if isinstance(spec.get("defaults"), dict) else {}
        found: "tuple[str, str, list[str]] | None" = None
        lint_step: dict[str, Any] = {}
        wd = ""
        for step in job_walk(spec).steps():
            if not isinstance(step.get("run"), str):
                uses = str(step.get("uses") or "")
                label = (uses + " " + str(step.get("name") or "")).lower()
                if uses and ("eslint" in label
                             or (uses.startswith(_LOCAL_USES_PREFIXES)
                                 and "lint" in label)):
                    if found is None:
                        found, lint_step, wd = ("unresolvable", "delegated", []), step, ""
                continue
            raw_wd = step.get("working-directory",
                              job_defaults.get("working-directory",
                                               wf_defaults.get("working-directory")))
            step_wd = _opt82_norm_dir(raw_wd)
            res = _opt82_resolve_lint(step["run"], step_wd or "", scripts_by_dir,
                                      scripts_unreadable=scripts_unreadable)
            if res is None:
                continue
            if step_wd is None:
                res = ("unresolvable", "expression", res[2])
            if res[0] == "eslint" or found is None:
                found, lint_step, wd = res, step, step_wd or ""
                if res[0] == "eslint":
                    wd = res[3]["wd"]          # after any literal `cd` in the step
            if res[0] == "eslint":
                break
        if found is None:
            continue
        display = str(spec.get("name") or key).strip()
        if "${{" in display:
            name_re = _re.compile("^" + ".+".join(
                _re.escape(p) for p in _re.split(r"\$\{\{.*?\}\}", display)) + "$")
            observed = [n for n in job_p50 if name_re.match(n)]
        else:
            observed = [n for n in job_p50
                        if n == display or n.startswith(display + " (")]
        if not observed:
            _no("lint_job_never_ran_in_sample", job=display)
            continue
        job_name = display if display in observed else sorted(observed)[0]
        p50 = max(float(job_p50[n]) for n in observed)
        on_cp = long_pole in observed and len(job_p50) > 1
        if p50 < _OPT82_MIN_LINT_P50_S and not on_cp:
            _no("lint_job_below_cost_threshold", job=job_name, p50=p50)
            continue
        if scan_missing:
            _no("type_aware_lint_scan_missing", job=job_name)
            continue
        if tal.get("error"):
            _no("type_aware_config_reader_failed", job=job_name)
            continue
        if found[0] != "eslint":
            kind = found[1]
            if kind == "expression":
                _no("lint_step_uses_runtime_expression", job=job_name)
            elif kind == "delegated":
                _no("lint_delegated_to_unread_tool", job=job_name)
            elif kind == "package_json":
                _no("package_json_unreadable", job=job_name, wd=wd)
            elif (kind == "cd" or kind.startswith("cd ")) and "$" in kind:
                _no("lint_step_uses_runtime_expression", job=job_name)
            elif kind == "cd" or kind.startswith("cd "):
                _no("lint_step_cd_untraceable", job=job_name)
            else:
                _no("lint_script_unresolvable", job=job_name)
            continue
        eslint_cmd, chain = found[1], found[2]
        env_flag = next((str(e.get("ESLINT_USE_FLAT_CONFIG")) for e in (
            lint_step.get("env"), spec.get("env"), doc.get("env"))
            if isinstance(e, dict) and "ESLINT_USE_FLAT_CONFIG" in e), "")
        eslintrc_forced = env_flag.strip().lower() == "false" or bool(_re.search(
            r"\bESLINT_USE_FLAT_CONFIG=['\"]?false\b", str(lint_step.get("run") or "")))
        configs, bad = _opt82_applicable_configs(tal, wd, _opt82_config_flag(eslint_cmd),
                                                 eslintrc_forced)
        if bad:
            _no("eslint_config_unreadable", job=job_name, files=bad)
            continue
        if not configs and _opt82_walk_missed_dir(tal, wd) or (
                configs and _opt82_walk_missed_dir(tal, wd)
                and not _opt82_config_flag(eslint_cmd)):
            _no("eslint_config_walk_incomplete", job=job_name, wd=wd)
            continue
        if not configs:
            _no("no_eslint_config_found", job=job_name, wd=wd)
            continue
        if not _opt82_config_flag(eslint_cmd) and _opt82_nested_flat_ambiguous(
                tal, wd, configs):
            _no("eslint_config_lookup_ambiguous", job=job_name, wd=wd)
            continue
        if any(c.get("type_aware") == "unresolved" for c in configs):
            _no("type_aware_setting_unresolvable", job=job_name)
            continue
        on = [c for c in configs if c.get("type_aware") == "on"]
        if not on:
            if any(c.get("shared_configs") for c in configs):
                _no("shared_config_unfollowable", job=job_name,
                    shared=[s for c in configs for s in c.get("shared_configs") or []])
            elif any(c.get("unresolved_imports") for c in configs):
                _no("config_import_unfollowed", job=job_name)
            elif any(c.get("rules") for c in configs):
                _no("type_aware_rule_without_parser_setting", job=job_name)
            else:
                _no("type_aware_parsing_off", job=job_name)
            continue
        catalog = _opt82_rules_catalog()
        rules: dict[str, dict[str, Any]] = {}
        custom_src = {cr_["rule"]: cr_["source"] for c in on
                      for cr_ in (c.get("custom_rules") or []) if isinstance(cr_, dict)}
        for c in on:
            for r in c.get("rules") or []:
                rules.setdefault(r, {
                    "rule": r,
                    "source": "typescript-eslint" if r in catalog else "custom",
                    "syntax_only_equivalent": (catalog.get(r) or {}).get(
                        "syntax_only_equivalent"),
                    "config": c.get("path"),
                    **({"rule_source": custom_src[r]} if r in custom_src else {}),
                })
        if not rules:
            if any(c.get("rule_unresolved") for c in on):
                _no("rule_setting_unresolvable", job=job_name)
            else:
                _no("no_enumerable_type_aware_rule", job=job_name)
            continue
        rule_list = [rules[r] for r in sorted(rules)]
        step_name = str(lint_step.get("name") or "").strip() or (
            "Run " + str(lint_step.get("run") or "").strip().splitlines()[0])
        step_durs: list[float] = []
        for run_jobs in jobs_per_run:
            for j in run_jobs:
                if str(j.get("name") or "") not in observed:
                    continue
                for st in j.get("steps") or []:
                    if str(st.get("name") or "").strip() == step_name:
                        d = _step_duration_s(st, j)
                        if d is not None and d > 0:
                            step_durs.append(d)
        step_p50 = round(_percentile(step_durs, 50), 1) if step_durs else None
        ceiling = step_p50 if step_p50 is not None else round(p50, 1)
        basis = "lint_step" if step_p50 is not None else "lint_job"
        ceiling_label = "lint step's" if basis == "lint_step" else "lint job's"
        ceiling_why = ("" if basis == "lint_step"
                       else " (its lint step was not separately measured)")
        bench = _opt82_benchmark_commands(eslint_cmd, wd, sorted(rules),
                                          runner=found[3]["runner"])
        title = "Lint Builds the Whole Type Graph"
        via = (f", via `{' -> '.join(chain)}`" if chain else "")
        ta_ev = next((e for c in on for e in (c.get("type_aware_evidence") or [])), "")
        names = ", ".join(f"`{r}`" for r in sorted(rules)[:8]) + (
            f" and {len(rules) - 8} more" if len(rules) > 8 else "")
        evidence = (
            f"`{job_name}` runs ESLint (`{eslint_cmd}`{via}) with type-aware parsing "
            f"on ({ta_ev}), so every lint run builds a TypeScript program for the "
            f"files it lints. {len(rules)} type-aware rule(s) are on: {names}. "
            f"The job measures {p50:.0f}s at p50"
            + (" and is this workflow's slowest job" if on_cp else "")
            + (f"; its lint step `{step_name}` measures {step_p50:.0f}s at p50"
               if step_p50 is not None else "")
            + f". That {ceiling:.0f}s is the CEILING on what changing lint can save, "
            "not a forecast: no saving is credited until a benchmark measures it.")
        me = _measured_evidence(
            ["Type-aware rule", "Source", "Config"],
            [[f"`{r['rule']}`", r["source"], f"`{r['config']}`"] for r in rule_list],
            summary=evidence,
            note=("Rules are read from the ESLint config text, never evaluated; the "
                  "typescript-eslint list is references/type-aware-lint-rules.tsv. "
                  "The lint durations come from the jobs API steps[] timestamps."))
        f = _new_finding(
            "OPT82", "MEDIUM", title, wf_path, job_name, evidence,
            "lint-builds-the-whole-type-graph", _catalog_anchor("OPT82", title),
            start_idx + len(out) + 1, wc_p50=0.0, rm=None,
            size_note=(f"uncredited. The {ceiling_label} measured p50 ({ceiling:.0f}s) is "
                       f"the CEILING{ceiling_why}; the saving needs a benchmark (same lint, same "
                       "runner, without type information) before any number is "
                       "claimed."),
            realization="none", measured_evidence=me)
        f["affected_jobs"] = [job_name]
        f["sizing_basis"] = "uncredited"
        f["risk"] = "MEDIUM"
        f["guardrail"] = (
            "A rule-by-rule ledger (rule -> fast pass, type-aware pass, or REPLACED "
            "BY a named rule with what it no longer checks, for a human to approve) "
            "and a test that every original rule is in a pass or has a REPLACED "
            "row. The full type-aware pass still gates every merge: on the merge "
            "queue when one exists, otherwise as a required PR check.")
        f["type_aware_lint"] = {
            "kind": "opt82_type_aware_lint",
            "job": job_name,
            "yaml_job": str(key),
            "working_directory": wd,
            "lint_command": eslint_cmd,
            "script_chain": chain,
            "lint_step": step_name,
            "lint_step_p50_s": step_p50,
            "lint_job_p50_s": round(p50, 1),
            "ceiling_s": ceiling,
            "ceiling_basis": basis,
            "on_critical_path": on_cp,
            "min_lint_p50_s": _OPT82_MIN_LINT_P50_S,
            "configs": [c.get("path") for c in on],
            "type_aware_evidence": [e for c in on
                                    for e in (c.get("type_aware_evidence") or [])][:6],
            "rules": rule_list,
            "benchmark_commands": bench,
        }
        out.append(f)
    return out


_OPT82_RULES_CACHE: "dict[str, dict[str, Any]] | None" = None


def _opt82_rules_catalog() -> dict[str, dict[str, Any]]:
    global _OPT82_RULES_CACHE
    if _OPT82_RULES_CACHE is None:
        path = (Path(__file__).resolve().parents[1] / "references"
                / "type-aware-lint-rules.tsv")
        rows: dict[str, dict[str, Any]] = {}
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip() or line.startswith("#"):
                continue
            rule, base, presets = line.split("\t")
            rows[rule] = {"syntax_only_equivalent": None if base == "-" else base,
                          "presets": [] if presets == "-" else presets.split(",")}
        _OPT82_RULES_CACHE = rows
    return _OPT82_RULES_CACHE


_OPT64_MIN_RETRIED_RUNS = 3


def _opt64_hold_reason(job: str, retried: int, passed_on_retry: int,
                       unsettled_on_retry: int = 0) -> str | None:
    runs = f"{retried} retried run{'s' if retried != 1 else ''}"
    reasons = [f"this rests on {runs}"]
    if passed_on_retry > 0:
        reasons.append(
            f"in {passed_on_retry} of {runs} `{job}` passed on the retry (the same run, "
            "so the same commit): a flaky-test signal whose remedy is de-flaking the "
            "job, not a CI-config change (see OPT48)")
    elif unsettled_on_retry > 0:
        reasons.append(
            f"in {unsettled_on_retry} of {runs} `{job}` had not finished its retry with "
            "a failure (still running, cancelled or skipped), so it may yet pass")
    elif retried < _OPT64_MIN_RETRIED_RUNS:
        reasons[0] += f"; a ranked saving needs at least {_OPT64_MIN_RETRIED_RUNS}"
    else:
        return None
    return "; ".join(reasons)


def _detect_opt64_rerun_attempt_waste(
    wf_path: str,
    attempt_samples: list[tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]],
    monthly_volume: int | None,
    sample_denominator: int,
    start_idx: int,
) -> list[dict[str, Any]]:
    if not monthly_volume or monthly_volume <= 0 or sample_denominator <= 0:
        return []
    if not attempt_samples:
        return []

    by_job: dict[str, dict[str, Any]] = {}
    for run, all_jobs, latest_jobs in attempt_samples:
        latest_attempt = _run_attempt(run)
        if latest_attempt <= 1:
            continue
        prior_jobs = _prior_attempt_jobs(run, all_jobs, latest_jobs)
        if not prior_jobs:
            continue
        latest_ids = {_job_id(j) for j in latest_jobs if _job_id(j)}
        prior_s = sum(_job_compute_s(j) for j in prior_jobs
                      if not _job_id(j) or _job_id(j) not in latest_ids)
        if prior_s <= 0:
            continue
        dominant = _dominant_prior_failing_job(prior_jobs, latest_jobs)
        if dominant is None:
            continue
        key, fail_s, fail_n = dominant
        attempts = sorted({
            a for a in (_job_run_attempt(j) for j in prior_jobs)
            if a is not None and a < latest_attempt
        })
        prior_attempt_count = len(attempts) if attempts else max(latest_attempt - 1, 1)
        rid = _run_id(run)
        bucket = by_job.setdefault(key, {
            "waste_s": 0.0, "failure_s": 0.0, "occurrences": 0,
            "failures": 0, "run_ids": [], "rows": [], "passed_on_retry": 0,
            "unsettled_on_retry": 0,
        })
        bucket["waste_s"] += prior_s
        bucket["failure_s"] += fail_s
        bucket["occurrences"] += 1
        bucket["failures"] += fail_n
        retry_outcomes = {str(j.get("conclusion") or "").lower()
                          for j in latest_jobs if _attempt_job_key(j) == key
                          and _job_run_attempt(j) == latest_attempt}
        if "success" in retry_outcomes:
            bucket["passed_on_retry"] += 1
        elif not retry_outcomes or not retry_outcomes <= _FAIL_FAST_FAILURE_CONCLUSIONS:
            bucket["unsettled_on_retry"] += 1
        if rid:
            bucket["run_ids"].append(rid)
        bucket["rows"].append([
            f"`{rid}`" if rid else "`run_attempt>1`",
            str(latest_attempt),
            f"`{key}`",
            str(prior_attempt_count),
            f"{prior_s / 60.0:.1f}",
            f"{fail_s / 60.0:.1f}",
        ])

    if not by_job:
        return []

    scale = float(monthly_volume) / float(sample_denominator)
    title = "Repeated Workflow Attempts From Same Failing Job"
    out: list[dict[str, Any]] = []
    for key, bucket in sorted(by_job.items(), key=lambda kv: (-kv[1]["waste_s"], kv[0])):
        prior_min = float(bucket["waste_s"]) / 60.0
        credited = round(prior_min * scale, 1)
        if credited <= 0:
            continue
        occurrence_n = int(bucket["occurrences"])
        failure_n = int(bucket["failures"])
        failure_min = float(bucket["failure_s"]) / 60.0
        passed_n = int(bucket["passed_on_retry"])
        unsettled_n = int(bucket["unsettled_on_retry"])
        hold = _opt64_hold_reason(key, occurrence_n, passed_n, unsettled_n)
        basis = (f"{monthly_volume} runs in 30 days; {sample_denominator} sampled "
                 f"(any status), of which {occurrence_n} were retried after this "
                 "job failed")
        head = (
            f"{occurrence_n} sampled run_attempt>1 workflow run(s) had prior-attempt "
            f"jobs present in `filter=all` but absent from `filter=latest`; the "
            f"unique dominant failing job was `{key}` ({failure_n} failed/timed-out "
            f"prior-attempt job(s), {failure_min:.1f} failed min) and it appeared "
            f"again in the latest attempt")
        if hold:
            evidence = (f"{head}. Their prior attempts used {prior_min:.1f} runner-min "
                        f"({basis}). Advisory, no saving credited: {hold}.")
        else:
            evidence = (f"{head}, and failed again on every retry. Their prior attempts "
                        f"used {prior_min:.1f} runner-min, ~{credited:.0f} runner-min/mo "
                        f"scaled to the workflow's volume ({basis}).")
        me = _measured_evidence(
            ["Run", "Latest attempt", "Dominant failing job", "Prior attempts",
             "Prior attempt compute min", "Dominant failure min"],
            bucket["rows"][:6],
            summary=evidence,
            note=("Measured from GitHub jobs API `filter=all` minus `filter=latest` "
                  "for workflow runs whose run_attempt > 1. The finding is emitted "
                  "only when each credited prior attempt has the same unique "
                  "dominant failed/timed-out job and that dominant failing job "
                  "appears in the latest attempt; ambiguous ties, mixed-cause "
                  "attempts, and retry-only volume are withheld."))
        f = _new_finding(
            "OPT64", "LOW", title, wf_path, "", evidence,
            "repeated-workflow-attempts-from-same-failing-job",
            _catalog_anchor("OPT64", title), start_idx + len(out) + 1,
            wc_p50=0.0, rm=None if hold else credited,
            size_note=(f"advisory, uncredited: {hold}" if hold else
                       "runner-minute (bill) only — prior workflow attempts are "
                       "superseded by the latest attempt's signal."),
            realization="none", measured_evidence=me)
        f["sizing_basis"] = "measured"
        f["measured_signal"] = (
            f"run_attempt>1 prior-attempt job delta from filter=all minus "
            f"filter=latest; dominant failing job `{key}` present in latest "
            f"attempt ({prior_min:.1f} sampled prior-attempt min; scale {scale:.3g})")
        f["rerun_sample"] = {
            "retried_runs": occurrence_n, "passed_on_retry": passed_n,
            "unsettled_on_retry": unsettled_n,
            "min_retried_runs": _OPT64_MIN_RETRIED_RUNS,
            "runs_30d": int(monthly_volume), "sampled_runs": int(sample_denominator)}
        f["rerun_dominant_job"] = key
        if hold:
            f["advisory"] = True
            out.append(f)
            continue
        f["tier2_neutrality"] = {
            "proof": "post_completion_waste",
            "margin_s": None,
            "ref": ("run_attempt>1: `filter=all` exposes prior-attempt jobs, "
                    "`filter=latest` is the superseding latest attempt; the "
                    f"dominant failing job `{key}` identifies the retry cause, so "
                    "prior-attempt compute is post-completion waste"),
        }
        out.append(f)
    return out


def _detect_opt35_fail_fast_waste(
    wf_path: str, all_run_jobs: list[list[dict[str, Any]]], wf_doc: dict[str, Any],
    monthly_volume: int | None, start_idx: int, sample_denominator: int | None = None,
) -> list[dict[str, Any]]:
    specs = _opt35_shard_job_specs(wf_doc)
    if not specs or not monthly_volume or monthly_volume <= 0:
        return []
    if not all_run_jobs:
        return []

    by_job: dict[str, dict[str, Any]] = {}
    for run_jobs in all_run_jobs:
        rid = _run_id_from_jobs(run_jobs)
        for spec in specs:
            legs = [j for j in run_jobs
                    if _opt35_job_matches(spec, str(j.get("name") or ""))]
            if len(legs) < 2:
                continue
            waste_s, fail_name, sibling_names, fail_ts = _post_failure_waste_s(legs)
            if waste_s <= 0:
                continue
            key = spec["key"]
            bucket = by_job.setdefault(key, {"waste_s": 0.0, "occurrences": 0,
                                             "run_ids": [], "rows": []})
            bucket["waste_s"] += waste_s
            bucket["occurrences"] += 1
            if rid:
                bucket["run_ids"].append(rid)
            bucket["rows"].append([
                f"`{key}`",
                fail_name or "first failed shard",
                str(len(sibling_names)),
                f"{waste_s / 60.0:.1f}",
                fail_ts,
            ])
    if not by_job:
        return []

    sampled_n = max(len(all_run_jobs), int(sample_denominator or 0))
    if sampled_n <= 0:
        return []
    scale = float(monthly_volume) / float(sampled_n)
    basis = f"{monthly_volume}/30d ÷ {sampled_n} sampled all-status run(s)"

    title = "Missing `fail-fast` on Non-Diagnostic Matrix Dimensions"
    out: list[dict[str, Any]] = []
    for key, bucket in sorted(by_job.items(), key=lambda kv: (-kv[1]["waste_s"], kv[0])):
        total_waste_s = float(bucket["waste_s"])
        wasted_occurrences = int(bucket["occurrences"])
        credited = round((total_waste_s / 60.0) * scale, 1)
        if credited <= 0:
            continue
        evidence = (
            f"{wasted_occurrences} sampled failed matrix occurrence(s) left shard "
            f"sibling jobs running after the first failed shard; ~{credited:.0f} "
            f"runner-min/mo of post-failure matrix compute ({basis}).")
        me = _measured_evidence(
            ["Matrix job", "First failed shard", "Sibling shards still running",
             "Post-failure min", "Failure time"],
            bucket["rows"][:6],
            summary=evidence,
            note=("Counts only shard-indexed matrices with `strategy.fail-fast: false` "
                  "(diagnostic matrices are excluded by the same structural gate as static OPT35). "
                  "Post-failure minutes are measured after the first failed/timed-out shard "
                  "completed; sibling compute after that point cannot restore the failed run."))
        f = _new_finding(
            "OPT35", "LOW", title, wf_path, key, evidence,
            "missing-fail-fast-on-non-diagnostic-matrix-dimensions",
            _catalog_anchor("OPT35", title), start_idx + len(out) + 1,
            wc_p50=0.0, rm=credited,
            size_note=("runner-minute (bill) only — failed-run sibling shards after the "
                       "first failure are post-completion waste; diagnostic matrices stay excluded."),
            realization="none", measured_evidence=me)
        f["sizing_basis"] = "measured"
        f["measured_signal"] = (
            f"fail-fast:false shard matrix post-failure sibling compute "
            f"({wasted_occurrences} failed matrix occurrence(s); "
            f"{total_waste_s / 60.0:.1f} sampled min; "
            f"scale {scale:.3g})")
        f["tier2_neutrality"] = {
            "proof": "post_completion_waste",
            "margin_s": None,
            "ref": ("fail-fast:false shard matrix: first failed shard already makes the "
                    "run fail; sibling shard compute after that failure is post-completion waste"),
        }
        if bucket["run_ids"]:
            f["tier2_sample_run_ids"] = sorted(set(bucket["run_ids"]))
        out.append(f)
    return out


def _detect_opt57_timeout_default_burn(
    wf_path: str,
    timeout_run_jobs: list[list[dict[str, Any]]],
    jobs_per_run: list[list[dict[str, Any]]],
    wf_doc: dict[str, Any],
    monthly_volume: int | None,
    start_idx: int,
    sample_denominator: int | None = None,
) -> list[dict[str, Any]]:
    specs = _opt57_timeout_job_specs(wf_doc)
    if not specs or not timeout_run_jobs or not monthly_volume or monthly_volume <= 0:
        return []
    sampled_n = max(len(timeout_run_jobs), int(sample_denominator or 0))
    if sampled_n <= 0:
        return []

    success_by_key: dict[str, dict[str, Any]] = {}
    for spec in specs:
        durations = _opt57_success_durations_s(spec, jobs_per_run)
        if len(durations) < _MIN_TIMED_RUNS:
            continue
        p99 = _percentile(durations, 99)
        recommended_s = _opt57_recommended_timeout_s(p99)
        if recommended_s >= _OPT57_NEAR_DEFAULT_TIMEOUT_S:
            continue
        success_by_key[spec["key"]] = {
            "spec": spec,
            "durations": durations,
            "p99_s": p99,
            "recommended_s": recommended_s,
            "recommended_min": int(recommended_s / 60.0),
        }
    if not success_by_key:
        return []

    by_key: dict[str, dict[str, Any]] = {}
    for run_jobs in timeout_run_jobs:
        rid = _run_id_from_jobs(run_jobs)
        for spec in specs:
            success = success_by_key.get(spec["key"])
            if not success:
                continue
            matching = [
                j for j in run_jobs
                if _opt57_job_matches(spec, str(j.get("name") or ""))
            ]
            for job in matching:
                conclusion = str(job.get("conclusion") or "").lower()
                if conclusion not in _FAIL_FAST_FAILURE_CONCLUSIONS:
                    continue
                dur = _job_compute_s(job)
                if not (_OPT57_NEAR_DEFAULT_TIMEOUT_S <= dur
                        <= _OPT57_DEFAULT_KILL_CEILING_S):
                    continue
                recommended_s = float(success["recommended_s"])
                waste_s = max(0.0, dur - recommended_s)
                if waste_s <= 0:
                    continue
                key = spec["key"]
                bucket = by_key.setdefault(key, {
                    "spec": spec,
                    "success": success,
                    "waste_s": 0.0,
                    "occurrences": 0,
                    "run_ids": [],
                    "rows": [],
                    "samples": [],
                })
                bucket["waste_s"] += waste_s
                bucket["occurrences"] += 1
                if rid:
                    bucket["run_ids"].append(rid)
                job_name = str(job.get("name") or key)
                bucket["rows"].append([
                    f"`{rid}`" if rid else "`failed/timed_out run`",
                    f"`{job_name}`",
                    f"{dur / 60.0:.1f}",
                    f"{float(success['p99_s']) / 60.0:.1f}",
                    str(success["recommended_min"]),
                    f"{waste_s / 60.0:.1f}",
                ])
                bucket["samples"].append({
                    "run_id": rid,
                    "job_name": job_name,
                    "conclusion": conclusion,
                    "duration_s": round(dur, 3),
                    "waste_s": round(waste_s, 3),
                })

    if not by_key:
        return []

    scale = float(monthly_volume) / float(sampled_n)
    basis = f"{monthly_volume}/30d ÷ {sampled_n} sampled all-status run(s)"
    catalog_title = "Missing `timeout-minutes` on Known-Flaky Integration Jobs"
    out: list[dict[str, Any]] = []
    for key, bucket in sorted(by_key.items(), key=lambda kv: (-kv[1]["waste_s"], kv[0])):
        total_waste_s = float(bucket["waste_s"])
        credited = round((total_waste_s / 60.0) * scale, 1)
        if credited <= 0:
            continue
        success = bucket["success"]
        occurrence_n = int(bucket["occurrences"])
        p99_s = float(success["p99_s"])
        recommended_min = int(success["recommended_min"])
        success_n = len(success["durations"])
        evidence = (
            f"{occurrence_n} sampled failed/timed-out `{key}` job occurrence(s) burned "
            f"near GitHub's 360 minute default timeout while the same job's successful "
            f"samples had p99 {p99_s / 60.0:.1f} min over {success_n} timed sample(s). "
            f"An explicit `timeout-minutes: {recommended_min}` stays above the measured "
            f"p99 and would avoid ~{credited:.0f} runner-min/mo of default-timeout "
            f"burn ({basis}).")
        me = _measured_evidence(
            ["Run", "Job", "Failed duration min", "Successful p99 min",
             "Recommended timeout min", "Default-timeout burn min"],
            bucket["rows"][:6],
            summary=evidence,
            note=("Counts only jobs whose workflow YAML lacks `timeout-minutes`, whose "
                  "failed/timed-out sampled job duration reached at least 95% of "
                  "GitHub's 360 minute default (and no more than 15 minutes past it, "
                  "the band a default-timeout kill lands in), and whose successful samples provide "
                  f"at least {_MIN_TIMED_RUNS} timed runs for a p99-backed timeout. "
                  "The recommendation is the next minute above max(p99+10m, p99*1.5, "
                  "15m), and is withheld if that approaches the 360 minute default."))
        f = _new_finding(
            "OPT57", "MEDIUM", catalog_title, wf_path, key, evidence,
            "missing-timeout-minutes-on-known-flaky-integration-jobs",
            _catalog_anchor("OPT57", catalog_title), start_idx + len(out) + 1,
            wc_p50=0.0, rm=credited,
            size_note=("runner-minute (bill) only — failed/timed-out run burn after "
                       "a p99-backed timeout cannot produce a green merge result."),
            realization="none", measured_evidence=me)
        f["sizing_basis"] = "measured"
        f["measured_signal"] = (
            f"near-default timeout burn for `{key}` "
            f"({occurrence_n} failed/timed-out occurrence(s); "
            f"{total_waste_s / 60.0:.1f} sampled min above timeout-minutes "
            f"{recommended_min}; successful p99 {p99_s:.1f}s over {success_n} "
            f"timed sample(s); scale {scale:.3g})")
        f["tier2_neutrality"] = {
            "proof": "post_completion_waste",
            "margin_s": None,
            "ref": ("failed/timed-out run: near-default timeout burn happens after "
                    "the job has exceeded a timeout-minutes value derived above "
                    "the same job's successful p99; that failed-run compute cannot "
                    "produce a green merge result"),
        }
        f["timeout_default_burn"] = {
            "kind": "opt57_timeout_default_burn",
            "job_key": key,
            "job_template": str(bucket["spec"].get("template") or key),
            "default_timeout_minutes": int(_GHA_DEFAULT_JOB_TIMEOUT_S / 60.0),
            "near_default_threshold_s": round(_OPT57_NEAR_DEFAULT_TIMEOUT_S, 3),
            "default_kill_ceiling_s": round(_OPT57_DEFAULT_KILL_CEILING_S, 3),
            "successful_duration_p99_s": p99_s,
            "successful_duration_samples": success_n,
            "recommended_timeout_minutes": recommended_min,
            "sampled_timeout_occurrences": occurrence_n,
            "sampled_timeout_burn_min": round(total_waste_s / 60.0, 1),
            "sample_denominator": sampled_n,
            "monthly_volume": monthly_volume,
            "scale": round(scale, 6),
            "runner_min_saving": credited,
            "run_ids": sorted(set(str(r) for r in bucket["run_ids"] if str(r))),
            "samples": bucket["samples"],
        }
        f["guardrail"] = (
            "Set timeout-minutes above the measured successful p99 with buffer, "
            "then re-run the workflow. Do not use this recommendation for jobs "
            "whose legitimate successful runtime is close to GitHub's default "
            "timeout or whose long tail is an expected workload.")
        out.append(f)
    return out


def _run_start_ts(run: dict[str, Any]) -> str:
    return str(run.get("run_started_at") or run.get("created_at") or "")


def _consecutive_same_sha_count(runs: list[dict[str, Any]]) -> tuple[int, int]:
    ordered = sorted(runs, key=_run_start_ts)
    redundant = 0
    groups = 0
    prev_sha: str | None = None
    group_len = 0
    for r in ordered:
        sha = str(r.get("head_sha") or "")
        if not sha:
            prev_sha = None
            group_len = 0
            continue
        if sha == prev_sha:
            group_len += 1
            redundant += 1
            if group_len == 2:
                groups += 1
        else:
            prev_sha = sha
            group_len = 1
    return redundant, groups


def _consecutive_same_sha_run_ids(runs: list[dict[str, Any]]) -> list[str]:
    ordered = sorted(runs, key=_run_start_ts)
    out: list[str] = []
    prev_sha: str | None = None
    for r in ordered:
        sha = str(r.get("head_sha") or "")
        if not sha:
            prev_sha = None
            continue
        rid = _run_id(r)
        if sha == prev_sha:
            if rid:
                out.append(rid)
        else:
            prev_sha = sha
    return out


_OPT36_INTERPRETED_CODEQL_LANGUAGES = frozenset({
    "javascript", "javascript-typescript", "typescript", "python", "ruby", "actions"})
_OPT36_ALWAYS_RELEVANT_PREFIXES = (".github/workflows/", ".github/codeql/",
                                   ".github/actions/")


def _opt36_codeql_languages(job: dict[str, Any], raw: Any) -> list[str] | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    match = re.fullmatch(r"\$\{\{\s*matrix\.([A-Za-z0-9_-]+)\s*\}\}", text)
    if match:
        key = match.group(1)
        strategy = job.get("strategy")
        matrix = strategy.get("matrix") if isinstance(strategy, dict) else None
        if not isinstance(matrix, dict):
            return None
        values: list[str] = []
        base = matrix.get(key)
        if base is not None:
            if not isinstance(base, list) or not all(isinstance(v, str) for v in base):
                return None
            values.extend(base)
        include = matrix.get("include")
        if include is not None:
            if not isinstance(include, list):
                return None
            for row in include:
                if not isinstance(row, dict):
                    return None
                if key in row:
                    if not isinstance(row[key], str):
                        return None
                    values.append(row[key])
        text = ",".join(values)
    elif "${{" in text:
        return None
    langs = [part.strip().lower() for part in re.split(r"[,\s]+", text) if part.strip()]
    return langs or None


def _opt36_scanner_paths_ignore(wf_doc: dict[str, Any]) -> list[str]:
    try:
        import yaml
    except ImportError:
        return []
    jobs = wf_doc.get("jobs") if isinstance(wf_doc, dict) else None
    if not isinstance(jobs, dict) or not jobs:
        return []
    shared: list[str] | None = None
    for job in jobs.values():
        if not isinstance(job, dict) or "uses" in job:
            return []
        steps = job.get("steps")
        if not isinstance(steps, list):
            return []
        inits = [step for step in steps if isinstance(step, dict)
                 and "codeql-action/init" in str(step.get("uses") or "").lower()]
        if not inits:
            return []
        for step in inits:
            with_ = step.get("with")
            if not isinstance(with_, dict) or with_.get("config-file"):
                return []
            langs = _opt36_codeql_languages(job, with_.get("languages"))
            if not langs or any(lang not in _OPT36_INTERPRETED_CODEQL_LANGUAGES
                                for lang in langs):
                return []
            raw = with_.get("config")
            if not isinstance(raw, str) or not raw.strip():
                return []
            try:
                config = yaml.safe_load(raw)
            except yaml.YAMLError:
                return []
            values = config.get("paths-ignore") if isinstance(config, dict) else None
            if isinstance(values, str):
                values = [values]
            if not isinstance(values, list) or not values or not all(
                    isinstance(value, str) and value.strip() for value in values):
                return []
            cleaned = list(dict.fromkeys(str(value) for value in values))
            if shared is None:
                shared = cleaned
            elif shared != cleaned:
                return []
    return shared or []


def _opt36_compare_paths(client: GhClient, repo: str,
                         runs: list[dict[str, Any]],
                         wf_doc: dict[str, Any]) -> dict[tuple[str, str], list[str] | None]:
    if not _opt36_scanner_paths_ignore(wf_doc):
        return {}
    ordered = sorted(runs, key=_run_start_ts)
    pairs = list(dict.fromkeys(
        (str(before.get("head_sha") or ""), str(after.get("head_sha") or ""))
        for before, after in zip(ordered, ordered[1:])
        if before.get("head_sha") and after.get("head_sha")
        and before.get("head_sha") != after.get("head_sha")))
    out: dict[tuple[str, str], list[str] | None] = {}
    for base, head in pairs:
        endpoint = (f"repos/{repo}/compare/{quote(base, safe='')}..."
                    f"{quote(head, safe='')}")
        doc = client.json(endpoint, allow_missing=True)
        files = doc.get("files") if isinstance(doc, dict) else None
        if (not isinstance(files, list) or len(files) >= 300
                or doc.get("status") not in ("ahead", "identical")):
            out[(base, head)] = None
            continue
        names = [str(row.get("filename") or "") for row in files
                 if isinstance(row, dict) and row.get("filename")]
        if len(names) != len(files):
            out[(base, head)] = None
            continue
        names.extend(str(row["previous_filename"]) for row in files
                     if row.get("previous_filename"))
        out[(base, head)] = list(dict.fromkeys(names))
    return out


def _opt36_redundant_input_pairs(
    runs: list[dict[str, Any]], patterns: list[str],
    changed_paths_by_pair: dict[tuple[str, str], list[str] | None],
) -> list[dict[str, Any]]:
    ordered = sorted(runs, key=_run_start_ts)
    pairs: list[dict[str, Any]] = []
    for before, after in zip(ordered, ordered[1:]):
        base = str(before.get("head_sha") or "")
        head = str(after.get("head_sha") or "")
        if not base or not head:
            continue
        if base == head:
            kind, paths = "same_head", []
        else:
            if str(before.get("conclusion") or "") != "success":
                continue
            paths = changed_paths_by_pair.get((base, head))
            if paths is None or not patterns or not all(
                    not path.startswith(_OPT36_ALWAYS_RELEVANT_PREFIXES)
                    and _opt32_ignored_by_patterns(path, patterns) for path in paths):
                continue
            kind = "excluded_only"
        pairs.append({"base": base, "head": head, "run_id": _run_id(after),
                      "kind": kind, "changed_paths": list(paths)})
    return pairs


def _detect_opt36_schedule_burn(
    wf_path: str, all_runs: list[dict[str, Any]],
    jobs_per_run: list[list[dict[str, Any]]], wf_doc: dict[str, Any],
    monthly_schedule_volume: int | None, start_idx: int, *,
    changed_paths_by_pair: dict[tuple[str, str], list[str] | None] | None = None,
) -> list[dict[str, Any]]:
    on = _wf_on(wf_doc)
    if not _on_has_event(on, "schedule"):
        return []
    if not monthly_schedule_volume or monthly_schedule_volume <= 0:
        return []
    schedule_runs = [r for r in all_runs if str(r.get("event") or "") == "schedule"]
    if len(schedule_runs) < 2:
        return []
    patterns = _opt36_scanner_paths_ignore(wf_doc)
    redundant_pairs = _opt36_redundant_input_pairs(
        schedule_runs, patterns, changed_paths_by_pair or {})
    redundant = len(redundant_pairs)
    groups = redundant
    redundant_run_ids = [str(row["run_id"]) for row in redundant_pairs
                         if row.get("run_id")]
    if redundant <= 0:
        return []

    per_run_min, n_timed = _mean_run_compute_min(jobs_per_run)
    if per_run_min <= 0 or n_timed < _MIN_TIMED_RUNS:
        return []
    scale, basis = _elim_scale_and_basis(monthly_schedule_volume, len(schedule_runs), n_timed)
    credited = round(redundant * per_run_min * scale, 1)
    if credited <= 0:
        return []
    repeated_pct = round(100 * redundant / max(len(schedule_runs), 1))

    excluded_only = sum(row["kind"] == "excluded_only" for row in redundant_pairs)
    same_head = redundant - excluded_only
    title = "Cron Schedule Too Frequent"
    evidence = (
        f"{redundant} scheduled run(s) re-ran with unchanged scanner inputs in the "
        f"sampled schedule slice ({same_head} same-head_sha; {excluded_only} diff(s) "
        "touching only explicit scanner exclusions) "
        f"({repeated_pct}% of {len(schedule_runs)} schedule run(s)); "
        f"runner-minute saving: ~{credited:.0f}/mo of schedule-event compute ({basis}).")
    me = _measured_evidence(
        ["Workflow", "Consecutive unchanged-input schedule runs", "Mean compute/run", "Credited runner-min/mo"],
        [[f"`{wf_path}`", f"{redundant} redundant run(s) in {groups} group(s)",
          f"{per_run_min:.1f} job-min over {n_timed} timed run(s)", f"~{credited:.0f}"]],
        summary=evidence,
        note=("Schedule burn is counted only on event=schedule runs whose head_sha repeats "
              "or whose complete compare touches only explicit scanner exclusions. "
              "Basis: the count is from the all-status schedule slice; "
              f"the per-run price is the mean of {n_timed} successful schedule-event "
              "timed run(s). "
              "GUARDRAIL: confirm the current cadence is not an operational SLA before "
              "increasing the cron interval."))
    f = _new_finding(
        "OPT36", "LOW", title, wf_path, "", evidence,
        "cron-schedule-too-frequent",
        _catalog_anchor("OPT36", title), start_idx + 1,
        wc_p50=0.0, rm=credited,
        size_note=("runner-minute (bill) only — schedule-event runs do not gate a PR; "
                   "frequency change must preserve any operational cadence requirement."),
        realization="none", measured_evidence=me)
    f["sizing_basis"] = "measured"
    f["measured_signal"] = (
        f"event=schedule total_count x mean job-minutes "
        f"({monthly_schedule_volume} schedule run(s)/30d; {redundant} unchanged-input "
        f"redundant run(s), including {same_head} same-head_sha; {n_timed} timed "
        f"run(s); scale {scale:.3g})")
    f["tier2_neutrality"] = {
        "proof": "non_pr_event",
        "margin_s": None,
        "ref": ("event=schedule subset only; consecutive unchanged-input schedule runs; "
                "schedule is not a developer PR/merge event"),
    }
    f["tier2_run_subset_events"] = ["schedule"]
    if redundant_run_ids:
        f["tier2_sample_run_ids"] = redundant_run_ids
    f["runner_minute_effect"] = {"direction": "saving",
                                 "runner_min_per_month": credited}
    f["opt36_unchanged_inputs"] = {
        "same_head_pairs": same_head,
        "excluded_only_pairs": excluded_only,
        "paths_ignore": patterns,
        "pairs": redundant_pairs,
    }
    f["fix_strategy_detail"] = (
        "Compare the current commit with each scanner category's last successful scan; "
        "skip only categories with no relevant change, and run the scan whenever the "
        "comparison cannot complete.")
    f["guardrail"] = ("Confirm the cron cadence is not an operational SLA; prefer widening "
                      "the interval only for cleanup/triage/build jobs where delayed execution "
                      "is acceptable.")
    return [f]


def _supersede_static_pattern(findings: list[dict[str, Any]], measured: list[dict[str, Any]],
                              pattern: str, reason: str) -> None:
    measured_by_wf = {
        str(f.get("workflow_file") or ""): str(f.get("id") or "")
        for f in measured
        if str(f.get("pattern") or "") == pattern and f.get("id")
    }
    if not measured_by_wf:
        return
    for f in findings:
        wf = str(f.get("workflow_file") or "")
        if (str(f.get("pattern") or "") == pattern
                and wf in measured_by_wf
                and f.get("sizing_basis") != "measured"
                and not f.get("tier2_neutrality")):
            f["tier2_superseded_by"] = measured_by_wf[wf]
            f["tier2_superseded_reason"] = reason


def _supersede_static_opt35(findings: list[dict[str, Any]],
                            measured: list[dict[str, Any]]) -> None:
    measured_by_job = {
        (str(f.get("workflow_file") or ""), str(job)): str(f.get("id") or "")
        for f in measured
        if str(f.get("pattern") or "") == "OPT35" and f.get("id")
        for job in (f.get("affected_jobs") or [])
        if str(job)
    }
    if not measured_by_job:
        return
    for f in findings:
        if (str(f.get("pattern") or "") != "OPT35"
                or f.get("sizing_basis") == "measured"
                or f.get("tier2_neutrality")):
            continue
        wf = str(f.get("workflow_file") or "")
        matches = sorted({
            measured_by_job[(wf, str(job))]
            for job in (f.get("affected_jobs") or [])
            if (wf, str(job)) in measured_by_job
        })
        if matches:
            f["tier2_superseded_by"] = matches[0]
            f["tier2_superseded_reason"] = (
                "measured OPT35 fail-fast finding for the same workflow/job")


def _supersede_static_opt36(findings: list[dict[str, Any]],
                            measured: list[dict[str, Any]]) -> None:
    _supersede_static_pattern(
        findings, measured, "OPT36",
        "measured OPT36 schedule-burn finding for the same workflow")


_OPT107_SIDE_EFFECT_STEP_RE = _re.compile(
    r"(\b(npm|pnpm|yarn|cargo|twine|poetry|gem)\s+(publish|upload|push)\b|"
    r"\bdocker\s+push\b|\bgit\s+push\b|\bgh\s+release\b|\bdeploy\b|"
    r"\bterraform\s+apply\b|\bkubectl\s+apply\b|\bhelm\s+(upgrade|install)\b|"
    r"\bmigrat)", _re.IGNORECASE)
_OPT107_SIDE_EFFECT_USES_RE = _re.compile(
    r"(deploy|release|publish|pages|docker/build-push|aws-actions/|azure/webapps)",
    _re.IGNORECASE)


def _opt107_side_effect_job_names(wf_doc: dict[str, Any]) -> set[str]:
    jobs = wf_doc.get("jobs") if isinstance(wf_doc, dict) else None
    if not isinstance(jobs, dict):
        return set()
    names: set[str] = set()
    for key, job in jobs.items():
        if not isinstance(job, dict):
            continue
        labels = {str(key)}
        if isinstance(job.get("name"), str):
            labels.add(job["name"])
        side_effect = (any(_RELEASE_LIKE_RE.search(label) for label in labels)
                       or job.get("environment") not in (None, "", {}))
        steps = job.get("steps") if isinstance(job.get("steps"), list) else []
        for step in steps:
            if not isinstance(step, dict):
                continue
            run, uses = step.get("run"), step.get("uses")
            if ((isinstance(run, str) and _OPT107_SIDE_EFFECT_STEP_RE.search(run))
                    or (isinstance(uses, str)
                        and _OPT107_SIDE_EFFECT_USES_RE.search(uses.split("@", 1)[0]))):
                side_effect = True
        if side_effect:
            names.update(label.strip().lower() for label in labels if label.strip())
    return names


def _opt107_job_is_side_effect(job_name: str, side_effect_names: set[str]) -> bool:
    name = job_name.strip().lower()
    return any(name == label or name.startswith(label + " (")
               or name.startswith(label + " / ")
               for label in side_effect_names)


def _detect_opt107_default_branch_batching(
    wf_path: str,
    all_runs: list[dict[str, Any]],
    push_jobs_by_run: dict[str, list[dict[str, Any]]],
    wf_doc: dict[str, Any],
    default_branch: str | None,
    start_idx: int,
    *,
    monthly_push_volume: "int | None | Callable[[], int | None]" = None,
) -> list[dict[str, Any]]:
    if (not default_branch or not _on_has_event(_wf_on(wf_doc), "push")
            or _wf_is_release_like(wf_path, wf_doc)):
        return []

    spans: list[tuple[_dt.datetime, _dt.datetime, dict[str, Any]]] = []
    for run in all_runs:
        conclusion = str(run.get("conclusion") or "").lower()
        if (str(run.get("event") or "") != "push"
                or str(run.get("head_branch") or "") != default_branch
                or conclusion in {"", "cancelled", "skipped"}):
            continue
        start = _parse_dt(str(run.get("run_started_at") or run.get("created_at") or ""))
        end = _parse_dt(str(run.get("updated_at") or ""))
        if start is None or end is None or end < start:
            continue
        spans.append((start, end, run))
    spans.sort(key=lambda item: (item[0], str(item[2].get("id") or "")))
    if len(spans) < _OPT107_MIN_BATCHABLE_RUNS + 1:
        return []

    clusters: list[list[tuple[_dt.datetime, _dt.datetime, dict[str, Any]]]] = []
    cluster = [spans[0]]
    for span in spans[1:]:
        if (span[0] - cluster[-1][1]).total_seconds() <= _OPT107_BATCH_WINDOW_S:
            cluster.append(span)
        else:
            clusters.append(cluster)
            cluster = [span]
    clusters.append(cluster)

    dense_clusters = [rows for rows in clusters if len(rows) > 1]
    batchable = [run for rows in dense_clusters for _start, _end, run in rows[:-1]]
    share = len(batchable) / len(spans)
    if (len(batchable) < _OPT107_MIN_BATCHABLE_RUNS
            or share < _OPT107_MIN_BATCHABLE_SHARE):
        return []

    eligible_run_ids = {str(run.get("id") or "") for _start, _end, run in spans}
    side_effect_names = _opt107_side_effect_job_names(wf_doc)
    excluded_jobs: set[str] = set()
    validation_jobs_by_run: dict[str, list[dict[str, Any]]] = {}
    for run_id, run_jobs in push_jobs_by_run.items():
        kept_jobs = []
        for job in run_jobs:
            job_name = str(job.get("name") or "")
            if _opt107_job_is_side_effect(job_name, side_effect_names):
                excluded_jobs.add(job_name)
            else:
                kept_jobs.append(job)
        validation_jobs_by_run[run_id] = kept_jobs
    push_jobs_by_run = validation_jobs_by_run
    compute_by_run: dict[str, float] = {}
    for run_id, jobs in push_jobs_by_run.items():
        if run_id not in eligible_run_ids:
            continue
        seconds = sum(
            duration
            for job in jobs
            if (duration := _duration_s(job.get("started_at"), job.get("completed_at")))
            is not None and duration > 0)
        if seconds > 0:
            compute_by_run[run_id] = seconds / 60.0
    if len(compute_by_run) < _MIN_TIMED_RUNS:
        return []

    credited_runs: list[tuple[str, float]] = []
    for rows in dense_clusters:
        span_s = max((rows[-1][0] - rows[0][0]).total_seconds(), 0.0)
        replacement_runs = min(
            len(rows), math.ceil(span_s / _OPT107_BATCH_WINDOW_S) + 1)
        removable_count = max(len(rows) - replacement_runs, 0)
        candidates = sorted(
            ((str(run.get("id") or ""), compute_by_run[str(run.get("id") or "")])
             for _start, _end, run in rows[:-1]
             if str(run.get("id") or "") in compute_by_run),
            key=lambda item: (item[1], item[0]))
        credited_runs.extend(candidates[:removable_count])
    credited = round(sum(minutes for _run_id_value, minutes in credited_runs), 1)
    if credited <= 0:
        return []

    timed_n = len(compute_by_run)
    credited_n = len(credited_runs)
    mean_credited_min = credited / credited_n

    sampled_runs = sum(
        1 for run in all_runs
        if (str(run.get("event") or "") == "push"
            and str(run.get("head_branch") or "") == default_branch))
    volume = (monthly_push_volume() if callable(monthly_push_volume)
              else monthly_push_volume)
    monthly: float | None = None
    monthly_cap: float | None = None
    unsized_reason = ""
    if (isinstance(volume, int) and not isinstance(volume, bool) and volume > 0
            and sampled_runs > 0):
        mean_validation_min = sum(compute_by_run.values()) / len(compute_by_run)
        monthly_cap = round(mean_validation_min * volume, 1)
        monthly = round(min(credited * volume / sampled_runs, monthly_cap), 1)
        if monthly <= 0:
            monthly = None
            unsized_reason = "monthly estimate rounds to zero runner-minutes"
    if monthly is None and not unsized_reason:
        unsized_reason = "30-day default-branch push count unknown"
    monthly_text = (
        f"~−{monthly:g} runner-min/mo (estimate from {sampled_runs} sampled runs, "
        f"x{volume}/{sampled_runs} to the 30-day push volume)" if monthly is not None
        else f"runner-minute saving: unsized ({unsized_reason})")

    title = "Default-Branch Full CI Runs Too Often to Stay Current"
    evidence = (
        f"{len(batchable)} of {len(spans)} completed default-branch push runs "
        f"(of {sampled_runs} sampled) ({share * 100:.0f}%) were replaced by another push before or within one hour "
        f"of finishing. After reserving conservative hourly replacement slots, "
        f"{credited_n} run(s) have their own readable compute "
        f"({mean_credited_min:.1f} runner-min/run; {timed_n} timed run(s) total); "
        f"runner-minute effect: −{credited:g} runner-min in the sampled window "
        f"(saving); monthly: {monthly_text}." + (
            f" {len(excluded_jobs)} side-effect job(s) "
            f"({', '.join(sorted(excluded_jobs))}) stay on the push event and are "
            "not priced." if excluded_jobs else ""))
    measured = _measured_evidence(
        ["Workflow", "Batchable pushes", "Measured compute/run",
         "Credited removals", "Runner-minute effect"],
        [[f"`{wf_path}`",
          f"{len(batchable)} of {len(spans)} completed, of {sampled_runs} sampled "
          f"({share * 100:.0f}%)",
          f"{mean_credited_min:.1f} runner-min over {timed_n} timed run(s)",
          str(credited_n),
          f"−{credited:g} runner-min in the sample (saving); {monthly_text}"]],
        summary=evidence,
        note=("Safest-first fix: keep the pull-request gate unchanged; run the full "
              "default-branch suite hourly against the current tip, retain "
              "workflow_dispatch, and use a repository variable to switch back to "
              "per-push validation. Do not batch release, deploy, or migration work. "
              "The estimate reserves a conservative number of hourly replacement "
              "runs, then credits only removable runs with their own readable "
              "completed-job compute; it never extrapolates onto an unreadable run. "
              "The monthly figure scales the sample saving by the workflow's 30-day "
              "default-branch push-run count over the sampled runs, capped at the "
              "measured 30-day validation compute, and is an estimate."))
    finding = _new_finding(
        "OPT107", "HIGH", title, wf_path, "", evidence,
        "batch-default-branch-full-ci", _catalog_anchor("OPT107", title),
        start_idx + 1, wc_p50=0.0, rm=monthly,
        size_note=(f"runner-minute effect: saving (negative) — {monthly_text}; "
                   f"sampled-window effect −{credited:g} runner-min after reserving "
                   "hourly replacement validations; pull-request wait unchanged"),
        realization="none", measured_evidence=measured)
    finding["sample_runner_min_effect"] = -credited
    finding["sample_runner_min_saving"] = credited
    if monthly is not None:
        finding["monthly_estimate_basis"] = {
            "runs_30d": volume, "sampled_runs": sampled_runs,
            "sample_saving_min": credited, "cap_min": monthly_cap,
        }
    else:
        finding["runner_min_unsized_reason"] = unsized_reason
    finding["batchable_run_count"] = len(batchable)
    finding["credited_run_count"] = credited_n
    finding["credited_run_ids"] = [run_id for run_id, _minutes in credited_runs]
    finding["batchable_sample_count"] = len(spans)
    finding["batchable_run_share"] = round(share, 4)
    finding["batch_window_s"] = _OPT107_BATCH_WINDOW_S
    finding["excluded_side_effect_jobs"] = sorted(excluded_jobs)
    finding["measured_signal"] = (
        "default-branch pushes replaced before or within one hour of completion, "
        "less conservative hourly replacements, x each credited run's own completed "
        "job compute")
    finding["affected_jobs"] = sorted({
        str(job.get("name") or "")
        for run_id, _minutes in credited_runs
        for job in push_jobs_by_run.get(run_id, [])
        if str(job.get("name") or "")
    })
    run_ids = [run_id for run_id, _minutes in credited_runs]
    if run_ids:
        finding["tier2_sample_run_ids"] = run_ids
    return [finding]


def _detect_opt46_superseded_runs(
    wf_path: str, all_runs: list[dict[str, Any]],
    jobs_per_run: list[list[dict[str, Any]]], wf_doc: dict[str, Any],
    monthly_volume: int | None, start_idx: int,
) -> list[dict[str, Any]]:
    on = _wf_on(wf_doc)
    if not (_on_has_event(on, "push") or _on_has_event(on, "pull_request")):
        return []
    if _wf_has_cancelling_concurrency(wf_doc) or _wf_is_release_like(wf_path, wf_doc):
        return []
    if not monthly_volume or monthly_volume <= 0:
        return []  # dormant / unknown 30d volume → can't size a /mo figure honestly

    by_branch: dict[str, list[dict[str, Any]]] = {}
    for r in all_runs:
        b = r.get("head_branch")
        if b:
            by_branch.setdefault(str(b), []).append(r)
    multi = {b: rs for b, rs in by_branch.items() if len(rs) >= 2}
    if not multi:
        return []

    tally = _RemainderTally()
    n_overlap_branches = 0
    for rs in multi.values():
        bt = _superseded_remainder(rs)
        tally.add(bt)
        if bt.superseded_n > 0:
            n_overlap_branches += 1
    elim_confirmed = tally.superseded_n
    if elim_confirmed <= 0:
        return []  # no runs overlapped → cancel-in-progress would save nothing
    elim_naive = sum(len(rs) - 1 for rs in multi.values())

    per_run_min, n_timed = _mean_run_compute_min(jobs_per_run)
    if per_run_min <= 0 or n_timed < _MIN_TIMED_RUNS:
        return []  # too few timed runs to price the mean reliably (outlier-fragile)

    sampled_n = len(all_runs)
    scale, basis = _elim_scale_and_basis(monthly_volume, sampled_n, n_timed)
    remainder_ratio = tally.mean_remainder_fraction  # in [0, 1]
    credited = round(tally.remainder_units * per_run_min * scale, 1)
    upper_min = round(elim_naive * per_run_min * scale, 1)
    if credited <= 0:
        return []
    rng = f"{credited:.0f}–{upper_min:.0f}"
    rem_pct = f"{remainder_ratio * 100:.0f}%"
    sigma_pct = (f"{tally.sum_remainder_s / tally.sum_duration_s * 100:.0f}%"
                 if tally.sum_duration_s > 0 else "n/a")
    trig = "/".join(f"`{t}`" for t in ("pull_request", "push")
                    if _on_has_event(on, t))

    title = ("Superseded Runs Not Cancelled (Missing Concurrency or "
             "`cancel-in-progress: false`)")
    skip_note = (
        f" {tally.skipped_missing_ts} run(s) on these branches lacked usable timestamps "
        "and were excluded from both the count and the remainder."
        if tally.skipped_missing_ts else "")
    evidence = (
        f"{elim_confirmed} run(s) across {n_overlap_branches} branch(es) were superseded "
        f"(a newer run started before they finished) in the sampled window; "
        f"~{rng} runner-min/mo of cancellable-remainder compute — the lower figure credits "
        f"only the {rem_pct} mean remainder each superseded run would have burned AFTER its "
        f"successor started, not the whole run ({basis}). Superseded attribution is INFERENCE "
        f"— the API marks no run 'cancelled-by-concurrency'.")
    me = _measured_evidence(
        ["Workflow", "Overlapping (raced) runs", "Mean compute/run (timed basis)",
         "Reclaimable remainder (mean per run)", "Reclaimable runner-min/mo (range)"],
        [[f"`{wf_path}`", f"{elim_confirmed} confirmed (naive {elim_naive})",
          f"{per_run_min:.1f} job-min over {n_timed} timed run(s)",
          f"{rem_pct} of run (Σremainder/Σduration {sigma_pct})",
          f"~{rng} (lower=remainder, upper=naive runs-1)"]],
        summary=evidence,
        note=("Superseded = a run a NEWER run started before it finished — measured "
              "by timestamp overlap, so sequential (non-racing) commits are NOT charged. "
              "Cancellation cause is unknowable from the API, so the attribution is "
              "INFERENCE. REMAINDER BASIS: cancel-in-progress cancels a superseded run the "
              "moment its successor starts, so only the compute AFTER that moment is "
              "reclaimable — the credited (lower) figure prices the MEAN per-run compute "
              f"pro-rated by each superseded run's wall-clock remainder fraction (mean "
              f"{rem_pct}; Σremainder/Σduration {sigma_pct}), NOT the whole run; exact "
              "per-second compute is unknowable because a run's jobs run in parallel, so the "
              "pro-rata of the mean is the honest estimate. The whole-run figure is now only "
              "the loose UPPER bound (naive runs-1). "
              f"Basis: the superseded COUNT and the remainder ratio are from the all-status "
              f"slice ({sampled_n} runs, from each run's own timestamps); the per-run PRICE "
              f"is the mean of {n_timed} PR-success timed runs (superseded runs' own jobs "
              f"aren't fetched) — different populations.{skip_note} "
              "GUARDRAIL: verify this is NOT a deploy/release/publish workflow (a "
              "mid-flight run may be uploading artifacts / pushing a tag) before "
              "enabling cancellation — and take the predicate from the catalog recipe, "
              "which scopes cancellation with an expression; never a bare "
              "`cancel-in-progress: true`, which also kills in-flight runs on the "
              "default branch and on release tags. ROUTING: this workflow triggers on "
              f"{trig} — with a `pull_request` trigger use the catalog's DEFAULT "
              "(PR-scoped) predicate; without one, the PR-scoped predicate is never "
              "true and saves nothing, so use the catalog's WIDENED predicate. "
              "The PR-scoped predicate enables cancellation only on incoming pull requests. "
              "The widened predicate also enables cancellation on feature-branch pushes. "
              "PENDING-RUN SAFETY: By default (`queue: single`), GitHub keeps at most one "
              "running and one pending run in a concurrency group. If a third run joins while "
              "one is running and another is pending, the new run replaces the older pending run "
              "even when `cancel-in-progress` is false. Both blocks use the same combined group: "
              "default-branch and tag runs select their unique `github.run_id` so they cannot "
              "replace one another; feature-branch push and PR runs share a repository-qualified "
              "branch key for cancellation and OPT47 dedup. Group key: "
              "`${{ github.workflow }}-${{ (github.ref == format('refs/heads/{0}', "
              "github.event.repository.default_branch) || startsWith(github.ref, "
              "'refs/tags/')) && github.run_id || format('{0}/{1}', "
              "github.event.pull_request.head.repo.full_name || github.repository, "
              "github.head_ref || github.ref_name) }}`. Same-named branches from "
              "different forks stay in separate groups. Do not add `github.event_name` to "
              "this group when the same workflow handles both events: adding `github.event_name` "
              "to a `push` + `pull_request` workflow splits one branch into separate event groups, "
              "so the OPT47 push+PR duplicate runs can no longer supersede or cancel one another. "
              "If a dedicated default-branch workflow needs serial validation, use a shared group "
              "with `queue: max` and `cancel-in-progress: false`. GitHub allows up to 100 pending "
              "runs and processes them in the order they start waiting. Keep this queue separate "
              "from feature-branch cancellation: `queue: max` cannot be combined with "
              "a `cancel-in-progress` value of `true`."))
    f = _new_finding(
        "OPT46", "MEDIUM", title, wf_path, "", evidence,
        "superseded-runs-not-cancelled-missing-concurrency-or-cancel-",
        _catalog_anchor("OPT46", title), start_idx + 1,
        wc_p50=0.0, rm=credited,
        size_note=("runner-minute (bill) only — superseded runs don't gate the merge "
                   "(the latest run does); range is lower(cancellable remainder)–"
                   "upper(naive runs-1)."),
        realization="none", measured_evidence=me)
    f["measured_signal"] = (
        f"remainder-weighted superseded runs x mean job-minutes "
        f"({elim_confirmed} confirmed, {rem_pct} mean remainder; naive {elim_naive}; "
        f"{n_timed} timed run(s); scale {scale:.3g})")
    f["superseded_confirmed_n"] = int(elim_confirmed)
    f["superseded_slice_n"] = int(sampled_n)
    f["explicit_cancel_disabled"] = _wf_explicit_cancel_disabled(wf_doc)
    f["tier2_neutrality"] = {
        "proof": "post_completion_waste",
        "margin_s": None,
        "ref": ("superseded runs: same head_branch, a newer run started before this "
                "one finished (timestamp overlap); cancellation cause is inference"),
    }
    f["runner_min_range_s"] = [credited, upper_min]
    f["superseded_remainder_ratio"] = round(remainder_ratio, 4)
    f["superseded_remainder_units"] = round(tally.remainder_units, 4)
    f["superseded_remainder_seconds"] = [round(tally.sum_remainder_s, 1),
                                         round(tally.sum_duration_s, 1)]
    if tally.skipped_missing_ts:
        f["superseded_skipped_missing_ts"] = int(tally.skipped_missing_ts)
    run_ids = [rid for rs in multi.values() for rid in _superseded_run_ids(rs)]
    if run_ids:
        f["tier2_sample_run_ids"] = run_ids
    return [f]


def _push_double_triggers_with_pr(on: Any, default_branch: str | None) -> bool:
    if not (_on_has_event(on, "push") and _on_has_event(on, "pull_request")):
        return False
    if not isinstance(on, dict):
        return True  # list/str form (e.g. `on: [push, pull_request]`) — unscoped
    push = on.get("push")
    if not isinstance(push, dict):
        return True  # `push:` with no sub-config → all branches
    branches = push.get("branches")
    if branches is None:
        if "tags" in push and "branches-ignore" not in push:
            return False
        return True
    if isinstance(branches, str):
        branches = [branches]
    if not isinstance(branches, list):
        return True
    defaults = {default_branch, "main", "master"} - {None}
    return not all(str(b) in defaults for b in branches)


def _detect_opt47_double_trigger(
    wf_path: str, all_runs: list[dict[str, Any]],
    jobs_per_run: list[list[dict[str, Any]]], wf_doc: dict[str, Any],
    monthly_volume: int | None, default_branch: str | None, start_idx: int,
) -> list[dict[str, Any]]:
    on = _wf_on(wf_doc)
    if not _push_double_triggers_with_pr(on, default_branch):
        return []
    if _wf_is_release_like(wf_path, wf_doc):
        return []
    if not monthly_volume or monthly_volume <= 0:
        return []  # dormant / unknown 30d volume → can't size a /mo figure honestly

    defaults = {default_branch, "main", "master"} - {None}
    sha_pr: set[str] = set()
    sha_push_nondefault: set[str] = set()
    for r in all_runs:
        sha, ev, br = r.get("head_sha"), str(r.get("event") or ""), r.get("head_branch")
        if not sha:
            continue
        if ev in _DEVELOPER_EVENTS:
            sha_pr.add(str(sha))
        elif ev == "push" and br and str(br) not in defaults:
            sha_push_nondefault.add(str(sha))
    dup_shas = sha_pr & sha_push_nondefault
    if not dup_shas:
        return []  # no feature-branch double-fire — structural match alone isn't a finding

    per_run_min, n_timed = _mean_run_compute_min(jobs_per_run)
    if per_run_min <= 0 or n_timed < _MIN_TIMED_RUNS:
        return []
    sampled_n = len(all_runs)
    scale, basis = _elim_scale_and_basis(monthly_volume, sampled_n, n_timed)
    redundant_min = round(len(dup_shas) * per_run_min * scale, 1)
    if redundant_min <= 0:
        return []
    dup_pct = round(100 * len(dup_shas) / max(sampled_n, 1))

    title = "Redundant push + pull_request Double-Trigger"
    evidence = (
        f"{len(dup_shas)} feature-branch commit(s) in the sampled window ran on BOTH a "
        f"push (non-default branch) and a pull_request event (~{dup_pct}% of {sampled_n} "
        f"sampled runs) — each builds twice; ~{redundant_min:.0f} runner-min/mo of "
        f"redundant push-event compute ({basis}).")
    me = _measured_evidence(
        ["Workflow", "Feature-branch dup commits (push + PR)", "Redundant runner-min/mo"],
        [[f"`{wf_path}`", f"{len(dup_shas)} of {sampled_n} sampled", f"~{redundant_min:.0f}"]],
        summary=evidence,
        note=("The fix is a `branches:` filter on the `push:` trigger (keep push on the "
              "default branch; PRs still run via pull_request). Only NON-default-branch "
              "push+PR dups are counted (a default-branch push sharing a PR sha is a "
              "post-merge run the fix keeps). Basis: the redundant push run is priced at "
              f"the mean of {n_timed} PR-success timed runs — different populations. "
              "GUARDRAILS: (1) confirm the merge-required check is the pull_request run, "
              "not the push run (branch protection); (2) confirm the push run has NO "
              "side effect the PR run lacks — a per-commit preview deploy, a sha-tagged "
              "image/artifact, or a cache warm makes it NOT redundant and the fix would "
              "break it."))
    f = _new_finding(
        "OPT47", "MEDIUM", title, wf_path, "", evidence,
        "redundant-push-pull_request-double-trigger",
        _catalog_anchor("OPT47", title), start_idx + 1,
        wc_p50=0.0, rm=redundant_min,
        size_note=("runner-minute (bill) only — redundant push-event copy of each PR "
                   "commit; neutrality certificate deferred (requires confirming the "
                   "required check is the pull_request run)."),
        realization="none", measured_evidence=me)
    return [f]


def _detect_opt49_step_outliers(
    wf_path: str, jobs_per_run: list[list[dict[str, Any]]], start_idx: int,
    monthly_volume: int | None = None, crit: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    n_runs = len(jobs_per_run)
    by_step: dict[tuple[str, str], list[tuple[float, str]]] = {}
    for run_jobs in jobs_per_run:
        for j in run_jobs:
            job_name = str(j.get("name", ""))
            url = str(j.get("html_url") or "")
            for sname, d in _step_durations(j):
                by_step.setdefault((job_name, sname), []).append((d, url))
    out: list[dict[str, Any]] = []
    idx = start_idx
    for (job_name, sname), samples in by_step.items():
        if len(samples) < 3:
            continue
        ds = [d for d, _ in samples]
        p50 = _percentile(ds, 50)
        p95 = _percentile(ds, 95)
        lo, hi = min(ds), max(ds)
        cls = _classify_step(sname)
        setup_too_long = cls == "setup" and p50 > 60.0
        if not setup_too_long:
            continue
        target = 30.0 if _CHECKOUT_STEP_RE.search(sname) else 5.0
        raw_wc = max(p50 - target, 0.0)
        title = "Slow Setup Step"
        why = f"setup step median {p50:.0f}s > 60s (P95 {p95:.0f}s)"
        realization = "direct"
        fix_hint = ("Cache and pin this setup (lockfile-keyed `actions/cache` "
                    "or `setup-*` `cache:`, pinned action/toolchain, mirrored "
                    "downloads); the warm-cache run is the floor.")
        idx += 1
        wc, cap_note = _cap_wall_clock(raw_wc, job_name, crit)
        eff_vol = _effective_volume(monthly_volume, len(samples), n_runs)
        rm = round(raw_wc * eff_vol / 60.0, 1) if eff_vol else None
        slow_d, slow_url = max(samples, key=lambda du: du[0])
        me = _measured_evidence(
            ["Step", "Job", "P50 (typical)", "P95", "Min–Max", "Samples",
             "Slowest run (job log)"],
            [[f"`{sname}`", f"`{job_name}`", f"{p50:.0f}s", f"{p95:.0f}s",
              f"{lo:.0f}–{hi:.0f}s", str(len(samples)), _link(slow_d, slow_url)]],
            summary=(f"step `{sname}` in job `{job_name}`: {why}, over "
                     f"{len(samples)} sampled runs."),
            note=("P50 is the typical run, P95/Max the tail — the gap is the "
                  "finding. The link opens the slowest run's job log. " + fix_hint))
        size_note = ("uncached/slow setup — saving is setup time above a warm "
                     "cache floor")
        if cap_note:
            size_note += "; " + cap_note
        out.append(_new_finding(
            "OPT49", "MEDIUM", title, wf_path, job_name,
            f"step `{sname}` in job `{job_name}`: {why} over {len(samples)} runs",
            "step-duration-outlier", "opt49--slow-setup-step", idx,
            wc_p50=wc, rm=rm, size_note=size_note,
            realization=realization, measured_evidence=me,
        ))
    return out


def _detect_opt50_long_post_steps(
    wf_path: str, jobs_per_run: list[list[dict[str, Any]]], start_idx: int,
    monthly_volume: int | None = None, crit: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    n_runs = len(jobs_per_run)
    by_post: dict[tuple[str, str], list[tuple[float, str]]] = {}
    for run_jobs in jobs_per_run:
        for j in run_jobs:
            job_name = str(j.get("name", ""))
            url = str(j.get("html_url") or "")
            for sname, d in _step_durations(j):
                if _classify_step(sname) == "post":
                    by_post.setdefault((job_name, sname), []).append((d, url))
    out: list[dict[str, Any]] = []
    idx = start_idx
    for (job_name, sname), samples in by_post.items():
        if len(samples) < 2:
            continue
        ds = [d for d, _ in samples]
        mean = _stats.mean(ds)
        if mean <= 30.0:
            continue
        idx += 1
        raw_wc = max(mean - 10.0, 0.0)
        wc, cap_note = _cap_wall_clock(raw_wc, job_name, crit)
        eff_vol = _effective_volume(monthly_volume, len(samples), n_runs)
        rm = round(raw_wc * eff_vol / 60.0, 1) if eff_vol else None
        slow_d, slow_url = max(samples, key=lambda du: du[0])
        me = _measured_evidence(
            ["Post-step", "Job", "Mean", "Samples", "Slowest run (job log)"],
            [[f"`{sname}`", f"`{job_name}`", f"{mean:.0f}s", str(len(samples)),
              _link(slow_d, slow_url)]],
            summary=(f"post-step `{sname}` in job `{job_name}` averages {mean:.0f}s "
                     f"over {len(samples)} sampled runs (catalog threshold 30s)."),
            note="Post-steps (cache save, cleanup) run before the job completes, "
                 "so they sit on the critical path. The link opens the slowest run.")
        size_note = "post-step cost is on the critical path before job completes"
        if cap_note:
            size_note += "; " + cap_note
        out.append(_new_finding(
            "OPT50", "LOW", "Post Steps Taking Too Long", wf_path, job_name,
            f"post-step `{sname}` in job `{job_name}` mean {mean:.0f}s over "
            f"{len(samples)} runs (catalog threshold 30s)",
            "post-steps-taking-too-long", "opt50--post-steps-taking-too-long",
            idx,
            wc_p50=wc, rm=rm,
            size_note=size_note,
            realization="direct", measured_evidence=me,
        ))
    return out


def _detect_opt51_install_ratio(
    wf_path: str, jobs_per_run: list[list[dict[str, Any]]], start_idx: int,
    monthly_volume: int | None = None, crit: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    n_runs = len(jobs_per_run)
    by_job_ratio: dict[str, list[float]] = {}
    by_job_total: dict[str, list[tuple[float, str]]] = {}
    for run_jobs in jobs_per_run:
        for j in run_jobs:
            name = str(j.get("name", ""))
            steps = _step_durations(j)
            if not steps:
                continue
            setup_s = sum(d for n, d in steps if _classify_step(n) == "setup")
            total_s = sum(d for _, d in steps)
            if total_s < 30.0:
                continue  # ignore micro-jobs (catalog implication)
            by_job_ratio.setdefault(name, []).append(setup_s / total_s)
            by_job_total.setdefault(name, []).append((total_s, str(j.get("html_url") or "")))
    out: list[dict[str, Any]] = []
    idx = start_idx
    for name, ratios in by_job_ratio.items():
        if len(ratios) < 2:
            continue
        med_ratio = _stats.median(ratios)
        totals = by_job_total[name]
        med_total = _stats.median([t for t, _ in totals])
        if med_ratio <= 0.5:
            continue
        work_s = med_total * (1.0 - med_ratio)
        if work_s < 20.0:
            continue
        idx += 1
        raw_wc = round(med_total * (med_ratio - 0.3), 1)  # bring ratio down to 30%
        wc, cap_note = _cap_wall_clock(raw_wc, name, crit)
        eff_vol = _effective_volume(monthly_volume, len(ratios), n_runs)
        rm = round(raw_wc * eff_vol / 60.0, 1) if eff_vol else None
        slow_t, slow_url = max(totals, key=lambda tu: tu[0])
        me = _measured_evidence(
            ["Job", "Setup/total (median)", "Median total", "Samples", "Example run (job log)"],
            [[f"`{name}`", f"{med_ratio*100:.0f}%", f"{med_total:.0f}s",
              str(len(ratios)), _link(slow_t, slow_url)]],
            summary=(f"job `{name}` spends a median {med_ratio*100:.0f}% of its "
                     f"{med_total:.0f}s runtime on setup (checkout/install/cache "
                     f"restore) rather than actual test/build work, over "
                     f"{len(ratios)} sampled runs."),
            note="The link opens an example run's job log (step timings visible "
                 "in the log). Artifact handoff or a warm dependency cache shifts "
                 "the ratio back toward work.")
        out.append(_new_finding(
            "OPT51", "HIGH", "Install-to-Test Ratio >50%", wf_path, name,
            f"job `{name}` setup/total median {med_ratio*100:.0f}% "
            f"({med_total:.0f}s total) over {len(ratios)} runs",
            "install-to-test-ratio-50", "opt51--install-to-test-ratio--50",
            idx,
            wc_p50=wc, rm=rm,
            size_note=("setup-heavy jobs benefit from artifact handoff or a "
                       "composite-action consolidation"
                       + ("; " + cap_note if cap_note else "")),
            realization="direct", measured_evidence=me,
        ))
    return out


@functools.lru_cache(maxsize=None)
def _struct_toks(s: str) -> frozenset[str]:
    return frozenset(t for t in _re.split(r"[^a-z0-9]+", (s or "").lower()) if t)


def _job_name_scope_prefixed(check_name: str, job_name: str) -> bool:
    def _fusion(ch: str) -> bool:
        return bool(ch) and (ch.isalnum() or ch in "-_")
    c = check_name.lower()
    j = job_name.lower().strip()
    if not j:
        return False
    start = 0
    while True:
        i = c.find(j, start)
        if i < 0:
            return False
        before = c[i - 1] if i > 0 else ""
        after = c[i + len(j)] if i + len(j) < len(c) else ""
        if not _fusion(before) and not _fusion(after):
            return True
        start = i + 1


_PRESTART_AXIS_PATTERNS = frozenset({"OPT43", "OPT97"})


def _build_covered_job_savings(
    findings: list[dict[str, Any]],
) -> dict[frozenset[str], float]:
    covered: dict[frozenset[str], float] = {}
    for f in findings:
        if f.get("pattern") in _PRESTART_AXIS_PATTERNS:
            continue
        try:
            s = float(f.get("wall_clock_p50_s") or 0.0)
        except (TypeError, ValueError):
            s = 0.0
        if s <= 0:
            continue
        for j in (f.get("affected_jobs") or []):
            jt = _struct_toks(str(j))
            if jt:
                covered[jt] = max(covered.get(jt, 0.0), s)
    return covered


def _workflows_matching_check(
    check_name: str, crit_by_wf: dict[str, dict[str, Any]],
) -> "set[str]":
    return {wf for wf, _ in _check_job_identities(check_name, crit_by_wf)}


def _check_job_identities(
    check_name: str, crit_by_wf: dict[str, dict[str, Any]],
) -> "list[tuple[str, frozenset[str]]]":
    ct = _struct_toks(check_name)
    if not ct:
        return []
    exact: list[tuple[str, frozenset[str]]] = []
    subset: list[tuple[str, frozenset[str]]] = []
    for wf, crit in crit_by_wf.items():
        for jname in (crit.get("job_p50") or {}):
            jt = _struct_toks(jname)
            if not jt:
                continue
            if jt == ct:
                exact.append((wf, jt))
            elif jt < ct and _job_name_scope_prefixed(check_name, jname):
                subset.append((wf, jt))
    return exact or subset


def _stamp_off_spine_findings(
    findings: list[dict[str, Any]],
    dropped_check_names: list[str],
    kept_check_names: list[str],
    crit_by_wf: dict[str, dict[str, Any]],
) -> None:
    dropped_ids = [p for n in dropped_check_names
                   for p in _check_job_identities(n, crit_by_wf)]
    if not dropped_ids:
        return
    kept_ids = [p for n in kept_check_names
                for p in _check_job_identities(n, crit_by_wf)]

    def _job_on(ids: "list[tuple[str, frozenset[str]]]", wf: str,
                jobs: "list[frozenset[str]]") -> bool:
        return any(wf == iw and jt == ijt for iw, ijt in ids for jt in jobs)

    for f in findings:
        wf = f.get("workflow_file")
        if not wf:
            continue
        fjobs = [t for t in (_struct_toks(str(j))
                             for j in (f.get("affected_jobs") or []) if str(j)) if t]
        if not fjobs:
            continue
        if _job_on(kept_ids, wf, fjobs):
            continue  # this job IS on the spine — never stamp it off (false-gap guard)
        if _job_on(dropped_ids, wf, fjobs):
            f["off_spine"] = True


def _crit_has_developer_timing(crit: dict[str, Any]) -> bool:
    return str(crit.get("event_scope") or "") != "all-events"


def _map_check_to_job(
    check_name: str, crit_by_wf: dict[str, dict[str, Any]], *,
    require_developer_timing: bool = False,
) -> tuple[str, str] | None:
    ct = _struct_toks(check_name)
    if not ct:
        return None
    exact: list[tuple[float, str, str]] = []
    subset: list[tuple[float, str, str]] = []
    for wf, crit in crit_by_wf.items():
        if require_developer_timing and not _crit_has_developer_timing(crit):
            continue
        for jname, p in (crit.get("job_p50") or {}).items():
            jt = _struct_toks(jname)
            if not jt:
                continue
            if jt == ct:
                exact.append((p, wf, jname))
            elif jt < ct and _job_name_scope_prefixed(check_name, jname):
                subset.append((p, wf, jname))
    tier = exact or subset
    if not tier:
        return None
    if len({wf for _p, wf, _j in tier}) > 1:
        return None  # cross-workflow same-name ambiguity — refuse rather than guess
    best = max(tier, key=lambda t: t[0])  # slowest within the one matching workflow
    return (best[1], best[2])


def _check_producing_workflows(
    check_name: str, crit_by_wf: dict[str, dict[str, Any]], *,
    require_developer_timing: bool = False,
) -> "set[str]":
    ct = _struct_toks(check_name)
    if not ct:
        return set()
    exact: set[str] = set()
    subset: set[str] = set()
    for wf, crit in crit_by_wf.items():
        if require_developer_timing and not _crit_has_developer_timing(crit):
            continue
        for jname in (crit.get("job_p50") or {}):
            jt = _struct_toks(jname)
            if not jt:
                continue
            if jt == ct:
                exact.add(wf)
            elif jt < ct and _job_name_scope_prefixed(check_name, jname):
                subset.add(wf)
    return exact or subset


def _check_grounded_job_p50(
    check_name: str, crit_by_wf: dict[str, dict[str, Any]], *,
    require_developer_timing: bool = False,
) -> "float | None":
    ct = _struct_toks(check_name)
    if not ct:
        return None
    exact: list[float] = []
    subset: list[float] = []
    for crit in crit_by_wf.values():
        if require_developer_timing and not _crit_has_developer_timing(crit):
            continue
        for jname, p in (crit.get("job_p50") or {}).items():
            jt = _struct_toks(jname)
            if not jt:
                continue
            if jt == ct:
                exact.append(p)
            elif jt < ct and _job_name_scope_prefixed(check_name, jname):
                subset.append(p)
    tier = exact or subset
    return max(tier) if tier else None


@functools.lru_cache(maxsize=None)
def _name_template_regex(template: str) -> "_re.Pattern[str]":
    parts = _re.split(r"\$\{\{.*?\}\}", template)
    return _re.compile("^" + ".+?".join(_re.escape(p) for p in parts) + "$")


def _name_template_is_degenerate(template: str) -> bool:
    if "${{" not in template:
        return False
    return all(not p.strip() for p in _re.split(r"\$\{\{.*?\}\}", template))


def _name_template_leads_with_placeholder(template: str) -> bool:
    if "${{" not in template:
        return False
    return not _re.split(r"\$\{\{.*?\}\}", template)[0].strip()


def _reusable_caller_claims(
    check: str, job_graph: dict[str, dict[str, dict[str, Any]]] | None,
) -> bool:
    if not job_graph or " / " not in check:
        return False
    for jobs in job_graph.values():
        for jid, info in jobs.items():
            if not info.get("reusable"):
                continue
            nm = info.get("name") or jid
            if check == nm or check.startswith(nm + " / "):
                return True
    return False


def _static_matrix_leg_match(name: str, is_matrix: bool, check: str) -> bool:
    if not is_matrix:
        return False
    return bool(_re.match("^" + _re.escape(str(name)) + r"(?: \(.*\))?$", check))


def _check_to_job_node(
    check: str, job_graph: dict[str, dict[str, dict[str, Any]]],
    crit_by_wf: dict[str, dict[str, Any]],
    *,
    output_nodes: dict[tuple[str, str], str] | None = None,
) -> tuple[str, str] | None:
    m = _map_check_to_job(check, crit_by_wf)
    if m is not None:
        wf = m[0]
        jobs = job_graph.get(wf) or {}
        direct_owned = (_struct_toks(m[1]) == _struct_toks(check)
                        and not _reusable_caller_claims(check, {wf: jobs}))
        for jid, info in jobs.items():           # exact display-name match
            if (info.get("name") or jid) == check:
                return (wf, jid)
        if m[1] == check:
            observed = (output_nodes.get((wf, check)) if output_nodes is not None
                        else (crit_by_wf[wf].get("output_matrix_job_nodes") or {}).get(check))
            if observed is not None and jobs.get(observed, {}).get("output_named_matrix"):
                return wf, observed
        for jid, info in jobs.items():           # matrix-template match
            if info.get("output_named_matrix"):
                continue  # a placeholder-only name is not attribution evidence
            nm = info.get("name") or jid
            if (not (not direct_owned
                     and _name_template_leads_with_placeholder(nm)
                     and _reusable_caller_claims(check, job_graph))
                    and _name_template_regex(nm).match(check)):
                return (wf, jid)
        for jid, info in jobs.items():           # static-name matrix-leg match
            if _static_matrix_leg_match(info.get("name") or jid, info.get("matrix"), check):
                return (wf, jid)
    scanned = _check_to_job_node_scanned(check, job_graph)
    if scanned is not None:
        return scanned
    for wf, jobs in job_graph.items():
        for jid, info in jobs.items():
            if not info.get("reusable"):
                continue
            nm = info.get("name") or jid
            if check == nm or check.startswith(nm + " / "):
                return (wf, jid)
    return None


def _check_to_workflow_file_static(
    check: str, job_graph: dict[str, dict[str, dict[str, Any]]] | None,
) -> str | None:
    if not job_graph:
        return None
    hits: set[str] = set()
    for wf, jobs in job_graph.items():
        for jid, info in jobs.items():
            nm = info.get("name") or jid
            if (nm == check
                    or (not _name_template_is_degenerate(nm)
                        and not (_name_template_leads_with_placeholder(nm)
                                 and _reusable_caller_claims(check, job_graph))
                        and _name_template_regex(nm).match(check))
                    or _static_matrix_leg_match(nm, info.get("matrix"), check)):
                hits.add(wf)
                break
    if hits:
        return next(iter(hits)) if len(hits) == 1 else None

    nested = _local_reusable_leaf_nodes(check, job_graph)
    files = {wf for wf, _ in nested}
    return next(iter(files)) if len(files) == 1 else None


def _local_reusable_leaf_nodes(
    check: str, job_graph: dict[str, dict[str, dict[str, Any]]],
    callers: set[tuple[str, str]] | None = None,
    caller_paths: (dict[tuple[str, str],
                        set[tuple[tuple[str, str], ...]]] | None) = None,
) -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()

    def matches(wf: str, name: str, info: dict[str, Any], value: str) -> bool:
        return (name == value
                or (not _name_template_is_degenerate(name)
                    and not (_name_template_leads_with_placeholder(name)
                             and _reusable_caller_claims(
                                 value, {wf: job_graph.get(wf, {})}))
                    and bool(_name_template_regex(name).fullmatch(value)))
                or _static_matrix_leg_match(name, info.get("matrix"), value))

    def walk(wf: str, remaining: str, seen: frozenset[str], depth: int,
             path: tuple[tuple[str, str], ...] = ()) -> None:
        if wf in seen or depth > 16:
            return
        for jid, info in job_graph.get(wf, {}).items():
            name = str(info.get("name") or jid)
            if not info.get("reusable"):
                if depth and matches(wf, name, info, remaining):
                    found.add((wf, jid))
                    if callers is not None:
                        callers.update(path)
                    if caller_paths is not None:
                        caller_paths.setdefault((wf, jid), set()).add(path)
                continue
            uses = info.get("uses")
            if not isinstance(uses, str) or not uses.startswith("./.github/workflows/"):
                continue
            target = uses[2:]
            if target not in job_graph:
                continue
            parts = remaining.split(" / ")
            for cut in range(1, len(parts)):
                if matches(wf, name, info, " / ".join(parts[:cut])):
                    walk(target, " / ".join(parts[cut:]), seen | {wf}, depth + 1,
                         path + ((wf, jid),))

    for wf in job_graph:
        walk(wf, check, frozenset(), 0)
    return found


def _nested_caller_path_is_reachable(
    check: str, node: tuple[str, str], reachable: set[tuple[str, str]],
    job_graph: dict[str, dict[str, dict[str, Any]]],
) -> bool | None:
    paths: dict[tuple[str, str], set[tuple[tuple[str, str], ...]]] = {}
    leaves = _local_reusable_leaf_nodes(check, job_graph, caller_paths=paths)
    if leaves != {node} or not paths.get(node):
        return None
    return any(bool(path) and path[0] in reachable for path in paths[node])


def _check_to_job_node_scanned(
    check: str, job_graph: dict[str, dict[str, dict[str, Any]]],
) -> tuple[str, str] | None:
    exact = [(wf, jid) for wf, jobs in job_graph.items()
             for jid, info in jobs.items()
             if (info.get("name") or jid) == check]
    if exact:
        return exact[0] if len({wf for wf, _ in exact}) == 1 else None
    tmpl = [(wf, jid) for wf, jobs in job_graph.items()
            for jid, info in jobs.items()
            if ((not _name_template_is_degenerate(info.get("name") or jid)
                 and not (_name_template_leads_with_placeholder(info.get("name") or jid)
                          and _reusable_caller_claims(check, job_graph))
                 and _name_template_regex(info.get("name") or jid).match(check))
                or _static_matrix_leg_match(info.get("name") or jid, info.get("matrix"), check))]
    if tmpl:
        return tmpl[0] if len({wf for wf, _ in tmpl}) == 1 else None

    nested = _local_reusable_leaf_nodes(check, job_graph)
    return next(iter(nested)) if len(nested) == 1 else None


def _required_reachable_jobs(
    req_names: "frozenset[str] | set[str]",
    job_graph: dict[str, dict[str, dict[str, Any]]],
    crit_by_wf: dict[str, dict[str, Any]],
) -> "set[tuple[str, str]]":
    anchors: set[tuple[str, str]] = set()
    for r in req_names:
        node = _check_to_job_node(r, job_graph, crit_by_wf)
        if node is not None:
            paths: dict[tuple[str, str],
                        set[tuple[tuple[str, str], ...]]] = {}
            leaves = _local_reusable_leaf_nodes(
                r, job_graph, caller_paths=paths)
            caller_paths = paths.get(node, set())
            if leaves == {node} and caller_paths:
                anchors.update(path[0] for path in caller_paths if path)
            else:
                anchors.add(node)
    reachable: set[tuple[str, str]] = set(anchors)
    stack = list(anchors)
    while stack:
        wf, jid = stack.pop()
        info = job_graph.get(wf, {}).get(jid, {}) or {}
        dependencies = [(wf, dep) for dep in info.get("needs", [])
                        if dep in job_graph.get(wf, {})]
        for node in dependencies:
            if node not in reachable:
                reachable.add(node)
                stack.append(node)
    return reachable


def _pole_is_required_reachable(
    pole_check: str | None,
    req_names: "frozenset[str] | set[str]",
    job_graph: dict[str, dict[str, dict[str, Any]]] | None,
    crit_by_wf: dict[str, dict[str, Any]],
) -> bool:
    if not pole_check or not req_names or not job_graph:
        return True
    if pole_check in req_names:
        return True
    node = _check_to_job_node(pole_check, job_graph, crit_by_wf)
    if node is None:
        node = _check_to_job_node_scanned(pole_check, job_graph)
    if node is None:
        matrix_matches = [
            (str(wf), str(jid))
            for wf, jobs in job_graph.items()
            for jid, meta in (jobs or {}).items()
            if isinstance(meta, dict) and meta.get("matrix")
            and any(pole_check.casefold().startswith(label.casefold() + " (")
                    for label in {str(jid), str(meta.get("name") or "")}
                    if label)
        ]
        node = matrix_matches[0] if len(matrix_matches) == 1 else None
    if node is None:
        return False
    reachable = _required_reachable_jobs(req_names, job_graph, crit_by_wf)
    nested = _nested_caller_path_is_reachable(
        pole_check, node, reachable, job_graph)
    return nested if nested is not None else node in reachable


def _stamp_pole_required_reachability(
    poles: list[dict[str, Any]],
    spine_required_scoped: bool,
    req_names: "frozenset[str] | set[str]",
    job_graph: dict[str, dict[str, dict[str, Any]]] | None,
    crit_by_wf: dict[str, dict[str, Any]],
) -> None:
    if not spine_required_scoped or not req_names or not job_graph:
        return
    for pole in poles:
        pole["required_reachable"] = _pole_is_required_reachable(
            str(pole.get("check") or ""), req_names, job_graph, crit_by_wf)


def _required_reachable_checks(
    candidate_checks: "frozenset[str] | set[str] | list[str]",
    req_names: "frozenset[str] | set[str]",
    job_graph: dict[str, dict[str, dict[str, Any]]] | None,
    crit_by_wf: dict[str, dict[str, Any]],
) -> set[str]:
    candidate_checks = set(candidate_checks)
    if not req_names or not job_graph:
        return {c for c in candidate_checks if c in req_names}

    reachable = _required_reachable_jobs(req_names, job_graph, crit_by_wf)
    kept: set[str] = set()
    for c in candidate_checks:
        if c in req_names:
            kept.add(c)
            continue
        node = _check_to_job_node(c, job_graph, crit_by_wf)
        if node is not None:
            nested = _nested_caller_path_is_reachable(c, node, reachable, job_graph)
            if nested is True or (nested is None and node in reachable):
                kept.add(c)
        elif _workflows_matching_check(c, crit_by_wf):
            kept.add(c)
            logger.debug("required-scope: kept file-backed but unresolved check %r", c)
    return kept


def _repo_published_required(
    req_names: "frozenset[str] | set[str]",
    status_publishers: "dict[str, dict[str, Any]] | None",
) -> frozenset[str]:
    if not req_names or not isinstance(status_publishers, dict) or not status_publishers:
        return frozenset()
    posted: set[str] = set()
    for p in status_publishers.values():
        if not isinstance(p, dict):
            continue
        for key in ("contexts", "names"):
            vals = p.get(key)
            if isinstance(vals, list):
                posted.update(str(v).strip() for v in vals)
    return frozenset(r for r in req_names if str(r).strip() in posted)


def _required_reachability_unresolved(
    req_names: "frozenset[str] | set[str]",
    crit_by_wf: dict[str, dict[str, Any]],
    job_graph: dict[str, dict[str, dict[str, Any]]] | None,
    status_publishers: "dict[str, dict[str, Any]] | None",
) -> bool:
    published = _repo_published_required(req_names, status_publishers)
    return any(_check_to_job_node(r, job_graph or {}, crit_by_wf) is None
               for r in published)


def _required_suite_all_external(
    required_checks: "RequiredChecks | None",
    req_names: "frozenset[str] | set[str]",
    crit_by_wf: dict[str, dict[str, Any]],
    job_graph: dict[str, dict[str, dict[str, Any]]] | None,
    status_publishers: "dict[str, dict[str, Any]] | None" = None,
) -> bool:
    if not (required_checks is not None and required_checks.complete
            and req_names and job_graph):
        return False
    if _repo_published_required(req_names, status_publishers):
        return False
    return not any(
        _check_to_job_node(r, job_graph, crit_by_wf) is not None for r in req_names)


def _scope_spine_to_required(
    pr_check_p50: dict[str, float],
    required_checks: "RequiredChecks | None",
    req_names: "frozenset[str] | set[str]",
    crit_by_wf: dict[str, dict[str, Any]],
    job_graph: dict[str, dict[str, dict[str, Any]]] | None,
    required_suite_unsatisfiable: bool,
    status_publishers: "dict[str, dict[str, Any]] | None" = None,
) -> tuple[dict[str, float], list[str], bool]:
    if not (required_checks is not None and required_checks.complete and req_names
            and not required_suite_unsatisfiable and job_graph):
        return pr_check_p50, [], False
    if not any(_check_to_job_node(r, job_graph, crit_by_wf) is not None for r in req_names):
        return pr_check_p50, [], False
    if _required_reachability_unresolved(req_names, crit_by_wf, job_graph, status_publishers):
        return pr_check_p50, [], False
    keep = _required_reachable_checks(pr_check_p50, req_names, job_graph, crit_by_wf)
    if not keep:
        return pr_check_p50, [], False
    dropped = sorted(set(pr_check_p50) - keep)
    return {n: v for n, v in pr_check_p50.items() if n in keep}, dropped, True


def _is_pr_gate_check(
    check_name: str, crit_by_wf: dict[str, dict[str, Any]],
    events_by_wf: dict[str, set[str]], pr_workflows: frozenset[str] = frozenset(),
    req_names: "frozenset[str] | set[str]" = frozenset(),
) -> bool:
    if check_name in req_names:
        return True
    matching = _workflows_matching_check(check_name, crit_by_wf)
    if not matching:
        return True  # fileless / unmapped check-run we can't place — safe keep
    for wf_path in matching:
        if wf_path in pr_workflows or ((events_by_wf.get(wf_path) or set()) & _PR_VOLUME_EVENTS):
            return True
    return False


def _apply_structural_cascade(
    f: dict[str, Any], raw_wc: float, wf_path: str,
    crit: dict[str, Any], events_by_wf: dict[str, set[str]],
    pr_checks_tuple: tuple[tuple[str, float], ...],
    pr_check_populations: list,
    pr_check_populations_complete: list[bool] | None = None,
    own_check_names: "frozenset[str] | None" = None,
    chain_members: frozenset = frozenset(),
    chain_p50_s: float = 0.0,
    chain_win_s: float = 0.0,
    cluster_floor_lever: bool = False,
) -> None:
    if own_check_names is None:
        own_check_names = frozenset((crit.get("job_p50") or {}).keys())
    else:
        pr_names = {n for n, _ in pr_checks_tuple}
        scoped = frozenset(c for c in own_check_names if c in pr_names)
        own_check_names = scoped or frozenset((crit.get("job_p50") or {}).keys())
    ctx = WallClockContext(
        workflow=wf_path, crit=crit,
        affected_jobs=tuple(f.get("affected_jobs") or []),
        events=tuple(sorted(events_by_wf.get(wf_path) or ())),
        pr_checks=pr_checks_tuple, own_check_names=own_check_names,
        pr_check_populations=tuple(pr_check_populations),
        pr_check_populations_complete=tuple(pr_check_populations_complete or ()),
        chain_members=chain_members, chain_p50_s=chain_p50_s,
        chain_win_s=chain_win_s, cluster_floor_lever=cluster_floor_lever)
    res = size_wall_clock(float(raw_wc), ctx)
    f["wall_clock_p50_s"] = res.effective_s
    if res.derivation:
        f["wall_clock_uncapped_p50_s"] = res.raw_s
        f["wall_clock_derivation"] = [
            {"bound": b, "from_s": a, "to_s": c, "reason": why}
            for b, a, c, why in res.derivation
        ]
        note = "; ".join(d[3] for d in res.derivation)
        prev = f.get("size_note") or ""
        f["size_note"] = f"{prev}; {note}" if prev else note
    if res.effective_s <= 0:
        f["tier"] = 2
        f["realization"] = "none"


def _structural_raw_estimate(
    decomp: dict[str, Any],
) -> tuple[float, str]:
    cat = decomp["dominant_category"]
    dom = decomp["dominant_p50"]
    n_dom_steps = sum(1 for _n, c, _p in decomp.get("steps", []) if c == cat) or 1
    if cat == "test":
        raw = dom * _STRUCT_TEST_SCOPE_FRACTION
        phase = "test phase" if n_dom_steps > 1 else "test step"
        return round(raw, 1), (
            f"conservative: assumes scoping removes at most "
            f"{_STRUCT_TEST_SCOPE_FRACTION*100:.0f}% of the {dom:.0f}s {phase} "
            f"on the average PR (never the single best-case PR)")
    floor = _STRUCT_WARM_FLOOR_S.get(cat, 10.0) * n_dom_steps
    raw = max(dom - floor, 0.0)
    phase = f"{cat} phase ({n_dom_steps} steps)" if n_dom_steps > 1 else f"{cat} step"
    return round(raw, 1), (
        f"{phase} {dom:.0f}s above a ~{floor:.0f}s warm/cached floor")


_STRUCTURAL_TOP_N = 5
_DRILL_DISTINCT_MATRICES = 5

_SHALLOW_RUNS = 10
_TRIAGE_WALLCLOCK_FLOOR_S = 90.0
_TRIAGE_RECOVER_GATE_FRAC = 0.5
_RARE_PRESENCE_FRAC = 0.5
_RARE_PRESENCE_MIN_PR = 6
_POLE_RECUR_FLOOR = 2
_DEEPEN_TOP_CHECKS = 12
_COST_DEEPEN_TOP_WORKFLOWS = 12
_BILL_GAP_TOP_WORKFLOWS = _COST_DEEPEN_TOP_WORKFLOWS
_BILL_GAP_TOP_JOBS = 8
_BILL_GAP_SCHEMA = "ci-speedup.bill-gap.workflow.v1"


def _bill_gap_slug(value: object) -> str:
    return re.sub(r"[^\w.-]+", "-", str(value)).strip("-") or "x"


def _bill_gap_skill_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _bill_gap_is_maintainer_source() -> bool:
    try:
        result = subprocess.run(
            ["git", "-C", str(_bill_gap_skill_root()), "ls-files",
             "--error-unmatch", "scripts/collect_runs.py"],
            capture_output=True, text=True, timeout=10)
        return result.returncode == 0
    except (FileNotFoundError, subprocess.SubprocessError):
        return False


def _bill_gap_root_default() -> Path | None:
    if not _bill_gap_is_maintainer_source():
        return None
    try:
        result = subprocess.run(
            ["git", "-C", str(_bill_gap_skill_root()), "rev-parse",
             "--show-toplevel"],
            capture_output=True, text=True, timeout=10)
        if result.returncode == 0 and result.stdout.strip():
            return Path(result.stdout.strip()) / ".ci-speedup-gaps" / "bill-workflows"
    except (FileNotFoundError, subprocess.SubprocessError):
        pass
    logger.warning("bill-gap capture skipped: maintainer source detected but repo "
                   "root could not be resolved")
    return None


def _bill_gap_source_job_name(value: object) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip())


def _bill_gap_source_job_candidates(f: dict[str, Any]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()

    def add(value: object) -> None:
        name = _bill_gap_source_job_name(value)
        if name and name not in seen:
            seen.add(name)
            out.append(name)

    for job in f.get("affected_jobs") if isinstance(f.get("affected_jobs"), list) else []:
        add(job)
    add(f.get("rerun_dominant_job"))
    burn = f.get("timeout_default_burn") if isinstance(f.get("timeout_default_burn"), dict) else {}
    add(burn.get("job_template"))
    add(burn.get("job_key"))
    for sample in burn.get("samples") if isinstance(burn.get("samples"), list) else []:
        sample_dict = sample if isinstance(sample, dict) else {}
        add(sample_dict.get("job_name"))
    return out


def _bill_gap_required_source_filters(f: dict[str, Any]) -> dict[str, str] | None:
    filters: dict[str, str] = {
        "status_filter": "success",
        "attempt_filter": "latest",
        "volume_filter": "all-status",
    }
    if str(f.get("pattern") or "") == "OPT64" or f.get("rerun_dominant_job"):
        filters.update({
            "status_filter": "all-status",
            "attempt_filter": "prior",
            "volume_filter": "all-status",
        })
    explicit = f.get("runner_minute_source_filter")
    explicit = explicit if isinstance(explicit, dict) else {}
    for key in ("event_scope", "status_filter", "attempt_filter", "volume_filter"):
        value = str(explicit.get(key) or f.get(key) or "").strip()
        if value:
            if key in filters and filters[key] != value:
                return None
            filters[key] = value
    return filters


def _bill_gap_row_matches_required_filters(row: dict[str, Any],
                                           filters: dict[str, str]) -> bool:
    return all(str(row.get(key) or "").strip() == expected
               for key, expected in filters.items())


def _bill_gap_source_rows_matching_jobs(rows: list[dict[str, Any]],
                                        jobs: list[str]) -> list[dict[str, Any]]:
    matched: list[dict[str, Any]] = []
    seen: set[int] = set()
    for job in jobs:
        affected = _bill_gap_source_job_name(job)
        if not affected:
            continue
        exact = [
            row for row in rows
            if _bill_gap_source_job_name(row.get("job_name")) == affected
        ]
        candidates = exact or [
            row for row in rows
            if _matrix_base_name(_bill_gap_source_job_name(row.get("job_name"))) == affected
        ]
        for row in candidates:
            ident = id(row)
            if ident not in seen:
                seen.add(ident)
                matched.append(row)
    return matched


def _bill_gap_spine_source_rows(f: dict[str, Any],
                                spine_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    wf = str(f.get("workflow_file") or "").strip()
    wide_opt64 = str(f.get("pattern") or "") == "OPT64"
    if not wf:
        return []
    rows = [
        row for row in spine_rows
        if str(row.get("workflow_file") or "").strip() == wf
    ]
    filters = _bill_gap_required_source_filters(f)
    if filters is None:
        return []
    rows = [row for row in rows if _bill_gap_row_matches_required_filters(row, filters)]
    if wide_opt64:
        dominant = _bill_gap_source_job_name(f.get("rerun_dominant_job"))
        if not dominant or not _bill_gap_source_rows_matching_jobs(rows, [dominant]):
            return []
        return rows
    jobs = _bill_gap_source_job_candidates(f)
    if jobs:
        rows = _bill_gap_source_rows_matching_jobs(rows, jobs)
    return rows


def _bill_gap_source_rows_cover_saving(f: dict[str, Any],
                                       rows: list[dict[str, Any]]) -> bool:
    saving = _finite_float(f.get("runner_min_saving")) or 0.0
    if saving <= 0 or not rows:
        return False
    if str(f.get("pattern") or "") == "OPT65":
        source_billable = sum(
            _finite_float(row.get("billable_equiv_min_per_month")) or 0.0
            for row in rows)
        if saving > source_billable + 0.011:
            return False
    else:
        source_raw = sum(
            _finite_float(row.get("raw_compute_runner_min_per_month")) or 0.0
            for row in rows)
        if saving > source_raw + 0.011:
            return False
    return True


def _bill_gap_is_tier2_finding(f: dict[str, Any]) -> bool:
    return (not f.get("advisory")
            and f.get("sizing_basis") == "measured"
            and isinstance(f.get("tier2_neutrality"), dict)
            and bool(f.get("tier2_neutrality"))
            and (_finite_float(f.get("runner_min_saving")) or 0.0) > 0)


def _bill_gap_opt64_group_cover_ok(f: dict[str, Any],
                                   findings: list[dict[str, Any]],
                                   spine_rows: list[dict[str, Any]]) -> bool:
    if str(f.get("pattern") or "") != "OPT64":
        return True
    rows = _bill_gap_spine_source_rows(f, spine_rows)
    if not rows:
        return False
    wf = str(f.get("workflow_file") or "").strip()
    sibs = [g for g in findings
            if isinstance(g, dict)
            and str(g.get("pattern") or "") == "OPT64"
            and str(g.get("workflow_file") or "").strip() == wf
            and _bill_gap_is_tier2_finding(g)]
    claimed = sum(_finite_float(g.get("runner_min_saving")) or 0.0 for g in sibs)
    tol = 0.011 + 0.05 * len(sibs)
    raw_total = sum(_finite_float(row.get("raw_compute_runner_min_per_month")) or 0.0
                    for row in rows)
    if claimed > raw_total + tol:
        return False
    return True


def _bill_gap_source_backed_workflows(findings: list[dict[str, Any]],
                                      spine_rows: list[dict[str, Any]]) -> set[str]:
    covered: set[str] = set()
    for f in findings:
        if not isinstance(f, dict) or not _bill_gap_is_tier2_finding(f):
            continue
        rows = _bill_gap_spine_source_rows(f, spine_rows)
        if (_bill_gap_source_rows_cover_saving(f, rows)
                and _bill_gap_opt64_group_cover_ok(f, findings, spine_rows)):
            wf = str(f.get("workflow_file") or "").strip()
            if wf:
                covered.add(wf)
    return covered


