"""OPT125: the default branch re-runs work the merge queue already passed.

Every case goes through the collector, the renderer and the report verifier."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import pytest

import test_e2e_fixture_set as fixture_set

_WF = ".github/workflows/ci.yml"
_REFERENCES = Path(__file__).resolve().parents[1] / "references"
_PAIRS = 8
_TEST_S, _LINT_S = 600, 60
_ON = "on:\n  pull_request:\n  merge_group:\n  push:\n    branches: [main]\n"
_TESTS = ("  tests:\n    runs-on: ubuntu-latest\n    steps:\n"
          "      - uses: actions/checkout@v4\n{extra}      - run: make test\n")
_LINT = "  lint:\n    runs-on: ubuntu-latest\n    steps:\n      - run: make lint\n"
_CACHE = "      - uses: actions/cache@v4\n        with:\n          path: .deps\n          key: deps\n"


def _workflow(*, on=_ON, extra="", more=""):
    return "name: CI\n" + on + "jobs:\n" + _TESTS.format(extra=extra) + _LINT + more


def _replay(tmp_path, monkeypatch, source=None, *, bypass=(), queue_fails=(),
            unqueued=(), push_extra_job=None, shared_job=None, push_extra_step=None, pairs=_PAIRS,
            queue_rule=True, volume=None, other=None, unreadable_jobs=(),
            boundary="2026-01-01T00:00:00Z"):
    root = tmp_path / "queue"
    (root / "workflows").mkdir(parents=True)
    (root / "workflows/ci.yml").write_text(source or _workflow(), encoding="utf-8")
    if other:
        (root / "workflows/other.yml").write_text(other, encoding="utf-8")
    first = datetime(2026, 1, 30, 12, tzinfo=timezone.utc)
    runs, jobs, checks = [], {}, {}

    def add(run_id, event, sha, branch, start, *, conclusion="success", job=None, step=None):
        def ts(seconds):
            return (start + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")
        runs.append({
            "id": run_id, "head_sha": sha, "run_attempt": 1, "event": event,
            "head_branch": branch, "status": "completed", "conclusion": conclusion,
            "created_at": ts(0), "run_started_at": ts(0), "updated_at": ts(_TEST_S),
        })
        rows = []
        for offset, (name, seconds) in enumerate(
                [("tests", _TEST_S), ("lint", _LINT_S)] + ([(job, 120)] if job else [])):
            steps = [{"name": f"Run {name}", "number": 1, "status": "completed",
                      "conclusion": "success", "started_at": ts(0), "completed_at": ts(seconds)}]
            if step and name == "lint":
                steps.append({**steps[0], "name": step, "number": 2})
            rows.append({
                "id": run_id * 10 + offset, "run_id": run_id, "name": name,
                "status": "completed", "conclusion": "success", "labels": ["ubuntu-latest"],
                "started_at": ts(0), "completed_at": ts(seconds), "steps": steps,
            })
        jobs[str(run_id)] = rows
        checks[sha] = [{"name": "tests", "started_at": ts(0), "completed_at": ts(_TEST_S)}]

    for index in range(pairs):
        start = first - timedelta(hours=3 * index)
        add(100 + index, "pull_request", f"pr-{index}", "feature", start)
        if index not in unqueued:
            add(200 + index, "merge_group", f"merged-{index}",
                f"gh-readonly-queue/main/pr-{index}", start + timedelta(minutes=20),
                conclusion="failure" if index in queue_fails else "success", job=shared_job)
        add(300 + index, "push", f"merged-{index}", "main", start + timedelta(minutes=40),
            job=push_extra_job or shared_job, step=push_extra_step)
    runs.sort(key=lambda run: run["created_at"], reverse=True)
    workflows = [{"id": 1, "path": _WF, "runs": runs}]
    if other:
        workflows.append({"id": 2, "path": ".github/workflows/other.yml", "runs": []})
    (root / "responses.json").write_text(json.dumps({
        "repo": "fixture/queue", "captured_at": "2026-01-31T22:00:00Z",
        "workflows": workflows, "jobs": jobs, "required_checks": ["tests"], "checks": checks,
        "failed_job_ids": list(unreadable_jobs),
        # The last change to the workflow file: the config era the runs belong to.
        "commits_by_path": [{"sha": "current-config",
                             "commit": {"committer": {"date": boundary}}}] if boundary else [],
    }), encoding="utf-8")

    class Client(fixture_set.FixtureClient):
        def _json(self, endpoint, allow_missing=False):
            if endpoint.endswith("/rulesets?includes_parents=true"):
                return [{"id": 7}] if queue_rule else []
            if endpoint.endswith("/rulesets/7"):
                detail = {"id": 7, "enforcement": "active", "target": "branch",
                          "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
                          "rules": [{"type": "merge_queue", "parameters": {}}]}
                return detail if bypass is None else {**detail, "bypass_actors": list(bypass)}
            if "per_page=1&event=push&branch=main" in endpoint and volume is not None:
                return {"total_count": volume} if volume else {"message": "unavailable"}
            if "per_page=1&" in endpoint and "event=" not in endpoint and volume:
                return {"total_count": 3 * volume}  # each change: PR, queue and push run
            return super()._json(endpoint, allow_missing)

    monkeypatch.setattr(fixture_set, "FixtureClient", Client)
    scratch = tmp_path / "replay"
    scratch.mkdir()
    doc, report, results = fixture_set.run_fixture(root, monkeypatch, scratch)
    failed = [(check.name, check.detail) for check in results if not check.skipped and not check.ok]
    assert failed == []
    return doc, report


def _found(doc, pattern="OPT125"):
    return [finding for finding in doc["findings"] if finding["pattern"] == pattern]


def test_repeated_main_runs_are_credited_at_their_own_compute(tmp_path, monkeypatch):
    doc, report = _replay(tmp_path, monkeypatch, volume=80)
    [finding] = _found(doc)
    # 11 job-minutes a run (tests 10, lint 1), 80 default-branch pushes in 30 days.
    assert finding["runner_min_saving"] == 880.0
    assert not finding.get("wall_clock_p50_s")
    assert finding["affected_jobs"] == ["lint", "tests"]
    assert f"{_PAIRS} of {_PAIRS}" in finding["evidence"]
    prompt = next(block for block in report.split("```") if "Pattern: OPT125" in block)
    for words in ("cannot be bypassed", "turned off", "commit status", "deployment"):
        assert words in prompt


def test_a_credited_repeat_replaces_the_hourly_batching_finding(tmp_path, monkeypatch):
    from collect_runs import _detect_opt107_default_branch_batching
    import collect_runs as cr

    stub = {"id": "f900", "pattern": "OPT107", "workflow_file": _WF, "title": "batch",
            "affected_jobs": ["tests"], "runner_min_saving": 5.0, "evidence": "x",
            "severity": "HIGH", "pattern_class": "data-driven", "line": 0,
            "measured_signal": "stub"}
    assert callable(_detect_opt107_default_branch_batching)
    monkeypatch.setattr(cr, "_detect_opt107_default_branch_batching",
                        lambda *args, **kwargs: [dict(stub)])
    doc, _ = _replay(tmp_path, monkeypatch, volume=80)
    assert _found(doc) and not _found(doc, "OPT107")


@pytest.mark.parametrize("case", [
    {"bypass": [{"actor_type": "OrganizationAdmin", "bypass_mode": "always"}]},
    {"queue_fails": [2]},
    {"unqueued": [2]},
    {"pairs": 4},
    {"source": _workflow(on="on:\n  pull_request:\n  merge_group:\n")},
    {"source": _workflow(on="on:\n  pull_request:\n  push:\n    branches: [main]\n")},
    {"source": _workflow().replace("name: CI", "name: Release")},
], ids=["bypassable", "queue-run-failed", "pushed-around-the-queue", "too-few-runs",
        "no-push-trigger", "no-queue-trigger", "release-workflow"])
def test_no_finding_when_the_main_run_may_be_the_only_proof(tmp_path, monkeypatch, case):
    doc, _ = _replay(tmp_path, monkeypatch, volume=80, **case)
    assert _found(doc) == []


def test_unreadable_bypass_list_is_reported_without_a_saving(tmp_path, monkeypatch):
    doc, report = _replay(tmp_path, monkeypatch, bypass=None, volume=80)
    [finding] = _found(doc)
    assert finding["runner_min_saving"] is None
    assert "bypass" in finding["runner_min_unsized_reason"]
    assert "runner-minute saving: unsized (" in report


@pytest.mark.parametrize("step", [
    _CACHE,
    "      - uses: actions/setup-node@v4\n        with:\n          cache: npm\n",
    "      - uses: someone/unread-action@v1\n",
], ids=["cache-action", "setup-cache", "unread-action"])
def test_a_job_that_may_fill_caches_is_not_credited(tmp_path, monkeypatch, step):
    doc, _ = _replay(tmp_path, monkeypatch, _workflow(extra=step), volume=80)
    [finding] = _found(doc)
    assert finding["runner_min_saving"] == 80.0  # lint alone
    assert finding["affected_jobs"] == ["lint"]
    assert "`tests`" in finding["evidence"] and "cache" in finding["evidence"]


def test_cache_step_that_never_runs_on_push_is_ignored(tmp_path, monkeypatch):
    step = _CACHE.replace("      - uses", "      - if: github.event_name == 'pull_request'\n        uses", 1)
    doc, _ = _replay(tmp_path, monkeypatch, _workflow(extra=step), volume=80)
    assert _found(doc)[0]["runner_min_saving"] == 880.0


def test_only_cache_filling_jobs_left_means_no_saving(tmp_path, monkeypatch):
    source = _workflow(extra=_CACHE).replace("      - run: make lint", _CACHE + "      - run: make lint")
    doc, _ = _replay(tmp_path, monkeypatch, source, volume=80)
    [finding] = _found(doc)
    assert finding["runner_min_saving"] is None
    assert "cache" in finding["runner_min_unsized_reason"]


def test_main_only_step_keeps_its_job(tmp_path, monkeypatch):
    doc, _ = _replay(tmp_path, monkeypatch, push_extra_step="Upload baseline", volume=80)
    [finding] = _found(doc)
    assert finding["affected_jobs"] == ["tests"]
    assert finding["runner_min_saving"] == 800.0


def test_deploy_job_and_everything_it_needs_stay(tmp_path, monkeypatch):
    more = "  deploy:\n    needs: tests\n    runs-on: ubuntu-latest\n    steps:\n      - run: ./ship.sh\n"
    doc, _ = _replay(tmp_path, monkeypatch, _workflow(more=more), push_extra_job="deploy", volume=80)
    [finding] = _found(doc)
    assert finding["affected_jobs"] == ["lint"]
    assert "`deploy`" in finding["evidence"]


def test_a_release_version_tag_does_not_make_a_summary_job_a_release(tmp_path, monkeypatch):
    # `release/v1` is the action's version, not what the job does.
    more = ("  passed:\n    needs: [tests, lint]\n    if: always()\n    runs-on: ubuntu-latest\n"
            "    steps:\n      - uses: re-actors/alls-green@release/v1\n")
    doc, _ = _replay(tmp_path, monkeypatch, _workflow(more=more), shared_job="passed", volume=80)
    [finding] = _found(doc)
    # Read as a release, it would stay with everything it needs. It is an
    # unread action instead, so it and the jobs it waits on await confirming.
    assert "passed" not in finding["queue_repeat"]["kept_jobs"]
    assert set(finding["queue_repeat"]["unconfirmed_jobs"]) == {"lint", "passed", "tests"}


def test_a_summary_job_is_not_priced_apart_from_the_job_it_waits_on(tmp_path, monkeypatch):
    more = ("  passed:\n    needs: tests\n    if: always()\n    runs-on: ubuntu-latest\n"
            "    steps:\n      - run: ./verdict.sh\n")
    doc, _ = _replay(tmp_path, monkeypatch, _workflow(extra=_CACHE, more=more),
                     shared_job="passed", volume=80)
    [finding] = _found(doc)
    assert finding["affected_jobs"] == ["lint"]
    assert set(finding["queue_repeat"]["unconfirmed_jobs"]) == {"passed", "tests"}


def test_same_named_steps_split_by_event_are_not_credited(tmp_path, monkeypatch):
    # Both runs show a step named "Run tests", but the queue ran the unit tests
    # and the default branch ran the integration tests.
    tests = ("  tests:\n    runs-on: ubuntu-latest\n    steps:\n"
             "      - name: Run tests\n        if: github.event_name == 'merge_group'\n"
             "        run: make unit\n"
             "      - name: Run tests\n        if: github.event_name == 'push'\n"
             "        run: make integration\n")
    source = "name: CI\n" + _ON + "jobs:\n" + tests + _LINT
    doc, _ = _replay(tmp_path, monkeypatch, source, volume=80)
    [finding] = _found(doc)
    assert finding["affected_jobs"] == ["lint"]
    assert finding["runner_min_saving"] == 80.0
    assert "tests" in finding["queue_repeat"]["unconfirmed_jobs"]


def test_a_job_an_unconfirmed_job_needs_is_not_credited(tmp_path, monkeypatch):
    # If the unread action stays, the job it waits on has to stay with it.
    more = ("  annotate:\n    needs: tests\n    runs-on: ubuntu-latest\n"
            "    steps:\n      - uses: someone/unread-action@v1\n")
    doc, _ = _replay(tmp_path, monkeypatch, _workflow(more=more), shared_job="annotate", volume=80)
    [finding] = _found(doc)
    assert finding["affected_jobs"] == ["lint"]
    assert finding["runner_min_saving"] == 80.0
    assert set(finding["queue_repeat"]["unconfirmed_jobs"]) == {"annotate", "tests"}


def test_runs_from_before_the_workflow_changed_do_not_count(tmp_path, monkeypatch):
    # The workflow changed after the fifth-newest default-branch run: only four
    # pairs ran the workflow as it is now.
    doc, _ = _replay(tmp_path, monkeypatch, volume=80, boundary="2026-01-30T02:00:00Z")
    assert _found(doc) == []


def test_unknown_workflow_history_does_not_count(tmp_path, monkeypatch):
    doc, _ = _replay(tmp_path, monkeypatch, volume=80, boundary=None)
    assert _found(doc) == []


def test_the_queue_rules_are_read_once_per_audit():
    from detectors import CollectedRuns
    from detectors.opt125_queue_tested_main_rerun import detect

    runs = []
    for day in range(1, 7):
        runs += [
            {"id": 10 + day, "event": "merge_group", "status": "completed",
             "conclusion": "success", "head_sha": f"sha{day}",
             "head_branch": "gh-readonly-queue/main/pr", "created_at": f"2026-01-0{day}T00:00:00Z",
             "updated_at": f"2026-01-0{day}T00:10:00Z"},
            {"id": 20 + day, "event": "push", "status": "completed", "conclusion": "success",
             "head_sha": f"sha{day}", "head_branch": "main",
             "created_at": f"2026-01-0{day}T00:20:00Z"},
        ]
    workflow = {"on": {"push": None, "merge_group": None},
                "jobs": {"tests": {"runs-on": "ubuntu-latest", "steps": [{"run": "make test"}]}}}
    paths = (".github/workflows/a.yml", ".github/workflows/b.yml")
    reads = []
    context = CollectedRuns(
        root=None, workflows=dict.fromkeys(paths, workflow), runs={}, jobs={}, volumes={},
        poles=(), pole_logs=(), all_status_runs=dict.fromkeys(paths, runs),
        config_eras=dict.fromkeys(paths, ("2025-12-01T00:00:00Z", None)),
        cached_jobs=lambda run_id: [], sample_jobs=lambda rows: [], default_branch="main",
        queue_bypass=lambda: reads.append(1) or True)
    assert list(detect(context)) == []
    assert len(reads) == 1


def test_a_publish_action_still_reads_as_a_side_effect():
    from collect_runs import _opt107_side_effect_job_names
    steps = [{"uses": "pypa/gh-action-pypi-publish@release/v1"}]
    assert _opt107_side_effect_job_names({"jobs": {"ship": {"steps": steps}}}) == {"ship"}


def test_a_workflow_waiting_on_this_one_blocks_the_saving(tmp_path, monkeypatch):
    other = ("name: Follow up\non:\n  workflow_run:\n    workflows: [CI]\n    types: [completed]\n"
             "jobs:\n  next:\n    runs-on: ubuntu-latest\n    steps:\n      - run: ./next.sh\n")
    doc, _ = _replay(tmp_path, monkeypatch, other=other, volume=80)
    [finding] = _found(doc)
    assert finding["runner_min_saving"] is None
    assert "other.yml" in finding["runner_min_unsized_reason"]


def test_unknown_push_count_is_unsized_not_zero(tmp_path, monkeypatch):
    doc, report = _replay(tmp_path, monkeypatch, volume=0)
    [finding] = _found(doc)
    assert finding["runner_min_saving"] is None
    assert "30-day" in finding["runner_min_unsized_reason"]


def test_unread_job_lists_are_disclosed(tmp_path, monkeypatch):
    doc, report = _replay(tmp_path, monkeypatch, volume=80,
                          unreadable_jobs=[str(200 + index) for index in range(_PAIRS)])
    assert _found(doc) == []
    skipped = doc["data_sources"]["detectors_skipped"]
    assert any("OPT125" in row["detectors"] for row in skipped)


def _pattern(name):
    return " ".join(next((_REFERENCES / "patterns").glob(name)).read_text(encoding="utf-8").split())


@pytest.mark.parametrize("name", ["opt70-*.md", "opt98-*.md", "opt90-*.md"])
def test_a_full_queue_run_counts_as_the_safety_net(name):
    text = _pattern(name)
    assert "A full merge-queue run that every change must pass counts as this safety net" in text
    assert "otherwise" in text.split("counts as this safety net", 1)[1][:200].lower()


def test_structural_rollout_accepts_either_full_run():
    from collect_runs import _STRUCTURAL_META
    rollout = _STRUCTURAL_META["OPT70"]["rollout"]
    assert "default branch and merge queue" not in rollout
    assert "merge queue every change must pass" in rollout
