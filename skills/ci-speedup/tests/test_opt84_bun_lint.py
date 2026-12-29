"""OPT84's oxlint row: an oxlint run on a drilled long pole, and `bun lint` as
its native replacement, plus the two rails that ride on Bun swaps (#574).

`bun lint` reads the existing `.oxlintrc.json`, its `jsPlugins` and the inline
suppressions, so the validation is a side-by-side run whose PROBLEM SETS are
diffed (not their counts) with the warning gate kept the same on both sides.
A step already running Bun's linter is `target_already_in_use`, including
`bun lint` inside the package's own `lint` script and `bun lint --no-script`,
which Bun's docs define as the linter itself, never the script.

The report half pins the card's oxlint recipe, the pre-release pin rail on
Bun rows, and the side-by-side failure classes of the test-runner recipe, each
against the verifier's copy.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_SKILL_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_SKILL_DIR / "scripts"))
sys.path.insert(0, str(_SKILL_DIR / "tests"))
import blocking_path as bp  # noqa: E402
import collect_runs as cr  # noqa: E402
import test_opt84_render as rn  # noqa: E402  (helpers only, read-only)
import test_opt84_tool_swap as ts  # noqa: E402  (helpers only, read-only)
import verify_report as vr  # noqa: E402

_OXLINT_VERSIONS = {"": {"oxlint": "^1.20.0", "typescript": "^5.6.2"}}


def _block(scripts=None):
    return ts._block(scripts={"": {}} if scripts is None else scripts,
                     tool_versions=_OXLINT_VERSIONS, configs=[], facts={})


# ---- the engine ---------------------------------------------------------------

@pytest.mark.parametrize(("run", "scripts", "leaf"), [
    ("npx oxlint --deny-warnings .", {}, "oxlint --deny-warnings ."),
    ("pnpm lint", {"lint": "oxlint --deny-warnings ."}, "oxlint --deny-warnings ."),
    ("pnpm exec oxlint -c .oxlintrc.json src", {}, "oxlint -c .oxlintrc.json src"),
])
def test_a_heavy_oxlint_step_gets_the_bun_lint_row(run, scripts, leaf):
    out, withheld, cands = ts._run({"run": run}, block=_block({"": scripts}))
    assert len(out) == 1, (withheld, cands)
    f = out[0]
    assert ts._rows(f) == ["oxlint"]
    t = ts._tool(f, "oxlint")
    assert t["leaf_command"] == leaf
    assert t["source_tool"] == "oxlint" and t["target"] == "bun lint"
    assert t["source_version"] == "^1.20.0"
    # Always a side-by-side validation: the problem sets are diffed, not counted.
    assert t["fit"] == "dual-run"
    why = " ".join(t["fit_reasons"])
    assert "problem sets" in why and "suppressions" in why and "not only" in why
    assert t["docs_url"] == "https://bun.com/docs/lint"
    assert t["migration_docs_url"] == "https://bun.com/guides/lint/migrate-from-oxlint"
    assert t["published_range"] == "no published range established"
    # A swap Bun's own docs describe as a command change, not an ESLint coverage risk.
    assert f["risk"] == "MEDIUM" and f["severity"] == "MEDIUM"
    assert f["sizing_basis"] == "uncredited" and f["runner_min_saving"] is None


@pytest.mark.parametrize(("leaf_run", "want"), [
    ("npx oxlint --deny-warnings .",
     "(time bun lint --no-script --deny-warnings .)"),
    ("npx oxlint --max-warnings 0 src",
     "(time bun lint --no-script --max-warnings 0 src)"),
    ("npx oxlint", "(time bun lint --no-script)"),
])
def test_the_bun_lint_benchmark_keeps_every_flag_and_never_runs_the_lint_script(
        leaf_run, want):
    out, withheld, _c = ts._run({"run": leaf_run}, block=_block())
    assert len(out) == 1, withheld
    before, after = ts._tool(out[0], "oxlint")["benchmark_commands"]
    assert before.startswith("(time ") and "oxlint" in before
    assert after == want


def test_the_warning_gate_is_named_when_the_step_denies_warnings():
    out, _w, _c = ts._run({"run": "npx oxlint --deny-warnings ."}, block=_block())
    why = " ".join(ts._tool(out[0], "oxlint")["fit_reasons"])
    assert "--deny-warnings" in why
    out, _w, _c = ts._run({"run": "npx oxlint ."}, block=_block())
    assert "--deny-warnings" not in " ".join(ts._tool(out[0], "oxlint")["fit_reasons"])


def test_oxlint_beside_eslint_reports_the_bun_lint_row_and_keeps_eslint_silenced():
    out, withheld, cands = ts._run({"run": "npx oxlint . && npx eslint ."})
    assert len(out) == 1, (withheld, cands)
    assert ts._rows(out[0]) == ["oxlint"]


def test_oxlint_beside_another_command_says_the_ceiling_is_the_whole_shared_step():
    # ESLint is what keeps a step like this on the pole and it still runs after
    # the swap: the card must not read the whole step's p50 as oxlint's time.
    out, withheld, _c = ts._run({"run": "npx oxlint . && npx eslint ."})
    assert len(out) == 1, withheld
    why = " ".join(ts._tool(out[0], "oxlint")["fit_reasons"])
    assert "this step also runs `eslint .`" in why
    assert "how much of it oxlint takes is unknown until measured" in why
    out, _w, _c = ts._run({"run": "npx oxlint ."}, block=_block())
    assert "also runs" not in " ".join(ts._tool(out[0], "oxlint")["fit_reasons"])


def test_bun_run_lint_always_runs_the_script_even_with_no_script_forwarded():
    # `--no-script` makes `bun lint` the linter; `bun run lint` is still the script.
    out, withheld, _c = ts._run({"run": "bun run lint --no-script"},
                                block=_block({"": {"lint": "oxlint ."}}))
    assert len(out) == 1, withheld
    assert ts._rows(out[0]) == ["oxlint"]


@pytest.mark.parametrize(("run", "scripts"), [
    ("bun lint", {}),
    ("bun lint --deny-warnings .", {}),
    ("npx oxlint . && bun lint", {}),
    # Bun's docs: inside the package's own `lint` script, `bun lint` is the
    # linter, and `--no-script` is always the linter.
    ("pnpm lint", {"lint": "bun lint --deny-warnings ."}),
    ("bun lint", {"lint": "bun lint --deny-warnings ."}),
    ("bun lint --no-script", {"lint": "oxlint ."}),
])
def test_a_step_already_on_bun_lint_is_target_already_in_use(run, scripts):
    out, withheld, cands = ts._run({"run": run}, block=_block({"": scripts}))
    assert out == [] and withheld == {"target_already_in_use": 1}, (withheld, cands)
    assert cands == []


def test_bun_lint_that_runs_the_lint_script_reads_the_script():
    out, withheld, _c = ts._run({"run": "bun lint"}, block=_block({"": {"lint": "oxlint ."}}))
    assert len(out) == 1, withheld
    assert ts._rows(out[0]) == ["oxlint"]


def test_the_bun_builtin_reading_is_confined_to_the_all_leaves_read():
    # OPT82's lint resolver keeps its own verdicts: the guard is `relevant is None`.
    res = cr._resolve_run_leaves("pnpm lint", "", {"": {"lint": "bun lint ."}})
    assert res.unresolved == [] and [lf["command"] for lf in res.leaves] == ["bun lint ."]
    res = cr._resolve_run_leaves("bun fmt --no-script --check", "",
                                 {"": {"fmt": "oxfmt ."}})
    assert [lf["command"] for lf in res.leaves] == ["bun fmt --no-script --check"]
    # OPT82's own read still follows `bun lint --no-script` into the script.
    v = cr._opt82_resolve_lint("bun lint --no-script", "", {"": {"lint": "eslint ."}})
    assert v is not None and v[0] == "eslint", v


def test_a_quick_oxlint_step_is_below_the_floor():
    out, withheld, _c = ts._run({"run": "npx oxlint ."}, pole=ts._pole(19.0),
                                block=_block())
    assert out == [] and withheld == {"no_candidate_step": 1}


# ---- the card and the verifier --------------------------------------------------

def _oxlint_tool(fit="dual-run", reasons=None):
    return {"row": "oxlint", "leaf_command": "oxlint --deny-warnings .",
            "source_tool": "oxlint", "target": "bun lint", "fit": fit,
            "fit_reasons": list(reasons if reasons is not None else [
                "strip the inline suppressions, run both linters on the same commit "
                "and diff the two problem sets, not only their counts"]),
            "source_version": "^1.20.0",
            "benchmark_commands": ["(time npx oxlint --deny-warnings .)",
                                   "(time bun lint --no-script --deny-warnings .)"],
            "docs_url": cr._OPT84_DOCS["oxlint"]["docs_url"],
            "published_range": cr._OPT84_TABLE["oxlint"]["published_range"],
            "migration_docs_url": cr._OPT84_DOCS["oxlint"]["migration_docs_url"]}


def _oxlint_report(tool=None):
    f = rn._finding([tool or _oxlint_tool()])
    f["tool_swap"]["command"] = "npx oxlint --deny-warnings ."
    return rn._doc_and_report(f)


def test_the_card_names_bun_lint_with_its_recipe_and_the_pre_release_rail(tmp_path):
    doc, report = _oxlint_report()
    flat = rn._flat(report)
    assert "- **oxlint → `bun lint`:** runs `oxlint --deny-warnings .`" in report
    assert rn._flat(bp._OPT84_OXLINT_RECIPE) in flat
    assert rn._flat(bp._OPT84_PRERELEASE_RAIL) in flat
    assert "migration guide: https://bun.com/guides/lint/migrate-from-oxlint" in flat
    c = rn._check(tmp_path, doc, report)
    assert c.ok, c.detail


def test_the_verifier_holds_the_oxlint_recipe_to_its_row(tmp_path):
    doc, report = _oxlint_report()
    broken = report.replace(bp._OPT84_OXLINT_RECIPE, "Swap oxlint for bun lint")
    c = rn._check(tmp_path, doc, broken)
    assert not c.ok and "oxlint recipe" in c.detail, c.detail
    # …and the recipe never rides on a card without the row.
    doc2, report2 = rn._doc_and_report()
    extra = report2.replace("- **Ceiling:**",
                            f"- **{bp._OPT84_OXLINT_RECIPE}.**\n- **Ceiling:**", 1)
    c = rn._check(tmp_path, doc2, extra)
    assert not c.ok and "oxlint recipe" in c.detail, c.detail


def test_the_verifier_holds_the_pre_release_rail_to_the_bun_rows(tmp_path):
    doc, report = _oxlint_report()
    broken = report.replace(bp._OPT84_PRERELEASE_RAIL, "Use the latest canary")
    c = rn._check(tmp_path, doc, broken)
    assert not c.ok and "pre-release" in c.detail, c.detail


def test_an_oxlint_row_stamped_drop_in_fails_the_verifier(tmp_path):
    doc, report = _oxlint_report(_oxlint_tool("drop-in", []))
    c = rn._check(tmp_path, doc, report)
    assert not c.ok and "oxlint row" in c.detail, c.detail


def test_an_oxlint_row_on_a_step_already_running_bun_lint_fails_the_verifier(tmp_path):
    f = rn._finding([_oxlint_tool()])
    f["tool_swap"]["resolved_leaves"] = ["oxlint --deny-warnings .", "bun lint"]
    doc, report = rn._doc_and_report(f)
    c = rn._check(tmp_path, doc, report)
    assert not c.ok and "already running `bun lint`" in c.detail, c.detail


def test_the_test_runner_card_classifies_differing_failures(tmp_path):
    tool = rn._tool("test", "dual-run", ["Bun changes the runtime under test"])
    f = rn._finding([tool])
    f.update(severity="HIGH", risk="HIGH")
    f["tool_swap"].update(category="test", command="vitest run")
    doc, report = rn._doc_and_report(f)
    doc["pr_critical_path"]["poles"][0]["steps"][1]["category"] = "test"
    flat = rn._flat(report)
    assert rn._flat(bp._OPT84_TEST_FAILURE_CLASSES) in flat
    assert rn._flat(bp._OPT84_PRERELEASE_RAIL) in flat
    assert rn._check(tmp_path, doc, report).ok
    broken = report.replace(bp._OPT84_TEST_FAILURE_CLASSES,
                            "Retry the tests that fail on the new runner")
    c = rn._check(tmp_path, doc, broken)
    assert not c.ok and "failure classes" in c.detail, c.detail


def test_the_failure_classes_never_allow_a_retry_timeout_or_skip_as_the_fix():
    text = bp._OPT84_TEST_FAILURE_CLASSES
    assert "runner incompatibility" in text
    assert "leak or an order dependency" in text
    assert "never by retries, longer timeouts or skips" in text


def test_the_verifier_copies_of_the_new_card_lines_equal_the_renderers():
    assert vr._VR_OPT84_OXLINT_RECIPE == bp._OPT84_OXLINT_RECIPE
    assert vr._VR_OPT84_PRERELEASE_RAIL == bp._OPT84_PRERELEASE_RAIL
    assert vr._VR_OPT84_TEST_FAILURE_CLASSES == bp._OPT84_TEST_FAILURE_CLASSES
    assert vr._VR_OPT84_BUN_ROWS == bp._OPT84_BUN_ROWS == frozenset({"oxlint", "test"})
