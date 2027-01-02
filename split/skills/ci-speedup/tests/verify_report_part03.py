def _vr_opt84_eslint_configs(block: dict, wd: str, explicit: "str | None"
                             ) -> "tuple[list[dict], list[str]]":
    import posixpath
    configs = [c for c in _as_list(block.get("configs")) if isinstance(c, dict)]
    unreadable = [str(u) for u in _as_list(block.get("unreadable")) if isinstance(u, str)]

    def _udir(u: str) -> str:
        return u.rsplit("/", 1)[0] if "/" in u else ""

    def _flat_name(u: str) -> bool:
        return u.rsplit("/", 1)[-1].startswith("eslint.config.")

    if explicit:
        want = posixpath.normpath(posixpath.join(wd, explicit) if wd else explicit)
        return ([c for c in configs if c.get("path") == want],
                [u for u in unreadable if u == want])
    walk = _vr_opt84_walk(wd)
    flat_dirs = ({str(c.get("dir") or "") for c in configs if c.get("format") == "flat"}
                 | {_udir(u) for u in unreadable if _flat_name(u)})
    flat_near = next((d for d in walk if d in flat_dirs), None)
    if flat_near is not None:
        return ([c for c in configs if c.get("format") == "flat"
                 and str(c.get("dir") or "") == flat_near],
                [u for u in unreadable if _flat_name(u) and _udir(u) == flat_near])
    rc = [c for c in configs if c.get("format") != "flat"]
    rc_unread = [u for u in unreadable if not _flat_name(u)]
    rc_dirs = {str(c.get("dir") or "") for c in rc} | {_udir(u) for u in rc_unread}
    near = next((d for d in walk if d in rc_dirs), None)

    def _below(x: str) -> bool:
        return x != "" and (wd == "" or x.startswith(wd + "/"))

    def _halts(cs: list) -> bool:
        return any(c.get("root") for c in cs) or any(
            c.get("sets_off") and c.get("type_aware") != "on" for c in cs)

    picked = [c for c in rc if (near is not None and c.get("dir") == near)
              or (_below(str(c.get("dir") or "")) and str(c.get("dir")) != near)]
    cascade: set[str] = set()
    at_near = [c for c in rc if near is not None and c.get("dir") == near]
    if at_near:
        stop, d = _halts(at_near), near or ""
        while d and not stop:
            d = d.rsplit("/", 1)[0] if "/" in d else ""
            here = [c for c in rc if str(c.get("dir") or "") == d]
            cascade.add(d)
            picked += [c for c in here if c not in picked]
            stop = _halts(here)
    bad = [u for u in rc_unread
           if _udir(u) == near or _below(_udir(u)) or _udir(u) in cascade]
    return picked, bad


def _vr_opt84_eslint_flag(cmd: str) -> "str | None":
    try:
        toks = shlex.split(cmd)
    except ValueError:
        toks = cmd.split()
    for i, tok in enumerate(toks):
        if tok in ("-c", "--config") and i + 1 < len(toks):
            return toks[i + 1]
        if tok.startswith("--config="):
            return tok.split("=", 1)[1]
    return None


_VR_OPT84_ESLINT_RULE_FLAGS = frozenset({"--rulesdir", "--plugin", "--rule", "--parser",
                                         "--ext", "--parser-options"})


def _vr_opt84_leaf_flags(t: dict, flags: "frozenset[str]") -> list[str]:
    try:
        toks = shlex.split(str(t.get("leaf_command") or ""))
    except ValueError:
        toks = str(t.get("leaf_command") or "").split()
    return list(dict.fromkeys(a.split("=", 1)[0] for a in toks[1:]
                              if a.split("=", 1)[0] in flags))


def _vr_opt84_eslint_dual_run_reasons(block: dict, t: dict) -> list[str]:
    wd = _vr_opt84_leaf_wd(t)
    cfgs, unread = _vr_opt84_eslint_configs(
        block, wd, _vr_opt84_eslint_flag(str(t.get("leaf_command") or "")))
    why: list[str] = []
    if unread:
        why.append(f"config(s) {sorted(unread)} could not be read")
    if not cfgs and not unread:
        why.append(f"no ESLint config the run in {wd or '.'!r} reads was recorded")
    for flag in _vr_opt84_leaf_flags(t, _VR_OPT84_ESLINT_RULE_FLAGS):
        why.append(f"ESLint CLI flag `{flag}` on its command")
    if block.get("truncated") is not False:
        dirs = [str(_as_dict(c).get("dir") or "") for c in _as_list(block.get("configs"))]
        dirs += [u.rsplit("/", 1)[0] if "/" in u else ""
                 for u in _as_list(block.get("unreadable")) if isinstance(u, str)]
        seen = (any(d == "" for d in dirs) if wd == "" else
                any(d == wd or d.startswith(wd + "/") for d in dirs))
        if not seen:
            why.append(f"the config walk was truncated before reaching {wd or '.'!r}")
    facts_by_path = _as_dict(block.get("eslint_config_facts"))
    for c in cfgs:
        path = str(c.get("path") or "")
        if c.get("custom_rules"):
            why.append(f"custom local rules in `{path}`")
        ta = str(c.get("type_aware") or "")
        if ta in ("on", "unresolved"):
            why.append(f"type-aware parsing {ta} in `{path}`")
        for sc in _as_list(c.get("shared_configs")):
            why.append(f"shareable config {sc} not followed (`{path}`)")
        if c.get("unresolved_imports"):
            why.append(f"a config import in `{path}` was not followed")
        facts = facts_by_path.get(path)
        if not isinstance(facts, dict):
            why.append(f"`{path}`: its plugins and local rules were not read")
            continue
        if facts.get("local_rules"):
            why.append(f"custom local rules in `{path}`")
        for raw in _as_list(facts.get("plugins")):
            pn = _vr_opt84_plugin_name(str(raw))
            if pn and pn not in _VR_OPT84_OXLINT_NATIVE_PLUGINS:
                why.append(f"plugin {pn} in `{path}`")
        if facts.get("exhaustive_deps"):
            why.append(f"react-hooks/exhaustive-deps rule in `{path}`")
    return list(dict.fromkeys(why))


def _vr_opt84_prettier_dual_run_reasons(block: dict, t: dict) -> list[str]:
    plugins = block.get("prettier_plugins")
    if not isinstance(plugins, dict):
        return ["its Prettier plugins were not read (the scan recorded no "
                "prettier_plugins)"]
    unreadable = {str(u) for u in _as_list(block.get("package_scripts_unreadable"))}
    unopened = _as_dict(block.get("prettier_config_unreadable"))
    why: list[str] = []
    wd = _vr_opt84_leaf_wd(t)
    walk = _vr_opt84_walk(wd)
    for d in sorted(str(k) for k in unopened):
        if d in walk or wd == "":
            for path in _as_list(unopened.get(d)) or [d or "."]:
                why.append(f"`{path}`: a Prettier config the scan did not open")
    for flag in _vr_opt84_leaf_flags(t, frozenset({"--plugin"})):
        why.append(f"Prettier CLI flag `{flag}` on its command")
    for d in walk:
        where = f"{d}/package.json" if d else "package.json"
        got = plugins.get(d)
        if d in unreadable or (got is not None and not isinstance(got, list)):
            why.append(f"`{where}` could not be read, so its Prettier plugins were "
                       "not read")
        for name in got if isinstance(got, list) else []:
            why.append(f"Prettier plugin {name} in `{where}`")
    return why


def _vr_opt84_runs_bun_install(leaf: Any) -> bool:
    toks = str(leaf or "").split()
    return (bool(toks) and toks[0].rsplit("/", 1)[-1] == "bun"
            and toks[1:2] in (["install"], ["i"], ["ci"]))


def _vr_opt84_install_reads(block: dict[str, Any],
                            wd: str) -> "list[tuple[str, dict[str, Any]]] | None":
    dirs = block.get("package_manager_dirs")
    dirs = dirs if isinstance(dirs, dict) else {}
    scripts = block.get("package_scripts")
    scripts = scripts if isinstance(scripts, dict) else {}
    out: list[tuple[str, dict[str, Any]]] = []
    d = wd.strip("/") if wd not in (".", "./") else ""
    while True:
        pmf = block.get("package_manager") if not d else dirs.get(d)
        if d and pmf is None and d not in scripts:
            pass                                    # no package.json there
        elif not isinstance(pmf, dict) or pmf.get("unreadable"):
            return None
        else:
            out.append((d, pmf))
        if not d:
            return out
        d = d.rsplit("/", 1)[0] if "/" in d else ""


def check_opt84_tool_swap(report: str, findings_path: Path | None) -> Check:
    name = "tool-swap findings re-derive from the pole, stay uncredited and pair with their card"
    data, err = _load_findings_doc(findings_path)
    if err:
        if findings_path is not None and _VR_OPT84_CARD_RE.search(report):
            return Check(name, False, f"the report renders an OPT84 card, but {err}")
        return Check(name, True, err, skipped=True)
    doc = _as_dict(data)
    all_findings = [f for f in _as_list(doc.get("findings")) if isinstance(f, dict)]
    found = [f for f in all_findings if str(f.get("pattern") or "") == "OPT84"]
    cards = _vr_opt84_card_bodies(report)
    bad: list[str] = []
    counter = _as_dict(doc.get("opt84_withheld_by_gate"))
    listed = [r for r in _as_list(doc.get(_VR_OPT84_WITHHELD_DOC_KEY))
              if isinstance(r, dict)]
    for g in sorted(_VR_OPT84_HELD_BACK_GATES):
        n_listed = sum(1 for r in listed if r.get("gate") == g)
        n_counted = int(_num(counter.get(g)) or 0)
        if n_counted != n_listed:
            bad.append(f"held-back gate {g}: counted {n_counted}, listed {n_listed}")
    for r in listed:
        g = str(r.get("gate") or "")
        if g in _VR_OPT84_VERDICT_GATES:
            bad.append(f"listed gate {g} is a verdict, never listed")
        elif g not in _VR_OPT84_HELD_BACK_GATES:
            bad.append(f"listed gate {g!r} is not an OPT84 held-back gate")
    for g in counter:
        if g not in _VR_OPT84_HELD_BACK_GATES | _VR_OPT84_VERDICT_GATES:
            bad.append(f"counted gate {g!r} is not an OPT84 gate")
    if _VR_OPT84_STEP_VERDICTS_DOC_KEY in doc:
        verdicts = [v for v in _as_list(doc[_VR_OPT84_STEP_VERDICTS_DOC_KEY])
                    if isinstance(v, dict)]
        for gate in _VR_OPT84_STEP_VERDICT_PHRASES:
            n_listed = sum(v.get("gate") == gate for v in verdicts)
            n_counted = int(_num(counter.get(gate)) or 0)
            if n_listed > n_counted or (gate != "tool_not_in_table" and n_listed != n_counted):
                bad.append(f"step verdict {gate}: counted {n_counted}, listed {n_listed}")
    if not found:
        if cards:
            bad.append("the report renders an OPT84 card, but the run recorded no "
                       "OPT84 finding")
        return Check(name, not bad, "; ".join(bad) if bad else "no tool-swap findings")
    tal = doc.get("type_aware_lint")
    block = tal if isinstance(tal, dict) else {}
    if not isinstance(tal, dict):
        bad.append(f"{len(found)} OPT84 finding(s), but the findings doc has no "
                   "type_aware_lint block: the scan recorded no lint-tooling read, so "
                   "no tool's fit or version could have been checked")
    elif block.get("error"):
        bad.append(f"{len(found)} OPT84 finding(s) stamped from a lint-tooling read "
                   f"that failed ({block.get('error')})")
    poles = [p for p in _as_list(_as_dict(doc.get("pr_critical_path")).get("poles"))
             if isinstance(p, dict)]
    rendered = {(w, c) for w, c, _b in _pole_header_sections(report)}
    heads = [m.start() for m in re.finditer(r"^## ", report, re.MULTILINE)]
    ids: set[str] = set()
    for f in found:
        fid = str(f.get("id") or "?")
        cid = re.sub(r"[^A-Za-z0-9_.:-]+", "_", fid)
        ids.add(cid)
        if _num(f.get("wall_clock_p50_s")):
            bad.append(f"{fid}: OPT84 carries wall_clock_p50_s "
                       f"{f.get('wall_clock_p50_s')} - it is uncredited")
        if f.get("runner_min_saving") is not None:
            bad.append(f"{fid}: OPT84 carries runner_min_saving "
                       f"{f.get('runner_min_saving')!r} - it is uncredited")
        if f.get("sizing_basis") != "uncredited":
            bad.append(f"{fid}: OPT84 sizing_basis {f.get('sizing_basis')!r}, "
                       "not 'uncredited'")
        ts = _as_dict(f.get("tool_swap"))
        if ts.get("kind") != "opt84_tool_swap":
            bad.append(f"{fid}: missing its opt84_tool_swap block")
            continue
        wfb = Path(str(f.get("workflow_file") or "")).name
        job = str(ts.get("job") or "")
        same_job = [p for p in poles if Path(str(p.get("workflow_file") or "")).name
                    == wfb and str(p.get("job") or "") == job]
        pole_check = str(ts.get("pole_check") or "")
        if pole_check:
            same_job = [p for p in same_job if str(p.get("check") or "") == pole_check]
        pole = same_job[0] if same_job else None
        if pole is None:
            bad.append(f"{fid}: OPT84 on `{wfb}` ▸ `{job}`"
                       + (f" (pole `{pole_check}`)" if pole_check else "")
                       + ", which is not a drilled long pole")
            continue
        job_p50 = _num(pole.get("job_p50_s")) or 0.0
        step = str(ts.get("step") or "")
        stamped = {str(_as_dict(s).get("step") or ""): _as_dict(s)
                   for s in _as_list(pole.get("steps"))}
        ps = stamped.get(step)
        if ps is None:
            bad.append(f"{fid}: step `{step}` is not in the pole's measured steps")
            continue
        d = _num(ps.get("p50_s")) or 0.0
        cat = ts.get("category")
        rows0 = [str(_as_dict(t).get("row") or "") for t in _as_list(ts.get("tools"))]
        has_install = "install" in rows0
        has_python_install = bool({"pip", "uv-sync"} & set(rows0))
        has_test = "test" in rows0
        if (cat == _VR_OPT84_INSTALL_CATEGORY and rows0
                and not set(rows0) <= {"install", "pip", "uv-sync"}):
            bad.append(f"{fid}: an `install` step carries rows {rows0}; the engine "
                       "reads an install step for the install row only")
        elif (cat == _VR_OPT84_TEST_CATEGORY) != has_test or (
                has_test and set(rows0) != {"test"}):
            bad.append(f"{fid}: a test runner swap must be the only row on a test step")
        elif cat not in _VR_OPT84_CATEGORIES | {_VR_OPT84_INSTALL_CATEGORY, _VR_OPT84_TEST_CATEGORY}:
            bad.append(f"{fid}: step category {cat!r} is not one of "
                       f"{sorted(_VR_OPT84_CATEGORIES | {_VR_OPT84_INSTALL_CATEGORY, _VR_OPT84_TEST_CATEGORY})}")
        elif cat != str(ps.get("category") or ""):
            bad.append(f"{fid}: step category {cat!r} != the pole step's "
                       f"{ps.get('category')!r}")
        if _num(ts.get("step_p50_s")) != d:
            bad.append(f"{fid}: step `{step}` p50 {ts.get('step_p50_s')!r} != the "
                       f"pole's measured {d}")
        if _num(ts.get("ceiling_s")) != d:
            bad.append(f"{fid}: ceiling_s {ts.get('ceiling_s')!r} != the step's p50 {d}")
        if _num(ts.get("job_p50_s")) != job_p50:
            bad.append(f"{fid}: job_p50_s {ts.get('job_p50_s')!r} != the pole's "
                       f"{job_p50}")
        if not (job_p50 > 0 and d >= _VR_OPT84_MIN_STEP_S
                and d >= _VR_OPT84_MIN_SHARE * job_p50
                and (not (has_install or has_python_install or cat == _VR_OPT84_INSTALL_CATEGORY)
                     or d >= _VR_OPT84_INSTALL_MIN_SHARE * job_p50)
                and (not has_test or d >= _VR_OPT84_TEST_MIN_SHARE * job_p50)):
            bad.append(f"{fid}: step `{step}` ({d}s of {job_p50}s) does not qualify "
                       "as a candidate")
        share = _num(ts.get("share"))
        if job_p50 > 0 and (share is None or abs(share - d / job_p50) > 0.0015):
            bad.append(f"{fid}: share {ts.get('share')!r} != the re-derived "
                       f"{d / job_p50:.3f}")
        tools = [_as_dict(t) for t in _as_list(ts.get("tools"))]
        if not tools:
            bad.append(f"{fid}: OPT84 names no tool")
        rows = [str(t.get("row") or "") for t in tools]
        if len(set(rows)) != len(rows):
            bad.append(f"{fid}: tool row(s) named more than once: {rows}")
        if tools and all(str(t.get("fit") or "") == "deferred_to_opt82" for t in tools):
            bad.append(f"{fid}: every tool is deferred to OPT82; the engine records "
                       "that as its eslint_reported_by_opt82 verdict, not a finding")
        for t in tools:
            row, fit = str(t.get("row") or ""), str(t.get("fit") or "")
            if row in _VR_OPT84_PYTHON_ROWS:
                source, target, docs = _VR_OPT84_PYTHON_ROWS[row]
                facts = [_as_dict(fact) for fact in _as_list(t.get("python_facts"))]
                if (not facts or t.get("source_tool") != source or t.get("target") != target
                        or t.get("docs_url") != docs or t.get("migration_docs_url") is not None
                        or t.get("published_range") != "benchmark this repository"
                        or t.get("leaf_command") not in _as_list(ts.get("resolved_leaves"))):
                    bad.append(f"{fid}: {row} loses its Python command, config or docs evidence")
                bench = [str(x) for x in _as_list(t.get("benchmark_commands"))]
                if len(bench) != 2 or not all(re.fullmatch(r"\((?:cd \S.* && )?time \S.*\)", x)
                                              for x in bench):
                    bad.append(f"{fid}: {row} has no timed before/after benchmark pair")
                expected = "drop-in"
                if row == "uv-sync":
                    expected = "recipe-only"
                elif (row in {"pylint", "python-typecheck"}
                      or (row == "pip" and any(fact.get("pinned") is not True for fact in facts))
                      or (row == "ruff-format" and any(fact.get("unsupported_options") for fact in facts))
                      or (row == "ruff-lint" and any(
                          fact.get("binary") == "flake8"
                          and (fact.get("plugins_known") is not True or fact.get("plugin_gaps"))
                          for fact in facts))):
                    expected = "dual-run"
                if fit != expected or (fit == "dual-run") != bool(t.get("fit_reasons")):
                    bad.append(f"{fid}: {row} must use the {expected} fit from its Python facts")
                continue
            if row not in _VR_OPT84_ROWS:
                bad.append(f"{fid}: tool row {row!r} is not one of "
                           f"{sorted(_VR_OPT84_ROWS)}")
            if fit not in _VR_OPT84_FITS:
                bad.append(f"{fid}: tool {row!r} fit {fit!r} is not one of "
                           f"{sorted(_VR_OPT84_FITS)}")
            if fit == "deferred_to_opt82" and row != "eslint":
                bad.append(f"{fid}: tool {row!r} fit 'deferred_to_opt82' on a row "
                           "other than ESLint; the engine defers only ESLint")
            stamped_reasons = [r for r in _as_list(t.get("fit_reasons"))
                               if str(r or "").strip()]
            if fit == "dual-run" and not stamped_reasons:
                bad.append(f"{fid}: tool {row!r} fit 'dual-run' with no fit_reasons; "
                           "the engine stamps a dual-run only with its reasons")
            if fit != "dual-run" and stamped_reasons:
                bad.append(f"{fid}: tool {row!r} fit {fit!r} with fit_reasons "
                           f"{stamped_reasons}; only a dual-run carries reasons")
            leaves = [str(x) for x in _as_list(ts.get("resolved_leaves"))]
            if str(t.get("leaf_command") or "") not in leaves:
                bad.append(f"{fid}: tool {row!r} leaf_command "
                           f"{str(t.get('leaf_command') or '')!r} is not one of the "
                           f"step's resolved_leaves {leaves}")
            if row == "tsc":
                major = _vr_opt84_major(t.get("source_version"))
                if major is None:
                    bad.append(f"{fid}: tsc row source_version "
                               f"{t.get('source_version')!r} is not a readable "
                               "TypeScript version; the engine holds such a step back")
                elif major >= _VR_OPT84_TS_NATIVE_MAJOR:
                    bad.append(f"{fid}: tsc row source_version "
                               f"{t.get('source_version')!r} is already TypeScript "
                               f"{major}, the native compiler; nothing to swap")
                if re.search(r"(?:^|[\s/])vue-tsc\b", str(t.get("leaf_command") or "")):
                    if fit != "dual-run" or not any(".vue files" in reason
                                                     for reason in stamped_reasons):
                        bad.append(f"{fid}: a vue-tsc row must preserve Vue file coverage")
            if row == "install":
                if fit != "dual-run":
                    bad.append(f"{fid}: install row fit {fit!r}; the engine stamps "
                               "the install row a dual-run (the side-by-side run)")
                if any(_vr_opt84_runs_bun_install(lf)
                       for lf in _as_list(ts.get("resolved_leaves"))):
                    bad.append(f"{fid}: install row on a step that already runs "
                               "`bun install`")
                reads = _vr_opt84_install_reads(block, str(t.get("install_dir") or ""))
                if reads is None:
                    bad.append(f"{fid}: install row stamped without a readable "
                               "package-manager read of its directory and those "
                               "above it")
                else:
                    locks = [str(x) for _d, pmf in reads
                             for x in _as_list(pmf.get("lockfiles"))]
                    fields = [str(pmf.get("package_manager_field") or "")
                              for _d, pmf in reads]
                    if (any(x in ("bun.lock", "bun.lockb") for x in locks)
                            or any(f.startswith("bun@") for f in fields)):
                        bad.append(f"{fid}: install row in a repo already on bun "
                                   f"({locks}, packageManager {fields!r})")
                    linker = next((pmf["node_linker"] for _d, pmf in reads
                                   if isinstance(pmf.get("node_linker"), str)), None)
                    pnp = (any(pmf.get("pnp_files") for _d, pmf in reads)
                           or (linker == "pnp") or (linker is None and any(
                               pmf.get("yarn_pnp") for _d, pmf in reads)))
                    if pnp or any(_as_list(pmf.get("pnpmfile")) for _d, pmf in reads):
                        bad.append(f"{fid}: install row in a repo whose Yarn "
                                   "Plug'n'Play or pnpm hook blocks the swap")
            if row == "test":
                if fit != "dual-run":
                    bad.append(f"{fid}: test runner swaps must run both runners")
                if _vr_opt84_test_runs_no_suite(str(t.get("leaf_command") or "")):
                    bad.append(f"{fid}: test runner row on a command that runs no "
                               "single pass of the suite (watch mode, no `run`, or a "
                               "print / cache / init command)")
                if any(re.match(r"^\s*(?:\S+/)?bun\s+test(?:\s|$)", str(leaf))
                       for leaf in _as_list(ts.get("resolved_leaves"))):
                    bad.append(f"{fid}: test runner swap on a step already running bun test")
            if row == "oxlint":
                if fit != "dual-run":
                    bad.append(f"{fid}: oxlint row fit {fit!r}; the engine stamps the "
                               "oxlint row a dual-run (the problem-set diff)")
                if any(re.match(r"^\s*(?:\S+/)?bun\s+lint(?:\s|$)", str(leaf))
                       for leaf in _as_list(ts.get("resolved_leaves"))):
                    bad.append(f"{fid}: oxlint row on a step already running `bun lint`")
            if fit == "drop-in" and isinstance(tal, dict):
                if block.get("truncated") is not False and row in ("prettier", "tsc"):
                    bad.append(f"{fid}: {row} row stamped 'drop-in' from a truncated "
                               "lint-tooling walk, which never showed what it skipped")
                if row == "eslint":
                    why = _vr_opt84_eslint_dual_run_reasons(block, t)
                    if why:
                        bad.append(f"{fid}: ESLint row stamped 'drop-in', but the "
                                   "scan's facts call for a dual-run: "
                                   + "; ".join(why))
                elif row == "prettier":
                    why = _vr_opt84_prettier_dual_run_reasons(block, t)
                    if why:
                        bad.append(f"{fid}: Prettier row stamped 'drop-in', but the "
                                   "scan's facts call for a dual-run: "
                                   + "; ".join(why))
            if t.get("docs_url") != _VR_OPT84_DOCS_URLS.get(row):
                bad.append(f"{fid}: tool {row!r} docs_url {t.get('docs_url')!r} is not "
                           "the known docs link for its row")
            if row in _VR_OPT84_ROWS and (
                    t.get("migration_docs_url") != _VR_OPT84_MIGRATION_DOCS_URLS.get(row)):
                bad.append(f"{fid}: tool {row!r} migration_docs_url "
                           f"{t.get('migration_docs_url')!r} is not the known migration "
                           f"guide for its row ({_VR_OPT84_MIGRATION_DOCS_URLS.get(row)!r})")
            if "published_range" not in t:
                bad.append(f"{fid}: tool {row!r} carries no published_range, a "
                           "required stamp")
            elif (row in _VR_OPT84_ROWS
                    and t.get("published_range") != _VR_OPT84_PUBLISHED_RANGE.get(row)):
                bad.append(f"{fid}: tool {row!r} published_range "
                           f"{t.get('published_range')!r} is not the catalog's "
                           f"{_VR_OPT84_PUBLISHED_RANGE.get(row)!r}")
            if fit == "deferred_to_opt82" and not any(
                    str(o.get("pattern") or "") == "OPT82"
                    and Path(str(o.get("workflow_file") or "")).name == wfb
                    and str(_as_dict(o.get("type_aware_lint")).get("yaml_job") or "")
                    == str(ts.get("yaml_job") or "")
                    and " ".join(str(_as_dict(o.get("type_aware_lint")).get(
                        "lint_step") or "").split()) == " ".join(step.split())
                    and step.strip()
                    for o in all_findings):
                bad.append(f"{fid}: tool {row!r} is deferred to OPT82, but the run "
                           f"has no OPT82 finding on `{wfb}` ▸ YAML job "
                           f"`{ts.get('yaml_job')}` ▸ step `{step}`")
        want_sev = "HIGH" if any(str(t.get("row") or "") in ("eslint", "test")
                                 and str(t.get("fit") or "") in _VR_OPT84_HIGH_FITS
                                 for t in tools) else "MEDIUM"
        for key in ("severity", "risk"):
            if f.get(key) != want_sev:
                bad.append(f"{fid}: {key} {f.get(key)!r}, but the engine's rule gives "
                           f"{want_sev!r} for its tool rows")
        if bool(ts.get("split_unknown")) != (len(tools) > 1):
            bad.append(f"{fid}: split_unknown {ts.get('split_unknown')!r} with "
                       f"{len(tools)} tool(s)")
        body = cards.get(cid)
        if body is None:
            bad.append(f"{fid}: OPT84 finding with no card in the report")
            continue
        anchor = f'<a id="opt84-{cid}"></a>'
        if report.count(anchor) != 1:
            bad.append(f"{fid}: OPT84 card rendered more than once")
        at = report.index(anchor)
        h0 = max((h for h in heads if h < at), default=-1)
        h1 = min((h for h in heads if h > at), default=len(report))
        head = report[h0:report.find("\n", h0)] if h0 >= 0 else ""
        mine = {(Path(str(p.get("workflow_file") or "")).name,
                 _strip_scope(str(p.get("check") or ""))) for p in same_job}
        under = {(w, c) for w, c, _b in _pole_header_sections(head + "\n")}
        if mine & rendered:
            placed = bool(under & mine)
        else:
            placed = head.startswith("## ") and _VR_OPT84_OWN_SECTION in head
        if not placed:
            bad.append(f"{fid}: card renders outside its pole's section (under "
                       f"{head.strip()[:80]!r})")
        sec = report[max(h0, 0):h1]
        rel = at - max(h0, 0)
        if any(m.start() < rel for m in re.finditer(r'<a id="opt81-', sec)):
            bad.append(f"{fid}: card sits after its pole's OPT81 card")
        if any(m.start() > rel for m in re.finditer(r'<a id="opt83-', sec)):
            bad.append(f"{fid}: card sits before its pole's OPT83 card")
        for m in re.finditer(rf"opt84-{re.escape(cid)}(?![\w.:-])", report):
            if not max(h0, 0) <= m.start() < h1:
                bad.append(f"{fid}: its anchor is named outside its own section")
                break
        flat = " ".join(body.split())
        if f"risk **{f.get('risk')}**" not in flat:
            bad.append(f"{fid}: card states risk other than the finding's "
                       f"{f.get('risk')!r}")
        ceil_line = next((" ".join(ln.split()) for ln in body.splitlines()
                          if ln.startswith("- **Ceiling:**")), "")
        if not ceil_line.startswith(f"- **Ceiling:** {d:.0f}s"):
            bad.append(f"{fid}: card does not state the {d:.0f}s ceiling")
        if " ".join(_VR_OPT84_SIZING_LABEL.split()) not in ceil_line:
            bad.append(f"{fid}: card is missing its label beside the ceiling")
        if (" ".join(_VR_OPT84_SPLIT_UNKNOWN.split()) in flat) != (len(tools) > 1):
            bad.append(f"{fid}: card's split sentence does not match its "
                       f"{len(tools)} tool(s)")
        for need, what in ((" ".join(_VR_OPT84_RAIL.split()), "the rail"),
                           (" ".join(_VR_OPT84_BENCHMARK.split()), "the benchmark line"),
                           (_VR_OPT84_SUMMARY, "its summary")):
            if need not in flat:
                bad.append(f"{fid}: card is missing {what}")
        if (" ".join(_VR_OPT84_INSTALL_RECIPE.split()) in flat) != has_install:
            bad.append(f"{fid}: card's install recipe is "
                       + ("missing beside its install row" if has_install
                          else "present without an install row"))
        has_oxlint = "oxlint" in rows0
        if (" ".join(_VR_OPT84_OXLINT_RECIPE.split()) in flat) != has_oxlint:
            bad.append(f"{fid}: card's oxlint recipe is "
                       + ("missing beside its oxlint row" if has_oxlint
                          else "present without an oxlint row"))
        has_bun = bool(set(rows0) & _VR_OPT84_BUN_ROWS)
        if (" ".join(_VR_OPT84_PRERELEASE_RAIL.split()) in flat) != has_bun:
            bad.append(f"{fid}: card's pre-release Bun rail is "
                       + ("missing beside its Bun row" if has_bun
                          else "present without a Bun row"))
        if (" ".join(_VR_OPT84_TEST_FAILURE_CLASSES.split()) in flat) != has_test:
            bad.append(f"{fid}: card's side-by-side failure classes are "
                       + ("missing beside its test runner row" if has_test
                          else "present without a test runner row"))
        if has_test and not all(clause in flat for clause in (
                "Bun changes the runtime under test",
                "file counts, test counts, skips and failures",
                "Keep incompatible files on the old runner",
                "reset state after every file", "randomize file order")):
            bad.append(f"{fid}: test runner swap card is missing coverage or state guardrails")
        card_lines = [" ".join(ln.split()) for ln in body.splitlines()]
        volume = _as_dict(doc.get("per_workflow_monthly_volume"))
        workflow = str(f.get("workflow_file") or "")
        runs = volume.get(workflow)
        if ts.get("workflow_runs_30d") != runs:
            bad.append(f"{fid}: runner-minute ceiling uses a different 30-day workflow count")
        if type(runs) is int and runs > 0:
            upper = round(d * runs / 60, 1)
            if f.get("runner_min_saving_ceiling") != upper or f.get("runner_min_unsized_reason"):
                bad.append(f"{fid}: runner-minute ceiling must be the step median × "
                           f"the 30-day workflow count ({upper:.1f} min/mo), uncredited")
            effect = (f"at most {upper:.1f} min/mo (step median × {runs} workflow runs "
                      "in 30 days; assuming one step per run; uncredited ceiling)")
        else:
            reason = ("the observed 30-day workflow run count is zero" if runs == 0
                      else "the 30-day workflow run count is unavailable")
            if (f.get("runner_min_unsized_reason") != reason
                    or f.get("runner_min_saving_ceiling") is not None):
                bad.append(f"{fid}: runner-minute saving is unsized and needs the volume reason")
            effect = f"unsized ({reason})"
        minute_line = f"- **Runner minutes:** runner-minute saving: {effect}."
        if card_lines.count(minute_line) != 1:
            bad.append(f"{fid}: card must state its runner-minute effect exactly once")
        for t in tools:
            row = str(t.get("row") or "")
            if row in _VR_OPT84_PYTHON_ROWS:
                src, target, docs = _VR_OPT84_PYTHON_ROWS[row]
                lead = f"- **{src} → {target}:**"
                line = next((line for line in card_lines if line.startswith(lead)), "")
                if t.get("fit") == "recipe-only":
                    detail = f"{target} is lockfile migration guidance. docs: {docs}"
                else:
                    fit = " ".join(_vr_opt84_fit_words(t).split())
                    detail = f"{target} is a benchmark candidate. fit: {fit}. docs: {docs}"
                if detail not in line or any(
                        _flatten_cell(str(note)) not in flat
                        for note in _as_list(t.get("python_notes"))):
                    bad.append(f"{fid}: card changes {row}'s benchmark, fit or Python notes")
                continue
            src = _VR_OPT84_SOURCE_NAME.get(row)
            tgt = _VR_OPT84_TARGET_NAME.get(row)
            if src and tgt:
                lead = f"- **{src} → {tgt}:**"
                tline = next((ln for ln in card_lines if ln.startswith(lead)), None)
                if tline is None:
                    bad.append(f"{fid}: card has no row for {row!r}")
                else:
                    replacement = ("is a benchmark candidate with Vue-compatible tooling"
                                   if row == "tsc" and re.search(
                                       r"(?:^|[\s/])vue-tsc\b", str(t.get("leaf_command") or ""))
                                   else _VR_OPT84_REPLACEMENT)
                    if row == "test":
                        replacement = _VR_OPT84_TEST_REPLACEMENT
                    suffix = "" if row in _VR_OPT84_UNRANGED_ROWS else " (published range"
                    if f"{tgt} {replacement}{suffix}" not in tline:
                        bad.append(f"{fid}: card's {row!r} row does not name {tgt} "
                                   f"{replacement!r}")
                    want_fit = " ".join(_vr_opt84_fit_words(t).split())
                    if f"; fit: {want_fit}; docs: " not in tline:
                        bad.append(f"{fid}: card's {row!r} fit does not read "
                                   f"{want_fit!r}, the stamped fit")
                    if row == "tsc":
                        has_alias = " ".join(_VR_OPT84_TS6_ALIAS.split()) in tline
                        if has_alias != bool(t.get("typescript6_alias_needed")):
                            bad.append(
                                f"{fid}: card's tsc row's TypeScript 6 alias sentence "
                                f"is {'present' if has_alias else 'absent'}, but "
                                "typescript6_alias_needed is "
                                f"{t.get('typescript6_alias_needed')!r}")
            url = _VR_OPT84_DOCS_URLS.get(row)
            if url and f"docs: {url}" not in flat:
                bad.append(f"{fid}: card is missing the docs link for {row!r}")
            mig = _VR_OPT84_MIGRATION_DOCS_URLS.get(row)
            if mig and f"migration guide: {mig}" not in flat:
                bad.append(f"{fid}: card is missing the migration guide for {row!r}")
            rng = _VR_OPT84_PUBLISHED_RANGE.get(row)
            if rng and (rng if row in _VR_OPT84_UNRANGED_ROWS
                        else f"published range {rng}") not in flat:
                bad.append(f"{fid}: card is missing the published range for {row!r}")
        literal = {step, job, str(ts.get("yaml_job") or ""), wfb,
                   str(ts.get("command") or ""), str(f.get("title") or "")}
        literal |= {str(x) for x in _as_list(ts.get("resolved_leaves"))}
        for t in tools:
            literal |= {str(t.get("leaf_command") or ""), str(t.get("docs_url") or ""),
                        str(t.get("migration_docs_url") or "")}
            literal |= {str(x) for x in _as_list(t.get("benchmark_commands"))}
            literal |= {str(x) for x in _as_list(t.get("fit_reasons"))}
        literal |= {_flatten_cell(x) for x in list(literal)}
        unquoted = flat.replace(minute_line, "", 1)
        for nm in sorted((" ".join(x.split()) for x in literal if x.strip()),
                         key=len, reverse=True):
            unquoted = unquoted.replace(nm, " ")
        allowed = {f"{d:.0f}", f"{job_p50:.0f}"}
        dur = (r"(?<![\w.])(\d+(?:\.\d+)?)\s?"
               r"(s|secs?|seconds?|m|mins?|minutes?|h|hrs?|hours?)\b")
        others = sorted({m for m, unit in re.findall(dur, unquoted, re.I)
                         if unit.lower() not in ("s", "sec", "secs", "second", "seconds")
                         or f"{float(m):.0f}" not in allowed})
        if others:
            bad.append(f"{fid}: card carries duration(s) {others} other than the "
                       f"step's {d:.0f}s and the job's {job_p50:.0f}s")
        if re.search(r"\bsaves?\b|\*\*Saving:\*\*|min/mo|runner-minute",
                     flat.replace(minute_line, "", 1), re.I):
            bad.append(f"{fid}: card claims a saving")
        want_pct = f"{(share or 0.0) * 100:.0f}%"
        pct = [p.replace(" ", "") for p in
               re.findall(r"(?<![\w.])\d+(?:\.\d+)?\s?%", unquoted)]
        extra = sorted(set(pct) - {want_pct}) + (
            [want_pct] * (pct.count(want_pct) - 1) if pct.count(want_pct) > 1 else [])
        if extra:
            bad.append(f"{fid}: card carries a percentage {extra} other than the "
                       f"step's {want_pct} share, a saving nobody measured")
    orphans = sorted(set(cards) - ids)
    if orphans:
        bad.append(f"OPT84 card(s) with no OPT84 finding: {orphans}")
    return Check(name, not bad, "; ".join(bad) if bad
                 else f"{len(found)} OPT84 finding(s), {len(cards)} card(s) checked")


def check_opt124_release_build_targets_uncredited(report: str,
                                                  findings_path: Path | None) -> Check:
    name = "adjacent per-target build findings are uncredited and state why"
    data, err = _load_findings_doc(findings_path)
    if err:
        return Check(name, True, err, skipped=True)
    found = [f for f in _as_list(_as_dict(data).get("findings"))
             if isinstance(f, dict) and str(f.get("pattern") or "") == "OPT124"]
    if not found:
        return Check(name, True, "no adjacent per-target build findings")
    bad: list[str] = []
    for f in found:
        fid = str(f.get("id") or "?")
        wc = _num(f.get("wall_clock_p50_s"))
        if wc is not None and wc > 0:
            bad.append(f"{fid}: OPT124 carries wall_clock_p50_s {wc}")
        if f.get("runner_min_saving") is not None:
            bad.append(f"{fid}: OPT124 carries runner_min_saving "
                       f"{f.get('runner_min_saving')!r}")
        if f.get("sizing_basis") != "uncredited":
            bad.append(f"{fid}: OPT124 sizing_basis {f.get('sizing_basis')!r}, "
                       "not 'uncredited'")
        if not str(f.get("runner_min_unsized_reason") or "").strip():
            bad.append(f"{fid}: OPT124 has no runner_min_unsized_reason")
    if bad:
        return Check(name, False, "; ".join(bad))
    return Check(name, True, f"{len(found)} OPT124 finding(s) credit nothing")


def check_opt82_type_aware_lint_uncredited(report: str,
                                           findings_path: Path | None) -> Check:
    name = "type-aware lint findings are uncredited, name their rules and carry the ledger"
    data, err = _load_findings_doc(findings_path)
    if err:
        return Check(name, True, err, skipped=True)
    found = [f for f in _as_list(_as_dict(data).get("findings"))
             if isinstance(f, dict) and str(f.get("pattern") or "") == "OPT82"]
    cards = _VR_OPT82_CARD_RE.findall(report)
    if not found:
        if cards:
            return Check(name, False, "the report renders an OPT82 card, but the run "
                         "recorded no OPT82 finding")
        return Check(name, True, "no type-aware lint findings")
    bad: list[str] = []
    block = _as_dict(_as_dict(data).get("type_aware_lint"))
    for f in found:
        fid = str(f.get("id") or "?")
        if block.get("error"):
            bad.append(f"{fid}: OPT82 finding stamped from an ESLint read that failed "
                       f"({block.get('error')})")
        if block.get("truncated") is True:
            wd = str(_as_dict(f.get("type_aware_lint")).get("working_directory") or "")
            dirs = [str(_as_dict(c).get("dir") or "") for c in _as_list(block.get("configs"))]
            dirs += [u.rsplit("/", 1)[0] if "/" in u else ""
                     for u in _as_list(block.get("unreadable")) if isinstance(u, str)]
            seen = (any(d == "" for d in dirs) if wd == "" else
                    any(d == wd or d.startswith(wd + "/") for d in dirs))
            if not seen:
                bad.append(f"{fid}: OPT82 finding stamped from a truncated config walk "
                           f"that never reached its lint directory {wd or '.'!r}")
        wc = _num(f.get("wall_clock_p50_s"))
        if wc is not None and wc > 0:
            bad.append(f"{fid}: OPT82 carries wall_clock_p50_s {wc} - it is uncredited "
                       "by design and must carry no saving")
        if f.get("runner_min_saving"):
            bad.append(f"{fid}: OPT82 carries runner_min_saving "
                       f"{f.get('runner_min_saving')!r} - it is uncredited by design")
        tal = _as_dict(f.get("type_aware_lint"))
        if tal.get("kind") != "opt82_type_aware_lint":
            bad.append(f"{fid}: missing its opt82_type_aware_lint evidence block")
        rules = [r for r in _as_list(tal.get("rules"))
                 if str(_as_dict(r).get("rule") or "").strip()]
        if not rules:
            bad.append(f"{fid}: OPT82 names no type-aware rule - 'type-aware is on' "
                       "without a named rule is a shape claim, not a finding")
        wfb = Path(str(f.get("workflow_file") or "")).name
        jobs = _as_list(f.get("affected_jobs")) or ([f.get("job")] if f.get("job") else [])
        fkeys = {(wfb, _matrix_base(_cmp_name(str(j)))) for j in jobs}
        own = [c for c in cards if fkeys & _opt82_card_where_keys(c)]
        if not own:
            bad.append(f"{fid}: OPT82 finding on `{wfb}` "
                       f"({', '.join(str(j) for j in jobs)}) has no card of its own - "
                       "its rules, benchmark and ledger never reach the reader")
        else:
            body = _strip_render_artifacts(own[0])
            missing = [str(_as_dict(r).get("rule")).strip() for r in rules
                       if f"- {str(_as_dict(r).get('rule')).strip()}" not in body]
            if missing:
                bad.append(f"{fid}: its OPT82 card does not list rule(s) "
                           + ", ".join(missing))
        lint = str(tal.get("lint_step") or "").strip().casefold()
        doms = set()
        for p in _as_list(_as_dict(_as_dict(data).get("pr_critical_path")).get("poles")):
            p = _as_dict(p)
            if not lint or str(p.get("dominant_step") or "").strip().casefold() != lint:
                continue
            pwfb = Path(str(p.get("workflow_file") or "")).name
            names = [str(p.get(k)) for k in ("check", "job") if p.get(k)]
            if pwfb == wfb and any(_vr_check_is_job(n, str(j))
                                   for n in names for j in jobs):
                doms.add((pwfb, _matrix_base(_cmp_name(str(p.get("check") or "")))))
        if not f.get("advisory") and lint:
            for pwf, pcheck, body in _pole_header_sections(report):
                if (Path(pwf).name, _matrix_base(_cmp_name(pcheck))) not in doms:
                    continue
                plain = _strip_render_artifacts(body)
                if ("NO CATALOG PATTERN MATCHED" in plain
                        or "this is a coverage gap" in plain):
                    bad.append(f"{fid}: long pole `{pcheck}` carries this OPT82 finding "
                               "but renders the coverage gap wording - OPT82 is its "
                               "catalog match")
    for card in cards:
        if _strip_render_artifacts(_VR_OPT82_LEDGER_SENTENCE) not in \
                _strip_render_artifacts(card):
            bad.append("an OPT82 card is missing the ledger requirement sentence")
        m = _VR_OPT82_DISABLE_RULES_RE.search(_vr_opt82_instruction_text(card))
        if m:
            bad.append(f"an OPT82 card says {m.group(0)!r} - the hand-off must never "
                       "disable the type-aware rules or switch them off")
        ms = re.search(r"</strong>\s*·\s*(.*?)\s*·", card)
        if not ms or ms.group(1).strip() != _VR_OPT82_SUMMARY_METRIC:
            bad.append(f"an OPT82 card's summary metric is "
                       f"{(ms.group(1).strip() if ms else '(missing)')!r}, not "
                       f"{_VR_OPT82_SUMMARY_METRIC!r} - it claims no saving")
        for line in _vr_strip_runner_cost_rule(card).splitlines():
            st = line.strip()
            if st.startswith("SIZING:") or st.startswith("(time ") or \
                    st.startswith("(cd "):
                continue
            mc = _VR_OPT82_SAVING_CLAIM_RE.search(line)
            if mc:
                bad.append(f"an OPT82 card claims a saving ({mc.group(0)!r} in "
                           f"{st[:80]!r}) - it is uncredited by design")
                break
    return Check(name, not bad,
                 f"{len(found)} OPT82 finding(s), {len(cards)} card(s) checked"
                 if not bad else "; ".join(bad[:6]))


def check_tier2_measured_basis(report: str, findings_path: Path | None) -> Check:
    name = "Tier-2 R-rows use measured sizing basis"
    early, data = _tier2_skip_or_data(findings_path, name, report)
    if early:
        return early
    ranked = _tier2_ranked(data)
    by_id = {_tier2_id(f, i): f for i, f in enumerate(ranked[:_VR_TIER2_CAP], 1)}
    markers = _tier2_markers(report)
    if not markers:
        return Check(name, True, "no rendered Tier-2 R-rows", skipped=True)
    bad = []
    for idx, f in enumerate(ranked, 1):
        fid = _tier2_id(f, idx)
        if f.get("sizing_basis") != "measured":
            bad.append(f"{fid}: sizing_basis={f.get('sizing_basis')!r}")
        if not str(f.get("measured_signal") or "").strip():
            bad.append(f"{fid}: missing measured_signal")
    for fid, _pat in markers:
        f = by_id.get(fid)
        if not f:
            bad.append(f"{fid}: no eligible finding")
            continue
    return Check(name, not bad, f"{len(ranked)} Tier-2 finding(s) measured with signals "
                 f"({len(markers)} visible R-row(s))" if not bad
                 else "; ".join(bad[:6]))


_VR_PER_POLE_STRUCTURAL = frozenset({"OPT70", "OPT71", "OPT72", "OPT74", "OPT75"})


def _vr_dedupe_findings(data: dict) -> dict:
    seen: set[tuple] = set()
    out: list = []
    for f in _as_list(data.get("findings")):
        if not isinstance(f, dict):
            out.append(f)
            continue
        key = (f.get("source", "ci-speedup"), f.get("pattern", ""),
               f.get("workflow_file", ""), f.get("line", 0),
               (f.get("evidence") or "").strip())
        if key in seen:
            continue
        seen.add(key)
        out.append(f)
    return {**data, "findings": out}


def check_tier2_total_deoverlapped(report: str, findings_path: Path | None,
                                   report_path: Path | None) -> Check:
    name = "Tier-2 section-lead totals match de-overlapped findings"
    early, data = _tier2_skip_or_data(findings_path, name, report)
    if early:
        return early
    data = _vr_dedupe_findings(data)
    ranked = _tier2_ranked(data)
    if not ranked:
        return Check(name, True, "no eligible Tier-2 findings", skipped=True)
    manifest = _load_claims(report_path)
    if not manifest or "runner_minutes" not in _as_list(manifest.get("families_migrated")):
        return Check(name, False, "claims manifest lacks runner_minutes family")
    leads = [c for c in _as_list(manifest.get("claims"))
             if isinstance(c, dict) and c.get("kind") == "tier2_section_lead"]
    if len(leads) != 1:
        return Check(name, False, f"expected exactly one tier2_section_lead claim, got {len(leads)}")
    fields = _as_dict(leads[0].get("fields"))
    raw = round(sum(_num(f.get("runner_min_saving")) or 0.0 for f in ranked), 3)
    naive = round(raw + sum(_num(f.get("runner_min_overlap_s")) or 0.0
                            for f in ranked), 3)
    count = len(ranked)
    problems = []
    if abs((_num(fields.get("raw_min")) or 0.0) - raw) > 0.01:
        problems.append(f"raw_min {fields.get('raw_min')!r} != {raw}")
    if abs((_num(fields.get("naive_min")) or 0.0) - naive) > 0.01:
        problems.append(f"naive_min {fields.get('naive_min')!r} != {naive}")
    if int(fields.get("count") or -1) != count:
        problems.append(f"count {fields.get('count')!r} != {count}")
    rendered = str(leads[0].get("rendered") or "")
    if report.count(rendered) != 1:
        problems.append("section-lead claim is not bound exactly once to the report")
    section = _section(report, "Runner-minute reductions")
    raw_s = _fmt_tier2_saved_min(raw)
    if not section:
        problems.append("Tier-2 section missing from report")
    elif f"{raw_s} credited after de-overlap" not in section:
        problems.append(f"rendered section lead missing raw credited total {raw_s!r}")
    if section and "at published rates (as of" in section:
        problems.append("section lead renders a retired dollar total")
    if section and f"{count} neutral finding" not in section:
        problems.append(f"rendered section lead missing neutral finding count {count}")
    toc_m = re.search(r"\*\*💸 Runner-minute reductions\*\* - ~(.+?) of measured", report)
    if toc_m:
        if toc_m.group(1) != raw_s:
            problems.append(f"Contents total {toc_m.group(1)!r} != re-derived {raw_s!r}")
        toc_rows = re.findall(
            r"^(\d+)\. 🟢 \[.+?\]\(#r-\1\) - ([\d.,]+ min/mo)(?:\s*\(([^)]*)\))?",
            report, re.MULTILINE)
        expected_rows = min(count, 12)
        if len(toc_rows) != expected_rows:
            problems.append(f"Contents enumerates {len(toc_rows)} R-row link(s), "
                            f"expected {expected_rows}")
        if count > 12 and "+%d more" % (count - 12) not in report.replace("… ", ""):
            problems.append(f"Contents lacks the '+{count - 12} more' overflow tail")
        for pos, (num_s, min_s, paren) in enumerate(toc_rows):
            if pos >= len(ranked):
                break
            f = ranked[pos]
            want_min = _fmt_tier2_saved_min(_num(f.get("runner_min_saving")) or 0.0)
            if min_s != want_min:
                problems.append(f"Contents row R{num_s} shows {min_s!r}, "
                                f"re-derived {want_min!r}")
            if paren and "$" in paren:
                problems.append(f"Contents row R{num_s} renders a retired price paren: ({paren})")
    elif "Runner-minute reductions (wall-clock-neutral)" in report \
            and "## 📋 Contents" in report:
        problems.append("Tier-2 section renders but the Contents lacks the "
                        "first-class 💸 entry")

    promoted_ids = {id(f) for f in ranked}
    acct = {"no_source": 0, "cert_deferred": 0, "modeled": 0, "structural": 0, "other": 0}
    unaccountable = []
    for f in _as_list(data.get("findings")):
        if not isinstance(f, dict):
            continue
        pat = str(f.get("pattern") or "")
        if (f.get("advisory") or _vr_opt64_hold_reason(f)
                or str(f.get("tier2_superseded_by") or "").strip()
                or pat in {"OPT43", "OPT97"} or pat in _VR_PER_POLE_STRUCTURAL
                or (_num(f.get("runner_min_saving")) or 0.0) <= 0
                or id(f) in promoted_ids):
            continue
        basis = f.get("sizing_basis")
        cert = f.get("tier2_neutrality")
        if basis == "measured" and isinstance(cert, dict) and cert:
            acct["no_source"] += 1
        elif basis == "measured":
            acct["cert_deferred"] += 1
        elif basis == "modeled":
            acct["modeled"] += 1
        elif pat == "OPT73":
            acct["structural"] += 1
        else:
            acct["other"] += 1
            unaccountable.append(str(f.get("id") or pat))
    field_map = {"no_source": "not_promoted_measured_no_source",
                 "cert_deferred": "not_promoted_measured_cert_deferred",
                 "modeled": "not_promoted_modeled",
                 "structural": "not_promoted_structural",
                 "other": "not_promoted_other"}
    for key, fname in field_map.items():
        got = fields.get(fname)
        if int(got if got is not None else -1) != acct[key]:
            problems.append(f"{fname} {got!r} != re-derived {acct[key]}")
    if unaccountable:
        problems.append(
            f"unaccountable positive-saving finding(s) {unaccountable}: no bucket in "
            "the accounting decision table covers them — extend the table, never drop")
    segs = []
    measured_total = acct["no_source"] + acct["cert_deferred"]
    if measured_total:
        reasons = []
        if acct["no_source"]:
            reasons.append(f"{acct['no_source']} without source rows")
        if acct["cert_deferred"]:
            reasons.append(f"{acct['cert_deferred']} certificate-deferred")
        segs.append(f"{measured_total} measured item(s) ({', '.join(reasons)})")
    if acct["modeled"]:
        segs.append(f"{acct['modeled']} modeled item(s)")
    if acct["structural"]:
        segs.append(f"{acct['structural']} structural shared-step item(s)")
    if acct["other"]:
        segs.append(f"{acct['other']} other item(s)")
    if section and segs:
        tail = "; not promoted: " + " · ".join(segs) + "; see Also noticed"
        if tail not in section:
            problems.append(f"lead tail missing/differs: expected {tail!r}")
        if "unmeasured item(s) remain" in section:
            problems.append("lead still renders the retired 'unmeasured item(s)' counter")
    return Check(name, not problems, f"{count} finding(s), {raw:.3f} min/mo"
                 if not problems else "; ".join(problems))


def check_no_timing_endpoint_citation(report: str, report_path: Path | None) -> Check:
    name = "no claim or prose cites the closing-down /timing endpoints"
    _TIMING_RE = re.compile(r"\b(?:runs|workflows)/[^\s/`]+/timing\b")
    hits = []
    for line in report.splitlines():
        if _TIMING_RE.search(line):
            hits.append(line.strip()[:100])
    manifest_path = report_path.parent / (report_path.name + ".claims.json") \
        if report_path else None
    if manifest_path and manifest_path.exists():
        try:
            raw = manifest_path.read_text(encoding="utf-8")
        except OSError:
            raw = ""
        if _TIMING_RE.search(raw):
            hits.append(f"claims sidecar {manifest_path.name} cites /timing")
    if hits:
        return Check(name, False,
                     "closing-down /timing endpoint cited: " + " | ".join(hits[:3]))
    return Check(name, True, "no /timing citation in report or claims sidecar")


def check_tier2_claims_derivation_basis(report: str, findings_path: Path | None,
                                        report_path: Path | None) -> Check:
    name = "Tier-2 claims carry the jobs-API derivation-basis field"
    manifest = _load_claims(report_path)
    if not manifest:
        return Check(name, True, "no claims manifest (pre-manifest artifact)", skipped=True)
    tier2 = [c for c in _as_list(manifest.get("claims"))
             if isinstance(c, dict) and str(c.get("kind") or "").startswith("tier2_")]
    if not tier2:
        return Check(name, True, "no Tier-2 claims in manifest", skipped=True)
    bad = [f"{c.get('kind')}/{c.get('subject')}" for c in tier2
           if _as_dict(c.get("fields")).get("derivation_basis") != "jobs_api_timestamps"]
    if bad:
        return Check(name, False,
                     f"{len(bad)} Tier-2 claim(s) lack derivation_basis="
                     f"'jobs_api_timestamps': {', '.join(bad[:4])}")
    return Check(name, True, f"{len(tier2)} Tier-2 claim(s) carry the derivation basis")


def check_tier2_headline_matches_stamp(report: str, findings_path: Path | None,
                                       report_path: Path | None) -> Check:
    name = "Tier-2 headline claim names the top stamped finding"
    early, data = _tier2_skip_or_data(findings_path, name, report)
    if early:
        return early
    ranked = _tier2_ranked(data)
    manifest = _load_claims(report_path)
    if not manifest or "runner_minutes" not in _as_list(manifest.get("families_migrated")):
        return Check(name, False, "claims manifest lacks runner_minutes family")
    heads = [c for c in _as_list(manifest.get("claims"))
             if isinstance(c, dict) and c.get("kind") == "tier2_headline"]
    if not ranked:
        fallback = [c for c in heads if c.get("subject") == "unpromoted-modeled"]
        if _tier2_has_modeled_value(data):
            if len(fallback) != 1:
                return Check(name, False,
                             f"expected one modeled fallback tier2_headline claim, got "
                             f"{[c.get('subject') for c in heads]}")
            rendered = str(fallback[0].get("rendered") or "")
            if report.count(rendered) != 1:
                return Check(name, False,
                             "modeled fallback Tier-2 headline claim is not bound exactly once")
            return Check(name, True, "no promoted findings; modeled fallback claim is bound")
        if heads:
            return Check(name, False,
                         f"unexpected Tier-2 headline claim(s) with no promoted or modeled value: "
                         f"{[c.get('subject') for c in heads]}")
        return Check(name, True, "no promoted findings and no modeled fallback claim", skipped=True)
    expected = _tier2_id(ranked[0], 1)
    matching = [c for c in heads if c.get("subject") == expected]
    if len(matching) != 1:
        return Check(name, False,
                     f"expected one tier2_headline claim for top finding {expected}, got "
                     f"{[c.get('subject') for c in heads]}")
    rendered = str(matching[0].get("rendered") or "")
    if report.count(rendered) != 1:
        return Check(name, False, "Tier-2 headline claim is not bound exactly once to the report")
    return Check(name, True, f"Tier-2 headline subject {expected} matches top ranked finding")


def _tier2_source_job_name(value: object) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip())


def _tier2_matrix_base_raw(value: object) -> str | None:
    name = _tier2_source_job_name(value)
    m = re.match(r"^(.*\S)\s*\((?:[^()]|\([^()]*\))*\)\s*$", name)
    return m.group(1).strip() if m and m.group(1).strip() else None


def _tier2_source_rows_matching_jobs(rows: list[dict], jobs: list[str]) -> list[dict]:
    matched: list[dict] = []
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
            if _tier2_matrix_base_raw(_tier2_source_job_name(row.get("job_name"))) == affected
        ]
        for row in candidates:
            ident = id(row)
            if ident not in seen:
                seen.add(ident)
                matched.append(row)
    return matched


def _tier2_source_job_candidates(f: dict) -> list[str]:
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


def _tier2_required_source_filters(f: dict) -> dict[str, str] | None:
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


def _tier2_row_matches_required_filters(row: dict, filters: dict[str, str]) -> bool:
    return all(str(row.get(key) or "").strip() == expected
               for key, expected in filters.items())


def _tier2_spine_source_rows(f: dict, data: dict) -> list[dict]:
    spine = _as_dict(data.get("runner_minute_spine"))
    if spine.get("render_ready") is not True:
        return []
    rows_src = _as_list(spine.get("rows"))
    if not rows_src or not isinstance(spine.get("totals"), dict):
        return []
    wf = str(f.get("workflow_file") or "").strip()
    if not wf:
        return []
    wide_opt64 = str(f.get("pattern") or "") == "OPT64"
    rows = [
        _as_dict(row)
        for row in rows_src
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
        return sorted(rows, key=_runner_spine_visible_sort_key)
    if jobs:
        rows = _tier2_source_rows_matching_jobs(rows, jobs)
    return sorted(rows, key=_runner_spine_visible_sort_key)


def _tier2_opt64_group_cover_ok(f: dict, data: dict) -> bool:
    if str(f.get("pattern") or "") != "OPT64":
        return True
    rows = _tier2_spine_source_rows(f, data)
    if not rows:
        return False
    wf = str(f.get("workflow_file") or "").strip()
    sibs = [g for g in _as_list(data.get("findings"))
            if isinstance(g, dict)
            and str(g.get("pattern") or "") == "OPT64"
            and str(g.get("workflow_file") or "").strip() == wf
            and not g.get("advisory")
            and _vr_opt64_hold_reason(g) is None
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


def _tier2_source_rows_cover_saving(f: dict, rows: list[dict]) -> bool:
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


def _tier2_expected_source_line(f: dict, data: dict) -> str | None:
    rows = _tier2_spine_source_rows(f, data)
    if not rows:
        return None
    raw = sum(_num(row.get("raw_compute_runner_min_per_month")) or 0.0 for row in rows)
    billable = sum(_num(row.get("billable_equiv_min_per_month")) or 0.0 for row in rows)
    plural = "s" if len(rows) != 1 else ""
    wf = str(f.get("workflow_file") or "").strip() or "unknown workflow"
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


def _tier2_rendered_source_lines(body: str) -> list[str]:
    out: list[str] = []
    for line in str(body).splitlines():
        stripped = line.strip()
        if stripped.startswith("- "):
            stripped = stripped[2:]
        if stripped.startswith("**Source block:**"):
            out.append(stripped)
    return out


def _tier2_expected_capacity_line(f: dict, data: dict) -> str | None:
    if data.get("runner_pricing_version") != 1 or _PRICING is None:
        return None
    rows = _tier2_spine_source_rows(f, data)
    if any(not _tier2_source_rows_matching_jobs(rows, [job])
           for job in _as_list(f.get("affected_jobs"))):
        rows = []
    minutes = _num(f.get("runner_min_saving"))
    return _PRICING.runner_capacity_line(
        minutes, _fmt_tier2_saved_min(minutes), rows, data.get("repo_visibility"),
        classify=_vr_opt81_runner_class, rounded=f.get("pattern") == "OPT65",
    )


def check_tier2_savings_rows_backed_by_cost_spine(report: str,
                                                  findings_path: Path | None) -> Check:
    name = "Tier-2 savings rows are backed by runner-minute cost spine"
    early, data = _tier2_skip_or_data(findings_path, name, report)
    if early:
        return early
    ranked = _tier2_ranked(data)
    markers = _tier2_markers(report)
    dupes = _tier2_duplicate_marker_ids(markers)
    if dupes:
        return Check(name, False, f"duplicate Tier-2 marker id(s): {dupes}")
    if markers and not ranked:
        return Check(name, False, "rendered Tier-2 R-rows but no source-backed eligible findings")
    if not markers:
        return Check(name, True, "no rendered Tier-2 R-rows", skipped=True)
    visible = {_tier2_id(f, idx): f for idx, f in enumerate(ranked[:_VR_TIER2_CAP], 1)}
    spine = _as_dict(data.get("runner_minute_spine"))
    bad: list[str] = []
    if spine.get("render_ready") is not True:
        bad.append("rendered Tier-2 savings rows require render-ready runner_minute_spine")
    section_by_id = {fid: body for fid, _pat, body in _tier2_marker_sections(report)}
    if data.get("runner_pricing_version") == 1:
        if _PRICING is None:
            bad.append("runner pricing cannot be re-derived")
        else:
            note = _PRICING.CAPACITY_PRICE_NOTE
            if (report.count(note) != 1
                    or not any(line.startswith("> ") and line.endswith(note)
                               for line in report.splitlines())):
                bad.append("the list-price qualification must appear once")
    for fid, _pat in markers:
        f = visible.get(fid)
        if not f:
            bad.append(f"{fid}: no eligible visible finding")
            continue
        expected = _tier2_expected_source_line(f, data)
        body = section_by_id.get(fid, "")
        source_lines = _tier2_rendered_source_lines(body)
        rows = _tier2_spine_source_rows(f, data)
        expected_capacity = _tier2_expected_capacity_line(f, data)
        if expected_capacity is not None:
            capacity_lines = [line for line in _nonfence_markdown_lines(body)
                              if line.startswith(("- **Runner capacity:**", "- **Rounded minutes:**"))]
            if capacity_lines != [expected_capacity]:
                bad.append(f"{fid}: runner capacity or list-price estimate does not match source rows")
        if expected is None:
            bad.append(
                f"{fid}: no matching render-ready runner_minute_spine rows for "
                f"{str(f.get('workflow_file') or '')!r}")
        elif len(source_lines) != 1:
            bad.append(f"{fid}: expected exactly one Source block line, got {len(source_lines)}")
        elif source_lines[0] != expected:
            bad.append(f"{fid}: rendered source-block line does not match cost spine")
        saving = _num(f.get("runner_min_saving")) or 0.0
        if str(f.get("pattern") or "") == "OPT65":
            source_billable = sum(_num(row.get("billable_equiv_min_per_month")) or 0.0
                                  for row in rows)
            if rows and saving > source_billable + 0.011:
                bad.append(f"{fid}: runner_min_saving {saving:.3f} exceeds matched "
                           f"source billable minutes {source_billable:.3f}")
        else:
            source_raw = sum(_num(row.get("raw_compute_runner_min_per_month")) or 0.0
                             for row in rows)
            if rows and saving > source_raw + 0.011:
                bad.append(f"{fid}: runner_min_saving {saving:.3f} exceeds matched "
                           f"source raw minutes {source_raw:.3f}")
        saving_label = _fmt_tier2_saved_min(saving)
        if saving_label != "-" and saving_label not in body:
            bad.append(f"{fid}: rendered R-row body missing savings label {saving_label!r}")
    return Check(name, not bad, f"{len(markers)} visible R-row source binding(s) re-derived"
                 if not bad else "; ".join(bad[:6]))


_CEILING_FLOOR_NOTE_RE = re.compile(
    r"What a change here can buy \(wall-clock\):\*\*\s*up to\s*\*\*~([0-9hms :]+?)\*\*\s*-\s*"
    r"(?:it gates until it drops to the next concurrent check"
    r"|a concurrent check with no workflow file)")
_CEILING_HEADLINE_RE = re.compile(
    r"biggest single measured win is \*\*~([0-9hms :]+?)\*\* off the slowest fixable check, "
    r"`([^`]+)`")
_CEILING_MATRIX_MARKER = "this job's matrix legs run in parallel"
_CEILING_MIN_GATING_PR = 5
_CEILING_REL_TOL = 0.15
_CEILING_ABS_TOL_S = 30.0


def _parse_clock_to_s(text: str) -> float | None:
    parts = re.findall(r"(\d+)\s*([hms])", text)
    if not parts:
        return None
    return float(sum(int(v) * {"h": 3600, "m": 60, "s": 1}[u] for v, u in parts))


def _fmt_clock(seconds: float) -> str:
    s = int(round(seconds))
    return f"{s}s" if s < 60 else f"{s // 60}m {s % 60:02d}s"


_START_DELAY_OFFSET_RE = re.compile(r"Started \*\*([^*]+)\*\* after the first job began \(median\)")
_START_DELAY_LEVER_RE = re.compile(r"up to \*\*([^*]+)\*\* on the sampled dependency path")
_START_DELAY_HEADLINE_RE = re.compile(
    r"^> \*\*Largest (?:opportunity to benchmark|upstream opportunity):\*\* .* has "
    r"(\d+m \d{2}s|\d+s) of measured headroom on the pole's dependency path", re.M)


def check_start_delay_stages_match_findings(report: str, findings_path: Path | None) -> Check:
    name = "long-pole start-delay stages re-derive from findings.json (#542)"
    offsets = _START_DELAY_OFFSET_RE.findall(report)
    levers = _START_DELAY_LEVER_RE.findall(report)
    headlines = _START_DELAY_HEADLINE_RE.findall(report)
    if not (offsets or levers or headlines):
        return Check(name, True, "no start-delay stage rendered")
    data, err = _load_findings_doc(findings_path)
    if err:
        return Check(name, True, f"{err} - cannot re-derive the start-delay stages",
                     skipped=True)
    by_pole: dict[tuple[str, str], tuple[str | None, set[str]]] = {}
    for pole in _as_list(_as_dict(data.get("pr_critical_path")).get("poles")):
        pole = _as_dict(pole)
        delay = _as_dict(pole.get("start_delay"))
        if not delay:
            continue
        offset = delay.get("median_start_offset_s")
        ceilings = {_fmt_clock(c) for stage in _as_list(delay.get("predecessors"))
                    for lever in _as_list(_as_dict(stage).get("levers"))
                    for c in [_as_dict(lever).get("ceiling_s")]
                    if isinstance(c, (int, float))}
        key = (Path(str(pole.get("workflow_file") or "")).name,
               _cmp_name(str(pole.get("job") or pole.get("check") or "")))
        by_pole[key] = (_fmt_clock(offset) if isinstance(offset, (int, float)) else None,
                        ceilings)
    bad: list[str] = []
    seen_offsets = seen_levers = 0
    first_levers: list[str] | None = None
    for wf, check, body in _pole_header_sections(report):
        rendered_offsets = _START_DELAY_OFFSET_RE.findall(body)
        rendered_levers = _START_DELAY_LEVER_RE.findall(body)
        if first_levers is None:
            first_levers = [v.strip() for v in rendered_levers]
        seen_offsets += len(rendered_offsets)
        seen_levers += len(rendered_levers)
        if not (rendered_offsets or rendered_levers):
            continue
        want = by_pole.get((Path(wf).name, _cmp_name(check)))
        pole = f"`{wf}` ▸ {check}"
        if want is None:
            bad.append(f"{pole} renders start-delay stages but findings carry none")
            continue
        bad += [f"{pole} start offset {v!r} (findings: {want[0]})"
                for v in rendered_offsets if v.strip() != want[0]]
        bad += [f"{pole} upstream ceiling {v!r}"
                for v in rendered_levers if v.strip() not in want[1]]
    if seen_offsets != len(offsets) or seen_levers != len(levers):
        bad.append("start-delay figure(s) rendered outside any long-pole section")
    if headlines:
        largest = max((_parse_clock_to_s(v) or 0 for v in first_levers or []), default=None)
        for v in headlines:
            if largest is None or _parse_clock_to_s(v) != largest:
                bad.append(f"upstream headline {v!r} is not the largest ceiling Long pole 1 "
                           f"renders ({_fmt_clock(largest) if largest is not None else 'none'})")
    if bad:
        return Check(name, False, "rendered start-delay figure(s) do not re-derive from "
                     "findings.json start_delay: " + "; ".join(bad))
    return Check(name, True, f"{len(offsets)} start offset(s), {len(levers)} lever(s), "
                 f"{len(headlines)} headline(s) re-derive")


def _populations_per_pr(cp: dict) -> list[list[tuple[str, float]]]:
    out: list[list[tuple[str, float]]] = []
    for entry in _as_list(cp.get("populations")):
        try:
            _share, cks = entry
            pos = [(str(nm), float(p)) for nm, p in cks if float(p) > 0]
        except (TypeError, ValueError):
            continue
        if pos:
            pos.sort(key=lambda kv: -kv[1])
            out.append(pos)
    return out


def _cooccurrence_floor_s(per_pr: list[list[tuple[str, float]]], pole_name: str,
                          p50_by: dict[str, float]) -> tuple[float | None, str | None, int]:
    pole_cmp = _cmp_name(pole_name)
    gating = [pr for pr in per_pr if _cmp_name(pr[0][0]) == pole_cmp]
    if len(gating) < _CEILING_MIN_GATING_PR:
        return None, None, len(gating)
    co: dict[str, int] = {}
    for pr in gating:
        seen: set[str] = set()
        for name, _p in pr[1:]:
            nm = _cmp_name(name)
            if nm in seen:
                continue
            seen.add(nm)
            co[nm] = co.get(nm, 0) + 1
    floor_s, floor_name = 0.0, None
    majority = len(gating) * 0.5
    for nm, v in p50_by.items():
        count = co.get(nm, 0)
        if count <= majority:               # strict majority of the pole's OWN gating PRs
            continue
        if v > floor_s:
            floor_s, floor_name = v, nm
    return floor_s, floor_name, len(gating)


def _matrix_base(norm_name: str) -> str:
    return re.sub(r"\s*\([^()]*\)\s*$", "", norm_name).strip()


_SPINE_FLOOR_NAME_RE = re.compile(
    r"(?:next concurrent check|no workflow file to speed up here|the next leg|toward the next check"
    r"|slowest concurrent check is"
    r"|Runs concurrently behind)"
    r",?\s*`([^`]+)`")


def _spine_disclosed_names(report: str) -> set[str]:
    names = {_cmp_name(check) for _wf, check, _body in _pole_header_sections(report)}
    for m in _SPINE_FLOOR_NAME_RE.finditer(report):
        names.add(_cmp_name(m.group(1)))
    for ln in report.splitlines():
        if "Also slower on" in ln:        # the minority-check footnote line (backtick-named checks)
            for nm in re.findall(r"`([^`]+)`", ln):
                names.add(_cmp_name(nm))
    names.discard("")
    return names


def check_toc_also_noticed_label_honest(report: str) -> Check:
    name = "TOC 'Also noticed' pointer's on/off-path label matches the appendix"
    m = re.search(r"^\*\*🧹 Also noticed\*\*\s*[-—].*$", report, re.MULTILINE)
    if not m:
        return Check(name, True, "no TOC 'Also noticed' pointer", skipped=True)
    pointer = m.group(0)
    appendix = _section(report, "Also noticed")
    appendix_on_path = _ON_PATH_SENTENCE in appendix
    pointer_blanket_off = "below the critical path" in pointer or "~0 wall-clock" in pointer
    pointer_claims_on = "DO sit on the critical path" in pointer
    if appendix_on_path and pointer_blanket_off:
        return Check(name, False,
                     "the 'Also noticed' appendix contains a finding that sits ON the merge-gating "
                     "critical path, but the TOC pointer labels the whole section off-path / below "
                     "the critical path / ~0 wall-clock — a contradiction: " + pointer.strip())
    if pointer_claims_on and not appendix_on_path:
        return Check(name, False,
                     "the TOC pointer claims one or more 'Also noticed' findings sit ON the critical "
                     "path, but the appendix carries no on-path lever (reverse mislabel): " + pointer.strip())
    if not appendix_on_path:
        return Check(name, True, "appendix carries no on-path lever; pointer doesn't claim one", skipped=True)
    return Check(name, True, "TOC pointer acknowledges the on-path lever in the appendix")


_APPENDIX_WHERE_PAIR_RE = re.compile(r"`([^`]+)`\s*\((.*?)\)(?=\s*,\s*(?:`|\+)|\s*$)")


def _appendix_wf_job_key(wf: str, job: str) -> tuple[str, str]:
    return (Path(_strip_line_suffix(wf)).name, _matrix_base(_cmp_name(job)))


_WALL_CLOCK_LONG_POLE_FLOOR_S = 30.0


def _is_artifact_observation(finding: dict) -> bool:
    if finding.get("advisory"):
        return False
    pattern = finding.get("pattern")
    return ((pattern == "OPT80" and "artifact_download_tail" in finding)
            or (pattern == "OPT110" and finding.get("artifact_duplicate_content") is True))


def _artifact_tail_error(fact: dict) -> str | None:
    attempts = _as_list(fact.get("attempts"))
    rows: list[tuple[float, str, str]] = []
    seen = set()
    for attempt in attempts:
        row = _as_dict(attempt)
        job_id = row.get("job_id")
        url = row.get("job_url")
        seconds = _num(row.get("seconds"))
        conclusion, log_check = row.get("conclusion"), row.get("log_check")
        if (not isinstance(job_id, str) or not re.fullmatch(r"[1-9][0-9]*", job_id)
                or job_id in seen or "job_url" not in row
                or (url is not None and (
                    not isinstance(url, str) or not re.fullmatch(
                        r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/actions/runs/"
                        rf"[1-9][0-9]*/job/{job_id}", url)))
                or seconds is None or seconds < 0
                or conclusion not in ("success", "cancelled", "timed_out")
                or log_check not in (
                    "not_probed", "unavailable", "no_stall_evidence", "confirmed_stall")):
            return "OPT80 carries invalid or duplicate artifact attempt evidence"
        seen.add(job_id)
        rows.append((seconds, conclusion, log_check))
    completed = [seconds for seconds, conclusion, _ in rows if conclusion == "success"]
    if len(completed) < _VR_OPT80_MIN_SAMPLED_OCCURRENCES:
        return "OPT80 lacks enough completed artifact download attempts"
    p50 = _vr_percentile(completed, 50)
    p95 = _vr_percentile([seconds for seconds, _, _ in rows], 95)
    floor = max(p50 * _VR_OPT80_TAIL_P95_MULTIPLE, p50 + _VR_OPT80_TAIL_P95_ABS_S)
    slow = [row for row in rows if row[0] >= floor]
    if p95 < floor or len(slow) < _VR_OPT80_MIN_TAIL_RUNS:
        return "OPT80 artifact attempts do not show a slow tail"
    probes = [row for row in rows if row[2] != "not_probed"]
    if any(row[0] < floor for row in probes) or len(probes) > _VR_OPT80_ARTIFACT_LOG_READ_CAP:
        return "OPT80 artifact log checks exceed the slow-tail probe scope"
    counts = {
        "sampled_runs": len(rows), "slow_runs": len(slow),
        "timed_out_runs": sum(conclusion == "timed_out" for _, conclusion, _ in slow),
        "cancelled_runs": sum(conclusion == "cancelled" for _, conclusion, _ in slow),
        "log_confirmed_stalls": sum(log_check == "confirmed_stall" for _, _, log_check in probes),
    }
    totals = {"p50_s": p50, "p95_s": p95,
              "observed_excess_s": sum(seconds - p50 for seconds, _, _ in slow)}
    for field, expected in counts.items():
        actual = fact.get(field)
        if type(actual) is not int or actual != expected:
            return f"OPT80 artifact {field} disagrees with its attempts"
    for field, expected in totals.items():
        actual = _num(fact.get(field))
        if actual is None or not math.isclose(actual, expected):
            return f"OPT80 artifact {field} disagrees with its attempts"
    return None


def check_pole_not_reframed_as_hygiene(report: str, findings_path: Path | None) -> Check:
    name = "no drilled pole's job is also framed as an 'Also noticed' minor-cleanup finding"
    pole_jobs = {(Path(wf).name, _matrix_base(_cmp_name(check)))
                 for wf, check, _body in _pole_header_sections(report)}
    if not findings_path:
        return Check(name, True, "no findings", skipped=True)
    appendix = _section(report, "Also noticed")
    try:
        findings = _as_list(_as_dict(json.loads(findings_path.read_text(encoding="utf-8"))).get("findings"))
    except (OSError, json.JSONDecodeError):
        return Check(name, True, "findings unreadable", skipped=True)
    artifacts = [f for f in findings if isinstance(f, dict) and _is_artifact_observation(f)]
    artifact_probes = 0
    for finding in artifacts:
        pattern = finding["pattern"]
        if finding.get("wall_clock_p50_s") is not None or finding.get("runner_min_saving") is not None:
            return Check(name, False, f"{pattern} credits an unbenchmarked artifact change")
        if f"<summary><strong>{pattern} - {finding.get('title')}</strong>" not in appendix:
            return Check(name, False, f"{pattern} hides its artifact finding")
        if pattern == "OPT80":
            fact = _as_dict(finding.get("artifact_download_tail"))
            if error := _artifact_tail_error(fact):
                return Check(name, False, error)
            artifact_probes += sum(row["log_check"] != "not_probed" for row in fact["attempts"])
    if artifact_probes > _VR_OPT80_ARTIFACT_LOG_READ_CAP:
        return Check(name, False, "OPT80 artifact log checks exceed the repository probe budget")
    if not _is_static_only(report):
        opt32_block = next((
            block for block in appendix.split("<details>")
            if re.search(r"<summary><strong>OPT32(?:\s|-)", block)
        ), "")
        opt32_findings = [
            finding for finding in findings
            if isinstance(finding, dict) and finding.get("pattern") == "OPT32"
        ]
        for index, finding in enumerate(opt32_findings):
            measurement = finding.get("path_filter_measurement")
            if not isinstance(measurement, dict):
                continue
            sampled_runs = measurement.get("sampled_runs")
            numbered_runs = measurement.get("runs_with_pr_number")
            sampled_prs = measurement.get("sampled_prs")
            if (not isinstance(sampled_runs, int) or isinstance(sampled_runs, bool)
                    or sampled_runs <= 0
                    or not isinstance(numbered_runs, int) or isinstance(numbered_runs, bool)
                    or not 0 <= numbered_runs <= sampled_runs
                    or not isinstance(sampled_prs, int) or isinstance(sampled_prs, bool)
                    or not 0 <= sampled_prs <= numbered_runs):
                return Check(name, False,
                             "an OPT32 measurement has an invalid sampled-run coverage stamp")
            if measurement.get("status") == "unmeasured":
                reason = measurement.get("reason")
                if (reason == "no PR number on sampled runs"
                        and (numbered_runs != 0 or sampled_prs != 0)):
                    return Check(name, False,
                                 "OPT32 says no sampled run had a PR number, but its coverage "
                                 "stamp says otherwise")
            elif sampled_prs <= 0:
                return Check(name, False,
                             "a measured OPT32 finding has no sampled pull requests")
            elif numbered_runs < sampled_runs:
                disclosure = f"Measured on {numbered_runs} of {sampled_runs} sampled runs"
                if (disclosure not in str(finding.get("evidence") or "")
                        or (opt32_block and index < 8 and disclosure not in opt32_block)):
                    return Check(name, False,
                                 "a partially measured OPT32 finding does not disclose its "
                                 "sampled-run coverage")
    has_unmeasured_opt32 = any(
        isinstance(f, dict) and f.get("pattern") == "OPT32"
        and isinstance(f.get("path_filter_measurement"), dict)
        and f["path_filter_measurement"].get("status") == "unmeasured"
        for f in findings)
    has_selection_sized_shards = any(
        _as_dict(f).get("pattern") == "OPT24" and _as_dict(f).get("selection_sized_shards")
        for f in findings)
    has_disposable_postgres = any(
        isinstance(f, dict) and f.get("pattern") == "OPT128"
        and isinstance(f.get("disposable_postgres"), dict) and not f.get("advisory")
        for f in findings)
    if not appendix:
        if has_selection_sized_shards:
            return Check(name, False, "OPT24 hides the selection-sized shard estimate")
        if has_unmeasured_opt32:
            return Check(name, False,
                         "an unmeasured path-filter finding vanished instead of "
                         "appearing in 'Also noticed'")
        if any(_as_dict(f).get("opt17_health_interval") for f in findings):
            return Check(name, False, "OPT17 hides the unbenchmarked health interval")
        if has_disposable_postgres:
            return Check(name, False, "OPT128 hides the unbenchmarked Postgres observation")
        return Check(name, True, "no 'Also noticed' appendix", skipped=True)
    block_keys: dict[str, set[tuple[str, str]]] = {}
    for block in appendix.split("<details>"):
        mp = re.search(r"<summary><strong>(OPT\d+)", block)
        if not mp:
            continue
        mw = re.search(r"^\*\*Where:\*\*\s*(.+)$", block, re.MULTILINE)
        keys = {_appendix_wf_job_key(wf, job)
                for wf, job in (_APPENDIX_WHERE_PAIR_RE.findall(mw.group(1)) if mw else [])}
        block_keys.setdefault(mp.group(1), set()).update(keys)
    missing_unmeasured = [
        str(f.get("pattern") or "") for f in findings
        if isinstance(f, dict) and f.get("pattern") == "OPT32"
        and isinstance(f.get("path_filter_measurement"), dict)
        and f["path_filter_measurement"].get("status") == "unmeasured"
        and "OPT32" not in block_keys
    ]
    if missing_unmeasured:
        return Check(name, False,
                     "an unmeasured path-filter finding vanished instead of appearing "
                     "in 'Also noticed'")
    if not pole_jobs and not (has_selection_sized_shards or has_disposable_postgres) and not any(
            _as_dict(f).get("pattern") == "OPT115" or _as_dict(f).get("opt17_health_interval")
            for f in findings):
        if artifacts:
            return Check(name, True, "artifact observations are visible and uncredited")
        return Check(name, True, "no drilled poles", skipped=True)
    offenders = []
    for f in findings:
        if not isinstance(f, dict) or f.get("advisory"):
            continue
        pat = str(f.get("pattern", ""))
        if pat == "OPT115":
            fact = _as_dict(f.get("parallel_test_file"))
            workers = fact.get("workers")
            step = _num(fact.get("step_s"))
            file_s = _num(fact.get("file_s"))
            total = _num(fact.get("total_file_s"))
            ceiling = _num(f.get("modeled_step_saving_ceiling_s"))
            if (type(workers) is not int or workers <= 1
                    or not step or not file_s or not total or not ceiling
                    or not 0 < file_s <= min(step, total)
                    or ceiling != round(file_s - total / workers, 1)
                    or f.get("sizing_basis") != "modeled"
                    or f.get("runner_min_saving") is not None
                    or f.get("wall_clock_p50_s") is not None):
                return Check(name, False, "OPT115 credits or misstates its modeled step ceiling")
            block = next((part for part in appendix.split("<details>")
                          if "<summary><strong>OPT115 " in part), "")
            expected = (f"**Modeled step:** Modeled runner-second saving: at most "
                        f"{ceiling:.1f}s per matching run, zero added with "
                        f"{workers} unchanged workers.")
            if expected not in block:
                return Check(name, False, "OPT115 omits its modeled step ceiling or worker count")
            continue
        if pat == "OPT128" and isinstance(f.get("disposable_postgres"), dict):
            if f.get("wall_clock_p50_s") is not None or f.get("runner_min_saving") is not None:
                return Check(name, False, "OPT128 credits an unbenchmarked durability change")
            if pat not in block_keys:
                return Check(name, False, "OPT128 hides the unbenchmarked Postgres observation")
            continue
        if pat == "OPT17" and isinstance(f.get("opt17_health_interval"), dict):
            if (f.get("wall_clock_p50_s") is not None
                    or f.get("runner_min_saving") is not None):
                return Check(name, False, "OPT17 credits an unbenchmarked health interval")
            if pat not in block_keys:
                return Check(name, False, "OPT17 hides the unbenchmarked health interval")
            continue
        if pat == "OPT24" and isinstance(f.get("selection_sized_shards"), dict):
            finding = f["selection_sized_shards"]
            rows = finding.get("runs")
            per_shard, cap = finding.get("files_per_shard"), finding.get("cap")
            if (type(per_shard) is not int or per_shard <= 0
                    or type(cap) is not int or cap <= 0 or not isinstance(rows, list)
                    or not rows or f.get("sizing_basis") != "modeled"
                    or f.get("wall_clock_p50_s") is not None or f.get("runner_min_saving") is not None):
                return Check(name, False, "OPT24 credits an unbenchmarked shard plan")
            lost_setup = 0.0
            for row in rows:
                n = _as_dict(row).get("selected_files")
                old = _as_dict(row).get("current_shards")
                new = _as_dict(row).get("proposed_shards")
                setup = _num(_as_dict(row).get("setup_s_per_shard"))
                if (any(type(number) is not int or number <= 0 for number in (n, old, new))
                        or setup is None or setup <= 0 or new != min(cap, math.ceil(n / per_shard))):
                    return Check(name, False, "OPT24 has an invalid selection-sized shard replay")
                lost_setup += (old - new) * setup
            net = round(lost_setup / 60, 1)
            opt24_block = next((part for part in appendix.split("<details>")
                                if "<summary><strong>OPT24 " in part), "")
            if (net <= 0 or finding.get("sample_runner_min_saved") != net
                    or f"estimated net runner-minute saving: {net:.1f} over those {len(rows)} "
                    f"pull requests, using {per_shard} files per shard and a cap of {cap} shards."
                    not in opt24_block):
                return Check(name, False, "OPT24 omits or misstates the net shard setup effect")
            continue
        if _is_artifact_observation(f):
            continue
        if pat == "OPT129" and isinstance(f.get("docker_build_context"), dict):
            if (f.get("wall_clock_p50_s") is not None
                    or f.get("runner_min_saving") is not None):
                return Check(name, False, "OPT129 credits an untimed build-context change")
            continue
        if pat not in block_keys:
            continue   # this pattern isn't rendered in the appendix
        if f.get("non_pr_lane") is True:
            continue
        if pat == "OPT116":
            continue
        if pat in {"OPT13", "OPT82", "OPT106"}:
            continue
        if pat == "OPT32":
            measurement = f.get("path_filter_measurement")
            if isinstance(measurement, dict):
                if measurement.get("status") == "unmeasured":
                    continue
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
                        and isinstance(f.get("runner_min_unrealizable_s"), (int, float))
                        and not isinstance(f.get("runner_min_unrealizable_s"), bool)
                        and float(f["runner_min_unrealizable_s"]) > 0)
                )
                if stamp_ok and modeled_ok and f.get("runner_min_saving") is None:
                    continue
        rm = f.get("runner_min_saving")
        rm = float(rm) if isinstance(rm, (int, float)) else 0.0
        wc = f.get("wall_clock_p50_s")
        wc = float(wc) if isinstance(wc, (int, float)) else 0.0
        credited_wc = (not f.get("off_spine")) and wc >= _WALL_CLOCK_LONG_POLE_FLOOR_S
        if rm > 0 or credited_wc:
            continue   # a real saving on either axis — a legitimate appendix entry, not a contradiction
        jobs = _as_list(f.get("affected_jobs")) or ([f.get("job")] if f.get("job") else [])
        if not jobs:
            continue
        wfb = Path(str(f.get("workflow_file") or "")).name
        fkeys = {(wfb, _matrix_base(_cmp_name(str(j)))) for j in jobs}
        if not (fkeys <= pole_jobs):
            continue   # touches a non-pole job → engine keeps it for that job's disclosure
        shown = fkeys & block_keys[pat]
        if shown:      # the valueless all-pole finding IS rendered (its pole job appears in its block)
            offenders.append(f"{pat} on " + ", ".join(f"`{w}` ({j})" for w, j in sorted(shown)))
    if offenders:
        return Check(name, False,
                     "a job rendered AS a drilled long pole (the headline's biggest lever) is ALSO "
                     "framed in 'Also noticed' as valueless off-path minor cleanup — a "
                     "self-contradiction: " + "; ".join(sorted(set(offenders))))
    return Check(name, True, "no valueless all-pole-job finding framed as off-path cleanup")


def check_test_schema_build(report: str, findings_path: Path | None = None) -> Check:
    name = "test schema-build evidence matches the captured job"
    if not findings_path:
        return Check(name, True, "no findings", skipped=True)
    try:
        data = _as_dict(json.loads(findings_path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError):
        return Check(name, True, "findings unreadable", skipped=True)
    findings = [f for f in _as_list(data.get("findings"))
                if _as_dict(f).get("pattern") == "OPT116"]
    if not findings:
        return Check(name, True, "no test schema-build findings", skipped=True)
    appendix = _section(report, "Also noticed")
    for f in findings:
        fact = _as_dict(f.get("test_schema_build"))
        seconds = _num(fact.get("seconds"))
        migrations = fact.get("migrations")
        workers = fact.get("worker_databases")
        if (not seconds or seconds <= 0 or type(migrations) is not int or migrations < 0
                or type(workers) is not int or workers < 0
                or _num(f.get("modeled_step_saving_ceiling_s")) != seconds
                or f.get("runner_min_saving") is not None
                or f.get("wall_clock_p50_s") is not None):
            return Check(name, False, "OPT116 credits or misstates its schema-build ceiling")
        block = next((part for part in appendix.split("<details>")
                      if "<summary><strong>OPT116 " in part), "")
        evidence = f"{migrations} migration applications observed"
        if workers:
            evidence += f" across {workers} worker databases"
        if f"Measured schema build: {seconds:.1f}s. {evidence}" not in block:
            return Check(name, False, "OPT116 omits its schema-build duration or counts")
        bounds = [fact.get("start_line"), fact.get("end_line")]
        matching_fences = re.findall(
            '\\*\\*Schema-build boundaries \\(captured log\\):\\*\\*\\s+```text\\n(.*?)\\n```',
            block, flags=re.DOTALL)
        if (not all(isinstance(bound, str) and bound.strip() for bound in bounds)
                or not any(all(bound in fence.splitlines() for bound in bounds)
                           for fence in matching_fences)):
            return Check(name, False, "OPT116's quoted boundaries differ from its recorded log evidence")
        bundle = _as_dict(data.get("data_bundle"))
        entries = [entry for entry in _as_list(bundle.get("logs"))
                   if _as_dict(entry).get("job_id") == fact.get("job_id")]
        if len(entries) == 1 and bundle.get("logs_dir") and entries[0].get("file"):
            log_path = Path(str(bundle["logs_dir"])) / Path(str(entries[0]["file"])).name
            if log_path.is_file():
                from hashlib import sha256
                observed = {sha256(line.encode()).hexdigest() for line in
                            log_path.read_text(encoding="utf-8").splitlines()}
                expected = {fact.get("start_line_sha256"), fact.get("end_line_sha256")}
                if len(expected) != 2 or not expected <= observed:
                    return Check(name, False, "OPT116's boundaries are missing from the captured job log")
    return Check(name, True, "schema-build ceilings and log statements agree")


_GATE_FREQ_RE = re.compile(r"`([^`]+\.ya?ml)`\s+gates\s+(\d+)/(\d+)\s+(?:sampled\s+)?PRs")
_GATE_FREQ_CONF_SUFFIX_RE = re.compile(
    r"^\s+\(rough 95% interval (\d+)-(\d+)%; "
    r"(\d{4}-\d{2}-\d{2}) to (\d{4}-\d{2}-\d{2})\)")


_VR_POLE_BASIS_RULE = "finish_last_measured_p95_v1"


def _vr_pole_percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    v = sorted(values)
    k = (len(v) - 1) * pct / 100.0
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def _vr_finish_times(spans: dict[str, float],
                     offsets: "dict[str, float] | None") -> dict[str, float]:
    offs = offsets or {}
    timed = [offs[c] for c, v in spans.items() if c in offs and v > 0]
    base = min(timed, default=0.0)
    return {c: round(v + (offs[c] - base if c in offs and v > 0 else 0.0), 1)
            for c, v in spans.items()}


def _vr_late_reruns(row: dict) -> set[str]:
    spans = row.get("spans_s") or {}
    offs = row.get("offsets_s") or {}
    retried = set(row.get("retried") or {})
    first_ends = [offs[c] + v for c, v in spans.items() if c not in retried and c in offs]
    if not retried or not first_ends:
        return set()
    last_end = max(first_ends)
    return {c for c in retried if c in spans and c in offs and offs[c] >= last_end}


def _vr_pole_basis_winners(rows: list[dict]) -> list[list[str]]:
    late = [_vr_late_reruns(row) for row in rows]
    by_check: dict[str, list[float]] = {}
    for row, drop in zip(rows, late):
        for c, v in (row.get("spans_s") or {}).items():
            if c not in drop:
                by_check.setdefault(c, []).append(float(v))
    p95 = {c: _vr_pole_percentile(vals, 95) for c, vals in by_check.items()}
    out: list[list[str]] = []
    for row, drop in zip(rows, late):
        kept = {c: round(min(float(v), p95[c]), 1)
                for c, v in (row.get("spans_s") or {}).items() if c not in drop}
        if not kept:
            out.append([])
            continue
        fin = _vr_finish_times(kept, row.get("offsets_s"))
        mx = max(fin.values())
        out.append([c for c in kept if fin[c] == mx])
    return out


def _vr_pole_basis(cp: dict) -> "list[dict] | None":
    raw = cp.get("pole_basis")
    if not isinstance(raw, dict) or raw.get("rule") != _VR_POLE_BASIS_RULE:
        return None
    rows = raw.get("per_pr")
    if not isinstance(rows, list):
        return None

    def _num(v: object) -> bool:
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)

    out: list[dict] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        spans = {str(k): float(v) for k, v in _as_dict(row.get("spans_s")).items()
                 if _num(v) and v > 0}
        if not spans:
            continue
        out.append({
            "spans_s": spans,
            "offsets_s": {str(k): float(v) for k, v in _as_dict(row.get("offsets_s")).items()
                          if _num(v) and v >= 0},
            "retried": {str(k): v for k, v in _as_dict(row.get("retried")).items()
                        if isinstance(v, int) and not isinstance(v, bool) and v > 1},
        })
    return out


def _vr_pole_basis_frequencies(rows: list[dict],
                               candidates: "set[str] | None" = None) -> dict[str, int]:
    freq: dict[str, int] = {}
    for winners in _vr_pole_basis_winners(rows):
        for c in winners:
            if candidates is None or c in candidates:
                freq[c] = freq.get(c, 0) + 1
    return freq


def _populations_pole_counts(cp: dict) -> tuple[dict[str, int], int, int]:
    counts: dict[str, int] = {}
    n = dropped = 0
    basis = _vr_pole_basis(cp)
    if basis is not None:
        raw_rows = _as_list(_as_dict(cp.get("pole_basis")).get("per_pr"))
        dropped = sum(1 for r in raw_rows if not isinstance(r, dict))
        for winners in _vr_pole_basis_winners(basis):
            if winners:
                counts[winners[0]] = counts.get(winners[0], 0) + 1
        return counts, len(basis), dropped
    unconfirmed = {
        str(row.get("name") or row.get("check") or "")
        for row in _as_list(cp.get("checks"))
        if isinstance(row, dict) and row.get("required_reachable") is False
    }
    for entry in _as_list(cp.get("populations")):
        try:
            _share, cks = entry
            pos = [(str(nm), float(p)) for nm, p in cks
                   if float(p) > 0 and str(nm) not in unconfirmed]
        except (TypeError, ValueError):
            dropped += 1
            continue
        if not pos:
            continue
        n += 1
        winner = max(pos, key=lambda kv: kv[1])[0]
        counts[winner] = counts.get(winner, 0) + 1
    return counts, n, dropped


def _stamped_pole_counts(cp: dict) -> tuple[dict[str, int], int]:
    rows = [row for row in _as_list(cp.get("checks")) if isinstance(row, dict)]
    total = int(cp.get("check_present_n_pr") or 0)
    if not rows or total <= 0 or any(row.get("pole_n") is None for row in rows):
        return {}, 0
    return {
        str(row.get("name") or row.get("check") or ""): int(row.get("pole_n") or 0)
        for row in rows
    }, total


def check_workflow_gate_frequency_matches(report: str, findings_path: Path | None) -> Check:
    name = "rendered per-workflow gate frequency matches the populations re-derivation"
    if not findings_path or _is_static_only(report):
        return Check(name, True, "no findings / static-only — no gate-frequency claim", skipped=True)
    try:
        data = json.loads(findings_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return Check(name, True, "findings unreadable", skipped=True)
    cp = _as_dict(_as_dict(data).get("pr_critical_path"))
    claims = _GATE_FREQ_RE.findall(report)
    if not claims:
        return Check(name, True, "no rendered '`wf` gates N/M PRs' claim", skipped=True)
    pole_count, npop, dropped = _populations_pole_counts(cp)
    if not npop:
        pole_count, npop = _stamped_pole_counts(cp)
        if not npop:
            return Check(name, False,
                         f"{len(claims)} rendered '`wf` gates N/M PRs' claim(s) but no per-PR "
                         "populations or complete stamped pole counts to re-derive them from — "
                         "per-PR data "
                         + ("present but not readable" if _vr_per_pr_data_present(cp)
                            else "absent, so the claim has no basis"))
    wf_freq: dict[str, int] = {}
    for c in _as_list(cp.get("checks")):
        if not isinstance(c, dict):
            continue
        wf = Path(str(c.get("workflow_file") or "")).name
        if wf.endswith((".yml", ".yaml")):
            wf_freq[wf] = wf_freq.get(wf, 0) + pole_count.get(
                str(c.get("name") or c.get("check") or ""), 0)
    wf_freq = {wf: min(count, npop) for wf, count in wf_freq.items()}
    bad: list[str] = []
    checked = 0
    unjoinable = 0
    for wf_base, n_str, m_str in claims:
        true_n = wf_freq.get(wf_base)
        if true_n is None:
            unjoinable += 1   # the named workflow isn't in checks[] — can't re-derive, surfaced below
            continue
        checked += 1
        n, m = int(n_str), int(m_str)
        if n != true_n or m != npop:
            bad.append(f"`{wf_base}` rendered \"gates {n}/{m}\" but populations give {true_n}/{npop}")
    if bad:
        return Check(name, False,
                     "rendered per-workflow gate frequency disagrees with the populations "
                     "re-derivation (a matrix sibling leg's pole_count was dropped): " + "; ".join(bad))
    notes = []
    if unjoinable:
        notes.append(f"{unjoinable} claim(s) named a workflow absent from checks[]")
    if dropped:
        notes.append(f"{dropped} populations entr(y/ies) unparseable, excluded from M")
    tail = f"; not fully verified: {', '.join(notes)}" if notes else ""
    if checked == 0:
        return Check(name, True, f"no re-derivable gate-frequency claim{tail}", skipped=True)
    return Check(name, True, f"all {checked} gate-frequency claim(s) match populations{tail}")


def check_gate_sample_coverage(report: str, findings_path: Path | None) -> Check:
    name = "PR gate rows disclose their window and per-check sample coverage"
    if not findings_path or _is_static_only(report):
        return Check(name, True, "no findings / static-only", skipped=True)
    try:
        data = json.loads(findings_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return Check(name, True, "findings unreadable", skipped=True)
    cp = _as_dict(_as_dict(data).get("pr_critical_path"))
    coverage = _as_dict(cp.get("gate_sample_coverage"))
    if not coverage:
        return Check(name, True, "no elapsed gate window recorded", skipped=True)

    first_record = _vr_capture_time(cp.get("sample_span_first"))
    last_record = _vr_capture_time(cp.get("sample_span_last"))
    first = first_record[0] if first_record else None
    last = last_record[0] if last_record else None
    elapsed = _num(coverage.get("elapsed_s"))
    cutoff = _num(coverage.get("short_window_days"))
    if (first is None or last is None or elapsed is None or elapsed < 0
            or elapsed != (last - first).total_seconds()):
        return Check(name, False, "recorded elapsed window disagrees with its timestamps")
    if cutoff != _VR_GATE_SHORT_SAMPLE_DAYS:
        return Check(name, False, f"recorded short-window cutoff {cutoff!r} is not the "
                     f"{_VR_GATE_SHORT_SAMPLE_DAYS}-day report default")
    gate_row = next((line for line in report.splitlines()
                     if line.startswith("| **PR gate sample** |")), "")
    seconds = (last - first).total_seconds()
    days = seconds / (24 * 60 * 60)
    span = (f"{days * 24:.1f} hours" if days < 1
            else f"{math.floor(days * 10) / 10:.1f} days")
    warning = "**Short sample window:**"
    unit = "day" if _VR_GATE_SHORT_SAMPLE_DAYS == 1 else "days"
    sentence = (f"{warning} the newest PR runs on the sampled commits were triggered "
                f"within {span} of one another, under {_VR_GATE_SHORT_SAMPLE_DAYS} {unit}. "
                "The gate frequencies describe that window only.")
    if ((days < _VR_GATE_SHORT_SAMPLE_DAYS and sentence not in gate_row)
            or (days >= _VR_GATE_SHORT_SAMPLE_DAYS and warning in gate_row)):
        return Check(name, False, "PR data-basis line has a missing or incorrect window warning")

    total = cp.get("check_present_n_pr")
    minimum = cp.get("gate_min_count_for_ranking")
    if type(total) is not int or total <= 0 or type(minimum) is not int or minimum <= 0:
        return Check(name, True, "window verified; no eligible per-check samples")
    if minimum != _VR_GATE_MIN_COUNT_FOR_RANKING:
        return Check(name, False, f"recorded low-confidence minimum {minimum!r} is not the "
                     f"{_VR_GATE_MIN_COUNT_FOR_RANKING}-commit report default")
    eligible = []
    for row in _as_list(cp.get("checks")):
        if _as_dict(row).get("required_reachable") is False:
            continue
        present, count = row.get("present_on"), row.get("pole_n")
        if type(present) is not int or type(count) is not int:
            continue
        if not 0 <= count <= present <= total:
            return Check(name, False, f"check {row.get('name')!r} has impossible sample "
                         f"counts ({count} last, {present} present, {total} total)")
        eligible.append((row, present, count))
    eligible.sort(key=lambda item: -item[2])
    shown = eligible[:_VR_GATE_COVERAGE_ROWS_CAP]
    expected = []
    for row, present, count in shown:
        label = _flatten_cell(_strip_scope(str(row.get("name") or "")))
        confidence = (f"low confidence: ran on fewer than {minimum} commits"
                      if present < minimum else "")
        expected.append(f"> | `{label}` | {count / total:.0%} ({count}/{total}) "
                        f"| {present}/{total} | {confidence} |")
    lines = report.splitlines()
    header = "> | Check | Finishes last | Sampled PR commits that ran it | Coverage |"
    starts = [i for i, line in enumerate(lines) if line == header]
    if len(starts) > 1 or (starts and not expected):
        return Check(name, False, "per-check coverage table appears where no rows are due "
                     "or more than once")
    actual = []
    if starts:
        for line in lines[starts[0] + 2:]:
            if not line.startswith("> | "):
                break
            actual.append(line)
    if actual != expected:
        missing = [row for row in expected if row not in actual]
        if missing:
            label = missing[0].split("`")[1] if "`" in missing[0] else missing[0]
            return Check(name, False, f"missing or incorrect per-check coverage for {label!r}")
        return Check(name, False, f"per-check coverage table has {len(actual)} rows; "
                     f"the retained sample gives {len(expected)}")
    hidden = len(eligible) - len(shown)
    if hidden:
        noun = "more check" if hidden == 1 else "more checks"
        if f"> _+{hidden} {noun} not shown;" not in report:
            return Check(name, False, f"per-check coverage hides {hidden} row(s) without "
                         "disclosing the count")
    elif re.search(r"^> _\+\d+ more checks? not shown;", report, re.MULTILINE):
        return Check(name, False, "per-check coverage claims hidden rows it does not have")
    return Check(name, True, "window and per-check coverage agree with the retained sample")


def check_gate_frequency_confidence(report: str, findings_path: Path | None) -> Check:
    name = "gate-frequency ordering has enough events, span, and non-overlapping intervals"
    if not findings_path or _is_static_only(report):
        return Check(name, True, "no findings / static-only", skipped=True)
    try:
        data = json.loads(findings_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return Check(name, True, "findings unreadable", skipped=True)
    cp = _as_dict(_as_dict(data).get("pr_critical_path"))
    if "gate_min_count_for_ranking" not in cp:
        return Check(name, True, "legacy findings lack the gate-confidence contract", skipped=True)
    if "gate_interval_z" not in cp:
        return Check(name, True, "legacy findings lack the recorded interval constant", skipped=True)
    claim_matches = list(_GATE_FREQ_RE.finditer(report))
    warning = "pole order is not supported" in report and "unordered set" in report
    if not claim_matches:
        if warning:
            return Check(name, False,
                         "the report withholds a gate-frequency order but renders no frequency rows")
        return Check(name, True, "no ranked gate-frequency claims", skipped=True)

    pole_count, npop, _dropped = _populations_pole_counts(cp)
    if not npop:
        pole_count, npop = _stamped_pole_counts(cp)
    wf_freq: dict[str, int] = {}
    for row in _as_list(cp.get("checks")):
        if not isinstance(row, dict):
            continue
        wf = Path(str(row.get("workflow_file") or "")).name
        if wf.endswith((".yml", ".yaml")):
            check_name = str(row.get("name") or row.get("check") or "")
            wf_freq[wf] = wf_freq.get(wf, 0) + pole_count.get(check_name, 0)
    wf_freq = {wf: min(count, npop) for wf, count in wf_freq.items()}

    def interval(count: int, total: int) -> tuple[float, float]:
        if total <= 0:
            return 0.0, 100.0
        p = count / total
        z = float(cp.get("gate_interval_z") or 0.0)
        if z <= 0:
            return 0.0, 100.0
        den = 1.0 + z * z / total
        centre = (p + z * z / (2.0 * total)) / den
        margin = z / den * math.sqrt(
            p * (1.0 - p) / total + z * z / (4.0 * total * total))
        return 100.0 * (centre - margin), 100.0 * (centre + margin)

    first = str(cp.get("sample_span_first") or "")[:10]
    last = str(cp.get("sample_span_last") or "")[:10]
    rendered_counts: dict[str, int] = {}
    suffix_errors: list[str] = []
    for match in claim_matches:
        wf, n_text, m_text = match.groups()
        suffix = _GATE_FREQ_CONF_SUFFIX_RE.match(report[match.end():])
        if suffix is None:
            suffix_errors.append(f"`{wf}` has no interval/span suffix")
            continue
        lo_text, hi_text, shown_first, shown_last = suffix.groups()
        count = wf_freq.get(wf, int(n_text))
        total = npop or int(m_text)
        expected_lo, expected_hi = interval(count, total)
        if (int(lo_text), int(hi_text)) != (round(expected_lo), round(expected_hi)):
            suffix_errors.append(
                f"`{wf}` renders {lo_text}-{hi_text}% but Wilson is "
                f"{expected_lo:.0f}-{expected_hi:.0f}%")
        if not first or not last or (shown_first, shown_last) != (first, last):
            suffix_errors.append(
                f"`{wf}` renders span {shown_first} to {shown_last}, expected {first} to {last}")
        rendered_counts.setdefault(wf, count)
    if suffix_errors:
        return Check(name, False, "every gate frequency must carry its re-derived rough interval "
                     "and collected sample span: " + "; ".join(suffix_errors))

    toc = report.split("## 📋 Contents", 1)[-1].split("\n## ", 1)[0]
    toc_counts = [wf_freq.get(match.group(1), int(match.group(2)))
                  for match in _GATE_FREQ_RE.finditer(toc)]
    counts = toc_counts or list(rendered_counts.values())
    total = npop or max(int(cp.get("check_present_n_pr") or 0),
                        max(int(match.group(3)) for match in claim_matches), max(counts))
    minimum = int(cp["gate_min_count_for_ranking"])
    days = int(cp.get("sample_distinct_days") or 0)
    ivs = sorted((interval(count, total) for count in counts if count > 0), reverse=True)
    overlap = any(ivs[i][0] <= ivs[i + 1][1] for i in range(len(ivs) - 1))
    unsupported = days <= 1 or any(0 < count < minimum for count in counts) or overlap
    if unsupported and not warning:
        return Check(name, False,
                     f"ranked gate frequencies are unsupported (minimum={minimum}, days={days}, "
                     f"workflow_counts={counts}, overlapping_intervals={overlap}) but the "
                     "report/chat close does not withhold the order")
    return Check(name, True,
                 "each workflow frequency has its re-derived interval and span; unsupported "
                 "order is withheld" if unsupported else
                 "each workflow frequency has its re-derived interval/span and separated estimates")
_POLE_GROUP_ROW_RE = re.compile(
    r"^(\d+)\.\s+\S+\s+\[([^\]]+)\]\(#pole-(\d+)\)\s+-\s+"
    r"((?:P50\s+[^·\n]+?|Slow mode\s+[^·\n]+?\s+\(P50\s+[^)\n]+\)))"
    r"(?:\s+\(the gate\))?\s+·\s+finishes last on\s+(\d+)/(\d+)\s+PRs(.*)$",
    re.MULTILINE)
_VR_POLE_HOLDS_UP_MIN_COUNT = 2
_VR_POLE_LABEL_WIDTH = 33


def _vr_pole_headline_s(row: dict) -> float:
    p50 = _num(row.get("p50_s")) or 0.0
    bimodal = _as_dict(row.get("bimodal"))
    high = _num(bimodal.get("high_p50_s"))
    low = _num(bimodal.get("low_p50_s"))
    if (high is not None and low is not None and high > p50 * 1.15
            and p50 <= (low + high) / 2):
        return high
    return p50


def _vr_pole_row_durations(text: str) -> tuple[float | None, float | None]:
    if text.startswith("P50 "):
        p50 = _parse_clock_to_s(text[4:])
        return p50, p50
    match = re.fullmatch(r"Slow mode\s+(.+?)\s+\(P50\s+(.+?)\)", text)
    if not match:
        return None, None
    return _parse_clock_to_s(match.group(1)), _parse_clock_to_s(match.group(2))


def _aggregation_upstream_gate_counts(data: dict) -> dict[str, int]:
    graph = _as_dict(data.get("workflow_job_graph"))
    cp = _as_dict(data.get("pr_critical_path"))
    checks = [_as_dict(row) for row in _as_list(cp.get("checks"))]
    counts = {
        _cmp_name(str(row.get("name") or row.get("check") or "")):
        int(_num(row.get("pole_n")) or 0)
        for row in checks
    }
    inherited: dict[str, int] = {}
    for raw_pole in _as_list(cp.get("poles")):
        pole = _as_dict(raw_pole)
        if (_num(pole.get("p50_s")) or 0.0) > _VR_AGG_GATE_TRIVIAL_S:
            continue
        workflow = str(pole.get("workflow_file") or "")
        jobs = _as_dict(graph.get(workflow))
        if not jobs:
            continue
        sink_name = str(pole.get("check") or "")
        sink_job = str(pole.get("job") or "")
        if sink_job not in jobs:
            candidates = [
                job_id for job_id, meta in jobs.items()
                if _vr_job_produces_check(
                    str(_as_dict(meta).get("name") or job_id),
                    bool(_as_dict(meta).get("matrix")), sink_name)
            ]
            if len(candidates) != 1:
                continue
            sink_job = candidates[0]
        needs_of = {
            job_id: [str(need) for need in _as_list(_as_dict(meta).get("needs"))]
            for job_id, meta in jobs.items()
        }
        depended_on = {need for needs in needs_of.values() for need in needs}
        if sink_job in depended_on:
            continue
        closure: set[str] = set()
        frontier = list(needs_of.get(sink_job) or [])
        while frontier:
            job_id = frontier.pop()
            if job_id in closure or job_id not in jobs:
                continue
            closure.add(job_id)
            frontier.extend(needs_of.get(job_id) or [])
        if len(closure) < 2 or not {job for job in jobs if job in depended_on} <= closure:
            continue
        if any((_num(_as_dict(step).get("p50_s")) or 0.0) > _VR_AGG_GATE_TRIVIAL_S
               for step in _as_list(pole.get("steps"))):
            continue
        upstreams = [
            row for row in checks
            if str(row.get("workflow_file") or "") == workflow
            and any(_vr_job_produces_check(
                str(_as_dict(jobs.get(job_id)).get("name") or job_id),
                bool(_as_dict(jobs.get(job_id)).get("matrix")),
                str(row.get("name") or row.get("check") or ""))
                    for job_id in closure)
        ]
        if not upstreams:
            continue
        slowest = max(upstreams, key=_vr_pole_headline_s)
        upstream_name = _cmp_name(str(slowest.get("name") or slowest.get("check") or ""))
        sink_count = counts.get(_cmp_name(sink_name), 0)
        for row in checks:
            row_name = str(row.get("name") or row.get("check") or "")
            row_workflow = str(row.get("workflow_file") or "")
            if row_workflow == workflow and _same_matrix(
                    row_name, upstream_name, row_workflow, workflow):
                normalized = _cmp_name(row_name)
                inherited[normalized] = max(inherited.get(normalized, 0), sink_count)
    return inherited


def check_pole_groups_and_bottom_agree(report: str, findings_path: Path | None) -> Check:
    name = "pole groups are duration-ordered and Bottom line agrees with Long pole 1"
    if not findings_path or _is_static_only(report):
        return Check(name, True, "no findings / static-only", skipped=True)
    try:
        data = _as_dict(json.loads(findings_path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError):
        return Check(name, True, "findings unreadable", skipped=True)
    cp = _as_dict(data.get("pr_critical_path"))
    checks = [row for row in _as_list(cp.get("checks")) if isinstance(row, dict)]
    if not checks or any(row.get("pole_n") is None for row in checks):
        return Check(name, True, "legacy findings lack complete pole counts", skipped=True)

    contents = _section(report, "📋 Contents")
    frequent_heading = "Checks that hold up most PRs"
    rare_heading = "Long but rarely the last to finish"
    unconfirmed_heading = "Could not confirm these checks block merging"
    frequent_threshold = re.search(
        r"Checks that hold up most PRs.*?at least\s+(\d+)\s+sampled PRs", contents)
    rare_threshold = re.search(
        r"Long but rarely the last to finish.*?fewer than\s+(\d+)\s+sampled PRs", contents)
    rows = list(_POLE_GROUP_ROW_RE.finditer(contents))
    pole_sections = _pole_header_sections(report)
    if (not frequent_threshold and not rare_threshold) or len(rows) != len(pole_sections):
        return Check(name, False,
                     "every modern pole must appear under one of the two labelled groups with "
                     "its P50 and finishes-last count")

    rendered_thresholds = [
        int(match.group(1)) for match in (frequent_threshold, rare_threshold) if match
    ]
    threshold = rendered_thresholds[0]
    if any(value != _VR_POLE_HOLDS_UP_MIN_COUNT for value in rendered_thresholds):
        return Check(name, False,
                     f"rendered group thresholds {rendered_thresholds} differ from the "
                     f"verifier contract {_VR_POLE_HOLDS_UP_MIN_COUNT}")
    rare_at = contents.find(rare_heading)
    unconfirmed_at = contents.find(unconfirmed_heading)
    failures: list[str] = []
    groups: dict[str, list[float]] = {
        "holds-up": [], "rare-last": [], "unconfirmed": []}
    drill_group_labels = {
        "holds-up": "Checks that hold up most PRs",
        "rare-last": "Long but rarely the last to finish",
        "unconfirmed": "Could not confirm this check blocks merging",
    }
    by_name = {_cmp_name(str(row.get("name") or row.get("check") or "")): row
               for row in checks}
    chain_names = {
        _cmp_name(str(value))
        for value in _as_list(_as_dict(cp.get("chain_summary")).get("modal_chain"))
    }
    inherited_counts = _aggregation_upstream_gate_counts(data)
    _population_counts, population_n, _dropped = _populations_pole_counts(cp)
    expected_denominator = population_n or int(_num(cp.get("check_present_n_pr")) or 0)
    first_name = ""
    first_full_name = ""
    first_p50_s: float | None = None
    first_headline_s: float | None = None
    first_group = ""
    for index, match in enumerate(rows, 1):
        number, label, anchor, duration_text, count_text, total_text, tail = match.groups()
        if int(number) != index or int(anchor) != index:
            failures.append(f"row {index} has numbering {number}/anchor {anchor}")
        if index == 1:
            first_name = label
            first_full_name = pole_sections[0][1]
        count, total = int(count_text), int(total_text)
        group = ("unconfirmed" if unconfirmed_at >= 0 and match.start() > unconfirmed_at
                 else "rare-last" if rare_at >= 0 and match.start() > rare_at
                 else "holds-up")
        drill_body = pole_sections[index - 1][2]
        rendered_drill_groups = re.findall(
            r"^\*\*Frequency group:\*\* (.+)\.$", drill_body, re.MULTILINE)
        expected_drill_group = drill_group_labels[group]
        if rendered_drill_groups != [expected_drill_group]:
            failures.append(
                f"`{label}` drill frequency group {rendered_drill_groups!r} differs from "
                f"Contents group `{expected_drill_group}`")
        headline_seconds, p50_seconds = _vr_pole_row_durations(duration_text)
        if index == 1:
            first_p50_s = p50_seconds
            first_headline_s = headline_seconds
            first_group = group
        if headline_seconds is None or p50_seconds is None:
            failures.append(f"`{label}` has an unreadable duration {duration_text!r}")
        if group == "rare-last" and not (
                "ran on few PRs" in tail
                or "a slower check usually ran alongside" in tail
                or "feeds the terminal `needs:` gate" in tail
                or "runs in the measured `needs:` chain" in tail):
            failures.append(f"`{label}` has no reason in the rare-last group")
        full_label = pole_sections[index - 1][1]
        inherited_upstream = _cmp_name(full_label) in inherited_counts
        claims_terminal_gate = "feeds the terminal `needs:` gate" in tail
        claims_chain = "runs in the measured `needs:` chain" in tail
        if group == "rare-last" and claims_terminal_gate != inherited_upstream:
            failures.append(
                f"`{label}` terminal-needs reason does not match aggregation-gate topology")
        expected_chain_reason = (
            len(chain_names) >= 2
            and _cmp_name(full_label) in chain_names
            and not inherited_upstream)
        if group == "rare-last" and claims_chain != expected_chain_reason:
            failures.append(
                f"`{label}` chain reason does not match the measured modal chain")
        expected_label = (full_label if len(full_label) <= _VR_POLE_LABEL_WIDTH
                          else full_label[:_VR_POLE_LABEL_WIDTH - 1] + "…")
        if label != expected_label:
            failures.append(
                f"Contents label `{label}` does not match drill `{full_label}`")
        stamped = by_name.get(_cmp_name(full_label))
        if stamped is None:
            failures.append(f"`{label}` has no matching stamped check")
            if headline_seconds is not None:
                groups[group].append(headline_seconds)
        else:
            stamped_headline = _vr_pole_headline_s(stamped)
            if headline_seconds is not None:
                groups[group].append(headline_seconds)
            stamped_count = max(
                int(_num(stamped.get("pole_n")) or 0),
                inherited_counts.get(_cmp_name(full_label), 0))
            stamped_p50 = _num(stamped.get("p50_s"))
            expected_group = (
                "unconfirmed" if stamped.get("required_reachable") is False else
                "holds-up" if (count >= threshold or (total > 0 and count == total)) else
                "rare-last")
            if group != expected_group:
                failures.append(
                    f"`{label}` is in {group} with {count} finishes; expected {expected_group}")
            if stamped_count != count:
                failures.append(
                    f"`{label}` renders {count} finishes, stamped {stamped_count}")
            if (p50_seconds is not None and stamped_p50 is not None
                    and abs(p50_seconds - stamped_p50) > 1.0):
                failures.append(
                    f"`{label}` renders P50 {_fmt_clock(p50_seconds)}, "
                    f"stamped {_fmt_clock(stamped_p50)}")
            if (headline_seconds is not None
                    and abs(headline_seconds - stamped_headline) > 1.0):
                failures.append(
                    f"`{label}` renders headline {_fmt_clock(headline_seconds)}, "
                    f"stamped {_fmt_clock(stamped_headline)}")
        if expected_denominator and total != expected_denominator:
            failures.append(f"`{label}` renders denominator {total}, not the sampled population")

    for group, values in groups.items():
        if any(values[i] < values[i + 1] for i in range(len(values) - 1)):
            failures.append(
                f"{group} headline durations are not non-increasing: {values}")
    if groups["holds-up"] and frequent_heading not in contents:
        failures.append("holds-up rows have no labelled group heading")
    if groups["rare-last"] and rare_heading not in contents:
        failures.append("rare-last rows have no labelled group heading")
    if groups["unconfirmed"] and unconfirmed_heading not in contents:
        failures.append("unconfirmed rows have no labelled group heading")

    bottom = next((line for line in report.splitlines()
                   if line.startswith("> **Bottom line.**")), "")
    group_labels = {
        "holds-up": "Checks that hold up most PRs",
        "rare-last": "Long but rarely the last to finish",
    }
    first_duration = (
        f"slow mode **{_fmt_clock(first_headline_s or 0.0)}** "
        f"(P50 **{_fmt_clock(first_p50_s or 0.0)}**)"
        if first_headline_s is not None and first_p50_s is not None
        and abs(first_headline_s - first_p50_s) > 0.5
        else f"P50 **{_fmt_clock(first_p50_s or 0.0)}**")
    expected_open = (
        f"> **Bottom line.** Long pole 1, `{first_name}`, has {first_duration} "
        f"and is the longest check in "
        f"**{group_labels.get(first_group, '')}**."
    )
    if not first_name or not bottom.startswith(expected_open):
        failures.append(f"Bottom line does not open with Long pole 1 `{first_name}`")
    if not first_full_name:
        failures.append("Contents pole 1 has no corresponding drill heading")

    return Check(name, not failures,
                 "; ".join(failures[:8]) if failures else
                 f"{len(rows)} poles grouped and duration-ordered; Bottom line names pole 1")


def check_bimodal_pole_one_states_modes_and_slow_win(
        report: str, findings_path: Path | None) -> Check:
    name = "bimodal Long pole 1 states both modes and its slow-share win"
    if not findings_path or _is_static_only(report):
        return Check(name, True, "no findings / static-only", skipped=True)
    try:
        data = _as_dict(json.loads(findings_path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError):
        return Check(name, True, "findings unreadable", skipped=True)
    cp = _as_dict(data.get("pr_critical_path"))
    pole_sections = _pole_header_sections(report)
    rows = list(_POLE_GROUP_ROW_RE.finditer(_section(report, "📋 Contents")))
    if not pole_sections or not rows:
        return Check(name, True, "no modern Long pole 1", skipped=True)
    pole_name = pole_sections[0][1]
    pole = next((
        _as_dict(row) for row in _as_list(cp.get("checks"))
        if _cmp_name(str(_as_dict(row).get("name") or "")) == _cmp_name(pole_name)
    ), {})
    p50 = _num(pole.get("p50_s")) or 0.0
    bimodal = _as_dict(pole.get("bimodal"))
    low = _num(bimodal.get("low_p50_s"))
    high = _num(bimodal.get("high_p50_s"))
    frac = _num(bimodal.get("slow_frac"))
    slow_min = _num(bimodal.get("slow_min_s"))
    if (low is None or high is None or frac is None or frac <= 0
            or slow_min is None or high <= p50 * 1.15
            or p50 > (low + high) / 2):
        return Check(name, True, "Long pole 1 is not a fast-median bimodal gate", skipped=True)

    slow_ceilings: list[float] = []
    target = _cmp_name(pole_name)
    populations = _as_list(cp.get("populations"))
    completeness = _as_list(cp.get("population_check_runs_complete"))
    completion_aligned = len(completeness) == len(populations) and bool(populations)
    ran_n = 0
    slow_n = 0
    for index, entry in enumerate(populations):
        try:
            _share, raw_checks = entry
            checks = [(str(check_name), float(duration))
                      for check_name, duration in raw_checks if float(duration) > 0]
        except (TypeError, ValueError):
            continue
        own = [duration for check_name, duration in checks
               if _cmp_name(check_name) == target]
        siblings = [duration for check_name, duration in checks
                    if _cmp_name(check_name) != target]
        if not own:
            continue
        ran_n += 1
        if max(own) < slow_min:
            continue
        slow_n += 1
        if siblings:
            slow_ceilings.append(max(max(own) - max(siblings), 0.0))
        elif completion_aligned and completeness[index] is True:
            slow_ceilings.append(max(own))
    if not slow_ceilings or ran_n <= 0:
        return Check(name, False, "bimodal Long pole 1 has no measured slow-share ceiling")
    slow_win = statistics.median(slow_ceilings)
    bottom = next((line for line in report.splitlines()
                   if line.startswith("> **Bottom line.**")), "")
    pole_body = pole_sections[0][2]
    if slow_win <= 0:
        if "slow-mode win is about" in bottom or "slow-mode win is about" in pole_body:
            return Check(name, False,
                         "bimodal Long pole 1 claims a win with a zero measured ceiling")
        return Check(name, True,
                     "bimodal Long pole 1 has no positive measured slow-share win")
    slow_pct = round(slow_n / ran_n * 100)
    all_sampled = ran_n == len(populations)
    lead = (f"{slow_pct}% of sampled PRs wait"
            if all_sampled else
            f"Of sampled PRs where this check ran, {slow_pct}% wait")
    story = (
        f"{lead} about **{_fmt_clock(high)}** on this check; "
        f"the other {100 - slow_pct}% wait about **{_fmt_clock(low)}**. The slow-mode "
        f"win is about **{_fmt_clock(slow_win)}** (median of the "
        "measured per-PR ceilings)."
    )
    failures = []
    if story not in bottom:
        failures.append("Bottom line omits the re-derived two-mode slow-share sentence")
    if story not in pole_body:
        failures.append("Long pole 1 omits the re-derived two-mode slow-share sentence")
    return Check(name, not failures,
                 "; ".join(failures) if failures else
                 "Bottom line and Long pole 1 state both modes and the measured slow-share win")


def check_spine_heavy_check_disclosed(report: str, findings_path: Path | None) -> Check:
    name = "every drilled pole's binding floor is disclosed on the spine (no silent heavy-check drop)"
    if not findings_path or _is_static_only(report):
        return Check(name, True, "no findings / static-only — no spine to check", skipped=True)
    try:
        data = json.loads(findings_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return Check(name, True, "findings unreadable", skipped=True)
    cp = _as_dict(_as_dict(data).get("pr_critical_path"))
    per_pr = _populations_per_pr(cp)
    pole_secs = _pole_header_sections(report)
    if not pole_secs:
        return Check(name, True, "no drilled poles", skipped=True)
    if not per_pr:
        return Check(name, True, "no populations stamped (no bimodal gate): the renderer floors on "
                     "global presence on this run, outside this per-pole co-occurrence check",
                     skipped=True)
    eff_by: dict[str, float] = {}
    wf_by: dict[str, str] = {}
    for c in _as_list(cp.get("checks")):
        if not isinstance(c, dict):
            continue
        nm = _cmp_name(str(c.get("name") or c.get("check") or ""))
        if not nm:
            continue
        p = c.get("p50_s")
        p = float(p) if isinstance(p, (int, float)) else 0.0
        bi = c.get("bimodal")
        hi = bi.get("high_p50_s") if isinstance(bi, dict) else None
        eff_by[nm] = max(p, float(hi) if isinstance(hi, (int, float)) else 0.0)
        wf_by[nm] = Path(str(c.get("workflow_file") or "")).name
    disclosed = _spine_disclosed_names(report)
    missing: list[str] = []
    checked = thin = no_floor = sibling = 0
    for wf, pole, _body in pole_secs:
        floor_s, floor_name, n_gating = _cooccurrence_floor_s(per_pr, pole, eff_by)
        if floor_s is None:
            thin += 1            # gates < _CEILING_MIN_GATING_PR — couldn't re-derive a stable floor
            continue
        if not floor_name or floor_s <= 0:
            no_floor += 1        # nothing heavy co-occurs on a majority — genuinely nothing to disclose
            continue
        same_wf = (not wf_by.get(floor_name)) or Path(wf).name == wf_by.get(floor_name)
        if same_wf and (_matrix_base(floor_name) == _matrix_base(_cmp_name(pole))
                        or _same_matrix(floor_name, _cmp_name(pole))):
            sibling += 1
            continue
        checked += 1
        if floor_name not in disclosed:
            missing.append(f"pole `{pole}`'s binding floor `{floor_name}` "
                           f"(~{_fmt_clock(floor_s)} on a majority of {n_gating} gating PRs)")
    if missing:
        return Check(name, False,
                     "a heavy concurrent check that caps a pole's merge wait is disclosed NOWHERE on "
                     "the spine (not drilled, not named as the floor, not in the 'Also slower' "
                     "footnote — a silent spine drop the report's own footnote promise forbids): "
                     + "; ".join(missing))
    skips = []
    if thin:
        skips.append(f"{thin} thin-sample (<{_CEILING_MIN_GATING_PR} gating PRs)")
    if no_floor:
        skips.append(f"{no_floor} no heavy co-occurring floor")
    if sibling:
        skips.append(f"{sibling} matrix sibling-leg floor")
    tail = f"; not checked: {', '.join(skips)}" if skips else ""
    if checked == 0:
        return Check(name, True, f"no drilled pole has a distinct re-derivable binding floor{tail}",
                     skipped=True)
    return Check(name, True,
                 f"all {checked} drilled-pole binding floor(s) disclosed on the spine{tail}")


def check_pole_ceiling_within_cooccurrence(report: str, findings_path: Path | None) -> Check:
    name = "pole addressable ceiling within the co-occurrence floor"
    if not findings_path or _is_static_only(report):
        return Check(name, True, "no findings / static-only — no spine ceiling to bound", skipped=True)
    try:
        data = json.loads(findings_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return Check(name, True, "findings unreadable", skipped=True)
    cp = _as_dict(_as_dict(data).get("pr_critical_path"))
    per_pr = _populations_per_pr(cp)
    p50_by: dict[str, float] = {}
    for c in _as_list(cp.get("checks")):
        if not isinstance(c, dict):
            continue
        nm = _cmp_name(str(c.get("name") or c.get("check") or ""))
        v = c.get("p50_s")
        if nm and isinstance(v, (int, float)):
            p50_by[nm] = float(v)
    claims: list[tuple[str, str, float]] = []
    mh = _CEILING_HEADLINE_RE.search(report)
    if mh:
        secs = _parse_clock_to_s(mh.group(1))
        if secs is not None:
            claims.append(("headline win", mh.group(2), secs))
    matrix_unbounded = 0   # per-pole matrix-form notes we can't bound here — disclosed, not dropped
    for wf, check, body in _pole_header_sections(report):
        cm = _CEILING_FLOOR_NOTE_RE.search(body)   # the simple-form note (matrix two-number form is skipped)
        if not cm:
            if _CEILING_MATRIX_MARKER in body:
                matrix_unbounded += 1
            continue
        secs = _parse_clock_to_s(cm.group(1))
        if secs is not None:
            claims.append((f"pole `{wf}` ▸ {check}", check, secs))
    if not per_pr:
        if claims:
            labels = ", ".join(lbl for lbl, _p, _s in claims[:3])
            return Check(name, True,
                         f"{len(claims)} rendered addressable-ceiling claim(s) could NOT be "
                         f"bounded — no per-PR populations to re-derive the co-occurrence floor "
                         f"from (short/single-PR sample): {labels}. Coverage gap, not a clean "
                         "pass (the engine clamps chain_win_s to the population floor so the "
                         "ceiling should already be grounded).", skipped=True)
        return Check(name, True, "no rendered addressable ceiling to bound", skipped=True)
    overs: list[str] = []
    checked = 0
    thin = 0          # claims skipped for too-few gating PRs (a "couldn't check", not "clean")
    unjoinable = 0    # claims whose pole label didn't reconcile to a `checks[]` entry
    for label, pole_name, rendered in claims:
        floor_s, floor_name, n_gating = _cooccurrence_floor_s(per_pr, pole_name, p50_by)
        if floor_s is None:
            thin += 1   # pole gates too few PRs — not enough co-occurrence signal, SKIP this claim
            continue
        pole_p50 = p50_by.get(_cmp_name(pole_name))
        if pole_p50 is None:
            unjoinable += 1   # pole isn't in the data layer's checks — nothing to bound against, SKIP
            continue
        checked += 1
        allowed = max(pole_p50 - floor_s, 0.0)
        ceiling = allowed * (1 + _CEILING_REL_TOL) + _CEILING_ABS_TOL_S
        if rendered > ceiling:
            overs.append(
                f"{label}: claims ~{_fmt_clock(rendered)} but a concurrent floor `{floor_name}` "
                f"({_fmt_clock(floor_s)}) on a majority of {n_gating} gating PRs caps the win at "
                f"~{_fmt_clock(allowed)} (pole p50 {_fmt_clock(pole_p50)})")
    if overs:
        return Check(name, False,
                     "rendered addressable ceiling overstates what the co-occurrence floor allows — "
                     "a faster floor was named because a near-universal concurrent check was demoted "
                     "by GLOBAL presence instead of presence on the pole's OWN gating PRs: "
                     + "; ".join(overs))
    skips = []
    if thin:
        skips.append(f"{thin} thin-sample (<{_CEILING_MIN_GATING_PR} gating PRs)")
    if unjoinable:
        skips.append(f"{unjoinable} pole label(s) not in checks[]")
    if matrix_unbounded:
        skips.append(f"{matrix_unbounded} matrix-form note(s) not bounded (known limit)")
    tail = f"; not bounded: {', '.join(skips)}" if skips else ""
    if checked == 0:
        return Check(name, True,
                     f"no bounded ceiling claim{tail or ' (thin samples / no parseable note)'}",
                     skipped=True)
    return Check(name, True,
                 f"all {checked} bounded ceiling(s) within the co-occurrence floor{tail}")


_CONFIG_ERA_DISCLOSED_MARKER = "measures the previous configuration"
_CONFIG_ERA_NARROWED_MARKER = "narrowed to the current configuration"
_CONFIG_ERA_THIN_MARKER = "treat these numbers as provisional"
_RUNNER_LABEL_ERA_MARKER = "runner labels changed within the sample"
_RECOVERABLE_RECONCILE_MARKER = "slow-mode/worst-case figure on the PRs where"
_RECOVERABLE_WAIT_TOL_S = 30.0


def check_recoverable_within_wait(report: str, findings_path: Path | None,
                                  report_path: Path | None = None) -> Check:
    name = "recoverable ceiling above the typical wait carries a worst-case reconciliation"
    if _is_static_only(report):
        return Check(name, True, "static-only — no headline wall or recoverable ceiling to bound",
                     skipped=True)
    wait_s, prov = _vr_headline_merge_dur_s(report, report_path)
    if wait_s is None:
        return Check(name, True, f"no rendered typical-wait figure ({prov}) — no wall to bound a "
                     "ceiling against", skipped=True)
    overs: list[str] = []
    checked = 0
    mh = _CEILING_HEADLINE_RE.search(report)
    if mh:
        secs = _parse_clock_to_s(mh.group(1))
        if secs is not None:
            checked += 1
            if secs > wait_s + _RECOVERABLE_WAIT_TOL_S and _RECOVERABLE_RECONCILE_MARKER not in report:
                overs.append(f"headline win ~{_fmt_clock(secs)} (`{mh.group(2)}`) exceeds the "
                             f"~{_fmt_clock(wait_s)} typical wait with no worst-case reconciliation")
    for wf, check, body in _pole_header_sections(report):
        cm = _CEILING_FLOOR_NOTE_RE.search(body)
        if not cm:
            continue
        secs = _parse_clock_to_s(cm.group(1))
        if secs is None:
            continue
        checked += 1
        if secs > wait_s + _RECOVERABLE_WAIT_TOL_S and _RECOVERABLE_RECONCILE_MARKER not in body:
            overs.append(f"pole `{wf}` ▸ {check}: ceiling ~{_fmt_clock(secs)} exceeds the "
                         f"~{_fmt_clock(wait_s)} typical wait with no worst-case reconciliation")
    if overs:
        return Check(name, False,
                     "a recoverable ceiling above the typical merge wait is rendered without the "
                     "slow-mode/worst-case reconciliation — the reader sees a fix that gives back "
                     "more than a typical PR waits: " + "; ".join(overs))
    if checked == 0:
        return Check(name, True, "no rendered recoverable ceiling to bound", skipped=True)
    return Check(name, True,
                 f"all {checked} rendered recoverable ceiling(s) within the typical wait or reconciled")


def check_config_era_boundary(report: str, findings_path: Path | None,
                              report_path: Path | None = None) -> Check:
    name = "no drilled pole measures a pre-change config era without the era disclosure"
    if not findings_path:
        return Check(name, True, "no findings — no config-era stamp to bind", skipped=True)
    data, err = _load_findings_doc(findings_path)
    if err:
        return Check(name, True, err, skipped=True)
    cp = _as_dict(_as_dict(data).get("pr_critical_path"))
    if "config_eras" not in cp:
        return Check(name, True, "no config_eras stamped (pre-#66 artifact) — nothing to bind",
                     skipped=True)
    eras = [e for e in _as_list(cp.get("config_eras"))
            if isinstance(e, dict) and e.get("workflow_file")]
    if not eras:
        return Check(name, True, "no workflow sample straddled a config change — no era to bind",
                     skipped=True)
    runner_eras = [e for e in eras if e.get("rule") == "runner_label_change"]
    report_lines = report.splitlines()
    for era in runner_eras:
        counts = [x for x in _as_list(era.get("runner_label_counts"))
                  if isinstance(x, dict) and x.get("label")]
        expected = [
            f"`{_strip_scope(str(x.get('label')))}` "
            f"({int(_num(x.get('count')) or 0)} runs)"
            for x in counts
        ]
        wf = _strip_scope(str(era.get("workflow_file") or ""))
        job = _strip_scope(str(era.get("job") or "gate"))
        identity = f"`{wf}` / `{job}` {_RUNNER_LABEL_ERA_MARKER}"
        matching_line = next((line for line in report_lines
                              if identity in line
                              and all(piece in line for piece in expected)), "")
        if len(expected) != 2 or not matching_line:
            return Check(
                name, False,
                "a detected runner-label era is stamped in findings but the report does not "
                "disclose its workflow/job and both observed runner labels with their sample counts")
    eras = [e for e in eras if e.get("rule") != "runner_label_change"]
    if not eras:
        return Check(name, True,
                     f"{len(runner_eras)} runner-label era(s) carry labels and counts")
    pre_wfs = {_cmp_name(str(e.get("workflow_file"))) for e in eras
               if e.get("kept_era") == "pre" and _era_fact_spine_relevant(e)}
    pre_wfs.discard("")
    if not pre_wfs:
        thin = sum(1 for e in eras
                   if e.get("rule") == "post_only_thin" and _era_fact_spine_relevant(e))
        if thin and _CONFIG_ERA_THIN_MARKER not in report:
            return Check(name, False,
                         f"{thin} straddling workflow(s) measure the current config on a THIN "
                         "post-change sample (post_only_thin) but the report omits the provisional "
                         "note — the reader can't tell the numbers are from a couple of post-change "
                         "runs (issue #74)")
        narrowed = sum(1 for e in eras if e.get("rule") == "post_only")
        if narrowed and _CONFIG_ERA_NARROWED_MARKER not in report:
            return Check(name, False,
                         f"{narrowed} straddling workflow(s) were narrowed to the current config "
                         "(post_only) but the report omits the narrowed-window note — the reader "
                         "can't tell earlier runs were excluded (a silently shortened window)")
        return Check(name, True, f"{narrowed} narrowed + {thin} thin straddling workflow(s) measure "
                     "the CURRENT config; their notes are present")
    disclosed = _CONFIG_ERA_DISCLOSED_MARKER in report
    offenders: list[str] = []
    for p in _as_list(cp.get("poles")):
        if not isinstance(p, dict):
            continue
        wf = _cmp_name(str(p.get("workflow_file") or ""))
        if wf and wf in pre_wfs:
            offenders.append(str(p.get("check") or p.get("job") or wf))
    if offenders and not disclosed:
        return Check(name, False,
                     "a drilled pole measures a PRE-change config era (its runs predate the "
                     "workflow's stamped last-change boundary) but the report omits the era "
                     "disclosure — the reader can't tell the numbers reflect the previous "
                     "configuration: poles " + ", ".join(f"`{o}`" for o in offenders[:5]))
    if not disclosed:
        return Check(name, False,
                     "a workflow's sample measures the PRE-change config era (stamped "
                     "kept_era=pre) but the report omits the era disclosure: "
                     + ", ".join(f"`{w}`" for w in sorted(pre_wfs)[:5]))
    return Check(name, True,
                 f"{len(offenders)} pre-era drilled pole(s) + the spine carry the era disclosure"
                 if offenders else "pre-era config measurement carries the era disclosure")


def _era_rendered_check_names(cp: dict) -> set[str]:
    names: set[str] = set()
    for c in _as_list(cp.get("checks")):
        if isinstance(c, dict) and c.get("name"):
            names.add(_cmp_name(str(c.get("name"))))
    for p in _as_list(cp.get("poles")):
        if isinstance(p, dict):
            for k in ("check", "job"):
                if p.get(k):
                    names.add(_cmp_name(str(p.get(k))))
    for pop in _as_list(cp.get("populations")):
        if isinstance(pop, list) and len(pop) == 2 and isinstance(pop[1], list):
            for member in pop[1]:
                if isinstance(member, list) and member and member[0]:
                    names.add(_cmp_name(str(member[0])))
    names.discard("")
    return names


def _era_fact_spine_relevant(e: dict) -> bool:
    sr = e.get("spine_relevant")
    if isinstance(sr, bool):
        return sr
    if "kept_checks" in e or "other_era_checks" in e:
        return bool(_as_list(e.get("kept_checks")) or _as_list(e.get("other_era_checks")))
    return True


def check_era_enumeration_bound(report: str, findings_path: Path | None,
                                report_path: Path | None = None) -> Check:
    name = "check enumeration is bound to the kept config era (no other-config check leaks in)"
    if not findings_path:
        return Check(name, True, "no findings — no config-era stamp to bind", skipped=True)
    data, err = _load_findings_doc(findings_path)
    if err:
        return Check(name, True, err, skipped=True)
    cp = _as_dict(_as_dict(data).get("pr_critical_path"))
    if "config_eras" not in cp:
        return Check(name, True, "no config_eras stamped (pre-#66 artifact) — nothing to bind",
                     skipped=True)
    eras = [e for e in _as_list(cp.get("config_eras"))
            if isinstance(e, dict) and e.get("workflow_file")]
    if not eras:
        return Check(name, True, "no workflow sample straddled a config change — no era to bind",
                     skipped=True)
    stamped = eras
    without_sets = sum(1 for e in stamped
                       if "other_era_checks" not in e and "kept_checks" not in e)
    other_era: set[str] = set()
    for e in stamped:
        for n in _as_list(e.get("other_era_checks")):
            cn = _cmp_name(str(n))
            if cn:
                other_era.add(cn)
    if not other_era:
        if without_sets:
            return Check(name, True,
                         f"{without_sets} config-era fact(s) checked without per-era enumeration "
                         "sets; no stamped other-config check names are available to compare")
        return Check(name, True, "the other configuration adds/removes no checks — every stamped "
                     f"straddle enumerates a single era ({len(stamped)} straddle(s) checked)")
    rendered = _era_rendered_check_names(cp)
    leaks = sorted(rendered & other_era)
    if leaks:
        return Check(name, False,
                     "the report enumerates check(s) that belong to the OTHER configuration (absent "
                     "from the kept era's runs) — a config that never ran is rendered as poles/bars: "
                     + ", ".join(f"`{lk}`" for lk in leaks[:6])
                     + ". The enumeration must be bound to the kept era (issue #69).")
    return Check(name, True,
                 f"no other-era check leaks into the enumeration ({len(other_era)} other-config "
                 f"check(s) named in the era note, none rendered as a pole/bar/population)")


def check_era_disclosure_matches_enumeration(report: str, findings_path: Path | None,
                                             report_path: Path | None = None) -> Check:
    name = "the rendered era disclosure matches the enumerated config (no pre-only caveat over post-era checks)"
    if not findings_path:
        return Check(name, True, "no findings — no config-era stamp to bind", skipped=True)
    data, err = _load_findings_doc(findings_path)
    if err:
        return Check(name, True, err, skipped=True)
    cp = _as_dict(_as_dict(data).get("pr_critical_path"))
    if "config_eras" not in cp:
        return Check(name, True, "no config_eras stamped (pre-#66 artifact) — nothing to bind",
                     skipped=True)
    eras = [e for e in _as_list(cp.get("config_eras"))
            if isinstance(e, dict) and e.get("workflow_file")]
    if not eras:
        return Check(name, True, "no workflow sample straddled a config change — no era to bind",
                     skipped=True)
    stamped = eras
    without_sets = sum(1 for e in stamped
                       if "other_era_checks" not in e and "kept_checks" not in e)
    disclosed_pre = [e for e in stamped if e.get("rule") == "disclosed_pre"]
    hollow = [e for e in disclosed_pre
              if not _as_list(e.get("kept_checks")) and _as_list(e.get("other_era_checks"))]
    if hollow:
        wfs = ", ".join(f"`{_cmp_name(str(e.get('workflow_file')))}`" for e in hollow[:5])
        return Check(name, False,
                     "a disclosed_pre straddle claims to measure the PREVIOUS configuration but its "
                     "kept (pre) era enumerates NO check — every enumerated check belongs to the new "
                     f"config (issue #74; should be post_only_thin): {wfs}")
    marker = _CONFIG_ERA_DISCLOSED_MARKER in report
    if marker and not disclosed_pre:
        rules = sorted({str(e.get("rule")) for e in stamped})
        return Check(name, False,
                     "the report renders the pre-only era disclosure ('measures the previous "
                     "configuration') but no stamped straddle is disclosed_pre — the caveat is "
                     f"rendered over an all-post/narrowed measurement (stamped rules: {rules})")
    if marker:
        other_era: set[str] = set()
        for e in disclosed_pre:
            for n in _as_list(e.get("other_era_checks")):
                cn = _cmp_name(str(n))
                if cn:
                    other_era.add(cn)
        leaks = sorted(_era_rendered_check_names(cp) & other_era)
        if leaks:
            return Check(name, False,
                         "the report renders the pre-only era disclosure yet enumerates check(s) "
                         "absent from the kept PRE era (they belong to the new config): "
                         + ", ".join(f"`{lk}`" for lk in leaks[:6]) + " (issue #74).")
    report_lines = report.splitlines()
    integrity: list[str] = []
    overreach: list[str] = []
    for e in stamped:
        if isinstance(e.get("spine_relevant"), bool) and isinstance(e.get("developer_event"), bool):
            expected = bool(e.get("developer_event")) and bool(
                _as_list(e.get("kept_checks")) or _as_list(e.get("other_era_checks")))
            if bool(e.get("spine_relevant")) != expected:
                integrity.append(_cmp_name(str(e.get("workflow_file"))))
        rule = str(e.get("rule"))
        if rule not in ("disclosed_pre", "post_only_thin") or _era_fact_spine_relevant(e):
            continue
        wf_raw = str(e.get("workflow_file") or "")
        mk = _CONFIG_ERA_DISCLOSED_MARKER if rule == "disclosed_pre" else _CONFIG_ERA_THIN_MARKER
        if wf_raw and any(mk in ln and wf_raw in ln for ln in report_lines):
            overreach.append(_cmp_name(wf_raw))
    if integrity:
        return Check(name, False,
                     "a config-era straddle's `spine_relevant` stamp disagrees with its basis "
                     "(developer_event AND a kept/other spine check) — the stamp is incoherent "
                     "(issue #116): " + ", ".join(f"`{w}`" for w in integrity[:5]))
    if overreach:
        return Check(name, False,
                     "a GLOBAL era caveat is rendered for a straddle that touches NO PR-gating "
                     "spine check (push/cron-only or check-neutral) — it globalizes 'the headline "
                     "reflects the old/thin config' over a spine that workflow never gates "
                     "(issue #116): " + ", ".join(f"`{w}`" for w in overreach[:5]))
    post_claim_facts = {_cmp_name(str(e.get("workflow_file"))): e
                        for e in stamped
                        if e.get("rule") in ("post_only", "post_only_thin") and e.get("boundary")}
    pre_era_poles: list[str] = []
    incoherent: list[str] = []
    for p in _as_list(cp.get("poles")):
        if not isinstance(p, dict):
            continue
        wf = _cmp_name(str(p.get("workflow_file") or ""))
        fact = post_claim_facts.get(wf)
        if not wf or fact is None:
            continue
        boundary = str(fact.get("boundary") or "")
        pole_name = str(p.get("check") or p.get("job") or wf)
        basis = str(p.get("repr_run_era_basis") or "")
        cmap = fact.get("content_era_by_sha")
        cmap = cmap if isinstance(cmap, dict) else {}
        head = str(p.get("repr_run_head_sha") or "")
        stamped_era = str(p.get("repr_run_era") or "")
        if basis == "content" and head and head in cmap:
            authoritative = str(cmap.get(head))          # the fact map — the authoritative era for this head
            if stamped_era and stamped_era != authoritative:
                incoherent.append(pole_name)
            elif authoritative == "pre":
                pre_era_poles.append(pole_name)           # a pre-config pole under a post claim
            continue
        created = str(p.get("repr_run_created_at") or "")
        if boundary and created and created < boundary:
            pre_era_poles.append(pole_name)
    if incoherent:
        return Check(name, False,
                     "a POST-claiming straddle carries a pole whose content-basis era stamp "
                     "(`repr_run_era`) DISAGREES with the fact's `content_era_by_sha` map for the "
                     "same head sha — the two era stamps are incoherent (issue #77): poles "
                     + ", ".join(f"`{o}`" for o in incoherent[:5]))
    if pre_era_poles:
        return Check(name, False,
                     "a POST-claiming era disclosure (post_only/post_only_thin) carries a pole whose "
                     "drilled runs are PRE-era (they predate the workflow's config boundary by content "
                     "or timestamp) — the pole's timing/drill derives from the OLD config while the "
                     "disclosure claims the new one (issue #74 direction (a); the spine must re-drill "
                     "from post-era runs): poles "
                     + ", ".join(f"`{o}`" for o in pre_era_poles[:5]))
    kept_ok = sum(1 for e in disclosed_pre if _as_list(e.get("kept_checks")))
    legacy_note = (f"; {without_sets} fact(s) have no per-era enumeration sets, so set-dependent "
                   "legs had no stamped names to compare" if without_sets else "")
    return Check(name, True,
                 f"disclosure matches enumeration ({len(disclosed_pre)} disclosed_pre straddle(s), "
                 f"{kept_ok} with a real pre-era measurement; no pre-only caveat over post-era checks; "
                 f"no post-claiming pole drilled from a pre-era run{legacy_note})")


def check_era_chain_spine_bound_to_kept_era(report: str, findings_path: Path | None,
                                            report_path: Path | None = None) -> Check:
    name = "the per-PR chain/makespan spine is bound to the kept config era (no dropped-era PR blends in)"
    if not findings_path:
        return Check(name, True, "no findings — no config-era stamp to bind", skipped=True)
    data, err = _load_findings_doc(findings_path)
    if err:
        return Check(name, True, err, skipped=True)
    cp = _as_dict(_as_dict(data).get("pr_critical_path"))
    if "config_eras" not in cp:
        return Check(name, True, "no config_eras stamped (pre-#66 artifact) — nothing to bind",
                     skipped=True)
    eras = [e for e in _as_list(cp.get("config_eras"))
            if isinstance(e, dict) and e.get("workflow_file")]
    if not eras:
        return Check(name, True, "no workflow sample straddled a config change — no spine to bind",
                     skipped=True)
    stamped = eras
    without_sets = sum(1 for e in stamped
                       if "other_era_checks" not in e and "kept_checks" not in e)
    cs = _as_dict(cp.get("chain_summary"))
    chain_facts = [c for c in _as_list(cp.get("chain_facts")) if isinstance(c, dict)]
    sampled = _num(cp.get("sampled_pr_count"))
    cs_n = _num(cs.get("n"))
    if cs_n is not None and sampled is not None and cs_n > sampled:
        return Check(name, False,
                     f"chain_summary.n ({int(cs_n)}) exceeds the kept-side sampled_pr_count "
                     f"({int(sampled)}) — the per-PR chain/makespan spine counts more PRs than the "
                     "era door kept, so dropped-era PRs still feed the makespan (issue #80).")
    disclosed_pre = [e for e in stamped if e.get("rule") == "disclosed_pre"]
    for e in disclosed_pre:
        cmap = e.get("content_era_by_sha")
        cmap = cmap if isinstance(cmap, dict) else {}
        kept = {_cmp_name(str(n)) for n in _as_list(e.get("kept_checks"))}
        if not cmap or not kept:
            continue
        dropped_heads = {sha for sha, era in cmap.items() if str(era) == "post"}
        for cf in chain_facts:
            if str(cf.get("sha") or "") not in dropped_heads:
                continue
            members = {_cmp_name(str(m)) for m in _as_list(cf.get("chain"))}
            leak = sorted(members & kept)
            if leak:
                return Check(name, False,
                             "a disclosed_pre straddle carries a chain fact for a DROPPED (post) head "
                             f"`{cf.get('sha')}` whose chain includes kept (pre) era check(s) "
                             + ", ".join(f"`{lk}`" for lk in leak[:5])
                             + " — post-era timing feeds the pre-claiming makespan (issue #80).")
    makespan = _num(cs.get("makespan_p50_s"))
    if makespan is not None and makespan > 0 and disclosed_pre and sampled and sampled > 0:
        kept_gate = set()
        for e in disclosed_pre:
            for n in _as_list(e.get("kept_checks")):
                kept_gate.add(_cmp_name(str(n)))
        for c in _as_list(cp.get("checks")):
            if not isinstance(c, dict):
                continue
            cn = _cmp_name(str(c.get("name") or ""))
            if cn not in kept_gate:
                continue
            present = _num(c.get("present_on"))
            p50 = _num(c.get("p50_s"))
            if present is not None and p50 is not None and present == sampled and makespan < p50:
                return Check(name, False,
                             f"the makespan p50 ({makespan:g}s) is BELOW the kept (pre) era gate "
                             f"`{c.get('name')}` (p50 {p50:g}s), which ran on every one of the "
                             f"{int(sampled)} kept sampled PR(s) — a makespan below a unanimous gate "
                             "is physically impossible in the kept era; it was measured on faster "
                             "dropped-era PRs (issue #80).")
    n_disp = int(cs_n) if cs_n is not None else 0
    legacy_note = (f"; {without_sets} fact(s) have no per-era enumeration sets, so set-dependent "
                   "legs had no stamped names to compare" if without_sets else "")
    return Check(name, True,
                 f"the per-PR spine is bound to the kept era ({len(disclosed_pre)} disclosed_pre "
                 f"straddle(s); {n_disp} chain fact(s) within the kept-side sample; no dropped-era "
                 f"head feeds a kept-era chain member; no makespan below a unanimous kept gate"
                 f"{legacy_note})")


_RM_BASIS_OK = frozenset({
    "measured_spine_billable",   # derived from / confirmed within the affected jobs' measured billable
    "measured_spine_clamped",    # modeled figure clamped DOWN to the measured billable (#43)
    "not_spine_derivable",       # explicit, reasoned whitelist (measured run-elimination / modeled hygiene)
    "unmeasured_no_spine",       # a spine-bound pattern with no render-ready spine to bind against
})


def check_saving_carries_measured_basis(report: str, findings_path: Path | None) -> Check:
    name = "every credited runner-minute saving carries a measured-basis stamp (sizing door)"
    if not findings_path:
        return Check(name, True, "no findings path", skipped=True)
    data, err = _load_findings_doc(findings_path)
    if err:
        return Check(name, True, err, skipped=True)
    spine = _as_dict(data.get("runner_minute_spine"))
    if _as_list(spine.get("rows")) == [] or spine.get("render_ready") is not True:
        return Check(name, True, "no render-ready runner-minute cost spine — the sizing door does not "
                     "run, so there is no measured basis to require", skipped=True)
    missing: list[str] = []
    unclassified: list[str] = []
    unknown: list[str] = []
    checked = 0
    for f in _as_list(data.get("findings")):
        f = _as_dict(f)
        saving = _num(f.get("runner_min_saving"))
        if saving is None or saving <= 0:
            continue
        checked += 1
        basis = f.get("runner_min_basis")
        pat = str(f.get("pattern", "?"))
        if basis == "UNCLASSIFIED_door_policy":
            unclassified.append(pat)
        elif not basis:
            missing.append(f"{pat}({', '.join(str(j) for j in _as_list(f.get('affected_jobs'))[:2])})")
        elif basis not in _RM_BASIS_OK:
            unknown.append(f"{pat}={basis}")
    if unclassified:
        return Check(name, False,
                     f"pattern(s) {sorted(set(unclassified))} credit a runner-minute saving but have no "
                     "declared sizing-door policy (stamped UNCLASSIFIED_door_policy) — classify them in "
                     "collect_runs._RM_DOOR_OVERRIDES/_SIZING so their saving derives from or is clamped "
                     "to measured compute; an unmeasured sizing path must never ship")
    if missing:
        return Check(name, False,
                     f"{len(missing)} finding(s) credit a runner-minute saving under a render-ready cost "
                     f"spine but carry NO runner_min_basis stamp — they bypassed the sizing door: "
                     f"{', '.join(missing[:4])}")
    if unknown:
        return Check(name, False,
                     f"{len(unknown)} finding(s) carry an unrecognized runner_min_basis "
                     f"(not one of {sorted(_RM_BASIS_OK)}): {', '.join(unknown[:4])}")
    if checked == 0:
        return Check(name, True, "no credited runner-minute savings to bind", skipped=True)
    return Check(name, True, f"{checked} credited saving(s) carry a measured-basis stamp")


_BACKTICK_NAME_RE = re.compile(r"`([^`]+)`")


def check_cluster_lever_ceiling_escapes_sibling(report: str, findings_path: Path | None) -> Check:
    name = "cluster-floor lever's ceiling floors at a NON-sibling check (not its own matrix leg)"
    if not findings_path:
        return Check(name, True, "no findings path", skipped=True)
    data, err = _load_findings_doc(findings_path)
    if err:
        return Check(name, True, err, skipped=True)

    def _base(n: str) -> str:
        return _cmp_name(re.sub(r"\s*\([^()]*\)\s*$", "", str(n or "")).strip())

    offenders: list[str] = []
    unparseable: list[str] = []       # a cap EXISTS but couldn't be bounded (no floor name / missing spans)
    checked = 0
    opt73_seen = 0                    # OPT73 cluster levers present at all (bounded or not)
    for f in _as_list(data.get("findings")):
        f = _as_dict(f)
        if str(f.get("pattern")) != "OPT73":
            continue
        opt73_seen += 1
        sibs = {_base(j) for j in _as_list(f.get("affected_jobs")) if str(j).strip()}
        if not sibs:
            continue
        for d in _as_list(f.get("wall_clock_derivation")):
            d = _as_dict(d)
            if d.get("bound") != "measured-critical-path":
                continue
            floor_names = {_base(m) for m in _BACKTICK_NAME_RE.findall(str(d.get("reason") or ""))}
            from_s, to_s = _num(d.get("from_s")), _num(d.get("to_s"))
            if not floor_names or from_s is None or to_s is None:
                unparseable.append(f"OPT73 `{f.get('workflow_file', '?')}` "
                                   f"(reason={str(d.get('reason') or '')[:60]!r})")
                continue
            checked += 1
            hit = floor_names & sibs
            if hit and to_s < from_s:
                offenders.append(
                    f"OPT73 `{f.get('workflow_file', '?')}`: wall-clock capped from "
                    f"{from_s}s to {to_s}s by sibling leg "
                    f"`{sorted(hit)[0]}` (a matrix leg that descends WITH the fix)")
    if offenders:
        return Check(name, False,
                     "a cluster-floor lever's wall-clock was capped by one of its OWN concurrent matrix "
                     "sibling legs — but the shared-step fix lowers every sibling in lockstep, so the "
                     "ceiling must floor at the slowest NON-sibling check instead (#44): "
                     + "; ".join(offenders[:3]))
    if unparseable and checked == 0:
        return Check(name, True,
                     f"{len(unparseable)} OPT73 cluster-lever cap(s) could NOT be bounded — no floor "
                     f"check name or missing from/to spans in the derivation: "
                     + "; ".join(unparseable[:3]) + ". Coverage gap, not a clean pass.", skipped=True)
    if checked == 0:
        if opt73_seen:
            return Check(name, True,
                         f"{opt73_seen} OPT73 cluster lever(s) present but none carried a bounded "
                         "measured-critical-path cap to check — cannot confirm the ceiling escaped its "
                         "own sibling leg. Coverage gap, not a clean pass.", skipped=True)
        return Check(name, True, "no OPT73 cluster-floor lever in this run", skipped=True)
    if unparseable:
        return Check(name, True,
                     f"{checked} cluster-floor lever cap(s) floor at a non-sibling check, but "
                     f"{len(unparseable)} could NOT be bounded (no floor check name / missing spans): "
                     + "; ".join(unparseable[:3]) + ". Partial coverage, not a clean pass.", skipped=True)
    return Check(name, True, f"{checked} cluster-floor lever cap(s) floor at a non-sibling check")


_HEADLINE_WIN_RE = re.compile(r"\*\*~\s*([0-9hms  ]+?)\*\*")
_BIMODAL_HEADLINE_WIN_RE = re.compile(
    r"slow-mode win is about\s+\*\*([0-9hms  ]+?)\*\*", re.IGNORECASE)
_CLUSTER_HEADLINE_WIN_RE = re.compile(
    r"biggest single measured win is\s+\*\*~\s*([0-9hms  ]+?)\*\*",
    re.IGNORECASE)
_COMMIT_WORK_WIN_RE = re.compile(
    r"biggest credited code finding[^\n]{0,240}?removes\s+\*\*~\s*"
    r"([0-9hms  ]+?)\*\*", re.IGNORECASE)


def _headline_win_s(bottom_line: str) -> float | None:
    match = _COMMIT_WORK_WIN_RE.search(bottom_line)
    if match is None:
        match = _BIMODAL_HEADLINE_WIN_RE.search(bottom_line)
    if match is None:
        match = _HEADLINE_WIN_RE.search(bottom_line)
    return _parse_clock_to_s(match.group(1)) if match else None


def _cluster_headline_win_s(bottom_line: str) -> float | None:
    match = _CLUSTER_HEADLINE_WIN_RE.search(bottom_line)
    if match:
        return _parse_clock_to_s(match.group(1))
    return _headline_win_s(bottom_line)


def _cluster_leads_bottom_line(bl: str, rendered_s: float | None, f: dict, cluster_s: float) -> bool:
    if rendered_s is None:
        return False
    wf = _wf_base(str(f.get("workflow_file") or ""))
    named = bool(wf) and "**OPT73**" in bl and f"`{wf}`" in bl
    return named and rendered_s + 2.0 >= cluster_s


def check_headline_consumes_stamped_cluster_ceiling(report: str, findings_path: Path | None) -> Check:
    name = "Bottom-line headline leads with the stamped cluster-floor ceiling (no burial)"
    if not findings_path:
        return Check(name, True, "no findings path", skipped=True)
    data, err = _load_findings_doc(findings_path)
    if err:
        return Check(name, True, err, skipped=True)
    findings = [_as_dict(f) for f in _as_list(data.get("findings"))]
    opt73 = [f for f in findings if str(f.get("pattern")) == "OPT73"]
    flagged = [f for f in findings if f.get("cluster_floor_lever") is True]
    if not opt73 and not flagged:
        return Check(name, True, "no cluster-floor lever (OPT73) in this run", skipped=True)
    if not flagged:
        return Check(name, True,
                     f"{len(opt73)} OPT73 cluster lever(s) present but NONE carries the persisted "
                     "`cluster_floor_lever` marker — a legacy artifact predating the #49 stamp; the "
                     "burial invariant cannot be verified. Coverage gap, not a clean pass.",
                     skipped=True)
    credited = [(f, _num(f.get("wall_clock_p50_s")) or 0.0) for f in flagged
                if (_num(f.get("wall_clock_p50_s")) or 0.0) > 0.0 and not f.get("off_spine")]
    if not credited:
        return Check(name, True,
                     f"{len(flagged)} stamped cluster lever(s), none credited on-spine developer "
                     "wall-clock (all bill-only/off-path/off-spine) — nothing to headline")
    best_f, best_s = max(credited, key=lambda t: t[1])
    wf = best_f.get("workflow_file", "?")
    bl = next((ln for ln in report.splitlines() if "**Bottom line.**" in ln), "")
    rendered_s = _cluster_headline_win_s(bl)
    if rendered_s is None:
        return Check(name, True,
                     f"a credited cluster-floor lever (OPT73 `{wf}`, ~{_fmt_clock(best_s)}) exists but "
                     "the Bottom line renders no addressable `~<clock>` win (a no-single-win framing) — "
                     "cannot confirm it leads with the stamped ceiling. Coverage gap, not a clean pass.",
                     skipped=True)
    if rendered_s + 2.0 < best_s:
        return Check(name, False,
                     f"the rendered Bottom-line lever (~{_fmt_clock(rendered_s)}) is smaller than the "
                     f"stamped credited cluster ceiling (~{_fmt_clock(best_s)}, OPT73 `{wf}`) — the "
                     "cluster-floor lever is BURIED; the headline must consume the stamped per-finding "
                     "ceiling, not a sibling-capped per-leg headroom (#49)")
    return Check(name, True,
                 f"Bottom line leads with ~{_fmt_clock(rendered_s)} >= the stamped cluster ceiling "
                 f"~{_fmt_clock(best_s)} (OPT73 `{wf}`)")


def check_headline_lever_is_presence_eligible(report: str, findings_path: Path | None) -> Check:
    name = "Bottom-line crowned cluster lever is presence-eligible (no minority-workflow crown)"
    if not findings_path:
        return Check(name, True, "no findings path", skipped=True)
    data, err = _load_findings_doc(findings_path)
    if err:
        return Check(name, True, err, skipped=True)
    findings = [_as_dict(f) for f in _as_list(data.get("findings"))]
    opt73 = [f for f in findings if str(f.get("pattern")) == "OPT73"]
    flagged = [f for f in findings if f.get("cluster_floor_lever") is True]
    if not opt73 and not flagged:
        return Check(name, True, "no cluster-floor lever (OPT73) in this run", skipped=True)
    credited = [(f, _num(f.get("wall_clock_p50_s")) or 0.0) for f in flagged
                if (_num(f.get("wall_clock_p50_s")) or 0.0) > 0.0 and not f.get("off_spine")]
    if not credited:
        return Check(name, True,
                     f"{len(flagged)} stamped cluster lever(s), none credited on-spine developer "
                     "wall-clock (all bill-only/off-path/off-spine) — no crowned lever to "
                     "presence-check (any minority/off-spine cluster is already demoted to "
                     "bill-only). Coverage gap, not a clean pass.",
                     skipped=True)
    best_f, best_s = max(credited, key=lambda t: t[1])
    wf = str(best_f.get("workflow_file", "") or "")
    bl = next((ln for ln in report.splitlines() if "**Bottom line.**" in ln), "")
    rendered_s = _cluster_headline_win_s(bl)
    if not _cluster_leads_bottom_line(bl, rendered_s, best_f, best_s):
        return Check(name, True,
                     f"the credited cluster lever (OPT73 `{wf}`, ~{_fmt_clock(best_s)}) does not lead "
                     "the Bottom line (buried, outranked by a different lever, or no `~<clock>` win) — the "
                     "crown to presence-check is "
                     "not this lever. Coverage gap, not a clean pass.", skipped=True)
    cp = _as_dict(data.get("pr_critical_path"))
    checks = [c for c in _as_list(cp.get("checks")) if isinstance(c, dict)]
    wf_checks = [c for c in checks if str(c.get("workflow_file", "") or "") == wf]
    if not wf_checks or any(c.get("pole_n") is None for c in wf_checks):
        return Check(name, True,
                     f"crowned cluster lever (OPT73 `{wf}`, ~{_fmt_clock(best_s)}) but its workflow's "
                     "checks carry no stamped `pole_n` — the gate frequency cannot be re-derived. "
                     "Coverage gap, not a clean pass.", skipped=True)
    nfloor = int(cp.get("check_present_n_pr") or 0)
    if nfloor < _VR_RARE_PRESENCE_MIN_PR:
        return Check(name, True,
                     f"crowned cluster lever (OPT73 `{wf}`, ~{_fmt_clock(best_s)}) but only "
                     f"{nfloor} sampled PRs (< {_VR_RARE_PRESENCE_MIN_PR}) — the gate fraction is "
                     "noise, so minority-crown can't be judged. Coverage gap, not a clean pass.",
                     skipped=True)
    required = {str(c) for c in _as_list(data.get("required_checks"))}
    if any(str(c.get("name", "")) in required for c in wf_checks):
        return Check(name, True,
                     f"crowned cluster lever (OPT73 `{wf}`) has a REQUIRED check — the workflow gates "
                     "by definition, so its wall-clock crown is honest")
    wf_pole = sum(int(c.get("pole_n") or 0) for c in wf_checks)
    if wf_pole <= nfloor * _VR_RARE_PRESENCE_FRAC:
        return Check(name, False,
                     f"the Bottom line crowns a MINORITY-present cluster lever: OPT73 `{wf}` gates "
                     f"only {wf_pole}/{nfloor} sampled PRs (a typical PR never waits on it) yet its "
                     f"~{_fmt_clock(rendered_s)} crowns the typical-PR headline. A minority-present "
                     "cluster's wall-clock saving must be demoted to bill-only (the honest ceiling is "
                     "pole 1's own win); the crowned lever must be presence-eligible (#56)")
    return Check(name, True,
                 f"crowned cluster lever OPT73 `{wf}` gates {wf_pole}/{nfloor} sampled PRs (majority) "
                 f"— presence-eligible to crown ~{_fmt_clock(rendered_s)}")


def check_headline_cluster_lever_on_spine(report: str, findings_path: Path | None) -> Check:
    name = "Bottom-line crowned cluster lever is on the merge-gating spine (not off-spine)"
    if not findings_path:
        return Check(name, True, "no findings path", skipped=True)
    data, err = _load_findings_doc(findings_path)
    if err:
        return Check(name, True, err, skipped=True)
    findings = [_as_dict(f) for f in _as_list(data.get("findings"))]
    opt73 = [f for f in findings if str(f.get("pattern")) == "OPT73"]
    flagged = [f for f in findings if f.get("cluster_floor_lever") is True]
    if not opt73 and not flagged:
        return Check(name, True, "no cluster-floor lever (OPT73) in this run", skipped=True)
    credited = [(f, _num(f.get("wall_clock_p50_s")) or 0.0) for f in flagged
                if (_num(f.get("wall_clock_p50_s")) or 0.0) > 0.0]
    if not credited:
        return Check(name, True,
                     f"{len(flagged)} stamped cluster lever(s), none credited developer wall-clock "
                     "(all bill-only/off-path) — no crowned lever to spine-check. Coverage gap, not a "
                     "clean pass.", skipped=True)
    best_f, best_s = max(credited, key=lambda t: t[1])
    wf = str(best_f.get("workflow_file", "") or "")
    bl = next((ln for ln in report.splitlines() if "**Bottom line.**" in ln), "")
    rendered_s = _cluster_headline_win_s(bl)
    if not _cluster_leads_bottom_line(bl, rendered_s, best_f, best_s):
        split_check = _verify_per_pr_floor_split(
            name, report, _as_dict(data.get("pr_critical_path")), data)
        if split_check is not None:
            if best_f.get("off_spine") is True:
                return Check(name, False,
                             f"per-PR floor is bounded, but OPT73 `{wf}` is stamped off_spine")
            return split_check
        return Check(name, True,
                     f"the max credited cluster lever (OPT73 `{wf}`, ~{_fmt_clock(best_s)}) does not "
                     "lead the Bottom line (demoted/buried/outranked or no `~<clock>` win) — no "
                     "off-spine crown "
                     "to catch. Coverage gap, not a clean pass.", skipped=True)
    if best_f.get("off_spine") is True:
        return Check(name, False,
                     f"the Bottom line crowns an OFF-SPINE cluster lever: OPT73 `{wf}` "
                     f"(~{_fmt_clock(rendered_s)}) is stamped `off_spine=True` — its jobs were dropped "
                     "from the merge-gating spine (the workflow gates via a DIFFERENT required check), "
                     "so its wall-clock is bill/throughput, not merge-wait. An off-spine cluster must "
                     "never crown the typical-PR headline; workflow-level required-hosting is not the "
                     "cluster's own presence on the gating path (#114, the home-assistant/core shape)")
    return Check(name, True,
                 f"crowned cluster lever OPT73 `{wf}` (~{_fmt_clock(rendered_s)}) is on the gating "
                 "spine (not stamped off_spine)")


_STRUCTURAL_PATTERNS = frozenset({"OPT70", "OPT72", "OPT75"})
def _wf_is_file_backed(wf) -> bool:
    return str(wf or "").strip().lower().endswith((".yml", ".yaml"))


def check_structural_pole_has_measured_step(findings_path: Path | None) -> Check:
    name = "every file-backed structural lever carries a measured dominant step (no name-inferred OPT75)"
    if not findings_path:
        return Check(name, True, "no --findings to inspect", skipped=True)
    try:
        data = json.loads(findings_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return Check(name, True, "findings unreadable", skipped=True)
    findings = _as_list(_as_dict(data).get("findings"))
    structural = [f for f in findings   # str(): an unhashable (list/dict) `pattern` must not crash the `in` test
                  if isinstance(f, dict) and str(f.get("pattern")) in _STRUCTURAL_PATTERNS]
    if not structural:
        return Check(name, True, "no structural (OPT70/72/75) findings in this run", skipped=True)
    offenders = [
        f"{f.get('pattern')} `{_strip_scope(str(f.get('title') or f.get('check') or f.get('workflow_file') or ''))}` "
        f"(file `{f.get('workflow_file')}`, no measured step)"
        for f in structural
        if (_wf_is_file_backed(f.get("workflow_file"))
            and f.get("wall_clock_p50_s") is None
            and not f.get("decomposition") and not f.get("measured_evidence"))
    ]
    return Check(name, not offenders,
                 f"all {len(structural)} structural lever(s) file-backed-with-measured-step or fileless"
                 if not offenders else
                 "file-backed structural lever(s) with NO measured dominant step — a name-inferred OPT75 "
                 "the admission gate forbids (file-backed + steps not sampled ⇒ no structural lever): "
                 + "; ".join(offenders))


_VR_JOB_RUN_MAX_S = 5 * 86400.0   # the self-hosted job execution limit; hosted jobs stop at 6h
_VR_STEP_ROUNDING_S = 1.0          # stamps round to 0.1s / whole seconds; never a real overrun
_VR_DUR_TOKEN_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(h|m|s)\b")
_VR_AGGREGATE_STEP_RE = re.compile(r" \+ \d+ more \S+ steps?$")


def _vr_dur_cell_s(cell: object) -> float | None:
    parts = _VR_DUR_TOKEN_RE.findall(str(cell or ""))
    if not parts:
        return None
    mult = {"h": 3600.0, "m": 60.0, "s": 1.0}
    return sum(float(v) * mult[u] for v, u in parts)


def _vr_job_window_s(data: dict, wf: object, job: object) -> float | None:
    pwt = _as_dict(_as_dict(data.get("per_workflow_timing")).get(str(wf or "")))
    v = _num(_as_dict(pwt.get("job_max")).get(str(job or "")))
    return v if v is not None and v > 0 else None


def _vr_step_overrun(value: float | None, window: float | None) -> str | None:
    if value is None:
        return None
    if value > _VR_JOB_RUN_MAX_S:
        return f"{value:.0f}s is longer than any GitHub Actions job may run"
    if window is not None and value > window + _VR_STEP_ROUNDING_S:
        return f"{value:.0f}s outlasts the job's longest sampled run ({window:.0f}s)"
    return None


def check_step_cited_within_job_window(findings_path: Path | None) -> Check:
    name = "no finding cites a step longer than its job's measured window"
    data, err = _load_findings_doc(findings_path)
    if err:
        return Check(name, True, err, skipped=True)
    in_window = only_ceiling = sums = 0
    offenders: list[str] = []

    def _cite(f: dict, job: object, label: str, value: float | None, step: bool) -> None:
        nonlocal in_window, only_ceiling, sums
        if value is None:
            return
        window = _vr_job_window_s(data, f.get("workflow_file"), job) if step else None
        if not step:
            sums += 1
        elif window is None:
            only_ceiling += 1
        else:
            in_window += 1
        why = _vr_step_overrun(value, window)
        if why:
            offenders.append(f"{f.get('id') or f.get('pattern')} ({f.get('pattern')}) "
                             f"`{job}` {label}: {why}")

    for f in _as_list(data.get("findings")):
        if not isinstance(f, dict):
            continue
        me = _as_dict(f.get("measured_evidence"))
        wfall = _as_dict(me.get("waterfall"))
        wjob = wfall.get("job")
        for s in _as_list(wfall.get("steps")):
            s = _as_dict(s)
            _cite(f, wjob, f"step `{s.get('step')}`", _num(s.get("p50_s")), True)
        _cite(f, wjob, "summed job p50", _num(wfall.get("job_p50_s")), False)
        table = _as_dict(me.get("table"))
        headers = [str(h) for h in _as_list(table.get("headers"))]
        if headers and "job" in headers[0].lower():
            step_cols = [i for i, h in enumerate(headers)
                         if i > 0 and h.strip().endswith(" p50") and "`" in h]
            job_cols = [i for i, h in enumerate(headers)
                        if i > 0 and h.strip().lower() == "job p50"]
            for row in _as_list(table.get("rows")):
                row = _as_list(row)
                if not row:
                    continue
                rjob = str(row[0]).strip().strip("`")
                for i in step_cols:
                    if i < len(row):
                        _cite(f, rjob, f"{headers[i]} cell", _vr_dur_cell_s(row[i]), True)
                for i in job_cols:
                    if i < len(row):
                        _cite(f, rjob, "Job p50 cell", _vr_dur_cell_s(row[i]), False)
        dec = _as_dict(f.get("decomposition"))
        jobs = _as_list(f.get("affected_jobs"))
        if dec and len(jobs) == 1:
            dom = str(dec.get("dominant_step") or "")
            _cite(f, jobs[0], f"dominant step `{dom}`", _num(dec.get("dominant_p50_s")),
                  not _VR_AGGREGATE_STEP_RE.search(dom))
    if not (in_window or only_ceiling or sums):
        return Check(name, True, "no finding cites a step duration", skipped=True)
    if offenders:
        return Check(name, False,
                     "finding(s) cite a step longer than the job that contains it (a skipped "
                     "step's year-1 `started_at`, or a span outside its job, read as a "
                     "duration): " + "; ".join(offenders[:8])
                     + (f"; +{len(offenders) - 8} more" if len(offenders) > 8 else ""))
    return Check(name, True,
                 f"{in_window} step figure(s) inside their job's longest run; {only_ceiling} "
                 "held only to the 5-day ceiling (no stamped job window)"
                 + (f"; {sums} job-level and category sum(s) held to the 5-day ceiling"
                    if sums else ""))


def check_opt13_build_in_script_provenance(findings_path: Path | None) -> Check:
    name = "OPT13 build-in-script findings retain measured safety provenance"
    data, err = _load_findings_doc(findings_path)
    if err:
        return Check(name, True, err, skipped=True)
    findings = [f for f in _as_list(data.get("findings"))
                if isinstance(f, dict) and f.get("pattern") == "OPT13"
                and f.get("pattern_class") == "data-driven"]
    if not findings:
        return Check(name, True, "no automatic OPT13 finding")
    entries = _as_list(_as_dict(data.get("data_bundle")).get("logs"))
    failures: list[str] = []
    allowed_labels = {
        "vite build", "next build", "nuxt build", "framework build",
        "bundle build", "TypeScript declaration emit", "Maven package build",
        "Gradle assemble build",
    }
    for finding in findings:
        fid = str(finding.get("id") or "OPT13")
        jobs = [str(job) for job in _as_list(finding.get("affected_jobs")) if str(job)]
        if finding.get("fix_strategy") == "test-workspace-source":
            proof = _as_dict(finding.get("opt13_workspace_source"))
            workflow = finding.get("workflow_file")
            matches = [entry for entry in entries if isinstance(entry, dict)
                       and entry.get("workflow_file") == workflow and len(jobs) == 1
                       and entry.get("job") == jobs[0]
                       and entry.get("job_id") == proof.get("job_id")]
            packages = _as_list(proof.get("packages"))
            if (len(matches) != 1 or not proof
                    or _as_dict(matches[0].get("opt13_workspace_source")) != proof
                    or not proof.get("build_job") or not proof.get("build_step")
                    or (_num(proof.get("build_s")) or 0) <= 0
                    or proof.get("runner") not in {"vitest", "jest", "bun", "tsx"}
                    or not packages or any(
                        not all(_as_dict(row).get(key) for key in ("package", "test", "source"))
                        for row in packages)):
                failures.append(f"{fid} lacks matched workspace sources or a measured build")
            if (finding.get("wall_clock_p50_s") is not None
                    or finding.get("runner_min_saving") is not None
                    or not finding.get("runner_min_unsized_reason")):
                failures.append(f"{fid} credits an unbenchmarked workspace-source replacement")
            continue
        workflow_build = _as_dict(finding.get("opt13_workflow_build"))
        if workflow_build:
            kind = workflow_build.get("kind")
            producer_wf = workflow_build.get("producer_workflow")
            producer_job = workflow_build.get("producer_job")
            workflow = finding.get("workflow_file")
            graph = _as_dict(data.get("workflow_job_graph"))
            producer_nodes = _as_dict(graph.get(producer_wf))
            observed = [_num(value) for value in
                        _as_list(workflow_build.get("sampled_step_seconds"))]
            seconds = _num(workflow_build.get("step_p50_s"))
            evidence = _as_list(workflow_build.get("sampled_run_ids"))
            if (not observed or any(value is None or value <= 0 for value in observed)
                    or seconds != round(statistics.median(observed), 1)
                    or len(observed) != workflow_build.get("sampled_steps")
                    or not evidence or any(not isinstance(run, str) for run in evidence)
                    or len(set(evidence)) > len(observed)):
                failures.append(f"{fid} repeated-build ceiling disagrees with its observed steps")
            ceiling = finding.get("opt13_wall_clock_ceiling_s")
            gating = workflow_build.get("on_gating_path")
            if (gating is True and (kind != "repeat_after_needs" or seconds is None
                                    or _num(ceiling) != seconds)) or (
                    gating is not True and ceiling is not None):
                failures.append(f"{fid} states a wall-clock ceiling off the gating path")
            per_run = [_num(value) for value in
                       _as_list(workflow_build.get("sampled_run_step_seconds"))]
            if (not per_run or any(value is None or value <= 0 for value in per_run)
                    or len(per_run) != len(set(evidence))
                    or abs(sum(per_run) - sum(v for v in observed if v is not None)) > 0.01
                    or _num(workflow_build.get("run_step_p50_s"))
                    != round(statistics.median(per_run), 1)):
                failures.append(f"{fid} per-run build totals disagree with its observed steps")
            else:
                monthly_runs = finding.get("workflow_runs_30d")
                expected_monthly = (round(statistics.median(per_run) * monthly_runs / 60.0, 1)
                                    if isinstance(monthly_runs, int) and monthly_runs > 0
                                    else None)
                if _num(finding.get("opt13_runner_min_ceiling")) != expected_monthly:
                    failures.append(f"{fid} runner-minute ceiling is not every repeated leg "
                                    "per run times the 30-day volume")
            if (not any(key == producer_job or spec.get("name") == producer_job
                        for key, spec in producer_nodes.items())
                    or len(jobs) != 1 or "keep built-output tests on the built path"
                    not in str(finding.get("fix_strategy") or "").lower()):
                failures.append(f"{fid} lacks a build producer or a built-output safeguard")
            if kind == "repeat_after_needs" and workflow == producer_wf:
                nodes = _as_dict(graph.get(workflow))
                origin = next((key for key, spec in nodes.items() if jobs and
                               (key == jobs[0] or spec.get("name") == jobs[0])), None)
                matches_producer = {key for key, spec in producer_nodes.items()
                                    if key == producer_job or spec.get("name") == producer_job}
                pending = list(_as_dict(nodes.get(origin)).get("needs") or [])
                visited = set()
                while pending:
                    parent = pending.pop()
                    if parent not in visited:
                        visited.add(parent)
                        pending.extend(_as_dict(nodes.get(parent)).get("needs") or [])
                if not matches_producer & visited:
                    failures.append(f"{fid} producer is not upstream in its workflow")
            elif (kind != "cold_read_only_sibling" or workflow == producer_wf
                  or (_num(workflow_build.get("cache_misses")) or 0) <= 0):
                failures.append(f"{fid} lacks a correlated read-only cache miss")
            if (_num(finding.get("wall_clock_p50_s")) is not None
                    or _num(finding.get("runner_min_saving")) is not None
                    or not finding.get("runner_min_unsized_reason")):
                failures.append(f"{fid} credits an unbenchmarked duplicate-build replacement")
            continue
        matches = [entry for entry in entries if isinstance(entry, dict)
                   and str(entry.get("workflow_file") or "")
                   == str(finding.get("workflow_file") or "")
                   and jobs and str(entry.get("job") or "") == jobs[0]
                   and isinstance(entry.get("opt13_build_in_script"), dict)]
        if len(matches) != 1:
            failures.append(f"{fid} has {len(matches)} matching pole-log facts")
            continue
        fact = _as_dict(matches[0].get("opt13_build_in_script"))
        seconds = _num(fact.get("build_s"))
        if (seconds is None or seconds <= 0
                or seconds != _num(finding.get("opt13_wall_clock_ceiling_s"))):
            failures.append(f"{fid} build seconds differ from its pole-log fact")
        if str(fact.get("build_command") or "") not in allowed_labels:
            failures.append(f"{fid} carries an unrecognized build label")
        validation = _as_dict(finding.get("opt13_validation_build"))
        if not validation.get("workflow_file") or not validation.get("job"):
            failures.append(f"{fid} names no separate full validation build")
        elif (str(validation.get("workflow_file"))
              == str(finding.get("workflow_file"))
              and jobs and str(validation.get("job")) == jobs[0]):
            failures.append(f"{fid} treats its affected job as the validation build")
        guard = _as_dict(finding.get("opt13_source_guard"))
        if guard.get("safe") is not True or not isinstance(
                guard.get("source_files_checked"), int) or guard["source_files_checked"] <= 0:
            failures.append(f"{fid} lacks a completed compiled-output source guard")
        if (_as_dict(matches[0].get("opt13_validation_build")) != validation
                or _as_dict(matches[0].get("opt13_source_guard")) != guard):
            failures.append(f"{fid} safety facts differ from its pole-log manifest")
        graph = _as_dict(_as_dict(data.get("workflow_job_graph")).get(
            str(validation.get("workflow_file") or "")))
        graph_jobs = [spec for key, spec in graph.items() if isinstance(spec, dict)
                      and str(validation.get("job") or "")
                      in {str(key), str(spec.get("name") or key)}]
        if len(graph_jobs) != 1 or graph_jobs[0].get("continue_on_error") is True:
            failures.append(f"{fid} validation job is absent or non-gating in the workflow graph")
        runs = finding.get("workflow_runs_30d")
        if (_num(finding.get("wall_clock_p50_s")) is not None
                or _num(finding.get("runner_min_saving")) is not None
                or "not sized" not in str(finding.get("size_note") or "")):
            failures.append(f"{fid} credits an unbenchmarked runtime-only replacement")
        runner_min = _num(finding.get("opt13_runner_min_ceiling"))
        if isinstance(runs, int) and runs > 0 and seconds is not None:
            expected = round(seconds * runs / 60.0, 1)
            if runner_min != expected:
                failures.append(f"{fid} runner-minute ceiling is {runner_min}, expected {expected}")
    return Check(name, not failures,
                 f"{len(findings)} automatic OPT13 finding(s) retain their log and safety facts"
                 if not failures else "; ".join(failures[:8]))


_VR_OPT106_MIN_PROFILE_S = 30.0
_VR_OPT106_MIN_JOB_SHARE = 0.2


_VR_OPT106_MIN_STEP_S = 20.0
_VR_OPT106_MIN_STEP_SHARE = 0.15


def _vr_opt106_unprofiled_failures(fid: str, finding: dict, jobs: list[str],
                                   poles: list) -> list[str]:
    failures: list[str] = []
    step = str(finding.get("runtime_loader_step") or "")
    p50 = _num(finding.get("runtime_loader_step_p50_s"))
    job_p50 = _num(finding.get("runtime_loader_job_p50_s"))
    if finding.get("wall_clock_p50_s") is not None or finding.get("runner_min_saving") is not None:
        failures.append(f"{fid} credits a saving without a measured loader share")
    if p50 is None or job_p50 is None or job_p50 <= 0:
        return failures + [f"{fid} lacks its step and job p50"]
    reason = (f"loader share not measured; the step's measured p50 of "
              f"{p50:.1f}s is an upper bound")
    note = str(finding.get("size_note") or "")
    if (f"wall-clock saving: unsized ({reason})" not in note
            or f"runner-minute saving: unsized ({reason})" not in note):
        failures.append(f"{fid} does not state both axes as unsized with its reason")
    if not str(finding.get("fix_strategy") or "").startswith("Measure first"):
        failures.append(f"{fid} fix does not lead with measuring the loader share")
    if (not str(finding.get("runtime_loader") or "")
            or not str(finding.get("runtime_loader_command") or "")):
        failures.append(f"{fid} lacks the loader it resolved")
    if p50 < _VR_OPT106_MIN_STEP_S or p50 < _VR_OPT106_MIN_STEP_SHARE * job_p50:
        failures.append(f"{fid} step is below the long-pole step floors")
    pole = next((p for p in poles if isinstance(p, dict)
                 and str(p.get("workflow_file") or "")
                 == str(finding.get("workflow_file") or "")
                 and jobs and str(p.get("job") or "") == jobs[0]), None)
    row = next((s for s in _as_list((pole or {}).get("steps"))
                if isinstance(s, dict) and str(s.get("step") or "").strip() == step),
               None)
    pole_p50 = _num((row or {}).get("p50_s"))
    pole_job = _num((pole or {}).get("job_p50_s"))
    if (pole_p50 is None or pole_job is None
            or round(pole_p50, 1) != round(p50, 1)
            or round(pole_job, 1) != round(job_p50, 1)):
        failures.append(f"{fid} step p50 is not its drilled pole's measured step")
    return failures


def check_opt106_runtime_loader_provenance(findings_path: Path | None) -> Check:
    name = "OPT106 runtime-loader findings retain measured pole provenance"
    data, err = _load_findings_doc(findings_path)
    if err:
        return Check(name, True, err, skipped=True)
    findings = [f for f in _as_list(data.get("findings"))
                if isinstance(f, dict) and f.get("pattern") == "OPT106"]
    if not findings:
        return Check(name, True, "no OPT106 finding")
    entries = _as_list(_as_dict(data.get("data_bundle")).get("logs"))
    poles = _as_list(_as_dict(data.get("pr_critical_path")).get("poles"))
    failures: list[str] = []
    for finding in findings:
        fid = str(finding.get("id") or "OPT106")
        jobs = [str(job) for job in _as_list(finding.get("affected_jobs")) if str(job)]
        if finding.get("sizing_basis") == "unmeasured_loader_share":
            failures += _vr_opt106_unprofiled_failures(fid, finding, jobs, poles)
            continue
        matches = [entry for entry in entries if isinstance(entry, dict)
                   and str(entry.get("workflow_file") or "")
                   == str(finding.get("workflow_file") or "")
                   and jobs and str(entry.get("job") or "") == jobs[0]
                   and isinstance(entry.get("runtime_ts_loader"), dict)]
        if len(matches) != 1:
            failures.append(f"{fid} has {len(matches)} matching pole-log facts")
            continue
        entry = matches[0]
        fact = _as_dict(entry.get("runtime_ts_loader"))
        seconds = _num(fact.get("profile_s"))
        job_seconds = _num(entry.get("duration_s"))
        if (seconds is None or seconds < _VR_OPT106_MIN_PROFILE_S
                or seconds != _num(finding.get("runtime_loader_profile_s"))):
            failures.append(f"{fid} loader seconds differ from its qualifying pole-log fact")
        if (job_seconds is None or job_seconds <= 0
                or job_seconds != _num(finding.get("runtime_loader_job_s"))
                or seconds is None
                or seconds > job_seconds
                or seconds / job_seconds < _VR_OPT106_MIN_JOB_SHARE):
            failures.append(f"{fid} does not retain a qualifying share of its measured job wall")
        if (str(fact.get("fix_key") or "") != "runtime-ts-transpilation"
                or not str(fact.get("loader") or "")
                or not str(fact.get("profile_artifact") or "").endswith(".cpuprofile")
                or not re.fullmatch(r"[0-9a-f]{64}",
                                    str(fact.get("profile_sha256") or ""))):
            failures.append(f"{fid} lacks the runtime-loader leaf identity")
        wall = _num(finding.get("wall_clock_p50_s"))
        if seconds is not None and (wall is None or wall < 0 or wall > seconds):
            failures.append(f"{fid} wall-clock credit exceeds its profiled loader ceiling")
        runs = finding.get("workflow_runs_30d")
        runner_min = _num(finding.get("runner_min_saving"))
        if (isinstance(runs, int) and runs > 0 and seconds is not None
                and (runner_min is None or runner_min < 0
                     or runner_min > round(seconds * runs / 60.0, 1))):
            failures.append(f"{fid} runner-minute credit exceeds its profiled loader ceiling")
    return Check(name, not failures,
                 f"{len(findings)} OPT106 finding(s) retain measured loader provenance"
                 if not failures else "; ".join(failures[:8]))


def _vr_declared_timelines(data: dict, findings_path: Path | None
                           ) -> tuple[bool, list[Path], list[tuple[str, dict | None, str]]]:
    db = _as_dict(data.get("data_bundle"))
    logs_dir = db.get("logs_dir")
    dirs = [Path(str(logs_dir))] if logs_dir else []
    if findings_path is not None:
        dirs.append(findings_path.parent / (findings_path.name.rsplit(".", 1)[0] + ".data"))
    bundle_present = any(d.is_dir() for d in dirs)
    out: list[tuple[str, dict | None, str]] = []
    for e in _as_list(db.get("logs")):
        e = _as_dict(e)
        sf = e.get("steps_file")
        if not sf:
            continue
        who = (f"pole `{e.get('job') or e.get('check')}`"
               + (f" run {e.get('run_id')}" if e.get("run_id") else ""))
        if not bundle_present:
            out.append((who, None, "bundle not present"))
            continue
        tl, errs = None, []
        for c in (d / str(sf) for d in dirs):
            try:
                tl = json.loads(c.read_text(encoding="utf-8"))
                break
            except (OSError, UnicodeDecodeError) as exc:
                errs.append(f"{c} ({type(exc).__name__})")
            except json.JSONDecodeError:
                errs.append(f"{c} (not JSON)")
        if tl is None:
            out.append((who, None, f"declared timeline `{sf}` could not be read; tried "
                        + ", ".join(errs)))
        elif not isinstance(tl, dict) or not isinstance(tl.get("steps"), list):
            out.append((who, None, f"declared timeline `{sf}` is not a timeline object "
                        "with a `steps` list"))
        else:
            out.append((who, tl, ""))
    return bundle_present, dirs, out


def check_declared_timelines_readable(findings_path: Path | None) -> Check:
    name = "declared drilled-run timelines are readable"
    data, err = _load_findings_doc(findings_path)
    if err:
        return Check(name, True, err, skipped=True)
    present, dirs, tls = _vr_declared_timelines(data, findings_path)
    if not tls:
        return Check(name, True, "no drilled-run timeline declared", skipped=True)
    if not present:
        return Check(name, True, f"drilled-run timeline bundle is not present (tried "
                     + ", ".join(str(d) for d in dirs)
                     + f"): {len(tls)} declared timeline(s) not read", skipped=True)
    bad = [f"{who}: {why}" for who, tl, why in tls if tl is None]
    if bad:
        return Check(name, False, "declared drilled-run timeline(s) could not be read: "
                     + "; ".join(bad[:8])
                     + (f"; +{len(bad) - 8} more" if len(bad) > 8 else ""))
    return Check(name, True, f"{len(tls)} declared timeline(s) read")


def check_stamped_decomposition_within_job(findings_path: Path | None) -> Check:
    name = "no stamped step decomposition outlasts its job"
    data, err = _load_findings_doc(findings_path)
    if err:
        return Check(name, True, err, skipped=True)
    in_window = only_ceiling = 0
    offenders: list[str] = []
    for p in _as_list(_as_dict(data.get("pr_critical_path")).get("poles")):
        p = _as_dict(p)
        window = _vr_job_window_s(data, p.get("workflow_file"), p.get("job"))
        for s in _as_list(p.get("steps")):
            s = _as_dict(s)
            v = _num(s.get("p50_s"))
            if v is None:
                continue
            if window is None:
                only_ceiling += 1
            else:
                in_window += 1
            why = _vr_step_overrun(v, window)
            if why:
                offenders.append(f"pole `{p.get('job') or p.get('check')}` step "
                                 f"`{s.get('step')}`: {why}")
    present, dirs, tls = _vr_declared_timelines(data, findings_path)
    unread = sum(1 for _w, tl, _why in tls if tl is None)
    read = len(tls) - unread
    timeline_steps = malformed = 0
    for who, tl, _why in tls:
        if tl is None:
            continue
        jd = _num(tl.get("job_dur_s"))
        steps = _as_list(tl.get("steps"))
        if steps and (jd is None or jd <= 0):
            offenders.append(f"timeline `{tl.get('job')}` ({who}) stamps no numeric "
                             f"`job_dur_s`, so its {len(steps)} step(s) cannot be bounded "
                             "by their run")
            continue
        for s in steps:
            s = _as_dict(s)
            d = _num(s.get("dur_s"))
            if d is None:
                malformed += 1
                continue
            timeline_steps += 1
            end = d + (_num(s.get("start_s")) or 0.0)
            why = _vr_step_overrun(d, jd) or (
                _vr_step_overrun(end, jd) and f"it ends at {end:.0f}s, after the "
                f"job's {jd:.0f}s run")
            if why:
                offenders.append(f"timeline `{tl.get('job')}` step "
                                 f"`{s.get('name')}`: {why}")
    if malformed:
        offenders.append(f"{malformed} malformed timeline step(s) with no numeric `dur_s`")
    if offenders:
        return Check(name, False, "stamped step(s) outlast the job that contains them: "
                     + "; ".join(offenders[:8])
                     + (f"; +{len(offenders) - 8} more" if len(offenders) > 8 else ""))
    tail = ""
    if tls and not present:
        tail = (f"; {len(tls)} declared timeline(s) not checked (bundle not present: tried "
                + ", ".join(str(d) for d in dirs) + ")")
    elif unread:
        tail = (f"; {unread} declared timeline(s) could not be read (see "
                "`declared drilled-run timelines are readable`)")
    pole_seen = in_window + only_ceiling
    if not pole_seen and not timeline_steps:
        if read:
            return Check(name, True, f"{read} declared timeline(s) read, all empty"
                         + tail, skipped=True)
        return Check(name, True, ("no stamped step decomposition or timeline" + tail)
                     if tail else "no stamped step decomposition or timeline", skipped=True)
    return Check(name, True,
                 f"{in_window} step figure(s) inside their job's longest run; {only_ceiling} "
                 "held only to the 5-day ceiling (no stamped job window); "
                 f"{timeline_steps} drilled-run timeline step(s) inside their run" + tail)


_VR_NO_STEP_MEASURED_REASON = "no_step_measured_in_sample"
_VR_OMITTED_LINE_RE = re.compile(
    r"^(?:\(\d+ declared step\(s\) |"
    r"\(\d+ step\(s\) (?:ran past the job's end|"
    r"were timed in some sampled runs and skipped or untimeable in others)|"
    r"No step could be measured: )")


def _vr_omitted_steps_note(pole: dict) -> str | None:
    def _n(key: str) -> int:
        v = pole.get(key)
        return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) \
            and v > 0 else 0
    sk, un, tr = _n("skipped_steps"), _n("unmeasured_steps"), _n("trimmed_steps")
    pm = _n("partially_measured_steps")
    if pole.get("step_decomposition_reason") == _VR_NO_STEP_MEASURED_REASON:
        return f"No step could be measured: {sk} skipped, {un} with no usable time."
    parts: list[str] = []
    if sk:
        parts.append(f"{sk} declared step(s) skipped on every sampled run")
    if un:
        parts.append(f"{un} with no usable time" if parts
                     else f"{un} declared step(s) with no usable time")
    out: list[str] = []
    if parts:
        out.append(" and ".join(parts) + " are not timed here")
    if pm:
        out.append(f"{pm} step(s) were timed in some sampled runs and skipped "
                   "or untimeable in others")
    if tr:
        out.append(f"{tr} step(s) ran past the job's end in some run and are timed only "
                   "up to it")
    return "(" + "; ".join(out) + ")" if out else None


def check_pole_omitted_steps_line(report: str, findings_path: Path | None) -> Check:
    name = "a pole's step list says how many skipped or untimeable steps it leaves out"
    data, err = _load_findings_doc(findings_path)
    if err:
        return Check(name, True, err, skipped=True)
    by_key: dict[tuple[str, str], list[dict]] = {}
    for p in _as_list(_as_dict(data.get("pr_critical_path")).get("poles")):
        if isinstance(p, dict):
            by_key.setdefault((_wf_base(str(p.get("workflow_file") or "")),
                               _cmp_name(str(p.get("check") or ""))), []).append(p)
    judged = carried = unjudged = 0
    bad: list[str] = []
    for wf, check, body in _pole_header_sections(report):
        poles = by_key.get((_wf_base(wf), _cmp_name(check))) or []
        if len(poles) > 1 or (poles and _AGG_GATE_ROLE_MARKER in body):
            unjudged += 1
            continue
        if not poles:
            continue
        want = _vr_omitted_steps_note(poles[0])
        got = [ln.strip() for ln in body.splitlines()
               if _VR_OMITTED_LINE_RE.match(ln.strip())]
        judged += 1
        if want is None and got:
            bad.append(f"`{wf}` ▸ {check}: renders {got[0]!r} but its stamp leaves no "
                       "step out")
        elif want is not None and got != [want]:
            bad.append(f"`{wf}` ▸ {check}: expected {want!r}, rendered "
                       + (repr(got) if got else "no such line"))
        elif want is not None:
            carried += 1
    tail = (f"; {unjudged} section(s) not judged (shared key / aggregation gate)"
            if unjudged else "")
    if bad:
        return Check(name, False, "a pole's omitted-steps line does not match its stamp: "
                     + "; ".join(bad[:6]) + tail)
    if not carried:
        return Check(name, True, f"{judged} pole(s) judged; none leaves a declared step out"
                     + tail, skipped=True)
    return Check(name, True, f"{carried} pole(s) carry the omitted-steps line, each "
                 f"matching its stamp; {judged - carried} leave nothing out" + tail)


_VR_BUILD_CATEGORY = "build"
_VR_PAYLOAD_TOKEN_RE = re.compile(
    r"\btest\b|\btests\b|\bspec\b|\be2e\b|unittest|pytest|jest|vitest|"
    r"playwright|cypress|nextest|rspec|phpunit|\blint\b|eslint",
    re.IGNORECASE)


def check_structural_step_category_not_payload_binned_as_build(findings_path: Path | None) -> Check:
    name = ("no payload-bearing step is binned as `build` (redundant-work inflation → OPT72 "
            "misroute)")
    if not findings_path:
        return Check(name, True, "no --findings to inspect", skipped=True)
    try:
        data = json.loads(findings_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return Check(name, True, "findings unreadable", skipped=True)
    findings = _as_list(_as_dict(data).get("findings"))
    checked = 0
    offenders = []
    for f in findings:
        if not isinstance(f, dict):
            continue
        decomp = f.get("decomposition")
        if not isinstance(decomp, dict):
            continue
        dom_cat = decomp.get("dominant_category")
        dom_step = decomp.get("dominant_step")
        if not isinstance(dom_cat, str) or not isinstance(dom_step, str):
            continue
        checked += 1
        if dom_cat == _VR_BUILD_CATEGORY and _VR_PAYLOAD_TOKEN_RE.search(dom_step):
            offenders.append(
                f"{f.get('pattern')} `{_strip_scope(str(f.get('title') or f.get('check') or ''))}` "
                f"dominant step `{dom_step}` binned `build` but its name runs payload work")
    if checked == 0:
        return Check(name, True, "no decomposition-bearing structural finding in this run",
                     skipped=True)
    return Check(name, not offenders,
                 f"all {checked} decomposition(s) classify a payload-bearing dominant step as payload"
                 if not offenders else
                 "a payload-bearing dominant step is binned as `build` — its duration inflates the "
                 "redundant-work ratio (setup+build ÷ payload) and misroutes the pole onto OPT72 "
                 "'warm the build cache' when the step is running tests: " + "; ".join(offenders))


_VR_LEAF_STEP_CATEGORY: dict[str, str | frozenset[str]] = {
    "dependency-cache": "install",
    "cache-effective-path-mismatch": "install",
    "prisma-migrate-once": "test",
    "vitest-v8-coverage": "test",
    "vitest-isolate-pool": "test",
    "vitest-import-bound": "test",
    "vitest-jsdom-css-parse": "test",
    "pytest-startup-collection": "test",
    "pytest-startup-bound": "test",
    "playwright-parallel": "test",
    "pytest-no-xdist": "test",
    "per-invocation-startup": "test",
    "per-item-build-startup": "build",
    "per-item-scan-startup": "scan",
    "per-case-worker-pool-startup": "test",
    "test-isolated-serial": "test",
    "test-loop-serial": "test",
    "bun-workspace-queue": "test",
    "vendored-lib-build": "build",
    "emulated-image-compile": "build",
    "within-job-duplicate-test": "test",
    "within-job-duplicate-build": "build",
    "cargo-double-compile": frozenset({"build", "scan", "test"}),
    "cargo-test-shard": "test",
    "benchmark-serial-reruns": "test",
    "android-emulator-shard": "test",
    "gradle-test-parallelism": "test",
    "lighthouse-serial-audits": frozenset({"scan", "test"}),
    "runtime-ts-transpilation": frozenset({"scan", "test"}),
    "eslint-no-cache": "scan",
    "turbo-remote-cache": "build",
    "turbo-partial-cache": "build",
    "buildx-no-cache": "build",
    "install-lifecycle-build": "install",
}
_VR_LEAF_CROWN_RE = re.compile(r"<!--\s*ci-speedup:leaf-crown\s+fix_key=(\S+)\s*-->")


def _pole_dominant_categories(findings_path: Path | None) -> dict[tuple[str, str], str] | None:
    if not findings_path:
        return None
    try:
        data = _as_dict(json.loads(findings_path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError):
        return None
    out: dict[tuple[str, str], str] = {}
    for p in _as_list(_as_dict(data.get("pr_critical_path")).get("poles")):
        if not isinstance(p, dict):
            continue
        dom_cat = p.get("dominant_category")
        if isinstance(dom_cat, str) and dom_cat:
            out[(_wf_base(str(p.get("workflow_file") or "")),
                 _cmp_name(str(p.get("check") or "")))] = dom_cat
    return out


_VR_PYTEST_BANNER_RE = re.compile(r"^=+\s*test session starts\s*=+$")
_VR_PYTEST_COLLECTED_RE = re.compile(
    r"^(?:collected [1-9]\d* items?(?: / \d+ (?:errors?|deselected|skipped|selected))*"
    r"|[1-9]\d* workers? \[[1-9]\d* items?\])$")
_VR_PYTEST_FINISH_RE = re.compile(
    r"^=+\s*[1-9]\d* .+\sin \d+(?:\.\d+)?s(?: \([^()=]*\))?\s*=+$")
_VR_PYTEST_RAN_RE = re.compile(r"\b[1-9]\d* (?:passed|failed|skipped|xfailed|xpassed|errors?)\b")
def _load_pytest_startup():
    path = Path(__file__).resolve().parents[1] / "scripts" / "pytest_startup.py"
    spec = importlib.util.spec_from_file_location(
        "ci_speedup_pytest_startup_for_verify", path)
    if not path.is_file() or spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:  # noqa: BLE001 - a broken reader fails this one check, not all
        sys.modules.pop(spec.name, None)
        return None
    return mod


_VR_PYTEST_STARTUP = _load_pytest_startup()


def _vr_pytest_longest_session(raw: str) -> list[str] | None:
    best: tuple[float, list[str]] | None = None
    start = collected = None
    for line in raw.splitlines():
        stamp, _, rest = line.strip().partition(" ")
        rest = _VR_PYTEST_STARTUP.strip_ansi(rest).strip()
        line = f"{stamp} {rest}"
        when = _vr_capture_time(stamp)
        if rest.startswith("##[group]Run "):
            start = collected = None
        elif _VR_PYTEST_BANNER_RE.fullmatch(rest):
            start, collected = (line, when), None
        elif start and collected is None and _VR_PYTEST_COLLECTED_RE.fullmatch(rest):
            collected = (line, when)
        elif start and _VR_PYTEST_FINISH_RE.fullmatch(rest):
            if (collected and _VR_PYTEST_RAN_RE.search(rest) and start[1] and collected[1]
                    and when):
                wall = (when[0] - start[1][0]).total_seconds()
                if best is None or wall > best[0]:
                    best = (wall, [start[0], collected[0], line])
            start = collected = None
    return best[1] if best else None


def _pytest_startup_evidence_error(body: str, workflow: str, check: str,
                                   findings_path: Path) -> str:
    evidence = re.search(
        r"^\s*(\S+)\s+=+\s*test session starts\s*=+$\n"
        r"^\s*(\S+)\s+(?:collected [1-9]\d* items?"
        r"(?: / \d+ (?:errors?|deselected|skipped|selected))*|"
        r"[1-9]\d* workers? \[[1-9]\d* items?\])$\n"
        r"^\s*(\S+)\s+=+\s*[1-9]\d* .+\sin \d+(?:\.\d+)?s"
        r"(?: \([^()=]*\))?\s*=+$",
        body, flags=re.MULTILINE)
    if evidence is None:
        return "pytest startup is missing the quoted session, collection, or finish line"
    times = [_vr_capture_time(evidence.group(i)) for i in (1, 2, 3)]
    if any(time is None for time in times):
        return "pytest startup evidence contains an unreadable timestamp"
    start, collected, end = (time[0] for time in times)
    startup_s = (collected - start).total_seconds()
    test_s = (end - collected).total_seconds()
    note = (f"pytest startup and collection observed at {startup_s:.1f}s, "
            f"followed by {test_s:.1f}s of tests")
    if note not in body or not startup_s > test_s > 0:
        return "pytest startup phase times disagree with the quoted boundaries"
    if not startup_s > 30.0:
        return "pytest startup is at or under the 30s OPT78 floor"
    data, err = _load_findings_doc(findings_path)
    if err or uw is None:
        return ""
    bundle = _as_dict(data.get("data_bundle"))
    for entry in _as_list(bundle.get("logs")):
        entry = _as_dict(entry)
        if (_cmp_name(str(entry.get("check", ""))) != _cmp_name(check)
                or Path(str(entry.get("workflow_file", ""))).name != Path(workflow).name
                or not bundle.get("logs_dir") or not entry.get("file")):
            continue
        path = Path(str(bundle["logs_dir"])) / Path(str(entry["file"])).name
        try:
            raw = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        if _VR_PYTEST_STARTUP is None:
            return "pytest startup cannot be grounded: the shipped boundary reader did not load"
        corpus = {_ground_transform(_VR_PYTEST_STARTUP.strip_ansi(line)).strip()
                  for line in raw.splitlines()}
        quoted = [line.strip() for line in evidence.group(0).strip().splitlines()]
        if any(line not in corpus for line in quoted):
            return "pytest startup quotes a boundary absent from the captured job log"
        longest = _vr_pytest_longest_session(raw)
        if longest is None or [_ground_transform(line).strip() for line in longest] != quoted:
            return "pytest startup does not quote the longest session in the captured job log"
        break
    return ""


def check_detector_leaf_agrees_with_dominant_category(report: str,
                                                      findings_path: Path | None) -> Check:
    name = ("crowned detector leaf agrees with the pole's dominant measured category "
            "(no off-category ceiling)")
    if findings_path is None:
        return Check(name, True, "no --findings to cross-check leaf category", skipped=True)
    dom_by_pole = _pole_dominant_categories(findings_path)
    if dom_by_pole is None:
        return Check(name, True, "findings unreadable", skipped=True)
    bad: list[str] = []
    checked = 0
    unknown_cat: list[str] = []
    unmapped: list[str] = []
    for wf, check, body in _pole_header_sections(report):
        m = _VR_LEAF_CROWN_RE.search(body)
        if ((m and m.group(1) == "pytest-startup-collection")
                or "`pytest-startup-collection`" in body):
            problem = _pytest_startup_evidence_error(body, wf, check, findings_path)
            if problem:
                bad.append(f"`{wf}` ▸ {check}: {problem}")
        if not m:
            continue
        fk = m.group(1)
        leaf_category = _VR_LEAF_STEP_CATEGORY.get(fk)
        if leaf_category is None:
            unknown_cat.append(f"`{wf}` ▸ {check} (fix_key {fk})")
            continue
        leaf_categories = ({leaf_category} if isinstance(leaf_category, str)
                           else leaf_category)
        dom_cat = dom_by_pole.get((_wf_base(_strip_line_suffix(wf)), _cmp_name(check)))
        if dom_cat is None:
            unmapped.append(f"`{wf}` ▸ {check}")
            continue
        checked += 1
        if dom_cat not in leaf_categories:
            category_label = "/".join(sorted(leaf_categories))
            bad.append(f"`{wf}` ▸ {check}: crowned `{fk}` is a `{category_label}` fix but the pole's "
                       f"measured dominant category is `{dom_cat}` — the ceiling is credited to "
                       "non-dominant work")
    skips = ""
    if unknown_cat:
        skips += f"; {len(unknown_cat)} crown marker(s) with an unmapped fix_key: " \
                 + "; ".join(unknown_cat[:3])
    if unmapped:
        skips += f"; {len(unmapped)} crowned pole(s) not matched to a findings decomposition: " \
                 + "; ".join(unmapped[:3])
    if bad:
        return Check(name, False,
                     "a crowned detector leaf contradicts the pole's dominant measured "
                     "category (off-category ceiling — issue #16): " + "; ".join(bad[:3]) + skips)
    if checked == 0:
        return Check(name, True,
                     "no crowned detector-leaf pole to cross-check" + (skips or ""), skipped=True)
    return Check(name, True,
                 f"all {checked} crowned detector leaf(s) agree with their pole's dominant "
                 "category" + skips)


_VR_CACHE_CONTEXT_MARKER = "<!-- ci-speedup:cache-context -->"
_VR_PARTIAL_MISS_FLOOR_PCT = 40.0
_VR_CACHE_FLOOR_BY_FIX_KEY: dict[str, float] = {"dependency-cache": 50.0}
_VR_CACHE_TAIL_MIN_FRAC = 0.25
_VR_CACHE_COLD_MISS_PCT = 99.5
_VR_BIGGEST_LEVER = "BIGGEST LEVER"
_VR_CACHE_CLAIM_RES = [re.compile(p) for p in (
    r"cache-key churn",
    r"rebuilt despite caching ON",
    r"packages rebuilt from scratch \(cache-miss\)",
    r"Remote caching DISABLED",
    r"rebuilds \d+ layers from scratch",
    r"build work runs during dependency install",
)]


def _vr_cache_verdict(cache_dist: dict) -> str:
    cd = _as_dict(cache_dist)
    pr_values = _as_list(_as_dict(cd.get("pr")).get("values"))
    tail = _as_dict(cd.get("tail"))

    def _miss(v: dict) -> float | None:
        st = v.get("cache_state") if isinstance(v.get("cache_state"), dict) else {}
        m = st.get("miss_pct")
        return float(m) if isinstance(m, (int, float)) else None

    upstream = [v for v in pr_values
                if isinstance(v, dict) and not v.get("fork") and _miss(v) is not None]
    if len(upstream) < 2:
        return "insufficient"

    def _is_cold(v: dict) -> bool:
        st = v.get("cache_state") if isinstance(v.get("cache_state"), dict) else {}
        return bool(st.get("remote_off")) or bool(st.get("cold")) \
            or (_miss(v) or 0.0) >= _VR_CACHE_COLD_MISS_PCT

    if all(_is_cold(v) for v in upstream):
        return "cold"
    med = statistics.median([_miss(v) for v in upstream])
    floor = _VR_CACHE_FLOOR_BY_FIX_KEY.get(str(cd.get("fix_key") or ""),
                                           _VR_PARTIAL_MISS_FLOOR_PCT)
    if med >= floor:
        return "churn"
    prev = tail.get("prevalence_max")
    if isinstance(prev, (int, float)) and prev >= _VR_CACHE_TAIL_MIN_FRAC:
        return "miss-tail"
    return "mostly-warm"


def _pole_cache_dists(findings_path: Path | None) -> tuple[dict[tuple[str, str], dict] | None, bool]:
    if not findings_path:
        return None, False
    try:
        data = _as_dict(json.loads(findings_path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError):
        return None, False
    stamped = "cache_dist_probe" in _as_dict(data.get("data_sources"))
    out: dict[tuple[str, str], dict] = {}
    for p in _as_list(_as_dict(data.get("pr_critical_path")).get("poles")):
        if isinstance(p, dict) and isinstance(p.get("cache_dist"), dict):
            out[(_wf_base(str(p.get("workflow_file") or "")),
                 _cmp_name(str(p.get("check") or "")))] = p["cache_dist"]
    return out, stamped


def check_cache_claim_backed_by_distribution(report: str, findings_path: Path | None) -> Check:
    name = "every rendered cache claim carries a cross-run cache distribution"
    if findings_path is None:
        return Check(name, True, "no --findings to compare", skipped=True)
    dists, stamped = _pole_cache_dists(findings_path)
    if dists is None:
        return Check(name, True, "findings unreadable", skipped=True)
    if not stamped:
        return Check(name, True, "findings predate the cache-distribution probe "
                     "(no data_sources.cache_dist_probe) — distribution guard not applicable",
                     skipped=True)
    missing, n = [], 0
    for wf, check, body in _pole_header_sections(report):
        if not any(rx.search(body) for rx in _VR_CACHE_CLAIM_RES):
            continue
        n += 1
        if (_wf_base(_strip_line_suffix(wf)), _cmp_name(check)) not in dists:
            missing.append(f"`{wf}` ▸ {check}")
    if missing:
        return Check(name, False,
                     "cache root-cause claim(s) rendered with no cross-run cache distribution "
                     "(cache_dist) to back them: " + "; ".join(missing))
    if n == 0:
        return Check(name, True, "no rendered cache root-cause claim in this report", skipped=True)
    return Check(name, True, f"all {n} rendered cache claim(s) carry a cross-run distribution")


