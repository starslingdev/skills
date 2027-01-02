def _detect_opt109(doc: dict, raw: str) -> list[Hit]:
    jobs = _jobs_from_doc(doc)
    needs_of = {name: _opt109_needs(job) for name, job in jobs.items()}
    dependants: dict[str, set[str]] = {name: set() for name in jobs}
    for name, needs in needs_of.items():
        for need in needs:
            dependants.setdefault(need, set()).add(name)
    hits: list[Hit] = []
    for job_name, job in jobs.items():
        if not isinstance(job, dict):
            continue
        condition = str(job.get("if") or "")
        if not _opt109_runs_on_healthy(condition) or len(needs_of[job_name]) < 2:
            continue

        upstream = _opt109_closure(job_name, needs_of)
        downstream = _opt109_closure(job_name, dependants)
        independent = set(jobs) - {job_name} - downstream
        if not independent <= upstream:
            continue

        executable = [step for step in _steps(job) if _run(step) or _uses(step)]
        reporting = [step for step in executable if not _opt108_setup_only(step)]
        if not reporting or not all(_opt109_report_step(step) for step in reporting):
            continue
        label = f"{job_name} {job.get('name') or ''}"
        if not (re.search(r"fail", label, re.I) or all(
                _OPT109_FAILURE_GATE_RE.search(str(step.get("if") or ""))
                for step in reporting)):
            continue

        terms = _opt109_condition_terms(condition) or []
        recommendation = "`if: failure() || cancelled()`"
        if "!cancelled()" in terms:
            recommendation += (" (or use `if: failure()` to keep the job's existing "
                               "exclusion of cancelled runs)")
        gates = sorted(name for name in jobs if job_name in needs_of[name])
        wall = (
            " The skip also removes the reporter's queue and run time from the "
            f"healthy path to {', '.join(f'`{g}`' for g in gates)}."
            if gates else " No merge-wait effect: no job waits on the reporter."
        )
        line = _line_of_in_job(raw, job_name, f"{job_name}:")
        hits.append(Hit(
            line=line,
            affected_jobs=[job_name],
            evidence=(
                f"job `{job_name}` needs every independent check but runs with "
                f"`if: {condition.strip()}` only to post or summarize failures, so "
                f"healthy runs still allocate its runner. Fix: use {recommendation}. "
                + _opt109_gate_advice(job_name, gates, jobs) + wall
                + " Bill effect: runner-minute saving: unsized (it saves the reporter's "
                "compute on healthy runs, but this static finding has no measured "
                "reporter compute or healthy-run share)."
            ),
            match_text=job_name,
            snippet=_block_lines(raw, line),
        ))
    return hits



_OPT31_INSTALL_RE = re.compile(
    r"playwright\s+install|apt-get\s+install|pip\s+install|npm\s+install\s+-g|"
    r"bunx\s+playwright\s+install", re.I)
_OPT31_GATE_RE = re.compile(r"secrets\.|env\.", re.I)
_OPT31_NEEDS_RESULT_RE = re.compile(
    r"needs(?:\.\*|\.[A-Za-z0-9_-]+|\[\s*['\"][^'\"]+['\"]\s*\])\.result",
    re.I,
)
_OPT31_EXPRESSION_RE = re.compile(r"\$\{\{.*?\}\}", re.S)
_OPT31_NEEDS_EXPRESSION_RE = re.compile(
    r"^\$\{\{\s*needs(?:\.\*|\.[A-Za-z0-9_-]+|"
    r"\[\s*['\"][^'\"]+['\"]\s*\])\.result\s*\}\}$",
    re.I | re.S,
)
_OPT31_EARLY_SETUP_RE = re.compile(
    r"^(?:actions/checkout|[^/@]+/setup-[^/@]+)@", re.I)
_OPT31_GATE_COMMANDS = frozenset({
    "printf", "echo", "test", "[", "[[", "exit", "false", "true", "set", ":",
    "case", "esac", "fi", "}",
})
_OPT31_GATE_KEYWORDS = frozenset({"if", "elif", "then", "else", "!", "{"})
_OPT31_DOUBLE_BRACKET_RE = re.compile(r"\[\[(.*?)\]\]")
_OPT31_FILE_TEST_RE = re.compile(r"(?:^|\s)!?\s*-[bcdefghkpLrsSuwxOGN](?=\s)")
_OPT31_COMMAND_SPLIT_RE = re.compile(r"\|\||&&|;;|;|\|")
_OPT31_SHELL_VAR_RE = re.compile(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)")
_OPT31_RUNNER_VARS = frozenset({"CI", "HOME"})
_OPT31_NEEDS_CHECK_FAIL_RE = re.compile(
    r"(?:^|\n)\s*(?:test\b|\[\[?|false\b)|\bexit\s+[1-9]\d*\b|"
    r"(?:\|\||&&)\s*(?:exit\s+[1-9]|false\b)",
    re.I,
)


def _opt31_env_keys(node: Any) -> set[str]:
    env = node.get("env") if isinstance(node, dict) else None
    return {str(k) for k in env} if isinstance(env, dict) else set()


def _opt31_run_defaults_movable(*nodes: Any) -> bool:
    for node in nodes:
        if not isinstance(node, dict):
            continue
        defaults = node.get("defaults")
        run = defaults.get("run") if isinstance(defaults, dict) else None
        if run is None:
            continue
        if not isinstance(run, dict):
            return False
        if run.get("working-directory") not in (None, ""):
            return False
        if run.get("shell") not in (None, "bash", "sh"):
            return False
    return True


def _opt31_builtin_only(run: str) -> bool:
    if any(token in run for token in ("$(", "`", "<", "\\\n")):
        return False
    for raw_line in run.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        spans = _OPT31_DOUBLE_BRACKET_RE.findall(line)
        if any(_OPT31_FILE_TEST_RE.search(" " + span + " ") for span in spans):
            return False
        line = _OPT31_DOUBLE_BRACKET_RE.sub("[[ ]]", line)
        for segment in _OPT31_COMMAND_SPLIT_RE.split(line):
            if "&" in re.sub(r"\d*>&\d", "", segment):
                return False
            words = segment.split()
            while words and words[0] in _OPT31_GATE_KEYWORDS:
                words = words[1:]
            if not words:
                continue
            if words[0] not in _OPT31_GATE_COMMANDS:
                return False
            if (words[0] in ("test", "[")
                    and _OPT31_FILE_TEST_RE.search(" ".join(words) + " ")):
                return False
    return True


def _opt31_tokens(install_line: str) -> set[str]:
    low = install_line.lower()
    if "playwright" in low:
        return {"playwright"}
    m = re.search(r"install\s+(.+)", install_line)
    if not m:
        return set()
    toks = {t for t in re.split(r"\s+", m.group(1).strip())
            if t and not t.startswith("-")}
    return toks


def _opt31_needs_result_check(step: dict, step_if: str | None,
                               job: dict, doc: dict) -> bool:
    run = _run(step)
    if not run or _uses(step) or step_if:
        return False
    continue_on_error = step.get("continue-on-error")
    if continue_on_error not in (None, False):
        return False
    if step.get("working-directory") not in (None, ""):
        return False
    if step.get("shell") not in (None, "bash", "sh"):
        return False
    if not _opt31_run_defaults_movable(doc, job):
        return False
    env = step.get("env") if isinstance(step.get("env"), dict) else {}
    dynamic_text = "\n".join((run, *(str(value) for value in env.values())))
    expressions = _OPT31_EXPRESSION_RE.findall(dynamic_text)
    if (not expressions
            or not all(_OPT31_NEEDS_EXPRESSION_RE.fullmatch(expr.strip())
                       for expr in expressions)):
        return False
    if not any(_OPT31_NEEDS_RESULT_RE.search(expr) for expr in expressions):
        return False
    script = _OPT31_EXPRESSION_RE.sub("needs_result", run)
    known_vars = (_opt31_env_keys(step) | _opt31_env_keys(job)
                  | _opt31_env_keys(doc) | _OPT31_RUNNER_VARS)
    for name in _OPT31_SHELL_VAR_RE.findall(script):
        if name not in known_vars and not name.startswith(("GITHUB_", "RUNNER_")):
            return False  # may come from an earlier step's $GITHUB_ENV
    if (not _opt31_builtin_only(script)
            or not _OPT31_NEEDS_CHECK_FAIL_RE.search(script)):
        return False
    return True


def _opt31_early_setup(step: dict, step_if: str | None) -> bool:
    uses = _uses(step)
    if not _OPT31_EARLY_SETUP_RE.search(uses):
        return False
    return not (step_if and _OPT31_NEEDS_RESULT_RE.search(step_if))


def _detect_opt31(doc: dict, raw: str) -> list[Hit]:
    hits: list[Hit] = []
    for job_name, job in _jobs_from_doc(doc).items():
        if not isinstance(job, dict):
            continue
        steps = _steps_with_if(job)
        result_checks = [
            i for i, (step, step_if) in enumerate(steps)
            if _opt31_needs_result_check(step, step_if, job, doc)
        ]
        if result_checks:
            first_check = min(result_checks)
            setup_names = [
                _uses(step).split("@", 1)[0]
                for step, step_if in steps[:first_check]
                if _opt31_early_setup(step, step_if)
            ]
            if setup_names:
                check = steps[first_check][0]
                label = str(check.get("name") or "needs-result check")
                line = (_line_of_in_job(raw, job_name, label)
                        or _line_of_in_job(raw, job_name,
                                           (_run(check).splitlines() or [""])[0].strip())
                        or 1)
                hits.append(Hit(
                    line=line,
                    affected_jobs=[job_name],
                    evidence=(
                        f"job `{job_name}` runs {', '.join(f'`{name}`' for name in setup_names)} "
                        f"before needs-result check `{label}`, so an unsuccessful dependency "
                        "pays checkout or toolchain setup before the check fails. Move the "
                        "needs-only result check before checkout and toolchain setup while "
                        "preserving its exact success predicate. Runner-minute effect: saving "
                        "the affected setup compute on unsuccessful dependency runs; not sized "
                        "until that run share and those setup steps are measured."
                    ),
                    match_text=job_name,
                    snippet=_block_lines(raw, line),
                ))
                continue
        for i, (s, s_if) in enumerate(steps):
            if "if" in s or s_if is not None:
                continue  # gated, on the step or on its enclosing group
            run = _run(s)
            if not _OPT31_INSTALL_RE.search(run):
                continue
            tokens = _opt31_tokens(run)
            if not tokens:
                continue
            consumer_if = next(
                (c_if for c, c_if in steps[i + 1:]
                 if c_if is not None and _OPT31_GATE_RE.search(c_if)
                 and any(tok in _run(c).lower() for tok in tokens)),
                None)
            if consumer_if is not None:
                first = (run.splitlines() or [""])[0].strip()
                hits.append(Hit(
                    line=_line_of_in_job(raw, job_name, first),
                    affected_jobs=[job_name],
                    evidence=(f"job `{job_name}` runs an unconditional install "
                              f"step (`{first[:60]}`) whose only consumer is a "
                              f"later step gated on `{consumer_if[:50]}` — "
                              f"the install runs even when the consumer is skipped"),
                    match_text=job_name,
                ))
                break  # one finding per job is enough
    return hits



def _is_status_aggregator(job: dict) -> bool:
    if not isinstance(job, dict):
        return False
    if any("alls-green" in _uses(s) for s in _steps(job)):
        return True
    try:
        text = yaml.safe_dump(job)
    except yaml.YAMLError:
        text = str(job)
    return bool(re.search(r"(?:to|from)JSON\(\s*needs\s*\)", text))


_CHANGE_DETECT_USES_RE = re.compile(r"dorny/paths-filter|tj-actions/changed-files", re.I)


def _is_change_detection_job(job: dict) -> bool:
    if not isinstance(job, dict):
        return False
    return any(_CHANGE_DETECT_USES_RE.search(_uses(s)) for s in _steps(job))


def _detect_opt33(doc: dict, raw: str) -> list[Hit]:
    on = doc.get("on") or doc.get(True)
    if not _on_includes(on, ("pull_request",)):
        return []
    hits: list[Hit] = []
    for job_name, job in _jobs_from_doc(doc).items():
        if not isinstance(job, dict):
            continue
        strategy = job.get("strategy") or {}
        has_matrix = isinstance(strategy, dict) and "matrix" in strategy
        has_services = bool(isinstance(job.get("services"), dict) and job.get("services"))
        is_test = bool(_TEST_NAME_RE.search(job_name))
        if not (has_matrix or has_services or is_test):
            continue
        if _is_status_aggregator(job):
            continue
        if _is_change_detection_job(job) and not (has_matrix or has_services):
            continue
        if not _job_runs_on_every_pr(on, job):
            continue
        jif = job.get("if")
        if isinstance(jif, str) and "draft" in jif:
            continue
        why = "matrix" if has_matrix else ("services" if has_services else "test job")
        scope = ("every PR that changes the workflow's filtered `paths:`"
                 if _on_has_paths_filter(on) else "every PR")
        hits.append(Hit(
            line=_line_of_in_job(raw, job_name, f"{job_name}:"),
            affected_jobs=[job_name],
            evidence=(f"expensive job `{job_name}` ({why}) runs on {scope} "
                      f"including drafts — no "
                      f"`if: github.event.pull_request.draft == false` gate"),
            match_text=job_name,
        ))
    return hits



_SCANNER_RE = re.compile(
    r"github/codeql-action|snyk/actions|returntocorp/semgrep|semgrep-action", re.I)

_OPT39_TOOLCHAIN_ACTIONS = {
    "go": re.compile(r"(?:^|/)setup-go@", re.I),
    "python": re.compile(r"(?:^|/)setup-python@", re.I),
    "rust": re.compile(
        r"(?:^|/)(?:rust-toolchain|setup-rust-toolchain)@", re.I),
}
_OPT39_TOOLCHAIN_COMMANDS = {
    "rust": re.compile(r"\brustup\s+toolchain\s+(?:install|add)\b", re.I),
}
_OPT39_LANGUAGE_NAME_RE = {
    "go": re.compile(r"(?:^|[^a-z])go(?:[^a-z]|$)", re.I),
    "python": re.compile(r"(?:python|\bpy\b)", re.I),
    "rust": re.compile(r"(?:rust|cargo)", re.I),
}
_OPT39_OPTIONAL_LANE_NAME_RE = re.compile(r"(?:contract|proof|conformance)", re.I)


def _opt39_job_languages(job_name: str, job: dict) -> list[str]:
    display = f"{job_name} {job.get('name') or ''}"
    languages: list[str] = []
    for language in _OPT39_TOOLCHAIN_ACTIONS:
        if (not _OPT39_LANGUAGE_NAME_RE[language].search(display)
                and not _OPT39_OPTIONAL_LANE_NAME_RE.search(display)):
            continue
        for step in _steps(job):
            if _opt39_step_gated_by_selector(job, step):
                continue
            uses = _uses(step)
            command = str(step.get("run") or "") if isinstance(step, dict) else ""
            action_re = _OPT39_TOOLCHAIN_ACTIONS.get(language)
            command_re = _OPT39_TOOLCHAIN_COMMANDS.get(language)
            if ((action_re is not None and action_re.search(uses))
                    or (command_re is not None and command_re.search(command))):
                languages.append(language)
                break
    return languages


_OPT39_OTHER_TOOLCHAIN_ACTIONS = {
    **_OPT39_TOOLCHAIN_ACTIONS,
    "node": re.compile(
        r"(?:^|/)(?:setup-node|setup-bun|setup-deno|pnpm/action-setup)@", re.I),
    "java": re.compile(r"(?:^|/)setup-java@", re.I),
    "dotnet": re.compile(r"(?:^|/)setup-dotnet@", re.I),
    "ruby": re.compile(r"(?:^|/)setup-ruby@", re.I),
}


def _opt39_other_language_lane(doc: dict, job_name: str, languages: list[str]) -> bool:
    for other_name, other in _jobs_from_doc(doc).items():
        if other_name == job_name or not isinstance(other, dict):
            continue
        for step in _steps(other):
            uses = _uses(step)
            command = str(step.get("run") or "") if isinstance(step, dict) else ""
            for language, action_re in _OPT39_OTHER_TOOLCHAIN_ACTIONS.items():
                if language in languages:
                    continue
                command_re = _OPT39_TOOLCHAIN_COMMANDS.get(language)
                if (action_re.search(uses)
                        or (command_re is not None and command_re.search(command))):
                    return True
    return False


_OPT39_CHANGED_FILE_LIST_RE = re.compile(
    r"(?:\bgit\s+diff\b[^\n]*--name-(?:only|status)"
    r"|\bgh\s+pr\s+diff\b[^\n]*--name-only"
    r"|\bpulls/[^\s/]+/files\b)")


def _opt39_step_selects_changed_files(step: object, output_name: str | None) -> bool:
    if not isinstance(step, dict):
        return False
    uses = _uses(step)
    if re.search(r"(?:^|/)(?:dorny/paths-filter|(?:tj-actions|step-security)/"
                 r"changed-files)@", uses, re.I):
        return True
    command = str(step.get("run") or "")
    if (_OPT39_CHANGED_FILE_LIST_RE.search(command)
            and (output_name is None
                 or ("GITHUB_OUTPUT" in command
                     and re.search(rf"\b{re.escape(output_name)}=", command)))):
        return True
    if re.search(r"(?:^|/)actions/github-script@", uses, re.I):
        with_doc = step.get("with")
        script = str(with_doc.get("script") or "") if isinstance(with_doc, dict) else ""
        if (re.search(r"(?:compareCommits|compareCommitsWithBasehead|pulls\.listFiles)",
                      script)
                and re.search(r"\bfiles?\b", script)
                and (output_name is None or re.search(
                    rf"\bsetOutput\s*\(\s*['\"]{re.escape(output_name)}['\"]", script))):
            return True
    return False


def _opt39_step_gated_by_selector(job: dict, step: object) -> bool:
    if not isinstance(step, dict):
        return False
    condition = str(step.get("if") or "")
    ids = re.findall(r"\bsteps\.([A-Za-z0-9_-]+)\.outputs\.", condition)
    if not ids:
        return False
    by_id = {str(other.get("id")): other for other in _steps(job)
             if isinstance(other, dict) and other.get("id")}
    for step_id in ids:
        source = by_id.get(step_id)
        if source is None:
            continue
        if (_opt39_step_selects_changed_files(source, None)
                or _uses(source).startswith("./")):
            return True
    return False


def _opt39_output_source_unreadable(upstream: dict, output_name: str) -> bool:
    outputs = upstream.get("outputs")
    value = outputs.get(output_name) if isinstance(outputs, dict) else None
    sources = re.findall(r"\bsteps\.([A-Za-z0-9_-]+)\.outputs\.([A-Za-z0-9_-]+)",
                         str(value or ""))
    by_id = {str(step.get("id")): step for step in _steps(upstream)
             if isinstance(step, dict) and step.get("id")}
    for step_id, key in sources:
        step = by_id.get(step_id)
        if step is None:
            return True
        uses = _uses(step)
        if uses:
            if re.search(r"(?:^|/)actions/github-script@", uses, re.I):
                with_doc = step.get("with")
                script = str(with_doc.get("script") or "") if isinstance(
                    with_doc, dict) else ""
                if re.search(rf"\bsetOutput\s*\(\s*['\"]{re.escape(key)}['\"]",
                             script):
                    continue
            return True
        if not re.search(rf"\b{re.escape(key)}=", str(step.get("run") or "")):
            return True
    return False


def _opt39_path_gate_state(doc: dict, job: dict) -> str:
    condition = str(job.get("if") or "").strip()
    if condition.startswith("${{") and condition.endswith("}}"):
        condition = condition[3:-2].strip()
    for alternative in condition.split("||") if "||" in condition else []:
        alternative = alternative.strip()
        if (re.fullmatch(r"github\.event_name\s*(?:==|!=)\s*(['\"])[^'\"]*\1",
                         alternative)
                and _opt96_condition_allows(alternative, "pull_request", "main")):
            return "ungated"
    references = re.findall(
        r"\bneeds\.([A-Za-z0-9_-]+)\.outputs\.([A-Za-z0-9_-]+)", condition)
    jobs = doc.get("jobs") if isinstance(doc.get("jobs"), dict) else {}
    state = "ungated"
    for upstream_name, output_name in references:
        upstream = jobs.get(upstream_name)
        if not isinstance(upstream, dict):
            continue
        if upstream.get("uses"):
            state = "unknown"
            continue
        if any(_opt39_step_selects_changed_files(step, output_name)
               or (isinstance(step, dict)
                   and re.search(r"(?:^|/)(?:dorny/paths-filter|(?:tj-actions|"
                                 r"step-security)/changed-files)@", _uses(step), re.I))
               for step in _steps(upstream)):
            return "gated"
        if _opt39_output_source_unreadable(upstream, output_name):
            state = "unknown"
    return state


def _opt39_trigger_path_language(pattern: str) -> str | None:
    if pattern.strip().startswith("!"):
        return None
    value = pattern.strip().lower().lstrip("/")
    if not value:
        return None
    base = value.rsplit("/", 1)[-1]
    if value.startswith(".github/workflows/"):
        return "shared"
    if (".go" in value or base in {"go.mod", "go.sum", "go.work", "go.work.sum"}):
        return "go"
    if (".rs" in value or value.startswith("crates/")
            or any(token in value for token in (
                "cargo.toml", "cargo.lock", "rust-toolchain", "rustfmt.toml",
                "clippy.toml"))):
        return "rust"
    if (".py" in value or any(token in value for token in (
            "pyproject.toml", "requirements", "poetry.lock", "uv.lock",
            "setup.py", "setup.cfg", "tox.ini"))):
        return "python"
    return None


def _opt39_trigger_is_language_scoped(on: object, languages: list[str]) -> bool:
    if not isinstance(on, dict):
        return False
    pull_request = on.get("pull_request")
    paths = pull_request.get("paths") if isinstance(pull_request, dict) else None
    if isinstance(paths, str):
        paths = [paths]
    if not isinstance(paths, list) or not paths:
        return False
    owners = [_opt39_trigger_path_language(str(path)) for path in paths]
    return all(owner == "shared" or owner in languages for owner in owners)


def _opt39_declared_input_map(
        doc: dict, on: object, languages: list[str]) -> tuple[list[str], list[str]] | None:
    if not isinstance(on, dict):
        return None
    pull_request = on.get("pull_request")
    workflow_paths = pull_request.get("paths") if isinstance(pull_request, dict) else None
    if isinstance(workflow_paths, str):
        workflow_paths = [workflow_paths]
    if (not isinstance(workflow_paths, list) or not workflow_paths
            or any(not isinstance(path, str) or path.strip().startswith("!")
                   for path in workflow_paths)):
        return None
    language_patterns: list[str] = []
    language_names = tuple(language.lower() for language in languages)
    for upstream_name, upstream in _jobs_from_doc(doc).items():
        if not isinstance(upstream, dict):
            continue
        for step in _steps(upstream):
            uses = _uses(step).lower()
            with_doc = step.get("with") if isinstance(step, dict) else None
            if "detect-scheduled-changes" not in uses or not isinstance(with_doc, dict):
                continue
            descriptor = " ".join((
                upstream_name, str(upstream.get("name") or ""),
                str(step.get("name") or ""), str(with_doc.get("proof-jobs") or ""),
            )).lower()
            if not any(language in descriptor for language in language_names):
                continue
            paths = with_doc.get("paths")
            if not isinstance(paths, str):
                continue
            candidates = [line.strip() for line in paths.splitlines() if line.strip()]
            if (not candidates or any(line.startswith("!") or "${{" in line
                                      for line in candidates)):
                continue
            language_patterns.extend(candidates)
    if not language_patterns:
        return None
    return (list(dict.fromkeys(language_patterns)),
            list(dict.fromkeys(str(path).strip() for path in workflow_paths)))


def _detect_opt39(doc: dict, raw: str) -> list[Hit]:
    on = doc.get("on") or doc.get(True)
    if not _pr_trigger_runs_every_pr(on):
        return []
    scope = ("every PR that changes the workflow's filtered `paths:`"
             if _on_has_paths_filter(on) else "every PR")
    has_paths_filter = "dorny/paths-filter" in raw
    hits: list[Hit] = []
    for job_name, job in _jobs_from_doc(doc).items():
        if not isinstance(job, dict):
            continue
        strategy = job.get("strategy") or {}
        matrix = strategy.get("matrix") if isinstance(strategy, dict) else None
        scanner_matrix = (isinstance(matrix, dict) and "language" in matrix
                          and any(_SCANNER_RE.search(_uses(s)) for s in _steps(job)))
        job_languages = _opt39_job_languages(job_name, job)
        if not scanner_matrix and not job_languages:
            continue
        jif = job.get("if")
        leg_gated = isinstance(jif, str) and ("needs." in jif or "matrix.language" in jif)
        language_path_gated = (job_languages and not scanner_matrix
                               and _opt39_path_gate_state(doc, job) != "ungated")
        if scanner_matrix and (has_paths_filter or leg_gated):
            continue
        if job_languages and (language_path_gated or _opt39_trigger_is_language_scoped(
                on, job_languages)):
            continue
        if job_languages and not _opt96_condition_allows(
                job.get("if"), "pull_request", "main"):
            continue
        declared_inputs = (_opt39_declared_input_map(doc, on, job_languages)
                           if job_languages and not scanner_matrix else None)
        if (job_languages and not scanner_matrix and declared_inputs is None
                and not _opt39_other_language_lane(doc, job_name, job_languages)):
            continue
        if scanner_matrix:
            evidence = (f"job `{job_name}` runs a `language` matrix scanner with no "
                        f"`dorny/paths-filter` gate — every language leg runs on "
                        f"{scope} regardless of which language changed")
            line = _line_of_in_job(raw, job_name, "language")
            facts = {"opt39_job_kind": "language-matrix"}
        else:
            language_text = ", ".join(job_languages)
            evidence = (
                f"job `{job_name}` installs the {language_text} toolchain for "
                f"{scope} with no changed-path job gate, so it also runs when "
                f"the pull request changes none of that language's inputs")
            line = _line_of_in_job(raw, job_name, f"{job_name}:")
            facts = {
                "opt39_job_kind": "per-language-toolchain",
                "opt39_languages": job_languages,
            }
            if declared_inputs is not None:
                facts["opt39_language_inputs"] = declared_inputs[0]
                facts["opt39_workflow_inputs"] = declared_inputs[1]
        hits.append(Hit(
            line=line,
            affected_jobs=[job_name],
            evidence=evidence,
            match_text=job_name,
            facts=facts,
        ))
    return hits



_CACHE_ACTION_RE = re.compile(r"(?:^|/)cache(?:/|@)|ccache-action|rust-cache", re.I)
_COMPILER_CACHE_RE = re.compile(r"\b(?:ccache|sccache)\b", re.I)
_ANALYSIS_CACHE_RE = re.compile(r"\b(?:STATICCHECK_CACHE|GOLANGCI_LINT_CACHE)\b", re.I)
_TEMP_CACHE_RE = re.compile(
    r"(?:RUNNER_TEMP|/tmp/)[^\s'\"]*(?:ccache|sccache|staticcheck|golangci)", re.I)
_REMOTE_COMPILER_CACHE_RE = re.compile(
    r"\b(?:SCCACHE_(?:BUCKET|ENDPOINT|REDIS|MEMCACHED|GCS_BUCKET|AZURE_CONNECTION_STRING|"
    r"WEBDAV_ENDPOINT)|CCACHE_REMOTE_STORAGE)\b", re.I)


def _cache_action_steps(job: dict) -> list[dict]:
    return [step for step in _steps(job)
            if isinstance(step, dict) and _CACHE_ACTION_RE.search(_uses(step))]


def _cache_paths(steps: list[dict]) -> list[str]:
    paths: list[str] = []
    for step in steps:
        values = step.get("with") if isinstance(step.get("with"), dict) else {}
        paths.extend(str(values.get("path") or "").splitlines())
    return [path.strip().casefold() for path in paths if path.strip()]


_CACHE_ENV_PATH_RE = re.compile(
    r"\$\{\{\s*env\.([A-Za-z_][A-Za-z0-9_]*)\s*\}\}", re.IGNORECASE)


def _resolved_cache_env_path(
    value: str, doc: dict, job: dict, step: dict,
) -> str | None:
    env: dict[str, str] = {}
    for scope in (doc.get("env"), job.get("env"), step.get("env")):
        if isinstance(scope, dict):
            env.update({str(name): str(item) for name, item in scope.items()})
    missing = False

    def replace(match: re.Match[str]) -> str:
        nonlocal missing
        name = match.group(1)
        if name not in env:
            missing = True
            return match.group(0)
        return env[name]

    resolved = _CACHE_ENV_PATH_RE.sub(replace, value)
    return None if missing else resolved


def _cache_saved_keys(docs: Iterable[dict]) -> list[str]:
    keys: list[str] = []
    for doc in docs:
        for job in _jobs_from_doc(doc).values():
            if not isinstance(job, dict):
                continue
            for step in _cache_action_steps(job):
                uses = _uses(step)
                if re.search(r"(?:^|/)cache/restore@", uses, re.IGNORECASE):
                    continue
                values = step.get("with") if isinstance(step.get("with"), dict) else {}
                key = str(values.get("key") or "").strip()
                if key:
                    keys.append(_normalized_actions_expression(key))
    return keys


def _job_env_blob(job: dict, doc: dict | None = None) -> str:
    envs = [doc.get("env") if isinstance(doc, dict) else None,
            job.get("env"), *(step.get("env") for step in _steps(job))]
    return "\n".join(
        f"{key}={value}"
        for env in envs if isinstance(env, dict)
        for key, value in env.items()
    )


def _size_mib(value: str) -> float | None:
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([kmgt])(?:i?b)?\s*", value,
                         re.IGNORECASE)
    if match is None:
        return None
    scale = {"k": 1 / 1024, "m": 1, "g": 1024, "t": 1024 ** 2}
    return float(match.group(1)) * scale[match.group(2).casefold()]


def _normalized_actions_expression(value: str) -> str:
    return re.sub(
        r"\$\{\{(.*?)\}\}",
        lambda match: "${{" + re.sub(r"\s+", "", match.group(1)) + "}}",
        value,
        flags=re.DOTALL,
    )


def _compiler_cache_has_remote_backend(job: dict, doc: dict | None = None) -> bool:
    envs = [doc.get("env") if isinstance(doc, dict) else None,
            job.get("env"), *(step.get("env") for step in _steps(job))]
    names = "\n".join(
        str(key) for env in envs if isinstance(env, dict) for key in env
    )
    return bool(_REMOTE_COMPILER_CACHE_RE.search(names)
                or _REMOTE_COMPILER_CACHE_RE.search(_job_run_blob(job)))


def _buildkit_cache_invocations(job: dict) -> list[str]:
    invocations: list[str] = []
    for step in _steps(job):
        run = _run(step).strip()
        if run:
            invocations.append(run)
        if not re.search(r"(?:^|/)build-push-action@", _uses(step), re.I):
            continue
        values = step.get("with") if isinstance(step.get("with"), dict) else {}
        parts: list[str] = []
        for key in ("cache-from", "cache-to"):
            value = values.get(key)
            if value is not None:
                parts.extend(f"{key} {line.strip()}" for line in str(value).splitlines()
                             if line.strip())
        if parts:
            invocations.append("\n".join(parts))
    return invocations


def _normalized_cache_path(value: object) -> str | None:
    path = _normalized_actions_expression(str(value).strip()).replace("\\", "/")
    if not path or any(char in path for char in "*?[]"):
        return None
    while "//" in path:
        path = path.replace("//", "/")
    return path.rstrip("/").casefold() or "/"


def _cache_path_covers(saved: object, source: object) -> bool:
    saved_path = _normalized_cache_path(saved)
    source_path = _normalized_cache_path(source)
    return bool(saved_path and source_path
                and (source_path == saved_path or source_path.startswith(saved_path + "/")))


def _docker_cache_mount_targets(docker_text: str) -> set[str]:
    targets: set[str] = set()
    for match in re.finditer(r"--mount\s*=\s*([^\s\\]+)", docker_text, re.IGNORECASE):
        options = match.group(1)
        if not re.search(r"(?:^|,)type=cache(?:,|$)", options, re.IGNORECASE):
            continue
        target = re.search(r"(?:^|,)(?:target|dst|destination)=([^,]+)", options,
                           re.IGNORECASE)
        if target is not None:
            normalized = _normalized_cache_path(target.group(1))
            if normalized:
                targets.add(normalized)
    return targets


def _literal_truthy(value: object) -> bool:
    return isinstance(value, bool) and value or (
        isinstance(value, str) and value.strip().casefold() in {"true", "yes", "on", "1"})


def _buildkit_mount_persisted(
    job: dict, root: Path, dockerfile: Path, mount_targets: set[str],
) -> bool:
    saved_paths = _cache_paths(_cache_action_steps(job))
    if not saved_paths or not mount_targets:
        return False
    for step in _steps(job):
        if not re.search(r"(?:^|/)buildkit-cache-dance@", _uses(step), re.IGNORECASE):
            continue
        values = step.get("with") if isinstance(step.get("with"), dict) else {}
        if _literal_truthy(values.get("skip-extraction")):
            continue
        cache_map = values.get("cache-map")
        if cache_map is not None and str(cache_map).strip():
            try:
                mapping = yaml.safe_load(str(cache_map))
            except yaml.YAMLError:
                continue
            if not isinstance(mapping, dict):
                continue
            persisted_targets: set[str] = set()
            for source, destination in mapping.items():
                if isinstance(destination, dict):
                    destination = (destination.get("target") or destination.get("dst")
                                   or destination.get("destination"))
                target = _normalized_cache_path(destination)
                if target in mount_targets and any(
                        _cache_path_covers(saved, source) for saved in saved_paths):
                    persisted_targets.add(target)
            if mount_targets <= persisted_targets:
                return True
            continue

        configured = str(values.get("dockerfile") or "Dockerfile").strip()
        if "${{" in configured:
            continue
        configured_path = (root / configured).resolve()
        if configured_path != dockerfile.resolve():
            continue
        cache_dir = str(values.get("cache-dir") or "").strip()
        if cache_dir and any(_cache_path_covers(saved, cache_dir) for saved in saved_paths):
            return True
        if not cache_dir and all(
                any(_cache_path_covers(saved, target) for saved in saved_paths)
                for target in mount_targets):
            return True
    return False


def _uses_persistent_remote_builder(job: dict) -> bool:
    for step in _steps(job):
        if not re.search(r"(?:^|/)setup-buildx-action@", _uses(step), re.I):
            continue
        values = step.get("with") if isinstance(step.get("with"), dict) else {}
        if (str(values.get("driver") or "").strip().casefold() == "remote"
                and str(values.get("endpoint") or "").strip()):
            return True
    return False


def _static_cache_family(
    *values: object,
    cache_key: object = "",
    cache_paths: object = (),
) -> str:
    families = (
        "sccache", "ccache", "staticcheck", "golangci", "buildkit",
        "jest", "playwright", "pnpm", "turbo", "cargo", "npm",
        "maven", "go",
    )
    key_text = str(cache_key or "").casefold()
    key_literal_prefix = key_text.partition("${{")[0]
    key_tokens = [
        token.strip("._-")
        for token in re.findall(r"[a-z][a-z0-9_.]*", key_literal_prefix)
    ]
    key_tokens = [token for token in key_tokens if token]
    if isinstance(cache_paths, (list, tuple, set)):
        path_values = list(cache_paths)
    else:
        path_values = [cache_paths]
    path_tokens = [
        token.strip("._-")
        for path in path_values
        for token in re.findall(r"[a-z][a-z0-9_.]*", str(path or "").casefold())
    ]
    path_tokens = [token for token in path_tokens if token]
    ignored = {
        "arm64",
        "build", "cache", "ci", "dependencies", "deps", "github", "home",
        "key", "keys", "latest", "linux", "macos", "repository", "restore",
        "runner", "sha", "shared", "ubuntu", "windows", "x64",
    }
    texts = [str(value or "").casefold() for value in values]
    for text in texts:
        for family in families:
            if re.search(rf"(?<![a-z0-9]){re.escape(family)}(?![a-z0-9])", text):
                return family
    for token in key_tokens:
        if token in families:
            return token
    for token in reversed(path_tokens):
        if (token in key_tokens
                and token not in ignored
                and not re.fullmatch(r"v\d+(?:[._-]\d+)*", token)):
            return token
    for token in key_tokens:
        if (token not in ignored
                and not re.fullmatch(r"v\d+(?:[._-]\d+)*", token)):
            return token
    text = " ".join(texts)
    without_expressions = re.sub(r"\$\{\{.*?\}\}", " ", text)
    tokens = re.findall(r"[a-z][a-z0-9_.]*", without_expressions)
    for token in tokens:
        token = token.strip("._-")
        if (token and token not in ignored
                and not re.fullmatch(r"v\d+(?:[._-]\d+)*", token)):
            return token
    return "declared-cache"


_BUN_CACHE_ENV = "BUN_INSTALL_CACHE_DIR"
_BUN_CACHE_DEFAULT = "~/.bun/install/cache"
_BUN_INSTALL_RE = re.compile(r"^\s*(bun[ \t]+(?:install|i|ci))(?=\s|$)")
_BUN_PERSIST_ACTION_RE = re.compile(r"sticky-?disk", re.I)


def _bun_literal_dir(value: object, cwd: str = ".") -> str | None:
    if not isinstance(value, str) or not value or re.search(r"[\n\r\$`%*?\[\]{}]", value):
        return None
    path = value.strip().replace("\\", "/")
    if not path or (path.startswith("~") and not path.startswith("~/")):
        return None
    if path.startswith(("/", "~/")) or re.match(r"^[A-Za-z]:/", path):
        return posixpath.normpath(path)
    return posixpath.normpath(posixpath.join(cwd, path))


def _bun_config_cache_dir(root: Path, cwd: str) -> str | None:
    for directory in dict.fromkeys((root / cwd, root)):
        path = directory / "bunfig.toml"
        try:
            path.lstat()
            text = _read_config_text(path)
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            return None
        if text is None:
            return None
        try:
            import tomllib
        except ImportError:  # Older supported Python cannot safely parse this config.
            return None
        try:
            install = tomllib.loads(text).get("install", {})
        except tomllib.TOMLDecodeError:
            return None
        if not isinstance(install, dict):
            return None
        cache = install.get("cache", {})
        if not isinstance(cache, dict) or cache.get("disable") is True:
            return None
        if "dir" not in cache:
            return ""
        return _bun_literal_dir(cache.get("dir"), cwd)
    return ""


def _bun_home_path_covers(saved: str, source: str) -> bool:
    if not source.startswith("~/") or not (
            saved.startswith("/") or re.match(r"^[a-z]:/", saved, re.I)):
        return False
    parts = source[2:].split("/")
    return any(saved.casefold().endswith("/" + "/".join(parts[:count]).casefold())
               for count in range(1, len(parts) + 1))


def _bun_missing_cache(doc: dict, job: dict, root: Path,
                       cache_paths: list[str]) -> tuple[str, str] | None:
    if _is_self_hosted(job):
        return None
    saved = [_bun_literal_dir(path) for path in cache_paths]
    for step in _steps(job):
        uses = _uses(step)
        if uses.startswith("./"):
            return None  # A local action may persist the cache itself.
        values = step.get("with") if isinstance(step.get("with"), dict) else {}
        if _BUN_PERSIST_ACTION_RE.search(uses) and values.get("path") is not None:
            saved.extend(_bun_literal_dir(line.strip())
                         for line in str(values.get("path")).splitlines() if line.strip())
    if None in saved:
        return None
    for step in _steps(job):
        run = _run(step)
        if ("GITHUB_ENV" in run or "BUN_INSTALL" in run or "XDG_CACHE_HOME" in run
                or "bunfig.toml" in run
                or re.search(r"(?:^|[;&\n])\s*(?:cd|pushd|Set-Location)\s", run)):
            return None
        for line in run.splitlines():
            install = _BUN_INSTALL_RE.match(line)
            if not install:
                continue
            if re.search(r"(?:^|\s)(?:--config|--cwd|--no-cache|--help|-h|-g|--global)"
                         r"(?:[=\s]|$)", line) or re.search(r"[\$`\\]", line):
                continue
            cwd = _script_working_directory(job, step, doc)
            cwd = _bun_literal_dir(cwd)
            if (cwd is None or cwd.startswith(("/", "~")) or ":" in cwd
                    or ".." in cwd.split("/") or not _inside_scan_root(root / cwd)):
                continue
            env: dict[str, object] = {}
            for scope in (doc.get("env"), job.get("env"), step.get("env")):
                if isinstance(scope, dict):
                    env.update({str(name): value for name, value in scope.items()})
            configured = _bun_config_cache_dir(root, cwd)
            if _BUN_CACHE_ENV in env:
                source = _bun_literal_dir(env[_BUN_CACHE_ENV], cwd)
            elif configured != "":
                source = configured
            elif "BUN_INSTALL" in env:
                base = _bun_literal_dir(env["BUN_INSTALL"], cwd)
                source = None if base is None else posixpath.join(base, "install/cache")
            elif "XDG_CACHE_HOME" in env:
                base = _bun_literal_dir(env["XDG_CACHE_HOME"], cwd)
                source = None if base is None else posixpath.join(base, ".bun/install/cache")
            else:
                source = _BUN_CACHE_DEFAULT
            if source is None:
                continue
            modules = posixpath.normpath(posixpath.join(cwd, "node_modules"))
            if any(_cache_path_covers(path, source) or _cache_path_covers(path, modules)
                   or _bun_home_path_covers(path, source) for path in saved):
                continue
            return install.group(1), source
    return None


def _detect_opt61(
    doc: dict, raw: str, *, saved_keys: list[str] | None = None, root: Path | None = None,
) -> list[Hit]:
    hits: list[Hit] = []
    if saved_keys is None:
        saved_keys = _cache_saved_keys([doc])
    for job_name, job in _jobs_from_doc(doc).items():
        if not isinstance(job, dict):
            continue
        cache_steps = _cache_action_steps(job)
        cache_paths: list[str] = []
        cache_paths_by_step: dict[int, list[str]] = {}
        unknown_env_cache_names: set[str] = set()
        for cache_step in cache_steps:
            step_cache_paths: list[str] = []
            values = (cache_step.get("with")
                      if isinstance(cache_step.get("with"), dict) else {})
            for raw_path in str(values.get("path") or "").splitlines():
                if not raw_path.strip():
                    continue
                resolved = _resolved_cache_env_path(raw_path.strip(), doc, job, cache_step)
                if resolved is None:
                    step_cache_paths.append(raw_path.strip().casefold())
                    unknown_env_cache_names.update(
                        name.casefold()
                        for name in _CACHE_ENV_PATH_RE.findall(raw_path))
                else:
                    step_cache_paths.extend(
                        line.strip().casefold()
                        for line in resolved.splitlines() if line.strip())
            cache_paths.extend(step_cache_paths)
            cache_paths_by_step[id(cache_step)] = step_cache_paths
        blob = "\n".join((_job_run_blob(job), _job_env_blob(job, doc)))
        reasons: list[tuple[str, str, str]] = []
        bun = _bun_missing_cache(doc, job, root, cache_paths) if root is not None else None
        if bun is not None:
            command, path = bun
            hits.append(Hit(
                line=_line_of_in_job(raw, job_name, command),
                affected_jobs=[job_name],
                evidence=(f"job `{job_name}` runs `{command}` without a cache action "
                          f"covering Bun's install cache at `{path}`"),
                match_text=command,
                facts={"static_cache_lint": True, "cache_family": "bun",
                       "bun_install_cache_missing": True},
            ))

        for step in cache_steps:
            values = step.get("with") if isinstance(step.get("with"), dict) else {}
            key = str(values.get("key") or "").strip()
            restore = [line.strip() for line in
                       str(values.get("restore-keys") or "").splitlines() if line.strip()]
            rolling_key = re.search(r"github\.(?:sha|run_id|run_number)", key, re.I)
            if key and restore and rolling_key and not any(
                    saved_key.startswith(_normalized_actions_expression(prefix))
                    for prefix in restore for saved_key in saved_keys):
                reasons.append((
                    "restore-keys",
                    "none of its `restore-keys` can restore the rolling saved-key "
                    "family on a later edit",
                    _static_cache_family(
                        cache_key=key,
                        cache_paths=cache_paths_by_step.get(id(step), [])),
                ))
            size = values.get("max-size") or values.get("max_size")
            mib = _size_mib(str(size)) if size is not None else None
            if mib is not None and mib <= 64:
                reasons.append((
                    str(size),
                    f"its compiler-cache size limit is only {size} and may churn before "
                    "the next reuse",
                    _static_cache_family(
                        _uses(step),
                        cache_key=key,
                        cache_paths=cache_paths_by_step.get(id(step), [])),
                ))

        for match in re.finditer(
                r"\bCCACHE_MAXSIZE\s*=\s*([^\s;&]+)|\bccache\s+-M\s+([^\s;&]+)",
                blob, re.IGNORECASE):
            value = match.group(1) or match.group(2)
            mib = _size_mib(value)
            if mib is not None and mib <= 64:
                reasons.append((
                    match.group(0),
                    f"its compiler-cache size limit is only {value} and may churn before "
                    "the next reuse",
                    "ccache",
                ))

        temp = _TEMP_CACHE_RE.search(blob)
        cache_path_text = "\n".join(cache_paths)
        cache_dir_names = {
            "ccache_dir", "sccache_dir", "staticcheck_cache", "golangci_lint_cache",
        }
        base_env: dict[str, str] = {}
        for scope in (doc.get("env"), job.get("env")):
            if isinstance(scope, dict):
                base_env.update({str(name).casefold(): str(value).strip()
                                 for name, value in scope.items()})
        assignment_re = re.compile(
            r"\b(CCACHE_DIR|SCCACHE_DIR|STATICCHECK_CACHE|GOLANGCI_LINT_CACHE)"
            r"\s*=\s*([^\s;&]+)", re.IGNORECASE)
        direct_compiler_re = re.compile(
            r"(?:^|[\s;&|])(ccache|sccache)(?=\s|$)", re.IGNORECASE)
        compiler_cache_consumer_re = re.compile(
            r"(?:^|[\s;&|`$(])(?:"
            r"cargo\s+(?:\+\S+\s+)?(?:build|test|check|bench|doc|hack|"
            r"llvm-cov|run|xtask)\b|"
            r"cargo\s+(?:\+\S+\s+)?nextest\s+run\b|"
            r"cargo\s+(?:\+\S+\s+)?clippy\b"
            r"(?![^;&|]*(?:--version|-V)(?:\s|$))|"
            r"cross\s+(?:build|test|check|bench)\b|"
            r"cmake\s+--build\b|meson\s+compile\b|make\b|ninja\b|"
            r"bazel(?:isk)?\s+(?:build|test)\b|"
            r"(?:just|task)[ \t]+(?![ \t]|-)\S+|"
            r"npm\s+(?:run|exec|test|start)\b|"
            r"(?:pnpm|yarn|bun)[ \t]+(?![ \t]|-)"
            r"(?!(?:version|help|info|list|config|cache)\b)\S+|"
            r"rustc[ \t]+(?![ \t]|(?:--version|-Vv?|--print|--explain)"
            r"(?:[ \t]|$))|"
            r"(?:python(?:3(?:\.\d+)?)?|bash|sh)[ \t]+"
            r"(?:-[A-Za-z]+[ \t]+)*[^\s;&|]+\.(?:py|sh|js|ts)\b|"
            r"(?:\./|\$GITHUB_WORKSPACE/|"
            r"\$\{\{\s*github\.workspace\s*\}\}/|"
            r"(?:scripts?|ci|tools?)/)\S+"
            r")",
            re.IGNORECASE,
        )
        analysis_command_re = re.compile(
            r"(?:^|[\s;&|])(?:staticcheck|golangci-lint)(?=\s|$)", re.IGNORECASE)

        def consumes_directory(name: str, command: str, env: dict[str, str]) -> bool:
            if not command.strip() or "$GITHUB_ENV" in command:
                return False
            if name in {"ccache_dir", "sccache_dir"}:
                family = name.removesuffix("_dir")
                direct = direct_compiler_re.search(command)
                if direct:
                    return family == direct.group(1).casefold()
                env_text = "\n".join(f"{key}={value}" for key, value in env.items())
                if family not in env_text.casefold():
                    return False
                return compiler_cache_consumer_re.search(command) is not None
            family = "staticcheck" if name == "staticcheck_cache" else "golangci"
            match = analysis_command_re.search(command)
            return bool(match and family in match.group(0).casefold())

        inherited_env = dict(base_env)
        declared_dirs: list[tuple[str, str]] = []
        for step in _steps(job):
            run = _run(step)
            if not run.strip():
                continue
            shell_env = dict(inherited_env)
            step_env = step.get("env")
            if isinstance(step_env, dict):
                for name, value in step_env.items():
                    folded = str(name).casefold()
                    if folded in cache_dir_names and str(value).strip():
                        shell_env[folded] = str(value).strip()
            github_env_updates: dict[str, str] = {}
            for command in run.splitlines():
                matches = list(assignment_re.finditer(command))
                if "$GITHUB_ENV" in command:
                    github_env_updates.update(
                        (match.group(1).casefold(), match.group(2).strip("'\""))
                        for match in matches)
                    continue
                exported = bool(re.match(r"\s*export\s+", command, re.IGNORECASE))
                if exported:
                    shell_env.update(
                        (match.group(1).casefold(), match.group(2).strip("'\""))
                        for match in matches)
                elif matches and not assignment_re.sub("", command).strip():
                    shell_env.update(
                        (match.group(1).casefold(), match.group(2).strip("'\""))
                        for match in matches)
                    continue
                for name in cache_dir_names:
                    if not consumes_directory(name, command, shell_env):
                        continue
                    inline = next(
                        (match.group(2).strip("'\"") for match in matches
                         if match.group(1).casefold() == name and not exported),
                        None,
                    )
                    value = inline or shell_env.get(name)
                    if value:
                        declared_dirs.append((name, value))
            inherited_env.update(github_env_updates)
        declared_dirs = list(dict.fromkeys(declared_dirs))
        declared_compiler_dirs = [
            value for name, value in declared_dirs
            if name in {"ccache_dir", "sccache_dir"}
        ]
        declared_analysis_dirs = [
            value for name, value in declared_dirs
            if name in {"staticcheck_cache", "golangci_lint_cache"}
        ]

        def persisted_dirs(directories: list[tuple[str, str]]) -> bool:
            return bool(directories) and all(
                name in unknown_env_cache_names
                or any(_cache_path_covers(path, directory) for path in cache_paths)
                for name, directory in directories
            )

        persisted_declared = persisted_dirs(declared_dirs)
        if temp and not (persisted_declared or any(
                _cache_path_covers(path, temp.group(0).split("=", 1)[-1])
                for path in cache_paths)):
            reasons.append((
                temp.group(0),
                "a compiler or analysis cache lives in temporary storage and is not saved",
                _static_cache_family(temp.group(0)),
            ))
        uses_compiler_cache = bool(_COMPILER_CACHE_RE.search(blob))
        supplied_by_cache_action = any(
            re.search(r"ccache-action|rust-cache", _uses(step), re.IGNORECASE)
            for step in cache_steps)
        compiler_dir_entries = [
            (name, value) for name, value in declared_dirs
            if name in {"ccache_dir", "sccache_dir"}
        ]
        persisted_compiler = (persisted_dirs(compiler_dir_entries)
                                if declared_compiler_dirs else any(
            token in cache_path_text for token in ("ccache", "sccache", "target"))
            or bool(unknown_env_cache_names & {"ccache_dir", "sccache_dir"}))
        if (uses_compiler_cache and not supplied_by_cache_action and not persisted_compiler
                and not _is_self_hosted(job)
                and not _compiler_cache_has_remote_backend(job, doc)):
            matched_compiler = _COMPILER_CACHE_RE.search(blob).group(0)
            reasons.append((
                matched_compiler,
                "the compiler cache has no persistence step",
                _static_cache_family(matched_compiler),
            ))
        analysis_dir_entries = [
            (name, value) for name, value in declared_dirs
            if name in {"staticcheck_cache", "golangci_lint_cache"}
        ]
        persisted_analysis = (persisted_dirs(analysis_dir_entries)
                               if declared_analysis_dirs else any(
                                   token in cache_path_text
                                   for token in ("staticcheck", "golangci"))
                               or bool(unknown_env_cache_names & {
                                   "staticcheck_cache", "golangci_lint_cache"}))
        if _ANALYSIS_CACHE_RE.search(blob) and not persisted_analysis:
            matched_analysis = _ANALYSIS_CACHE_RE.search(blob).group(0)
            reasons.append((
                matched_analysis,
                "the analysis cache has no persistence step",
                _static_cache_family(matched_analysis),
            ))
        steps = _steps(job)
        cache_indices = [i for i, step in enumerate(steps) if step in cache_steps]
        deleted: re.Match[str] | None = None
        deletion_unread = False
        for index, step in enumerate(steps):
            candidate = re.search(
                r"(?:rm\s+-rf?|Remove-Item)[^\n]*(?:ccache|sccache|staticcheck|golangci)",
                _run(step), re.IGNORECASE)
            prior = [i for i in cache_indices if i < index]
            if candidate is None or not prior:
                continue
            deleted = candidate
            reasons.append((
                candidate.group(0),
                "a later step deletes the cache directory",
                _static_cache_family(candidate.group(0)),
            ))
            restore_index = max(prior)
            deletion_unread = not any(_run(s).strip()
                                      for s in steps[restore_index + 1:index])
            break

        for matched, reason, cache_family in dict.fromkeys(reasons):
            facts: dict[str, Any] = {
                "static_cache_lint": True,
                "cache_family": cache_family,
            }
            if deleted is not None and matched == deleted.group(0) and deletion_unread:
                facts["cache_path_consumed"] = False
            hits.append(Hit(
                line=_line_of_in_job(raw, job_name, matched),
                affected_jobs=[job_name],
                evidence=(f"job `{job_name}` declares a cache whose workflow shape may prevent "
                          f"useful warm reuse: {reason}; confirm with its own restore/build log before "
                          "crediting a saving"),
                match_text=matched,
                facts=facts,
            ))
    return hits


def _detect_opt4(doc: dict, raw: str) -> list[Hit]:
    hits: list[Hit] = []
    volatile = re.compile(
        r"type=gha[^\n]*(?:scope=[^\s,]*\$\{\{\s*github\."
        r"(?:sha|run_id|run_number)\s*\}\})",
        re.IGNORECASE)
    local_from = re.compile(
        r"(?:--)?cache-from\s+type=local,src=([^\s,]+)", re.IGNORECASE)
    local_to = re.compile(
        r"(?:--)?cache-to\s+type=local,dest=([^\s,]+)([^\n]*)", re.IGNORECASE)
    for job_name, job in _jobs_from_doc(doc).items():
        if not isinstance(job, dict):
            continue
        for blob in _buildkit_cache_invocations(job):
            match = volatile.search(blob)
            reason = ("a commit-scoped GHA cache cannot be restored by a later commit"
                      if match is not None and "github.sha" in match.group(0)
                      else "a run-scoped GHA cache cannot be restored by a fresh workflow invocation")
            if match is None:
                source, destination = local_from.search(blob), local_to.search(blob)
                if source and destination and source.group(1) == destination.group(1):
                    match = destination
                    reason = ("the local cache exports over the directory it imports without "
                              "rotating to a fresh destination")
            if match is None:
                continue
            hits.append(Hit(
                line=_line_of_in_job(raw, job_name, match.group(0).strip()),
                affected_jobs=[job_name],
                evidence=(f"job `{job_name}` configures a BuildKit cache that cannot warm "
                          f"its intended later scope: {reason}; confirm the miss in its own build log "
                          "before crediting a saving"),
                match_text=match.group(0).strip(),
                facts={"static_cache_lint": True, "cache_family": "buildkit"},
            ))
            break
    return hits


def _detect_opt4_ephemeral_mounts(
    parsed: list[tuple[str, dict, str]], root: Path,
) -> list[tuple[str, str, Hit]]:
    out: list[tuple[str, str, Hit]] = []
    for rel, doc, raw in parsed:
        for job_name, job in _jobs_from_doc(doc).items():
            if not isinstance(job, dict) or _is_self_hosted(job):
                continue
            steps = _steps(job)
            dockerfile: Path | None = None
            matched = "RUN --mount=type=cache"
            for step in steps:
                config_and_kind = _opt102_step_build_config(step, job, doc)
                if config_and_kind is None:
                    continue
                config, _kind = config_and_kind
                resolved = _opt102_resolved_dockerfile(
                    root, config, env={}, matrix={}, inputs={}, outputs={})
                if resolved is not None:
                    dockerfile = resolved[0]
                    break
            if dockerfile is None:
                continue
            try:
                docker_text = dockerfile.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            mount_targets = _docker_cache_mount_targets(docker_text)
            if not mount_targets:
                continue
            if (_buildkit_mount_persisted(job, root, dockerfile, mount_targets)
                    or _uses_persistent_remote_builder(job)):
                continue
            out.append(("OPT4", rel, Hit(
                line=_line_of_in_job(raw, job_name, "docker"),
                affected_jobs=[job_name],
                evidence=(f"job `{job_name}` uses a Dockerfile cache mount on a hosted "
                          "runner without a persistence step, so the mount disappears "
                          "after every run; confirm the miss in its own build log before "
                          "crediting a saving"),
                match_text=matched,
                snippet=f"{dockerfile.relative_to(root).as_posix()}: {matched}",
                facts={"static_cache_lint": True, "cache_family": "buildkit"},
            )))
    return out



_CLEAN_RE = re.compile(
    r"rm\s+-rf?\s+\S*(?:build|target|dist|node_modules)|cargo\s+clean|"
    r"make\s+clean|gradle\s+clean|nx\s+reset", re.I)
_GO_BUILD_CACHE_CLEAN_RE = re.compile(
    r"\bgo\s+clean\b(?=[^\n;&]*(?:^|\s)-(?:i\s+)?(?:cache|modcache)\b)[^\n;&]*",
    re.IGNORECASE,
)


def _detect_opt62(doc: dict, raw: str) -> list[Hit]:
    hits: list[Hit] = []
    for job_name, job in _jobs_from_doc(doc).items():
        if not isinstance(job, dict):
            continue
        blob = _job_run_blob(job)
        go_clean = _GO_BUILD_CACHE_CLEAN_RE.search(blob)
        m = go_clean or (_CLEAN_RE.search(blob) if _is_self_hosted(job) else None)
        if m:
            hits.append(Hit(
                line=_line_of_in_job(raw, job_name, m.group(0).strip()),
                affected_jobs=[job_name],
                evidence=(f"job `{job_name}` "
                          + ("clears Go's reusable build/module cache"
                             if go_clean else "on a self-hosted (persistent) runner destroys build artifacts")
                          + f" (`{m.group(0).strip()}`) before each run, defeating reuse"),
                match_text=job_name,
                facts=({"static_cache_lint": True, "cache_family": "go"}
                       if go_clean else {}),
            ))
    return hits



_NOCACHE_RE = re.compile(
    r"--no-cache(?:-dir)?\b|--force-reinstall\b|--cache\s+/dev/null", re.I)


def _detect_opt63(doc: dict, raw: str) -> list[Hit]:
    hits: list[Hit] = []
    for job_name, job in _jobs_from_doc(doc).items():
        if not isinstance(job, dict) or not _is_self_hosted(job):
            continue
        m = _NOCACHE_RE.search(_job_run_blob(job))
        if m:
            hits.append(Hit(
                line=_line_of_in_job(raw, job_name, m.group(0).strip()),
                affected_jobs=[job_name],
                evidence=(f"job `{job_name}` on a self-hosted runner installs deps "
                          f"with a cache-defeating flag (`{m.group(0).strip()}`)"),
                match_text=job_name,
            ))
    return hits



def _step_sig(step: dict) -> str:
    u = _uses(step)
    if u:
        return "uses:" + re.sub(r"@.*$", "", u)
    run = _run(step)
    if run:
        first = next((ln.strip() for ln in run.splitlines() if ln.strip()), "")
        return "run:" + first[:40]
    return "step:?"


_SETUP_SIG_RE = re.compile(
    r"setup-node|setup-python|setup-go|pnpm/action-setup|\binstall\b", re.I)


def _detect_opt12(doc: dict, raw: str) -> list[Hit]:
    by_sig: dict[tuple, list[str]] = {}
    for name, job in _jobs_from_doc(doc).items():
        if not isinstance(job, dict):
            continue
        leaves = job_walk(job).leaves
        flat = next((i for i, lf in enumerate(leaves) if lf.in_parallel_group),
                    len(leaves))
        steps = [lf.step for lf in leaves[:flat]][:4]
        if len(steps) < 2:
            continue
        sig = tuple(_step_sig(s) for s in steps)
        by_sig.setdefault(sig, []).append(name)
    all_jobs = _jobs_from_doc(doc)
    hits: list[Hit] = []
    for sig, names in by_sig.items():
        names = _co_running(all_jobs, names)  # exclusive jobs never co-run
        if len(names) < 2 or not any(_SETUP_SIG_RE.search(s) for s in sig):
            continue
        hits.append(Hit(
            line=1,
            affected_jobs=names,
            evidence=(f"{len(names)} jobs share an identical {len(sig)}-step setup "
                      f"preamble ({', '.join(names)}) — extract a composite action"),
            match_text="(workflow)",
        ))
    return hits


_OPT12_TEST_COMMAND_RE = re.compile(
    r"(?:^|\s)(?:npm|pnpm|yarn)\s+(?:run\s+)?test\b|"
    r"(?:^|\s)(?:pytest|ctest|vitest|jest|rspec)\b|"
    r"(?:^|\s)(?:make|cmake\s+--build\s+\S+\s+--target)\s+(?:test|check)\b",
    re.IGNORECASE,
)
_OPT12_COVERAGE_FLAG_RE = re.compile(
    r"^(?:--cov(?:=.*)?|--coverage(?:=.*)?|--cov-report(?:=.*)?|"
    r"--coverage-report(?:=.*)?|--collectCoverage(?:=.*)?)$", re.IGNORECASE)
_OPT12_COVERAGE_VALUE_FLAGS = {"--cov", "--cov-report", "--coverage-report"}


def _opt12_normalized_test_commands(run: str) -> tuple[tuple[str, ...], bool]:
    found: list[str] = []
    coverage = False
    for command in re.split(r"\n|&&|;", run):
        command = command.strip()
        if not command or not _OPT12_TEST_COMMAND_RE.search(command):
            continue
        try:
            tokens = shlex.split(command)
        except ValueError:
            tokens = command.split()
        kept = []
        skip_value = False
        for token_index, token in enumerate(tokens):
            if skip_value:
                skip_value = False
                continue
            if _OPT12_COVERAGE_FLAG_RE.match(token):
                coverage = True
                if (token.lower() in _OPT12_COVERAGE_VALUE_FLAGS
                        and token_index + 1 < len(tokens)):
                    next_token = tokens[token_index + 1]
                    skip_value = not next_token.startswith("-")
                continue
            kept.append(token)
        while kept and kept[-1] == "--":
            kept.pop()
        if kept:
            kept[0] = kept[0].lower()
            if kept[0] in {"npm", "pnpm", "yarn"} and len(kept) > 1:
                kept[1] = kept[1].lower()
        normalized = " ".join(kept).strip()
        if normalized and normalized not in found:
            found.append(normalized)
    return tuple(found), coverage


def _opt12_composite_test_commands(
    ref: str, chain: tuple[str, ...] = (),
) -> tuple[tuple[str, ...], bool, list[str]]:
    if _OPT102_ROOT is None or ref in chain or len(chain) >= _MAX_LOCAL_ACTION_DEPTH:
        return (), False, []
    text = _read_local_action(_OPT102_ROOT, ref)
    try:
        doc = yaml.safe_load(text) if text is not None else None
    except yaml.YAMLError:
        doc = None
    runs = doc.get("runs") if isinstance(doc, dict) else None
    if not isinstance(runs, dict) or str(runs.get("using") or "").lower() != "composite":
        return (), False, []
    steps = runs.get("steps")
    if not isinstance(steps, list):
        return (), False, []
    commands: list[str] = []
    coverage = False
    refs = [ref]
    for step in steps:
        if not isinstance(step, dict):
            continue
        sigs, has_coverage = _opt12_normalized_test_commands(_run(step))
        commands.extend(sig for sig in sigs if sig not in commands)
        coverage = coverage or has_coverage
        nested = _uses(step).split("@", 1)[0].strip()
        if not _is_local_uses(nested):
            continue
        nested_commands, nested_coverage, nested_refs = _opt12_composite_test_commands(
            nested, chain + (ref,))
        commands.extend(sig for sig in nested_commands if sig not in commands)
        coverage = coverage or nested_coverage
        refs.extend(item for item in nested_refs if item not in refs)
    return tuple(commands), coverage, refs


def _opt12_job_test_commands(job: dict) -> tuple[dict[str, str], bool, list[str]]:
    commands: dict[str, str] = {}
    coverage = False
    local_refs: list[str] = []
    defaults = job.get("defaults") if isinstance(job.get("defaults"), dict) else {}
    run_defaults = defaults.get("run") if isinstance(defaults.get("run"), dict) else {}
    default_cwd = str(run_defaults.get("working-directory") or ".")
    job_env = job.get("env") if isinstance(job.get("env"), dict) else {}
    container = job.get("container")

    def add(signatures: tuple[str, ...], step: dict) -> None:
        cwd = str(step.get("working-directory") or default_cwd)
        env = dict(job_env)
        if isinstance(step.get("env"), dict):
            env.update(step["env"])
        for signature in signatures:
            key = json.dumps({
                "command": signature,
                "working_directory": cwd,
                "env": env,
                "container": container,
            }, sort_keys=True, separators=(",", ":"), default=str)
            commands.setdefault(key, signature)

    for leaf in job_walk(job).leaves:
        step = leaf.step
        sigs, has_coverage = _opt12_normalized_test_commands(_run(step))
        add(sigs, step)
        coverage = coverage or has_coverage
        ref = _uses(step).split("@", 1)[0].strip()
        if not _is_local_uses(ref):
            continue
        sigs, has_coverage, refs = _opt12_composite_test_commands(ref)
        add(sigs, step)
        coverage = coverage or has_coverage
        local_refs.extend(item for item in refs if item not in local_refs)
    return commands, coverage, local_refs


def _opt12_platforms(job: dict) -> set[str]:
    out: set[str] = set()
    for matrix in _opt102_matrix_legs(job):
        raw = job.get("runs-on")
        values = raw if isinstance(raw, list) else [raw]
        resolved: list[str] = []
        for value in values:
            item = _opt102_resolve(
                value, env={}, matrix=matrix, inputs={}, outputs={})
            if not item:
                return set()
            resolved.append(item.lower())
        labels = set(resolved)
        joined = "+".join(sorted(labels))
        if any(label.startswith("ubuntu-") or label == "linux" for label in labels):
            os_name = "linux"
        elif any(label.startswith("windows-") or label == "windows" for label in labels):
            os_name = "windows"
        elif any(label.startswith("macos-") or label == "macos" for label in labels):
            os_name = "macos"
        else:
            out.add(joined)
            continue
        if any(re.search(r"(?:^|[-_+])(arm64|aarch64|arm)(?:$|[-_+])", label)
               for label in labels):
            arch = "arm64"
        elif any(re.search(r"(?:^|[-_+])(x64|amd64|x86_64)(?:$|[-_+])", label)
                 for label in labels):
            arch = "x64"
        elif any(label.startswith(("ubuntu-", "windows-")) for label in labels):
            arch = "x64"
        else:
            out.add(joined)
            continue
        out.add(f"{os_name}/{arch}")
    return out


def _opt12_trigger_signature(doc: dict) -> str:
    on = doc.get("on", doc.get(True))

    def canonical(value: Any) -> Any:
        if isinstance(value, dict):
            return {str(key): canonical(nested) for key, nested in value.items()}
        if isinstance(value, list):
            items = [canonical(item) for item in value]
            return sorted(items, key=lambda item: json.dumps(
                item, sort_keys=True, separators=(",", ":"), default=str))
        return value

    try:
        return json.dumps(canonical(on), sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        return ""


def _opt12_downstream_jobs(jobs: dict[str, Any], start: str) -> list[str]:
    reached = {start}
    changed = True
    while changed:
        changed = False
        for name, spec in jobs.items():
            if not isinstance(spec, dict) or name in reached:
                continue
            needs = spec.get("needs")
            needs = [needs] if isinstance(needs, str) else needs if isinstance(needs, list) else []
            if any(str(need) in reached for need in needs):
                reached.add(str(name))
                changed = True
    return sorted(reached - {start})


def _opt12_run_is_shared_test_only(run: str, shared: set[str]) -> bool:
    parts = [part.strip() for part in re.split(r"\n|&&|;", run) if part.strip()]
    if not parts:
        return True
    for part in parts:
        commands, _coverage = _opt12_normalized_test_commands(part)
        if len(commands) != 1 or commands[0] not in shared:
            return False
    return True


def _opt12_composite_is_shared_test_only(
    ref: str, shared: set[str], chain: tuple[str, ...] = (),
) -> bool:
    if _OPT102_ROOT is None or ref in chain or len(chain) >= _MAX_LOCAL_ACTION_DEPTH:
        return False
    text = _read_local_action(_OPT102_ROOT, ref)
    try:
        doc = yaml.safe_load(text) if text is not None else None
    except yaml.YAMLError:
        return False
    runs = doc.get("runs") if isinstance(doc, dict) else None
    steps = runs.get("steps") if isinstance(runs, dict) else None
    if str((runs or {}).get("using") or "").lower() != "composite" \
            or not isinstance(steps, list):
        return False
    for step in steps:
        if not isinstance(step, dict):
            return False
        if _run(step) and not _opt12_run_is_shared_test_only(_run(step), shared):
            return False
        nested = _uses(step).split("@", 1)[0].strip()
        if nested and (not _is_local_uses(nested)
                       or not _opt12_composite_is_shared_test_only(
                           nested, shared, chain + (ref,))):
            return False
    return True


def _opt12_job_is_replaceable(job: dict, shared: set[str]) -> bool:
    if job.get("outputs") or job.get("services"):
        return False
    setup_actions = (
        "actions/checkout", "actions/setup-", "actions/cache",
    )
    saw_shared = False
    for leaf in job_walk(job).leaves:
        step = leaf.step
        run = _run(step)
        if run:
            if not _opt12_run_is_shared_test_only(run, shared):
                return False
            saw_shared = True
        uses = _uses(step).split("@", 1)[0].strip()
        if not uses:
            continue
        if _is_local_uses(uses):
            if not _opt12_composite_is_shared_test_only(uses, shared):
                return False
            saw_shared = True
        elif not uses.lower().startswith(setup_actions):
            return False
    return saw_shared


def _detect_opt12_duplicate_test_work(
    parsed: list[tuple[str, dict, str]],
) -> list[tuple[str, str, Hit]]:
    rows: list[dict[str, Any]] = []
    for rel, doc, raw in parsed:
        trigger = _opt12_trigger_signature(doc)
        jobs = _jobs_from_doc(doc)
        for name, job in jobs.items():
            if not isinstance(job, dict):
                continue
            commands, coverage, local_refs = _opt12_job_test_commands(job)
            platforms = _opt12_platforms(job)
            if not commands or not platforms or not trigger:
                continue
            rows.append({
                "workflow": rel,
                "job": str(name),
                "commands": commands,
                "coverage": coverage or bool(re.search(r"coverage", str(name), re.I)),
                "local_refs": local_refs,
                "platforms": platforms,
                "trigger": trigger,
                "downstream": _opt12_downstream_jobs(jobs, str(name)),
                "raw": raw,
                "spec": job,
                "display_name": str(job.get("name") or name),
            })
    hits: list[tuple[str, str, Hit]] = []
    seen_duplicates: set[tuple[str, str]] = set()
    ranked: list[tuple[
        int, dict[str, Any], dict[str, Any], tuple[str, ...],
        dict[str, Any], dict[str, Any],
    ]] = []
    for index, left in enumerate(rows):
        for right in rows[index + 1:]:
            if left["trigger"] != right["trigger"]:
                continue
            if _jobs_mutually_exclusive(left["spec"], right["spec"]):
                continue
            if not (left["platforms"] & right["platforms"]):
                continue
            shared = tuple(command for command in left["commands"]
                           if command in right["commands"])
            if not shared:
                continue
            same_workflow = left["workflow"] == right["workflow"]
            left_before_right = same_workflow and right["job"] in left["downstream"]
            right_before_left = same_workflow and left["job"] in right["downstream"]
            if left_before_right:
                duplicate, existing, on_path = right, left, True
            elif right_before_left:
                duplicate, existing, on_path = left, right, True
            elif left["downstream"] and not right["downstream"]:
                duplicate, existing, on_path = left, right, True
            elif right["downstream"]:
                duplicate, existing, on_path = right, left, True
            elif left["coverage"] or right["coverage"]:
                duplicate = left if left["coverage"] else right
                existing = right if duplicate is left else left
                on_path = False
            else:
                continue
            shared_commands = {left["commands"][signature] for signature in shared}
            if not _opt12_job_is_replaceable(duplicate["spec"], shared_commands):
                continue
            ranked.append((
                0 if on_path else 1, duplicate, existing, shared, left, right))
    for rank, duplicate, existing, shared, left, right in sorted(
            ranked, key=lambda item: (
                item[0], item[1]["workflow"], item[1]["job"],
                item[2]["workflow"], item[2]["job"])):
        duplicate_key = (duplicate["workflow"], duplicate["job"])
        if duplicate_key in seen_duplicates:
            continue
        seen_duplicates.add(duplicate_key)
        on_path = rank == 0
        coverage = left["coverage"] or right["coverage"]
        downstream = duplicate["downstream"]
        shared_commands = [left["commands"][signature] for signature in shared]
        command_text = ", ".join(f"`{command}`" for command in shared_commands)
        refs = sorted(set(left["local_refs"] + right["local_refs"]))
        refs_text = f" through local action(s) {', '.join(refs)}" if refs else ""
        if coverage and not on_path:
            fix = ("Move the coverage floor onto the existing test run; keep every gate. "
                   "Runner-minute effect: one suite run is saved.")
        else:
            slow = f" before `{downstream[0]}`" if downstream else ""
            fix = ("Keep every gate: either use `workflow_run` with a CI conclusion "
                   "check, or put the jobs in one workflow and make the slow job `needs` "
                   "the existing test job. Runner-minute effect: one suite run is saved; "
                   "under same-workflow `needs`, wall-clock saving is 0s.")
            if slow:
                fix = f"The duplicate sits on the needs chain{slow}. " + fix
        evidence = (
            f"`{left['workflow']}` job `{left['job']}` and `{right['workflow']}` job "
            f"`{right['job']}` run the same test command(s){refs_text}: {command_text}. "
            + fix)
        hits.append(("OPT12", duplicate["workflow"], Hit(
            line=1,
            affected_jobs=[duplicate["job"]],
            evidence=evidence,
            match_text="duplicate-test-work",
            snippet="\n".join(shared_commands),
            facts={"opt12_duplicate_test_work": {
                "variant": "needs_chain" if on_path else "coverage",
                "existing_workflow": existing["workflow"],
                "existing_job": existing["job"],
                "duplicate_workflow": duplicate["workflow"],
                "duplicate_job": duplicate["job"],
                "duplicate_job_display": duplicate["display_name"],
                "downstream_job": downstream[0] if downstream else None,
                "same_workflow": existing["workflow"] == duplicate["workflow"],
                "commands": shared_commands,
            }},
        )))
    return hits


def _opt12_first_step_in_a_group(doc: dict) -> list[str]:
    out: list[str] = []
    for name, job in _jobs_from_doc(doc).items():
        leaves = job_walk(job).leaves if isinstance(job, dict) else []
        if leaves and leaves[0].in_parallel_group:
            out.append(str(name))
    return out



_OPT6_DYNAMIC_KEY_RE = re.compile(r"github\.(sha|run_id|run_number)", re.I)


def _detect_opt6(doc: dict, raw: str) -> list[Hit]:
    hits: list[Hit] = []
    for job_name, job in _jobs_from_doc(doc).items():
        if not isinstance(job, dict):
            continue
        for s in _steps(job):
            with_ = s.get("with") or {}
            if not isinstance(with_, dict):
                continue
            key = str(with_.get("key") or "")
            if not _OPT6_DYNAMIC_KEY_RE.search(key):
                continue
            if with_.get("restore-keys"):
                continue  # prefix fallback restores content — not a never-hit
            line = (_line_of_in_job(raw, job_name, key.strip()[:40])
                    or _line_of_in_job(raw, job_name, "key:") or 0)
            hits.append(Hit(
                line=line,
                affected_jobs=[job_name],
                evidence=(f"job `{job_name}` cache key includes a per-run token "
                          f"(`github.sha`/`run_id`/`run_number`) and has NO "
                          f"`restore-keys` fallback — the primary key changes "
                          f"every run and nothing restores"),
                match_text=job_name,
                snippet=_raw_line(raw, line),
            ))
    return hits


_LEGACY_ABSENCE_STEP_PATTERNS: frozenset[str] = frozenset({
    "OPT1", "OPT2", "OPT5", "OPT14", "OPT21", "OPT28", "OPT29", "OPT31",
    "OPT39", "OPT46", "OPT76", "OPT91", "OPT108", "OPT109", "OPT111"})
_ABSENCE_STEP_PATTERNS = _LEGACY_ABSENCE_STEP_PATTERNS | frozenset(
    pattern.id for pattern in _REGISTERED_PATTERNS.values() if pattern.absence_steps)
UNREADABLE_GROUP_HELD_BACK_REASON = "job_has_an_unreadable_parallel_group"


def _hold_back_unreadable(pattern: str, hits: list[Hit], rel: str,
                          unreadable_jobs: dict[tuple[str, str], dict[str, Any]]
                          ) -> list[Hit]:
    kept: list[Hit] = []
    for hit in hits:
        recs = [unreadable_jobs[(rel, j)] for j in hit.affected_jobs
                if (rel, j) in unreadable_jobs]
        if not recs:
            kept.append(hit)
            continue
        for rec in recs:
            held = rec.setdefault("held_back", [])
            if pattern not in held:
                held.append(pattern)
                rec["reason"] = rec["reason"].split("; held back:")[0] + (
                    f"; held back: {', '.join(held)} "
                    f"({UNREADABLE_GROUP_HELD_BACK_REASON})")
    return kept


_LEGACY_DETECTORS: dict[str, Any] = {
    "OPT1": _detect_opt1,
    "OPT4": _detect_opt4,
    "OPT6": _detect_opt6,
    "OPT12": _detect_opt12,
    "OPT2": _detect_opt2,
    "OPT5": _detect_opt5,
    "OPT9": _detect_opt9,
    "OPT14": _detect_opt14,
    "OPT16": _detect_opt16,
    "OPT17": _detect_opt17,
    "OPT21": _detect_opt21,
    "OPT27": _detect_opt27,
    "OPT28": _detect_opt28,
    "OPT76": _detect_opt76,
    "OPT29": _detect_opt29,
    "OPT108": _detect_opt108,
    "OPT114": _detect_opt114,
    "OPT109": _detect_opt109,
    "OPT111": _detect_opt111,
    "OPT31": _detect_opt31,
    "OPT32": _detect_opt32,
    "OPT33": _detect_opt33,
    "OPT35": _detect_opt35,
    "OPT36": _detect_opt36,
    "OPT39": _detect_opt39,
    "OPT45": _detect_opt45,
    "OPT61": _detect_opt61,
    "OPT62": _detect_opt62,
    "OPT63": _detect_opt63,
    "OPT88": _detect_opt88,
    "OPT89": _detect_opt89,
    "OPT102": _detect_opt102,
}
_DETECTORS = registered_mapping((
    *_LEGACY_DETECTORS.items(),
    *((pattern.id, pattern.detect) for pattern in _REGISTERED_PATTERNS.values()
      if pattern.kind in {"static", "per-file"}),
))

_LEGACY_PATTERN_IDS = frozenset(
    f"OPT{number}" for number in range(1, 115) if number not in (10, 13, 19, 23, 24, 67, 80, 92, 95, 99))  # report-defaults: internal


def validate_pattern_ownership(catalog_ids: set[str],
                               legacy: frozenset[str] = _LEGACY_PATTERN_IDS) -> None:
    registered = set(_REGISTERED_PATTERNS)
    legacy_ids = legacy | _LEGACY_DETECTORS.keys() | _LEGACY_ABSENCE_STEP_PATTERNS
    overlap = sorted(registered & legacy_ids)
    if overlap:
        raise ValueError(f"{', '.join(overlap)} registered in both legacy dispatch and modules")
    unknown = sorted(catalog_ids - legacy - registered)
    if unknown:
        raise ValueError(f"{', '.join(unknown)} registered in neither legacy dispatch nor modules")
    missing = sorted(registered - catalog_ids)
    if missing:
        raise ValueError(f"{', '.join(missing)} registered without a catalog entry")


def validate_registered_dispatch(catalog: list[CatalogEntry]) -> None:
    classes = {entry.pattern: entry.finding_class for entry in catalog}
    unreachable = sorted(
        pattern.id for pattern in _REGISTERED_PATTERNS.values()
        if pattern.kind in {"static", "per-file"} and classes.get(pattern.id) != "static")
    if unreachable:
        raise ValueError(f"{', '.join(unreachable)} must be catalogued as class static "
                         "to reach the per-file pass")



def _walk_yaml_path(node: Any, parts: list[str]):
    if not parts:
        yield node
        return
    head, *rest = parts
    if isinstance(node, dict):
        if head == "*":
            for v in node.values():
                yield from _walk_yaml_path(v, rest)
        elif head in node:
            yield from _walk_yaml_path(node[head], rest)
    elif isinstance(node, list) and head == "*":
        for item in node:
            yield from _walk_yaml_path(item, rest)


def _declarative_hits(entry: "CatalogEntry", doc: dict, raw: str):
    if entry.match:
        try:
            rx = re.compile(entry.match, re.MULTILINE)
        except re.error:
            return
        for m in rx.finditer(raw):
            line = raw.count("\n", 0, m.start()) + 1
            snippet = m.group(0).strip()[:120]
            yield Hit(
                line=line,
                affected_jobs=[],
                evidence=f"matched `{snippet}` at line {line}",
                match_text=snippet,
            )
        return
    if entry.yaml_path:
        parts = [p for p in entry.yaml_path.split(".") if p]
        norm = doc
        if parts and parts[0] == "on" and "on" not in doc and True in doc:
            norm = {**doc, "on": doc[True]}
        leaves = list(_walk_yaml_path(norm, parts))
        if not leaves:
            return
        if entry.yaml_value:
            want = entry.yaml_value.strip().lower()
            if not any(str(v).strip().lower() == want for v in leaves):
                return
        yield Hit(
            line=_line_of(raw, parts[0]) or 1,  # anchor:workflow-level (declarative yaml_path finding; affected_jobs=[])
            affected_jobs=[],
            evidence=f"yaml path `{entry.yaml_path}` present"
            + (f" with value `{entry.yaml_value}`" if entry.yaml_value else ""),
            match_text=entry.yaml_path,
        )



_SEVERITY_OVERRIDE: dict[str, str] = {"OPT37": "LOW", "OPT45": "LOW"}
_NEEDS_LOG_CONFIRMATION: set[str] = {"OPT4", "OPT37", "OPT61", "OPT96"}

_ADVISORY_PATTERNS: set[str] = {"OPT19"}

_NON_PERFILE_PATTERNS: set[str] = {
    "OPT7", "OPT37", "OPT40", "OPT96", "OPT110",  # cross-workflow
    "OPT52", "OPT53", "OPT58", "OPT59", "OPT60",  # turbo.json repo-file
    "OPT19",                              # source-file sleep grep
}


def _on_event_names(doc: dict) -> list[str]:
    on = doc.get("on") or doc.get(True)
    if isinstance(on, str):
        return [on]
    if isinstance(on, list):
        return [str(x) for x in on]
    if isinstance(on, dict):
        return list(on.keys())
    return []


def _package_manager_pnpm(root: Path) -> str | None:
    pj = root / "package.json"
    if not pj.is_file():
        return None
    if not _inside_scan_root(pj):
        return None
    try:
        data = json.loads(pj.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return None
    pm = data.get("packageManager") if isinstance(data, dict) else None
    if isinstance(pm, str) and pm.startswith("pnpm@"):
        return pm.split("@", 1)[1]
    return None


def _detect_opt7(parsed: list[tuple[str, dict, str]], root: Path):
    versions: dict[str, set[str]] = {}
    for rel, doc, _raw in parsed:
        for _name, job in _jobs_from_doc(doc).items():
            if not isinstance(job, dict):
                continue
            for s in _steps(job):
                if _uses(s).startswith("pnpm/action-setup"):
                    v = (s.get("with") or {}).get("version")
                    if v is not None:
                        versions.setdefault(str(v), set()).add(rel)
    distinct: dict[str, set[str]] = {k: set(v) for k, v in versions.items()}
    pm = _package_manager_pnpm(root)
    if pm:
        distinct.setdefault(pm, set()).add("package.json")
    if len(distinct) < 2:
        return []
    desc = "; ".join(f"`{v}` ({', '.join(sorted(fs))})"
                     for v, fs in sorted(distinct.items()))
    first = sorted({f for fs in versions.values() for f in fs})
    wf = first[0] if first else (parsed[0][0] if parsed else "")
    return [("OPT7", wf, Hit(
        line=1, affected_jobs=[],
        evidence=f"pnpm version drift across workflows: {desc}",
        match_text="(repo)",
    ))]


_TURBO_RW_RE = re.compile(r"TURBO_CACHE:\s*['\"]?remote:rw", re.I)
_TURBO_RO_RE = re.compile(r"TURBO_CACHE:\s*['\"]?remote:r(?!w)", re.I)


def _detect_opt37(parsed: list[tuple[str, dict, str]], root: Path):
    writers: list[tuple[str, set[str], int]] = []
    readers: list[tuple[str, set[str], int, str]] = []
    for rel, doc, raw in parsed:
        events = set(_on_event_names(doc))
        wm = _TURBO_RW_RE.search(raw)
        if wm:
            writers.append((rel, events, raw.count("\n", 0, wm.start()) + 1))
        m = _TURBO_RO_RE.search(raw)
        if m and not wm:
            ln = raw.count("\n", 0, m.start()) + 1
            readers.append((rel, events, ln, _raw_line(raw, ln)))
    out = []
    for r_rel, r_events, r_line, r_snip in readers:
        if "workflow_run" in r_events:
            continue  # already linked to its writer
        for w_rel, w_events, w_line in writers:
            if w_rel == r_rel:
                continue
            shared = r_events & w_events & {"pull_request", "push"}
            if shared:
                out.append(("OPT37", r_rel, Hit(
                    line=r_line, affected_jobs=[],
                    evidence=(
                        f"reader `{r_rel}:{r_line}` uses a read-only Turbo cache "
                        f"(`remote:r`/`ro`) while writer `{w_rel}:{w_line}` writes "
                        f"it (`remote:rw`); both trigger on `{sorted(shared)}` with "
                        f"no `workflow_run`/`needs` link. STRUCTURAL CANDIDATE ONLY "
                        f"— before treating this as a real race, open a recent "
                        f"`{r_rel}` run's Turbo build step and read the "
                        f"`Tasks: N successful, M total` / `Cached: K cached, M "
                        f"total` summary: a <70% task hit rate confirms it; ≥70% "
                        f"means the cost is elsewhere. Not sized."),
                    match_text="(cross-workflow)",
                    snippet=r_snip,
                )))
                break
    return out


_MONO_DIRS = ("apps", "packages", "services")
_APP_TARGET_RE = re.compile(
    r"cd\s+(?:apps|packages|services)/([\w.-]+)|--filter[= ]([@\w./-]+)|"
    r"nx\s+run\s+([\w.-]+)", re.I)


def _is_monorepo(root: Path) -> bool:
    if any((root / d).is_dir() for d in _MONO_DIRS):
        return True
    return any((root / f).exists()
               for f in ("pnpm-workspace.yaml", "turbo.json", "nx.json"))


def _detect_opt40(parsed: list[tuple[str, dict, str]], root: Path):
    if not _is_monorepo(root):
        return []
    out = []
    for rel, doc, raw in parsed:
        on = doc.get("on") or doc.get(True)
        if not _pr_trigger_runs_every_pr(on) or _pr_trigger_has_paths(on):
            continue
        if "dorny/paths-filter" in raw:
            continue
        for name, job in _jobs_from_doc(doc).items():
            if not isinstance(job, dict):
                continue
            jif = job.get("if")
            if isinstance(jif, str) and "needs." in jif:
                continue  # per-leg gated already
            m = _APP_TARGET_RE.search(_job_run_blob(job))
            if m:
                target = next((g for g in m.groups() if g), "?")
                matched = m.group(0)
                if re.search(r"packages/", matched):
                    continue
                cmd_line = (_line_of_in_job(raw, name, matched)
                            or _line_of_in_job(raw, name, name) or 0)
                out.append(("OPT40", rel, Hit(
                    line=cmd_line, affected_jobs=[name],
                    evidence=(
                        f"monorepo job `{name}` targets a single app/package via "
                        f"`{matched.strip()}` but the workflow has no `paths:` "
                        f"filter and no `dorny/paths-filter` gate — it runs on "
                        f"every PR regardless of which app changed"),
                    match_text=name,
                    snippet=_raw_line(raw, cmd_line),
                )))
    return out



_UNSTABLE_ENV = {"GITHUB_RUN_ID", "GITHUB_RUN_NUMBER", "BUILD_NUMBER",
                 "CI_BUILD_NUMBER", "GITHUB_SHA", "RUN_ID", "RUN_NUMBER"}
_RUNTIME_ENV_RE = re.compile(r"API_KEY|SECRET|TOKEN|PASSWORD|CREDENTIAL|AUTH", re.I)
_COMPILE_PREFIX_RE = re.compile(r"^(NEXT_PUBLIC_|VITE_|REACT_APP_)")


def _load_jsonc(path: Path) -> Any:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)        # block comments
    text = re.sub(r"(^|\s)//[^\n]*", r"\1", text)            # line comments
    text = re.sub(r",(\s*[}\]])", r"\1", text)               # trailing commas
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def _turbo_tasks(data: dict) -> dict:
    t = data.get("tasks")
    if not isinstance(t, dict):
        t = data.get("pipeline")
    return t if isinstance(t, dict) else {}


def _json_key_line(text: str, key: str) -> int:
    m = re.search(r'"' + re.escape(key) + r'"', text)
    return text.count("\n", 0, m.start()) + 1 if m else 0


def _names_with_lines(text: str, names: list[str]) -> str:
    parts = []
    for n in sorted(names):
        ln = _json_key_line(text, n)
        parts.append(f"`{n}` (L{ln})" if ln else f"`{n}`")
    return ", ".join(parts)


_TURBO_INVOKE_RE = re.compile(
    r"\bturbo(?:\s+run)?\s+([a-z0-9:_@./\- ]+)", re.I)
_PNPM_SCRIPT_RE = re.compile(
    r"\b(?:pnpm(?:\s+run)?|npm\s+run|yarn(?:\s+run)?|bun\s+run)\s+([a-z0-9:_@./-]+)", re.I)


def _turbo_tasks_in_cmd(cmd: str) -> set[str]:
    out: set[str] = set()
    for m in _TURBO_INVOKE_RE.finditer(cmd):
        for tok in m.group(1).split():
            if tok.startswith("-") or tok in ("&&", "||", "|", ";"):
                break
            out.add(tok)
    return out


def _ci_turbo_tasks(root: Path, parsed: list[tuple[str, dict, str]]) -> set[str]:
    scripts: dict[str, str] = {}
    pkg = root / "package.json"
    if pkg.is_file() and _inside_scan_root(pkg):
        try:
            scripts = {str(k): str(v) for k, v in
                       (json.loads(pkg.read_text(encoding="utf-8")).get("scripts") or {}).items()}
        except (OSError, ValueError):
            scripts = {}
    tasks: set[str] = set()
    for _rel, _doc, raw in parsed:
        tasks |= _turbo_tasks_in_cmd(raw)            # direct `turbo …` in the workflow
        for m in _PNPM_SCRIPT_RE.finditer(raw):      # `pnpm <script>` → resolve to root script
            body = scripts.get(m.group(1), "")
            if body:
                tasks |= _turbo_tasks_in_cmd(body)
    return tasks


_VITEST_CONFIG_EXTS = ("ts", "mts", "cts", "js", "mjs", "cjs", "json")


def _is_vitest_config_name(name: str) -> bool:
    stem, dot, ext = name.rpartition(".")
    if not dot or ext not in _VITEST_CONFIG_EXTS or not stem:
        return False
    parts = stem.lower().split(".")
    if any("setup" in p for p in parts) or parts[-1] == "d":
        return False            # setup files / type declarations: never config
    if parts[0].startswith("vitest"):
        return True
    return parts[0] == "vite" and any("config" in p for p in parts[1:])


_VITEST_CONFIG_MAX_DEPTH = 4
_VITEST_CONFIG_MAX_FILES = 400
_VITEST_CONFIG_MAX_FOLLOW = 20
_VITEST_SKIP_DIRS = {"node_modules", "dist", "coverage", "__pycache__"}
_VITEST_SKIP_DOT_DIRS = {".git", ".github", ".next", ".turbo", ".nuxt",
                         ".svelte-kit", ".venv", ".claude", ".yarn", ".cache",
                         ".idea", ".vscode", ".pytest_cache", ".gradle"}
_VITEST_PRUNE_MAYBE_WORKSPACE = {"build", "out", "vendor", "target"}
_VITEST_NO_ISOLATE_FLAG_RE = re.compile(r"--no-isolate\b|--isolate=false\b")
_VITEST_ISOLATE_TOKEN_RE = re.compile(r"""(?<![\w$-])(["']?)isolate\1(?![\w$-])""")
_VITEST_ISOLATE_VALUE_RE = re.compile(r"""\]?\s*:\s*(true|false)\b""")
_VITEST_SINGLE_WORKER_RE = re.compile(
    r"""(?<![\w$-])["']?single(?:Thread|Fork)["']?\s*:\s*true\b""")
_VITEST_VM_POOL_RE = re.compile(
    r"""(?<![\w$-])["']?pool["']?\s*:\s*["']vm(?:Threads|Forks)["']"""
    r"|--pool[= ]vm(?:Threads|Forks)\b")
_VITEST_IMPORT_SPEC_RE = re.compile(
    r"""(?:\bfrom\s*|\bimport\s*\(\s*|\bimport\s+|\brequire\s*\(\s*|\bextends\s*:\s*)"""
    r"""(["'])([^"'\n]+)\1""")
_VITEST_RESOLVE_EXTS = (".ts", ".mts", ".cts", ".js", ".mjs", ".cjs", ".json")
_VITEST_IMPORT_CLAUSE_RE = re.compile(
    r"""\bimport\s+(?P<clause>[^;\n]*?)\s+from\s*(["'])(?P<spec>[^"'\n]+)\2""")
_VITEST_REQUIRE_CLAUSE_RE = re.compile(
    r"""\b(?:const|let|var)\s+(?P<clause>[^=;\n]+?)\s*=\s*(?:await\s+)?"""
    r"""(?:require|import)\s*\(\s*(["'])(?P<spec>[^"'\n]+)\2\s*\)""")
_VITEST_EXTENDS_SPEC_RE = re.compile(
    r"""["']?extends["']?\s*:\s*(["'])([^"'\n]+)\1""")


def _import_bindings(clause: str) -> list[str]:
    names: list[str] = []
    clause = clause.strip()
    if clause.startswith("type "):
        clause = clause[len("type "):]
    star = re.search(r"\*\s*as\s+([\w$]+)", clause)
    if star:
        names.append(star.group(1))
    brace = re.search(r"\{([^}]*)\}", clause)
    if brace:
        for part in brace.group(1).split(","):
            name = re.split(r"\s+as\s+", part.strip())[-1].strip()
            if re.fullmatch(r"[\w$]+", name):
                names.append(name)
        clause = clause[:brace.start()]
    head = clause.split(",")[0].strip()
    if re.fullmatch(r"[\w$]+", head):
        names.append(head)
    return names


def _binding_is_config_base(text: str, name: str) -> bool:
    n = re.escape(name)
    for rx in (rf"\.\.\.\s*{n}(?![\w$])(?!\s*\()",
               rf"(?<![\w$.]){n}\s*\.\s*test\b",
               rf"""["']?extends["']?\s*:\s*{n}(?![\w$])(?!\s*\()""",
               rf"\bexport\s+default\s+{n}(?![\w$])(?!\s*\()",
               rf"\bmodule\.exports\s*=\s*{n}(?![\w$])(?!\s*\()"):
        if re.search(rx, text):
            return True
    for m in re.finditer(r"\bmergeConfig\s*\(", text):
        if re.search(rf"(?<![\w$.]){n}(?![\w$])(?!\s*\()",
                     text[m.end():m.end() + 400]):
            return True
    return False


def _unfollowable_config_bases(text: str) -> list[str]:
    out: list[str] = []

    def _bare(spec: str) -> bool:
        return not (spec.startswith("./") or spec.startswith("../"))

    for rx in (_VITEST_IMPORT_CLAUSE_RE, _VITEST_REQUIRE_CLAUSE_RE):
        for m in rx.finditer(text):
            spec = m.group("spec").strip()
            if not _bare(spec):
                continue
            if any(_binding_is_config_base(text, b)
                   for b in _import_bindings(m.group("clause"))):
                out.append(spec)
    for m in _VITEST_EXTENDS_SPEC_RE.finditer(text):
        spec = m.group(2).strip()
        if _bare(spec):
            out.append(spec)            # `extends` IS the base, by definition
    return out


def _vitest_config_files(root: Path, is_config: "Any" = None,
                         also: "Any" = None, also_found: "list[Path] | None" = None,
                         unlisted: "list[Path] | None" = None,
                         ) -> "tuple[list[Path], bool, list[Path]]":
    found: list[Path] = []
    manifests: list[Path] = []
    truncated = False
    root = root.resolve()
    stack: list[tuple[Path, int]] = [(root, 0)]

    def _may_hold_config(d: Path) -> bool:
        try:
            if (d / "package.json").exists():
                return True
            for i, child in enumerate(d.iterdir()):
                if i >= 200:
                    return True     # too wide to rule out — fail closed
                if child.is_dir() and (child / "package.json").exists():
                    return True
            return False
        except OSError:
            return True     # cannot tell ⇒ assume it might, and fail closed

    while stack and len(found) < _VITEST_CONFIG_MAX_FILES:
        base, depth = stack.pop(0)
        try:
            entries = sorted(base.iterdir())
        except OSError:
            truncated = True
            if unlisted is not None:
                unlisted.append(base)
            continue
        for entry in entries:
            try:
                is_link = entry.is_symlink()
                is_dir = entry.is_dir()
            except OSError:
                truncated = True
                if unlisted is not None:
                    unlisted.append(entry)
                continue
            if is_dir:
                if entry.name in _VITEST_SKIP_DIRS or (
                        entry.name.startswith(".")
                        and entry.name in _VITEST_SKIP_DOT_DIRS):
                    continue            # never a workspace — deliberately not a gap
                if is_link:
                    if entry.name.startswith("bazel-"):
                        continue
                    truncated = truncated or _may_hold_config(entry)
                elif entry.name in _VITEST_PRUNE_MAYBE_WORKSPACE:
                    truncated = truncated or _may_hold_config(entry)
                elif depth < _VITEST_CONFIG_MAX_DEPTH:
                    stack.append((entry, depth + 1))
                else:
                    truncated = truncated or _may_hold_config(entry)
            elif entry.name == "package.json":
                manifests.append(entry)
            elif also is not None and also_found is not None and also(entry.name):
                also_found.append(entry)
            elif (is_config or _is_vitest_config_name)(entry.name):
                found.append(entry)
                if len(found) >= _VITEST_CONFIG_MAX_FILES:
                    truncated = True
                    break
    return found, (truncated or bool(stack)), manifests


def _vitest_line_at(text: str, pos: int) -> "tuple[int, str]":
    start = text.rfind("\n", 0, pos) + 1
    end = text.find("\n", pos)
    return text.count("\n", 0, pos) + 1, text[start:end if end >= 0 else None].strip()


def _resolve_local_import(frm: Path, spec: str, root: Path) -> "Path | None":
    base = (frm.parent / spec)
    cands = [base] + [Path(str(base) + e) for e in _VITEST_RESOLVE_EXTS]
    for js, ts in ((".js", ".ts"), (".mjs", ".mts"), (".cjs", ".cts")):
        if spec.endswith(js):
            cands.append(Path(str(base)[: -len(js)] + ts))
    cands += [base / f"index{e}" for e in _VITEST_RESOLVE_EXTS]
    for c in cands:
        try:
            if c.is_file():
                r = c.resolve()
                r.relative_to(root)         # outside the repo ⇒ ValueError
                return r
        except (OSError, ValueError):
            continue
    return None


def _read_config_text(path: Path) -> "str | None":
    if not _inside_scan_root(path):
        raise PermissionError(f"refusing to read config outside scan root: {path}")
    data = path.read_bytes()                        # OSError → caller's handler
    for bom in (b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff", b"\xff\xfe", b"\xfe\xff"):
        if data.startswith(bom):
            return None                             # UTF-16 / UTF-32
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _iso_block(**overrides: Any) -> dict[str, Any]:
    block: dict[str, Any] = {
        "runner": None,
        "configs": [],
        "unreadable": [],
        "unresolved_imports": [],
        "isolate_unresolved": [],
        "readable": False,
        "truncated": True,
        "isolation_opt_out": False,
        "opt_out_scope": "repo",
        "opt_out_evidence": [],
        "opt_out_evidence_count": 0,
        "opt_out_configs": [],
        "vm_pool": False,
        "error": None,
        "verdict": "unknown",
        "isolated_test_files": {},
    }
    block.update(overrides)
    return block


_ISOLATED_TEST_FILE_RE = re.compile(
    r"(?:^|[._-])(?:test|spec)s?\.[cm]?[jt]sx?$", re.IGNORECASE)
_TEST_BLOCK_RE = re.compile(
    r"(?:^|[^\w.])(?:test|it)\s*\(\s*(?P<quote>['\"])"
    r"(?P<name>.*?)(?P=quote)\s*,",
    re.DOTALL,
)
_TEST_ISOLATION_LITERAL_RE = re.compile(
    r"\b(?:createSchema|schemaFor|useSchema|createDatabase|createTestDatabase|"
    r"databaseFor|prefixFor|usePrefix)\s*\(\s*(['\"])([A-Za-z0-9_.-]+)\1",
    re.IGNORECASE,
)


def _js_position_is_quoted(text: str, position: int) -> bool:
    quote = ""
    index = 0
    while index < position:
        char = text[index]
        if quote:
            if char == "\\":
                index += 2
                continue
            if char == quote:
                quote = ""
        elif char in "'\"`":
            quote = char
        index += 1
    return bool(quote)


def _isolated_test_source_facts(root: Path) -> dict[str, dict[str, str]]:
    facts: dict[str, dict[str, str]] = {}
    seen = 0
    marker_count = 0
    skipped = {".git", "node_modules", "vendor", "dist", "build", ".next"}
    for directory, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name not in skipped]
        for filename in filenames:
            if not _ISOLATED_TEST_FILE_RE.search(filename):
                continue
            seen += 1
            if seen > 500:
                return {}
            path = Path(directory) / filename
            try:
                resolved = path.resolve(strict=True)
                resolved.relative_to(root)
                if resolved.stat().st_size > 256_000:
                    continue
                source = _tal_strip_js_comments(resolved.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, ValueError):
                continue
            starts = [match for match in _TEST_BLOCK_RE.finditer(source)
                      if not _js_position_is_quoted(source, match.start())]
            if len(starts) < 4:
                continue
            markers: dict[str, str] = {}
            complete = True
            for index, match in enumerate(starts):
                end = starts[index + 1].start() if index + 1 < len(starts) else len(source)
                chunk = source[match.start():end]
                close = re.search(r"(?m)^\s*}\)\s*;?\s*$", chunk)
                if close is None:
                    complete = False
                    break
                chunk = chunk[:close.end()]
                values = {
                    hit.group(2).casefold()
                    for hit in _TEST_ISOLATION_LITERAL_RE.finditer(chunk)
                    if not _js_position_is_quoted(chunk, hit.start())
                }
                test_name = match.group("name").strip()
                if len(values) != 1 or not test_name or test_name in markers:
                    complete = False
                    break
                markers[test_name] = next(iter(values))
            if complete and len(set(markers.values())) == len(markers):
                facts[path.relative_to(root).as_posix()] = markers
                marker_count += len(markers)
                if len(facts) > 100 or marker_count > 1000:
                    return {}
    return facts


def _isolation_verdict(block: dict[str, Any]) -> str:
    if block.get("isolation_opt_out"):
        return "opted_out"
    if (block.get("error") or block.get("truncated") or block.get("unreadable")
            or block.get("unresolved_imports") or block.get("isolate_unresolved")
            or not block.get("configs")):
        return "unknown"
    if block.get("vm_pool"):
        return "not_applicable"
    return "isolation_on"


def _read_test_runner_isolation(root: Path) -> dict[str, Any]:
    try:
        from pytest_startup import read_config as _read_pytest_startup_config

        isolation = _read_test_runner_isolation_unguarded(root)
        pytest_config = _read_pytest_startup_config(root)
        if pytest_config:
            isolation["pytest"] = pytest_config
        return isolation
    except Exception as e:  # noqa: BLE001 — fail closed, never take the scan down
        print(f"ci-speedup: the vitest config reader failed "
              f"({type(e).__name__}: {e}); the per-file-isolation lever (OPT78) "
              "will be WITHHELD for this repo — this is a scanner failure, not a "
              "fact about the repo.", file=sys.stderr)
        return _iso_block(error=type(e).__name__)


def _read_test_runner_isolation_unguarded(root: Path) -> dict[str, Any]:
    root = root.resolve()
    configs: list[str] = []
    unreadable: list[str] = []
    unresolved: list[str] = []
    unresolved_isolate: list[str] = []
    evidence: list[str] = []
    opt_out_configs: list[str] = []
    vitest_signal = False
    vm_pool = False
    paths, truncated, manifests = _vitest_config_files(root)

    def _rel(path: Path) -> str:
        try:
            return path.relative_to(root).as_posix()
        except ValueError:                                  # pragma: no cover
            return path.name

    queue = list(paths)
    seen = {p.resolve() for p in queue}
    followed = 0
    while queue:
        path = queue.pop(0)
        name = _rel(path)
        try:
            text = _read_config_text(path)
        except OSError:
            text = None
        if text is None:
            unreadable.append(name)
            continue
        configs.append(name)
        if "vitest" in text.lower() or Path(name).name.lower().startswith("vitest"):
            vitest_signal = True
        hits: dict[int, str] = {}
        unresolved_hits: dict[int, str] = {}
        for m in _VITEST_ISOLATE_TOKEN_RE.finditer(text):
            v = _VITEST_ISOLATE_VALUE_RE.match(text, m.end())
            ln, src = _vitest_line_at(text, m.start())
            if v and v.group(1) == "true":
                continue                    # the one reading that is isolation ON
            if v and v.group(1) == "false":
                hits.setdefault(ln, src)    # RESOLVED: the repo opts out
            else:
                unresolved_hits.setdefault(ln, src)   # cannot be read either way
        for rx in (_VITEST_NO_ISOLATE_FLAG_RE, _VITEST_SINGLE_WORKER_RE):
            for m in rx.finditer(text):
                ln, src = _vitest_line_at(text, m.start())
                hits.setdefault(ln, src)
                unresolved_hits.pop(ln, None)
        if hits:
            opt_out_configs.append(name)
        evidence += [f"{name}:{ln}: {src[:160]}" for ln, src in sorted(hits.items())]
        unresolved_isolate += [f"{name}:{ln}: {src[:160]}"
                               for ln, src in sorted(unresolved_hits.items())]
        vm_pool = vm_pool or bool(_VITEST_VM_POOL_RE.search(text))
        for m in _VITEST_IMPORT_SPEC_RE.finditer(text):
            spec = m.group(2).strip()
            if spec.startswith("./") or spec.startswith("../"):
                target = _resolve_local_import(path, spec, root)
                if target is None:
                    unresolved.append(f"{name}: {spec}")
                elif target not in seen:
                    seen.add(target)
                    followed += 1
                    if followed > _VITEST_CONFIG_MAX_FOLLOW:
                        unresolved.append(f"{name}: {spec} (follow cap)")
                    else:
                        queue.append(target)
        unresolved += [f"{name}: {spec}" for spec in _unfollowable_config_bases(text)]
    for path in manifests:
        name = _rel(path)
        try:
            text = _read_config_text(path)
        except OSError:
            text = None
        if text is None:
            unreadable.append(name)
            continue
        for m in _VITEST_NO_ISOLATE_FLAG_RE.finditer(text):
            ln, src = _vitest_line_at(text, m.start())
            evidence.append(f"{name}:{ln}: {src[:160]}")
            if name not in opt_out_configs:
                opt_out_configs.append(name)
        if re.search(r"(?<![\w-])vitest(?![\w-])", text):
            vitest_signal = True
        vm_pool = vm_pool or bool(_VITEST_VM_POOL_RE.search(text))
    block = _iso_block(
        runner=("vitest" if vitest_signal else ("vite" if configs else None)),
        configs=sorted(configs),
        unreadable=sorted(unreadable),
        unresolved_imports=sorted(set(unresolved)),
        isolate_unresolved=sorted(set(unresolved_isolate)),
        readable=bool(configs),
        truncated=truncated,
        isolation_opt_out=bool(evidence),
        opt_out_evidence=evidence[:4],
        opt_out_evidence_count=len(evidence),
        opt_out_configs=sorted(set(opt_out_configs)),
        vm_pool=vm_pool,
        isolated_test_files=(_isolated_test_source_facts(root)
                             if vitest_signal else {}),
    )
    block["verdict"] = _isolation_verdict(block)
    return block


_TAL_RULES_PATH = (Path(__file__).resolve().parents[1] / "references"
                   / "type-aware-lint-rules.tsv")  # report-defaults: internal
_TAL_RULES_CACHE: "dict[str, dict[str, Any]] | None" = None
_ESLINT_FLAT_NAMES = frozenset(f"eslint.config.{e}"
                               for e in ("js", "mjs", "cjs", "ts", "mts", "cts"))
_ESLINT_RC_NAMES = frozenset({".eslintrc", ".eslintrc.js", ".eslintrc.cjs",
                              ".eslintrc.json", ".eslintrc.yaml", ".eslintrc.yml"})
_TAL_MAX_FOLLOW = 40
_TAL_TYPED_RULE_SOURCE_RE = re.compile(r"\bgetParserServices\b|\bgetTypeChecker\b")
_TAL_PARSER_OPTIONS_RE = re.compile(r"""(?<![\w$.])(["']?)parserOptions\1\s*[:=]\s*""")
_TAL_PROJECT_KEY_RE = re.compile(
    r"""(?<![\w$.-])(["']?)(projectService|project)\1\s*:\s*""")
_TAL_PROJECT_SHORTHAND_RE = re.compile(r"[{,]\s*(projectService|project)\s*(?=[,}])")
_TAL_RULE_KEY_RE = re.compile(r"""(["'])(@?[\w.-]+/[\w./-]+)\1\s*:\s*""")
_TAL_PRESET_REF = (r"(?:\bconfigs\s*\??\.\s*|\bconfigs\s*\[\s*['\"]|\.\.\.\s*"
                   r"|['\"](?:plugin:)?@?[\w.-]+/)")
_TAL_PRESET_CAMEL_RE = re.compile(
    _TAL_PRESET_REF + r"(recommended|strict|stylistic)TypeChecked(?:Only)?(?![\w$])")
_TAL_PRESET_KEBAB_RE = re.compile(
    _TAL_PRESET_REF + r"(recommended|strict|stylistic)-type-checked(?:-only)?(?![\w-])")
_TAL_PRESET_LEGACY_RE = re.compile(
    _TAL_PRESET_REF + r"recommended-requiring-type-checking(?![\w-])")
_TAL_TSESLINT_BINDING_RE = re.compile(
    r"""(?:\bimport\s+(?:\*\s+as\s+)?([\w$]+)\s+from\s*|"""
    r"""\b(?:const|let|var)\s+([\w$]+)\s*=\s*require\s*\(\s*)"""
    r"""["'](?:typescript-eslint|@typescript-eslint/eslint-plugin)["']""")
_TAL_TSESLINT_DEFAULT_NAMES = ("tseslint", "typescriptEslint", "tsEslint",
                               "tsPlugin", "typescriptEslintPlugin")
_TAL_PRESET_ALL_LEGACY_RE = re.compile(r"plugin:@typescript-eslint/all(?![\w-])")
_TAL_TSESLINT_NAMED_IMPORT_RE = re.compile(
    r"""\bimport\s+(?:[\w$]+\s*,\s*)?\{([^}]*)\}\s*from\s*"""
    r"""["'](?:typescript-eslint|@typescript-eslint/eslint-plugin)["']""")


def _tal_all_preset_match(text: str) -> "re.Match[str] | None":
    names = {a or b for a, b in _TAL_TSESLINT_BINDING_RE.findall(text)}
    names |= set(_TAL_TSESLINT_DEFAULT_NAMES)
    member = re.compile(
        r"(?:(?<=\.\.\.)|(?<![\w$.]))(?:" + "|".join(re.escape(n) for n in sorted(names))
        + r")\s*\??\.\s*configs\s*\??\.\s*all(?![\w$])")
    found = member.search(text) or _TAL_PRESET_ALL_LEGACY_RE.search(text)
    if found:
        return found
    cfg_names = set()
    for clause in _TAL_TSESLINT_NAMED_IMPORT_RE.findall(text):
        for part in clause.split(","):
            m = re.fullmatch(r"\s*configs(?:\s+as\s+([\w$]+))?\s*", part)
            if m:
                cfg_names.add(m.group(1) or "configs")
    if not cfg_names:
        return None
    bare = re.compile(
        r"(?:(?<=\.\.\.)|(?<![\w$.]))(?:" + "|".join(re.escape(n) for n in sorted(cfg_names))
        + r")\s*\??\.\s*all(?![\w$])")
    return bare.search(text)


def _load_type_aware_rules() -> "dict[str, dict[str, Any]]":
    global _TAL_RULES_CACHE
    if _TAL_RULES_CACHE is None:
        out: dict[str, dict[str, Any]] = {}
        for line in _TAL_RULES_PATH.read_text(encoding="utf-8").splitlines():
            if not line.strip() or line.startswith("#"):
                continue
            rule, base, presets = line.split("\t")
            if rule in out:
                raise ValueError(f"duplicate rule row in {_TAL_RULES_PATH.name}: {rule}")
            out[rule] = {"syntax_only_equivalent": None if base == "-" else base,
                         "presets": [] if presets == "-" else presets.split(",")}
        _TAL_RULES_CACHE = out
    return _TAL_RULES_CACHE


def _is_eslint_config_name(name: str) -> bool:
    return name in _ESLINT_FLAT_NAMES or name in _ESLINT_RC_NAMES


def _tal_strip_js_comments(text: str) -> str:
    out = list(text)
    i, n, quote = 0, len(text), ""
    while i < n:
        c = text[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = ""
            i += 1
            continue
        if c in "'\"`":
            quote = c
        elif text.startswith("//", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            for k in range(i, j):
                out[k] = " "
            i = j
            continue
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            for k in range(i, j):
                if out[k] != "\n":
                    out[k] = " "
            i = j
            continue
        i += 1
    return "".join(out)


def _tal_balanced(text: str, start: int) -> str:
    pairs = {"{": "}", "[": "]"}
    stack: list[str] = []
    quote = ""
    i = start
    while i < len(text):
        c = text[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = ""
        elif c in "'\"`":
            quote = c
        elif c in pairs:
            stack.append(pairs[c])
        elif stack and c == stack[-1]:
            stack.pop()
            if not stack:
                return text[start:i + 1]
        i += 1
    return text[start:]


_TAL_LITERAL_END_RE = re.compile(r"\s*(?:[,}\]\n]|$)")


def _tal_value(text: str, pos: int) -> "tuple[str, str]":
    m = re.match(r"\s*", text[pos:])
    pos += m.end() if m else 0
    rest = text[pos:]
    for word in ("true", "false"):
        if rest.startswith(word) and _TAL_LITERAL_END_RE.match(rest, len(word)) \
                and not re.match(r"[\w$]", rest[len(word):len(word) + 1]):
            return word, word
    if rest[:1] in ("'", '"'):
        end = rest.find(rest[0], 1)
        if end > 0 and _TAL_LITERAL_END_RE.match(rest, end + 1):
            return "string", rest[:end + 1]
        return "other", rest.split("\n", 1)[0].strip()
    if rest[:1] == "[":
        lit = _tal_balanced(text, pos)
        inner = lit[1:-1].strip()
        if inner and re.fullmatch(r"""(\s*(['"])[^'"\n]*\2\s*,?)+""", inner):
            return "array_of_strings", lit
        return "other", lit.split("\n", 1)[0]
    if rest[:1] == "{":
        return "object", _tal_balanced(text, pos)
    return "other", rest.split("\n", 1)[0].strip().rstrip(",")


_TAL_SEVERITY = {"off": "off", "0": "off", "warn": "on", "error": "on",
                 "1": "on", "2": "on"}


def _tal_rule_state_js(text: str, pos: int) -> str:
    m = re.match(r"""\s*(?:\[\s*)?(?:(['"])(\w+)\1|(\d))(?=\s*[,\]}\n])""", text[pos:])
    if not m:
        return "unresolved"
    return _TAL_SEVERITY.get((m.group(2) or m.group(3) or "").lower(), "unresolved")


def _tal_rule_state_obj(value: Any) -> str:
    if isinstance(value, list):
        value = value[0] if value else None
    if isinstance(value, bool):
        return "unresolved"
    return _TAL_SEVERITY.get(str(value).lower(), "unresolved") \
        if isinstance(value, (str, int)) else "unresolved"


def _tal_presets_in(text: str) -> list[str]:
    found = {m.group(1) for m in _TAL_PRESET_CAMEL_RE.finditer(text)}
    found |= {m.group(1) for m in _TAL_PRESET_KEBAB_RE.finditer(text)}
    if _TAL_PRESET_LEGACY_RE.search(text):
        found.add("recommended")
    if _tal_all_preset_match(text):
        found.add("all")
    return sorted(found)


_TAL_SHARED_ALLOWLIST = frozenset({
    "prettier", "eslint-config-prettier", "next", "eslint-config-next",
    "next/core-web-vitals", "next/typescript", "eslint-config-next/core-web-vitals",
    "eslint-config-next/typescript"})
_TAL_SHARED_IMPORT_RE = re.compile(
    r"^(?:eslint-config(?:-[\w.-]+)?|@(?!eslint/|typescript-eslint/)[\w.-]+/"
    r"(?![\w./-]*eslint-plugin)[\w./-]*\beslint\b[\w./-]*)(?:/[\w./-]*)?$")
_TAL_IMPORT_ONLY_RE = re.compile(
    r"""(?:\bfrom\s*|\bimport\s*\(\s*|\bimport\s+|\brequire\s*\(\s*)(["'])([^"'\n]+)\1""")
_TAL_EXTENDS_RE = re.compile(r"""(?<![\w$.])(["']?)extends\1\s*:\s*""")
_TAL_ROOT_TRUE_RE = re.compile(r"""(?<![\w$.])(["']?)root\1\s*:\s*true(?![\w$])""")


def _tal_is_relative(spec: str) -> bool:
    return spec.startswith("./") or spec.startswith("../")


def _tal_shared_from_extends(specs: "list[str]") -> list[str]:
    return [s for s in specs
            if s and not s.startswith(("eslint:", "plugin:", ".", "/"))
            and s not in _TAL_SHARED_ALLOWLIST]


_TAL_DISABLE_TYPE_CHECKED_RE = re.compile(
    r"""\bconfigs\s*\??\.\s*disableTypeChecked(?![\w$])"""
    r"""|["'](?:plugin:)?@?[\w.-]+/disable-type-checked["']""")
_TAL_FILES_KEY_RE = re.compile(r"""(?<![\w$.])(["']?)files\1\s*:""")


def _tal_objects(text: str) -> "list[tuple[int, int]]":
    out: list[tuple[int, int]] = []
    stack: list[int] = []
    quote = ""
    i = 0
    while i < len(text):
        c = text[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = ""
        elif c in "'\"`":
            quote = c
        elif c == "{":
            stack.append(i)
        elif c == "}" and stack:
            out.append((stack.pop(), i))
        i += 1
    return out


def _tal_scoped(text: str, objs: "list[tuple[int, int]]", pos: int) -> bool:
    for s, e in objs:
        if not (s < pos < e):
            continue
        for m in _TAL_FILES_KEY_RE.finditer(text, s + 1, e):
            if not any(s < cs < m.start() < ce for cs, ce in objs):
                return True
    return False


def _tal_read_js(text: str, name: str, flat: bool = True) -> dict[str, Any]:
    code = _tal_strip_js_comments(text)
    evidence: list[str] = []
    unresolved: list[str] = []
    explicit: dict[str, set[str]] = {}
    sets_off = False
    extends: list[str] = []
    for m in _TAL_EXTENDS_RE.finditer(code):
        kind, lit = _tal_value(code, m.end())
        if kind in ("string", "array_of_strings"):
            extends += re.findall(r"""["']([^"'\n]+)["']""", lit)
        elif kind == "other" and lit[:1] == "[":
            extends += re.findall(r"""["']([^"'\n]+)["']""",
                                  _tal_balanced(code, code.index(lit, m.end())))
    imports = [m.group(2).strip() for m in _TAL_IMPORT_ONLY_RE.finditer(code)]
    shared = [s for s in imports if not _tal_is_relative(s)
              and _TAL_SHARED_IMPORT_RE.match(s) and s not in _TAL_SHARED_ALLOWLIST]
    if not flat:
        shared += _tal_shared_from_extends(extends)

    def _line(pos: int) -> str:
        ln, src = _vitest_line_at(code, pos)
        return f"{name}:{ln}: {src[:160]}"

    for m in _TAL_PARSER_OPTIONS_RE.finditer(code):
        kind, lit = _tal_value(code, m.end())
        if kind != "object":
            unresolved.append(_line(m.start()))
            continue
        if re.search(r"\.\.\.", lit):
            unresolved.append(_line(m.start()))       # a spread can override anything
        base = code.index(lit, m.end())
        for k in _TAL_PROJECT_KEY_RE.finditer(lit):
            vkind, _src = _tal_value(lit, k.end())
            at = base + k.start()
            if vkind in ("true", "string", "array_of_strings") or (
                    vkind == "object" and k.group(2) == "projectService"):
                evidence.append(_line(at))
            elif vkind == "false" or (vkind == "other" and re.fullmatch(
                    r"(?:null|undefined)\s*[,}\]]?", _src.strip())):
                sets_off = True       # `false` / `null` / `undefined`: documented OFF
                continue
            else:
                unresolved.append(_line(at))
        for k in _TAL_PROJECT_SHORTHAND_RE.finditer(lit):
            unresolved.append(_line(base + k.start()))
    presets = _tal_presets_in(code)
    for p in presets:
        hit = (_tal_all_preset_match(code) if p == "all" else
               (_TAL_PRESET_CAMEL_RE.search(code) or _TAL_PRESET_KEBAB_RE.search(code)
                or _TAL_PRESET_LEGACY_RE.search(code)))
        if hit:
            evidence.append(_line(hit.start()))
    objs = _tal_objects(code)
    if evidence:
        for m in _TAL_DISABLE_TYPE_CHECKED_RE.finditer(code):
            if not _tal_scoped(code, objs, m.start()):
                unresolved.append(_line(m.start()))
    for m in _TAL_RULE_KEY_RE.finditer(code):
        state = _tal_rule_state_js(code, m.end())
        if state == "off" and _tal_scoped(code, objs, m.start()):
            state = "off_scoped"
        explicit.setdefault(m.group(2), set()).add(state)
    return {"evidence": sorted(set(evidence)), "unresolved": sorted(set(unresolved)),
            "presets": presets, "explicit": explicit, "sets_off": sets_off,
            "root": bool(_TAL_ROOT_TRUE_RE.search(code)),
            "extends": [e for e in extends if _tal_is_relative(e)],
            "shared": sorted(set(shared))}


def _tal_read_obj(obj: Any, name: str) -> dict[str, Any]:
    evidence: list[str] = []
    unresolved: list[str] = []
    presets: set[str] = set()
    explicit: dict[str, set[str]] = {}
    sets_off = False
    disable_unscoped = False
    extends: list[str] = []
    blocks = [obj] if isinstance(obj, dict) else []
    if isinstance(obj, dict) and isinstance(obj.get("overrides"), list):
        blocks += [o for o in obj["overrides"] if isinstance(o, dict)]
    for b in blocks:
        po = b.get("parserOptions")
        if po is not None and not isinstance(po, dict):
            unresolved.append(f"{name}: parserOptions is not a mapping")
        for key in ("project", "projectService"):
            if not isinstance(po, dict) or key not in po:
                continue
            v = po.get(key)
            if v is None or v is False:
                sets_off = True       # `false` / `null`: documented OFF
                continue
            if v is True or (isinstance(v, str) and v) or (
                    isinstance(v, list) and v and all(isinstance(x, str) and x for x in v)) or (
                    key == "projectService" and isinstance(v, dict)):
                evidence.append(f"{name}: parserOptions.{key}: {json.dumps(v)[:120]}")
            else:
                unresolved.append(f"{name}: parserOptions.{key}: {json.dumps(v)[:120]}")
        ext = b.get("extends")
        for e in ([ext] if isinstance(ext, str) else ext if isinstance(ext, list) else []):
            extends.append(str(e))
            got = _tal_presets_in(json.dumps(str(e)))
            if got:
                presets |= set(got)
                evidence.append(f"{name}: extends {e}")
        scoped = b is not obj           # every `overrides[]` entry has `files`
        for e in ([ext] if isinstance(ext, str) else ext if isinstance(ext, list) else []):
            if not scoped and _TAL_DISABLE_TYPE_CHECKED_RE.search(json.dumps(str(e))):
                disable_unscoped = True
        rules = b.get("rules")
        if isinstance(rules, dict):
            for r, v in rules.items():
                if "/" in str(r):
                    state = _tal_rule_state_obj(v)
                    if state == "off" and scoped:
                        state = "off_scoped"
                    explicit.setdefault(str(r), set()).add(state)
    if disable_unscoped and evidence:
        unresolved.append(f"{name}: extends disable-type-checked for every file")
    return {"evidence": sorted(set(evidence)), "unresolved": sorted(set(unresolved)),
            "presets": sorted(presets), "explicit": explicit, "sets_off": sets_off,
            "root": bool(isinstance(obj, dict) and obj.get("root") is True),
            "extends": [e for e in extends if _tal_is_relative(e)],
            "shared": sorted(set(_tal_shared_from_extends(extends)))}


def _tal_parse_obj_text(text: str) -> Any:
    stripped = _tal_strip_js_comments(text)
    for cand in (stripped, re.sub(r",(\s*[}\]])", r"\1", stripped)):
        try:
            return json.loads(cand)
        except ValueError:
            continue
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError:
        return None


def _tal_is_obj_config(name: str) -> bool:
    return name.endswith((".json", ".yaml", ".yml")) or name == ".eslintrc"


def _tal_read_any(path: Path, text: str, name: str, flat: bool
                  ) -> "dict[str, Any] | None":
    if _tal_is_obj_config(path.name):
        obj = _tal_parse_obj_text(text)
        return _tal_read_obj(obj, name) if isinstance(obj, dict) else None
    return _tal_read_js(text, name, flat=flat)


_TAL_IMPORT_BINDING_RE = re.compile(
    r"""(?:\bimport\s+([\w$]+)\s*(?:,\s*\{[^}]*\})?\s+from\s*"""
    r"""|\bimport\s+\*\s+as\s+([\w$]+)\s+from\s*"""
    r"""|\b(?:const|let|var)\s+([\w$]+)\s*=\s*require\s*\(\s*)(["'])([^"'\n]+)\4""")
_TAL_PLUGINS_RE = re.compile(r"""(?<![\w$.])(["']?)plugins\1\s*:\s*(?=\{)""")
_TAL_PLUGIN_ENTRY_RE = re.compile(
    r"""(["']?)([\w@./-]+)\1\s*:\s*([\w$]+)(?=\s*[,}])|(?<=[{,])\s*([\w$]+)\s*(?=[,}])""")


class _TalCustomRules:

    def __init__(self) -> None:
        self.typed: list[tuple[Path, str, str, str]] = []   # path, stem, source, code
        self.importers: dict[Path, list[tuple[Path, "str | None", str]]] = {}
        self.ns_paths: dict[str, Path] = {}

    def lookup(self, ns: str, short: str) -> "tuple[str, str] | str | None":
        key_re = re.compile(r"(?<![\w$-])(['\"]?)" + re.escape(short) + r"\1\s*:")
        unproven = False
        for path, stem, source, code in self.typed:
            for imp, binding, imp_code in self.importers.get(path, []):
                if binding and re.search(
                        r"(?<![\w$-])(['\"]?)" + re.escape(short) + r"\1\s*:\s*"
                        + re.escape(binding) + r"(?![\w$])", imp_code):
                    if self.ns_paths.get(ns) == imp:
                        return "typed", source
                    unproven = True
            if stem == short or key_re.search(code):
                unproven = True
        return "unproven" if unproven else None


def _tal_follow(path: Path, text: str, root: Path, rel: "Any", flat: bool,
                first_specs: "list[str]"
                ) -> "tuple[_TalCustomRules, list[str], list[dict[str, Any]]]":
    custom = _TalCustomRules()
    typed_paths: list[tuple[Path, str]] = []
    texts: dict[Path, str] = {}
    unresolved: list[str] = []
    reads: list[dict[str, Any]] = []
    start = path.resolve()
    queue: list[tuple[Path, str, list[str]]] = [(start, text, list(first_specs))]
    seen = {start}
    followed = 0
    while queue:
        cur, cur_text, specs = queue.pop(0)
        code = "" if _tal_is_obj_config(cur.name) else _tal_strip_js_comments(cur_text)
        texts[cur] = code
        if cur != start:
            if _TAL_TYPED_RULE_SOURCE_RE.search(code):
                typed_paths.append((cur, rel(cur)))
            else:
                r = _tal_read_any(cur, cur_text, rel(cur), flat)
                if r is None:
                    unresolved.append(f"{rel(cur)} (unreadable)")
                else:
                    reads.append(r)
                    specs = specs + r["extends"]
        bindings: dict[str, str] = {}
        for m in _TAL_IMPORT_BINDING_RE.finditer(code):
            bindings.setdefault(m.group(5).strip(), m.group(1) or m.group(2) or m.group(3))
        local_paths: dict[str, Path] = {}
        all_specs = [m.group(2).strip() for m in _VITEST_IMPORT_SPEC_RE.finditer(code)]
        for spec in all_specs + specs:
            if not _tal_is_relative(spec):
                continue
            target = _resolve_local_import(cur, spec, root)
            if target is None:
                unresolved.append(f"{rel(cur)}: {spec}")
                continue
            binding = bindings.get(spec)
            if binding:
                local_paths[binding] = target
            if (cur, binding, code) not in custom.importers.setdefault(target, []):
                custom.importers[target].append((cur, binding, code))
            if target in seen:
                continue
            seen.add(target)
            followed += 1
            if followed > _TAL_MAX_FOLLOW:
                unresolved.append(f"{rel(cur)}: {spec} (follow cap)")
                continue
            try:
                t = _read_config_text(target)
            except OSError:
                t = None
            if t is None:
                unresolved.append(f"{rel(cur)}: {spec} (unreadable)")
                continue
            queue.append((target, t, []))
        for m in _TAL_PLUGINS_RE.finditer(code):
            lit = _tal_balanced(code, m.end())
            for e in _TAL_PLUGIN_ENTRY_RE.finditer(lit):
                ns, binding = (e.group(2), e.group(3)) if e.group(3) else (e.group(4), e.group(4))
                if ns and binding in local_paths:
                    custom.ns_paths.setdefault(ns, local_paths[binding])
    for p, source in typed_paths:
        stem = p.name.split(".")[0]
        if stem == "index":
            stem = p.parent.name
        custom.typed.append((p, stem, source, texts.get(p, "")))
    return custom, unresolved, reads


def _tal_merge(read: dict[str, Any], others: "list[dict[str, Any]]") -> dict[str, Any]:
    out = {"evidence": list(read["evidence"]), "unresolved": list(read["unresolved"]),
           "presets": sorted(set(read["presets"]).union(
               *(o["presets"] for o in others))),
           "explicit": {k: set(v) for k, v in read["explicit"].items()},
           "sets_off": read.get("sets_off", False)
           or any(o.get("sets_off") for o in others),
           "root": read.get("root", False),
           "shared": sorted(set(read.get("shared") or []).union(
               *(o.get("shared") or [] for o in others)))}
    for o in others:
        out["evidence"] += o["evidence"]
        out["unresolved"] += o["unresolved"]
        for k, v in o["explicit"].items():
            out["explicit"].setdefault(k, set()).update(v)
    out["evidence"] = sorted(set(out["evidence"]))
    out["unresolved"] = sorted(set(out["unresolved"]))
    return out


def _tal_block(**overrides: Any) -> dict[str, Any]:
    block: dict[str, Any] = {
        "configs": [],
        "unreadable": [],
        "truncated": True,
        "package_scripts": {},
        "package_scripts_unreadable": [],
        "eslint_versions": {},
        "rules_source": "references/type-aware-lint-rules.tsv",
        "error": None,
        "tool_versions": {},
        "config_files": {},
        "eslint_config_facts": {},
        "pnpm_catalogs": {},
        "pnpm_catalogs_unreadable": False,
        "prettier_plugins": {},
        "prettier_plugin_files": {},
        "prettier_config_unreadable": {},
        "package_manager": None,
        "package_manager_dirs": {},
    }
    unknown = set(overrides) - set(block)
    if unknown:
        raise KeyError(f"_tal_block: not a type_aware_lint key: {sorted(unknown)}")
    block.update(overrides)
    return block


_TAL_LOCKFILES = ("bun.lock", "bun.lockb", "package-lock.json", "npm-shrinkwrap.json",
                  "pnpm-lock.yaml", "yarn.lock")
_TAL_PNPMFILES = (".pnpmfile.cjs", ".pnpmfile.mjs")
_TAL_PNP_FILES = (".pnp.cjs", ".pnp.js", ".pnp.loader.mjs")


def _tal_npmrc_pnpmfile(text: str) -> "str | None":
    for line in text.splitlines():
        ln = line.strip()
        if not ln or ln[0] in "#;" or "=" not in ln:
            continue
        key, _eq, val = ln.partition("=")
        if key.strip() == "pnpmfile" and val.strip():
            return val.strip().strip("'\"")
    return None


def _tal_package_manager_read(root: Path) -> dict[str, Any]:
    lockfiles = sorted(n for n in _TAL_LOCKFILES if (root / n).is_file())
    pnpmfile = sorted(n for n in _TAL_PNPMFILES if (root / n).is_file())
    unreadable: list[str] = []
    pm_field: "str | None" = None
    pkg = root / "package.json"
    if pkg.is_file():
        try:
            text = _read_config_text(pkg)
            data = json.loads(text) if text is not None else None
        except (OSError, ValueError):
            data = None
        if not isinstance(data, dict):
            unreadable.append("package.json")
        elif isinstance(data.get("packageManager"), str):
            pm_field = data["packageManager"].strip()
    pnp_files = any((root / n).is_file() for n in _TAL_PNP_FILES)
    m = re.match(r"yarn@(\d+)", pm_field or "")
    berry = bool(m and int(m.group(1)) >= 2)
    linker: "str | None" = None
    yrc = root / ".yarnrc.yml"
    if yrc.is_file():
        try:
            text = _read_config_text(yrc)
            data = yaml.safe_load(text) if text is not None else None
            ok = text is not None
        except (OSError, yaml.YAMLError):
            data, ok = None, False
        if not ok or (data is not None and not isinstance(data, dict)):
            unreadable.append(".yarnrc.yml")
        else:
            raw = (data or {}).get("nodeLinker")
            if raw is not None and (not isinstance(raw, str) or "${" in raw):
                unreadable.append(".yarnrc.yml")
            elif isinstance(raw, str):
                linker = raw.strip()
            if ((("yarn.lock" in lockfiles)
                 or (isinstance(data, dict) and data.get("yarnPath")))
                    and not (m and int(m.group(1)) < 2)):
                berry = True
    yarn_pnp = pnp_files or linker == "pnp" or (berry and linker is None)
    npmrc = root / ".npmrc"
    if npmrc.is_file():
        try:
            text = _read_config_text(npmrc)
        except OSError:
            text = None
        if text is None:
            unreadable.append(".npmrc")
        else:
            hook = _tal_npmrc_pnpmfile(text)
            if hook:
                pnpmfile.append(f".npmrc pnpmfile: {hook}")
    ws = root / "pnpm-workspace.yaml"
    pnpm_workspace = ws.is_file()
    if pnpm_workspace:
        try:
            text = _read_config_text(ws)
            data = yaml.safe_load(text) if text is not None else None
        except (OSError, yaml.YAMLError):
            text, data = None, None
        if text is None:
            unreadable.append("pnpm-workspace.yaml")
        elif isinstance(data, dict) and data.get("pnpmfile"):
            pnpmfile.append(f"pnpm-workspace.yaml pnpmfile: {data.get('pnpmfile')}")
    return {"lockfiles": lockfiles, "package_manager_field": pm_field,
            "pnpm_workspace": pnpm_workspace, "pnpmfile": pnpmfile,
            "yarn_pnp": yarn_pnp, "node_linker": linker, "pnp_files": pnp_files,
            "unreadable": sorted(unreadable)}


def _tal_pnpm_catalogs(root: Path) -> dict[str, dict[str, str]]:
    return _tal_pnpm_catalogs_read(root)[0]


def _tal_pnpm_catalogs_read(root: Path) -> "tuple[dict[str, dict[str, str]], bool]":
    path = root / "pnpm-workspace.yaml"
    if not path.exists():
        return {}, False
    try:
        text = _read_config_text(path)
    except OSError:
        return {}, True
    if text is None:
        return {}, True
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        return {}, True
    if data is None:
        return {}, False
    if not isinstance(data, dict):
        return {}, True

    def _specs(m: Any) -> "dict[str, str] | None":
        if not isinstance(m, dict):
            return None
        return {str(k): str(v) for k, v in m.items()
                if isinstance(v, (str, int, float)) and not isinstance(v, bool)}

    bad = False
    out: dict[str, dict[str, str]] = {}
    named = data.get("catalogs")
    if isinstance(named, dict):
        for n, m in named.items():
            specs = _specs(m)
            if specs is not None:
                out[str(n)] = specs
            elif m is not None:
                bad = True
    elif named is not None:
        bad = True
    default = _specs(data.get("catalog"))
    if default is not None:
        out["default"] = {**out.get("default", {}), **default}
    elif data.get("catalog") is not None:
        bad = True
    return out, bad


_TAL_TOOL_PACKAGES = ("typescript", "prettier", "oxfmt", "oxlint", "eslint",
                      "@babel/core", "@swc/core", "webpack", "next", "vitest")
_TAL_PRETTIER_PLUGIN_RE = re.compile(
    r"^(?:prettier-plugin-[\w.-]+|@[\w.-]+/prettier-plugin(?:-[\w.-]+)?)$")
_TAL_CONFIG_FILE_RE = re.compile(
    r"^(\.prettierrc.*|prettier\.config\..+|babel\.config\..+|\.babelrc.*"
    r"|next\.config\..+)$")
_TAL_PLUGIN_PKG_RE = re.compile(r"(?:@([\w.-]+)/)?eslint-plugin(?:-([\w.-]+))?")
_TAL_PLUGINS_LIST_RE = re.compile(r"""["']?plugins["']?\s*:\s*\[([^\]]*)\]""")
_TAL_QUOTED_RE = re.compile(r"""["']([^"']+)["']""")
_TAL_LOCAL_RULES_RE = re.compile(
    r"eslint-plugin-local|local-rules|rulesdir|rulesDirectory"
    r"""|(?:from\s+|require\(\s*)["']\.{1,2}/[^"']*(?:rule|plugin)[^"']*["']"""
    r"|\bcreate\s*\(\s*context\b")


_TAL_PLUGIN_EXTENDS_RE = re.compile(r"""["'](plugin:[^"'\s]+)["']""")
_TAL_HOOKS_PRESET_PREFIX = "plugin:react-hooks/recommended"


def _tal_plugin_short(name: str) -> str:
    name = name.strip()
    m = _TAL_PLUGIN_PKG_RE.fullmatch(name)
    if m:
        scope, short = m.group(1), m.group(2)
        return (f"@{scope}" + (f"/{short}" if short else "")) if scope else (short or "")
    return name


def _tal_plugin_from_extends(spec: str) -> "str | None":
    if not spec.startswith("plugin:"):
        return None
    parts = spec[len("plugin:"):].split("/")
    if parts[0].startswith("@"):
        name = "/".join(parts[:2]) if len(parts) >= 3 else parts[0]
    else:
        name = parts[0]
    return _tal_plugin_short(name) or None


def _tal_obj_plugin_specs(obj: Any) -> "tuple[list[str], list[str]]":
    blocks = [obj] if isinstance(obj, dict) else []
    if isinstance(obj, dict) and isinstance(obj.get("overrides"), list):
        blocks += [o for o in obj["overrides"] if isinstance(o, dict)]
    plugins: list[str] = []
    extends: list[str] = []
    for b in blocks:
        pl = b.get("plugins")
        pl = [pl] if isinstance(pl, str) else list(pl) if isinstance(pl, dict) else pl
        if isinstance(pl, list):
            plugins += [str(x) for x in pl if isinstance(x, str)]
        ext = b.get("extends")
        ext = [ext] if isinstance(ext, str) else ext
        if isinstance(ext, list):
            extends += [x for x in ext if isinstance(x, str)]
    return plugins, extends


def _tal_fit_facts(text: str, obj: Any = None) -> dict[str, Any]:
    plugins: set[str] = set()
    for scope, name in _TAL_PLUGIN_PKG_RE.findall(text):
        plugins.add((f"@{scope}" + (f"/{name}" if name else "")) if scope else name)
    if isinstance(obj, dict):
        listed, extends = _tal_obj_plugin_specs(obj)
        plugins.update(_tal_plugin_short(p) for p in listed)
    else:
        for body in _TAL_PLUGINS_LIST_RE.findall(text):
            plugins.update(_TAL_QUOTED_RE.findall(body))
        extends = _TAL_PLUGIN_EXTENDS_RE.findall(text)
    for e in extends:
        p = _tal_plugin_from_extends(e)
        if p:
            plugins.add(p)
    plugins.discard("")
    return {"plugins": sorted(plugins),
            "local_rules": bool(_TAL_LOCAL_RULES_RE.search(text)),
            "exhaustive_deps": "react-hooks/exhaustive-deps" in text
            or any(e.startswith(_TAL_HOOKS_PRESET_PREFIX) for e in extends)}


_TAL_PRETTIER_DATA_CONFIGS = (".prettierrc", ".prettierrc.json", ".prettierrc.json5",
                              ".prettierrc.yaml", ".prettierrc.yml")


def _tal_is_prettier_config_name(name: str) -> bool:
    return name.startswith(".prettierrc") or name.startswith("prettier.config.")


def _tal_unlisted_folder(rel_dir: str) -> str:
    return f"{rel_dir or '.'}/ (folder could not be listed)"


def _tal_prettier_config_plugins(folder: Path, rel_dir: str, present: list[str],
                                 pkg: dict[str, Any],
                                 ) -> "tuple[dict[str, str], list[str]]":
    def _rel(name: str) -> str:
        return f"{rel_dir}/{name}" if rel_dir else name

    found: dict[str, str] = {}
    unread: list[str] = []

    def _take(obj: Any, where: str) -> None:
        if not isinstance(obj, dict):
            unread.append(where)            # a shared-config string, or not a map
            return
        pl = obj.get("plugins")
        pl = [pl] if isinstance(pl, str) else pl
        if pl is None:
            return
        if not isinstance(pl, list):
            unread.append(where)
            return
        for p in pl:
            if isinstance(p, str) and p.strip():
                found.setdefault(p.strip(), where)

    if "prettier" in pkg:
        _take(pkg["prettier"], _rel("package.json"))
    for name in present:
        if not _tal_is_prettier_config_name(name):
            continue
        if name not in _TAL_PRETTIER_DATA_CONFIGS:
            unread.append(_rel(name))
            continue
        try:
            text = _read_config_text(folder / name)
        except OSError:
            text = None
        if text is None:
            unread.append(_rel(name))
            continue
        try:
            obj = json.loads(text)
        except ValueError:
            try:
                obj = yaml.safe_load(text)
            except yaml.YAMLError:
                unread.append(_rel(name))
                continue
        if obj is None:
            continue                        # an empty config sets nothing
        _take(obj, _rel(name))
    return found, sorted(set(unread))


_VITEST_LOCAL_MIN_VERSION = "5.1.0"
_AGENT_INSTRUCTION_NAMES = (
    "AGENTS.md", "CLAUDE.md", "GEMINI.md", ".github/copilot-instructions.md", ".cursorrules",
)
_AGENT_INSTRUCTION_BYTES = 128 * 1024  # report-defaults: internal


def _vitest_local_version_supported(spec: Any) -> bool:
    if not isinstance(spec, str):
        return False
    match = re.fullmatch(
        r"(?:[~^=]|>=)?[ \t]*v?(0|[1-9][0-9]{0,8})(?:\.(0|[1-9][0-9]{0,8}))?"
        r"(?:\.(0|[1-9][0-9]{0,8}))?(?:\+[\w.-]+)?",
        spec.strip(),
    )
    minimum = tuple(map(int, _VITEST_LOCAL_MIN_VERSION.split(".")))
    return bool(match and tuple(int(part or 0) for part in match.groups()) >= minimum)


def _local_vitest_instruction(root: Path, directory: Path) -> str | None:
    paths = []
    for scope in (directory, *directory.parents):
        if not scope.is_relative_to(root):
            break
        for name in _AGENT_INSTRUCTION_NAMES:
            path = scope / name
            try:
                path.lstat()
            except FileNotFoundError:
                continue
            except OSError:
                return None
            if not _inside_scan_root(path) or not path.is_file():
                return None
            try:
                with path.open("rb") as source:
                    raw = source.read(_AGENT_INSTRUCTION_BYTES + 1)
                if len(raw) > _AGENT_INSTRUCTION_BYTES:
                    return None
                text = raw.decode("utf-8-sig")
            except (OSError, UnicodeError):
                return None
            if "--since-last-run" in text:
                return None
            paths.append(path)
    return paths[0].relative_to(root).as_posix() if paths else None


def _agent_local_vitest_loop(root: Path, version_facts: dict) -> list[dict[str, str]]:
    versions = version_facts.get("tool_versions") or {}
    directories = sorted(directory for directory, tools in versions.items() if "vitest" in tools)
    if not directories:
        return []

    from collect_runs import _opt84_version

    choices = []
    for directory in directories:
        spec = _opt84_version(version_facts, directory, "vitest")
        if not _vitest_local_version_supported(spec):
            continue
        instructions = _local_vitest_instruction(root, root / directory)
        if instructions:
            choices.append({"directory": directory or ".", "version": spec, "instructions": instructions})
    return choices


def _read_type_aware_lint(root: Path) -> dict[str, Any]:
    try:
        return _read_type_aware_lint_unguarded(root)
    except Exception as e:  # noqa: BLE001 — fail closed, never take the scan down
        print(f"ci-speedup: the ESLint config reader failed ({type(e).__name__}: "
              f"{e}); the type-aware lint check (OPT82) and the tool-swap check "
              "(OPT84) will be WITHHELD for this repo — this is a scanner "
              "failure, not a fact about the repo.",
              file=sys.stderr)
        return _tal_block(error=type(e).__name__)


def _read_type_aware_lint_unguarded(root: Path) -> dict[str, Any]:
    root = root.resolve()
    rules_catalog = _load_type_aware_rules()
    prettier_paths: list[Path] = []
    unlisted_dirs: list[Path] = []
    paths, truncated, manifests = _vitest_config_files(
        root, _is_eslint_config_name, also=_tal_is_prettier_config_name,
        also_found=prettier_paths, unlisted=unlisted_dirs)

    def _rel(path: Path) -> str:
        try:
            return path.relative_to(root).as_posix()
        except ValueError:                                  # pragma: no cover
            return path.name

    def _dir(rel: str) -> str:
        return rel.rsplit("/", 1)[0] if "/" in rel else ""

    configs: list[dict[str, Any]] = []
    unreadable: list[str] = []
    scripts: dict[str, dict[str, str]] = {}
    scripts_unreadable: list[str] = []
    eslint_versions: dict[str, str] = {}
    tool_versions: dict[str, dict[str, str]] = {}
    config_files: dict[str, list[str]] = {}
    fit_facts: dict[str, dict[str, Any]] = {}
    prettier_plugins: dict[str, list[str]] = {}
    prettier_plugin_files: dict[str, dict[str, str]] = {}
    prettier_config_unreadable: dict[str, list[str]] = {}
    for _ud in unlisted_dirs:
        try:
            _urel = _ud.resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            _urel = _ud.name
        _urel = "" if _urel == "." else _urel
        prettier_config_unreadable.setdefault(_urel, [])
        _mark = _tal_unlisted_folder(_urel)
        if _mark not in prettier_config_unreadable[_urel]:
            prettier_config_unreadable[_urel].append(_mark)
    prettier_read_dirs: set[str] = set()

    def _finish(rel: str, fmt: str, read: dict[str, Any],
                typed: "_TalCustomRules", imp_unresolved: list[str]) -> None:
        expanded: set[str] = set()
        for p in read["presets"]:
            expanded |= {r for r, meta in rules_catalog.items()
                         if p == "all" or p in meta["presets"]}
        rules: set[str] = set()
        rule_unresolved: list[str] = []
        custom: list[dict[str, str]] = []
        for r, states in read["explicit"].items():
            ns, _sep, short = r.rpartition("/")
            is_ts = r in rules_catalog
            proof = (None if r.startswith("@typescript-eslint/") or is_ts
                     else typed.lookup(ns, short))
            if not (is_ts or proof):
                continue
            conflict = "on" in states and "off" in states
            if "on" in states and not conflict and proof != "unproven":
                rules.add(r)
                if isinstance(proof, tuple):
                    custom.append({"rule": r, "source": proof[1]})
            elif "unresolved" in states or conflict or (
                    "on" in states and proof == "unproven"):
                rule_unresolved.append(r)
        for r in expanded:
            st = read["explicit"].get(r, set())
            if "unresolved" in st or ("on" in st and "off" in st):
                rule_unresolved.append(r)
            elif r not in read["explicit"] or st - {"off"}:
                rules.add(r)
        type_aware = ("unresolved" if read["unresolved"]
                      else "on" if read["evidence"] else "off")
        configs.append({
            "path": rel, "dir": _dir(rel), "format": fmt,
            "type_aware": type_aware,
            "type_aware_evidence": read["evidence"][:6],
            "unresolved": read["unresolved"][:6],
            "presets": read["presets"],
            "rules": sorted(rules),
            "rule_unresolved": sorted(set(rule_unresolved) - rules),
            "custom_rules": sorted(custom, key=lambda c: c["rule"]),
            "unresolved_imports": sorted(set(imp_unresolved))[:6],
            "sets_off": bool(read.get("sets_off")),
            "root": bool(read.get("root")),
            "shared_configs": list(read.get("shared") or [])[:6],
        })

    for path in paths:
        rel = _rel(path)
        try:
            text = _read_config_text(path)
        except OSError:
            text = None
        if text is None:
            unreadable.append(rel)
            continue
        flat = path.name.startswith("eslint.config.")
        fit_facts[rel] = _tal_fit_facts(
            text, _tal_parse_obj_text(text) if _tal_is_obj_config(path.name) else None)
        read = _tal_read_any(path, text, rel, flat)
        if read is None:
            unreadable.append(rel)
            continue
        typed, imp_unresolved, base_reads = _tal_follow(
            path, text, root, _rel, flat, read["extends"])
        _finish(rel, "flat" if flat else "eslintrc", _tal_merge(read, base_reads),
                typed, imp_unresolved)
    pm_dirs: dict[str, dict[str, Any]] = {}
    for path in manifests:
        rel = _rel(path)
        if _dir(rel):
            pm_dirs[_dir(rel)] = _tal_package_manager_read(path.parent)
        try:
            text = _read_config_text(path)
            data = json.loads(text) if text is not None else None
        except (OSError, ValueError):
            data = None
        if not isinstance(data, dict):
            scripts_unreadable.append(_dir(rel))
            continue
        deps = {**(data.get("dependencies") if isinstance(data.get("dependencies"), dict)
                   else {}),
                **(data.get("devDependencies") if isinstance(data.get("devDependencies"),
                                                             dict) else {})}
        if isinstance(deps.get("eslint"), str):
            eslint_versions[_dir(rel)] = deps["eslint"]
        tv = {k: deps[k] for k in _TAL_TOOL_PACKAGES if isinstance(deps.get(k), str)}
        if tv:
            tool_versions[_dir(rel)] = tv
        pp = sorted(k for k in deps if _TAL_PRETTIER_PLUGIN_RE.match(str(k)))
        prettier_read_dirs.add(_dir(rel))
        try:
            present = sorted(n for n in os.listdir(path.parent)
                             if _TAL_CONFIG_FILE_RE.match(n))
        except OSError:
            present = []
            prettier_config_unreadable[_dir(rel)] = [_tal_unlisted_folder(_dir(rel))]
        if present:
            config_files[_dir(rel)] = present
        cfg_plugins, cfg_unread = _tal_prettier_config_plugins(
            path.parent, _dir(rel), present, data)
        from_cfg = {n: f for n, f in cfg_plugins.items() if n not in pp}
        if pp or from_cfg:
            prettier_plugins[_dir(rel)] = sorted({*pp, *from_cfg})
        if from_cfg:
            prettier_plugin_files[_dir(rel)] = from_cfg
        if cfg_unread:
            prettier_config_unreadable[_dir(rel)] = sorted(
                {*prettier_config_unreadable.get(_dir(rel), []), *cfg_unread})
        sc = data.get("scripts")
        scripts[_dir(rel)] = ({str(k): str(v) for k, v in sc.items()
                               if isinstance(v, str)} if isinstance(sc, dict) else {})
        if isinstance(data.get("eslintConfig"), dict):
            fit_facts[rel] = _tal_fit_facts(json.dumps(data["eslintConfig"]),
                                            data["eslintConfig"])
            _finish(rel, "package.json", _tal_read_obj(data["eslintConfig"], rel),
                    _TalCustomRules(), [])
    config_only: dict[str, list[str]] = {}
    for path in prettier_paths:
        d = _dir(_rel(path))
        if d not in prettier_read_dirs:
            config_only.setdefault(d, []).append(path.name)
    for d, names in sorted(config_only.items()):
        cfg_plugins, cfg_unread = _tal_prettier_config_plugins(
            root / d if d else root, d, sorted(names), {})
        if cfg_plugins:
            prettier_plugins[d] = sorted(cfg_plugins)
            prettier_plugin_files[d] = dict(cfg_plugins)
        if cfg_unread:
            prettier_config_unreadable[d] = cfg_unread
    catalogs, catalogs_unreadable = _tal_pnpm_catalogs_read(root)
    return _tal_block(
        configs=sorted(configs, key=lambda c: c["path"]),
        unreadable=sorted(unreadable),
        truncated=truncated,
        package_scripts=scripts,
        package_scripts_unreadable=sorted(scripts_unreadable),
        eslint_versions=eslint_versions,
        tool_versions=tool_versions,
        config_files=config_files,
        eslint_config_facts=fit_facts,
        pnpm_catalogs=catalogs,
        pnpm_catalogs_unreadable=catalogs_unreadable,
        prettier_plugins=prettier_plugins,
        prettier_plugin_files=prettier_plugin_files,
        prettier_config_unreadable=prettier_config_unreadable,
        package_manager=_tal_package_manager_read(root),
        package_manager_dirs=pm_dirs,
    )


def _detect_turbo(root: Path, ci_turbo_tasks: set[str] | None = None):
    incomplete: list[dict] = []
    tj = root / "turbo.json"
    if not tj.is_file():
        return [], incomplete
    if not _inside_scan_root(tj):
        return [], incomplete
    try:
        raw = tj.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        incomplete.append({"path": "turbo.json", "kind": "turbo-unreadable",
                           "reason": f"read failed: {e}"})
        return [], incomplete
    data = _load_jsonc(tj)
    if not isinstance(data, dict):
        incomplete.append({"path": "turbo.json", "kind": "turbo-unreadable", "reason": (
            "turbo.json present but unparseable / not a JSON object — Turbo "
            "cache patterns (OPT52/53/58/59/60) NOT evaluated")})
        return [], incomplete
    tasks = _turbo_tasks(data)
    if ci_turbo_tasks is not None:
        if not ci_turbo_tasks:
            return [], incomplete
        tasks = {n: t for n, t in tasks.items() if n in ci_turbo_tasks}
    out = []

    def _first_line(names: list[str]) -> int:
        lns = [_json_key_line(raw, n) for n in names]
        lns = [n for n in lns if n]
        return min(lns) if lns else 1

    def _cacheable(t: dict) -> bool:
        return isinstance(t, dict) and t.get("cache") is not False

    no_out = [n for n, t in tasks.items()
              if _cacheable(t) and "outputs" not in t]
    if no_out:
        out.append(("OPT52", "turbo.json", Hit(
            line=_first_line(no_out), affected_jobs=[],
            evidence=("cacheable turbo.json tasks with no `outputs` key — Turbo "
                      "can't cache their results (a build task without `outputs` "
                      f"is never a cache hit): {_names_with_lines(raw, no_out)}"),
            match_text="turbo.json")))

    no_in = [n for n, t in tasks.items()
             if _cacheable(t) and "inputs" not in t]
    if no_in:
        out.append(("OPT58", "turbo.json", Hit(
            line=_first_line(no_in), affected_jobs=[],
            evidence=("cacheable turbo.json tasks with no explicit `inputs` key — "
                      "Turbo hashes ALL package files, so README / test-file "
                      f"changes bust the cache: {_names_with_lines(raw, no_in)}"),
            match_text="turbo.json")))

    global_env = [str(e) for e in (data.get("globalEnv") or [])]
    task_env = [str(e) for n, t in tasks.items() if isinstance(t, dict)
                for e in (t.get("env") or [])]
    all_env = global_env + task_env

    unstable = sorted({e for e in all_env if e in _UNSTABLE_ENV})
    if unstable:
        out.append(("OPT53", "turbo.json", Hit(
            line=_first_line(unstable), affected_jobs=[],
            evidence=("unstable env vars in turbo's cache hash (change every run "
                      f"→ cache miss): {_names_with_lines(raw, unstable)}"),
            match_text="turbo.json")))

    runtime = sorted({e for e in global_env
                      if _RUNTIME_ENV_RE.search(e) and not _COMPILE_PREFIX_RE.match(e)})
    if runtime:
        out.append(("OPT59", "turbo.json", Hit(
            line=_first_line(runtime), affected_jobs=[],
            evidence=("likely runtime-only secrets in turbo `globalEnv` (rotating "
                      "them busts every task's cache; move to "
                      "`globalPassThroughEnv` if not consumed at compile time): "
                      f"{_names_with_lines(raw, runtime)}"),
            match_text="turbo.json")))

    missing = []
    if "ui" not in data:
        missing.append('root `ui` (e.g. "stream")')
    if "futureFlags" not in data:
        missing.append("root `futureFlags.affectedUsingTaskInputs`")
    no_outputlogs = [n for n, t in tasks.items()
                     if isinstance(t, dict) and t.get("cache") is not False
                     and t.get("outputLogs") is None]
    if no_outputlogs:
        missing.append(f"per-task `outputLogs` on {_names_with_lines(raw, no_outputlogs)}")
    if missing:
        out.append(("OPT60", "turbo.json", Hit(
            line=_first_line(no_outputlogs) if no_outputlogs else 1,
            affected_jobs=[],
            evidence=("turbo.json missing CI-tuning config: " + "; ".join(missing)
                      + " (verify against the repo's Turbo version — `ui: stream` "
                      "is the default in recent Turbo)"),
            match_text="turbo.json")))
    return out, incomplete


def _opt96_key_family(key: object) -> str:
    value = re.sub(r"\$\{\{.*?\}\}", "", str(key or ""), flags=re.S)
    return re.sub(r"[-_]+", "-", value).strip("- ")


_OPT96_WILD = "\x00"


def _opt96_key_pattern(key: object) -> str:
    return re.sub(r"\$\{\{.*?\}\}", _OPT96_WILD, str(key or ""), flags=re.S).strip()


def _opt96_has_literal(pattern: str) -> bool:
    return bool(re.sub(r"[\x00\s\-_./:]+", "", pattern))


def _opt96_rx(pattern: str, prefix: bool) -> "re.Pattern[str]":
    body = ".*".join(re.escape(part) for part in pattern.split(_OPT96_WILD))
    return re.compile(body + (".*" if prefix else ""), re.S)


def _opt96_could_match(reader: str, writer: str, prefix: bool = False) -> bool:
    if _opt96_rx(reader, prefix).fullmatch(writer):
        return True
    return bool(_opt96_rx(writer, False).fullmatch(reader + (_OPT96_WILD if prefix else "")))


def _opt96_condition_allows(condition: object, event: str, branch: str) -> bool:
    if condition is False:
        return False
    value = str(condition or "").strip()
    if value.startswith("${{") and value.endswith("}}"):
        value = value[3:-2].strip()
    value = value.strip()
    if value.lower() == "false":
        return False
    if "&&" in value and "||" not in value:
        return all(_opt96_condition_allows(part.strip().strip("()"), event, branch)
                   for part in value.split("&&"))
    match = re.fullmatch(r"github\.(event_name|ref)\s*(==|!=)\s*(['\"])(.*?)\3", value)
    if not match:
        return True
    field, op, _, expected = match.groups()
    actual = event if field == "event_name" else (
        "refs/pull/1/merge" if event == "pull_request" else f"refs/heads/{branch}")
    return (actual == expected) if op == "==" else (actual != expected)


_OPT96_SETUP_GO_NO_DEFAULT_CACHE = re.compile(r"v[123](?:\.|$)")
_OPT96_SEED_EVENTS = ("push", "schedule", "workflow_run", "repository_dispatch")
_OPT96_NON_CACHING_ACTIONS = frozenset({
    "actions/checkout", "actions/upload-artifact", "actions/download-artifact",
    "actions/github-script",
})
_OPT96_SETUP_ACTIONS = ("actions/setup-node", "actions/setup-python",
                        "actions/setup-go", "actions/setup-java")


def _opt96_list(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (str, int, float)):
        return [str(value)]
    if isinstance(value, list):
        return [str(v) for v in value if v is not None]
    return []


def _opt96_ref(uses: str) -> str:
    target = uses.split("@", 1)[0].strip()
    if _is_local_uses(target):
        return target[2:]
    return "/".join(target.lower().split("/")[:2])


def _opt96_push_runs_on(opts: object, branch: str) -> bool:
    from fnmatch import fnmatchcase

    if not isinstance(opts, dict):
        return True
    has_branch_filter = "branches" in opts or "branches-ignore" in opts
    if ("tags" in opts or "tags-ignore" in opts) and not has_branch_filter:
        return False  # a tags-only filter never fires for a branch push
    patterns = _opt96_list(opts.get("branches"))
    if patterns:
        allowed = False
        for pattern in patterns:
            negative = pattern.startswith("!")
            if fnmatchcase(branch, pattern.lstrip("!")):
                allowed = not negative
        if not allowed:
            return False
    return not any(fnmatchcase(branch, p) for p in _opt96_list(opts.get("branches-ignore")))


def _detect_opt96(parsed: list[tuple[str, dict, str]], root: Path,
                  default_branch: str | None = None, branch_source: str | None = None,
                  *, seeded: list[dict] | None = None):
    try:
        return _detect_opt96_inner(parsed, root, default_branch, branch_source, seeded)
    except Exception as exc:  # noqa: BLE001 — a malformed workflow must never crash scan()
        if seeded is not None:
            seeded.clear()
        logger.warning("OPT96 detector failed: %s", exc)
        return [], [{"workflow_file": None, "job": None, "family": None,
                     "reason": f"the cache-seeding check could not read the workflows "
                               f"({type(exc).__name__}); no cache-seeding finding was produced"}]


def _detect_opt96_inner(parsed, root, default_branch, branch_source, seeded=None):
    branches = [default_branch] if default_branch else ["main", "master"]
    docs = {rel: (doc, raw) for rel, doc, raw in parsed}
    graph = _build_workflow_call_graph(parsed)
    readers: dict[tuple, dict] = {}
    writers: set[tuple[str, str]] = set()          # (kind, pattern)
    manual: set[tuple[str, str]] = set()           # workflow_dispatch-only savers
    unresolved: list[dict] = []                    # writers whose saves are unknown
    file_refs: dict[str, set[str]] = {}

    for rel, doc, _ in parsed:
        refs = set()
        for job in _jobs_from_doc(doc).values():
            if not isinstance(job, dict):
                continue
            if isinstance(job.get("uses"), str):
                refs.add(_opt96_ref(job["uses"]))
            for step, _cond in _steps_with_if(job):
                if _uses(step):
                    refs.add(_opt96_ref(_uses(step)))
        file_refs[rel] = refs

    def triggers(doc, event, branch):
        if event not in _on_event_names(doc):
            return False
        on = doc.get("on", doc.get(True))
        opts = on.get(event) if isinstance(on, dict) else None
        return _opt96_push_runs_on(opts, branch) if event == "push" else True

    def walk(rel, event, branch, stack, callers):
        if rel in stack:
            return  # a cycle revisits a workflow already being walked
        doc, _raw = docs[rel]
        for job_id, job in _jobs_from_doc(doc).items():
            if not isinstance(job, dict) or not _opt96_condition_allows(job.get("if"), event, branch):
                continue
            if job.get("uses"):
                uses = str(job["uses"])
                target = uses.split("@", 1)[0]
                if _is_local_uses(target):
                    target = target[2:]
                if target in graph.get(rel, []) and target in docs:
                    walk(target, event, branch, stack | {rel}, callers + ((rel, str(job_id)),))
                elif event != "pull_request" and not (
                        target.startswith(".github/workflows/") and target not in docs):
                    unresolved.append({"ref": _opt96_ref(uses), "path": rel,
                                       "inputs": json.dumps(job.get("with") or {}, default=str),
                                       "what": "reusable workflow"})
                continue
            visit(_steps_with_if(job), rel, str(job_id), event, branch, (), callers)

    def composite_steps(ref, chain):
        if ref in chain or len(chain) > _MAX_LOCAL_ACTION_DEPTH:
            return None
        text = _read_local_action(root, ref)
        try:
            action_doc = yaml.safe_load(text) if text is not None else None
        except yaml.YAMLError:
            action_doc = None
        runs = action_doc.get("runs") if isinstance(action_doc, dict) else None
        if not isinstance(runs, dict):
            return None
        if str(runs.get("using", "")).lower() != "composite":
            return []  # a JavaScript or Docker action has no step-level cache inputs
        steps = runs.get("steps")
        if not isinstance(steps, list):
            return None
        return [(st, st.get("if")) for st in steps if isinstance(st, dict)]

    def visit(steps, rel, job_id, event, branch, chain, callers):
        for step, condition in steps:
            if not _opt96_condition_allows(condition, event, branch):
                continue
            uses = _uses(step).strip()
            action, _, version = uses.partition("@")
            action = action.lower()
            inputs = step.get("with") or {}
            if not isinstance(inputs, dict):
                inputs = {}
            if _is_local_uses(uses) and not action.endswith((".yml", ".yaml")):
                local = uses.partition("@")[0]
                inner = composite_steps(local, chain)
                if inner is None:
                    if event != "pull_request":
                        unresolved.append({"ref": _opt96_ref(local), "path": rel,
                                           "inputs": json.dumps(inputs, default=str),
                                           "what": "local action"})
                else:
                    visit(inner, rel, job_id, event, branch, chain + (local,), callers)
                continue
            if action in {"actions/cache", "actions/cache/restore", "actions/cache/save"}:
                restore = action != "actions/cache/save"
                save = action != "actions/cache/restore" and str(inputs.get("lookup-only", False)).lower() != "true"
                kind = "key"
                pattern = _opt96_key_pattern(inputs.get("key"))
                family = _opt96_key_family(inputs.get("key")) or re.sub(
                    r"\s+", " ", str(inputs.get("key") or "")).strip()
                aliases = {_opt96_key_pattern(k) for k in str(inputs.get("restore-keys") or "").splitlines()}
            elif action in _OPT96_SETUP_ACTIONS:
                cache = inputs.get("cache")
                if (cache is None and action == "actions/setup-go"
                        and not _OPT96_SETUP_GO_NO_DEFAULT_CACHE.match(version)):
                    cache = True  # setup-go v4+ caches unless told not to
                if cache is None or str(cache).lower() in {"", "false", "no", "off"}:
                    continue
                kind = "setup"
                pattern = family = f"{action}:{str(cache).lower()}"
                aliases = set()
                restore = True
                save = str(inputs.get("cache-read-only", False)).lower() != "true"
            else:
                if (uses and event != "pull_request" and not uses.startswith("docker://")
                        and action not in _OPT96_NON_CACHING_ACTIONS
                        and not (action.startswith("actions/setup-") and "cache" not in inputs)):
                    unresolved.append({"ref": _opt96_ref(uses), "path": rel,
                                       "inputs": json.dumps(inputs, default=str),
                                       "what": "action"})
                continue
            if not pattern:
                continue  # no key at all: nothing to correlate
            if save and event in _OPT96_SEED_EVENTS:
                writers.add((kind, pattern))
            elif save and event == "workflow_dispatch":
                manual.add((kind, pattern))
            if restore and event == "pull_request":
                entry = readers.setdefault((rel, job_id, kind, pattern), {
                    "aliases": set(), "family": family, "callers": set(), "chain_files": set()})
                entry["aliases"] |= aliases - {""}
                if callers:
                    entry["callers"].add(callers)
                entry["chain_files"] |= {rel, *(c[0] for c in callers)}

    for rel, doc, _ in parsed:
        for event in ("pull_request", *_OPT96_SEED_EVENTS, "workflow_dispatch"):
            for branch in branches:
                if triggers(doc, event, branch):
                    walk(rel, event, branch, set(), ())

    if branch_source == "flag":
        branch_note = f"default branch `{default_branch}` from repo metadata"
    elif default_branch:
        branch_note = f"default branch `{default_branch}` from the local origin/HEAD (may be stale)"
    else:
        branch_note = "default branch name assumed: main/master"

    def satisfied(kind, pattern, aliases, pool):
        verdict = "no"
        for w_kind, w_pat in pool:
            if w_kind != kind:
                continue
            if w_pat == pattern:
                return "yes"
            if kind != "key":
                continue
            matched = _opt96_could_match(pattern, w_pat) or any(
                _opt96_could_match(a, w_pat, prefix=True) for a in aliases)
            if not matched:
                continue
            if _opt96_has_literal(w_pat) and _opt96_has_literal(pattern):
                return "yes"
            verdict = "maybe"
        return verdict

    hits, held = [], []
    for (rel, job, kind, pattern), info in sorted(readers.items()):
        family, aliases = info["family"], info["aliases"]
        state = satisfied(kind, pattern, aliases, writers)
        if state == "yes":
            if seeded is not None and default_branch:
                seeded.append({"workflow_file": rel, "job": job, "kind": kind,
                               "pattern": pattern, "default_branch": default_branch})
            continue
        record = {"workflow_file": rel, "job": job, "family": family}
        if state == "maybe":
            held.append(dict(record, reason="the only matching save uses a key made "
                                            "entirely of expressions, so whether it "
                                            "seeds this cache cannot be decided"))
            continue
        literal = _opt96_key_family(family) if kind == "key" else ""
        blockers = sorted({u["ref"] for u in unresolved
                           if any(u["ref"] in file_refs.get(f, set()) for f in info["chain_files"])
                           or (literal and literal in u["inputs"])})
        if blockers:
            held.append(dict(record, reason="a default-branch step whose saves cannot be read "
                                            "(" + ", ".join(f"`{b}`" for b in blockers)
                                            + ") may save this cache"))
            continue
        note = ""
        if satisfied(kind, pattern, aliases, manual) != "no":
            note = ("; a manual `workflow_dispatch` warmer saves it, which seeds the "
                    "default branch only when someone runs it")
        hit = Hit(
            line=1, affected_jobs=[job], match_text=family,
            evidence=(f"cache family `{family}` is restored on PRs; no save on push to the "
                      f"default branch or on schedule ({branch_note}){note}"),
        )
        if info["callers"]:
            callee_doc = docs[rel][0]
            spec = _jobs_from_doc(callee_doc).get(job)
            display = str(spec.get("name") or job) if isinstance(spec, dict) else job
            hit.callers = [{"workflow_file": chain[0][0],
                            "jobs": [c[1] for c in chain],
                            "callee_name": display}
                           for chain in sorted(info["callers"])]
        hits.append(("OPT96", rel, hit))
    return hits, held


def _cross_workflow_hits(parsed: list[tuple[str, dict, str]], root: Path,
                         default_branch: str | None = None,
                         branch_source: str | None = None,
                         opt96_held: list[dict] | None = None,
                         opt96_seeded: list[dict] | None = None):
    out = []
    out += _detect_opt7(parsed, root)
    out += _detect_opt37(parsed, root)
    out += _detect_opt40(parsed, root)
    out += _detect_opt4_ephemeral_mounts(parsed, root)
    out += _detect_opt12_duplicate_test_work(parsed)
    out += _detect_opt110_unused_artifacts(parsed, root)
    out += _detect_opt110_duplicate_artifact_content(parsed)
    turbo_hits, incomplete = _detect_turbo(root, _ci_turbo_tasks(root, parsed))
    out += turbo_hits
    cache_hits, cache_held = _detect_opt96(
        parsed, root, default_branch, branch_source, seeded=opt96_seeded)
    out += cache_hits
    if opt96_held is not None:
        opt96_held.extend(cache_held)
    return out, incomplete



_OPT19_TEST_DIR_RE = re.compile(
    r"(^|/)(e2e|tests?|__tests__|playwright|cypress|integration-tests)(/|$)", re.I)
_OPT19_TEST_FILE_RE = re.compile(r"\.(test|spec|cy)\.[tj]sx?$", re.I)
_OPT19_SKIP_DIRS = {"node_modules", "dist", "build", "out", "coverage",
                    "vendor", "target", "__pycache__"}
_OPT19_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts",
                   ".cts", ".py")

_OPT19_PATTERNS: tuple[tuple[str, "re.Pattern[str]", float], ...] = (
    ("waitForTimeout", re.compile(r"waitForTimeout\(\s*(\d+)"), 1.0),
    ("cy.wait", re.compile(r"cy\.wait\(\s*(\d+)"), 1.0),
    ("setTimeout", re.compile(r"setTimeout\(\s*\w+\s*,\s*(\d+)\s*\)"), 1.0),
    ("sleep/delay", re.compile(r"\bawait\s+(?:\w+\.)?(?:sleep|delay)\(\s*(\d+)"), 1.0),
    ("time.sleep", re.compile(r"time\.sleep\(\s*(\d+(?:\.\d+)?|\.\d+)"), 1000.0),
)  # report-defaults: internal

_OPT19_FILE_CAP = 8000


_OPT25_SPLITTER_PATH_RE = re.compile(r"(?:shard|split|partition)", re.IGNORECASE)
_OPT25_SPLITTER_SUFFIXES = (".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs")
_OPT25_SORT_ASSIGN_RE = re.compile(
    r"(?m)^\s*(?:const\s+|let\s+|var\s+)?(?P<name>[A-Za-z_][A-Za-z0-9_]*)"
    r"\s*=\s*(?:(?P<py_sorted>sorted)\s*\(|[^\n;]*\.sort\s*\()(?P<args>[^\n]*)")
_OPT25_SORT_IN_PLACE_RE = re.compile(
    r"(?m)^\s*(?P<name>[A-Za-z_][A-Za-z0-9_]*)\.sort\s*\((?P<args>[^\n]*)")
_OPT25_PY_KEY_RE = re.compile(r"\bkey\s*=")
_OPT25_JS_COMPARATOR_RE = re.compile(r"\S")
_OPT25_MEASURED_WORDS = frozenset({
    "timing", "timings", "duration", "durations", "weight", "weights",
    "elapsed", "runtime", "runtimes", "time", "times", "second", "seconds",
    "secs", "millisecond", "milliseconds", "ms"})
_OPT25_IDENT_RE = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")
_OPT25_IDENT_PART_RE = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+")
_OPT25_PY_KEY_REF_RE = re.compile(
    r"\bkey\s*=\s*(?P<ref>[A-Za-z_][A-Za-z0-9_.]*)\s*(?:,|$)")
_OPT25_JS_REF_RE = re.compile(r"^\s*(?P<ref>[A-Za-z_$][A-Za-z0-9_$.]*)\s*$")
_OPT25_NAME_CALLABLES = frozenset({
    "str", "len", "repr", "str.lower", "str.upper", "str.casefold",
    "str.strip", "os.path.basename", "os.path.dirname", "os.path.normpath",
    "os.path.normcase", "os.path.splitext", "os.path.getmtime",
    "os.path.getsize", "Path", "pathlib.Path", "PurePath", "pathlib.PurePath"})


def _opt25_call_args(text: str, start: int, cap: int = 600) -> str:
    depth = 0
    for offset, char in enumerate(text[start:start + cap]):
        if char in "([{":
            depth += 1
        elif char in ")]}":
            if depth == 0:
                return text[start:start + offset]
            depth -= 1
    return text[start:start + cap]


def _opt25_reads_measured(snippet: str) -> bool:
    for ident in _OPT25_IDENT_RE.findall(snippet):
        for chunk in re.split(r"[_$]+", ident):
            for part in _OPT25_IDENT_PART_RE.findall(chunk):
                if part.lower() in _OPT25_MEASURED_WORDS:
                    return True
    return False


def _opt25_definition_body(text: str, ref: str) -> str | None:
    if "." in ref:
        return None
    name = re.escape(ref)
    py_def = re.search(rf"(?m)^(?P<indent>[ \t]*)(?:async\s+)?def\s+{name}\s*\(",
                       text)
    if py_def:
        indent = len(py_def.group("indent"))
        body = [text[py_def.start():text.find("\n", py_def.end()) + 1 or len(text)]]
        for line in text[py_def.end():].split("\n")[1:40]:
            if line.strip() and len(line) - len(line.lstrip()) <= indent:
                break
            body.append(line)
        return "\n".join(body)
    js_fn = re.search(rf"\bfunction\s*\*?\s+{name}\s*\(", text)
    if js_fn:
        brace = text.find("{", js_fn.end())
        if brace < 0:
            return text[js_fn.start():js_fn.start() + 600]
        return text[js_fn.start():brace + 1] + _opt25_call_args(text, brace + 1)
    bound = re.search(
        rf"(?m)^\s*(?:const\s+|let\s+|var\s+)?{name}\s*=(?!=)[^\n]*", text)
    if bound:
        return bound.group(0)
    return None


def _opt25_definition(text: str, ref: str, cache: dict[str, str | None]) -> str | None:
    if ref not in cache:
        cache[ref] = _opt25_definition_body(text, ref)
    return cache[ref]


def _opt25_follows_measured(text: str, snippet: str, cache: dict[str, str | None],
                            depth: int = 2) -> bool:
    if _opt25_reads_measured(snippet):
        return True
    if depth <= 0:
        return False
    for ident in dict.fromkeys(_OPT25_IDENT_RE.findall(snippet)):
        body = _opt25_definition(text, ident, cache)
        if body is not None and _opt25_follows_measured(text, body, cache, depth - 1):
            return True
    return False


def _opt25_sort_order(text: str, assignment: re.Match[str],
                      cache: dict[str, str | None]) -> bool:
    args = _opt25_call_args(text, assignment.start("args"))
    if assignment.groupdict().get("py_sorted") or _OPT25_PY_KEY_RE.search(args):
        if not _OPT25_PY_KEY_RE.search(args):
            return True  # Python `sorted(iterable)`: name order.
        args = args[_OPT25_PY_KEY_RE.search(args).start():]
        key_ref = _OPT25_PY_KEY_REF_RE.search(args)
        ref = key_ref.group("ref") if key_ref else None
    elif not _OPT25_JS_COMPARATOR_RE.search(args):
        return True  # JavaScript `.sort()` without a comparator is lexical.
    else:
        js_ref = _OPT25_JS_REF_RE.match(args)
        ref = js_ref.group("ref") if js_ref else None
    if ref in _OPT25_NAME_CALLABLES:
        return True
    if _opt25_follows_measured(text, args, cache):
        return False
    if ref is not None and ("." in ref or _opt25_definition(text, ref, cache) is None):
        return False  # Imported or a module attribute: unread, so withheld.
    return True


_OPT25_POSITIONAL_UNSIZED = (
    "passing runs execute the same tests in the same shard jobs, so any saving "
    "comes from fewer shard timeouts and reruns, which no CI per-test timings "
    "measure yet")
_OPT25_POSITIONAL_SIZE_NOTE = (
    f"runner-minute saving: unsized ({_OPT25_POSITIONAL_UNSIZED}); the wall-clock "
    "saving is unsized until CI per-test timings measure the imbalance")

_OPT25_JS_SHARD_FIX = (
    "Record per-file durations from every CI shard with Vitest's JSON reporter, "
    "Jest's --json or Bun's --update-timings. Pack files longest first by measured "
    "weight with a stable path tie-break, using a custom Vitest/Jest sequencer, or "
    "pass Bun --timings so it cuts shards by recorded time. Update each weight "
    "after every complete default-branch run with w = (w + new) / 2. Resolve "
    "one timing record by commit or immutable artifact ID in a planner and "
    "share it across every shard. Verify that every test appears in exactly one shard. Split any "
    "file that exceeds the per-shard target at the atomic-unit level.")
_OPT25_JS_SHARD_UNSIZED = "the effect of repartitioning on shard timeouts and reruns was not measured"
_OPT25_MATRIX_REF_RE = re.compile(r"\$\{\{\s*matrix\.([\w-]+)\s*\}\}")
_OPT25_TEST_SHORTHAND_RE = re.compile(
    r"(?P<lead>(?:^|[;&|\n])\s*)(?P<pm>npm|pnpm|yarn)\s+(?:test|(?<=npm )t)(?=\s|$)",
    re.MULTILINE)


def _opt25_js_sequencer_source(root: Path, config: Path, text: str,
                               runner: str) -> str | None:
    text = _tal_strip_js_comments(text)
    exports = re.search(r"(?:export\s+default|module\.exports\s*=)\s*"
                        r"(?:defineConfig\s*\(\s*)?(?=\{)", text)
    start = exports.end() if exports else 0
    value = _tal_balanced(text, start) if text[start:start + 1] == "{" else ""
    if (not value.endswith("}") or re.search(r"\.\.\.|\b(?:projects|extends)\b", value)
            or re.search(r"(?:[,{]\s*)\[", value)):
        return None
    key = "sequencer" if runner == "vitest" else "testSequencer"
    members = list(re.finditer(rf"(?:^|[,{{])\s*['\"]?{key}['\"]?\b", value))
    if not members:
        preset = re.search(r"""(?:^|[,{])\s*['"]?preset['"]?\s*:\s*(?:(['"])([^'"\n]+)\1)?""",
                           value)
        if runner == "jest" and preset and not re.fullmatch(
                r"ts-jest(?:/[\w./-]+)?", preset.group(2) or ""):
            return None
        if runner == "vitest" and re.search(
                r"(?:^|[,{{])\s*['\"]?(?:test|sequence)['\"]?\s*:\s*[^\s{]", value):
            return None
        return "the runner's default file assignment"
    if len(members) != 1:
        return None
    assigned = re.match(r"""['"]?\s*:\s*(?:(['"])([^'"\n]+)\1|([\w$]+))\s*[,}]""",
                        value[members[0].end():])
    if not assigned:
        return None
    reference = assigned.group(2)
    if reference is None:
        name = assigned.group(3)
        reference = next((m.group("spec")
                          for rx in (_VITEST_IMPORT_CLAUSE_RE, _VITEST_REQUIRE_CLAUSE_RE)
                          for m in rx.finditer(text)
                          if name in _import_bindings(m.group("clause"))), None)
    if reference is None:
        source = text                 # a sequencer may be declared in this config
    else:
        if not reference.startswith(("./", "../")):
            return None
        resolved = _resolve_local_import(config, reference, root)
        if resolved is None:
            return None
        try:
            source = _read_config_text(resolved)
        except (OSError, ValueError):
            return None
        if source is None:
            return None
        source = _tal_strip_js_comments(source)
    shard = re.search(r"\bshard\s*\([^)]*\)\s*\{", source)
    if not shard:
        return None
    start = shard.end() - 1
    method = _tal_balanced(source, start)
    definitions: dict[str, str | None] = {}
    comparators = list(re.compile(r"\.sort\s*\((?P<args>)")
                       .finditer(source, start, start + len(method)))
    if (method.endswith("}") and comparators
            and all(_opt25_sort_order(source, match, definitions) for match in comparators)):
        if _opt25_follows_measured(source, method, definitions):
            return None
        return "a readable custom shard sorter without a measured sort key"
    return None


def _opt25_js_shard_order(root: Path, cwd: str, tokens: list[str]) -> str | None:
    tool, *args = tokens
    runner = tool.rsplit("/", 1)[-1].split("@", 1)[0]
    if runner == "bun":
        if args[:1] != ["test"]:
            return None
        args = args[1:]
    elif runner not in ("jest", "vitest") or (
            runner == "vitest" and args[:1] in (["list"], ["bench"], ["related"])):
        return None
    flags = {}
    for token, following in zip(args, [*args[1:], ""]):
        if token.startswith("-"):
            key, equals, value = token.partition("=")
            flags[key] = value if equals else following
    shard = re.fullmatch(r"([1-9]\d{0,4})/([1-9]\d{0,4})", flags.get("--shard", ""))
    if (shard is None or not 1 <= int(shard[1]) <= int(shard[2]) or int(shard[2]) < 2
            or flags.keys() & {"--root", "--rootDir", "--projects", "--project",
                               "--workspace", "--testSequencer", "--sequence.sequencer",
                               "--help", "--version", "--listTests", "-h", "-v"}):
        return None
    if runner == "bun":
        bunfig = root / cwd / "bunfig.toml"
        try:
            configured = "timings" in bunfig.read_text(encoding="utf-8", errors="replace")
        except OSError:
            configured = False
        return ("the runner's default file assignment"
                if not (flags.keys() & {"--config", "-c", "--cwd", "--timings"}
                        or configured) else None)
    directory = root / cwd
    explicit = flags.get("--config", flags.get("-c"))
    stems = ("vitest.config", "vite.config") if runner == "vitest" else ("jest.config",)
    candidates = [directory / f"{stem}{ext}"
                  for stem in stems for ext in _VITEST_RESOLVE_EXTS]
    if explicit is not None:
        if not explicit or "${" in explicit or explicit.startswith(("{", "-")):
            return None
        candidates = [directory / explicit]
    try:
        if runner == "vitest" and any(
                path.is_file() or path.is_symlink()
                for stem in ("vitest.workspace", "vitest.projects")
                for ext in _VITEST_RESOLVE_EXTS for path in [directory / f"{stem}{ext}"]):
            return None
        configs = [path for path in candidates if path.is_file() or path.is_symlink()]
        if explicit is not None and not configs:
            return None
        if runner == "vitest" and not explicit:
            primary = [path for path in configs if path.name.startswith("vitest.")]
            configs = primary or configs
        if len(configs) > 1:
            return None
        if configs:
            config = configs[0]
            text = _read_config_text(config)
            return _opt25_js_sequencer_source(root, config, text, runner) if text else None
        if directory != root:
            return None  # config discovery from another directory is ambiguous
        if runner == "jest":
            package = directory / "package.json"
            if package.is_file() or package.is_symlink():
                data = json.loads(_read_config_text(package) or "")
                if not isinstance(data, dict):
                    return None
                if "jest" in data:
                    text = json.dumps(data["jest"])
                    return _opt25_js_sequencer_source(root, package, text, runner)
        return "the runner's default file assignment"
    except (OSError, ValueError):
        return None


def _detect_opt25_builtin_shards(doc: dict, raw: str, root: Path,
                                 package_scripts: dict[str, Any]) -> list[Hit]:
    import collect_runs as cr

    scripts = package_scripts.get("package_scripts") or {}
    unreadable = frozenset(package_scripts.get("package_scripts_unreadable") or ())
    hits: list[Hit] = []
    for job_name, job in _jobs_from_doc(doc).items():
        strategy = job.get("strategy") if isinstance(job, dict) else None
        matrix = strategy.get("matrix") if isinstance(strategy, dict) else None
        if not isinstance(matrix, dict) or not any(
                key not in ("include", "exclude") and isinstance(axis, list) and len(axis) > 1
                for key, axis in matrix.items()):
            continue

        def matrix_value(match: re.Match[str]) -> str:
            values = matrix.get(match[1])
            if (isinstance(values, list) and values
                    and all(re.fullmatch(r"[1-9]\d{0,4}(?:/[1-9]\d{0,4})?", str(v))
                            for v in values)):
                return str(values[0])
            return match[0]

        for step in _steps(job):
            run = _run(step)
            cwd = _opt16_norm_dir(_script_working_directory(job, step, doc))
            if cwd is None or "$" in cwd or "--shard" not in run:
                continue
            expanded = _OPT25_TEST_SHORTHAND_RE.sub(
                r"\g<lead>\g<pm> run test", _OPT25_MATRIX_REF_RE.sub(matrix_value, run))
            leaves = cr._resolve_run_leaves(expanded, cwd, scripts, unreadable)
            for leaf in leaves.leaves:
                if leaf["wd"] is None or not leaf["tokens"]:
                    continue
                order = _opt25_js_shard_order(root, leaf["wd"], leaf["tokens"])
                if order is None:
                    continue
                hits.append(Hit(
                    line=_line_of_in_job(raw, job_name, "--shard"),
                    affected_jobs=[job_name], match_text="--shard",
                    evidence=(f"job `{job_name}` passes `--shard` to "
                              f"`{leaf['tokens'][0]}` with {order}"),
                    facts={"positional_splitter_static": True, "pattern_class": "static",
                           "fix_strategy": _OPT25_JS_SHARD_FIX,
                           "runner_min_unsized_reason": _OPT25_JS_SHARD_UNSIZED,
                           "runner_min_saving": None, "wall_clock_p50_s": None,
                           "size_note": f"runner-minute saving: unsized ({_OPT25_JS_SHARD_UNSIZED})",
                           "tier": 2, "realization": "none"},
                ))
                break
            else:
                continue
            break
    return hits


_OPT25_TIMING_RECORD_RE = re.compile(
    r"(?:timings?|durations?|test[-_]?times)(?![a-z])", re.I,
)
_OPT25_TIMING_REF_RE = re.compile(
    r"/(?:main|master|latest|HEAD)/|/refs/heads/", re.I,
)
_OPT25_REPO_EXPR_RE = re.compile(
    r"\$\{\{\s*github\.(?:repository|repository_owner|server_url"
    r"|event\.repository\.(?:name|full_name|owner\.login))\s*\}\}"
    r"|\$\{?GITHUB_(?:REPOSITORY_OWNER|REPOSITORY|SERVER_URL)\b\}?",
)


def _opt25_names_timing_record(path: str) -> bool:
    name = re.split(r"[?#]", path, maxsplit=1)[0].rstrip("/").rsplit("/", 1)[-1]
    return bool(_OPT25_TIMING_RECORD_RE.search(name))


def _opt25_mutable_timing_download(step: dict) -> str | None:
    if "matrix." in str(step.get("if") or ""):
        return None  # only some legs fetch, so the legs cannot disagree
    uses = str(step.get("uses") or "")
    action = uses.split("@", 1)[0].casefold()
    inputs = step.get("with")
    if action == "dawidd6/action-download-artifact" and isinstance(inputs, dict):
        name = inputs.get("name")
        if (isinstance(name, str) and _OPT25_TIMING_RECORD_RE.search(name)
                and not inputs.get("run_id") and not inputs.get("run_number")
                and not inputs.get("commit")
                and not inputs.get("pr") and inputs.get("event") != "pull_request"):
            return uses
    if action in {"actions/cache", "actions/cache/restore"} and isinstance(inputs, dict):
        paths = str(inputs.get("path") or "").splitlines()
        if (inputs.get("restore-keys")
                and any(_opt25_names_timing_record(p.strip()) for p in paths)):
            return uses  # a prefix restore takes whichever entry is newest
    for line in _run(step).splitlines():
        command = line.strip()
        if (re.match(r"^gh\s+run\s+download\b", command)
                and _OPT25_TIMING_RECORD_RE.search(command)
                and re.search(r"\$\(\s*gh\s+run\s+list\b", command)):
            return "gh run download"
        if not re.match(r"^(?:curl|wget)\s+", command):
            continue
        tokens = command.split()
        output = next((tokens[i + 1] for i, token in enumerate(tokens[:-1])
                       if token in {"-o", "--output", "-O", "--output-document"}), "")
        for url in re.findall(r"https?://[^\s'\"<>]+",
                              _OPT25_REPO_EXPR_RE.sub("repo", command)):
            if "${" in url or "$(" in url:
                continue  # the revision may come from a pinned expression
            if (_OPT25_TIMING_REF_RE.search(url)
                    and (_opt25_names_timing_record(url)
                         or _opt25_names_timing_record(output.strip("'\"")))):
                return command  # the raw line, so the finding points at it
    return None


def _detect_opt25_mutable_shard_timings(doc: dict, raw: str) -> list[Hit]:
    hits: list[Hit] = []
    for name, job in _jobs_from_doc(doc).items():
        strategy = job.get("strategy")
        matrix = strategy.get("matrix") if isinstance(strategy, dict) else None
        if not isinstance(matrix, dict) or not (any(
            str(axis).lower() in {"shard", "shards", "partition", "partitions", "group"}
            and isinstance(values, list) and len(values) > 1
            for axis, values in matrix.items()
        ) or (_matrix_shard_leg_count(job) or 0) > 1):
            continue
        for step in _steps(job):
            marker = _opt25_mutable_timing_download(step)
            if marker is None:
                continue
            reason = "the scan did not measure a difference in shard work"
            hits.append(Hit(
                line=_line_of_in_job(raw, name, marker),
                affected_jobs=[name], match_text=marker,
                evidence=f"Each leg of job `{name}` independently downloads a mutable test timing record.",
                facts={
                    "mutable_shard_timings_static": True, "pattern_class": "static",
                    "fix_strategy": (
                        "In one planner job, pin one timing record by commit or immutable artifact "
                        "ID and pass that same reference to every shard. Check that the union of "
                        "their test lists is complete and each test appears once."
                    ),
                    "runner_min_unsized_reason": reason,
                    "runner_min_saving": None, "wall_clock_p50_s": None,
                    "size_note": f"runner-minute saving: unsized ({reason})",
                    "tier": 2, "realization": "none",
                },
            ))
            break
    return hits


def _opt25_positional_use(text: str, name: str) -> re.Match[str] | None:
    escaped = re.escape(name)
    stride = re.compile(
        rf"\b{escaped}\s*\[\s*(?:shard|index|i)\w*\s*::\s*"
        rf"(?:count|shards?|total|n)\w*\s*\]", re.IGNORECASE)
    modulo = re.compile(
        rf"\b{escaped}\.filter\s*\([^\n]{{0,240}}\b(?:index|i)\w*\s*%\s*"
        rf"(?:count|shards?|total|n)\w*", re.IGNORECASE)
    return stride.search(text) or modulo.search(text)


def _detect_opt25_positional_splitters(root: Path):
    hits: list[tuple[str, str, Hit]] = []
    incomplete: list[dict[str, str]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames
                       if name not in _OPT19_SKIP_DIRS
                       and (not name.startswith(".")
                            or (name == ".github" and dirpath == str(root)))]
        for filename in filenames:
            if not filename.endswith(_OPT25_SPLITTER_SUFFIXES):
                continue
            path = Path(dirpath, filename)
            rel = os.path.relpath(path, root).replace(os.sep, "/")
            try:
                if not _inside_scan_root(path):
                    continue
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                incomplete.append({
                    "path": rel, "kind": "opt25-source-unreadable",
                    "reason": f"OPT25 splitter source read failed: {exc}",
                })
                continue
            if (not _OPT25_SPLITTER_PATH_RE.search(rel)
                    and not re.search(r"\b(?:shard|partition)\w*\b", text,
                                      re.IGNORECASE)):
                continue
            definitions: dict[str, str | None] = {}
            assignments = list(_OPT25_SORT_ASSIGN_RE.finditer(text))
            assignments += list(_OPT25_SORT_IN_PLACE_RE.finditer(text))
            for assignment in assignments:
                name = assignment.group("name")
                positional = _opt25_positional_use(text[assignment.end():], name)
                if positional is None:
                    continue
                if not _opt25_sort_order(text, assignment, definitions):
                    continue
                line = text.count("\n", 0, assignment.end() + positional.start()) + 1
                hit = Hit(
                    line=line, affected_jobs=[], match_text=name,
                    evidence=(f"planner file `{rel}` sorts `{name}` and assigns it by "
                              "position, so inserting a test reshuffles existing shards"),
                    facts={
                        "positional_splitter_static": True,
                        "pattern_class": "static",
                        "wall_clock_p50_s": None,
                        "runner_min_saving": None,
                        "tier": 2,
                        "realization": "none",
                        "fix_strategy": (
                            "Place unlisted tests by a stable hash of the test name, "
                            "then pack a checked-in list of measured slow tests "
                            "heaviest first onto the lightest shard. Take weights from "
                            "per-test timings printed by CI shards and exclude per-shard "
                            "constants from those weights. Every test must land on "
                            "exactly one shard: listed tests only through the packing, "
                            "unlisted tests only through the hash, and a listed name "
                            "that no longer exists is dropped from the list. Add a "
                            "check that the union of all shards equals the full test "
                            "listing with no duplicates before relying on the new "
                            "split."),
                        "size_note": _OPT25_POSITIONAL_SIZE_NOTE,
                        "runner_min_unsized_reason": _OPT25_POSITIONAL_UNSIZED,
                    },
                )
                hits.append(("OPT25", rel, hit))
                break
    return hits, incomplete


_OPT16_GO_TEST_FUNC_RE = re.compile(
    r"(?m)^\s*func\s+(?P<name>Test[A-Za-z0-9_]+)\s*\(\s*"
    r"(?P<t>[A-Za-z_][A-Za-z0-9_]*)\s+\*testing\.T\s*\)[^{\n]*\{")
_OPT16_EXEC_RE = re.compile(r"\bexec\.Command(?P<ctx>Context)?\s*\(")
_OPT16_OUTPUT_FLAGS = frozenset({"-o", "--target-dir", "--outdir", "--outfile",
                                 "--output", "--output-path"})
_OPT16_PKG_TOOLS = frozenset({"npm", "pnpm", "yarn", "bun"})
_OPT16_BUILD_VERB_TOOLS = frozenset({"go", "cargo", "vite", "webpack"})
_OPT16_FLAGLESS_BUNDLERS = frozenset({"rollup", "esbuild"})
_OPT16_GO_STRING_RE = re.compile(r'^(?:"(?:[^"\\\n]|\\.)*"|`[^`]*`)$', re.DOTALL)
_OPT16_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_OPT16_GOOS = frozenset({
    "aix", "android", "darwin", "dragonfly", "freebsd", "illumos", "ios", "js",
    "linux", "netbsd", "openbsd", "plan9", "solaris", "wasip1", "windows"})
_OPT16_GOARCH = frozenset({
    "386", "amd64", "arm", "arm64", "loong64", "mips", "mips64", "mips64le",
    "mipsle", "ppc64", "ppc64le", "riscv64", "s390x", "wasm"})


def _opt16_mask_go_comments(text: str) -> str:
    out = list(text)
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch in "\"'":
            i += 1
            while i < n and text[i] != ch and text[i] != "\n":
                i += 2 if text[i] == "\\" else 1
            i += 1
        elif ch == "`":
            close = text.find("`", i + 1)
            i = n if close < 0 else close + 1
        elif text.startswith("//", i):
            close = text.find("\n", i)
            close = n if close < 0 else close
            for j in range(i, close):
                out[j] = " "
            i = close
        elif text.startswith("/*", i):
            close = text.find("*/", i + 2)
            close = n if close < 0 else close + 2
            for j in range(i, close):
                if out[j] != "\n":
                    out[j] = " "
            i = close
        else:
            i += 1
    return "".join(out)


def _opt16_close(text: str, open_idx: int) -> int | None:
    pairs = {"(": ")", "[": "]", "{": "}"}
    stack = [pairs[text[open_idx]]]
    i, n = open_idx + 1, len(text)
    while i < n:
        ch = text[i]
        if ch in "\"'":
            i += 1
            while i < n and text[i] != ch and text[i] != "\n":
                i += 2 if text[i] == "\\" else 1
        elif ch == "`":
            close = text.find("`", i + 1)
            if close < 0:
                return None
            i = close
        elif ch in pairs:
            stack.append(pairs[ch])
        elif ch in ")]}":
            if ch != stack.pop():
                return None
            if not stack:
                return i
        i += 1
    return None


def _opt16_split_args(text: str) -> list[str]:
    args, depth, cur, i, n = [], 0, [], 0, len(text)
    while i < n:
        ch = text[i]
        if ch in "\"'`":
            if ch == "`":
                close = text.find("`", i + 1)
            else:
                close = i + 1
                while close < n and text[close] != ch:
                    close += 2 if text[close] == "\\" else 1
            close = n - 1 if close < 0 else min(close, n - 1)
            cur.append(text[i:close + 1])
            i = close + 1
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == "," and depth == 0:
            args.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        i += 1
    tail = "".join(cur).strip()
    if tail:
        args.append(tail)
    return args


def _opt16_literal(arg: str) -> str | None:
    if not _OPT16_GO_STRING_RE.match(arg):
        return None
    return arg[1:-1]


def _opt16_is_build(values: list[str | None]) -> bool:
    tool = values[0]
    rest = values[1:]
    if tool in _OPT16_BUILD_VERB_TOOLS:
        return rest[:1] == ["build"]
    if tool in _OPT16_PKG_TOOLS:
        return rest[:1] == ["build"] or rest[:2] == ["run", "build"]
    if tool in {"npx", "bunx"}:
        return (rest[:1] in (["rollup"], ["esbuild"])
                or (rest[:1] in (["vite"], ["webpack"]) and rest[1:2] == ["build"]))
    return tool in _OPT16_FLAGLESS_BUNDLERS


def _opt16_statement(body: str, start: int) -> str:
    i, n = start, len(body)
    while i < n and body[i] != "\n":
        if body[i] in "([{":
            close = _opt16_close(body, i)
            if close is None:
                return body[start:].strip()
            i = close
        i += 1
    return body[start:i].strip()


def _opt16_temp_traced(body: str, t_name: str) -> set[str]:
    temp_call = re.compile(rf"\b{re.escape(t_name)}\.TempDir\(\s*\)")
    assigns = [(m.group(1), _opt16_statement(body, m.end()))
               for m in re.finditer(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*:?=(?!=)", body)]
    traced: set[str] = set()
    changed = True
    while changed:
        changed = False
        for name, rhs in assigns:
            if name in traced:
                continue
            if temp_call.search(rhs) or traced & set(_OPT16_IDENT_RE.findall(rhs)):
                traced.add(name)
                changed = True
    return traced


def _opt16_env_rhs_ok(rhs: str) -> bool:
    rest = re.sub(r'"(?:[^"\\\n]|\\.)*"|`[^`]*`', "", rhs)
    return set(_OPT16_IDENT_RE.findall(rest.replace("os.Environ", "osEnviron"))) <= {
        "append", "string", "osEnviron"}


def _opt16_build_constraint(raw_text: str, filename: str) -> str:
    expr = ""
    for line in raw_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("package "):
            break
        if stripped.startswith("//go:build"):
            expr = " ".join(stripped[len("//go:build"):].split())
    parts = filename[:-len("_test.go")].split("_")[1:]
    suffix = []
    if parts and parts[-1] in _OPT16_GOARCH:
        suffix.insert(0, parts.pop())
    if parts and parts[-1] in _OPT16_GOOS:
        suffix.insert(0, parts.pop())
    return f"{expr}|{'_'.join(suffix)}"


def _opt16_test_builds(t_name: str, body: str) -> list[tuple[str, int]]:
    if re.search(r"\b(?:Setenv|Unsetenv|Clearenv|Chdir)\s*\(", body):
        return []
    traced = _opt16_temp_traced(body, t_name)
    temp_call = re.compile(rf"\b{re.escape(t_name)}\.TempDir\(\s*\)")
    local_names = {m.group(1) for m in re.finditer(
        r"\b([A-Za-z_][A-Za-z0-9_]*)\s*:?=(?!=)", body)}
    builds = []
    for call in _OPT16_EXEC_RE.finditer(body):
        close = _opt16_close(body, call.end() - 1)
        if close is None:
            continue
        args = _opt16_split_args(body[call.end():close])
        if call.group("ctx"):
            args = args[1:]
        values = [_opt16_literal(arg) for arg in args]
        if not values or values[0] is None:
            continue
        lowered = [value.lower() if value is not None else None for value in values]
        flag_idx = [i for i, value in enumerate(lowered) if value in _OPT16_OUTPUT_FLAGS]
        if len(flag_idx) != 1 or flag_idx[0] + 1 >= len(args):
            continue
        out_idx = flag_idx[0] + 1
        out_arg = args[out_idx]
        if values[out_idx] is not None or not (
                temp_call.search(out_arg)
                or traced & set(_OPT16_IDENT_RE.findall(out_arg))):
            continue
        inputs = [value for i, value in enumerate(values) if i != out_idx]
        if any(value is None for value in inputs):
            continue  # a non-literal build input cannot be compared statically
        if not _opt16_is_build(inputs):
            continue
        command_values = list(values)
        command_values[out_idx] = "<TEMP_OUTPUT>"
        extras: list[str] = []
        line_start = body.rfind("\n", 0, call.start()) + 1
        var = re.search(r"([A-Za-z_][A-Za-z0-9_]*)\s*:?=\s*$",
                        body[line_start:call.start()])
        if var is not None:
            name = re.escape(var.group(1))
            if re.search(rf"\b{name}\.(?:Args|Path)\b", body):
                continue
            unclassified = False
            for field in re.finditer(rf"\b{name}\.(Env|Dir)\s*=(?!=)", body):
                rhs = " ".join(_opt16_statement(body, field.end()).split())
                if field.group(1) == "Env" and not _opt16_env_rhs_ok(rhs):
                    unclassified = True
                if field.group(1) == "Dir" and (
                        _opt16_literal(rhs) is None
                        and set(_OPT16_IDENT_RE.findall(rhs)) & (local_names | traced)):
                    unclassified = True  # a test-local working directory
                extras.append(f"{field.group(1)}={rhs}")
            if unclassified:
                continue
        identity = " ".join(json.dumps(value) for value in command_values)
        if extras:
            identity += " [" + "; ".join(extras) + "]"
        builds.append((identity, call.start()))
    return builds


def _detect_opt16_test_binary_builds(root: Path):
    groups: dict[tuple[str, str, str, str], list[tuple[str, str, int]]] = {}
    incomplete: list[dict[str, str]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames
                       if name not in _OPT19_SKIP_DIRS and not name.startswith(".")]
        for filename in filenames:
            if not filename.endswith("_test.go"):
                continue
            path = Path(dirpath, filename)
            rel = os.path.relpath(path, root).replace(os.sep, "/")
            try:
                if not _inside_scan_root(path):
                    continue
                raw = path.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                incomplete.append({"path": rel, "kind": "opt19-source-unreadable",
                                   "reason": f"OPT16 test source read failed: {exc}"})
                continue
            text = _opt16_mask_go_comments(raw)
            package_match = re.search(r"(?m)^\s*package\s+([A-Za-z_][A-Za-z0-9_]*)", text)
            if package_match is None:
                continue
            constraint = _opt16_build_constraint(raw, filename)
            for function in _OPT16_GO_TEST_FUNC_RE.finditer(text):
                open_idx = function.end() - 1
                close = _opt16_close(text, open_idx)
                if close is None:
                    continue
                body = text[open_idx:close + 1]
                for identity, offset in _opt16_test_builds(function.group("t"), body):
                    line = text.count("\n", 0, open_idx + offset) + 1
                    key = (str(Path(dirpath).relative_to(root)),
                           package_match.group(1), constraint, identity)
                    groups.setdefault(key, []).append(
                        (rel, function.group("name"), line))
    hits = []
    for (_directory, package, _constraint, identity), occurrences in sorted(groups.items()):
        tests = sorted({test for _path, test, _line in occurrences})
        if len(tests) < 2:
            continue
        first_path, _first_test, first_line = occurrences[0]
        shown = ", ".join(tests[:6])
        evidence = (
            f"package `{package}` has {len(tests)} tests that each run the same "
            f"binary build into their own `t.TempDir`: {shown}"
        )
        hit = Hit(
            line=first_line, affected_jobs=[], evidence=evidence,
            match_text=identity[:160], facts={
                "source_test_build_repeat": True,
                "source_test_build_count": len(tests),
                "source_test_build_tests": tests,
                "fix_strategy": ("Build the binary once per test process in one "
                                 "shared helper, into a directory the process owns "
                                 "(not the first caller's t.TempDir, which is "
                                 "deleted when that test ends); return the build "
                                 "error to every caller, reuse that artifact in "
                                 "every named test, and clean it up at process exit."),
                "wall_clock_p50_s": None,
                "runner_min_saving": None,
                "tier": 2,
                "realization": "none",
                "size_note": ("runner-minute saving: unsized (static source proves "
                              "the repeated build shape but no build duration or monthly "
                              "execution count is measured)"),
                "runner_min_unsized_reason": (
                    "static source proves the repeated build shape but no build "
                    "duration or monthly execution count is measured"),
            })
        hits.append(("OPT16", first_path, hit))
    return hits, incomplete


def _detect_opt19(root: Path):
    incomplete: list[dict] = []
    matched: dict[str, float] = {}
    occ: dict[str, int] = {}
    total_ms = 0.0
    scanned = 0
    capped = False
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames
                       if d not in _OPT19_SKIP_DIRS and not d.startswith(".")]
        for fn in filenames:
            if not fn.endswith(_OPT19_SUFFIXES):
                continue
            rel = os.path.relpath(os.path.join(dirpath, fn), root).replace(os.sep, "/")
            if not (_OPT19_TEST_DIR_RE.search(rel) or _OPT19_TEST_FILE_RE.search(fn)):
                continue
            if scanned >= _OPT19_FILE_CAP:
                capped = True
                break
            scanned += 1
            try:
                if not _inside_scan_root(Path(dirpath, fn)):
                    continue
                text = Path(dirpath, fn).read_text(encoding="utf-8", errors="replace")
            except OSError as e:
                incomplete.append({"path": rel, "kind": "opt19-source-unreadable",
                                   "reason": f"OPT19 source read failed: {e}"})
                continue
            file_ms = 0.0
            file_lines: list[int] = []
            for label, rx, mult in _OPT19_PATTERNS:
                for m in rx.finditer(text):
                    try:
                        n = float(m.group(1))
                    except ValueError:
                        continue
                    if label == "setTimeout" and n < 1000:
                        continue
                    file_ms += n * mult
                    occ[label] = occ.get(label, 0) + 1
                    file_lines.append(text.count("\n", 0, m.start()) + 1)
            if file_ms > 0:
                matched[rel] = (file_ms, sorted(file_lines))
                total_ms += file_ms
        if capped:
            break
    if capped:
        incomplete.append({"path": "<source tree>", "kind": "opt19-file-cap", "reason": (
            f"OPT19 source grep hit the {_OPT19_FILE_CAP}-file cap after "
            f"scanning {scanned} files; remaining test sources unscanned, so "
            f"the sleep total is a lower bound")})
    if total_ms <= 0:
        return [], incomplete
    total_s = total_ms / 1000.0
    top = sorted(matched.items(), key=lambda kv: -kv[1][0])[:10]
    top_desc = ", ".join(f"{p} (~{ms / 1000:.1f}s)" for p, (ms, _ln) in top[:6])
    occ_desc = ", ".join(f"{k}×{v}" for k, v in sorted(occ.items(), key=lambda kv: -kv[1]))

    def _lines_cell(lines: list[int]) -> str:
        shown = ", ".join(f"L{n}" for n in lines[:8])
        return shown + (f" (+{len(lines) - 8} more)" if len(lines) > 8 else "")

    me = {
        "summary": (f"Hardcoded sleeps total ~{total_s:.1f}s per full test run "
                    f"across {len(matched)} source file(s) [{occ_desc}]. These "
                    f"are fixed waits in the test code, not workflow YAML."),
        "table": {
            "headers": ["Test source file", "Sleep total", "Sleep call lines"],
            "rows": [[f"`{p}`", f"~{ms / 1000:.1f}s", _lines_cell(lns)]
                     for p, (ms, lns) in top],
        },
        "note": ("Replace fixed waits with event-driven waits "
                 "(`waitForSelector`/`expect(...).toBeVisible`, `cy.wait('@alias')`, "
                 "bounded readiness probes). Files ranked by total sleep; "
                 + (f"top {len(top)} of {len(matched)} shown." if len(matched) > len(top)
                    else "all shown.")),
    }
    hit = Hit(
        line=0, affected_jobs=[],
        evidence=(f"hardcoded test sleeps total ~{total_s:.1f}s per full run "
                  f"across {len(matched)} source file(s) [{occ_desc}]; top: "
                  f"{top_desc}"),
        match_text="(source)")
    return [("OPT19", top[0][0], hit, total_s, me)], incomplete


_OPT113_FILE_CAP = 8000
_OPT113_MAX_BYTES = 1_000_000
_OPT113_TRANSFORM_RE = re.compile(
    r"\b(?:zip|tar|gzip|zlib|flate|bzip2|lz4|zstd)\."
    r"(?:NewWriter(?:Level|Size)?|New)\s*\("
    r"|\b(?:sha1|sha256|sha512|md5|crc32|crc64|fnv)\."
    r"(?:New|Sum(?:224|256|384|512)?)\s*\(")
_OPT113_GO_BUILD_RE = re.compile(
    r"exec\.Command(?:Context)?\([^\n)]{0,500}?['\"]go['\"]\s*,"
    r"[^\n)]{0,500}?['\"]build['\"][^\n)]{0,500}?['\"]-o['\"]\s*,\s*"
    r"(?P<output>[A-Za-z_]\w*)(?=\s*[,)])")
_OPT113_EXECUTABLE_ASSIGN_RE = re.compile(
    r"(?P<input>[A-Za-z_]\w*)\s*,\s*[A-Za-z_]\w*\s*:?=\s*"
    r"os\.Executable\s*\(\s*\)")
_OPT113_FUNC_RE = re.compile(
    r"(?m)^func\s+(?:\([^)]*\)\s*)?(?P<name>[A-Za-z_]\w*)\s*\(")
_OPT113_ASSIGN_RE = re.compile(
    r"(?m)^[ \t]*(?P<names>[A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)\s*:?=\s*"
    r"(?P<rhs>[^\n]*)")
_OPT113_METADATA_RE = re.compile(
    r"['\"]debug/(?:elf|macho|pe|buildinfo|plan9obj)['\"]"
    r"|\b(?:elf|macho|pe|buildinfo)\.(?:Open|NewFile|Read\w*)\s*\("
    r"|\bVerify\w*\s*\(|\b(?:codesign|signtool|notarytool|cosign|sigstore)\b"
    r"|\bexec\.Command\s*\(\s*(?![\"`])"
    r"|\bexec\.CommandContext\s*\([^,\n]*,\s*(?![\"`])"
    r"|\b(?:os\.StartProcess|syscall\.Exec)\s*\(")
_OPT113_MODE_ASSERT_RE = re.compile(
    r"\b(?:Mode|Perm)\s*\(\s*\)[^\n]*(?:&|==|!=)")
_OPT113_DIRECT_SUM_RE = (
    r"\b(?:sha1|sha256|sha512|md5|crc32|crc64|fnv)\."
    r"(?:Sum(?:224|256|384|512)?|Checksum\w*)\s*\(\s*{src}\b")


def _opt113_without_comments(text: str) -> str:
    def blank(match: re.Match[str]) -> str:
        return re.sub(r"[^\n]", " ", match.group(0))

    text = re.sub(r"/\*.*?\*/", blank, text, flags=re.S)
    return re.sub(r"(?m)//.*$", blank, text)


def _opt113_functions(text: str) -> list[tuple[str, int, str]]:
    starts = list(_OPT113_FUNC_RE.finditer(text))
    return [(m.group("name"), m.start(),
             text[m.start():starts[i + 1].start() if i + 1 < len(starts) else len(text)])
            for i, m in enumerate(starts)]


def _opt113_flow(text: str) -> tuple[str, int] | None:
    if _OPT113_METADATA_RE.search(text):
        return None
    functions = _opt113_functions(text)
    helpers: set[str] = set()
    for name, _start, body in functions:
        for exe in _OPT113_EXECUTABLE_ASSIGN_RE.finditer(body):
            if re.search(rf"\breturn\s+{re.escape(exe.group('input'))}\s*(?:,|$)",
                         body, re.M):
                helpers.add(name)
    for _name, start, body in functions:
        origins: list[tuple[str, str]] = []
        origins += [(re.escape(m.group("input")) + r"\s*\)", "the linked Go test executable")
                    for m in _OPT113_EXECUTABLE_ASSIGN_RE.finditer(body)]
        origins += [(re.escape(h) + r"\s*\([^()\n]*\)\s*\)", "the linked Go test executable")
                    for h in sorted(helpers)]
        origins += [(re.escape(m.group("output")) + r"\s*\)", "a binary built by the test")
                    for m in _OPT113_GO_BUILD_RE.finditer(body)]
        if not origins:
            continue
        sources: list[tuple[str, int, str]] = []
        sinks: set[str] = set()
        for assign in _OPT113_ASSIGN_RE.finditer(body):
            first = assign.group("names").split(",")[0].strip()
            rhs = assign.group("rhs")
            for expr, label in origins:
                if re.match(rf"os\.(?:Open|ReadFile)\s*\(\s*{expr}", rhs):
                    sources.append((first, assign.start("names"), label))
                    break
            if (_OPT113_TRANSFORM_RE.match(rhs)
                    or any(re.match(rf"{re.escape(k)}\.(?:Create\w*|NewWriter\w*)\s*\(", rhs)
                           for k in sinks)
                    or (_OPT113_TRANSFORM_RE.search(rhs)
                        and any(re.search(rf"\b{re.escape(k)}\b", rhs) for k in sinks))):
                sinks.add(first)
        if not sources or _OPT113_MODE_ASSERT_RE.search(body):
            continue
        for src, offset, label in sources:
            s = re.escape(src)
            sink_alt = "|".join(re.escape(k) for k in sorted(sinks)) or r"(?!x)x"
            flows = (
                rf"\bio\.Copy(?:N|Buffer)?\s*\([^,\n]*\b(?:{sink_alt})\b[^,\n]*,[^\n]*\b{s}\b",
                rf"\b(?:{sink_alt})\.Write\w*\s*\([^\n]*\b{s}\b",
                _OPT113_DIRECT_SUM_RE.format(src=s),
            )
            if any(re.search(f, body) for f in flows):
                return label, start + offset
    return None


def _detect_opt113(root: Path) -> tuple[list[tuple[str, str, Hit]], list[dict]]:
    hits: list[tuple[str, str, Hit]] = []
    incomplete: list[dict] = []
    scanned = 0
    capped = False
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames
                       if d not in _OPT19_SKIP_DIRS and not d.startswith(".")]
        for filename in filenames:
            if not filename.endswith("_test.go"):
                continue
            if scanned >= _OPT113_FILE_CAP:
                capped = True
                break
            scanned += 1
            path = Path(dirpath, filename)
            rel = path.relative_to(root).as_posix()
            try:
                if not _inside_scan_root(path):
                    continue
                if path.stat().st_size > _OPT113_MAX_BYTES:
                    incomplete.append({
                        "path": rel,
                        "kind": "opt113-source-unreadable",
                        "reason": (f"OPT113 source exceeds the {_OPT113_MAX_BYTES}-byte "
                                   "read bound; fixture input was not classified"),
                    })
                    continue
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                incomplete.append({"path": rel, "kind": "opt113-source-unreadable",
                                   "reason": f"OPT113 source read failed: {exc}"})
                continue
            code = _opt113_without_comments(text)
            origin = _opt113_flow(code)
            if origin is None:
                continue
            origin_label, origin_at = origin
            line = code.count("\n", 0, origin_at) + 1
            hit = Hit(
                line=line,
                affected_jobs=[],
                evidence=(f"{rel}: {origin_label} is read and its bytes are passed "
                          "into an archive, compressor or hash; runner-minute saving: "
                          "unsized because source does not reveal the affected test's "
                          "measured duration or monthly run count"),
                match_text=origin_label,
                snippet=text.splitlines()[line - 1].rstrip(),
                facts={
                    "fix_strategy": (
                        "Use a small shared byte fixture for byte/archive/hash contract "
                        "tests; retain a real executable only where executable metadata "
                        "is the behavior under test."),
                    "wall_clock_p50_s": None,
                    "runner_min_saving": None,
                    "tier": 2,
                    "realization": "none",
                    "size_note": (
                        "runner-minute saving: unsized (source identifies oversized "
                        "fixture work but not its measured duration or monthly run count)"),
                    "runner_min_unsized_reason": (
                        "source identifies oversized fixture work but not its measured "
                        "duration or monthly run count"),
                    "oversized_fixture_static": True,
                },
            )
            hits.append(("OPT113", rel, hit))
        if capped:
            break
    if capped:
        incomplete.append({
            "path": "<source tree>",
            "kind": "opt113-file-cap",
            "reason": (f"OPT113 source scan hit the {_OPT113_FILE_CAP}-file cap after "
                       f"scanning {scanned} Go test files; remaining fixture inputs "
                       "were not classified"),
        })
    return hits, incomplete



def _collect_workflow_files(root: Path) -> tuple[list[Path], list[dict]]:
    wf_dir = root / ".github" / "workflows"
    if not wf_dir.is_dir():
        return [], [{"path": wf_dir.relative_to(root).as_posix(), "kind": "no-workflows-dir",
                     "reason": "no .github/workflows directory"}]
    files = sorted(p for p in wf_dir.iterdir()
                   if p.is_file() and p.suffix in (".yml", ".yaml")
                   and _inside_scan_root(p))
    return files, []


def _emit(entry: CatalogEntry, hit: Hit, workflow_file: str,
          finding_idx: int) -> dict[str, Any]:
    severity = _SEVERITY_OVERRIDE.get(entry.pattern, entry.impact)
    out = {
        "id": f"f{finding_idx}",
        "pattern": entry.pattern,
        "pattern_class": entry.finding_class,
        "severity": severity,
        "title": entry.title_template,
        "workflow_file": workflow_file,
        "line": hit.line,
        "affected_jobs": hit.affected_jobs,
        "workflow_activity": {},
        "evidence": hit.evidence,
        "subject": hit.match_text,
        "fix_strategy": entry.fix_strategy,
        "fix_recipe_anchor": entry.anchor,
    }
    if entry.pattern in _NEEDS_LOG_CONFIRMATION:
        out["needs_log_confirmation"] = True
    if entry.pattern in _ADVISORY_PATTERNS:
        out["advisory"] = True
    return out


def _build_workflow_call_graph(
    parsed: list[tuple[str, dict, str]],
) -> dict[str, list[str]]:
    graph: dict[str, list[str]] = {}
    for rel, doc, _raw in parsed:
        children: list[str] = []
        for job in _jobs_from_doc(doc).values():
            if not isinstance(job, dict):
                continue
            uses = job.get("uses")
            if isinstance(uses, str):
                ref = uses.split("@", 1)[0].strip()
                if _is_local_uses(ref):
                    ref = ref[2:]
                if ref.startswith(".github/workflows/") and ref.endswith((".yml", ".yaml")):
                    children.append(ref)
        if children:
            graph[rel] = sorted(dict.fromkeys(children))
    return graph


class _GitHubBoolLoader(yaml.SafeLoader):
    pass


_GitHubBoolLoader.yaml_implicit_resolvers = {
    ch: [(tag, rx) for tag, rx in resolvers if tag != "tag:yaml.org,2002:bool"]
    for ch, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
_GitHubBoolLoader.add_implicit_resolver(
    "tag:yaml.org,2002:bool",
    re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"),
    list("tTfF"))


def _github_bool_jobs(raw: str) -> dict[str, Any]:
    try:
        doc = yaml.load(raw, Loader=_GitHubBoolLoader)  # nosec B506
    except yaml.YAMLError:
        return {}
    return _jobs_from_doc(doc) if isinstance(doc, dict) else {}


def _strict_job(strict: Any) -> dict:
    return strict if isinstance(strict, dict) else {}


def _job_continue_on_error_is_literally_true(job: dict) -> bool:
    value = job.get("continue-on-error")
    return value is True or (isinstance(value, str)
                             and value.strip().lower() == "true")


def _build_workflow_job_graph(
    parsed: list[tuple[str, dict, str]],
) -> dict[str, dict[str, dict[str, Any]]]:
    graph: dict[str, dict[str, dict[str, Any]]] = {}
    for rel, doc, _raw in parsed:
        jobs: dict[str, dict[str, Any]] = {}
        strict_jobs: dict[str, Any] = {}
        if any(isinstance(j, dict) and isinstance(j.get("continue-on-error"), bool)
               for j in _jobs_from_doc(doc).values()):
            strict_jobs = _github_bool_jobs(_raw)
        for jid, job in _jobs_from_doc(doc).items():
            if not isinstance(job, dict):
                continue
            needs = job.get("needs")
            if isinstance(needs, str):
                needs = [needs]
            elif not isinstance(needs, list):
                needs = []
            name = job.get("name")
            strategy = job.get("strategy")
            jobs[str(jid)] = {
                "name": name if isinstance(name, str) else str(jid),
                "needs": [str(n) for n in needs if isinstance(n, str)],
                "reusable": isinstance(job.get("uses"), str),
                **({"uses": job["uses"]} if isinstance(job.get("uses"), str) else {}),
                "matrix": isinstance(strategy, dict) and bool(strategy.get("matrix")),
                "timeout_minutes": "timeout-minutes" in job,
                "continue_on_error": _job_continue_on_error_is_literally_true(
                    _strict_job(strict_jobs.get(str(jid)))),
            }
        if jobs:
            graph[rel] = jobs
    return graph


_STATUS_POST_RE = re.compile(
    r"repos/(?:\$\{\{[^}]{0,200}\}\}|\$(?!\{\{)|[^\s'\"`$]){0,200}?/statuses/"
    r"|\bcreate_?(?:commit_?)?status\s*\("
    r"|\bcreateCommitStatus\b|\bCreateStatus\s*\("
    r"|\buses:\s*['\"]?(?:Sibz/github-status-action|ouzi-dev/commit-status-updater"
    r"|myrotvorets/set-commit-status-action|guibranco/github-status-action-v2)@",
    re.IGNORECASE)
_LOCAL_SCRIPT_REF_RE = re.compile(
    r"(?<![\w./$-])(?:\./)?((?:[\w.-]+/)*[\w.-]+\.(?:js|mjs|cjs|ts|mts|cts|py|sh|bash|rb))\b")
_ACTION_PATH_SCRIPT_REF_RE = re.compile(
    r"(?:\$\{\{\s*github\.action_path\s*\}\}|\$\{?GITHUB_ACTION_PATH\}?)/"
    r"((?:[\w.-]+/)*[\w.-]+\.(?:js|mjs|cjs|ts|mts|cts|py|sh|bash|rb))\b")
_STATUS_CONTEXT_LITERAL_RES = (
    re.compile(r"\bcontext['\"]?\s*[:=]\s*(['\"`])([^'\"`\n]{1,200})\1", re.IGNORECASE),
    re.compile(r"['\"]context=([^'\"\n]{1,200})['\"]", re.IGNORECASE),
    re.compile(r"(?<![\w.'\"])context=([^\s'\"`\\;&|)]{1,200})", re.IGNORECASE),
    re.compile(r"^[ \t]*context:[ \t]*([^\s'\"`#{\[|>(][^#\n(){}]{0,199}?)[ \t]*$",
               re.MULTILINE),
    re.compile(r"\bContext:\s*github\.\w+\(\s*\"([^\"\n]{1,200})\""),
)
_STATUS_CONTEXT_DYNAMIC_RE = re.compile(
    r"\bcontext['\"]?\s*(?::\s*[A-Za-z_][\w.\[\]]*\s*(?:[,})]|$)"
    r"|=\s*[A-Za-z_][\w.\[\]]*\s*[,})]|[:=]\s*`[^`\n]*\$\{)"
    r"|ouzi-dev/commit-status-updater@",
    re.IGNORECASE | re.MULTILINE)
_STRING_LITERAL_RE = re.compile(r"(['\"`])([^'\"`\n\\]{1,200})\1")
_YAML_SCALAR_RE = re.compile(
    r"^[ \t]*(?:-[ \t]+)?[\w.-]+:[ \t]+([^\s'\"`#{\[|>&*!][^#\n]{0,199}?)[ \t]*$", re.MULTILINE)
_STATUS_SOURCE_MAX_CHARS = 256_000
_MAX_STATUS_SOURCES = 64


def _status_contexts(texts: list[str]) -> "tuple[list[str], list[str] | None]":
    contexts: set[str] = set()
    dynamic = False
    for t in texts:
        for rx in _STATUS_CONTEXT_LITERAL_RES:
            for m in rx.finditer(t):
                val = m.group(m.lastindex or 1).strip()
                if "$" in val:
                    dynamic = True
                elif val:
                    contexts.add(val)
        if _STATUS_CONTEXT_DYNAMIC_RE.search(t):
            dynamic = True
    if contexts and not dynamic:
        return sorted(contexts), None
    names: set[str] = set(contexts)
    total = 0
    for t in texts:
        for v in ([m.group(2) for m in _STRING_LITERAL_RE.finditer(t)]
                  + [m.group(1) for m in _YAML_SCALAR_RE.finditer(t)]):
            v = v.strip()
            if not v or "${" in v or v in names:
                continue
            total += len(v)
            if total > _STATUS_SOURCE_MAX_CHARS:
                break
            names.add(v)
    return sorted(contexts), sorted(names)


def _local_action_dirs(root: Path, ref: str, text: str) -> list[Path]:
    dirs: list[Path] = []
    for r in [ref] + _NESTED_LOCAL_USES_RE.findall(text):
        base = _local_ref_path(root, r.split("@")[0].strip())
        if base is not None and base.suffix not in (".yml", ".yaml") and base not in dirs:
            dirs.append(base)
    return dirs


