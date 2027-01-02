def _attach_cache_log_evidence(client: "GhClient", repo: str,
                               findings: list[dict[str, Any]],
                               jobs_per_run_by_wf: dict[str, list],
                               cap: int = 4) -> None:
    log_cache: dict[tuple, tuple[str, str, bool]] = {}  # (job_id, keywords) -> (status, line, install)

    def _targets() -> list[tuple[dict[str, Any], tuple[str, ...], list[dict[str, Any]]]]:
        sel = []
        for f in findings:
            if f.get("bun_install_cache_missing") or f.get("opt2_setup_io_static"):
                continue
            pat = f.get("pattern")
            if pat not in _CACHE_FAMILY and not f.get("static_cache_lint"):
                continue
            jobs = f.get("affected_jobs") or []
            if not jobs:
                continue
            instances = _job_instances(
                jobs_per_run_by_wf.get(f.get("workflow_file", ""), []), jobs[0])
            if not instances:
                continue
            sel.append((f, _cache_keywords_for_finding(f), instances[:cap]))
        return sel

    targets = _targets()
    _planned: set[tuple] = set()
    _log_todo: list[str] = []
    for _f, _kw, _instances in targets:
        for _j in _instances:
            _jid = _j.get("id")
            if not _jid or not _job_has_log(_j) or (_jid, _kw) in _planned:
                continue
            _planned.add((_jid, _kw))
            _log_todo.append(_job_log_endpoint(repo, _jid))
    _prefetch_text(client, _log_todo)

    for f, keywords, instances in targets:
        rows, miss_n, hit_n, unknown_n = [], 0, 0, 0
        saw_install = False          # positive evidence the cacheable work runs
        max_dur = 0.0                # largest measured job duration across samples
        for j in instances:          # already capped to `cap` by `_targets`
            jid = j.get("id")
            url = j.get("html_url") or ""
            dur = _job_duration_s(j)
            if dur and dur > max_dur:
                max_dur = dur
            dur_cell = f"{dur:.0f}s" if dur else "—"
            key = (jid, keywords)
            if key in log_cache:
                status, line, install = log_cache[key]
            else:
                log = _fetch_job_log(client, repo, j)
                status, line = _cache_status_from_log(log, keywords) if log else ("unknown", "")
                install = _log_has_install_activity(log) if log else False
                log_cache[key] = (status, line, install)
            saw_install = saw_install or install
            if status == "miss":
                miss_n += 1
            elif status == "hit":
                hit_n += 1
            else:
                unknown_n += 1
            label = {"miss": "MISS", "hit": "hit", "unknown": "no cache line"}[status]
            quoted = f"`{line}`" if line else "_no matching cache line in this run's log_"
            run_link = f"[run]({url})" if url else "run"
            rows.append([run_link, f"**{label}** — {quoted}", dur_cell])
        if not rows:
            continue
        sampled = len(rows)
        f["cache_log_confirmation"] = {
            "misses": miss_n,
            "hits": hit_n,
            "unreadable": unknown_n,
            "sampled_runs": sampled,
        }
        noun = f"{keywords[0]} cache" if keywords else "cache"   # "pnpm cache"
        the_cache = f"the {noun}"                                  # "the pnpm cache"
        if miss_n and hit_n:
            credit = ("misses outnumber hits, so the miss-mode saving is eligible "
                      "for the sizing guards" if miss_n > hit_n else
                      "hits are at least as common as misses, so no saving is credited")
            summary = (f"Across {sampled} sampled run(s), {the_cache} MISSED on "
                       f"{miss_n} and hit on {hit_n} — bimodal; {credit}:")
            note = ("Each link opens that run's job log with the verbatim cache "
                    "line. Compare the MISS vs hit run durations to size the win.")
        elif miss_n:
            extra = f" ({unknown_n} showed no cache line)" if unknown_n else ""
            summary = (f"{the_cache.capitalize()} MISSED on {miss_n} of {sampled} "
                       f"sampled run(s){extra} — the work ran full. Verbatim cache "
                       f"line(s) from each run's job log:")
            note = ("Each link opens that run's job log; the quoted line is the "
                    "verbatim cache-miss line from it.")
        elif hit_n:
            if hit_n == sampled:
                summary = (f"⚠️ {the_cache.capitalize()} HIT on all {hit_n} sampled "
                           f"run(s) — no miss observed in logs. Config-hygiene only "
                           f"unless a miss is shown; do NOT claim wall-clock savings:")
                f["size_note"] = (
                    "logs show the cache HITTING on every sampled run — treat as "
                    "config hygiene, savings unconfirmed")
            else:
                summary = (f"⚠️ {the_cache.capitalize()} HIT on {hit_n} of {sampled} "
                           f"sampled run(s) ({unknown_n} showed no matching cache "
                           "line) — no miss observed in logs. Config-hygiene only "
                           "unless a miss is shown; do NOT claim wall-clock savings:")
                f["size_note"] = (
                    f"logs show the cache hitting on {hit_n} of {sampled} sampled "
                    f"runs; {unknown_n} had no matching cache line — treat as config "
                    "hygiene, savings unconfirmed")
            note = ("Logs show the cache restoring. Re-review: the configured "
                    "issue may not actually cost time on this runner.")
            f["wall_clock_p50_s"] = 0.0
            f["tier"] = 2
            f["realization"] = "none"
        else:
            if f.get("static_cache_lint"):
                f["size_note"] = ("workflow configuration proves this cache cannot "
                                  "provide a useful warm run; logs did not confirm a "
                                  "measured miss, so no saving is credited")
                f["wall_clock_p50_s"] = None
                f["runner_min_saving"] = None
                f["runner_min_unsized_reason"] = (
                    "the sampled logs did not confirm a measured cache miss")
                f["tier"] = 2
                f["realization"] = "none"
                continue
            if not (saw_install and max_dur > 5.0):
                f["_drop"] = (
                    "cache finding unprovable from sampled logs — no cache line "
                    "AND no install/build activity / measurable cost observed, so "
                    "we can't show the cacheable work actually runs here")
                continue
            summary = (f"No {noun} is configured for this job, and its logs show "
                       f"the install/build step running uncached on all {sampled} "
                       f"sampled run(s) (job cost up to {max_dur:.0f}s). Nothing "
                       f"restores {the_cache}, so that work repeats every run:")
            note = ("Each link opens the run's job log — you'll see the "
                    "install/build step run with no `Cache restored` line. Adding "
                    f"{the_cache} skips it on the next run.")
        f["measured_evidence"] = {
            "summary": summary,
            "table": {"headers": ["Run", "Cache result (verbatim log line)",
                                  "Job duration"], "rows": rows},
            "note": note,
        }
        f["measured_signal"] = f.get("measured_signal") or summary


_MAG_WIDE_REL = 0.25

_CACHE_PUSH_PROBE_MAX = 3
_CACHE_TAIL_MIN_FRAC = 0.25
_DEPENDENCY_CACHE_FLOOR_PCT = 50.0
_CACHE_FLOOR_BY_FIX_KEY: dict[str, float] = {"dependency-cache": _DEPENDENCY_CACHE_FLOOR_PCT}
_CACHE_COLD_MISS_PCT = 99.5
_CACHE_LEAF_KEYS = frozenset({
    "turbo-remote-cache", "turbo-partial-cache", "buildx-no-cache",
    "install-lifecycle-build", "dependency-cache",
})


_OPT79_MIN_HITS = 3
_OPT79_GATE_NO_IN_WINDOW_TIME = "step_has_no_in_window_time"
_OPT79_STEP_TIME_GATES = frozenset({
    _OPT79_GATE_NO_IN_WINDOW_TIME,
    "step_timestamps_unparseable_in_this_occurrence",
    "step_did_not_complete_in_this_occurrence",
    "install_step_did_not_measure_in_this_occurrence",
})
_OPT79_MIN_MISSES = 3
_OPT79_MIN_WASTE_S = 5.0
_OPT79_MIN_WASTE_FRAC = 0.20
_OPT79_LOG_PROBE_MAX = 8
_OPT79_MAX_CANDIDATE_JOBS = 2
_OPT79_REPO_LOG_BUDGET = 24

_OPT79_CACHE_USES_RE = _re.compile(r"^actions/cache(/restore)?(@|$)", _re.I)
_OPT79_RESTORE_ONLY_USES_RE = _re.compile(r"^actions/cache/restore(@|$)", _re.I)
_OPT79_SAVE_ONLY_USES_RE = _re.compile(r"^actions/cache/save(@|$)", _re.I)
_OPT79_SETUP_USES_RE = _re.compile(r"^[\w.-]+/setup-[\w.-]+(@|$)", _re.I)
_OPT79_SETUP_CACHE_INPUTS: dict[str, tuple[str, int | None]] = {
    "actions/setup-go": ("cache", 4),
    "astral-sh/setup-uv": ("enable-cache", 5),
    "ruby/setup-ruby": ("bundler-cache", None),
}
_OPT79_SETUP_NODE_AUTO_CACHE_FROM_MAJOR = 5
_OPT79_SETUP_NODE_V5_PM_RE = _re.compile(r"^(?:\^)?(npm|yarn|pnpm)@")
_OPT79_SETUP_NODE_NPM_RE = _re.compile(r"(\^)?npm(@.*)?")   # fullmatch = JS ^…$
_OPT79_OFF_VALUES = ("false", "no", "off")
_OPT79_INSTALL_ECOSYSTEMS: tuple[tuple[Any, str], ...] = (
    (_re.compile(r"^(run )?(npm|pnpm|yarn|bun) ", _re.I), "node"),
    (_re.compile(r"^(run )?(pip3?|pipenv|poetry|uv|python3? -m pip) ", _re.I), "python"),
    (_re.compile(r"^(run )?bundle ", _re.I), "ruby"),
    (_re.compile(r"^(run )?composer ", _re.I), "php"),
    (_re.compile(r"^(run )?mix ", _re.I), "elixir"),
    (_re.compile(r"^(run )?go ", _re.I), "go"),
    (_re.compile(r"^(run )?cargo ", _re.I), "rust"),
    (_re.compile(r"^(run )?mvn ", _re.I), "java"),
)
_OPT79_OTHER_CACHE_USES_RE = _re.compile(
    r"^(swatinem/rust-cache|gradle/actions/setup-gradle|gradle/gradle-build-action|"
    r"mozilla-actions/sccache-action|hendrikmuhs/ccache-action|"
    r"bahmutov/npm-install)(@|$)", _re.I)
_OPT79_SETUP_ECOSYSTEMS = {
    "actions/setup-node": "node", "actions/setup-python": "python",
    "actions/setup-go": "go", "astral-sh/setup-uv": "python",
    "actions/setup-java": "java", "ruby/setup-ruby": "ruby",
}
_OPT79_CACHE_PATH_ECOSYSTEMS: tuple[tuple[Any, str], ...] = (
    (_re.compile(r"node_modules|\.npm\b|pnpm-store|\.yarn\b|yarn/cache|\.bun\b", _re.I), "node"),
    (_re.compile(r"\bpip\b|\.venv\b|pypoetry|pipenv|\.cache/uv\b", _re.I), "python"),
    (_re.compile(r"go/pkg/mod|go-build", _re.I), "go"),
    (_re.compile(r"\.cargo\b", _re.I), "rust"),
    (_re.compile(r"vendor/bundle|\.gem\b", _re.I), "ruby"),
    (_re.compile(r"\.m2\b", _re.I), "java"),
    (_re.compile(r"composer", _re.I), "php"),
)
_OPT79_EXTRA_MISS_RE = _re.compile(
    r"cache is not found\b|"                       # actions/setup-{node,python,java,go}
    r"no github actions cache found for key\b",    # astral-sh/setup-uv
    _re.I)
_OPT79_EXTRA_HIT_RE = _re.compile(
    r"cache restored from github actions cache with key\b",   # astral-sh/setup-uv
    _re.I)
_OPT79_PRIMARY_KEY_RE = _re.compile(r"^key:\s*(\S+)\s*$")
_OPT79_RESTORED_KEY_RE = _re.compile(r"cache restored from key:\s*(\S+)", _re.I)
_OPT79_RESTORE_KEY_HIT_RE = _re.compile(r"cache hit for restore-key:", _re.I)
_OPT79_SAVED_RE = _re.compile(r"cache saved with (the )?key\b", _re.I)
_OPT79_INSTALL_RE = _re.compile(
    r"^(run )?((npm|pnpm|yarn|bun) (ci|install|i)\b|"
    r"(pip3?|pipenv|poetry|uv) (install|sync)\b|"
    r"uv pip install\b|python3? -m pip install\b|"
    r"bundle install\b|composer install\b|mix deps\.get\b|"
    r"go mod download\b|cargo fetch\b|mvn dependency:)",
    _re.IGNORECASE,
)

_OPT79_STAMP_KEYS = (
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
_OPT79_CREDITED_KIND = "opt79_net_negative_cache"
_OPT79_UNCREDITED_KIND = "opt79_uncredited_pole_cache"
_OPT79_UNCREDITED_DOC_KEY = "opt79_uncredited_pole_caches"
_OPT79_POLE_KIND = "opt79_pole_net_negative_cache"
_OPT79_PROOF_BELOW_LONG_POLE = "below_long_pole"
_OPT79_POLE_SIZING_KEYS = (
    "waste_s",
    "long_pole_job", "long_pole_p50_s",
    "next_tallest_job", "floor_p50_s",
    "headroom_s", "raw_wall_clock_s",
    "capped_by_next_tallest_job",
)
_OPT79_POLE_MIN_HEADROOM_S = 1.0
_OPT79_BUILDKIT_KIND = "opt79_buildkit_export"
_OPT79_BUILDKIT_EXPORT_FLOOR_S = 60.0
_OPT79_BUILDKIT_MIN_RUNS = 2
_OPT79_BUILDKIT_COMPILE_RE = _re.compile(
    r"\b(?:cargo|go)\s+build\b|\bcmake\s+--build\b|\bdotnet\s+(?:build|publish)\b|"
    r"\b(?:npm|pnpm|yarn)\s+(?:run\s+)?build\b|\bmake(?:\s|$)", _re.IGNORECASE)


def _opt79_buildkit_export_jobs(wf_doc: dict[str, Any] | None) -> set[str]:
    jobs = (wf_doc or {}).get("jobs")
    if not isinstance(jobs, dict):
        return set()
    out: set[str] = set()
    for key, spec in jobs.items():
        if not isinstance(spec, dict):
            continue
        exports = False
        for leaf in job_walk(spec).leaves:
            step = leaf.step
            if not isinstance(step, dict):
                continue
            uses = str(step.get("uses") or "").lower()
            with_in = step.get("with") if isinstance(step.get("with"), dict) else {}
            run = str(step.get("run") or "")
            no_cache = with_in.get("no-cache")
            action_bypasses = ("docker/build-push-action" in uses
                               and no_cache is not None
                               and str(no_cache).strip().lower() not in {"", "false", "no", "off"})
            command_bypasses = bool(_re.search(
                r"docker\s+buildx\s+build\b[^\n]*\s--no-cache(?:\s|$)", run))
            if action_bypasses or command_bypasses:
                exports = False
                break
            if ("docker/build-push-action" in uses and with_in.get("cache-to")) \
                    or ("docker buildx build" in run and "--cache-to" in run):
                exports = True
                break
        if exports:
            declared = spec.get("name")
            out.add(_matrix_base_name(str(declared or key)))
    return out


def _opt79_buildkit_export_measurement(log: str) -> tuple[float, str, set[str]] | None:
    log = "\n".join(_clean_log_line(line) for line in log.splitlines())
    export_ids = {
        match.group(1) for match in _re.finditer(
            r"^\s*#(\d+)\s+(?:exporting cache to|exporting to GitHub Actions Cache)",
            log, _re.IGNORECASE | _re.MULTILINE)
    }
    done = {m.group(1): float(m.group(2)) for m in _re.finditer(
        r"^\s*#(\d+)\s+DONE\s+([\d.]+)s\b", log, _re.MULTILINE)}
    exports = [done[n] for n in export_ids if n in done]
    if not exports:
        return None
    layer_headers: list[tuple[str, str]] = []
    for match in _re.finditer(
            r"^\s*#(\d+)\s+\[([^\]]+)\]\s+(RUN|FROM|COPY|ADD)\s+(.+)$",
            log, _re.MULTILINE):
        number = match.group(1)
        description = f"{match.group(2)} {match.group(3)} {match.group(4)}"
        layer_headers.append((number, description))
    cached_ids = {
        match.group(1) for match in _re.finditer(
            r"^\s*#(\d+)\s+CACHED\b", log, _re.MULTILINE)
    }
    cached_work = [description for number, description in layer_headers
                   if number in cached_ids
                   and _OPT79_BUILDKIT_COMPILE_RE.search(description)]
    layers: list[tuple[float, str, str]] = []
    for number, description in layer_headers:
        if number in done:
            layers.append((done[number], number, description))
    if layers:
        _seconds, _slow_id, description = max(layers)
    elif cached_work:
        description = cached_work[0]
    else:
        return None
    return max(exports), description, set(cached_work)


def _opt79_tags_only(wf_doc: dict[str, Any] | None) -> bool:
    on = _wf_on(wf_doc or {})
    if not isinstance(on, dict) or set(str(k) for k in on) != {"push"}:
        return False
    push = on.get("push")
    return isinstance(push, dict) and bool(push.get("tags") or push.get("tags-ignore")) \
        and not bool(push.get("branches") or push.get("branches-ignore"))
_OPT79_REASON_TIED = "pole_tied_with_next_job"
_OPT79_REASON_ZEROED = "pole_merge_wait_zeroed_by_cross_check"
_OPT79_REASON_OFF_SPINE = "pole_workflow_off_merge_gating_spine"
_OPT79_REASON_NEEDS_CHAIN = "job_in_a_needs_chain_with_the_long_pole"
_OPT79_UNCREDITED_REASONS = frozenset({
    _OPT79_REASON_TIED, _OPT79_REASON_ZEROED, _OPT79_REASON_OFF_SPINE,
    _OPT79_REASON_NEEDS_CHAIN})


def _opt79_in_needs_chain_with(wf_doc: dict[str, Any] | None, job: str,
                               long_pole_job: str) -> bool | None:
    if not job or not long_pole_job:
        return None
    jb, lb = _matrix_base_name(job), _matrix_base_name(long_pole_job)
    rel = _job_needs_relations(wf_doc or {}, lb)
    if jb == lb and rel:
        return False
    if jb not in rel:
        return None
    return rel[jb] in ("before", "after")
_OPT79_PR_EVENTS = frozenset({"pull_request", "merge_group"})
_OPT79_WITHHELD_DOC_KEY = "opt79_withheld_candidates"
_OPT79_GATE_NOT_SLOWER = "hit_path_not_slower_than_the_miss_path_by_the_floor"
_OPT79_GATE_HIT_SHARE_BELOW_TAIL = "hit_share_below_the_tail_floor"
_OPT79_VERDICT_GATES = frozenset({_OPT79_GATE_NOT_SLOWER,
                                  _OPT79_GATE_HIT_SHARE_BELOW_TAIL})
_OPT79_NOT_A_CANDIDATE_GATES = frozenset({"job_has_no_yaml_steps",
                                          "job_declares_no_cache_restore_step"})
_OPT79_EARLY_HELD_BACK_GATES = frozenset({
    "job_has_an_unreadable_parallel_group",
    "cache_is_saved_by_a_separate_step",
    "setup_cache_input_is_an_unevaluated_expression",
    "job_declares_more_than_one_cache_restore_step",
    "setup_action_cache_default_depends_on_repository_files",
    "cache_action_is_not_one_this_pattern_measures",
    "cache_step_has_no_renderable_name",
    "install_step_also_runs_non_install_commands",
    "cache_and_install_run_in_the_same_parallel_group",
    "cache_restore_runs_in_a_parallel_group_or_background",
    "install_runs_in_a_parallel_group_or_background",
    "no_install_step_after_the_cache_step",
    "first_step_after_cache_is_not_a_recognised_install",
    "cache_path_names_no_known_package_store",
    "install_package_manager_does_not_match_cache",
    "step_display_name_is_ambiguous_within_the_job",
    "runner_label_not_one_known_billed_label",
    "beyond_the_per_workflow_candidate_log_budget",
})
_OPT79_LATE_HELD_BACK_GATES = frozenset({
    "restore_step_never_measured_in_any_occurrence",
    "post_step_never_measured_in_any_occurrence",
    "population_truncated_by_unread_logs",
    "population_truncated_by_excluded_runs",
    "population_truncated_by_unmeasurable_step_times",
    "fewer_than_min_hit_runs_classified",
    "fewer_than_min_miss_runs_classified",
    "no_monthly_volume",
    "credited_runner_minutes_round_to_zero",
    "neutrality_margin_not_positive",
    "needs_chain_with_the_long_pole_unresolved",
})
_OPT79_HELD_BACK_GATES = _OPT79_EARLY_HELD_BACK_GATES | _OPT79_LATE_HELD_BACK_GATES


def _opt79_yaml_step_display(step: dict[str, Any]) -> str | None:
    if not isinstance(step, dict):
        return None
    if step.get("name"):
        return " ".join(str(step["name"]).split())
    uses = str(step.get("uses") or "").strip()
    if uses:
        return f"Run {uses}"
    run = str(step.get("run") or "")
    if run.strip():
        return "Run " + " ".join(run.strip().splitlines()[0].split())
    return None


def _opt79_yaml_step_command(step: dict[str, Any]) -> str | None:
    if not isinstance(step, dict):
        return None
    uses = str(step.get("uses") or "").strip()
    if uses:
        return f"Run {uses}"
    run = str(step.get("run") or "")
    if run.strip():
        return "Run " + " ".join(run.strip().splitlines()[0].split())
    return None


def _opt79_run_is_only_installs(step: dict[str, Any]) -> bool | None:
    if not isinstance(step, dict) or str(step.get("uses") or "").strip():
        return None
    lines = [ln.strip() for ln in str(step.get("run") or "").splitlines()]
    lines = [ln for ln in lines if ln and not ln.startswith("#")]
    if not lines:
        return None
    return all(bool(_OPT79_INSTALL_RE.match(ln)) for ln in lines)


def _opt79_setup_node_auto_cache(major: int | None, package_json: Any) -> str:
    if not isinstance(package_json, dict):
        return "maybe"

    def _v5() -> bool:
        pm = package_json.get("packageManager")
        return isinstance(pm, str) and bool(_OPT79_SETUP_NODE_V5_PM_RE.match(pm))

    def _v6() -> bool:
        dev = package_json.get("devEngines")
        dev_pm = dev.get("packageManager") if isinstance(dev, dict) else None
        items = (dev_pm if isinstance(dev_pm, list) else [dev_pm]) if dev_pm else []
        for obj in items:
            nm = obj.get("name") if isinstance(obj, dict) else None
            if isinstance(nm, str) and _OPT79_SETUP_NODE_NPM_RE.fullmatch(nm):
                return True
        pm = package_json.get("packageManager")
        return isinstance(pm, str) and bool(_OPT79_SETUP_NODE_NPM_RE.fullmatch(pm))

    if major is None:
        a, b = _v5(), _v6()
        return ("on" if a else "off") if a == b else "maybe"
    if major == _OPT79_SETUP_NODE_AUTO_CACHE_FROM_MAJOR:
        return "on" if _v5() else "off"
    return "on" if _v6() else "off"


def _opt79_ref_major(ref: str) -> int | None:
    m = _re.fullmatch(r"v?(\d+)(?:\.\d+){0,2}", (ref or "").strip())
    if not m or len(m.group(1)) > 4:
        return None
    return int(m.group(1))


def _opt79_setup_cache_state(uses: str, with_in: dict[str, Any],
                             package_json: Any = None) -> str:
    action, _, ref = uses.partition("@")
    action = action.strip().lower()
    major = _opt79_ref_major(ref)
    input_name, on_from = _OPT79_SETUP_CACHE_INPUTS.get(action, ("cache", None))
    raw = with_in.get(input_name)
    node_auto = action == "actions/setup-node" and (
        major is None or major >= _OPT79_SETUP_NODE_AUTO_CACHE_FROM_MAJOR)
    if raw is not None:
        val = str(raw).strip()
        if "${{" in val:
            return "expr"
        if not val and node_auto:
            raw = None
        else:
            return "off" if (not val or val.lower() in _OPT79_OFF_VALUES) else "on"
    if on_from is not None and (major is None or major >= on_from):
        return "on"
    if node_auto:
        pmc = with_in.get("package-manager-cache")
        pmc_val = "" if pmc is None else str(pmc).strip()
        if "${{" in pmc_val:
            return "expr"
        if pmc_val and pmc_val.upper() != "TRUE":
            return "off"
        return _opt79_setup_node_auto_cache(major, package_json)
    return "off"


def _opt79_checkout_state(state: str, step: dict[str, Any]) -> str:
    uses = str(step.get("uses") or "").strip().lower()
    if not uses.startswith("actions/checkout@") and uses != "actions/checkout":
        return state
    with_in = step.get("with") if isinstance(step.get("with"), dict) else {}
    path = str((with_in or {}).get("path") or "").strip()
    if (with_in or {}).get("repository") or path not in ("", ".", "./"):
        return "moved"
    return "moved" if state == "moved" else "root"


def _opt79_workspace_states(leaves: list[Any]) -> list[str]:
    states: list[str] = []
    done = "none"
    racing_bg = False
    for i, lf in enumerate(leaves):
        step = lf.step if isinstance(lf.step, dict) else {}
        g = lf.group
        racing = racing_bg or (g is not None and any(
            o.group == g and o is not lf and isinstance(o.step, dict)
            and _opt79_checkout_state("none", o.step) != "none" for o in leaves))
        states.append("racing" if racing else done)
        if _opt79_checkout_state("none", step) == "none":
            continue
        if g is None and lf.background:
            racing_bg = True
        else:
            done = _opt79_checkout_state(done, step)
    return states


def _opt79_cache_ecosystem(step: dict[str, Any]) -> str | None:
    uses = str(step.get("uses") or "").strip()
    action = uses.partition("@")[0].lower()
    if action in _OPT79_SETUP_ECOSYSTEMS:
        return _OPT79_SETUP_ECOSYSTEMS[action]
    if not _OPT79_CACHE_USES_RE.match(uses):
        return None
    with_in = step.get("with") if isinstance(step.get("with"), dict) else {}
    path = str((with_in or {}).get("path") or "")
    found = {eco for rx, eco in _OPT79_CACHE_PATH_ECOSYSTEMS if rx.search(path)}
    return next(iter(found)) if len(found) == 1 else None


def _opt79_install_ecosystem(cmd: str | None) -> str | None:
    if not cmd:
        return None
    for rx, eco in _OPT79_INSTALL_ECOSYSTEMS:
        if rx.match(cmd):
            return eco
    return None


def _opt79_cache_block(key: str, wf_doc: dict[str, Any],
                       package_json: Any = None,
                       ) -> tuple[dict[str, Any] | None, str]:
    jobs = wf_doc.get("jobs") if isinstance(wf_doc, dict) else None
    spec = jobs.get(key) if isinstance(jobs, dict) else None
    walk = job_walk(spec)
    if walk.malformed_groups:
        return None, "job_has_an_unreadable_parallel_group"
    leaves = walk.leaves
    steps = [lf.step for lf in leaves]
    groups = [lf.group for lf in leaves]
    if not steps:
        return None, "job_has_no_yaml_steps"

    displays: list[str | None] = [_opt79_yaml_step_display(s) for s in steps]
    cache_idx: list[int] = []
    auto_idx: set[int] = set()
    possible = 0
    other = 0
    cache_ref = ""
    ws_states = _opt79_workspace_states(leaves)
    for i, step in enumerate(steps):
        if not isinstance(step, dict):
            continue
        workspace = ws_states[i]
        uses = str(step.get("uses") or "").strip()
        if not uses:
            continue
        if _OPT79_SAVE_ONLY_USES_RE.match(uses):
            return None, "cache_is_saved_by_a_separate_step"
        if _OPT79_CACHE_USES_RE.match(uses):
            cache_idx.append(i)
            cache_ref = uses
            continue
        if _OPT79_OTHER_CACHE_USES_RE.match(uses):
            other += 1
            continue
        if _OPT79_SETUP_USES_RE.match(uses):
            with_in = step.get("with") if isinstance(step.get("with"), dict) else {}
            state = _opt79_setup_cache_state(
                uses, with_in or {},
                package_json if workspace == "root" else None)
            if state == "expr":
                return None, "setup_cache_input_is_an_unevaluated_expression"
            if state == "on":
                cache_idx.append(i)
                cache_ref = uses
                if (uses.partition("@")[0].strip().lower() == "actions/setup-node"
                        and not str((with_in or {}).get("cache") or "").strip()):
                    auto_idx.add(i)
            elif state == "maybe":
                possible += 1
    if len(cache_idx) + possible + other > 1:
        return None, "job_declares_more_than_one_cache_restore_step"
    if not cache_idx:
        if possible:
            return None, "setup_action_cache_default_depends_on_repository_files"
        if other:
            return None, "cache_action_is_not_one_this_pattern_measures"
        return None, "job_declares_no_cache_restore_step"

    ci = cache_idx[0]
    restore = displays[ci]
    if not restore:
        return None, "cache_step_has_no_renderable_name"
    install = None
    install_cmd: str | None = None
    install_j: int | None = None
    unrecognised_between = False

    def _is_install_step(j: int) -> bool:
        d = displays[j]
        if not d:
            return False
        cmd = _opt79_yaml_step_command(steps[j])
        return bool(_OPT79_INSTALL_RE.match(cmd)) if cmd \
            else bool(_OPT79_INSTALL_RE.match(d))

    if groups[ci] is not None and any(
            groups[j] == groups[ci] and _is_install_step(j) for j in range(ci)):
        return None, "cache_and_install_run_in_the_same_parallel_group"
    for j in range(ci + 1, len(steps)):
        d = displays[j]
        if not d:
            continue
        sibling = groups[ci] is not None and groups[j] == groups[ci]
        cmd = _opt79_yaml_step_command(steps[j])
        is_install = bool(_OPT79_INSTALL_RE.match(cmd)) if cmd \
            else bool(_OPT79_INSTALL_RE.match(d))
        if not is_install:
            step_j = steps[j] if isinstance(steps[j], dict) else {}
            if not sibling and str(step_j.get("run") or "").strip() \
                    and not str(step_j.get("uses") or "").strip():
                unrecognised_between = True
            continue
        if sibling:
            return None, "cache_and_install_run_in_the_same_parallel_group"
        install, install_cmd, install_j = d, cmd or d, j
        break
    if not install or install_j is None:
        return None, "no_install_step_after_the_cache_step"
    if leaves[ci].background:
        return None, "cache_restore_runs_in_a_parallel_group_or_background"
    if leaves[install_j].background:
        return None, "install_runs_in_a_parallel_group_or_background"
    if _opt79_run_is_only_installs(steps[install_j]) is False:
        return None, "install_step_also_runs_non_install_commands"
    if unrecognised_between:
        return None, "first_step_after_cache_is_not_a_recognised_install"
    cache_eco = _opt79_cache_ecosystem(steps[ci])
    install_eco = _opt79_install_ecosystem(install_cmd)
    if cache_eco is None:
        return None, "cache_path_names_no_known_package_store"
    if cache_eco != install_eco:
        return None, "install_package_manager_does_not_match_cache"
    post = None if _OPT79_RESTORE_ONLY_USES_RE.match(cache_ref) \
        else f"Post {restore}"
    named = [d for d in displays if d]
    for label in (restore, install):
        if named.count(label) > 1:
            return None, "step_display_name_is_ambiguous_within_the_job"
    out: dict[str, Any] = {"restore": restore, "install": install, "post": post,
                           "cache_ref": cache_ref}
    if ci in auto_idx:
        out["setup_node_auto_cache"] = True
    return out, ""


def _opt79_block_durations(job: dict[str, Any], block: dict[str, Any]
                           ) -> tuple[dict[str, float], dict[str, bool], str]:
    rendered: set[str] = set()
    incomplete: set[str] = set()
    unparseable: set[str] = set()
    no_span: set[str] = set()
    for s in job.get("steps") or []:
        if not isinstance(s, dict):
            continue
        nm = " ".join(str(s.get("name", "")).split())
        rendered.add(nm)
        if s.get("started_at") and not s.get("completed_at"):
            incomplete.add(nm)
            continue
        _span, why = _step_span_verdict(s, job)
        if why in (_SPAN_UNPARSEABLE, _SPAN_REVERSED) or (
                why == _SPAN_SKIPPED
                and _duration_s(s.get("started_at"), s.get("completed_at")) is None):
            unparseable.add(nm)
        elif why in _SPAN_NO_USABLE_TIME:
            no_span.add(nm)
    timed: dict[str, list[float]] = {}
    for name, dur in _step_durations(job):
        timed.setdefault(" ".join(str(name).split()), []).append(float(dur))
    out: dict[str, float] = {}
    present: dict[str, bool] = {}
    for slot in ("restore", "install", "post"):
        label = block.get(slot)
        if not label:
            out[slot] = 0.0
            present[slot] = True
            continue
        label = " ".join(str(label).split())
        if label in incomplete:
            return {}, {}, "step_did_not_complete_in_this_occurrence"
        if label in unparseable:
            return {}, {}, "step_timestamps_unparseable_in_this_occurrence"
        if label in no_span:
            return {}, {}, _OPT79_GATE_NO_IN_WINDOW_TIME
        vals = timed.get(label) or []
        if len(vals) > 1:
            return {}, {}, "step_measured_more_than_once_in_one_occurrence"
        out[slot] = float(vals[0]) if vals else 0.0
        present[slot] = label in rendered
    if out["install"] <= 0:
        return {}, {}, "install_step_did_not_measure_in_this_occurrence"
    return out, present, ""


def _opt79_restore_step_group(log: str, block: dict[str, Any]
                              ) -> tuple[list[str], str]:
    wanted = {" ".join(str(block.get("restore") or "").split())}
    ref = str(block.get("cache_ref") or "").strip()
    if ref:
        wanted.add(f"Run {ref}")
    wanted.discard("")
    header = ""
    picked: list[str] = []
    inside = False
    for raw_line in (log or "").splitlines():
        if "##[group]" in raw_line:
            name = " ".join(raw_line.split("##[group]", 1)[1].split())
            if inside:
                if name.startswith(("Run ", "Post ")):
                    break
                continue
            if name in wanted:
                inside, header = True, name
            continue
        if not inside:
            continue
        if "##[endgroup]" in raw_line:
            continue
        picked.append(raw_line)
    return (picked, header) if inside else ([], "")


def _opt79_classify_log(log: str, block: dict[str, Any]) -> tuple[str, str, str]:
    lines, group = _opt79_restore_step_group(log, block)
    if not group:
        return "unscoped", "", ""
    hit_line = miss_line = ""
    primary_key = restored_key = ""
    restore_key_fallback = False
    for raw_line in lines:
        clean = _clean_log_line(raw_line)
        bare = _TS_PREFIX_RE.sub("", raw_line).strip()
        if not primary_key and not (hit_line or miss_line):
            km = _OPT79_PRIMARY_KEY_RE.match(bare)
            if km:
                primary_key = km.group(1)
        if _OPT79_RESTORE_KEY_HIT_RE.search(raw_line):
            restore_key_fallback = True
        if not restored_key:
            rm = _OPT79_RESTORED_KEY_RE.search(bare)
            if rm:
                restored_key = rm.group(1)
        if not miss_line and (_CACHE_MISS_RE.search(raw_line)
                              or _OPT79_EXTRA_MISS_RE.search(raw_line)):
            miss_line = clean
        if not hit_line and (_CACHE_HIT_RE.search(raw_line)
                             or _OPT79_EXTRA_HIT_RE.search(raw_line)):
            hit_line = clean
    if hit_line and miss_line:
        return "both", hit_line, group
    if hit_line:
        if restore_key_fallback:
            return "partial_hit", hit_line, group
        if primary_key and restored_key and restored_key != primary_key:
            return "partial_hit", hit_line, group
        if _OPT79_SAVED_RE.search(log or ""):
            return "partial_hit", hit_line, group
        return "hit", hit_line, group
    if miss_line:
        return "miss", miss_line, group
    return "none", "", group


def _opt79_candidates(
    wf_path: str,
    jobs_per_run: list[list[dict[str, Any]]],
    crit: dict[str, Any],
    wf_doc: dict[str, Any] | None,
    withheld: dict[str, int] | None = None,
    package_json: Any = None,
    withheld_candidates: list[dict[str, Any]] | None = None,
    apply_limit: bool = True,
) -> list[tuple[str, dict[str, Any]]]:
    def _no(gate: str, **ctx: Any) -> None:
        if withheld is not None:
            withheld[gate] = withheld.get(gate, 0) + 1
        logger.debug("OPT79 %s: withheld by %s%s", wf_path, gate,
                     (" " + " ".join(f"{k}={v!r}" for k, v in ctx.items())) if ctx else "")
        if (withheld_candidates is not None and gate in _OPT79_EARLY_HELD_BACK_GATES
                and ctx.get("job")):
            withheld_candidates.append(
                {"workflow_file": wf_path, "job": str(ctx["job"]), "gate": gate})

    if not jobs_per_run:
        _no("no_sampled_runs")
        return []
    doc = wf_doc if isinstance(wf_doc, dict) else {}
    if not isinstance(doc.get("jobs"), dict):
        _no("workflow_yaml_unparsed")
        return []
    job_p50 = crit.get("job_p50") or {}
    if not job_p50:
        _no("no_job_p50")
        return []
    floor = float(crit.get("floor_p50") or 0.0)
    if floor <= 0:
        _no("workflow_has_no_cluster_floor")
        return []
    lp_job = str(crit.get("long_pole_job") or "")
    lp_p50 = float(crit.get("long_pole_p50") or 0.0)

    collided: set[str] = set()
    for run_jobs in jobs_per_run:
        seen: set[str] = set()
        for job in run_jobs:
            nm = str(job.get("name") or "").strip()
            if nm in seen:
                collided.add(nm)
            seen.add(nm)
    for _nm in sorted(collided):
        _no("job_name_is_not_one_job", job=_nm)

    names: list[str] = []
    for run_jobs in jobs_per_run:
        for job in run_jobs:
            nm = str(job.get("name") or "").strip()
            if nm and nm not in names:
                names.append(nm)

    out: list[tuple[float, str, dict[str, Any]]] = []
    for name in sorted(names):
        if name in collided:
            continue
        p50 = float(job_p50.get(name) or 0.0)
        if p50 <= 0:
            _no("job_no_strict_p50", job=name)
            continue
        key = _consolidation_yaml_key(name, doc)
        if not key:
            _no("job_name_resolves_to_no_single_yaml_job", job=name)
            continue
        block, gate = _opt79_cache_block(str(key), doc, package_json)
        if block is None:
            _no(gate, job=name)
            continue
        declared = _billed_job_runner(name, crit)
        if not declared:
            _no("runner_label_not_one_known_billed_label", job=name)
            continue
        below = bool(p50 < floor)
        block = dict(block)
        block["yaml_key"] = str(key)
        block["runner_label"] = declared
        block["job_p50_s"] = round(p50, 1)
        block["floor_p50_s"] = round(floor, 1)
        block["below_cluster_floor"] = below
        block["long_pole_job"] = lp_job
        block["long_pole_p50_s"] = round(lp_p50, 1)
        block["is_long_pole"] = bool(lp_job) and name == lp_job
        out.append((p50, name, block))

    out.sort(key=lambda t: (-t[0], t[1]))
    if apply_limit and len(out) > _OPT79_MAX_CANDIDATE_JOBS:
        for _p, name, _b in out[_OPT79_MAX_CANDIDATE_JOBS:]:
            _no("beyond_the_per_workflow_candidate_log_budget", job=name,
                budget=_OPT79_MAX_CANDIDATE_JOBS)
    selected = out[:_OPT79_MAX_CANDIDATE_JOBS] if apply_limit else out
    return [(name, block) for _p, name, block in selected]


def _opt79_log_plan(
    wf_path: str,
    jobs_per_run: list[list[dict[str, Any]]],
    crit: dict[str, Any],
    wf_doc: dict[str, Any] | None,
    package_json: Any = None,
    withheld: dict[str, int] | None = None,
) -> list[tuple[float, str, dict[str, Any]]]:
    candidates: dict[str, tuple[float, bool]] = {}
    for name, block in _opt79_candidates(
            wf_path, jobs_per_run, crit, wf_doc, package_json=package_json,
            apply_limit=False):
        candidates[name] = (float(block.get("job_p50_s") or 0.0), False)
    for name in _opt79_buildkit_export_jobs(wf_doc):
        occurrences = [job for run_jobs in jobs_per_run for job in run_jobs
                       if _matrix_base_name(str(job.get("name") or "")) == name]
        durations = [value for job in occurrences
                     if (value := _job_duration_s(job)) is not None]
        p50 = _percentile(durations, 50) if durations else 0.0
        prior = candidates.get(name)
        candidates[name] = (max(float(p50), prior[0] if prior else 0.0), True)
    ranked = sorted(candidates.items(), key=lambda item: (-item[1][0], item[0]))
    selected = ranked[:_OPT79_MAX_CANDIDATE_JOBS]
    for name, (_p50, _is_buildkit) in ranked[_OPT79_MAX_CANDIDATE_JOBS:]:
        if withheld is not None:
            withheld["beyond_the_per_workflow_candidate_log_budget"] = (
                withheld.get("beyond_the_per_workflow_candidate_log_budget", 0) + 1)
        logger.debug("OPT79 %s: candidate %r exceeded the combined per-workflow "
                     "log budget", wf_path, name)
    out: list[tuple[float, str, dict[str, Any]]] = []
    planned_ids: set[Any] = set()
    for name, (p50, is_buildkit) in selected:
        picked = 0
        for run_jobs in jobs_per_run:
            if picked >= _OPT79_LOG_PROBE_MAX:
                break
            job = next((j for j in run_jobs
                        if ((is_buildkit and _matrix_base_name(str(j.get("name") or "")) == name)
                            or (not is_buildkit and str(j.get("name") or "").strip() == name))
                        and _job_has_log(j) and j.get("id")), None)
            if job is None or job.get("id") in planned_ids:
                continue
            out.append((p50, wf_path, job))
            planned_ids.add(job.get("id"))
            picked += 1
    return out


def _opt79_trim_repo_probe_plan(
    plan: list[tuple[float, str, dict[str, Any]]],
    withheld: dict[str, int] | None = None,
) -> list[tuple[float, str, dict[str, Any]]]:
    ordered = sorted(plan, key=lambda t: -t[0])
    kept, dropped = ordered[:_OPT79_REPO_LOG_BUDGET], ordered[_OPT79_REPO_LOG_BUDGET:]
    if dropped:
        logger.debug("OPT79: log probe plan of %d occurrence(s) trimmed to the "
                     "repo-wide budget of %d, costliest candidate first",
                     len(plan), _OPT79_REPO_LOG_BUDGET)
        if withheld is not None:
            withheld["beyond_the_repo_wide_log_budget"] = (
                withheld.get("beyond_the_repo_wide_log_budget", 0) + len(dropped))
    return kept


def _opt79_package_json_needed(wf_docs: dict[str, Any]) -> bool:
    for doc in (wf_docs or {}).values():
        jobs = doc.get("jobs") if isinstance(doc, dict) else None
        for spec in (jobs.values() if isinstance(jobs, dict) else ()):
            leaves = [lf for lf in job_walk(spec).leaves if isinstance(lf.step, dict)]
            for lf, workspace in zip(leaves, _opt79_workspace_states(leaves)):
                step = lf.step
                uses = str(step.get("uses") or "").strip()
                if workspace != "root" or not _OPT79_SETUP_USES_RE.match(uses):
                    continue
                with_in = step.get("with") if isinstance(step.get("with"), dict) else {}
                if _opt79_setup_cache_state(uses, with_in or {}) == "maybe":
                    return True
    return False


def _opt79_resolve_package_json(
    client: Any, repo: str, wf_docs: dict[str, Any], *, root: "Path | None",
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    stamp: dict[str, Any] = {"needed": False, "source": None, "readable": False}
    if not _opt79_package_json_needed(wf_docs):
        return None, stamp
    stamp["needed"] = True

    def _parse(text: str | None, source: str) -> dict[str, Any] | None:
        if text is None:
            return None
        try:
            parsed = json.loads(text)
        except ValueError as e:
            logger.debug("OPT79: package.json from the %s is not JSON: %s", source, e)
            return None
        return parsed if isinstance(parsed, dict) else None

    parsed = _parse(_read_local_workflow(root, "package.json"), "checkout")
    if parsed is not None:
        stamp.update(source="checkout", readable=True)
        return parsed, stamp
    doc = client.json(f"repos/{repo}/contents/package.json", allow_missing=True)
    content = doc.get("content") if isinstance(doc, dict) else None
    text = None
    if content:
        try:
            text = base64.b64decode(content).decode("utf-8", "replace")
        except ValueError as e:
            logger.debug("OPT79: could not decode package.json: %s", e)
    parsed = _parse(text, "contents API")
    stamp["source"] = "contents API"
    if parsed is None:
        logger.debug("OPT79: package.json unreadable; setup-node automatic caches "
                     "stay undecided and fail closed")
        return None, stamp
    stamp["readable"] = True
    return parsed, stamp


def _opt79_probe_logs(
    client: Any,
    repo: str,
    jobs_per_run_by_wf: dict[str, list[list[dict[str, Any]]]],
    crit_by_wf: dict[str, dict[str, Any]],
    wf_docs: dict[str, dict[str, Any]],
    withheld: dict[str, int],
    package_json: Any = None,
) -> tuple[list[tuple[float, str, dict[str, Any]]], dict[Any, str], dict[str, int]]:
    plan: list[tuple[float, str, dict[str, Any]]] = []
    for wf_path, jpr in jobs_per_run_by_wf.items():
        if not jpr:
            continue
        plan.extend(_opt79_log_plan(
            wf_path, jpr, crit_by_wf[wf_path], wf_docs.get(wf_path, {}),
            package_json=package_json, withheld=withheld))
    kept = _opt79_trim_repo_probe_plan(plan, withheld=withheld)
    probe_jobs = [j for _p, _wf, j in kept]
    _prefetch_text(client, [_job_log_endpoint(repo, j["id"]) for j in probe_jobs])
    logs: dict[Any, str] = {}
    for job in probe_jobs:
        log = _fetch_job_log(client, repo, job)
        if log:
            logs[job.get("id")] = log
    if probe_jobs:
        logger.debug("OPT79: probed %d job log(s), %d returned content",
                     len(probe_jobs), len(logs))
    stamp = {"planned": len(plan), "probed": len(probe_jobs),
             "returned": len(logs), "budget": _OPT79_REPO_LOG_BUDGET}
    return kept, logs, stamp


def _opt79_workflows_with_no_returned_log(
    kept: list[tuple[float, str, dict[str, Any]]],
    logs: dict[Any, str],
) -> list[tuple[str, int]]:
    probed: dict[str, int] = {}
    returned: dict[str, int] = {}
    for _p, wf, job in kept:
        probed[wf] = probed.get(wf, 0) + 1
        if logs.get(job.get("id")):
            returned[wf] = returned.get(wf, 0) + 1
    return sorted((wf, n) for wf, n in probed.items() if not returned.get(wf))


def _opt79_stamp(
    *,
    kind: str,
    job: str,
    block: dict[str, Any],
    rows: list[dict[str, Any]],
    hits: int,
    misses: int,
    ambiguous: int,
    other_runner: int,
    hit_p50: float,
    miss_p50: float,
    waste: float,
    waste_floor: float,
    hit_share: float,
    job_runs: int,
    sampled: int,
    monthly_volume: int | None,
    effective: float | None,
    runner_min_saving: float | None,
    excluded_by: dict[str, int] | None = None,
) -> dict[str, Any]:
    extra = ({"excluded_runs_by_gate": dict(sorted(excluded_by.items()))}
             if excluded_by else {})
    return {
        "kind": kind,
        "job": job,
        "runner_label": str(block["runner_label"]),
        "cache_ref": str(block.get("cache_ref") or ""),
        "restore_step": block["restore"],
        "install_step": block["install"],
        "post_step": block["post"],
        "per_run": rows,
        "hits": hits,
        "misses": misses,
        "classified_runs": hits + misses,
        "ambiguous_runs": ambiguous,
        "occurrences_on_other_runner": other_runner,
        "hit_path_p50_s": round(hit_p50, 1),
        "miss_path_p50_s": round(miss_p50, 1),
        "waste_s": waste,
        "waste_floor_s": waste_floor,
        "hit_share": round(hit_share, 4),
        "job_runs": job_runs,
        "sampled_successful_run_count": sampled,
        "monthly_volume": (int(monthly_volume) if monthly_volume else None),
        "effective_monthly_volume": (round(effective, 3)
                                     if effective is not None else None),
        "runner_min_saving": runner_min_saving,
        **extra,
    }


def _opt79_hit_share_clause(hit_share: float, hits: int, read: int) -> str:
    return (f"on the {hit_share * 100:.0f}% of sampled runs where the cache hit "
            f"({hits} of {read} runs read)")


def _detect_opt79_buildkit_export(
    wf_path: str,
    jobs_per_run: list[list[dict[str, Any]]],
    wf_doc: dict[str, Any] | None,
    monthly_volume: int | None,
    start_idx: int,
    logs_by_job_id: dict[Any, str] | None,
) -> list[dict[str, Any]]:
    logs = logs_by_job_id or {}
    out: list[dict[str, Any]] = []
    for base in sorted(_opt79_buildkit_export_jobs(wf_doc)):
        by_branch: "defaultdict[str, list[dict[str, Any]]]" = defaultdict(list)
        cached_compile_layers: set[str] = set()
        cold_slowest_layers: set[str] = set()
        for run_jobs in jobs_per_run:
            job = next((item for item in run_jobs
                        if _matrix_base_name(str(item.get("name") or "")) == base), None)
            if job is None:
                continue
            log = logs.get(job.get("id"))
            if not log:
                continue
            if _re.search(r"docker\s+buildx\s+build\b[^\n]*\s--no-cache(?:\s|$)", log):
                continue
            measured = _opt79_buildkit_export_measurement(log)
            if measured is None:
                continue
            export_s, slow_layer, cached_layers = measured
            cached_normalized = {
                " ".join(layer.lower().split()) for layer in cached_layers}
            cached_compile_layers.update(cached_normalized)
            slow_normalized = " ".join(slow_layer.lower().split())
            if slow_normalized in cached_normalized:
                continue
            cold_slowest_layers.add(slow_normalized)
            branch = str(job.get("_run_head_branch") or "")
            if branch and export_s >= _OPT79_BUILDKIT_EXPORT_FLOOR_S:
                by_branch[branch].append({
                    "job_id": job.get("id"),
                    "job_url": str(job.get("html_url") or ""),
                    "export_s": round(export_s, 1),
                    "slowest_layer": slow_layer,
                    "slowest_layer_cached": False,
                })
        if cached_compile_layers & cold_slowest_layers:
            continue
        eligible = [(branch, rows) for branch, rows in by_branch.items()
                    if len(rows) >= _OPT79_BUILDKIT_MIN_RUNS]
        if not eligible:
            continue
        branch, rows = max(eligible, key=lambda item: len(item[1]))
        export_p50 = round(float(_stats.median(row["export_s"] for row in rows)), 1)
        sampled = sum(1 for run_jobs in jobs_per_run if any(
            _matrix_base_name(str(job.get("name") or "")) == base for job in run_jobs))
        effective = _effective_volume(monthly_volume, len(rows), sampled)
        runner_minutes = round(export_p50 * effective / 60.0, 1)
        scope = (" This workflow runs only for tag pushes; no later tag can restore "
                 "this GitHub Actions cache export." if _opt79_tags_only(wf_doc) else "")
        evidence = (
            f"`{base}` spent a p50 {export_p50:.0f}s exporting its BuildKit cache "
            f"across {len(rows)} sampled run(s) on branch `{branch}`, while the "
            f"slowest build layer never logged `CACHED`.{scope}"
        )
        finding = _new_finding(
            "OPT79", "MEDIUM", "BuildKit Cache Export Costs More Than It Saves",
            wf_path, base, evidence, "cache-costs-more-than-it-saves",
            "opt79--a-cache-that-costs-more-than-it-saves", start_idx + len(out) + 1,
            wc_p50=0.0, rm=runner_minutes,
            size_note=("measured BuildKit cache export time; drop the export, use "
                       "`mode=min`, or reorder layers so the slow layer can hit"),
            realization="direct",
            measured_evidence={
                "summary": evidence,
                "table": {"headers": ["Run", "Export", "Slowest layer", "Cached"],
                          "rows": [[row["job_url"] or str(row["job_id"]),
                                    f"{row['export_s']:.0f}s", row["slowest_layer"], "no"]
                                   for row in rows]},
                "note": ("Export duration and the slowest layer's cache status come "
                         "from each run's BuildKit log."),
            })
        finding["cache_net_negative"] = {
            "kind": _OPT79_BUILDKIT_KIND,
            "branch": branch,
            "export_p50_s": export_p50,
            "floor_s": _OPT79_BUILDKIT_EXPORT_FLOOR_S,
            "minimum_runs": _OPT79_BUILDKIT_MIN_RUNS,
            "runs": rows,
            "sampled_runs": sampled,
            "monthly_volume": monthly_volume,
            "effective_monthly_runs": effective,
            "tags_only": _opt79_tags_only(wf_doc),
        }
        finding["sizing_basis"] = "measured"
        out.append(finding)
    return out


def _detect_opt79_net_negative_cache(
    wf_path: str,
    jobs_per_run: list[list[dict[str, Any]]],
    crit: dict[str, Any],
    wf_doc: dict[str, Any] | None,
    monthly_volume: int | None,
    start_idx: int,
    logs_by_job_id: dict[Any, str] | None = None,
    withheld: dict[str, int] | None = None,
    uncredited: list[dict[str, Any]] | None = None,
    is_pr: bool = False,
    withheld_candidates: list[dict[str, Any]] | None = None,
    package_json: Any = None,
    sampled_events: Any = None,
) -> list[dict[str, Any]]:
    def _no(gate: str, **ctx: Any) -> None:
        if withheld is not None:
            withheld[gate] = withheld.get(gate, 0) + 1
        logger.debug("OPT79 %s: withheld by %s%s", wf_path, gate,
                     (" " + " ".join(f"{k}={v!r}" for k, v in ctx.items())) if ctx else "")

    def _drop(name: str, gate: str, **ctx: Any) -> None:
        _no(gate, job=name, **ctx)
        if withheld_candidates is not None and gate not in _OPT79_VERDICT_GATES:
            withheld_candidates.append(
                {"workflow_file": wf_path, "job": name, "gate": gate})

    if not jobs_per_run:
        _no("no_sampled_runs")
        return []
    gates_pr = (bool(set(sampled_events) & _OPT79_PR_EVENTS) if sampled_events
                else bool(is_pr))
    logs = logs_by_job_id or {}
    candidates = _opt79_candidates(
        wf_path, jobs_per_run, crit, wf_doc, withheld=withheld,
        package_json=package_json, withheld_candidates=withheld_candidates)
    if not candidates:
        return []

    sampled = len(jobs_per_run)
    title = "A Cache That Costs More Than It Saves"
    out: list[dict[str, Any]] = []
    for name, block in candidates:
        declared = str(block["runner_label"])
        job_runs = 0
        rows: list[dict[str, Any]] = []
        ambiguous = 0
        unread = 0
        excluded = 0
        excluded_by: "defaultdict[str, int]" = defaultdict(int)
        planned_slots = 0
        other_runner: list[str] = []
        seen_any = {"restore": False, "post": False}
        for run_jobs in jobs_per_run:
            job = next((j for j in run_jobs
                        if str(j.get("name") or "").strip() == name), None)
            if job is None:
                continue
            in_window = planned_slots < _OPT79_LOG_PROBE_MAX
            if in_window and _job_has_log(job) and job.get("id"):
                planned_slots += 1
            if str(job.get("conclusion") or "") == "skipped":
                _no("occurrence_was_skipped", job=name)
                continue
            dur = _job_duration_s(job)
            if dur is None or dur <= 0:
                _no("occurrence_duration_unparseable", job=name,
                    started_at=job.get("started_at"),
                    completed_at=job.get("completed_at"))
                continue
            job_runs += 1
            log = logs.get(job.get("id"))
            if not log:
                if not in_window:
                    _no("beyond_the_per_job_log_probe_cap", job=name,
                        cap=_OPT79_LOG_PROBE_MAX)
                    continue
                unread += 1
                _no("occurrence_has_no_captured_log", job=name)
                continue
            if str(job.get("conclusion") or "") != "success":
                _no("occurrence_did_not_succeed", job=name,
                    conclusion=job.get("conclusion"))
                continue
            status, line, group = _opt79_classify_log(log, block)
            if status == "unscoped":
                excluded += 1
                excluded_by["restore_step_log_group_not_found_in_the_run_log"] += 1
                _no("restore_step_log_group_not_found_in_the_run_log", job=name)
                continue
            if status == "both":
                ambiguous += 1
                excluded += 1
                excluded_by["run_log_shows_both_a_hit_and_a_miss_line"] += 1
                _no("run_log_shows_both_a_hit_and_a_miss_line", job=name)
                continue
            if status == "partial_hit":
                ambiguous += 1
                excluded += 1
                excluded_by["run_log_shows_a_partial_restore_keys_hit"] += 1
                _no("run_log_shows_a_partial_restore_keys_hit", job=name)
                continue
            if status == "none":
                excluded += 1
                excluded_by["run_log_shows_no_cache_hit_or_miss_line"] += 1
                _no("run_log_shows_no_cache_hit_or_miss_line", job=name)
                continue
            label = _occurrence_runner_label(job) or ""
            if label != declared:
                other_runner.append(label)
                excluded += 1
                excluded_by["occurrence_ran_on_another_runner_label"] += 1
                _no("occurrence_ran_on_another_runner_label", job=name,
                    declared=declared, observed=label)
                continue
            durs, present, gate = _opt79_block_durations(job, block)
            if not durs:
                excluded += 1
                excluded_by[gate] += 1
                _no(gate, job=name)
                continue
            for _slot in ("restore", "post"):
                seen_any[_slot] = seen_any[_slot] or bool(present.get(_slot))
            rows.append({
                "run_url": str(job.get("html_url", "")).split("/job/")[0],
                "job_url": str(job.get("html_url", "")),
                "status": status,
                "log_line": line,
                "log_line_group": group,
                "runner_label": label,
                "restore_s": round(durs["restore"], 1),
                "install_s": round(durs["install"], 1),
                "post_s": round(durs["post"], 1),
                "block_s": round(durs["restore"] + durs["install"] + durs["post"], 1),
            })

        if rows and not seen_any["restore"]:
            _drop(name, "restore_step_never_measured_in_any_occurrence",
                  step=block["restore"])
            continue
        if rows and block.get("post") and not seen_any["post"]:
            _drop(name, "post_step_never_measured_in_any_occurrence",
                  step=block["post"])
            continue

        hits = [r for r in rows if r["status"] == "hit"]
        misses = [r for r in rows if r["status"] == "miss"]
        classified = len(hits) + len(misses)
        if unread and (len(hits) < _OPT79_MIN_HITS
                       or len(misses) < _OPT79_MIN_MISSES):
            _drop(name, "population_truncated_by_unread_logs",
                  unread=unread, classified=classified,
                  hits=len(hits), misses=len(misses))
            continue
        if excluded and (len(hits) < _OPT79_MIN_HITS
                         or len(misses) < _OPT79_MIN_MISSES):
            _step_time = sum(n for g, n in excluded_by.items()
                             if g in _OPT79_STEP_TIME_GATES)
            _ctx = {"excluded": excluded, "by_gate": dict(sorted(excluded_by.items())),
                    "classified": classified, "hits": len(hits), "misses": len(misses)}
            if _step_time > excluded - _step_time:
                _drop(name, "population_truncated_by_unmeasurable_step_times", **_ctx)
            else:
                _drop(name, "population_truncated_by_excluded_runs", **_ctx)
            continue
        if len(hits) < _OPT79_MIN_HITS:
            _drop(name, "fewer_than_min_hit_runs_classified", hits=len(hits),
                  minimum=_OPT79_MIN_HITS)
            continue
        if len(misses) < _OPT79_MIN_MISSES:
            _drop(name, "fewer_than_min_miss_runs_classified",
                  misses=len(misses), minimum=_OPT79_MIN_MISSES)
            continue
        hit_share = len(hits) / float(classified + ambiguous)
        if hit_share < _CACHE_TAIL_MIN_FRAC:
            _drop(name, _OPT79_GATE_HIT_SHARE_BELOW_TAIL,
                  hit_share=round(hit_share, 3), floor=_CACHE_TAIL_MIN_FRAC)
            continue
        hit_p50 = round(float(_stats.median([r["block_s"] for r in hits])), 1)
        miss_p50 = round(float(_stats.median([r["block_s"] for r in misses])), 1)
        waste = round(hit_p50 - miss_p50, 1)
        waste_floor = round(max(_OPT79_MIN_WASTE_S,
                                _OPT79_MIN_WASTE_FRAC * miss_p50), 1)
        if waste < waste_floor:
            _drop(name, _OPT79_GATE_NOT_SLOWER,
                  hit_p50=round(hit_p50, 1), miss_p50=round(miss_p50, 1),
                  waste=waste, floor=waste_floor)
            continue
        has_volume = bool(monthly_volume) and float(monthly_volume) > 0
        ref = str(block.get("cache_ref") or "the cache step")
        _post_txt = " + its post step" if block.get("post") else ""
        _auto_txt = (
            f" This cache is `{ref}`'s AUTOMATIC package-manager cache, switched "
            "on by the `packageManager` / `devEngines.packageManager` field in "
            "package.json with no `cache:` input; removing it means setting "
            "`package-manager-cache: false` on that step, not deleting a step."
            if block.get("setup_node_auto_cache") else "")
        _measured_txt = (
            f"On `{name}` (`{declared}`), the cache block — `{block['restore']}` "
            f"+ `{block['install']}`{_post_txt} — measured a p50 of "
            f"{hit_p50:.0f}s across {len(hits)} sampled run(s) whose log reported a "
            f"cache HIT, against {miss_p50:.0f}s across {len(misses)} run(s) whose "
            f"log reported a MISS: the hit path is {waste:.0f}s SLOWER, so restoring "
            f"this cache costs more than not having it.")
        rows_render = [[r["status"].upper(), f"{r['restore_s']:.0f}s",
                        f"{r['install_s']:.0f}s", f"{r['post_s']:.0f}s",
                        f"{r['block_s']:.0f}s", r["log_line"]]
                       for r in (hits[:4] + misses[:4])]
        _note_head = (
            "HIT and MISS are read from the cache step's own log line, never "
            "inferred from a duration; a run whose restore step shows both a "
            "hit and a miss line, or restored a fallback key rather than the "
            "exact one (a partial restore-keys hit), is excluded, not guessed. "
            "Only successful runs are compared. Both paths measure the "
            "SAME three steps, identified in the workflow file — a step stamped "
            "with no measurable length (start and end in the same second), or a "
            "skipped step with parseable timestamps, counts as 0s, so GitHub's "
            "one-second step granularity cannot change which steps are compared; "
            "a run where one of those steps has no usable time (timestamps "
            "missing, unparseable or reversed, a step that never completed, a "
            "placeholder start, a start before its job, or a start after its job "
            "ended) is left out, not counted as 0s. ")
        _note_guardrail = (
            "GUARDRAIL: re-key or narrow the cache FIRST and re-measure — cache "
            f"`{ref}` on this job, scoped to the package manager's store or to "
            "the packages this job actually needs, is usually the fix; only "
            "remove the cache step (and its post save) when a narrowed install "
            "is already faster than any restore. Removing it makes the miss path "
            "the only path, so confirm the miss-path numbers above are the ones "
            "you are willing to pay on every run. This comparison is valid for "
            f"`{declared}` and for this job only: a runner class with slower "
            "network or disk flips it, so re-measure before applying the same "
            "conclusion to another job or another runner. Never drop the install "
            "itself or narrow what it installs to make the number smaller — that "
            "reduces what CI verifies." + _auto_txt)
        _guardrail = (
            "Re-key or narrow the cache first and re-measure; only then remove it. "
            "Removing a cache step also removes its post save, which makes the miss "
            "path the only path — so the miss-path numbers in the evidence are what "
            "every run will pay. The comparison holds for the runner class it was "
            "measured on; a runner with slower network or disk can flip it. Never "
            "buy the saving by narrowing what the install installs or by dropping "
            "the step the cache feeds — that reduces what CI verifies.")

        def _uncredited_row() -> dict[str, Any]:
            return _opt79_uncredited_row(
                _opt79_stamp(
                    kind=_OPT79_UNCREDITED_KIND, job=name, block=block, rows=rows,
                    hits=len(hits), misses=len(misses), ambiguous=ambiguous,
                    other_runner=len(other_runner),
                    hit_p50=hit_p50, miss_p50=miss_p50, waste=waste,
                    waste_floor=waste_floor, hit_share=hit_share,
                    job_runs=job_runs, sampled=sampled,
                    monthly_volume=monthly_volume if has_volume else None,
                    effective=(_effective_volume(monthly_volume, job_runs, sampled)
                               if has_volume else None),
                    runner_min_saving=None, excluded_by=excluded_by),
                wf_path=wf_path, gates_pr=gates_pr, declares_pr=bool(is_pr),
                long_pole_job=str(block.get("long_pole_job") or ""),
                long_pole_p50_s=block.get("long_pole_p50_s"),
                job_p50_s=block.get("job_p50_s"),
                floor_p50_s=block.get("floor_p50_s"))

        if block.get("is_long_pole") and gates_pr and not block.get("below_cluster_floor"):
            ctx = WallClockContext(workflow=wf_path, crit=crit, affected_jobs=(name,))
            sized = size_wall_clock(
                waste, ctx, cascade=[("within-workflow", bound_within_workflow)])
            raw_wc = round(float(sized.effective_s), 1)
            lp50 = float(crit.get("long_pole_p50") or 0.0)
            fl50 = float(crit.get("floor_p50") or 0.0)
            headroom = round(max(lp50 - fl50, 0.0), 1)
            if headroom >= _OPT79_POLE_MIN_HEADROOM_S and round(raw_wc) > 0:
                out.append(_opt79_pole_finding(
                    wf_path=wf_path, name=name, declared=declared, block=block,
                    crit=crit, rows=rows, hits=hits, misses=misses,
                    ambiguous=ambiguous, other_runner=len(other_runner),
                    hit_p50=hit_p50, miss_p50=miss_p50, waste=waste,
                    waste_floor=waste_floor, hit_share=hit_share,
                    job_runs=job_runs, sampled=sampled,
                    monthly_volume=monthly_volume if has_volume else None,
                    effective=(_effective_volume(monthly_volume, job_runs, sampled)
                               if has_volume else None),
                    raw_wc=raw_wc, headroom=headroom, excluded_by=excluded_by,
                    capped=bool(sized.derivation),
                    measured_txt=_measured_txt, rows_render=rows_render,
                    note_head=_note_head, note_guardrail=_note_guardrail,
                    guardrail=_guardrail, title=title,
                    idx=start_idx + len(out) + 1))
                out[-1]["cache_net_negative"]["declares_pull_request"] = bool(is_pr)
                continue
            _no(_OPT79_REASON_TIED, job=name, headroom=headroom, raw_wc=raw_wc)
            if uncredited is not None:
                row = _uncredited_row()
                row["uncredited_reason"] = _OPT79_REASON_TIED
                uncredited.append(row)
            continue

        lp_job = str(block.get("long_pole_job") or "")
        job_p50 = float(block["job_p50_s"])
        below_floor = (bool(block.get("below_cluster_floor"))
                       and round(float(block["floor_p50_s"]) - job_p50, 1) > 0)
        lp50_s = float(block.get("long_pole_p50_s") or 0.0)
        lp_margin = (round(lp50_s - job_p50, 1)
                     if lp_job and not block.get("is_long_pole") else 0.0)
        if not below_floor and lp_margin < _OPT79_POLE_MIN_HEADROOM_S:
            row = _uncredited_row() if uncredited is not None else None
            if not lp_job:
                _no("long_pole_job_not_recorded", job=name)
                if gates_pr:
                    row = None
            elif block.get("is_long_pole") or not gates_pr:
                _no("long_pole_of_a_workflow_no_pull_request_runs", job=name,
                    job_p50=block.get("job_p50_s"), long_pole=lp_job)
            else:
                _no(_OPT79_REASON_TIED, job=name, job_p50=block.get("job_p50_s"),
                    long_pole=lp_job, long_pole_p50=block.get("long_pole_p50_s"))
                if row is not None:
                    row["uncredited_reason"] = _OPT79_REASON_TIED
            if row is not None:
                uncredited.append(row)
            continue
        chained = (_opt79_in_needs_chain_with(wf_doc, name, lp_job)
                   if not below_floor and gates_pr else False)
        if chained:
            _no(_OPT79_REASON_NEEDS_CHAIN, job=name, long_pole=lp_job)
            if uncredited is not None:
                row = _uncredited_row()
                row["uncredited_reason"] = _OPT79_REASON_NEEDS_CHAIN
                uncredited.append(row)
            continue
        if chained is None:
            _drop(name, "needs_chain_with_the_long_pole_unresolved",
                  long_pole=lp_job)
            continue
        if not has_volume:
            _drop(name, "no_monthly_volume", monthly_volume=monthly_volume)
            continue
        effective = _effective_volume(monthly_volume, job_runs, sampled)
        credited = round(waste * hit_share * effective / 60.0, 1)
        if credited <= 0:
            _drop(name, "credited_runner_minutes_round_to_zero")
            continue
        if below_floor:
            margin = round(float(block["floor_p50_s"]) - job_p50, 1)
            if margin <= 0:   # unreachable: `below_floor` requires margin > 0
                _drop(name, "neutrality_margin_not_positive")
                continue
            cert = {
                "proof": "below_cluster_floor",
                "margin_s": margin,
                "ref": (f"per_workflow_timing[wf]: `{name}` at {job_p50:.1f}s is "
                        f"{margin:.1f}s below the workflow cluster floor "
                        f"{float(block['floor_p50_s']):.1f}s"),
            }
            where_note = (
                "Runner-minutes only \u2014 this job's p50 "
                f"({job_p50:.0f}s) is below the workflow's cluster floor "
                f"({block['floor_p50_s']:.0f}s), so making it faster cannot make "
                "the workflow take longer. ")
            where_ev = ""
            size_head = (
                "runner-minutes only. The job's measured p50 sits below the "
                "workflow's cluster floor, so making it faster cannot make the "
                "workflow take longer. ")
        else:
            margin = lp_margin               # >= the 1s tie cutoff: the gate above
            cert = {
                "proof": _OPT79_PROOF_BELOW_LONG_POLE,
                "margin_s": margin,
                "ref": (f"per_workflow_timing[wf]: `{name}` at {job_p50:.1f}s is "
                        f"{margin:.1f}s below the workflow long pole `{lp_job}` at "
                        f"{lp50_s:.1f}s"),
            }
            fmt = ".1f" if f"{job_p50:.0f}" == f"{lp50_s:.0f}" else ".0f"
            where_txt = (
                f"runner-minutes only; this job ({job_p50:{fmt}}s) is shorter than "
                f"the workflow's slowest job (`{lp_job}`, {lp50_s:{fmt}}s), so making "
                "it faster cannot make the workflow take longer")
            where_note = where_txt[0].upper() + where_txt[1:] + ". "
            where_ev = " " + where_note.strip()
            size_head = where_txt + ". "

        evidence = (
            f"{_measured_txt} The cache hit on "
            f"{hit_share * 100:.0f}% of the {classified + ambiguous} run(s) read; over "
            f"{effective:.0f} run(s)/30d of this job that is ~{credited:.0f} "
            f"runner-min/mo. Comparison measured on `{declared}` only.{where_ev}")
        me = _measured_evidence(
            ["Cache", "Restore", "Install", "Post", "Block total", "Log line"],
            rows_render,
            summary=evidence,
            note=(
                _note_head
                + "The credited figure is a "
                "LOWER BOUND: removing the cache also removes the restore and the "
                "save from the miss path. " + where_note
                + _note_guardrail))
        f = _new_finding(
            "OPT79", "MEDIUM", title, wf_path, name, evidence,
            "cache-costs-more-than-it-saves",
            _catalog_anchor("OPT79", title), start_idx + len(out) + 1,
            wc_p50=0.0, rm=credited,
            size_note=(
                size_head
                + "The figure is the measured excess of the hit path over the "
                "miss path, charged only to the share of runs that actually hit; the "
                "saving from removing the cache outright is larger, because the miss "
                "path still pays the restore and the save today."),
            realization="none", measured_evidence=me)
        f["sizing_basis"] = "measured"
        f["measured_signal"] = (
            f"p50 cache block {hit_p50:.0f}s on {len(hits)} log-confirmed hit run(s) "
            f"vs {miss_p50:.0f}s on {len(misses)} log-confirmed miss run(s) on "
            f"`{declared}` ({waste:.0f}s excess per hit run, hit share "
            f"{hit_share:.2f}, {effective:.0f} run(s)/30d)")
        f["cache_net_negative"] = _opt79_stamp(
            kind=_OPT79_CREDITED_KIND, job=name, block=block, rows=rows,
            hits=len(hits), misses=len(misses), ambiguous=ambiguous,
            other_runner=len(other_runner),
            hit_p50=hit_p50, miss_p50=miss_p50, waste=waste,
            waste_floor=waste_floor, hit_share=hit_share,
            job_runs=job_runs, sampled=sampled, monthly_volume=monthly_volume,
            effective=effective, runner_min_saving=credited, excluded_by=excluded_by)
        f["cache_net_negative"]["workflow_gates_pull_requests"] = bool(gates_pr)
        f["tier2_neutrality"] = cert
        f["guardrail"] = _guardrail
        out.append(f)
    return out


def _opt79_uncredited_row(
    stamped: dict[str, Any],
    *,
    wf_path: str,
    gates_pr: bool,
    long_pole_job: str,
    long_pole_p50_s: Any,
    job_p50_s: Any,
    floor_p50_s: Any,
    declares_pr: bool | None = None,
) -> dict[str, Any]:
    row = dict(stamped)
    row["kind"] = _OPT79_UNCREDITED_KIND
    row["runner_min_saving"] = None
    row["workflow_file"] = wf_path
    row["long_pole_job"] = long_pole_job
    row["long_pole_p50_s"] = long_pole_p50_s
    row["job_p50_s"] = job_p50_s
    row["floor_p50_s"] = floor_p50_s
    row["workflow_gates_pull_requests"] = bool(gates_pr)
    if declares_pr is not None:
        row["declares_pull_request"] = bool(declares_pr)
    row["on_critical_path"] = False
    return row


_OPT79_ASCII_SPELLINGS = (("\u2014", " - "), ("\u2013", "-"), ("\u2192", "->"),
                          ("\u2265", ">="), ("\u2264", "<="), ("\u00d7", "x"),
                          ("\u2026", "..."), ("\u2018", "'"), ("\u2019", "'"),
                          ("\u201c", '"'), ("\u201d", '"'))


def _opt79_ascii(text: str) -> str:
    for a, b in _OPT79_ASCII_SPELLINGS:
        text = text.replace(a, b)
    text = text.encode("ascii", "backslashreplace").decode("ascii")
    return " ".join(text.split())


def _opt79_secs(v: Any) -> str:
    return f"{float(v):g}s" if isinstance(v, (int, float)) else "?s"


def _opt79_demote_uncredited_poles(
    findings: list[dict[str, Any]],
    uncredited: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    kept: list[dict[str, Any]] = []
    for f in findings:
        cn = f.get("cache_net_negative") if isinstance(f, dict) else None
        if not (isinstance(cn, dict) and cn.get("kind") == _OPT79_POLE_KIND):
            kept.append(f)
            continue
        wc = f.get("wall_clock_p50_s")
        zeroed = not isinstance(wc, (int, float)) or round(wc) <= 0
        if not zeroed and not f.get("off_spine"):
            kept.append(f)
            continue
        stamped = {k: cn[k] for k in _OPT79_STAMP_KEYS if k in cn}
        row = _opt79_uncredited_row(
            stamped, wf_path=str(cn.get("workflow_file") or f.get("workflow_file") or ""),
            gates_pr=bool(cn.get("workflow_gates_pull_requests")),
            long_pole_job=str(cn.get("long_pole_job") or ""),
            long_pole_p50_s=cn.get("long_pole_p50_s"),
            job_p50_s=cn.get("job_p50_s"), floor_p50_s=cn.get("floor_p50_s"),
            declares_pr=cn.get("declares_pull_request"))
        if cn.get("excluded_runs_by_gate"):
            row["excluded_runs_by_gate"] = dict(cn["excluded_runs_by_gate"])
        if zeroed:
            row["uncredited_reason"] = _OPT79_REASON_ZEROED
            reasons = [
                f"{_opt79_secs(d.get('from_s'))} to {_opt79_secs(d.get('to_s'))}: "
                f"{_opt79_ascii(str(d.get('reason') or ''))}"
                for d in (f.get("wall_clock_derivation") or [])
                if isinstance(d, dict) and str(d.get("reason") or "").strip()]
            row["uncredited_reason_detail"] = (
                "; ".join(r for r in reasons if r)
                or "the cross-checks left no merge wait for it to shorten")
            row["uncredited_derivation"] = [
                dict(d) for d in (f.get("wall_clock_derivation") or [])
                if isinstance(d, dict)]
        else:
            row["uncredited_reason"] = _OPT79_REASON_OFF_SPINE
        logger.debug("OPT79 %s: pole finding %s demoted to uncredited (%s)",
                     row["workflow_file"], f.get("id"), row["uncredited_reason"])
        uncredited.append(row)
    return kept


def _opt79_next_tallest_job(crit: dict[str, Any], pole: str) -> str:
    ranked = sorted(
        ((float(v or 0.0), str(k)) for k, v in (crit.get("job_p50") or {}).items()
         if str(k) != pole),
        key=lambda t: (-t[0], t[1]))
    return ranked[0][1] if ranked else ""


def _opt79_pole_finding(
    *,
    wf_path: str,
    name: str,
    declared: str,
    block: dict[str, Any],
    crit: dict[str, Any],
    rows: list[dict[str, Any]],
    hits: list[dict[str, Any]],
    misses: list[dict[str, Any]],
    ambiguous: int,
    other_runner: int,
    hit_p50: float,
    miss_p50: float,
    waste: float,
    waste_floor: float,
    hit_share: float,
    job_runs: int,
    sampled: int,
    monthly_volume: int | None,
    effective: float | None,
    raw_wc: float,
    headroom: float,
    excluded_by: dict[str, int] | None = None,
    capped: bool,
    measured_txt: str,
    rows_render: list[list[str]],
    note_head: str,
    note_guardrail: str,
    guardrail: str,
    title: str,
    idx: int,
) -> dict[str, Any]:
    lp_job = str(block.get("long_pole_job") or name)
    lp50 = round(float(crit.get("long_pole_p50") or 0.0), 1)
    fl50 = round(float(crit.get("floor_p50") or 0.0), 1)
    nxt = _opt79_next_tallest_job(crit, name)
    nxt_txt = f"`{nxt}`" if nxt else "the next-tallest job"
    nxt_ref = (f"its next-tallest job, `{nxt}`," if nxt
               else "its next-tallest job")
    share_txt = _opt79_hit_share_clause(
        hit_share, len(hits), len(hits) + len(misses) + ambiguous)
    if capped:
        cap_txt = (f"the audit caps the saving at that {headroom:.0f}s gap, so up "
                   f"to {raw_wc:.0f}s of the excess comes off the merge wait "
                   f"{share_txt}")
    else:
        cap_txt = (f"the {waste:.0f}s excess fits under that {headroom:.0f}s gap, "
                   f"so all {raw_wc:.0f}s of it comes off the merge wait "
                   f"{share_txt}")
    evidence = (
        f"{measured_txt} `{name}` is this workflow's slowest job at {lp50:.0f}s "
        f"and {nxt_ref} runs {fl50:.0f}s; {cap_txt}. This workflow runs on "
        "pull requests, so that time is part of the merge wait. Runner-minutes "
        "are not stated on this finding: the bill section credits a cache like "
        "this only with proof that its job is shorter than the workflow's "
        "slowest job, which the slowest job cannot have (see the OPT79 "
        f"catalog entry). Comparison measured on `{declared}` only.")
    me = _measured_evidence(
        ["Cache", "Restore", "Install", "Post", "Block total", "Log line"],
        rows_render,
        summary=evidence,
        note=(
            note_head
            + "The credited figure is the measured excess per hit run, capped at "
            f"the {headroom:.0f}s gap between this job's duration ({lp50:.0f}s) "
            f"and {nxt_txt}'s ({fl50:.0f}s). The cap compares job durations, so "
            "it is conservative when that job runs alongside this one or "
            "directly after it through `needs:`; it does not model a longer "
            "`needs:` chain of shorter jobs, which can make another path the "
            "slowest. Wall-clock only - "
            "runner-minutes are not stated on this finding. "
            + note_guardrail))
    f = _new_finding(
        "OPT79", "MEDIUM", title, wf_path, name, evidence,
        "cache-costs-more-than-it-saves",
        _catalog_anchor("OPT79", title), idx,
        wc_p50=raw_wc, rm=None,
        size_note=(
            "wall-clock: the measured excess of the hit path over the miss path on "
            "this workflow's slowest job, capped at the gap to the next-tallest "
            "job's duration. Runner-minutes are not stated: the bill section "
            "needs proof the job is shorter than the workflow's slowest job, "
            "which this job cannot have."),
        realization="direct", measured_evidence=me)
    f["tier"] = 1
    f["sizing_basis"] = "measured"
    f["measured_signal"] = (
        f"p50 cache block {hit_p50:.0f}s on {len(hits)} log-confirmed hit run(s) "
        f"vs {miss_p50:.0f}s on {len(misses)} log-confirmed miss run(s) on "
        f"`{declared}` ({waste:.0f}s excess per hit run on this workflow's slowest "
        f"job; up to {raw_wc:.0f}s off the merge wait {share_txt}, capped at the gap to "
        f"{nxt_txt}'s duration)")
    cn = _opt79_stamp(
        kind=_OPT79_POLE_KIND, job=name, block=block, rows=rows,
        hits=len(hits), misses=len(misses), ambiguous=ambiguous,
        other_runner=other_runner,
        hit_p50=hit_p50, miss_p50=miss_p50, waste=waste,
        waste_floor=waste_floor, hit_share=hit_share,
        job_runs=job_runs, sampled=sampled, monthly_volume=monthly_volume,
        effective=effective, runner_min_saving=None, excluded_by=excluded_by)
    cn["workflow_file"] = wf_path
    cn["long_pole_job"] = lp_job
    cn["long_pole_p50_s"] = lp50
    cn["job_p50_s"] = block.get("job_p50_s")
    cn["floor_p50_s"] = fl50
    cn["on_critical_path"] = True
    cn["workflow_gates_pull_requests"] = True
    sizing = {
        "waste_s": waste,
        "long_pole_job": lp_job,
        "long_pole_p50_s": lp50,
        "next_tallest_job": nxt,
        "floor_p50_s": fl50,
        "headroom_s": headroom,
        "raw_wall_clock_s": raw_wc,
        "capped_by_next_tallest_job": bool(capped),
    }
    cn["pole_sizing"] = {k: sizing[k] for k in _OPT79_POLE_SIZING_KEYS}
    f["cache_net_negative"] = cn
    f["risk"] = "LOW"
    f["guardrail"] = guardrail
    f["rollout"] = (
        "Re-key or narrow the cache first, then re-measure the hit-vs-miss block "
        "over the next sampled runs; remove the cache step only when a narrowed "
        "install is still faster than any restore.")
    return f


_CONTROL_STEP_NAME_RE = _re.compile(
    r"^(?:(?:wait|wait-all|cancel)\s*$|wait for all background steps)",
    _re.IGNORECASE)
_NON_WORK_STEP_RE = _re.compile(
    r"^(set up job|complete job|post\b|checkout\b|set up |setup [a-z]*node"
    r"|(?:wait|wait-all|cancel)\s*$|wait for all background steps)",
    _re.IGNORECASE)

_YAML_CONTROL_STEP_NAMES: set[str] = set()


def _set_yaml_control_step_names(wf_docs: dict[str, Any] | None) -> None:
    _YAML_CONTROL_STEP_NAMES.clear()
    for doc in (wf_docs or {}).values():
        jobs = doc.get("jobs") if isinstance(doc, dict) else None
        for spec in (jobs.values() if isinstance(jobs, dict) else ()):
            for nm in job_walk(spec).control_names:
                _YAML_CONTROL_STEP_NAMES.add(" ".join(nm.split()).lower())


def _is_control_step_name(name: str) -> bool:
    return bool(_CONTROL_STEP_NAME_RE.match(name)) or (
        " ".join(str(name).split()).lower() in _YAML_CONTROL_STEP_NAMES)


def _dominant_step_sample(
    timeline: dict[str, Any], qual: list[tuple[float, dict[str, Any]]],
    repr_job: dict[str, Any],
) -> dict[str, Any] | None:
    def _f(x: Any) -> float | None:
        try:
            return float(x)
        except (TypeError, ValueError):
            return None
    steps = [s for s in timeline.get("steps", [])
             if _f(s.get("dur_s")) and not _NON_WORK_STEP_RE.match(str(s.get("name", "")))
             and not _is_control_step_name(str(s.get("name", "")))]
    if not steps:
        return None
    lead = _dominant_category_lead(
        [(str(s.get("name", "")), _f(s.get("dur_s")) or 0.0) for s in steps])
    if lead is None:
        return None
    name, this_run = lead[0], lead[1]

    def step_dur(job: dict[str, Any]) -> float | None:
        best: float | None = None
        for s in job.get("steps") or []:
            if isinstance(s, dict) and str(s.get("name", "")) == name:
                d = (0.0 if str(s.get("conclusion") or "").lower() == "skipped"
                     else _step_duration_s(s, job))
                if d is not None and (best is None or d > best):
                    best = d
        return best

    values: list[dict[str, Any]] = []
    seen_ids: set[Any] = set()
    for job in [repr_job, qual[0][1], qual[-1][1]]:
        jid = job.get("id")
        if not jid or jid in seen_ids:
            continue
        v = step_dur(job)
        drilled = jid == repr_job.get("id")
        if v is None and not drilled:
            continue
        seen_ids.add(jid)
        values.append({"run_url": str(job.get("html_url", "")).split("/job/")[0],
                       "value": round(v, 1) if v is not None else None,
                       "drilled": drilled})
    if not values or this_run is None:
        return None
    return {"label": f"the `{name}` step (wall)", "unit": "s", "kind": "step-wall",
            "this_run": round(this_run, 1), "escalated": False, "values": values}


_MAG_LEAF_FAMILY: dict[str, str] = {"turbo-remote-cache": "turbo",
                                    "turbo-partial-cache": "turbo"}


def _magnitude_sample(
    bp: Any, client: "GhClient", repo: str, qual: list[tuple[float, dict[str, Any]]],
    repr_job: dict[str, Any], repr_log: str, k_probe: int = 3, k_max: int = 8,
    wide_rel: float = _MAG_WIDE_REL, state_fn: Any = None,
    iso: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    primary = bp._parse_log(repr_log, iso) or {}
    mag = primary.get("magnitude")
    if not mag or mag.get("value") is None:
        return None  # categorical-only finding (e.g. sequential playwright)
    primary_unit = mag.get("unit")

    def _same_leaf_magnitude(leaf: dict[str, Any] | None) -> dict[str, Any] | None:
        if not leaf or (_MAG_LEAF_FAMILY.get(leaf.get("fix_key"), leaf.get("fix_key"))
                        != _MAG_LEAF_FAMILY.get(primary.get("fix_key"), primary.get("fix_key"))):
            return None
        return leaf.get("magnitude")

    parsed: dict[Any, float | None] = {}
    replayed_ids: set[Any] = set()
    replay_share = getattr(bp, "_test_result_replay_share", lambda _log: None)
    states: dict[Any, Any] = {}   # jid -> cache_state (only populated when state_fn set)
    units: dict[Any, Any] = {}    # jid -> the run's own magnitude unit (for unit consistency)

    def _record_state(jid: Any, log: str | None) -> None:
        if state_fn is not None and jid not in states:
            states[jid] = (state_fn(log) if log else None)

    def value_of(j: dict[str, Any]) -> float | None:
        jid = j.get("id")
        if jid in parsed:
            return parsed[jid]
        log = (repr_log if jid == repr_job.get("id")
               else _fetch_job_log(client, repo, j))
        replay = replay_share(log)
        if (state_fn is None and isinstance(replay, dict)
                and replay.get("replayed") is True):
            parsed[jid] = None
            replayed_ids.add(jid)
            return None
        leaf = bp._parse_log(log, iso) if log else None
        v = _same_leaf_magnitude(leaf)
        parsed[jid] = v["value"] if v and v.get("value") is not None else None
        units[jid] = (v or {}).get("unit")
        _record_state(jid, log)
        return parsed[jid]

    def add(jobs: list[dict[str, Any]], cap: int) -> None:
        todo = [j for j in jobs
                if j.get("id") and j.get("id") not in parsed
                and j.get("id") != repr_job.get("id")]
        for chunk in (todo[i:i + _TEXT_WINDOW] for i in range(0, len(todo), _TEXT_WINDOW)):
            for jid, log in _fetch_pool().map(
                    lambda j: (j.get("id"), _fetch_job_log(client, repo, j)),
                    chunk):
                replay = replay_share(log)
                if (state_fn is None and isinstance(replay, dict)
                        and replay.get("replayed") is True):
                    parsed[jid] = None
                    replayed_ids.add(jid)
                    continue
                leaf = bp._parse_log(log, iso) if log else None
                v = _same_leaf_magnitude(leaf)
                parsed[jid] = v["value"] if v and v.get("value") is not None else None
                units[jid] = (v or {}).get("unit")
                _record_state(jid, log)
        _record_state(repr_job.get("id"), repr_log)
        for j in jobs:
            if len(values) >= cap:
                break
            jid = j.get("id")
            if not jid or jid in seen_ids:
                continue
            val = value_of(j)   # hits the prefetch cache (or reuses repr_log for the drill)
            if state_fn is not None:
                st = states.get(jid)
                if not isinstance(st, dict):
                    continue
                if val is not None and units.get(jid) != primary_unit:
                    val = None
            elif val is None:
                continue
            seen_ids.add(jid)
            entry = {"run_url": str(j.get("html_url", "")).split("/job/")[0],
                     "value": val, "drilled": jid == repr_job.get("id"),
                     "head_sha": str(j.get("_run_head_sha") or "")}
            if state_fn is not None:
                hr = str(j.get("_run_head_repo") or "")
                entry["event"] = str(j.get("_run_event") or "")
                entry["head_repo"] = hr
                entry["fork"] = bool(hr) and hr.lower() != repo.lower()
                entry["duration_s"] = round(_job_duration_s(j) or 0.0, 1)
                entry["cache_state"] = states.get(jid)
                state = entry["cache_state"]
                if isinstance(state, dict):
                    restore_s, save_s = _cache_step_transfer_times(j)
                    if "restore_s" not in state and restore_s is not None:
                        state["restore_s"] = restore_s
                    if ("save_s" not in state and save_s is not None
                            and ("saved" not in state or state.get("saved") is True)):
                        state["save_s"] = save_s
                if primary.get("fix_key") == "dependency-cache":
                    entry["install_steps"] = {name: seconds for name, seconds in _step_durations(j)
                                              if _step_category(name) == "install"}
            values.append(entry)

    values: list[dict[str, Any]] = []
    seen_ids: set[Any] = set()
    add([repr_job, qual[0][1], qual[-1][1]], k_probe)
    escalated = False
    nums = [v["value"] for v in values if v.get("value") is not None]
    if len(nums) >= 2:
        med = statistics.median(nums)
        rel = (max(nums) - min(nums)) / med if med else 0.0
        if rel > wide_rel and len(qual) > len(values):
            escalated = True
            idx = sorted({round(i * (len(qual) - 1) / (k_max - 1))
                          for i in range(k_max)})
            add([qual[i][1] for i in idx], k_max)
    if not values and not replayed_ids:
        return None
    return {"label": mag["label"], "unit": mag.get("unit", "%"),
            "this_run": mag["value"], "escalated": escalated, "values": values,
            "replayed_result_logs_excluded": len(replayed_ids)}


def _job_is_fork(j: dict[str, Any], repo: str) -> bool:
    hr = str(j.get("_run_head_repo") or "")
    return bool(hr) and hr.lower() != str(repo).lower()


def _cache_verdict(pr_values: list[dict[str, Any]], tail: dict[str, Any], *,
                   floor_pct: float, tail_min_frac: float, cold_pct: float) -> str:
    def _miss(v: dict[str, Any]) -> float | None:
        st = v.get("cache_state") if isinstance(v.get("cache_state"), dict) else {}
        m = st.get("miss_pct")
        return float(m) if isinstance(m, (int, float)) else None

    upstream = [v for v in pr_values
                if isinstance(v, dict) and not v.get("fork") and _miss(v) is not None]
    if len(upstream) < 2:
        return "insufficient"

    def _is_cold(v: dict[str, Any]) -> bool:
        st = v.get("cache_state") if isinstance(v.get("cache_state"), dict) else {}
        return bool(st.get("remote_off")) or bool(st.get("cold")) \
            or (_miss(v) or 0.0) >= cold_pct

    if all(_is_cold(v) for v in upstream):
        return "cold"
    med = statistics.median([_miss(v) for v in upstream])
    if med >= floor_pct:
        return "churn"
    prevalence = tail.get("prevalence_max") if isinstance(tail, dict) else None
    if isinstance(prevalence, (int, float)) and prevalence >= tail_min_frac:
        return "miss-tail"
    return "mostly-warm"


def _cache_distribution(
    bp: Any, client: "GhClient", repo: str, fix_key: str, mag: dict[str, Any],
    qual: list[tuple[float, dict[str, Any]]], pole: dict[str, Any],
    events_jobs_by_wf: dict[str, dict[str, list]], state_fn: Any,
) -> dict[str, Any]:
    floor_pct = _CACHE_FLOOR_BY_FIX_KEY.get(fix_key, bp._PARTIAL_MISS_FLOOR_PCT)

    def _miss(v: dict[str, Any]) -> float | None:
        st = v.get("cache_state") if isinstance(v.get("cache_state"), dict) else {}
        m = st.get("miss_pct")
        return float(m) if isinstance(m, (int, float)) else None

    pr_values = [v for v in (mag.get("values") or []) if isinstance(v, dict)]
    up_vals = [_miss(v) for v in pr_values if not v.get("fork") and _miss(v) is not None]
    fork_n = sum(1 for v in pr_values if v.get("fork"))
    no_summary_n = sum(1 for v in pr_values if not v.get("fork") and _miss(v) is None)
    pr = {
        "values": pr_values,
        "n": len(pr_values),
        "fork_n": fork_n,
        "upstream_n": len(up_vals),
        "no_summary_n": no_summary_n,
        "upstream_median": round(statistics.median(up_vals), 2) if up_vals else None,
        "upstream_range": [round(min(up_vals), 2), round(max(up_vals), 2)] if up_vals else None,
    }

    qual_nonfork = [(d, j) for d, j in qual if not _job_is_fork(j, repo)]
    missheavy_durs = [v.get("duration_s") for v in pr_values
                      if not v.get("fork") and _miss(v) is not None
                      and _miss(v) >= floor_pct
                      and isinstance(v.get("duration_s"), (int, float))]
    if missheavy_durs and qual_nonfork:
        threshold = min(missheavy_durs)
        prevalence = sum(1 for d, _ in qual_nonfork if d >= threshold) / len(qual_nonfork)
    else:
        threshold, prevalence = None, 0.0
    tail = {"threshold_dur_s": threshold,
            "prevalence_max": round(prevalence, 3),
            "qual_n": len(qual_nonfork)}

    job_name = str(pole.get("job") or "")
    wf = str(pole.get("workflow_file") or "")
    push_runs = _as_list_local((events_jobs_by_wf.get(wf) or {}).get("push"))
    push_vals: list[dict[str, Any]] = []
    push_fetched = 0    # SUCCESSFUL fetches (a failed fetch is NOT counted — see below)
    push_matched = 0    # push runs where the pole's job was present (a fetch was attempted)
    push_errors = 0     # attempted fetches that returned no log (API error / timeout)
    probe_jobs: list[dict[str, Any]] = []
    for run_jobs in push_runs:
        if len(probe_jobs) >= _CACHE_PUSH_PROBE_MAX:
            break
        job = next((j for j in run_jobs
                    if str(j.get("name", "")) == job_name and _job_has_log(j)
                    and (fix_key != "dependency-cache" or _dep_job_completed(j))), None)
        if job and job.get("id"):
            probe_jobs.append(job)
    _prefetch_text(client, [_job_log_endpoint(repo, j["id"]) for j in probe_jobs])
    for job in probe_jobs:
        push_matched += 1
        log = _fetch_job_log(client, repo, job)
        if not log:
            push_errors += 1
            continue
        push_fetched += 1
        st = state_fn(log)
        if st and isinstance(st.get("miss_pct"), (int, float)):
            push_vals.append({"run_url": str(job.get("html_url", "")).split("/job/")[0],
                              "value": round(float(st["miss_pct"]), 2)})
            if fix_key == "dependency-cache":
                push_vals[-1]["saved"] = st.get("saved")
    if not push_runs:
        push, push_reason = None, "no push runs sampled for this workflow"
    elif push_matched == 0:
        push, push_reason = None, "the pole's job did not run on any sampled push run"
    else:
        push = {"values": push_vals, "n": len(push_vals), "errors": push_errors,
                "median": round(statistics.median([v["value"] for v in push_vals]), 2)
                if push_vals else None}
        push_reason = (f"{push_errors} of {push_matched} push log fetch(es) failed"
                       if push_errors and not push_vals else None)

    verdict = _cache_verdict(pr_values, tail, floor_pct=floor_pct,
                             tail_min_frac=_CACHE_TAIL_MIN_FRAC,
                             cold_pct=_CACHE_COLD_MISS_PCT)
    result = {
        "fix_key": fix_key, "metric": "miss_pct", "floor_pct": floor_pct,
        "tail_min_frac": _CACHE_TAIL_MIN_FRAC,
        "pr": pr, "tail": tail, "push": push, "push_reason": push_reason,
        "verdict": verdict, "push_logs_fetched": push_fetched,
    }
    if fix_key == "dependency-cache":
        samples = [v for v in pr_values if not v.get("fork") and _miss(v) is not None]
        miss_share = (statistics.mean(_miss(v) for v in samples) / 100.0
                      if samples else 0.0)
        states = [_dep_push_run_state(run_jobs, job_name) for run_jobs in push_runs]
        ran_sample = (bool(push_vals) and not push_errors and len(push_vals) == push_matched
                      and all(v.get("saved") is False and v.get("value") == 100
                              for v in push_vals))
        never_ran = (bool(states) and push_matched == 0
                     and all(s == "absent" for s in states))
        no_push_save = ran_sample or never_ran
        result["push_unknown_runs"] = sum(1 for s in states if s == "unknown")
        result["confirmed"] = bool(pr["upstream_median"] is not None
                                   and pr["upstream_median"] >= floor_pct and no_push_save)
        result["recommendation"] = ("check this" if miss_share < _CACHE_TAIL_MIN_FRAC
                                    or not result["confirmed"] else "seed the default-branch cache")
        result["sizing"] = _dependency_cache_sizing(samples, miss_share)
    return result


def _dep_job_completed(job: dict[str, Any]) -> bool:
    return str(job.get("conclusion") or "").strip().lower() in ("success", "failure")


def _dep_push_run_state(run_jobs: list[dict[str, Any]], job_name: str) -> str:
    jobs = [j for j in (run_jobs or []) if isinstance(j, dict)]
    exact = [j for j in jobs if str(j.get("name", "")) == job_name]
    if exact:
        if any(_dep_job_completed(j) for j in exact):
            return "ran"
        if all(str(j.get("conclusion") or "").strip().lower() == "skipped" for j in exact):
            return "absent"
        return "unknown"
    similar = any(str(j.get("name", "")).startswith(job_name + " (")
                  or str(j.get("name", "")).endswith(" / " + job_name)
                  or str(j.get("name", "")).startswith(job_name + " / ")
                  for j in jobs)
    if similar or any(not str(j.get("conclusion") or "").strip() for j in jobs):
        return "unknown"
    return "absent"


def _dependency_cache_sizing(samples: list[dict[str, Any]], miss_share: float) -> dict[str, Any]:
    misses: dict[str, list[float]] = {}
    hits: dict[str, list[float]] = {}
    for sample in samples:
        state = sample.get("cache_state") or {}
        if state.get("restore_count", 1) != 1:
            continue
        rate = state.get("miss_pct")
        target = misses if rate == 100 else hits if rate == 0 else None
        if target is not None:
            for name, seconds in (sample.get("install_steps") or {}).items():
                target.setdefault(name, []).append(seconds)
    if not misses:
        return {"credited": False, "reason": "no timed install on a cache miss"}
    name = max(misses, key=lambda n: statistics.median(misses[n]))
    miss_time = statistics.median(misses[name])
    result = {"step": name, "miss_time_s": miss_time, "miss_share": miss_share,
              "credited": False}
    if not hits.get(name):
        result["reason"] = "no hit sample for the same install step"
        return result
    hit_time = statistics.median(hits[name])
    result.update({"hit_time_s": hit_time, "credited": True,
                   "saving_s": max(0.0, miss_time - hit_time) * miss_share})
    return result


def _opt96_job_display_matches(display: str, job: str) -> bool:
    return job == display or job.startswith(display + " (")


def _opt96_pole_matches(finding: dict[str, Any], pole: dict[str, Any],
                        wf_docs: dict[str, Any] | None = None) -> bool:
    wf = str(pole.get("workflow_file") or "")
    job = str(pole.get("job") or "")
    if not wf or not job:
        return False
    ids = [str(j) for j in (finding.get("affected_jobs") or [])]
    if _wf_basename(wf) == _wf_basename(str(finding.get("workflow_file") or "")):
        if job in ids:
            return True
        doc = (wf_docs or {}).get(wf) if isinstance(wf_docs, dict) else None
        jobs = doc.get("jobs") if isinstance(doc, dict) else None
        hit = _opt83_match_yaml_job(jobs, job) if isinstance(jobs, dict) else None
        if hit is not None and hit[0] in ids:
            return True
    parts = [p.strip() for p in job.split(" / ")]
    for caller in finding.get("callers") or []:
        if not isinstance(caller, dict) or len(parts) < 2:
            continue
        if _wf_basename(wf) != _wf_basename(str(caller.get("workflow_file") or "")):
            continue
        chain = [str(j) for j in caller.get("jobs") or []]
        if not chain:
            continue
        doc = (wf_docs or {}).get(wf) if isinstance(wf_docs, dict) else None
        jobs = doc.get("jobs") if isinstance(doc, dict) else None
        head = parts[0]
        hit = _opt83_match_yaml_job(jobs, head) if isinstance(jobs, dict) else None
        if head != chain[0] and (hit is None or hit[0] != chain[0]):
            continue
        callee = str(caller.get("callee_name") or "")
        if parts[-1] in ids or (callee and _opt96_job_display_matches(callee, parts[-1])):
            return True
    return False


_OPT96_SEED_TRIGGERS = frozenset({"push", "schedule", "workflow_run", "repository_dispatch"})


def _opt96_workflow_triggers(doc: Any) -> set[str] | None:
    if not isinstance(doc, dict):
        return None
    on = doc.get("on", doc.get(True))
    if isinstance(on, str):
        return {on}
    if isinstance(on, list):
        return {str(x) for x in on}
    if isinstance(on, dict):
        return {str(k) for k in on}
    return None


def _opt96_check_default_branch(findings_doc: dict[str, Any], gh_default: str | None) -> None:
    stamp = findings_doc.get("opt96_default_branch")
    if not gh_default or not isinstance(stamp, dict):
        return
    used = stamp.get("name")
    if used == gh_default or (not used and gh_default in ("main", "master")):
        return
    scanned = f"`{used}`" if used else "main/master (assumed)"
    note = f"the scan read default branch {scanned}, but GitHub reports `{gh_default}`"
    held = findings_doc.setdefault("opt96_unresolved", [])
    for f in findings_doc.get("findings") or []:
        if f.get("pattern") != "OPT96":
            continue
        f["opt96_branch_mismatch"] = note
        jobs = f.get("affected_jobs") or [None]
        held.append({"workflow_file": f.get("workflow_file"), "job": jobs[0],
                     "family": f.get("match_text"),
                     "reason": f"{note}, so this finding is unconfirmed"})


def _opt96_unconfirmed_reason(candidates: list[dict[str, Any]]) -> str:
    if not candidates:
        return "no matching pole"
    probes = [str(p.get("opt96_probe") or "") for p in candidates]
    other = next((p for p in probes if p.startswith("other-leaf:")), None)
    if other:
        return f"another detector (`{other.split(':', 1)[1]}`) took precedence"
    if any(p == "no-restore-line" for p in probes):
        return "confirmation failed: the sampled log shows no cache restore"
    return "pole log not fetched"


def _ground_opt96(findings: list[dict[str, Any]], poles: list[dict[str, Any]],
                  wf_docs: dict[str, Any] | None = None,
                  fetch_gaps: "set[str] | None" = None) -> None:
    for finding in findings:
        if finding.get("pattern") != "OPT96":
            continue
        finding.update({"sizing_basis": "measured", "wall_clock_p50_s": None,
                        "runner_min_saving": None, "tier": 2, "realization": "none"})
        candidates = [p for p in poles if _opt96_pole_matches(finding, p, wf_docs)]
        pole = next((p for p in candidates
                     if (p.get("cache_dist") or {}).get("fix_key") == "dependency-cache"), None)
        if pole is None:
            finding["size_note"] = (f"check this: {_opt96_unconfirmed_reason(candidates)}; "
                                    "savings uncredited")
            finding["runner_min_unsized_reason"] = (
                f"{_opt96_unconfirmed_reason(candidates)}, so the cache seeding "
                "saving is uncredited")
            continue
        cd = pole["cache_dist"]
        cd["static_confirmed"] = True
        finding["cache_dist"] = cd
        sizing = cd.get("sizing") or {}
        pr = cd.get("pr") or {}
        wf = str(pole.get("workflow_file") or "")
        triggers = _opt96_workflow_triggers((wf_docs or {}).get(wf))
        reason = None
        if cd.get("push_reason") == "no push runs sampled for this workflow":
            pr_only = (triggers is not None and not (triggers & _OPT96_SEED_TRIGGERS)
                       and wf not in (fetch_gaps or set()))
            if (pr_only and pr.get("upstream_n", 0) >= 2
                    and (pr.get("upstream_median") or 0) >= _DEPENDENCY_CACHE_FLOOR_PCT):
                cd["confirmed"] = True
                cd["recommendation"] = "seed the default-branch cache"
            elif not pr_only:
                reason = "push probe unavailable"
        elif not cd.get("confirmed") and (
                (cd.get("push") is None and cd.get("push_reason")
                 and "fetch" in str(cd.get("push_reason")))
                or cd.get("push_unknown_runs")):
            reason = "push probe unavailable"
        if finding.get("opt96_branch_mismatch"):
            reason = finding["opt96_branch_mismatch"]
            cd["confirmed"] = False
            cd["recommendation"] = "check this"
        if not cd.get("confirmed"):
            cd["recommendation"] = "check this"
            reason = reason or "confirmation failed"
        note = cd.get("recommendation", "check this")
        if reason:
            note += f": {reason}"
        if sizing.get("step"):
            note += f"; `{sizing['step']}` takes {sizing['miss_time_s']:g}s on a cache miss"
        finding["size_note"] = note
        if not cd.get("confirmed") or not sizing.get("credited"):
            finding["size_note"] += "; savings uncredited"
            continue
        finding.update({"wall_clock_p50_s": sizing["saving_s"],
                        "tier": 1, "realization": "direct"})


def _as_list_local(v: object) -> list:
    return v if isinstance(v, list) else []


def _as_dict_local(v: object) -> dict:
    return v if isinstance(v, dict) else {}


_NOOP_FLOOR_S = 30.0


def _cache_path_sample(client, repo: str, jobs: list, facts: list,
                       known: dict | None = None) -> dict:
    import blocking_path as bp
    state = [{"evidence": [], "runs": 0, "valid": True} for _ in facts]
    for job in jobs:
        if job.get("conclusion") != "success":
            continue
        live = [i for i, s in enumerate(state) if s["valid"]]
        if not live:
            break
        if not isinstance(job.get("steps"), list) or not job["steps"]:
            for i in live:
                state[i]["valid"] = False
            break
        reached = {}
        for i in live:
            matches = [step for step in job["steps"]
                       if isinstance(step, dict)
                       and step.get("name") == "Post " + facts[i]["step"]
                       and step.get("conclusion") != "skipped"]
            if len(matches) > 1:
                state[i]["valid"] = False
            elif matches:
                reached[i] = matches[0]
        if not reached:
            continue
        text = (known or {}).get(job.get("id"))
        if text is None:
            text = _fetch_job_log(client, repo, job)
        hits = bp._cache_path_warnings(text or "", reached)
        for i in reached:
            state[i]["runs"] += 1
            if i in hits:
                state[i]["evidence"].append(hits[i])
            else:
                state[i]["valid"] = False
    return {"admitted": [dict(fact, runs=s["runs"], evidence=s["evidence"])
                         for fact, s in zip(facts, state) if s["valid"] and s["runs"]]}


_GO_CACHE_RESTORE_RE = _re.compile(
    r"^Cache restored from key:\s*(?P<key>[A-Za-z0-9_.+=/:,@-]{1,512})\s*$",
    _re.IGNORECASE)
_GO_STEP_HEADER_RE = _re.compile(r"^##\[group\]Run\s+(?P<head>.+)$")
_GO_BUILD_CACHE_NAME_RE = _re.compile(r"GOCACHE|go-build", _re.IGNORECASE)
_GO_CACHE_TOUCH_RE = _re.compile(r"(?:^|[\s;&|(])touch\b")
_OPT112_FRESH_ARCHIVE_DAYS = 5.0
_OPT112_TRIM_CUTOFF_DAYS = 5.0 + 1.0 / 24.0
_OPT112_MIN_SLOWDOWN_S = 30.0
_OPT112_MIN_RUNS_PER_WINDOW = 2
_OPT112_MAX_FRESH_LOGS = 4
_OPT112_MAX_OLD_LOGS = 4


def _step_with_inputs(lines: list[str]) -> list[str]:
    out: list[str] = []
    inside = False
    for line in lines:
        bare = line.strip()
        if bare == "with:":
            inside = True
            continue
        if bare == "env:" or bare.startswith("##[endgroup]"):
            if inside:
                break
            continue
        if inside:
            out.append(line)
    return out


def _go_cache_restore_fact(log: str) -> dict[str, Any] | None:
    records, untimestamped, total = _opt80_log_records(log)
    if not records or (total and untimestamped / total > _OPT80_MAX_UNTIMESTAMPED_FRACTION):
        return None
    steps: list[tuple[str, list[str]]] = []
    keys: list[tuple[int, str]] = []
    for _stamp, text in records:
        header = _GO_STEP_HEADER_RE.match(text)
        if header:
            steps.append((header.group("head").strip(), [text]))
            continue
        if steps:
            steps[-1][1].append(text)
        match = _GO_CACHE_RESTORE_RE.match(text)
        if not match or not steps:
            continue
        key = match.group("key")
        head, lines = steps[-1]
        go_restore = (key.lower().startswith("setup-go-")
                      or ("actions/cache" in head.lower()
                          and any(_GO_BUILD_CACHE_NAME_RE.search(line)
                                  for line in _step_with_inputs(lines))))
        if go_restore:
            keys.append((len(steps) - 1, key))
    if not keys or len({key for _i, key in keys}) != 1:
        return None
    first_step = keys[0][0]
    retained = any(
        any(_GO_CACHE_TOUCH_RE.search(line) for line in lines)
        and any(_GO_BUILD_CACHE_NAME_RE.search(line) for line in lines)
        for _head, lines in steps[first_step + 1:])
    return {"cache_key": keys[0][1], "retained": retained}


def _go_cache_archive_created(
    client: "GhClient", repo: str, key: str,
) -> _dt.datetime | None:
    if not key:
        return None
    payload = client.json(
        f"repos/{repo}/actions/caches?key={quote(key, safe='')}&per_page=10",
        allow_missing=True,
    )
    rows = payload.get("actions_caches") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return None
    exact = [row for row in rows if isinstance(row, dict)
             and str(row.get("key") or "") == key]
    if len(exact) != 1:
        return None
    created = _parse_dt(str(exact[0].get("created_at") or ""))
    if created is not None and created.tzinfo is None:
        created = created.replace(tzinfo=_dt.timezone.utc)
    return created


def _go_cache_trim_fact(
    client: "GhClient", repo: str, log: str, repr_job: dict[str, Any],
    qual: list[tuple[float, dict[str, Any]]],
) -> dict[str, Any] | None:
    restore = _go_cache_restore_fact(log)
    if restore is None or restore["retained"]:
        return None
    key = str(restore["cache_key"])
    created = _go_cache_archive_created(client, repo, key)
    if created is None:
        return None

    def _age_days(job: dict[str, Any]) -> float | None:
        started = _parse_dt(str(job.get("started_at") or ""))
        if started is None:
            return None
        if started.tzinfo is None:
            started = started.replace(tzinfo=_dt.timezone.utc)
        return (started - created).total_seconds() / 86400.0

    fresh_pool: list[tuple[float, float, dict[str, Any]]] = []
    old_pool: list[tuple[float, float, dict[str, Any]]] = []
    for duration, job in qual:
        if job.get("conclusion") != "success" or not duration:
            continue
        age = _age_days(job)
        if age is None or age < 0:
            continue
        if age < _OPT112_FRESH_ARCHIVE_DAYS:
            fresh_pool.append((age, float(duration), job))
        elif age >= _OPT112_TRIM_CUTOFF_DAYS:
            old_pool.append((age, float(duration), job))
    if (len(fresh_pool) < _OPT112_MIN_RUNS_PER_WINDOW
            or len(old_pool) < _OPT112_MIN_RUNS_PER_WINDOW):
        return None
    fresh_pool.sort(key=lambda row: row[0])
    old_pool.sort(key=lambda row: (row[2].get("id") != repr_job.get("id"), row[0]))
    known = {repr_job.get("id"): log}

    def _confirmed(pool, limit):
        out = []
        for age, duration, job in pool[:limit]:
            text = known.get(job.get("id"))
            if text is None:
                text = _fetch_job_log(client, repo, job)
            fact = _go_cache_restore_fact(text or "")
            if (fact is None or fact["retained"]
                    or fact["cache_key"] != key):
                continue
            out.append((age, duration, str(job.get("html_url") or "")))
        return out

    fresh = _confirmed(fresh_pool, _OPT112_MAX_FRESH_LOGS)
    if len(fresh) < _OPT112_MIN_RUNS_PER_WINDOW:
        return None
    old = _confirmed(old_pool, _OPT112_MAX_OLD_LOGS)
    if len(old) < _OPT112_MIN_RUNS_PER_WINDOW:
        return None
    fresh_median = statistics.median(row[1] for row in fresh)
    old_median = statistics.median(row[1] for row in old)
    slowdown = old_median - fresh_median
    if (slowdown < _OPT112_MIN_SLOWDOWN_S
            or min(row[1] for row in old) <= fresh_median):
        return None
    return {
        "cache_key": key,
        "archive_created_at": created.isoformat().replace("+00:00", "Z"),
        "fresh_runs": [{"age_days": round(a, 1), "duration_s": round(d, 1), "url": u}
                       for a, d, u in fresh],
        "old_runs": [{"age_days": round(a, 1), "duration_s": round(d, 1), "url": u}
                     for a, d, u in old],
        "fresh_median_s": round(fresh_median, 1),
        "old_median_s": round(old_median, 1),
        "slowdown_s": round(slowdown, 1),
    }


def _persist_pole_logs(
    client: "GhClient", repo: str, poles: list[dict[str, Any]],
    jobs_per_run_by_wf: dict[str, list], data_dir: "Path", mag_runs: int = 3,
    events_jobs_by_wf: dict[str, dict[str, list]] | None = None,
    iso: dict[str, Any] | None = None,
    opt96_findings: list[dict[str, Any]] | None = None,
    wf_docs: dict[str, Any] | None = None,
    cache_effective_paths: dict | None = None,
) -> list[dict[str, Any]]:
    import blocking_path as bp  # same-skill module; leaf detectors live there
    data_dir.mkdir(parents=True, exist_ok=True)
    manifest: list[dict[str, Any]] = []

    def _f(x: Any) -> float | None:
        try:
            return float(x)
        except (TypeError, ValueError):
            return None

    def _select_drills() -> list[tuple[dict[str, Any], str, str,
                                       list[tuple[float, dict[str, Any]]],
                                       float, dict[str, Any], Any]]:
        out = []
        seen: set[Any] = set()
        logged_matrix: list[tuple[str, str]] = []  # one (check, wf) rep per matrix
        for p in poles:
            if p.get("non_pr_step_drill"):
                continue  # descriptive steps only, outside PR log detections and sizing
            wf = p.get("workflow_file")
            job = p.get("job")
            if not wf or not job:
                continue
            check = str(p.get("check", ""))
            if any(bp._same_matrix(check, c, str(wf), cwf) for c, cwf in logged_matrix):
                continue
            if len(logged_matrix) >= _DRILL_DISTINCT_MATRICES:
                break
            logged_matrix.append((check, str(wf)))
            durs = sorted(
                ((_job_duration_s(j) or 0.0, j) for run in jobs_per_run_by_wf.get(wf, [])
                 for j in run if str(j.get("name", "")) == job and _job_duration_s(j)),
                key=lambda dj: dj[0])
            if not durs:
                continue
            slow = _f((p.get("bimodal") or {}).get("high_p50_s"))
            stamped = slow or _f(p.get("job_p50_s")) or _f(p.get("p50_s"))
            headline_runner = p.get("headline_runner")
            pool = durs
            if headline_runner:
                scoped = [dj for dj in durs if _job_runner_label(dj[1]) == headline_runner]
                if scoped:
                    pool = scoped
                else:
                    logger.debug(
                        "drill: no sampled run of %s in %s carries the headline runner "
                        "label %r — drilling the unfiltered pool", job, wf, headline_runner)
            else:
                logger.debug("drill: no headline runner recorded for %s in %s — "
                             "drilling the unfiltered pool", job, wf)
            med = statistics.median([d for d, _ in pool])
            floor = max(0.5 * med, _NOOP_FLOOR_S)
            if stamped:
                floor = max(min(floor, stamped), _NOOP_FLOOR_S)
            qual = [dj for dj in pool if dj[0] >= floor] or pool
            target = stamped or qual[len(qual) // 2][0]
            repr_dur, repr_job = min(qual, key=lambda dj: abs(dj[0] - target))
            jid = repr_job.get("id")
            if not jid or jid in seen:
                continue
            seen.add(jid)
            out.append((p, str(wf), str(job), qual, repr_dur, repr_job, jid))
        return out

    drills = _select_drills()
    _prefetch_text(client, [_job_log_endpoint(repo, jid)
                            for *_r, repr_job, jid in drills if _job_has_log(repr_job)])

    captured_stage_logs: dict[Any, str | None] = {}
    for p, wf, job, qual, repr_dur, repr_job, jid in drills:
        log = _fetch_job_log(client, repo, repr_job)
        _opt96_named = any(_opt96_pole_matches(f, p, wf_docs) for f in (opt96_findings or [])
                           if f.get("pattern") == "OPT96")
        if _opt96_named and not log:
            p["opt96_probe"] = "log-not-fetched"
        if not log:
            logger.warning("no log captured for pole job %r (id=%s) - fetch returned "
                           "empty; this pole will render without a drill-down", job, jid)
            continue
        leaf0 = bp._parse_log(
            log, iso, job_duration_s=repr_dur,
            dominant_category=str(p.get("dominant_category") or ""),
        ) or {}
        replay = bp._test_result_replay_share(log)
        if (not leaf0 and isinstance(replay, dict)
                and replay.get("replayed") is True):
            p["replayed_test_results"] = {
                "cached_lines": replay["cached_lines"],
                "test_result_lines": replay["test_result_lines"],
                "share": round(float(replay["share"]), 4),
                "excluded_fetched_runs": 1,
            }
            continue
        safe = _re.sub(r"[^A-Za-z0-9._-]+", "-", str(job))[:60].strip("-") or "job"
        fn = f"{safe}-{jid}.log"
        try:
            (data_dir / fn).write_text(log, encoding="utf-8")
        except OSError as e:
            logger.warning("could not save pole log %s: %s", fn, e)
            continue
        steps_fn: str | None = None
        timeline = _step_timeline(repr_job, job, round(repr_dur, 1))
        predecessors = (p.get("start_delay") or {}).get("predecessors") or []
        if predecessors and not bp._catalog_leaf(leaf0):
            jobs_by_id = {row.get("id"): row for run in jobs_per_run_by_wf.get(wf, [])
                          for row in run}
            upstream = []
            for stage in predecessors:
                stage_id = stage["job_id"]
                if stage_id and stage_id not in captured_stage_logs:
                    captured_stage_logs[stage_id] = None
                    raw = _fetch_job_log(client, repo, jobs_by_id.get(stage_id))
                    if raw:
                        stage_name = f"predecessor-{stage_id}.log"
                        try:
                            (data_dir / stage_name).write_text(raw, encoding="utf-8")
                            captured_stage_logs[stage_id] = stage_name
                        except OSError as exc:
                            logger.warning("could not save predecessor log %s: %s",
                                           stage_name, exc)
                upstream.append({**stage, "file": captured_stage_logs.get(stage_id)})
            timeline["predecessors"] = upstream
        if timeline["steps"] or timeline.get("predecessors"):
            steps_fn = f"{safe}-{jid}.steps.json"
            try:
                (data_dir / steps_fn).write_text(
                    json.dumps(timeline, indent=2), encoding="utf-8")
            except OSError as e:
                logger.warning("could not save pole step timeline %s: %s", steps_fn, e)
                steps_fn = None
        facts = ((cache_effective_paths or {}).get(wf) or {}).get(job, [])
        if facts and (bp._CACHE_PATH_WARNING in log or repr_job.get("conclusion") != "success"):
            all_jobs = [j for run in jobs_per_run_by_wf.get(wf, []) for j in run
                        if str(j.get("name", "")) == job]
            p["cache_path_sample"] = _cache_path_sample(client, repo, all_jobs, facts,
                                                        known={repr_job.get("id"): log})
        _cache_fk = leaf0.get("fix_key") if leaf0.get("fix_key") in _CACHE_LEAF_KEYS else None
        _dep_unclaimed = _cache_fk == "dependency-cache" and not _opt96_named
        if _dep_unclaimed:
            _cache_fk = None
        if _opt96_named and leaf0.get("fix_key") != "dependency-cache":
            p["opt96_probe"] = (f"other-leaf:{leaf0['fix_key']}" if leaf0.get("fix_key")
                                else "no-restore-line")
        _state_fn = (lambda lg, _fk=_cache_fk: bp._cache_state_of_log(lg, _fk)) if _cache_fk else None
        mag_fn: str | None = None
        mag = (None if _dep_unclaimed else
               _magnitude_sample(bp, client, repo, qual, repr_job, log, mag_runs,
                                 state_fn=_state_fn, iso=iso))
        if _cache_fk and mag:
            p["cache_dist"] = _cache_distribution(
                bp, client, repo, _cache_fk, mag, qual, p,
                events_jobs_by_wf or {}, _state_fn)
        if _cache_fk == "dependency-cache":
            mag = None
        if not mag:
            mag = _dominant_step_sample(timeline, qual, repr_job)
        if mag:
            mag_fn = f"{safe}-{jid}.mag.json"
            try:
                (data_dir / mag_fn).write_text(
                    json.dumps(mag, indent=2), encoding="utf-8")
            except OSError as e:
                logger.warning("could not save pole magnitude sample %s: %s", mag_fn, e)
                mag_fn = None
        opt13_fact = _opt13_build_in_quality_log(log)
        runtime_ts_loader = (leaf0 if leaf0.get("fix_key") == "runtime-ts-transpilation"
                             else None)
        go_fixed_wait = _opt19_go_wait_fact(log, repr_dur)
        go_slow_tests = _go_slow_test_results(log)
        go_cache_trim = _go_cache_trim_fact(client, repo, log, repr_job, qual)
        manifest.append({
            "job": job, "check": p.get("check"), "job_id": jid, "file": fn,
            "leaf_fix_key": leaf0.get("fix_key"),
            "steps_file": steps_fn, "mag_file": mag_fn,
            "html_url": repr_job.get("html_url", ""), "workflow_file": wf,
            "duration_s": round(repr_dur, 1), "selected": "nearest-p50",
            "sample": [{"html_url": j.get("html_url", ""), "duration_s": round(d, 1)}
                       for d, j in qual],
            **({"opt13_build_in_script": opt13_fact} if opt13_fact else {}),
            **({"runtime_ts_loader": runtime_ts_loader}
               if runtime_ts_loader else {}),
            **({"go_fixed_wait": go_fixed_wait} if go_fixed_wait else {}),
            **({"go_slow_tests": go_slow_tests} if go_slow_tests else {}),
            **({"go_cache_trim": go_cache_trim} if go_cache_trim else {}),
        })
        logger.debug("saved pole log for %s -> %s (closest to P50 of %d qualifying "
                     "runs)", job, fn, len(qual))
    return manifest


_OPT17_HEALTH_INTERVAL_TOLERANCE_S = 1
_OPT17_EXAMPLE_HEALTH_INTERVAL_S = 1
_OPT17_STEP_TIMESTAMP_PRECISION_S = 1


def _opt17_readiness_wait(log: str, service: str, start: _dt.datetime,
                          finish: _dt.datetime) -> float | None:
    opener = "##[group]Waiting for all services to be ready"
    if opener not in log:
        return None
    finish = finish + _dt.timedelta(seconds=_OPT17_STEP_TIMESTAMP_PRECISION_S)
    records, _, _ = _opt80_log_records(log)
    groups = [i for i, (when, line) in enumerate(records)
              if start <= when <= finish and line == opener]
    if len(groups) != 1:
        return None
    waiting = None
    healthy = None
    wait_line = _re.compile(_re.escape(service) +
                            r" service is starting, waiting [1-9][0-9]* seconds before checking again\.")
    for when, line in records[groups[0] + 1:]:
        if when > finish or line.startswith("##[group]"):
            return None
        if line == "##[endgroup]":
            if waiting is not None and healthy is not None and waiting < healthy <= when:
                return (healthy - waiting).total_seconds()
            return None
        if wait_line.fullmatch(line) and start <= when and healthy is None:
            waiting = when if waiting is None else waiting
        elif line == f"{service} service is healthy." and healthy is None:
            healthy = when
        else:
            return None
    return None


def _ground_opt17_health_intervals(
    findings: list[dict[str, Any]], pole_logs: list[dict[str, Any]], data_dir: Path,
    workflows: dict[str, Any], jobs_by_workflow: dict[str, list], required: frozenset[str],
) -> None:
    health_findings = [f for f in findings
                       if (f.get("opt17_health_interval") or {}).get("source") == "actions"]
    if not health_findings:
        return
    for entry in pole_logs:
        workflow, job_name = entry.get("workflow_file"), entry.get("job")
        jobs = (workflows.get(workflow) or {}).get("jobs")
        yaml_job = _opt83_match_yaml_job(jobs, str(job_name)) if isinstance(jobs, dict) else None
        services = yaml_job[1].get("services") if yaml_job is not None else None
        if not isinstance(services, dict) or len(services) != 1:
            continue
        matching = [f for f in health_findings if f["workflow_file"] == workflow
                    and f["affected_jobs"] == [yaml_job[0]]]
        if len(matching) != 1 or not entry.get("file"):
            continue
        sampled_job = next((job for run in jobs_by_workflow.get(workflow, []) for job in run
                            if job.get("id") == entry.get("job_id")), None)
        if sampled_job is None or sampled_job.get("conclusion") != "success":
            continue
        init_steps = [step for step in sampled_job.get("steps") or []
                      if step.get("name") == "Initialize containers"
                      and step.get("conclusion") == "success"]
        if len(init_steps) != 1 or (span := _step_span(init_steps[0], sampled_job)) is None:
            continue
        try:
            log = (data_dir / entry["file"]).read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        finding = matching[0]
        fact = finding["opt17_health_interval"]
        observed = _opt17_readiness_wait(log, fact["service"], *span)
        interval = fact["interval_s"]
        if observed is None:
            continue
        multiple = max(1, round(observed / interval))
        if abs(observed - multiple * interval) > _OPT17_HEALTH_INTERVAL_TOLERANCE_S:
            continue
        fact["observed_wait_s"] = round(observed, 2)
        finding["evidence"] += (
            f" In the captured run, Initialize containers spent {observed:.2f}s "
            "waiting for the service to report healthy.")
        if entry.get("check") in required:
            ceiling = round(min(observed, interval) - _OPT17_EXAMPLE_HEALTH_INTERVAL_S, 2)
            fact["example_ceiling_s"] = ceiling
            finding["evidence"] += (
                f" A {_OPT17_EXAMPLE_HEALTH_INTERVAL_S:g}s interval could remove up to "
                f"{ceiling:g}s of one polling window if the same probe succeeds earlier. "
                "A paired benchmark is needed.")


def _detect_opt13_build_in_scripts(
    pole_logs: list[dict[str, Any]], volume_by_workflow: dict[str, int | None],
    start_idx: int, workflow_docs: dict[str, Any], root: "Path | None",
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    idx = start_idx
    source_guard: dict[str, Any] | None = None
    for entry in pole_logs:
        fact = entry.get("opt13_build_in_script")
        if not isinstance(fact, dict):
            continue
        seconds = fact.get("build_s")
        if not isinstance(seconds, (int, float)) or seconds <= 0:
            continue
        wf = str(entry.get("workflow_file") or "")
        job = str(entry.get("job") or "")
        validation_job = _opt13_validation_build_job(workflow_docs, wf, job)
        if validation_job is None:
            continue
        if source_guard is None:
            source_guard = _opt13_source_output_guard(root)
        if not source_guard.get("safe"):
            continue
        entry["opt13_validation_build"] = validation_job
        entry["opt13_source_guard"] = source_guard
        command = str(fact.get("build_command") or "build")
        runs = volume_by_workflow.get(wf)
        runner_min = (round(float(seconds) * runs / 60.0, 1)
                      if isinstance(runs, int) and runs > 0 else None)
        url = str(entry.get("html_url") or "")
        shown = _link(float(seconds), url)
        runner_effect = (
            f"runner-minute saving: at most {runner_min:.1f}/month (measured build "
            "ceiling); exact saving not sized until the runtime-only replacement is "
            "benchmarked"
            if runner_min is not None else
            "runner-minute saving not sized because replacement cost and monthly run volume are unavailable")
        evidence = (
            f"The representative `{job}` log runs `{command}` inside its quality "
            f"script; the build itself takes {shown}. A separate "
            f"`{validation_job['job']}` job retains the full validation build, and "
            f"{source_guard['source_files_checked']} source file(s) passed the compiled-output backstop."
        )
        measured = _measured_evidence(
            ["Job", "Build command", "Measured build", "Representative run"],
            [[f"`{job}`", f"`{command}`", f"{float(seconds):.1f}s",
              f"[job log]({url})" if url else "captured job log"]],
            f"The quality script spends {float(seconds):.1f}s in build work.",
            "The measured build interval is a ceiling only; benchmark the runtime-only replacement before crediting a saving.",
        )
        idx += 1
        finding = _new_finding(
            "OPT13", "MEDIUM", "Build Step in Jobs That Don't Need It",
            wf, job, evidence,
            "Add a runtime-only build target for this quality job first; keep the full build "
            "once in the artifacts/validation job, then compare the same workload before and after.",
            "opt13--build-step-in-jobs-that-dont-need-it", idx,
            wc_p50=None, rm=None,
            size_note=(f"measured build ceiling {float(seconds):.1f}s; {runner_effect}"),
            realization="none", measured_evidence=measured,
        )
        finding["sizing_basis"] = "measured"
        finding["opt13_wall_clock_ceiling_s"] = float(seconds)
        finding["opt13_runner_min_ceiling"] = runner_min
        finding["opt13_validation_build"] = validation_job
        finding["opt13_source_guard"] = source_guard
        if isinstance(runs, int):
            finding["workflow_runs_30d"] = runs
        out.append(finding)
    return out


_OPT106_MIN_PROFILE_S = 30.0
_OPT106_MIN_JOB_SHARE = 0.2


def _detect_runtime_ts_transpilation(
    pole_logs: list[dict[str, Any]], volume_by_workflow: dict[str, int | None],
    start_idx: int,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    idx = start_idx
    for entry in pole_logs:
        fact = entry.get("runtime_ts_loader")
        if not isinstance(fact, dict):
            continue
        seconds = fact.get("profile_s")
        job_seconds = entry.get("duration_s")
        if (not isinstance(seconds, (int, float))
                or not isinstance(job_seconds, (int, float))
                or seconds < _OPT106_MIN_PROFILE_S or job_seconds <= 0
                or seconds > job_seconds
                or seconds / job_seconds < _OPT106_MIN_JOB_SHARE):
            continue
        workflow = str(entry.get("workflow_file") or "")
        job = str(entry.get("job") or "")
        runs = volume_by_workflow.get(workflow)
        runner_min = (round(float(seconds) * runs / 60.0, 1)
                      if isinstance(runs, int) and runs > 0 else None)
        url = str(entry.get("html_url") or "")
        if runner_min is not None:
            runner_effect = (
                f"runner-minute saving: at most {runner_min:.1f}/month (profiled "
                f"loader ceiling from 1 representative run x {runs} workflow runs "
                "in 30 days); confirm the realized saving after the replacement")
        elif isinstance(runs, int) and not isinstance(runs, bool) and runs <= 0:
            runner_effect = ("runner-minute saving: unsized (the 30-day volume "
                             "window holds no runs of this workflow)")
        else:
            runner_effect = ("runner-minute saving: unsized (30-day run volume for "
                             "this workflow is unavailable)")
        evidence = (
            f"The representative `{job}` log profiles {float(seconds):.1f}s of runtime "
            f"TypeScript loader self time inside a {float(job_seconds):.1f}s long-pole job."
        )
        measured = _measured_evidence(
            ["Job", "Loader self time", "Job wall", "Representative run"],
            [[f"`{job}`", f"{float(seconds):.1f}s", f"{float(job_seconds):.1f}s",
              f"[job log]({url})" if url else "captured job log"]],
            (f"A profiler attributes {float(seconds):.1f}s "
             f"({100.0 * float(seconds) / float(job_seconds):.1f}% of the job) "
             "to runtime TypeScript loading."),
            "The loader self time is a ceiling; re-profile after the guarded replacement.",
        )
        idx += 1
        finding = _new_finding(
            "OPT106", "HIGH", "Runtime TypeScript Transpilation on the Long Pole",
            workflow, job, evidence,
            "Precompile the exact TypeScript surfaces once (or preload a cached transform), "
            "then add a fallback guard that fails if any exercised path invokes the runtime loader.",
            "opt106--runtime-typescript-transpilation-on-the-long-pole", idx,
            wc_p50=float(seconds), rm=runner_min,
            size_note=(f"profiled loader ceiling {float(seconds):.1f}s; {runner_effect}"),
            realization="tail", measured_evidence=measured,
        )
        finding["sizing_basis"] = "measured"
        finding["runtime_loader_profile_s"] = float(seconds)
        finding["runtime_loader_job_s"] = float(job_seconds)
        finding["runtime_loader"] = str(fact.get("loader") or "runtime TypeScript loader")
        if isinstance(runs, int):
            finding["workflow_runs_30d"] = runs
        out.append(finding)
    return out


_OPT19_GO_MIN_INTERVALS = 2
_OPT19_GO_MIN_TEST_SHARE = 0.50
_OPT19_GO_MIN_JOB_SHARE = 0.20
_OPT19_GO_RACE_HELPER_MIN_SPAWNS = 3
_OPT19_GO_MAX_FILES = 400
_OPT19_GO_MAX_FILE_BYTES = 512_000
_OPT19_GO_WAIT_OUTPUT_RE = _re.compile(
    r"\b(?:wait(?:ing)?|poll(?:ing)?|retry(?:ing)?|grace|settling)\b",
    _re.IGNORECASE,
)
_OPT19_GO_RACE_RE = _re.compile(
    r"(?m)^(?=.*(?:\bgo\s+test\b|\bGOFLAGS\b)).*?(?:(?<=\s)|(?<=['\"=:]))"
    r"-race(?:=true)?(?=\s|$|['\"])")
_OPT19_GO_TEST_CMD_RE = _re.compile(r"\bgo\s+test\b[^\n]*")
_OPT19_GO_RUN_RE = _re.compile(r"^=== (?:RUN|CONT)\s+(?P<test>Test\w*)(?:/\S*)?\s*$")
_OPT19_GO_RESULT_RE = _re.compile(
    r"^(?P<indent>\s*)--- (?:PASS|FAIL):\s+(?P<test>Test\w*)(?P<sub>/\S+)?\s+"
    r"\((?P<seconds>\d+(?:\.\d+)?)s\)\s*$")
_OPT19_GO_PACKAGE_RE = _re.compile(
    r"^(?:ok|FAIL)\s+(?P<package>[A-Za-z0-9_.\-~/]+)\s+"
    r"(?:(?P<seconds>\d+(?:\.\d+)?)s|(?P<cached>\(cached\))|\[[^\]]*\])")
_OPT19_GO_UNITS = {"Nanosecond": 1e-9, "Microsecond": 1e-6, "Millisecond": 1e-3,
                   "Second": 1.0, "Minute": 60.0, "Hour": 3600.0}
_OPT19_GO_TEST_FUNC_RE = _re.compile(
    r"(?m)^func\s+(?P<test>Test\w*)\s*\(\s*[A-Za-z_]\w*\s+\*testing\.T\s*\)")
_OPT19_GO_FUNC_RE = _re.compile(r"(?m)^func\s+(?:\([^)]*\)\s*)?(?P<name>[A-Za-z_]\w*)\s*\(")
_OPT19_GO_REEXEC_RE = _re.compile(
    r"\bexec\.Command(?:Context)?\s*\(\s*(?:[A-Za-z_][\w.]*\s*,\s*)?"
    r"(?:os\.Args\s*\[\s*0\s*\]|testenv\.Executable\s*\(\s*\w+\s*\)|"
    r"(?P<var>[A-Za-z_]\w*)\s*[,)])")
_OPT19_GO_SYNC_RE = _re.compile(r"\.(?:Run|Output|CombinedOutput)\s*\(\s*\)")
_OPT19_GO_ASYNC_RE = _re.compile(r"\.(?:Start|Process)\b")


def _opt19_go_message_key(text: str) -> str:
    return _re.sub(r"\d+(?:\.\d+)?", "#", _re.sub(r"\s+", " ", text.strip()))


def _opt19_go_wait_fact(log: str, job_duration_s: float | None) -> dict[str, Any] | None:
    if not isinstance(job_duration_s, (int, float)) or job_duration_s <= 0:
        return None
    elapsed: dict[tuple[str, str], float] = {}
    packages: dict[str, float] = {}
    cached: set[str] = set()
    messages: dict[tuple[str, str, str], list[float]] = {}
    pending_elapsed: dict[str, float] = {}
    pending_messages: dict[tuple[str, str], list[float]] = {}
    current = ""
    commands: list[str] = []

    def flush(package: str) -> None:
        for test, seconds in pending_elapsed.items():
            elapsed[(package, test)] = max(seconds, elapsed.get((package, test), 0.0))
        for (test, message), stamps in pending_messages.items():
            messages.setdefault((package, test, message), []).extend(stamps)
        pending_elapsed.clear()
        pending_messages.clear()

    for raw in log.splitlines():
        if not raw.strip():
            continue
        parsed = _opt80_log_line(raw)
        stamp, text = (parsed[0].timestamp(), parsed[1]) if parsed else (None, raw.strip())
        start = text.find("{")
        if start >= 0 and '"Action"' in text:
            try:
                row = json.loads(text[start:])
            except (json.JSONDecodeError, TypeError):
                row = None
            if isinstance(row, dict):
                package = str(row.get("Package") or "")
                test = str(row.get("Test") or "")
                action = str(row.get("Action") or "")
                output = str(row.get("Output") or "").strip()
                value = row.get("Elapsed")
                if action in {"pass", "fail"} and isinstance(value, (int, float)) and value > 0:
                    if test and "/" not in test:
                        elapsed[(package, test)] = float(value)
                    elif not test and package:
                        packages[package] = float(value)
                if (action == "output" and test and "/" not in test
                        and _OPT19_GO_WAIT_OUTPUT_RE.search(output)
                        and not output.startswith(("=== ", "--- "))):
                    when = _parse_dt(row.get("Time"))
                    if when is not None:
                        messages.setdefault(
                            (package, test, _opt19_go_message_key(output)), []
                        ).append(when.timestamp())
                if action == "output" and not test and "(cached)" in output and package:
                    cached.add(package)
                continue
        if _OPT19_GO_TEST_CMD_RE.search(text):
            commands.append(_OPT19_GO_TEST_CMD_RE.search(text).group(0))
        run = _OPT19_GO_RUN_RE.match(text)
        if run:
            current = run.group("test")
            continue
        result = _OPT19_GO_RESULT_RE.match(text)
        if result:
            if not result.group("indent") and not result.group("sub"):
                test = result.group("test")
                pending_elapsed[test] = max(float(result.group("seconds")),
                                            pending_elapsed.get(test, 0.0))
            continue
        package_line = _OPT19_GO_PACKAGE_RE.match(text)
        if package_line:
            name = package_line.group("package")
            flush(name)
            if package_line.group("cached"):
                cached.add(name)
            elif package_line.group("seconds"):
                packages[name] = max(float(package_line.group("seconds")),
                                     packages.get(name, 0.0))
            current = ""
            continue
        if current and stamp is not None and _OPT19_GO_WAIT_OUTPUT_RE.search(text):
            pending_messages.setdefault(
                (current, _opt19_go_message_key(text)), []).append(stamp)
    flush("")
    for name in cached:
        packages.pop(name, None)
    elapsed = {key: value for key, value in elapsed.items() if key[0] not in cached}

    poll: dict[str, Any] | None = None
    for (package, test, message), stamps in messages.items():
        ordered = sorted(set(stamps))
        gaps = [later - earlier for earlier, later in zip(ordered, ordered[1:])
                if later > earlier]
        if len(gaps) < _OPT19_GO_MIN_INTERVALS:
            continue
        interval = statistics.median(gaps)
        if max(gaps) - min(gaps) > max(0.25, interval * 0.10):
            continue
        fixed_s = sum(gaps)
        test_s = elapsed.get((package, test))
        if (not isinstance(test_s, (int, float)) or fixed_s > test_s
                or fixed_s / test_s < _OPT19_GO_MIN_TEST_SHARE
                or fixed_s / float(job_duration_s) < _OPT19_GO_MIN_JOB_SHARE):
            continue
        candidate = {
            "kind": "poll-interval", "package": package, "test": test,
            "fixed_wait_s": round(fixed_s, 2),
            "interval_s": round(interval, 2), "wait_count": len(gaps),
            "test_elapsed_s": round(test_s, 2), "message": message,
        }
        if poll is None or candidate["fixed_wait_s"] > poll["fixed_wait_s"]:
            poll = candidate
    tests = [{"package": package, "test": test, "elapsed_s": round(seconds, 2)}
             for (package, test), seconds in sorted(elapsed.items())]
    package_rows = [{"package": name, "elapsed_s": round(seconds, 2)}
                    for name, seconds in sorted(packages.items())]
    if poll is None and not tests and not package_rows:
        return None
    return {
        "poll": poll, "tests": tests, "packages": package_rows,
        "race": bool(_OPT19_GO_RACE_RE.search(log)),
        "exit_sleep_off": bool(_re.search(r"\batexit_sleep_ms\s*=\s*0\b", log)),
        "filtered": any(_re.search(r"(?<!\S)-(?:test\.)?(?:run|skip)\b", cmd)
                        for cmd in commands),
        "command_seen": bool(commands),
    }


def _opt19_go_mask(text: str) -> str:
    out = list(text)
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if text.startswith("//", i):
            while i < n and text[i] != "\n":
                out[i] = " "
                i += 1
            continue
        if text.startswith("/*", i):
            end = text.find("*/", i + 2)
            end = n if end < 0 else end + 2
            for j in range(i, end):
                if text[j] != "\n":
                    out[j] = " "
            i = end
            continue
        if ch in "\"'`":
            j = i + 1
            while j < n and text[j] != ch:
                if ch != "`" and text[j] == "\\":
                    j += 1
                elif ch != "`" and text[j] == "\n":
                    break
                j += 1
            end = min(j + 1, n)
            for k in range(i, end):
                if text[k] != "\n":
                    out[k] = " "
            i = end
            continue
        i += 1
    return "".join(out)


def _opt19_go_block_end(masked: str, opening: int, pair: str = "{}") -> int | None:
    depth = 0
    for index in range(opening, len(masked)):
        if masked[index] == pair[0]:
            depth += 1
        elif masked[index] == pair[1]:
            depth -= 1
            if depth == 0:
                return index + 1
    return None


def _opt19_go_import_path(root: Path, directory: Path) -> str | None:
    current = directory
    while True:
        mod = current / "go.mod"
        try:
            if mod.is_file():
                found = _re.search(r'(?m)^\s*module\s+"?([^\s"]+)',
                                   mod.read_text(encoding="utf-8"))
                if not found:
                    return None
                rel = directory.relative_to(current).as_posix()
                return found.group(1) if rel == "." else f"{found.group(1)}/{rel}"
        except (OSError, UnicodeError, ValueError):
            return None
        if current == root or current.parent == current:
            return None
        current = current.parent


def _opt19_go_index(root: "Path | None") -> tuple[list[dict[str, Any]], bool]:
    if root is None:
        return [], False
    try:
        resolved = root.resolve()
        paths = sorted(p for p in root.rglob("*_test.go")
                       if not any(part in {"vendor", "testdata", "node_modules"}
                                  or part.startswith(".")
                                  for part in p.relative_to(root).parts[:-1]))
    except OSError:
        return [], False
    complete = len(paths) <= _OPT19_GO_MAX_FILES
    by_dir: dict[Path, list[Path]] = {}
    for path in paths[:_OPT19_GO_MAX_FILES]:
        by_dir.setdefault(path.parent, []).append(path)
    out: list[dict[str, Any]] = []
    for directory, files in sorted(by_dir.items()):
        tests: list[dict[str, Any]] = []
        consts: dict[str, str] = {}
        ok = True
        try:
            sources = sorted(directory.glob("*.go"))
        except OSError:
            complete = False
            continue
        for path in sources:
            try:
                if (path.is_symlink() or not path.resolve().is_relative_to(resolved)
                        or path.stat().st_size > _OPT19_GO_MAX_FILE_BYTES):
                    ok = False
                    continue
                raw = path.read_text(encoding="utf-8")
            except (OSError, UnicodeError, ValueError):
                ok = False
                continue
            masked = _opt19_go_mask(raw)
            for block in _re.finditer(r"(?m)^const\s*\(", masked):
                end = _opt19_go_block_end(masked, block.end() - 1, "()")
                body = masked[block.end():(end or block.end()) - 1]
                for line in body.splitlines():
                    found = _re.match(
                        r"^\s*([A-Za-z_]\w*)\s*(?:time\.Duration\s*)?=\s*(.+?)\s*$", line)
                    if found:
                        consts[found.group(1)] = found.group(2)
            for found in _re.finditer(
                    r"(?m)^const\s+([A-Za-z_]\w*)\s*(?:time\.Duration\s*)?=\s*(.+?)\s*$",
                    masked):
                consts[found.group(1)] = found.group(2)
            if path in files:
                tests.append({"path": path, "raw": raw, "masked": masked})
        if not ok:
            complete = False
        out.append({"dir": directory,
                    "rel": directory.relative_to(root).as_posix(),
                    "import_path": _opt19_go_import_path(root, directory),
                    "files": tests, "consts": consts, "complete": ok})
    return out, complete


def _opt19_go_duration_s(expr: str, consts: dict[str, str], depth: int = 0) -> float | None:
    text = _re.sub(r"\s+", "", expr)
    while text.startswith("(") and _opt19_go_block_end(text, 0, "()") == len(text):
        text = text[1:-1]
    unit = r"time\.(Nanosecond|Microsecond|Millisecond|Second|Minute|Hour)"
    number = r"(\d+(?:\.\d+)?)"
    for pattern, order in ((rf"{unit}", "u"), (rf"{number}\*{unit}", "nu"),
                           (rf"{unit}\*{number}", "un"),
                           (rf"time\.Duration\({number}\)\*{unit}", "nu")):
        found = _re.fullmatch(pattern, text)
        if found:
            groups = found.groups()
            if order == "u":
                return _OPT19_GO_UNITS[groups[0]]
            value, name = (groups[0], groups[1]) if order == "nu" else (groups[1], groups[0])
            return float(value) * _OPT19_GO_UNITS[name]
    if depth >= 3:
        return None
    found = _re.fullmatch(r"(?:(\d+(?:\.\d+)?)\*)?([A-Za-z_]\w*)(?:\*(\d+(?:\.\d+)?))?", text)
    if found and found.group(2) in consts and not (found.group(1) and found.group(3)):
        base = _opt19_go_duration_s(consts[found.group(2)], consts, depth + 1)
        if base is None:
            return None
        return base * float(found.group(1) or found.group(3) or 1)
    return None


def _opt19_go_fixed_sleeps(masked: str, opening: int, end: int,
                           consts: dict[str, str]) -> tuple[float, list[int]] | None:
    body = masked[opening:end]
    if (_re.search(r"\.Parallel\s*\(|\.Skip(?:f|Now)?\s*\(|\bsynctest\.|\breturn\b", body)):
        return None
    total = 0.0
    lines: list[int] = []
    stack: list[str] = []
    boundary = statement_start = opening + 1
    index = opening + 1
    wait_re = _re.compile(r"\btime\.Sleep\s*\(|<-\s*time\.After\s*\(")
    while index < end - 1:
        ch = masked[index]
        if ch == "{":
            header = masked[boundary:index]
            if _re.search(r"\.Run\s*\(.*\bfunc\s*\(", header):
                kind = "inline"
            elif _re.search(r"\b(?:for|if|else|switch|select|go|defer|func)\b", header):
                kind = "conditional"
            else:
                kind = "inline"
            stack.append(kind)
            index += 1
            boundary = statement_start = index
            continue
        if ch == "}":
            if stack:
                stack.pop()
            index += 1
            boundary = statement_start = index
            continue
        if ch == "\n":
            index += 1
            boundary = statement_start = index
            continue
        if ch == ";":
            index += 1
            statement_start = index
            continue
        found = wait_re.match(masked, index)
        if found:
            close = _opt19_go_block_end(masked, found.end() - 1, "()")
            if close is None:
                return None
            statement = masked[statement_start:index]
            if (all(kind == "inline" for kind in stack)
                    and not _re.search(r"\b(?:go|defer|case|select)\b", statement)):
                seconds = _opt19_go_duration_s(masked[found.end():close - 1], consts)
                if seconds is not None and seconds > 0:
                    total += seconds
                    lines.append(masked.count("\n", 0, index) + 1)
            index = close
            continue
        index += 1
    return total, lines


def _opt19_go_test_definitions(
    index: list[dict[str, Any]], name: str, package: str | None, complete: bool,
) -> list[tuple[dict[str, Any], dict[str, Any], re.Match[str]]]:
    hits = []
    for pkg in index:
        if package and pkg["import_path"] != package:
            continue
        for source in pkg["files"]:
            for found in _OPT19_GO_TEST_FUNC_RE.finditer(source["masked"]):
                if found.group("test") == name:
                    hits.append((pkg, source, found))
    if package and not any(pkg["import_path"] == package for pkg in index):
        return []
    if not package and not complete:
        return []
    return hits


def _opt19_go_sleep_of(pkg: dict[str, Any], source: dict[str, Any],
                       found: re.Match[str]) -> dict[str, Any] | None:
    masked = source["masked"]
    opening = masked.find("{", found.end())
    end = _opt19_go_block_end(masked, opening) if opening >= 0 else None
    if end is None:
        return None
    sleeps = _opt19_go_fixed_sleeps(masked, opening, end, pkg["consts"])
    if not sleeps or sleeps[0] <= 0:
        return None
    rel = source["path"].name
    file = f"{pkg['rel']}/{rel}" if pkg["rel"] not in {"", "."} else rel
    return {"test": found.group("test"), "file": file, "lines": sleeps[1],
            "sleep_s": round(sleeps[0], 3)}


def _opt19_go_static_sleep(index: list[dict[str, Any]], complete: bool,
                           facts: dict[str, Any], job_s: float) -> dict[str, Any] | None:
    best: dict[str, Any] | None = None
    timed_packages = {row["package"] for row in facts.get("tests") or []}
    for row in facts.get("tests") or []:
        test_s = float(row.get("elapsed_s") or 0)
        if test_s <= 0:
            continue
        hits = _opt19_go_test_definitions(
            index, str(row.get("test") or ""), row.get("package") or None, complete)
        if len(hits) != 1 or not hits[0][0]["complete"]:
            continue
        sleep = _opt19_go_sleep_of(*hits[0])
        if not sleep:
            continue
        fixed = float(sleep["sleep_s"])
        if (fixed > test_s or fixed / test_s < _OPT19_GO_MIN_TEST_SHARE
                or fixed / job_s < _OPT19_GO_MIN_JOB_SHARE):
            continue
        candidate = {"kind": "test-sleep", "package": row.get("package") or "",
                     "test": sleep["test"], "fixed_wait_s": round(fixed, 2),
                     "test_elapsed_s": round(test_s, 2),
                     "sources": [sleep], "level": "test"}
        if best is None or candidate["fixed_wait_s"] > best["fixed_wait_s"]:
            best = candidate
    if best or facts.get("filtered") or not facts.get("command_seen"):
        return best
    for row in facts.get("packages") or []:
        package = str(row.get("package") or "")
        if not package or package in timed_packages:
            continue
        matches = [pkg for pkg in index if pkg["import_path"] == package]
        if len(matches) != 1 or not matches[0]["complete"]:
            continue
        pkg = matches[0]
        sleeps = [s for source in pkg["files"]
                  for found in _OPT19_GO_TEST_FUNC_RE.finditer(source["masked"])
                  for s in [_opt19_go_sleep_of(pkg, source, found)] if s]
        fixed = sum(float(s["sleep_s"]) for s in sleeps)
        package_s = float(row.get("elapsed_s") or 0)
        if (not sleeps or package_s <= 0 or fixed > package_s
                or fixed / package_s < _OPT19_GO_MIN_TEST_SHARE
                or fixed / job_s < _OPT19_GO_MIN_JOB_SHARE):
            continue
        candidate = {"kind": "test-sleep", "package": package,
                     "test": sleeps[0]["test"] if len(sleeps) == 1 else "",
                     "fixed_wait_s": round(fixed, 2),
                     "test_elapsed_s": round(package_s, 2),
                     "sources": sleeps, "level": "package"}
        if best is None or candidate["fixed_wait_s"] > best["fixed_wait_s"]:
            best = candidate
    return best


def _opt19_go_functions(masked: str) -> list[tuple[str, int, int, str]]:
    out = []
    for found in _OPT19_GO_FUNC_RE.finditer(masked):
        params_end = _opt19_go_block_end(masked, found.end() - 1, "()")
        if params_end is None:
            continue
        opening = masked.find("{", params_end)
        end = _opt19_go_block_end(masked, opening) if opening >= 0 else None
        if end is None:
            continue
        out.append((found.group("name"), found.start(), end, masked[params_end:opening]))
    return out


def _opt19_go_race_helpers(index: list[dict[str, Any]],
                           facts: dict[str, Any]) -> dict[str, Any] | None:
    ran = ({str(row.get("package") or "") for row in facts.get("packages") or []}
           | {str(row.get("package") or "") for row in facts.get("tests") or []}) - {""}
    best: dict[str, Any] | None = None
    for pkg in index:
        if pkg["import_path"] not in ran or not pkg["complete"]:
            continue
        if any("atexit_sleep_ms" in source["raw"] for source in pkg["files"]):
            continue
        functions = [(source, *fn) for source in pkg["files"]
                     for fn in _opt19_go_functions(source["masked"])]
        constructors: set[str] = set()
        sites: list[tuple[str, int]] = []
        for source, name, start, end, signature in functions:
            body = source["masked"][start:end]
            reexecs = []
            for found in _OPT19_GO_REEXEC_RE.finditer(body):
                var = found.group("var")
                if var and not _re.search(
                        rf"\b{_re.escape(var)}\b[^\n=]*:?=\s*(?:os\.Executable\s*\(|"
                        r"os\.Args\s*\[\s*0\s*\])", body):
                    continue
                reexecs.append(found)
            if not reexecs or _OPT19_GO_ASYNC_RE.search(body):
                continue
            if _re.search(r"\*\s*exec\.Cmd\b", signature):
                constructors.add(name)
            elif _OPT19_GO_SYNC_RE.search(body):
                line = source["masked"].count("\n", 0, start + reexecs[0].start()) + 1
                sites.extend((source["path"].name, line) for _ in reexecs)
        for source, name, start, end, _signature in functions:
            if name in constructors:
                continue
            body = source["masked"][start:end]
            if _OPT19_GO_ASYNC_RE.search(body) or not _OPT19_GO_SYNC_RE.search(body):
                continue
            for helper in constructors:
                for found in _re.finditer(rf"(?<![\w.]){_re.escape(helper)}\s*\(", body):
                    sites.append((source["path"].name,
                                  source["masked"].count("\n", 0, start + found.start()) + 1))
        if len(sites) < _OPT19_GO_RACE_HELPER_MIN_SPAWNS:
            continue
        candidate = {
            "kind": "race-helper-exit", "package": pkg["import_path"],
            "helper_sites": len(sites),
            "sources": [{"file": (f"{pkg['rel']}/{f}" if pkg["rel"] not in {"", "."} else f),
                         "line": line} for f, line in sorted(set(sites))[:6]],
        }
        if best is None or candidate["helper_sites"] > best["helper_sites"]:
            best = candidate
    return best


def _detect_opt19_go_waits(
    pole_logs: list[dict[str, Any]], volume_by_workflow: dict[str, int | None],
    start_idx: int, root: "Path | None" = None,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    idx = start_idx
    index: list[dict[str, Any]] | None = None
    complete = False
    for entry in pole_logs:
        facts = entry.get("go_fixed_wait")
        job_s = entry.get("duration_s")
        if not isinstance(facts, dict) or not isinstance(job_s, (int, float)) or job_s <= 0:
            continue
        found: list[dict[str, Any]] = []
        if isinstance(facts.get("poll"), dict):
            found.append(facts["poll"])
        elif root is not None:
            if index is None:
                index, complete = _opt19_go_index(root)
            sleep = _opt19_go_static_sleep(index, complete, facts, float(job_s))
            if sleep:
                found.append(sleep)
        if facts.get("race") and not facts.get("exit_sleep_off") and root is not None:
            if index is None:
                index, complete = _opt19_go_index(root)
            helpers = _opt19_go_race_helpers(index, facts)
            if helpers:
                found.append(helpers)
        wf = str(entry.get("workflow_file") or "")
        job = str(entry.get("job") or "")
        url = str(entry.get("html_url") or "")
        runs = volume_by_workflow.get(wf)
        for fact in found:
            kind = fact.get("kind")
            if kind == "race-helper-exit":
                sites = int(fact.get("helper_sites") or 0)
                where = ", ".join(f"`{s['file']}:{s['line']}`" for s in fact["sources"])
                evidence = (
                    f"The representative `{job}` log runs `go test` with the race "
                    f"detector, and package `{fact['package']}` re-executes its "
                    f"race-built test binary synchronously at {sites} call sites "
                    f"({where}) without an `atexit_sleep_ms=0` override. Each such "
                    "child sleeps for the race runtime's default 1 s before it exits."
                )
                fix = (
                    "Preserve every existing `GORACE` option and append "
                    "`atexit_sleep_ms=0` only to the environment of the synchronous "
                    "helper children (for example, in the helper that builds the "
                    "`exec.Cmd`); keep the parent job, its race options and any "
                    "asynchronous children unchanged. Then compare the package's "
                    "`go test -race` time before and after on the same runner."
                )
                size_note = (
                    "wall-clock effect: unsized (the log does not count helper "
                    "re-execs per run; each one sleeps 1 s at exit by default); "
                    "runner-minute saving: unsized (the log does not count helper "
                    "re-execs per run)")
                idx += 1
                finding = _new_finding(
                    "OPT19", "MEDIUM", "Race Helper Exit Sleep", wf, job, evidence,
                    fix, "opt19--test-source-sleep-dominance-includes-playwright-waitfortimeout",
                    idx, wc_p50=0.0, rm=None, size_note=size_note, realization="none",
                    measured_evidence=_measured_evidence(
                        ["Helper call site", "Package", "Representative run"],
                        [[f"`{s['file']}:{s['line']}`", f"`{fact['package']}`",
                          f"[job log]({url})" if url else "captured job log"]
                         for s in fact["sources"]],
                        evidence,
                        "Static source read; measure the package before and after."),
                )
                finding["sizing_basis"] = "measured"
                finding["go_wait_kind"] = kind
                finding["go_race_helper_sites"] = sites
                out.append(finding)
                continue
            seconds = float(fact.get("fixed_wait_s") or 0)
            if seconds <= 0:
                continue
            runner_min = (round(seconds * runs / 60.0, 1)
                          if isinstance(runs, int) and runs > 0 else None)
            if kind == "poll-interval":
                test = str(fact.get("test") or "Go test")
                evidence = (
                    f"`{test}` spends {seconds:.1f}s in "
                    f"{int(fact.get('wait_count') or 0)} measured "
                    f"{float(fact.get('interval_s') or 0):.1f}s fixed poll intervals "
                    f"of its {float(fact.get('test_elapsed_s') or 0):.1f}s "
                    "in the representative long-pole log."
                )
                fix = (
                    "Change only the test. Run the waiting test on `testing/synctest`'s "
                    "virtual clock. If the dependency cannot use that clock, expose "
                    "only the interval as a package variable that this test shortens "
                    "and restores with `t.Cleanup`; keep the production default "
                    "unchanged and retain the timeout assertions."
                )
                rows = [[f"`{job}`", f"`{test}`", f"{seconds:.1f}s",
                         f"[job log]({url})" if url else "captured job log"]]
                headers = ["Job", "Test", "Measured fixed wait", "Representative run"]
                basis = "measured fixed-wait ceiling"
            else:
                sources = fact.get("sources") or []
                lead = sources[0] if sources else {}
                subject = (f"`{fact['test']}`" if fact.get("test")
                           else f"the serial tests of package `{fact['package']}`")
                measured = ("its measured" if fact.get("level") == "test"
                            else "the package's measured")
                evidence = (
                    f"{subject} sleep for a constant {seconds:.1f}s in "
                    f"`time.Sleep`/`time.After` calls (`{lead.get('file')}` lines "
                    f"{', '.join(str(n) for n in (lead.get('lines') or [])[:6])}), "
                    f"{seconds / float(fact['test_elapsed_s']):.0%} of {measured} "
                    f"{float(fact['test_elapsed_s']):.1f}s in the representative "
                    "long-pole log."
                )
                fix = (
                    "Change only the test. Replace each fixed sleep with a wait on "
                    "the event it stands in for (a channel, or a readiness check "
                    "polled with a deadline). Where it waits out a timer in the code "
                    "under test, run the test on `testing/synctest`'s virtual clock, "
                    "or expose only that interval as a package variable the test "
                    "shortens and restores with `t.Cleanup`; keep the production "
                    "default unchanged and retain the timeout assertions."
                )
                rows = [[f"`{s.get('test')}`", f"`{s.get('file')}`",
                         ", ".join(f"L{n}" for n in (s.get("lines") or [])[:8]),
                         f"{float(s.get('sleep_s') or 0):.1f}s"]
                        for s in sources]
                headers = ["Test", "Source", "Sleep lines", "Constant sleep"]
                basis = "constant source sleeps, within the measured test time"
            if runner_min is not None:
                size_note = (
                    f"runner-minute saving: at most {runner_min:.1f}/month ({basis}"
                    f" of {seconds:.1f}s from 1 representative run x {runs} workflow "
                    "runs in 30 days)"
                )
            elif runs == 0:
                size_note = ("runner-minute saving: unsized (the 30-day volume window "
                             "holds no runs of this workflow)")
            else:
                size_note = ("runner-minute saving: unsized (30-day run volume for this "
                             "workflow is unavailable)")
            idx += 1
            finding = _new_finding(
                "OPT19", "HIGH", "Go Test Fixed Wait Dominance", wf, job, evidence,
                fix, "opt19--test-source-sleep-dominance-includes-playwright-waitfortimeout",
                idx, wc_p50=round(seconds, 1), rm=runner_min,
                size_note=size_note, realization="direct",
                measured_evidence=_measured_evidence(
                    headers, rows, evidence,
                    "The fixed wait is a ceiling; re-measure the same test after the change."),
            )
            finding["sizing_basis"] = "measured"
            finding["go_wait_kind"] = kind
            finding["go_fixed_wait_s"] = round(seconds, 1)
            if isinstance(runs, int):
                finding["workflow_runs_30d"] = runs
            out.append(finding)
    return out

_GO_TEST_COMMAND_RE = re.compile(
    r"^##\[group\]Run\s+(?:(?:env|sudo|time)\s+)?(?:go\s+test|gotestsum)(?:\s|$)",
    re.IGNORECASE)
_GO_TEST_RESULT_RE = re.compile(
    r"^\s*---\s+(?:PASS|FAIL):\s+(?P<test>Test[A-Za-z0-9_]+)"
    r"(?:/\S+)?\s+\((?P<seconds>\d+(?:\.\d+)?)s\)\s*$")
_GO_TEST_FUNCTION_RE = re.compile(
    r"\bfunc\s+(?P<test>Test[A-Za-z0-9_]+)\s*\(\s*"
    r"(?P<arg>[A-Za-z_][A-Za-z0-9_]*)\s+\*testing\.T\s*\)")
_GO_PARALLEL_MIN_TEST_S = 10.0
_GO_PARALLEL_MAX_FILES = 200
_GO_PARALLEL_MAX_FILE_BYTES = 512_000


_GO_PACKAGE_RESULT_RE = re.compile(
    r"^\s*(?P<status>ok|FAIL)\s+(?P<package>[A-Za-z0-9_.\-~/]+)\s+"
    r"(?:(?P<seconds>\d+(?:\.\d+)?)s|\(cached\)|\[[^\]]*\])")
_GO_GOTESTSUM_PACKAGE_RE = re.compile(
    "^\\s*[✓✖✔✗]\\s+(?P<package>[A-Za-z0-9_.\\-~/]+)\\s+"
    r"\((?P<duration>[0-9hms.]+)\)\s*$")
_GO_DURATION_RE = re.compile(
    r"^(?:(?P<h>\d+)h)?(?:(?P<m>\d+)m(?!s))?(?:(?P<s>\d+(?:\.\d+)?)s)?"
    r"(?:(?P<ms>\d+(?:\.\d+)?)ms)?$")
_GO_TEST_VIA_RE = re.compile(
    r"^##\[group\]Run\s+(?P<via>make\s+(?P<target>[A-Za-z0-9_.\-]+)|"
    r"(?:(?:ba)?sh\s+)?(?P<script>\.?/?[A-Za-z0-9_.\-/]+\.sh))\s*$")


def _go_duration_s(text: str) -> float | None:
    match = _GO_DURATION_RE.match(text)
    if not match or not any(match.groupdict().values()):
        return None
    return (float(match.group("h") or 0) * 3600 + float(match.group("m") or 0) * 60
            + float(match.group("s") or 0) + float(match.group("ms") or 0) / 1000)


def _go_slow_test_results(log: str) -> list[dict[str, Any]]:
    records, _untimestamped, _total = _opt80_log_records(log)
    via = ""
    if not any(_GO_TEST_COMMAND_RE.search(text) for _stamp, text in records):
        for _stamp, text in records:
            match = _GO_TEST_VIA_RE.match(text)
            if match:
                via = re.sub(r"\s+", " ", match.group("via"))
                break
        if not via:
            return []
    found: dict[tuple[str, str], float] = {}
    packages: dict[str, float] = {}
    timed_packages: set[str] = set()
    pending: dict[str, float] = {}

    def flush(package: str) -> None:
        for name, seconds in pending.items():
            key = (name, package)
            found[key] = max(seconds, found.get(key, 0.0))
        pending.clear()

    for _stamp, text in records:
        if text.startswith("{") and '"Action"' in text:
            try:
                event = json.loads(text)
            except ValueError:
                continue
            if not isinstance(event, dict) or event.get("Action") not in {"pass", "fail"}:
                continue
            package = str(event.get("Package") or "")
            elapsed = event.get("Elapsed")
            if not isinstance(elapsed, (int, float)):
                continue
            test = event.get("Test")
            if test:
                if package:
                    timed_packages.add(package)
                if (isinstance(test, str) and "/" not in test
                        and re.fullmatch(r"Test[A-Za-z0-9_]+", test)
                        and elapsed >= _GO_PARALLEL_MIN_TEST_S):
                    key = (test, package)
                    found[key] = max(float(elapsed), found.get(key, 0.0))
            elif package:
                packages[package] = max(float(elapsed), packages.get(package, 0.0))
            continue
        match = _GO_TEST_RESULT_RE.match(text)
        if match:
            seconds = float(match.group("seconds"))
            pending.setdefault(match.group("test"), 0.0)
            pending[match.group("test")] = max(seconds, pending[match.group("test")])
            continue
        package_line = _GO_PACKAGE_RESULT_RE.match(text)
        seconds: float | None = None
        name = ""
        if package_line:
            name = package_line.group("package")
            if package_line.group("seconds"):
                seconds = float(package_line.group("seconds"))
        else:
            gts = _GO_GOTESTSUM_PACKAGE_RE.match(text)
            if gts:
                name = gts.group("package")
                seconds = _go_duration_s(gts.group("duration"))
        if name:
            if pending:
                timed_packages.add(name)
            for test_name, test_s in list(pending.items()):
                if test_s < _GO_PARALLEL_MIN_TEST_S:
                    del pending[test_name]
            flush(name)
            if seconds is not None:
                packages[name] = max(seconds, packages.get(name, 0.0))
    if pending:
        timed_packages.add("")
    for test_name, test_s in list(pending.items()):
        if test_s < _GO_PARALLEL_MIN_TEST_S:
            del pending[test_name]
    flush("")
    rows: list[dict[str, Any]] = []
    for (name, package), seconds in sorted(found.items()):
        row: dict[str, Any] = {"test": name, "duration_s": round(seconds, 2)}
        if package:
            row["package"] = package
        rows.append(row)
    if "" not in timed_packages:
        for package, seconds in sorted(packages.items()):
            if package not in timed_packages and seconds >= _GO_PARALLEL_MIN_TEST_S:
                rows.append({"package": package, "duration_s": round(seconds, 2),
                             "level": "package"})
    if via:
        for row in rows:
            row["via"] = via
    return rows

def _go_code_mask(text: str) -> str:
    out = list(text)
    i = 0
    state = "code"
    quote = ""
    while i < len(text):
        if state == "code":
            if text.startswith("//", i):
                out[i] = out[i + 1] = " "
                i += 2
                state = "line"
                continue
            if text.startswith("/*", i):
                out[i] = out[i + 1] = " "
                i += 2
                state = "block"
                continue
            if text[i] in {'"', "'", "`"}:
                quote = text[i]
                out[i] = " "
                i += 1
                state = "raw" if quote == "`" else "quote"
                continue
        elif state == "line":
            if text[i] == "\n":
                state = "code"
            else:
                out[i] = " "
            i += 1
            continue
        elif state == "block":
            if text.startswith("*/", i):
                out[i] = out[i + 1] = " "
                i += 2
                state = "code"
            else:
                if text[i] != "\n":
                    out[i] = " "
                i += 1
            continue
        elif state == "raw":
            if text[i] == "`":
                state = "code"
            if text[i] != "\n":
                out[i] = " "
            i += 1
            continue
        else:
            if text[i] == "\\" and i + 1 < len(text):
                out[i] = " "
                if text[i + 1] != "\n":
                    out[i + 1] = " "
                i += 2
                continue
            if text[i] == quote:
                state = "code"
            if text[i] != "\n":
                out[i] = " "
            i += 1
            continue
        i += 1
    return "".join(out)


def _go_function_end(masked: str, opening: int) -> int | None:
    depth = 0
    for index in range(opening, len(masked)):
        if masked[index] == "{":
            depth += 1
        elif masked[index] == "}":
            depth -= 1
            if depth == 0:
                return index + 1
    return None


_GO_PROCESS_GLOBAL_RE = re.compile(
    r"\b(?:os\.(?:Setenv|Unsetenv|Clearenv|Chdir)|net\.Listen|flag\.Set|"
    r"log\.Set(?:Output|Flags|Prefix)|signal\.Notify|runtime\.GOMAXPROCS|"
    r"http\.(?:Handle|HandleFunc)|[A-Za-z_][A-Za-z0-9_]*\.Chdir)\s*\(|"
    r"\bhttp\.Default[A-Za-z]+\b")
_GO_DECL_RE = re.compile(
    r"(?:^|[;{\s])(?P<names>[A-Za-z_][A-Za-z0-9_]*(?:\s*,\s*[A-Za-z_][A-Za-z0-9_]*)*)"
    r"\s*:=|\bvar\s+(?P<var>[A-Za-z_][A-Za-z0-9_]*)")
_GO_RANGE_RE = re.compile(
    r"\bfor\s+(?P<a>[A-Za-z_][A-Za-z0-9_]*)(?:\s*,\s*(?P<b>[A-Za-z_][A-Za-z0-9_]*))?"
    r"\s*:?=\s*range\s+(?P<table>[A-Za-z_][A-Za-z0-9_.]*)")
_GO_LOOP_COPY_RE = re.compile(
    r"\b(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*:=\s*(?P=name)\b")


def _go_package_vars(directory: "Path") -> dict[str, str] | None:
    names: dict[str, str] = {}
    try:
        files = sorted(directory.glob("*.go"))
    except OSError:
        return None
    if len(files) > _GO_PARALLEL_MAX_FILES:
        return None
    for path in files:
        try:
            if path.is_symlink() or path.stat().st_size > _GO_PARALLEL_MAX_FILE_BYTES:
                return None
            masked = _go_code_mask(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            return None
        starts = [m.start() for m in re.finditer(
            r"(?m)^(?:func|var|const|type|import)\b", masked)] + [len(masked)]
        for decl in re.finditer(r"(?m)^var\b", masked):
            end = next(pos for pos in starts if pos > decl.start())
            text = masked[decl.start():end]
            block = re.match(r"var\s*\(", text)
            for name in (re.findall(r"(?m)^\s+([A-Za-z_][A-Za-z0-9_]*)", text[block.end():])
                         if block else
                         re.findall(r"^var\s+([A-Za-z_][A-Za-z0-9_]*)", text)):
                names[name] = text
    return names


_GO_PURE_TABLE_CALL_RE = re.compile(
    r"^(?:func|len|make|new|string|byte|rune|bool|u?int(?:8|16|32|64)?|"
    r"float(?:32|64)|(?:time|errors|fmt|filepath|path|strings|bytes|strconv|"
    r"json)\.[A-Za-z0-9_]+)$")


def _go_blank_func_literals(masked: str) -> str:
    out = list(masked)
    for lit in re.finditer(r"\bfunc\s*\(", masked):
        params_end = _go_paren_end(masked, lit.end() - 1)
        if params_end is None:
            continue
        opening = masked.find("{", params_end)
        end = _go_function_end(masked, opening) if opening >= 0 else None
        if end is None:
            continue
        for index in range(opening, end):
            if out[index] != "\n":
                out[index] = " "
    return "".join(out)


def _go_table_is_row_local(literal: str, names: set[str]) -> bool:
    if any(re.search(rf"(?<![.\w]){re.escape(name)}\b", literal) for name in names):
        return False
    calls = _go_blank_func_literals(literal)
    return all(_GO_PURE_TABLE_CALL_RE.match(call.group(1))
               for call in re.finditer(r"([A-Za-z_][A-Za-z0-9_.]*)\s*\(", calls))

def _go_import_path(root: "Path", directory: "Path") -> str | None:
    current = directory
    while True:
        mod = current / "go.mod"
        try:
            if mod.is_file():
                found = re.search(r'(?m)^\s*module\s+"?([^\s"]+)',
                                  mod.read_text(encoding="utf-8"))
                if not found:
                    return None
                module = found.group(1)
                rel = directory.relative_to(current).as_posix()
                return module if rel == "." else f"{module}/{rel}"
        except (OSError, UnicodeError, ValueError):
            return None
        if current == root or current.parent == current:
            return None
        current = current.parent


def _go_test_parallel_proof(
    body: str, arg: str, package_vars: dict[str, str],
) -> dict[str, Any] | None:
    if re.search(r"\b[A-Za-z_][A-Za-z0-9_]*\.Parallel\s*\(", body):
        return None
    if (re.search(r"\bfor\b[^{}\n]*\brange\b", body) is None
            or re.search(rf"\b{arg}\.Run\s*\(", body) is None):
        return None
    if _GO_PROCESS_GLOBAL_RE.search(body):
        return None
    subtests = re.compile(
        rf"\b{arg}\.Run\s*\([^,]+,\s*func\s*\(\s*"
        r"(?P<arg>[A-Za-z_][A-Za-z0-9_]*)\s+\*testing\.T\s*\)\s*\{",
        re.DOTALL)
    regions: list[tuple[int, int, str]] = []
    for sub in subtests.finditer(body):
        sub_end = _go_function_end(body, sub.end() - 1)
        if sub_end is None:
            return None
        regions.append((sub.end() - 1, sub_end, sub.group("arg")))
    outer = list(body)
    for start, end, _sub_arg in regions:
        for index in range(start, end):
            if outer[index] != "\n":
                outer[index] = " "
    parent = "".join(outer)
    if re.search(r"\bdefer\b", parent) or re.search(
            rf"\b{arg}\.(?:Setenv|Chdir)\s*\(", parent):
        return None
    loops = list(_GO_RANGE_RE.finditer(parent))
    loop_names: set[str] = {"_"}
    tables: set[str] = set()
    for loop in loops:
        loop_names.update(n for n in (loop.group("a"), loop.group("b")) if n)
        tables.add(loop.group("table"))
    loop_names.update(m.group("name") for m in _GO_LOOP_COPY_RE.finditer(parent))
    declared: set[str] = set()
    for decl in _GO_DECL_RE.finditer(parent):
        if decl.group("var"):
            declared.add(decl.group("var"))
        else:
            declared.update(n.strip() for n in decl.group("names").split(","))
    if declared - loop_names - tables:
        return None
    if not loops:
        return None
    for loop in loops:
        table = loop.group("table")
        local = re.search(
            rf"(?:\b{re.escape(table)}\s*:=|\bvar\s+{re.escape(table)}\b)",
            parent[:loop.start()])
        if local:
            literal = parent[local.end():loop.start()]
        elif table in package_vars:
            literal = package_vars[table].split("=", 1)[-1]
        else:
            return None  # a helper, field or other package's table: unreadable
        others = set(package_vars) - {table}
        if not _go_table_is_row_local(literal, others):
            return None
    shared_names = (declared - loop_names) | set(package_vars)
    isolated: list[tuple[str, bool]] = []
    for start, end, sub_arg_raw in regions:
        sub_body = body[start:end]
        sub_arg = re.escape(sub_arg_raw)
        if any(re.search(rf"(?<![.\w]){re.escape(name)}\b", sub_body)
               for name in shared_names):
            continue
        temp_vars = re.findall(
            rf"\b([A-Za-z_][A-Za-z0-9_]*)\s*:?=\s*{sub_arg}\.TempDir\s*\(", sub_body)
        temp_ref = "|".join(
            [rf"\b{sub_arg}\.TempDir\s*\("]
            + [rf"\b{re.escape(name)}\b" for name in temp_vars])
        server = re.search(
            r"\bhttptest\.New(?:TLS)?Server\s*\(", sub_body) is not None
        store_bound = False
        for store in re.finditer(
                r"\b(?:new|open|make|create)[A-Za-z0-9_]*Store\s*\(", sub_body,
                re.IGNORECASE):
            args_end = _go_paren_end(sub_body, store.end() - 1)
            if args_end is not None and re.search(
                    temp_ref, sub_body[store.end():args_end - 1]):
                store_bound = True
        setenv = re.search(rf"\b{sub_arg}\.Setenv\s*\(", sub_body) is not None
        config = re.search(r"\b[A-Za-z0-9_]*Config\s*\{", sub_body) is not None
        if temp_vars and store_bound and server:
            isolated.append(("resources", setenv))
        elif setenv and config and server:
            isolated.append(("config", True))
    if not isolated:
        return None
    return {
        "setenv_blocker": any(setenv for _kind, setenv in isolated),
        "isolation": (isolated[0][0]
                      if all(kind == isolated[0][0] for kind, _ in isolated)
                      else "mixed"),
    }


def _go_paren_end(masked: str, opening: int) -> int | None:
    depth = 0
    for index in range(opening, len(masked)):
        if masked[index] == "(":
            depth += 1
        elif masked[index] == ")":
            depth -= 1
            if depth == 0:
                return index + 1
    return None


def _go_parallel_source_definitions(
    root: "Path | None", wanted: set[str],
) -> tuple[dict[str, list[dict[str, Any]]], bool]:
    if root is None or not wanted:
        return {}, True
    resolved = root.resolve()
    out: dict[str, list[dict[str, Any]]] = {}
    try:
        paths = sorted(root.rglob("*_test.go"))
    except OSError:
        return {}, False
    complete = len(paths) <= _GO_PARALLEL_MAX_FILES
    package_vars: dict[Path, dict[str, str] | None] = {}
    for path in paths[:_GO_PARALLEL_MAX_FILES]:
        try:
            target = path.resolve()
            if (not target.is_relative_to(resolved) or path.is_symlink()
                    or path.stat().st_size > _GO_PARALLEL_MAX_FILE_BYTES):
                complete = False
                continue
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError, ValueError):
            complete = False
            continue
        masked = _go_code_mask(text)
        for match in _GO_TEST_FUNCTION_RE.finditer(masked):
            name = match.group("test")
            if name not in wanted:
                continue
            definition: dict[str, Any] = {
                "test": name,
                "file": path.relative_to(root).as_posix(),
                "line": text.count("\n", 0, match.start()) + 1,
                "import_path": _go_import_path(root, path.parent),
                "proof": None,
            }
            out.setdefault(name, []).append(definition)
            opening = masked.find("{", match.end())
            end = _go_function_end(masked, opening) if opening >= 0 else None
            if end is None:
                continue
            if path.parent not in package_vars:
                package_vars[path.parent] = _go_package_vars(path.parent)
            pkg_vars = package_vars[path.parent]
            if pkg_vars is None:
                continue
            definition["proof"] = _go_test_parallel_proof(
                masked[opening:end], re.escape(match.group("arg")), pkg_vars)
    return out, complete


def _go_parallel_source_match(
    definitions: dict[str, list[dict[str, Any]]], complete: bool,
    test: str, package: str | None,
) -> dict[str, Any] | None:
    defs = definitions.get(test) or []
    if package:
        if any(d["import_path"] is None for d in defs):
            return None
        defs = [d for d in defs if d["import_path"] == package]
    elif not complete:
        return None
    if len(defs) != 1 or defs[0]["proof"] is None:
        return None
    found = defs[0]
    return {"test": found["test"], "file": found["file"], "line": found["line"],
            **found["proof"]}


def _go_parallel_source_candidates(
    root: "Path | None", wanted: set[str],
) -> dict[str, dict[str, Any]]:
    definitions, complete = _go_parallel_source_definitions(root, wanted)
    out: dict[str, dict[str, Any]] = {}
    for name in wanted:
        found = _go_parallel_source_match(definitions, complete, name, None)
        if found:
            out[name] = found
    return out

_GO_PLAIN_TEST_LINE_RE = re.compile(
    r"^\s*(?:exec\s+)?(?:(?:env|time)\s+)?(?:go\s+test|gotestsum)(?:\s|$)")


def _go_via_runs_go_test(root: "Path | None", via: str) -> bool:
    if root is None:
        return False
    make = re.fullmatch(r"make (?P<target>[A-Za-z0-9_.\-]+)", via)
    try:
        if make:
            for name in ("GNUmakefile", "makefile", "Makefile"):
                path = root / name
                if path.is_file() and not path.is_symlink():
                    break
            else:
                return False
            if path.stat().st_size > _GO_PARALLEL_MAX_FILE_BYTES:
                return False
            lines = path.read_text(encoding="utf-8").splitlines()
            target = re.escape(make.group("target"))
            for index, line in enumerate(lines):
                if re.match(rf"^{target}\s*:(?!=)", line):
                    recipe: list[str] = []
                    for following in lines[index + 1:]:
                        if not following.startswith("\t"):
                            break
                        recipe.append(following[1:].lstrip("@-+ "))
                    return any(_GO_PLAIN_TEST_LINE_RE.match(r) for r in recipe)
            return False
        script = re.sub(r"^(?:(?:ba)?sh\s+)", "", via)
        path = (root / script.removeprefix("./")).resolve()
        if (not path.is_relative_to(root.resolve()) or not path.is_file()
                or path.stat().st_size > _GO_PARALLEL_MAX_FILE_BYTES):
            return False
        return any(_GO_PLAIN_TEST_LINE_RE.match(line)
                   for line in path.read_text(encoding="utf-8").splitlines())
    except (OSError, UnicodeError, ValueError):
        return False


def _go_package_test_proofs(
    root: "Path | None", package: str,
) -> list[dict[str, Any]]:
    if root is None or not package:
        return []
    try:
        paths = sorted(root.rglob("*_test.go"))
    except OSError:
        return []
    directories: dict[Path, str | None] = {}
    for path in paths[:_GO_PARALLEL_MAX_FILES]:
        if path.parent not in directories:
            directories[path.parent] = _go_import_path(root, path.parent)
    matches = [d for d, imp in directories.items() if imp == package]
    if len(matches) != 1:
        return []
    names: set[str] = set()
    for path in sorted(matches[0].glob("*_test.go")):
        try:
            masked = _go_code_mask(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            return []
        names.update(m.group("test") for m in _GO_TEST_FUNCTION_RE.finditer(masked))
    definitions, complete = _go_parallel_source_definitions(root, names)
    proven: list[dict[str, Any]] = []
    for name in sorted(names):
        found = _go_parallel_source_match(definitions, complete, name, package)
        if found:
            proven.append(found)
    return proven


def _detect_go_test_parallelism(
    pole_logs: list[dict[str, Any]], root: "Path | None", start_idx: int,
) -> list[dict[str, Any]]:
    wanted = {
        str(row.get("test") or "")
        for entry in pole_logs
        for row in (entry.get("go_slow_tests") or [])
        if isinstance(row, dict) and row.get("test")
    }
    definitions, complete = _go_parallel_source_definitions(root, wanted)
    via_ok: dict[str, bool] = {}
    out: list[dict[str, Any]] = []
    idx = start_idx
    for entry in pole_logs:
        job_s = entry.get("duration_s")
        matched: list[tuple[dict[str, Any], dict[str, Any]]] = []
        package_level: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
        for row in entry.get("go_slow_tests") or []:
            if not (isinstance(row, dict)
                    and isinstance(row.get("duration_s"), (int, float))
                    and isinstance(job_s, (int, float))
                    and 0 < float(row["duration_s"]) <= float(job_s)):
                continue
            via = str(row.get("via") or "")
            if via:
                if via not in via_ok:
                    via_ok[via] = _go_via_runs_go_test(root, via)
                if not via_ok[via]:
                    continue
            package = row.get("package")
            if row.get("level") == "package":
                proven = _go_package_test_proofs(root, str(package or ""))
                if proven:
                    package_level.append((row, proven))
                continue
            source_row = _go_parallel_source_match(
                definitions, complete, str(row.get("test") or ""),
                str(package) if package else None)
            if source_row:
                matched.append((row, source_row))
        if not matched and not package_level:
            continue
        job = str(entry.get("job") or "")
        workflow = str(entry.get("workflow_file") or "")
        url = str(entry.get("html_url") or "")
        if matched:
            matched.sort(key=lambda pair: (-float(pair[0]["duration_s"]),
                                           str(pair[0]["test"])))
            sources = [src for _row, src in matched]
            lead, source = matched[0]
            lead_s = float(lead["duration_s"])
            names = ", ".join(f"`{row['test']}`" for row, _src in matched[:4])
            measured_what = (f"measures {names} running serially; the slowest "
                             f"takes {_link(lead_s, url)}")
            table = [[f"`{row['test']}`", f"{float(row['duration_s']):.2f}s",
                      f"`{src['file']}:{src['line']}`",
                      f"[job log]({url})" if url else "captured job log"]
                     for row, src in matched]
            headline = f"The slowest independent serial Go test takes {lead_s:.2f}s."
            size_note = (
                f"measured serial test wall {lead_s:.2f}s; "
                "runner-minute saving: unsized (no same-runner before/after "
                "timing of the parallel form was collected)")
            candidate = {**source, "duration_s": lead_s}
        else:
            package_level.sort(key=lambda pair: (-float(pair[0]["duration_s"]),
                                                 str(pair[0]["package"])))
            lead_row, proven = package_level[0]
            sources = [src for _row, srcs in package_level for src in srcs]
            lead_s = float(lead_row["duration_s"])
            names = ", ".join(f"`{src['test']}`" for src in sources[:4])
            measured_what = (
                f"measures package `{lead_row['package']}` taking "
                f"{_link(lead_s, url)} without per-test times; its source has "
                f"{names} running serially")
            table = [[f"`{src['test']}` (package `{row['package']}`)",
                      f"package {float(row['duration_s']):.2f}s",
                      f"`{src['file']}:{src['line']}`",
                      f"[job log]({url})" if url else "captured job log"]
                     for row, srcs in package_level for src in srcs]
            headline = (f"Package `{lead_row['package']}` takes {lead_s:.2f}s; "
                        "per-test times are not in the log.")
            size_note = (
                "wall-clock effect: unsized (per-test times not in the log; the "
                f"package's measured {lead_s:.2f}s is an upper bound); "
                "runner-minute saving: unsized (no same-runner before/after "
                "timing of the parallel form was collected)")
            candidate = {**proven[0], "package": lead_row["package"],
                         "package_duration_s": lead_s}
        setenv = any(src["setenv_blocker"] for src in sources)
        kinds = {src["isolation"] for src in sources}
        owned = {
            frozenset({"resources"}):
                "its own temp tree, a store opened on that tree, and a test server",
            frozenset({"config"}): "its own config and test server",
        }.get(frozenset(kinds),
              "either its own temp tree, a store opened on that tree, and a test "
              "server, or its own config and test server")
        evidence = (
            f"The representative `{job}` Go test log {measured_what}. Their "
            f"source gives each table case {owned}, captures no parent-scope or "
            "package-level variable, makes no other process-global change, and "
            "does not opt the test into `t.Parallel()`."
        )
        if setenv:
            evidence += " `t.Setenv` is the process-global blocker in at least one case."
        loop_note = (
            " On a module whose `go` directive is below 1.22, copy the loop "
            "variable (`tc := tc`) before `t.Run`.")
        verify_note = (
            " Run the focused package with `go test -race`, confirm the same case "
            "count and failures, and compare several before/after timings on the "
            "same runner.")
        fix = (
            "Keep cases that share process-global state sequential. For the proven "
            "isolated cases, pass the config explicitly instead of `t.Setenv` only "
            "where the code under test takes that value from the config; a case "
            "whose code still reads the environment keeps `t.Setenv` and stays "
            "sequential. Then call `t.Parallel()` at the start of each independent "
            "subtest." + loop_note + verify_note
            if setenv else
            "Keep cases that share process-global state sequential, and call "
            "`t.Parallel()` at the start of each proven independent subtest."
            + loop_note + verify_note
        )
        measured = _measured_evidence(
            ["Test", "Measured wall", "Source", "Representative run"], table,
            headline,
            "Source isolation is a safety gate, not proof of a saving; benchmark before and after.",
        )
        idx += 1
        finding = _new_finding(
            "OPT88", "MEDIUM", "Independent Go Tests Run Serially",
            workflow, job, evidence, fix,
            "opt88--test-concurrency-is-a-guess-not-a-measurement", idx,
            wc_p50=0.0, rm=None, size_note=size_note,
            realization="none", measured_evidence=measured,
        )
        finding["sizing_basis"] = "measured"
        finding["go_parallel_candidate"] = candidate
        out.append(finding)
    return out


_OPT106_LOADER_BINARIES = frozenset({"tsx", "ts-node", "ts-node-esm"})
_OPT106_LOADER_MODULES = frozenset({
    "tsx", "tsx/esm", "tsx/cjs", "ts-node", "ts-node/esm", "ts-node/register",
    "ts-node/register/transpile-only", "ts-node/esm/transpile-only"})
_OPT106_NODE_LOADER_FLAGS = frozenset({
    "--loader", "--experimental-loader", "--import", "-r", "--require"})
_OPT106_ENV_WRAPPERS = frozenset({"cross-env", "env"})
_OPT106_NODE_VALUE_FLAGS = frozenset({
    "--loader", "--experimental-loader", "--import", "-r", "--require",
    "--conditions", "-C", "--input-type", "--env-file", "--title",
    "--redirect-warnings", "--stack-trace-limit", "--max-old-space-size"})
_OPT106_SHELL_SEPARATORS = frozenset({";", "&&", "||", "|", "&", "\n"})
_OPT106_RUNNER_PREFIXES: tuple[tuple[str, ...], ...] = (
    ("npm", "exec", "--"), ("npm", "exec"), ("pnpm", "exec"), ("pnpm", "dlx"),
    ("yarn", "exec"), ("yarn", "dlx"), ("bun", "x"), ("npx",), ("bunx",))
_OPT106_ASSIGN_RE = _re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_OPT106_MAX_EXPANSIONS = 20


def _opt106_node_options_loader(value: Any) -> "str | None":
    import shlex
    try:
        toks = shlex.split(str(value or ""))
    except ValueError:
        return None
    for i, tok in enumerate(toks):
        flag, eq, val = tok.partition("=")
        if flag not in _OPT106_NODE_LOADER_FLAGS:
            continue
        mod = val if eq else (toks[i + 1] if i + 1 < len(toks) else "")
        if mod in _OPT106_LOADER_MODULES:
            return f"{flag} {mod}"
    return None


def _opt106_loader_in_tokens(tokens: list[str], env_loader: "str | None",
                             via_js: bool) -> "str | None":
    t = list(tokens)
    inline_env: "str | None" = None
    inline_supplied = False
    while t:
        if t[0].rsplit("/", 1)[-1] in _OPT106_ENV_WRAPPERS:
            t = t[1:]
            continue
        if _OPT106_ASSIGN_RE.match(t[0]):
            name, _eq, val = t[0].partition("=")
            if name == "NODE_OPTIONS":
                inline_supplied = True
                inline_env = _opt106_node_options_loader(val)
            t = t[1:]
            continue
        break
    for prefix in _OPT106_RUNNER_PREFIXES:
        if tuple(t[:len(prefix)]) == prefix:
            t = t[len(prefix):]
            while t and t[0].startswith("-") and t[0] != "--":
                t = t[1:]
            if t[:1] == ["--"]:
                t = t[1:]
            via_js = True
            break
    if not t:
        return None
    binary = t[0].rsplit("/", 1)[-1]
    if binary in _OPT106_LOADER_BINARIES:
        return binary
    env = inline_env if inline_supplied else env_loader
    if binary == "node":
        i = 1
        while i < len(t):
            tok = t[i]
            if tok == "--" or not tok.startswith("-"):
                break  # the script name (or end of options)
            flag, eq, val = tok.partition("=")
            takes_value = flag in _OPT106_NODE_VALUE_FLAGS and not eq
            if flag in _OPT106_NODE_LOADER_FLAGS:
                mod = val if eq else (t[i + 1] if i + 1 < len(t) else "")
                if mod in _OPT106_LOADER_MODULES:
                    return f"node {flag} {mod}"
            i += 2 if takes_value else 1
        return f"NODE_OPTIONS={env}" if env else None
    if env and via_js and binary not in ("echo", "printf", "#", "true", ":"):
        return f"NODE_OPTIONS={env}"
    return None


def _opt106_raw_segment_overrides(cmd: str) -> "dict[tuple[str, ...], tuple[str | None, bool]]":
    import shlex
    out: dict[tuple[str, ...], tuple["str | None", bool]] = {}
    for line in str(cmd or "").splitlines():
        try:
            lex = shlex.shlex(line, posix=True, punctuation_chars=";&|")
            lex.whitespace_split = True
            lex.commenters = "#"
            toks = list(lex)
        except ValueError:
            continue
        seg: list[str] = []
        for tok in toks + [";"]:
            if tok in _OPT106_SHELL_SEPARATORS or set(tok) <= set(";&|"):
                rest = list(seg)
                supplied, loader = False, None
                while rest:
                    if rest[0].rsplit("/", 1)[-1] in _OPT106_ENV_WRAPPERS:
                        rest = rest[1:]
                        continue
                    if _OPT106_ASSIGN_RE.match(rest[0]):
                        name, _eq, val = rest[0].partition("=")
                        if name == "NODE_OPTIONS":
                            supplied, loader = True, _opt106_node_options_loader(val)
                        rest = rest[1:]
                        continue
                    break
                if supplied and rest:
                    out[tuple(rest)] = (loader, True)
                seg = []
            else:
                seg.append(tok)
    return out


def _opt106_inline_override(toks: list[str]) -> "tuple[str | None, bool] | None":
    rest = list(toks)
    found: "tuple[str | None, bool] | None" = None
    while rest:
        if rest[0].rsplit("/", 1)[-1] in _OPT106_ENV_WRAPPERS:
            rest = rest[1:]
            continue
        if _OPT106_ASSIGN_RE.match(rest[0]):
            name, _eq, val = rest[0].partition("=")
            if name == "NODE_OPTIONS":
                found = (_opt106_node_options_loader(val), True)
            rest = rest[1:]
            continue
        break
    return found


def _opt106_override_for_chain(
        raw: "dict[tuple[str, ...], tuple[str | None, bool]]", entry: str,
) -> "tuple[str | None, bool] | None":
    parts = entry.split()
    if len(parts) < 2:
        return None
    found = {v for k, v in raw.items()
             if k and k[0] == parts[0] and k[-1] == parts[-1]}
    return next(iter(found)) if len(found) == 1 else None


def _opt106_resolve_loader(run: str, wd: str,
                           scripts_by_dir: dict[str, dict[str, str]],
                           scripts_unreadable: "frozenset[str]",
                           walk_complete: bool, env_loader: "str | None",
                           ) -> "tuple[str, str] | None":
    import shlex
    queue: list[tuple[str, str, list[str], bool, int, "str | None", bool]] = [
        (run, wd, [], False, 0, None, False)]
    budget = _OPT106_MAX_EXPANSIONS
    while queue:
        cmd, cwd, chain, via, depth, inh_env, inh_supplied = queue.pop(0)
        raw = _opt106_raw_segment_overrides(cmd)
        base_env = inh_env if inh_supplied else env_loader
        res = _resolve_run_leaves(cmd, cwd, scripts_by_dir, scripts_unreadable,
                                  chain=list(chain), walk_complete=walk_complete)
        segments: list[tuple[list[str], list[str]]] = []
        for u in res.unresolved:
            if u.get("kind") != "delegated":
                continue
            try:
                toks = shlex.split(str(u.get("segment") or ""), comments=True)
            except ValueError:
                continue
            segments.append((toks, list(u.get("chain") or [])))
        for lf in res.leaves:
            lf_toks = list(lf.get("tokens") or [])
            segments.append((lf_toks, list(lf.get("chain") or [])))
            op = _opt84_opaque_leaf(lf)
            if (op is not None and op[0] == "expand" and lf.get("wd") is not None
                    and budget > 0 and depth < _OPT82_MAX_SCRIPT_DEPTH):
                budget -= 1
                ov = _opt106_inline_override(lf_toks) or raw.get(tuple(lf_toks))
                child_env, child_sup = (ov if ov is not None
                                        else (inh_env, inh_supplied))
                queue.append((op[1], str(lf["wd"]), list(lf.get("chain") or []),
                              True, depth + 1, child_env, child_sup))
        for toks, seg_chain in segments:
            if toks[:1] == ["#"] or (toks and toks[0].startswith("#")):
                continue
            ov = raw.get(tuple(toks))
            if ov is None and seg_chain:
                ov = _opt106_override_for_chain(raw, str(seg_chain[0]))
            seg_env = ov[0] if ov is not None else base_env
            loader = _opt106_loader_in_tokens(toks, seg_env,
                                              via or bool(seg_chain))
            if loader is not None:
                return loader, " ".join(toks)
    return None


def _detect_runtime_ts_loader_steps(
    poles: list[dict[str, Any]], wf_docs: dict[str, Any],
    block: "dict[str, Any] | None", start_idx: int,
    seen: "set[tuple[str, str]] | None" = None,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    idx = start_idx
    seen = set() if seen is None else seen
    tal: dict[str, Any] = block if isinstance(block, dict) else {}
    scripts_by_dir = {str(k): v for k, v in (tal.get("package_scripts") or {}).items()
                      if isinstance(v, dict)}
    scripts_unreadable = frozenset(str(d) for d in
                                   (tal.get("package_scripts_unreadable") or []))
    walk_complete = tal.get("truncated") is False

    def _finite(v: Any) -> "float | None":
        try:
            x = float(v)
        except (TypeError, ValueError):
            return None
        return x if math.isfinite(x) else None

    def _defaults_wd(m: Any) -> Any:
        d = m.get("defaults") if isinstance(m, dict) else None
        r = d.get("run") if isinstance(d, dict) else None
        return r.get("working-directory") if isinstance(r, dict) else None

    for p in poles or []:
        if not isinstance(p, dict):
            continue
        wf = str(p.get("workflow_file") or "")
        job = str(p.get("job") or "")
        if not wf or not job or (wf, job) in seen:
            continue
        job_p50 = _finite(p.get("job_p50_s")) or 0.0
        steps = [s for s in (p.get("steps") or []) if isinstance(s, dict)]
        if job_p50 <= 0 or not steps:
            continue
        floor = max(_OPT83_MIN_STEP_S, _OPT83_MIN_SHARE * job_p50)
        cands = []
        for s in steps:
            d = _finite(s.get("p50_s"))
            name = str(s.get("step") or "").strip()
            if d is not None and name and d >= floor:
                cands.append((name, d))
        if not cands:
            continue
        doc = wf_docs.get(wf) if isinstance(wf_docs, dict) else None
        jobs = doc.get("jobs") if isinstance(doc, dict) else None
        hit = _opt83_match_yaml_job(jobs, job) if isinstance(jobs, dict) else None
        if hit is None:
            continue
        _yaml_key, spec = hit
        walk = job_walk(spec)
        by_name: dict[str, list[int]] = {}
        for i, lf in enumerate(walk.leaves):
            n = _opt79_yaml_step_display(lf.step)
            if n:
                by_name.setdefault(n, []).append(i)
        for name, p50 in sorted(cands, key=lambda c: -c[1]):
            idxs = by_name.get(name, [])
            if len(idxs) != 1:
                continue
            st = walk.leaves[idxs[0]].step
            run = st.get("run")
            if st.get("uses") or not isinstance(run, str):
                continue
            raw_wd = st.get("working-directory",
                            _defaults_wd(spec) if _defaults_wd(spec) is not None
                            else _defaults_wd(doc))
            env_values = [e.get("NODE_OPTIONS") for e in
                          (st.get("env"), spec.get("env"), doc.get("env"))
                          if isinstance(e, dict) and "NODE_OPTIONS" in e]
            if ("${{" in run or "${{" in str(raw_wd or "")
                    or any("${{" in str(v) for v in env_values[:1])
                    or _OPT83_CD_RE.search(run)):
                continue
            wd_raw = str(raw_wd or "").strip()
            wd = _opt82_norm_dir(raw_wd)
            wd = _posixpath.normpath(wd) if wd else ""
            if wd_raw.startswith(("/", "~")) or wd == ".." or wd.startswith("../"):
                continue
            wd = "" if wd == "." else wd
            env_loader = (_opt106_node_options_loader(env_values[0])
                          if env_values else None)
            found = _opt106_resolve_loader(run, wd, scripts_by_dir,
                                           scripts_unreadable, walk_complete,
                                           env_loader)
            if found is None:
                continue
            loader, command = found
            seen.add((wf, job))
            reason = (f"loader share not measured; the step's measured p50 of "
                      f"{p50:.1f}s is an upper bound")
            evidence = (
                f"Long-pole job `{job}` spends a measured p50 of {p50:.1f}s "
                f"({100.0 * p50 / job_p50:.0f}% of its {job_p50:.1f}s p50) in step "
                f"`{name}`, whose resolved command `{command}` runs TypeScript "
                f"through a runtime loader (`{loader}`). How much of the step the "
                "loader takes has not been measured.")
            measured = _measured_evidence(
                ["Job", "Step", "Step p50", "Job p50", "Loader"],
                [[f"`{job}`", f"`{name}`", f"{p50:.1f}s", f"{job_p50:.1f}s",
                  f"`{loader}`"]],
                (f"The step's {p50:.1f}s p50 bounds what removing runtime "
                 "transpilation can save; the loader's share is unmeasured."),
                "Profile one run before crediting any saving.",
            )
            idx += 1
            finding = _new_finding(
                "OPT106", "HIGH", "Runtime TypeScript Transpilation on the Long Pole",
                wf, job, evidence,
                "Measure first: profile one run of this step (`node --cpu-prof`, or "
                "one instrumented run) to learn the loader's self time. Then "
                "precompile the exact TypeScript surfaces once (or preload a cached "
                "transform) and add a guard that fails if any exercised path falls "
                "back to the runtime loader.",
                "opt106--runtime-typescript-transpilation-on-the-long-pole", idx,
                wc_p50=None, rm=None,
                size_note=(f"wall-clock saving: unsized ({reason}); "
                           f"runner-minute saving: unsized ({reason})"),
                realization="none", measured_evidence=measured,
            )
            finding["sizing_basis"] = "unmeasured_loader_share"
            finding["runtime_loader"] = loader
            finding["runtime_loader_command"] = command
            finding["runtime_loader_step"] = name
            finding["runtime_loader_step_p50_s"] = round(p50, 1)
            finding["runtime_loader_job_p50_s"] = round(job_p50, 1)
            out.append(finding)
            break
    return out


def _detect_go_cache_trim(
    pole_logs: list[dict[str, Any]], volume_by_workflow: dict[str, int | None],
    start_idx: int,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    idx = start_idx
    for entry in pole_logs:
        fact = entry.get("go_cache_trim")
        if not isinstance(fact, dict):
            continue
        seconds = fact.get("slowdown_s")
        fresh = fact.get("fresh_runs")
        old = fact.get("old_runs")
        job_seconds = entry.get("duration_s")
        if (not isinstance(seconds, (int, float)) or isinstance(seconds, bool)
                or seconds < _OPT112_MIN_SLOWDOWN_S
                or not isinstance(job_seconds, (int, float))
                or job_seconds <= 0 or seconds > job_seconds
                or not isinstance(fresh, list) or not isinstance(old, list)
                or len(fresh) < _OPT112_MIN_RUNS_PER_WINDOW
                or len(old) < _OPT112_MIN_RUNS_PER_WINDOW):
            continue
        workflow = str(entry.get("workflow_file") or "")
        job = str(entry.get("job") or "")
        runs = volume_by_workflow.get(workflow)
        sample = (f"{len(old)} old-archive vs {len(fresh)} fresh-archive sampled "
                  "runs of the same cache key")
        runner_min = (round(float(seconds) * runs / 60.0, 1)
                      if isinstance(runs, int) and not isinstance(runs, bool)
                      and runs > 0 else None)
        if runner_min is not None:
            runner_effect = (
                f"runner-minute saving: at most {runner_min:.1f}/month (median "
                f"slowdown from {sample} x {runs} workflow runs in 30 days; runs "
                "that restore an archive younger than five days save nothing)")
        elif isinstance(runs, int) and not isinstance(runs, bool) and runs <= 0:
            runner_effect = ("runner-minute saving: unsized (the 30-day volume "
                             "window holds no runs of this workflow)")
        else:
            runner_effect = ("runner-minute saving: unsized (30-day run volume for "
                             "this workflow is unavailable)")
        key = str(fact.get("cache_key") or "")
        fresh_median = float(fact.get("fresh_median_s") or 0.0)
        old_median = float(fact.get("old_median_s") or 0.0)
        evidence = (
            f"`{job}` restores the same exact Go build-cache archive (`{key}`) in "
            f"every compared run. Runs that restored it within five days of its "
            f"creation took a median {fresh_median:.0f}s; runs that restored it "
            f"after Go's five-day trim limit took a median {old_median:.0f}s, "
            f"{float(seconds):.0f}s slower ({sample})."
        )
        rows = [[f"`{job}`", label, f"{float(run.get('age_days') or 0.0):.1f} days",
                 f"{float(run.get('duration_s') or 0.0):.1f}s",
                 f"[job log]({run['url']})" if run.get("url") else "sampled job"]
                for label, group in (("fresh", fresh), ("old", old))
                for run in group if isinstance(run, dict)]
        measured = _measured_evidence(
            ["Job", "Archive", "Archive age at start", "Job wall", "Run"], rows,
            (f"Same cache key, median job wall {fresh_median:.1f}s while the archive "
             f"was younger than five days and {old_median:.1f}s after; the "
             f"{float(seconds):.1f}s difference is the measured trim loss."),
            "The difference compares sampled runs, not a before/after of the fix; "
            "confirm with the same job after adding the retention step.",
        )
        idx += 1
        finding = _new_finding(
            "OPT112", "HIGH", "Restored Go Build Cache Trimmed Before Reuse",
            workflow, job, evidence,
            "Touch every restored `GOCACHE` file immediately after setup and before "
            "the first Go command. Do not add a warm-up build: it can trim the other "
            "flag population instead. Preserve the cache key and test flags, then "
            "compare the same job before and after.",
            "opt112--restored-go-build-cache-trimmed-before-reuse", idx,
            wc_p50=float(seconds), rm=runner_min,
            size_note=(f"measured median slowdown {float(seconds):.1f}s per old-archive "
                       f"run; {runner_effect}"),
            realization="tail", measured_evidence=measured,
        )
        finding["sizing_basis"] = "measured"
        finding["go_cache_key"] = key
        finding["go_cache_archive_created_at"] = str(fact.get("archive_created_at") or "")
        finding["go_cache_slowdown_s"] = float(seconds)
        finding["go_cache_fresh_runs"] = len(fresh)
        finding["go_cache_old_runs"] = len(old)
        if isinstance(runs, int) and not isinstance(runs, bool):
            finding["workflow_runs_30d"] = runs
        out.append(finding)
    return out


_OPT13_VALIDATION_BUILD_LINE_RE = _re.compile(
    r"^[ \t]*(?:(?:pnpm|yarn|bun)(?:\s+run)?\s+"
    r"build(?::(?:ci[-:]?)?artifacts?)?|"
    r"npm\s+run\s+build(?::(?:ci[-:]?)?artifacts?)?|"
    r"(?:vite|next|nuxt|remix|astro|gatsby|ng|nest)\s+build"
    r"(?:\s+--[\w-]+(?:=\S+)?)*|"
    r"(?:webpack|rollup|rspack|turbopack|tsup|esbuild)(?:\s+--[\w-]+(?:=\S+)?)*|"
    r"(?:mvn|mvnw)\s+(?:[^\n]*\s)?package|"
    r"(?:gradle|gradlew)\s+(?:[^\n]*\s)?assemble)\s*$",
    _re.IGNORECASE,
)
_OPT13_SOURCE_OUTPUT_RE = _re.compile(
    r"\bnew\s+Worker\s*\(|\bworker_threads\b|\bchild_process\b|"
    r"\.(?:fork|spawn|exec|execFile|execSync)\s*\(|"
    r"\bimport\s+['\"](?:[^'\"]*/)?(?:dist|build|lib)/|"
    r"\bfrom\s+['\"](?:[^'\"]*/)?(?:dist|build|lib)/|"
    r"__dirname[^\n]*\.js['\"]",
    _re.IGNORECASE,
)
_OPT13_SOURCE_LITERAL_RE = _re.compile(r"""(['"])((?:(?!\1)[^\n\\]|\\.)*)\1|`([^`]*)`""")
_OPT13_OUTPUT_SEGMENT_RE = _re.compile(r"(?:^|[/\\])(?:dist|build|lib)(?:[/\\]|$)",
                                       _re.IGNORECASE)
_OPT13_INERT_CONFIG_PREFIX_RE = _re.compile(
    r"\b(?:outDir|outdir|outFile|outfile|distDir|ignores|ignorePatterns|exclude)"
    r"""\s*:\s*\[?\s*(?:(?:'[^'\n]*'|"[^"\n]*")\s*,\s*)*$""")


def _opt13_source_names_output(text: str) -> bool:
    for match in _OPT13_SOURCE_LITERAL_RE.finditer(text):
        body = match.group(2) if match.group(2) is not None else match.group(3) or ""
        if not _OPT13_OUTPUT_SEGMENT_RE.search(body):
            continue
        if match.group(3) is None:
            line_start = text.rfind("\n", 0, match.start()) + 1
            if _OPT13_INERT_CONFIG_PREFIX_RE.search(text[line_start:match.start()]):
                continue
        return True
    return False


_OPT13_CALL_START_RE = _re.compile(r"\b(?:require|import)\s*\(", _re.IGNORECASE)
_OPT13_COMPILED_PATH_RE = _re.compile(
    r"(?:^|[/\\'\"`(\s,])(?:dist|build|lib)[/\\]", _re.IGNORECASE,
)
_OPT13_SOURCE_SUFFIXES = frozenset({
    ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts",
})


def _opt13_run_directory(
    job: dict[str, Any], step: dict[str, Any], workflow: dict[str, Any] | None = None,
) -> str | None:
    value = step.get("working-directory")
    if value is None:
        defaults = job.get("defaults")
        run_defaults = defaults.get("run") if isinstance(defaults, dict) else None
        value = (run_defaults or {}).get("working-directory") \
            if isinstance(run_defaults, dict) else None
    if value is None and isinstance(workflow, dict):
        defaults = workflow.get("defaults")
        run_defaults = defaults.get("run") if isinstance(defaults, dict) else None
        value = (run_defaults or {}).get("working-directory") \
            if isinstance(run_defaults, dict) else None
    if value is None:
        return "."
    if not isinstance(value, str) or "${{" in value:
        return None
    from pathlib import PurePosixPath
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts:
        return None
    normalized = str(path)
    return normalized if normalized not in ("", ".") else "."


def _opt13_call_loads_compiled_output(text: str) -> bool:
    for match in _OPT13_CALL_START_RE.finditer(text):
        depth = 1
        quote = ""
        escaped = False
        end = match.end()
        for index in range(end, len(text)):
            char = text[index]
            if quote:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == quote:
                    quote = ""
                continue
            if char in ("'", '"', "`"):
                quote = char
            elif char == "/" and index + 1 < len(text) \
                    and text[index + 1] in ("/", "*"):
                return True
            elif char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0:
                    if _OPT13_COMPILED_PATH_RE.search(text[end:index]):
                        return True
                    break
        else:
            return True
    return False


def _opt13_validation_build_job(
    workflow_docs: dict[str, Any], affected_workflow: str, affected_job: str,
) -> dict[str, str] | None:
    doc = workflow_docs.get(affected_workflow)
    jobs = (doc or {}).get("jobs") if isinstance(doc, dict) else None
    if not isinstance(jobs, dict):
        return None
    affected_spec: dict[str, Any] | None = None
    for key, candidate in jobs.items():
        if not isinstance(candidate, dict):
            continue
        name = str(candidate.get("name") or key)
        static_name = _opt24_static_job_name(name) if "${{" in name else ""
        if (affected_job in {str(key), name}
                or (static_name and (affected_job == static_name
                                     or affected_job.startswith(static_name + " ")))):
            affected_spec = candidate
            break
    if affected_spec is None:
        return None
    run_steps = [step for step in (affected_spec.get("steps") or [])
                 if isinstance(step, dict) and isinstance(step.get("run"), str)]
    quality_dirs = {
        directory
        for step in run_steps
        for directory in [_opt13_run_directory(affected_spec, step, doc)]
        if directory is not None and any(
            _OPT13_QUALITY_COMMAND_RE.search(line)
            for line in str(step.get("run") or "").splitlines()
        )
    }
    if not quality_dirs:
        quality_dirs = {
            directory
            for step in run_steps
            for directory in [_opt13_run_directory(affected_spec, step, doc)]
            if directory is not None
        }
    if len(quality_dirs) != 1:
        return None
    affected_dir = next(iter(quality_dirs))
    for key, spec in jobs.items():
        if (not isinstance(spec, dict) or spec.get("if") is not None
                or spec.get("continue-on-error") not in (None, False)):
            continue
        name = str(spec.get("name") or key)
        static_name = _opt24_static_job_name(name) if "${{" in name else ""
        if (affected_job in {str(key), name}
                or (static_name and (affected_job == static_name
                                     or affected_job.startswith(static_name + " ")))):
            continue
        steps = [step for step in (spec.get("steps") or []) if isinstance(step, dict)]
        for step in steps:
            if (step.get("if") is not None
                    or step.get("continue-on-error") not in (None, False)):
                continue
            if (_opt13_run_directory(spec, step, doc) == affected_dir
                    and any(_OPT13_VALIDATION_BUILD_LINE_RE.fullmatch(line)
                            for line in str(step.get("run") or "").splitlines())):
                return {"workflow_file": str(affected_workflow), "job": name}
    return None


def _opt13_source_output_guard(root: "Path | None") -> dict[str, Any]:
    if root is None or not root.is_dir():
        return {"safe": False, "source_files_checked": 0,
                "reason": "repository source was unavailable"}
    checked = 0
    for path in root.rglob("*"):
        try:
            relative_parts = path.relative_to(root).parts
        except ValueError:
            return {"safe": False, "source_files_checked": checked,
                    "reason": "a source path escaped the repository root"}
        if (path.is_symlink() or not path.is_file()
                or path.suffix.lower() not in _OPT13_SOURCE_SUFFIXES
                or any(part in {".git", "node_modules", "dist", "build",
                                "test", "tests", "__tests__"} for part in relative_parts)
                or ".test." in path.name or ".spec." in path.name):
            continue
        try:
            if path.stat().st_size > 1_000_000:
                return {"safe": False, "source_files_checked": checked,
                        "reason": "a source file was too large to inspect"}
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return {"safe": False, "source_files_checked": checked,
                    "reason": "a source file could not be read"}
        checked += 1
        if (_OPT13_SOURCE_OUTPUT_RE.search(text)
                or _opt13_call_loads_compiled_output(text)
                or _opt13_source_names_output(text)):
            return {"safe": False, "source_files_checked": checked,
                    "reason": "source may load compiled output"}
    return {"safe": checked > 0, "source_files_checked": checked,
            "reason": "no compiled-output runtime consumer was found" if checked else
                      "no readable source file was available to inspect"}



def _stamp_runner_min_states(doc: dict[str, Any]) -> None:
    sources = doc.get("data_sources") if isinstance(doc.get("data_sources"), dict) else {}
    reason = ("no CI runs were sampled, so nothing measured its runner-minutes"
              if not sources.get("tiers_run")
              else "the run collection stopped before this finding was sized")
    for f in doc.get("findings") or []:
        if not isinstance(f, dict) or f.get("runner_min_no_effect_reason"):
            continue
        if (f.get("pattern") == "OPT21"
                and not isinstance(f.get("runner_min_saving"), (int, float))):
            f["runner_min_no_effect_reason"] = _OPT21_NO_RUNNER_MIN_EFFECT
            continue
        if "runner_min_saving" in f or f.get("runner_min_unsized_reason"):
            continue
        cfg = _SIZING.get(str(f.get("pattern") or "")) or {}
        if cfg.get("model") == "runner-min-only" and not cfg.get("hit_rate"):
            f["runner_min_no_effect_reason"] = (
                "the sizing model credits this fix no runner-minute saving")
        else:
            f["runner_min_unsized_reason"] = reason


def _closes_runner_min_states(fn):
    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        doc = fn(*args, **kwargs)
        if isinstance(doc, dict):
            _stamp_runner_min_states(doc)
        return doc
    return wrapper


_LIVE_GH_CLIENT_CLASS = GhClient


def _stamp_timing_sources(findings_doc: dict[str, Any], client: Any, repo: str,
                          wf_by_path: dict[str, Any], *,
                          runner: Callable[[list[str]], Any] | None = None,
                          which: Callable[[str], Any] | None = None) -> None:
    live = (isinstance(client, _LIVE_GH_CLIENT_CLASS)
            and not getattr(client, "_fixtures_dir", None)
            and not getattr(client, "_record_dir", None))
    run = runner or sling_source.run_sling
    stop_at = getattr(client, "stop_at", None)
    if stop_at is not None:             # sling's calls share the pass's time limit
        sling = run
        run = lambda argv: (sling(argv) if time.monotonic() < stop_at  # noqa: E731
                            else (None, ""))
    decision = sling_source.select_timing_source(
        repo, runner=run, which=which or shutil.which, live=live)
    pole_wfs: list[str] = []
    cp = findings_doc.get("pr_critical_path")
    for pole in (cp.get("poles") or []) if isinstance(cp, dict) else []:
        wf = wf_by_path.get(str((pole or {}).get("workflow_file") or ""))
        name = wf.get("name") if isinstance(wf, dict) else None
        if isinstance(name, str) and name and name not in pole_wfs:
            pole_wfs.append(name)
    findings_doc.update(sling_source.build_timing_sources(
        repo, decision, runner=run, workflows=pole_wfs))


