def _build_workflow_status_publishers(
    root: Path, parsed: list[tuple[str, dict, str]],
) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for rel, doc, raw in parsed:
        sources: list[tuple[str, str, list[Path], list[Path]]] = [(rel, raw, [], [])]
        for job in _jobs_from_doc(doc).values():
            if not isinstance(job, dict):
                continue
            for s in _steps(job):
                u = _uses(s).split("@")[0].strip()
                if _is_local_uses(u):
                    text = _LOCAL_ACTION_TEXT.get(u)
                    if text is None:
                        text = _read_local_action(root, u)
                    if text:
                        sources.append((u, text, _local_action_dirs(root, u, text), []))
        seen = {rel}
        i = 0
        while i < len(sources) and len(sources) < _MAX_STATUS_SOURCES:
            _src, text, action_dirs, rel_dirs = sources[i]
            i += 1
            cands = [(d, ref) for ref in _ACTION_PATH_SCRIPT_REF_RE.findall(text)
                     for d in action_dirs]
            cands += [(d, ref) for ref in _LOCAL_SCRIPT_REF_RE.findall(text)
                      for d in action_dirs + rel_dirs + [root]]
            for base, ref in cands:
                try:
                    label = os.path.relpath(os.path.normpath(base / ref), root)
                    path = _local_ref_path(root, "./" + label)
                    if label in seen or path is None or not path.is_file():
                        continue
                    seen.add(label)
                    sources.append((label.replace(os.sep, "/"),
                                    path.read_text(encoding="utf-8", errors="replace"),
                                    [], [path.parent]))
                except (OSError, ValueError):
                    continue
        if not any(_STATUS_POST_RE.search(t) for _s, t, _a, _r in sources):
            continue
        contexts, names = _status_contexts([t for _s, t, _a, _r in sources])
        entry: dict[str, Any] = {"sources": [s for s, _t, _a, _r in sources],
                                 "contexts": contexts}
        if names is not None:
            entry["names"] = names
        out[rel] = entry
    return out


def _reconcile_opt1_opt2(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    def _step_key(f: dict[str, Any]) -> tuple[str, Any, tuple[str, ...]]:
        return (f.get("workflow_file", ""), f.get("line"),
                tuple(f.get("affected_jobs") or []))
    opt1_by_step = {_step_key(f): f for f in findings if f.get("pattern") == "OPT1"}
    if not opt1_by_step:
        return findings
    out: list[dict[str, Any]] = []
    for f in findings:
        if f.get("pattern") == "OPT2":
            keeper = opt1_by_step.get(_step_key(f))
            if keeper is not None:
                keeper.setdefault("reconciled_with", []).append(f.get("pattern"))
                keeper["evidence"] = (
                    f"{keeper.get('evidence', '')} (same step also matched OPT2 "
                    "'uncached download'; reconciled to removal — caching an unused "
                    "install is moot, so the saving is credited once here)")
                continue  # superseded by OPT1's removal on the identical step
        out.append(f)
    return out


def _wf_jobs(doc: dict) -> dict[str, dict]:
    jobs = doc.get("jobs")
    return {str(k): v for k, v in jobs.items() if isinstance(v, dict)} if isinstance(jobs, dict) else {}


def _step_uses(step: dict) -> tuple[str, str] | None:
    uses = step.get("uses")
    if not isinstance(uses, str) or _is_local_uses(uses) or uses.startswith("docker://"):
        return None
    action, _, ref = uses.partition("@")
    return (action, ref) if action else None


def _declared_triggers(parsed: list[tuple[str, dict, str]]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for rel, doc, _raw in parsed:
        on = doc.get("on", doc.get(True))
        if isinstance(on, dict):
            events = [str(k) for k in on]
        elif isinstance(on, list):
            events = [str(e) for e in on]
        elif isinstance(on, str):
            events = [on]
        else:
            events = []
        out[rel] = sorted(set(events))
    return out


def _declared_push_scopes(
    parsed: list[tuple[str, dict, str]], default_branch: str | None,
) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for rel, doc, _raw in parsed:
        on = doc.get("on", doc.get(True))
        if not isinstance(on, dict) or "push" not in on:
            events = ([on] if isinstance(on, str) else on
                      if isinstance(on, list) else [])
            if "push" in events:
                out[rel] = ["unscoped"]
            continue
        config = on.get("push")
        if not isinstance(config, dict):
            out[rel] = ["unscoped"]
            continue
        has_tags = "tags" in config or "tags-ignore" in config
        has_branches = "branches" in config or "branches-ignore" in config
        scopes: list[str] = []
        if has_tags and not has_branches:
            scopes.append("tag_only")
        branches = config.get("branches")
        branch_values = ([branches] if isinstance(branches, str)
                         else branches if isinstance(branches, list) else [])
        if (default_branch and branch_values == [default_branch]
                and "branches-ignore" not in config):
            scopes.append("default_branch_only")
        if not scopes:
            scopes.append("filtered" if (has_tags or has_branches) else "unscoped")
        out[rel] = scopes
    return out


def _inherit_reusable_workflow_lanes(
    lanes: dict[str, list[str]], push_scopes: dict[str, list[str]],
    graph: dict[str, list[str]],
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    resolved = {path: set(values) for path, values in lanes.items()}
    scopes = {path: set(values) for path, values in push_scopes.items()}
    for _ in range(max(1, len(resolved))):
        changed = False
        for caller, children in graph.items():
            inherited = resolved.get(caller, set()) - {"workflow_call"}
            for child in children:
                if not inherited:
                    continue
                before = set(resolved.get(child, set()))
                after = (before - {"workflow_call"}) | inherited
                if after != before:
                    resolved[child] = after
                    changed = True
                scopes.setdefault(child, set()).update(scopes.get(caller, set()))
        if not changed:
            break
    return ({path: sorted(values) for path, values in resolved.items()},
            {path: sorted(values) for path, values in scopes.items() if values})


def _trigger_conditionality(parsed: list[tuple[str, dict, str]]) -> dict[str, str]:
    out: dict[str, str] = {}
    for rel, doc, _raw in parsed:
        on = doc.get("on", doc.get(True))
        if isinstance(on, str):
            on = {on: None}
        elif isinstance(on, list):
            on = {str(e): None for e in on}
        if not isinstance(on, dict):
            out[rel] = "not_pr_triggered"
            continue
        pr = None
        for key in ("pull_request", "pull_request_target"):
            if key in on:
                pr = on.get(key) or {}
                break
        if pr is None:
            out[rel] = "merge_group_scoped" if "merge_group" in on else "not_pr_triggered"
        elif isinstance(pr, dict) and ("paths" in pr or "paths-ignore" in pr):
            out[rel] = "path_scoped"
        elif isinstance(pr, dict) and ("branches" in pr or "branches-ignore" in pr):
            out[rel] = "branch_scoped"
        elif isinstance(pr, dict) and "types" in pr:
            out[rel] = "type_scoped"
        else:
            out[rel] = "unconditional"
    return out


def _cache_effective_paths(root: Path, parsed: list) -> dict:
    import posixpath

    def normal(value, windows, shell=False):
        value = str(value).strip().strip('"\'').replace("\\", "/")
        value = value.replace("${{ runner.temp }}", "@temp")
        home = r"^(?:~|\$HOME|\$\{HOME\})(?=/|$)" if shell else r"^~(?=/|$)"
        value = re.sub(home, "@home", value)
        if re.search(r"[$*?{};|&<>`]|^!", value):
            return None
        value = posixpath.normpath(value)
        return value.lower() if windows else value

    rc_unread = []
    try:
        rc = _read_config_text(root / ".bazelrc")
    except OSError:
        rc = ""
    if rc is None:  # present but not UTF-8 text: unknown, never "no option"
        rc, rc_unread = "", [".bazelrc not read (not UTF-8 text)"]
    result = {}
    for rel, doc, _raw in parsed:
        for job_id, job in (doc.get("jobs") or {}).items():
            if not isinstance(job, dict):
                continue
            runner = str(job.get("runs-on", ""))
            windows = "windows" in runner.lower()
            os_known = any(x in runner.lower() for x in ("ubuntu", "linux", "macos", "windows")) and "${{" not in runner
            options, unread = [], list(rc_unread)
            for line in rc.splitlines():
                line = line.split("#", 1)[0].strip()
                if not line:
                    continue
                if line.startswith(("import ", "try-import ")):
                    unread.append(".bazelrc import not read")
                if "--disk_cache=" not in line and "--repository_cache=" not in line:
                    continue
                if not re.match(r"^(?:common|build):?\s+", line):
                    unread.append(".bazelrc scoped or command-specific cache option not read")
                    continue
                options.append((line, False))
            steps = [step for step in (job.get("steps") or []) if isinstance(step, dict)]
            for step in steps:
                command = str(step.get("run", ""))
                for line in command.splitlines():
                    if re.match(r"^\s*bazel(?:isk)?\s+(?:build|test)\b", line):
                        options.append((line, True))
            paths = []
            for option, shell in options:
                option = option.replace("${{ runner.temp }}", "@temp")
                for raw in re.findall(r"--(?:disk_cache|repository_cache)=(\"[^\"]*\"|'[^']*'|\S+)",
                                      option):
                    quoted = raw[:1] in "\"'"
                    norm = (None if quoted and (len(raw) < 2 or raw[-1] != raw[0])
                            else normal(raw, windows, shell))
                    raw = raw[1:-1] if quoted and norm is not None else raw
                    if norm is None or not os_known:
                        unread.append("dynamic cache option or runner OS not read")
                    else:
                        paths.append((raw, norm))
            facts = []
            for step in steps:
                uses = str(step.get("uses", ""))
                if not re.match(r"^actions/cache@", uses):
                    continue
                name = step.get("name") or "Run " + uses
                if "${{" in str(name):
                    continue
                raw = str((step.get("with") or {}).get("path", ""))
                caches = [normal(x, windows) for x in raw.splitlines() if x.strip()]
                unknown = list(unread)
                if not caches or None in caches:
                    unknown.append("cache path not read")
                likely = None
                if caches and None not in caches and not unknown and os_known:
                    disjoint = [original for original, tool in paths
                                if all(tool != cache and not tool.startswith(cache + "/")
                                       and not cache.startswith(tool + "/") for cache in caches)]
                    if len(set(disjoint)) == 1:
                        likely = disjoint[0]
                facts.append({"step": str(name), "path": raw,
                              "likely_directory": likely, "not_read": sorted(set(unknown))})
            if facts:
                result.setdefault(rel, {})[str(job.get("name") or job_id)] = facts
    return result


@_confine_scan_reads
def scan(root: Path, catalog_path: Path, default_branch: str | None = None) -> dict[str, Any]:
    branch_source = "flag" if default_branch else None
    if default_branch is None:
        try:
            ref = subprocess.run(
                ["git", "-C", str(root), "symbolic-ref", "--short", "refs/remotes/origin/HEAD"],
                capture_output=True, text=True, timeout=2, check=False)
            if ref.returncode == 0 and ref.stdout.strip().startswith("origin/"):
                default_branch = ref.stdout.strip()[len("origin/"):]
                branch_source = "origin-head"
        except (OSError, subprocess.TimeoutExpired):
            pass
    catalog = load_catalog(catalog_path)
    catalog_by_id = {c.pattern: c for c in catalog}
    static_entries = [c for c in catalog if c.finding_class == "static"]
    structural_detected = {"OPT70", "OPT71", "OPT72", "OPT73", "OPT75", "OPT83",
                           "OPT84", "OPT85", "OPT104"}
    structural_without_detector = sorted(
        c.pattern for c in catalog
        if c.finding_class == "structural" and c.pattern not in structural_detected)

    files, scan_incomplete = _collect_workflow_files(root)
    scan_incomplete.extend(_out_of_tree_symlinks(root))
    parsed: list[tuple[str, dict, str]] = []
    for path in files:
        rel = path.relative_to(root).as_posix()
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            scan_incomplete.append({"path": rel, "kind": "workflow-unreadable",
                                    "reason": f"read failed: {e}"})
            continue
        try:
            doc = yaml.safe_load(raw) or {}
        except yaml.YAMLError as e:
            scan_incomplete.append({"path": rel, "kind": "workflow-unparseable",
                                    "reason": f"YAML parse: {e}"})
            continue
        if not isinstance(doc, dict):
            scan_incomplete.append({"path": rel, "kind": "workflow-not-mapping",
                                    "reason": "top-level is not a mapping"})
            continue
        parsed.append((rel, doc, raw))
    workflow_lanes = _declared_triggers(parsed)
    workflow_call_graph = _build_workflow_call_graph(parsed)
    workflow_lanes, workflow_push_scopes = _inherit_reusable_workflow_lanes(
        workflow_lanes, _declared_push_scopes(parsed, default_branch),
        workflow_call_graph)

    parallel_stats = parallel_steps_stats((rel, doc) for rel, doc, _raw in parsed)
    unreadable_jobs: dict[tuple[str, str], dict[str, Any]] = {}
    for mj in parallel_stats["malformed_jobs"]:
        kinds = "; ".join(MALFORMED_KINDS.get(k, k) for k in mj.get("reasons") or [])
        rec = {
            "path": mj["path"],
            "kind": "parallel-group-unread",
            "reason": (f"job `{mj['job']}`: {mj['count']} `parallel:` group(s) not "
                       f"read ({kinds}), so the steps inside were not read")}
        scan_incomplete.append(rec)
        unreadable_jobs[(mj["path"], mj["job"])] = rec

    findings: list[dict[str, Any]] = []
    opt46_aggregate_candidates: list[dict[str, Any]] = []
    finding_idx = 0

    global _GIT_HISTORY_LOCAL_ACTIONS, _GIT_HISTORY_LOCAL_SCRIPTS, _OPT102_ROOT
    _OPT102_ROOT = root
    _OPT9_JEST_NOTES_CACHE.clear()
    _GIT_HISTORY_LOCAL_ACTIONS = _index_local_git_actions(root, parsed)
    _GIT_HISTORY_LOCAL_SCRIPTS = _index_local_git_scripts(root, parsed)

    global _SUBMODULE_PATHS, _LFS_PATH_HINTS, _LOCAL_ACTION_TEXT
    _SUBMODULE_PATHS = _parse_gitmodules(_read_repo_file(root, ".gitmodules"))
    _LFS_PATH_HINTS = _parse_lfs_attributes(_read_repo_file(root, ".gitattributes"))
    _LOCAL_ACTION_TEXT = _index_local_action_text(root, parsed)

    unmatched_patterns: set[str] = {
        e.pattern for e in static_entries
        if e.pattern not in _DETECTORS
        and not (e.match or e.yaml_path)
        and e.pattern not in _NON_PERFILE_PATTERNS
    }

    repo_cache_saved_keys = _cache_saved_keys(doc for _rel, doc, _raw in parsed)
    type_aware_lint = _read_type_aware_lint(root)
    agent_local_loop = _agent_local_vitest_loop(root.resolve(), type_aware_lint)

    opt91_entry = catalog_by_id.get("OPT91")
    opt91_repo_settings = (_opt91_repo_settings(root)
                           if opt91_entry is not None else None)

    for rel, doc, raw in parsed:
        basename = Path(rel).name
        for entry in static_entries:
            fn = _DETECTORS.get(entry.pattern)
            if entry.pattern == "OPT61":
                hits = list(_detect_opt61(doc, raw, saved_keys=repo_cache_saved_keys, root=root))
            elif entry.pattern == "OPT32":
                hits = list(_detect_opt32(
                    doc, raw, root=root, default_branch=default_branch))
            elif entry.pattern == "OPT16":
                hits = list(_detect_opt16(doc, raw, package_scripts=type_aware_lint))
            elif entry.pattern == "OPT88":
                hits = _detect_opt88(doc, raw, package_state=type_aware_lint)
            elif entry.pattern == "OPT17":
                hits = _detect_opt17(doc, raw) + _opt17_health_hits(
                    doc, raw, workflow_lanes.get(rel, []), root, default_branch or "main")
            elif fn is not None:
                hits = list(fn(doc, raw))
            elif entry.match or entry.yaml_path:
                if entry.wf_name_filter and not re.search(entry.wf_name_filter, basename):
                    hits = []
                elif entry.wf_name_exclude and re.search(entry.wf_name_exclude, basename):
                    hits = []
                else:
                    hits = list(_declarative_hits(entry, doc, raw))
            else:
                continue
            if unreadable_jobs and entry.pattern in _ABSENCE_STEP_PATTERNS:
                hits = _hold_back_unreadable(entry.pattern, hits, rel, unreadable_jobs)
            for hit in hits:
                finding_idx += 1
                f = _emit(entry, hit, rel, finding_idx)
                f.update(hit.facts)
                f["workflow_lanes"] = workflow_lanes.get(rel, [])
                if workflow_push_scopes.get(rel):
                    f["workflow_push_scopes"] = workflow_push_scopes[rel]
                if entry.pattern == "OPT9" and "#" in hit.match_text:
                    f["opt9_tool"] = hit.match_text.rsplit("#", 1)[-1]
                snippet = hit.snippet or _raw_line(raw, hit.line)
                if snippet:
                    f["evidence_snippet"] = snippet
                findings.append(f)

        if opt91_entry is not None:
            opt91_hits = _detect_opt91_xcode_ci(doc, raw, opt91_repo_settings)
            if unreadable_jobs:
                opt91_hits = _hold_back_unreadable(
                    "OPT91", opt91_hits, rel, unreadable_jobs)
            for hit in opt91_hits:
                finding_idx += 1
                f = _emit(opt91_entry, hit, rel, finding_idx)
                f["pattern_class"] = "static"
                f.update(hit.facts)
                f["workflow_lanes"] = workflow_lanes.get(rel, [])
                if workflow_push_scopes.get(rel):
                    f["workflow_push_scopes"] = workflow_push_scopes[rel]
                snippet = hit.snippet or _raw_line(raw, hit.line)
                if snippet:
                    f["evidence_snippet"] = snippet
                findings.append(f)
        opt46_entry = catalog_by_id.get("OPT46")
        if opt46_entry is not None:
            opt46_hits = _detect_opt46_cancelled_aggregate(doc, raw)
            if unreadable_jobs:
                opt46_hits = _hold_back_unreadable(
                    "OPT46", opt46_hits, rel, unreadable_jobs)
            for hit in opt46_hits:
                finding_idx += 1
                f = _emit(opt46_entry, hit, rel, finding_idx)
                f["pattern_class"] = "static"
                f.update(hit.facts)
                f["workflow_lanes"] = workflow_lanes.get(rel, [])
                if workflow_push_scopes.get(rel):
                    f["workflow_push_scopes"] = workflow_push_scopes[rel]
                snippet = hit.snippet or _raw_line(raw, hit.line)
                if snippet:
                    f["evidence_snippet"] = snippet
                opt46_aggregate_candidates.append(f)

    opt96_held: list[dict] = []
    opt96_seeded: list[dict] = []
    cross_hits, cross_incomplete = _cross_workflow_hits(
        parsed, root, default_branch, branch_source, opt96_held, opt96_seeded)
    scan_incomplete.extend(cross_incomplete)
    for pat, wf, hit in cross_hits:
        entry = catalog_by_id.get(pat)
        if entry is None:
            continue
        finding_idx += 1
        f = _emit(entry, hit, wf, finding_idx)
        f.update(hit.facts)
        f["workflow_lanes"] = workflow_lanes.get(wf, [])
        if workflow_push_scopes.get(wf):
            f["workflow_push_scopes"] = workflow_push_scopes[wf]
        if hit.snippet:
            f["evidence_snippet"] = hit.snippet
        if pat == "OPT96":
            f["match_text"] = hit.match_text  # the cache family, as structured data
        if getattr(hit, "callers", None):
            f["callers"] = hit.callers  # OPT96 reader inside a reusable workflow
        findings.append(f)
    if any(f.get("pattern") == "OPT96" for f in findings):
        extra_opt96: dict[str, Any] = {"opt96_default_branch": {
            "name": default_branch, "source": branch_source or "assumed"}}
    else:
        extra_opt96 = {}
    if opt96_held:
        extra_opt96["opt96_unresolved"] = opt96_held
    if opt96_seeded:
        extra_opt96["opt96_seeded_readers"] = opt96_seeded

    opt19_hits, opt19_incomplete = _detect_opt19(root)
    scan_incomplete.extend(opt19_incomplete)
    for pat, wf, hit, total_s, me in opt19_hits:
        entry = catalog_by_id.get(pat)
        if entry is None:
            continue
        finding_idx += 1
        f = _emit(entry, hit, wf, finding_idx)
        f["wall_clock_p50_s"] = round(total_s, 1)
        f["runner_min_saving"] = None
        f["runner_min_unsized_reason"] = (
            "test source does not tie the sleeps to a workflow's monthly run count")
        f["tier"] = 1
        f["realization"] = "direct"
        f["measured_signal"] = hit.evidence
        f["measured_evidence"] = me
        findings.append(f)

    opt25_source_hits, opt25_source_incomplete = _detect_opt25_positional_splitters(root)
    scan_incomplete.extend(opt25_source_incomplete)
    opt25_source_hits.extend(("OPT25", rel, hit) for rel, doc, raw in parsed
                             for hit in _detect_opt25_builtin_shards(
                                 doc, raw, root, type_aware_lint))
    opt25_source_hits.extend(("OPT25", rel, hit) for rel, doc, raw in parsed
                             for hit in _detect_opt25_mutable_shard_timings(doc, raw))
    for pat, source_path, hit in opt25_source_hits:
        entry = catalog_by_id.get(pat)
        if entry is None:
            continue
        finding_idx += 1
        f = _emit(entry, hit, source_path, finding_idx)
        f.update(hit.facts)
        findings.append(f)

    opt16_source_hits, opt16_source_incomplete = _detect_opt16_test_binary_builds(root)
    scan_incomplete.extend(opt16_source_incomplete)
    for pat, source_path, hit in opt16_source_hits:
        entry = catalog_by_id.get(pat)
        if entry is None:
            continue
        finding_idx += 1
        f = _emit(entry, hit, source_path, finding_idx)
        f.update(hit.facts)
        findings.append(f)

    opt113_hits, opt113_incomplete = _detect_opt113(root)
    scan_incomplete.extend(opt113_incomplete)
    for pat, source_file, hit in opt113_hits:
        entry = catalog_by_id.get(pat)
        if entry is None:
            continue
        finding_idx += 1
        f = _emit(entry, hit, source_file, finding_idx)
        f.update(hit.facts)
        if hit.snippet:
            f["evidence_snippet"] = hit.snippet
        findings.append(f)

    findings = _reconcile_opt1_opt2(findings)

    held_back = [{"pattern": "OPT12", "path": rel, "job": job,
                  "reason": "first_step_inside_a_parallel_group"}
                 for rel, doc, _raw in parsed for job in _opt12_first_step_in_a_group(doc)]
    if held_back:
        parallel_stats["held_back"] = held_back
    extra: dict[str, Any] = dict(extra_opt96)
    rust_coverage_profile = _read_rust_coverage_profile(root, parsed)
    if rust_coverage_profile:
        extra["rust_coverage_profile"] = rust_coverage_profile
    jest_coverage = _jest_coverage_notes(parsed)
    if jest_coverage:
        extra["jest_coverage_notes"] = jest_coverage
    if parallel_steps_used(parallel_stats):
        extra["parallel_steps"] = parallel_stats
    matrix_setup_facts: dict[str, dict[str, dict[str, Any]]] = {}
    for rel, doc, _raw in parsed:
        _jobs, leg_counts, repeated_work, handoff_jobs = _opt14_setup_state(doc)
        leg_counts = {
            job: legs for job, legs in leg_counts.items()
            if job not in handoff_jobs and (rel, job) not in unreadable_jobs
        }
        if leg_counts:
            matrix_setup_facts[rel] = {
                job: {"legs": legs, "repeated": repeated_work.get(job, [])}
                for job, legs in sorted(leg_counts.items())
            }
    if matrix_setup_facts:
        extra["matrix_setup_facts"] = matrix_setup_facts

    return {
        **extra,
        "findings": findings,
        "scanned_workflows": len(files),
        "scan_incomplete": scan_incomplete,
        "workflow_triggers": workflow_lanes,
        "workflow_trigger_conditionality": _trigger_conditionality(parsed),
        "workflow_call_graph": workflow_call_graph,
        "workflow_job_graph": _build_workflow_job_graph(parsed),
        "workflow_status_publishers": _build_workflow_status_publishers(root, parsed),
        "workflow_names": {rel: " ".join(doc["name"].split()) for rel, doc, _raw in parsed
                           if isinstance(doc, dict) and isinstance(doc.get("name"), str)
                           and doc["name"].strip()},
        "test_runner_isolation": _read_test_runner_isolation(root),
        "cache_effective_paths": _cache_effective_paths(root, parsed),
        "type_aware_lint": type_aware_lint,
        **({"agent_local_vitest_loop": agent_local_loop} if agent_local_loop else {}),
        "catalog_patterns_total": len(catalog),
        "catalog_patterns_with_detector": len(static_entries) - len(unmatched_patterns),
        "catalog_patterns_without_detector": sorted(unmatched_patterns),
        "catalog_structural_patterns_without_detector": structural_without_detector,
        "opt46_aggregate_candidates": opt46_aggregate_candidates,
    }

def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--root", type=Path, required=True,
                   help="Path to the target repo's root (contains .github/workflows/).")
    p.add_argument("--out", type=Path, default=None)
    p.add_argument("--catalog", type=Path, default=None,
                   help="Catalog: the references/patterns/ directory or the compiled "
                        "optimization-patterns.md (default: bundled references/patterns/).")
    p.add_argument("--skill-commit-sha", default=None)
    p.add_argument("--commit-sha", default=None)
    p.add_argument("--repo", default=None)
    p.add_argument("--default-branch", default=None,
                   help="Default branch name; if omitted, read from the checkout's origin/HEAD, "
                        "else assume main/master.")
    p.add_argument("--audit-default-tip", action="store_true",
                   help="Fetch the audited repository's default branch first and, when the "
                        "checkout is behind, ahead or dirty, scan a clean temporary copy of "
                        "its tip; the checkout is not modified (issue #561). The static-only "
                        "path passes this; run.py does the same check itself.")
    args = p.parse_args(argv)

    catalog = args.catalog or (Path(__file__).resolve().parents[1]
                               / "references" / "patterns")
    t0 = time.time()
    with contextlib.ExitStack() as stack:
        freshness = None
        scan_root = args.root
        if args.audit_default_tip:
            from checkout_freshness import audited_tree, print_checkout_line
            tree, fresh = stack.enter_context(audited_tree(args.root, args.repo))
            if isinstance(fresh, str):
                print(f"ERROR: {fresh}. Stopping before the scan rather than auditing a "
                      "tree CI does not run: tell the user, and re-run from a checkout of "
                      "the default branch's tip.", file=sys.stderr)
                return 1
            freshness, scan_root = fresh, Path(tree)
            print_checkout_line(freshness, stream=sys.stderr)
        try:
            result = scan(scan_root, catalog, args.default_branch)
        except FileNotFoundError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return 1
    if freshness is not None:
        from checkout_freshness import stamp
        result["checkout_freshness"] = stamp(freshness)
        if freshness.get("status") == "tip" and not args.commit_sha:
            result["commit_sha"] = freshness.get("tip_sha")
    result["timings"] = {
        "static_scan_s": round(time.time() - t0, 2),
        "run_start_epoch": t0,
    }
    result["scanned_at"] = datetime.now(timezone.utc).isoformat()
    if args.skill_commit_sha:
        result["skill_commit_sha"] = args.skill_commit_sha
    if args.commit_sha:
        result["commit_sha"] = args.commit_sha
    if args.repo:
        result["repo"] = args.repo

    payload = json.dumps(result, indent=2) + "\n"
    if args.out:
        args.out.write_text(payload, encoding="utf-8")
    else:
        sys.stdout.write(payload)
    return 0


if __name__ == "__main__":
    from log_level import configure_logging  # STARSLING_LOG_LEVEL opt-in
    configure_logging()
    sys.exit(main())
