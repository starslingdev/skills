@_closes_runner_min_states
def collect(findings_doc: dict[str, Any], repo: str | None,
            max_runs: int, with_logs: bool = False,
            created_before: str | None = None,
            data_dir: "Path | None" = None,
            shallow_runs: int = _SHALLOW_RUNS,
            root: "Path | None" = None, *,
            rest_request_budget: int | None = None,
            time_limit_s: int | None = None,
            pr_job_list_read_cap: int = _PR_SAMPLE_JOB_LIST_READ_CAP,
            min_sample_days: int | None = None) -> dict[str, Any]:
    _incoming_commit_clock = (
        (findings_doc.get("pr_critical_path") or {}).get("commit_wall_clock")
        if isinstance(findings_doc.get("pr_critical_path"), dict) else None)
    if not isinstance(_incoming_commit_clock, dict):
        _incoming_commit_clock = findings_doc.get("commit_wall_clock")
    _reset_unpinned_now()
    shallow_runs = max(1, shallow_runs)
    if not repo:
        findings_doc["data_sources"] = {
            "tiers_run": [], "gh_available": False,
            "partial_reason": "no --repo supplied; static-only run",
            "partial_kind": _PARTIAL_STATIC_ONLY,
            "run_list_fetch_failures": [], "job_fetch_failures": [],
        }
        return findings_doc
    client = GhClient()
    if time_limit_s is not None:
        client.stop_at = time.monotonic() + time_limit_s
    if rest_request_budget is not None:
        client.rest_request_budget = rest_request_budget
        shallow_runs = min(shallow_runs, max_runs)

    def usage_fields() -> dict[str, Any]:
        usage = getattr(client, "api_usage", None)
        if not callable(usage) or (
                rest_request_budget is None and getattr(client, "_fixtures_dir", None)):
            return {}
        return {"api_usage": usage()}
    gh_ok = client.available()
    if not gh_ok:
        if client.diagnose_unavailability() == "api_blocked":
            _probe = getattr(client, "probe_failure", None)
            findings_doc["data_sources"] = {
                "tiers_run": [], "gh_available": True,
                "gh_query_count": client.queries, **usage_fields(), "gh_error_count": client.errors,
                "partial_reason": (
                    "gh is installed and a token is configured, but the GitHub API "
                    "REFUSED the collection before any run could be sampled "
                    + (f"({_probe.rstrip('.')}) " if _probe else "")
                    + "— a rate-limit / secondary-limit block, a transport error, an "
                    "expired / revoked / insufficiently-scoped token, or a sandboxed / "
                    "offline shell — so NO CI data was measured. This "
                    "report is static-scan-only and is NOT a trustworthy CI audit; re-run "
                    "once the block clears — wait out a rate limit, or re-authenticate "
                    "gh (`gh auth status`) if the token is invalid. " + _GH_SANDBOX_HINT),
                "partial_kind": _PARTIAL_COLLECTION_FAILED,
                "run_list_fetch_failures": [], "job_fetch_failures": [],
            }
            return findings_doc
        findings_doc["data_sources"] = {
            "tiers_run": [], "gh_available": False,
            "partial_reason": _gh_unavailable_reason(getattr(client, "probe_failure", None)),
            "partial_kind": _PARTIAL_GH_UNAVAILABLE,
            "run_list_fetch_failures": [], "job_fetch_failures": [],
        }
        return findings_doc

    if root is not None and not _root_is_clone_of(root, repo):
        root = None
    workflow_yaml_source: dict[str, int] = {}
    if root is not None and _workflows_are_dirty(root):
        findings_doc["workflows_tree_dirty"] = True
        logger.warning(
            "%s/.github/workflows has UNCOMMITTED changes. The detectors parse the "
            "WORKING TREE, while every timing comes from runs of the COMMITTED branch — "
            "so a finding you have already fixed locally can read as clean against "
            "timings that still contain it. The report marks the audited commit `-dirty`.",
            root)

    wfs = _list_workflows(client, repo)
    if wfs is None:
        logger.warning("the workflow-list fetch FAILED for %s — aborting the gh pass "
                       "rather than auditing the repo as though it had no workflows", repo)
        findings_doc["data_sources"] = {
            "tiers_run": [], "gh_available": True,
            "gh_query_count": client.queries, **usage_fields(),
            "gh_error_count": client.errors,
            "partial_reason": (
                "the workflow-list fetch failed (gh API error), so NO workflow could be "
                "measured — this is a collection failure, not a repo with no workflows"),
            "partial_kind": _PARTIAL_COLLECTION_FAILED,
            "run_list_fetch_failures": [], "job_fetch_failures": [],
        }
        _stamp_budget_exhaustion(findings_doc["data_sources"], client)
        return findings_doc
    wf_by_path = {w.get("path"): w for w in wfs if w.get("path")}
    workflow_paths = set(wf_by_path)
    findings = findings_doc.get("findings") or []
    seeded_workflows = _finding_seed_workflow_paths(findings, workflow_paths)
    opt57_seed_workflows = _opt57_seed_workflow_paths(
        findings_doc.get("workflow_job_graph"), workflow_paths)
    repo_info = client.json(f"repos/{repo}")
    owner = (repo_info or {}).get("owner")
    fork_docs: dict[str, dict[str, Any]] = {}
    personal_fork_workflows: dict[str, dict[str, Any]] = {}
    if ((repo_info or {}).get("fork") is True
            and isinstance(owner, dict) and owner.get("type") == "User"):
        permissions = client.json(f"repos/{repo}/actions/permissions", allow_missing=True)
        if isinstance(permissions, dict) and permissions.get("enabled") is True:
            from detectors.opt126_personal_fork_actions import explicit_push_branches, workflow_risks

            active_workflows = [path for path, wf in wf_by_path.items()
                                if wf.get("state") == "active"]
            fork_docs = _fetch_workflow_docs(
                client, repo, active_workflows, root=root, source_counts=workflow_yaml_source)
            branches = None
            default = (repo_info or {}).get("default_branch")
            if any(explicit_push_branches(doc) - {default} for doc in fork_docs.values()):
                branch_rows = client.json(f"repos/{repo}/branches?per_page=100", allow_missing=True)
                if isinstance(branch_rows, list) and 0 < len(branch_rows) < 100 and all(
                        isinstance(row, dict) and isinstance(row.get("name"), str)
                        for row in branch_rows):
                    branches = {row["name"] for row in branch_rows}
                    if default not in branches:
                        branches = None
            personal_fork_workflows = {
                path: facts for path, doc in fork_docs.items()
                if (facts := workflow_risks(doc, branches))
            }
    workflows_in_play = sorted(
        seeded_workflows | opt57_seed_workflows | personal_fork_workflows.keys())

    crit_by_wf: dict[str, dict[str, Any]] = {}
    vol_by_wf: dict[str, int | None] = {}
    activity_by_wf: dict[str, dict[str, Any]] = {}
    jobs_per_run_by_wf: dict[str, list[list[dict[str, Any]]]] = {}
    prior_attempt_jobs_by_wf: dict[str, dict[str, Any]] = {}
    attempt_stats_by_wf: dict[str, dict[str, Any]] = {}
    sampled_runs_by_wf: dict[str, list[dict[str, Any]]] = {}
    config_era_facts: list[dict[str, Any]] = []
    config_era_boundary_by_wf: dict[str, str] = {}
    current_graph_wfs: set[str] = set()
    content_era_by_wf: dict[str, dict[str, str]] = {}
    config_era_boundary_checked: set[str] = set()
    events_jobs_by_wf: dict[str, dict[str, list[list[dict[str, Any]]]]] = {}
    events_by_wf: dict[str, set[str]] = {}
    pr_sha_ts: dict[str, str] = {}
    sha_meta: dict[str, dict[str, Any]] = {}
    runs_sampled = 0
    jobs_sampled = 0
    jobs_fetch_failures = 0
    run_list_fetch_failures: list[dict[str, str]] = []
    job_fetch_failures: list[dict[str, str]] = []

    def _note_run_list_gap(wf_path: str, which: str) -> None:
        logger.warning(
            "run-list fetch FAILED for %s (%s) — the workflow is MISSING from that "
            "sample, not empty; disclosing it as a coverage gap", wf_path, which)
        run_list_fetch_failures.append({"workflow_file": wf_path, "fetch": which})

    def _note_job_fetch_wipeout(wf_path: str, n_runs: int) -> None:
        logger.warning(
            "every per-run JOB fetch FAILED for %s (%d run(s)) — the workflow has NO job "
            "timing, so it is MISSING from the measured sample, not fast; disclosing it "
            "as a coverage gap and barring its queue-inflated check-run fallback",
            wf_path, n_runs)
        job_fetch_failures.append(
            {"workflow_file": wf_path, "fetch": "per-run job sample"})

    def _sample_gaps() -> list[dict[str, str]]:
        return run_list_fetch_failures + job_fetch_failures

    def _abort_gh_pass() -> dict[str, Any]:
        logger.warning(
            "gh pass ABORTED for %s after the circuit breaker tripped — %d call(s) "
            "made, %d failed. Disclosing a whole-repo coverage gap instead of "
            "rendering a partial audit as though it were complete.",
            repo, client.queries, client.errors)
        findings_doc["data_sources"] = {
            "tiers_run": [], "gh_available": True,
            "gh_query_count": client.queries, **usage_fields(),
            "gh_error_count": client.errors,
            "run_list_fetch_failures": run_list_fetch_failures,
            "job_fetch_failures": job_fetch_failures,
            "partial_reason": _partial_reason(
                client.errors, _sample_gaps(), gave_up=True),
            "partial_kind": _PARTIAL_COLLECTION_FAILED,
        }
        _stamp_budget_exhaustion(findings_doc["data_sources"], client)
        _stamp_auth_interruption(findings_doc["data_sources"], client)
        return findings_doc
    cost_spine_fetch_failures_by_wf: dict[str, int] = {}
    job_memo = _JobFetchMemo()
    all_status_runs_by_wf: dict[str, list[dict[str, Any]]] = {}
    all_status_failed: set[str] = set()
    detectors_skipped: dict[str, dict[str, Any]] = {}

    def _skip_detectors(wf_path: str, patterns: list[str], reason: str) -> None:
        entry = detectors_skipped.setdefault(
            wf_path, {"workflow": wf_path, "detectors": [], "reason": reason})
        for pat in patterns:
            if pat not in entry["detectors"]:
                entry["detectors"].append(pat)
        if reason not in str(entry["reason"]):
            entry["reason"] = f"{entry['reason']}; {reason}"

    def _all_status_page(wf_path: str, wf_id: Any) -> list[dict[str, Any]] | None:
        if wf_path in all_status_runs_by_wf:
            return all_status_runs_by_wf[wf_path]
        before = client.errors
        page = _all_status_runs(client, repo, wf_id, _COST_RUNLIST_MAX, created_before)
        if page is None:
            if wf_path in all_status_failed:
                client.errors = before
            all_status_failed.add(wf_path)
            logger.debug("all-status run page for %s could not be fetched — the "
                         "run-elimination detectors will be told UNKNOWN, not empty",
                         wf_path)
            return None
        all_status_runs_by_wf[wf_path] = page
        return page

    def _add_cost_spine_fetch_failures(wf_path: str, count: int) -> None:
        if count <= 0:
            return
        cost_spine_fetch_failures_by_wf[wf_path] = (
            cost_spine_fetch_failures_by_wf.get(wf_path, 0) + count)
    deepen_stash: dict[str, tuple[list[dict[str, Any]],
                                  list[list[dict[str, Any]]],
                                  dict[str, list[list[dict[str, Any]]]]]] = {}
    triaged_fast_workflows: list[str] = []
    triage_recover_stash: dict[str, list[dict[str, Any]]] = {}

    _prefetch_json(client,
        [e
         for wf_path in workflows_in_play
         for wf in [wf_by_path.get(wf_path)] if wf and wf.get("id") is not None
         for e in (_volume_endpoint(repo, wf["id"], created_before),
                   _run_list_endpoint(repo, wf["id"], _COST_RUNLIST_MAX, created_before))])

    shallow_plan: list[tuple[str, list[dict[str, Any]], int]] = []

    for wf_path in workflows_in_play:
        if getattr(client, "gave_up", False):
            return _abort_gh_pass()
        gh_path = wf_path
        wf = wf_by_path.get(gh_path)
        if not wf:
            crit_by_wf[wf_path] = {"long_pole_job": "", "long_pole_p50": 0.0,
                                   "floor_p50": 0.0, "job_p50": {}}
            vol_by_wf[wf_path] = None
            activity_by_wf[wf_path] = {"status": "unavailable"}
            jobs_per_run_by_wf[wf_path] = []
            continue
        wf_id = wf.get("id")
        runs_30d = _monthly_volume(client, repo, wf_id, created_before)
        vol_by_wf[wf_path] = runs_30d
        all_runs = _all_status_page(wf_path, wf_id)
        if all_runs is None:
            runs = _sample_runs(client, repo, wf_id, max_runs, created_before)
            if runs is None:
                _note_run_list_gap(wf_path, "success run sample")
                crit_by_wf[wf_path] = {"long_pole_job": "", "long_pole_p50": 0.0,
                                       "floor_p50": 0.0, "job_p50": {}}
                activity_by_wf[wf_path] = {"status": "unavailable"}
                jobs_per_run_by_wf[wf_path] = []
                continue
        else:
            runs = _success_runs_from_all_status(all_runs, max_runs)
            if len(runs) < max_runs and len(all_runs) >= _COST_RUNLIST_MAX:
                logger.debug("run-list: %s yields only %d/%d successes in its FULL "
                             "%d-run all-status page — the page cannot reach far "
                             "enough back; falling back to the success query",
                             wf_path, len(runs), max_runs, len(all_runs))
                runs = _sample_runs(client, repo, wf_id, max_runs, created_before) or runs
        sampled_runs_by_wf[wf_path] = runs
        runs_for_spine = runs
        _era_fact = None
        if len(runs) >= 2:
            config_era_boundary_checked.add(wf_path)
            _era_boundary, _era_prev, _era_last_sha, _era_prev_sha = _workflow_change_boundary(
                client, repo, wf_path, created_before)
            if _era_boundary:
                config_era_boundary_by_wf[wf_path] = _era_boundary
            _content_era: dict[str, str] | None = None
            _era_basis: dict[str, Any] | None = None
            if _era_boundary and _timestamp_straddles(runs, _era_boundary):
                _content_era, _era_basis = _resolve_content_eras(
                    client, repo, wf_path, runs, _era_last_sha, _era_prev_sha)
                if isinstance(_content_era, dict):
                    content_era_by_wf[wf_path] = dict(_content_era)
            runs_for_spine, _era_fact = _partition_config_era(
                runs, _era_boundary, _era_prev, _content_era)
            if not _era_boundary or all(
                    _run_config_era(r, _era_boundary, _content_era) == "post"
                    for r in runs_for_spine):
                current_graph_wfs.add(wf_path)
            if _era_fact is not None:
                _era_fact["workflow_file"] = wf_path
                if _content_era is not None:
                    _era_fact["content_era_by_sha"] = _content_era
                    _era_fact["classification"] = _era_basis
                config_era_facts.append(_era_fact)
                logger.debug("config-era: %s straddles %s — rule=%s (pre=%d/post=%d), "
                             "spine/drill uses the %s era; classification=%s",
                             wf_path, _era_fact["boundary"], _era_fact["rule"],
                             _era_fact["pre_count"], _era_fact["post_count"],
                             _era_fact["kept_era"], _era_basis)
        events_by_wf[wf_path] = {
            str(r.get("event")) for r in runs if r.get("event")
        }
        last_run = ""
        for r in runs:
            ts = r.get("updated_at") or r.get("created_at") or ""
            if isinstance(ts, str) and ts > last_run:
                last_run = ts
        dormant = (runs_30d == 0) if isinstance(runs_30d, int) else False
        activity_by_wf[wf_path] = {
            "runs_30d": runs_30d if isinstance(runs_30d, int) else None,
            "last_run": last_run,
            "dormant": dormant,
        }
        shallow_n = min(shallow_runs, len(runs))
        if wf_path not in opt57_seed_workflows and _should_triage_workflow(runs_for_spine[:shallow_n]):
            triaged_fast_workflows.append(wf_path)
            crit_by_wf[wf_path] = {"long_pole_job": "", "long_pole_p50": 0.0,
                                   "floor_p50": 0.0, "job_p50": {},
                                   "concurrent_wall_p50": _max_sampled_run_wall_s(
                                       runs_for_spine[:shallow_n])}
            jobs_per_run_by_wf[wf_path] = []
            triage_recover_stash[wf_path] = runs_for_spine
            logger.debug("triage: skipped job-fetch for fast workflow %r "
                         "(max sampled run wall %.0fs < %.0fs floor)",
                         wf_path, _max_sampled_run_wall_s(runs_for_spine[:shallow_n]),
                         _TRIAGE_WALLCLOCK_FLOOR_S)
        else:
            crit_by_wf[wf_path] = {"long_pole_job": "", "long_pole_p50": 0.0,
                                   "floor_p50": 0.0, "job_p50": {}}
            jobs_per_run_by_wf[wf_path] = []
            shallow_plan.append((wf_path, runs_for_spine,
                                 min(shallow_runs, len(runs_for_spine))))
        _pool_runs = runs if _era_fact is not None else runs_for_spine
        for r in _pool_runs:
            if (str(r.get("event") or "") in _DEVELOPER_EVENTS
                    and r.get("head_sha")
                    and str(r.get("status") or "") == "completed"):
                sha = str(r["head_sha"])
                ts = str(r.get("created_at") or r.get("updated_at") or "")
                if ts > pr_sha_ts.get(sha, ""):
                    pr_sha_ts[sha] = ts
                prev_meta = sha_meta.get(sha)
                if prev_meta is None or ts > str(prev_meta.get("ts") or ""):
                    sha_meta[sha] = {"event": str(r.get("event") or ""),
                                     "pr_num": _run_pr_number(r), "ts": ts}

    shallow_jobs = {run.get("id"): jobs for run, jobs in _gather_run_jobs(
        client, repo,
        [runs[i] for i in range(max((n for _wf, _runs, n in shallow_plan), default=0))
         for _wf, runs, n in shallow_plan if i < n],
        keep_empty=True, memo=job_memo)[0]}

    for wf_path, runs, shallow_n in shallow_plan:
        jobs_per_run: list[list[dict[str, Any]]] = []
        jobs_by_event: dict[str, list[list[dict[str, Any]]]] = {}
        kept, wf_failures = _gather_run_jobs(
            client, repo, runs[:shallow_n],
            fetch=lambda _client, _repo, run_id: shallow_jobs.get(run_id))
        jobs_fetch_failures += wf_failures
        _add_cost_spine_fetch_failures(wf_path, wf_failures)
        if wf_failures and not kept:
            _note_job_fetch_wipeout(wf_path, shallow_n)
        nr, nj = _accumulate_jobs(kept, jobs_per_run, jobs_by_event)
        runs_sampled += nr
        jobs_sampled += nj
        crit, crit_runs = _crit_for(jobs_per_run, jobs_by_event)
        crit_by_wf[wf_path] = crit
        jobs_per_run_by_wf[wf_path] = crit_runs
        events_jobs_by_wf[wf_path] = jobs_by_event   # by-ref; deepen extends in place
        if len(runs) > shallow_n:
            deepen_stash[wf_path] = (runs[shallow_n:], jobs_per_run, jobs_by_event)

    if getattr(client, "gave_up", False) and not (jobs_sampled and (
            getattr(client, "time_limit_reached", False)
            or getattr(client, "rest_budget_exhausted", False))):
        return _abort_gh_pass()

    def _deepen_round_prefetch(wf_paths: list[str]) -> None:
        _prefetch_json(client, [
            _run_jobs_endpoint(repo, r.get("id"))
            for w in wf_paths if deepen_stash.get(w)
            for r in deepen_stash[w][0]])

    def _deepen(wf_path: str) -> None:
        nonlocal jobs_fetch_failures
        nonlocal runs_sampled, jobs_sampled
        rest, jpr, jbe = deepen_stash[wf_path]
        kept2, fail2 = _gather_run_jobs(client, repo, rest, memo=job_memo)
        jobs_fetch_failures += fail2
        _add_cost_spine_fetch_failures(wf_path, fail2)
        nr, nj = _accumulate_jobs(kept2, jpr, jbe)
        runs_sampled += nr
        jobs_sampled += nj
        crit, crit_runs = _crit_for(jpr, jbe)
        crit_by_wf[wf_path] = crit
        jobs_per_run_by_wf[wf_path] = crit_runs
        events_jobs_by_wf[wf_path] = jbe   # same dict; already extended in place above

    gate_p50 = max((c.get("long_pole_p50") or 0.0 for c in crit_by_wf.values()),
                   default=0.0)
    recover_floor = gate_p50 * _TRIAGE_RECOVER_GATE_FRAC
    recovered_workflows: list[str] = []

    def _recovers(wf_path: str) -> list[dict[str, Any]]:
        wall = (crit_by_wf.get(wf_path) or {}).get("concurrent_wall_p50") or 0.0
        runs = triage_recover_stash.get(wf_path) or []
        if recover_floor <= 0 or wall < recover_floor or not runs:
            return []
        return runs[:min(shallow_runs, len(runs))]

    _prefetch_json(client, [_run_jobs_endpoint(repo, r.get("id"))
                          for w in list(triaged_fast_workflows)
                          for r in _recovers(w)])
    for wf_path in list(triaged_fast_workflows):
        recover_runs = _recovers(wf_path)
        if not recover_runs:
            continue
        runs = triage_recover_stash.get(wf_path) or []
        wall = (crit_by_wf.get(wf_path) or {}).get("concurrent_wall_p50") or 0.0  # disclosure only
        shallow_n = len(recover_runs)
        jobs_per_run: list[list[dict[str, Any]]] = []
        jobs_by_event: dict[str, list[list[dict[str, Any]]]] = {}
        kept, wf_failures = _gather_run_jobs(client, repo, recover_runs, memo=job_memo)
        jobs_fetch_failures += wf_failures
        nr, nj = _accumulate_jobs(kept, jobs_per_run, jobs_by_event)
        runs_sampled += nr
        jobs_sampled += nj
        crit, crit_runs = _crit_for(jobs_per_run, jobs_by_event)
        if (crit.get("long_pole_p50") or 0.0) <= 0:
            logger.warning("triage: recovery fetch for %r yielded no job timing; keeping it "
                           "triaged (stub wall-clock floor preserved) rather than "
                           "false-recovering with empty data", wf_path)
            continue
        _add_cost_spine_fetch_failures(wf_path, wf_failures)
        crit_by_wf[wf_path] = crit          # real job timing replaces the triaged stub
        jobs_per_run_by_wf[wf_path] = crit_runs
        events_jobs_by_wf[wf_path] = jobs_by_event   # by-ref; deepen extends in place
        if len(runs) > shallow_n:
            deepen_stash[wf_path] = (runs[shallow_n:], jobs_per_run, jobs_by_event)
        triaged_fast_workflows.remove(wf_path)
        recovered_workflows.append(wf_path)
        logger.info("triage: recovered fast workflow %r (run-list wall %.0fs >= %.0fs = "
                    "%.0f%% of the %.0fs gate) — job-fetched so it ranks/drills like any pole",
                    wf_path, wall, recover_floor, _TRIAGE_RECOVER_GATE_FRAC * 100, gate_p50)

    eligible = _deepen_candidates(crit_by_wf, events_by_wf)
    deepened: list[str] = []          # actually fetched (already-complete wfs aren't)
    settled: set[str] = set()         # owners of the top checks, at full depth
    converged = True
    for _round in range(len(eligible) + 2):   # bounded; converges well before the cap
        ranked = sorted(
            ((wf, k) for wf in eligible for k in _deepen_check_keys(crit_by_wf[wf])),
            key=lambda t: -t[1])
        want: list[str] = []
        for wf, _k in ranked[:_DEEPEN_TOP_CHECKS]:
            if wf not in want:
                want.append(wf)
        new = [w for w in want if w not in settled]
        if not new:
            break
        _deepen_round_prefetch(new)
        for w in new:
            settled.add(w)
            if deepen_stash.get(w):       # has un-fetched deeper runs
                _deepen(w)
                deepened.append(w)
    else:
        converged = False
        logger.warning("adaptive sampling: deepen did not converge in %d rounds; the "
                       "top region may rest on a shallow sample", len(eligible) + 2)
    if deepened:
        logger.info("adaptive sampling: shallow %d-run pass, then deepened %d pole "
                    "candidate(s) to %d runs (%d round(s))",
                    shallow_runs, len(deepened), max_runs, _round + 1)

    default_branch = (repo_info or {}).get("default_branch")
    _success_only_timing: dict[str, dict[str, Any]] = {}
    for _wf_path, _all_runs in all_status_runs_by_wf.items():
        _eligible_runs = [
            _run for _run in _all_runs
            if default_branch
            and _run.get("status") == "completed"
            and _run.get("head_branch") == default_branch
            and _run.get("event") in {"push", "schedule", "workflow_dispatch"}
            and _run.get("conclusion") not in {"cancelled", "skipped"}
        ]
        _failed_runs = [
            _run for _run in _eligible_runs
            if _run.get("conclusion") in {"failure", "timed_out"}
        ]
        _eligible_n = len(_eligible_runs)
        _failed_n = len(_failed_runs)
        _failure_rate = (_failed_n / _eligible_n) if _eligible_n else 0.0
        _stamp: dict[str, Any] = {
            "eligible_runs": _eligible_n,
            "failed_runs": _failed_n,
            "failure_pct": round(100 * _failure_rate),
        }
        if not default_branch:
            _stamp.update({
                "status": "default_branch_unknown",
                "reason": ("default branch unknown: the repository read did not "
                           "return it, so no default-branch runs could be counted"),
            })
        elif _eligible_n < _SUCCESS_ONLY_CAVEAT_MIN_RUNS:
            _stamp.update({
                "status": "too_few_runs",
                "reason": (f"too few runs: {_eligible_n} eligible default-branch runs; "
                           f"need at least {_SUCCESS_ONLY_CAVEAT_MIN_RUNS}"),
            })
        elif _failure_rate >= _SUCCESS_ONLY_CAVEAT_FAILURE_RATE:
            _stamp["status"] = "caveat"
        else:
            _stamp["status"] = "below_threshold"
        _success_only_timing[_wf_path] = _stamp
    findings_doc["success_only_timing_by_workflow"] = _success_only_timing
    _push_runs_by_sha: dict[str, list[dict[str, Any]]] = defaultdict(list)
    _push_run_wf: dict[str, str] = {}
    _push_created_by_sha: dict[str, str] = {}
    for _push_wf, _push_runs in all_status_runs_by_wf.items():
        for _push_run in _push_runs:
            _push_sha = str(_push_run.get("head_sha") or "")
            if (not _push_sha or not default_branch
                    or _push_run.get("event") != "push"
                    or _push_run.get("head_branch") != default_branch
                    or _push_run.get("status") != "completed"
                    or _push_run.get("conclusion") in {"cancelled", "skipped"}):
                continue
            _push_runs_by_sha[_push_sha].append(_push_run)
            _push_run_wf[str(_push_run.get("id") or id(_push_run))] = _push_wf
            _push_created = str(_push_run.get("created_at") or "")
            _push_created_by_sha[_push_sha] = max(
                _push_created_by_sha.get(_push_sha, ""), _push_created)
    _push_shas = sorted(
        _push_runs_by_sha,
        key=lambda sha: (_push_created_by_sha.get(sha, ""), sha),
        reverse=True)[:_DEFAULT_BRANCH_PUSH_SAMPLE_MAX]
    _push_window_end = (
        _parse_dt(_normalize_pin(created_before)) if created_before
        else _unpinned_now())
    _push_window_start = (
        _push_window_end - _dt.timedelta(days=30)
        if _push_window_end is not None else None)
    _push_dates = [
        parsed
        for runs in all_status_runs_by_wf.values()
        for run in runs
        if (run.get("event") == "push"
            and run.get("head_branch") == default_branch)
        for parsed in [_parse_dt(str(run.get("created_at") or ""))]
        if parsed is not None
    ]
    _recent_push_shas = {
        str(run.get("head_sha") or "")
        for runs in all_status_runs_by_wf.values()
        for run in runs
        for parsed in [_parse_dt(str(run.get("created_at") or ""))]
        if (run.get("event") == "push"
            and run.get("head_branch") == default_branch
            and run.get("head_sha")
            and parsed is not None
            and _push_window_start is not None
            and _push_window_start <= parsed <= _push_window_end)
    }
    _pushes_30d = len(_recent_push_shas)
    _push_count_probes: list[int] = []
    _push_frequency_incomplete = False
    if default_branch and _push_window_start is not None:
        for _push_wf, _push_runs in all_status_runs_by_wf.items():
            _dated = [
                parsed for row in _push_runs
                for parsed in [_parse_dt(str(row.get("created_at") or ""))]
                if parsed is not None
            ]
            if (len(_push_runs) < _COST_RUNLIST_MAX or not _dated
                    or min(_dated) < _push_window_start):
                continue
            _wf = wf_by_path.get(_push_wf) or {}
            _wf_id = _wf.get("id")
            if _wf_id is None:
                continue
            _probe = client.json(_push_volume_endpoint(
                repo, _wf_id, default_branch, created_before))
            if isinstance(_probe, dict) and isinstance(_probe.get("total_count"), int):
                _probe_total = int(_probe["total_count"])
                _push_count_probes.append(_probe_total)
                _seen_recent_rows = sum(
                    1 for row in _push_runs
                    for parsed in [_parse_dt(str(row.get("created_at") or ""))]
                    if (row.get("event") == "push"
                        and row.get("head_branch") == default_branch
                        and parsed is not None
                        and _push_window_start <= parsed <= _push_window_end))
                if _probe_total > _seen_recent_rows:
                    _push_frequency_incomplete = True
            else:
                _push_frequency_incomplete = True
    _window_span_days = (
        int((_push_window_end - min(_push_dates)).total_seconds() // 86400)
        if _push_dates and _push_window_end is not None else 0)
    _push_run_rows = [
        run
        for sha in _push_shas
        for run in sorted(
            _push_runs_by_sha[sha],
            key=lambda row: (str(row.get("id") or ""),
                             str(row.get("created_at") or "")))
    ]
    if not default_branch:
        _push_lane_status = "default_branch_unknown"
        _push_lane_reason = "the default branch could not be determined"
    elif all_status_failed:
        _push_lane_status = "run_list_incomplete"
        _push_lane_reason = "push run-list coverage was incomplete"
    elif _push_frequency_incomplete:
        _push_lane_status = "frequency_incomplete"
        _push_lane_reason = "the 30-day push frequency is a lower bound"
    else:
        _push_lane_status = "complete"
        _push_lane_reason = ""
    findings_doc["default_branch_push_lane"] = {
        "status": _push_lane_status,
        "status_reason": _push_lane_reason,
        "sample_cap": _DEFAULT_BRANCH_PUSH_SAMPLE_MAX,
        "sampled_push_count": len(_push_shas),
        "sampled_run_count": len(_push_run_rows),
        "pushes_30d": _pushes_30d,
        "window_span_days": _window_span_days,
        "frequency_probe_count": len(_push_count_probes),
        "rare": (_push_lane_status == "complete"
                 and _pushes_30d < _PUSH_LANE_RARE_PER_30D),
        "job_fetch_count": 0,
        "job_fetch_failures": 0,
        "p50_s": None,
        "p90_s": None,
        "facts": [],
    }
    workflow_yaml_skew = _root_branch_skew(root, default_branch)
    if workflow_yaml_skew:
        logger.warning(
            "workflow YAML source skew: %s. The detectors parse this checkout's YAML "
            "while every timing comes from runs of `%s` — a trigger or job added since "
            "this checkout will be measured but not parsed (and vice versa). The report "
            "names the skew.",
            workflow_yaml_skew["reason"], default_branch)
    from runner_pricing import hosted_job

    findings_doc["repo_visibility"] = _derive_repo_visibility(repo_info)
    _owner = (repo_info or {}).get("owner")
    findings_doc["repo_owner_type"] = _owner.get("type") if isinstance(_owner, dict) else None
    findings_doc["runner_pricing_version"] = 1
    _opt98_rules: dict[str, Any] = {}
    required_checks = _fetch_required_checks(client, repo, default_branch, branch_rules=_opt98_rules)
    findings_doc["required_checks"] = (
        sorted(required_checks.names) if required_checks is not None else None)
    findings_doc["required_checks_complete"] = (
        required_checks.complete if required_checks is not None else False)
    findings_doc["required_checks_classic_read"] = (
        required_checks.classic_read if required_checks is not None else False)
    findings_doc["required_checks_rulesets_read"] = (
        required_checks.rulesets_read if required_checks is not None else False)
    findings_doc["required_checks_advice_complete"] = (
        required_checks.advice_complete if required_checks is not None else False)
    findings.extend(_promote_opt46_aggregates(
        findings_doc.pop("opt46_aggregate_candidates", None), required_checks))

    import pr_lifecycle
    findings_doc["pr_lifecycle"] = pr_lifecycle.collect(
        getattr(client, "graphql", lambda query: None), repo,
        sorted(required_checks.names) if required_checks is not None and required_checks.complete else None,
        known=sorted(required_checks.names) if required_checks is not None else ())

    _REPR_PR_TARGET = _PR_SAMPLE_TARGET
    req_names = required_checks.names if required_checks is not None else frozenset()

    sha_check_intervals: dict[str, dict[str, tuple[str, str]]] = {}
    sha_check_attempts: dict[str, dict[str, int]] = {}

    _rep_ts, _rep_members = _group_dev_shas_by_pr(sha_meta)

    def _elapsed_goal_met(first: str, last: str) -> bool:
        if min_sample_days is None:
            return True
        elapsed = _duration_s(first, last)
        return elapsed is not None and elapsed / 86400 >= min_sample_days

    def _spread_target(rep_ts: dict[str, str]) -> int:
        timestamps = sorted(rep_ts.values(), reverse=True)
        days: set[str] = set()
        for index, timestamp in enumerate(timestamps, 1):
            days.add(timestamp[:10])
            if (index >= _REPR_PR_TARGET and len(days) >= _PR_SAMPLE_MIN_DISTINCT_DAYS
                    and _elapsed_goal_met(timestamp, timestamps[0])):
                return index
        return _REPR_PR_TARGET if min_sample_days is None else len(timestamps)

    check_runs_complete_by_sha: dict[str, bool] = {}
    _member_check_runs: dict[str, list[dict[str, Any]]] = {}
    _member_check_runs_complete: dict[str, bool] = {}

    def _prime_commit_checks(representatives: Iterable[str]) -> None:
        if not getattr(client, "use_bulk_graphql", False):
            return
        from github_bulk_reads import check_runs as bulk_check_runs

        members = [member for sha in representatives
                   for member in _rep_members.get(sha, [sha]) if member not in _member_check_runs]
        measured = bulk_check_runs(client, repo, members)
        _member_check_runs.update(measured)
        _member_check_runs_complete.update(dict.fromkeys(measured, True))

    def _checks_for_member(member_sha: str) -> list[dict[str, Any]] | None:
        if member_sha in _member_check_runs:
            return _member_check_runs[member_sha]
        completion: dict[str, bool] = {}
        rows = _fetch_check_runs(
            client, repo, member_sha, completion=completion)
        _member_check_runs_complete[member_sha] = bool(
            completion.get("complete"))
        if rows is not None:
            _member_check_runs[member_sha] = rows
        return rows

    def _checks_for(rep_sha: str) -> dict[str, float] | None:
        members = _rep_members.get(rep_sha, [rep_sha])
        res = _union_member_checks(members, _checks_for_member)
        check_runs_complete_by_sha[rep_sha] = (
            res is not None
            and all(_member_check_runs_complete.get(member, False)
                    for member in members))
        if res is None:
            return None  # propagate the fetch failure — don't fake a partial PR
        m, iv = res
        sha_check_intervals[rep_sha] = iv
        return m

    repr_shas: list[str] = []
    per_sha_checks: list[dict[str, float]] = []
    check_durs: dict[str, list[float]] = {}
    sample_diag: dict[str, Any] = {}

    _candidate_page = 1
    _candidate_page_failed = False
    _candidate_page_failures = 0
    _candidate_era_door = False
    _candidate_runs_by_wf: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for _wf_path in sorted(wf_by_path):
        _wf_id = (wf_by_path.get(_wf_path) or {}).get("id")
        if _wf_id is None:
            continue
        _page_rows = _all_status_page(_wf_path, _wf_id)
        if _page_rows is None:
            continue
        for _row in _page_rows:
            if (str(_row.get("event") or "") not in _DEVELOPER_EVENTS
                    or not _row.get("head_sha")
                    or str(_row.get("status") or "") != "completed"):
                continue
            _sha = str(_row["head_sha"])
            _ts = str(_row.get("created_at") or _row.get("updated_at") or "")
            if _ts > pr_sha_ts.get(_sha, ""):
                pr_sha_ts[_sha] = _ts
            _prev = sha_meta.get(_sha)
            if _prev is None or _ts > str(_prev.get("ts") or ""):
                sha_meta[_sha] = {
                    "event": str(_row.get("event") or ""),
                    "pr_num": _run_pr_number(_row), "ts": _ts,
                }
        _rep_ts, _rep_members = _group_dev_shas_by_pr(sha_meta)
    _workflow_triggers = findings_doc.get("workflow_triggers") or {}
    _pr_candidate_workflows = {
        str(path) for path, events in _workflow_triggers.items()
        if isinstance(events, list)
        and set(str(event) for event in events) & set(_DEVELOPER_EVENTS)
    }
    _candidate_active = {
        wf_path
        for wf_path, page_rows in all_status_runs_by_wf.items()
        if len(page_rows) >= _COST_RUNLIST_MAX
        and (wf_path in _pr_candidate_workflows
             or (not _workflow_triggers and any(
                 str(row.get("event") or "") in _DEVELOPER_EVENTS
                 for row in page_rows)))
        and (wf_by_path.get(wf_path) or {}).get("id") is not None
    }

    _candidate_scoped_ts: dict[str, str] = {}
    _candidate_scope_evaluated = False
    _candidate_observable_required: frozenset[str] = frozenset()
    _candidate_unobservable_required: frozenset[str] = frozenset()
    _candidate_evaluated_count = 0
    _candidate_job_list_reads = 0
    _candidate_job_list_cap_hit = False
    _candidate_repo_published_required = frozenset(_repo_published_required(
        req_names, findings_doc.get("workflow_status_publishers")))

    def _budget_candidate_job_runs(
            runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        nonlocal _candidate_job_list_reads, _candidate_job_list_cap_hit
        allowed: list[dict[str, Any]] = []
        seen: set[Any] = set()
        for run in runs:
            run_id = run.get("id")
            if run_id in seen:
                continue
            seen.add(run_id)
            if job_memo.contains(_fetch_run_jobs, repo, run_id):
                allowed.append(run)
                continue
            if _candidate_job_list_reads >= pr_job_list_read_cap:
                _candidate_job_list_cap_hit = True
                continue
            _candidate_job_list_reads += 1
            allowed.append(run)
        return allowed

    def _candidate_snapshot() -> tuple[
            list[dict[str, Any]], dict[str, list[dict[str, Any]]], dict[str, str]]:
        rows = [
            row
            for page_rows in all_status_runs_by_wf.values() for row in page_rows
            if str(row.get("event") or "") in _DEVELOPER_EVENTS
            and row.get("head_sha")
        ] + [
            row
            for page_rows in _candidate_runs_by_wf.values() for row in page_rows
            if str(row.get("event") or "") in _DEVELOPER_EVENTS
            and row.get("head_sha")
        ]
        by_sha: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in rows:
            by_sha[str(row["head_sha"])].append(row)
        active_horizons: list[str] = []
        for wf_path in _candidate_active:
            workflow_rows = (
                list(all_status_runs_by_wf.get(wf_path) or [])
                + list(_candidate_runs_by_wf.get(wf_path) or []))
            timestamps = [
                str(row.get("created_at") or row.get("updated_at") or "")
                for row in workflow_rows
                if row.get("created_at") or row.get("updated_at")
            ]
            if timestamps:
                active_horizons.append(min(timestamps))
        incomplete_horizon = max(active_horizons, default="")
        eligible_reps = {
            rep for rep, members in _rep_members.items()
            if all(by_sha.get(member) for member in members)
            and all(str(row.get("status") or "") == "completed"
                    for member in members for row in by_sha[member])
            and (not incomplete_horizon
                 or str(_rep_ts.get(rep) or "") >= incomplete_horizon)
        }
        return rows, by_sha, {
            sha: ts for sha, ts in _rep_ts.items() if sha in eligible_reps
        }

    def _candidate_sample_ready(*, final: bool = False) -> bool:
        nonlocal _candidate_scoped_ts, _candidate_observable_required
        nonlocal _candidate_unobservable_required, _candidate_scope_evaluated
        nonlocal _candidate_evaluated_count
        _rows, rows_by_sha, eligible_ts = _candidate_snapshot()
        raw_days = {str(ts or "")[:10] for ts in eligible_ts.values()}
        if (len(eligible_ts) < _REPR_PR_TARGET
                or len(raw_days) < _PR_SAMPLE_MIN_DISTINCT_DAYS):
            return False
        elapsed_goal_met = _elapsed_goal_met(
            min(eligible_ts.values()), max(eligible_ts.values()))
        if not elapsed_goal_met and _candidate_active and not final:
            return False
        if not req_names:
            _candidate_scoped_ts = eligible_ts
            return elapsed_goal_met

        ordered_reps = sorted(
            eligible_ts, key=lambda sha: eligible_ts[sha], reverse=True)
        evaluation_count = min(len(ordered_reps), _spread_target(eligible_ts))
        evaluated_reps: set[str] = set()
        failed_reps: set[str] = set()
        names_by_rep: dict[str, set[str]] = defaultdict(set)
        observed: set[str] = set()
        while len(evaluated_reps) < len(ordered_reps):
            batch_reps = ordered_reps[len(evaluated_reps):evaluation_count]
            if not batch_reps:
                break
            run_rep: dict[Any, str] = {}
            selected_runs: list[dict[str, Any]] = []
            run_ids_by_rep: dict[str, set[Any]] = defaultdict(set)
            for rep in batch_reps:
                for member in _rep_members.get(rep, [rep]):
                    for row in rows_by_sha.get(member, []):
                        rid = row.get("id")
                        if rid in run_rep:
                            continue
                        run_rep[rid] = rep
                        run_ids_by_rep[rep].add(rid)
                        selected_runs.append(row)
            selected_runs = _budget_candidate_job_runs(selected_runs)
            selected_ids = {run.get("id") for run in selected_runs}
            completed_reps = {
                rep for rep, run_ids in run_ids_by_rep.items()
                if run_ids <= selected_ids
            }
            evaluated_reps.update(completed_reps)
            run_rep = {
                run_id: rep for run_id, rep in run_rep.items()
                if rep in completed_reps
            }
            selected_runs = [
                run for run in selected_runs
                if run_rep.get(run.get("id")) in completed_reps
            ]
            kept_jobs, _failures = _gather_run_jobs(
                client, repo, selected_runs, keep_empty=True, memo=job_memo)
            fetched_ids = {run.get("id") for run, _jobs in kept_jobs}
            failed_reps.update(
                run_rep.get(run.get("id"), "") for run in selected_runs
                if run.get("id") not in fetched_ids)
            for run, jobs in kept_jobs:
                rep = run_rep.get(run.get("id"), "")
                for job in jobs:
                    name = str(job.get("name") or "")
                    if name and str(job.get("conclusion") or "") != "skipped":
                        names_by_rep[rep].add(name)
                        observed.add(name)

            observable = frozenset(set(req_names) & observed)
            _candidate_scope_evaluated = True
            _candidate_observable_required = observable
            _candidate_unobservable_required = frozenset(
                set(req_names) - observed)
            evaluated_ts = {
                rep: eligible_ts[rep] for rep in ordered_reps
                if rep in evaluated_reps}
            _candidate_evaluated_count = max(
                _candidate_evaluated_count, len(evaluated_ts))
            if not observable:
                if evaluation_count < len(ordered_reps):
                    evaluation_count = min(
                        len(ordered_reps), evaluation_count + 25)
                    continue
                if _candidate_active:
                    return False
                _candidate_scoped_ts = evaluated_ts
                return True
            _candidate_scoped_ts = {
                rep: ts for rep, ts in evaluated_ts.items()
                if (rep in failed_reps
                    or observable <= names_by_rep.get(rep, set()))
            }
            scoped_days = {str(ts or "")[:10]
                           for ts in _candidate_scoped_ts.values()}
            if (len(_candidate_scoped_ts) >= _REPR_PR_TARGET
                    and len(scoped_days) >= _PR_SAMPLE_MIN_DISTINCT_DAYS
                    and _elapsed_goal_met(min(_candidate_scoped_ts.values()),
                                          max(_candidate_scoped_ts.values()))):
                return True
            if _candidate_job_list_cap_hit:
                return False
            if evaluation_count >= len(ordered_reps):
                break
            evaluation_count = min(len(ordered_reps), evaluation_count + 25)
        return False

    while (_candidate_active
           and _candidate_page < _PR_CANDIDATE_PAGE_CAP
           and not _candidate_job_list_cap_hit
           and not _candidate_sample_ready()):
        _candidate_page += 1
        _next_active: set[str] = set()
        for wf_path in sorted(_candidate_active):
            wf_id = (wf_by_path.get(wf_path) or {}).get("id")
            if wf_path not in config_era_boundary_checked:
                config_era_boundary_checked.add(wf_path)
                _late_boundary, _late_prev, _late_sha, _late_prev_sha = (
                    _workflow_change_boundary(
                        client, repo, wf_path, created_before))
                if _late_boundary:
                    config_era_boundary_by_wf[wf_path] = _late_boundary
            page_rows = _all_status_run_page(
                client, repo, wf_id, _candidate_page, created_before)
            if page_rows is None:
                _candidate_page_failed = True
                _candidate_page_failures += 1
                continue
            _boundary = config_era_boundary_by_wf.get(wf_path)
            _crossed_boundary = False
            if _boundary:
                _current_rows = [
                    row for row in page_rows
                    if str(row.get("created_at") or "") >= _boundary]
                if len(_current_rows) < len(page_rows):
                    _candidate_era_door = True
                    _crossed_boundary = True
                page_rows = _current_rows
            _candidate_runs_by_wf[wf_path].extend(page_rows)
            if (len(page_rows) >= _COST_RUNLIST_MAX
                    and not _crossed_boundary):
                _next_active.add(wf_path)
            for r in page_rows:
                if (str(r.get("event") or "") not in _DEVELOPER_EVENTS
                        or not r.get("head_sha")
                        or str(r.get("status") or "") != "completed"):
                    continue
                sha = str(r["head_sha"])
                ts = str(r.get("created_at") or r.get("updated_at") or "")
                if ts > pr_sha_ts.get(sha, ""):
                    pr_sha_ts[sha] = ts
                prev_meta = sha_meta.get(sha)
                if prev_meta is None or ts > str(prev_meta.get("ts") or ""):
                    sha_meta[sha] = {
                        "event": str(r.get("event") or ""),
                        "pr_num": _run_pr_number(r), "ts": ts,
                    }
        _candidate_active = _next_active
        _rep_ts, _rep_members = _group_dev_shas_by_pr(sha_meta)

    _candidate_rows, _rows_by_sha, _eligible_ts = _candidate_snapshot()
    _candidate_sample_ready(final=True)
    _raw_eligible_days = {str(ts or "")[:10] for ts in _eligible_ts.values()}
    _job_population_read = (
        len(_eligible_ts) >= _REPR_PR_TARGET
        and len(_raw_eligible_days) >= _PR_SAMPLE_MIN_DISTINCT_DAYS
        and (not req_names or _candidate_scope_evaluated))
    if _candidate_scope_evaluated and _candidate_observable_required:
        _eligible_ts = _candidate_scoped_ts
    _selection_target = (
        _spread_target(_eligible_ts) if _job_population_read else _REPR_PR_TARGET)
    _eligible_days = {str(ts or "")[:10] for ts in _eligible_ts.values()}
    if _job_population_read:
        repr_shas = sorted(
            _eligible_ts, key=lambda sha: _eligible_ts[sha], reverse=True
        )[:_selection_target]
        per_sha_checks = [{} for _sha in repr_shas]
        check_durs = {}
        _required_suite_unsatisfiable = bool(
            req_names and (
                (not _candidate_observable_required
                 and not _candidate_repo_published_required)
                or (_candidate_observable_required
                    and not _candidate_scoped_ts)))
        sample_diag = {
            "target": _REPR_PR_TARGET, "kept": len(repr_shas),
            "fetched": _candidate_evaluated_count, "fetch_failures": 0,
            "complete": (
                len(repr_shas) >= _REPR_PR_TARGET
                and len(_eligible_days) >= _PR_SAMPLE_MIN_DISTINCT_DAYS
                and not _required_suite_unsatisfiable),
            "required_suite_scoped": bool(
                req_names and _candidate_observable_required
                and not _candidate_repo_published_required),
            "required_suite_unsatisfiable": _required_suite_unsatisfiable,
            "required_checks_unobservable": sorted(
                _candidate_unobservable_required),
            "selection_limited": False,
            "job_list_scoped": True,
        }
        _rep_ts = _eligible_ts
    else:
        _prime_commit_checks(sorted(_eligible_ts, key=_eligible_ts.__getitem__, reverse=True))
        repr_shas, per_sha_checks, check_durs, sample_diag = _select_repr_shas(
            _eligible_ts, _checks_for, req_names, _selection_target,
            repo_published=_repo_published_required(
                req_names, findings_doc.get("workflow_status_publishers")),
            max_fetch_override=len(_eligible_ts))
        _rep_ts = _eligible_ts

    _selected_runs: list[dict[str, Any]] = []
    _run_rep: dict[Any, str] = {}
    for _rep in repr_shas:
        for _member in _rep_members.get(_rep, [_rep]):
            for _row in _rows_by_sha.get(_member, []):
                _rid = _row.get("id")
                if _rid in _run_rep:
                    continue
                _run_rep[_rid] = _rep
                _selected_runs.append(_row)
    if len(repr_shas) < _REPR_PR_TARGET and not _job_population_read:
        _selected_runs = []
    _selected_runs = _budget_candidate_job_runs(_selected_runs)
    _sample_kept_jobs, _sample_job_failures = _gather_run_jobs(
        client, repo, _selected_runs, keep_empty=True, memo=job_memo)
    jobs_fetch_failures += _sample_job_failures
    _sample_fetched_run_ids = {
        run.get("id") for run, _jobs in _sample_kept_jobs}
    _sample_failed_reps = {
        _run_rep.get(run.get("id"), "") for run in _selected_runs
        if run.get("id") not in _sample_fetched_run_ids
    }
    _jobs_by_rep: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for _run, _jobs in _sample_kept_jobs:
        _jobs_by_rep[_run_rep.get(_run.get("id"), "")].extend(_jobs)
    _job_maps: list[dict[str, float]] = []
    _job_durs: dict[str, list[float]] = defaultdict(list)
    _partial_reps = 0
    _partial_sample_shas: set[str] = set()
    for _rep in repr_shas:
        _m: dict[str, float] = {}
        _iv: dict[str, tuple[str, str]] = {}
        _att: dict[str, int] = {}
        for _job in _jobs_by_rep.get(_rep, []):
            _name = str(_job.get("name") or "")
            _duration = _job_duration_s(_job)
            if not _name or _duration is None:
                continue
            if _duration >= _m.get(_name, -1.0):
                _m[_name] = _duration
            _started = str(_job.get("started_at") or "")
            _completed = str(_job.get("completed_at") or "")
            if _started and _completed:
                _iv[_name] = (_started, _completed)
                _attempt = _job.get("run_attempt")
                _att[_name] = (_attempt if isinstance(_attempt, int)
                               and not isinstance(_attempt, bool) else 1)
        if ((not _m or _rep in _sample_failed_reps)
                and _job_population_read):
            _partial_reps += 1
            _partial_sample_shas.add(_rep)
        for _name, _duration in _m.items():
            _job_durs[_name].append(_duration)
        _job_maps.append(_m)
        if _job_population_read:
            sha_check_intervals[_rep] = _iv
            sha_check_attempts[_rep] = _att
            check_runs_complete_by_sha[_rep] = bool(_m) and _rep not in _sample_failed_reps
    if _job_population_read and _job_maps and any(_job_maps):
        per_sha_checks = _job_maps
        check_durs = dict(_job_durs)
        _observed_job_names = set(_job_durs)
        _missing_required = set(req_names) - _observed_job_names
        _repo_published = set(_repo_published_required(
            req_names, findings_doc.get("workflow_status_publishers")))
        sample_diag["required_checks_unobservable"] = sorted(
            _missing_required - _repo_published)
        if _missing_required & _repo_published:
            sample_diag["required_checks_repo_published"] = sorted(
                _missing_required & _repo_published)
        if req_names and not (set(req_names) & _observed_job_names):
            sample_diag["required_suite_unsatisfiable"] = not bool(
                _missing_required and _missing_required <= _repo_published)
            sample_diag["required_suite_scoped"] = False

    _sample_dates = sorted({str(_rep_ts.get(sha) or "")[:10] for sha in repr_shas
                            if _rep_ts.get(sha)})
    sample_diag.update({
        "distinct_days": len(_sample_dates),
        "span_first": min((_rep_ts.get(sha) or "" for sha in repr_shas), default=""),
        "span_last": max((_rep_ts.get(sha) or "" for sha in repr_shas), default=""),
        "partial_count": _partial_reps,
    })

    sample_diag["min_elapsed_days"] = min_sample_days
    if (_candidate_job_list_cap_hit):
        sample_diag["stop_reason"] = "job_list_cap"
    elif (len(repr_shas) >= _REPR_PR_TARGET
            and len(_sample_dates) >= _PR_SAMPLE_MIN_DISTINCT_DAYS
            and _elapsed_goal_met(sample_diag["span_first"], sample_diag["span_last"])
            and not sample_diag.get("required_suite_unsatisfiable")):
        sample_diag["stop_reason"] = "target_met"
    elif (sample_diag.get("fetch_failures") or _candidate_page_failed
          or all_status_failed):
        sample_diag["stop_reason"] = "fetch_failures"
    elif sample_diag.get("required_suite_unsatisfiable"):
        sample_diag["stop_reason"] = (
            "required_checks_unobservable"
            if sample_diag.get("required_checks_unobservable")
            and not sample_diag.get("required_suite_scoped")
            else "required_suite_empty")
    elif _candidate_era_door:
        sample_diag["stop_reason"] = "era_door"
    elif (sample_diag.get("selection_limited")
          or (_candidate_active and _candidate_page >= _PR_CANDIDATE_PAGE_CAP)):
        sample_diag["stop_reason"] = "page_cap"
    else:
        sample_diag["stop_reason"] = "candidates_exhausted"
    sample_diag["complete"] = sample_diag["stop_reason"] == "target_met"
    sample_diag.update({
        "candidate_pages_fetched": _candidate_page,
        "candidate_page_cap": _PR_CANDIDATE_PAGE_CAP,
        "candidate_pages_exhausted": not _candidate_active,
        "candidate_page_fetch_failures": (
            _candidate_page_failures + len(all_status_failed)),
        "candidate_era_door": _candidate_era_door,
        "job_list_reads": _candidate_job_list_reads,
        "job_list_read_cap": pr_job_list_read_cap,
        "job_list_cap_hit": _candidate_job_list_cap_hit,
    })
    _era_jg = findings_doc.get("workflow_job_graph") or {}

    def _era_check_wf_of(name: str) -> str | None:
        m = _map_check_to_job(name, crit_by_wf, require_developer_timing=True)
        if m is not None:
            return m[0]
        if _era_jg:
            node = _check_to_job_node_scanned(name, _era_jg)
            if node is not None:
                return node[0]
        return None

    def _era_redrill(wf: str, post_runs: list[dict[str, Any]]) -> None:
        nonlocal jobs_fetch_failures, runs_sampled, jobs_sampled
        post_slice = post_runs[:max_runs]
        _prefetch_json(client, [
            _run_jobs_endpoint(repo, r.get("id")) for r in post_slice
            if not job_memo.contains(_fetch_run_jobs, repo, r.get("id"))])
        kept_jobs, wf_failures = _gather_run_jobs(client, repo, post_slice, memo=job_memo)
        jobs_fetch_failures += wf_failures
        _add_cost_spine_fetch_failures(wf, wf_failures)
        jpr: list[list[dict[str, Any]]] = []
        jbe: dict[str, list[list[dict[str, Any]]]] = {}
        nr, nj = _accumulate_jobs(kept_jobs, jpr, jbe)
        runs_sampled += nr
        jobs_sampled += nj
        crit, crit_runs = _crit_for(jpr, jbe)
        if (crit.get("long_pole_p50") or 0.0) <= 0.0:
            _note_job_fetch_wipeout(wf, len(post_slice))
        crit_by_wf[wf] = crit
        jobs_per_run_by_wf[wf] = crit_runs
        events_jobs_by_wf[wf] = jbe

    _era_resolve_thin_flip(config_era_facts, repr_shas, per_sha_checks, _rep_ts,
                           _era_check_wf_of, sampled_runs_by_wf, _era_redrill,
                           jobs_per_run_by_wf)
    job_p50_all: dict[str, float] = {}
    job_bimodal_all: dict[str, dict[str, Any]] = {}
    for c in crit_by_wf.values():
        if not _crit_has_developer_timing(c):
            continue
        for name, p in (c.get("job_p50") or {}).items():
            job_p50_all[name] = max(job_p50_all.get(name, 0.0), p)
        for name, bi in (c.get("job_bimodal") or {}).items():
            cur = job_bimodal_all.get(name)
            if cur is None or bi.get("slow_frac", 0) > cur.get("slow_frac", 0):
                job_bimodal_all[name] = bi
    pr_check_p50: dict[str, float] = {}
    check_timing_source: dict[str, str] = {}
    _bar_queue_inflated_fallback = bool(job_fetch_failures)
    for n, ds in check_durs.items():
        mapped = _map_check_to_job(n, crit_by_wf, require_developer_timing=True)
        if mapped is not None:
            wf, job = mapped
            jp = (crit_by_wf.get(wf, {}).get("job_p50") or {}).get(job)
            if jp is not None:
                pr_check_p50[n] = round(jp, 1)
                check_timing_source[n] = "workflow_jobs"
                if job in job_bimodal_all and n not in job_bimodal_all:
                    job_bimodal_all[n] = job_bimodal_all[job]
                continue
        amb_jp = _check_grounded_job_p50(n, crit_by_wf, require_developer_timing=True)
        if amb_jp is not None:
            pr_check_p50[n] = round(amb_jp, 1)
            check_timing_source[n] = "workflow_jobs"
            continue
        if _bar_queue_inflated_fallback:
            logger.warning(
                "check %r has no sampled job timing and a job-fetch WIPEOUT is in play "
                "(%s) — dropping it from the critical path rather than letting a "
                "queue-inflated check-run span headline the report",
                n, ", ".join(g["workflow_file"] for g in job_fetch_failures))
            continue
        pr_check_p50[n] = round(_percentile(ds, 50), 1)
        check_timing_source[n] = "pr_check_runs"
    _wf_docs = {**fork_docs, **_fetch_workflow_docs(
        client, repo, (set(crit_by_wf) | set(jobs_per_run_by_wf)) - fork_docs.keys(),
        root=root, source_counts=workflow_yaml_source)}
    _graph = findings_doc.get("workflow_job_graph") or {}
    _OUTPUT_MATRIX_CURRENT_HEADS.clear()
    _output_matrix_blobs: dict[str, str | None] = {}
    _output_matrix_checked: set[tuple[str, str]] = set()

    def _prove_output_matrix_heads(wf: str, runs: list[list[dict[str, Any]]]) -> None:
        wf_doc = _wf_docs.get(wf, {})
        specs = wf_doc.get("jobs") if isinstance(wf_doc, dict) else None
        if not isinstance(specs, dict) or not any(
                isinstance(spec, dict) and _output_named_matrix_job(spec)
                for spec in specs.values()):
            return
        if wf not in _output_matrix_blobs:
            current = None
            local = _read_local_workflow(root, wf)
            try:
                import yaml as _yaml
                same = local is not None and _yaml.safe_load(local) == wf_doc
            except Exception:  # noqa: BLE001 — an unreadable copy proves nothing
                same = False
            if same and root is not None:
                try:
                    current = _git_blob_sha((root.resolve() / wf).read_bytes())
                except (OSError, ValueError):
                    current = None
            elif not same:
                listing = client.json(f"repos/{repo}/contents/{wf}", allow_missing=True)
                if isinstance(listing, dict) and listing.get("sha"):
                    current = str(listing["sha"])
            _output_matrix_blobs[wf] = current
        current = _output_matrix_blobs[wf]
        if current is None:
            return
        for run_jobs in runs:
            for head in {_job_head_sha(job) for job in run_jobs} - {""}:
                if (wf, head) in _output_matrix_checked:
                    continue
                _output_matrix_checked.add((wf, head))
                if _workflow_blob_at(client, repo, wf, head) == current:
                    _OUTPUT_MATRIX_CURRENT_HEADS.setdefault(wf, set()).add(head)

    for _wf_path, _wf_runs in jobs_per_run_by_wf.items():
        _prove_output_matrix_heads(_wf_path, _wf_runs)

    def _record_output_matrix_nodes(wf: str) -> None:
        wf_doc = _wf_docs.get(wf, {})
        specs = wf_doc.get("jobs")
        nodes = _graph.get(wf) or {}
        if not isinstance(specs, dict):
            return
        dynamic = {key for key, spec in specs.items()
                   if key in nodes and isinstance(spec, dict)
                   and spec.get("name") == nodes[key].get("name")
                   and _output_named_matrix_job(spec)}
        if not dynamic:
            return
        for key in dynamic:
            nodes[key]["output_named_matrix"] = True
        observed: dict[str, set[str | None]] = defaultdict(set)
        for run_jobs in jobs_per_run_by_wf.get(wf, []):
            matches = _output_matrix_matches(
                wf_doc, run_jobs, _OUTPUT_MATRIX_CURRENT_HEADS.get(wf))
            for job in run_jobs:
                name = str(job.get("name") or "")
                match = matches.get(id(job))
                observed[name].add(match[0] if match else None)
        crit_by_wf[wf]["output_matrix_job_nodes"] = {
            name: next(iter(keys)) for name, keys in observed.items()
            if name and len(keys) == 1 and None not in keys
        }

    for _wf_path in crit_by_wf:
        _record_output_matrix_nodes(_wf_path)
    logger.info("workflow YAML: %d read from the checkout, %d fetched from the gh "
                "contents API (default-branch HEAD)",
                workflow_yaml_source.get("checkout", 0),
                workflow_yaml_source.get("api", 0))
    _set_yaml_control_step_names(_wf_docs)
    _overlap_withheld: list[dict[str, Any]] = []
    _opt24_withheld: list[dict[str, Any]] = []
    for _wf_path, _crit in crit_by_wf.items():
        _declared = (_wf_docs.get(_wf_path) or {}).get("jobs")
        if isinstance(_declared, dict):
            _crit["declared_job_keys"] = sorted(str(k) for k in _declared)
    _pr_workflows = _declared_pr_workflows(
        client, repo, set(crit_by_wf) | set(jobs_per_run_by_wf), wf_docs=_wf_docs)
    findings_doc["declared_pr_workflows"] = sorted(_pr_workflows)
    _dropped_non_pr = [n for n in pr_check_p50
                       if not _is_pr_gate_check(n, crit_by_wf, events_by_wf,
                                                _pr_workflows, req_names)]
    if _dropped_non_pr:
        logger.info("critical path: dropped %d push-only / non-PR-gating check(s): %s",
                    len(_dropped_non_pr), _dropped_non_pr[:8])
        pr_check_p50 = {n: v for n, v in pr_check_p50.items()
                        if n not in set(_dropped_non_pr)}
    pr_check_p50, dropped_non_required, spine_required_scoped = _scope_spine_to_required(
        pr_check_p50, required_checks, req_names, crit_by_wf,
        findings_doc.get("workflow_job_graph"),
        bool(sample_diag.get("required_suite_unsatisfiable")),
        status_publishers=findings_doc.get("workflow_status_publishers"))
    if dropped_non_required:
        logger.info("critical path: dropped %d non-required (non-merge-gating) "
                    "check(s): %s", len(dropped_non_required),
                    dropped_non_required[:8])
    if not spine_required_scoped:
        _job_observations = _fallback_job_observations(
            repr_shas, _rep_members, jobs_per_run_by_wf)
        if _job_observations:
            _known_check_names = set(pr_check_p50)
            _missing_candidates = {
                max(_observed, key=lambda name: (_observed[name][0], name))
                for _observed in _job_observations.values() if _observed
            } - _known_check_names
            _fallback_durations: dict[str, list[float]] = {}
            _completed_rows: list[dict[str, float]] = []
            for _sha, _checks in zip(repr_shas, per_sha_checks):
                _row = dict(_checks)
                for _name in _missing_candidates:
                    _observed = (_job_observations.get(_sha) or {}).get(_name)
                    if _observed is None:
                        continue
                    _duration, _started, _completed = _observed
                    _row[_name] = _duration
                    _fallback_durations.setdefault(_name, []).append(_duration)
                    sha_check_intervals.setdefault(_sha, {})[_name] = (
                        _started, _completed)
                _completed_rows.append(_row)
            per_sha_checks = _completed_rows
            for _name, _durations in _fallback_durations.items():
                if _name not in pr_check_p50:
                    pr_check_p50[_name] = round(_percentile(_durations, 50), 1)
                    check_timing_source[_name] = "workflow_jobs"
    pr_check_p50 = _era_scope_enumeration(
        pr_check_p50, repr_shas, per_sha_checks, _rep_ts,
        config_era_facts, _era_check_wf_of)
    _era_stamp_spine_relevance(config_era_facts, _wf_docs, crit_by_wf)
    pr_check_p50, _fileless_check_p50 = _partition_fileless_checks(
        pr_check_p50, check_timing_source, crit_by_wf,
        findings_doc.get("workflow_job_graph"))
    if spine_required_scoped:
        _required_fileless = {
            name: span for name, span in _fileless_check_p50.items() if name in req_names
        }
        if _required_fileless:
            pr_check_p50.update(_required_fileless)
            _fileless_check_p50 = {
                name: span for name, span in _fileless_check_p50.items()
                if name not in _required_fileless
            }
    if _fileless_check_p50:
        logger.info(
            "critical path: excluded %d fileless/managed check(s) from the headline/makespan "
            "basis (PR-lifetime status-gating latency, not CI compute): %s",
            len(_fileless_check_p50), ", ".join(sorted(_fileless_check_p50)[:8]))
    _era_repr_shas, _era_per_sha_checks, _era_sha_intervals, _era_dropped_pr_count = (
        _era_scope_pr_spine_sample(
            repr_shas, per_sha_checks, sha_check_intervals, _rep_ts,
            set(pr_check_p50), [
                fact for fact in config_era_facts
                if events_by_wf.get(str(fact.get("workflow_file") or ""), set())
                & set(_DEVELOPER_EVENTS)
            ], _era_check_wf_of))
    sample_diag["kept"] = len(_era_repr_shas)
    _era_sample_ts = [str(_rep_ts.get(sha) or "") for sha in _era_repr_shas
                      if _rep_ts.get(sha)]
    sample_diag["distinct_days"] = len({ts[:10] for ts in _era_sample_ts})
    sample_diag["span_first"] = min(_era_sample_ts, default="")
    sample_diag["span_last"] = max(_era_sample_ts, default="")
    sample_diag["partial_count"] = sum(
        sha in _partial_sample_shas for sha in _era_repr_shas)
    sample_diag["complete"] = (
        len(_era_repr_shas) >= _REPR_PR_TARGET
        and int(sample_diag.get("distinct_days") or 0) >= _PR_SAMPLE_MIN_DISTINCT_DAYS
        and _elapsed_goal_met(sample_diag["span_first"], sample_diag["span_last"])
        and not _candidate_job_list_cap_hit
        and not sample_diag.get("required_suite_unsatisfiable"))
    if (_era_dropped_pr_count and not sample_diag["complete"]
            and sample_diag.get("stop_reason") not in {
                "job_list_cap", "fetch_failures", "required_checks_unobservable",
                "required_suite_empty"}):
        sample_diag["stop_reason"] = "era_door"
        sample_diag["candidate_era_door"] = True
    _era_check_runs_complete = [
        check_runs_complete_by_sha.get(sha, False) for sha in _era_repr_shas]
    _span_caps = _pole_caps(job_p50_all, job_bimodal_all)
    _job_graph = findings_doc.get("workflow_job_graph")
    _confirmed_gate_checks: frozenset[str] | None = None
    if spine_required_scoped and req_names and _job_graph:
        _confirmed_gate_checks = frozenset(
            name for name in pr_check_p50
            if _pole_is_required_reachable(name, req_names, _job_graph, crit_by_wf))
    _bookkeeping_checks, _protected_short_gates, _short_required_aggregators = (
        _short_pole_exclusion_sets(
            pr_check_p50, _span_caps, _era_sha_intervals, _era_check_wf_of,
            _confirmed_gate_checks, spine_required_scoped, req_names, _job_graph,
            crit_by_wf))
    _short_pole_exclusions = _bookkeeping_checks | _short_required_aggregators
    pr_check_p50 = {
        name: span for name, span in pr_check_p50.items()
        if name not in _short_pole_exclusions
    }
    _gate_per_sha_checks = [
        {name: span for name, span in row.items() if name not in _short_pole_exclusions}
        for row in _era_per_sha_checks
    ]
    _pole_basis = _pole_basis_rows(
        _gate_per_sha_checks, set(pr_check_p50),
        [_era_sha_intervals.get(sha) or {} for sha in _era_repr_shas],
        [sha_check_attempts.get(sha) or {} for sha in _era_repr_shas])
    pr_checks_tuple, check_present, present_n_pr, check_pole_freq = _rank_spine_present_first(
        pr_check_p50, _gate_per_sha_checks, req_names, _confirmed_gate_checks,
        pole_basis=_pole_basis)
    _crown = pr_checks_tuple[0][0] if pr_checks_tuple else None
    _crown_wf = _crown_recovery_wf(
        _crown, triaged_fast_workflows,
        findings_doc.get("workflow_job_graph"), triage_recover_stash)
    if _crown_wf is not None:
        _cr_runs = triage_recover_stash.get(_crown_wf) or []
        _cr_shallow = min(shallow_runs, len(_cr_runs))
        _cr_jpr: list[list[dict[str, Any]]] = []
        _cr_jbe: dict[str, list[list[dict[str, Any]]]] = {}
        _cr_kept, _cr_fail = _gather_run_jobs(client, repo, _cr_runs[:_cr_shallow],
                                              memo=job_memo)
        jobs_fetch_failures += _cr_fail
        _add_cost_spine_fetch_failures(_crown_wf, _cr_fail)
        _cr_nr, _cr_nj = _accumulate_jobs(_cr_kept, _cr_jpr, _cr_jbe)
        runs_sampled += _cr_nr
        jobs_sampled += _cr_nj
        _cr_crit, _cr_crit_runs = _crit_for(_cr_jpr, _cr_jbe)
        if (_cr_crit.get("long_pole_p50") or 0.0) > 0:
            _cr_prev = crit_by_wf.get(_crown_wf)
            crit_by_wf[_crown_wf] = _cr_crit          # tentative — needed for the mapping probe
            _cr_map = _map_check_to_job(
                _crown, crit_by_wf, require_developer_timing=True)
            _cr_jp = None
            if _cr_map is not None:
                _cr_wf2, _cr_job2 = _cr_map
                _cr_jp = (crit_by_wf.get(_cr_wf2, {}).get("job_p50") or {}).get(_cr_job2)
            if _cr_jp is not None:
                jobs_per_run_by_wf[_crown_wf] = _cr_crit_runs
                _prove_output_matrix_heads(_crown_wf, _cr_crit_runs)
                _record_output_matrix_nodes(_crown_wf)
                events_jobs_by_wf[_crown_wf] = _cr_jbe
                triaged_fast_workflows.remove(_crown_wf)
                recovered_workflows.append(_crown_wf)
                pr_check_p50[_crown] = round(_cr_jp, 1)
                check_timing_source[_crown] = "workflow_jobs"
                job_p50_all[_cr_job2] = max(job_p50_all.get(_cr_job2, 0.0), _cr_jp)
                for _bn, _bi in (crit_by_wf.get(_cr_wf2, {}).get(
                        "job_bimodal") or {}).items():
                    job_bimodal_all.setdefault(_bn, _bi)
                if _cr_job2 in job_bimodal_all and _crown not in job_bimodal_all:
                    job_bimodal_all[_crown] = job_bimodal_all[_cr_job2]
                logger.info("triage: recovered headline-crown workflow %r (check %r) so the "
                            "headline pole is drillable rather than dead-ending on a triaged "
                            "fast workflow", _crown_wf, _crown)
            else:
                if _cr_prev is not None:
                    crit_by_wf[_crown_wf] = _cr_prev
                else:
                    crit_by_wf.pop(_crown_wf, None)
                logger.warning("triage: headline-crown recovery fetch for %r produced job timing "
                               "but no developer-scoped timing for crown check %r (recovered runs "
                               "likely all push/schedule); keeping it triaged so the undrillable "
                               "headline stays a flagged dead-end rather than a false recovery",
                               _crown_wf, _crown)
        else:
            logger.warning("triage: headline-crown recovery fetch for %r yielded no job timing; "
                           "keeping it triaged rather than false-recovering with empty data",
                           _crown_wf)
    pr_check_population_complete: list[bool] = []
    pr_check_populations = _segment_pr_populations(
        _gate_per_sha_checks, pr_check_p50, job_p50_all, job_bimodal_all,
        per_sha_check_runs_complete=_era_check_runs_complete,
        population_completeness_out=pr_check_population_complete)
    _check_wf: dict[str, str] = {}
    _jg = findings_doc.get("workflow_job_graph") or {}
    for _n, _ in pr_checks_tuple:
        _m = _map_check_to_job(_n, crit_by_wf, require_developer_timing=True)
        if _m:
            _check_wf[_n] = _m[0]
        elif _jg:
            _node = _check_to_job_node_scanned(_n, _jg)
            if _node is not None:
                _check_wf[_n] = _node[0]
                logger.debug("critical path: check %r mapped to %s via scanned job "
                             "graph (timing mapper missed it — triage-skipped workflow)",
                             _n, _node[0])
            else:
                logger.debug("critical path: check %r left unmapped (no scanned job-graph "
                             "match, or ambiguous across workflows) — renders external", _n)
    _minority_tail_confirmed = {
        _n for _n, _p50 in pr_checks_tuple
        if spine_required_scoped and _pole_is_required_reachable(
            _n, req_names, _jg, crit_by_wf)
    }
    _minority_tail_by_check = _minority_tails_for_checks(
        pr_checks_tuple, crit_by_wf, _minority_tail_confirmed)
    _chain_spine = (set(_confirmed_gate_checks)
                    if _confirmed_gate_checks is not None else set(pr_check_p50))

    def _commit_job_node(workflow: str, job_name: str) -> str | None:
        mapped = _check_to_job_node(job_name, _jg, crit_by_wf)
        return mapped[1] if mapped is not None and mapped[0] == workflow else None

    def _needs_chain(workflow: str, node: str | None) -> set[str]:
        if node is None:
            return set()
        jobs = (_jg or {}).get(workflow) or {}
        parents: dict[str, set[str]] = {}
        children: dict[str, set[str]] = defaultdict(set)
        for key, candidate in jobs.items():
            raw_needs = candidate.get("needs") if isinstance(candidate, dict) else []
            needed = ([raw_needs] if isinstance(raw_needs, str)
                      else (raw_needs or []))
            parents[str(key)] = {str(item) for item in needed}
            for item in needed:
                children[str(item)].add(str(key))
        seen: set[str] = {node}
        for edges in (parents, children):
            reached = {node}
            todo = [node]
            while todo:
                current = todo.pop()
                for adjacent in edges.get(current, set()):
                    if adjacent not in reached:
                        reached.add(adjacent)
                        todo.append(adjacent)
            seen.update(reached)
        return seen

    def _needs_ancestors(workflow: str, node: str) -> set[str]:
        jobs = (_jg or {}).get(workflow) or {}
        reached: set[str] = set()
        todo = [node]
        while todo:
            current = todo.pop()
            candidate = jobs.get(current) or {}
            raw_needs = (candidate.get("needs")
                         if isinstance(candidate, dict) else [])
            needed = [raw_needs] if isinstance(raw_needs, str) else (raw_needs or [])
            for parent in (str(item) for item in needed):
                if parent not in reached:
                    reached.add(parent)
                    todo.append(parent)
        return reached

    def _joint_nodes_coupled(workflow: str, left: str, right: str) -> bool:
        if right in _needs_chain(workflow, left):
            return True
        return bool(_needs_ancestors(workflow, left)
                    & _needs_ancestors(workflow, right))

    _commit_facts: list[dict[str, Any]] = []
    _joint_observations: list[dict[str, Any]] = []
    _joint_population_complete = bool(
        _confirmed_gate_checks is not None
        and len(_confirmed_gate_checks) >= 2
        and set(req_names).issubset(_confirmed_gate_checks))
    _commit_shas: list[str] = []
    _commit_checks_by_sha: dict[str, dict[str, float]] = {}
    _commit_dropped_workflows: dict[str, set[str]] = {}
    _era_facts = [fact for fact in config_era_facts
                  if fact.get("workflow_file")
                  and fact.get("rule") != "runner_label_change"]
    for _rep in _era_repr_shas:
        for _sha in _rep_members.get(_rep, [_rep]):
            _ts = str((sha_meta.get(_sha) or {}).get("ts") or "")
            _dropped_wfs = {
                str(fact["workflow_file"]) for fact in _era_facts
                if _era_pr_side(_ts, fact, _sha) == "dropped"
            }
            _checks = {
                str(row.get("name") or "?"): float(duration)
                for row in (_member_check_runs.get(_sha) or [])
                if (duration := _duration_s(row.get("started_at"),
                                            row.get("completed_at"))) is not None
                and duration > 0
                and _era_check_wf_of(str(row.get("name") or "?")) not in _dropped_wfs
            }
            if _dropped_wfs and not any(name in _chain_spine for name in _checks):
                continue
            _commit_shas.append(_sha)
            _commit_checks_by_sha[_sha] = _checks
            _commit_dropped_workflows[_sha] = _dropped_wfs
    _commit_jobs_by_run: dict[tuple[str, str], list[dict[str, Any]]] = {}
    _optional_pr_jobs = {
        match for check in dropped_non_required
        if (match := _map_check_to_job(check, crit_by_wf, require_developer_timing=True))
        is not None
    }
    for _wf, _job_runs in jobs_per_run_by_wf.items():
        for _job_run in _job_runs:
            if not _job_run:
                continue
            _rid = str(_job_run[0].get("_run_id") or "")
            if _rid:
                _commit_jobs_by_run[(_wf, _rid)] = _job_run

    _commit_sha_set = set(_commit_shas)
    _candidate_run_wf: dict[str, str] = {}
    _candidate_commit_runs: list[dict[str, Any]] = []
    for _wf, _runs in _candidate_runs_by_wf.items():
        for _run in _runs:
            _rid = str(_run.get("id") or "")
            _sha = str(_run.get("head_sha") or "")
            if (not _rid or _sha not in _commit_sha_set
                    or (_wf, _rid) in _commit_jobs_by_run):
                continue
            if min_sample_days is not None and not job_memo.contains(
                    _fetch_run_jobs, repo, _run.get("id")):
                continue
            _candidate_run_wf[_rid] = _wf
            _candidate_commit_runs.append(_run)
    if _candidate_commit_runs:
        _candidate_kept, _candidate_job_failures = _gather_run_jobs(
            client, repo, _candidate_commit_runs, keep_empty=True, memo=job_memo)
        for _run, _jobs in _candidate_kept:
            _rid = str(_run.get("id") or "")
            _commit_jobs_by_run[(_candidate_run_wf.get(_rid, ""), _rid)] = list(_jobs)
        if _candidate_job_failures:
            logger.warning(
                "PR sample fill: %d selected deeper-page run job fetch(es) failed; "
                "their commit-wall facts remain partial", _candidate_job_failures)

    def _commit_wall_fact(_sha: str, _event: str,
                          _run_rows: list[tuple[str, dict[str, Any]]],
                          _jobs_by_run: dict[tuple[str, str], list[dict[str, Any]]],
                          _expected_workflows: set[str]) -> dict[str, Any]:
        nonlocal _joint_population_complete
        _missing: set[str] = _expected_workflows - {_wf for _wf, _run in _run_rows}
        _rerun_workflows = sorted({
            _wf for _wf, _run in _run_rows
            if isinstance(_run.get("run_attempt"), int)
            and int(_run["run_attempt"]) > 1
        })
        _created: list[float] = []
        _created_iso: dict[float, str] = {}
        _job_rows: list[dict[str, Any]] = []
        _job_intervals: list[dict[str, str]] = []
        for _wf, _run in _run_rows:
            _created_dt = _parse_dt(str(_run.get("created_at") or ""))
            if _created_dt is not None:
                _created.append(_created_dt.timestamp())
                _created_iso.setdefault(_created_dt.timestamp(),
                                        str(_run.get("created_at") or ""))
            _rid = str(_run.get("id") or "")
            _run_jobs = _jobs_by_run.get((_wf, _rid))
            if not _run_jobs:
                _missing.add(_wf)
                continue
            _prove_output_matrix_heads(_wf, [_run_jobs])
            _run_matrix_matches = _output_matrix_matches(
                _wf_docs.get(_wf, {}), _run_jobs, _OUTPUT_MATRIX_CURRENT_HEADS.get(_wf))
            _completed_here = False
            for _job in _run_jobs:
                _started_dt = _parse_dt(str(_job.get("started_at") or ""))
                _completed_dt = _parse_dt(str(_job.get("completed_at") or ""))
                if _started_dt is None or _completed_dt is None:
                    continue
                _duration = _completed_dt.timestamp() - _started_dt.timestamp()
                if _duration < 0:
                    continue
                _completed_here = True
                _runner_label = _job_runner_label(_job)
                _labels = [str(value) for value in _job.get("labels") or []]
                _steps = [{
                    "name": str(_step.get("name") or ""),
                    "started_at": _step.get("started_at"),
                    "completed_at": _step.get("completed_at"),
                } for _step in _job.get("steps") or []
                    if isinstance(_step, dict) and _step.get("name")]
                _job_intervals.append({
                    "id": _job.get("id"),
                    "name": str(_job.get("name") or ""),
                    "workflow_file": _wf,
                    "duration_s": round(_duration, 3),
                    "created_at": str(_job.get("created_at")
                                      or _run.get("created_at") or ""),
                    "started_at": str(_job.get("started_at") or ""),
                    "completed_at": str(_job.get("completed_at") or ""),
                    "runner_label": _runner_label,
                    **({"github_hosted": True} if hosted_job(_job) else {}),
                    "runner_class": ("self-hosted" if "self-hosted" in _labels
                                     else "github-hosted"),
                    "runner_image": "",
                    "steps": _steps,
                    "workload_identity": [
                        f"{_wf}/{str(_job.get('name') or '')}/{step['name']}"
                        for step in _steps],
                })
                _node = _commit_job_node(_wf, str(_job.get("name") or ""))
                _dynamic_match = _run_matrix_matches.get(id(_job))
                if (_dynamic_match is not None
                        and (_jg.get(_wf) or {}).get(_dynamic_match[0], {}).get(
                            "output_named_matrix")):
                    _node = _dynamic_match[0]
                elif (_jg.get(_wf) or {}).get(_node, {}).get("output_named_matrix"):
                    _node = None  # a population match cannot prove this run's edge
                _job_rows.append({
                    "name": str(_job.get("name") or ""),
                    "workflow_file": _wf,
                    "duration_s": round(_duration, 3),
                    "started_ts": _started_dt.timestamp(),
                    "completed_ts": _completed_dt.timestamp(),
                    "node": _node,
                    "run_id": str(_job.get("_run_id") or ""),
                    "run_attempt": _job.get("_run_attempt"),
                    "runner": _job_runner_label(_job),
                })
            if not _completed_here:
                _missing.add(_wf)

        if (_optional_pr_jobs and _event in _DEVELOPER_EVENTS
                and len(req_names) >= 2 and _chain_spine == req_names):
            _required_finish = max(
                (row["completed_ts"] for row in _job_rows if row["name"] in req_names),
                default=None)
            _late_optional = {
                (row["workflow_file"], row["name"]) for row in _job_rows
                if _required_finish is not None and row["completed_ts"] > _required_finish
                and (row["workflow_file"], row["name"]) in _optional_pr_jobs
            }
            _job_rows = [row for row in _job_rows
                         if (row["workflow_file"], row["name"]) not in _late_optional]
            _job_intervals = [
                row for row in _job_intervals
                if (row["workflow_file"], row["name"]) not in _late_optional]
        _job_rows.sort(key=lambda row: (-float(row["duration_s"]),
                                        str(row["workflow_file"]), str(row["name"])))
        _slowest = _job_rows[0] if _job_rows else None
        _excluded = (_needs_chain(str(_slowest["workflow_file"]), _slowest.get("node"))
                     if _slowest else set())

        def _outside_slowest_chain(row: dict[str, Any]) -> bool:
            if _slowest is None or row["workflow_file"] != _slowest["workflow_file"]:
                return True
            if row.get("node") not in _excluded:
                return True
            node = row.get("node")
            spec = ((_jg or {}).get(str(row["workflow_file"])) or {}).get(node) or {}
            return bool(node == _slowest.get("node")
                        and row.get("name") != _slowest.get("name")
                        and isinstance(spec, dict) and spec.get("matrix"))

        _next = next((row for row in _job_rows[1:]
                      if _outside_slowest_chain(row)), None) if _slowest else None
        _observed = observed_commit_wall_s(
            _job_intervals,
            cohort_created_at=list(_created_iso.values()),
        )
        _chain_rows = ([row for row in _job_rows
                        if _slowest is not None
                        and row["workflow_file"] == _slowest["workflow_file"]
                        and row.get("node") in _excluded
                        and not _outside_slowest_chain(row)
                        and (row.get("node") != _slowest.get("node")
                             or row.get("name") == _slowest.get("name"))]
                       if _slowest is not None and _slowest.get("node") is not None
                       else [])
        _chain_span = (round(max(float(row["completed_ts"]) for row in _chain_rows)
                             - min(float(row["started_ts"]) for row in _chain_rows), 3)
                       if len(_chain_rows) > 1 else None)
        if _chain_span is not None and _slowest is not None:
            _chain_span = max(_chain_span, float(_slowest["duration_s"]))

        def _job_projection_inputs(_target: dict[str, Any]) -> dict[str, Any]:
            _target_wf = str(_target["workflow_file"])
            _target_node = _target.get("node")
            _target_chain = (_needs_chain(_target_wf, _target_node)
                             if _target_node is not None else set())

            def _outside_target_chain(_row: dict[str, Any]) -> bool:
                if _row is _target:
                    return False
                if _row["workflow_file"] != _target_wf:
                    return True
                if _row.get("node") not in _target_chain:
                    return True
                _node = _row.get("node")
                _spec = ((_jg or {}).get(_target_wf) or {}).get(_node) or {}
                return bool(
                    _node == _target_node
                    and _row.get("name") != _target.get("name")
                    and isinstance(_spec, dict) and _spec.get("matrix"))

            _runner_up = next(
                (_row for _row in _job_rows if _outside_target_chain(_row)), None)
            _target_chain_rows = (
                [_row for _row in _job_rows
                 if _row["workflow_file"] == _target_wf
                 and _row.get("node") in _target_chain
                 and not _outside_target_chain(_row)
                 and (_row.get("node") != _target_node
                      or _row.get("name") == _target.get("name"))]
                if _target_node is not None else [])
            _target_chain_span = (
                round(max(float(_row["completed_ts"]) for _row in _target_chain_rows)
                      - min(float(_row["started_ts"]) for _row in _target_chain_rows), 3)
                if len(_target_chain_rows) > 1 else None)
            if _target_chain_span is not None:
                _target_chain_span = max(
                    _target_chain_span, float(_target["duration_s"]))
            return {
                "name": _target["name"],
                "node": _target.get("node"),
                "workflow_file": _target_wf,
                "duration_s": _target["duration_s"],
                "next_longest_s": (float(_runner_up["duration_s"])
                                   if _runner_up is not None else 0.0),
                "chain_span_s": (_target_chain_span
                                 if _target_chain_span is not None
                                 else float(_target["duration_s"])),
            }

        _job_projections = [_job_projection_inputs(_row) for _row in _job_rows]
        _partial = bool(_missing or _rerun_workflows or not _run_rows
                        or _observed is None)

        _joint_nodes: dict[str, tuple[str, str]] = {}
        _commit_checks = _commit_checks_by_sha.get(_sha) or {}
        if _joint_population_complete and not _partial:
            for _check in sorted(_chain_spine):
                if _check not in _commit_checks:
                    _joint_nodes = {}
                    break
                _mapped = _map_check_to_job(_check, crit_by_wf,
                                            require_developer_timing=True)
                if _mapped is None:
                    _joint_nodes = {}
                    break
                _mapped_wf, _mapped_job = _mapped
                _mapped_node = _commit_job_node(_mapped_wf, _mapped_job)
                if _mapped_node is None:
                    _joint_nodes = {}
                    break
                _mapped_spec = (((_jg or {}).get(_mapped_wf) or {}).get(
                    _mapped_node) or {})
                if isinstance(_mapped_spec, dict) and _mapped_spec.get("matrix"):
                    _joint_nodes = {}
                    break
                _joint_nodes[_check] = (_mapped_wf, _mapped_node)
        if (_joint_population_complete
                and len(_joint_nodes) == len(_chain_spine)):
            _joint_observation = _joint_gating_observation(
                _sha, _joint_nodes, _job_rows, _joint_nodes_coupled)
            if _joint_observation is not None:
                _joint_observations.append(_joint_observation)
            else:
                _joint_population_complete = False
        elif _joint_population_complete:
            _joint_population_complete = False

        _fact: dict[str, Any] = {
            "sha": _sha,
            "event": _event,
            "partial": _partial,
            "missing_workflows": sorted(_missing),
            "rerun_workflows": _rerun_workflows,
            **({"created_at": _created_iso[min(_created)]} if _created else {}),
            "jobs": _job_intervals,
            "job_projections": _job_projections,
            "wall_s": None if _partial else _observed,
            **({"observed_wall_s": _observed} if _observed is not None else {}),
            **({"slowest_job": {k: _slowest[k] for k in
                                ("name", "workflow_file", "duration_s")}}
               if _slowest else {}),
            **({"next_longest_job": {k: _next[k] for k in
                                     ("name", "workflow_file", "duration_s")}}
               if _next else {}),
            **({"slowest_chain_span_s": _chain_span}
               if _chain_span is not None else {}),
        }
        if not _partial and _slowest is not None:
            _next_s = float(_next["duration_s"]) if _next else 0.0
            _projection = project_commit_wall(
                float(_observed), float(_slowest["duration_s"]), _next_s, 4.0,
                **({"chain_s": _chain_span, "pole_s": float(_slowest["duration_s"]),
                    "runner_up_s": _next_s} if _chain_span is not None else {}))
            _fact["projection_4x"] = {
                "job_speedup": 4.0,
                "projected_s": _projection.projected_s,
                "multiple": _projection.multiple,
            }
        return _fact

    for _sha in _commit_shas:
        _event = str((sha_meta.get(_sha) or {}).get("event") or "")
        _run_rows: list[tuple[str, dict[str, Any]]] = []
        for _wf in sorted(set(sampled_runs_by_wf) | set(all_status_runs_by_wf)
                          | set(_candidate_runs_by_wf)):
            if _wf in _commit_dropped_workflows.get(_sha, set()):
                continue
            _runs_by_id: dict[str, dict[str, Any]] = {}
            for _run in [*(all_status_runs_by_wf.get(_wf) or []),
                         *(sampled_runs_by_wf.get(_wf) or []),
                         *(_candidate_runs_by_wf.get(_wf) or [])]:
                _runs_by_id[str(_run.get("id") or id(_run))] = _run
            _runs = [
                _run for _run in _runs_by_id.values()
                if (str(_run.get("head_sha") or "") == _sha
                    and str(_run.get("event") or "") == _event)
            ]
            if _runs:
                _run_rows.append((_wf, max(
                    _runs, key=lambda r: (str(r.get("created_at") or ""),
                                          str(r.get("id") or "")))))

        _expected_workflows: set[str] = set()
        for _check_name in (_commit_checks_by_sha.get(_sha) or {}):
            _mapped = _check_to_job_node(_check_name, _jg, crit_by_wf)
            if _mapped is not None:
                _expected_workflows.add(_mapped[0])
        _commit_facts.append(_commit_wall_fact(
            _sha, _event, _run_rows, _commit_jobs_by_run, _expected_workflows))

    def _projection_population(facts: list[dict[str, Any]]) -> dict[str, Any]:
        complete = [
            fact for fact in facts
            if fact.get("partial") is not True
            and isinstance(fact.get("wall_s"), (int, float))
            and not isinstance(fact.get("wall_s"), bool)
            and float(fact["wall_s"]) > 0
        ]
        if not complete:
            return {"median_projection_multiple": None, "worst_commit": None}
        p50 = _percentile([float(fact["wall_s"]) for fact in complete], 50)
        typical = min(
            complete, key=lambda fact: abs(float(fact["wall_s"]) - p50))
        target = typical.get("slowest_job") or {}
        target_workflow = str(target.get("workflow_file") or "")
        target_name = str(target.get("name") or "")
        multiples: list[float] = []
        for fact in complete:
            wall = float(fact["wall_s"])
            target_row = next((
                row for row in fact.get("job_projections") or []
                if isinstance(row, dict)
                and str(row.get("workflow_file") or "") == target_workflow
                and str(row.get("name") or "") == target_name
            ), None)
            if target_row is None:
                fact_slowest = fact.get("slowest_job") or {}
                if (str(fact_slowest.get("workflow_file") or "") == target_workflow
                        and str(fact_slowest.get("name") or "") == target_name):
                    target_row = {
                        "duration_s": fact_slowest.get("duration_s"),
                        "next_longest_s": (fact.get("next_longest_job") or {}).get(
                            "duration_s", 0.0),
                        "chain_span_s": fact.get("slowest_chain_span_s"),
                    }
            if target_row is None:
                multiples.append(1.0)
                continue
            duration = float(target_row.get("duration_s") or 0.0)
            next_longest = float(target_row.get("next_longest_s") or 0.0)
            chain = float(target_row.get("chain_span_s") or duration)
            if duration <= 0:
                multiples.append(1.0)
                continue
            projection = project_commit_wall(
                wall, duration, next_longest, 4.0,
                **({"chain_s": chain, "pole_s": duration,
                    "runner_up_s": next_longest}
                   if chain > duration else {}))
            if isinstance(projection.multiple, (int, float)):
                multiples.append(float(projection.multiple))
        worst = max(complete, key=lambda fact: float(fact["wall_s"]))
        return {
            "median_projection_multiple": (
                round(_percentile(multiples, 50), 3) if multiples else None),
            "worst_commit": {
                "sha": worst.get("sha"),
                "wall_s": worst.get("wall_s"),
                "workflow_file": (worst.get("slowest_job") or {}).get(
                    "workflow_file"),
            },
        }

    _complete_walls = [float(f["wall_s"]) for f in _commit_facts
                       if isinstance(f.get("wall_s"), (int, float))]
    _complete_population_representative = bool(
        _complete_walls
        and len(_complete_walls) * 2 >= len(_commit_facts)
    )
    _commit_wall_clock = {
        "p50_s": (round(_percentile(_complete_walls, 50), 3)
                  if _complete_population_representative else None),
        "p90_s": (round(_percentile(_complete_walls, 90), 3)
                  if _complete_population_representative else None),
        "representative": _complete_population_representative,
        "complete_commit_count": len(_complete_walls),
        "sampled_commit_count": len(_commit_facts),
        "facts": _commit_facts,
        **(_projection_population(_commit_facts)
           if _complete_population_representative
           else {"median_projection_multiple": None, "worst_commit": None}),
    }
    _joint_runner_bases = {
        tuple(sorted((observation.get("check_runners") or {}).items()))
        for observation in _joint_observations
    }
    if (_joint_population_complete and _joint_observations
            and len(_joint_observations) == len(_commit_facts)
            and len(_joint_runner_bases) == 1):
        findings_doc[joint.JOINT_SCENARIO_INPUTS_KEY] = {
            "contract_version": joint.SCENARIO_CONTRACT_VERSION,
            "topology": joint.SUPPORTED_TOPOLOGY,
            "basis": "job_started_at_to_completed_at",
            "check_names": sorted(_chain_spine),
            "observations": _joint_observations,
            "effects": [],
        }
    _required_finish_rows: list[dict[str, float]] = []
    _ladder = None
    if spine_required_scoped and req_names <= set(pr_check_p50):
        for row in _pole_basis_rows(
                _era_per_sha_checks, set(req_names) | set(dropped_non_required),
                [_era_sha_intervals.get(sha) or {} for sha in _era_repr_shas],
                [sha_check_attempts.get(sha) or {} for sha in _era_repr_shas]):
            starts = row["offsets_s"]
            retried = row.get("retried", {})
            if not req_names <= starts.keys() or req_names.intersection(retried):
                continue
            origin = min(starts[check] for check in req_names)
            _required_finish_rows.append({
                check: round(span + starts[check] - origin, 1)
                for check, span in row["spans_s"].items()
                if check in starts and check not in retried
            })
        _ladder = joint.required_finish_ladder(
            _required_finish_rows, set(req_names), set(dropped_non_required))
    _push_lane = findings_doc.get("default_branch_push_lane") or {}
    _push_jobs_by_run: dict[tuple[str, str], list[dict[str, Any]]] = {}
    if _push_shas and _push_lane.get("status") == "complete":
        _push_rows_by_sha = {
            _sha: [(_push_run_wf.get(str(_run.get("id") or id(_run)), ""), _run)
                   for _run in _push_runs_by_sha[_sha]]
            for _sha in _push_shas
        }
        _push_to_fetch = [
            _run for _sha in _push_shas for _wf, _run in _push_rows_by_sha[_sha]
            if (_wf, str(_run.get("id") or "")) not in _commit_jobs_by_run
        ]
        _push_kept, _push_failures = _gather_run_jobs(
            client, repo, _push_to_fetch, keep_empty=True, memo=job_memo)
        _push_jobs_by_run = dict(_commit_jobs_by_run)
        for _run, _jobs in _push_kept:
            _rid = str(_run.get("id") or "")
            _push_jobs_by_run[(_push_run_wf.get(_rid, ""), _rid)] = list(_jobs)
        _push_facts = [
            _commit_wall_fact(_sha, "push", _push_rows_by_sha[_sha], _push_jobs_by_run,
                              {_wf for _wf, _run in _push_rows_by_sha[_sha]})
            for _sha in _push_shas
        ]
        _push_walls = [float(f["wall_s"]) for f in _push_facts
                       if isinstance(f.get("wall_s"), (int, float))
                       and not isinstance(f.get("wall_s"), bool)
                       and float(f["wall_s"]) > 0]
        _push_lane.update({
            "job_fetch_count": len(_push_to_fetch),
            "job_fetch_failures": int(_push_failures),
            "log_fetch_count": 0,
            "p50_s": (round(_percentile(_push_walls, 50), 3)
                      if _push_walls else None),
            "p90_s": (round(_percentile(_push_walls, 90), 3)
                      if _push_walls else None),
            "facts": _push_facts,
        })
        _complete_push_facts = [
            fact for fact in _push_facts
            if fact.get("partial") is not True
            and isinstance(fact.get("wall_s"), (int, float))
            and float(fact["wall_s"]) > 0
        ]
        if _complete_push_facts:
            _push_p50 = float(_push_lane.get("p50_s") or 0.0)
            _typical_push = min(
                _complete_push_facts,
                key=lambda fact: abs(float(fact["wall_s"]) - _push_p50))
            _push_lane.update(_projection_population(_complete_push_facts))

            _slowest_push = _typical_push.get("slowest_job") or {}
            _push_job_name = str(_slowest_push.get("name") or "")
            _push_workflow = str(_slowest_push.get("workflow_file") or "")
            _push_sha = str(_typical_push.get("sha") or "")
            _push_repr_job: dict[str, Any] | None = None
            for _wf, _run in _push_rows_by_sha.get(_push_sha, []):
                if _wf != _push_workflow:
                    continue
                _run_jobs = _push_jobs_by_run.get((_wf, str(_run.get("id") or "")), [])
                _push_repr_job = next(
                    (job for job in _run_jobs
                     if str(job.get("name") or "") == _push_job_name), None)
                if _push_repr_job is not None:
                    break
            if _push_repr_job is not None:
                import blocking_path as bp
                _push_lane["log_fetch_count"] = 1 if _job_has_log(_push_repr_job) else 0
                _push_log = _fetch_job_log(client, repo, _push_repr_job)
                _push_duration = _job_duration_s(_push_repr_job) or 0.0
                _push_timeline = _step_timeline(
                    _push_repr_job, _push_job_name, round(_push_duration, 1))
                _timed_push_steps = [
                    step for step in (_push_timeline.get("steps") or [])
                    if isinstance(step, dict)
                    and isinstance(step.get("dur_s"), (int, float))
                ]
                _push_dominant_step = (
                    max(_timed_push_steps, key=lambda step: float(step["dur_s"])).get(
                        "name")
                    if _timed_push_steps else None)
                _push_run_keys = {
                    (_wf, str(_run.get("id") or ""))
                    for _sha in _push_shas
                    for _wf, _run in _push_rows_by_sha.get(_sha, [])
                }
                _push_instances = [
                    job for (_wf, _rid), jobs in _push_jobs_by_run.items()
                    if _wf == _push_workflow and (_wf, _rid) in _push_run_keys
                    for job in jobs
                    if str(job.get("name") or "") == _push_job_name
                ]
                _push_decomp = _decompose_job_steps(_push_instances)
                _push_leaf = bp._parse_log(
                    _push_log or "", findings_doc.get("test_runner_isolation"),
                    dominant_category=str((_push_decomp or {}).get(
                        "dominant_category") or ""))
                _leaf_fix_key = str((_push_leaf or {}).get("fix_key") or "")
                _leaf_pattern = {
                    "cache-effective-path-mismatch": "OPT101",
                    "dependency-cache": "OPT96",
                    "turbo-remote-cache": "OPT3",
                    "turbo-partial-cache": "OPT3",
                    "buildx-no-cache": "OPT4",
                    "eslint-no-cache": "OPT9",
                    "playwright-parallel": "OPT24",
                    "pytest-no-xdist": "OPT24",
                    "per-invocation-startup": "OPT85",
                    "per-item-build-startup": "OPT85",
                    "per-item-scan-startup": "OPT85",
                    "per-case-worker-pool-startup": "OPT85",
                    "test-isolated-serial": "OPT24",
                    "test-loop-serial": "OPT24",
                    "vendored-lib-build": "OPT86",
                    "emulated-image-compile": "OPT102",
                    "cargo-test-shard": "OPT24",
                    "android-emulator-shard": "OPT24",
                    "gradle-test-parallelism": "OPT88",
                }.get(_leaf_fix_key)
                _push_job_aliases = {
                    _push_job_name, _matrix_base_name(_push_job_name),
                }
                for _job_id, _job_info in (_jg.get(_push_workflow) or {}).items():
                    _declared_name = str(_job_info.get("name") or _job_id)
                    if (_declared_name == _push_job_name
                            or (not _name_template_is_degenerate(_declared_name)
                                and _name_template_regex(_declared_name).fullmatch(
                                    _push_job_name))
                            or _static_matrix_leg_match(
                                _declared_name, bool(_job_info.get("matrix")),
                                _push_job_name)):
                        _push_job_aliases.update({_job_id, _declared_name})

                def _push_job_matches(affected: Any) -> bool:
                    affected_name = str(affected or "")
                    return bool(
                        affected_name
                        and (affected_name in _push_job_aliases
                             or _matrix_base_name(affected_name)
                             in {_matrix_base_name(alias)
                                 for alias in _push_job_aliases}))

                _base_push_findings = [
                    finding for finding in findings
                    if finding.get("pattern") == _leaf_pattern
                    and str(finding.get("workflow_file") or "") == _push_workflow
                    and (_leaf_fix_key != "eslint-no-cache"
                         or str(finding.get("opt9_tool") or "").lower() == "eslint")
                    and any(_push_job_matches(job)
                            for job in (finding.get("affected_jobs") or []))
                ]
                _projection = _typical_push.get("projection_4x") or {}
                _projected_s = float(_projection.get("projected_s") or 0.0)
                _potential_s = max(
                    float(_typical_push.get("wall_s") or 0.0) - _projected_s, 0.0)
                _leaf_magnitude = (_push_leaf or {}).get("magnitude") or {}
                _leaf_uncredited = (_push_leaf or {}).get("uncredited") is True
                if _leaf_uncredited:
                    _cause_ceiling_s = 0.0
                elif (isinstance(_leaf_magnitude.get("value"), (int, float))
                      and str(_leaf_magnitude.get("unit") or "") == "s"):
                    _cause_ceiling_s = float(_leaf_magnitude["value"])
                else:
                    _cause_ceiling_s = _potential_s
                _rare_push = _push_lane.get("rare") is True
                _projection_stamp = {
                    "job_speedup": float(_projection.get("job_speedup") or 0.0),
                    "projected_s": round(_projected_s, 3),
                    "multiple": round(float(_projection.get("multiple") or 0.0), 3),
                    "potential_s": round(_potential_s, 3),
                    "cause_ceiling_s": round(_cause_ceiling_s, 3),
                    "credited_s": (0.0 if _rare_push or _leaf_uncredited else
                                   round(min(_potential_s, _cause_ceiling_s), 3)),
                    "next_longest_s": round(float(
                        (_typical_push.get("next_longest_job") or {}).get(
                            "duration_s") or 0.0), 3),
                }
                _recipe = bp._fix_meta_for_leaf(_push_leaf) or {}
                _measured_cause = str((_push_leaf or {}).get("unit_label") or "")
                _evidence_lines = [
                    str(line) for line in ((_push_leaf or {}).get("evidence") or [])[:4]
                ]
                _push_prompt = (
                    (f"{int(_push_lane.get('pushes_30d') or 0)} pushes to the default "
                     "branch in the last 30 days; this rare lane is uncredited.\n"
                     if _rare_push else "")
                    + "ci-speedup measured the pattern below but does NOT prescribe the "
                      "fix - investigate it in the repository and apply a safe change.\n"
                    + (f"Catalog route: {_leaf_pattern or _leaf_fix_key}.\n"
                       if _leaf_fix_key else
                       "No catalog pattern matched the representative job log.\n"
                       if _push_log else
                       "The representative job log was unavailable, so catalog routing "
                       "could not run.\n")
                    + f"Where: {_push_workflow} ({_push_job_name}).\n"
                    + (f"Measured cause: {_measured_cause}.\n" if _measured_cause else "")
                    + ("Measured evidence:\n- " + "\n- ".join(_evidence_lines) + "\n"
                       if _evidence_lines else "")
                    + (f"Constraints: {_recipe.get('constraints')}\n"
                       if _recipe.get("constraints") else "")
                    + (f"Read first:\n- " + "\n- ".join(
                        str(doc) for doc in (_recipe.get("docs") or [])) + "\n"
                       if _recipe.get("docs") else "")
                    + (f"Deliver and verify: {_recipe.get('deliver')}\n"
                       if _recipe.get("deliver") else "")
                    + "This changes the wait after merge, not the merge gate. Preserve "
                      "the job's outputs and verification, apply the catalog guardrails, "
                      "and re-measure the full default-branch push.\n"
                    + "\n".join(bp._NO_WEAKENING_LINES)
                    + "\n"
                    + "\n".join(bp._VERIFICATION_BAR_LINES)
                )
                _push_lane["drill"] = {
                    "sha": _push_sha,
                    "workflow_file": _push_workflow,
                    "job": _push_job_name,
                    "job_id": _push_repr_job.get("id"),
                    "duration_s": round(_push_duration, 1),
                    "timeline": _push_timeline,
                    "dominant_step": _push_dominant_step,
                    "dominant_category": (_push_decomp or {}).get("dominant_category"),
                    "leaf": _push_leaf,
                    "catalog_status": ("matched" if _leaf_fix_key else
                                       "no_pattern" if _push_log else "log_unavailable"),
                    "pattern": _leaf_pattern,
                    "catalog_route": _leaf_pattern or _leaf_fix_key or None,
                    "finding_ids": [],
                    "projection": _projection_stamp,
                    "agent_prompt": _push_prompt,
                }
                _push_findings: list[dict[str, Any]] = []
                for _base_finding in _base_push_findings:
                    _lanes = {
                        str(lane) for lane in (_base_finding.get("workflow_lanes") or [])
                    }
                    _push_scopes = {
                        str(scope) for scope in (
                            _base_finding.get("workflow_push_scopes") or [])
                    }
                    if (_lanes & {"pull_request", "pull_request_target", "merge_group"}
                            or _push_scopes != {"default_branch_only"}):
                        _push_finding = copy.deepcopy(_base_finding)
                        _push_finding["id"] = f"{_base_finding.get('id', 'finding')}-push"
                        findings.append(_push_finding)
                    else:
                        _push_finding = _base_finding
                    _push_finding.update({
                        "lane": "push",
                        "push_lane_projection": _projection_stamp,
                        "agent_prompt": _push_prompt,
                    })
                    _push_findings.append(_push_finding)
                _push_lane["drill"]["finding_ids"] = [
                    finding.get("id") for finding in _push_findings if finding.get("id")
                ]
                _push_lane["drill"]["finding_id"] = (
                    _push_lane["drill"]["finding_ids"][0]
                    if _push_lane["drill"]["finding_ids"] else None)
    _opt107_jobs_by_run = dict(_push_jobs_by_run)
    if (_push_shas and _push_lane.get("status") == "frequency_incomplete"):
        _opt107_rows = list(_push_run_rows)
        _prefetch_json(client, [
            _run_jobs_endpoint(repo, run.get("id"))
            for run in _opt107_rows
            if not job_memo.contains(_fetch_run_jobs, repo, run.get("id"))
        ])
        _opt107_kept, _opt107_failures = _gather_run_jobs(
            client, repo, _opt107_rows, keep_empty=True, memo=job_memo)
        jobs_fetch_failures += _opt107_failures
        for _run, _jobs in _opt107_kept:
            _rid = str(_run.get("id") or "")
            _opt107_jobs_by_run[(_push_run_wf.get(_rid, ""), _rid)] = list(_jobs)
        _push_lane["opt107_job_fetch_count"] = len(_opt107_rows)
        _push_lane["opt107_job_fetch_failures"] = int(_opt107_failures)
    _output_nodes_by_sha = {
        fact["sha"]: {
            (row["workflow_file"], row["name"]): row["node"]
            for row in fact["job_projections"]
            if (_jg.get(row["workflow_file"]) or {}).get(row["node"], {}).get(
                "output_named_matrix")
        }
        for fact in _commit_facts
    }
    _chain_facts = _stamp_chain_facts(
        _era_repr_shas, _era_per_sha_checks, _chain_spine, _span_caps, _jg,
        crit_by_wf, _era_sha_intervals, output_nodes_by_sha=_output_nodes_by_sha)
    _chain_summary_val = _chain_summary(_chain_facts)
    _opt21_workflows = {
        str(f.get("workflow_file") or "") for f in findings
        if f.get("pattern") == "OPT21" and f.get("workflow_file")
    }
    def _opt21_kept_era(wf: str, run: dict[str, Any]) -> bool:
        era = next((row for row in config_era_facts
                    if str(row.get("workflow_file") or "") == wf), None)
        if not isinstance(era, dict):
            return True
        kept = str(era.get("kept_era") or "")
        by_sha = era.get("content_era_by_sha")
        sha = str(run.get("head_sha") or "")
        if isinstance(by_sha, dict) and sha in by_sha:
            return str(by_sha.get(sha) or "") == kept
        boundary = str(era.get("boundary") or "")
        created = str(run.get("created_at") or "")
        if boundary and created:
            return ("post" if created >= boundary else "pre") == kept
        return False

    _opt21_outcome_runs = {
        wf: [
            run for run in (all_status_runs_by_wf.get(wf)
                            or sampled_runs_by_wf.get(wf) or [])
            if str(run.get("event") or "") in _DEVELOPER_EVENTS
            and str(run.get("conclusion") or "")
            in {"success", "failure", "timed_out"}
            and _opt21_kept_era(wf, run)
        ][:max_runs]
        for wf in _opt21_workflows
    }
    _prefetch_json(client, [
        _run_jobs_endpoint(repo, run.get("id"))
        for runs in _opt21_outcome_runs.values() for run in runs
        if not job_memo.contains(_fetch_run_jobs, repo, run.get("id"))])
    _opt21_outcome_jobs: dict[str, list[list[dict[str, Any]]]] = {}
    for _wf in sorted(_opt21_workflows):
        _outcome_kept, _outcome_fetches = _gather_run_jobs(
            client, repo, _opt21_outcome_runs.get(_wf) or [], memo=job_memo,
            keep_empty=True)
        jobs_fetch_failures += _outcome_fetches
        _add_cost_spine_fetch_failures(_wf, _outcome_fetches)
        _opt21_outcome_jobs[_wf] = [jobs for _run, jobs in _outcome_kept]
    _cite_chain_in_opt21_evidence(
        findings, _chain_summary_val, _jg, crit_by_wf, _opt21_outcome_jobs)
    _cs_modal = [str(m) for m in ((_chain_summary_val or {}).get("modal_chain") or [])]
    _chain_ctx_members = frozenset(_cs_modal) if len(_cs_modal) >= 2 else frozenset()
    _chain_ctx_p50 = (float((_chain_summary_val or {}).get("chain_p50_s") or 0.0)
                      if _chain_ctx_members else 0.0)
    _chain_ctx_win = (float((_chain_summary_val or {}).get("chain_win_p50_s") or 0.0)
                      if _chain_ctx_members else 0.0)
    _commit_ctx_facts = tuple(
        (float(f["wall_s"]), float(f["slowest_job"]["duration_s"]),
         float((f.get("next_longest_job") or {}).get("duration_s") or 0.0),
         float(f.get("slowest_chain_span_s") or f["slowest_job"]["duration_s"]))
        for f in _commit_facts
        if isinstance(f.get("wall_s"), (int, float))
        and isinstance(f.get("slowest_job"), dict)
    )

    def _commit_facts_for_finding(_finding: dict[str, Any]) -> tuple[tuple[float, ...], ...]:
        _workflow = str(_finding.get("workflow_file") or "")
        _affected = {
            str(name) for name in (_finding.get("affected_jobs") or []) if str(name)
        }
        if not _workflow or not _affected:
            return _commit_ctx_facts
        _affected_bases = {_matrix_base_name(name) for name in _affected}

        _edge_stamp = _finding.get("opt21_edge_sizing")
        if isinstance(_edge_stamp, dict):
            _edge_before = _finite_float(_edge_stamp.get("chain_before_s"))
            if _edge_before is None or _edge_before <= 0:
                return _commit_ctx_facts
            _edge_rows: list[tuple[float, ...]] = []
            for _fact in _commit_facts:
                _wall = _finite_float(_fact.get("wall_s"))
                if _wall is None or _wall <= 0:
                    continue
                _workflow_present = any(
                    isinstance(row, dict)
                    and str(row.get("workflow_file") or "") == _workflow
                    for row in (_fact.get("job_projections") or []))
                if not _workflow_present:
                    _edge_rows.append((float(_wall), 0.0, 0.0, 0.0))
                    continue
                _competitor = _finite_float(
                    (_fact.get("next_longest_job") or {}).get("duration_s")) or 0.0
                _edge_rows.append((
                    float(_wall), float(_edge_before), float(_competitor),
                    float(_edge_before),
                ))
            return tuple(_edge_rows)

        def _matches_affected(_row: dict[str, Any]) -> bool:
            return bool(
                str(_row.get("workflow_file") or "") == _workflow
                and (str(_row.get("node") or "") in _affected
                     or str(_row.get("name") or "") in _affected
                     or _matrix_base_name(str(_row.get("name") or ""))
                     in _affected_bases))

        _selected: list[tuple[float, ...]] = []
        for _fact in _commit_facts:
            _wall = _fact.get("wall_s")
            if not isinstance(_wall, (int, float)) or isinstance(_wall, bool):
                continue
            _matches = [
                row for row in (_fact.get("job_projections") or [])
                if isinstance(row, dict)
                and _matches_affected(row)
            ]
            if not _matches:
                _selected.append((float(_wall), 0.0, 0.0, 0.0))
                continue
            _target = max(_matches, key=lambda row: float(row.get("duration_s") or 0.0))
            _duration = float(_target.get("duration_s") or 0.0)
            if not (_finding.get("cluster_floor_lever") and len(_affected) > 1):
                _selected.append((
                    float(_wall), _duration,
                    float(_target.get("next_longest_s") or 0.0),
                    float(_target.get("chain_span_s") or _duration),
                ))
                continue
            _paths = tuple(
                (
                    float(row.get("chain_span_s") or row.get("duration_s") or 0.0),
                    float(row.get("duration_s") or 0.0),
                    _matches_affected(row),
                )
                for row in (_fact.get("job_projections") or [])
                if isinstance(row, dict)
            )
            _selected.append((
                float(_wall), _duration,
                0.0,
                float(_target.get("chain_span_s") or _duration),
                _paths,
            ))
        return tuple(_selected)
    findings_doc["pr_critical_path"] = {
        "sampled_pr_count": len(_era_repr_shas),
        **({"era_dropped_pr_count": _era_dropped_pr_count} if _era_dropped_pr_count else {}),
        "config_eras": config_era_facts,
        **_sampling_provenance_fields(sample_diag),
        "sample_distinct_days": sample_diag.get("distinct_days", 0),
        "sample_span_first": sample_diag.get("span_first", ""),
        "sample_span_last": sample_diag.get("span_last", ""),
        "gate_min_count_for_ranking": _GATE_MIN_COUNT_FOR_RANKING,
        "gate_interval_z": _GATE_INTERVAL_Z,
        "gate_bookkeeping_cutoff_s": _GATE_BOOKKEEPING_CUTOFF_S,
        "bookkeeping_checks": sorted(_bookkeeping_checks),
        "critical_path_check": pr_checks_tuple[0][0] if pr_checks_tuple else None,
        "critical_path_s": pr_checks_tuple[0][1] if pr_checks_tuple else 0.0,
        "check_present_n_pr": present_n_pr,
        "checks": [
            {"name": n, "p50_s": p, "present_on": check_present.get(n, 0),
             "pole_n": check_pole_freq.get(n, 0),
             **({"required_reachable": False}
                if (_confirmed_gate_checks is not None
                    and n not in _confirmed_gate_checks) else {}),
             **({"workflow_file": _check_wf[n]} if n in _check_wf else {}),
             **({"timing_source": check_timing_source[n]}
                if n in check_timing_source else {}),
             **({"bimodal": job_bimodal_all[n]} if n in job_bimodal_all else {}),
             **({"minority_tail": _minority_tail_by_check[n]}
                if n in _minority_tail_by_check else {})}
            for n, p in pr_checks_tuple],
        "population_weighted": bool(pr_check_populations),
        "populations_n": len(pr_check_populations),
        "chain_facts": _chain_facts,
        "chain_summary": _chain_summary_val,
        "commit_wall_clock": _commit_wall_clock,
        "populations": [
            [share, [[n, p] for n, p in checks]]
            for share, checks in pr_check_populations
        ],
        "population_check_runs_complete": pr_check_population_complete,
        "pole_basis": {
            "rule": _POLE_BASIS_RULE,
            "per_pr": _pole_basis,
        },
        "dropped_non_pr_checks": _dropped_non_pr,
        "dropped_non_required_checks": dropped_non_required,
        "spine_required_scoped": spine_required_scoped,
        **({"required_check_ladder": {
            **_ladder, "finish_rows": _required_finish_rows,
        }} if _ladder else {}),
        "fileless_status_checks": [
            {"name": n, "span_s": round(s, 1),
             "basis": "pr_lifetime_status_gating_latency"}
            for n, s in sorted(_fileless_check_p50.items(),
                               key=lambda kv: (-kv[1], kv[0]))
        ],
        "all_checks_fileless": bool(_fileless_check_p50 and not pr_check_p50),
    }
    poles: list[dict[str, Any]] = []
    import blocking_path as bp  # same-skill module; _same_matrix lives there

    def _decompose_pole(check_name: str, check_p50: float,
                        mapping: tuple[str, str] | None = None) -> dict[str, Any]:
        entry: dict[str, Any] = {"check": check_name, "p50_s": round(check_p50, 1)}
        timing_source = check_timing_source.get(check_name, "workflow_jobs")
        entry["timing_source"] = timing_source
        _pinned = mapping is not None
        mapping = _pole_mapping(check_name, crit_by_wf, mapping,
                                findings_doc.get("workflow_job_graph"),
                                require_developer_timing=True)
        if mapping is not None:
            wf_path, job_name = mapping
            entry["workflow_file"] = wf_path
            entry["job"] = job_name
            entry["timing_spread"] = _pole_timing_spread(
                check_name, wf_path, job_name, crit_by_wf, jobs_per_run_by_wf,
                config_era_facts,
                unavailable=("" if timing_source == "workflow_jobs" else
                             "this check's duration was measured from PR check-runs, so "
                             "no sampled workflow-job durations share its timing basis"),
                mapping_pinned=_pinned)
            if timing_source != "workflow_jobs":
                if (timing_source == "pr_check_runs"
                        and (crit_by_wf.get(wf_path) or {}).get("event_scope") == "all-events"
                        and not findings_doc.get("workflows_tree_dirty")):
                    sampled = _map_check_to_job(check_name, crit_by_wf)
                    if sampled is not None and sampled[0] == wf_path and sampled[1] == check_name:
                        drill = _non_pr_step_drill(
                            _wf_docs.get(wf_path, {}), sampled[1],
                            [job for run in jobs_per_run_by_wf.get(wf_path, [])
                             for job in run if job.get("name") == sampled[1]])
                        if drill is not None:
                            entry["non_pr_step_drill"] = drill
                            return entry
                entry["job_timing_unavailable"] = (
                    "PR check-run timing was measured, but no sampled workflow job "
                    "for this check ran on a developer-facing event; step drill is "
                    "withheld rather than borrowing push/schedule job timings.")
                return entry
            if check_name in job_bimodal_all:
                entry["bimodal"] = job_bimodal_all[check_name]
            job_inst = [j for run in jobs_per_run_by_wf.get(wf_path, [])
                        for j in run if str(j.get("name", "")) == job_name]
            decomp = _decompose_job_steps(
                job_inst, bimodal=job_bimodal_all.get(check_name))
            _stamp_pole_decomposition(entry, decomp)
            graph = (findings_doc.get("workflow_job_graph") or {}).get(wf_path) or {}
            if (graph and not findings_doc.get("workflows_tree_dirty")
                    and _start_delay_graph_current(
                        wf_path, current_graph_wfs, config_era_facts)):
                delay = _pole_start_delay(
                    job_name, jobs_per_run_by_wf.get(wf_path, []), graph,
                    _wf_docs.get(wf_path, {}), _OUTPUT_MATRIX_CURRENT_HEADS.get(wf_path))
                if delay is not None:
                    entry["start_delay"] = delay
            if _measured_decomposition(decomp) is not None:
                crit = crit_by_wf.get(wf_path, {})
                if job_name in crit.get("job_runner", {}):
                    entry["headline_runner"] = crit["job_runner"][job_name]
        else:
            producing = _check_producing_workflows(
                check_name, crit_by_wf, require_developer_timing=True)
            if len(producing) > 1:
                entry["ambiguous_workflows"] = sorted(producing)
            entry["timing_spread"] = _pole_timing_spread(
                check_name, "", "", crit_by_wf, jobs_per_run_by_wf, config_era_facts,
                unavailable=("this check maps to no single sampled workflow job, so no "
                             "retained job durations share its timing basis"))
        return entry

    for check_name, check_p50 in _structural_pole_candidates(
            pr_checks_tuple, crit_by_wf, findings_doc.get("workflow_job_graph"),
            triaged_fast_workflows, _STRUCTURAL_TOP_N):
        poles.append(_decompose_pole(check_name, check_p50))
    candidates = list(poles)
    for check_name, check_p50 in pr_checks_tuple:
        if any(p.get("check") == check_name for p in candidates):
            continue
        if _map_check_to_job(check_name, crit_by_wf, require_developer_timing=True) is not None:
            candidates.append(_decompose_pole(check_name, check_p50))
    _stamp_pole_required_reachability(
        candidates, spine_required_scoped, req_names,
        findings_doc.get("workflow_job_graph"), crit_by_wf)
    drill_poles, _ = bp._select_render_poles(findings_doc, candidates)
    if _confirmed_gate_checks:
        _confirmed_crown = next(
            ((name, span) for name, span in pr_checks_tuple
             if name in _confirmed_gate_checks), None)
        if _confirmed_crown is not None:
            _crown_name, _crown_span = _confirmed_crown
            critical_path = findings_doc["pr_critical_path"]
            critical_path["critical_path_check"] = _crown_name
            critical_path["critical_path_s"] = float(_crown_span)
    poles = candidates
    if _chain_ctx_members:
        _by_check = {str(p.get("check", "")): p for p in poles}
        _member_poles = [_by_check[m] for m in _cs_modal if m in _by_check]
        _member_ids = {id(p) for p in _member_poles}
        poles = _member_poles + [p for p in poles if id(p) not in _member_ids]
    findings_doc["pr_critical_path"]["poles"] = poles

    cp = findings_doc["pr_critical_path"]
    unsatisfiable = bool(sample_diag.get("required_suite_unsatisfiable"))
    required_all_external = not unsatisfiable and _required_suite_all_external(
        required_checks, req_names, crit_by_wf, findings_doc.get("workflow_job_graph"),
        status_publishers=findings_doc.get("workflow_status_publishers"))
    file_poles = [p for p in poles if p.get("workflow_file") and p.get("job")]
    if (unsatisfiable or required_all_external) and file_poles:
        cp["gate_kind"] = "pr_floor_fallback"
        collapsed = _collapse_pr_floor_siblings(poles)
        cp["poles"] = collapsed
        _kept_ids = {id(p) for p in collapsed}
        drill_poles = [p for p in drill_poles if id(p) in _kept_ids]
        file_poles = [p for p in collapsed if p.get("workflow_file") and p.get("job")]
        for p in file_poles:
            p["pr_floor_fallback"] = True
    elif not file_poles:
        floor = _select_pr_floor_workflows(crit_by_wf, events_by_wf)
        fb_poles: list[dict[str, Any]] = []
        for lp_p50, wf_path, lp_job in floor[:_STRUCTURAL_TOP_N]:
            entry = _decompose_pole(lp_job, lp_p50, mapping=(wf_path, lp_job))
            entry["pr_floor_fallback"] = True
            entry["pr_floor_push_fallback"] = True
            fb_poles.append(entry)
        if fb_poles:
            cp["poles"] = fb_poles
            cp["gate_kind"] = "pr_floor_fallback"
            cp["checks"] = [
                {"name": p["check"], "p50_s": p["p50_s"],
                 **({"bimodal": p["bimodal"]} if p.get("bimodal") else {})}
                for p in fb_poles]
            cp["critical_path_check"] = fb_poles[0]["check"]
            cp["critical_path_s"] = fb_poles[0]["p50_s"]
            cp.pop("pole_basis", None)
            drill_poles = fb_poles[:_DRILL_DISTINCT_MATRICES]
            logger.info(
                "critical path: no file-backed required gate — falling back to the "
                "measured PR-floor (%d workflows; top pole %s @ %.0fs)",
                len(fb_poles), fb_poles[0]["check"], fb_poles[0]["p50_s"])
    _stamp_pole_repr_run_era(cp.get("poles") or [], config_era_facts, jobs_per_run_by_wf)
    cp["provenance"] = _pole_provenance(
        cp.get("gate_kind"), spine_required_scoped,
        _pole_is_required_reachable(
            cp.get("critical_path_check"), req_names,
            findings_doc.get("workflow_job_graph"), crit_by_wf))
    if (cp["provenance"] == "unresolved" and _required_reachability_unresolved(
            req_names, crit_by_wf, findings_doc.get("workflow_job_graph"),
            findings_doc.get("workflow_status_publishers"))):
        published = sorted(name for name in _repo_published_required(
            req_names, findings_doc.get("workflow_status_publishers"))
            if _check_to_job_node(name, findings_doc.get("workflow_job_graph") or {},
                                  crit_by_wf) is None)
        cp["unresolved_reason"] = (
            "Required status posted by this repo's own workflow: " + ", ".join(published)
            + "; which checks it waits on is not traced. The displayed gate is a best guess.")
    pr_vols = [v for w, v in vol_by_wf.items()
               if isinstance(v, int)
               and (events_by_wf.get(w) or set()) & _PR_VOLUME_EVENTS
               and _volume_is_ci_clean(events_by_wf.get(w))]
    max_pr_vol = max(pr_vols, default=0)

    def _detector_run_list_plan() -> list[str]:
        out: list[str] = []
        for wf_path, jobs_per_run in jobs_per_run_by_wf.items():
            if not jobs_per_run:
                continue
            wf_id = wf_by_path.get(wf_path, {}).get("id")
            crit = crit_by_wf[wf_path]
            wf_doc = _wf_docs.get(wf_path, {})
            monthly = vol_by_wf.get(wf_path)
            scope_event = _tier2_scope_event(
                crit, observed_events=events_by_wf.get(wf_path), wf_doc=wf_doc)
            if wf_id is None:
                continue
            if scope_event:                                    # OPT65 scoped volume
                out.append(_volume_endpoint(repo, wf_id, created_before,
                                            event=scope_event))
            if monthly is not None and monthly >= 100:         # OPT48's two probes
                out.append(_status_count_endpoint(repo, wf_id, "failure", created_before))
                out.append(_status_count_endpoint(repo, wf_id, "success", created_before))
            event_scope = str(crit.get("event_scope") or "")
            if (_opt57_timeout_job_specs(wf_doc)
                    and event_scope and event_scope != "all-events"):
                out.append(_run_list_endpoint(repo, wf_id, _COST_RUNLIST_MAX,
                                              created_before, event=event_scope))
            if _on_has_event(_wf_on(wf_doc), "schedule"):      # the schedule block
                out.append(_volume_endpoint(repo, wf_id, created_before,
                                            event="schedule"))
                out.append(_run_list_endpoint(repo, wf_id, _COST_RUNLIST_MAX,
                                              created_before, event="schedule"))
                out.append(_run_list_endpoint(repo, wf_id, max_runs, created_before,
                                              status="success", event="schedule"))
        return out

    _prefetch_json(client, _detector_run_list_plan())

    _opt79_gates = findings_doc.setdefault("opt79_withheld_by_gate", {})
    _opt79_pkg, _opt79_pkg_stamp = _opt79_resolve_package_json(
        client, repo,
        {wf: _wf_docs.get(wf, {}) for wf, jpr in jobs_per_run_by_wf.items() if jpr},
        root=root)
    _opt79_kept, opt79_logs, _opt79_probe_stamp = _opt79_probe_logs(
        client, repo, jobs_per_run_by_wf, crit_by_wf, _wf_docs, _opt79_gates,
        package_json=_opt79_pkg)
    for _wf_path, _n in _opt79_workflows_with_no_returned_log(_opt79_kept, opt79_logs):
        _skip_detectors(
            _wf_path, ["OPT79"],
            f"OPT79 not evaluated: 0 of {_n} cache-probe job log(s) for this "
            "workflow returned content")

    _opt24_probe_jobs: list[dict[str, Any]] = []
    for _wf_path, _jobs_per_run in jobs_per_run_by_wf.items():
        if not _jobs_per_run:
            continue
        _provisional = _detect_opt24_long_test_no_sharding(
            _wf_path, _jobs_per_run, 0, vol_by_wf.get(_wf_path),
            sharded_bases=_sharded_bases(_wf_docs.get(_wf_path, {}), root),
            wf_doc=_wf_docs.get(_wf_path, {}), repo_root=root)
        _opt24_probe_jobs.extend(
            _opt24_representative_log_jobs(_jobs_per_run, _provisional))
    for _pole in ((findings_doc.get("pr_critical_path") or {}).get("poles") or []):
        _wf_path = str(_pole.get("workflow_file") or "")
        _job_name = str(_pole.get("job") or "")
        _jobs_per_run = jobs_per_run_by_wf.get(_wf_path) or []
        _runner_scope = str(_pole.get("headline_runner") or "") or None
        _matrix_path = _graph_matrix_workflow_path(
            _job_name, _wf_path, findings_doc.get("workflow_job_graph"))
        _matrix_doc = _wf_docs.get(_matrix_path or "", {})
        _shard_positions = _workflow_shard_scope(_job_name, _matrix_doc)
        if not _job_name or _shard_floor_stamp(
                _job_name, _matrix_doc, _jobs_per_run,
                logs_by_job_id={}, shard_positions=_shard_positions,
                runner_scope=_runner_scope) is None:
            continue
        _probe = _shard_floor_representative_log_job(
            _job_name, _jobs_per_run, runner_scope=_runner_scope)
        if _probe is not None:
            _opt24_probe_jobs.append(_probe)
    _deduped_probe_jobs: list[dict[str, Any]] = []
    _seen_probe_ids: set[Any] = set()
    for _job in _opt24_probe_jobs:
        _jid = _job.get("id")
        if _jid is None or _jid in _seen_probe_ids:
            continue
        _seen_probe_ids.add(_jid)
        _deduped_probe_jobs.append(_job)
    _opt24_probe_jobs = _deduped_probe_jobs
    _prefetch_text(client, [
        _job_log_endpoint(repo, _job["id"])
        for _job in _opt24_probe_jobs if _job.get("id") is not None
    ])
    opt24_logs: dict[Any, str] = {}
    for _job in _opt24_probe_jobs:
        _text = _fetch_job_log(client, repo, _job)
        if _text:
            opt24_logs[_job.get("id")] = _text
    _opt24_probe_stamp = {
        "planned": len(_opt24_probe_jobs),
        "returned": len(opt24_logs),
    }
    for _pole in ((findings_doc.get("pr_critical_path") or {}).get("poles") or []):
        _wf_path = str(_pole.get("workflow_file") or "")
        _job_name = str(_pole.get("job") or "")
        if not _job_name:
            continue
        _runner_scope = str(_pole.get("headline_runner") or "") or None
        _matrix_path = _graph_matrix_workflow_path(
            _job_name, _wf_path, findings_doc.get("workflow_job_graph"))
        _matrix_doc = _wf_docs.get(_matrix_path or "", {})
        _stamp = _shard_floor_stamp(
            _job_name, _matrix_doc,
            jobs_per_run_by_wf.get(_wf_path) or [], logs_by_job_id=opt24_logs,
            shard_positions=_workflow_shard_scope(_job_name, _matrix_doc),
            runner_scope=_runner_scope)
        if _stamp is not None:
            _pole["shard_floor"] = _stamp

    next_id = max((int(f["id"][1:]) for f in findings if f.get("id", "").startswith("f") and f["id"][1:].isdigit()), default=0)
    _opt98_volume, _opt98_churn = _opt98_collect_volume(
        client, repo, default_branch, _opt98_rules, _wf_docs, all_status_runs_by_wf, created_before)
    _opt98_new, _opt98_info = _detect_opt98_merge_queue(
        workflows=_wf_docs, runs_by_workflow=all_status_runs_by_wf,
        branch_rules=_opt98_rules, volume=_opt98_volume, start_id=next_id, churn=_opt98_churn)
    findings.extend(_opt98_new)
    next_id += len(_opt98_new)
    _opt81_multi_label_jobs: set[tuple[str, str]] = set()
    _opt97_inventory = findings_doc.get("runner_inventory")
    if _opt97_inventory is None and any(
            sum(1 for run in rows for job in run if "self-hosted" in (job.get("labels") or [])) >= 15
            for rows in jobs_per_run_by_wf.values()):
        _opt97_inventory = _opt97_runner_inventory(client, repo)
    _opt97_known_runs: dict[str, list[dict[str, Any]]] = {}
    for _rows in jobs_per_run_by_wf.values():
        for _run in _rows:
            _rid = next((j.get("run_id") or j.get("_run_id") for j in _run
                         if j.get("run_id") or j.get("_run_id")), None)
            if _rid is not None:
                _opt97_known_runs[str(_rid)] = _run
    _opt97_calls = {"run_pages": 0, "job_lists": 0, "populations": 0}
    _opt97_cache: dict[str, Any] = {}

    def _opt97_competition(labels, group, lo, hi):
        return _opt97_dense_competition(
            client, repo, labels, group, lo, hi, workflow_docs=_wf_docs,
            known_runs=_opt97_known_runs, stats=_opt97_calls, cache=_opt97_cache)
    for wf_path, jobs_per_run in jobs_per_run_by_wf.items():
        if not jobs_per_run:
            continue
        wf = wf_by_path.get(wf_path, {})
        wf_id = wf.get("id")
        crit = crit_by_wf[wf_path]
        long_pole = crit.get("long_pole_p50", 0.0)
        is_pr = wf_path in _pr_workflows
        monthly = vol_by_wf.get(wf_path)

        new = _detect_opt24_long_test_no_sharding(
            wf_path, jobs_per_run, next_id, monthly,
            sharded_bases=_sharded_bases(_wf_docs.get(wf_path, {}), root),
            wf_doc=_wf_docs.get(wf_path, {}),
            overlap_withheld=_overlap_withheld,
            logs_by_job_id=opt24_logs, repo_root=root,
            opt24_withheld=_opt24_withheld)
        next_id = max(next_id, max((int(f["id"][1:]) for f in new), default=next_id))
        findings.extend(new)

        new = _detect_opt25_shard_imbalance(
            wf_path, jobs_per_run, next_id, crit, workflow_doc=_wf_docs.get(wf_path, {}))
        next_id = max(next_id, max((int(f["id"][1:]) for f in new), default=next_id))
        findings.extend(new)

        opt65_monthly = _tier2_monthly_volume_for_scope(
            client, repo, wf_id, crit, monthly, created_before,
            observed_events=events_by_wf.get(wf_path),
            wf_doc=_wf_docs.get(wf_path, {}))
        new = _detect_opt65_billing_rounding_waste(
            wf_path, jobs_per_run, crit, opt65_monthly, next_id)
        next_id = max(next_id, max((int(f["id"][1:]) for f in new), default=next_id))
        findings.extend(new)

        if not isinstance((_wf_docs.get(wf_path) or {}).get("jobs"), dict):
            _skip_detectors(wf_path, ["OPT77", "OPT79", "OPT80", "OPT82", "OPT97"],
                            "its workflow YAML could not be parsed")
        new = _detect_opt77_repeated_setup_across_small_jobs(
            wf_path, jobs_per_run, crit, _wf_docs.get(wf_path, {}),
            opt65_monthly, next_id,
            withheld_candidates=findings_doc.setdefault(_OPT77_WITHHELD_DOC_KEY, []),
            withheld=findings_doc.setdefault("opt77_withheld_by_gate", {}))
        next_id = max(next_id, max((int(f["id"][1:]) for f in new), default=next_id))
        findings.extend(new)
        new = _detect_opt79_net_negative_cache(
            wf_path, jobs_per_run, crit, _wf_docs.get(wf_path, {}),
            opt65_monthly, next_id, logs_by_job_id=opt79_logs,
            withheld=_opt79_gates,
            uncredited=findings_doc.setdefault(_OPT79_UNCREDITED_DOC_KEY, []),
            is_pr=is_pr,
            withheld_candidates=findings_doc.setdefault(_OPT79_WITHHELD_DOC_KEY, []),
            package_json=_opt79_pkg,
            sampled_events=events_by_wf.get(wf_path))
        next_id = max(next_id, max((int(f["id"][1:]) for f in new), default=next_id))
        findings.extend(new)

        new = _detect_opt79_buildkit_export(
            wf_path, jobs_per_run, _wf_docs.get(wf_path, {}), opt65_monthly,
            next_id, logs_by_job_id=opt79_logs)
        next_id = max(next_id, max((int(f["id"][1:]) for f in new), default=next_id))
        findings.extend(new)

        findings = _supersede_opt65_with_opt77(
            findings,
            disclosure=findings_doc.setdefault("superseded_findings", []))

        new = _detect_opt80_checkout_tail_stall(
            client, repo, wf_path, jobs_per_run, crit, _wf_docs.get(wf_path, {}),
            root, opt65_monthly, next_id,
            withheld=findings_doc.setdefault("opt80_withheld_by_gate", {}),
            withheld_candidates=findings_doc.setdefault(_OPT80_WITHHELD_DOC_KEY, []),
            notes=findings_doc.setdefault("opt80_notes", {}),
            is_pr=is_pr,
            merge_gating_jobs=_opt80_merge_gating_jobs(
                wf_path, required_checks, findings_doc.get("workflow_job_graph"),
                crit_by_wf, workflow_names=findings_doc.get("workflow_names"),
                status_publishers=findings_doc.get("workflow_status_publishers")))
        next_id = max(next_id, max((int(f["id"][1:]) for f in new), default=next_id))
        findings.extend(new)

        new = _detect_opt81_measured_runner_gap(
            wf_path, jobs_per_run, crit, next_id,
            withheld=findings_doc.setdefault("opt81_withheld_by_gate", {}),
            withheld_candidates=findings_doc.setdefault(_OPT81_WITHHELD_DOC_KEY, []),
            multi_label_jobs=_opt81_multi_label_jobs)
        next_id = max(next_id, max((int(f["id"][1:]) for f in new), default=next_id))
        findings.extend(new)

        try:
            new = _detect_opt82_type_aware_lint(
                wf_path, jobs_per_run, crit, _wf_docs.get(wf_path, {}),
                findings_doc.get("type_aware_lint"), next_id,
                withheld=findings_doc.setdefault("opt82_withheld_by_gate", {}),
                withheld_candidates=findings_doc.setdefault(_OPT82_WITHHELD_DOC_KEY, []))
        except Exception as e:  # noqa: BLE001 — never take the data pass down
            logger.warning("OPT82 detector failed on %s: %s: %s",
                           wf_path, type(e).__name__, e)
            _skip_detectors(wf_path, ["OPT82"],
                            f"the type-aware lint check failed ({type(e).__name__})")
            new = []
        _mq = _opt82_merge_group_workflows(_wf_docs)
        for _f in new:
            if isinstance(_f.get("type_aware_lint"), dict):
                _f["type_aware_lint"]["merge_group_workflows"] = list(_mq)
        next_id = max(next_id, max((int(f["id"][1:]) for f in new), default=next_id))
        findings.extend(new)

        try:
            new = _detect_opt105_hook_duplication(
                root, wf_path, jobs_per_run, crit, _wf_docs.get(wf_path, {}),
                findings_doc.get("type_aware_lint"), opt65_monthly, next_id,
                is_pr=is_pr)
        except Exception as e:  # noqa: BLE001 — never take the data pass down
            logger.warning("OPT105 detector failed on %s: %s: %s",
                           wf_path, type(e).__name__, e)
            _skip_detectors(wf_path, ["OPT105"],
                            f"the local-hook duplication check failed ({type(e).__name__})")
            new = []
        next_id = max(next_id, max((int(f["id"][1:]) for f in new), default=next_id))
        findings.extend(new)

        _opt43_graph = (findings_doc.get("workflow_job_graph") or {}).get(wf_path)
        if not isinstance(_opt43_graph, dict) or not _opt43_graph:
            _skip_detectors(wf_path, ["OPT43"],
                            "the workflow's job graph is missing, so queue time "
                            "can't be separated from upstream job run time")
            new = []
        else:
            _opt43_all_status = (_all_status_page(wf_path, wf_id)
                                 if wf_id is not None else None)
            _cancelled_runs = [
                run for run in (_opt43_all_status or [])
                if str(run.get("conclusion") or "").lower() == "cancelled"
            ][:_OPT43_CANCELLED_RUN_PROBE_MAX]
            _cancelled_jobs_per_run: list[list[dict[str, Any]]] = []
            if _cancelled_runs:
                _prefetch_json(client, [
                    _run_jobs_endpoint(repo, run.get("id"))
                    for run in _cancelled_runs
                    if not job_memo.contains(
                        _fetch_run_jobs, repo, run.get("id"))
                ])
                _cancelled_kept, _cancelled_failures = _gather_run_jobs(
                    client, repo, _cancelled_runs, memo=job_memo)
                jobs_fetch_failures += _cancelled_failures
                for _run, _jobs in _cancelled_kept:
                    _stamp_run_context(_run, _jobs)
                    _cancelled_jobs_per_run.append(_jobs)
            new = _detect_opt43_queue_time(
                wf_path, jobs_per_run, next_id, is_pr,
                all_status_runs=_opt43_all_status,
                job_graph=_opt43_graph,
                cancelled_jobs_per_run=_cancelled_jobs_per_run)
        next_id = max(next_id, max((int(f["id"][1:]) for f in new), default=next_id))
        findings.extend(new)

        _opt97_notes = []
        try:
            new = (_detect_opt97_single_slot_queue(
                wf_path, jobs_per_run, next_id, _wf_docs.get(wf_path, {}),
                all_jobs_by_wf=jobs_per_run_by_wf, workflow_docs=_wf_docs,
                merge_gating_jobs=_opt80_merge_gating_jobs(
                    wf_path, required_checks, findings_doc.get("workflow_job_graph"),
                    crit_by_wf, workflow_names=findings_doc.get("workflow_names"),
                    status_publishers=findings_doc.get("workflow_status_publishers")),
                runner_inventory=_opt97_inventory, notes=_opt97_notes,
                competition=_opt97_competition)
                if isinstance((_wf_docs.get(wf_path) or {}).get("jobs"), dict) else [])
        except Exception as exc:  # noqa: BLE001 — failure is disclosed, never clean
            _skip_detectors(wf_path, ["OPT97"],
                            f"the capacity check failed ({type(exc).__name__})")
            new = []
        findings_doc.setdefault("opt97_notes", []).extend(_opt97_notes)
        next_id = max(next_id, max((int(f["id"][1:]) for f in new), default=next_id))
        _merge_opt97_findings(findings, new, _wf_docs.get(wf_path, {}))
        if _opt97_calls["populations"]:
            findings_doc["opt97_competition_calls"] = dict(_opt97_calls)

        if wf_id is not None:
            new = _detect_opt48_failure_rate(client, repo, wf_id, wf_path, long_pole, monthly, next_id, created_before)
            next_id = max(next_id, max((int(f["id"][1:]) for f in new), default=next_id))
            findings.extend(new)

            wf_doc = _wf_docs.get(wf_path, {})
            all_runs = _all_status_page(wf_path, wf_id)
            failure_run_jobs: list[list[dict[str, Any]]] | None = None
            if all_runs is None:
                _skipped = ["OPT46", "OPT47", "OPT64", "OPT107"]
                if _opt35_shard_job_specs(wf_doc):
                    _skipped.insert(0, "OPT35")
                _skip_detectors(wf_path, _skipped,
                                "its all-status run list could not be fetched")
                _note_run_list_gap(wf_path, "all-status run list")
                logger.warning(
                    "%s: all-status run page unavailable — skipping the run-elimination "
                    "detectors (OPT35/46/47/64, and OPT57 where it is scoped to that "
                    "page) rather than reporting them clean off an empty sample",
                    wf_path)
            if all_runs is not None:
                _pr_runs = [r for r in all_runs
                            if str(r.get("event")) in ("pull_request", "pull_request_target")]
                attempt_stats_by_wf[wf_path] = {
                    "pr_event_runs": len(_pr_runs),
                    "pr_event_runs_multi_attempt": sum(
                        1 for r in _pr_runs if _run_attempt(r) > 1),
                    "prior_attempt_job_minutes": 0.0,
                }
            attempt_runs = _rerun_attempt_runs(all_runs) if all_runs is not None else []
            attempt_samples = []
            _infra_attempt_errors = 0
            if attempt_runs:
                _prefetch_json(client, [_run_jobs_endpoint(repo, r.get("id"), "all")
                                        for r in attempt_runs])
                kept_all, wf_failures = _gather_run_jobs(
                    client, repo, attempt_runs, fetch=_fetch_run_jobs_all_attempts,
                    memo=job_memo)
                attempt_samples, latest_failures = _attempt_job_samples(
                    client, repo, kept_all, memo=job_memo)
                wf_failures += latest_failures
                _infra_attempt_errors = wf_failures
                jobs_fetch_failures += wf_failures
                _add_cost_spine_fetch_failures(wf_path, wf_failures)
                prior_runs: list[list[dict[str, Any]]] = []
                for run, all_jobs, latest_jobs in attempt_samples:
                    prior_jobs = _prior_attempt_jobs(run, all_jobs, latest_jobs)
                    if prior_jobs:
                        _stamp_run_context(run, prior_jobs)
                        prior_runs.append(prior_jobs)
                        if (wf_path in attempt_stats_by_wf
                                and str(run.get("event")) in ("pull_request",
                                                              "pull_request_target")):
                            attempt_stats_by_wf[wf_path]["prior_attempt_job_minutes"] += sum(
                                (_duration_s(j.get("started_at"), j.get("completed_at")) or 0.0)
                                for j in prior_jobs) / 60.0
                if prior_runs:
                    prior_attempt_jobs_by_wf[wf_path] = {
                        "event_scope": "all-events",
                        "sampled_workflow_run_count": len(all_runs),
                        "runs": prior_runs,
                    }
            _infra_gate = _opt80_merge_gating_jobs(
                wf_path, required_checks, findings_doc.get("workflow_job_graph"),
                crit_by_wf, workflow_names=findings_doc.get("workflow_names"),
                status_publishers=findings_doc.get("workflow_status_publishers"))
            new, _infra_skip, _infra_errors = _opt100_workflow_pass(
                client, repo, wf_path, all_runs=all_runs, attempt_samples=attempt_samples,
                attempt_errors=_infra_attempt_errors, gate=_infra_gate,
                graph=(findings_doc.get("workflow_job_graph") or {}).get(wf_path, {}),
                job_memo=job_memo, monthly=monthly, crit=crit, next_id=next_id)
            jobs_fetch_failures += _infra_errors
            if _infra_skip:
                _skip_detectors(wf_path, ["OPT100"], _infra_skip)
            next_id = max(next_id, max((int(f["id"][1:]) for f in new), default=next_id))
            findings.extend(new)

            if all_runs is not None and _opt35_shard_job_specs(wf_doc):
                failure_run_jobs = []
                opt35_runs = _opt35_failed_workflow_runs(all_runs)
                kept, wf_failures = _gather_run_jobs(client, repo, opt35_runs,
                                                     memo=job_memo)
                jobs_fetch_failures += wf_failures
                _accumulate_jobs(kept, failure_run_jobs, {})
                new = _detect_opt35_fail_fast_waste(
                    wf_path, failure_run_jobs, wf_doc, monthly, next_id,
                    sample_denominator=len(all_runs))
                next_id = max(next_id, max((int(f["id"][1:]) for f in new), default=next_id))
                _supersede_static_opt35(findings, new)
                findings.extend(new)

            event_scope = str(crit.get("event_scope") or "")
            opt57_scoped_to_all = event_scope in ("", "all-events")
            opt57_scope_runs: list[dict[str, Any]] | None = None
            if _opt57_timeout_job_specs(wf_doc):
                opt57_scope_runs = all_runs if opt57_scoped_to_all else (
                    _all_status_event_runs(client, repo, wf_id, event_scope,
                                           _COST_RUNLIST_MAX, created_before))
            if opt57_scope_runs is None:
                if _opt57_timeout_job_specs(wf_doc):
                    _scope_name = "all-status" if opt57_scoped_to_all else event_scope
                    _skip_detectors(
                        wf_path, ["OPT57"],
                        f"its {_scope_name} run list could not be fetched")
                    if not opt57_scoped_to_all:
                        _note_run_list_gap(wf_path, f"{_scope_name} run list (OPT57)")
                    logger.warning(
                        "%s: OPT57's %s run page unavailable — skipping it rather than "
                        "sizing it against zero runs", wf_path, _scope_name)
            else:
                opt57_monthly = opt65_monthly
                if opt57_scoped_to_all and failure_run_jobs is not None:
                    opt57_failure_jobs = failure_run_jobs
                else:
                    opt57_runs = _opt57_failed_workflow_runs(opt57_scope_runs, event_scope)
                    opt57_failure_jobs = []
                    kept, wf_failures = _gather_run_jobs(client, repo, opt57_runs,
                                                         memo=job_memo)
                    jobs_fetch_failures += wf_failures
                    _accumulate_jobs(kept, opt57_failure_jobs, {})
                new = _detect_opt57_timeout_default_burn(
                    wf_path, opt57_failure_jobs, jobs_per_run, wf_doc, opt57_monthly, next_id,
                    sample_denominator=len(opt57_scope_runs))
                next_id = max(next_id, max((int(f["id"][1:]) for f in new), default=next_id))
                findings.extend(new)

            if _on_has_event(_wf_on(wf_doc), "schedule"):
                schedule_monthly = _monthly_event_volume(
                    client, repo, wf_id, "schedule", created_before)
                schedule_runs = _all_status_event_runs(
                    client, repo, wf_id, "schedule", _COST_RUNLIST_MAX, created_before)
                if schedule_runs is None:
                    _skip_detectors(wf_path, ["OPT36"],
                                    "its schedule run list could not be fetched")
                    _note_run_list_gap(wf_path, "schedule run list (OPT36)")
                    logger.warning(
                        "%s: schedule run page unavailable — skipping OPT36 rather than "
                        "reporting it clean off an empty sample", wf_path)
                else:
                    _fold_observed_events(events_by_wf, wf_path, schedule_runs)
                    schedule_success = _sample_event_runs(
                        client, repo, wf_id, "schedule", max_runs, created_before)
                    if schedule_success is None:
                        schedule_success = []
                    schedule_jobs: list[list[dict[str, Any]]] = []
                    kept, wf_failures = _gather_run_jobs(client, repo, schedule_success,
                                                         memo=job_memo)
                    jobs_fetch_failures += wf_failures
                    _accumulate_jobs(kept, schedule_jobs, {})
                    opt36_changed_paths = _opt36_compare_paths(
                        client, repo, schedule_runs, wf_doc)
                    new = _detect_opt36_schedule_burn(
                        wf_path, schedule_runs, schedule_jobs, wf_doc, schedule_monthly,
                        next_id, changed_paths_by_pair=opt36_changed_paths)
                    next_id = max(next_id, max((int(f["id"][1:]) for f in new),
                                               default=next_id))
                    _supersede_static_opt36(findings, new)
                    findings.extend(new)

            if all_runs is not None:
                _opt107_run_ids = {
                    str(run.get("id") or "")
                    for run in all_runs
                    if (str(run.get("event") or "") == "push"
                        and str(run.get("head_branch") or "") == str(default_branch or ""))
                }
                _opt107_push_jobs = {
                    run_id_value: list(jobs)
                    for (run_wf, run_id_value), jobs in _opt107_jobs_by_run.items()
                    if run_wf == wf_path and run_id_value in _opt107_run_ids
                }
                def _opt107_volume(_wf_id: Any = wf_id) -> int | None:
                    if _wf_id is None or not default_branch:
                        return None
                    _doc = client.json(_push_volume_endpoint(
                        repo, _wf_id, default_branch, created_before))
                    _total = _doc.get("total_count") if isinstance(_doc, dict) else None
                    return (_total if isinstance(_total, int)
                            and not isinstance(_total, bool) else None)

                new = _detect_opt107_default_branch_batching(
                    wf_path, all_runs, _opt107_push_jobs, wf_doc, default_branch,
                    next_id, monthly_push_volume=_opt107_volume)
                next_id = max(
                    next_id,
                    max((int(f["id"][1:]) for f in new), default=next_id))
                findings.extend(new)

                new = _detect_opt46_superseded_runs(
                    wf_path, all_runs, jobs_per_run, wf_doc, monthly, next_id)
                next_id = max(next_id, max((int(f["id"][1:]) for f in new), default=next_id))
                findings.extend(new)

                new = _detect_opt47_double_trigger(
                    wf_path, all_runs, jobs_per_run, wf_doc, monthly, default_branch, next_id)
                next_id = max(next_id, max((int(f["id"][1:]) for f in new), default=next_id))
                findings.extend(new)




    findings_doc["findings"] = findings

    pole_logs = []
    if with_logs and data_dir is not None:
        pole_logs = _persist_pole_logs(
            client, repo, drill_poles or poles, jobs_per_run_by_wf, data_dir,
            events_jobs_by_wf=events_jobs_by_wf,
            iso=findings_doc.get("test_runner_isolation"),
            opt96_findings=[f for f in findings if f.get("pattern") == "OPT96"],
            wf_docs=_wf_docs,
            cache_effective_paths=findings_doc.get("cache_effective_paths"))
        new = _detect_opt13_build_in_scripts(
            pole_logs, vol_by_wf, next_id, _wf_docs, root)
        next_id = max(next_id, max((int(f["id"][1:]) for f in new), default=next_id))
        findings.extend(new)
        new = _detect_runtime_ts_transpilation(pole_logs, vol_by_wf, next_id)
        next_id = max(next_id, max((int(f["id"][1:]) for f in new), default=next_id))
        findings.extend(new)
        new = _detect_opt19_go_waits(pole_logs, vol_by_wf, next_id, root)
        next_id = max(next_id, max((int(f["id"][1:]) for f in new), default=next_id))
        findings.extend(new)
        new = _detect_go_test_parallelism(pole_logs, root, next_id)
        next_id = max(next_id, max((int(f["id"][1:]) for f in new), default=next_id))
        findings.extend(new)
        new = _detect_go_cache_trim(pole_logs, vol_by_wf, next_id)
        next_id = max(next_id, max((int(f["id"][1:]) for f in new), default=next_id))
        findings.extend(new)
        findings_doc["findings"] = findings
    memoized_jobs = job_memo.wrap(_fetch_run_jobs)

    def _cached_run_jobs(run_id: int) -> list[dict[str, Any]] | None:
        if job_memo.contains(_fetch_run_jobs, repo, run_id):
            return memoized_jobs(client, repo, run_id)
        return None

    def _sample_detector_jobs(runs: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
        nonlocal jobs_fetch_failures
        kept, failures = _gather_run_jobs(client, repo, runs, memo=job_memo)
        jobs_fetch_failures += failures
        return [jobs for _, jobs in kept]

    def _default_branch_push_volume(wf_path: str) -> int | None:
        wf_id = (wf_by_path.get(wf_path) or {}).get("id")
        if wf_id is None or not default_branch:
            return None
        doc = client.json(_push_volume_endpoint(repo, wf_id, default_branch, created_before))
        total = doc.get("total_count") if isinstance(doc, dict) else None
        return total if isinstance(total, int) and not isinstance(total, bool) else None

    pr_volumes: dict[str, int | None] = {}

    def _pull_request_volume(wf_path: str) -> int | None:
        if wf_path not in pr_volumes:
            wf_id = (wf_by_path.get(wf_path) or {}).get("id")
            pr_volumes[wf_path] = (_monthly_event_volume(
                client, repo, wf_id, "pull_request", created_before) if wf_id else None)
        return pr_volumes[wf_path]

    _cache_entries_by_key: dict[str, list[dict[str, Any]]] = {}

    def _cache_entries(key: str) -> list[dict[str, Any]]:
        if key not in _cache_entries_by_key:
            payload = client.json(
                f"repos/{repo}/actions/caches?key={quote(key, safe='')}&per_page=100",
                allow_missing=True)
            rows = payload.get("actions_caches") if isinstance(payload, dict) else None
            _cache_entries_by_key[key] = [
                row for row in rows or [] if isinstance(row, dict) and row.get("key") == key
            ] if isinstance(rows, list) else []
        return _cache_entries_by_key[key]

    append_collected_findings(findings, CollectedRuns(
        root=root, workflows=_wf_docs, runs=sampled_runs_by_wf,
        jobs=jobs_per_run_by_wf, volumes=vol_by_wf,
        poles=tuple(drill_poles or poles), pole_logs=tuple(pole_logs), log_dir=data_dir,
        package_state=findings_doc.get("type_aware_lint") or {},
        graph=findings_doc.get("workflow_job_graph") or {},
        job_log=(lambda job: _fetch_job_log(client, repo, job)) if with_logs else None,
        withhold=_skip_detectors,
        tree_dirty=bool(findings_doc.get("workflows_tree_dirty")),
        config_eras={wf: (config_era_boundary_by_wf.get(wf), content_era_by_wf.get(wf))
                     for wf in config_era_boundary_checked},
        all_status_runs=all_status_runs_by_wf, cached_jobs=_cached_run_jobs,
        sample_jobs=_sample_detector_jobs, default_branch=default_branch,
        queue_bypass=lambda: _merge_queue_bypass(client, repo, default_branch),
        push_volume=_default_branch_push_volume, pr_volume=_pull_request_volume,
        cache_entries=_cache_entries,
        seeded_cache_readers=tuple(findings_doc.get("opt96_seeded_readers") or ()),
        personal_fork_workflows=personal_fork_workflows,
    ))
    _queue_repeats = {f["workflow_file"] for f in findings
                      if f.get("pattern") == "OPT125" and f.get("runner_min_saving")}
    findings[:] = [f for f in findings if not (
        f.get("pattern") == "OPT107" and f.get("workflow_file") in _queue_repeats)]
    _opt96_check_default_branch(findings_doc, default_branch)
    _ground_opt96(findings, drill_poles or poles, _wf_docs,
                  fetch_gaps={str(g.get("workflow_file")) for g in _sample_gaps()})

    jobs_fetch_failures += _measure_opt108_comment_runs(
        client, repo, findings, _all_status_page, wf_by_path, jobs_per_run_by_wf,
        vol_by_wf, job_memo, findings_doc.get("workflow_job_graph"))

    _changed_files: dict[int, list[str] | None] = {}
    _measure_opt39_language_jobs(
        client, repo, findings, sampled_runs_by_wf, jobs_per_run_by_wf,
        vol_by_wf, findings_doc.get("workflow_job_graph"))
    _measure_opt32_path_filters(
        client, repo, findings, sampled_runs_by_wf, _wf_docs,
        changed_files=_changed_files)

    if with_logs:
        _attach_cache_log_evidence(client, repo, findings, jobs_per_run_by_wf)
        if data_dir is not None and pole_logs and not workflow_yaml_skew:
            _ground_opt17_health_intervals(
                findings, pole_logs, data_dir, _wf_docs, jobs_per_run_by_wf,
                req_names if required_checks is not None and required_checks.complete
                else frozenset(),
            )
            from detectors.opt129_docker_build_context import ground as _ground_opt129

            _ground_opt129(
                findings, pole_logs, data_dir, _wf_docs, jobs_per_run_by_wf,
                req_names if required_checks is not None and required_checks.complete
                else frozenset(),
            )

    for _finding in findings:
        _dist = _cache_dist_for_finding(_finding, drill_poles or poles, _wf_docs)
        if _dist is not None:
            _finding["cache_dist"] = _dist
    _cache_candidates = _cache_guard_candidates(findings)
    _cache_usage = _cache_usage_bytes(client, repo, _cache_candidates)
    _cache_guard_changed_files(
        client, repo, _cache_candidates, sampled_runs_by_wf, _changed_files)

    global_long_pole = max(
        ((c.get("long_pole_p50", 0.0) or 0.0) for c in crit_by_wf.values()),
        default=0.0)

    _ground_opt12_duplicate_test_work(
        findings, findings_doc.get("default_branch_push_lane") or {})

    _ladder_jobs: dict[tuple[str, str], str] = {}
    _joint_basis = findings_doc.get(joint.JOINT_SCENARIO_INPUTS_KEY) or {}
    if (_ladder and len(_ladder["checks"]) >= 2
            and set(_joint_basis.get("check_names") or ()) == set(req_names)):
        for check in sorted(req_names):
            mapped = _map_check_to_job(check, crit_by_wf, require_developer_timing=True)
            if mapped is None or mapped in _ladder_jobs:
                _ladder_jobs.clear()
                break
            _ladder_jobs[mapped] = check
    _solo_caps: dict[str, float] = {}
    if _ladder_jobs:
        _solo_caps = joint.required_solo_caps(_ladder, req_names)
        findings_doc["pr_critical_path"]["required_check_ladder"]["solo_caps"] = _solo_caps

    def _ladder_target(finding: dict[str, Any]) -> str | None:
        affected = finding.get("affected_jobs") or []
        if len(affected) != 1 or finding.get("cluster_floor_lever"):
            return None
        workflow = finding.get("workflow_file") or ""
        direct = _ladder_jobs.get((workflow, affected[0]))
        if direct is not None:
            return direct
        matches = [check for (wf, job), check in _ladder_jobs.items()
                   if wf == workflow and _commit_job_node(wf, job) == affected[0]]
        return matches[0] if len(matches) == 1 else None

    _stamp_predecessor_levers(drill_poles, findings, _wf_docs)
    _drop_start_delay_replays(drill_poles, poles, candidates)
    for f in findings:
        wf_path = f.get("workflow_file", "")
        crit = crit_by_wf.get(wf_path, {})
        vol = vol_by_wf.get(wf_path)
        _target = _ladder_target(f)
        sizing_crit = crit
        if _target:
            scoped = sorted((value for job, value in (crit.get("job_p50") or {}).items()
                             if (wf_path, job) in _ladder_jobs), reverse=True)
            if scoped:
                sizing_crit = {**crit, "long_pole_p50": scoped[0],
                               "floor_p50": scoped[1] if len(scoped) > 1 else 0.0}
        _size_finding(f, sizing_crit, vol)
        confirmation = f.get("cache_log_confirmation")
        if isinstance(confirmation, dict):
            misses = int(confirmation.get("misses") or 0)
            hits = int(confirmation.get("hits") or 0)
            if hits and misses <= hits:
                f["wall_clock_p50_s"] = 0.0
                f["runner_min_saving"] = 0.0
                f["tier"] = 2
                f["realization"] = "none"
                f["size_note"] = (
                    "sampled cache hits are at least as common as misses — no "
                    "wall-clock or runner-minute saving is credited")
        if f in _cache_candidates:
            _apply_cache_sizing_guard(
                f, usage_bytes=_cache_usage, changed=_changed_files,
                sampled_runs=sampled_runs_by_wf.get(str(wf_path), []),
                wf_docs=_wf_docs)
        _cap_opt19_wall_clock(f, global_long_pole)
        wc = f.get("wall_clock_p50_s")
        concurrent = _concurrent_workflows(wf_path, events_by_wf, crit_by_wf)
        if concurrent:
            f["concurrent_workflows"] = [
                {"workflow": w, "long_pole_p50_s": round(lp, 1)}
                for w, lp in concurrent
            ]
            f["workflow_long_pole_p50_s"] = round(
                (crit.get("long_pole_p50", 0.0) or 0.0), 1)
            f["workflow_long_pole_event"] = crit.get("event_scope") or "all-events"
            f["workflow_long_pole_runner"] = crit.get("runner_scope") or "all-runners"
        wf_vol = vol_by_wf.get(wf_path)
        if (isinstance(wf_vol, int) and max_pr_vol
                and _volume_is_ci_clean(events_by_wf.get(wf_path))):
            f["workflow_run_share"] = round(wf_vol / max_pr_vol, 3)
            f["workflow_runs_30d"] = wf_vol
        own_check_names = (frozenset({_target}) if _target
                           else frozenset((crit.get("job_p50") or {}).keys()))
        if pr_checks_tuple:
            f["pr_critical_path_s"] = pr_checks_tuple[0][1]
            f["pr_critical_path_check"] = pr_checks_tuple[0][0]
        if isinstance(wc, (int, float)) and wc > 0:
            ctx = WallClockContext(
                workflow=wf_path, crit=crit,
                concurrent=tuple(concurrent),
                affected_jobs=tuple(f.get("affected_jobs") or []),
                events=tuple(sorted(events_by_wf.get(wf_path) or ())),
                pr_checks=pr_checks_tuple, own_check_names=own_check_names,
                pr_check_populations=tuple(pr_check_populations),
                pr_check_populations_complete=tuple(pr_check_population_complete),
                chain_members=_chain_ctx_members, chain_p50_s=_chain_ctx_p50,
                chain_win_s=_chain_ctx_win,
                commit_wall_facts=_commit_facts_for_finding(f))
            _size_opt25_next_step(f, ctx)
            res = size_wall_clock(float(wc), ctx,
                                  cascade=([("within-workflow", bound_within_workflow)] + CASCADE)
                                  if f.get("pattern") in {"OPT96", "OPT131"} else None)
            if res.derivation:
                f["wall_clock_p50_s"] = res.effective_s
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
        act = activity_by_wf.get(wf_path)
        if act is not None:
            f["workflow_activity"] = act
        _lanes = {
            str(lane) for lane in (f.get("workflow_lanes") or []) if str(lane)
        }
        _push_scopes = {
            str(scope) for scope in (f.get("workflow_push_scopes") or []) if str(scope)
        }
        _push_is_non_pr = (
            "push" not in _lanes
            or (bool(_push_scopes)
                and _push_scopes <= {"tag_only", "default_branch_only"}))
        if (_lanes
                and not (_lanes & {"pull_request", "pull_request_target", "merge_group"})
                and _lanes <= {"release", "workflow_dispatch", "repository_dispatch",
                               "schedule", "push", "tag"}
                and _push_is_non_pr):
            f["non_pr_lane"] = True
            _lane_wall = f.get("wall_clock_p50_s")
            if (isinstance(_lane_wall, (int, float))
                    and not isinstance(_lane_wall, bool) and _lane_wall > 0):
                f["wall_clock_uncapped_p50_s"] = f["wall_clock_p50_s"]
                f["wall_clock_p50_s"] = 0.0
                f["tier"] = 2
                f["realization"] = "none"

    for f in findings:
        if f.get("lane") != "push":
            continue
        f["non_pr_lane"] = True
        f["wall_clock_p50_s"] = 0.0
        f["runner_min_saving"] = 0.0
        f["tier"] = 2
        f["realization"] = "none"

    covered_job_savings = _build_covered_job_savings(findings)
    struct_start = max(
        (int(f["id"][1:]) for f in findings
         if f.get("id", "").startswith("f") and f["id"][1:].isdigit()),
        default=0)
    structural = _detect_structural_candidates(
        pr_checks_tuple, pr_check_populations, crit_by_wf, jobs_per_run_by_wf,
        required_checks, events_by_wf, covered_job_savings, struct_start,
        vol_by_wf=vol_by_wf, job_graph=findings_doc.get("workflow_job_graph"),
        job_bimodal_all=job_bimodal_all,
        check_present=check_present, present_n_pr=present_n_pr,
        check_pole_freq=check_pole_freq,
        triaged_fast_workflows=triaged_fast_workflows,
        chain_members=_chain_ctx_members, chain_p50_s=_chain_ctx_p50,
        chain_win_s=_chain_ctx_win,
        wf_docs=_wf_docs, overlap_withheld=_overlap_withheld,
        status_publishers=findings_doc.get("workflow_status_publishers"),
        pr_check_populations_complete=pr_check_population_complete,
        rust_coverage_profile=findings_doc.get("rust_coverage_profile"),
        log_leaf_owners=frozenset(
            (str(entry.get("workflow_file") or ""), str(entry.get("job") or ""),
             str(entry.get("leaf_fix_key") or ""))
            for entry in pole_logs if entry.get("leaf_fix_key")))
    if _overlap_withheld:
        findings_doc[_PARALLEL_STEPS_WITHHELD_DOC_KEY] = _overlap_withheld
    if _opt24_withheld:
        findings_doc[_OPT24_WITHHELD_DOC_KEY] = _opt24_withheld
    findings_doc["structural_analysis_top_n"] = _STRUCTURAL_TOP_N
    for f in structural:
        wf_path = f.get("workflow_file", "")
        crit = crit_by_wf.get(wf_path, {})
        wf_vol = vol_by_wf.get(wf_path)
        if (isinstance(wf_vol, int) and max_pr_vol
                and _volume_is_ci_clean(events_by_wf.get(wf_path))):
            f["workflow_run_share"] = round(wf_vol / max_pr_vol, 3)
            f["workflow_runs_30d"] = wf_vol
        if pr_checks_tuple:
            f["pr_critical_path_s"] = pr_checks_tuple[0][1]
            f["pr_critical_path_check"] = pr_checks_tuple[0][0]
        act = activity_by_wf.get(wf_path)
        if act is not None:
            f["workflow_activity"] = act
    findings.extend(structural)

    _o83_next = max((int(f["id"][1:]) for f in findings
                     if f.get("id", "").startswith("f") and f["id"][1:].isdigit()),
                    default=0)
    findings_doc.setdefault("opt83_withheld_by_gate", {})
    findings_doc.setdefault(_OPT83_WITHHELD_DOC_KEY, [])
    _o83_seen: set[tuple[str, str]] = set()
    for _o83_pole in list((findings_doc.get("pr_critical_path") or {}).get("poles") or []):
        try:
            new = _detect_opt83_parallel_steps(
                [_o83_pole], _wf_docs, crit_by_wf, _o83_next,
                withheld=findings_doc.setdefault("opt83_withheld_by_gate", {}),
                withheld_candidates=findings_doc.setdefault(_OPT83_WITHHELD_DOC_KEY, []),
                seen=_o83_seen, root=root)
        except Exception as e:  # noqa: BLE001 — never take the data pass down
            _o83_p = _o83_pole if isinstance(_o83_pole, dict) else {}
            _o83_wf = str(_o83_p.get("workflow_file") or "")
            _o83_job = _re.sub(r"[`\s]+", " ", str(_o83_p.get("job")
                                                  or _o83_p.get("check") or "")).strip()
            logger.warning("OPT83 detector failed on %s job %s: %s: %s",
                           _o83_wf, _o83_job, type(e).__name__, e)
            _skip_detectors(_o83_wf, ["OPT83"],
                            f"the parallel-steps check failed on job `{_o83_job}` "
                            f"({type(e).__name__})")
            new = []
        for f in new:
            act = activity_by_wf.get(str(f.get("workflow_file") or ""))
            if act is not None:
                f["workflow_activity"] = act
        _o83_next = max(_o83_next, max((int(f["id"][1:]) for f in new), default=_o83_next))
        findings.extend(new)

    _o84_next = max((int(f["id"][1:]) for f in findings
                     if f.get("id", "").startswith("f") and f["id"][1:].isdigit()),
                    default=0)
    _o84_opt82 = [f for f in findings if str(f.get("pattern")) == "OPT82"]
    findings_doc.setdefault("opt84_withheld_by_gate", {})
    findings_doc.setdefault(_OPT84_WITHHELD_DOC_KEY, [])
    step_verdicts: list[dict[str, Any]] = []
    findings_doc[_OPT84_STEP_VERDICTS_DOC_KEY] = step_verdicts
    _o84_seen: set[tuple[str, str]] = set()
    for _o84_pole in list((findings_doc.get("pr_critical_path") or {}).get("poles") or []):
        try:
            new = _detect_opt84_tool_swap(
                [_o84_pole], _wf_docs, findings_doc.get("type_aware_lint"), _o84_opt82,
                _o84_next,
                withheld=findings_doc.setdefault("opt84_withheld_by_gate", {}),
                withheld_candidates=findings_doc.setdefault(_OPT84_WITHHELD_DOC_KEY, []),
                seen=_o84_seen, root=root, step_verdicts=step_verdicts,
                monthly_volume=vol_by_wf)
        except Exception as e:  # noqa: BLE001 — never take the data pass down
            _o84_p = _o84_pole if isinstance(_o84_pole, dict) else {}
            _o84_wf = str(_o84_p.get("workflow_file") or "")
            _o84_job = _re.sub(r"[`\s]+", " ", str(_o84_p.get("job")
                                                  or _o84_p.get("check") or "")).strip()
            logger.warning("OPT84 detector failed on %s job %s: %s: %s",
                           _o84_wf, _o84_job, type(e).__name__, e)
            _skip_detectors(_o84_wf, ["OPT84"],
                            f"the tool-swap check failed on job `{_o84_job}` "
                            f"({type(e).__name__})")
            new = []
        for f in new:
            act = activity_by_wf.get(str(f.get("workflow_file") or ""))
            if act is not None:
                f["workflow_activity"] = act
        _o84_next = max(_o84_next, max((int(f["id"][1:]) for f in new), default=_o84_next))
        findings.extend(new)

    _o106_seen = {(str(f.get("workflow_file") or ""),
                   str((f.get("affected_jobs") or [""])[0]))
                  for f in findings if str(f.get("pattern")) == "OPT106"}
    _o106_next = max((int(f["id"][1:]) for f in findings
                      if f.get("id", "").startswith("f") and f["id"][1:].isdigit()),
                     default=0)
    for _o106_pole in list((findings_doc.get("pr_critical_path") or {}).get("poles") or []):
        try:
            new = _detect_runtime_ts_loader_steps(
                [_o106_pole], _wf_docs, findings_doc.get("type_aware_lint"),
                _o106_next, seen=_o106_seen)
        except Exception as e:  # noqa: BLE001 — never take the data pass down
            _o106_p = _o106_pole if isinstance(_o106_pole, dict) else {}
            _o106_wf = str(_o106_p.get("workflow_file") or "")
            logger.warning("OPT106 loader-step detector failed on %s: %s: %s",
                           _o106_wf, type(e).__name__, e)
            _skip_detectors(_o106_wf, ["OPT106"],
                            f"the runtime-loader step check failed ({type(e).__name__})")
            new = []
        for f in new:
            act = activity_by_wf.get(str(f.get("workflow_file") or ""))
            if act is not None:
                f["workflow_activity"] = act
        _o106_next = max(_o106_next, max((int(f["id"][1:]) for f in new),
                                         default=_o106_next))
        findings.extend(new)

    _o81_poles = list((findings_doc.get("pr_critical_path") or {}).get("poles") or [])
    _o81_unc = list(findings_doc.get(_OPT79_UNCREDITED_DOC_KEY) or [])
    _o81_next = max((int(f["id"][1:]) for f in findings
                     if f.get("id", "").startswith("f") and f["id"][1:].isdigit()),
                    default=0)
    from runner_trial import starsling_can_run, trial_offers

    _trial_jobs = {(o["workflow_file"], o["job"]) for o in trial_offers(findings_doc)}
    for wf_path, jobs_per_run in jobs_per_run_by_wf.items():
        if not jobs_per_run:
            continue
        new = _detect_opt81_runner_size_advisory(
            wf_path, jobs_per_run, crit_by_wf.get(wf_path, {}),
            wf_path in _pr_workflows, _o81_poles, findings, _o81_unc,
            _opt81_multi_label_jobs, _o81_next,
            withheld=findings_doc.setdefault("opt81_withheld_by_gate", {}),
            withheld_candidates=findings_doc.setdefault(_OPT81_WITHHELD_DOC_KEY, []))
        if any((wf_path, f["faster_runner"]["job"]) in _trial_jobs for f in new):
            _o81_gates = findings_doc["opt81_withheld_by_gate"]
            _o81_gates["a2_starsling_trial_is_suggested"] = (
                _o81_gates.get("a2_starsling_trial_is_suggested", 0) + 1)
            new = []
        for f in new:
            f["faster_runner"]["starsling_can_run"] = starsling_can_run(
                f["faster_runner"]["runner_label"], findings_doc)
            act = activity_by_wf.get(wf_path)
            if act is not None:
                f["workflow_activity"] = act
        _o81_next = max(_o81_next, max((int(f["id"][1:]) for f in new), default=_o81_next))
        findings.extend(new)

    for _finding in findings:
        _saving = _finding.get("wall_clock_p50_s")
        if not isinstance(_saving, (int, float)) or _saving <= 0:
            continue
        _target = _ladder_target(_finding)
        if _target:
            _first, _second = _ladder["checks"][:2]
            _cap = _solo_caps[_target]
            _model = _SIZING.get(_finding.get("pattern")) or {}
            _raw = _finding.get("wall_clock_uncapped_p50_s", _saving)
            if _model.get("model") == "direct":
                _raw = max(_raw, float(_model.get("default_s") or 0))
            if _cap < _saving:
                _next = (_second["check"] if _target == _first["check"]
                         else _first["check"])
                _reason = (f"required-check ladder: `{_next}` finishes {_cap:.1f}s before "
                           f"`{_target}` at the median"
                           if _target == _first["check"] else
                           f"required-check ladder: `{_target}` finishes before `{_next}` "
                           "at the median, so speeding it alone saves no merge wait")
                _finding.setdefault("wall_clock_uncapped_p50_s", round(float(_saving), 1))
                _finding.setdefault("wall_clock_derivation", []).append({
                    "bound": "required-check-ladder", "from_s": round(float(_saving), 1),
                    "to_s": round(_cap, 1), "reason": _reason})
                _finding["size_note"] = "; ".join(
                    part for part in (str(_finding.get("size_note") or ""), _reason) if part)
            _finding["wall_clock_p50_s"] = round(min(_saving, _cap), 1)
            _finding["required_check_saving"] = {
                "check": _target, "next_check": (_second["check"] if _target == _first["check"]
                                                  else _first["check"]),
                "cap_s": _cap, "raw_step_s": _raw,
            }
            if _finding["wall_clock_p50_s"] <= 0:
                _finding.update(tier=2, realization="none")
            _saving = _finding["wall_clock_p50_s"]
            if _saving <= 0:
                continue
        if any(isinstance(step, dict) and step.get("bound") == "commit-projection"
               for step in (_finding.get("wall_clock_derivation") or [])):
            continue
        _commit_only_ctx = WallClockContext(
            commit_wall_facts=_commit_facts_for_finding(_finding))
        _bounded = bound_commit_projection(float(_saving), _commit_only_ctx)
        if _bounded.value >= round(float(_saving), 1):
            continue
        _finding.setdefault("wall_clock_uncapped_p50_s", round(float(_saving), 1))
        _finding["wall_clock_p50_s"] = _bounded.value
        _finding.setdefault("wall_clock_derivation", []).append({
            "bound": "commit-projection",
            "from_s": round(float(_saving), 1),
            "to_s": _bounded.value,
            "reason": _bounded.reason,
        })
        _previous_note = str(_finding.get("size_note") or "")
        _finding["size_note"] = (
            f"{_previous_note}; {_bounded.reason}" if _previous_note
            else str(_bounded.reason or ""))
        if _bounded.value <= 0:
            _finding["tier"] = 2
            _finding["realization"] = "none"
    findings_doc["findings"] = findings

    _stamp_off_spine_findings(
        findings, _dropped_non_pr + dropped_non_required,
        [n for n, _ in pr_checks_tuple], crit_by_wf)
    findings = _opt79_demote_uncredited_poles(
        findings, findings_doc.setdefault(_OPT79_UNCREDITED_DOC_KEY, []))
    findings_doc["findings"] = findings

    tiers = ["gh-timing"]
    logs_fetched: int | None = None
    if with_logs:
        tiers.append("job-logs")
        if data_dir is not None:
            logs_fetched = len(pole_logs)
            if pole_logs:
                findings_doc["data_bundle"] = {
                    "logs_dir": str(data_dir.resolve()),
                    "logs": pole_logs,
                }
        dropped = [f for f in findings if f.get("_drop")]
        if dropped:
            findings = [f for f in findings if not f.get("_drop")]
            findings_doc["findings"] = findings
            findings_doc["dropped_unprovable"] = [
                {"id": f.get("id"), "pattern": f.get("pattern"),
                 "affected_jobs": f.get("affected_jobs"), "reason": f["_drop"]}
                for f in dropped
            ]

    cost_spine_events_jobs_by_wf = _clone_events_jobs_by_wf(events_jobs_by_wf)
    cost_spine_jobs_per_run_by_wf = _clone_jobs_per_run_by_wf(jobs_per_run_by_wf)
    cost_spine_triaged_workflows_included: list[str] = []
    cost_spine_triaged_runs_sampled = 0
    cost_spine_triaged_jobs_sampled = 0
    cost_deepen_candidate_workflows: list[str] = []
    cost_deepened_workflows: list[str] = []
    cost_deepen_runs_sampled = 0
    cost_deepen_jobs_sampled = 0
    for wf_path in sorted(triaged_fast_workflows):
        runs = triage_recover_stash.get(wf_path) or []
        if not runs:
            continue
        sample_n = min(shallow_runs, len(runs))
        jobs_per_run: list[list[dict[str, Any]]] = []
        jobs_by_event: dict[str, list[list[dict[str, Any]]]] = {}
        kept, wf_failures = _gather_run_jobs(client, repo, runs[:sample_n],
                                             memo=job_memo)
        _add_cost_spine_fetch_failures(wf_path, wf_failures)
        nr, nj = _accumulate_jobs(kept, jobs_per_run, jobs_by_event)
        if nr <= 0:
            continue
        cost_spine_triaged_runs_sampled += nr
        cost_spine_triaged_jobs_sampled += nj
        cost_spine_jobs_per_run_by_wf[wf_path] = jobs_per_run
        cost_spine_events_jobs_by_wf[wf_path] = jobs_by_event
        cost_spine_triaged_workflows_included.append(wf_path)

    findings_doc["data_sources"] = {
        "tiers_run": tiers,
        "gh_available": True,
        "workflows_analyzed": len(workflows_in_play),
        "runs_sampled": runs_sampled,
        "jobs_sampled": jobs_sampled,
        "jobs_fetch_failures": jobs_fetch_failures,
        "shallow_runs": shallow_runs,
        "max_runs": max_runs,
        "shallow_capped": bool(deepen_stash),
        "capped_workflows": len(deepen_stash),
        "pole_candidates": len(eligible),
        "deepened_workflows": len(deepened),
        "deepen_converged": converged,
        "triaged_fast_workflows": sorted(triaged_fast_workflows),
        "triaged_fast_count": len(triaged_fast_workflows),
        "recovered_fast_workflows": sorted(recovered_workflows),
        "recovered_fast_count": len(recovered_workflows),
        "cost_spine_triaged_workflows_included": sorted(
            cost_spine_triaged_workflows_included),
        "cost_spine_triaged_workflow_count": len(cost_spine_triaged_workflows_included),
        "cost_spine_triaged_runs_sampled": cost_spine_triaged_runs_sampled,
        "cost_spine_triaged_jobs_sampled": cost_spine_triaged_jobs_sampled,
        "logs_fetched": logs_fetched,
        "cache_probe_logs": _opt79_probe_stamp,
        "shard_compile_probe_logs": _opt24_probe_stamp,
        "setup_node_package_json": _opt79_pkg_stamp,
        "workflow_yaml_source": {
            "checkout": workflow_yaml_source.get("checkout", 0),
            "api": workflow_yaml_source.get("api", 0),
        },
        "workflow_yaml_skew": workflow_yaml_skew,
        "merge_queue": _opt98_info,
        "detectors_skipped": sorted(detectors_skipped.values(),
                                    key=lambda e: str(e.get("workflow"))),
        "gh_query_count": client.queries, **usage_fields(),
        "gh_error_count": client.errors,
        "sampled_runs_created_before": created_before,
        "run_list_fetch_failures": run_list_fetch_failures,
        "job_fetch_failures": job_fetch_failures,
        "partial_reason": _partial_reason(client.errors, _sample_gaps()),
        "partial_kind": _partial_kind(client.errors, _sample_gaps()),
    }
    if with_logs and data_dir is not None:
        _cache_poles = [p for p in (drill_poles or poles)
                        if isinstance(p, dict) and isinstance(p.get("cache_dist"), dict)]
        findings_doc["data_sources"]["cache_dist_probe"] = {
            "cache_poles": len(_cache_poles),
            "push_logs_fetched": sum(int(p["cache_dist"].get("push_logs_fetched") or 0)
                                     for p in _cache_poles),
            "pr_logs_reused": sum(int(_as_dict_local(p["cache_dist"].get("pr")).get("n") or 0)
                                  for p in _cache_poles),
        }
    for _wf_path, _crit in crit_by_wf.items():
        _crit["events"] = sorted(events_by_wf.get(_wf_path) or ())
    findings_doc["per_workflow_timing"] = crit_by_wf
    final_volume_workflows = set(vol_by_wf)

    for _f in findings_doc.get("findings") or []:
        _crit = crit_by_wf.get(_f.get("workflow_file", ""), {})
        _stamp_sizing_basis(_f)
        _stamp_tier2_neutrality(_f, _crit)
    _reconcile_tier2_overlap(findings_doc.get("findings") or [])
    finding_seed_workflows = _finding_seed_workflow_paths(findings, workflow_paths)

    def _coverage_fetch_failures(workflows: set[str]) -> int:
        return sum(cost_spine_fetch_failures_by_wf.get(wf, 0) for wf in workflows)

    def _row_workflows_from_spine(spine_obj: dict[str, Any] | None) -> set[str]:
        if not isinstance(spine_obj, dict):
            return set()
        return {
            str(row.get("workflow_file") or "")
            for row in (spine_obj.get("rows") or [])
            if isinstance(row, dict) and str(row.get("workflow_file") or "")
        }

    def _spine_sample_counts_by_wf(spine_obj: dict[str, Any] | None) -> dict[str, int]:
        if not isinstance(spine_obj, dict):
            return {}
        counts: dict[str, int] = {}
        for row in spine_obj.get("rows") or []:
            if not isinstance(row, dict):
                continue
            wf = str(row.get("workflow_file") or "")
            if not wf:
                continue
            try:
                n = int(row.get("sampled_workflow_run_count") or 0)
            except (TypeError, ValueError):
                n = 0
            counts[wf] = min(counts.get(wf, n), n)
        return counts

    def _expected_sampled_runs(wf_path: str) -> int:
        runs = sampled_runs_by_wf.get(wf_path) or triage_recover_stash.get(wf_path) or []
        return min(max_runs, len(runs))

    def _build_cost_spine() -> tuple[dict[str, Any] | None, set[str], set[str]]:
        spine_obj = _build_runner_minute_spine(
            cost_spine_events_jobs_by_wf, cost_spine_jobs_per_run_by_wf, vol_by_wf,
            findings_doc.get("repo_visibility"),
            prior_attempt_jobs_by_wf=prior_attempt_jobs_by_wf,
            workflows_in_play=finding_seed_workflows,
            triaged_workflows_included=cost_spine_triaged_workflows_included,
            coverage_fetch_failures=_coverage_fetch_failures(finding_seed_workflows))
        coverage = set(finding_seed_workflows)
        rows = _row_workflows_from_spine(spine_obj)
        if spine_obj is not None:
            coverage = finding_seed_workflows | (opt57_seed_workflows & rows)
            if coverage != finding_seed_workflows:
                rebuilt_spine = _build_runner_minute_spine(
                    cost_spine_events_jobs_by_wf, cost_spine_jobs_per_run_by_wf,
                    vol_by_wf, findings_doc.get("repo_visibility"),
                    prior_attempt_jobs_by_wf=prior_attempt_jobs_by_wf,
                    workflows_in_play=coverage,
                    triaged_workflows_included=cost_spine_triaged_workflows_included,
                    coverage_fetch_failures=_coverage_fetch_failures(coverage))
                if rebuilt_spine is not None:
                    spine_obj = rebuilt_spine
                    rows = _row_workflows_from_spine(spine_obj)
        return spine_obj, coverage, rows

    spine, coverage_workflows, row_workflows = _build_cost_spine()
    deepened_workflow_set = set(deepened)

    def _cost_deepen_workflow(wf_path: str) -> tuple[int, int, int]:
        nonlocal cost_deepen_runs_sampled, cost_deepen_jobs_sampled
        runs = sampled_runs_by_wf.get(wf_path) or triage_recover_stash.get(wf_path) or []
        if not runs:
            return 0, 0, 0
        if wf_path in deepened_workflow_set:
            return 0, 0, 0
        start = min(shallow_runs, len(runs))
        rest = runs[start:]
        if not rest:
            return 0, 0, 0
        jobs_per_run = cost_spine_jobs_per_run_by_wf.setdefault(wf_path, [])
        jobs_by_event = cost_spine_events_jobs_by_wf.setdefault(wf_path, {})
        kept, wf_failures = _gather_run_jobs(client, repo, rest, memo=job_memo)
        _add_cost_spine_fetch_failures(wf_path, wf_failures)
        nr, nj = _accumulate_jobs(kept, jobs_per_run, jobs_by_event)
        cost_deepen_runs_sampled += nr
        cost_deepen_jobs_sampled += nj
        return nr, nj, wf_failures

    if spine is not None:
        cost_deepen_candidate_workflows = _cost_deepen_candidates_from_spine(spine)
        cost_deepen_spine_dirty = False
        for wf_path in cost_deepen_candidate_workflows:
            nr, _nj, wf_failures = _cost_deepen_workflow(wf_path)
            if nr > 0 or wf_failures > 0:
                cost_deepen_spine_dirty = True
            if nr > 0 and wf_failures == 0 and _coverage_fetch_failures({wf_path}) == 0:
                cost_deepened_workflows.append(wf_path)
        if cost_deepened_workflows:
            logger.info("adaptive sampling: deepened %d bill-pole workflow "
                        "candidate(s) to %d runs",
                        len(cost_deepened_workflows), max_runs)
        if cost_deepen_spine_dirty:
            spine, coverage_workflows, row_workflows = _build_cost_spine()

    if spine is not None:
        final_volume_workflows = coverage_workflows | row_workflows
        findings_doc["runner_minute_spine"] = spine
        _reground_runner_minute_savings(findings_doc.get("findings") or [], spine,
                                        findings_doc.get("workflow_job_graph"))
    else:
        final_volume_workflows = coverage_workflows
    findings_doc["data_sources"]["cost_spine_job_fetch_failures"] = (
        _coverage_fetch_failures(coverage_workflows))
    full_depth_workflows = sorted(set(deepened))
    shallow_remaining_workflows = sorted(set(deepen_stash) - set(deepened))
    cost_spine_full_depth_workflows: list[str] = []
    cost_spine_shallow_workflows: list[str] = []
    if isinstance(findings_doc.get("runner_minute_spine"), dict):
        _spine = findings_doc.get("runner_minute_spine")
        _sample_counts = _spine_sample_counts_by_wf(_spine)
        _row_workflows = _row_workflows_from_spine(_spine)
        for _wf_path in sorted(_row_workflows):
            _expected = _expected_sampled_runs(_wf_path)
            if _expected <= shallow_runs:
                continue
            _sampled = _sample_counts.get(_wf_path, 0)
            if (_sampled >= _expected and
                    cost_spine_fetch_failures_by_wf.get(_wf_path, 0) == 0):
                cost_spine_full_depth_workflows.append(_wf_path)
            else:
                cost_spine_shallow_workflows.append(_wf_path)
        cost_deepened_workflows = sorted(
            set(cost_deepened_workflows) & set(cost_spine_full_depth_workflows))
    findings_doc["data_sources"].update({
        "cost_deepen_candidate_workflows": cost_deepen_candidate_workflows,
        "cost_deepen_candidate_count": len(cost_deepen_candidate_workflows),
        "cost_deepened_workflows": sorted(cost_deepened_workflows),
        "cost_deepened_workflow_count": len(cost_deepened_workflows),
        "cost_deepen_runs_sampled": cost_deepen_runs_sampled,
        "cost_deepen_jobs_sampled": cost_deepen_jobs_sampled,
        "full_depth_workflows": full_depth_workflows,
        "full_depth_workflow_count": len(full_depth_workflows),
        "shallow_remaining_workflows": shallow_remaining_workflows,
        "shallow_remaining_workflow_count": len(shallow_remaining_workflows),
        "cost_spine_full_depth_workflows": cost_spine_full_depth_workflows,
        "cost_spine_full_depth_workflow_count": len(cost_spine_full_depth_workflows),
        "cost_spine_shallow_workflows": cost_spine_shallow_workflows,
        "cost_spine_shallow_workflow_count": len(cost_spine_shallow_workflows),
    })
    _drain = getattr(client, "drain_prefetch", None)
    if _drain is None:
        _note_no_buffer(client, "drain_prefetch")
        leftover = 0
    else:
        leftover = _drain()
    if leftover:
        logger.warning("prefetch: %d response(s) fetched but never consumed — a prefetch "
                       "plan has drifted from its call site (extra gh calls were paid "
                       "for; the sampled data is unaffected)", leftover)
    findings_doc["data_sources"].update(usage_fields())
    if rest_request_budget is not None:
        findings_doc["data_sources"]["request_budget"] = {
            "rest_request_budget": rest_request_budget,
            "max_runs": max_runs,
            "pr_job_list_read_cap": pr_job_list_read_cap,
            "reduced": pr_job_list_read_cap < _PR_SAMPLE_JOB_LIST_READ_CAP,
        }
    findings_doc["data_sources"]["gh_query_count"] = client.queries
    findings_doc["data_sources"]["gh_error_count"] = client.errors
    findings_doc["data_sources"]["run_list_fetch_failures"] = run_list_fetch_failures
    findings_doc["data_sources"]["job_fetch_failures"] = job_fetch_failures
    findings_doc["data_sources"]["prefetch_unconsumed"] = leftover
    findings_doc["data_sources"]["partial_reason"] = _partial_reason(
        client.errors, _sample_gaps(), gave_up=getattr(client, "gave_up", False))
    findings_doc["data_sources"]["partial_kind"] = _partial_kind(
        client.errors, _sample_gaps(), gave_up=getattr(client, "gave_up", False))
    _stamp_budget_exhaustion(findings_doc["data_sources"], client)
    _stamp_auth_interruption(findings_doc["data_sources"], client)
    final_volume_workflows.update(
        str(f.get("workflow_file") or "") for f in findings_doc.get("findings") or []
        if f.get("pattern") == "OPT84")
    findings_doc["per_workflow_monthly_volume"] = {
        wf: vol_by_wf[wf] for wf in sorted(final_volume_workflows) if wf in vol_by_wf
    }
    findings_doc["events_by_wf"] = {
        _wf: sorted(_evs) for _wf, _evs in events_by_wf.items()}
    _commit_clock = findings_doc["pr_critical_path"].get("commit_wall_clock")
    if not isinstance(_commit_clock, dict):
        _commit_clock = _incoming_commit_clock
    if isinstance(_commit_clock, dict):
        _commit_clock = _stamp_commit_queue_work(_commit_clock)
        findings_doc["pr_critical_path"]["commit_wall_clock"] = _commit_clock
        findings_doc.pop("commit_wall_clock", None)
        _cap_code_findings_at_commit_work(
            findings_doc.get("findings") or [],
            _commit_work_budget(_commit_clock))
    findings_doc["pr_critical_path"]["required_check_conditionality"] = (
        _required_check_conditionality(findings_doc))
    _gate_wfs = {str(p.get("workflow_file"))
                 for p in findings_doc["pr_critical_path"].get("poles") or []
                 if p.get("workflow_file")}
    _gate_stats = [s for wf, s in attempt_stats_by_wf.items() if wf in _gate_wfs]
    findings_doc["data_sources"]["attempt_stats"] = {
        "scope": "pr-event runs of gating workflows (all-status slice)",
        "gating_workflows": sorted(_gate_wfs & set(attempt_stats_by_wf)),
        "workflows_missing": sorted(_gate_wfs - set(attempt_stats_by_wf)),
        "pr_event_runs": sum(s["pr_event_runs"] for s in _gate_stats),
        "pr_event_runs_multi_attempt": sum(
            s["pr_event_runs_multi_attempt"] for s in _gate_stats),
        "prior_attempt_gating_minutes": round(
            sum(s["prior_attempt_job_minutes"] for s in _gate_stats), 1),
        "sampled_prs": int(findings_doc["pr_critical_path"].get("sampled_pr_count") or 0),
    }
    _stamp_timing_sources(findings_doc, client, repo, wf_by_path)
    findings_doc["runner_minute_effect_schema"] = 1
    return findings_doc


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--in", dest="input_path", type=Path, required=True)
    p.add_argument("--out", dest="output_path", type=Path, required=True)
    p.add_argument("--repo", default=None,
                   help="owner/name for gh calls. Omit to skip the gh pass "
                        "(findings stay un-sized, rendered qualitatively).")
    p.add_argument("--root", dest="root", type=Path, default=None,
                   help="Repo root on disk (as passed to run.py --root). Workflow "
                        "files are read from here; the gh contents API is the fallback.")
    p.add_argument("--max-runs", type=int, default=20)
    p.add_argument("--min-sample-days", type=int,
                   help="Aim for at least this many elapsed days between sampled "
                        "PR commits, within the existing sampling limits.")
    p.add_argument("--shallow-runs", type=int, default=_SHALLOW_RUNS)
    p.add_argument("--rest-request-budget", type=int, default=None)
    p.add_argument("--time-limit-s", type=int, default=None,
                   help="Start no new GitHub request after this many seconds; the "
                        "output keeps what was measured by then.")
    p.add_argument("--pr-job-list-read-cap", type=int, default=_PR_SAMPLE_JOB_LIST_READ_CAP)
    p.add_argument("--created-before", dest="created_before", default=None,
                   help="ISO-8601 timestamp; sample only runs created at or "
                        "before it (reproducible window). Default: latest runs.")
    p.add_argument("--target", type=int, default=10,
                   help="(orchestrator flag, accepted for contract parity; unused here).")
    p.add_argument("--with-logs", action="store_true",
                   help="Fetch the affected job's logs for cache findings and "
                        "attach the verbatim cache hit/miss line + run link.")
    p.add_argument("--data-dir", dest="data_dir", type=Path, default=None,
                   help="Directory to save the long-pole jobs' raw logs into (the "
                        "data bundle the report/fix-agent reads for the step's "
                        "internal timing). Only used with --with-logs.")
    p.add_argument("--catalog", type=Path, default=None,
                   help="(orchestrator flag, ignored here; scan.py uses it).")
    args = p.parse_args(argv)
    if args.rest_request_budget is not None and args.rest_request_budget < 1:
        p.error("--rest-request-budget must be positive")
    if not 1 <= args.pr_job_list_read_cap <= _PR_SAMPLE_JOB_LIST_READ_CAP:
        p.error("--pr-job-list-read-cap must be between one and the normal sample cap")
    if (args.pr_job_list_read_cap < _PR_SAMPLE_JOB_LIST_READ_CAP
            and args.rest_request_budget is None):
        p.error("--pr-job-list-read-cap below the normal cap needs --rest-request-budget")
    if args.min_sample_days is not None and args.min_sample_days < 1:
        p.error("--min-sample-days must be a positive integer")

    try:
        findings_doc = json.loads(args.input_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        print(f"ERROR: cannot read findings JSON {args.input_path}: {e}", file=sys.stderr)
        return 1

    t0 = time.time()
    findings_doc = collect(findings_doc, args.repo, args.max_runs,
                           with_logs=args.with_logs,
                           created_before=args.created_before,
                           data_dir=args.data_dir,
                           shallow_runs=args.shallow_runs,
                           root=args.root, rest_request_budget=args.rest_request_budget,
                           time_limit_s=args.time_limit_s,
                           pr_job_list_read_cap=args.pr_job_list_read_cap,
                           min_sample_days=args.min_sample_days)
    _capture_bill_gap_workflows(findings_doc)
    timings = findings_doc.setdefault("timings", {})
    timings["gh_timing_s"] = round(time.time() - t0, 2)

    out = args.output_path
    partial = out.with_name(out.name + ".partial")
    partial.write_text(json.dumps(findings_doc, indent=2) + "\n", encoding="utf-8")
    partial.replace(out)
    return 0


if __name__ == "__main__":
    from log_level import configure_logging  # STARSLING_LOG_LEVEL opt-in
    configure_logging()
    sys.modules.setdefault("collect_runs", sys.modules[__name__])
    sys.exit(main())
