"""OPT131 checks real workflow shape, sampled upload time, and matching seed archives."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import pytest

import test_e2e_fixture_set as fixture_set


_WORKFLOW = ".github/workflows/ci.yml"
_CACHE_KEY = "test-deps"
_CACHE_VERSION = "fixture-compression-and-paths"


def _replay(tmp_path: Path, monkeypatch, *, restore_only=False, seed=True,
            same_version=True, save_log=True, static_writer=True, fallback=False,
            other_gate=False, off_gate=False, native_cleanup=False, ambiguous_cleanup=False,
            skipped_job=False):
    root = tmp_path / "cache-uploads"
    (root / "workflows").mkdir(parents=True)
    action = "actions/cache/restore" if restore_only else "actions/cache"
    trigger = ("  push:\n    branches: [main]\n" if static_writer else "")
    key_template = (_CACHE_KEY + "-${{ hashFiles('package-lock.json') }}" if fallback else _CACHE_KEY)
    restore_key = f"          restore-keys: {_CACHE_KEY}-\n" if fallback else ""
    lint = ("  lint:\n    runs-on: ubuntu-latest\n    steps:\n      - run: npm run lint\n"
            if other_gate or off_gate else "")
    (root / "workflows/ci.yml").write_text(
        f"""name: CI
on:
  pull_request:
{trigger}jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: {action}@v4
        with:
          key: {key_template}
{restore_key}          path: .deps
      - run: npm test
{lint}""", encoding="utf-8")
    (root / "analyses.json").write_text(json.dumps({"ci": {
        "cause": "The test step runs the package test suite.",
        "breakdown": [["test execution", "package test script"]],
        "evidence": ["Run npm test"],
        "prompt": "Inspect the workflow commands and preserve the gates before changing CI.",
    }}), encoding="utf-8")
    runs, jobs, checks, logs, caches = [], {}, {}, {}, []
    start = datetime(2026, 1, 30, 12, tzinfo=timezone.utc)
    for i in range(7):
        created = start - timedelta(hours=3 * i)

        def ts(seconds):
            return (created + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")

        run_id, job_id, pr = i + 100, i + 1000, i + 20
        sha = f"pr-{i}"
        run = {"id": run_id, "head_sha": sha, "run_attempt": 1, "event": "pull_request",
               "head_branch": f"topic-{i}", "status": "completed", "conclusion": "success",
               "created_at": ts(0), "run_started_at": ts(0), "updated_at": ts(420),
               "pull_requests": [{"number": pr}]}
        runs.append(run)
        step_times = [(f"Run {action}@v4", 10, 20), ("Run npm test", 20, 360)]
        if not restore_only:
            step_times.append(("Post Run actions/cache@v4", 360, 420))
        job_skipped = skipped_job and i == 1
        jobs[str(run_id)] = [{
            "id": job_id, "run_id": run_id, "name": "test", "status": "completed",
            "conclusion": "skipped" if job_skipped else "success", "runner_group_name": "GitHub Actions",
            "labels": ["ubuntu-latest"], "started_at": ts(0), "completed_at": ts(420),
            "steps": [{"name": name, "number": number, "status": "completed",
                       "conclusion": "success", "started_at": ts(begin), "completed_at": ts(end)}
                      for number, (name, begin, end) in enumerate(step_times, 1)] if not job_skipped else [],
        }]
        checks[sha] = [{"name": "test", "started_at": ts(0), "completed_at": ts(420)}]
        if other_gate or off_gate:
            jobs[str(run_id)].append({**jobs[str(run_id)][0], "id": job_id + 1000,
                                      "name": "lint", "completed_at": ts(400), "steps": [
                                          {"name": "Run npm run lint", "number": 1, "status": "completed",
                                           "conclusion": "success", "started_at": ts(0),
                                           "completed_at": ts(400)}]})
            checks[sha].append({"name": "lint", "started_at": ts(0), "completed_at": ts(400)})
        primary = f"{_CACHE_KEY}-pr{i}" if fallback else _CACHE_KEY
        lines = [f"{ts(20)} ##[group]Run npm test", f"{ts(20)} ##[endgroup]"]
        if fallback:
            lines[:0] = [f"{ts(10)} ##[group]Run {action}@v4",
                         f"{ts(15)} Cache restored from key: {_CACHE_KEY}-main"]
        logs[str(job_id)] = "\n".join(lines)
        if not restore_only:
            post_header = ([f"{ts(360)} Post job cleanup."] if native_cleanup else [
                f"{ts(360)} ##[group]Post Run actions/cache@v4", f"{ts(360)} ##[endgroup]",
            ])
            if ambiguous_cleanup:
                post_header.append(f"{ts(417)} Post job cleanup.")
            logs[str(job_id)] += "\n" + "\n".join([
                *post_header,
                f"{ts(418)} " + (f"Cache saved with key: {primary}" if save_log
                                 else f"Cache hit occurred on the primary key {_CACHE_KEY}, not saving cache."),
            ])
            caches.append({"key": primary, "version": _CACHE_VERSION,
                           "ref": f"refs/pull/{pr}/merge", "created_at": ts(417)})
    if seed:
        caches.append({"key": f"{_CACHE_KEY}-main" if fallback else _CACHE_KEY,
                       "version": _CACHE_VERSION if same_version else "older-cache-version",
                       "ref": "refs/heads/main", "created_at": "2026-01-27T12:00:00Z"})
    (root / "responses.json").write_text(json.dumps({
        "repo": "fixture/uploads", "captured_at": "2026-01-31T22:00:00Z",
        "workflows": [{"id": 1, "path": _WORKFLOW, "runs": runs}],
        "jobs": jobs, "logs": logs,
        "required_checks": ["lint"] if off_gate else (["test", "lint"] if other_gate else ["test"]),
        "checks": checks,
        "action_caches": caches, "commits_by_path": [
            {"sha": "workflow-config", "commit": {"committer": {"date": "2026-01-01T00:00:00Z"}}}],
    }), encoding="utf-8")
    out = tmp_path / "out"
    out.mkdir()
    doc, report, results = fixture_set.run_fixture(root, monkeypatch, out)
    assert [(check.name, check.detail) for check in results if not check.skipped and not check.ok] == []
    return [f for f in doc["findings"] if f["pattern"] == "OPT131"], report


def test_pr_post_cache_upload_time_with_a_matching_default_branch_seed(tmp_path, monkeypatch):
    findings, report = _replay(tmp_path, monkeypatch)
    assert len(findings) == 1
    [finding] = findings
    assert finding["wall_clock_p50_s"] == 60.0
    assert finding["runner_min_saving"] == 7.0
    assert "actions/cache/restore" in report


def test_a_cache_the_pr_restored_from_the_default_branch_is_a_compatible_seed(tmp_path, monkeypatch):
    findings, _ = _replay(tmp_path, monkeypatch, fallback=True)
    assert len(findings) == 1
    assert findings[0]["post_cache_upload"]["p50_seconds"] == 60.0


def test_runner_native_post_cleanup_without_a_group_proves_the_upload(tmp_path, monkeypatch):
    findings, _ = _replay(tmp_path, monkeypatch, native_cleanup=True)
    assert len(findings) == 1
    assert findings[0]["post_cache_upload"]["p50_seconds"] == 60.0


def test_a_skipped_job_contributes_zero_upload_time(tmp_path, monkeypatch):
    findings, _ = _replay(tmp_path, monkeypatch, skipped_job=True)
    assert len(findings) == 1
    [finding] = findings
    assert finding["post_cache_upload"]["seconds"].count(0.0) == 1
    assert finding["runner_min_saving"] == 6.0


def test_the_upload_cannot_save_more_merge_time_than_the_next_required_job(tmp_path, monkeypatch):
    findings, _ = _replay(tmp_path, monkeypatch, other_gate=True)
    [finding] = findings
    assert finding["wall_clock_p50_s"] == 20.0
    assert finding["post_cache_upload"]["p50_seconds"] == 60.0
    assert finding["runner_min_saving"] == 7.0


def test_uploads_outside_the_required_path_only_credit_runner_minutes(tmp_path, monkeypatch):
    findings, _ = _replay(tmp_path, monkeypatch, off_gate=True)
    [finding] = findings
    assert finding["wall_clock_p50_s"] == 0.0
    assert finding["post_cache_upload"]["p50_seconds"] == 60.0
    assert finding["runner_min_saving"] == 7.0


@pytest.mark.parametrize("options", [
    {"restore_only": True},
    {"seed": False},
    {"same_version": False},
    {"save_log": False},
    {"static_writer": False},
    {"native_cleanup": True, "ambiguous_cleanup": True},
], ids=["restore-only", "no-default-seed", "wrong-version", "post-did-not-upload", "no-default-writer",
        "another-post-step-in-the-window"])
def test_cache_post_step_needs_a_confirmed_upload_and_a_compatible_seed(tmp_path, monkeypatch, options):
    findings, _ = _replay(tmp_path, monkeypatch, **options)
    assert findings == []
