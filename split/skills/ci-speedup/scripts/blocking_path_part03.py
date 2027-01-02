def _metadata_table(doc: dict[str, Any], repo: str) -> list[str]:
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
    observations = entry.get("detector_step_observations")
    ids = [entry.get("detector_step_observation")]
    if isinstance(observations, list):
        ids.extend(observations)
    return tuple(dict.fromkeys(value for value in ids if isinstance(value, str) and value))


def _flatten_cell(text: str) -> str:
    return _redact_secrets(_defuse_backtick_runs(
        re.sub(r"\s+", " ", str(text)).replace("|", "\\|").strip()))


def _dedupe_findings(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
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
    return [_opt64_held(f) or f for f in _dedupe_findings(findings)]


def _coverage_gap_banner(scan_incomplete: list[dict[str, Any]] | None) -> list[str]:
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
    return (str(f.get("pattern") or "") == "OPT79"
            and isinstance(f.get("cache_net_negative"), dict)
            and f["cache_net_negative"].get("kind") == _OPT79_POLE_KIND)


def _opt79_pole_for(pole: dict[str, Any],
                    findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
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
    return [f for f in (findings or []) if _saves_wall_clock(f)]


def _opt82_lint_is_dominant(pole: dict[str, Any], f: dict[str, Any]) -> bool:
    lint = str((f.get("type_aware_lint") or {}).get("lint_step") or "").strip().casefold()
    dom = str(pole.get("dominant_step") or "").strip().casefold()
    return bool(lint) and lint == dom


def _opt82_pole_for(pole: dict[str, Any],
                    findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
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
    if count <= 0:
        return []
    plural = "s" if count != 1 else ""
    return [f"**💾 Measured cache cost** - {count} job{plural} whose cache measured "
            "slower on the runs where it hit than on the runs where it missed: "
            f"[see below](#{_OPT79_OFF_POLE_ANCHOR}).", ""]


def _opt79_uncredited_row_is_renderable(r: Any) -> bool:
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
    anchor = next((m.get("fix_recipe_anchor") for m in members
                   if m.get("fix_recipe_anchor")), "")
    return f"{catalog_url}#{anchor}" if anchor else catalog_url


def _occ_loc(m: dict[str, Any], *, code: bool = True, lead_job: str | None = None) -> str:
    wf = _wf_base(m.get("workflow_file", ""))
    line = m.get("line")
    jobs = m.get("affected_jobs") or []
    lead = lead_job if lead_job else (jobs[0] if jobs else None)
    job = f" ({lead})" if lead else ""
    loc = f"{wf}:{line}" if line else wf
    return f"`{loc}`{job}" if code else f"{loc}{job}"


def _wall_clock_driver(members: list[dict[str, Any]]) -> dict[str, Any]:
    return max(members, key=lambda m: _num(m.get("wall_clock_p50_s")) or 0.0)


def _group_evidence(members: list[dict[str, Any]], *,
                    prefer: dict[str, Any] | None = None,
                    compose: bool = False) -> str:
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
    if count <= 0:
        return []
    plural = "s" if count != 1 else ""
    return [f"**⏱️ Checkout stall tails** - {count} job{plural} whose stalled runs "
            "take longer on checkout (a separate tail figure, never added to any "
            f"total): [see below](#{_OPT80_TAILS_ANCHOR}).", ""]


def _tier2_unpromoted_accounting(findings: list[dict[str, Any]],
                                 promoted: list[dict[str, Any]]) -> dict[str, int]:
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
    return f"+{hidden} more runner-minute row{'' if hidden == 1 else 's'} hidden"


def _spine_count_phrase(row_count: int, noun: str) -> str:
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
    toks = str(label or "").split()
    if not toks or any(t.lower() == "self-hosted" for t in toks):
        return False
    return all(_GITHUB_HOSTED_LABEL_RE.match(t) for t in toks)


def _spine_runner_host_split(spine: dict[str, Any]) -> tuple[float, float, float, list[str]]:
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
    note = str(_as_dict(f.get("measured_evidence")).get("note") or "")
    idx = note.find("GUARDRAIL")
    return note[idx:].strip() if idx >= 0 else ""


def _opt98_task(members: list[dict[str, Any]]) -> list[str]:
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
    return _catalog_leaf(leaf if leaf is not None else offcat_leaf)


def _opt81_leaf_name(leaf: dict[str, Any]) -> str:
    return str(leaf.get("fix_key") or leaf.get("kind") or leaf.get("pattern")
               or "a log-level lever")


def _opt81_evidence(f: dict[str, Any]) -> str:
    text = str(f.get("evidence") or "").replace(_OPT81_DISCLOSURE, "").strip()
    if f.get("_runner_move_quote") is not None:
        text = text.replace(_OPT81_RUNNER_MIN_UNKNOWN, _OPT81_PRICED_MINUTE_EFFECT)
    return _fence_safe(text)


def _opt81_levers_checked(fr: dict[str, Any]) -> list[tuple[str, str]]:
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
    try:
        return shlex.join(shlex.split(cmd))
    except ValueError:
        return " ".join(cmd.split())


def _opt84_packages_note(t: dict[str, Any]) -> str:
    n = t.get("packages")
    if not isinstance(n, int) or isinstance(n, bool) or n < 1:
        return ""
    return (f"across {n} workspace package{'' if n == 1 else 's'}; "
            "task-runner filters not applied")


def _opt84_fit_words(t: dict[str, Any]) -> str:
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
    out = []
    for t in tools:
        cmds = t.get("benchmark_commands")
        if isinstance(cmds, list) and len(cmds) >= 2 and cmds[0] and cmds[1]:
            out.append(f"`{_flatten_cell(str(cmds[0]))}` vs `{_flatten_cell(str(cmds[1]))}`")
    return out


def _opt84_card(f: dict[str, Any], catalog_url: str) -> list[str]:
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
    if f.get("off_spine"):
        return False
    return (_num(f.get("wall_clock_p50_s")) or 0.0) >= _WALL_CLOCK_LONG_POLE_FLOOR_S


def _group_saves_wall_clock(ms: list[dict[str, Any]]) -> bool:
    return any(_saves_wall_clock(m) for m in ms)


def _frames_on_path(f: dict[str, Any]) -> bool:
    return _saves_wall_clock(f) and not f.get("spine_rare")


def _group_frames_on_path(ms: list[dict[str, Any]]) -> bool:
    return any(_frames_on_path(m) for m in ms)


def _stamp_spine_rare(findings: list[dict[str, Any]],
                      checks: list[dict[str, Any]],
                      is_opt_in_rare: Callable[[str], bool]) -> None:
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
    if f.get("wall_clock_negative"):
        return True
    return "wall-clock-negative" in (f.get("size_note") or "").lower()


def _wf_conflict(wf_a: str, wf_b: str) -> bool:
    return bool(wf_a and wf_b and _wf_base(wf_a) != _wf_base(wf_b))


def _structural_for_pole(pole: dict[str, Any],
                         findings: list[dict[str, Any]],
                         spine_checks: list[dict[str, Any]] | None = None
                         ) -> list[dict[str, Any]]:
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
    wf = (wf or "").strip()
    return ("/" in wf) and wf.endswith((".yml", ".yaml"))


def _data_driven_for_pole(pole: dict[str, Any],
                          findings: list[dict[str, Any]], *,
                          include_modeled_step: bool = False) -> list[dict[str, Any]]:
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
    return _MORE_STEPS_SUFFIX_RE.sub("", str(step)).strip()


def _struct_identity(f: dict[str, Any]) -> "tuple[str, str, str] | None":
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
    names = [str(n) for n in (e.get("other_era_checks") or []) if str(n)]
    if not names:
        return ""
    listed = ", ".join(f"`{_clean_label(n)}`" for n in names)
    return f" {lead}: {listed} — {tail}."


def _era_fact_spine_relevant(e: dict[str, Any]) -> bool:
    sr = e.get("spine_relevant")
    if isinstance(sr, bool):
        return sr
    if "kept_checks" in e or "other_era_checks" in e:
        return bool(e.get("kept_checks") or e.get("other_era_checks"))
    return True


def _config_era_disclosure_lines(cp: dict[str, Any], captured_at: str = "") -> list[str]:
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
    c = _num(ceiling_s) or 0.0
    w = _num(typical_wait_s) or 0.0
    if w <= 0 or c <= w + _RECONCILE_TOL_S:
        return ""
    return (f" (This is the {_RECOVERABLE_RECONCILE_MARKER} this check is the pole; it "
            f"exceeds the ~{_clock(w)} typical merge wait because the check runs this long "
            f"on only a minority of PRs — recovering it speeds those PRs, not the median.)")


def _fileless_disclosure_lines(cp: dict[str, Any]) -> list[str]:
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
    if cp.get("provenance") != "unresolved" or not cp.get("unresolved_reason"):
        return []
    return ["> **Merge gate unresolved:** " + _clean_label(str(cp["unresolved_reason"])), ""]


def _account_weekly_block(value: Any) -> list[str]:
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
    return (str(finding.get("pattern") or "") == "OPT89"
            and not _bmf_held_back(finding))


def _bmf_added_cost_line(option: str, reason: str) -> str:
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


