"""The skill-evals gate cannot go green over a session that did not happen.

This workflow runs ci-secure's behavioural evals on internal pull requests, and both
suites nightly and through manual dispatch. A green PR
`skill evals` check means the PR-gated sessions ran and behaved; a green dispatch
means both suites ran. Every way that decays is invisible in the check list: a fork PR that
reports green having reached no API key, a verdict job that exits 0 on a skip, a
harness that could not start and is read as a behaviour change, a floating CLI
version that turns an upstream release into a "skill regression".

A text reading of the YAML cannot see an added permissive clause, so the verdict
script is EXECUTED here over every result it can be handed — the same technique
tests/test_ci_required_check_verdict.py uses on ci.yml. No network, no agent, no
token: this is the offline guard on the gate that costs money to run.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

_REPO = Path(__file__).resolve().parents[1]
_WORKFLOW = _REPO / ".github" / "workflows" / "skill-evals.yml"
_EVALS = _REPO / "skills" / "ci-secure" / "evals"


def _doc() -> dict:
    return yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))


def _job(job_id: str) -> dict:
    jobs = _doc()["jobs"]
    assert job_id in jobs, f"job {job_id!r} is gone; found {sorted(jobs)}"
    return jobs[job_id]


def _squash(expr: object) -> str:
    return re.sub(r"\s+", " ", str(expr)).strip()


def test_the_verdict_never_reports_on_a_fork_pull_request():
    """The bug this pins: the verdict used to `exit 0` on a fork PR, so an
    external contribution got a green check named `skill evals` with no session
    run at all — a `::warning::` annotation is not a check status."""
    cond = _squash(_job("verdict").get("if", ""))
    assert "always()" in cond, "a verdict that can be skipped can be bypassed"
    assert "head.repo.full_name != github.repository" in cond, (
        "the verdict must exclude fork PRs; a green 'skill evals' on a fork is "
        "a pass over a session that could not happen")
    assert cond.lstrip().startswith("always() &&"), (
        "always() must gate the whole expression, or a cancelled evals job "
        "reports the verdict as skipped, which GitHub reads as green")


def test_the_fork_gap_is_carried_by_a_check_whose_name_says_so():
    """Report the gap rather than blocking an outside contributor, but name
    the check so green cannot be misread."""
    fork = _job("fork-did-not-run")
    name = str(fork.get("name", ""))
    assert "NOT RUN" in name, (
        f"the fork check's name is the message; got {name!r}")
    assert "fork" in name.lower()


def test_the_fork_and_verdict_conditions_are_exact_complements():
    """Exactly one of the two reports on any event. Overlap prints a green
    'skill evals' next to the NOT RUN notice; a gap prints neither."""
    fork_clause = ("github.event_name == 'pull_request' && "
                   "github.event.pull_request.head.repo.full_name != github.repository")
    assert _squash(_job("fork-did-not-run")["if"]) == fork_clause
    assert _squash(_job("verdict")["if"]) == f"always() && !({fork_clause})"


def test_only_the_verdict_job_carries_the_check_name_skill_evals():
    named = [jid for jid, j in _doc()["jobs"].items()
             if str(j.get("name", jid)) == "skill evals"]
    assert named == ["verdict"], (
        f"exactly one job may report the check name 'skill evals'; got {named}")


@pytest.mark.parametrize("event,result,speedup,expected", [
    ("pull_request", "success", "skipped", 0),
    ("pull_request", "failure", "skipped", 1),
    ("pull_request", "cancelled", "skipped", 1),
    ("pull_request", "skipped", "skipped", 1),
    ("pull_request", "", "skipped", 1),
    ("pull_request", "neutral", "skipped", 1),
    ("pull_request", "success", "failure", 1),
    ("workflow_dispatch", "success", "success", 0),
    ("workflow_dispatch", "success", "failure", 1),
    ("workflow_dispatch", "success", "skipped", 1),
    ("workflow_dispatch", "success", "", 1),
    ("schedule", "success", "success", 0),
    ("schedule", "success", "skipped", 1),
])
def test_the_verdict_script_passes_only_the_suites_selected_for_the_event(
        event, result, speedup, expected):
    """Executed, not read. Pull requests deliberately skip the long ci-speedup
    suite; a manual dispatch must still fail unless both suites really passed."""
    script = _job("verdict")["steps"][0]["run"]
    proc = subprocess.run(
        ["bash", "-c", script],
        env={"EVENT_NAME": event, "RESULT": result,
             "SPEEDUP_RESULT": speedup, "PATH": "/usr/bin:/bin"},
        capture_output=True, text=True)
    assert proc.returncode == expected, (
        f"RESULT={result!r} exited {proc.returncode}, expected {expected}: "
        f"{proc.stdout}{proc.stderr}")


def test_the_verdict_waits_on_both_suites_and_ci_speedup_stays_off_prs():
    """A suite the verdict does not `needs:` can be skipped or red unseen."""
    assert set(_job("verdict")["needs"]) == {"evals", "ci-speedup-evals"}
    condition = _squash(_job("ci-speedup-evals")["if"])
    assert "github.event_name == 'workflow_dispatch'" in condition
    assert "github.event_name == 'schedule'" in condition
    assert "pull_request" not in condition


def test_the_live_agent_suites_have_a_scheduled_run():
    triggers = _doc().get("on") or _doc()[True]
    assert triggers.get("schedule"), "live agent coverage must not depend on a human dispatch"
    assert "github.event_name == 'schedule'" in _squash(_job("evals")["if"])
    assert "github.event_name == 'schedule'" in _squash(_job("ci-speedup-evals")["if"])


@pytest.mark.parametrize("job_id,skill", [("evals", "ci-secure"),
                                          ("ci-speedup-evals", "ci-speedup")])
def test_each_suite_runs_on_the_shared_runner(job_id, skill):
    run = _job(job_id)["steps"]
    step = next(s for s in run if s.get("name") == "Run the eval cases")
    assert f"maintainers/scripts/run_skill_evals.py --skill {skill}" in _squash(step["run"])


@pytest.mark.parametrize("job_id", ["evals", "ci-speedup-evals"])
def test_each_suite_keeps_sandbox_exit2_and_pinned_cli(job_id):
    steps = {s.get("name"): s for s in _job(job_id)["steps"]}
    assert steps["Run the eval cases"]["env"].get("IS_SANDBOX") == "1"
    assert "-eq 2" in steps["Run the eval cases"]["run"]
    assert re.search(r"@anthropic-ai/claude-code@\d+\.\d+\.\d+",
                     steps["Install Claude Code"]["run"])


def test_the_agent_step_declares_the_sandbox_the_cli_requires_under_root():
    """The first CI run failed every grader in 1.6 seconds: the runner is root,
    and `claude` refuses `--permission-mode bypassPermissions` under uid 0
    unless a deliberate sandbox is declared. Dropping this env var silently
    reverts the workflow to grading five sessions that never started."""
    step = next(s for s in _job("evals")["steps"]
                if s.get("name") == "Run the eval cases")
    assert step["env"].get("IS_SANDBOX") == "1"


def test_the_agent_step_preserves_the_could_not_run_exit_code():
    """Exit 2 is the harness saying "nothing was verified". Collapsing it into
    the same red as exit 1 tells the reader the agent's behaviour changed when
    the truth is that no agent ran."""
    step = next(s for s in _job("evals")["steps"]
                if s.get("name") == "Run the eval cases")
    assert "-eq 2" in step["run"], "the step must branch on the harness's exit 2"
    assert "DID NOT RUN" in step["run"]


def test_the_claude_cli_is_pinned():
    """A suite whose failure message asserts "the agent's behaviour changed"
    must hold the runtime still, or an upstream release reads as a regression."""
    step = next(s for s in _job("evals")["steps"]
                if s.get("name") == "Install Claude Code")
    assert re.search(r"@anthropic-ai/claude-code@\d+\.\d+\.\d+", step["run"]), (
        f"pin the CLI version; got {step['run'].strip()!r}")


def _runner_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "runner_for_budget", _REPO / "maintainers" / "scripts" / "run_skill_evals.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("job_id,skill", [("evals", "ci-secure"),
                                          ("ci-speedup-evals", "ci-speedup")])
def test_the_job_budget_exceeds_the_harness_own_parallel_worst_case(job_id, skill,
                                                                    monkeypatch):
    """A slow-but-healthy suite killed by the job timeout is reported as a
    behaviour change. Sessions run in parallel, so the worst case is the
    number of rounds the default parallelism needs times the longest session
    cap (1500s is the runner's default --timeout), or the `serial` entries'
    caps end to end if that is longer. Every tier counts: the `all` dispatch
    runs the measure entries too."""
    import json
    import math
    monkeypatch.delenv("SKILL_EVALS_JOBS", raising=False)
    runner = _runner_module()
    spec = json.loads((_REPO / "skills" / skill / "evals" / "evals.json").read_text(encoding="utf-8"))
    runnable = [e for e in spec["evals"] if e.get("checks")]
    caps = [e.get("timeout", 1500) for e in runnable]
    rounds = math.ceil(len(caps) / runner.default_jobs(len(caps)))
    serial = sum(e.get("timeout", 1500) for e in runnable if e.get("serial"))
    worst_minutes = max(rounds * max(caps), serial) / 60
    # Setup (checkout, pip, the CLI install, the scaffolds) also spends the job
    # budget, and a job killed at its timeout writes no results file to upload.
    setup_minutes = 10
    budget = _job(job_id)["timeout-minutes"]
    assert budget >= worst_minutes + setup_minutes, (
        f"{worst_minutes:.0f} minutes of session budget plus {setup_minutes} of "
        f"setup under a {budget}-minute job timeout")
    # A hung session must not hold the self-hosted pool for the old serial sum.
    assert budget <= worst_minutes + setup_minutes + 15, budget


def test_the_dispatch_offers_the_three_tiers_and_defaults_to_the_gate():
    doc = _doc()
    tier = (doc.get("on") or doc[True])["workflow_dispatch"]["inputs"]["tier"]
    assert tier["type"] == "choice" and tier["options"] == ["gate", "measure", "all"]
    assert tier.get("default") == "gate"


@pytest.mark.parametrize("job_id", ["evals", "ci-speedup-evals"])
@pytest.mark.parametrize("tier,want,unwanted", [
    ("", [], ["--all", "--tier"]),          # pull_request: no inputs at all
    ("gate", [], ["--all", "--tier"]),
    ("measure", ["--tier measure"], ["--all"]),
    ("all", ["--all"], ["--tier"]),
])
def test_the_tier_input_reaches_the_runner_and_the_default_passes_no_all(job_id, tier, want,
                                                                         unwanted, tmp_path):
    """Executed with a stand-in `python3` that prints its arguments."""
    step = next(s for s in _job(job_id)["steps"] if s.get("name") == "Run the eval cases")
    assert "${{ inputs.tier }}" in step["env"].get("TIER", "")
    fake = tmp_path / "python3"
    fake.write_text('#!/bin/sh\necho "ARGS: $*"\n')
    fake.chmod(0o755)
    proc = subprocess.run(["bash", "-c", step["run"]],
                          env={"RUNS": "1", "ID": "", "TIER": tier,
                               "PATH": f"{tmp_path}:/usr/bin:/bin"},
                          capture_output=True, text=True, cwd=tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    [args] = [l for l in proc.stdout.splitlines() if l.startswith("ARGS:")]
    assert all(w in args for w in want) and not any(u in args for u in unwanted), args


@pytest.mark.parametrize("job_id", ["evals", "ci-speedup-evals"])
def test_an_unknown_tier_is_refused_before_any_session(job_id, tmp_path):
    step = next(s for s in _job(job_id)["steps"] if s.get("name") == "Run the eval cases")
    fake = tmp_path / "python3"  # exits 0: reaching the runner would read as a pass
    fake.write_text('#!/bin/sh\necho "ARGS: $*"\n')
    fake.chmod(0o755)
    proc = subprocess.run(["bash", "-c", step["run"]],
                          env={"RUNS": "1", "ID": "", "TIER": "everything",
                               "PATH": f"{tmp_path}:/usr/bin:/bin"},
                          capture_output=True, text=True, cwd=tmp_path)
    assert proc.returncode == 2 and "::error" in proc.stdout, proc.stdout + proc.stderr
    assert "ARGS:" not in proc.stdout


def test_every_third_party_action_is_pinned_to_a_sha():
    for jid, job in _doc()["jobs"].items():
        for step in job.get("steps", []):
            uses = step.get("uses")
            if uses:
                assert re.fullmatch(r"[^@]+@[0-9a-f]{40}", uses), (
                    f"{jid}: {uses} is not pinned to a full commit SHA")


def test_the_workflow_asks_for_no_more_than_read_access():
    assert _doc()["permissions"] == {"contents": "read"}


def _pr_paths() -> list:
    doc = _doc()
    return (doc.get("on") or doc[True])["pull_request"]["paths"]


@pytest.mark.parametrize("rel", [
    "skills/ci-secure/SKILL.md",
    "skills/ci-secure/references/ci-gate.md",
    "maintainers/scripts/run_skill_evals.py",
    "maintainers/scripts/eval_reading.py",  # the runner imports it; a break is exit 2
])
def test_the_path_filter_covers_the_pr_gated_ci_secure_inputs(rel):
    """Pull requests still run the ci-secure sessions when its contract or the
    shared harness changes."""
    from fnmatch import fnmatch
    assert (_REPO / rel).is_file(), rel
    assert any(fnmatch(rel, p) for p in _pr_paths()), f"{rel} matches no filter path"


@pytest.mark.parametrize("rel", [
    "skills/ci-speedup/SKILL.md",
    "skills/ci-speedup/references/before-after-verification-spec.md",
    "skills/ci-speedup/scripts/blocking_path.py",
    "skills/ci-speedup/tests/verify_report.py",
    "skills/ci-speedup/tests/test_offline_pipeline_e2e.py",
    "skills/ci-speedup/tests/fixtures/gh_replay/"
    "repos_synthetic_repo_branches_main_protection_required_status_checks.json",
])
def test_a_ci_speedup_only_change_starts_no_pr_sessions(rel):
    """The ci-speedup suite never runs on pull requests, so a ci-speedup-only
    change must not start the workflow: its only PR job would be the ci-secure
    sessions, spending tokens on a skill the change did not touch."""
    from fnmatch import fnmatch
    assert (_REPO / rel).is_file(), rel
    hits = [p for p in _pr_paths() if fnmatch(rel, p)]
    assert not hits, f"{rel} starts PR sessions via {hits}"


def test_a_dispatch_does_not_cancel_the_nightly_run():
    """cancel-in-progress is per group: keyed on the ref alone, a manual dispatch
    on main would cancel a running nightly (and the reverse), wasting its tokens."""
    group = _doc()["concurrency"]["group"]
    assert "github.event_name" in group, group


@pytest.mark.parametrize("job_id", ["evals", "ci-speedup-evals"])
@pytest.mark.parametrize("runs", ["2", "0", "x"])
def test_a_runs_value_the_job_budget_cannot_hold_is_refused_before_any_session(job_id, runs,
                                                                               tmp_path):
    """The job timeout budgets one run per case; a dispatch with more would be
    killed mid-suite and read as a failure. Executed, with no python on PATH, so
    reaching the runner would also fail loudly."""
    step = next(s for s in _job(job_id)["steps"] if s.get("name") == "Run the eval cases")
    proc = subprocess.run(["bash", "-c", step["run"]],
                          env={"RUNS": runs, "ID": "", "PATH": "/usr/bin:/bin"},
                          capture_output=True, text=True, cwd=tmp_path)
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "::error" in proc.stdout and "runs" in proc.stdout


# A manual dispatch can name the one suite it needs, so a change to one skill
# does not pay for agent sessions of the other. Schedules and pull requests carry
# no inputs and keep their exact behaviour (both suites nightly; ci-secure on PRs).

def test_the_dispatch_offers_a_skill_choice_that_defaults_to_both():
    inputs = (_doc().get("on") or _doc()[True])["workflow_dispatch"]["inputs"]
    skill = inputs["skill"]
    assert skill["type"] == "choice"
    assert skill["options"] == ["both", "ci-secure", "ci-speedup"]
    assert skill.get("default") == "both"


@pytest.mark.parametrize("job_id,other", [
    ("evals", "ci-speedup"), ("ci-speedup-evals", "ci-secure")])
def test_each_suite_skips_a_dispatch_that_selected_only_the_other(job_id, other):
    cond = _squash(_job(job_id)["if"])
    assert (f"(github.event_name == 'workflow_dispatch' && inputs.skill != '{other}')"
            in cond), cond
    assert "github.event_name == 'schedule'" in cond


@pytest.mark.parametrize("event,skill,result,speedup,expected", [
    # Only ci-speedup selected: ci-secure's deliberate skip is not a failure ...
    ("workflow_dispatch", "ci-speedup", "skipped", "success", 0),
    # ... but the selected suite must still really pass.
    ("workflow_dispatch", "ci-speedup", "skipped", "failure", 1),
    ("workflow_dispatch", "ci-speedup", "skipped", "skipped", 1),
    ("workflow_dispatch", "ci-speedup", "skipped", "cancelled", 1),
    # Only ci-secure selected, mirrored.
    ("workflow_dispatch", "ci-secure", "success", "skipped", 0),
    ("workflow_dispatch", "ci-secure", "failure", "skipped", 1),
    ("workflow_dispatch", "ci-secure", "skipped", "skipped", 1),
    # both (and the empty value a schedule carries) still needs both suites green.
    ("workflow_dispatch", "both", "success", "skipped", 1),
    ("workflow_dispatch", "both", "skipped", "success", 1),
    ("workflow_dispatch", "both", "success", "success", 0),
    ("schedule", "", "success", "skipped", 1),
    ("schedule", "", "skipped", "success", 1),
    ("schedule", "", "success", "success", 0),
    # A skill value is never honoured outside a dispatch.
    ("pull_request", "ci-speedup", "skipped", "skipped", 1),
])
def test_the_verdict_accepts_only_the_unselected_suite_as_skipped(
        event, skill, result, speedup, expected):
    script = _job("verdict")["steps"][0]["run"]
    proc = subprocess.run(
        ["bash", "-c", script],
        env={"EVENT_NAME": event, "SKILL": skill, "RESULT": result,
             "SPEEDUP_RESULT": speedup, "PATH": "/usr/bin:/bin"},
        capture_output=True, text=True)
    assert proc.returncode == expected, (
        f"{event}/{skill!r} RESULT={result!r} SPEEDUP={speedup!r} exited "
        f"{proc.returncode}, expected {expected}: {proc.stdout}{proc.stderr}")


def test_the_verdict_reads_the_skill_input():
    env = _job("verdict")["steps"][0]["env"]
    assert "${{ inputs.skill }}" in env.get("SKILL", "")
