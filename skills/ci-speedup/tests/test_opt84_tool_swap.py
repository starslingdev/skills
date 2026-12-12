"""OPT84 — A slow step on the long pole runs a tool that has a native drop-in.

Engine half: the scan facts it reads (`scan._read_type_aware_lint`'s
`tool_versions`, `config_files`, `eslint_config_facts`), the shared command
resolver (`collect_runs._resolve_run_leaves`, which OPT82 also calls through),
and the detector (`collect_runs._detect_opt84_tool_swap`): one fixture per
shape, every gate, and the finding stamp the renderer and verifier build on.
"""
from __future__ import annotations

import inspect
import json
import sys
from pathlib import Path

import pytest

_SKILL_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_SKILL_DIR / "scripts"))
import collect_runs as cr  # noqa: E402
import scan  # noqa: E402

_WF = ".github/workflows/lint.yml"
_STEP = "Run lint and format checks"


# ---- fixtures ----------------------------------------------------------------

def _doc(step, *, job_defaults=None, wf_defaults=None, wrap_parallel=False):
    target = {"name": _STEP, **step}
    if wrap_parallel:
        target = {"parallel": [target, {"name": "Spell check", "run": "npx cspell ."}]}
    job = {"name": "Lint", "runs-on": "ubuntu-latest",
           "steps": [{"uses": "actions/checkout@v4"}, {"run": "pnpm install"}, target]}
    if job_defaults:
        job["defaults"] = {"run": job_defaults}
    doc = {"name": "Lint", "on": "pull_request", "jobs": {"lint": job}}
    if wf_defaults:
        doc["defaults"] = {"run": wf_defaults}
    return doc


def _pole(step_p50=52.0, job_p50=162.0, category="scan", step=_STEP):
    # The install step stays under the 20s floor: the install row (pinned in
    # test_opt84_bun_install.py) is not what these fixtures exercise.
    rest = round(job_p50 - step_p50 - 5.0 - 15.0, 1)
    return {"check": "Lint", "workflow_file": _WF, "job": "Lint", "job_p50_s": job_p50,
            "steps": [{"step": step, "category": category, "p50_s": step_p50},
                      {"step": "Run pnpm install", "category": "install", "p50_s": 15.0},
                      {"step": "Wait for runner", "category": "other", "p50_s": rest},
                      {"step": "Set up job", "category": "setup", "p50_s": 5.0}]}


def _config(path="eslint.config.js", **kw):
    c = {"path": path, "dir": path.rsplit("/", 1)[0] if "/" in path else "",
         "format": "flat", "type_aware": "off", "type_aware_evidence": [],
         "unresolved": [], "presets": [], "rules": [], "rule_unresolved": [],
         "custom_rules": [], "unresolved_imports": [], "sets_off": False,
         "root": False, "shared_configs": []}
    c.update(kw)
    return c


_NO_FACTS = {"plugins": [], "local_rules": False, "exhaustive_deps": False}


def _block(scripts=None, tool_versions=None, configs=None, facts=None,
           unreadable_pkgs=(), eslint_unreadable=(), truncated=False):
    return scan._tal_block(
        configs=[_config()] if configs is None else configs,
        unreadable=list(eslint_unreadable),
        truncated=truncated,
        package_scripts={"": {}} if scripts is None else scripts,
        package_scripts_unreadable=list(unreadable_pkgs),
        tool_versions=({"": {"eslint": "^9.10.0", "prettier": "^3.3.0",
                             "typescript": "^5.6.2"}}
                       if tool_versions is None else tool_versions),
        eslint_config_facts=({"eslint.config.js": dict(_NO_FACTS)}
                             if facts is None else facts))


def _run(step, *, pole=None, block=None, opt82=None, doc=None, poles=None):
    withheld: dict[str, int] = {}
    cands: list[dict] = []
    out = cr._detect_opt84_tool_swap(
        poles if poles is not None else [pole or _pole()],
        {_WF: doc if doc is not None else _doc(step)},
        _block() if block is None else block, opt82 or [], 40,
        withheld=withheld, withheld_candidates=cands)
    return out, withheld, cands


_MASTRA = {"": {"lint": "eslint . && prettier --check ."}}


def _rows(f):
    return [t["row"] for t in f["tool_swap"]["tools"]]


def _tool(f, row):
    return next(t for t in f["tool_swap"]["tools"] if t["row"] == row)


def _held(cands, gate):
    return [{"workflow_file": _WF, "job": "Lint", "gate": gate, "step": _STEP}] == cands


@pytest.mark.parametrize(("command", "scripts"), [
    ("vitest run", {}),
    ("npx vitest --run", {}),
    ("npx jest --ci", {}),
    ("pnpm run test:unit", {"test:unit": "vitest run"}),
    # Watch mode switched OFF is a single run, the usual CI spelling.
    ("jest --ci --watchAll=false", {}),
    ("npx vitest run --watch=false", {}),
    # `-w` is Jest's --maxWorkers, not watch mode.
    ("jest -w 2", {}),
])
def test_opt84_measured_test_step_always_runs_both(command, scripts):
    out, _, _ = _run({"run": command}, pole=_pole(60, 200, "test"),
                     block=_block(scripts={"": scripts}))
    assert len(out) == 1
    finding = out[0]
    tool = _tool(finding, "test")
    assert tool["fit"] == "dual-run"
    assert tool["target"] == "bun test"
    assert "changes the runtime under test" in " ".join(tool["fit_reasons"])
    assert finding["risk"] == "HIGH"
    assert finding["tool_swap"]["ceiling_s"] == 60
    assert finding["runner_min_saving"] is None


@pytest.mark.parametrize(("command", "seconds", "category", "gate"), [
    ("vitest run", 19, "test", "no_candidate_step"),
    ("vitest run", 29, "test", "no_candidate_step"),
    ("vitest", 60, "test", "tool_not_in_table"),
    ("jest --listTests", 60, "test", "tool_not_in_table"),
    ("vitest run; bun test", 60, "test", "target_already_in_use"),
    ("bun test", 60, "test", "target_already_in_use"),
    # Commands that run no tests: a cache wipe, a config wizard, watch mode.
    ("jest --clearCache", 60, "test", "tool_not_in_table"),
    ("npx jest --init", 60, "test", "tool_not_in_table"),
    ("vitest run --clearCache", 60, "test", "tool_not_in_table"),
    ("vitest run -w", 60, "test", "tool_not_in_table"),
    ("jest --watch=true", 60, "test", "tool_not_in_table"),
])
def test_opt84_measured_test_step_withholds_ineligible_swaps(command, seconds, category, gate):
    out, verdicts, _ = _run({"run": command}, pole=_pole(seconds, 200, category))
    assert not out
    assert verdicts.get(gate) == 1


# ---- OPT82 keeps its results through the shared resolver ------------------------

# The byte-identity replay of every OPT82 resolver and detector call against the
# pre-refactor engine is maintainer data: maintainers/ci-speedup/tests/
# test_opt82_resolver_snapshot.py, regenerated by record_opt82_resolver_snapshot.py.


def test_opt82_resolver_calls_through_the_shared_leaf_resolver():
    assert "_resolve_run_leaves(" in inspect.getsource(cr._opt82_resolve_lint)


# ---- the shared resolver ---------------------------------------------------------

def test_resolver_returns_every_leaf_through_package_scripts():
    res = cr._resolve_run_leaves("pnpm lint", "", _MASTRA)
    assert [lf["command"] for lf in res.leaves] == ["eslint .", "prettier --check ."]
    assert all(lf["chain"] == ["pnpm run lint"] for lf in res.leaves)
    assert all(lf["runner"] == "pnpm exec" for lf in res.leaves)
    assert res.unresolved == []


def test_resolver_splits_on_every_separator_and_unwraps_runners():
    res = cr._resolve_run_leaves("npx eslint . || true; pnpm exec prettier -c .\n"
                                 "yarn tsc --noEmit | tee out", "", {"": {}})
    assert [lf["command"] for lf in res.leaves] == [
        "eslint .", "true", "prettier -c .", "tsc --noEmit", "tee out"]


@pytest.mark.parametrize("cmd,scripts,unreadable,kind", [
    ("npx nx format:check --all", {"": {}}, (), "delegated"),
    ("node ./script/lint.js", {"": {}}, (), "delegated"),
    ("pnpm run missing", {"": {}}, (), "script"),
    ("pnpm lint", {}, ("",), "package_json"),
    ("pnpm ${{ matrix.task }}", {"": {}}, (), "expression"),
    ("cd $DIR && pnpm lint", _MASTRA, (), "cd"),
])
def test_resolver_records_what_it_cannot_follow(cmd, scripts, unreadable, kind):
    res = cr._resolve_run_leaves(cmd, "", scripts, frozenset(unreadable))
    assert [u["kind"] for u in res.unresolved][:1] == [kind], res.unresolved
    assert all(u.get("reason") for u in res.unresolved)


def test_an_undeclared_package_manager_name_runs_the_binary_when_the_scripts_were_read():
    # pnpm / yarn / bun run the binary when no script of that name exists
    for cmd in ("pnpm vitest run", "pnpm prettier --check ."):
        res = cr._resolve_run_leaves(cmd, "", {"": {}})
        assert [lf["command"] for lf in res.leaves] == [cmd] and res.unresolved == []
    # no package.json read at or above the directory: what runs is unknown
    res = cr._resolve_run_leaves("pnpm vitest run", "", {})
    assert [u["kind"] for u in res.unresolved] == ["script"] and res.leaves == []
    # an ancestor package.json defines it: a script this read does not follow
    res = cr._resolve_run_leaves("pnpm vitest run", "pkg", {"": {"vitest": "x"}})
    assert [u["kind"] for u in res.unresolved] == ["script"] and res.leaves == []


def test_resolver_stops_at_the_depth_cap():
    scripts = {"": {f"s{i}": f"pnpm s{i + 1}" for i in range(8)}}
    res = cr._resolve_run_leaves("pnpm s0", "", scripts)
    assert [u["kind"] for u in res.unresolved] == ["script"]


# ---- the scan facts ------------------------------------------------------------

def _repo(tmp_path, pkg, files=None):
    (tmp_path / "package.json").write_text(json.dumps(pkg))
    for name, text in (files or {}).items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return tmp_path


def test_scan_records_tool_versions_and_config_files(tmp_path):
    root = _repo(tmp_path, {
        "scripts": {"lint": "eslint ."},
        "dependencies": {"next": "15.1.0", "react": "19.0.0"},
        "devDependencies": {"eslint": "^9.10.0", "prettier": "^3.3.0",
                            "typescript": "^5.6.2", "oxlint": {"bad": 1}}},
        {"eslint.config.js": "export default [];\n", ".prettierrc.json": "{}",
         "next.config.mjs": "export default {};\n", "babel.config.js": "",
         "README.md": ""})
    block = scan._read_type_aware_lint(root)
    assert block["tool_versions"] == {"": {"typescript": "^5.6.2", "prettier": "^3.3.0",
                                           "eslint": "^9.10.0", "next": "15.1.0"}}
    assert block["config_files"] == {"": [".prettierrc.json", "babel.config.js",
                                          "next.config.mjs"]}
    # The existing fields are untouched.
    assert block["eslint_versions"] == {"": "^9.10.0"}
    assert block["package_scripts"] == {"": {"lint": "eslint ."}}


def test_scan_records_eslint_config_fit_facts(tmp_path):
    cfg = ("import react from 'eslint-plugin-react';\n"
           "import tailwind from 'eslint-plugin-tailwindcss';\n"
           "import local from './tools/eslint-rules/plugin.js';\n"
           "export default [{ plugins: { react, tailwind, local },\n"
           "  rules: { 'react-hooks/exhaustive-deps': 'error' } }];\n")
    block = scan._read_type_aware_lint(_repo(tmp_path, {}, {"eslint.config.js": cfg}))
    facts = block["eslint_config_facts"]["eslint.config.js"]
    assert {"react", "tailwindcss"} <= set(facts["plugins"])
    assert facts["local_rules"] is True and facts["exhaustive_deps"] is True


def test_scan_records_plain_config_without_fit_facts(tmp_path):
    cfg = "import js from '@eslint/js';\nexport default [js.configs.recommended];\n"
    block = scan._read_type_aware_lint(_repo(tmp_path, {}, {"eslint.config.js": cfg}))
    assert block["eslint_config_facts"]["eslint.config.js"] == _NO_FACTS


def test_scan_block_defaults_are_in_the_one_shape_definition():
    b = scan._tal_block()
    assert b["tool_versions"] == {} and b["config_files"] == {}
    assert b["eslint_config_facts"] == {}


def test_scan_lists_opt84_as_a_routed_structural_pattern():
    src = inspect.getsource(scan.scan)
    assert '"OPT84"' in src.split("structural_without_detector")[0]


# ---- firing shapes ---------------------------------------------------------------

def test_mastra_one_step_two_tools_one_finding_with_the_step_as_ceiling():
    out, withheld, cands = _run({"run": "pnpm lint"}, block=_block(scripts=_MASTRA))
    assert len(out) == 1, withheld
    f = out[0]
    ts = f["tool_swap"]
    assert ts["kind"] == "opt84_tool_swap"
    assert _rows(f) == ["eslint", "prettier"]
    assert ts["resolved_leaves"] == ["eslint .", "prettier --check ."]
    assert ts["command"] == "pnpm lint" and ts["step"] == _STEP
    assert ts["ceiling_s"] == 52.0 and ts["step_p50_s"] == 52.0
    assert ts["split_unknown"] is True
    assert ts["ceiling_basis"] == cr._OPT84_CEILING_BASIS
    assert ts["share"] == round(52.0 / 162.0, 4)
    assert ts["min_share"] == cr._OPT84_MIN_SHARE and ts["min_step_s"] == cr._OPT84_MIN_STEP_S
    assert ts["job"] == "Lint" and ts["yaml_job"] == "lint" and ts["workflow_file"] == _WF
    assert ts["pole_check"] == "Lint" and ts["job_p50_s"] == 162.0
    assert ts["category"] == "scan" and ts["working_directory"] == ""
    assert _tool(f, "eslint")["fit"] == "drop-in"
    assert _tool(f, "eslint")["target"] == "oxlint"
    assert _tool(f, "prettier")["target"] == "oxfmt"
    assert _tool(f, "eslint")["source_version"] == "^9.10.0"
    assert f["severity"] == "HIGH" and f["risk"] == "HIGH"
    assert f["pattern"] == "OPT84" and f["id"] == "f41"
    assert f["pattern_class"] == "structural" and f["sizing_basis"] == "uncredited"
    assert f["realization"] == "none"
    assert withheld == {} and cands == []


def test_the_ceiling_is_never_a_saving():
    out, _w, _c = _run({"run": "pnpm lint"}, block=_block(scripts=_MASTRA))
    f = out[0]
    assert f["wall_clock_p50_s"] is None and f["runner_min_saving"] is None
    assert "OPT84" not in cr._SIZING
    assert cr._RM_DOOR_OVERRIDES["OPT84"][0] == cr._RM_DOOR_NOT_DERIVABLE
    assert "uncredited" in f["size_note"] and "CEILING" in f["size_note"]


def test_every_tool_carries_two_benchmark_commands_and_docs():
    out, _w, _c = _run({"run": "pnpm lint"}, block=_block(scripts=_MASTRA))
    for t in out[0]["tool_swap"]["tools"]:
        assert len(t["benchmark_commands"]) == 2
        assert all(c.startswith("(time ") for c in t["benchmark_commands"])
        assert t["target"].split()[0] in t["benchmark_commands"][1]
        assert t["docs_url"] == cr._OPT84_DOCS[t["row"]]["docs_url"]
        assert t["leaf_command"] and t["source_tool"]
        assert isinstance(t["fit_reasons"], list)


def test_published_range_is_stamped_per_tool_as_the_catalog_states_it():
    out, _w, _c = _run({"run": "pnpm lint && npx tsc --noEmit"},
                       block=_block(scripts=_MASTRA))
    got = {t["row"]: t["published_range"] for t in out[0]["tool_swap"]["tools"]}
    assert got == {"eslint": "~8-20×", "prettier": "~4-30×",
                   "tsc": "8-12× (vendor-stated)"}


def test_docs_table_points_at_the_target_tools_own_pages():
    d = cr._OPT84_DOCS
    assert set(d) == {"prettier", "eslint", "tsc", "install", "test", "oxlint"}
    assert d["test"]["docs_url"] == "https://bun.com/docs/test"
    assert d["oxlint"]["docs_url"] == "https://bun.com/docs/lint"
    assert d["install"]["docs_url"].startswith("https://bun.com/docs/")
    assert d["prettier"]["docs_url"].startswith("https://oxc.rs/")
    assert d["eslint"]["docs_url"].startswith("https://oxc.rs/")
    assert d["tsc"]["docs_url"].startswith("https://devblogs.microsoft.com/typescript/")


def test_guardrail_and_rollout_are_one_sentence_each():
    out, _w, _c = _run({"run": "pnpm lint"}, block=_block(scripts=_MASTRA))
    for key in ("guardrail", "rollout"):
        text = out[0][key]
        assert text.endswith(".") and ". " not in text, text


def test_contract_names():
    assert cr._OPT84_TITLE == ("A Slow Step on the Long Pole Runs a Tool That Has a "
                               "Native Drop-in")
    assert cr._OPT84_FIX_STRATEGY == "slow-tool-on-pole-has-native-drop-in"
    assert cr._OPT84_WITHHELD_DOC_KEY == "opt84_withheld_candidates"
    assert cr._OPT84_MIN_STEP_S == 20.0 and cr._OPT84_MIN_SHARE == 0.0


@pytest.mark.parametrize("run", ["npx prettier --check .", "prettier -c src",
                                 "pnpm exec prettier --list-different .",
                                 "npx prettier -l .", "npx pretty-quick --check"])
def test_tauri_prettier_check_is_the_prettier_row(run):
    out, withheld, _c = _run({"run": run})
    assert len(out) == 1, withheld
    f = out[0]
    assert _rows(f) == ["prettier"]
    assert _tool(f, "prettier")["fit"] == "drop-in"
    assert _tool(f, "prettier")["source_version"] == "^3.3.0"
    assert f["tool_swap"]["split_unknown"] is False
    assert f["severity"] == "MEDIUM" and f["risk"] == "MEDIUM"


def test_prettier_write_is_not_in_the_table():
    out, withheld, cands = _run({"run": "npx prettier --write ."})
    assert out == [] and withheld == {"tool_not_in_table": 1} and cands == []


@pytest.mark.parametrize("run", ["npx tsc --noEmit", "tsc -p tsconfig.json --noEmit",
                                 "pnpm exec tsc --project web --noEmit"])
def test_tsc_noemit_with_typescript_5_is_the_tsc_row(run):
    out, withheld, _c = _run({"run": run})
    assert len(out) == 1, withheld
    t = _tool(out[0], "tsc")
    assert t["fit"] == "drop-in" and t["source_version"] == "^5.6.2"
    assert t["typescript6_alias_needed"] is False
    assert out[0]["severity"] == "MEDIUM"


def _collect_configured_typecheck(monkeypatch, tmp_path, run, configs):
    import test_hook_duplication as fixture

    root = tmp_path / "checkout"
    root.mkdir()
    yaml = (fixture._WORKFLOW_TEXT.replace("pnpm tsc --noEmit", run)
            .replace("run: pnpm lint", "run: ruff check ."))
    _repo(root, {"devDependencies": {"typescript": "^5.6.2"},
                 "scripts": {"typecheck": "tsc -p tsconfig.json"}},
          {fixture._WORKFLOW: yaml, **configs})
    monkeypatch.setattr(cr, "GhClient", fixture._Client)
    monkeypatch.setattr(cr, "_root_is_clone_of", lambda *_: True)
    monkeypatch.setattr(cr, "_workflows_are_dirty", lambda *_: False)
    doc = scan.scan(root, _SKILL_DIR / "references/patterns")
    doc.update(repo="o/r", skill_commit_sha="installed:unversioned")
    doc = cr.collect(doc, "o/r", max_runs=2, shallow_runs=2, root=root)
    report = fixture.bp.render(doc, captured_at="2026-11-18T00:00:00Z")
    assert fixture.bp._LAST_CLAIMS is not None
    findings_path = tmp_path / "findings.json"
    report_path = tmp_path / "report.md"
    findings_path.write_text(json.dumps(doc), encoding="utf-8")
    report_path.write_text(report, encoding="utf-8")
    report_path.with_name("report.md.claims.json").write_text(
        json.dumps(fixture.bp._LAST_CLAIMS.to_json()), encoding="utf-8")
    failed = [(c.name, c.detail) for c in fixture.vr.run_checks(
        report, report_path, findings_path, skill_repo=None) if not c.ok and not c.skipped]
    assert not failed, failed
    return doc, report


@pytest.mark.parametrize("run", ["tsc", "tsc -p tsconfig.json", "npm run typecheck",
                                 "pnpm run typecheck", "yarn run typecheck"])
def test_opt84_collects_a_tsc_step_with_no_emit_in_inherited_config(monkeypatch, tmp_path, run):
    doc, report = _collect_configured_typecheck(monkeypatch, tmp_path, run, {
        "tsconfig.json": '{ "extends": "./config/base", }',
        "config/base.json": '{ // This project type-checks without building.\n'
                            '"compilerOptions": { "noEmit": true, } }',
    })
    swaps = [f for f in doc["findings"] if f.get("pattern") == "OPT84"]
    assert len(swaps) == 1, doc["opt84_withheld_by_gate"]
    assert _tool(swaps[0], "tsc")["fit"] == "drop-in"
    assert swaps[0]["tool_swap"]["ceiling_s"] == 50.0
    assert "TypeScript 7" in report


def test_opt84_lists_the_reason_for_each_dropped_step(monkeypatch, tmp_path):
    doc, report = _collect_configured_typecheck(monkeypatch, tmp_path, "tsc", {
        "tsconfig.json": '{"compilerOptions": {"noEmit": false}}',
    })
    assert not any(f.get("pattern") == "OPT84" for f in doc["findings"])
    row = next((ln for ln in report.splitlines() if "| tool swap: held back |" in ln), "")
    assert "(Typecheck): tsc emits" in row
    assert "(Lint): the replacement tool is already in use" in row


def test_opt84_card_states_the_monthly_runner_minute_ceiling(monkeypatch, tmp_path):
    doc, report = _collect_configured_typecheck(
        monkeypatch, tmp_path, "tsc --noEmit", {})
    finding = next(f for f in doc["findings"] if f.get("pattern") == "OPT84")
    assert finding["runner_min_saving"] is None
    assert "runner-minute saving: at most 1.7 min/mo" in report


@pytest.mark.parametrize("run", ["tsc -b", "tsc --build ."])
def test_opt84_build_mode_requires_no_emit_in_every_project(monkeypatch, tmp_path, run):
    doc, _report = _collect_configured_typecheck(monkeypatch, tmp_path, run, {
        "tsconfig.json": '{"compilerOptions":{"noEmit":true},"references":[{"path":"./work"}]}',
        "work/tsconfig.json": '{"extends":"../base.json"}',
        "base.json": '{"compilerOptions":{"noEmit":true}}',
    })
    assert any(f.get("pattern") == "OPT84" for f in doc["findings"]), doc["opt84_withheld_by_gate"]


@pytest.mark.parametrize(("contents", "gate"), [
    ('{"compilerOptions":{"noEmit":false}}', "tsc_emits_not_in_v1"),
    ('{"extends":"./unknown"}', "typescript_project_unreadable"),
    ('{"compilerOptions":{"noEmit":true},"references":[{"path":".."}]}',
     "typescript_project_unreadable"),
])
def test_opt84_build_mode_withholds_unproven_references(monkeypatch, tmp_path, contents, gate):
    doc, _report = _collect_configured_typecheck(monkeypatch, tmp_path, "tsc -b", {
        "tsconfig.json": '{"compilerOptions":{"noEmit":true},"references":[{"path":"./work"}]}',
        "work/tsconfig.json": contents,
    })
    assert not any(f.get("pattern") == "OPT84" for f in doc["findings"])
    assert doc["opt84_withheld_by_gate"][gate] == 1


def test_opt84_vue_typecheck_preserves_vue_coverage(monkeypatch, tmp_path):
    doc, report = _collect_configured_typecheck(monkeypatch, tmp_path, "vue-tsc --noEmit", {})
    swaps = [f for f in doc["findings"] if f.get("pattern") == "OPT84"]
    assert len(swaps) == 1, doc["opt84_withheld_by_gate"]
    assert _tool(swaps[0], "tsc")["fit"] == "dual-run"
    assert ".vue" in report and "Vue-compatible" in report


@pytest.mark.parametrize("run", ["pnpm turbo run typecheck", "npx nx run-many -t typecheck",
                                 "npx nx run work:typecheck"])
def test_opt84_resolves_typecheck_projects_behind_task_runners(monkeypatch, tmp_path, run):
    doc, _ = _collect_configured_typecheck(monkeypatch, tmp_path, run, {
        "tsconfig.json": '{"compilerOptions":{"noEmit":true}}',
        "work/package.json": '{"name":"work","scripts":{"typecheck":"tsc"}}',
        "work/project.json": '{"name":"work","targets":{"typecheck":'
                             '{"executor":"nx:run-script","options":{"script":"typecheck"}}}}',
        "work/tsconfig.json": '{"compilerOptions":{"noEmit":true}}',
    })
    assert any(f.get("pattern") == "OPT84" for f in doc["findings"]), doc["opt84_withheld_by_gate"]


@pytest.mark.parametrize(("run", "configs"), [
    ("tsc", {}),
    ("tsc", {"tsconfig.json": '{"extends": "./missing", "compilerOptions": {"noEmit": true}}'}),
    ("tsc", {"tsconfig.json": '{"compilerOptions": {"noEmit": true}} /* unclosed'}),
    ("tsc", {"tsconfig.json": '{"extends": "./tsconfig.json"}'}),
    ("tsc", {"tsconfig.json": '{"extends": "@tsconfig/node20/tsconfig.json"}'}),
    ("tsc -p ../tsconfig.json", {"tsconfig.json": '{"compilerOptions": {"noEmit": true}}'}),
])
def test_opt84_withholds_when_a_project_cannot_be_resolved(monkeypatch, tmp_path, run, configs):
    doc, report = _collect_configured_typecheck(monkeypatch, tmp_path, run, configs)
    assert not any(f.get("pattern") == "OPT84" for f in doc["findings"])
    assert doc["opt84_withheld_by_gate"]["typescript_project_unreadable"] == 1
    assert "(Typecheck): the TypeScript project configuration or one of its bases" in report


@pytest.mark.parametrize("run", ["tsc --noEmit false", "tsc src/index.ts", "vue-tsc"])
def test_opt84_does_not_extend_to_other_tsc_modes(monkeypatch, tmp_path, run):
    doc, _report = _collect_configured_typecheck(monkeypatch, tmp_path, run, {
        "tsconfig.json": '{"compilerOptions": {"noEmit": true}}',
    })
    assert not any(f.get("pattern") == "OPT84" for f in doc["findings"])


@pytest.mark.parametrize("run", ["pnpm turbo run typecheck", "npx nx run-many -t typecheck"])
def test_opt84_withholds_when_any_task_runner_project_is_unreadable(monkeypatch, tmp_path, run):
    doc, _report = _collect_configured_typecheck(monkeypatch, tmp_path, run, {
        "work/package.json": '{"scripts": {"typecheck": "tsc"}}',
        "work/tsconfig.json": '{"compilerOptions": {"noEmit": true}}',
    })
    assert not any(f.get("pattern") == "OPT84" for f in doc["findings"])
    assert doc["opt84_withheld_by_gate"]["typescript_project_unreadable"] == 1


def test_opt84_withholds_a_computed_turbo_package_selection(monkeypatch, tmp_path):
    doc, _ = _collect_configured_typecheck(
        monkeypatch, tmp_path, 'pnpm turbo run typecheck --filter "$PACKAGE"', {
            "tsconfig.json": '{"compilerOptions":{"noEmit":true}}',
            "work/package.json": '{"scripts":{"typecheck":"tsc"}}',
            "work/tsconfig.json": '{"compilerOptions":{"noEmit":true}}',
        })
    assert not any(f.get("pattern") == "OPT84" for f in doc["findings"])
    assert doc["opt84_withheld_by_gate"]["delegated_script_unresolved"] == 1


@pytest.mark.parametrize("configs", [
    # Nx runs the project.json target, not the package.json script of that name.
    {"work/project.json": '{"name":"work","targets":{"typecheck":{"executor":'
                          '"nx:run-commands","options":{"command":"tsc -p tsconfig.lib.json"}}}}'},
    {"work/project.json": '{"name":"work","targets":{"typecheck":{"command":"tsc -b"}}}'},
    {"work/project.json": "{ not json"},
    # A package.json "nx" block can redefine the target too.
    {"work/package.json": '{"name":"work","scripts":{"typecheck":"tsc"},'
                          '"nx":{"targets":{"typecheck":{"command":"tsc -p tsconfig.lib.json"}}}}'},
    # Plugins infer targets (a TypeScript plugin infers `typecheck`) this read cannot see.
    {"nx.json": '{"plugins":["@nx/js/typescript"]}'},
    {"nx.json": '{"targetDefaults":{"typecheck":{"command":"tsc -p tsconfig.lib.json"}}}'},
    {"nx.json": "{ not json"},
])
def test_opt84_withholds_an_nx_task_whose_target_is_not_the_script(monkeypatch, tmp_path,
                                                                   configs):
    doc, _ = _collect_configured_typecheck(
        monkeypatch, tmp_path, "npx nx run-many -t typecheck", {
            "tsconfig.json": '{"compilerOptions":{"noEmit":true}}',
            "work/package.json": '{"name":"work","scripts":{"typecheck":"tsc"}}',
            "work/tsconfig.json": '{"compilerOptions":{"noEmit":true}}',
            "work/tsconfig.lib.json": '{"compilerOptions":{"noEmit":false}}',
            **configs,
        })
    assert not any(f.get("pattern") == "OPT84" for f in doc["findings"])
    assert doc["opt84_withheld_by_gate"]["delegated_script_unresolved"] == 1


def test_opt84_reads_an_nx_script_target_with_plain_nx_config(monkeypatch, tmp_path):
    doc, _ = _collect_configured_typecheck(
        monkeypatch, tmp_path, "npx nx run-many -t typecheck", {
            "nx.json": '{"targetDefaults":{"build":{"dependsOn":["^build"]}}}',
            "tsconfig.json": '{"compilerOptions":{"noEmit":true}}',
            "work/package.json": '{"name":"work","scripts":{"typecheck":"tsc"}}',
            "work/project.json": '{"name":"work","targets":{"build":{"command":"vite build"}}}',
            "work/tsconfig.json": '{"compilerOptions":{"noEmit":true}}',
        })
    assert any(f.get("pattern") == "OPT84" for f in doc["findings"]), doc["opt84_withheld_by_gate"]


def test_opt84_respects_an_override_to_emit(monkeypatch, tmp_path):
    doc, _report = _collect_configured_typecheck(monkeypatch, tmp_path, "tsc -p types", {
        "types/tsconfig.json": '{"extends": ["../base", "./build.json"]}',
        "base.json": '{"compilerOptions": {"noEmit": true}}',
        "types/build.json": '{"compilerOptions": {"noEmit": false}}',
    })
    assert not any(f.get("pattern") == "OPT84" for f in doc["findings"])
    assert doc["opt84_withheld_by_gate"]["tsc_emits_not_in_v1"] == 1


def test_tsc_project_child_can_override_no_emit_to_false(tmp_path):
    _repo(tmp_path, {}, {
        "tsconfig.json": '{"extends": "./base", "compilerOptions": {"noEmit": false}}',
        "base.json": '{"compilerOptions": {"noEmit": true}}',
    })
    assert cr.project_no_emit(tmp_path, "", None) is False


def test_opt84_collects_a_child_no_emit_over_an_uninstalled_package_base(monkeypatch, tmp_path):
    # The child's own option wins over every base, so a package base that is
    # not installed in the checkout does not make the result unknown.
    doc, report = _collect_configured_typecheck(monkeypatch, tmp_path, "tsc", {
        "tsconfig.json": '{"extends": "@tsconfig/node20/tsconfig.json",'
                         ' "compilerOptions": {"noEmit": true}}',
    })
    swaps = [f for f in doc["findings"] if f.get("pattern") == "OPT84"]
    assert len(swaps) == 1, doc["opt84_withheld_by_gate"]
    assert "TypeScript 7" in report


def test_opt84_reads_no_emit_from_an_installed_package_base(monkeypatch, tmp_path):
    doc, _report = _collect_configured_typecheck(monkeypatch, tmp_path, "tsc", {
        "tsconfig.json": '{"extends": "@acme/tsconfig"}',
        "node_modules/@acme/tsconfig/package.json": '{"name": "@acme/tsconfig"}',
        "node_modules/@acme/tsconfig/tsconfig.json": '{"compilerOptions": {"noEmit": true}}',
    })
    assert len([f for f in doc["findings"] if f.get("pattern") == "OPT84"]) == 1, \
        doc["opt84_withheld_by_gate"]


@pytest.mark.parametrize(("extends", "files", "want"), [
    # A bare package: its package.json `tsconfig` field, else tsconfig.json.
    ("cfg", {"package.json": '{"name": "cfg", "tsconfig": "base.json"}',
             "base.json": '{"compilerOptions": {"noEmit": false}}',
             "tsconfig.json": '{"compilerOptions": {"noEmit": true}}'}, False),
    ("cfg", {"package.json": '{"name": "cfg"}',
             "tsconfig.json": '{"compilerOptions": {"noEmit": true}}'}, True),
    ("@scope/cfg", {"package.json": '{"name": "@scope/cfg"}',
                    "tsconfig.json": '{"compilerOptions": {"noEmit": true}}'}, True),
    # A subpath, with `.json` added when the bare file is absent.
    ("cfg/strict", {"strict.json": '{"compilerOptions": {"noEmit": true}}'}, True),
    # `exports` takes precedence over both and is not modeled: unknown.
    ("cfg", {"package.json": '{"name": "cfg", "exports": {".": "./tsconfig.json"}}',
             "tsconfig.json": '{"compilerOptions": {"noEmit": true}}'}, None),
    # Not installed, or installed without the named file: unknown.
    ("other", {"tsconfig.json": '{"compilerOptions": {"noEmit": true}}'}, None),
    ("cfg/missing", {"tsconfig.json": '{"compilerOptions": {"noEmit": true}}'}, None),
    # A base that sets nothing leaves the default (emit).
    ("cfg", {"tsconfig.json": '{"compilerOptions": {"strict": true}}'}, False),
])
def test_tsc_project_resolves_package_bases_from_node_modules(tmp_path, extends, files, want):
    pkg = "@scope/cfg" if extends.startswith("@scope/") else "cfg"
    _repo(tmp_path, {}, {"tsconfig.json": json.dumps({"extends": extends}),
                         **{f"node_modules/{pkg}/{k}": v for k, v in files.items()}})
    assert cr.project_no_emit(tmp_path, "", None) is want


def test_tsc_project_climbs_to_an_ancestor_node_modules(tmp_path):
    _repo(tmp_path, {}, {
        "packages/app/tsconfig.json": '{"extends": "cfg/base.json"}',
        "node_modules/cfg/base.json": '{"compilerOptions": {"noEmit": true}}',
    })
    assert cr.project_no_emit(tmp_path, "packages/app", None) is True


def test_tsc_project_later_relative_base_overrides_an_unknown_package_base(tmp_path):
    _repo(tmp_path, {}, {
        "tsconfig.json": '{"extends": ["missing-pkg", "./local.json"]}',
        "local.json": '{"compilerOptions": {"noEmit": true}}',
    })
    assert cr.project_no_emit(tmp_path, "", None) is True
    (tmp_path / "local.json").write_text('{"compilerOptions": {}}')
    assert cr.project_no_emit(tmp_path, "", None) is None


def test_tsc_project_malformed_installed_base_fails_closed(tmp_path):
    _repo(tmp_path, {}, {
        "tsconfig.json": '{"extends": "cfg", "compilerOptions": {"noEmit": true}}',
        "node_modules/cfg/tsconfig.json": '{"compilerOptions": ',
    })
    assert cr.project_no_emit(tmp_path, "", None) is None


def test_tsc_project_cannot_follow_a_symlink_out_of_the_checkout(tmp_path):
    root = tmp_path / "checkout"
    root.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text('{"compilerOptions": {"noEmit": true}}', encoding="utf-8")
    try:
        (root / "tsconfig.json").symlink_to(outside)
    except OSError:
        pytest.skip("this filesystem cannot create a symlink")
    assert cr.project_no_emit(root, "", None) is None


def test_tsc_row_needs_the_typescript6_alias_when_any_eslint_config_is_type_aware():
    block = _block(configs=[_config(), _config("web/eslint.config.js", type_aware="on")])
    out, _w, _c = _run({"run": "npx tsc --noEmit"}, block=block)
    assert _tool(out[0], "tsc")["typescript6_alias_needed"] is True


def test_tsc_already_on_typescript_7_is_silent():
    block = _block(tool_versions={"": {"typescript": "^7.0.2"}})
    out, withheld, cands = _run({"run": "npx tsc --noEmit"}, block=block)
    assert out == [] and withheld == {"target_already_in_use": 1} and cands == []


@pytest.mark.parametrize("run", ["npx tsc src/index.ts", "tsc --build --noEmit"])
def test_emitting_tsc_is_a_v1_verdict(run):
    out, withheld, cands = _run({"run": run})
    assert out == [] and withheld == {"tsc_emits_not_in_v1": 1} and cands == []


def test_tsc_build_is_held_when_its_config_cannot_be_read():
    out, withheld, cands = _run({"run": "tsc -b"})
    assert out == [] and withheld == {"typescript_project_unreadable": 1}
    assert _held(cands, "typescript_project_unreadable")


@pytest.mark.parametrize("tv", [{"": {"eslint": "^9"}}, {"": {"typescript": "workspace:*"}},
                                {"": {"typescript": "catalog:"}}])
def test_tsc_with_an_unreadable_typescript_version_is_held_back(tv):
    out, withheld, cands = _run({"run": "npx tsc --noEmit"}, block=_block(tool_versions=tv))
    assert out == [] and withheld == {"typescript_version_unreadable": 1}
    assert _held(cands, "typescript_version_unreadable")


def test_mastodon_oxfmt_already_in_use_leaves_only_the_eslint_row_as_dual_run():
    scripts = {"": {"lint": "eslint --cache .", "format:check": "oxfmt --check"}}
    facts = {"eslint.config.js": {"plugins": ["jsx-a11y", "react"], "local_rules": False,
                                  "exhaustive_deps": False}}
    out, withheld, _c = _run({"run": "pnpm format:check && pnpm lint"},
                             block=_block(scripts=scripts, facts=facts))
    assert len(out) == 1, withheld
    f = out[0]
    assert _rows(f) == ["eslint"]
    t = _tool(f, "eslint")
    assert t["fit"] == "dual-run" and any("react" in r for r in t["fit_reasons"])
    assert "--cache" not in t["benchmark_commands"][0]
    assert f["tool_swap"]["split_unknown"] is False


def test_eslint_beside_oxlint_is_already_swapped():
    # The ESLint row stays silenced; the oxlint row (oxlint -> bun lint, #574)
    # is what the step reports now.
    out, withheld, _c = _run({"run": "npx oxlint . && npx eslint ."})
    assert len(out) == 1 and withheld == {}, withheld
    assert _rows(out[0]) == ["oxlint"]


@pytest.mark.parametrize("facts,config_kw,reason", [
    ({"plugins": [], "local_rules": True, "exhaustive_deps": False}, {}, "custom"),
    ({"plugins": [], "local_rules": False, "exhaustive_deps": False},
     {"custom_rules": [{"rule": "local/no-x", "source": "rules/no-x.js"}]}, "custom"),
    ({"plugins": ["tailwindcss"], "local_rules": False, "exhaustive_deps": False}, {},
     "tailwindcss"),
    ({"plugins": ["vue"], "local_rules": False, "exhaustive_deps": False}, {}, "vue"),
    ({"plugins": [], "local_rules": False, "exhaustive_deps": True}, {}, "exhaustive-deps"),
    ({"plugins": [], "local_rules": False, "exhaustive_deps": False},
     {"shared_configs": ["eslint-config-acme"]}, "eslint-config-acme"),
])
def test_eslint_with_rules_oxlint_may_lack_is_dual_run(facts, config_kw, reason):
    block = _block(configs=[_config(**config_kw)], facts={"eslint.config.js": facts})
    out, withheld, _c = _run({"run": "npx eslint ."}, block=block)
    assert len(out) == 1, withheld
    t = _tool(out[0], "eslint")
    assert t["fit"] == "dual-run"
    assert any(reason in r for r in t["fit_reasons"]), t["fit_reasons"]
    assert out[0]["risk"] == "HIGH" and out[0]["severity"] == "HIGH"


@pytest.mark.parametrize("plugins,named", [
    (["acme"], "acme"),
    (["@acme"], "@acme"),
    (["convex"], "convex"),
    (["unicorn", "@acme/internal"], "@acme/internal"),
])
def test_an_eslint_plugin_oxlint_does_not_carry_is_dual_run(plugins, named):
    facts = {"eslint.config.js": {"plugins": plugins, "local_rules": False,
                                  "exhaustive_deps": False}}
    out, withheld, _c = _run({"run": "npx eslint ."}, block=_block(facts=facts))
    assert len(out) == 1, withheld
    t = _tool(out[0], "eslint")
    assert t["fit"] == "dual-run", t["fit_reasons"]
    assert any(f"plugin {named} in" in r for r in t["fit_reasons"]), t["fit_reasons"]


def test_eslint_plugins_oxlint_implements_natively_stay_drop_in():
    facts = {"eslint.config.js": {
        "plugins": sorted(cr._OPT84_OXLINT_NATIVE_PLUGINS) + [
            "eslint-plugin-unicorn", "@typescript-eslint/eslint-plugin"],
        "local_rules": False, "exhaustive_deps": False}}
    out, withheld, _c = _run({"run": "npx eslint ."}, block=_block(facts=facts))
    assert len(out) == 1, withheld
    t = _tool(out[0], "eslint")
    assert t["fit"] == "drop-in" and t["fit_reasons"] == []


def test_eslint_without_any_gate_is_drop_in():
    out, _w, _c = _run({"run": "npx eslint ."})
    t = _tool(out[0], "eslint")
    assert t["fit"] == "drop-in" and t["fit_reasons"] == []


@pytest.mark.parametrize("kw", [
    {"configs": [], "eslint_unreadable": ["eslint.config.js"]},
    {"configs": []},
    {"configs": [], "truncated": True},
])
def test_eslint_whose_config_cannot_be_read_is_held_back(kw):
    out, withheld, cands = _run({"run": "npx eslint ."}, block=_block(**kw))
    assert out == [] and withheld == {"eslint_config_unreadable": 1}
    assert _held(cands, "eslint_config_unreadable")


def test_opt82_on_the_step_defers_eslint_and_keeps_prettier():
    opt82 = [{"pattern": "OPT82", "workflow_file": _WF, "job": "Lint",
              "type_aware_lint": {"yaml_job": "lint", "lint_step": _STEP}}]
    out, withheld, _c = _run({"run": "pnpm lint"}, block=_block(scripts=_MASTRA),
                             opt82=opt82)
    assert len(out) == 1, withheld
    f = out[0]
    assert _tool(f, "eslint")["fit"] == "deferred_to_opt82"
    assert _tool(f, "prettier")["fit"] == "drop-in"
    assert f["severity"] == "MEDIUM" and f["risk"] == "MEDIUM"


def test_opt82_on_an_eslint_only_step_is_a_verdict():
    opt82 = [{"pattern": "OPT82", "workflow_file": _WF, "job": "Lint",
              "type_aware_lint": {"yaml_job": "lint", "lint_step": _STEP}}]
    out, withheld, cands = _run({"run": "npx eslint ."}, opt82=opt82)
    assert out == [] and withheld == {"eslint_reported_by_opt82": 1} and cands == []


def test_opt82_defers_a_step_whose_yaml_name_has_inner_runs_of_spaces():
    # OPT82 stamps the YAML `name:` only stripped; OPT84 matches the step by
    # its whitespace-collapsed display name. Both sides compare collapsed.
    yaml_name = "Run lint  and   format checks"
    opt82 = [{"pattern": "OPT82", "workflow_file": _WF, "job": "Lint",
              "type_aware_lint": {"yaml_job": "lint", "lint_step": yaml_name}}]
    doc = _doc({"run": "npx eslint ."})
    doc["jobs"]["lint"]["steps"][-1]["name"] = yaml_name
    out, withheld, cands = _run(None, doc=doc, opt82=opt82)
    assert out == [] and withheld == {"eslint_reported_by_opt82": 1}, withheld
    assert cands == []


def test_opt82_on_another_step_does_not_defer():
    opt82 = [{"pattern": "OPT82", "workflow_file": _WF, "job": "Lint",
              "type_aware_lint": {"yaml_job": "lint", "lint_step": "Other lint"}}]
    out, _w, _c = _run({"run": "npx eslint ."}, opt82=opt82)
    assert _tool(out[0], "eslint")["fit"] == "drop-in"


def test_a_step_inside_a_parallel_group_is_still_a_candidate():
    out, withheld, _c = _run(None, doc=_doc({"run": "npx prettier --check ."},
                                            wrap_parallel=True))
    assert len(out) == 1, withheld
    assert _rows(out[0]) == ["prettier"]


def test_working_directory_is_read_for_the_manifest():
    block = _block(scripts={"": {}, "web": _MASTRA[""]},
                   tool_versions={"web": {"eslint": "^8.57.0", "prettier": "^2.8.0"}},
                   configs=[_config("web/eslint.config.js")],
                   facts={"web/eslint.config.js": dict(_NO_FACTS)})
    out, withheld, _c = _run({"run": "pnpm lint", "working-directory": "./web"},
                             block=block)
    assert len(out) == 1, withheld
    ts = out[0]["tool_swap"]
    assert ts["working_directory"] == "web"
    assert _tool(out[0], "prettier")["source_version"] == "^2.8.0"
    assert all(c.startswith("(cd web && time ")
               for t in ts["tools"] for c in t["benchmark_commands"])


def _verify(tmp_path, f):
    """The rendered report and the verifier's verdict on `f` (the render test
    module's helpers, read-only)."""
    sys.path.insert(0, str(_SKILL_DIR / "tests"))
    import test_opt84_render as tr
    poles = [{**_pole(), "p50_s": 162.0}]
    return tr._check(tmp_path, tr._doc([f], poles), tr._render([f], poles))


def test_two_leaves_of_one_tool_in_one_step_are_one_row(tmp_path):
    out, withheld, _c = _run(
        {"run": "npx prettier --check src && npx prettier --check tests"})
    assert len(out) == 1, withheld
    f = out[0]
    assert _rows(f) == ["prettier"]
    t = _tool(f, "prettier")
    assert t["leaf_command"] == "prettier --check src"
    assert "src" in t["benchmark_commands"][0]
    # One working directory: no workspace-packages claim.
    assert "packages" not in t
    assert not any("workspace package" in r for r in t["fit_reasons"])
    assert f["tool_swap"]["split_unknown"] is False
    c = _verify(tmp_path, f)
    assert c.ok, c.detail


def test_every_eslint_leaf_of_one_step_is_read_for_fit():
    configs = [_config(), _config("web.eslint.config.js")]
    facts = {"eslint.config.js": dict(_NO_FACTS),
             "web.eslint.config.js": {"plugins": ["vue"], "local_rules": False,
                                      "exhaustive_deps": False}}
    block = _block(configs=configs, facts=facts)
    out, withheld, _c = _run(
        {"run": "npx eslint src && npx eslint -c web.eslint.config.js web"},
        block=block)
    assert len(out) == 1, withheld
    assert _rows(out[0]) == ["eslint"]
    t = _tool(out[0], "eslint")
    assert t["fit"] == "dual-run" and any("vue" in r for r in t["fit_reasons"])


# ---- held back -----------------------------------------------------------------

@pytest.mark.parametrize("step,gate", [
    ({"run": "npx nx format:check --all"}, "delegated_script_unresolved"),
    ({"run": "pnpm turbo run lint"}, "delegated_script_unresolved"),
    ({"run": "node ./script/lint.js"}, "script_unresolvable"),
    ({"run": "pnpm run lint:missing"}, "script_unresolvable"),
    ({"run": "pnpm ${{ matrix.task }}"}, "command_has_expression"),
    ({"run": "npx eslint .", "env": {"X": "${{ secrets.T }}"}}, "command_has_expression"),
    ({"run": "npx eslint .", "working-directory": "${{ inputs.dir }}"},
     "command_has_expression"),
    ({"run": "npx eslint .", "shell": "${{ matrix.shell }}"}, "command_has_expression"),
    ({"run": "cd web && npx eslint ."}, "command_changes_directory"),
    ({"run": "npx eslint .", "working-directory": "../elsewhere"},
     "working_directory_unknown"),
    ({"uses": "wearerequired/lint-action@v2"}, "candidate_is_an_action"),
])
def test_held_back_with_job_and_step(step, gate):
    out, withheld, cands = _run(step)
    assert out == [] and withheld == {gate: 1}, withheld
    assert _held(cands, gate), cands


def test_expression_in_defaults_working_directory_is_held_back():
    doc = _doc({"run": "npx eslint ."}, job_defaults={"working-directory": "${{ inputs.d }}"})
    out, withheld, cands = _run(None, doc=doc)
    assert out == [] and withheld == {"command_has_expression": 1}
    assert _held(cands, "command_has_expression")


def test_unreadable_package_json_is_held_back():
    out, withheld, cands = _run({"run": "pnpm lint"},
                                block=_block(scripts={}, unreadable_pkgs=[""]))
    assert out == [] and withheld == {"package_json_unreadable": 1}
    assert _held(cands, "package_json_unreadable")


# ---- pole-level exits ------------------------------------------------------------

def test_step_below_the_seconds_floor_is_no_candidate():
    out, withheld, cands = _run({"run": "npx eslint ."},
                                pole=_pole(step_p50=19.9, job_p50=40.0))
    assert out == [] and withheld == {"no_candidate_step": 1} and cands == []


def test_a_small_share_step_above_the_seconds_floor_is_a_candidate():
    # 25s is above the 20s floor and only 12.5% of a 200s pole: no share floor.
    out, withheld, _c = _run({"run": "npx eslint ."},
                             pole=_pole(step_p50=25.0, job_p50=200.0))
    assert len(out) == 1 and withheld == {}, withheld


@pytest.mark.parametrize("p50,job,fires", [(20.0, 100.0, True), (30.0, 200.0, True),
                                           (20.0, 2000.0, True), (19.9, 200.0, False)])
def test_the_floors_are_inclusive(p50, job, fires):
    out, _w, _c = _run({"run": "npx eslint ."}, pole=_pole(step_p50=p50, job_p50=job))
    assert bool(out) is fires


@pytest.mark.parametrize("cat", ["test", "package", "other"])
def test_other_step_categories_do_not_report_lint(cat):
    out, withheld, _c = _run({"run": "npx eslint ."}, pole=_pole(category=cat))
    assert out == [] and withheld == {
        "tool_not_in_table" if cat == "test" else "no_candidate_step": 1}


def test_an_install_step_is_read_for_the_install_row_only():
    # A heavy `install` step is a candidate (the bun install row), but a lint
    # tool it runs is not reported from it.
    out, withheld, _c = _run({"run": "npx eslint ."}, pole=_pole(category="install"))
    assert out == [] and withheld == {"tool_not_in_table": 1}


def test_build_category_is_a_candidate():
    out, _w, _c = _run({"run": "npx tsc --noEmit"}, pole=_pole(category="build"))
    assert len(out) == 1


def test_pole_level_gates():
    def gate(pole, doc=None):
        w: dict[str, int] = {}
        c: list[dict] = []
        cr._detect_opt84_tool_swap([pole], {_WF: doc} if doc is not None else {},
                                   _block(), [], 1, withheld=w, withheld_candidates=c)
        return w, c
    assert gate("nope")[0] == {"pole_not_file_backed": 1}
    assert gate({"job": "Lint"})[0] == {"pole_not_file_backed": 1}
    w, c = gate({"check": "Lint", "job": "Lint", "ambiguous_workflows": ["a", "b"]})
    assert w == {"pole_workflow_ambiguous": 1}
    assert c == [{"workflow_file": "", "job": "Lint", "gate": "pole_workflow_ambiguous"}]
    bad = _pole()
    bad["steps"][0]["p50_s"] = "n/a"
    assert gate(bad, _doc({"run": "npx eslint ."}))[0] == {"pole_step_timings_unavailable": 1}
    dup = _pole()
    dup["steps"][1]["step"] = _STEP
    assert gate(dup, _doc({"run": "npx eslint ."}))[0] == {"pole_step_entries_unreadable": 1}
    assert gate(_pole())[0] == {"workflow_yaml_unavailable": 1}
    other = _doc({"run": "npx eslint ."})
    other["jobs"]["lint"]["name"] = "Something else"
    assert gate(_pole(), other)[0] == {"pole_job_not_matched_in_yaml": 1}
    renamed = _doc({"run": "npx eslint ."})
    renamed["jobs"]["lint"]["steps"][-1]["name"] = "Renamed"
    w, c = gate(_pole(), renamed)
    assert w == {"measured_step_not_matched_in_yaml": 1}
    assert c == [{"workflow_file": _WF, "job": "Lint",
                  "gate": "measured_step_not_matched_in_yaml", "step": _STEP}]


def test_one_finding_per_pole_step_even_when_the_pole_is_listed_twice():
    seen: set = set()
    docs = {_WF: _doc({"run": "npx eslint ."})}
    a = cr._detect_opt84_tool_swap([_pole()], docs, _block(), [], 1, seen=seen)
    b = cr._detect_opt84_tool_swap([_pole()], docs, _block(), [], 2, seen=seen)
    assert len(a) == 1 and b == []


def test_gate_sets_are_pinned():
    assert cr._OPT84_VERDICT_GATES == frozenset({
        "pole_not_file_backed", "no_candidate_step", "tool_not_in_table",
        "target_already_in_use", "tsc_emits_not_in_v1", "eslint_reported_by_opt82",
        "install_swap_blocked"})
    assert cr._OPT84_HELD_BACK_GATES == frozenset({
        "pole_workflow_ambiguous", "pole_step_entries_unreadable",
        "pole_step_timings_unavailable", "workflow_yaml_unavailable",
        "pole_job_not_matched_in_yaml", "measured_step_not_matched_in_yaml",
        "command_has_expression", "command_changes_directory", "script_unresolvable",
        "delegated_script_unresolved", "package_json_unreadable",
        "candidate_is_an_action", "eslint_config_unreadable",
        "typescript_version_unreadable", "typescript_project_unreadable",
        "working_directory_unknown",
        "type_aware_lint_scan_missing", "type_aware_config_reader_failed",
        "install_layout_unreadable", "python_config_unreadable"})
    assert not cr._OPT84_VERDICT_GATES & cr._OPT84_HELD_BACK_GATES


def test_every_gate_the_detector_can_count_is_in_a_set():
    src = inspect.getsource(cr._detect_opt84_tool_swap)
    import re
    # A gate is counted three ways: `_no("gate", ...)`, either branch of a
    # conditional passed to `_no(...)`, and `held = held or "gate"` (counted
    # later through `_no(held, ...)`).
    direct = set(re.findall(r'_no\(\s*"([a-z0-9_]+)"', src))
    branches = set(re.findall(
        r'_no\(\s*"[a-z0-9_]+"\s+if\b[^()]*(?:\([^()]*\))?[^()]*?\belse\s+"([a-z0-9_]+)"',
        src))
    held = set(re.findall(r'held\s*=\s*held\s+or\s+"([a-z0-9_]+)"', src))
    assert {"tool_not_in_table"} <= branches, branches
    assert {"typescript_version_unreadable", "eslint_config_unreadable"} <= held, held
    used = direct | branches | held | set(
        re.findall(r'"([a-z0-9_]+)"', inspect.getsource(cr._opt84_gate_for_unresolved)))
    allowed = cr._OPT84_VERDICT_GATES | cr._OPT84_HELD_BACK_GATES
    assert used and used - {"delegated", "script", "package_json", "expression", "cd",
                            "node", "tsx", "ts-node", "kind", "tool"} <= allowed


# ---- wiring ------------------------------------------------------------------

def test_collect_wires_opt84_after_opt83_with_its_own_counters():
    src = inspect.getsource(cr.collect)
    i83 = src.index("_detect_opt83_parallel_steps(")
    i84 = src.index("_detect_opt84_tool_swap(")
    assert i83 < i84
    tail = src[i84 - 2500:i84 + 2500]
    assert '"opt84_withheld_by_gate"' in tail
    assert "_OPT84_WITHHELD_DOC_KEY" in tail
    assert '_skip_detectors(' in tail and '"OPT84"' in tail


# ---- only JS tooling is in OPT84's world (curl: a C build is never a swap) -------

_CURL_BUILD = ("if [ \"${MATRIX_BUILD}\" = 'cmake' ]; then\n  cmake --build bld\n"
               "else\n  make -C bld V=1\nfi\n")


@pytest.mark.parametrize("run", [
    _CURL_BUILD, "make -C bld", "make lint", "./configure && make -j4",
    "cargo build --release", "go build ./...", "mvn -B verify", "gradle build",
    "for d in a b; do make -C $d; done", "case $X in a) cmake --build bld;; esac",
])
def test_a_non_js_build_is_a_tool_not_in_the_table_never_held_back(run):
    # a repo with no JS manifest (in a JS repo `make` is held back: its
    # Makefile decides what runs)
    out, withheld, cands = _run({"run": run}, pole=_pole(category="build"),
                                block=_no_js_block())
    assert out == [] and withheld == {"tool_not_in_table": 1}, withheld
    assert cands == []


def test_make_is_a_leaf_for_the_all_leaves_read_and_a_delegator_for_opt82():
    res = cr._resolve_run_leaves("make -C bld V=1", "", {})
    assert res.unresolved == [] and [lf["command"] for lf in res.leaves] == [
        "make -C bld V=1"]
    assert cr._opt82_resolve_lint("make lint", "", {}) == (
        "unresolvable", "delegated", [])


def test_shell_control_flow_around_js_tooling_still_reaches_the_tool():
    out, withheld, _c = _run(
        {"run": "if [ -n \"$CI\" ]; then\n  npx prettier --check .\nfi"})
    assert len(out) == 1 and _rows(out[0]) == ["prettier"], withheld


def test_a_node_script_stays_script_unresolvable():
    out, withheld, cands = _run({"run": "node ./script/lint.js"})
    assert withheld == {"script_unresolvable": 1} and _held(cands, "script_unresolvable")


# ---- JS task runners resolve through the workspace's package scripts -------------

# mastra's real shape (census of its package.json `lint` scripts): the root `lint`
# hands `lint` and `lint:format` to turbo; most packages run oxlint then ESLint, a
# few ESLint or Prettier alone; the root `lint:format` is oxfmt.
_MASTRA_REAL = {
    "": {"lint": 'pnpm turbo --filter "!./examples/**/*" --filter "!./docs/**/*" '
                 '--filter "!@internal/playground" lint lint:format',
         "lint:format": "oxfmt --check . '!docs/**/*' '!examples/**/*'",
         "typecheck": 'pnpm --filter "!./explorations/**/*" -r typecheck'},
    "packages/core": {"lint": "oxlint . && eslint ."},
    "packages/cli": {"lint": "oxlint . && eslint --no-warn-ignored ."},
    "stores/pg": {"lint": "eslint ."},
    "client-sdks/js": {"lint": "prettier --check '**/*.{js,ts}'"},
    "packages/_internals/x": {"lint": "oxlint --deny-warnings src test"},
}


def test_mastra_turbo_lint_resolves_and_both_rows_are_already_swapped():
    # ESLint and Prettier stay silenced by oxlint and oxfmt; the oxlint runs
    # themselves are the oxlint -> bun lint row (#574), one row for 3 packages.
    out, withheld, cands = _run({"run": "pnpm lint"}, block=_block(scripts=_MASTRA_REAL))
    assert len(out) == 1 and withheld == {}, withheld
    assert _rows(out[0]) == ["oxlint"] and _tool(out[0], "oxlint")["packages"] == 3
    # The step's ESLint, Prettier and oxfmt runs share its p50 with oxlint.
    assert "`eslint .` and more: the ceiling" in " ".join(_tool(out[0], "oxlint")["fit_reasons"])
    assert cands == []


def test_resolver_expands_a_task_runner_over_every_package_defining_the_task():
    res = cr._resolve_run_leaves("pnpm lint", "", _MASTRA_REAL)
    assert res.unresolved == [], res.unresolved
    got = sorted((lf["wd"], lf["command"]) for lf in res.leaves)
    assert ("", "oxfmt --check . '!docs/**/*' '!examples/**/*'") in got
    assert ("stores/pg", "eslint .") in got and ("packages/core", "oxlint .") in got
    # the root `lint` is the script that called turbo: never re-entered
    assert not any(lf["command"].startswith("pnpm turbo") for lf in res.leaves)
    assert all(lf.get("task_runner", {}).get("tool") == "turbo" for lf in res.leaves)


_TURBO_ESLINT = {"": {"lint": "turbo run lint --filter=web"},
                 "apps/web": {"lint": "eslint ."},
                 "apps/docs": {"lint": "eslint src"},
                 "packages/ui": {"build": "tsup"}}


@pytest.mark.parametrize("run", ["pnpm lint", "pnpm turbo run lint --filter=web",
                                 "npx turbo lint --filter web"])
def test_turbo_eslint_across_packages_is_one_row_with_the_package_count(run):
    out, withheld, cands = _run({"run": run}, block=_block(scripts=_TURBO_ESLINT))
    assert len(out) == 1, (withheld, cands)
    assert _rows(out[0]) == ["eslint"]
    t = _tool(out[0], "eslint")
    # the count is the one source of the renderer's workspace-packages note
    assert t["packages"] == 2 and t["fit_reasons"] == []
    assert t["fit"] == "drop-in"


@pytest.mark.parametrize("run,scripts", [
    ("pnpm -r typecheck", {"": {}, "a": {"typecheck": "tsc --noEmit"},
                           "b": {"typecheck": "tsc --noEmit -p ."}}),
    ("pnpm --filter ./packages/** run typecheck",
     {"": {}, "a": {"typecheck": "tsc --noEmit"}, "b": {"typecheck": "tsc --noEmit"}}),
    ("npx nx run-many -t typecheck", {"": {}, "a": {"typecheck": "tsc --noEmit"},
                                      "b": {"typecheck": "tsc --noEmit"}}),
    ("npx lerna run typecheck", {"": {}, "a": {"typecheck": "tsc --noEmit"},
                                 "b": {"typecheck": "tsc --noEmit"}}),
])
def test_every_task_runner_form_expands_through_the_workspace(run, scripts):
    out, withheld, _c = _run({"run": run}, block=_block(scripts=scripts))
    assert len(out) == 1, withheld
    assert _rows(out[0]) == ["tsc"] and _tool(out[0], "tsc")["packages"] == 2


@pytest.mark.parametrize("scripts", [
    {"": {}, "a": {"lint": "turbo run lint:inner"}, "b": {"lint": "eslint ."}},
    {"": {}, "a": {"lint": "node ./tools/lint.js"}, "b": {"lint": "eslint ."}},
    {"": {}, "a": {"lint": "pnpm run lint:missing"}},
    {"": {}},
])
def test_task_runner_leaves_the_read_cannot_follow_hold_the_step(scripts):
    out, withheld, cands = _run({"run": "pnpm turbo run lint"},
                                block=_block(scripts=scripts))
    assert out == [] and withheld == {"delegated_script_unresolved": 1}, withheld
    assert _held(cands, "delegated_script_unresolved")


def test_task_runner_with_an_unreadable_workspace_package_json_is_held_back():
    out, withheld, cands = _run({"run": "pnpm turbo run lint"},
                                block=_block(scripts={"": {}, "a": {"lint": "eslint ."}},
                                             unreadable_pkgs=["b"]))
    assert out == [] and withheld == {"package_json_unreadable": 1}, withheld
    assert _held(cands, "package_json_unreadable")


# ---- pnpm catalogs and npm aliases in the typescript version ---------------------

_CATALOGS = {"default": {"typescript": "^7.0.2", "oxfmt": "0.59.0"},
             "ts6": {"typescript": "^6.0.3"}}


def _cat_block(tv):
    b = _block(tool_versions=tv)
    b["pnpm_catalogs"] = _CATALOGS
    return b


def test_scan_reads_pnpm_workspace_catalogs(tmp_path):
    root = _repo(tmp_path, {"devDependencies": {"typescript": "catalog:"}},
                 {"pnpm-workspace.yaml":
                  "packages:\n  - packages/*\ncatalog:\n  typescript: ^7.0.2\n"
                  "  oxfmt: 0.59.0\ncatalogs:\n  ts6:\n    typescript: ^6.0.3\n"})
    block = scan._read_type_aware_lint(root)
    assert block["pnpm_catalogs"] == _CATALOGS


def test_scan_block_defaults_carry_pnpm_catalogs():
    assert scan._tal_block()["pnpm_catalogs"] == {}


def test_default_catalog_typescript_7_is_already_in_use():
    out, withheld, _c = _run({"run": "npx tsc --noEmit"},
                             block=_cat_block({"": {"typescript": "catalog:"}}))
    assert out == [] and withheld == {"target_already_in_use": 1}, withheld


def test_named_catalog_typescript_6_fires_the_tsc_row():
    out, withheld, _c = _run(
        {"run": "npx tsc --noEmit", "working-directory": "packages/x"},
        block=_cat_block({"": {"typescript": "catalog:"},
                          "packages/x": {"typescript": "catalog:ts6"}}))
    assert len(out) == 1, withheld
    assert _rows(out[0]) == ["tsc"]
    assert _tool(out[0], "tsc")["source_version"] == "^6.0.3"


@pytest.mark.parametrize("spec", ["catalog:missing", "catalog:"])
def test_an_unresolvable_catalog_ref_stays_unreadable(spec):
    b = _block(tool_versions={"": {"typescript": spec}})
    b["pnpm_catalogs"] = {"ts6": {"typescript": "^6.0.3"}}
    out, withheld, _c = _run({"run": "npx tsc --noEmit"}, block=b)
    assert out == [] and withheld == {"typescript_version_unreadable": 1}, withheld


@pytest.mark.parametrize("spec,major", [
    ("npm:@typescript/typescript6@6.0.2", 6), ("npm:typescript@^7.0.2", 7),
    ("npm:typescript", None), ("npm:@typescript/typescript6", None), ("^5.6.2", 5)])
def test_npm_alias_specs_read_the_aliased_version(spec, major):
    assert cr._opt84_major(spec) == major


def test_mastodon_npm_alias_to_typescript6_fires_the_tsc_row():
    out, withheld, _c = _run(
        {"run": "npx tsc --noEmit"},
        block=_block(tool_versions={"": {"typescript":
                                         "npm:@typescript/typescript6@6.0.2"}}))
    assert len(out) == 1 and _rows(out[0]) == ["tsc"], withheld


# ---- action steps: a verdict only for an allow-listed action ----------------------
# (a local or unknown action, e.g. `./.github/actions/build`, is held back:
# test_opt84_fail_closed's allow-list tests)

@pytest.mark.parametrize("step", [
    {"uses": "github/codeql-action/analyze@v3", "name": "Perform CodeQL Analysis"},
    {"uses": "actions/upload-artifact@v4", "name": "Upload results"},
])
def test_an_action_that_cannot_be_a_tool_swap_is_a_verdict_not_listed(step):
    doc = _doc({})
    doc["jobs"]["lint"]["steps"][2] = step | {"name": step.get("name", _STEP)}
    pole = _pole(step=step.get("name", _STEP))
    out, withheld, cands = _run(None, doc=doc, pole=pole)
    assert out == [] and withheld == {"tool_not_in_table": 1}, withheld
    assert cands == []


@pytest.mark.parametrize("step", [
    {"uses": "./.github/actions/lint"},
    {"uses": "./.github/actions/setup", "name": "Run checks"},
    {"uses": "$/.github/actions/format-check"},
    {"uses": "wearerequired/lint-action@v2"},
    {"uses": "creyD/prettier_action@v4"},
    {"uses": "some/action@v1", "name": "Typecheck"},
])
def test_an_action_that_plausibly_lints_formats_or_type_checks_stays_held_back(step):
    name = step.get("name", _STEP)
    doc = _doc({})
    doc["jobs"]["lint"]["steps"][2] = step | {"name": name}
    out, withheld, cands = _run(None, doc=doc, pole=_pole(step=name))
    assert out == [] and withheld == {"candidate_is_an_action": 1}, withheld
    assert cands == [{"workflow_file": _WF, "job": "Lint",
                      "gate": "candidate_is_an_action", "step": name}]


# ---- a directory change inside a resolved script ---------------------------------

_SVELTE = {"": {"check": "cd packages/svelte && pnpm build && cd ../../ && pnpm -r check",
                "lint": "eslint && prettier --check ."},
           "packages/svelte": {"build": "rollup -c", "check": "tsc --noEmit"}}


@pytest.mark.parametrize("run,scripts", [
    ("pnpm check", _SVELTE),
    ("pnpm fmt", {"": {"fmt": "pushd web && prettier --check . && popd"}}),
    ("pnpm lint", {"": {"lint": "pnpm run inner", "inner": "cd web && eslint ."},
                   "web": {}}),
])
def test_a_directory_change_inside_a_resolved_script_is_command_changes_directory(
        run, scripts):
    out, withheld, cands = _run({"run": run}, block=_block(scripts=scripts))
    assert out == [] and withheld == {"command_changes_directory": 1}, withheld
    assert _held(cands, "command_changes_directory")


# ---- no share floor: only the 20s absolute floor (owner decision 6) ----------

def test_a_small_share_step_on_a_long_pole_still_gets_a_card():
    # sveltejs: `lint` is 29s of a 318.5s job (9.1%). The 15% share floor was
    # dropped (spec section 9, decision 6): the 20s absolute floor alone decides.
    pole = _pole(step_p50=29.0, job_p50=318.5)
    out, withheld, _c = _run({"run": "npx eslint ."}, pole=pole)
    assert len(out) == 1 and withheld == {}, withheld


def test_the_absolute_floor_still_holds_without_a_share_floor():
    pole = _pole(step_p50=19.9, job_p50=318.5)
    out, withheld, _c = _run({"run": "npx eslint ."}, pole=pole)
    assert out == [] and withheld == {"no_candidate_step": 1}, withheld


# ---- a repo with no JavaScript manifest at all: nothing can be a tool swap ----

_CURL_WF = ".github/workflows/windows.yml"
_CURL_JOB = "msvc, CM arm64-windows schannel U"


def _curl_case(block):
    # curl/curl windows.yml: the pole's job name is a rendered matrix expression,
    # and a second job whose `name:` is all expressions (msys2) fits it too, so
    # the pole -> YAML join fails; the repo has no package.json anywhere.
    build = [{"uses": "actions/checkout@v4"},
             {"name": "build", "run": "cmake --build bld"}]
    doc = {"name": "windows", "on": "pull_request", "jobs": {
        "msys2": {
            "name": ("${{ matrix.sys == 'msys' && 'msys2' || 'mingw' }}, "
                     "${{ matrix.build == 'cmake' && 'CM' || 'AM' }} ${{ matrix.env }}"
                     " ${{ matrix.name }} ${{ matrix.test }}"),
            "runs-on": "windows-2022", "steps": list(build)},
        "msvc": {
            "name": "msvc, CM ${{ matrix.arch }}-${{ matrix.plat }} ${{ matrix.name }}",
            "runs-on": "windows-2022", "steps": list(build)}}}
    pole = {"check": _CURL_JOB, "workflow_file": _CURL_WF, "job": _CURL_JOB,
            "job_p50_s": 400.0,
            "steps": [{"step": "build", "category": "build", "p50_s": 46.0},
                      {"step": "Set up job", "category": "setup", "p50_s": 5.0}]}
    withheld: dict[str, int] = {}
    cands: list[dict] = []
    out = cr._detect_opt84_tool_swap([pole], {_CURL_WF: doc}, block, [], 1,
                                     withheld=withheld, withheld_candidates=cands)
    return out, withheld, cands


def _no_js_block(**kw):
    return scan._tal_block(**{"configs": [], "unreadable": [], "truncated": False,
                              "package_scripts": {}, "package_scripts_unreadable": [],
                              "tool_versions": {}, "eslint_config_facts": {}, **kw})


def test_a_repo_with_no_js_manifest_counts_every_pole_as_tool_not_in_table():
    out, withheld, cands = _curl_case(_no_js_block())
    assert out == [] and withheld == {"tool_not_in_table": 1}, withheld
    assert cands == []


def test_a_js_repo_with_a_matrix_job_name_is_still_held_back():
    out, withheld, cands = _curl_case(_block())
    assert out == [] and withheld == {"pole_job_not_matched_in_yaml": 1}, withheld
    assert cands == [{"workflow_file": _CURL_WF, "job": _CURL_JOB,
                      "gate": "pole_job_not_matched_in_yaml"}]


@pytest.mark.parametrize("kw", [
    {"package_scripts_unreadable": [""]},
    {"truncated": True},
    {"unreadable": [".eslintrc.yml"]},
])
def test_an_unreadable_or_incomplete_manifest_walk_still_fails_closed(kw):
    out, withheld, cands = _curl_case(_no_js_block(**kw))
    assert out == [] and withheld == {"pole_job_not_matched_in_yaml": 1}, withheld
    assert len(cands) == 1


def test_no_scan_block_is_not_read_as_no_manifest():
    # held back by the scan gate itself, before any pole -> YAML work (an
    # errored block: test_opt84_fail_closed's scan-gate tests)
    _out, withheld, cands = _curl_case(None)
    assert withheld == {"type_aware_lint_scan_missing": 1}, withheld
    assert [c["gate"] for c in cands] == ["type_aware_lint_scan_missing"]


# ---- OPT81's last-resort advisory names OPT84 as a lever that renders first ------

def test_opt81_a2_names_an_opt84_on_its_job_as_rendering_first():
    # OPT84 is uncredited and structural: it does not hold the faster-runner
    # advisory back, and the advisory's stamped levers say it is on the job.
    sys.path.insert(0, str(_SKILL_DIR / "tests"))
    import test_opt81_faster_runner as t81
    out, withheld, _c = t81._a2([t81._f("OPT84", structural=True)])
    assert len(out) == 1, withheld
    whys = [c["why"] for c in out[0]["faster_runner"]["cheaper_levers_checked"]]
    assert any("OPT84" in w and "renders first" in w for w in whys), whys


# ---- a bare package-manager binary call (no script of that name) -------------

_APP = "examples/api"


def _app_run(run, scripts, *, wd="./examples/api", unreadable_pkgs=(),
             truncated=False):
    pole = _pole(step_p50=84.0, job_p50=562.0, category="build",
                 step="build the APK")
    return _run(None, pole=pole,
                doc=_doc({"name": "build the APK", "working-directory": wd,
                          "run": run}),
                block=_block(scripts=scripts, unreadable_pkgs=unreadable_pkgs,
                             truncated=truncated))


@pytest.mark.parametrize("run", [
    # a CLI's binary called through the package manager, no script of that name
    "pnpm tauri android init --ci --skip-targets-install\n"
    "pnpm tauri android build --debug --apk --target aarch64",
    "yarn tauri ios build --debug --no-sign",
    "bun tauri android build --debug",
    # a name that is no script and no binary the table knows: nothing in the
    # table runs, so it is the verdict, not a held-back read
    "pnpm lint",
])
def test_a_package_manager_name_no_script_defines_runs_the_binary(run):
    scripts = {"": {"build": "pnpm -r build"},
               _APP: {"dev": "vite", "build": "vite build"}}
    out, withheld, cands = _app_run(run, scripts)
    assert out == [] and withheld == {"tool_not_in_table": 1}, (withheld, cands)
    assert cands == []


def test_a_bare_table_binary_with_no_script_is_its_row():
    out, withheld, _c = _app_run("pnpm eslint .", {"": {}, _APP: {"build": "vite build"}})
    assert len(out) == 1, withheld
    assert _rows(out[0]) == ["eslint"]


def test_the_binary_read_uses_the_nearest_package_json_above_the_directory():
    # no package.json in the step's own directory: the root one is effective
    out, withheld, _c = _app_run("pnpm tauri android build", {"": {"build": "x"}},
                                 wd="./tools/mobile")
    assert out == [] and withheld == {"tool_not_in_table": 1}, withheld
    # ... and when the root defines it, what runs is that root script, which this
    # read does not follow from another directory: held back
    out, withheld, cands = _app_run("pnpm tauri android build",
                                    {"": {"tauri": "node cli.js"}}, wd="./tools/mobile")
    assert out == [] and withheld == {"script_unresolvable": 1}, withheld
    assert [c["gate"] for c in cands] == ["script_unresolvable"]
    # ... and when the nearest package.json could not be read, nothing is known
    out, withheld, _c = _app_run("pnpm tauri android build", {"": {}},
                                 unreadable_pkgs=(_APP,))
    assert out == [] and withheld == {"package_json_unreadable": 1}, withheld


def test_a_package_script_run_by_node_stays_held_back():
    # tauri-apps' real `examples/api` declares
    # `"tauri": "node ../../packages/cli/tauri.js"`: pnpm runs that script, and a
    # node script is not read
    scripts = {"": {}, _APP: {"tauri": "node ../../packages/cli/tauri.js"}}
    out, withheld, cands = _app_run("pnpm tauri android build --debug --apk", scripts)
    assert out == [] and withheld == {"script_unresolvable": 1}, withheld
    assert cands == [{"workflow_file": _WF, "job": "Lint", "gate": "script_unresolvable",
                      "step": "build the APK"}]


# ---- gate order: the candidate check runs before any workflow / YAML gate ----

def _ambiguous(steps):
    p = {"check": "test (Windows, windows-latest)", "p50_s": 1544.0,
         "ambiguous_workflows": [".github/workflows/a.yml", ".github/workflows/b.yml"]}
    if steps is not None:
        p["job_p50_s"] = 504.0
        p["steps"] = steps
    return p


def _gate_only(pole):
    w: dict[str, int] = {}
    c: list[dict] = []
    cr._detect_opt84_tool_swap([pole], {}, _block(), [], 1, withheld=w,
                               withheld_candidates=c)
    return w, c


def test_an_ambiguous_pole_with_no_candidate_step_is_the_verdict():
    w, c = _gate_only(_ambiguous([
        {"step": "Checkout", "category": "setup", "p50_s": 199.0},
        {"step": "Upload artifacts", "category": "other", "p50_s": 185.0},
        {"step": "install Rust", "category": "install", "p50_s": 12.0}]))
    assert w == {"no_candidate_step": 1} and c == [], (w, c)


def test_an_ambiguous_pole_with_a_candidate_step_is_still_held_back():
    w, c = _gate_only(_ambiguous([
        {"step": "test tauri", "category": "test", "p50_s": 199.0},
        {"step": "Lint", "category": "scan", "p50_s": 30.0}]))
    assert w == {"pole_workflow_ambiguous": 1}
    assert c == [{"workflow_file": "", "job": "test (Windows, windows-latest)",
                  "gate": "pole_workflow_ambiguous"}]


@pytest.mark.parametrize("steps", [
    None,                                                          # no decomposition
    [{"step": "test tauri", "category": "test", "p50_s": "n/a"}],  # unreadable timing
    [{"step": "a", "category": "test", "p50_s": 9.0},
     {"step": "a", "category": "test", "p50_s": 9.0}],             # unreadable entries
])
def test_an_ambiguous_pole_whose_steps_cannot_be_read_stays_held_back(steps):
    w, c = _gate_only(_ambiguous(steps))
    assert w == {"pole_workflow_ambiguous": 1}
    assert [x["gate"] for x in c] == ["pole_workflow_ambiguous"]


def test_a_file_backed_pole_with_no_candidate_never_reaches_the_yaml_gates():
    w, c = _gate_only(_pole(category="other"))         # no workflow YAML at all
    assert w == {"no_candidate_step": 1} and c == []


@pytest.mark.parametrize("run", [
    # bun (and a package manager handed a path) runs a FILE, as `node` would:
    # what that file runs is unknown, so the step is held back, never read as
    # a binary named after the file
    "bun build.ts", "bun ./scripts/lint.ts", "bun scripts/check.js",
    "bun tools/fmt.mjs", "pnpm ./scripts/x.cjs",
])
def test_a_package_manager_running_a_file_stays_held_back(run):
    out, withheld, cands = _app_run(run, {"": {}, _APP: {"build": "vite build"}})
    assert out == [] and withheld == {"script_unresolvable": 1}, (withheld, cands)
    assert [c["gate"] for c in cands] == ["script_unresolvable"]


@pytest.mark.parametrize("wd, truncated", [
    ("./a/b/c/d/pkg", True),        # deeper than the scan's manifest walk reached
    ("./.github/tools", False),     # a folder the walk skips without a trace
    ("./dist/app", False),
])
def test_the_binary_read_never_walks_up_past_ground_the_scan_did_not_read(wd, truncated):
    # a package.json the scan never read may define `lint`: what runs is unknown
    out, withheld, cands = _app_run("pnpm lint", {"": {"build": "x"}}, wd=wd,
                                    truncated=truncated)
    assert out == [] and withheld == {"script_unresolvable": 1}, (withheld, cands)
    # the step's own package.json was read: the walk's reach does not matter
    out, withheld, _c = _app_run("pnpm tauri android build",
                                 {"": {}, "a/b/c/d/pkg": {"build": "x"}},
                                 wd="./a/b/c/d/pkg", truncated=True)
    assert withheld == {"tool_not_in_table": 1}, withheld


@pytest.mark.parametrize("run", [
    "pnpm recursive run lint", "pnpm m run lint", "pnpm multi run lint",
    # a colon-named script Yarn Berry runs from whichever workspace defines it
    "yarn format:check",
])
def test_a_workspace_wide_or_colon_named_call_stays_held_back(run):
    out, withheld, cands = _app_run(run, {"": {}, _APP: {"build": "vite build"}})
    assert out == [] and withheld == {"script_unresolvable": 1}, (withheld, cands)


def test_a_package_manager_pointed_at_another_directory_is_not_a_binary():
    res = cr._resolve_run_leaves("pnpm -C apps/web prettier --check .", "",
                                 {"": {}, "apps/web": {}})
    assert res.leaves == [] and [u["kind"] for u in res.unresolved] == ["script"]


@pytest.mark.parametrize(("command", "files", "row", "fit", "phrase"), [
    ("python -m pip install -r requirements.txt", {"requirements.txt": "requests==2.32.4\n"},
     "pip", "drop-in", "pip freeze"),
    ("pip install -r requirements.txt", {"requirements.txt": "requests>=2\n"},
     "pip", "dual-run", "pip freeze"),
    ("poetry install", {}, "uv-sync", "recipe-only", "lockfile migration"),
    ("pipenv install", {}, "uv-sync", "recipe-only", "lockfile migration"),
    ("pdm install", {}, "uv-sync", "recipe-only", "lockfile migration"),
    ("python -m flake8", {"requirements.txt": "flake8==7.3.0\nflake8-bugbear==24.12.12\n"},
     "ruff-lint", "drop-in", "ruff check"),
    ("flake8", {"requirements.txt": "flake8==7.3.0\nflake8-local-extension==1.0.0\n"},
     "ruff-lint", "dual-run", "flake8-local-extension"),
    ("poetry run isort --check-only .", {}, "ruff-lint", "drop-in", "ruff check"),
    ("black --check .", {}, "ruff-format", "drop-in", "Black compatibility"),
    ("black --check .", {"pyproject.toml": "[tool.black]\npreview = true\n"},
     "ruff-format", "dual-run", "preview"),
    ("pylint .", {"pyproject.toml": '[tool.pylint.messages_control]\nenable = ["E1101"]\n'},
     "pylint", "dual-run", "Ruff lacks these enabled pylint checks: E1101"),
    ("uv run mypy .", {}, "python-typecheck", "dual-run", "preview"),
    ("python3 -m basedpyright", {}, "python-typecheck", "dual-run", "preview"),
])
def test_opt84_python_rows_through_collect_and_full_verifier(
        monkeypatch, tmp_path, command, files, row, fit, phrase):
    doc, report = _collect_configured_typecheck(monkeypatch, tmp_path, command, files)
    findings = [f for f in doc["findings"] if f.get("pattern") == "OPT84"
                and row in _rows(f)]
    assert findings, f"expected Python tool row {row}"
    assert _tool(findings[0], row)["fit"] == fit
    assert findings[0]["runner_min_saving"] is None
    assert phrase in report


@pytest.mark.parametrize(("command", "files", "reason"), [
    ("pre-commit run", {}, "tool_not_in_table"),
    ("tox -e lint", {}, "tool_not_in_table"),
    ("ruff check .", {}, "target_already_in_use"),
    ("uv sync --frozen", {}, "target_already_in_use"),
    ("python -m flake8", {".flake8": "[flake8\n"}, "python_config_unreadable"),
])
def test_opt84_python_opaque_or_existing_targets_stay_quiet(
        monkeypatch, tmp_path, command, files, reason):
    doc, _report = _collect_configured_typecheck(monkeypatch, tmp_path, command, files)
    assert not any(f.get("pattern") == "OPT84" for f in doc["findings"])
    assert doc["opt84_withheld_by_gate"].get(reason)


@pytest.mark.parametrize(("command", "files", "row", "fit", "after"), [
    ("python -m pip install -r requirements.txt", {"requirements.txt": "requests==2.32.4\n"},
     "pip", "drop-in", "uv pip install --python \"$(python -c 'import sys; print(sys.executable)')\" "
                       "-r requirements.txt"),
    ("poetry install", {}, "uv-sync", "recipe-only", "uv sync"),
    ("python -m flake8 src", {"requirements.txt": "flake8==7.3.0\n"},
     "ruff-lint", "drop-in", "uvx ruff check src"),
    ("black --check .", {}, "ruff-format", "drop-in", "uvx ruff format --check ."),
    ("pylint pkg", {}, "pylint", "dual-run", "uvx ruff check pkg"),
    ("uv run mypy --strict .", {}, "python-typecheck", "dual-run",
     "uvx ty check --python \"$(uv run python -c 'import sys; print(sys.executable)')\" ."),
])
def test_opt84_python_rows_stamp_and_render_a_benchmark_pair(
        monkeypatch, tmp_path, command, files, row, fit, after):
    doc, report = _collect_configured_typecheck(monkeypatch, tmp_path, command, files)
    finding = next(f for f in doc["findings"] if f.get("pattern") == "OPT84"
                   and row in _rows(f))
    tool = _tool(finding, row)
    assert tool["fit"] == fit
    assert tool["benchmark_commands"] == [f"(time {command})", f"(time {after})"]
    assert f"`(time {command})` vs `(time {after})`" in report


@pytest.mark.parametrize("command", ["black --check -S .", "black --check -l 100 .",
                                     "black --check -C src"])
def test_opt84_short_black_options_run_both(monkeypatch, tmp_path, command):
    doc, report = _collect_configured_typecheck(monkeypatch, tmp_path, command, {})
    finding = next(f for f in doc["findings"] if f.get("pattern") == "OPT84"
                   and "ruff-format" in _rows(f))
    assert _tool(finding, "ruff-format")["fit"] == "dual-run"
    assert "review unsupported or unmapped options: " + command.split()[2] in report


def test_opt84_flake8_plugin_declared_in_setup_cfg_runs_both(monkeypatch, tmp_path):
    doc, report = _collect_configured_typecheck(monkeypatch, tmp_path, "flake8", {
        "pyproject.toml": '[project]\nname = "x"\nversion = "0"\n'
                          'optional-dependencies = {lint = ["flake8==7.3.0"]}\n',
        "setup.cfg": "[options.extras_require]\nlint =\n    flake8-local-extension==1.0.0\n",
    })
    finding = next(f for f in doc["findings"] if f.get("pattern") == "OPT84"
                   and "ruff-lint" in _rows(f))
    assert _tool(finding, "ruff-lint")["fit"] == "dual-run"
    assert "flake8-local-extension" in report


@pytest.mark.parametrize(("files", "job_runs", "gap"), [
    ({"requirements.txt": "flake8==7.3.0\n"},
     ["pip install flake8-local-extension==1.0.0"], "flake8-local-extension"),
    ({"requirements.txt": "flake8==7.3.0\n"},
     ["python -m pip install darglint"], "darglint"),
    ({"setup.cfg": "[options]\ninstall_requires =\n    flake8==7.3.0\n"
                   "    flake8-local-extension\n"}, [], "flake8-local-extension"),
    ({"tox.ini": "[testenv:lint]\ndeps =\n    flake8==7.3.0\n    flake8-local-extension\n"},
     [], "flake8-local-extension"),
    ({"requirements.txt": "flake8==7.3.0\n"}, ['pip install "$PLUGINS"'],
     "could not be established"),
    ({"tox.ini": "[testenv:lint]\ndeps =\n    flake8==7.3.0\n    -r{toxinidir}/lint.txt\n"},
     [], "could not be established"),
])
def test_opt84_flake8_inventory_reads_every_declared_install(tmp_path, files, job_runs, gap):
    from python_tool_swap import fit_for

    for name, text in files.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    fit, reasons, _facts = fit_for("ruff-lint", ["flake8"], tmp_path, "", job_runs=job_runs)
    assert fit == "dual-run" and gap in " ".join(reasons), reasons


def test_opt84_flake8_with_only_supported_plugins_stays_drop_in(tmp_path):
    from python_tool_swap import fit_for

    (tmp_path / "requirements.txt").write_text("flake8==7.3.0\n", encoding="utf-8")
    fit, _reasons, _facts = fit_for("ruff-lint", ["flake8"], tmp_path, "",
                                    job_runs=["pip install -r requirements.txt pep8-naming",
                                              "pip install flake8-bugbear"])
    assert fit == "drop-in"


@pytest.mark.parametrize(("files", "job_runs", "gap"), [
    ({}, ["pip install flake8",
          "PIP_INDEX_URL=https://example.invalid/simple pip install flake8-local-extension"],
     "flake8-local-extension"),
    ({}, ["pip install flake8", "sudo -H python3 -m pip install flake8-local-extension"],
     "flake8-local-extension"),
    ({}, ["pip install flake8", "poetry run pip install flake8-local-extension"],
     "flake8-local-extension"),
    ({}, ["pip install flake8", "env PIP_NO_CACHE_DIR=1 uv pip install flake8-local-extension"],
     "flake8-local-extension"),
    ({}, ["pip install flake8", "pipx inject flake8 flake8-local-extension"],
     "could not be established"),
    ({}, ["pip install flake8", "poetry add --group lint flake8-local-extension"],
     "could not be established"),
    ({}, ["pip install flake8", "xargs pip install < plugins.txt"], "could not be established"),
    ({"pyproject.toml": '[project]\nname = "x"\nversion = "0"\n'
                        '[tool.hatch.envs.lint]\ndependencies = ["flake8", "flake8-local-extension"]\n'},
     [], "flake8-local-extension"),
    ({"pyproject.toml": '[tool.pdm.dev-dependencies]\nlint = ["flake8", "flake8-local-extension"]\n'},
     [], "flake8-local-extension"),
    ({"pyproject.toml": '[tool.uv]\ndev-dependencies = ["flake8", "flake8-local-extension"]\n'},
     [], "flake8-local-extension"),
    ({"requirements-dev.txt": "flake8\n", "requirements/lint.txt": "flake8-local-extension\n"},
     [], "flake8-local-extension"),
    ({"requirements.txt": "flake8\n",
      ".pre-commit-config.yaml": "repos:\n- repo: https://example.invalid/flake8\n  rev: '7'\n"
                                 "  hooks:\n  - id: flake8\n"
                                 "    additional_dependencies: [flake8-local-extension]\n"},
     [], "flake8-local-extension"),
])
def test_opt84_flake8_inventory_follows_prefixed_and_declared_installs(tmp_path, files, job_runs, gap):
    from python_tool_swap import fit_for

    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
    fit, reasons, _facts = fit_for("ruff-lint", ["flake8"], tmp_path, "", job_runs=job_runs)
    assert fit == "dual-run" and gap in " ".join(reasons), (fit, reasons)


def test_opt84_flake8_unparseable_pre_commit_config_is_held(tmp_path):
    from python_tool_swap import fit_for

    (tmp_path / "requirements.txt").write_text("flake8\n", encoding="utf-8")
    (tmp_path / ".pre-commit-config.yaml").write_text("repos: [\n", encoding="utf-8")
    assert fit_for("ruff-lint", ["flake8"], tmp_path, "", job_runs=[])[0] == "held"


@pytest.mark.parametrize(("tokens", "row", "after"), [
    ("poetry run python -m pip install -r requirements.txt", "pip",
     "uv pip install --python \"$(poetry run python -c 'import sys; print(sys.executable)')\" "
     "-r requirements.txt"),
    ("pip install -r requirements.txt", "pip",
     "uv pip install --python \"$(python -c 'import sys; print(sys.executable)')\" "
     "-r requirements.txt"),
    ("python3.12 -m pip install requests==2.32.4", "pip",
     "uv pip install --python \"$(python3.12 -c 'import sys; print(sys.executable)')\" "
     "requests==2.32.4"),
    ("uv run mypy .", "python-typecheck",
     "uvx ty check --python \"$(uv run python -c 'import sys; print(sys.executable)')\" ."),
])
def test_opt84_python_benchmark_keeps_the_measured_environment(tokens, row, after):
    import shlex
    from python_tool_swap import benchmark_commands

    assert benchmark_commands(row, shlex.split(tokens), "") == [
        f"(time {tokens})", f"(time {after})"]


@pytest.mark.parametrize("install", ["poetry install --with lint", "uv sync --frozen",
                                     "PIP_NO_CACHE_DIR=1 python -m pip install flake8-bugbear",
                                     "sudo -u ci pip install pep8-naming"])
def test_opt84_flake8_declared_or_supported_installs_keep_the_drop_in(tmp_path, install):
    from python_tool_swap import fit_for

    (tmp_path / "requirements.txt").write_text("flake8==7.3.0\n", encoding="utf-8")
    fit, reasons, _facts = fit_for("ruff-lint", ["flake8"], tmp_path, "", job_runs=[install])
    assert fit == "drop-in", reasons
