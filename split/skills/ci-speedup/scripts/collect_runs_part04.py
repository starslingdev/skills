def _bill_gap_row_summary(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "job_name": row.get("job_name"),
        "runner_label": row.get("runner_label"),
        "billable_equiv_min_per_month": row.get("billable_equiv_min_per_month"),
        "raw_compute_runner_min_per_month": row.get("raw_compute_runner_min_per_month"),
        "sampled_workflow_run_count": row.get("sampled_workflow_run_count"),
        "sampled_job_occurrence_count": row.get("sampled_job_occurrence_count"),
        "occurrence_fraction": row.get("occurrence_fraction"),
        "event_scope": row.get("event_scope"),
        "status_filter": row.get("status_filter"),
        "attempt_filter": row.get("attempt_filter"),
        "volume_filter": row.get("volume_filter"),
        "sample_window_start": row.get("sample_window_start"),
        "sample_window_end": row.get("sample_window_end"),
    }


def _bill_gap_candidates_from_doc(
    doc: dict[str, Any],
    *,
    cap: int = _BILL_GAP_TOP_WORKFLOWS,
) -> list[dict[str, Any]]:
    if cap <= 0:
        return []
    data_sources = doc.get("data_sources") if isinstance(doc, dict) else None
    data_sources = data_sources if isinstance(data_sources, dict) else {}
    tiers_run = data_sources.get("tiers_run")
    if not isinstance(tiers_run, list) or "gh-timing" not in tiers_run:
        return []
    if "cost_spine_job_fetch_failures" not in data_sources:
        return []
    spine = doc.get("runner_minute_spine") if isinstance(doc, dict) else None
    if not isinstance(spine, dict) or spine.get("render_ready") is not True:
        return []
    raw_rows = spine.get("rows")
    if not isinstance(raw_rows, list) or not isinstance(spine.get("totals"), dict):
        return []
    rows = [row for row in raw_rows if isinstance(row, dict)]
    findings = doc.get("findings") if isinstance(doc.get("findings"), list) else []
    covered_workflows = _bill_gap_source_backed_workflows(findings, rows)
    by_workflow: dict[str, dict[str, Any]] = {}
    for row in rows:
        wf = str(row.get("workflow_file") or "").strip()
        billable = _finite_float(row.get("billable_equiv_min_per_month"))
        if not wf or wf in covered_workflows or billable is None or billable <= 0:
            continue
        entry = by_workflow.setdefault(wf, {
            "workflow_file": wf,
            "row_count": 0,
            "billable_equiv_min_per_month": 0.0,
            "raw_compute_runner_min_per_month": 0.0,
            "rows": [],
        })
        entry["row_count"] += 1
        entry["billable_equiv_min_per_month"] += billable
        entry["raw_compute_runner_min_per_month"] += (
            _finite_float(row.get("raw_compute_runner_min_per_month")) or 0.0)
        entry["rows"].append(row)
    candidates: list[dict[str, Any]] = []
    for wf, entry in by_workflow.items():
        top_rows = sorted(
            entry["rows"],
            key=lambda row: (-(_finite_float(row.get("billable_equiv_min_per_month")) or 0.0),
                             str(row.get("job_name") or "")))[:_BILL_GAP_TOP_JOBS]
        candidates.append({
            "workflow_file": wf,
            "rank_basis": "billable_equiv_min_per_month",
            "coverage_reason": "no source-backed Tier-2 finding covers this workflow",
            "row_count": entry["row_count"],
            "billable_equiv_min_per_month": _round3(entry["billable_equiv_min_per_month"]),
            "raw_compute_runner_min_per_month": _round3(entry["raw_compute_runner_min_per_month"]),
            "top_jobs": [_bill_gap_row_summary(row) for row in top_rows],
        })
    return sorted(
        candidates,
        key=lambda item: (-float(item["billable_equiv_min_per_month"]),
                          str(item["workflow_file"])))[:cap]


def _bill_gap_artifact(candidate: dict[str, Any],
                       doc: dict[str, Any]) -> dict[str, Any]:
    ds = doc.get("data_sources") if isinstance(doc.get("data_sources"), dict) else {}
    return {
        "schema": _BILL_GAP_SCHEMA,
        "schema_version": 1,
        "repo": doc.get("repo"),
        "commit_sha": doc.get("commit_sha"),
        "skill_commit_sha": ds.get("skill_commit_sha") or doc.get("skill_commit_sha"),
        "scanned_at": doc.get("scanned_at"),
        "sampled_runs_created_before": ds.get("sampled_runs_created_before"),
        "source": "runner_minute_spine",
        "promotion_contract": (
            "Local discovery feedstock only: this is not a detector and must not "
            "render as a finding or promote a detector without a later "
            "human-reviewed catalog/test PR grounded in real logs or equivalent "
            "deterministic evidence."),
        "candidate": candidate,
    }


def _replace_bill_gap_capture_dir(tmp: Path, dest: Path) -> None:

    def remove_path(path: Path) -> None:
        try:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
        except OSError:
            pass

    if not dest.exists():
        tmp.replace(dest)
        return

    backup = dest.with_name(
        f".{dest.name}.previous-{os.getpid()}-{time.time_ns()}")
    dest.replace(backup)
    try:
        tmp.replace(dest)
    except OSError:
        try:
            backup.replace(dest)
        except OSError:
            pass
        raise
    remove_path(backup)


def _capture_bill_gap_workflows(
    doc: dict[str, Any],
    *,
    gaps_root: Path | None = None,
    cap: int = _BILL_GAP_TOP_WORKFLOWS,
) -> list[Path]:
    candidates = _bill_gap_candidates_from_doc(doc, cap=cap)
    if not candidates:
        return []
    if gaps_root is None:
        gaps_root = _bill_gap_root_default()
    if gaps_root is None:
        return []
    repo_slug = _bill_gap_slug(doc.get("repo") or "repo")
    captured: list[Path] = []
    for candidate in candidates:
        wf = str(candidate.get("workflow_file") or "workflow")
        dest = gaps_root / f"{repo_slug}__{_bill_gap_slug(wf)}"
        tmp = gaps_root / f".{dest.name}.tmp-{os.getpid()}-{time.time_ns()}"
        try:
            tmp.mkdir(parents=True, exist_ok=False)
            artifact = _bill_gap_artifact(candidate, doc)
            (tmp / "bill-gap.json").write_text(
                json.dumps(artifact, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8")
            (tmp / "README.md").write_text(
                "# ci-speedup bill-gap workflow capture\n\n"
                "Maintainer-local feedstock from `runner_minute_spine`. This is "
                "not a detector, not a rendered claim, and not safe to commit.\n",
                encoding="utf-8")
            _replace_bill_gap_capture_dir(tmp, dest)
        except OSError as exc:
            logger.warning("bill-gap capture failed for %s: %s", wf, exc)
            shutil.rmtree(tmp, ignore_errors=True)
            continue
        captured.append(dest)
    if captured:
        logger.info("captured %d bill-gap workflow candidate(s) under %s",
                    len(captured), gaps_root)
    return captured


def _accumulate_jobs(
    kept: list[tuple[dict[str, Any], list[dict[str, Any]]]],
    jobs_per_run: list[list[dict[str, Any]]],
    jobs_by_event: dict[str, list[list[dict[str, Any]]]],
) -> tuple[int, int]:
    nr = nj = 0
    for run, jobs in kept:
        _stamp_run_context(run, jobs)
        ev = str(run.get("event") or "")
        jobs_per_run.append(jobs)
        if ev:
            jobs_by_event.setdefault(ev, []).append(jobs)
        nr += 1
        nj += len(jobs)
    return nr, nj


def _cost_deepen_candidates_from_spine(
    spine: dict[str, Any],
    cap: int = _COST_DEEPEN_TOP_WORKFLOWS,
) -> list[str]:
    if cap <= 0 or not isinstance(spine, dict):
        return []
    rows = spine.get("rows")
    if not isinstance(rows, list):
        return []
    by_workflow: dict[str, float] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        wf = str(row.get("workflow_file") or "")
        billable = _finite_float(row.get("billable_equiv_min_per_month"))
        if not wf or billable is None or billable <= 0:
            continue
        by_workflow[wf] = by_workflow.get(wf, 0.0) + billable
    ranked = sorted(by_workflow.items(), key=lambda item: (-item[1], item[0]))
    return [wf for wf, _total in ranked[:cap]]


def _clone_events_jobs_by_wf(
    events_jobs_by_wf: dict[str, dict[str, list[list[dict[str, Any]]]]],
) -> dict[str, dict[str, list[list[dict[str, Any]]]]]:
    return {
        wf: {event: list(runs) for event, runs in by_event.items()}
        for wf, by_event in events_jobs_by_wf.items()
    }


def _clone_jobs_per_run_by_wf(
    jobs_per_run_by_wf: dict[str, list[list[dict[str, Any]]]],
) -> dict[str, list[list[dict[str, Any]]]]:
    return {wf: list(runs) for wf, runs in jobs_per_run_by_wf.items()}


def _stamp_run_context(run: dict[str, Any], jobs: list[dict[str, Any]]) -> None:
    run_created = run.get("created_at")
    ev = str(run.get("event") or "")
    rid = _run_id(run)
    run_attempt = run.get("run_attempt")
    head_repo = str((run.get("head_repository") or {}).get("full_name") or "")
    head_sha = str(run.get("head_sha") or "")
    head_branch = str(run.get("head_branch") or "")
    pr_number = _run_pr_number(run)
    for job in jobs:
        job["_run_created_at"] = run_created
        job["_run_event"] = ev
        job["_run_id"] = rid
        job["_run_attempt"] = run_attempt
        job["_run_head_repo"] = head_repo
        job["_run_head_sha"] = head_sha
        job["_run_head_branch"] = head_branch
        job["_run_pr_number"] = pr_number


def _crit_for(
    jobs_per_run: list[list[dict[str, Any]]],
    jobs_by_event: dict[str, list[list[dict[str, Any]]]],
) -> tuple[dict[str, Any], list[list[dict[str, Any]]]]:
    dev_event = _developer_event(jobs_by_event)
    crit_runs = jobs_by_event[dev_event] if dev_event else jobs_per_run
    crit = _critical_path(crit_runs)
    crit["event_scope"] = dev_event or "all-events"
    return crit, crit_runs


def _deepen_check_keys(crit: dict[str, Any]) -> list[float]:
    keys = list((crit.get("job_p50") or {}).values())
    keys.append(float(crit.get("long_pole_p95") or 0.0))
    return keys


def _deepen_candidates(crit_by_wf: dict[str, dict[str, Any]],
                       events_by_wf: dict[str, set[str]]) -> set[str]:
    devset = set(_DEVELOPER_EVENTS)
    return {wf for wf, c in crit_by_wf.items()
            if (events_by_wf.get(wf) or set()) & devset
            and (c.get("long_pole_p50") or 0) > 0}


@dataclass(frozen=True)
class _PredecessorStage:
    node: str
    job: dict[str, Any]
    duration_s: float
    margin_s: float
    wait_s: float


@dataclass(frozen=True)
class _ReplayRun:
    needs: dict[str, tuple[str, ...]]
    legs: dict[str, tuple[tuple[float, float], ...]]
    pole: str
    pole_wait: float
    checkouts: dict[str, float]


@dataclass(frozen=True)
class _StartDelayObservation:
    offset_s: float
    stages: list[_PredecessorStage]
    replay: _ReplayRun | None = None

    @property
    def path(self) -> tuple[str, ...]:
        return tuple(stage.node for stage in self.stages)


def _replay_pole_start(run: _ReplayRun, shorten: dict[str, float] | None = None,
                       drop_edge: tuple[str, str] | None = None) -> float:
    shorten = shorten or {}
    finish: dict[str, float] = {}

    def release(node: str) -> float:
        return max((end(parent) for parent in run.needs[node]
                    if (parent, node) != drop_edge), default=0.0)

    def end(node: str) -> float:
        if node not in finish:
            start = release(node)
            cut = shorten.get(node, 0.0)
            finish[node] = max(start + wait + max(dur - cut, 0.0)
                               for wait, dur in run.legs[node])
        return finish[node]

    return release(run.pole) + run.pole_wait


def _replay_gain(runs: list[_ReplayRun | None], *,
                 shorten: dict[str, float] | list[dict[str, float]] | None = None,
                 drop_edge: tuple[str, str] | None = None) -> float | None:
    if not runs or any(run is None for run in runs):
        return None
    per_run = shorten if isinstance(shorten, list) else [shorten or {}] * len(runs)
    gains = []
    for run, cut in zip(runs, per_run):
        if cut is None:
            return None
        gain = _replay_pole_start(run) - _replay_pole_start(run, cut, drop_edge)
        if cut:
            gain = min(gain, max(cut.values()))
        gains.append(max(gain, 0.0))
    return round(statistics.median(gains), 1)


def _replay_run(target_node: str, target: dict[str, Any], origin: Any,
                by_node: dict[str, list[dict[str, Any]]],
                graph: dict[str, dict[str, Any]]) -> _ReplayRun | None:
    needs: dict[str, tuple[str, ...]] = {}
    pending = list(graph[target_node].get("needs") or [])
    while pending:
        node = pending.pop()
        if node in needs:
            continue
        if node not in graph or graph[node].get("reusable"):
            return None
        needs[node] = tuple(graph[node].get("needs") or [])
        pending += needs[node]
    times: dict[str, list[tuple[Any, Any]]] = {}
    for node in needs:
        rows = by_node.get(node) or []
        if not rows:
            return None
        spans = []
        for job in rows:
            begin = _parse_dt(job.get("started_at"))
            end = _parse_dt(job.get("completed_at"))
            if job.get("conclusion") != "success" or begin is None or end is None \
                    or not origin <= begin <= end:
                return None
            spans.append((begin, end))
        times[node] = spans

    def released(parents: tuple[str, ...]) -> Any:
        return max((end for parent in parents for _, end in times[parent]), default=origin)

    legs = {}
    for node, spans in times.items():
        ready = released(needs[node])
        if any(begin < ready for begin, _ in spans):
            return None
        legs[node] = tuple(((begin - ready).total_seconds(), (end - begin).total_seconds())
                           for begin, end in spans)
    started = _parse_dt(target.get("started_at"))
    ready = released(tuple(graph[target_node].get("needs") or []))
    if started is None or started < ready:
        return None
    checkouts = {}
    for node in needs:
        if len(by_node[node]) == 1:
            row = by_node[node][0]
            name = str(row.get("name") or node)
            steps = _step_timeline(row, name, legs[node][0][1])["steps"]
            found = [step["dur_s"] for step in steps if _re.fullmatch(
                r"Run actions/checkout@v[0-9]+(?:\.[0-9]+)*", step["name"])]
            if len(found) == 1:
                checkouts[node] = float(found[0])
    needs[target_node] = tuple(graph[target_node].get("needs") or [])
    return _ReplayRun(needs, legs, target_node, (started - ready).total_seconds(), checkouts)


def _pole_start_delay(
    job_name: str,
    runs: list[list[dict[str, Any]]],
    graph: dict[str, dict[str, Any]],
    workflow: dict[str, Any],
    proved_heads: set[str] | frozenset[str] | None,
) -> dict[str, Any] | None:
    if not any(node.get("needs") for node in graph.values()):
        return None
    observations: list[_StartDelayObservation] = []
    possible = 0
    for jobs in runs:
        targets = [job for job in jobs if job.get("name") == job_name
                   and job.get("conclusion") == "success"]
        if len(targets) != 1:
            continue
        target = targets[0]
        started = _parse_dt(target.get("started_at"))
        if started is None:
            continue
        possible += 1
        proved = _output_matrix_matches(workflow, jobs, proved_heads)
        by_node: dict[str, list[dict]] = defaultdict(list)
        for job in jobs:
            name = str(job.get("name") or "")
            if id(job) in proved:
                matches = [proved[id(job)][0]]
            else:
                matches = [key for key, node in graph.items()
                           if not node.get("output_named_matrix")
                           and ((node.get("name") or key) == name
                                or (not _name_template_is_degenerate(node.get("name") or key)
                                    and _name_template_regex(node.get("name") or key).match(name))
                                or _static_matrix_leg_match(node.get("name") or key,
                                                            node.get("matrix"), name))]
            if len(matches) == 1:
                by_node[matches[0]].append(job)
        node = next((key for key, rows in by_node.items()
                     if any(job is target for job in rows)), None)
        if node is None or graph[node].get("reusable") or not graph[node].get("needs"):
            continue
        target_node = node
        starts = [_parse_dt(job.get("started_at")) for job in jobs
                  if job.get("conclusion") != "skipped"]
        if any(value is None for value in starts):
            continue
        origin = min(starts)
        cursor = started
        stages = []
        seen: set[str] = set()
        pending = graph[node].get("needs")
        while pending and node not in seen:
            seen.add(node)
            candidates = []
            for parent in pending:
                parent_jobs = by_node.get(parent) or []
                if not parent_jobs or graph[parent].get("reusable"):
                    break
                for job in parent_jobs:
                    begin = _parse_dt(job.get("started_at"))
                    end = _parse_dt(job.get("completed_at"))
                    if (job.get("conclusion") != "success" or begin is None
                            or end is None or not origin <= begin <= end <= cursor):
                        break
                    candidates.append((end, parent, job, begin))
                else:
                    continue
                break
            else:
                candidates.sort(key=lambda row: row[0], reverse=True)
                end, parent, job, begin = candidates[0]
                stage_wait = (cursor - end).total_seconds()
                margin = ((end - candidates[1][0]).total_seconds()
                          if len(candidates) > 1 else (end - begin).total_seconds())
                if margin == 0:
                    break  # simultaneous completions cannot identify one last releaser
                stages.append(_PredecessorStage(
                    parent, job, (end - begin).total_seconds(), margin, stage_wait))
                node, cursor = parent, begin
                pending = graph[node].get("needs")
                continue
            break
        if not pending and stages:
            observations.append(_StartDelayObservation(
                (started - origin).total_seconds(), stages,
                _replay_run(target_node, target, origin, by_node, graph)))
    if not observations:
        return None
    path, count = Counter(row.path for row in observations).most_common(1)[0]
    if 2 * count <= possible:
        return None
    same_path = [row for row in observations if row.path == path]
    offset = statistics.median(row.offset_s for row in same_path)
    typical = min(same_path, key=lambda row: abs(row.offset_s - offset))
    predecessors = []
    for index in reversed(range(len(path))):
        stage = typical.stages[index]
        name = str(stage.job.get("name") or stage.node)
        checkout_times = []
        for row in same_path:
            observed = row.stages[index]
            steps = _step_timeline(observed.job, name, observed.duration_s)["steps"]
            checkouts = [step["dur_s"] for step in steps if _re.fullmatch(
                r"Run actions/checkout@v[0-9]+(?:\.[0-9]+)*", step["name"])]
            if len(checkouts) == 1:
                checkout_times.append(checkouts[0])
        predecessors.append({
            "node": stage.node,
            "job": name,
            "job_id": stage.job.get("id"),
            "median_duration_s": round(statistics.median(
                row.stages[index].duration_s for row in same_path), 1),
            "median_wait_after_s": round(statistics.median(
                row.stages[index].wait_s for row in same_path), 1),
            "median_checkout_s": (round(statistics.median(checkout_times), 1)
                                  if len(checkout_times) == count else None),
            "timeline": _step_timeline(stage.job, name, stage.duration_s),
        })
    return {
        "median_start_offset_s": round(offset, 1),
        "median_post_needs_wait_s": round(statistics.median(
            row.stages[0].wait_s for row in same_path), 1),
        "sample_count": count,
        "candidate_count": possible,
        "predecessors": predecessors,
        "replay": [row.replay for row in same_path],
    }


def _start_delay_graph_current(wf: str, current_graph_wfs: set[str],
                               config_era_facts: list[dict[str, Any]]) -> bool:
    return wf in current_graph_wfs or any(
        fact.get("workflow_file") == wf and fact.get("rule") == "post_only_thin"
        for fact in config_era_facts)


def _drop_start_delay_replays(*pole_lists: list[dict[str, Any]]) -> None:
    for poles in pole_lists:
        for pole in poles or []:
            delay = pole.get("start_delay") if isinstance(pole, dict) else None
            if isinstance(delay, dict):
                delay.pop("replay", None)


def _stamp_predecessor_levers(
    poles: list[dict[str, Any]], findings: list[dict[str, Any]],
    workflows: dict[str, Any],
) -> None:
    by_workflow: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for finding in findings:
        if finding.get("pattern") in {"OPT13", "OPT21", "OPT28"}:
            by_workflow[finding.get("workflow_file") or ""].append(finding)
    for pole in poles:
        delay = pole.get("start_delay")
        if not delay:
            continue
        replays = delay.pop("replay", None) or []
        workflow = pole.get("workflow_file") or ""
        specs = (workflows.get(workflow) or {}).get("jobs") or {}
        stages = delay["predecessors"]
        pole_node = replays[0].pole if replays and replays[0] is not None else None
        dependents = [(stages[i + 1]["node"], stages[i + 1]["job"]) if i + 1 < len(stages)
                      else (pole_node, str(pole.get("job") or pole.get("check") or pole_node))
                      for i in range(len(stages))]
        for earlier, stage in enumerate(stages):
            node = stage["node"]
            for finding in by_workflow.get(workflow, []):
                pattern = finding["pattern"]
                names = finding.get("affected_jobs") or []
                matched = node in names or stage["job"] in names
                seconds = None
                if matched and pattern == "OPT28":
                    spec = specs.get(node) or {}
                    checkouts = [step for step in spec.get("steps") or []
                                 if isinstance(step, dict)
                                 and str(step.get("uses") or "").startswith("actions/checkout@")]
                    if (len(checkouts) == 1 and not checkouts[0].get("name")
                            and (checkouts[0].get("with") or {}).get("fetch-depth") in (0, "0")
                            and all(run is not None for run in replays)):
                        seconds = _replay_gain(replays, shorten=[
                            {node: run.checkouts[node]} if node in run.checkouts else None
                            for run in replays])
                elif matched and pattern == "OPT13":
                    ceiling = finding.get("opt13_wall_clock_ceiling_s")
                    if isinstance(ceiling, (int, float)) and ceiling > 0:
                        seconds = _replay_gain(replays, shorten={node: float(ceiling)})
                elif pattern == "OPT21" and dependents[earlier][0]:
                    edge = finding.get("opt21_edge_sizing") or {}
                    dependent = dependents[earlier][0]
                    if edge.get("dependency") == node and edge.get("dependent") == dependent:
                        gain = _replay_gain(replays, drop_edge=(node, dependent))
                        bound = edge["chain_before_s"] - edge["chain_after_s"]
                        seconds = None if gain is None else min(gain, bound)
                if isinstance(seconds, (int, float)) and seconds > 0:
                    lever = {"finding_id": finding["id"], "pattern": pattern,
                             "ceiling_s": round(seconds, 1)}
                    if pattern == "OPT21":
                        lever["edge_to"] = dependents[earlier][1]
                    stage.setdefault("levers", []).append(lever)


def _pole_mapping(check_name: str, crit_by_wf: dict[str, dict[str, Any]],
                  mapping: tuple[str, str] | None,
                  job_graph: dict[str, dict[str, dict[str, Any]]] | None = None,
                  *, require_developer_timing: bool = False,
                  ) -> tuple[str, str] | None:
    if mapping is not None:
        return mapping
    m = _map_check_to_job(
        check_name, crit_by_wf,
        require_developer_timing=require_developer_timing)
    if m is not None:
        return m
    return _check_to_job_node_scanned(check_name, job_graph) if job_graph else None


def _select_pr_floor_workflows(
    crit_by_wf: dict[str, dict[str, Any]],
    events_by_wf: dict[str, set[str]],
) -> list[tuple[float, str, str]]:
    def _qualifying(volume_events: frozenset[str]) -> list[tuple[float, str, str]]:
        out: list[tuple[float, str, str]] = []
        for wf_path, crit in crit_by_wf.items():
            lp_job = str(crit.get("long_pole_job") or "")
            lp_p50 = float(crit.get("long_pole_p50") or 0.0)
            evs = events_by_wf.get(wf_path) or set()
            if (lp_job and lp_p50 > 0 and (evs & volume_events)
                    and _volume_is_ci_clean(evs)):
                out.append((lp_p50, wf_path, lp_job))
        return out

    floor = _qualifying(_PR_VOLUME_EVENTS)
    if not floor:
        floor = _qualifying(_PUSH_VOLUME_EVENTS)
    floor.sort(key=lambda t: -t[0])
    return floor


def _crown_recovery_wf(
    crown: str | None,
    triaged_fast_workflows: "set[str] | list[str] | None",
    job_graph: "dict[str, dict[str, dict[str, Any]]] | None",
    recoverable: "set[str] | dict[str, Any] | None",
) -> str | None:
    if not crown:
        return None
    node = _check_to_job_node_scanned(crown, job_graph) if job_graph else None
    wf = node[0] if node else None
    if not (wf and wf in set(triaged_fast_workflows or ())):
        return None
    if isinstance(recoverable, dict):
        return wf if recoverable.get(wf) else None
    return wf if wf in set(recoverable or ()) else None


_OPT83_TITLE = "Independent Steps on the Long Pole Run One After Another"
_OPT83_FIX_STRATEGY = "run-independent-pole-steps-in-parallel"
_OPT83_MIN_SHARE = 0.15
_OPT83_MIN_STEP_S = 20.0
_OPT83_COMPUTE_CATEGORIES = frozenset({"build", "test", "scan", "package"})
_OPT83_NOT_COMPUTE_RE = _re.compile(
    r"\b(sleep|sleeping|wait|waits|waiting|wait-all|cancel)\b", _re.I)
_OPT83_CEILING_BASIS = (
    "the sum of the candidate steps' p50s minus the slowest one: an upper bound "
    "that assumes every step keeps its solo speed while sharing one runner")
_OPT83_WITHHELD_DOC_KEY = "opt83_withheld_candidates"
_OPT83_VERDICT_GATES = frozenset({
    "pole_not_file_backed",
    "fewer_than_two_qualifying_steps",
    "qualifying_steps_not_adjacent",
    "steps_already_run_in_parallel",
})
_OPT83_HELD_BACK_GATES = frozenset({
    "pole_step_timings_unavailable",
    "pole_step_entries_unreadable",
    "pole_workflow_ambiguous",
    "workflow_yaml_unavailable",
    "pole_job_not_matched_in_yaml",
    "job_has_an_unreadable_parallel_group",
    "measured_step_not_matched_in_yaml",
    "background_is_an_expression",
    "step_uses_runtime_expression",
    "siblings_share_a_cache_or_artifact",
    "sibling_is_an_action",
    "candidate_publishes_deploys_or_uploads",
    "sibling_reads_another_siblings_output",
    "sibling_writes_env_output_or_path",
    "step_changes_directory",
    "siblings_share_a_build_tree",
    "step_condition_depends_on_order",
    "candidate_has_continue_on_error",
    "siblings_share_tool_state",
    "candidate_runs_an_install",
    "job_starts_a_container_or_background_server",
    "separate_job_matrix_job",
    "separate_job_later_step_may_read_moved_output",
    "separate_job_prerequisite_unclassified",
})
_OPT83_INDEPENDENCE_KEYS = (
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
_OPT83_ENV_FILE_RE = _re.compile(r"\bGITHUB_(ENV|OUTPUT|PATH)\b")
_OPT83_PUBLISH_RE = _re.compile(
    r"\b(publish|publishes|deploy|deploys|deployment|upload|uploads|push)\b"
    r"|\b(gh|create|semantic)[-\s]release\b|\bgoreleaser\b"
    r"|\b(s3|gsutil|azcopy)\b.*\b(cp|sync|copy)\b", _re.I)
_OPT83_CD_RE = _re.compile(r"(^|[;&|(\s])(cd|pushd|popd)(\s|$|;)", _re.M)
_OPT83_BUILD_ELSEWHERE_RE = _re.compile(
    r"--prefix\b|--cwd\b|--dir\b|--out-?dir\b|(^|\s)-C\s|(^|[\s=])\.\./|(^|[\s=])/[A-Za-z]",
    _re.I)
_OPT83_COVERAGE_RE = _re.compile(
    r"--cov\b|--coverage\b|-coverprofile\b|\bcoverage run\b|\bnyc\b|\bc8\b")
_OPT83_TOOL_STATE_RES = (
    _re.compile(r"\bcargo\b"),
    _re.compile(r"(^|[\s/])(mvn|mvnw)\b"),
    _re.compile(r"(^|[\s/])(gradle|gradlew)\b"),
    _re.compile(r"\bdotnet\s+(test|build|run|publish)\b"),
    _re.compile(r"(^|[\s/])sbt\b"),
    _re.compile(r"\bswift\s+(test|build)\b"),
    _re.compile(r"\bmix\s+(test|compile)\b"),
    _re.compile(r"\bxcodebuild\b"),
    _OPT83_COVERAGE_RE,
)
_OPT83_FULL_RUNNER_RE = _re.compile(r"\bgo\s+test\b", _re.I)
_OPT83_SEPARATE_SETUP_CATEGORIES = frozenset({"setup", "checkout", "install"})
_OPT83_LIGHTHOUSE_RE = _re.compile(r"\blhci\b|\blighthouse\b", _re.I)
_OPT83_DOCKER_RE = _re.compile(r"(^|[\s;&|(])(docker|podman|docker-compose)\b")
_OPT83_CONTAINER_ACTION_RE = _re.compile(r"^docker://|docker|compose|podman", _re.I)
_OPT83_CACHE_ARTIFACT_RE = _re.compile(
    r"^actions/(cache|upload-artifact|download-artifact)(/(save|restore))?@", _re.I)


def _opt83_step_qualifies(name: str, category: str, p50: float,
                          job_p50: float) -> bool:
    if not name or job_p50 <= 0:
        return False
    if category not in _OPT83_COMPUTE_CATEGORIES:
        return False
    if _NON_WORK_STEP_RE.match(name) or _OPT83_NOT_COMPUTE_RE.search(name):
        return False
    return p50 >= _OPT83_MIN_STEP_S and p50 >= _OPT83_MIN_SHARE * job_p50


def _opt83_may_write_build_output(measured_category: str, step: dict[str, Any]) -> bool:
    if measured_category in ("build", "package"):
        return True
    if step.get("uses"):
        return _step_category(f"Run {step.get('uses')}") in ("build", "package")
    for ln in str(step.get("run") or "").splitlines():
        ln = ln.strip()
        if not ln or _step_category("Run " + ln) not in ("build", "package"):
            continue
        parts = [x for x in _re.split(r"&&|\|\||;|\|", ln) if x.strip()]
        if all(_step_category("Run " + x) not in ("build", "package")
               or (_re.search(r"\btsc\b", x) and "--noEmit" in x) for x in parts):
            continue
        return True
    return False


def _opt83_runs_an_install(step: dict[str, Any]) -> bool:
    for ln in str(step.get("run") or "").splitlines():
        for x in [ln, *_re.split(r"&&|\|\||;|\|", ln)]:
            if x.strip() and _step_category("Run " + x.strip()) == "install":
                return True
    return False


def _opt83_ceiling(p50s: "list[float]") -> float:
    if len(p50s) < 2:
        return 0.0
    return round(sum(p50s) - max(p50s), 1)


def _opt83_match_yaml_job(jobs: dict[str, Any], job_name: str
                          ) -> "tuple[str, dict[str, Any]] | None":
    hits: list[tuple[str, dict[str, Any]]] = []
    for key, spec in jobs.items():
        if not isinstance(spec, dict):
            continue
        display = str(spec.get("name") or key).strip()
        if "${{" in display:
            rx = _re.compile("^" + ".+".join(
                _re.escape(p) for p in _re.split(r"\$\{\{.*?\}\}", display)) + "$")
            ok = bool(rx.match(job_name))
        else:
            ok = job_name == display or job_name.startswith(display + " (")
        if ok:
            hits.append((str(key), spec))
    return hits[0] if len(hits) == 1 else None


def _opt83_effective_wd(step: dict[str, Any], spec: dict[str, Any],
                        doc: dict[str, Any]) -> str:
    def _d(m: Any) -> dict[str, Any]:
        d = m.get("defaults") if isinstance(m, dict) else None
        r = d.get("run") if isinstance(d, dict) else None
        return r if isinstance(r, dict) else {}
    raw = step.get("working-directory",
                   _d(spec).get("working-directory", _d(doc).get("working-directory")))
    if "${{" in str(raw or ""):
        return str(raw).strip()
    norm = _posixpath.normpath(str(raw or ".").strip())
    if norm.startswith("/") or norm == ".." or norm.startswith("../"):
        return "."
    return norm.strip("/") or "."


def _opt83_same_tree(a: str, b: str) -> bool:
    return a == b or a == "." or b == "." or b.startswith(a + "/") or a.startswith(b + "/")


_OPT83_DATABASE_IMAGE_RE = _re.compile(
    r"(?:(?:docker\.io/)?library/)?(?:postgres|mysql|redis)(?::[\w.-]+)?"
)
_OPT83_DATABASE_ACTION_RE = _re.compile(
    r"(?:supercharge/redis-github-action|harmon758/postgresql-action|"
    r"mirromutth/mysql-action)@[\w.-]+"
)
_OPT83_DATABASE_MIN_OVERLAP_S = 10.0
_OPT83_OVERLAP_INSTALL_RE = _re.compile(
    r"(?:npm (?:ci|install)|pnpm install|yarn install|bun install|"
    r"uv sync|pip install -r [\w./-]+)(?: --(?:frozen-lockfile|ignore-scripts|immutable))*"
)


def _opt83_compose_database(root: Path | None, args: list[str]) -> bool:
    if root is None or not args or not _re.fullmatch(r"[\w.-]+", args[-1]):
        return False
    if any(arg not in {"-d", "--wait", "--no-build"} for arg in args[:-1]):
        return False
    if not {"--wait", "-d"}.intersection(args[:-1]):
        return False
    files = [root / name for name in (
        "compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml"
    ) if (root / name).exists()]
    if len(files) != 1 or any(
        (root / name).exists() for name in (
            ".env", "compose.override.yaml", "compose.override.yml",
            "docker-compose.override.yaml", "docker-compose.override.yml"
        )
    ):
        return False
    import yaml

    try:
        path = files[0].resolve()
        if path.parent != root.resolve() or not path.is_file():
            return False
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError):
        return False
    if not isinstance(doc, dict) or set(doc) - {"services", "version", "name"}:
        return False
    services = doc.get("services")
    service = services.get(args[-1]) if isinstance(services, dict) else None
    return (isinstance(service, dict)
            and not (set(service) - {"image", "environment", "ports", "healthcheck"})
            and "${" not in str(service)
            and bool(_OPT83_DATABASE_IMAGE_RE.fullmatch(str(service.get("image", "")))))


def _opt83_database_start(step: dict[str, Any], root: Path | None) -> str | None:
    action = step.get("uses")
    if isinstance(action, str):
        allowed_inputs = {"redis-version", "redis-port", "postgresql version",
                          "postgresql db", "postgresql user", "postgresql password",
                          "mysql version", "mysql database", "mysql user", "mysql password"}
        inputs = step.get("with") or {}
        if (_OPT83_DATABASE_ACTION_RE.fullmatch(action) and isinstance(inputs, dict)
                and set(inputs) <= allowed_inputs):
            return "action"
        return None
    run = str(step.get("run") or "").strip()
    if not _re.fullmatch(r"[\w./:@ =,-]+", run):
        return None
    args = run.split()
    if args[:3] == ["docker", "compose", "up"]:
        return "compose" if _opt83_compose_database(root, args[3:]) else None
    if args[:2] != ["docker", "run"] or "-d" not in args:
        return None
    flags = iter(args[2:-1])
    for flag in flags:
        if flag in {"-d", "--rm"}:
            continue
        if flag not in {"--name", "-p", "--publish", "-e", "--env"}:
            return None
        value = next(flags, None)
        if not value or value.startswith("-") or (flag in {"-e", "--env"} and "=" not in value):
            return None
    return "docker" if _OPT83_DATABASE_IMAGE_RE.fullmatch(args[-1]) else None


def _opt83_database_overlap(
    spec: dict[str, Any], doc: dict[str, Any], root: Path | None,
    measured: dict[str, tuple[str, float]],
) -> tuple[list[str], str] | None:
    top = spec.get("steps")
    if not isinstance(top, list) or spec.get("services") or spec.get("container"):
        return None
    if any("COMPOSE_" in str(scope.get("env") or {}) for scope in (doc, spec)):
        return None
    walk = job_walk(spec)
    names = [_opt79_yaml_step_display(leaf.step) for leaf in walk.leaves]
    for index, (install, start) in enumerate(zip(top, top[1:])):
        if not isinstance(install, dict) or not isinstance(start, dict):
            continue
        if not _OPT83_OVERLAP_INSTALL_RE.fullmatch(str(install.get("run") or "").strip()):
            continue
        if any(set(step) - {"run", "uses", "name", "id", "with", "working-directory"}
               or "$" in str({k: v for k, v in step.items() if k != "name"})
               or _opt83_effective_wd(step, spec, doc) != "."
               or step.get("working-directory") not in (None, ".", "./")
               for step in (install, start)):
            continue
        if any(scope.get("defaults", {}).get("run", {}).get("working-directory")
               not in (None, ".", "./") for scope in (doc, spec)
               if isinstance(scope.get("defaults"), dict)
               and isinstance(scope["defaults"].get("run"), dict)):
            continue
        install_name = _opt79_yaml_step_display(install)
        start_name = _opt79_yaml_step_display(start)
        if any(names.count(name) != 1 or measured.get(name, ("", 0))[1] <= 0
               for name in (install_name, start_name)):
            continue
        kind = _opt83_database_start(start, root)
        if not kind or any(
            _OPT83_DOCKER_RE.search(str(leaf.step.get("run") or ""))
            or _OPT83_CONTAINER_ACTION_RE.search(str(leaf.step.get("uses") or ""))
            or _OPT83_DATABASE_ACTION_RE.fullmatch(str(leaf.step.get("uses") or ""))
            for step in top[:index] if isinstance(step, dict)
            for leaf in job_walk({"steps": [step]}).leaves
        ):
            continue
        step_names = [install_name, start_name]
        start_args = str(start.get("run") or "").split()
        if kind == "compose" and "--wait" not in start_args and index + 2 < len(top):
            wait = top[index + 2]
            if isinstance(wait, dict):
                wait_args = str(wait.get("run") or "").split()
                if (wait_args == ["docker", "compose", "up", "--wait", start_args[-1]]
                        and not set(wait) - {"run", "name", "id"}):
                    wait_name = _opt79_yaml_step_display(wait)
                    if names.count(wait_name) == 1 and measured.get(wait_name, ("", 0))[1] > 0:
                        step_names.append(wait_name)
        install_s, *database_s = [measured[name][1] for name in step_names]
        if min(install_s, sum(database_s)) < _OPT83_DATABASE_MIN_OVERLAP_S:
            return None
        return step_names, kind
    return None


def _opt83_database_finding(
    overlap: tuple[list[str], str], measured: dict[str, tuple[str, float]],
    wf: str, job: str, yaml_key: str, pole: dict[str, Any], index: int,
) -> dict[str, Any]:
    step_names, source = overlap
    install_s, *database_s = [measured[name][1] for name in step_names]
    ceiling = round(min(install_s, sum(database_s)), 1)
    evidence = "Dependency installation and database startup run in sequence on the same runner."
    f = _new_finding(
        "OPT83", "MEDIUM", "Test database startup waits for dependency installation",
        wf, job, evidence, _OPT83_FIX_STRATEGY, _catalog_anchor("OPT83", _OPT83_TITLE),
        index, size_note=f"Up to {ceiling:g}s of overlap from measured step timings.",
        realization="none",
    )
    f.update(
        pattern_class="structural", sizing_basis="uncredited", risk="MEDIUM",
        runner_min_unsized_reason="the overlap has not been benchmarked on the same runner",
        guardrail="Keep the same tests and fail the job if the database is unhealthy.",
        rollout="Compare the wait step and total job time over the same commits.",
        independent_steps={
            "kind": "opt83_database_overlap", "source": source, "job": job,
            "yaml_job": yaml_key, "workflow_file": wf, "pole_check": pole.get("check"),
            "steps": [{"step": name, "category": measured[name][0],
                       "p50_s": measured[name][1]} for name in step_names],
            "ceiling_s": ceiling,
        },
    )
    return f


def _detect_opt83_parallel_steps(
    poles: list[dict[str, Any]],
    wf_docs: dict[str, Any],
    crit_by_wf: dict[str, dict[str, Any]],
    start_idx: int,
    withheld: dict[str, int] | None = None,
    withheld_candidates: list[dict[str, Any]] | None = None,
    seen: "set[tuple[str, str]] | None" = None,
    *, root: Path | None = None,
) -> list[dict[str, Any]]:
    def _no(gate: str, wf: str = "", job: str = "",
            steps: "list[str] | None" = None, **ctx: Any) -> None:
        if withheld is not None:
            withheld[gate] = withheld.get(gate, 0) + 1
        if (withheld_candidates is not None and gate in _OPT83_HELD_BACK_GATES
                and job):
            withheld_candidates.append({"workflow_file": wf, "job": job, "gate": gate,
                                        **({"steps": list(steps)} if steps else {})})
        logger.debug("OPT83 %s %s: withheld by %s%s", wf, job, gate,
                     (" " + " ".join(f"{k}={v!r}" for k, v in ctx.items())) if ctx else "")

    out: list[dict[str, Any]] = []
    seen = set() if seen is None else seen
    for p in poles or []:
        if not isinstance(p, dict):
            _no("pole_not_file_backed")
            continue
        wf = str(p.get("workflow_file") or "")
        job = str(p.get("job") or "")
        if not wf and p.get("ambiguous_workflows"):
            name = job or str(p.get("check") or "")
            if ("", name) in seen:
                continue
            seen.add(("", name))
            _no("pole_workflow_ambiguous", "", name)
            continue
        if not wf or not job:
            _no("pole_not_file_backed")
            continue
        if (wf, job) in seen:
            continue
        seen.add((wf, job))
        raw_steps = p.get("steps")
        steps = ([s for s in raw_steps if isinstance(s, dict)]
                 if isinstance(raw_steps, list) else [])
        _names = [str(s.get("step") or "").strip() for s in steps]
        if steps and (len(steps) != len(raw_steps) or not all(_names)
                      or len(set(_names)) != len(_names)
                      or not all(str(s.get("category") or "").strip() for s in steps)):
            _no("pole_step_entries_unreadable", wf, job)
            continue
        def _finite(v: Any) -> "float | None":
            try:
                x = float(v)
            except (TypeError, ValueError):
                return None
            return x if math.isfinite(x) else None
        job_p50 = _finite(p.get("job_p50_s")) or 0.0
        measured: dict[str, tuple[str, float]] = {}
        unreadable = False
        for s in steps:
            d = _finite(s.get("p50_s"))
            if d is None:
                unreadable = True
                break
            measured[str(s.get("step") or "")] = (str(s.get("category") or ""), d)
        if not steps or job_p50 <= 0 or unreadable:
            _no("pole_step_timings_unavailable", wf, job)
            continue
        qualifying = {n for n, (c, d) in measured.items()
                      if _opt83_step_qualifies(n, c, d, job_p50)}
        doc = wf_docs.get(wf) if isinstance(wf_docs, dict) else None
        jobs = doc.get("jobs") if isinstance(doc, dict) else None
        if not isinstance(jobs, dict):
            _no("workflow_yaml_unavailable" if len(qualifying) >= 2 else
                "fewer_than_two_qualifying_steps", wf, job)
            continue
        hit = _opt83_match_yaml_job(jobs, job)
        if hit is None:
            _no("pole_job_not_matched_in_yaml" if len(qualifying) >= 2 else
                "fewer_than_two_qualifying_steps", wf, job)
            continue
        yaml_key, spec = hit
        walk = job_walk(spec)
        if walk.malformed_groups:
            _no("job_has_an_unreadable_parallel_group" if len(qualifying) >= 2 else
                "fewer_than_two_qualifying_steps", wf, job)
            continue
        overlap = _opt83_database_overlap(spec, doc, root, measured)
        if overlap:
            out.append(_opt83_database_finding(
                overlap, measured, wf, job, yaml_key, p, start_idx + len(out) + 1))
            continue
        if len(qualifying) < 2:
            _no("fewer_than_two_qualifying_steps", wf, job, n=len(qualifying))
            continue
        names = [_opt79_yaml_step_display(lf.step) for lf in walk.leaves]
        by_name: dict[str, list[int]] = {}
        for i, n in enumerate(names):
            if n:
                by_name.setdefault(n, []).append(i)
        if any(len(by_name.get(n, [])) != 1 for n in qualifying):
            _no("measured_step_not_matched_in_yaml", wf, job)
            continue
        cand_idx = {by_name[n][0]: n for n in qualifying}
        if any("${{" in str(lf.step.get("background") or "")
               for lf in walk.leaves[:max(cand_idx) + 1]):
            _no("background_is_an_expression", wf, job)
            continue
        bg = {i for i in cand_idx if walk.leaves[i].background}
        leaf_pos: dict[int, list[int]] = {}
        for i, lf in enumerate(walk.leaves):
            if not lf.in_parallel_group:
                leaf_pos.setdefault(id(lf.step), []).append(i)
        top = spec.get("steps") if isinstance(spec.get("steps"), list) else []
        runs: list[list[int]] = []
        cur: list[int] = []
        for item in top:
            pos = (leaf_pos.get(id(item)) if isinstance(item, dict)
                   and not is_group_step(item) else None)
            i = pos.pop(0) if pos else None
            if i is not None and i in cand_idx and i not in bg:
                cur.append(i)
                continue
            if len(cur) >= 2:
                runs.append(cur)
            cur = []
        if len(cur) >= 2:
            runs.append(cur)
        if not runs:
            if bg:
                _no("steps_already_run_in_parallel", wf, job)
            else:
                _no("qualifying_steps_not_adjacent", wf, job)
            continue
        run = max(runs, key=lambda r: (_opt83_ceiling(
            [measured[cand_idx[i]][1] for i in r]), -r[0]))
        cands = [walk.leaves[i].step for i in run]
        cand_names = [cand_idx[i] for i in run]
        texts = [json.dumps({str(k): v for k, v in s.items()}, sort_keys=True,
                            default=str) for s in cands]
        shared: dict[str, int] = {}
        for s in cands:
            uses = str(s.get("uses") or "")
            if _OPT83_CACHE_ARTIFACT_RE.match(uses):
                w = s.get("with") if isinstance(s.get("with"), dict) else {}
                for k in ("path", "key", "name"):
                    if w.get(k) is not None:
                        v = f"{k}={w.get(k)}"
                        shared[v] = shared.get(v, 0) + 1
        if any(c > 1 for c in shared.values()):
            _no("siblings_share_a_cache_or_artifact", wf, job, cand_names)
            continue
        if any(s.get("uses") for s in cands):
            _no("sibling_is_an_action", wf, job, cand_names)
            continue
        if any(cats_k == "package" or _OPT83_PUBLISH_RE.search(n_k)
               or _OPT83_PUBLISH_RE.search(str(s.get("run") or ""))
               for s, n_k, cats_k in zip(cands, cand_names,
                                         (measured[n][0] for n in cand_names))):
            _no("candidate_publishes_deploys_or_uploads", wf, job, cand_names)
            continue
        ids = [str(s.get("id")) for s in cands if s.get("id")]
        if any(f"steps.{sid}." in texts[k] for k in range(len(cands))
               for sid in ids if str(cands[k].get("id") or "") != sid):
            _no("sibling_reads_another_siblings_output", wf, job, cand_names)
            continue
        if any(_OPT83_ENV_FILE_RE.search(str(s.get("run") or "")) for s in cands[:-1]):
            _no("sibling_writes_env_output_or_path", wf, job, cand_names)
            continue
        if any("${{" in json.dumps({k: v for k, v in s.items() if k not in ("name", "if")},
                                   default=str) for s in cands):
            _no("step_uses_runtime_expression", wf, job, cand_names)
            continue
        if any(_OPT83_CD_RE.search(str(s.get("run") or "")) for s in cands):
            _no("step_changes_directory", wf, job, cand_names)
            continue
        wds = [_opt83_effective_wd(s, spec, doc) for s in cands]
        if any("${{" in w for w in wds):
            _no("step_uses_runtime_expression", wf, job, cand_names)
            continue
        cats = [measured[n][0] for n in cand_names]
        builds = [k for k in range(len(cands)) if _opt83_may_write_build_output(
            cats[k], cands[k])]
        if builds:
            for k in range(len(cands)):
                if _OPT83_BUILD_ELSEWHERE_RE.search(str(cands[k].get("run") or "")):
                    wds[k] = "."
        if any(_opt83_same_tree(wds[b], wds[k]) for b in builds
               for k in range(len(cands)) if k != b):
            _no("siblings_share_a_build_tree", wf, job, cand_names)
            continue
        if any(_opt83_runs_an_install(s) for s in cands):
            _no("candidate_runs_an_install", wf, job, cand_names)
            continue
        if any("if" in s for s in cands):
            _no("step_condition_depends_on_order", wf, job, cand_names)
            continue
        if any(s.get("continue-on-error", False) is not False for s in cands):
            _no("candidate_has_continue_on_error", wf, job, cand_names)
            continue
        runs_txt = [str(s.get("run") or "") for s in cands]
        shared_tool_state = any(
            rx.search(runs_txt[a]) and rx.search(runs_txt[b])
            and _opt83_same_tree(wds[a], wds[b])
            for rx in _OPT83_TOOL_STATE_RES
            for a in range(len(cands)) for b in range(a + 1, len(cands)))
        full_runner_steps = sum(bool(_OPT83_FULL_RUNNER_RE.search(text))
                                for text in runs_txt) >= 2
        container_or_background = (spec.get("services")
                or sum(bool(_OPT83_DOCKER_RE.search(t)) for t in runs_txt) >= 2
                or any(_OPT83_LIGHTHOUSE_RE.search(t) for t in runs_txt)
                or any(_OPT83_DOCKER_RE.search(str(lf.step.get("run") or ""))
                       or _OPT83_CONTAINER_ACTION_RE.search(str(lf.step.get("uses") or ""))
                       for lf in walk.leaves[:max(run) + 1])
                or any(lf.background for lf in walk.leaves[:min(run)]))
        if full_runner_steps and container_or_background:
            _no("job_starts_a_container_or_background_server", wf, job, cand_names)
            continue
        if full_runner_steps and isinstance(spec.get("strategy"), dict):
            _no("separate_job_matrix_job", wf, job, cand_names)
            continue
        cand_ids = [str(s.get("id")) for s in cands if s.get("id")]
        if full_runner_steps and (
                walk.leaves[max(run) + 1:]
                or any(f"steps.{sid}." in json.dumps(spec.get("outputs"), default=str)
                       for sid in cand_ids)):
            _no("separate_job_later_step_may_read_moved_output", wf, job, cand_names)
            continue
        if full_runner_steps and any(
                (measured.get(names[i]) or ("", 0.0))[0]
                not in _OPT83_SEPARATE_SETUP_CATEGORIES
                for i in range(min(run))):
            _no("separate_job_prerequisite_unclassified", wf, job, cand_names)
            continue
        if full_runner_steps:
            p50s = [measured[name][1] for name in cand_names]
            setup_s = round(sum(
                duration for name, (category, duration) in measured.items()
                if name not in cand_names and category in _OPT83_SEPARATE_SETUP_CATEGORIES
            ), 1)
            choices = []
            serial_s = sum(p50s)
            for index, duration in enumerate(p50s):
                finish_s = max(serial_s - duration, setup_s + duration)
                choices.append((serial_s - finish_s, -duration, index, finish_s))
            saving_s, _neg_duration, moved_index, finish_s = max(choices)
            saving_s = round(max(0.0, saving_s), 1)
            if saving_s <= 0:
                _no("siblings_share_tool_state", wf, job, cand_names)
                continue
            moved = cand_names[moved_index]
            runner_added = round(setup_s / 60.0, 4)
            listing = ", ".join(
                f"`{name}` ({duration:.0f}s)" for name, duration in zip(cand_names, p50s))
            evidence = (
                f"`{job}` is a measured long pole ({job_p50:.0f}s). {listing} are "
                "independent checks, but sharing one runner is unsafe because they "
                "share tool state or each uses the runner's cores. Moving "
                f"`{moved}` to a sibling job adds {setup_s:.0f}s of measured setup "
                f"there and re-derives up to {saving_s:.0f}s of merge-wait reduction "
                "(the aggregator job's own pickup comes off it); runner-minute effect: "
                f"added cost, at least +{runner_added:.2f} runner-min per run "
                "(duplicated-setup floor), with one additional concurrent runner.")
            me = _measured_evidence(
                ["Step", "Category", "p50", "Working directory"],
                [[f"`{name}`", measured[name][0], f"{measured[name][1]:.0f}s",
                  f"`{wds[k]}`"] for k, name in enumerate(cand_names)],
                summary=evidence,
                note=("The saving is the serial candidate sum minus the slower of the "
                      "remaining original job and the moved step plus measured setup."))
            f = _new_finding(
                "OPT83", "MEDIUM", "Independent Pole Steps Need Separate Parallel Jobs",
                wf, job, evidence, _OPT83_FIX_STRATEGY,
                _catalog_anchor("OPT83", _OPT83_TITLE), start_idx + len(out) + 1,
                wc_p50=saving_s, rm=None,
                size_note=(f"wall-clock saving up to {saving_s:.0f}s, re-derived from "
                           "measured step p50s; runner-minute effect: added cost, at "
                           f"least +{runner_added:.2f} runner-min per run "
                           "(duplicated-setup floor); one additional concurrent runner"),
                realization="none", measured_evidence=me)
            f["pattern_class"] = "structural"
            f["sizing_basis"] = "measured"
            f["risk"] = "MEDIUM"
            f["runner_minute_effect"] = {
                "direction": "added_cost", "runner_min_per_run": runner_added,
                "additional_concurrent_runners": 1,
            }
            f["fix_strategy_detail"] = (
                "Move the stamped step into its own sibling job, preserve every check, "
                "and add an always() aggregator that requires every upstream result to "
                "be success and keeps the required check name.")
            f["guardrail"] = (
                "Keep every command and input. The always() aggregator must fail unless "
                "every upstream job result is success, including cancellation.")
            f["rollout"] = (
                "Measure both jobs on the same commits; keep the split only if the "
                "wall-clock gain holds and the additional runner-minute cost is accepted.")
            f["independent_steps"] = {
                "kind": "opt83_separate_jobs", "job": job, "yaml_job": yaml_key,
                "workflow_file": wf, "pole_check": str(p.get("check") or ""),
                "job_p50_s": round(job_p50, 1),
                "steps": [{"step": name, "category": measured[name][0],
                           "p50_s": round(measured[name][1], 1),
                           "working_directory": wds[k]}
                          for k, name in enumerate(cand_names)],
                "moved_step": moved, "setup_s": setup_s,
                "parallel_finish_s": round(finish_s, 1),
                "ceiling_s": saving_s,
                "ceiling_basis": ("serial candidate sum minus the slower of the "
                                  "remaining original job and moved step plus setup"),
                "min_share": _OPT83_MIN_SHARE, "min_step_s": _OPT83_MIN_STEP_S,
                "separate_job_reason": "full_runner_compute",
            }
            out.append(f)
            continue
        if shared_tool_state:
            _no("siblings_share_tool_state", wf, job, cand_names)
            continue
        if (spec.get("services")
                or sum(bool(_OPT83_DOCKER_RE.search(t)) for t in runs_txt) >= 2
                or any(_OPT83_LIGHTHOUSE_RE.search(t) for t in runs_txt)):
            _no("siblings_share_tool_state", wf, job, cand_names)
            continue
        if any(_OPT83_DOCKER_RE.search(str(lf.step.get("run") or ""))
               or _OPT83_CONTAINER_ACTION_RE.search(str(lf.step.get("uses") or ""))
               for lf in walk.leaves[:max(run) + 1]) or any(
                   lf.background for lf in walk.leaves[:min(run)]):
            _no("job_starts_a_container_or_background_server", wf, job, cand_names)
            continue
        p50s = [measured[n][1] for n in cand_names]
        ceiling = _opt83_ceiling(p50s)
        listing = ", ".join(f"`{n}` ({d:.0f}s)" for n, d in zip(cand_names, p50s))
        evidence = (
            f"`{job}` is a measured long pole ({job_p50:.0f}s across its steps at "
            f"p50). {len(cands)} of its compute steps run one after another: "
            f"{listing}. The workflow file shows none of them reads another's "
            "outputs, environment or path changes, and none shares a cache, an "
            "artifact or a build tree with another. Run side by side, the job could "
            f"finish at most {ceiling:.0f}s sooner: an UPPER BOUND that assumes each "
            "step keeps its solo speed on one runner. No saving is credited until a "
            "benchmark measures it.")
        me = _measured_evidence(
            ["Step", "Category", "p50", "Working directory"],
            [[f"`{n}`", measured[n][0], f"{measured[n][1]:.0f}s", f"`{wds[k]}`"]
             for k, n in enumerate(cand_names)],
            summary=evidence,
            note=("Per-step p50s are the pole's own decomposition (jobs API steps[] "
                  "timestamps). Independence is read from the workflow YAML, never "
                  "from the timings."))
        f = _new_finding(
            "OPT83", "MEDIUM", _OPT83_TITLE, wf, job, evidence, _OPT83_FIX_STRATEGY,
            _catalog_anchor("OPT83", _OPT83_TITLE), start_idx + len(out) + 1,
            wc_p50=None, rm=None,
            size_note=(f"uncredited. {ceiling:.0f}s (the candidate steps' p50s summed, "
                       "minus the slowest) is an UPPER BOUND, not a forecast; the "
                       "saving needs a benchmark of the job with the steps in a "
                       "`parallel:` group before any number is claimed."),
            realization="none", measured_evidence=me)
        f["pattern_class"] = "structural"
        f["sizing_basis"] = "uncredited"
        f["risk"] = "MEDIUM"
        f["guardrail"] = (
            "Keep every step and what it checks. Re-confirm independence before the "
            "rewrite: no step reads another's outputs, GITHUB_ENV / GITHUB_OUTPUT / "
            "GITHUB_PATH changes, files or cache. Check the runner has the CPU and "
            "memory for them all at once. Each step keeps its own log.")
        f["rollout"] = (
            "One PR that moves the steps into one `parallel:` group. Compare the "
            "job's wall time over the next sampled runs against the serial form; "
            "keep the change only if the measured gain holds, and keep the serial "
            "form on the merge queue until it does.")
        f["independent_steps"] = {
            "kind": "opt83_independent_steps",
            "job": job,
            "yaml_job": yaml_key,
            "workflow_file": wf,
            "pole_check": str(p.get("check") or ""),
            "job_p50_s": round(job_p50, 1),
            "steps": [{"step": n, "category": measured[n][0],
                       "p50_s": round(measured[n][1], 1),
                       "working_directory": wds[k]}
                      for k, n in enumerate(cand_names)],
            "ceiling_s": ceiling,
            "ceiling_basis": _OPT83_CEILING_BASIS,
            "min_share": _OPT83_MIN_SHARE,
            "min_step_s": _OPT83_MIN_STEP_S,
            "independence": {k: True for k in _OPT83_INDEPENDENCE_KEYS},
        }
        out.append(f)
    return out


_OPT84_TITLE = "A Slow Step on the Long Pole Runs a Tool That Has a Native Drop-in"
_OPT84_FIX_STRATEGY = "slow-tool-on-pole-has-native-drop-in"
_OPT84_MIN_SHARE = 0.0
_OPT84_MIN_STEP_S = 20.0
_OPT84_CATEGORIES = frozenset({"scan", "build"})
_OPT84_INSTALL_CATEGORY = "install"
_OPT84_INSTALL_MIN_SHARE = 0.15
_OPT84_TEST_CATEGORY = "test"
_OPT84_TEST_MIN_SHARE = 0.15
_OPT84_CEILING_BASIS = (
    "the step's own measured p50: the most swapping its tool can remove from this "
    "pole, not a forecast of the saving")
_OPT84_WITHHELD_DOC_KEY = "opt84_withheld_candidates"
_OPT84_STEP_VERDICTS_DOC_KEY = "opt84_step_verdicts"
_OPT84_VERDICT_GATES = frozenset({
    "pole_not_file_backed",
    "no_candidate_step",
    "tool_not_in_table",
    "target_already_in_use",
    "tsc_emits_not_in_v1",
    "eslint_reported_by_opt82",
    "install_swap_blocked",
})
_OPT84_HELD_BACK_GATES = frozenset({
    "pole_workflow_ambiguous",
    "pole_step_entries_unreadable",
    "pole_step_timings_unavailable",
    "workflow_yaml_unavailable",
    "pole_job_not_matched_in_yaml",
    "measured_step_not_matched_in_yaml",
    "command_has_expression",
    "command_changes_directory",
    "script_unresolvable",
    "delegated_script_unresolved",
    "package_json_unreadable",
    "candidate_is_an_action",
    "eslint_config_unreadable",
    "typescript_version_unreadable",
    "typescript_project_unreadable",
    "python_config_unreadable",
    "working_directory_unknown",
    "type_aware_lint_scan_missing",
    "type_aware_config_reader_failed",
    "install_layout_unreadable",
})
_OPT84_STEP_GATES = frozenset({
    "measured_step_not_matched_in_yaml", "command_has_expression",
    "command_changes_directory", "script_unresolvable",
    "delegated_script_unresolved", "package_json_unreadable",
    "candidate_is_an_action", "eslint_config_unreadable",
    "typescript_version_unreadable", "typescript_project_unreadable",
    "python_config_unreadable", "working_directory_unknown",
    "install_layout_unreadable",
})


def _opt84_count(withheld: "dict[str, int] | None",
                 withheld_candidates: "list[dict[str, Any]] | None",
                 gate: str, wf: str = "", job: str = "",
                 step: "str | None" = None) -> None:
    if gate not in _OPT84_VERDICT_GATES | _OPT84_HELD_BACK_GATES:
        raise ValueError(f"OPT84 gate {gate!r} is in neither gate set")
    if gate in _OPT84_HELD_BACK_GATES and not job:
        raise ValueError(f"OPT84 held-back gate {gate!r} has no job to list it under")
    if gate in _OPT84_HELD_BACK_GATES and bool(step) != (gate in _OPT84_STEP_GATES):
        raise ValueError(f"OPT84 held-back gate {gate!r} "
                         + ("needs the step it was decided on" if not step
                            else "is pole-level and names no step"))
    if withheld is not None:
        withheld[gate] = withheld.get(gate, 0) + 1
    if withheld_candidates is not None and gate in _OPT84_HELD_BACK_GATES:
        withheld_candidates.append({"workflow_file": wf, "job": job, "gate": gate,
                                    **({"step": step} if step else {})})


_OPT84_DOCS: dict[str, dict[str, "str | None"]] = {
    "prettier": {
        "docs_url": "https://oxc.rs/docs/guide/usage/formatter.html",
        "migration_docs_url":
            "https://oxc.rs/docs/guide/usage/formatter/migrate-from-prettier.html",
    },
    "eslint": {
        "docs_url": "https://oxc.rs/docs/guide/usage/linter.html",
        "migration_docs_url":
            "https://oxc.rs/docs/guide/usage/linter/migrate-from-eslint.html",
    },
    "tsc": {
        "docs_url": "https://devblogs.microsoft.com/typescript/announcing-typescript-7-0/",
        "migration_docs_url": None,
    },
    "install": {
        "docs_url": "https://bun.com/docs/pm/cli/install",
        "migration_docs_url": "https://bun.com/docs/pm/lockfile",
    },
    "test": {
        "docs_url": "https://bun.com/docs/test",
        "migration_docs_url": "https://bun.com/docs/guides/test/migrate-from-jest",
    },
    "oxlint": {
        "docs_url": "https://bun.com/docs/lint",
        "migration_docs_url": "https://bun.com/guides/lint/migrate-from-oxlint",
    },
}
_OPT84_TABLE: dict[str, dict[str, Any]] = {
    "prettier": {"source_tool": "Prettier", "package": "prettier", "target": "oxfmt",
                 "binaries": {"prettier": ("--check", "-c", "--list-different", "-l"),
                              "pretty-quick": ("--check",)},
                 "targets": ("oxfmt",), "target_major": None,
                 "published_range": "~4-30×"},
    "eslint": {"source_tool": "ESLint", "package": "eslint", "target": "oxlint",
               "binaries": {"eslint": ()}, "targets": (),
               "target_major": None, "published_range": "~8-20×"},
    "oxlint": {"source_tool": "oxlint", "package": "oxlint", "target": "bun lint",
               "binaries": {"oxlint": ()}, "targets": (),
               "target_major": None,
               "published_range": "no published range established"},
    "tsc": {"source_tool": "tsc", "package": "typescript", "target": "typescript@7",
            "binaries": {"tsc": ("--noEmit",), "vue-tsc": ("--noEmit",)},
            "targets": (), "target_major": 7,
            "published_range": "8-12× (vendor-stated)"},
    "install": {"source_tool": "npm / pnpm / Yarn install", "package": "",
                "target": "bun install", "binaries": {}, "targets": (),
                "target_major": None,
                "published_range": "5-21× in CI (vendor-stated)"},
    "test": {"source_tool": "Vitest / Jest", "package": "", "target": "bun test",
             "binaries": {"vitest": ("run", "--run"), "jest": ()},
             "targets": (), "target_major": None,
             "published_range": "no suite-wide range established"},
}
_OPT84_INSTALL_VALUE_FLAGS = frozenset({
    "--network-timeout", "--registry", "--cache-folder", "--cache", "--cache-dir",
    "--modules-folder", "--store-dir", "--filter", "-F", "--mutex", "--loglevel",
    "--reporter", "--workspace", "-w", "--network-concurrency",
    "--child-concurrency", "--omit", "--include", "--prefer-offline-dir",
    "--fetch-timeout", "--fetch-retries"})
_OPT84_INSTALL_SUBCOMMANDS = {"npm": ("ci", "clean-install", "install", "i"),
                              "pnpm": ("install", "i")}
_OPT84_INSTALL_HINT_RE = re.compile(
    r"(?<![\w.-])(?:npm\s+(?:ci|clean-install|install|i)|pnpm\s+(?:install|i)"
    r"|yarn)(?![\w.-])")


def _opt84_install_kind(tokens: list[str]) -> "str | None":
    t = list(tokens)
    if not t:
        return None
    b = t[0].rsplit("/", 1)[-1].split("@", 1)[0]
    args = t[1:]
    if b == "bun":
        return "target" if args[:1] and args[0] in ("install", "i", "ci") else None
    if b in _OPT84_INSTALL_SUBCOMMANDS:
        if not args or args[0] not in _OPT84_INSTALL_SUBCOMMANDS[b]:
            return None
        rest = args[1:]
    elif b == "yarn":
        rest = args[1:] if args[:1] == ["install"] else args
    else:
        return None
    if any(a in ("-v", "--version", "-h", "--help") for a in rest):
        return None                         # prints, installs nothing
    skip = False
    for a in rest:
        if skip:
            skip = False
            continue
        flag = a.split("=", 1)[0]
        if flag in ("-g", "--global", "--location"):
            return None
        if a in _OPT84_INSTALL_VALUE_FLAGS:
            skip = True
            continue
        if not a.startswith("-"):
            return None                     # names a package, or is a script
    return "row"


def _opt84_bun_install_flags(tokens: list[str]) -> list[str]:
    out: list[str] = []
    args = list(tokens[1:])
    i = 0
    while i < len(args):
        a = args[i]
        flag, eq, val = a.partition("=")
        if flag == "--omit" and not eq and i + 1 < len(args):
            val, eq = args[i + 1], "="
            i += 1
        if (a in ("--production", "--prod", "-P", "--production=true")
                or (flag == "--omit" and val == "dev")
                or (flag == "--only" and val in ("prod", "production"))):
            want = ["--production"]
        elif (a in ("--no-optional", "--ignore-optional")
              or (flag == "--omit" and val == "optional")):
            want = ["--omit", "optional"]
        elif flag == "--omit" and val == "peer":
            want = ["--omit", "peer"]
        elif a == "--ignore-scripts":
            want = ["--ignore-scripts"]
        else:
            want = []
        if want and not any(out[j:j + len(want)] == want for j in range(len(out))):
            out += want
        i += 1
    return out
_OPT84_FRAMEWORK_PLUGINS = frozenset({
    "react", "react-hooks", "react-refresh", "react-native", "vue", "svelte",
    "angular", "@angular-eslint", "next", "@next/next", "astro", "solid", "qwik",
    "ember", "storybook"})
_OPT84_OXLINT_NATIVE_PLUGINS = frozenset({
    "@typescript-eslint", "typescript-eslint", "unicorn", "import", "import-x",
    "jsdoc", "jsx-a11y", "n", "promise", "jest", "vitest", "@vitest"})


def _opt84_plugin_name(p: str) -> str:
    p = p.strip()
    if p.startswith("eslint-plugin-"):
        return p[len("eslint-plugin-"):]
    if p.startswith("@") and "/eslint-plugin" in p:
        scope, _sep, rest = p.partition("/eslint-plugin")
        return scope + ("/" + rest.lstrip("-") if rest.lstrip("-") else "")
    return p
_OPT84_ESLINT_VALUE_FLAGS = frozenset({
    "-c", "--config", "--ext", "-f", "--format", "--max-warnings", "-o",
    "--output-file", "--rulesdir", "--resolve-plugins-relative-to", "--ignore-path",
    "--ignore-pattern", "--parser", "--parser-options", "--plugin", "--rule", "--env",
    "--global", "--cache-location", "--cache-strategy"})
_OPT84_PRETTIER_VALUE_FLAGS = frozenset({
    "--config", "--ignore-path", "--plugin", "--log-level", "--loglevel",
    "--cache-location", "--cache-strategy", "--parser", "--stdin-filepath"})


def _opt84_gate_for_unresolved(u: dict[str, Any]) -> str:
    kind = str(u.get("kind") or "")
    if kind == "expression":
        return "command_has_expression"
    if kind == "cd":
        return "command_changes_directory"
    if kind == "package_json":
        return "package_json_unreadable"
    if kind == "delegated":
        return ("script_unresolvable" if u.get("tool") in ("node", "tsx", "ts-node")
                else "delegated_script_unresolved")
    return "script_unresolvable"


_OPT84_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh", "fish", "pwsh",
                           "powershell"})
_OPT84_OPAQUE_BINARIES: dict[str, str] = {
    b: "delegated_script_unresolved" for b in (
        "make", "gmake", "just", "task", "pre-commit", "lefthook", "lint-staged",
        "husky", "concurrently", "ng", "nx", "gulp", "grunt", "xo", "standard",
        "docker", "docker-compose", "bazel", "bazelisk")}
_OPT84_NATIVE_LOCAL_EXECUTABLES = frozenset({"configure", "gradlew", "mvnw"})
_OPT84_WRAPPERS = frozenset({"time", "env", "timeout", "xargs", "nice", "nohup",
                             "exec"})
_OPT84_PM_SCRIPT_BUILTINS = {"test": "test", "t": "test", "tst": "test",
                             "start": "start", "stop": "stop", "restart": "restart"}
_OPT84_PM_DIR_FLAGS = frozenset({"-C", "--dir", "--prefix"})
_OPT84_SHELL_TEST_OPS = frozenset({
    "-a", "-b", "-c", "-d", "-e", "-f", "-g", "-h", "-k", "-n", "-o", "-p", "-r",
    "-s", "-t", "-u", "-w", "-x", "-z", "-L", "-S", "-G", "-O", "-N", "-nt", "-ot",
    "-ef", "-eq", "-ne", "-lt", "-le", "-gt", "-ge", "=", "==", "!=", "!", "<", ">"})


def _opt84_unwrap(tokens: list[str]) -> "list[str] | None":
    b = tokens[0].rsplit("/", 1)[-1]
    t = list(tokens[1:])

    def _flags(no_value: "frozenset[str]", with_value: "frozenset[str]",
               long_eq: "frozenset[str]" = frozenset()) -> bool:
        while t and t[0].startswith("-") and t[0] != "-":
            f = t.pop(0)
            if f == "--":
                return True
            if f in no_value or f.split("=", 1)[0] in long_eq:
                continue
            if f in with_value and t:
                t.pop(0)
                continue
            return False
        return True

    if b == "xargs":
        return None
    if b == "nohup":
        pass
    elif b == "time":
        if not _flags(frozenset({"-p", "-v", "--verbose", "--portability"}),
                      frozenset()):
            return None
    elif b == "exec":
        if not _flags(frozenset({"-c", "-l", "-cl", "-lc"}), frozenset({"-a"})):
            return None
    elif b == "nice":
        if t and _re.fullmatch(r"-\d+", t[0]):
            t.pop(0)
        elif not _flags(frozenset(), frozenset({"-n", "--adjustment"}),
                        frozenset({"--adjustment"})):
            return None
    elif b == "timeout":
        if not _flags(frozenset({"--preserve-status", "--foreground", "-v",
                                 "--verbose"}),
                      frozenset({"-s", "--signal", "-k", "--kill-after"}),
                      frozenset({"--signal", "--kill-after"})):
            return None
        if not t or not _re.fullmatch(r"\d+(?:\.\d+)?[smhd]?", t[0]):
            return None
        t.pop(0)
    elif b == "env":
        while t and (t[0] in ("-", "-i", "--ignore-environment")
                     or t[0].startswith("--unset=") or t[0] in ("-u", "--unset")):
            f = t.pop(0)
            if f in ("-u", "--unset") and t:
                t.pop(0)
        if t and t[0].startswith("-"):
            return None                       # `-S`, `-C`, ...: not read
        while t and _re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", t[0]):
            t.pop(0)
    return t or None


_OPT84_COREPACK_SHIMS = frozenset({"npm", "npx", "pnpm", "pnpx", "yarn", "yarnpkg"})
_OPT84_NON_JS_WRAPPER_HOSTS = frozenset({"uv", "poetry", "pipx", "bundle"})
_OPT84_UV_RUN_FLAGS = (
    frozenset({"--frozen", "--locked", "--no-sync", "--all-extras", "--isolated",
               "--no-project", "--active", "--no-dev", "--all-packages", "--exact",
               "--no-editable", "--offline", "--no-cache", "--script", "-q",
               "--quiet", "-v", "--verbose", "--all-groups", "--only-dev"}),
    frozenset({"--with", "--with-requirements", "--with-editable", "--python",
               "-p", "--package", "--extra", "--group", "--no-group", "--only-group",
               "--env-file", "--from", "--index", "--default-index", "--index-url",
               "--extra-index-url", "--cache-dir"}),
    frozenset({"--directory", "--project"}))
_OPT84_PIPX_RUN_FLAGS = (
    frozenset({"--no-cache", "--verbose", "-v", "--quiet", "-q", "--system-site-packages"}),
    frozenset({"--spec", "--python", "--pip-args", "--index-url", "-i"}),
    frozenset())
_OPT84_SUDO_FLAGS = (
    frozenset({"-E", "-H", "-n", "-S", "-k", "-b", "-P", "--preserve-env",
               "--non-interactive", "--stdin", "--set-home"}),
    frozenset({"-u", "--user", "-g", "--group", "-p", "--prompt", "-h", "--host",
               "-C", "--close-from", "-T", "--command-timeout"}),
    frozenset({"-D", "--chdir"}))
_OPT84_DOAS_FLAGS = (frozenset({"-n", "-s"}), frozenset({"-u", "-C"}), frozenset())
_OPT84_INTERPRETERS = frozenset({"python", "python3", "python2", "pypy", "pypy3"})


def _opt84_strip_flags(t: list[str], flags: "tuple[frozenset[str], ...]",
                       ) -> "tuple[list[str] | None, str | None]":
    no_value, with_value, chdir = flags
    t = list(t)
    while t and t[0].startswith("-") and t[0] != "-":
        f = t.pop(0)
        if f == "--":
            break
        name = f.split("=", 1)[0]
        if name in chdir:
            return None, "working_directory_unknown"
        if f in no_value or (name in no_value | with_value and "=" in f):
            continue
        if f in with_value and t:
            t.pop(0)
            continue
        return None, "script_unresolvable"
    return t, None


def _opt84_wrapped(tokens: list[str]) -> "tuple[str, Any] | None":
    t = list(tokens)
    if not t:
        return None
    b = t[0].rsplit("/", 1)[-1]
    sub = t[1] if len(t) > 1 else ""

    def _inner(rest: "list[str] | None", gate: "str | None") -> "tuple[str, Any]":
        if rest is None:
            return "hold", gate or "script_unresolvable"
        return ("expand", rest) if rest else ("hold", "script_unresolvable")

    if b in _OPT84_WRAPPERS:
        inner = _opt84_unwrap(t)
        return ("expand", inner) if inner else ("hold", "script_unresolvable")
    if b == "sudo":
        return _inner(*_opt84_strip_flags(t[1:], _OPT84_SUDO_FLAGS))
    if b == "doas":
        return _inner(*_opt84_strip_flags(t[1:], _OPT84_DOAS_FLAGS))
    if b == "corepack":
        pm = sub.split("@", 1)[0]
        return ("expand", [pm, *t[2:]]) if pm in _OPT84_COREPACK_SHIMS else None
    if b == "uv":
        if sub == "run":
            return _inner(*_opt84_strip_flags(t[2:], _OPT84_UV_RUN_FLAGS))
        if sub == "tool" and t[2:3] == ["run"]:
            return _inner(*_opt84_strip_flags(t[3:], _OPT84_UV_RUN_FLAGS))
        if sub.startswith("-"):
            return "hold", ("working_directory_unknown"
                            if sub.split("=", 1)[0] in _OPT84_UV_RUN_FLAGS[2]
                            else "script_unresolvable")
        return None
    if b == "uvx":
        return _inner(*_opt84_strip_flags(t[1:], _OPT84_UV_RUN_FLAGS))
    if b == "poetry":
        if sub == "run":
            return _inner(*_opt84_strip_flags(t[2:], (frozenset(), frozenset(),
                                                      frozenset())))
        if "run" in t[2:] and sub.startswith("-"):
            return "hold", ("working_directory_unknown"
                            if sub.split("=", 1)[0] in ("-C", "--directory", "-P",
                                                        "--project")
                            else "script_unresolvable")
        return None
    if b == "pipx":
        return (_inner(*_opt84_strip_flags(t[2:], _OPT84_PIPX_RUN_FLAGS))
                if sub == "run" else None)
    if b == "bundle":
        return (_inner(*_opt84_strip_flags(t[2:], (frozenset({"--keep-file-descriptors"}),
                                                   frozenset({"--gemfile"}),
                                                   frozenset())))
                if sub == "exec" else None)
    if b == "cargo":
        i = 2 if sub.startswith("+") else 1      # `cargo +nightly run`
        return ("hold", "script_unresolvable") if t[i:i + 1] == ["run"] else None
    if b == "deno":
        if sub in ("task", "eval"):
            return "hold", ("delegated_script_unresolved" if sub == "task"
                            else "script_unresolvable")
        if sub == "run":
            rest = [a for a in t[2:] if not a.startswith("-")]
            if rest and rest[0].startswith("npm:"):
                pkg = rest[0][len("npm:"):]
                name = pkg.rsplit("@", 1)[0] if pkg.rfind("@") > 0 else pkg
                return "expand", [name, *t[t.index(rest[0]) + 1:]]
            return "hold", "script_unresolvable"
        return None
    if b in _OPT84_INTERPRETERS:
        i = 1
        while i < len(t) and t[i].startswith("-") and t[i] != "-":
            if t[i] in ("-m", "-c"):
                return None            # a module or inline code: a plain leaf
            i += 2 if t[i] in ("-W", "-X") else 1
        return ("hold", "script_unresolvable") if i < len(t) and t[i] != "-" else None
    return None


def _opt84_pm_script_call(lf: dict[str, Any]) -> "tuple[str, str, list[str]] | None":
    t = list(lf.get("tokens") or [])
    if t and t[0] in ("npm", "pnpm"):
        i = 1
        while i < len(t) and t[i].startswith("-") and t[i] != "--":
            i += 1
        if i < len(t) and t[i] in _OPT84_PM_SCRIPT_BUILTINS:
            return t[0], _OPT84_PM_SCRIPT_BUILTINS[t[i]], t[i + 1:]
        return None
    if (t and lf.get("runner") == "yarn" and t[0] in _OPT84_PM_SCRIPT_BUILTINS
            and not (t[0] == "test" and any(a in _OPT84_SHELL_TEST_OPS
                                            for a in t[1:]))):
        return "yarn", _OPT84_PM_SCRIPT_BUILTINS[t[0]], t[1:]
    return None


def _opt84_opaque_leaf(lf: dict[str, Any]) -> "tuple[str, str] | None":
    import shlex
    t = list(lf.get("tokens") or [])
    if not t:
        return None
    if t[0].startswith("("):
        return "hold", "command_changes_directory"      # a subshell
    if t[0] in ("npm", "pnpm", "yarn", "bun"):
        head = t[:t.index("--")] if "--" in t else t
        if any(a.split("=", 1)[0] in _OPT84_PM_DIR_FLAGS for a in head[1:]):
            return "hold", "working_directory_unknown"
    call = _opt84_pm_script_call(lf)
    if call is not None:
        pm, name, args = call
        return "expand", shlex.join([pm, "run", name, *args])
    b = t[0].rsplit("/", 1)[-1]
    wrapped = _opt84_wrapped(t)
    if wrapped is not None:
        return (("expand", shlex.join(wrapped[1])) if wrapped[0] == "expand"
                else ("hold", str(wrapped[1])))
    if b in _OPT84_SHELLS:
        return "hold", "script_unresolvable"
    if b in _OPT84_OPAQUE_BINARIES:
        return "hold", _OPT84_OPAQUE_BINARIES[b]
    if ((t[0].endswith(".sh") or t[0].startswith(("./", "../")) or "/" in t[0])
            and b not in _OPT84_NATIVE_LOCAL_EXECUTABLES):
        return "hold", "script_unresolvable"     # a script or executable by path
    return None


_OPT84_MAX_LEAF_EXPANSIONS = 50


def _opt84_expand_leaves(leaves: list[dict[str, Any]],
                         scripts_by_dir: dict[str, dict[str, str]],
                         scripts_unreadable: "frozenset[str]",
                         walk_complete: bool = True,
                         ) -> "tuple[list[dict[str, Any]], str | None]":
    out: list[dict[str, Any]] = []
    gates: list[str] = []
    seen: set[tuple[str, str]] = set()
    budget = _OPT84_MAX_LEAF_EXPANSIONS
    queue = [(lf, 0) for lf in leaves]
    while queue:
        lf, depth = queue.pop(0)
        if _opt84_classify(lf["tokens"])[0] is not None:
            out.append(lf)
            continue
        op = _opt84_opaque_leaf(lf)
        if op is None:
            out.append(lf)
            continue
        if op[0] == "hold":
            gates.append(op[1])
            continue
        key = (str(lf.get("wd")), op[1])
        if (lf.get("wd") is None or key in seen or budget <= 0
                or depth >= _OPT82_MAX_SCRIPT_DEPTH):
            gates.append("command_changes_directory" if lf.get("wd") is None
                         else "script_unresolvable")
            continue
        seen.add(key)
        budget -= 1
        sub = _resolve_run_leaves(op[1], str(lf["wd"]), scripts_by_dir,
                                  scripts_unreadable,
                                  chain=list(lf.get("chain") or []),
                                  runner=str(lf.get("runner") or "npx"),
                                  walk_complete=walk_complete)
        if sub.unresolved:
            first = next((u for u in sub.unresolved if u.get("kind") == "cd"),
                         sub.unresolved[0])
            gates.append(_opt84_gate_for_unresolved(first))
            continue
        tr = lf.get("task_runner")
        queue[:0] = [({**c, "task_runner": tr} if tr and not c.get("task_runner")
                      else c, depth + 1) for c in sub.leaves]
    if gates:
        return out, ("command_changes_directory"
                     if "command_changes_directory" in gates else gates[0])
    return out, None


_OPT84_ACTION_WORDS = ("eslint", "prettier", "oxlint", "oxfmt", "lint", "format",
                       "tsc", "typecheck", "type-check")


_OPT84_KNOWN_ACTION_PREFIXES = (
    "actions/", "github/codeql-action/", "docker/", "pnpm/action-setup",
    "oven-sh/setup-bun", "swatinem/rust-cache", "dtolnay/", "cygwin/", "msys2/",
    "actions-rust-lang/", "ruby/setup-ruby", "astral-sh/", "rustsec/",
    "embarkstudios/", "taiki-e/", "obi1kenobi/")


_OPT84_NON_JS_TOOLS = frozenset({
    "cargo", "cross", "rustup", "rustc", "cmake", "ninja", "meson", "go",
    "mvn", "mvnw", "gradle", "gradlew", "configure", "dotnet", "msbuild", "swift",
    "xcodebuild", "rake", "pip", "pip3", "ctest", "flutter", "dart", "mix",
    "stack", "cabal", "zig",
}) - frozenset(_OPT84_OPAQUE_BINARIES)
_OPT84_MAX_UNWRAP = 8


def _opt84_runs_only_non_js(cmd: str) -> bool:
    segs = [s.strip() for s in _OPT82_SEGMENT_SPLIT_RE.split(cmd or "") if s.strip()]
    if not segs:
        return False
    for seg in segs:
        toks = _opt82_tokens(seg)
        while toks and toks[0] in _RL_SHELL_KEYWORDS:
            toks = toks[1:]
        if not toks or "@" in toks[0]:
            return False
        from python_tool_swap import classify as classify_python

        if classify_python(toks)[0] is not None:
            return False
        for _ in range(_OPT84_MAX_UNWRAP):
            w = _opt84_wrapped(toks)
            if w is None:
                break
            if w[0] != "expand":
                return False
            toks = list(w[1])
            while toks and _re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", toks[0]):
                toks = toks[1:]
            if not toks or "@" in toks[0]:
                return False
        else:
            return False
        b = toks[0].rsplit("/", 1)[-1]
        if b not in _OPT84_NON_JS_TOOLS and b not in _OPT84_NON_JS_WRAPPER_HOSTS:
            return False
    return True


def _opt84_action_may_swap(step: dict[str, Any]) -> bool:
    uses = str(step.get("uses") or "")
    label = (uses + " " + str(step.get("name") or "")).lower()
    if any(w in label for w in _OPT84_ACTION_WORDS):
        return True
    return not uses.split("@", 1)[0].lower().startswith(_OPT84_KNOWN_ACTION_PREFIXES)


def _opt84_leaf_tokens(tokens: list[str]) -> list[str]:
    t = list(tokens)
    if len(t) > 1 and t[0] in ("pnpm", "bun") and t[1] not in _OPT82_PM_BUILTINS:
        t = t[1:]
    return t


def _opt84_binary(tokens: list[str]) -> str:
    return tokens[0].rsplit("/", 1)[-1].split("@", 1)[0] if tokens else ""


_OPT84_TEST_WATCH_FLAGS = frozenset({"--watch", "--watchAll"})
_OPT84_TEST_NO_RUN_FLAGS = frozenset({
    "--listTests", "--showConfig", "--clearCache", "--init",
    "--version", "--help", "-h", "-v"})
_OPT84_VITEST_NO_RUN_COMMANDS = frozenset({"bench", "dev", "list", "related", "watch"})


def _opt84_test_runs_no_suite(binary: str, args: list[str]) -> bool:
    if binary == "vitest" and args[:1] and args[0] in _OPT84_VITEST_NO_RUN_COMMANDS:
        return True
    watch = _OPT84_TEST_WATCH_FLAGS | ({"-w"} if binary == "vitest" else set())
    for a in args:
        flag, eq, value = a.partition("=")
        if flag in _OPT84_TEST_NO_RUN_FLAGS:
            return True
        if flag in watch and not (eq and value.lower() == "false"):
            return True
    return False


def _opt84_classify(tokens: list[str]) -> "tuple[str | None, str | None]":
    from python_tool_swap import classify as classify_python

    python = classify_python(tokens)
    if python[0] is not None:
        return python
    if _opt84_binary(tokens) == "bun" and tokens[1:2] == ["test"]:
        return "test", "target"
    if _opt84_binary(tokens) == "bun" and tokens[1:2] == ["lint"]:
        return "oxlint", "target"           # Bun's linter (the resolver keeps
    k = _opt84_install_kind(tokens)
    if k is not None:
        return "install", k
    t = _opt84_leaf_tokens(tokens)
    b = _opt84_binary(t)
    args = t[1:]
    for row, spec in _OPT84_TABLE.items():
        if b in spec["targets"]:
            return row, "target"
        if b not in spec["binaries"]:
            continue
        if row == "test" and _opt84_test_runs_no_suite(b, args):
            continue
        if row == "tsc":
            low = [a.lower() for a in args]
            no_emit = None
            for i, a in enumerate(low):
                if a in ("--noemit", "-noemit"):
                    no_emit = not (i + 1 < len(low) and low[i + 1] == "false")
            build_flags = {"--build", "-b", "-build"}
            if build_flags.intersection(low):
                if (b == "tsc" and low[0] in build_flags
                        and all(not a.startswith("-") for a in args[1:])):
                    return row, "build_project"
                return row, "emits"
            if b == "vue-tsc":
                return (row, "row") if no_emit else (None, None)
            if no_emit is False:
                return row, "emits"
            if no_emit:
                return row, "row"
            if not args or (len(args) == 2 and low[0] in ("-p", "--project", "-project")
                            and not args[1].startswith("-")):
                return row, "project"
            return row, "emits"
        need = spec["binaries"][b]
        if not need or any(a in need for a in args):
            return row, "row"
    return None, None


def _opt84_walk_up(block: dict[str, Any], wd: str) -> list[tuple[str, str]]:
    scripts = block.get("package_scripts") or {}
    unreadable = {str(u) for u in (block.get("package_scripts_unreadable") or [])}
    complete = block.get("truncated") is False
    out: list[tuple[str, str]] = []
    d = wd or ""
    read_below = False
    while True:
        if d in unreadable:
            state = "unreadable"
        elif isinstance(scripts.get(d), dict):
            state = "read"
        elif d and any(seg.startswith(".") or seg in _RL_UNWALKED_DIRS
                       for seg in d.split("/")):
            state = "unknown"
        elif d and not complete and not read_below:
            state = "unknown"
        else:
            state = "none"
        out.append((d, state))
        read_below = read_below or state == "read"
        if not d:
            return out
        d = _posixpath.dirname(d)


def _opt84_declared(block: dict[str, Any], wd: str, package: str) -> bool:
    versions = block.get("tool_versions") or {}
    return any(isinstance(versions.get(d), dict) and package in versions[d]
               for d, _state in _opt84_walk_up(block, wd))


def _opt84_any_row(leaves: list[dict[str, Any]]) -> bool:
    return any(_opt84_classify(lf.get("tokens") or [])[1] in ("row", "project", "build_project")
               for lf in leaves)


_OPT84_VERSION_UNREADABLE: Any = object()
_OPT84_CATALOG_UNREADABLE = "catalog: (pnpm-workspace.yaml unreadable)"


def _opt84_version(block: dict[str, Any], wd: str, package: str) -> Any:
    versions = block.get("tool_versions") or {}
    for d, state in _opt84_walk_up(block, wd):
        spec = (versions.get(d) or {}).get(package) if isinstance(
            versions.get(d), dict) else None
        if isinstance(spec, str):
            if spec.strip().startswith("catalog:"):
                name = spec.strip()[len("catalog:"):].strip() or "default"
                cats = block.get("pnpm_catalogs")
                cat = cats.get(name) if isinstance(cats, dict) else None
                got = cat.get(package) if isinstance(cat, dict) else None
                if isinstance(got, str):
                    return got
                return (_OPT84_CATALOG_UNREADABLE
                        if block.get("pnpm_catalogs_unreadable") else None)
            return spec
        if state in ("unreadable", "unknown"):
            return _OPT84_VERSION_UNREADABLE
    return None


def _opt84_major(spec: "str | None") -> "int | None":
    if not isinstance(spec, str):
        return None
    if spec.strip().startswith("npm:"):
        aliased = spec.strip()[len("npm:"):]
        at = aliased.rfind("@")
        if at <= 0:
            return None
        spec = aliased[at + 1:]
    m = _re.fullmatch(r"\s*(?:\^|~|=|v)?\s*(\d+)(?:\.[\dx*]+){0,2}"
                      r"(?:-[\w.]+)?\s*", spec)
    return int(m.group(1)) if m else None


def _opt84_paths(args: list[str], value_flags: "frozenset[str]") -> list[str]:
    out: list[str] = []
    skip = False
    for a in args:
        if skip:
            skip = False
            continue
        if a in value_flags:
            skip = True
            continue
        if a.startswith("-"):
            continue
        out.append(a)
    return out


def _opt84_benchmark_commands(row: str, tokens: list[str], runner: str,
                              wd: str) -> list[str]:
    import shlex
    pre = f"cd {shlex.quote(wd)} && " if wd else ""
    if row == "install":
        bun = shlex.join(["bun", "install", *_opt84_bun_install_flags(tokens)])
        return [f"({pre}time {shlex.join(tokens)})", f"({pre}time {bun})"]
    t = _opt84_leaf_tokens(tokens)
    args = t[1:]
    if row == "eslint":
        kept: list[str] = []
        skip = False
        for a in args:
            if skip:
                skip = False
                continue
            if a == "--cache":
                continue
            if a in _OPT82_CACHE_FLAGS_WITH_VALUE:
                skip = True
                continue
            if a.split("=", 1)[0] in _OPT82_CACHE_FLAGS_WITH_VALUE:
                continue
            kept.append(a)
        args = kept
    base_tokens = [_opt84_binary(t), *args]
    base = (shlex.join(tokens[:1] + base_tokens) if len(t) != len(tokens)
            else f"{runner} " + shlex.join(base_tokens))
    if row == "prettier":
        paths = (_opt84_paths(args, _OPT84_PRETTIER_VALUE_FLAGS)
                 if _opt84_binary(t) == "prettier" else []) or ["."]
        target = "npx --yes oxfmt --check " + shlex.join(paths)
    elif row == "eslint":
        paths = _opt84_paths(args, _OPT84_ESLINT_VALUE_FLAGS) or ["."]
        target = "npx --yes oxlint " + shlex.join(paths)
    elif row == "test":
        target = "bun test"
    elif row == "oxlint":
        target = shlex.join(["bun", "lint", "--no-script", *args])
    elif _opt84_binary(t) == "vue-tsc":
        target = base
    else:
        target = "npx --yes -p typescript@7 tsc" + (
            " " + shlex.join(args) if args else "")
    pre = f"cd {shlex.quote(wd)} && " if wd else ""
    return [f"({pre}time {base})", f"({pre}time {target})"]


def _opt84_oxlint_fit(group: list[dict[str, Any]],
                      leaves: "list[dict[str, Any]] | None" = None) -> list[str]:
    reasons = [
        "bun lint reads the existing oxlint config, JS plugins and inline "
        "suppressions; validate it by stripping the inline suppressions, running "
        "both linters on the same commit and diffing the two problem sets (file, "
        "line, rule), not only their counts"]
    gates = list(dict.fromkeys(
        a.split("=", 1)[0] for g in group for a in _opt84_leaf_tokens(g["tokens"])[1:]
        if a.split("=", 1)[0] in ("--deny-warnings", "--max-warnings")))
    if gates:
        reasons.append(f"keep `{'` and `'.join(gates)}` on the bun lint side, so "
                       "a warning fails both runs alike")
    rest = list(dict.fromkeys(
        str(o.get("command") or "") for o in (leaves or [])
        if _opt84_classify(o["tokens"])[0] != "oxlint"))
    if rest:
        reasons.append(
            f"this step also runs `{'`, `'.join(rest[:3])}`"
            + (" and more" if len(rest) > 3 else "")
            + ": the ceiling and the share floor are the whole step's time, and "
            "how much of it oxlint takes is unknown until measured")
    return reasons


_OPT84_ESLINT_RULE_FLAGS = ("--rulesdir", "--plugin", "--rule", "--parser", "--ext",
                            "--parser-options")


def _opt84_loads_oxlint_plugin(block: dict[str, Any],
                               configs: "list[dict[str, Any]]") -> bool:
    facts_by_path = block.get("eslint_config_facts")
    facts_by_path = facts_by_path if isinstance(facts_by_path, dict) else {}
    for c in configs:
        facts = facts_by_path.get(str(c.get("path") or ""))
        if isinstance(facts, dict) and any(
                _opt84_plugin_name(str(p)) == "oxlint" for p in facts.get("plugins") or []):
            return True
    return False


def _opt84_eslint_fit(block: dict[str, Any], configs: "list[dict[str, Any]]",
                      leaves: "list[dict[str, Any]] | None" = None) -> list[str]:
    facts_by_path = block.get("eslint_config_facts")
    facts_by_path = facts_by_path if isinstance(facts_by_path, dict) else {}
    reasons: list[str] = []

    def _add(r: str) -> None:
        if r not in reasons:
            reasons.append(r)

    for c in configs:
        path = str(c.get("path") or "")
        if c.get("type_aware") == "on":
            _add(f"type-aware rules in `{path}`: oxlint runs them only through "
                 "tsgolint")
        elif c.get("type_aware") == "unresolved":
            _add(f"whether `{path}` is type-aware could not be resolved")
        if c.get("custom_rules"):
            _add(f"custom local rules in `{path}`")
        facts = facts_by_path.get(path)
        if not isinstance(facts, dict):
            _add(f"`{path}`: its plugins and local rules were not read")
        else:
            if facts.get("local_rules"):
                _add(f"custom local rules in `{path}`")
            for raw in facts.get("plugins") or []:
                p = _opt84_plugin_name(str(raw))
                if p == "tailwindcss" or p.endswith("/tailwindcss"):
                    _add(f"tailwindcss plugin in `{path}`")
                elif p in _OPT84_FRAMEWORK_PLUGINS:
                    _add(f"framework plugin {p} in `{path}`")
                elif p and p != "oxlint" and p not in _OPT84_OXLINT_NATIVE_PLUGINS:
                    _add(f"plugin {p} in `{path}`: oxlint may not carry its rules")
            if facts.get("exhaustive_deps"):
                _add(f"react-hooks/exhaustive-deps rule in `{path}`")
        for s in c.get("shared_configs") or []:
            _add(f"shareable config {s} not followed (`{path}`)")
        if c.get("unresolved_imports"):
            _add(f"a config import in `{path}` was not followed")
    for lf in leaves or []:
        cmd = str(lf.get("command") or "")
        for a in _opt84_leaf_tokens(list(lf.get("tokens") or []))[1:]:
            flag = a.split("=", 1)[0]
            if flag in _OPT84_ESLINT_RULE_FLAGS:
                _add(f"ESLint CLI flag `{flag}` in `{cmd}`: " + (
                    "it can turn on type-aware linting, which oxlint runs only "
                    "through tsgolint" if flag == "--parser-options"
                    else "oxlint may not carry what it loads"))
    return reasons


def _opt84_prettier_bases(lf: dict[str, Any]) -> list[str]:
    t = _opt84_leaf_tokens(list(lf.get("tokens") or []))
    wd = str(lf.get("wd") or "")
    paths = (_opt84_paths(t[1:], _OPT84_PRETTIER_VALUE_FLAGS)
             if _opt84_binary(t) == "prettier" else []) or ["."]
    out: list[str] = []
    for p in paths:
        cut = min([i for i in (p.find(c) for c in "*?[{!") if i >= 0], default=-1)
        if cut >= 0:
            p = p[:cut].rsplit("/", 1)[0] if "/" in p[:cut] else "."
        base = _posixpath.normpath(_posixpath.join(wd or ".", p or "."))
        base = "" if base in (".", "") or base == ".." or base.startswith(
            ("../", "/")) else base
        if base not in out:
            out.append(base)
    return out


def _opt84_prettier_fit(block: dict[str, Any], leaves: "list[dict[str, Any]]",
                        scripts_by_dir: "dict[str, dict[str, str]] | None" = None,
                        scripts_unreadable: "frozenset[str]" = frozenset(),
                        walk_complete: bool = True) -> list[str]:
    reasons: list[str] = []
    plugins = block.get("prettier_plugins")
    if not isinstance(plugins, dict):
        reasons.append("this scan's Prettier plugins were not read; whether oxfmt "
                       "carries them is unknown")
        plugins = {}
    files = block.get("prettier_plugin_files")
    files = files if isinstance(files, dict) else {}
    configs = block.get("prettier_config_unreadable")
    configs = configs if isinstance(configs, dict) else {}
    pkg_unreadable = [str(u) for u in (block.get("package_scripts_unreadable") or [])]

    def _add(r: str) -> None:
        if r not in reasons:
            reasons.append(r)

    def _pkg(d: str) -> str:
        return f"{d}/package.json" if d else "package.json"

    def _dir_reasons(d: str) -> None:
        for name in plugins.get(d) or []:
            src = files.get(d) if isinstance(files.get(d), dict) else {}
            where = str(src.get(name) or _pkg(d))
            _add(f"Prettier plugin {name} in `{where}`: oxfmt may not carry it")
        for path in configs.get(d) or []:
            _add(f"`{path}`: a Prettier config this audit does not open may load "
                 "plugins")

    for lf in leaves:
        wd = str(lf.get("wd") or "")
        walk = _opt84_walk_up(block, wd)
        unknown_named = False
        for d, state in walk:
            if state == "unreadable" or (state == "unknown" and not unknown_named):
                unknown_named = unknown_named or state == "unknown"
                _add(f"`{_pkg(d)}` could not be read; its Prettier plugins are unknown")
            _dir_reasons(d)
        if all(state == "none" for _d, state in walk):
            _add(f"no `package.json` was read at or above `{wd or '.'}`; its "
                 "Prettier plugins are unknown")
        on_walk = {d for d, _s in walk}
        for base in _opt84_prettier_bases(lf):
            below = sorted({str(d) for d in (*plugins, *configs, *pkg_unreadable)
                            if str(d) not in on_walk
                            and (not base or str(d) == base
                                 or str(d).startswith(base + "/"))})
            for d in below:
                if d in pkg_unreadable:
                    _add(f"`{_pkg(d)}` could not be read; its Prettier plugins are "
                         "unknown")
                _dir_reasons(d)
            if block.get("truncated") is not False:
                _add("the scan's manifest walk stopped early, so Prettier plugins "
                     f"below `{base or '.'}` are unknown")
        t = _opt84_leaf_tokens(list(lf.get("tokens") or []))
        if any(a.split("=", 1)[0] == "--plugin" for a in t[1:]):
            _add(f"Prettier CLI flag `--plugin` in `{lf.get('command')}`: oxfmt may "
                 "not carry the plugin it loads")
    return reasons


def _opt84_install_leaves(leaves: list[dict[str, Any]], run: str,
                          wd: str) -> list[dict[str, Any]]:
    import shlex
    out: list[dict[str, Any]] = []
    for lf in leaves:
        t = list(lf.get("tokens") or [])
        if lf.get("runner") == "yarn" and t[:1] == ["install"]:
            t = ["yarn", *t]
            lf = {**lf, "tokens": t, "command": shlex.join(t)}
        out.append(lf)
    have = {str(lf.get("command") or "") for lf in out}
    for seg in _OPT82_SEGMENT_SPLIT_RE.split(run or ""):
        toks = _opt82_tokens(seg.strip())
        if (toks[:1] == ["yarn"] and toks[1:2] != ["install"]
                and _opt84_install_kind(toks) == "row"
                and shlex.join(toks) not in have):
            out.append({"command": shlex.join(toks), "tokens": toks,
                        "runner": "yarn", "wd": wd, "chain": []})
            have.add(shlex.join(toks))
    return out


def _opt84_install_layout(block: dict[str, Any],
                          wd: str) -> "dict[str, Any] | None":
    dirs = block.get("package_manager_dirs")
    reads: list[tuple[str, dict[str, Any]]] = []
    for d, state in _opt84_walk_up(block, wd or ""):
        if d == "":
            pm = block.get("package_manager")
        elif state == "read":
            pm = dirs.get(d) if isinstance(dirs, dict) else None
        elif state == "none":
            continue
        else:
            return None
        if not isinstance(pm, dict) or pm.get("unreadable"):
            return None
        reads.append((d, pm))
    locks: list[str] = []
    for d, pm in reads:
        got = [str(x) for x in pm.get("lockfiles") or []]
        if got:
            locks = [f"{d}/{x}" if d else x for x in got]
            break
    field = next((str(pm["package_manager_field"]) for _d, pm in reads
                  if pm.get("package_manager_field")), "")
    linker = next((pm["node_linker"] for _d, pm in reads
                   if isinstance(pm.get("node_linker"), str)), None)
    if any(pm.get("pnp_files") for _d, pm in reads):
        pnp = True
    elif linker is not None:
        pnp = linker == "pnp"
    else:
        pnp = any(pm.get("yarn_pnp") for _d, pm in reads)
    return {"lockfiles": locks, "package_manager_field": field, "yarn_pnp": pnp,
            "pnpmfile": [h for _d, pm in reads for h in pm.get("pnpmfile") or []],
            "pnpm_workspace": any(pm.get("pnpm_workspace") for _d, pm in reads)}


def _opt84_install_fit(block: dict[str, Any], runs_on: Any,
                       wd: str = "") -> "tuple[str, list[str]]":
    pm = _opt84_install_layout(block, wd)
    if pm is None:
        return "held", []
    locks = [str(x) for x in pm.get("lockfiles") or []]
    field = str(pm.get("package_manager_field") or "")
    if (any(x.rsplit("/", 1)[-1] in ("bun.lock", "bun.lockb") for x in locks)
            or field.startswith("bun@")):
        return "in_use", []
    blocked: list[str] = []
    if pm.get("yarn_pnp"):
        blocked.append("Yarn Plug'n'Play is on, and bun installs only into "
                       "`node_modules` (its hoisted or isolated linker)")
    for h in pm.get("pnpmfile") or []:
        blocked.append(f"a pnpm install hook (`{h}`) rewrites packages at install "
                       "time, and bun's pnpm migration does not carry it")
    if blocked:
        return "blocked", blocked
    order = ("npm-shrinkwrap.json", "package-lock.json", "yarn.lock", "pnpm-lock.yaml")
    old = sorted(locks, key=lambda x: (order.index(x.rsplit("/", 1)[-1])
                                      if x.rsplit("/", 1)[-1] in order else 99, x))
    if old:
        first = old[0]
        mig = (f"the first `bun install` migrates `{first}` to `bun.lock` and keeps "
               "the old lockfile")
        if len(old) > 1:
            mig += (f" (bun migrates one lockfile; `{'`, `'.join(old[1:])}` "
                    "stay as they are)")
        if first.rsplit("/", 1)[-1] in order[:2]:
            mig += ("; an npm 6 lockfile (`lockfileVersion` 1) is not migrated, "
                    "and bun then resolves versions afresh")
        mig += ": delete the old lockfile only after both installs pass the tests"
    else:
        mig = ("no lockfile was found for this install: commit the `bun.lock` the "
               "first install writes, so CI can install with `bun ci` "
               "(`--frozen-lockfile`)")
    reasons = [
        mig,
        ("bun runs a dependency's install scripts (a native addon's node-gyp build, "
         "for example) only for packages on its default trusted list or in "
         "`trustedDependencies`: compare the scripts `bun pm untrusted` lists as "
         "blocked with those the current installer runs (pnpm 10 runs none by "
         "default, npm and Yarn run them all), since a skipped build may fail only "
         "at runtime, not in the tests"),
        ("bun replaces the installer only: the scripts and tests keep running on "
         "Node unless the repo moves its runtime on purpose"),
    ]
    if pm.get("pnpm_workspace"):
        reasons.append("bun moves the `pnpm-workspace.yaml` package list and "
                       "catalogs into the root `package.json` `workspaces` field")
    ro = json.dumps(runs_on, default=str).lower() if runs_on is not None else ""
    if "windows" in ro:
        reasons.append("this job runs on Windows: bun supports Windows 10 version "
                       "1809 or later; confirm the install and tests on this runner")
    return "dual-run", reasons


def _detect_opt84_tool_swap(
    poles: list[dict[str, Any]],
    wf_docs: dict[str, Any],
    block: "dict[str, Any] | None",
    opt82_findings: "list[dict[str, Any]] | None",
    start_idx: int,
    withheld: dict[str, int] | None = None,
    withheld_candidates: list[dict[str, Any]] | None = None,
    seen: "set[tuple[str, str]] | None" = None,
    *, root: Path | None = None,
    step_verdicts: list[dict[str, Any]] | None = None,
    monthly_volume: dict[str, int | None] | None = None,
) -> list[dict[str, Any]]:
    def _no(gate: str, wf: str = "", job: str = "", step: "str | None" = None,
            **ctx: Any) -> None:
        if (no_js_manifest and gate in _OPT84_HELD_BACK_GATES
                and not ctx.pop("table_tool_seen", False)):
            gate = "tool_not_in_table"
        if (step is not None and step_ctx["install"]
                and gate in _OPT84_HELD_BACK_GATES
                and gate != "install_layout_unreadable"
                and not ctx.pop("install_seen", step_ctx["hint"])):
            gate = "tool_not_in_table"
        ctx.pop("table_tool_seen", None)
        ctx.pop("install_seen", None)
        _opt84_count(withheld, withheld_candidates, gate, wf, job, step)
        if step_verdicts is not None and step and gate in _OPT84_VERDICT_GATES:
            step_verdicts.append({"workflow_file": wf, "job": job,
                                  "gate": gate, "step": step})
        logger.debug("OPT84 %s %s %s: withheld by %s%s", wf, job, step or "", gate,
                     (" " + " ".join(f"{k}={v!r}" for k, v in ctx.items())) if ctx else "")

    from python_tool_swap import (NO_PUBLISHED_RANGE, PYTHON_INSTALL_ROWS, PYTHON_ROWS,
                                  benchmark_commands as python_benchmark_commands, fit_for)

    import shlex

    step_ctx: dict[str, bool] = {"install": False, "hint": False}
    tal: dict[str, Any] = block if isinstance(block, dict) else {}
    scripts_by_dir = {str(k): v for k, v in (tal.get("package_scripts") or {}).items()
                      if isinstance(v, dict)}
    scripts_unreadable = frozenset(str(d) for d in
                                   (tal.get("package_scripts_unreadable") or []))
    walk_complete = tal.get("truncated") is False
    alias_needed =any(isinstance(c, dict) and c.get("type_aware") == "on"
                       for c in (tal.get("configs") or []))
    opt82_steps = set()
    for f82 in opt82_findings or []:
        tl = f82.get("type_aware_lint") if isinstance(f82, dict) else None
        if isinstance(tl, dict):
            opt82_steps.add((str(f82.get("workflow_file") or ""),
                             str(tl.get("yaml_job") or ""),
                             " ".join(str(tl.get("lint_step") or "").split())))

    scan_gate = ("type_aware_lint_scan_missing" if not isinstance(block, dict)
                 else "type_aware_config_reader_failed" if tal.get("error")
                 else None)
    no_js_manifest = (
        scan_gate is None
        and tal.get("truncated") is False
        and not tal.get("package_scripts") and not tal.get("package_scripts_unreadable")
        and not tal.get("tool_versions") and not tal.get("configs")
        and not tal.get("unreadable"))

    out: list[dict[str, Any]] = []
    seen = set() if seen is None else seen
    for p in poles or []:
        if not isinstance(p, dict):
            _no("pole_not_file_backed")
            continue
        if scan_gate is not None:
            wf = str(p.get("workflow_file") or "")
            job = str(p.get("job") or p.get("check") or "")
            if not job:
                _no("pole_not_file_backed")
                continue
            if (wf, job) in seen:
                continue
            seen.add((wf, job))
            _no(scan_gate, wf, job)
            continue
        wf = str(p.get("workflow_file") or "")
        job = str(p.get("job") or "")
        ambiguous = bool(not wf and p.get("ambiguous_workflows"))
        if ambiguous:
            job = job or str(p.get("check") or "")
            if not job:
                _no("pole_not_file_backed")
                continue
        elif not wf or not job:
            _no("pole_not_file_backed")
            continue
        if (wf, job) in seen:
            continue
        seen.add((wf, job))
        raw_steps = p.get("steps")
        steps = ([s for s in raw_steps if isinstance(s, dict)]
                 if isinstance(raw_steps, list) else [])
        _names = [str(s.get("step") or "").strip() for s in steps]
        if steps and (len(steps) != len(raw_steps) or not all(_names)
                      or len(set(_names)) != len(_names)
                      or not all(str(s.get("category") or "").strip() for s in steps)):
            _no("pole_workflow_ambiguous" if ambiguous
                else "pole_step_entries_unreadable", wf, job)
            continue

        def _finite(v: Any) -> "float | None":
            try:
                x = float(v)
            except (TypeError, ValueError):
                return None
            return x if math.isfinite(x) else None
        job_p50 = _finite(p.get("job_p50_s")) or 0.0
        measured: list[tuple[str, str, float]] = []
        unreadable = False
        for s in steps:
            d = _finite(s.get("p50_s"))
            if d is None:
                unreadable = True
                break
            measured.append((str(s.get("step") or "").strip(),
                             str(s.get("category") or ""), d))
        if not steps or job_p50 <= 0 or unreadable:
            _no("pole_workflow_ambiguous" if ambiguous
                else "pole_step_timings_unavailable", wf, job)
            continue
        cands = [(n, c, d) for n, c, d in measured
                 if d >= _OPT84_MIN_STEP_S and d >= _OPT84_MIN_SHARE * job_p50
                 and (c in _OPT84_CATEGORIES
                      or (c == _OPT84_INSTALL_CATEGORY
                          and d >= _OPT84_INSTALL_MIN_SHARE * job_p50)
                      or (c == _OPT84_TEST_CATEGORY
                          and d >= _OPT84_TEST_MIN_SHARE * job_p50))]
        if not cands:
            _no("no_candidate_step", wf, job)
            continue
        if ambiguous:
            _no("pole_workflow_ambiguous", wf, job)
            continue
        doc = wf_docs.get(wf) if isinstance(wf_docs, dict) else None
        jobs = doc.get("jobs") if isinstance(doc, dict) else None
        hit0 = _opt83_match_yaml_job(jobs, job) if isinstance(jobs, dict) else None
        steps0 = ([lf.step for lf in job_walk(hit0[1]).leaves]
                  if hit0 is not None else [])
        kept = []
        for c in cands:
            if c[0].startswith("Run ") and hit0 is not None:
                same = [s for s in steps0 if _opt79_yaml_step_display(s) == c[0]]
                st0 = same[0] if len(same) == 1 else None
                cmd = (None if st0 is not None and (st0.get("uses") or st0.get("name")
                                                    or not isinstance(st0.get("run"), str))
                       else str(st0["run"]) if st0 is not None else c[0][4:])
                if cmd is not None and _opt84_runs_only_non_js(cmd):
                    _no("tool_not_in_table", wf, job, c[0])
                    continue
            kept.append(c)
        cands = kept
        if not cands:
            continue
        if not isinstance(jobs, dict):
            _no("workflow_yaml_unavailable", wf, job)
            continue
        hit = _opt83_match_yaml_job(jobs, job)
        if hit is None:
            _no("pole_job_not_matched_in_yaml", wf, job)
            continue
        yaml_key, spec = hit
        walk = job_walk(spec)
        by_name: dict[str, list[int]] = {}
        for i, lf in enumerate(walk.leaves):
            n = _opt79_yaml_step_display(lf.step)
            if n:
                by_name.setdefault(n, []).append(i)

        def _defaults_wd(m: Any) -> Any:
            d = m.get("defaults") if isinstance(m, dict) else None
            r = d.get("run") if isinstance(d, dict) else None
            return r.get("working-directory") if isinstance(r, dict) else None

        for name, category, p50 in cands:
            step_ctx["install"] = category == _OPT84_INSTALL_CATEGORY
            step_ctx["hint"] = False
            idx = by_name.get(name, [])
            if len(idx) != 1:
                _no("measured_step_not_matched_in_yaml", wf, job, name)
                continue
            st = walk.leaves[idx[0]].step
            if st.get("uses") or not isinstance(st.get("run"), str):
                _no("candidate_is_an_action" if _opt84_action_may_swap(st)
                    else "tool_not_in_table", wf, job, name)
                continue
            run = str(st["run"])
            if _opt82_tokens(run) == ["pre-commit", "run"]:
                _no("tool_not_in_table", wf, job, name)
                continue
            step_ctx["hint"] = bool(_OPT84_INSTALL_HINT_RE.search(run))
            raw_wd = st.get("working-directory",
                            _defaults_wd(spec) if _defaults_wd(spec) is not None
                            else _defaults_wd(doc))
            if ("${{" in run or "${{" in str(raw_wd or "")
                    or "${{" in json.dumps(st.get("env"), default=str)
                    or "${{" in str(st.get("shell") or "")
                    or "${{" in str(_defaults_wd(spec) or "")
                    or "${{" in str(_defaults_wd(doc) or "")):
                _no("command_has_expression", wf, job, name)
                continue
            if _OPT83_CD_RE.search(run):
                _no("command_changes_directory", wf, job, name)
                continue
            wd_raw = str(raw_wd or "").strip()
            wd = _opt82_norm_dir(raw_wd)
            wd = _posixpath.normpath(wd) if wd else ""
            if wd_raw.startswith(("/", "~")) or wd == ".." or wd.startswith("../"):
                _no("working_directory_unknown", wf, job, name)
                continue
            wd = "" if wd == "." else wd
            res = _resolve_run_leaves(run, wd, scripts_by_dir, scripts_unreadable,
                                      walk_complete=walk_complete, nx_project_root=root)
            if res.unresolved:
                first = next((u for u in res.unresolved if u.get("kind") == "cd"),
                             res.unresolved[0])
                _no(_opt84_gate_for_unresolved(first), wf, job, name,
                    segment=first.get("segment"),
                    table_tool_seen=_opt84_any_row(res.leaves))
                continue
            leaves, opaque = _opt84_expand_leaves(res.leaves, scripts_by_dir,
                                                  scripts_unreadable, walk_complete)
            if opaque:
                _no(opaque, wf, job, name, table_tool_seen=_opt84_any_row(leaves),
                    install_seen=any(_opt84_classify(lf["tokens"])[0] == "install"
                                     for lf in _opt84_install_leaves(leaves, run, wd)))
                continue
            leaves = _opt84_install_leaves(leaves, run, wd)
            found: list[tuple[str, dict[str, Any]]] = []
            targets: set[str] = set()
            emits = False
            tsc_project_unreadable = False
            tsc_task_unresolved = False
            install_blocked: list[str] = []
            for lf in leaves:
                row, kind = _opt84_classify(lf["tokens"])
                if (row == "tsc" and (kind in ("project", "build_project")
                        or _opt84_binary(_opt84_leaf_tokens(lf["tokens"])) == "vue-tsc")
                        and (lf.get("task_runner") or {}).get("selection_unknown")):
                    tsc_task_unresolved = True
                    continue
                if kind in ("project", "build_project"):
                    if category == _OPT84_INSTALL_CATEGORY:
                        continue
                    args = _opt84_leaf_tokens(lf["tokens"])[1:]
                    no_emit = project_no_emit(
                        root, str(lf["wd"] or ""),
                        args[1] if kind == "project" and args else None,
                        build_projects=args[1:] if kind == "build_project" else None)
                    if no_emit is None:
                        tsc_project_unreadable = True
                        continue
                    kind = "row" if no_emit else "emits"
                if row == "oxlint" and kind == "row":
                    targets.add("eslint")       # a native linter beside ESLint
                if kind == "target":
                    targets.add(str(row))
                elif kind == "emits":
                    emits = True
                elif kind == "row":
                    grp = next((x for r, x in found if r == row), None)
                    if grp is None:
                        found.append((str(row), {**lf, "group": [lf]}))
                    elif not any(g["command"] == lf["command"] and g["wd"] == lf["wd"]
                                 for g in grp["group"]):
                        grp["group"].append(lf)
            silenced = [r for r, _lf in found if r in targets]
            if not found:
                silenced.extend(sorted(targets & PYTHON_ROWS.keys()))
            if ("install" in targets and p50 >= _OPT84_INSTALL_MIN_SHARE * job_p50
                    and not any(r == "install" for r, _lf in found)):
                silenced.append("install")      # a heavy `bun install` already
            if category == _OPT84_TEST_CATEGORY and "test" in targets:
                silenced.append("test")         # a heavy `bun test` already
            if "oxlint" in targets and category in _OPT84_CATEGORIES:
                silenced.append("oxlint")       # a heavy `bun lint` already
            found = [(r, lf) for r, lf in found if r not in targets]
            deferred = (wf, yaml_key, " ".join(name.split())) in opt82_steps
            tools: list[dict[str, Any]] = []
            held = "typescript_project_unreadable" if tsc_project_unreadable else None
            if tsc_task_unresolved:
                held = "delegated_script_unresolved"
            install_held = False
            for row, lf in found:
                if row in PYTHON_ROWS:
                    if category == _OPT84_TEST_CATEGORY or (
                            category == _OPT84_INSTALL_CATEGORY and row not in PYTHON_INSTALL_ROWS):
                        continue
                    if row in PYTHON_INSTALL_ROWS and p50 < _OPT84_INSTALL_MIN_SHARE * job_p50:
                        continue
                    group = lf.get("group") or [lf]
                    job_runs = [str(j.step["run"]) for j in walk.leaves
                                if isinstance(j.step.get("run"), str)]
                    fits = [fit_for(row, leaf["tokens"], root, str(leaf["wd"] or ""),
                                    job_runs=job_runs)
                            for leaf in group]
                    if any(fit == "held" for fit, _, _ in fits):
                        held = held or "python_config_unreadable"
                        continue
                    fit = ("dual-run" if any(fit == "dual-run" for fit, _, _ in fits)
                           else fits[0][0])
                    notes = list(dict.fromkeys(note for _, reasons, _ in fits for note in reasons))
                    source, target, docs = PYTHON_ROWS[row]
                    tools.append({
                        "row": row, "leaf_command": lf["command"], "source_tool": source,
                        "target": target, "fit": fit, "source_version": None,
                        "fit_reasons": notes if fit == "dual-run" else [],
                        "python_notes": notes if fit != "dual-run" else [],
                        "python_facts": [facts for _, _, facts in fits],
                        "benchmark_commands": python_benchmark_commands(
                            row, lf["tokens"], str(lf["wd"] or "")),
                        "published_range": NO_PUBLISHED_RANGE,
                        "docs_url": docs, "migration_docs_url": None,
                    })
                    continue
                spec_row = _OPT84_TABLE[row]
                if category in (_OPT84_INSTALL_CATEGORY, _OPT84_TEST_CATEGORY) and row != category:
                    continue        # an install or test step is a candidate for that row only
                if row == "test" and category != _OPT84_TEST_CATEGORY:
                    continue
                if row == "install" and p50 < _OPT84_INSTALL_MIN_SHARE * job_p50:
                    continue        # an install inside a quick scan / build step
                group = lf.get("group") or [lf]
                lwds = list(dict.fromkeys(str(g["wd"] or "") for g in group))
                lwd = str(lf["wd"] or "")
                package = _opt84_binary(_opt84_leaf_tokens(lf["tokens"])) if row == "test" else spec_row["package"]
                version = _opt84_version(tal, lwd, package)
                if version is _OPT84_VERSION_UNREADABLE:
                    version = None              # informational here; tsc reads majors
                fit, reasons = "drop-in", []
                if row == "install":
                    verdict, why = _opt84_install_fit(tal, spec.get("runs-on"), lwd)
                    if verdict == "held":
                        install_held = True     # drops this row only
                        continue
                    if verdict == "in_use":
                        silenced.append(row)
                        continue
                    if verdict == "blocked":
                        install_blocked += why
                        continue
                    fit, reasons, version = "dual-run", list(why), None
                    rest = list(dict.fromkeys(
                        str(o.get("command") or "") for o in leaves
                        if _opt84_classify(o["tokens"])[0] != "install"))
                    if rest:
                        reasons.append(
                            f"this step also runs `{'`, `'.join(rest[:3])}`"
                            + (" and more" if len(rest) > 3 else "")
                            + ": the ceiling and the share floor are the whole "
                            "step's time, and how much of it the install takes is "
                            "unknown until measured")
                elif row == "test":
                    fit = "dual-run"
                    reasons = ["Bun changes the runtime under test and may run a different file set"]
                elif row == "oxlint":
                    fit, reasons = "dual-run", _opt84_oxlint_fit(group, leaves)
                elif row == "tsc":
                    majors = [(g, _opt84_major(_opt84_version(
                        tal, str(g["wd"] or ""), spec_row["package"]))) for g in group]
                    if any(m is None for _g, m in majors):
                        held = held or "typescript_version_unreadable"
                        continue
                    below = [g for g, m in majors if m < spec_row["target_major"]]
                    if not below:
                        silenced.append(row)
                        continue
                    lf = next((g for g in below if _opt84_binary(
                        _opt84_leaf_tokens(g["tokens"])) == "vue-tsc"), below[0])
                    lwd = str(lf["wd"] or "")
                    if _opt84_binary(_opt84_leaf_tokens(lf["tokens"])) == "vue-tsc":
                        fit = "dual-run"
                        reasons = ["the native compiler alone does not type-check .vue files; "
                                   "retain vue-tsc and compare the full diagnostics with "
                                   "Vue-compatible tooling before switching"]
                    lwds = list(dict.fromkeys(str(g["wd"] or "") for g in below))
                    version = _opt84_version(tal, lwd, spec_row["package"])
                elif row == "eslint":
                    if deferred:
                        fit = "deferred_to_opt82"
                    else:
                        env_flag = next((str(e.get("ESLINT_USE_FLAT_CONFIG")) for e in (
                            st.get("env"), spec.get("env"), doc.get("env"))
                            if isinstance(e, dict) and "ESLINT_USE_FLAT_CONFIG" in e), "")
                        eslintrc_forced = (env_flag.strip().lower() == "false"
                                           or bool(_re.search(
                                               r"\bESLINT_USE_FLAT_CONFIG=['\"]?false\b",
                                               run)))
                        configs = []
                        unreadable_cfg = False
                        with_oxlint_plugin = 0
                        for g in group:
                            gwd = str(g["wd"] or "")
                            eslint_cmd = shlex.join(g["tokens"])
                            flag = _opt82_config_flag(eslint_cmd)
                            cfgs, bad = _opt82_applicable_configs(
                                tal, gwd, flag, eslintrc_forced)
                            if (bad or not cfgs
                                    or (_opt82_walk_missed_dir(tal, gwd) and not flag)
                                    or (not flag and _opt82_nested_flat_ambiguous(
                                        tal, gwd, cfgs))):
                                unreadable_cfg = True
                                break
                            configs += [c for c in cfgs if c not in configs]
                            if (_opt84_declared(tal, gwd, "oxlint")
                                    or _opt84_loads_oxlint_plugin(tal, cfgs)):
                                with_oxlint_plugin += 1
                        if unreadable_cfg:
                            held = held or "eslint_config_unreadable"
                            continue
                        if with_oxlint_plugin == len(group):
                            silenced.append(row)
                            continue
                        reasons = _opt84_eslint_fit(tal, configs, group)
                        fit = "dual-run" if reasons else "drop-in"
                elif row == "prettier":
                    if all(_opt84_declared(tal, str(g["wd"] or ""), "oxfmt")
                           for g in group):
                        silenced.append(row)    # oxfmt is declared beside it
                        continue
                    reasons = _opt84_prettier_fit(tal, group, scripts_by_dir,
                                                  scripts_unreadable, walk_complete)
                    fit = "dual-run" if reasons else "drop-in"
                expanded = any(g.get("task_runner") for g in group)
                t = {"row": row, "leaf_command": lf["command"],
                     "source_tool": spec_row["source_tool"],
                     "target": spec_row["target"], "fit": fit,
                     "fit_reasons": reasons, "source_version": version,
                     "benchmark_commands": _opt84_benchmark_commands(
                         row, lf["tokens"], lf["runner"], lwd),
                     "published_range": spec_row["published_range"],
                     "docs_url": _OPT84_DOCS[row]["docs_url"],
                     "migration_docs_url": _OPT84_DOCS[row]["migration_docs_url"]}
                if row == "tsc":
                    t["typescript6_alias_needed"] = alias_needed
                if row == "install":
                    t["install_dir"] = lwd      # the verifier walks up from here
                if expanded:
                    t["packages"] = len(lwds)
                tools.append(t)
            if held is None and install_held and not tools:
                held = "install_layout_unreadable"
            if held:
                _no(held, wf, job, name, table_tool_seen=True)
                continue
            if not any(t["fit"] != "deferred_to_opt82" for t in tools):
                if tools:
                    _no("eslint_reported_by_opt82", wf, job, name)
                elif silenced:
                    _no("target_already_in_use", wf, job, name)
                elif install_blocked:
                    _no("install_swap_blocked", wf, job, name,
                        why="; ".join(install_blocked))
                elif emits:
                    _no("tsc_emits_not_in_v1", wf, job, name)
                else:
                    _no("tool_not_in_table", wf, job, name)
                continue
            out.append(_opt84_finding(
                p, wf, job, yaml_key, name, category, p50, job_p50, wd, run,
                list(dict.fromkeys(lf["command"] for lf in leaves)), tools,
                start_idx + len(out) + 1, (monthly_volume or {}).get(wf)))
    return out


def _opt84_finding(p: dict[str, Any], wf: str, job: str, yaml_key: str, name: str,
                   category: str, p50: float, job_p50: float, wd: str, run: str,
                   leaves: list[str], tools: list[dict[str, Any]],
                   idx: int, runs_30d: int | None = None) -> dict[str, Any]:
    live = [t for t in tools if t["fit"] != "deferred_to_opt82"]
    test_swap = any(t["row"] == "test" for t in live)
    sev = "HIGH" if test_swap or any(t["row"] == "eslint" for t in live) else "MEDIUM"
    title = ("A Slow Test Step on the Long Pole Is a Bun Benchmark Candidate"
             if test_swap else _OPT84_TITLE)
    ceiling = round(p50, 1)
    share = round(p50 / job_p50, 4) if job_p50 > 0 else 0.0
    split_unknown = len(tools) > 1
    command = " ".join(run.strip().split())
    swaps = "; ".join(
        f"{t['source_tool']} (`{t['leaf_command']}`) -> {t['target']}"
        + (f", {t['fit']}" if t["fit"] != "drop-in" else "") for t in tools)
    evidence = (
        f"`{job}` is a measured long pole ({job_p50:.0f}s across its steps at p50). "
        f"Its step `{name}` measures {p50:.0f}s at p50 ({share * 100:.0f}% of the pole) "
        f"and runs `{command}`, which resolves to: {swaps}. "
        + ("Bun changes the runtime under test. " if test_swap
           else "Each has a native replacement. ")
        + f"{ceiling:.0f}s, the step's own p50, is the CEILING on what the swap can "
        "remove, not a forecast"
        + ("; the tools share one step, so how it splits between them is unknown "
           "until measured" if split_unknown else "")
        + ". No saving is credited until a benchmark measures it.")
    me = _measured_evidence(
        ["Tool", "Runs", "Benchmark candidate" if test_swap else "Native drop-in", "Fit"],
        [[t["source_tool"], f"`{t['leaf_command']}`", t["target"], t["fit"]]
         for t in tools],
        summary=evidence,
        note=("The step's p50 is the pole's own decomposition (jobs API steps[] "
              "timestamps). What it runs is read from the workflow YAML and "
              "package.json scripts, never from the timings."))
    f = _new_finding(
        "OPT84", sev, title, wf, job, evidence, _OPT84_FIX_STRATEGY,
        _catalog_anchor("OPT84", _OPT84_TITLE), idx, wc_p50=None, rm=None,
        size_note=(f"uncredited. The step's measured p50 ({ceiling:.0f}s) is the "
                   "CEILING, not a forecast; the saving needs a benchmark of both "
                   "tools on the same commit and runner class before any number is "
                   "claimed."),
        realization="none", measured_evidence=me)
    f["pattern_class"] = "structural"
    f["sizing_basis"] = "uncredited"
    if type(runs_30d) is int and runs_30d > 0:
        f["runner_min_saving_ceiling"] = round(ceiling * runs_30d / 60, 1)
    else:
        f["runner_min_unsized_reason"] = (
            "the observed 30-day workflow run count is zero" if runs_30d == 0
            else "the 30-day workflow run count is unavailable")
    f["risk"] = sev
    f["guardrail"] = (
        "Every rule, plugin, file set and check the repo relies on stays, and where "
        "the target lacks one the recipe runs both tools (a dual-run) rather than "
        "dropping it.")
    f["rollout"] = (
        "Benchmark both tools on the same commit and runner class before claiming a "
        "number, and if the swap reformats files ship the recipe and the bulk "
        "reformat as separate commits.")
    f["tool_swap"] = {
        "kind": "opt84_tool_swap",
        "job": job,
        "yaml_job": yaml_key,
        "workflow_file": wf,
        "pole_check": str(p.get("check") or ""),
        "job_p50_s": job_p50,
        "step": name,
        "category": category,
        "step_p50_s": ceiling,
        "share": share,
        "working_directory": wd,
        "command": command,
        "resolved_leaves": list(leaves),
        "tools": tools,
        "ceiling_s": ceiling,
        "ceiling_basis": _OPT84_CEILING_BASIS,
        "workflow_runs_30d": runs_30d,
        "split_unknown": split_unknown,
        "min_share": _OPT84_MIN_SHARE,
        "min_step_s": _OPT84_MIN_STEP_S,
    }
    return f


def _structural_pole_candidates(
    pr_checks_tuple: "tuple[tuple[str, float], ...]",
    crit_by_wf: dict[str, dict[str, Any]],
    job_graph: "dict[str, dict[str, dict[str, Any]]] | None",
    triaged_fast_workflows: "set[str] | list[str] | None",
    top_n: int = _STRUCTURAL_TOP_N,
) -> list[tuple[str, float]]:
    triaged = set(triaged_fast_workflows or ())
    out: list[tuple[str, float]] = []
    for check_name, check_p50 in pr_checks_tuple[:top_n]:
        timed = _map_check_to_job(
            check_name, crit_by_wf, require_developer_timing=True)
        if timed is not None:
            if timed[0] in triaged:
                logger.debug("critical path: skipping structural pole %r — its workflow %s "
                             "was triaged-fast (jobs not fetched, can't drill); it stays on "
                             "the spine, never a bare undrilled pole", check_name, timed[0])
                continue
            out.append((check_name, check_p50))
            continue
        scanned = _check_to_job_node_scanned(check_name, job_graph) if job_graph else None
        if scanned is not None:
            if scanned[0] in triaged:
                logger.debug("critical path: skipping structural pole %r — its workflow %s "
                             "was triaged-fast (jobs not fetched, can't drill); it stays on "
                             "the spine, never a bare undrilled pole", check_name, scanned[0])
                continue
            out.append((check_name, check_p50))
            continue
        out.append((check_name, check_p50))
    return out


def _collapse_pr_floor_siblings(
    poles: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    best_by_wf: dict[str, dict[str, Any]] = {}
    for p in poles:
        if not (p.get("workflow_file") and p.get("job")):
            continue
        wf = str(p.get("workflow_file"))
        cur = best_by_wf.get(wf)
        if cur is None or float(p.get("p50_s") or 0.0) > float(cur.get("p50_s") or 0.0):
            best_by_wf[wf] = p
    kept = {id(p) for p in best_by_wf.values()}
    return [p for p in poles
            if not (p.get("workflow_file") and p.get("job")) or id(p) in kept]


_AGG_GATE_TRIVIAL_S = 30.0


def _agg_job_name_produces(job_name: str, is_matrix: bool, check: str) -> bool:
    if not job_name:
        return False
    if job_name == check:
        return True
    if "${{" in job_name:
        parts = re.split(r"\$\{\{.*?\}\}", job_name)
        if not any(p.strip() for p in parts):
            return False
        return bool(re.match("^" + ".+?".join(re.escape(p) for p in parts) + "$", check))
    if is_matrix:
        return bool(re.match("^" + re.escape(job_name) + r"(?: \(.*\))?$", check))
    return False


def _is_aggregation_gate_check(
        check_name: str, check_p50: float, wf_path: str,
        decomp: dict[str, Any] | None,
        job_graph: dict[str, dict[str, dict[str, Any]]] | None,
        measured_checks: "set[str] | frozenset[str]") -> bool:
    if check_p50 > _AGG_GATE_TRIVIAL_S:
        return False
    if decomp is not None and decomp.get("dominant_category") == "build":
        return False
    jobs = (job_graph or {}).get(wf_path) or {}
    if not isinstance(jobs, dict) or not jobs:
        return False
    cands = [k for k, m in jobs.items()
             if _agg_job_name_produces(str((m or {}).get("name") or k),
                                       bool((m or {}).get("matrix")), check_name)]
    if len(cands) != 1:
        return False
    jid = cands[0]
    needs_of = {k: [str(n) for n in ((m or {}).get("needs") or [])] for k, m in jobs.items()}
    depended_on = {n for ns in needs_of.values() for n in ns}
    if jid in depended_on:
        return False
    closure: set[str] = set()
    frontier = list(needs_of.get(jid) or [])
    while frontier:
        n = frontier.pop()
        if n in closure or n not in jobs:
            continue
        closure.add(n)
        frontier.extend(needs_of.get(n) or [])
    if len(closure) < 2 or not {k for k in jobs if k in depended_on} <= closure:
        return False
    if decomp is not None and any(float(p or 0.0) > _AGG_GATE_TRIVIAL_S
                                  for _n, _c, p in (decomp.get("steps") or [])):
        return False
    return any(_agg_job_name_produces(str((jobs.get(j) or {}).get("name") or j),
                                      bool((jobs.get(j) or {}).get("matrix")), m)
               for j in closure for m in measured_checks if m != check_name)


def _wf_is_file_backed(wf) -> bool:
    return str(wf or "").strip().lower().endswith((".yml", ".yaml"))


def _rust_coverage_profile_matches(
    fact: dict[str, Any] | None, wf_path: str, job_name: str,
    dominant_step: str,
) -> bool:
    if not isinstance(fact, dict) or not fact.get("eligible"):
        return False
    jobs = (fact.get("jobs") or {}).get(wf_path) or {}
    if not isinstance(jobs, dict):
        return False
    for yaml_key, details in jobs.items():
        if not isinstance(details, dict):
            continue
        declared = str(details.get("job_name") or yaml_key)
        if job_name != declared and not job_name.startswith(f"{declared} ("):
            continue
        coverage_steps = {str(name).strip() for name in details.get("steps") or []}
        if dominant_step.strip() in coverage_steps:
            return True
    return False


def _detect_structural_candidates(
    pr_checks_tuple: tuple[tuple[str, float], ...],
    pr_check_populations: list,
    crit_by_wf: dict[str, dict[str, Any]],
    jobs_per_run_by_wf: dict[str, list[list[dict[str, Any]]]],
    required_checks: "RequiredChecks | None",
    events_by_wf: dict[str, set[str]],
    covered_job_savings: dict[frozenset[str], float],
    start_idx: int,
    top_n: int = _STRUCTURAL_TOP_N,
    vol_by_wf: dict[str, int | None] | None = None,
    job_graph: dict[str, dict[str, dict[str, Any]]] | None = None,
    job_bimodal_all: dict[str, dict[str, Any]] | None = None,
    check_present: dict[str, int] | None = None,
    present_n_pr: int = 0,
    chain_members: frozenset = frozenset(),
    chain_p50_s: float = 0.0,
    chain_win_s: float = 0.0,
    check_pole_freq: dict[str, int] | None = None,
    triaged_fast_workflows: "set[str] | list[str] | None" = None,
    wf_docs: "dict[str, dict[str, Any]] | None" = None,
    overlap_withheld: "list[dict[str, Any]] | None" = None,
    status_publishers: "dict[str, dict[str, Any]] | None" = None,
    pr_check_populations_complete: list[bool] | None = None,
    log_leaf_owners: "frozenset[tuple[str, str, str]]" = frozenset(),
    rust_coverage_profile: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    idx = start_idx
    job_bimodal_all = job_bimodal_all or {}
    if not pr_checks_tuple:
        return out  # structural routing is measured-critical-path driven

    all_check_p50 = {n: p for n, p in pr_checks_tuple}
    triaged = set(triaged_fast_workflows or ())
    seen_jobs: set[tuple[str, str]] = set()
    req_names = required_checks.names if required_checks is not None else frozenset()
    reachable_required = _required_reachable_checks(
        [n for n, _ in pr_checks_tuple], req_names, job_graph, crit_by_wf)
    reach_unresolved = _required_reachability_unresolved(
        req_names, crit_by_wf, job_graph, status_publishers)

    for check_name, check_p50 in pr_checks_tuple[:top_n]:
        mapping = _map_check_to_job(
            check_name, crit_by_wf, require_developer_timing=True)
        others = [p for n, p in pr_checks_tuple if n != check_name]
        if mapping is None:
            wf_path, job_name, decomp = "", "", None
        else:
            wf_path, job_name = mapping
            if (wf_path, job_name) in seen_jobs:
                continue
            job_inst = [j for run in jobs_per_run_by_wf.get(wf_path, [])
                        for j in run if str(j.get("name", "")) == job_name]
            decomp = _measured_decomposition(_decompose_job_steps(
                job_inst, bimodal=job_bimodal_all.get(check_name)))
            if _is_aggregation_gate_check(check_name, check_p50, wf_path, decomp,
                                          job_graph, set(all_check_p50)):
                continue
            jt = _struct_toks(job_name)
            if jt:
                cov = max((s for ct, s in covered_job_savings.items()
                           if jt == ct), default=0.0)
                if cov >= 0.5 * check_p50:
                    continue
        if required_checks is None:
            req_status = "unknown"
        elif check_name in reachable_required:
            req_status = "required"
        elif required_checks.advice_complete and not reach_unresolved:
            req_status = "not-required"
        else:
            req_status = "unknown"
        pole_required_reachable = (
            _pole_is_required_reachable(check_name, req_names, job_graph, crit_by_wf)
            if (required_checks is not None and required_checks.advice_complete
                and not reach_unresolved) else None
        )

        crit = crit_by_wf.get(wf_path, {})

        picks: list[tuple[str, float, str, str]] = []  # (pattern, raw, assumption, sizing)
        if decomp is not None:
            dom = decomp["dominant_category"]
            ratio = decomp["redundant_ratio"]
            if _rust_coverage_profile_matches(
                    rust_coverage_profile, wf_path, job_name,
                    str(decomp["dominant_step"])):
                sp = "OPT104"
            elif dom == "build" and ratio is not None and ratio > 2.0:
                sp = "OPT72"  # build dominated by redundant setup/build → cache it
            elif dom == "build":
                sp = "OPT70"  # build → scope to changed targets (the safe build lever)
            else:
                sp = "OPT75"
            dom_names = [n for n, c, _p in decomp["steps"] if c == dom]
            if _steps_overlap_in_yaml((wf_docs or {}).get(wf_path), job_name, dom_names):
                if overlap_withheld is not None:
                    overlap_withheld.append({
                        "workflow_file": wf_path, "job": job_name, "pattern": sp,
                        "gate": _DOMINANT_STEP_OVERLAP_GATE})
            else:
                raw_s, assum_s = _structural_raw_estimate(decomp)
                if sp == "OPT104":
                    picks.append((
                        sp, 0.0,
                        "the measured coverage step is the ceiling, not a forecast; "
                        "compare test wall time and covered-line count before and after",
                        "uncredited"))
                else:
                    picks.append((sp, raw_s, assum_s, "cascade"))
        elif mapping is None:
            name_cat = _step_category(check_name)
            static_wf = _check_to_workflow_file_static(check_name, job_graph)
            if static_wf is not None and static_wf in triaged:
                assum = (
                    f"steps not sampled — workflow `{static_wf}` was triaged as fast "
                    f"(under the long-pole floor, so its jobs weren't step-sampled); "
                    f"this is a file-backed in-repo check whose steps simply weren't "
                    f"fetched. Name suggests a `{name_cat}` cost, addressable in the "
                    f"workflow")
            elif static_wf is not None:
                assum = ""
            elif len(_check_producing_workflows(
                    check_name, crit_by_wf, require_developer_timing=True)) > 1:
                assum = (
                    f"produced by a same-named job in MORE THAN ONE workflow (a monorepo "
                    f"copy-paste / reusable job), so this check-run can't be attributed to a "
                    f"single workflow file to drill — it stays unmapped rather than bound to "
                    f"the wrong file's steps/fix. Name suggests a `{name_cat}` cost; give the "
                    f"colliding jobs distinct names to attribute and drill it")
            else:
                assum = (
                    f"fileless check (no sampled job/steps — e.g. a default setup or "
                    f"third-party app check); name suggests a `{name_cat}` cost, "
                    f"addressable at the check's source")
            if assum:
                picks.append(("OPT75", 0.0, assum, "qualitative"))
        if req_status == "not-required":
            picks.append(("OPT71", credit_detrigger(check_p50, others), (
                "de-triggering this non-required check removes it from the PR "
                "path; the developer then waits for the slowest OTHER concurrent "
                "check"), "detrigger"))

        if decomp is not None:
            steps = decomp["steps"][:6]
            rows = [[f"`{n}`", c, f"{p:.0f}s",
                     f"{(p/decomp['job_p50']*100):.0f}%"] for n, c, p in steps]
            me = _measured_evidence(
                ["Step", "Category", "p50", "Share of job"], rows,
                summary=(f"check `{check_name}` ({check_p50:.0f}s) maps to job "
                         f"`{job_name}`; dominant step `{decomp['dominant_step']}` "
                         f"({decomp['dominant_category']}) is "
                         f"{decomp['dominant_share']*100:.0f}% of the job. Redundant-"
                         f"work ratio (setup+build / payload) = "
                         f"{decomp['redundant_ratio']}."),
                note=("Decomposed from the sampled job's per-step timings. The "
                      "dominant step is the addressable cost — attack it by "
                      "category, don't declare the whole check inherent."))
            evidence_base = (
                (f"measured check `{check_name}` ({check_p50:.0f}s), which ci-speedup "
                 "could not confirm blocks merging: ")
                if pole_required_reachable is False else
                f"critical-path check `{check_name}` ({check_p50:.0f}s): "
            ) + (f"dominant step `{decomp['dominant_step']}` "
                 f"({decomp['dominant_category']}, "
                 f"{decomp['dominant_share']*100:.0f}% of job `{job_name}`)")
        else:
            me = None
            evidence_base = None

        wf_for_finding = (
            wf_path or _check_to_workflow_file_static(check_name, job_graph)
            or check_name.split(" ")[0])
        for pat, raw, assumption, sizing in picks:
            idx += 1
            evidence = evidence_base or (
                f"critical-path check `{check_name}` ({check_p50:.0f}s): {assumption}")
            f = _new_structural_finding(
                pat, wf_for_finding, job_name, idx,
                evidence, me, assumption, decomp=decomp, required_status=req_status,
                affected_jobs=([check_name] if mapping is None else None),
            )
            if pat == "OPT72" and mapping is not None:
                f["runner_labels"] = [j.get("labels") or [] for j in job_inst]
            f["title"] = f"{_STRUCTURAL_META[pat]['title']} — `{check_name}`"
            if pat == "OPT71":
                f["required_status_note"] = (
                    "NOT in the repo's required-status-check set"
                    if req_status == "not-required" else "")
                f["wall_clock_p50_s"] = round(raw, 1)
                if raw <= 0:
                    f["realization"] = "none"
                    f["tier"] = 2
                    prev = f.get("size_note") or ""
                    bill = ("removing this check saves 0 wall-clock here — a slower "
                            "concurrent check still gates the PR; the value is "
                            "runner-minutes (stop running an advisory check on every "
                            "push), sized against your push frequency")
                    f["size_note"] = f"{prev}; {bill}" if prev else bill
            elif sizing == "cascade" and raw > 0 and wf_path and crit:
                _apply_structural_cascade(
                    f, raw, wf_path, crit, events_by_wf,
                    pr_checks_tuple, pr_check_populations,
                    pr_check_populations_complete=pr_check_populations_complete,
                    own_check_names=frozenset({check_name}),
                    chain_members=chain_members,
                    chain_p50_s=chain_p50_s, chain_win_s=chain_win_s)
            elif sizing == "uncredited":
                f["wall_clock_p50_s"] = 0.0
                f["runner_min_saving"] = None
                f["sizing_basis"] = "uncredited"
                f["realization"] = "none"
                f["tier"] = 2
                f["size_note"] = (
                    "Uncredited. The measured coverage step is only a ceiling; "
                    "benchmark before and after on the same runner and require an "
                    "unchanged covered-line count before claiming a saving.")
                f["runner_min_unsized_reason"] = (
                    "the measured coverage step is only a ceiling and was not "
                    "benchmarked before and after on the same runner")
            else:
                if sizing == "qualitative" and _wf_is_file_backed(f.get("workflow_file")):
                    continue
                f["wall_clock_p50_s"] = None if raw <= 0 else round(raw, 1)
                if raw <= 0:
                    f["realization"] = "none"
                    f["tier"] = 2
            if pole_required_reachable is False:
                f["required_reachable"] = False
                f["wall_clock_p50_s"] = 0.0
                f["realization"] = "none"
                f["tier"] = 2
                f.pop("wall_clock_uncapped_p50_s", None)
                f.pop("wall_clock_derivation", None)
                note = ("No direct merge-wait saving is credited because ci-speedup "
                        "could not confirm this check blocks merging. Optimize it only "
                        "if repository policy confirms that it gates the merge.")
                f["size_note"] = note
            if (pat == "OPT72" and (
                    wf_path, job_name, "emulated-image-compile") in log_leaf_owners):
                f["wall_clock_p50_s"] = 0.0
                f.pop("wall_clock_uncapped_p50_s", None)
                f.pop("wall_clock_derivation", None)
                f["realization"] = "none"
                f["tier"] = 2
                f["guardrail"] = (
                    "Preserve every published platform, artifact, release flag, test, "
                    "provenance record, and manifest; confirm the builder topology before "
                    "changing how the foreign-platform work executes.")
                f["rollout"] = (
                    "Do not run a separate OPT72 rollout for this pole; follow the "
                    "emulated-image compile drill and re-measure the same check after "
                    "that change.")
                f["failure_mode"] = (
                    "Treating this uncredited row as an independent lever would "
                    "double-count the same pole; preserve every published platform and "
                    "artifact while validating the specific compile change.")
                f["size_note"] = (
                    "The emulated-image compile leaf owns this pole; OPT72 receives no "
                    "separate saving.")
            if (pat == "OPT75" and (
                    wf_path, job_name, "lighthouse-serial-audits") in log_leaf_owners):
                f["wall_clock_p50_s"] = 0.0
                f.pop("wall_clock_uncapped_p50_s", None)
                f.pop("wall_clock_derivation", None)
                f["realization"] = "none"
                f["tier"] = 2
                f["size_note"] = (
                    "The Lighthouse audit-count leaf (OPT103) owns this pole; OPT75 "
                    "receives no separate saving.")
            out.append(f)
        if mapping is not None:
            seen_jobs.add((wf_path, job_name))

    out += _detect_shared_substep(
        crit_by_wf, jobs_per_run_by_wf, events_by_wf,
        pr_checks_tuple, pr_check_populations, start_idx + len(out),
        vol_by_wf=vol_by_wf, job_bimodal_all=job_bimodal_all, job_graph=job_graph,
        check_present=check_present, present_n_pr=present_n_pr, req_names=req_names,
        check_pole_freq=check_pole_freq, chain_members=chain_members,
        chain_p50_s=chain_p50_s, chain_win_s=chain_win_s,
        pr_check_populations_complete=pr_check_populations_complete)
    for k, f in enumerate(out, start=start_idx + 1):
        f["id"] = f"f{k}"
    return out


def _cluster_jobs_concurrent(
    job_names: "list[str] | set[str]", wf_path: str,
    job_graph: dict[str, dict[str, dict[str, Any]]] | None,
    crit_by_wf: dict[str, dict[str, Any]],
) -> bool:
    if not job_graph:
        return True
    nodes: set[tuple[str, str]] = set()
    for n in job_names:
        node = _check_to_job_node(n, job_graph, crit_by_wf)
        if node is not None:
            nodes.add(node)
    local_jids = {jid for wf, jid in nodes if wf == wf_path}
    if len(local_jids) < 2:
        return True
    wf_jobs = job_graph.get(wf_path, {})
    for jid in local_jids:
        seen: set[str] = set()
        stack = list((wf_jobs.get(jid, {}) or {}).get("needs", []))
        while stack:
            dep = stack.pop()
            if dep in seen:
                continue
            seen.add(dep)
            if dep in local_jids:
                return False  # a cluster job depends on another -> sequential
            stack.extend((wf_jobs.get(dep, {}) or {}).get("needs", []))
    return True


def _affected_jobs_all_rare(
    affected_jobs: "list[str] | set[str]",
    check_pole_freq: dict[str, int],
    present_n_pr: int,
    req_names: "frozenset[str] | set[str]",
) -> bool:
    if present_n_pr < _RARE_PRESENCE_MIN_PR or not affected_jobs:
        return False
    if any(j not in check_pole_freq for j in affected_jobs):
        return False
    if any(j in req_names for j in affected_jobs):
        return False
    return all(check_pole_freq[j] < _POLE_RECUR_FLOOR for j in affected_jobs)


def _leg_presence_eligible(
    leg: str,
    check_pole_freq: dict[str, int],
    present_n_pr: int,
    req_names: "frozenset[str] | set[str]",
) -> bool:
    if present_n_pr < _RARE_PRESENCE_MIN_PR:
        return True
    if leg in req_names:
        return True
    if leg not in check_pole_freq:
        return True
    return check_pole_freq[leg] >= _POLE_RECUR_FLOOR


def _workflow_gates_minority(wf_gate_freq: int, present_n_pr: int) -> bool:
    if present_n_pr < _RARE_PRESENCE_MIN_PR:
        return False
    return wf_gate_freq <= present_n_pr * _RARE_PRESENCE_FRAC


def _workflow_gate_freq(
    check_pole_freq: dict[str, int],
    crit_by_wf: dict[str, dict[str, Any]],
    wf_path: str,
) -> int:
    return sum(freq for c, freq in check_pole_freq.items()
               if wf_path in _workflows_matching_check(c, crit_by_wf))


def _detect_shared_substep(
    crit_by_wf: dict[str, dict[str, Any]],
    jobs_per_run_by_wf: dict[str, list[list[dict[str, Any]]]],
    events_by_wf: dict[str, set[str]],
    pr_checks_tuple: tuple[tuple[str, float], ...],
    pr_check_populations: list,
    start_idx: int,
    vol_by_wf: dict[str, int | None] | None = None,
    job_bimodal_all: dict[str, dict[str, Any]] | None = None,
    job_graph: dict[str, dict[str, dict[str, Any]]] | None = None,
    check_present: dict[str, int] | None = None,
    present_n_pr: int = 0,
    req_names: "frozenset[str] | set[str]" = frozenset(),
    check_pole_freq: dict[str, int] | None = None,
    chain_members: frozenset = frozenset(),
    chain_p50_s: float = 0.0,
    chain_win_s: float = 0.0,
    pr_check_populations_complete: list[bool] | None = None,
) -> list[dict[str, Any]]:
    vol_by_wf = vol_by_wf or {}
    job_bimodal_all = job_bimodal_all or {}
    check_present = check_present or {}
    check_pole_freq = check_pole_freq or {}
    out: list[dict[str, Any]] = []
    idx = start_idx
    for wf_path, crit in crit_by_wf.items():
        long_pole = crit.get("long_pole_p50", 0.0) or 0.0
        if long_pole <= 0:
            continue
        band = 0.6 * long_pole
        cluster_jobs = {n for n, p in (crit.get("job_p50") or {}).items()
                        if p >= band}
        if len(cluster_jobs) < 2:
            continue
        name_job_p50: dict[str, dict[str, float]] = {}
        job_decomp: dict[str, dict[str, Any]] = {}
        for jname in cluster_jobs:
            inst = [j for run in jobs_per_run_by_wf.get(wf_path, [])
                    for j in run if str(j.get("name", "")) == jname]
            d = _measured_decomposition(
                _decompose_job_steps(inst, bimodal=job_bimodal_all.get(jname)))
            if not d:
                continue
            job_decomp[jname] = d
            for n, c, p in d["steps"]:
                if c in ("post", "other"):
                    continue
                slot = name_job_p50.setdefault(str(n), {})
                slot[jname] = slot.get(jname, 0.0) + p
        best: tuple[float, str, str, dict[str, float]] | None = None
        for step_name, jobs in name_job_p50.items():
            material = {j: p for j, p in jobs.items() if p >= 15.0}
            if len(material) < 2:
                continue
            per_job = min(material.values())  # conservative shared floor
            if best is None or per_job > best[0]:
                best = (per_job, step_name, _step_category(step_name), material)
        if best is None:
            continue
        per_job_s, step_name, cat, jobs = best
        max_job_s = max(jobs.values())
        floor = _STRUCT_WARM_FLOOR_S.get(cat, 10.0)
        credit = credit_shared_substep(per_job_s, floor, len(jobs))
        if credit.wall_clock_s <= 0:
            continue
        idx += 1
        job_total = crit.get("job_p50") or {}

        def _tot(j: str) -> float:
            return float((job_decomp.get(j) or {}).get("job_p50") or job_total.get(j) or 0.0)

        def _anchor_key(j: str) -> tuple[int, float]:
            eligible = _leg_presence_eligible(j, check_pole_freq, present_n_pr, req_names)
            return (0 if eligible else 1, -_tot(j))

        ordered = sorted(jobs.keys(), key=_anchor_key)
        slowest = ordered[0]
        rows = []
        for j in ordered:
            tot = _tot(j)
            share = f"{jobs[j] / tot * 100:.0f}%" if tot > 0 else "—"
            rows.append([f"`{j}`", f"{tot:.0f}s", f"{jobs[j]:.0f}s", share])
        waterfall = [
            {"step": str(n), "category": c, "p50_s": round(p, 1),
             "shared": str(n) == step_name}
            for n, c, p in (job_decomp.get(slowest, {}).get("steps") or [])[:8]
        ]
        slow_tot = _tot(slowest)
        slow_share = f"{jobs[slowest] / slow_tot * 100:.0f}%" if slow_tot > 0 else ""
        span = (f"~{per_job_s:.0f}s" if max_job_s - per_job_s < 1
                else f"~{per_job_s:.0f}–{max_job_s:.0f}s")
        concurrent = _cluster_jobs_concurrent(
            jobs.keys(), wf_path, job_graph, crit_by_wf)
        rel = "concurrent" if concurrent else "sequential"
        if concurrent:
            summary = (f"The **`{step_name}`** (`{cat}`) step is the root-cause cost in "
                       f"{len(jobs)} concurrent critical-path jobs of `{wf_path}` — "
                       f"**{slow_share} of the slowest job** (`{slowest}`, "
                       f"{slow_tot:.0f}s). The SAME step runs in each, so optimizing it "
                       f"once lowers all of them at the same time (shared floor "
                       f"~{per_job_s:.0f}s, the cheapest job's cost).")
            note = ("Cluster-floor lever: shaving any one pole stops at the floor, but "
                    "the same step shared across concurrent jobs lowers all of them "
                    "together. Credit spans every job that runs it.")
        else:
            summary = (f"The **`{step_name}`** (`{cat}`) step is the root-cause cost in "
                       f"{len(jobs)} sequential (`needs:`-chained) critical-path jobs of "
                       f"`{wf_path}` — **{slow_share} of the slowest job** (`{slowest}`, "
                       f"{slow_tot:.0f}s). The SAME step runs in each stage, so "
                       f"optimizing it once lowers every stage (shared floor "
                       f"~{per_job_s:.0f}s, the cheapest job's cost).")
            note = ("Cluster-floor lever: the same step recurs across these "
                    "`needs:`-chained sequential stages, so fixing it once lowers each "
                    "stage; because they run serially the per-stage savings compound on "
                    "the critical path (credited here at the conservative single-stage "
                    "floor). Credit spans every job that runs it.")
        me = _measured_evidence(
            ["Cluster job", "Job p50", f"`{step_name}` p50", "Share of job"], rows,
            summary=summary, note=note)
        me["waterfall"] = {"job": slowest, "job_p50_s": round(slow_tot, 1),
                           "shared_step": step_name, "steps": waterfall}
        evidence = (f"the `{step_name}` step is {slow_share} of the slowest cluster "
                    f"job `{slowest}` ({slow_tot:.0f}s) and recurs across "
                    f"{len(jobs)} {rel} jobs of `{wf_path}` ({span} per job) — "
                    f"a cluster-floor lever")
        monthly_vol = vol_by_wf.get(wf_path)
        rm_per_mo = (round(credit.runner_min_s * monthly_vol / 60.0, 1)
                     if isinstance(monthly_vol, int) and monthly_vol > 0 and credit.runner_min_s
                     else None)
        rm_note = (f"~{rm_per_mo:,.0f} runner-min/mo" if rm_per_mo
                   else f"~{credit.runner_min_s:.0f}s/run (monthly volume unknown)")
        f = _new_structural_finding(
            "OPT73", wf_path, "", idx, evidence, me,
            size_note=(f"cluster-floor lever — saving credited across all "
                       f"{len(jobs)} jobs running the shared `{cat}` step "
                       f"({rm_note})"),
            affected_jobs=ordered,
        )
        f["cluster_floor_lever"] = True
        f["cluster_legs_concurrent"] = bool(concurrent)
        crit_wf = crit_by_wf.get(wf_path, {})
        wall_jobs = [
            job for job in ordered
            if _pole_is_required_reachable(job, req_names, job_graph, crit_by_wf)
        ]
        if len(wall_jobs) != len(ordered):
            f["wall_clock_affected_jobs"] = wall_jobs
        if wall_jobs:
            _apply_structural_cascade(
                f, credit.wall_clock_s, wf_path, crit_wf, events_by_wf,
                pr_checks_tuple, pr_check_populations,
                pr_check_populations_complete=pr_check_populations_complete,
                own_check_names=frozenset(wall_jobs),
                chain_members=chain_members,
                chain_p50_s=chain_p50_s, chain_win_s=chain_win_s,
                cluster_floor_lever=True)
        else:
            f["wall_clock_p50_s"] = 0.0
            f["realization"] = "none"
            f["tier"] = 2
            f["size_note"] = (
                f"{f.get('size_note') or ''}; no direct merge-wait saving is credited "
                "because none of the shared-step jobs could be confirmed to block merging"
            ).lstrip("; ")
        wf_gate_freq = _workflow_gate_freq(check_pole_freq, crit_by_wf, wf_path)
        _all_rare = _affected_jobs_all_rare(sorted(jobs.keys()), check_pole_freq,
                                            present_n_pr, req_names)
        _wf_minority = _workflow_gates_minority(wf_gate_freq, present_n_pr)
        if (f.get("wall_clock_p50_s") or 0) > 0 and (_all_rare or _wf_minority):
            f["wall_clock_p50_s"] = 0.0
            f["realization"] = "none"
            f["tier"] = 2
            prev = f.get("size_note") or ""
            if _all_rare:
                pole_max = max((check_pole_freq.get(j, 0) for j in jobs), default=0)
                demote = (
                    f"off the typical merge-gating critical path — the cluster jobs are the actual "
                    f"slowest check a PR waits on, on only ~{pole_max}/{present_n_pr} sampled PRs "
                    f"(a slower concurrent check gates ahead of them), so the spine demotes them; "
                    f"this is a runner-minute (bill) saving, not developer wall-clock")
            else:
                demote = (
                    f"off the typical merge-gating critical path — `{wf_path}` is the per-PR "
                    f"slowest workflow on only ~{wf_gate_freq}/{present_n_pr} sampled PRs, so a "
                    f"typical PR does not wait on this cluster (a minority-present anchor cannot "
                    f"crown the typical-PR bottom line); this is a runner-minute (bill) saving, "
                    f"not developer wall-clock")
            f["size_note"] = f"{prev}; {demote}" if prev else demote
        f["runner_min_saving"] = rm_per_mo
        if rm_per_mo is None and credit.runner_min_s:
            f["runner_min_unsized_reason"] = (
                f"~{credit.runner_min_s:.0f}s/run is saved, but the workflow's "
                "monthly run count is unknown")
        out.append(f)
    return out


_TEST_JOB_RE = _re.compile(
    r"\b(test|tests|e2e|integration|playwright|vitest|jest|pytest|cypress|spec|specs)\b",
    _re.IGNORECASE,
)
_MATRIX_PARENS_RE = _re.compile(r"\([^)]+\)\s*$")
_SHARD_NAME_RE = _re.compile(r"shard|partition", _re.IGNORECASE)
_DYNAMIC_TEST_GATE_RE = _re.compile(r"\b(changed|affected|impacted|since)\b", _re.IGNORECASE)


def _job_needs_relations(doc: dict[str, Any], target_base: str) -> dict[str, str]:
    jobs = doc.get("jobs") if isinstance(doc, dict) else None
    if not isinstance(jobs, dict):
        return {}
    key_base: dict[str, str] = {}
    needs_of: dict[str, list[str]] = {}
    for key, job in jobs.items():
        if isinstance(job, dict):
            name = job.get("name")
            cand = name if isinstance(name, str) and "${{" not in name else key
            n = job.get("needs")
            if isinstance(n, str):
                n = [n]
            needs_of[str(key)] = [str(d) for d in (n or []) if isinstance(d, str)]
        else:
            cand = key
            needs_of[str(key)] = []
        key_base[str(key)] = _matrix_base_name(str(cand))
    target_keys = {k for k, b in key_base.items() if b == target_base}
    if not target_keys:
        return {}

    def _closure(seed: "set[str]", edges: dict[str, list[str]]) -> "set[str]":
        seen: set[str] = set()
        stack = list(seed)
        while stack:
            for nxt in edges.get(stack.pop(), []):
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append(nxt)
        return seen

    before_keys = _closure(target_keys, needs_of)
    rdeps: dict[str, list[str]] = {}
    for k, deps in needs_of.items():
        for d in deps:
            rdeps.setdefault(d, []).append(k)
    after_keys = _closure(target_keys, rdeps)

    rel: dict[str, str] = {}
    for b in set(key_base.values()):
        if b == target_base:
            continue
        keys = {k for k, bb in key_base.items() if bb == b}
        if keys & before_keys:
            rel[b] = "before"
        elif keys & after_keys:
            rel[b] = "after"
        else:
            rel[b] = "parallel"
    return rel


_OPT24_CARGO_COMPILE_RE = _re.compile(
    r"Finished\s+(?:`[^`]+`\s+profile|[^\n]*?target\(s\))[^\n]*?\bin\s+"
    r"((?:\d+(?:\.\d+)?\s*[hms]\s*)+)",
    _re.IGNORECASE,
)
_OPT24_LOG_TS_RE = _re.compile(
    r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z)\s+"
)
_OPT24_GO_PACKAGE_RE = _re.compile(
    r"^(?:ok|FAIL)\s+([A-Za-z0-9][A-Za-z0-9._~+/-]*)\s+"
    r"(\d+(?:\.\d+)?)s(?:\s|$)"
)
_OPT24_GO_PACKAGE_DOMINANT_SHARE = 0.60


def _opt24_duration_seconds(text: str) -> float | None:
    parts = _re.findall(r"(\d+(?:\.\d+)?)\s*([hms])", text, _re.IGNORECASE)
    if not parts:
        return None
    scale = {"h": 3600.0, "m": 60.0, "s": 1.0}
    return sum(float(value) * scale[unit.lower()] for value, unit in parts)


def _opt24_log_timestamp(line: str) -> float | None:
    match = _OPT24_LOG_TS_RE.match(line)
    if not match:
        return None
    try:
        parsed = _parse_dt(match.group(1))
        return parsed.timestamp() if parsed is not None else None
    except (AttributeError, TypeError, ValueError):
        return None


def _opt24_go_package_fact(log: str) -> dict[str, Any] | None:
    elapsed: dict[str, float] = {}
    for raw in log.splitlines():
        line = _OPT24_LOG_TS_RE.sub("", raw).strip()
        match = _OPT24_GO_PACKAGE_RE.match(line)
        if match:
            package = match.group(1)
            elapsed[package] = elapsed.get(package, 0.0) + float(match.group(2))
    total = sum(elapsed.values())
    if total <= 0:
        return None
    package, seconds = max(elapsed.items(), key=lambda item: item[1])
    share = seconds / total
    if share < _OPT24_GO_PACKAGE_DOMINANT_SHARE:
        return None
    return {
        "package": package,
        "seconds": round(seconds, 1),
        "total_s": round(total, 1),
        "share": round(share, 3),
    }


_OPT13_QUALITY_COMMAND_RE = _re.compile(
    r"(?:^|\s)(?:(?:pnpm|npm|yarn|bun)(?:\s+run)?\s+"
    r"(?:lint|test|check|typecheck|type-check)\b|"
    r"(?:vitest|jest|eslint|biome|prettier|pytest)\b)",
    _re.IGNORECASE,
)
_OPT13_BUILD_COMMAND_RE = _re.compile(
    r"(?:^|\s)(?:vite|next|nuxt|remix|astro|gatsby|ng|nest)\s+build\b|"
    r"(?:^|\s)(?:webpack|rollup|rspack|turbopack|tsup|esbuild)(?=\s|$)|"
    r"(?:^|\s)tsc\b(?![^\n]*--noEmit\b)[^\n]*"
    r"(?:--emitDeclarationOnly|--declaration(?!\s+false\b)(?:\s+true)?\b)|"
    r"(?:^|\s)(?:mvn|mvnw)\s+(?:[^\n]*\s)?package\b|"
    r"(?:^|\s)(?:gradle|gradlew)\s+(?:[^\n]*\s)?assemble\b",
    _re.IGNORECASE,
)
_OPT13_BUILD_SUMMARY_RE = _re.compile(
    r"\bbuilt\s+in\s+(\d+(?:\.\d+)?)\s*(ms|s|sec(?:onds?)?|m|min(?:utes?)?)\b",
    _re.IGNORECASE,
)
_OPT13_LOADS_BUILD_OUTPUT_RE = _re.compile(
    r"(?:^|\s)(?:node|deno|bun|vitest|jest|mocha|ava)\b[^\n]*"
    r"(?:^|[\s'\"/(])(?:\.\.?/|/[^\s'\"]*/)?(?:dist|build|lib)/|"
    r"(?:require|import)\s*\([^\n]*(?:^|/)(?:dist|build|lib)/|"
    r"\bfrom\s+['\"][^'\"]*(?:^|/)(?:dist|build|lib)/",
    _re.IGNORECASE,
)


def _opt13_command_text(line: str) -> str | None:
    clean = _OPT24_LOG_TS_RE.sub("", line).strip()
    marker = _re.match(r"^(?:##\[command\]|[>$+]\s+)", clean)
    if marker is None:
        return None
    return clean[marker.end():].strip()


def _opt13_build_label(command: str) -> str:
    for pattern, label in (
        (r"\bvite\s+build\b", "vite build"),
        (r"\bnext\s+build\b", "next build"),
        (r"\bnuxt\s+build\b", "nuxt build"),
        (r"\b(?:remix|astro|gatsby|ng|nest)\s+build\b", "framework build"),
        (r"\b(?:webpack|rollup|rspack|turbopack|tsup|esbuild)\b", "bundle build"),
        (r"\btsc\b", "TypeScript declaration emit"),
        (r"\b(?:mvn|mvnw)\b", "Maven package build"),
        (r"\b(?:gradle|gradlew)\b", "Gradle assemble build"),
    ):
        if _re.search(pattern, command, _re.IGNORECASE):
            return label
    return "build"


_OPT13_STEP_RE = _re.compile(r"^##\[group\]Run\s+(.*)$")
_OPT13_QUALITY_STEP_RE = _re.compile(
    r"^(?:pnpm|npm|yarn|bun)(?:\s+(?:run|-{1,2}[\w-]+(?:=\S+)?))*\s+"
    r"(?:lint|test|check|typecheck|type-check)\b(?![\w:-]*build)",
    _re.IGNORECASE,
)


def _opt13_build_in_quality_log(log: str) -> dict[str, Any] | None:
    lines = log.splitlines()
    if any(_OPT13_LOADS_BUILD_OUTPUT_RE.search(command)
           for command in (_opt13_command_text(line) for line in lines)
           if command is not None):
        return None
    steps: list[tuple[str, list[str]]] = []
    for line in lines:
        header = _OPT13_STEP_RE.match(_OPT24_LOG_TS_RE.sub("", line).strip())
        if header:
            steps.append((header.group(1).strip(), []))
        elif steps:
            steps[-1][1].append(line)
    for run, step_lines in steps:
        if not _OPT13_QUALITY_STEP_RE.search(run):
            continue
        fact = _opt13_build_in_quality_step(step_lines)
        if fact is not None:
            return fact
    return None


def _opt13_build_in_quality_step(lines: list[str]) -> dict[str, Any] | None:
    records = [(_opt24_log_timestamp(line), _opt13_command_text(line),
                _OPT24_LOG_TS_RE.sub("", line).strip())
               for line in lines]
    build_at = next((index for index, (_stamp, command, _text) in enumerate(records)
                     if command is not None and _OPT13_BUILD_COMMAND_RE.search(command)), None)
    if build_at is None:
        return None
    seconds: float | None = None
    quality_after: int | None = None
    for index in range(build_at + 1, len(records)):
        _stamp, command, text = records[index]
        match = _OPT13_BUILD_SUMMARY_RE.search(text)
        if match:
            value = float(match.group(1))
            unit = match.group(2).lower()
            seconds = value / 1000.0 if unit == "ms" else value * 60.0 if unit[0] == "m" else value
            continue
        if command is not None and _OPT13_QUALITY_COMMAND_RE.search(command):
            quality_after = index
            break
        if command is not None:
            return None
    if quality_after is None or seconds is None or seconds <= 0:
        return None
    return {
        "build_command": _opt13_build_label(str(records[build_at][1])),
        "build_s": round(seconds, 1),
    }


def _opt24_static_job_name(name: str) -> str:
    static = _re.sub(r"\$\{\{.*?\}\}", "", name)
    static = _re.sub(r"\(\s*\)|\[\s*\]|\{\s*\}", "", static)
    return _re.sub(r"\s+", " ", static).strip(" -:/")


def _opt24_matching_job_commands(
    wf_doc: dict[str, Any] | None, base: str,
) -> tuple[str, bool]:
    jobs = (wf_doc or {}).get("jobs")
    if not isinstance(jobs, dict):
        return "", False
    commands: list[str] = []
    matched = False
    for key, spec in jobs.items():
        if not isinstance(spec, dict):
            continue
        declared = spec.get("name")
        rendered = str(declared) if isinstance(declared, str) else str(key)
        static = _opt24_static_job_name(rendered)
        dynamic = isinstance(declared, str) and "${{" in declared
        name_matches = _matrix_base_name(rendered) == base or str(key) == base
        if dynamic and static:
            name_matches = name_matches or base == static or base.startswith(static)
        if not name_matches:
            continue
        matched = True
        for step in spec.get("steps") or []:
            if isinstance(step, dict) and isinstance(step.get("run"), str):
                commands.append(step["run"])
    return "\n".join(commands), matched


def _opt24_job_commands(wf_doc: dict[str, Any] | None, base: str) -> str:
    return _opt24_matching_job_commands(wf_doc, base)[0]


def _opt24_compiled_kind(log: str, wf_doc: dict[str, Any] | None, base: str) -> str | None:
    commands, matched = _opt24_matching_job_commands(wf_doc, base)
    evidence = f"{commands}\n{log}".lower()
    checks = (
        ("cargo", r"\bcargo\s+(?:test|nextest)\b"),
        ("go", r"\bgo\s+test\b"),
        ("gradle", r"(?:^|[\s/])(?:gradle|gradlew)(?:\s|$)"),
        ("cibuildwheel", r"\bcibuildwheel\b"),
    )
    kind = next((kind for kind, pattern in checks if _re.search(pattern, evidence)), None)
    if kind is not None:
        return kind
    jobs = (wf_doc or {}).get("jobs")
    if isinstance(jobs, dict) and jobs and not matched and not log.strip():
        return "unknown"
    return None


def _opt24_test_step_log(job: dict[str, Any], log: str) -> str:
    steps = [step for step in (job.get("steps") or []) if isinstance(step, dict)]
    test_steps = [step for step in steps
                  if _step_category(str(step.get("name") or "")) == "test"]
    if not test_steps:
        return ""
    bounds: list[tuple[float, float]] = []
    for step in test_steps:
        start = _parse_dt(step.get("started_at"))
        end = _parse_dt(step.get("completed_at"))
        if start is not None and end is not None and end >= start:
            bounds.append((start.timestamp(), end.timestamp()))
    timestamped = [(line, _opt24_log_timestamp(line)) for line in log.splitlines()]
    if bounds and any(stamp is not None for _line, stamp in timestamped):
        return "\n".join(
            line for line, stamp in timestamped
            if stamp is not None and any(start <= stamp <= end for start, end in bounds)
        )
    separate_setup = any(
        _step_category(str(step.get("name") or "")) in _SETUP_BUILD_CATEGORIES
        for step in steps if step not in test_steps
    )
    return "" if separate_setup else log


def _opt24_pre_test_floor(log: str, compiled_kind: str | None) -> float | None:
    if compiled_kind == "cargo":
        match = _OPT24_CARGO_COMPILE_RE.search(log)
        if match:
            return _opt24_duration_seconds(match.group(1))
    command_re = _re.compile(
        r"(?:\bcargo\s+(?:test|nextest)\b|\bgo\s+test\b|"
        r"(?:^|[\s/])(?:gradle|gradlew)(?:\s|$)|\bcibuildwheel\b|"
        r"(?:^|[\s/])pytest(?:\s|$))",
        _re.IGNORECASE,
    )
    result_re = _re.compile(
        r"(?:test result:|\bok\s+\S+|tests?\s+(?:passed|failed)|\bpassed\b)",
        _re.IGNORECASE,
    )
    started: float | None = None
    for line in log.splitlines():
        stamp = _opt24_log_timestamp(line)
        if stamp is None:
            continue
        if started is None and command_re.search(line):
            started = stamp
            continue
        if started is not None and result_re.search(line):
            gap = stamp - started
            return gap if gap > 0 else None
    return None


_SHARD_FLOOR_VERSION = 1
_SHARD_FLOOR_BASIS = "p50_step_timing_before_first_divided_work"


_SHARD_DIMENSION_RE = re.compile(r"(?:^|[_-])(?:shard|partition|chunk)(?:$|[_-])", re.I)
_PLAYWRIGHT_SHARD_ARG_RE = re.compile(
    r"(?:^|\s)--shard\s*=\s*"
    r"(?P<value>(?:(?:\$\{\{[^}\n]+\}\})|[^\s;&|])+)",
    re.I,
)
_MATRIX_REF_RE = re.compile(r"\bmatrix\.([A-Za-z_][A-Za-z0-9_-]*)\b")


def _matrix_variant_values(job_name: str) -> tuple[str, ...] | None:
    match = re.search(r"\(([^()]*)\)\s*$", job_name)
    if not match:
        return None
    values = tuple(part.strip() for part in match.group(1).split(","))
    return values if all(values) else None


def _workflow_shard_scope(
    job_name: str, wf_doc: dict[str, Any] | None,
) -> tuple[int, ...] | None:
    jobs = (wf_doc or {}).get("jobs")
    if not isinstance(jobs, dict):
        return None
    base = _matrix_base_name(job_name)
    leaf = base.rsplit(" / ", 1)[-1]
    for key, spec in jobs.items():
        if not isinstance(spec, dict):
            continue
        strategy = spec.get("strategy")
        matrix = strategy.get("matrix") if isinstance(strategy, dict) else None
        if not isinstance(matrix, dict):
            continue
        declared = spec.get("name")
        candidates = {str(key)}
        if isinstance(declared, str):
            candidates.add(_matrix_base_name(_opt24_static_job_name(declared)))
        if leaf not in candidates and base not in candidates:
            continue
        dimensions = [str(name) for name in matrix if name not in {"include", "exclude"}]
        values = _matrix_variant_values(job_name)
        if values is None or len(values) != len(dimensions):
            return None
        shard_arg_dimensions = {
            ref.group(1)
            for step in (spec.get("steps") or []) if isinstance(step, dict)
            for command in [step.get("run")]
            if isinstance(command, str)
            for shard_arg in _PLAYWRIGHT_SHARD_ARG_RE.finditer(command)
            for ref in _MATRIX_REF_RE.finditer(shard_arg.group("value"))
        }
        shard_positions = tuple(
            index for index, name in enumerate(dimensions)
            if (_SHARD_DIMENSION_RE.search(name)
                or name in shard_arg_dimensions))
        return shard_positions or None
    return None


def _graph_matrix_workflow_path(
    job_name: str, workflow_file: str, graph: dict[str, Any] | None,
) -> str | None:
    nodes_by_workflow = graph or {}
    parts = _matrix_base_name(job_name).split(" / ")
    current = workflow_file
    for index, part in enumerate(parts):
        nodes = nodes_by_workflow.get(current)
        if not isinstance(nodes, dict):
            return False
        match = next((spec for key, spec in nodes.items()
                      if isinstance(spec, dict)
                      and part in {str(key), _matrix_base_name(str(spec.get("name") or ""))}),
                     None)
        if match is None:
            return None
        if index == len(parts) - 1:
            return current if match.get("matrix") is True else None
        uses = str(match.get("uses") or "")
        if not match.get("reusable") or not uses:
            return None
        current = uses.removeprefix("./")
    return None


def _shard_floor_stamp(
    job_name: str,
    wf_doc: dict[str, Any] | None,
    jobs_per_run: list[list[dict[str, Any]]],
    *,
    logs_by_job_id: dict[Any, str] | None = None,
    shard_positions: tuple[int, ...] | None = None,
    runner_scope: str | None = None,
) -> dict[str, Any] | None:
    if shard_positions is None:
        shard_positions = _workflow_shard_scope(job_name, wf_doc)
    target_variant = _matrix_variant_values(job_name)
    if shard_positions is None or target_variant is None:
        return None
    base = _matrix_base_name(job_name)
    fixed_positions = tuple(
        index for index in range(len(target_variant)) if index not in shard_positions)

    def same_shard_group(job: dict[str, Any]) -> bool:
        candidate = _matrix_variant_values(str(job.get("name") or ""))
        return (
            candidate is not None
            and len(candidate) == len(target_variant)
            and all(candidate[index] == target_variant[index]
                    for index in fixed_positions)
        )

    if not runner_scope:
        exact_labels = [
            _job_runner_label(job) or "?"
            for run in jobs_per_run for job in run
            if str(job.get("name") or "") == job_name
        ]
        if exact_labels:
            runner_scope = Counter(exact_labels).most_common(1)[0][0]
    legs_by_run = [
        [job for job in run
         if _matrix_base_name(str(job.get("name") or "")) == base
         and same_shard_group(job)
         and (not runner_scope or (_job_runner_label(job) or "?") == runner_scope)]
        for run in jobs_per_run
    ]
    counts = [len(legs) for legs in legs_by_run if legs]
    if not counts or max(counts) <= 1:
        return None

    fixed: list[float] = []
    work_durations: list[float] = []
    in_step: list[float] = []
    fixed_label_sets: list[set[str]] = []
    logs = logs_by_job_id or {}
    for job in (item for legs in legs_by_run for item in legs):
        steps = _step_durations(job)
        payload_indexes = [
            i for i, (name, _seconds) in enumerate(steps)
            if _step_category(name) in _PAYLOAD_CATEGORIES
        ]
        work_index = next(
            (i for i in payload_indexes if _step_category(steps[i][0]) == "test"),
            payload_indexes[0] if payload_indexes else None)
        if work_index is None:
            continue
        fixed_steps = steps[:work_index]
        fixed.append(sum(
            seconds for name, seconds in fixed_steps
            if _step_category(name) in _SETUP_BUILD_CATEGORIES))
        job_fixed_labels: set[str] = set()
        for name, _seconds in fixed_steps:
            category = _step_category(name)
            if category not in _SETUP_BUILD_CATEGORIES:
                continue
            low = name.lower()
            job_fixed_labels.add(
                "browser" if "browser" in low else
                "setup" if category == "setup" else
                "build" if category == "build" else
                "checkout" if category == "checkout" else "install")
        fixed_label_sets.append(job_fixed_labels)

        work_seconds = steps[work_index][1]
        work_durations.append(work_seconds)
        log = str(logs.get(job.get("id")) or "")
        floor = None
        if log and _step_category(steps[work_index][0]) == "test":
            kind = _opt24_compiled_kind(log, wf_doc, base)
            floor = _opt24_pre_test_floor(_opt24_test_step_log(job, log), kind)
        if floor is not None and 0 < floor < work_seconds:
            in_step.append(floor)

    if not fixed or not work_durations:
        return None
    priority = {"setup": 0, "browser": 1, "build": 2,
                "checkout": 3, "install": 4}
    in_step_p50 = _percentile(in_step, 50) if in_step else None
    divided_p50 = _percentile(work_durations, 50) - (in_step_p50 or 0.0)
    fixed_labels = (set.intersection(*fixed_label_sets)
                    if fixed_label_sets else set())
    return {
        "version": _SHARD_FLOOR_VERSION,
        "floor_s": round(_percentile(fixed, 50), 1),
        "divided_work_s": round(max(0.0, divided_p50), 1),
        "in_step_floor_s": (
            round(in_step_p50, 1) if in_step_p50 is not None else None),
        "n_shards": int(round(_percentile(counts, 50))),
        "basis": _SHARD_FLOOR_BASIS,
        "fixed_parts": sorted(fixed_labels, key=lambda item: priority[item]),
    }


def _opt24_floor_label(seconds: float) -> str:
    whole = max(0, round(seconds))
    hours, rem = divmod(whole, 3600)
    minutes, secs = divmod(rem, 60)
    parts = []
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if secs or not parts:
        parts.append(f"{secs}s")
    return " ".join(parts)


def _detect_opt24_long_test_no_sharding(
    wf_path: str, jobs_per_run: list[list[dict[str, Any]]], start_idx: int,
    monthly_volume: int | None = None, sharded_bases: "set[str] | None" = None,
    wf_doc: "dict[str, Any] | None" = None,
    overlap_withheld: "list[dict[str, Any]] | None" = None,
    logs_by_job_id: "dict[Any, str] | None" = None,
    repo_root: "str | Path | None" = None,
    opt24_withheld: "list[dict[str, Any]] | None" = None,
) -> list[dict[str, Any]]:
    sharded_bases = sharded_bases or set()
    go_states = _go_filter_states(wf_doc or {}, repo_root)
    non_go_sharded = (_sharded_bases(wf_doc, repo_root, include_go=False)
                      if go_states and wf_doc else set())
    matrix_legs = set(_detect_common_suffix_matrices(jobs_per_run))
    matrix_legs |= _numeric_shard_matrix_legs(jobs_per_run)
    by_base: dict[str, list[tuple[float, str]]] = {}
    inst_by_base: dict[str, list[dict[str, Any]]] = {}
    all_by_base: dict[str, list[tuple[float, str]]] = {}
    has_shard_sibling: dict[str, bool] = {}
    for run_jobs in jobs_per_run:
        for j in run_jobs:
            name = str(j.get("name", ""))
            base = _matrix_base_name(name)
            d, url = _job_dur_url(j)
            if d is None or d <= 0:
                continue
            all_by_base.setdefault(base, []).append((d, url))
            if name in matrix_legs:
                continue  # a heterogeneous-matrix leg → OPT25 handles it
            if not _TEST_JOB_RE.search(base):
                continue
            by_base.setdefault(base, []).append((d, url))
            inst_by_base.setdefault(base, []).append(j)
            inner = _MATRIX_PARENS_RE.search(name)
            if inner and _SHARD_NAME_RE.search(inner.group(0)):
                has_shard_sibling[base] = True
            else:
                has_shard_sibling.setdefault(base, False)
    out: list[dict[str, Any]] = []
    idx = start_idx
    for base, samples in by_base.items():
        go_state, go_reason = go_states.get(base, (None, None))
        go_unverified = go_state == "unknown" and base not in non_go_sharded
        if has_shard_sibling.get(base) or (base in sharded_bases and not go_unverified):
            continue  # sharding already configured (name parens, split axis, or splitter cmd)
        if len(samples) < 2:
            continue
        durs = [d for d, _ in samples]
        p50 = _percentile(durs, 50)
        if p50 < 300:  # catalog threshold: 5 min
            continue
        if _DYNAMIC_TEST_GATE_RE.search(base):
            continue
        short = [d for d in durs if d < max(90.0, 0.25 * p50)]
        if len(short) >= max(2, round(0.2 * len(durs))):
            continue
        if go_unverified:
            if opt24_withheld is not None:
                opt24_withheld.append({"workflow_file": wf_path, "job": base,
                                       "pattern": "OPT24",
                                       "gate": _GO_PARTITION_UNVERIFIED_GATE})
            continue
        partition_note = go_reason if go_state == "broken" else None
        decomp = _measured_decomposition(_decompose_job_steps(inst_by_base.get(base, [])))
        _payload = ([n for n, c, _p in decomp["steps"] if c in _PAYLOAD_CATEGORIES]
                    if decomp is not None else ["(no step timings)"])
        if _steps_overlap_in_yaml(wf_doc, base, _payload):
            if overlap_withheld is not None:
                overlap_withheld.append({"workflow_file": wf_path, "job": base,
                                         "pattern": "OPT24",
                                         "gate": _DOMINANT_STEP_OVERLAP_GATE})
            continue
        wc = round(p50 / 2.0, 1)
        shardable = p50
        if decomp is not None and decomp["payload_s"] > 0:
            shardable = min(decomp["payload_s"], p50)
            wc = round(shardable / 2.0, 1)
        logged_job = next((j for j in inst_by_base.get(base, [])
                           if (logs_by_job_id or {}).get(j.get("id"))), None)
        base_log = (str((logs_by_job_id or {}).get(logged_job.get("id")) or "")
                    if logged_job is not None else "")
        compiled_kind = _opt24_compiled_kind(base_log, wf_doc, base)
        test_step_log = (_opt24_test_step_log(logged_job, base_log)
                         if logged_job is not None else "")
        pre_test_floor = _opt24_pre_test_floor(test_step_log, compiled_kind)
        go_package = (_opt24_go_package_fact(test_step_log)
                      if compiled_kind == "go" else None)
        if (go_package is not None
                and float(go_package["seconds"]) / p50
                < _OPT24_GO_PACKAGE_DOMINANT_SHARE):
            go_package = None
        if (compiled_kind == "go" and go_package is None
                and logs_by_job_id is not None):
            continue
        compile_note = ""
        measure_first = compiled_kind is not None and pre_test_floor is None
        go_extra_unsized = ""
        if go_package is not None:
            shardable = min(float(go_package["seconds"]), p50)
            outside = p50 - float(go_package["total_s"])
            wc = round(min(shardable / 2.0, p50 / 2.0), 1)
            measure_first = False
            if outside > 0:
                pre_test_floor = outside
                cost = (f"With two shards, the measured repeated floor adds about "
                        f"{_opt24_floor_label(pre_test_floor)} of runner time per run.")
            else:
                pre_test_floor = None
                go_extra_unsized = (
                    "package times overlap, so the floor the second leg repeats "
                    "is not measurable")
                cost = ("With two shards, the second leg adds runner time per run "
                        f"that is unsized ({go_extra_unsized}).")
            compile_note = (
                f"Go package `{go_package['package']}` accounts for "
                f"{float(go_package['share']) * 100:.0f}% of the package time "
                f"({shardable:.0f}s). {cost}"
            )
        elif pre_test_floor is not None:
            pre_test_floor = min(pre_test_floor, shardable)
            shardable = max(0.0, shardable - pre_test_floor)
            wc = round(shardable / 2.0, 1)
            if wc <= 5.0:
                wc = 0.0
            floor_label = _opt24_floor_label(pre_test_floor)
            compile_note = (
                f"Measured pre-test compile floor: {floor_label}; every shard "
                f"repeats it, leaving about {_opt24_floor_label(shardable)} of "
                "shardable test work in this step."
            )
        elif measure_first:
            wc = 0.0
            compile_note = (
                f"This {compiled_kind} test step has no measurable pre-test compile "
                "split. Measure that repeated floor before choosing a shard count; no saving "
                "is credited yet."
            )
        p95 = _percentile(durs, 95)
        slow_d, slow_url = max(samples, key=lambda du: du[0])
        ranked = sorted(
            ((b, _percentile([d for d, _ in s], 50),
              _percentile([d for d, _ in s], 95), len(s),
              max(s, key=lambda du: du[0]))
             for b, s in all_by_base.items()),
            key=lambda r: -r[1])
        siblings = [r for r in ranked if r[0] != base]
        if siblings:
            relations = _job_needs_relations(wf_doc or {}, base)
            seq_sibs = [r for r in siblings
                        if relations.get(r[0]) in ("before", "after")]
            par_sibs = [r for r in siblings
                        if relations.get(r[0]) not in ("before", "after")]
            parallel_longer = [r for r in par_sibs if r[1] >= p50]
            is_global_pole = not parallel_longer
            wc_eff = 0.0 if parallel_longer else wc
            rows: list[list[str]] = []
            for b, bp50, bp95, bn, (bsd, bsurl) in ranked:
                if b == base:
                    role = ("**long pole — one serial job, no shard axis**"
                            if is_global_pole else
                            "**flagged: long unsharded test job (a concurrent job gates the run)**")
                elif relations.get(b) == "after":
                    role = "runs after — `needs:` this job (sequential)"
                elif relations.get(b) == "before":
                    role = "runs before — this job `needs:` it (sequential)"
                elif bp50 > p50:
                    role = "runs in parallel, LONGER than this job"
                elif bp50 == p50:
                    role = "runs in parallel, AS LONG as this job (also gates)"
                else:
                    role = "runs in parallel, finishes before this job"
                rows.append([f"`{b}`", f"{bp50:.0f}s", f"{bp95:.0f}s", str(bn),
                             _link(bsd, bsurl), role])
            if parallel_longer:
                slower = parallel_longer[0]
                gating = (f"`{slower[0]}` runs concurrently and is at least as long "
                          f"({slower[1]:.0f}s), so IT — not this job — gates the run's "
                          f"wall-clock; sharding this job alone won't cut the run.")
            elif not seq_sibs:
                gating = ("Every other job finishes earlier and in parallel, so "
                          "the run's wall-clock is gated by this one serial job.")
            elif par_sibs:
                gating = ("Every other job is either concurrent with it or "
                          "`needs:`-chained around it, so the run's wall-clock is "
                          "still gated by this one serial job.")
            else:
                gating = ("Every other job is `needs:`-chained around it — running "
                          "before or after, never concurrently — so the run's "
                          "wall-clock is still gated by this one serial job.")
            next_job = siblings[0]
            gap_clause = ""
            if p50 > next_job[1] > 0:
                ratio = p50 / next_job[1]
                gap_clause = (f" — {ratio:.1f}× the next-longest job "
                              f"(`{next_job[0]}`, {next_job[1]:.0f}s)")
            pole_phrase = ("the long pole of this workflow" if is_global_pole
                           else "a long unsharded test job in this workflow")
            if is_global_pole:
                why = (f"The run waits on `{base}` because no concurrent job takes as "
                       f"long; splitting it across parallel shards parallelizes the long "
                       f"pole, cutting the critical path by ~{wc_eff:.0f}s")
            else:
                why = (f"`{parallel_longer[0][0]}` runs concurrently and is at least as "
                       f"long, so sharding `{base}` alone doesn't cut the run's wall-clock "
                       f"(~0s saved until that job is addressed too)")
            me = _measured_evidence(
                ["Job", "P50", "P95", "Samples", "Slowest run (job log)", "Role"],
                rows,
                summary=(f"`{base}` is {pole_phrase} at P50 {p50:.0f}s "
                         f"(P95 {p95:.0f}s) over {len(samples)} sampled runs{gap_clause}, "
                         f"and it runs as a single job with no `shard`/`partition` axis. "
                         f"{gating}"),
                note=(f"Each link opens that job's slowest observed run. {why} "
                      f"(does not reduce runner-minutes)."))
        else:
            me = _measured_evidence(
                ["Job", "P50", "P95", "Samples", "Slowest run (job log)"],
                [[f"`{base}`", f"{p50:.0f}s", f"{p95:.0f}s", str(len(samples)),
                  _link(slow_d, slow_url)]],
                summary=(f"`{base}` runs unsharded at P50 {p50:.0f}s (P95 {p95:.0f}s) "
                         f"over {len(samples)} sampled runs — no `shard`/`partition` "
                         f"axis in any sampled job name."),
                note=("The link opens the slowest observed run's job log. Sharding "
                      "splits this work across parallel jobs, cutting the critical "
                      f"path by ~{wc:.0f}s (does not reduce runner-minutes)."))
        if compile_note:
            me["note"] = f"{me['note']} {compile_note}"
        if partition_note:
            split_clause = ("its matrix legs pass `go test` -run/-skip filters "
                            f"that do not partition its tests: {partition_note}")
            me["summary"] = (me["summary"]
                             .replace("it runs as a single job with no "
                                      "`shard`/`partition` axis", split_clause)
                             .replace(f"`{base}` runs unsharded at", f"`{base}` runs at")
                             .replace("— no `shard`/`partition` axis in any sampled "
                                      "job name", f"— {split_clause}"))
        wc_final = wc if not siblings else wc_eff
        size_note = ("sharding parallelizes the long pole after subtracting work every "
                     "shard repeats; added shards add roughly (N−1) × the pre-test floor "
                     "in runner minutes") if (
                         not siblings or is_global_pole) else (
            "a longer concurrent job gates the run, so sharding this one saves ~0 "
            "wall-clock until that job is addressed; no runner-min saving either")
        if measure_first:
            size_note = compile_note
        evidence_text = (
            f"job `{base}` p50 {p50:.0f}s over {len(samples)} runs, no shard "
            "axis observed (job names lack a `shard` / `partition` matrix marker)"
        )
        if compile_note:
            evidence_text += f"; {compile_note}"
        if partition_note:
            evidence_text = (
                f"job `{base}` p50 {p50:.0f}s over {len(samples)} runs; its Go "
                f"matrix filters do not partition the tests: {partition_note}")
            if compile_note:
                evidence_text += f"; {compile_note}"
        idx += 1
        finding = _new_finding(
            "OPT24", "HIGH", "Long Test Job Without Sharding", wf_path, base,
            evidence_text,
            "long-test-job-without-sharding",
            "opt24--long-test-job-without-sharding", idx,
            wc_p50=wc_final, rm=0.0,
            size_note=size_note,
            realization=("direct" if wc_final > 0 else "none"), measured_evidence=me,
        )
        if pre_test_floor is not None:
            finding["pre_test_floor_s"] = round(pre_test_floor, 1)
            finding["shardable_test_s"] = round(shardable, 1)
            separate_setup = (float(decomp.get("setup_build_s", 0))
                              if decomp is not None and go_package is None
                              else 0.0)
            finding["runner_minute_setup_floor_s"] = round(
                pre_test_floor + separate_setup, 1)
        elif measure_first:
            finding["pre_test_floor_unmeasured"] = True
        elif go_extra_unsized:
            pass
        elif decomp is not None and decomp.get("setup_build_s", 0) > 0:
            finding["runner_minute_setup_floor_s"] = round(
                float(decomp["setup_build_s"]), 1)
        if go_package is not None:
            finding["go_dominant_package"] = go_package["package"]
            finding["go_package_share"] = go_package["share"]
            if go_extra_unsized:
                finding["go_shard_extra_runner_unsized_reason"] = go_extra_unsized
            else:
                finding["go_shard_extra_runner_s"] = finding[
                    "runner_minute_setup_floor_s"]
        out.append(finding)
    return out


def _opt24_representative_log_jobs(
    jobs_per_run: list[list[dict[str, Any]]], findings: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    selected: list[dict[str, Any]] = []
    seen: set[Any] = set()
    for finding in findings:
        jobs = finding.get("affected_jobs") or []
        base = str(jobs[0]) if jobs else ""
        candidates = [
            (duration, job)
            for run_jobs in jobs_per_run
            for job in run_jobs
            if _matrix_base_name(str(job.get("name") or "")) == base
            and (duration := _job_duration_s(job)) is not None
            and duration > 0
            and _job_has_log(job)
        ]
        if not candidates:
            continue
        target = _percentile([duration for duration, _job in candidates], 50)
        job = min(candidates, key=lambda pair: abs(pair[0] - target))[1]
        job_id = job.get("id")
        if job_id is not None and job_id not in seen:
            seen.add(job_id)
            selected.append(job)
    return selected


def _shard_floor_representative_log_job(
    job_name: str, jobs_per_run: list[list[dict[str, Any]]],
    *, runner_scope: str | None = None,
) -> dict[str, Any] | None:
    base = _matrix_base_name(job_name)
    candidates = [
        (duration, job)
        for run in jobs_per_run
        for job in run
        if _matrix_base_name(str(job.get("name") or "")) == base
        and (not runner_scope
             or (_job_runner_label(job) or "?") == runner_scope)
        and (duration := _job_duration_s(job)) is not None
        and duration > 0
        and _job_has_log(job)
    ]
    if not candidates:
        return None
    target = _percentile([duration for duration, _job in candidates], 50)
    return min(candidates, key=lambda pair: abs(pair[0] - target))[1]


_PR_TRIGGER_EVENTS = frozenset({"pull_request", "pull_request_target", "merge_group"})


def _on_has_pr_trigger(on: Any) -> bool:
    if isinstance(on, str):
        return on in _PR_TRIGGER_EVENTS
    if isinstance(on, (list, dict)):
        return any(e in _PR_TRIGGER_EVENTS for e in on)
    return False


def _git_out(root: "Path", *args: str) -> str | None:
    try:
        proc = subprocess.run(["git", "-C", str(root), *args],
                              capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as e:
        logger.debug("git %s failed under %s: %s", " ".join(args), root, e)
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def _repo_slug_from_remote(url: str) -> str | None:
    u = url.strip().removesuffix(".git")
    m = re.search(r"[:/]([^/:]+/[^/]+)$", u)
    return m.group(1).lower() if m else None


def _root_is_clone_of(root: "Path | None", repo: str | None) -> bool:
    if root is None or not repo:
        return False
    url = _git_out(root, "remote", "get-url", "origin")
    if not url:
        logger.debug("no origin remote under %s — using the gh contents API for "
                     "workflow YAML rather than an unverifiable checkout", root)
        return False
    slug = _repo_slug_from_remote(url)
    if slug != repo.strip().lower():
        logger.warning(
            "--root %s is a checkout of %s, not %s — reading workflow YAML from the "
            "gh contents API instead. (A mismatched --root would size one repo's "
            "workflows against another repo's timings.)", root, slug or url, repo)
        return False
    return True


def _workflows_are_dirty(root: "Path | None") -> bool:
    if root is None:
        return False
    out = _git_out(root, "status", "--porcelain", "--", ".github/workflows")
    return bool(out)


def _detached_head_matches_default(root: "Path", default_branch: str) -> bool:
    head = _git_out(root, "rev-parse", "HEAD")
    for ref in (f"refs/remotes/origin/{default_branch}", f"refs/heads/{default_branch}"):
        tip = _git_out(root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
        if tip:
            return bool(head) and head == tip
    return False


def _root_branch_skew(root: "Path | None",
                      default_branch: str | None) -> dict[str, Any] | None:
    if root is None or not default_branch:
        return None
    branch = _git_out(root, "rev-parse", "--abbrev-ref", "HEAD")
    if not branch:
        return None
    if branch == "HEAD":
        if _detached_head_matches_default(root, default_branch):
            return None                   # CI / worktree checkout of the default tip
        return {"branch": None, "default_branch": default_branch,
                "reason": "the checkout is on a DETACHED HEAD, not the default branch "
                          f"`{default_branch}`"}
    if branch != default_branch:
        return {"branch": branch, "default_branch": default_branch,
                "reason": f"the checkout is on branch `{branch}`, not the default "
                          f"branch `{default_branch}` the sampled runs came from"}
    remote_ref = f"origin/{default_branch}"
    if _git_out(root, "rev-parse", "--verify", "--quiet", remote_ref) is None:
        return None                       # no tracking ref — nothing we can compare to
    counts = _git_out(root, "rev-list", "--left-right", "--count",
                      f"HEAD...{remote_ref}")
    if not counts:
        return None
    try:
        ahead, behind = (int(x) for x in counts.split())
    except ValueError:
        return None
    if not ahead and not behind:
        return None
    parts = []
    if behind:
        parts.append(f"{behind} commit(s) BEHIND `{remote_ref}`")
    if ahead:
        parts.append(f"{ahead} local commit(s) not on `{remote_ref}`")
    return {"branch": branch, "default_branch": default_branch,
            "ahead": ahead, "behind": behind,
            "reason": f"the checkout is on `{branch}` but is " + " and ".join(parts)}


def _read_local_workflow(root: "Path | None", wf_path: str) -> str | None:
    if root is None or not wf_path:
        return None
    try:
        base = root.resolve()
        target = (base / wf_path).resolve()
        if not target.is_relative_to(base) or not target.is_file():
            return None
        return target.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError) as e:
        logger.debug("could not read local workflow %s: %s", wf_path, e)
        return None


def _fetch_workflow_docs(
    client: "GhClient", repo: str, wf_paths: Any,
    *, root: "Path | None" = None,
    source_counts: dict[str, int] | None = None,
) -> dict[str, dict[str, Any]]:
    try:
        import yaml  # PyYAML is already a skill dependency (scan.py parses with it)
    except ImportError:
        logger.debug("PyYAML unavailable — workflow-file signals fall back to "
                     "observed/heuristic defaults")
        return {}
    counts = source_counts if source_counts is not None else {}
    counts.setdefault("checkout", 0)
    counts.setdefault("api", 0)

    def _parse(text: str | None, wf_path: str, source: str) -> dict[str, Any] | None:
        if text is None:
            return None
        try:
            parsed = yaml.safe_load(text)
        except yaml.YAMLError as e:
            logger.debug("could not parse %s from the %s: %s", wf_path, source, e)
            return None
        return parsed if isinstance(parsed, dict) and parsed else None

    def _api_text(wf_path: str) -> str | None:
        doc = client.json(f"repos/{repo}/contents/{wf_path}", allow_missing=True)
        content = doc.get("content") if isinstance(doc, dict) else None
        if not content:
            return None
        try:
            return base64.b64decode(content).decode("utf-8", "replace")
        except ValueError as e:
            logger.debug("could not decode %s: %s", wf_path, e)
            return None

    paths = list(dict.fromkeys(p for p in wf_paths if p))  # dedup, keep order
    docs: dict[str, dict[str, Any]] = {}
    api_paths: list[str] = []
    for wf_path in paths:
        parsed = _parse(_read_local_workflow(root, wf_path), wf_path, "checkout")
        if parsed is not None:
            docs[wf_path] = parsed
            counts["checkout"] += 1
        else:
            api_paths.append(wf_path)
    _prefetch_json(client, [f"repos/{repo}/contents/{p}" for p in api_paths],
                   allow_missing=True)
    for wf_path in api_paths:
        parsed = _parse(_api_text(wf_path), wf_path, "contents API")
        if parsed is not None:
            docs[wf_path] = parsed
            counts["api"] += 1
    return docs


def _declared_pr_workflows(
    client: "GhClient", repo: str, wf_paths: Any,
    *, wf_docs: dict[str, dict[str, Any]] | None = None,
) -> frozenset[str]:
    docs = wf_docs if wf_docs is not None else _fetch_workflow_docs(client, repo, wf_paths)
    out: set[str] = set()
    for wf_path, parsed in docs.items():
        on = parsed.get("on")
        if on is None:
            on = parsed.get(True)  # PyYAML parses the bare key `on:` as boolean True
        if _on_has_pr_trigger(on):
            out.add(wf_path)
    return frozenset(out)


_SPLIT_AXIS_RE = _re.compile(r"shard|partition|chunk|split|group[-_](index|num|id)|"
                             r"ci[-_]?node[-_]?(index|total)", _re.IGNORECASE)
_SHARD_CMD_RE = _re.compile(
    r"--splits?\b|--split[-_]?index\b|--shard(?:[=\s/]|\b)|--num[-_]?shards\b|"
    r"--partition\b|nextest\s+\S*\s*partition|--ci-node-index\b|--ci-node-total\b",
    _re.IGNORECASE)


_GO_RUN_FILTER_RE = _re.compile(
    r"\bgo\s+test\b[^\n]*?\s-(?:test\.)?(?:run|skip)(?:[=\s]|$)", _re.IGNORECASE)
_GO_TEST_CMD_RE = _re.compile(r"\bgo\s+test\b")
_GO_MATRIX_EXPR_RE = _re.compile(
    r"^\$\{\{\s*matrix\.([A-Za-z_][A-Za-z0-9_-]*)\s*}}$")
_GO_SHELL_VAR_RE = _re.compile(r"^\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))$")
_GO_TEST_FUNC_RE = _re.compile(
    r"(?m)^func\s+((Test|Fuzz|Example)([A-Za-z0-9_]*))\s*\(([^)]*)\)")
_GO_TEST_VALUE_FLAGS = frozenset({
    "timeout", "count", "p", "parallel", "cpu", "tags", "coverprofile",
    "covermode", "coverpkg", "bench", "benchtime", "o", "exec", "shuffle",
    "ldflags", "gcflags", "asmflags", "mod", "modfile", "vet", "outputdir",
    "cpuprofile", "memprofile", "memprofilerate", "blockprofile",
    "blockprofilerate", "mutexprofile", "mutexprofilefraction", "trace",
    "fuzz", "fuzztime", "fuzzminimizetime", "buildmode", "compiler",
    "installsuffix", "pkgdir", "toolexec", "overlay", "pgo", "run", "skip",
    "list", "test.run", "test.skip", "test.timeout", "test.count",
})
_GO_FILE_CONSTRAINTS = frozenset({
    "aix", "android", "darwin", "dragonfly", "freebsd", "illumos", "ios", "js",
    "linux", "netbsd", "openbsd", "plan9", "solaris", "wasip1", "windows",
    "386", "amd64", "arm", "arm64", "loong64", "mips", "mipsle", "mips64",
    "mips64le", "ppc64", "ppc64le", "riscv64", "s390x", "wasm",
})
_GO_PARTITION_UNVERIFIED_GATE = "go_matrix_partition_unverified"
_OPT24_WITHHELD_DOC_KEY = "opt24_withheld_candidates"


def _go_test_commands(run: str) -> list[list[str]]:
    import shlex
    text = run.replace("\\\r\n", " ").replace("\\\n", " ")
    exprs: list[str] = []

    def _hold(match: "_re.Match[str]") -> str:
        exprs.append(match.group(0))
        return f"\x00{len(exprs) - 1}\x00"

    text = _re.sub(r"\$\{\{.*?}}", _hold, text)
    text = _re.sub(r"(?<=\s)\d*(?:>>?|<)(?:&\d+|\s*[^\s;&|]+)", " ", text)
    out: list[list[str]] = []
    for line in text.splitlines():
        if not _GO_TEST_CMD_RE.search(line):
            continue
        try:
            lexer = shlex.shlex(line, posix=True, punctuation_chars=";&|")
            lexer.whitespace_split = True
            tokens = list(lexer)
        except ValueError:
            out.append(["\x00unreadable\x00"])
            continue
        tokens = [_re.sub(r"\x00(\d+)\x00", lambda m: exprs[int(m.group(1))], t)
                  for t in tokens]
        for i in range(len(tokens) - 1):
            if tokens[i] == "go" and tokens[i + 1] == "test":
                argv: list[str] = []
                for token in tokens[i + 2:]:
                    if token and set(token) <= set(";&|"):
                        break
                    argv.append(token)
                out.append(argv)
    return out


def _go_matrix_axis_values(matrix: dict[str, Any], axis: str) -> "tuple[list[str] | None, bool]":
    if "exclude" in matrix:
        return None, False
    base = matrix.get(axis)
    include = matrix.get("include")
    include = include if isinstance(include, list) else []
    in_include = [entry for entry in include
                  if isinstance(entry, dict) and axis in entry]
    if isinstance(base, list):
        if in_include:
            return None, False
        raw, from_include = base, False
    elif base is None and in_include and len(in_include) == len(include):
        raw, from_include = [entry[axis] for entry in in_include], True
    else:
        return None, False
    if any(isinstance(value, (dict, list)) or value is None
           or "${{" in str(value) for value in raw):
        return None, False
    return [str(value) for value in raw], from_include


def _go_regex_is_portable(value: str) -> bool:
    if "/" in value or "[:" in value:
        return False
    if _re.search(r"\\[pPQzC1-9]", value):
        return False
    if _re.search(r"\(\?(?!:|i\))", value):
        return False
    return True


def _go_package_dir(
    package: str, workdir: Path, root: Path,
) -> "Path | None":
    if "..." in package or package.startswith("-"):
        return None
    if package == "." or package.startswith("./"):
        target = (workdir / package).resolve()
    elif "." in package.split("/", 1)[0]:
        module = None
        for gomod in (workdir / "go.mod", root / "go.mod"):
            try:
                found = _re.search(r"(?m)^module\s+(\S+)",
                                   gomod.read_text(encoding="utf-8"))
            except (OSError, UnicodeError):
                continue
            if found:
                module, mod_root = found.group(1), gomod.parent
                break
        if module is None or not (package == module
                                  or package.startswith(module + "/")):
            return None
        target = (mod_root / package[len(module):].lstrip("/")).resolve()
    else:
        return None
    try:
        target.relative_to(root.resolve())
    except ValueError:
        return None
    return target if target.is_dir() else None


def _go_package_tests(package_dir: Path) -> "tuple[set[str], set[str]]":
    certain: set[str] = set()
    uncertain: set[str] = set()
    for path in sorted(package_dir.glob("*_test.go")):
        try:
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        stem_parts = path.name[:-len("_test.go")].split("_")
        constrained = bool(
            _re.search(r"(?m)^//\s*(?:go:build|\+build)\b", source)
            or (len(stem_parts) > 1 and stem_parts[-1] in _GO_FILE_CONSTRAINTS))
        has_output = bool(_re.search(r"(?mi)^\s*//\s*(?:unordered\s+)?output:", source))
        for name, kind, suffix, params in _GO_TEST_FUNC_RE.findall(source):
            if suffix and suffix[0].islower():
                continue
            if kind == "Example" and not has_output:
                continue
            if name == "TestMain" and "testing.M" in params:
                continue
            if kind == "Example" or constrained:
                uncertain.add(name)
            else:
                certain.add(name)
    return certain, uncertain - certain


def _go_matrix_split_status(
    job: dict[str, Any], matrix: Any, root: str | Path | None = None,
    doc: "dict[str, Any] | None" = None,
) -> "tuple[str | None, str | None]":
    if not isinstance(matrix, dict) or not matrix:
        return None, None
    doc = doc if isinstance(doc, dict) else {}

    def _env(owner: Any) -> dict[str, Any]:
        env = owner.get("env") if isinstance(owner, dict) else None
        return env if isinstance(env, dict) else {}

    def _workdir(step: dict[str, Any]) -> Any:
        for owner in (step, (job.get("defaults") or {}).get("run")
                      if isinstance(job.get("defaults"), dict) else None,
                      (doc.get("defaults") or {}).get("run")
                      if isinstance(doc.get("defaults"), dict) else None):
            if isinstance(owner, dict) and owner.get("working-directory"):
                return owner.get("working-directory")
        return None

    states: list[tuple[str, str | None]] = []
    for step in job_walk(job).steps():
        run = str(step.get("run", "") or "")
        if not _GO_TEST_CMD_RE.search(run):
            continue
        env = {**_env(doc), **_env(job), **_env(step)}
        mentions_matrix = "matrix." in f"{run}\n{env}"
        for argv in _go_test_commands(run):
            filters: list[tuple[str, str]] = []
            packages: list[str] = []
            readable = argv != ["\x00unreadable\x00"]
            listing = False
            i = 0
            while readable and i < len(argv):
                token = argv[i]
                if token in ("-args", "--args"):
                    break
                if token.startswith("-"):
                    flag, eq, value = token.lstrip("-").partition("=")
                    if flag == "C":
                        readable = False  # runs in another directory
                        break
                    if flag == "list":
                        listing = True  # lists tests; runs none
                        break
                    if flag in ("run", "skip", "test.run", "test.skip"):
                        if not eq:
                            i += 1
                            value = argv[i] if i < len(argv) else ""
                        filters.append((flag.rsplit(".", 1)[-1], value))
                    elif not eq and flag in _GO_TEST_VALUE_FLAGS:
                        i += 1
                    i += 1
                    continue
                packages.append(token)
                i += 1
            if listing or (readable and not filters):
                continue
            if not mentions_matrix and readable:
                continue  # a literal filter: not a matrix split
            axis = None
            if readable and len(filters) == 1:
                mode, value = filters[0]
                expr = _GO_MATRIX_EXPR_RE.match(value.strip())
                var = _GO_SHELL_VAR_RE.match(value.strip())
                if expr:
                    axis = expr.group(1)
                elif var:
                    mapped = _GO_MATRIX_EXPR_RE.match(
                        str(env.get(var.group(1) or var.group(2), "")).strip())
                    axis = mapped.group(1) if mapped else None
            if axis is None:
                if mentions_matrix:
                    states.append(("unknown",
                                   "the matrix value's path into the go test "
                                   "filter cannot be read statically"))
                continue
            values, from_include = _go_matrix_axis_values(matrix, axis)
            if values is None:
                states.append(("unknown", "the matrix filter values are generated "
                                          "or cannot be read statically"))
                continue
            if len(values) < 2:
                states.append(("broken", "the matrix gives the filter one value, "
                                         "so every test runs in one leg"))
                continue
            repeated = sorted({v for v in values if values.count(v) > 1})
            if repeated:
                if from_include:
                    states.append(("unknown", "include entries repeat a filter "
                                              "value across other matrix axes"))
                else:
                    states.append(("broken", f"{len(values) - len(set(values))} "
                                             "leg(s) repeat another leg's filter"))
                continue
            workdir = _workdir(step)
            if root is None or (workdir is not None and (
                    "${{" in str(workdir) or str(workdir).startswith("/"))):
                states.append(("unknown", "the package's test sources are not "
                                          "readable from a local checkout"))
                continue
            root_path = Path(root)
            base_dir = root_path / str(workdir) if workdir else root_path
            pkgs = packages or ["."]
            package_dir = (_go_package_dir(pkgs[0], base_dir, root_path)
                           if len(pkgs) == 1 else None)
            certain, uncertain = (_go_package_tests(package_dir)
                                  if package_dir is not None else (set(), set()))
            if not certain:
                states.append(("unknown", "the tests of one literal Go package "
                                          "could not be read from the checkout"))
                continue
            if not all(_go_regex_is_portable(v) for v in values):
                states.append(("unknown", "a filter uses regex syntax (subtest "
                                          "levels, POSIX or Unicode classes, "
                                          "flags) not checked here"))
                continue
            try:
                regexes = [_re.compile(v) for v in values]
            except _re.error:
                states.append(("unknown", "a filter is not a readable regex"))
                continue

            def _legs(name: str) -> int:
                hits = sum(bool(rx.search(name)) for rx in regexes)
                return hits if mode == "run" else len(regexes) - hits

            bad = [(name, _legs(name)) for name in sorted(certain)
                   if _legs(name) != 1]
            if bad:
                name, legs = bad[0]
                where = "no leg" if legs == 0 else f"{legs} legs"
                more = f" (and {len(bad) - 1} more)" if len(bad) > 1 else ""
                states.append(("broken", f"`{name}` runs in {where}{more}"))
            elif any(_legs(name) != 1 for name in uncertain):
                states.append(("unknown", "only build-constrained tests or "
                                          "examples fall outside the split"))
            else:
                states.append(("verified", None))
    for wanted in ("broken", "unknown", "verified"):
        for state, reason in states:
            if state == wanted:
                return state, reason
    return None, None


def _go_matrix_run_split(
    job: dict[str, Any], matrix: Any, root: str | Path | None = None,
    doc: "dict[str, Any] | None" = None,
) -> bool:
    return _go_matrix_split_status(job, matrix, root, doc)[0] in (
        "verified", "unknown")


def _sharded_bases(
    doc: dict[str, Any], root: str | Path | None = None,
    *, include_go: bool = True,
) -> set[str]:
    jobs = doc.get("jobs")
    if not isinstance(jobs, dict):
        return set()
    out: set[str] = set()
    for key, job in jobs.items():
        if not isinstance(job, dict):
            continue
        strategy = job.get("strategy") or {}
        matrix = strategy.get("matrix") if isinstance(strategy, dict) else None
        axis_sharded = isinstance(matrix, dict) and any(
            _SPLIT_AXIS_RE.search(str(k)) for k in matrix
            if k not in ("include", "exclude"))
        cmd_sharded = any(
            _SHARD_CMD_RE.search(str(s.get("run", "") or ""))
            for s in job_walk(job).steps())
        go_split = include_go and _go_matrix_run_split(job, matrix, root, doc)
        if not (axis_sharded or cmd_sharded or go_split):
            continue
        name = job.get("name")
        for cand in (name if isinstance(name, str) and "${{" not in name else None, key):
            if cand:
                out.add(_matrix_base_name(str(cand)))
    return out


def _go_filter_states(
    doc: dict[str, Any], root: str | Path | None = None,
) -> dict[str, tuple[str, str | None]]:
    jobs = doc.get("jobs") if isinstance(doc, dict) else None
    if not isinstance(jobs, dict):
        return {}
    out: dict[str, tuple[str, str | None]] = {}
    for key, job in jobs.items():
        if not isinstance(job, dict):
            continue
        strategy = job.get("strategy") or {}
        matrix = strategy.get("matrix") if isinstance(strategy, dict) else None
        state, reason = _go_matrix_split_status(job, matrix, root, doc)
        if state is None:
            continue
        name = job.get("name")
        for candidate in (name if isinstance(name, str) and "${{" not in name else None,
                          key):
            if candidate:
                out[_matrix_base_name(str(candidate))] = (state, reason)
    return out



_CACHE_FAMILY = {"OPT2", "OPT3", "OPT5", "OPT6", "OPT9", "OPT41", "OPT42", "OPT61"}

_CACHE_MISS_RE = _re.compile(r"cache not found for|cache miss|no cache entry", _re.I)
_CACHE_HIT_RE = _re.compile(
    r"cache restored from key|cache hit for|cache restored successfully|"
    r"cache hit, replaying", _re.I)
_TS_PREFIX_RE = _re.compile(r"^\S+Z\s+")  # leading ISO timestamp on each log line

_INSTALL_ACTIVITY_RE = _re.compile(
    r"\b(pnpm|npm|yarn|bun)\s+(install|ci|i)\b|--frozen-lockfile|"
    r"packages:\s*\+|added \d+ packages|resolved \d+|"
    r"turbo run|nx run|tsc\b|vite build|next build|"
    r"playwright install|cargo build|go build|pip install|poetry install",
    _re.I)


def _log_has_install_activity(log: str) -> bool:
    return bool(_INSTALL_ACTIVITY_RE.search(log or ""))

_CACHE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "OPT5": ("pnpm",),
    "OPT2": ("playwright",),
    "OPT3": ("turbo",), "OPT41": ("turbo",), "OPT42": ("turbo",),
    "OPT6": (), "OPT9": (), "OPT61": (),
}


def _cache_keywords_for_finding(finding: dict[str, Any]) -> tuple[str, ...]:
    pattern = str(finding.get("pattern") or "")
    keywords = _CACHE_KEYWORDS.get(pattern, ())
    if not finding.get("static_cache_lint"):
        return keywords
    explicit = str(finding.get("cache_family") or "").strip().lower()
    if explicit:
        return (explicit,)
    explicit_path = str(
        finding.get("cache_path") or finding.get("cache_key") or ""
    ).strip().lower()
    if explicit_path:
        return (explicit_path,)
    return ("__unscoped_static_cache_lint__",)


def _clean_log_line(line: str) -> str:
    return _TS_PREFIX_RE.sub("", line).strip()[:160]


def _cache_status_from_log(log: str, keywords: tuple[str, ...] = ()) -> tuple[str, str]:
    if keywords == ("buildkit",):
        first_hit = ""
        for raw_line in log.splitlines():
            if re.search(
                    r"(?:error|failed|not found).*(?:importing cache|cache manifest)|"
                    r"(?:importing cache|cache manifest).*(?:error|failed|not found)",
                    raw_line, re.I):
                return "miss", _clean_log_line(raw_line)
            if not first_hit and re.search(
                    r"\bCACHED\b|imported cache manifest|cache import complete",
                    raw_line, re.I):
                first_hit = _clean_log_line(raw_line)
        return ("hit", first_hit) if first_hit else ("unknown", "")

    def _relevant(line: str) -> bool:
        if not keywords:
            return True
        for keyword in keywords:
            if keyword == "go":
                if re.search(r"\b(?:go(?:\s+build)?\s+cache|GOCACHE)\b", line, re.I):
                    return True
                continue
            if re.search(rf"(?<![A-Za-z0-9]){re.escape(keyword)}(?![A-Za-z0-9])",
                         line, re.I):
                return True
        return False
    first_hit = ""
    for raw_line in log.splitlines():
        if not _relevant(raw_line):
            continue
        if _CACHE_MISS_RE.search(raw_line):
            return "miss", _clean_log_line(raw_line)
        if not first_hit and _CACHE_HIT_RE.search(raw_line):
            first_hit = _clean_log_line(raw_line)
    if first_hit:
        return "hit", first_hit
    return "unknown", ""


def _job_instances(jobs_per_run: list[list[dict[str, Any]]], job_name: str
                   ) -> list[dict[str, Any]]:
    out = []
    prefix = job_name + " ("
    for run_jobs in jobs_per_run:
        for j in run_jobs:
            name = str(j.get("name", ""))
            if name == job_name or name.startswith(prefix):
                out.append(j)
    return out


