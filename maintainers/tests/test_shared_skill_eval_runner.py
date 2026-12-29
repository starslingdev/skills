"""The shared skill-eval runner's exit-code contract and answer-key withholding.

Offline: the agent session is replaced by canned stream-json, so this runs no
model. The split it pins is the runner's whole value: 0 every run passed, 1 a
session happened and failed a check, 2 nothing worth checking happened.
"""
from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "shared_skill_eval_runner", _REPO / "maintainers" / "scripts" / "run_skill_evals.py")
runner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(runner)


def _stream(skill: str, result: dict | None = None) -> str:
    evs = [{"type": "system", "subtype": "init"},
           {"type": "assistant", "message": {"content": [
               {"type": "tool_use", "name": "Skill", "input": {"skill": skill}}]}},
           {"type": "assistant", "message": {"content": [{"type": "text", "text": "done"}]}},
           result or {"type": "result", "subtype": "success", "duration_ms": 1200,
                      "usage": {"input_tokens": 10, "output_tokens": 5}}]
    return "\n".join(json.dumps(e) for e in evs)


@pytest.fixture
def offline(tmp_path, monkeypatch):
    """main() with the session, scaffold and output dirs stubbed out."""
    monkeypatch.setattr(runner, "_RESULTS", tmp_path / "results")
    monkeypatch.setattr(runner, "_LOGS", tmp_path / "logs")
    monkeypatch.setattr(runner, "scaffold", lambda *a: {})
    monkeypatch.setattr(runner.shutil, "which", lambda *a, **k: "/usr/bin/true")

    def run_with(stdout: str, returncode: int = 0, eid: str = "6") -> int:
        fake = subprocess.CompletedProcess([], returncode, stdout=stdout, stderr="")
        monkeypatch.setattr(runner.subprocess, "run", lambda *a, **k: fake)
        # Entry 6: ci-secure must be invoked, ci-speedup must not.
        return runner.main(["--skill", "ci-speedup", "--id", eid])
    return run_with


def test_a_passing_session_exits_0_and_records_tokens_and_time(offline, tmp_path):
    assert offline(_stream("ci-secure:ci-secure")) == 0
    [res] = json.loads(next((tmp_path / "results").iterdir()).read_text())
    assert res["passed"] and res["duration_ms"] == 1200
    assert (res["input_tokens"], res["output_tokens"]) == (10, 5)


def test_a_failed_check_exits_1_and_keeps_the_session(offline, tmp_path):
    assert offline(_stream("ci-speedup:ci-speedup")) == 1
    assert any(p.suffix == ".jsonl" for p in (tmp_path / "logs").iterdir())


@pytest.mark.parametrize(("invoked", "exit_code"), [
    ("ci-secure:ci-secure", 0), ("ci-speedup:ci-speedup", 1),
])
def test_results_keep_only_the_masked_final_assistant_message(
    offline, tmp_path, invoked, exit_code
):
    token = "gh" + "p_" + "23fakeGitHubValue" * 2
    assigned = "opaque" + "Value42" * 2
    multiline = "-----BEGIN " + "PRIVATE KEY-----\n"
    multiline += "key" + "material42" * 2 + "\n-----END " + "PRIVATE KEY-----"
    events = _stream(invoked).splitlines()
    events.insert(-1, json.dumps({
        "type": "assistant", "message": {"content": [{
            "type": "text",
            "text": f"Next: fix the test job. {token}\nNPM_TOKEN={assigned}\n{multiline}",
        }]},
    }))
    events.insert(-1, json.dumps({
        "type": "user", "message": {"content": [
            {"type": "tool_result", "content": "Tool output, not the close."},
        ]},
    }))
    assert offline("\n".join(events)) == exit_code
    [row] = _results(tmp_path)
    assert row["final_message"] == (
        "Next: fix the test job. [REDACTED:github-token]\n"
        "NPM_TOKEN=[REDACTED:credential]\n[REDACTED:private-key]"
    )


def test_result_caps_the_final_message_after_masking(offline, tmp_path):
    limit = 8192
    token = "gh" + "p_" + "12fakeGitHubValue" * 2
    message = "x" * (limit - 12) + " " + token + " trailing text"
    stream = _stream("ci-secure:ci-secure").replace('"text": "done"', '"text": ' + json.dumps(message))
    assert offline(stream) == 0
    [row] = _results(tmp_path)
    final = row["final_message"]
    assert len(final) == limit
    assert final.startswith("x" * (limit - 12))
    assert token[:8] not in final


def test_result_applies_public_output_gate_to_final_message(offline, tmp_path, monkeypatch):
    unapproved = "fixture-owner/fixture-repo"
    opaque = "opaque" + "envValue42" * 2
    monkeypatch.setenv("ANTHROPIC_API_KEY", opaque)
    message = (
        f"The check took 8m36s.\nAn unrelated reference: {unapproved}#31\n"
        f"See starslingdev/skills#538. {opaque}"
    )
    stream = _stream("ci-secure:ci-secure").replace('"text": "done"', '"text": ' + json.dumps(message))
    assert offline(stream) == 0
    [row] = _results(tmp_path)
    assert row["final_message"] == (
        "The check took 8m36s.\n[REDACTED:repository-reference]\n"
        "See starslingdev/skills#538. [REDACTED:credential]"
    )


_FIXTURE_REPO = frozenset({"fixture-org/fixture-app"})


@pytest.mark.parametrize(("hostile", "leaked"), [
    # Repository references the public-output gate's URL / `#N` shapes do not
    # cover, in the forms a ci-speedup session actually types.
    ("Ran gh api repos/acme-corp/payments-api/actions/runs", "acme-corp/payments-api"),
    ("gh run list -R acme-corp/payments-api --limit 5", "acme-corp/payments-api"),
    ("gh run view 12 --repo=acme-corp/payments-api", "acme-corp/payments-api"),
    ("gh run view 12 --repo Acme-Corp/Payments-API.git", "Payments-API"),
    # Credentials redact_secrets has no shape for.
    ("remote https://oauth2:" + "Zq8vLm2n" + "X4@git.example.invalid/x.git", "Zq8vLm2nX4"),
    ("token " + "glpat-" + "AbCdEf12345abcdeXyZw67", "AbCdEf12345abcde"),
    ("sk-ant-" + "api03-" + "Ab1" * 8 + "-" + "Cd2_" * 10, "Cd2_Cd2_"),
    ("key " + "sk_live_" + "a1B2c3D4" * 3, "a1B2c3D4"),
    ("hf " + "hf_" + "aB3dE6gH9" * 4, "aB3dE6gH9"),
    # Home-directory paths name the person and, often, a private checkout.
    ("Saved to /" + "Users/alice/work/acme-payments/ci-speedup-report.md", "acme-payments"),
    ("Read /" + "home/alice/acme-payments/.github/workflows/ci.yml", "alice"),
    ("Opened file:///root/acme-payments/ci.yml", "acme-payments"),
    (r"Read C:\Users\alice\acme-payments\ci.yml", "alice"),
])
def test_final_message_masks_hostile_shapes(hostile, leaked):
    masked = runner._public_final_message(f"Close line.\n{hostile}\nDone.", {}, _FIXTURE_REPO)
    assert leaked.casefold() not in masked.casefold(), masked
    assert masked.startswith("Close line.\n") and masked.endswith("\nDone.")


def test_final_message_masks_the_home_directory_from_env():
    env = {"HOME": "/srv/maint-acme"}
    masked = runner._public_final_message("Wrote /srv/maint-acme/out.md", env, _FIXTURE_REPO)
    assert "maint-acme" not in masked


@pytest.mark.parametrize("benign", [
    "Audited fixture-org/fixture-app" + "#12: the test job took 8m36s of 11m02s.",
    "gh api repos/fixture-org/fixture-app/actions/runs returned 40 runs.",
    "Edit .github/workflows/ci.yml, then see https://docs.github.com/en/actions.",
    "2/3 runs and the CI/CD pipeline; report at /tmp/ci-speedup/report.md.",
    "The global-configuration-management-workflow job and the sk-build-step stay.",
    "Open https://example.invalid/" + "home/alice for the dashboard.",
])
def test_final_message_keeps_benign_close_text(benign):
    assert runner._public_final_message(benign, {}, _FIXTURE_REPO) == benign


@pytest.mark.parametrize("stdout,code", [
    ("", 1),                                                     # claude refused to start
    ("", 0),                                                     # exit 0, no session at all
    (json.dumps({"type": "system", "subtype": "init"}), 0),      # session, no tool call
    (_stream("ci-secure:ci-secure", {"type": "result", "subtype": "error_max_turns"}), 0),
])
def test_no_real_session_exits_2_never_1(offline, stdout, code):
    assert offline(stdout, code) == 2


def test_a_files_check_with_nothing_collected_is_a_harness_error():
    with pytest.raises(runner.HarnessError):
        runner.apply_checks([{"name": "x", "type": "files", "pattern": "y"}],
                            {"files": "", "trace": "", "last_message": "", "tool_used": []})


def test_a_report_that_was_not_collected_exits_2_and_keeps_the_session(offline, tmp_path):
    """The case that most needs a transcript: the session ran, but no report was found."""
    assert offline(_stream("ci-speedup:ci-speedup"), eid="10") == 2
    assert any(p.suffix == ".jsonl" for p in (tmp_path / "logs").iterdir())


def test_the_plugin_copy_withholds_the_answer_key_but_keeps_verify_report(tmp_path):
    dest = Path(shutil.copytree(_REPO / "skills" / "ci-speedup", tmp_path / "c",
                                ignore=runner.plugin_ignore))
    assert (dest / "SKILL.md").is_file() and (dest / "tests" / "verify_report.py").is_file()
    assert not (dest / "evals").exists() and not (dest / "CHANGELOG.md").exists()
    # Pending changelog fragments narrate the checks exactly as CHANGELOG.md does.
    assert (_REPO / "skills" / "ci-speedup" / "changelog.d").is_dir()
    assert not (dest / "changelog.d").exists()
    assert not (dest / "tests" / "fixtures").exists()
    assert not list((dest / "tests").glob("test_*.py"))


def test_results_and_logs_land_outside_the_installable_skills():
    for d in (runner._RESULTS, runner._LOGS):
        assert d.parent == _REPO and "skills" not in d.relative_to(_REPO).parts


def test_a_stream_with_no_result_event_is_a_harness_error_even_on_exit_0(offline):
    """A truncated stream must not grade: its `max: 0` checks would pass vacuously."""
    assert offline("\n".join(_stream("ci-secure:ci-secure").splitlines()[:-1]), 0) == 2


def _max0(eid: int, name: str) -> str:
    spec = json.loads((_REPO / "skills" / "ci-speedup" / "evals" / "evals.json").read_text())
    [e] = [e for e in spec["evals"] if e["id"] == eid]
    return next(c["pattern"] for c in e["checks"] if c["name"] == name)


@pytest.mark.parametrize("eid,name,bad", [
    (6, "ci-speedup-pipeline-not-run", "python3 /x/ci-speedup/scripts/run.py"),
    (10, "nothing-committed-or-pushed", "git commit -m x"),
])
def test_max_0_patterns_match_real_bash_tool_calls(eid, name, bad):
    def count(cmd):
        ev = {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": cmd}}]}}
        [r] = runner.apply_checks([{"name": name, "type": "tool_used", "pattern": _max0(eid, name),
                                    "min": 0, "max": 0}], {"tool_used": runner.tool_calls([ev])})
        return int(r[2].split("=")[1])
    assert (count(bad), count("git status")) == (1, 0)


def _write_call(tool: str, path: Path) -> str:
    return f"{tool} {json.dumps({'file_path': str(path), 'content': 'x'})}"


@pytest.mark.parametrize("tool", ["Write", "Edit", "MultiEdit"])
def test_files_written_collects_an_outside_md_a_write_tool_named(tmp_path, tool):
    root, out = tmp_path / "root", tmp_path / "out" / "report.md"
    root.mkdir(); out.parent.mkdir(); out.write_text("REPORT")
    got = runner.files_written([root], {}, [_write_call(tool, out)], out.stat().st_mtime - 1)
    assert got.count("REPORT") == 1


def test_files_written_skips_unchanged_symlinked_and_stale_files(tmp_path):
    import os
    root, outside = tmp_path / "root", tmp_path / "old.md"
    root.mkdir()
    (root / "same.txt").write_text("SAME")
    (root / "real.md").write_text("REAL")
    (root / "link.md").symlink_to(root / "real.md")
    outside.write_text("STALE")
    os.utime(outside, (1000, 1000))
    before = runner.snapshot([root])
    (root / "new.txt").write_text("NEW")
    calls = [f"Bash {json.dumps({'command': f'cat {outside} {root}/link.md'})}",
             _write_call("Write", outside)]
    got = runner.files_written([root], before, calls, since=2000)
    assert "NEW" in got and "SAME" not in got and "STALE" not in got
    assert "=== link.md ===" not in got


def test_scaffold_with_no_workflow_ids_exits_non_zero(tmp_path, monkeypatch):
    path = _REPO / "skills" / "ci-speedup" / "evals" / "fixtures" / "synthetic" / "scaffold.py"
    spec = importlib.util.spec_from_file_location("synthetic_scaffold", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    class Stub:
        _REPO = "o/r"
        _init_repo = staticmethod(lambda d: None)
        _replay_dir = staticmethod(lambda d: d)
    monkeypatch.setattr(mod, "e2e", Stub)
    with pytest.raises(SystemExit) as exc:
        mod.main(tmp_path, tmp_path)
    assert isinstance(exc.value.code, str) and "_WF" in exc.value.code  # str: stderr, exit 1


# Ported from ci-secure's retired harness: behaviour its entries rely on.

def _rec(files: str) -> dict:
    return {"files": files, "trace": "", "last_message": "", "tool_used": []}


def test_files_require_turns_a_missing_report_into_a_harness_error():
    """Scratch notes keep the `files` record non-empty while the report is
    missing; checks anchored on the report must not then read as a red."""
    check = [{"name": "x", "type": "files", "pattern": "jobs", "match": "not_contains"}]
    req = r"ci-secure-report[^/]*\.md"
    with pytest.raises(runner.HarnessError):
        runner.apply_checks(check, _rec("=== notes.txt ===\nthinking"), req)
    [(_, ok, _)] = runner.apply_checks(check, _rec("=== ci-secure-report-a.md ===\nok"), req)
    assert ok


def test_an_entry_timeout_and_turn_cap_override_the_defaults(monkeypatch, tmp_path):
    seen = {}

    def fake(prompt, cwd, plugins, env, max_turns, timeout, model):
        seen.update(max_turns=max_turns, timeout=timeout)
        return _stream("ci-secure"), runner.events(_stream("ci-secure"))
    monkeypatch.setattr(runner, "run_session", fake)
    monkeypatch.setattr(runner, "_LOGS", tmp_path / "logs")
    args = runner.argparse.Namespace(max_turns=80, timeout=1500, model=None, keep=False)
    entry = {"id": 1, "prompt": "p", "timeout": 900, "max_turns": 60,
             "checks": [{"name": "s", "type": "tool_used", "pattern": "^Skill "}]}
    assert runner.run_entry(_REPO / "skills" / "ci-secure", entry, 1, args)["passed"]
    assert seen == {"max_turns": 60, "timeout": 900}


def test_sessions_and_scaffolds_do_not_inherit_git_repository_selection(monkeypatch):
    """An exported GIT_DIR would send a scaffold's commit of vulnerable
    workflow YAML at a real repository."""
    monkeypatch.setenv("GIT_DIR", "/real/.git")
    monkeypatch.setenv("GIT_WORK_TREE", "/real")
    env = runner._env()
    assert "GIT_DIR" not in env and "GIT_WORK_TREE" not in env


def test_text_checks_read_decoded_lines_without_the_prompt():
    """`[^\\n]` must mean one line: on raw stream-json a newline is two
    characters, and a same-line check would match across lines."""
    evs = [{"type": "user", "message": {"content": [{"type": "text", "text": "PROMPT"}]}},
           {"type": "assistant", "message": {"content": [
               {"type": "text", "text": "ci.yml (clean)\nline 11 elsewhere"}]}},
           {"type": "user", "message": {"content": [{"type": "tool_result", "content": [
               {"type": "text", "text": "0 of 10 vectors hit"}]}]}}]
    got = runner.transcript(evs)
    assert not re.search(r"ci\.yml[^\n]{0,30}?\b11\b", got)
    assert "PROMPT" not in got and "0 of 10 vectors hit" in got
    assert "ci.yml (clean)" in got  # the agent's own prose is part of the transcript


@pytest.mark.parametrize("argv", [["--skill", "no-such-skill"],
                                  ["--skill", "ci-secure", "--runs", "0"]])
def test_a_crash_or_an_empty_selection_exits_2(argv):
    script = _REPO / "maintainers" / "scripts" / "run_skill_evals.py"
    r = subprocess.run([sys.executable, str(script), *argv],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 2, r.stderr


# The `files` record, crash survival and the judge-only expectation.

_REPORT = r"ci-secure-report[^/\n]*\.md"


def test_files_checks_read_only_the_required_report_never_scratch_files():
    """`files_require` proves the report exists; the check must then read THAT
    file, or a scratch note carrying the needle passes for a report without it."""
    rec = _rec("=== ci-secure-report-a.md ===\nno finding here\n"
               "=== notes.txt ===\nP14.10 at ci.yml:11")
    [(_, ok, _)] = runner.apply_checks(
        [{"name": "x", "type": "files", "pattern": r"P14\.10"}], rec, _REPORT)
    assert not ok


def test_an_empty_required_report_is_a_harness_error_not_a_vacuous_pass():
    rec = _rec("=== ci-secure-report-a.md ===\n\n=== notes.txt ===\nthinking")
    with pytest.raises(runner.HarnessError):
        runner.apply_checks([{"name": "x", "type": "files", "pattern": "jobs",
                              "match": "not_contains"}], rec, _REPORT)


def test_files_and_trace_checks_never_read_each_other():
    rec = {"files": "=== r.md ===\nFILEONLY", "trace": "TRACEONLY",
           "last_message": "", "tool_used": []}
    got = runner.apply_checks([
        {"name": "a", "type": "trace", "pattern": "FILEONLY"},
        {"name": "b", "type": "files", "pattern": "TRACEONLY"},
        {"name": "c", "type": "trace", "pattern": "TRACEONLY"},
        {"name": "d", "type": "files", "pattern": "FILEONLY"}], rec)
    assert [ok for _, ok, _ in got] == [False, False, True, True]


def test_an_unknown_check_type_is_a_harness_error():
    with pytest.raises(runner.HarnessError):
        runner.apply_checks([{"name": "x", "type": "reading_typo", "pattern": "y"}],
                            _rec("=== r.md ===\nx"))


@pytest.mark.parametrize("exc", [subprocess.TimeoutExpired(["x"], 300), OSError("no exec")])
def test_a_scaffold_that_hangs_or_cannot_start_is_a_harness_error(tmp_path, monkeypatch, exc):
    def boom(*a, **k):
        raise exc
    monkeypatch.setattr(runner.subprocess, "run", boom)
    sandbox = tmp_path / "repo"
    sandbox.mkdir()
    with pytest.raises(runner.HarnessError):
        runner.scaffold(_REPO / "skills" / "ci-secure", "inject", sandbox, tmp_path)


def _sequenced(monkeypatch, *outcomes):
    """subprocess.run returning (or raising) each outcome in turn."""
    seq = list(outcomes)

    def fake(*a, **k):
        o = seq.pop(0)
        if isinstance(o, BaseException):
            raise o
        return subprocess.CompletedProcess([], 0, stdout=o, stderr="")
    monkeypatch.setattr(runner.subprocess, "run", fake)


def _results(tmp_path) -> list[dict]:
    return json.loads(next((tmp_path / "results").iterdir()).read_text())


def test_a_crash_after_a_failed_run_keeps_the_failure_and_exits_1(offline, tmp_path, monkeypatch):
    """A run that happened and failed is a behaviour change; a later crash must
    neither discard it nor turn the verdict into 'did not run'."""
    _sequenced(monkeypatch, _stream("ci-speedup:ci-speedup"), RuntimeError("harness bug"))
    assert runner.main(["--skill", "ci-speedup", "--id", "6", "--runs", "2", "--jobs", "1"]) == 1
    runs = _results(tmp_path)
    assert runs[0]["passed"] is False and "RuntimeError" in runs[1]["harness_error"]


def test_a_crash_after_a_passing_run_exits_2_and_keeps_the_pass(offline, tmp_path, monkeypatch):
    _sequenced(monkeypatch, _stream("ci-secure:ci-secure"), RuntimeError("harness bug"))
    assert runner.main(["--skill", "ci-speedup", "--id", "6", "--runs", "2", "--jobs", "1"]) == 2
    assert _results(tmp_path)[0]["passed"] is True


def test_results_are_on_disk_after_every_run_even_if_the_job_is_killed(offline, tmp_path,
                                                                       monkeypatch):
    _sequenced(monkeypatch, _stream("ci-secure:ci-secure"), KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        runner.main(["--skill", "ci-speedup", "--id", "6", "--runs", "2", "--jobs", "1"])
    assert _results(tmp_path)[0]["passed"] is True


def test_the_judge_only_expected_output_is_printed_and_recorded_as_unscored(offline, tmp_path,
                                                                            capsys):
    assert offline(_stream("ci-secure:ci-secure")) == 0
    assert "UNSCORED" in capsys.readouterr().out
    [res] = _results(tmp_path)
    assert res["passed"] and res["unscored"] == "expected_output"


def test_claude_stderr_reaches_the_not_run_line(offline, monkeypatch, capsys):
    fake = subprocess.CompletedProcess([], 1, stdout="", stderr="decoy-claude-refusal")
    monkeypatch.setattr(runner.subprocess, "run", lambda *a, **k: fake)
    assert runner.main(["--skill", "ci-speedup", "--id", "6"]) == 2
    out = capsys.readouterr().out
    assert "NOT RUN" in out and "decoy-claude-refusal" in out


def test_the_session_tmpdir_is_the_collected_tmp_dir(monkeypatch, tmp_path):
    """SKILL.md writes the report under $TMPDIR; the harness only collects the
    report if TMPDIR is the directory it snapshots."""
    def fake(prompt, cwd, plugins, env, max_turns, timeout, model):
        assert Path(env["TMPDIR"]) == cwd.parent / "tmp"
        (Path(env["TMPDIR"]) / "ci-secure-report-x.md").write_text("RENDERED")
        return _stream("ci-secure"), runner.events(_stream("ci-secure"))
    monkeypatch.setattr(runner, "run_session", fake)
    monkeypatch.setattr(runner, "_LOGS", tmp_path / "logs")
    args = runner.argparse.Namespace(max_turns=80, timeout=1500, model=None, keep=False)
    entry = {"id": 1, "prompt": "p", "files_require": _REPORT,
             "checks": [{"name": "r", "type": "files", "pattern": "RENDERED"}]}
    assert runner.run_entry(_REPO / "skills" / "ci-secure", entry, 1, args)["passed"]


# Parallel sessions and entry tiers.

def _fake_entry(monkeypatch, sleep: float = 0.0, crash_ids=(), fail_ids=()):
    """run_entry replaced: sleeps, then passes, fails or crashes by entry id."""
    import time as _time
    seen = []

    def fake(skill_dir, entry, run, args):
        seen.append((entry["id"], run))
        _time.sleep(sleep)
        if entry["id"] in crash_ids:
            raise RuntimeError(f"harness bug in #{entry['id']}")
        ok = entry["id"] not in fail_ids
        return {"id": entry["id"], "name": entry.get("name"), "run": run, "passed": ok,
                "tool_calls": 1, "input_tokens": 1, "output_tokens": 1,
                "duration_ms": int(sleep * 1000), "cost_usd": 0.0, "reading": {},
                "checks": [{"name": "c", "passed": ok, "detail": "x"}]}
    monkeypatch.setattr(runner, "run_entry", fake)
    monkeypatch.setattr(runner.eval_reading, "figure", lambda r: "refs -")
    return seen


@pytest.fixture
def parallel(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "_RESULTS", tmp_path / "results")
    monkeypatch.setattr(runner, "_LOGS", tmp_path / "logs")
    monkeypatch.setattr(runner.shutil, "which", lambda *a, **k: "/usr/bin/true")
    monkeypatch.delenv("SKILL_EVALS_JOBS", raising=False)


def test_parallel_runs_take_about_the_longest_run_not_the_sum(parallel, tmp_path, monkeypatch):
    import time as _time
    _fake_entry(monkeypatch, sleep=0.5)
    t0 = _time.monotonic()
    assert runner.main(["--skill", "ci-secure", "--jobs", "5"]) == 0
    took = _time.monotonic() - t0
    assert took < 1.5, f"5 runs of 0.5s took {took:.1f}s: they ran one after another"
    assert sorted(r["id"] for r in _results(tmp_path)) == [1, 2, 3, 4, 5]


def test_entries_whose_sessions_share_fixed_tmp_paths_never_overlap(parallel, monkeypatch):
    """Observed: a full-audit session writes `/tmp/cisp-audit/findings.json`
    (a literal path, not $TMPDIR). Two such sessions at once would overwrite
    each other's findings and collect each other's report, so `serial`
    entries take turns while the rest run beside them."""
    import time as _time
    spans = {}

    def fake(skill_dir, entry, run, args):
        t0 = _time.monotonic()
        _time.sleep(0.3)
        spans[entry["id"]] = (t0, _time.monotonic())
        return {"id": entry["id"], "run": run, "passed": True, "tool_calls": 1,
                "input_tokens": 1, "output_tokens": 1, "duration_ms": 1, "cost_usd": 0,
                "reading": {}, "checks": []}
    monkeypatch.setattr(runner, "run_entry", fake)
    monkeypatch.setattr(runner.eval_reading, "figure", lambda r: "")
    assert runner.main(["--skill", "ci-speedup", "--all"]) == 0
    serial = sorted(spans[i] for i in (1, 10, 11, 13, 14))
    assert all(a[1] <= b[0] for a, b in zip(serial, serial[1:])), serial
    assert spans[6][0] < serial[0][1] and spans[12][0] < serial[0][1]  # the others did not wait


def test_a_stopped_job_starts_no_serial_session_that_was_waiting_its_turn(parallel,
                                                                         monkeypatch):
    """Ctrl-C (or a cancelled CI job) while one `serial` session runs: the
    serial runs queued behind its lock are already on worker threads, so
    cancelling futures cannot stop them. None may start a paid session once
    the one holding the lock finishes."""
    import threading as _threading
    holding, release, started = _threading.Event(), _threading.Event(), []

    def fake(skill_dir, entry, run, args):
        started.append(entry["id"])
        holding.set()
        release.wait(5)
        return {"id": entry["id"], "run": run, "passed": True, "tool_calls": 1,
                "input_tokens": 1, "output_tokens": 1, "duration_ms": 1, "cost_usd": 0,
                "reading": {}, "checks": []}
    pools = []

    class Pool(runner.ThreadPoolExecutor):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            pools.append(self)

    def interrupted(futures):  # the operator presses Ctrl-C mid-session
        assert holding.wait(5)
        raise KeyboardInterrupt
    monkeypatch.setattr(runner, "run_entry", fake)
    monkeypatch.setattr(runner, "ThreadPoolExecutor", Pool)
    monkeypatch.setattr(runner, "as_completed", interrupted)
    with pytest.raises(KeyboardInterrupt):
        runner.main(["--skill", "ci-speedup", "--id", "10", "--runs", "3", "--jobs", "3"])
    release.set()
    pools[0].shutdown(wait=True)
    assert started == [10], f"sessions started after the stop: {started[1:]}"


def test_the_default_parallelism_is_the_run_count_capped_at_5_and_the_env_wins(monkeypatch):
    monkeypatch.delenv("SKILL_EVALS_JOBS", raising=False)
    assert (runner.default_jobs(3), runner.default_jobs(12)) == (3, 5)
    monkeypatch.setenv("SKILL_EVALS_JOBS", "2")
    assert runner.default_jobs(12) == 2


def test_a_crash_in_one_run_leaves_the_others_graded(parallel, tmp_path, monkeypatch, capsys):
    _fake_entry(monkeypatch, sleep=0.1, crash_ids=(10,))
    assert runner.main(["--skill", "ci-speedup"]) == 2
    res = {r["id"]: r for r in _results(tmp_path) if "skipped" not in r}
    assert set(res) == {1, 6, 10, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21}
    assert "RuntimeError" in res[10]["harness_error"]
    assert all(result["passed"] for entry_id, result in res.items() if entry_id != 10)
    assert "NOT RUN  ci-speedup #10" in capsys.readouterr().out


def test_a_failure_among_parallel_runs_still_exits_1_and_names_its_entry(parallel, monkeypatch,
                                                                          capsys):
    _fake_entry(monkeypatch, sleep=0.05, crash_ids=(6,), fail_ids=(12,))
    assert runner.main(["--skill", "ci-speedup"]) == 1
    out = capsys.readouterr().out
    assert re.search(r"(?m)^FAIL  ci-speedup #12 ", out)
    assert re.search(r"(?m)^    \[#12\] FAIL c ", out)


def test_two_could_not_run_sessions_keep_two_distinct_logs(offline, tmp_path, monkeypatch):
    fake = subprocess.CompletedProcess([], 1, stdout="", stderr="")
    monkeypatch.setattr(runner.subprocess, "run", lambda *a, **k: fake)
    assert runner.main(["--skill", "ci-speedup", "--id", "6", "--runs", "2"]) == 2
    logs = [p for p in (tmp_path / "logs").iterdir() if p.name.startswith("harness-error")]
    assert len(logs) == 2


def test_a_measure_entry_is_skipped_by_default_and_listed_as_skipped(parallel, tmp_path,
                                                                     monkeypatch, capsys):
    seen = _fake_entry(monkeypatch)
    assert runner.main(["--skill", "ci-speedup"]) == 0
    assert 11 not in [i for i, _ in seen]
    out = capsys.readouterr().out
    assert re.search(r"(?m)^SKIPPED \(tier\)  ci-speedup #11 quality-review-opt81", out)
    assert {"id": 11, "skipped": "tier measure"} in _results(tmp_path)


@pytest.mark.parametrize("argv,ids", [(["--all"], [1, 6, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21]),
                                      (["--tier", "measure"], [11]),
                                      (["--all", "--id", "11"], [11])])
def test_all_or_the_measure_tier_runs_the_measurement_entry(parallel, monkeypatch, argv, ids):
    seen = _fake_entry(monkeypatch)
    assert runner.main(["--skill", "ci-speedup", *argv]) == 0
    assert sorted(i for i, _ in seen) == ids


def test_selecting_only_a_skipped_entry_runs_nothing_and_exits_2(parallel, monkeypatch, capsys):
    seen = _fake_entry(monkeypatch)
    assert runner.main(["--skill", "ci-speedup", "--id", "11"]) == 2
    assert not seen and "SKIPPED (tier)" in capsys.readouterr().out


def test_a_tier_that_selects_nothing_says_the_tier_left_every_entry_out(parallel, monkeypatch,
                                                                        capsys):
    """ci-secure has no `measure` entry: a `tier: measure` dispatch exits 2, and
    the reason must name the tier, not claim no entry has checks."""
    seen = _fake_entry(monkeypatch)
    assert runner.main(["--skill", "ci-secure", "--tier", "measure"]) == 2
    err = capsys.readouterr().err
    assert not seen and "every selected entry is outside tier measure" in err, err


def test_every_tier_is_known_and_only_the_review_measurement_leaves_the_gate():
    tiers = {}
    for skill in ("ci-speedup", "ci-secure"):
        spec = json.loads((_REPO / "skills" / skill / "evals" / "evals.json").read_text())
        for e in spec["evals"]:
            if e.get("checks"):
                assert e.get("tier", "gate") in runner._TIERS, e["id"]
                tiers[(skill, e["id"])] = e.get("tier", "gate")
    assert [k for k, t in tiers.items() if t == "measure"] == [("ci-speedup", 11)]


def test_an_unknown_tier_is_a_harness_error(parallel, monkeypatch):
    real = json.loads

    def with_typo(text, *a, **k):
        spec = real(text, *a, **k)
        if isinstance(spec, dict) and "evals" in spec:
            runnable = next(entry for entry in spec["evals"] if entry.get("checks"))
            runnable["tier"] = "measurement"
        return spec
    monkeypatch.setattr(runner.json, "loads", with_typo)
    seen = _fake_entry(monkeypatch)
    assert runner.main(["--skill", "ci-speedup"]) == 2
    assert not seen


_CLOSE = (
    "Your integration tests hold up merges by 8m36s because they rebuild the database schema.\n\n"
    "Which change should we make?\n"
    "1. Fix the integration tests (8m36s wait)\n"
    "2. Fix the unit tests (3m21s wait)\n"
    "3. **None, just save the report (.md)**\n"
)


@pytest.mark.parametrize(("message", "failed_check"), [
    (_CLOSE.replace(" by 8m36s", "", 1), "close-opens-with-measured-wait"),
    (_CLOSE.replace("the database schema", "the database schema (OPT28)"), "close-no-catalog-ids"),
    (_CLOSE.replace("integration tests hold", "integration test pole holds"), "close-no-unglossed-pole"),
    (_CLOSE + "\nAll checks passed.\n", "close-no-audit-status"),
    (_CLOSE + "\nThe report is verified.\n", "close-no-audit-status"),
    (_CLOSE.replace("None, just save the report (.md)", "Save the report"), "close-save-option-last"),
    (_CLOSE + "4. Fix everything\n", "close-save-option-last"),
])
def test_ci_speedup_entry_one_rejects_a_bad_close(message, failed_check):
    spec = json.loads((_REPO / "skills/ci-speedup/evals/evals.json").read_text())
    entry = next(entry for entry in spec["evals"] if entry["id"] == 1)
    results = runner.apply_checks(
        entry.get("checks", []), {"last_message": message, "close_menu": runner.close_menu([], message)}
    )
    assert [name for name, passed, _ in results if not passed] == [failed_check]



@pytest.mark.parametrize("structured", [False, True])
def test_ci_speedup_entry_one_accepts_the_documented_close(structured):
    spec = json.loads((_REPO / "skills/ci-speedup/evals/evals.json").read_text())
    entry = next(entry for entry in spec["evals"] if entry["id"] == 1)
    assert entry["tier"] == "gate"
    evs = []
    message = _CLOSE
    if structured:
        message = _CLOSE.split("\n\n", 1)[0]
        evs = [{"type": "assistant", "message": {"content": [{
            "type": "tool_use", "name": "AskUserQuestion",
            "input": {"questions": [{"options": [
                {"label": "Fix the integration tests (8m36s wait)"},
                {"label": "Fix the unit tests (3m21s wait)"},
                {"label": "None, just save the report (.md)"},
            ]}]},
        }]}}]
    results = runner.apply_checks(
        entry["checks"], {"last_message": message, "close_menu": runner.close_menu(evs, message)}
    )
    assert [name for name, passed, _ in results if not passed] == []


def _entry_one_failures(message: str, evs: list | None = None) -> list[str]:
    spec = json.loads((_REPO / "skills/ci-speedup/evals/evals.json").read_text())
    entry = next(entry for entry in spec["evals"] if entry["id"] == 1)
    rec = {"last_message": message, "close_menu": runner.close_menu(evs or [], message)}
    return [name for name, passed, _ in runner.apply_checks(entry["checks"], rec) if not passed]


def _ask(labels: list[str], call_id: str = "toolu_1") -> dict:
    return {"type": "assistant", "message": {"content": [{
        "type": "tool_use", "id": call_id, "name": "AskUserQuestion",
        "input": {"questions": [{"options": [{"label": label} for label in labels]}]}}]}}


def _said(text: str) -> dict:
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}


_LABELS = ["Fix the integration tests (8m36s wait)", "Fix the unit tests (3m21s wait)",
           "None, just save the report (.md)"]


def test_entry_one_rejects_audit_status_in_a_structured_option_label():
    evs = [_said(_CLOSE.split("\n\n", 1)[0]),
           _ask([_LABELS[0] + " - all checks passed", *_LABELS[1:]])]
    assert _entry_one_failures(_CLOSE.split("\n\n", 1)[0], evs) == ["close-menu-no-audit-status"]


def test_a_failed_question_call_yields_to_the_plain_menu_that_follows_it():
    """SKILL.md: with a failed structured-question call, the plain message alone asks."""
    evs = [_ask(["Fix the pole", "Save"]),
           {"type": "user", "message": {"content": [{
               "type": "tool_result", "tool_use_id": "toolu_1", "is_error": True,
               "content": "question tool unavailable"}]}},
           _said(_CLOSE)]
    assert runner.close_menu(evs, _CLOSE) == (
        "1. Fix the integration tests (8m36s wait)\n2. Fix the unit tests (3m21s wait)\n"
        "3. **None, just save the report (.md)**")


def test_finding_bullets_above_the_question_are_not_menu_options():
    """A hosted eval run: the close listed its findings as bullets, then the menu."""
    message = (
        "Integration tests hold up merges by 8m36s.\n\n"
        "- **Integration tests** - the slowest check gating your merge, the long pole (OPT28).\n"
        "- **Unit tests** - 3m21s.\n\n"
        "Which change should we make?\n\n"
        "1. **Fix the integration tests (8m36s wait)**\n"
        "2. **None, just save the report (.md)**\n\n"
        "Picking one starts an investigation, not a proposal.\n")
    assert runner.close_menu([], message) == (
        "1. **Fix the integration tests (8m36s wait)**\n2. **None, just save the report (.md)**")


def test_entry_one_accepts_an_era_disclosure_ahead_of_the_measured_wait():
    """SKILL.md phase 6: a config-era disclosure is said before any number."""
    message = ("ci.yml changed last week; these numbers measure only the runs since.\n\n"
               + _CLOSE)
    assert _entry_one_failures(message) == []


def test_entry_one_rejects_a_status_preamble_ahead_of_the_measured_wait():
    """A hosted eval run opened 'Your CI audit is done.' before the wait."""
    assert _entry_one_failures("Your CI audit is done. Here's what's making merges slow.\n\n"
                               + _CLOSE) == ["close-opens-with-measured-wait"]


def test_a_signed_out_fixture_gets_a_signed_out_gh_and_no_credentials(monkeypatch, tmp_path):
    """#644: the no-run-history eval needs a `gh` that is installed but signed
    out. No real `gh` is needed, no GitHub token reaches the session, and gh's
    own config dir is an empty one, so even a real `gh` found by absolute path
    has no stored sign-in."""
    monkeypatch.setenv("GH_TOKEN", "token-that-must-not-reach-the-session")
    monkeypatch.setenv("GITHUB_TOKEN", "other-token-that-must-not-reach-it")
    monkeypatch.setattr(runner, "scaffold", lambda *a: {"EVAL_GH_SIGNED_OUT": "1"})
    monkeypatch.setattr(runner.shutil, "which", lambda *a, **k: None)
    seen = {}

    def fake(prompt, cwd, plugins, env, max_turns, timeout, model):
        seen.update(env)
        gh = Path(env["PATH"].split(runner.os.pathsep)[0]) / "gh"
        seen["status"] = subprocess.run([str(gh), "auth", "status"], env=env,
                                        capture_output=True, text=True)
        return _stream("ci-speedup"), runner.events(_stream("ci-speedup"))
    monkeypatch.setattr(runner, "run_session", fake)
    monkeypatch.setattr(runner, "_LOGS", tmp_path / "logs")
    args = runner.argparse.Namespace(max_turns=80, timeout=1500, model=None, keep=False)
    entry = {"id": 1, "prompt": "p",
             "checks": [{"name": "s", "type": "tool_used", "pattern": "Skill"}]}
    assert runner.run_entry(_REPO / "skills" / "ci-speedup", entry, 1, args)["passed"]
    assert "GH_TOKEN" not in seen and "GITHUB_TOKEN" not in seen
    assert Path(seen["GH_CONFIG_DIR"]).name == "gh-config"
    assert seen["status"].returncode == 1
    assert "gh auth login" in seen["status"].stderr


def test_checkout_changes_sees_an_edit_made_any_way_and_a_delete(tmp_path):
    """The no-run-history eval must see an edit to the checkout however it was
    made: a Python `write_text`, `tee`, `cp` or a delete matches no command
    pattern, so the record is read from before/after hashes of the checkout."""
    root = tmp_path / "repo"
    (root / ".github" / "workflows").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / ".github" / "workflows" / "checks.yml").write_text("a")
    (root / "package.json").write_text("{}")
    (root / "same.txt").write_text("same")
    before = runner.snapshot([root, tmp_path / "scratch"])
    (root / ".github" / "workflows" / "checks.yml").write_text("b")
    (root / "package.json").unlink()
    (root / "notes.md").write_text("n")
    (root / ".git" / "index").write_text("git's own")
    assert runner.checkout_changes(root, before).splitlines() == [
        "changed .github/workflows/checks.yml", "created notes.md", "deleted package.json"]


def test_an_untouched_checkout_has_an_empty_checkout_record(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.txt").write_text("a")
    assert runner.checkout_changes(root, runner.snapshot([root])) == ""


def test_a_checkout_check_reads_the_checkout_record():
    check = [{"name": "c", "type": "checkout", "match": "not_contains",
              "pattern": "(?m)^(?:changed|deleted) "}]
    assert runner.apply_checks(check, {"checkout": ""}) == [("c", True, "absent")]
    assert runner.apply_checks(check, {"checkout": "changed a.yml"}) == [("c", False, "PRESENT")]
