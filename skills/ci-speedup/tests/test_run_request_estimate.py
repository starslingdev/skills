"""The data pass prices its GitHub API work before spending the shared quota."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest


_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
_spec = importlib.util.spec_from_file_location(
    "ci_speedup_run_request_estimate", _SCRIPTS / "run.py")
run_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run_mod)


class _TTY:
    def isatty(self):
        return True


class _NotTTY:
    def isatty(self):
        return False


def test_probe_estimates_requests_and_logs_within_its_stated_range(monkeypatch):
    responses = {
        "repos/o/r/actions/workflows?per_page=100": {
            "total_count": 3, "workflows": [{"id": 1}, {"id": 2}, {"id": 3}]},
        "repos/o/r/actions/runs?per_page=10": {
            "total_count": 80, "workflow_runs": [{"id": 101}]},
        "repos/o/r/actions/runs/101/jobs?per_page=100": {
            "total_count": 6, "jobs": [{}] * 6},
        "rate_limit": {"resources": {"core": {"remaining": 5000, "reset": 2_000_000_000}}},
    }
    monkeypatch.setattr(run_mod, "_gh_json", lambda endpoint, _headers: responses[endpoint])

    estimate = run_mod._estimate_data_pass("o/r", with_logs=True)

    # A representative fixture's 67 calls is inside the advertised interval.
    assert estimate.request_low <= 67 <= estimate.request_high
    assert estimate.request_high >= 100  # the 100-commit PR sample is priced
    assert estimate.log_low == 0
    assert estimate.log_high > 0
    assert estimate.remaining == 5000
    assert estimate.probe_requests == 4


def test_low_quota_plans_a_smaller_sample_and_reads_quota_first(monkeypatch, tmp_path, capsys):
    endpoints = []
    responses = {
        "rate_limit": {"resources": {
            "core": {"remaining": 950, "reset": 2_000_000_000},
            "graphql": {"remaining": 4800},
        }},
        "repos/o/r/actions/workflows?per_page=100": {
            "total_count": 5, "workflows": [{"id": i} for i in range(1, 6)]},
        "repos/o/r/actions/runs?per_page=10": {
            "total_count": 600, "workflow_runs": [{"id": 101}]},
        "repos/o/r/actions/runs/101/jobs?per_page=100": {
            "total_count": 6, "jobs": [{}] * 6},
    }

    def fake(endpoint, _headers):
        endpoints.append(endpoint)
        return responses[endpoint]

    monkeypatch.setattr(run_mod, "_gh_json", fake)
    estimate = run_mod._estimate_data_pass("o/r", with_logs=False)
    assert endpoints[0] == "rate_limit"
    plan = getattr(estimate, "budget_plan", None)
    assert plan and plan.max_runs < 20 and plan.pr_job_list_read_cap < 1200
    assert plan.request_budget <= 950 / 2
    assert plan.expected_requests <= plan.request_budget

    monkeypatch.setattr(run_mod.sys, "stdin", _NotTTY())

    def fake_step(cmd, *, capture_stdout):
        if any(str(part).endswith("scan.py") for part in cmd):
            return subprocess.CompletedProcess(cmd, 0, stdout='{"findings": []}')
        if any(str(part).endswith("collect_runs.py") for part in cmd):
            assert cmd[cmd.index("--max-runs") + 1] == str(plan.max_runs)
            assert cmd[cmd.index("--pr-job-list-read-cap") + 1] == str(plan.pr_job_list_read_cap)
            assert cmd[cmd.index("--rest-request-budget") + 1] == str(plan.request_budget)
            out = Path(cmd[cmd.index("--out") + 1])
            doc = json.loads(out.read_text())
            doc["data_sources"] = {"gh_query_count": 10, "api_usage": {
                "rest_core_requests": 9, "rest_search_requests": 0,
                "rest_remaining": 938, "graphql_requests": 1,
                "graphql_points": 3, "graphql_remaining": 4797,
            }}
            out.write_text(json.dumps(doc))
        return subprocess.CompletedProcess(cmd, 0, stdout="")

    monkeypatch.setattr(run_mod, "_step", fake_step)
    path = tmp_path / "findings.json"
    assert run_mod.main([
        "--root", str(tmp_path), "--out", str(path), "--repo", "o/r",
        "--skill-commit-sha", "deadbee", "--commit-sha", "cafef00",
    ]) == 0
    doc = json.loads(path.read_text())
    assert doc["data_sources"]["request_budget"]["reduced"] is True
    output = capsys.readouterr().out
    assert "REST quota shortened the sample" in output
    assert "REST requests: 13 (9 core, 0 search, 4 preflight)" in output
    assert "GraphQL points: 3. GraphQL quota remaining: 4797." in output


def test_running_collection_stays_inside_its_concurrent_rest_cap(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    import collect_runs as cr

    monkeypatch.delenv("CI_SPEEDUP_GH_FIXTURES", raising=False)
    monkeypatch.delenv("CI_SPEEDUP_GH_RECORD", raising=False)
    client = cr.GhClient()
    client.rest_request_budget = 2
    calls = []

    def serve(cmd, **kwargs):
        calls.append(cmd)
        if "graphql" in cmd:
            assert "rateLimit { cost remaining }" in cmd[-1]
            return subprocess.CompletedProcess(
                cmd, 0, stdout='{"data": {"rateLimit": {"cost": 3, "remaining": 4997}}}')
        return subprocess.CompletedProcess(
            cmd, 0, stdout="HTTP/2.0 200 OK\nx-ratelimit-remaining: 190\n\n{}")

    monkeypatch.setattr(cr.subprocess, "run", serve)
    assert client.graphql("query { viewer { login } }") is not None
    with ThreadPoolExecutor(max_workers=4) as pool:
        returned = list(pool.map(client.json, [f"repos/o/r/actions/runs/{i}/jobs"
                                               for i in range(8)]))
    assert len(calls) == 3
    assert sum(value is not None for value in returned) == 2
    assert client.api_usage() == {
        "rest_core_requests": 2, "rest_search_requests": 0, "rest_remaining": 190,
        "graphql_requests": 1, "graphql_points": 3, "graphql_remaining": 4997,
        "rest_budget_exhausted": True,
    }


def test_large_estimate_requires_confirmation_before_the_data_pass(monkeypatch):
    estimate = run_mod._RequestEstimate(
        request_low=80, request_high=120, log_low=0, log_high=5,
        remaining=200, reset_epoch=2_000_000_000, probe_requests=4)
    answers: list[str] = []

    monkeypatch.setattr(run_mod.sys, "stdin", _TTY())
    monkeypatch.setattr("builtins.input", lambda prompt: answers.append(prompt) or "n")

    assert run_mod._confirm_request_budget(estimate) is False
    assert answers and "half" in answers[0].lower()


def test_decline_names_only_supported_lower_cost_options(monkeypatch, tmp_path, capsys):
    estimate = run_mod._RequestEstimate(
        request_low=80, request_high=120, log_low=0, log_high=5,
        remaining=200, reset_epoch=2_000_000_000, probe_requests=4)
    monkeypatch.setattr(run_mod, "_estimate_data_pass", lambda *_a, **_kw: estimate)
    monkeypatch.setattr(run_mod.sys, "stdin", _TTY())
    monkeypatch.setattr("builtins.input", lambda _prompt: "n")

    assert run_mod.main([
        "--root", str(tmp_path), "--out", str(tmp_path / "findings.json"),
        "--repo", "o/r", "--with-logs",
    ]) == 1
    stderr = capsys.readouterr().err
    assert "smaller sample" not in stderr.lower()
    assert "omit --with-logs" in stderr.lower()
    assert "wait for the quota reset" in stderr.lower()
    assert "--accept-request-estimate" in stderr


def test_non_tty_over_budget_refuses_without_reading_and_prints_exact_rerun(
        monkeypatch, tmp_path, capsys):
    estimate = run_mod._RequestEstimate(
        request_low=80, request_high=120, log_low=0, log_high=5,
        remaining=200, reset_epoch=2_000_000_000, probe_requests=4)
    monkeypatch.setattr(run_mod, "_estimate_data_pass", lambda *_a, **_kw: estimate)
    monkeypatch.setattr(run_mod.sys, "stdin", _NotTTY())
    monkeypatch.setattr("builtins.input", lambda _prompt: (_ for _ in ()).throw(
        AssertionError("a non-TTY run must never call input()")))
    argv = [
        "--root", str(tmp_path), "--out", str(tmp_path / "findings.json"),
        "--repo", "o/r", "--with-logs",
    ]

    assert run_mod.main(argv) == 1
    stderr = capsys.readouterr().err
    assert "Rerun exactly:" in stderr
    assert "--accept-request-estimate" in stderr
    assert str(tmp_path / "findings.json") in stderr


def test_request_estimate_is_flushed_before_a_non_tty_run_stops(
        monkeypatch, tmp_path):
    estimate = run_mod._RequestEstimate(
        request_low=80, request_high=120, log_low=0, log_high=5,
        remaining=200, reset_epoch=2_000_000_000, probe_requests=4)
    monkeypatch.setattr(run_mod, "_estimate_data_pass", lambda *_a, **_kw: estimate)
    monkeypatch.setattr(run_mod.sys, "stdin", _NotTTY())
    printed: list[tuple[tuple[object, ...], dict[str, object]]] = []
    monkeypatch.setattr("builtins.print", lambda *args, **kwargs: printed.append(
        (args, kwargs)))

    assert run_mod.main([
        "--root", str(tmp_path), "--out", str(tmp_path / "findings.json"),
        "--repo", "o/r",
    ]) == 1
    estimate_print = next(
        kwargs for args, kwargs in printed
        if args and str(args[0]).startswith("Data-pass request estimate:"))
    assert estimate_print.get("flush") is True


def test_accept_request_estimate_allows_non_tty_run(monkeypatch, tmp_path, capsys):
    estimate = run_mod._RequestEstimate(
        request_low=80, request_high=120, log_low=0, log_high=5,
        remaining=200, reset_epoch=2_000_000_000, probe_requests=4)
    monkeypatch.setattr(run_mod, "_estimate_data_pass", lambda *_a, **_kw: estimate)
    monkeypatch.setattr(run_mod.sys, "stdin", _NotTTY())
    monkeypatch.setattr("builtins.input", lambda _prompt: (_ for _ in ()).throw(
        AssertionError("the explicit flag must never call input()")))

    def fake_step(cmd, *, capture_stdout):
        if any(str(part).endswith("scan.py") for part in cmd):
            return subprocess.CompletedProcess(cmd, 0, stdout='{"findings": []}')
        out = Path(cmd[cmd.index("--out") + 1])
        doc = json.loads(out.read_text(encoding="utf-8"))
        doc["data_sources"] = {"gh_query_count": 10, "gh_error_count": 0}
        out.write_text(json.dumps(doc), encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="")

    monkeypatch.setattr(run_mod, "_step", fake_step)
    assert run_mod.main([
        "--root", str(tmp_path), "--out", str(tmp_path / "findings.json"),
        "--repo", "o/r", "--accept-request-estimate",
        "--skill-commit-sha", "deadbee", "--commit-sha", "cafef00",
    ]) == 0
    assert "Actual gh API cost" in capsys.readouterr().out


def test_small_estimate_does_not_prompt(monkeypatch):
    estimate = run_mod._RequestEstimate(
        request_low=10, request_high=20, log_low=0, log_high=0,
        remaining=100, reset_epoch=2_000_000_000, probe_requests=4)
    monkeypatch.setattr("builtins.input", lambda _prompt: (_ for _ in ()).throw(
        AssertionError("small estimates must not prompt")))
    assert run_mod._confirm_request_budget(estimate) is True


def test_log_downloads_count_toward_the_confirmation_budget(monkeypatch):
    estimate = run_mod._RequestEstimate(
        request_low=20, request_high=40, log_low=0, log_high=20,
        remaining=100, reset_epoch=2_000_000_000, probe_requests=4)
    answers: list[str] = []

    monkeypatch.setattr(run_mod.sys, "stdin", _TTY())
    monkeypatch.setattr("builtins.input", lambda prompt: answers.append(prompt) or "n")

    assert run_mod._confirm_request_budget(estimate) is False
    assert answers and "60" in answers[0]


def test_probe_without_a_recent_run_counts_only_the_requests_it_made(monkeypatch):
    responses = {
        "repos/o/r/actions/workflows?per_page=100": {"total_count": 1, "workflows": []},
        "repos/o/r/actions/runs?per_page=10": {"total_count": 0, "workflow_runs": []},
        "rate_limit": {"resources": {"core": {"remaining": 5000, "reset": 1}}},
    }
    calls: list[str] = []

    def fake_gh(endpoint, _headers):
        calls.append(endpoint)
        return responses[endpoint]

    monkeypatch.setattr(run_mod, "_gh_json", fake_gh)
    estimate = run_mod._estimate_data_pass("o/r", with_logs=False)

    assert estimate.probe_requests == len(calls) == 3


def test_one_workflow_log_range_includes_cache_probe_limits(monkeypatch):
    responses = {
        "repos/o/r/actions/workflows?per_page=100": {"total_count": 1},
        "repos/o/r/actions/runs?per_page=10": {"workflow_runs": [{"id": 101}]},
        "repos/o/r/actions/runs/101/jobs?per_page=100": {"total_count": 1},
        "rate_limit": {"resources": {"core": {"remaining": 5000, "reset": 1}}},
    }
    monkeypatch.setattr(run_mod, "_gh_json", lambda endpoint, _headers: responses[endpoint])
    assert run_mod._estimate_data_pass("o/r", with_logs=True).log_high >= 4


def test_post_fix_verification_never_runs_the_bulk_request_probe(monkeypatch, tmp_path):
    findings = tmp_path / "findings.json"
    findings.write_text('{"findings": []}', encoding="utf-8")
    monkeypatch.setattr(run_mod, "_estimate_data_pass", lambda *_a, **_kw: (_ for _ in ()).throw(
        AssertionError("post-fix verification must not price a data pass it will not run")))
    monkeypatch.setattr(run_mod, "advance_verification", lambda *_a, **_kw: {"status": "done"})

    assert run_mod.main([
        "--root", str(tmp_path), "--out", str(findings), "--repo", "o/r",
        "--verify-branch", "fix/topic",
    ]) == 0


def test_offline_replay_never_runs_the_live_request_probe(monkeypatch, tmp_path):
    monkeypatch.setenv("CI_SPEEDUP_GH_FIXTURES", str(tmp_path / "fixtures"))
    monkeypatch.setattr(run_mod, "_estimate_data_pass", lambda *_a, **_kw: (_ for _ in ()).throw(
        AssertionError("offline replay must not contact the live GitHub API")))

    def fake_step(cmd, *, capture_stdout):
        if any(str(part).endswith("scan.py") for part in cmd):
            return subprocess.CompletedProcess(cmd, 0, stdout='{"findings": []}')
        return subprocess.CompletedProcess(cmd, 0, stdout="")

    monkeypatch.setattr(run_mod, "_step", fake_step)
    assert run_mod.main([
        "--root", str(tmp_path), "--out", str(tmp_path / "findings.json"),
        "--repo", "o/r", "--skill-commit-sha", "deadbee", "--commit-sha", "cafef00",
    ]) == 0


def test_main_prints_estimate_then_counts_probe_calls_in_actual_total(
        monkeypatch, tmp_path, capsys):
    responses = {
        "repos/o/r/actions/workflows?per_page=100": {"total_count": 1},
        "repos/o/r/actions/runs?per_page=10": {"workflow_runs": [{"id": 101}]},
        "repos/o/r/actions/runs/101/jobs?per_page=100": {"total_count": 1},
        "rate_limit": {"resources": {"core": {
            "remaining": 5000, "reset": 2_000_000_000}}},
    }
    monkeypatch.setattr(run_mod, "_gh_json", lambda endpoint, _headers: responses[endpoint])

    def fake_step(cmd, *, capture_stdout):
        if any(str(part).endswith("scan.py") for part in cmd):
            return subprocess.CompletedProcess(cmd, 0, stdout='{"findings": []}')
        out = Path(cmd[cmd.index("--out") + 1])
        doc = json.loads(out.read_text(encoding="utf-8"))
        doc["data_sources"] = {"gh_query_count": 10, "gh_error_count": 0}
        out.write_text(json.dumps(doc), encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="")

    monkeypatch.setattr(run_mod, "_step", fake_step)
    out = tmp_path / "findings.json"
    assert run_mod.main([
        "--root", str(tmp_path), "--out", str(out), "--repo", "o/r",
        "--skill-commit-sha", "deadbee", "--commit-sha", "cafef00",
    ]) == 0
    stdout = capsys.readouterr().out
    estimate_line = next(line for line in stdout.splitlines()
                         if line.startswith("Data-pass request estimate:"))
    low, high = [int(part) for part in estimate_line.split(": ", 1)[1]
                 .split(" GitHub", 1)[0].split("-")]
    actual_line = next(line for line in stdout.splitlines()
                       if line.startswith("Actual gh API cost:"))
    # The fake collector's ten calls are not a calibration: the recorded-corpus
    # check lives in test_request_estimate_families.py. Here only the wiring is
    # pinned: a parseable range, and the actual count printed beside it.
    assert 0 < low <= high
    assert "Actual gh API cost: 14 call(s)" in actual_line
    assert "estimate was" in actual_line


def test_failed_preflight_still_counts_each_probe_it_issued(monkeypatch, tmp_path, capsys):
    calls: list[str] = []

    def failing_gh(endpoint, _headers):
        calls.append(endpoint)
        if len(calls) == 3:
            raise RuntimeError("rate endpoint unavailable")
        if "workflows" in endpoint:
            return {"total_count": 1}
        return {"workflow_runs": []}

    monkeypatch.setattr(run_mod, "_gh_json", failing_gh)

    def fake_step(cmd, *, capture_stdout):
        if any(str(part).endswith("scan.py") for part in cmd):
            return subprocess.CompletedProcess(cmd, 0, stdout='{"findings": []}')
        out = Path(cmd[cmd.index("--out") + 1])
        doc = json.loads(out.read_text(encoding="utf-8"))
        doc["data_sources"] = {"gh_query_count": 10, "gh_error_count": 0}
        out.write_text(json.dumps(doc), encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="")

    monkeypatch.setattr(run_mod, "_step", fake_step)
    assert run_mod.main([
        "--root", str(tmp_path), "--out", str(tmp_path / "findings.json"),
        "--repo", "o/r", "--skill-commit-sha", "deadbee", "--commit-sha", "cafef00",
    ]) == 0
    assert len(calls) == 3
    assert "Actual gh API cost: 13 call(s)" in capsys.readouterr().out


def test_ceiling_above_the_quota_never_stops_a_run_whose_high_fits(monkeypatch):
    """The ceiling (every conditional read on every workflow) is printed, never
    gated on: a 20-workflow repo on a fresh 5,000 quota proceeds unasked."""
    import request_estimate as est
    facts = est.Facts(workflows=20, job_pages=1, repo_runs=None, self_hosted=False,
                      scanner_schedules=0, with_logs=False)
    totals = est.estimate(facts)
    assert totals.json_ceiling + totals.log_ceiling > 5000
    for request_high, log_high in ((1200, 80), (4 + totals.json_high, totals.log_high)):
        estimate = run_mod._RequestEstimate(
            request_low=4 + totals.json_low, request_high=request_high,
            log_low=0, log_high=log_high, remaining=5000,
            reset_epoch=2_000_000_000, probe_requests=4,
            request_ceiling=4 + totals.json_ceiling, log_ceiling=totals.log_ceiling,
            limit=5000)
        assert request_high + log_high <= 2500
        monkeypatch.setattr(run_mod.sys, "stdin", _NotTTY())
        monkeypatch.setattr("builtins.input", lambda _prompt: (_ for _ in ()).throw(
            AssertionError("an estimate under half the quota must not prompt")))
        assert run_mod._confirm_request_budget(estimate) is True


def test_estimate_line_names_ceiling_quota_limit_and_separate_quotas():
    estimate = run_mod._RequestEstimate(
        request_low=76, request_high=341, log_low=0, log_high=72,
        remaining=4210, reset_epoch=2_000_000_000, probe_requests=4,
        request_ceiling=1197, log_ceiling=328, limit=5000,
        graphql_high=4, graphql_remaining=4990, search_high=1)
    line = run_mod._estimate_line(estimate)
    assert line.startswith("Data-pass request estimate: 76-341 GitHub API requests; "
                           "0-72 log downloads (ceiling 1525 ")
    assert "4210 of 5000 requests remain" in line
    assert "up to 4 GraphQL queries, 4990 remain" in line
    assert "up to 1 search request(s)" in line


def test_min_sample_days_is_priced_in_the_request_estimate(monkeypatch):
    responses = {
        "repos/o/r/actions/workflows?per_page=100": {
            "total_count": 2, "workflows": [{"id": 1}, {"id": 2}]},
        "repos/o/r/actions/runs?per_page=10": {
            "total_count": 5000, "workflow_runs": [{"id": 101}]},
        "repos/o/r/actions/runs/101/jobs?per_page=100": {
            "total_count": 6, "jobs": [{}] * 6},
        "rate_limit": {"resources": {"core": {"remaining": 5000, "reset": 2_000_000_000}}},
    }
    monkeypatch.setattr(run_mod, "_gh_json", lambda endpoint, _headers: responses[endpoint])
    plain = run_mod._estimate_data_pass("o/r", with_logs=False)
    window = run_mod._estimate_data_pass("o/r", with_logs=False, min_sample_days=7)
    assert window.request_high - plain.request_high >= 1200 - 2 * 100


def _replay_collect(tmp_path, monkeypatch, **kwargs):
    """The real collector over the recorded offline corpus, in-process."""
    import pytest
    e2e = pytest.importorskip("test_offline_pipeline_e2e")
    return e2e, e2e._collect_in_process(tmp_path, monkeypatch, **kwargs)


@pytest.mark.parametrize("flag,cause", [
    ("rest_budget_exhausted", "reserved REST request budget"),
    ("time_limit_reached", "data pass's time limit"),
])
def test_a_mid_collection_budget_stop_names_the_budget_not_api_failures(
        tmp_path, monkeypatch, flag, cause):
    """Reaching the reserved REST budget after the timing walk is a coverage gap
    with its own cause. It must not read as rate-limit blocks or server errors."""
    import collect_runs as cr

    original = cr.GhClient._bump

    def bump(self, query=False, error=False):
        original(self, query=query, error=error)
        # The recorded corpus makes 120 calls; stopping at 100 lands after the
        # shallow and deepen walks, on the collector's final disclosure path.
        if self.queries >= 100 and not self._gave_up:
            self._gave_up = True
            setattr(self, flag, True)

    monkeypatch.setattr(cr.GhClient, "_bump", bump)
    _, doc = _replay_collect(tmp_path, monkeypatch)
    ds = doc["data_sources"]
    assert ds["tiers_run"], "the stop must land on the final disclosure path"
    assert ds["partial_kind"] == cr._PARTIAL_COLLECTION_FAILED
    assert cr._GENERIC_ABORT_CAUSE not in ds["partial_reason"]
    assert cause in ds["partial_reason"]


def test_an_unbudgeted_live_collection_still_reports_its_api_usage(monkeypatch):
    """Quota unknown (no plan): the sample is the normal one, and the usage that
    was spent is still counted and reported, with the balance marked unknown."""
    import collect_runs as cr

    monkeypatch.delenv("CI_SPEEDUP_GH_FIXTURES", raising=False)
    monkeypatch.delenv("CI_SPEEDUP_GH_RECORD", raising=False)
    monkeypatch.setattr(cr.GhClient, "available", lambda self: True)

    def serve(cmd, **kwargs):
        return subprocess.CompletedProcess(
            cmd, 1, stdout="HTTP/2.0 404 Not Found\n\n{}", stderr="HTTP 404: Not Found")

    monkeypatch.setattr(cr.subprocess, "run", serve)
    doc = cr.collect({"findings": []}, "o/r", 20)
    usage = doc["data_sources"].get("api_usage")
    assert isinstance(usage, dict), doc["data_sources"]
    assert usage["rest_core_requests"] >= 1
    assert usage["rest_remaining"] is None


def test_estimate_failure_says_the_quota_is_unknown(monkeypatch, tmp_path, capsys):
    def failing_gh(endpoint, _headers):
        raise RuntimeError("HTTP 404: Rate limiting is not enabled.")

    monkeypatch.setattr(run_mod, "_gh_json", failing_gh)

    def fake_step(cmd, *, capture_stdout):
        if any(str(part).endswith("scan.py") for part in cmd):
            return subprocess.CompletedProcess(cmd, 0, stdout='{"findings": []}')
        assert "--rest-request-budget" not in cmd and "--max-runs" not in cmd
        return subprocess.CompletedProcess(cmd, 0, stdout="")

    monkeypatch.setattr(run_mod, "_step", fake_step)
    assert run_mod.main([
        "--root", str(tmp_path), "--out", str(tmp_path / "findings.json"),
        "--repo", "o/r", "--skill-commit-sha", "deadbee", "--commit-sha", "cafef00",
    ]) == 0
    assert "REST quota unknown" in capsys.readouterr().err


# Issue #372 item 3: the data pass's REST calls per sampled commit on the recorded
# corpus (119 REST calls over 35 distinct sampled commits today). One more REST
# call per sampled commit takes the ratio past this bound.
_REST_CALLS_PER_SAMPLED_COMMIT_MAX = 4.0


def test_recorded_corpus_rest_calls_per_sampled_commit_stay_bounded(tmp_path, monkeypatch):
    import re

    import collect_runs as cr

    graphql_calls = []
    original = cr.GhClient.graphql

    def graphql(self, query):
        graphql_calls.append(query)
        return original(self, query)

    monkeypatch.setattr(cr.GhClient, "graphql", graphql)
    access_log = tmp_path / "replay-access.log"
    monkeypatch.setenv("CI_SPEEDUP_GH_FIXTURES_LOG", str(access_log))
    e2e, doc = _replay_collect(tmp_path, monkeypatch)
    rest_calls = doc["data_sources"]["gh_query_count"] - len(graphql_calls)
    head_sha = {}
    for page in e2e._FIXTURES_DIR.glob("*_runs_per_page_*.json"):
        payload = json.loads(page.read_text(encoding="utf-8"))
        for run in payload.get("workflow_runs") or [] if isinstance(payload, dict) else []:
            head_sha[run["id"]] = run["head_sha"]
    sampled_runs = {
        int(match.group(1))
        for line in access_log.read_text(encoding="utf-8").splitlines()
        for match in [re.search(r"_actions_runs_(\d+)_jobs_", line)] if match}
    commits = {head_sha[run_id] for run_id in sampled_runs}
    assert len(commits) >= 30, len(commits)
    assert rest_calls / len(commits) <= _REST_CALLS_PER_SAMPLED_COMMIT_MAX, (
        f"{rest_calls} REST calls for {len(commits)} sampled commits")


def test_a_metadata_probe_failure_keeps_the_known_quota_allowance(
        monkeypatch, tmp_path, capsys):
    """rate_limit answered, then a metadata probe failed: the allowance read
    from the quota still caps the collection instead of disappearing."""
    calls = []

    def gh(endpoint, _headers):
        calls.append(endpoint)
        if endpoint == "rate_limit":
            return {"resources": {"core": {"remaining": 950, "reset": 2_000_000_000}}}
        raise RuntimeError("HTTP 502: Bad Gateway")

    monkeypatch.setattr(run_mod, "_gh_json", gh)
    seen = {}

    def fake_step(cmd, *, capture_stdout):
        if any(str(part).endswith("scan.py") for part in cmd):
            return subprocess.CompletedProcess(cmd, 0, stdout='{"findings": []}')
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, stdout="")

    monkeypatch.setattr(run_mod, "_step", fake_step)
    assert run_mod.main([
        "--root", str(tmp_path), "--out", str(tmp_path / "findings.json"),
        "--repo", "o/r", "--skill-commit-sha", "deadbee", "--commit-sha", "cafef00",
    ]) == 0
    cmd = seen["cmd"]
    # Half of 950, less the one failed metadata probe (rate_limit is free).
    assert cmd[cmd.index("--rest-request-budget") + 1] == "474"
    assert "--pr-job-list-read-cap" not in cmd
    assert "REST quota unknown" not in capsys.readouterr().err


def test_the_live_auth_probe_counts_as_a_rest_request(monkeypatch):
    import collect_runs as cr

    monkeypatch.delenv("CI_SPEEDUP_GH_FIXTURES", raising=False)
    monkeypatch.setattr(cr.subprocess, "run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "", ""))
    client = cr.GhClient()
    assert client.available() is True
    assert client.api_usage()["rest_core_requests"] == 1


def test_a_standalone_reduced_cap_collection_stamps_its_own_disclosure(
        tmp_path, monkeypatch):
    import pytest

    import collect_runs as cr

    with pytest.raises(SystemExit):
        cr.main(["--in", str(tmp_path / "x.json"), "--out", str(tmp_path / "y.json"),
                 "--repo", "o/r", "--pr-job-list-read-cap", "5"])
    e2e = pytest.importorskip("test_offline_pipeline_e2e")
    monkeypatch.setattr(e2e.cr, "collect", functools_partial(
        e2e.cr.collect, rest_request_budget=900, pr_job_list_read_cap=5))
    _, doc = _replay_collect(tmp_path, monkeypatch)
    budget = doc["data_sources"].get("request_budget")
    assert budget == {"rest_request_budget": 900, "max_runs": 20,
                      "pr_job_list_read_cap": 5, "reduced": True}, budget


def functools_partial(fn, **fixed):
    def call(*args, **kwargs):
        return fn(*args, **{**fixed, **kwargs})
    return call


def test_a_budget_spent_before_the_workflow_list_names_the_budget(monkeypatch):
    """One reserved request: the token check spends it, so the workflow-list
    read is refused by the budget. The early exit names the budget as the cause."""
    import collect_runs as cr

    monkeypatch.delenv("CI_SPEEDUP_GH_FIXTURES", raising=False)
    monkeypatch.delenv("CI_SPEEDUP_GH_RECORD", raising=False)
    calls = []

    def serve(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(cr.subprocess, "run", serve)
    doc = cr.collect({"findings": []}, "o/r", 20, rest_request_budget=1)
    ds = doc["data_sources"]
    assert [c[:3] for c in calls] == [["gh", "auth", "status"]]
    assert ds["api_usage"]["rest_budget_exhausted"] is True
    assert "reserved REST request budget" in ds["partial_reason"], ds["partial_reason"]
    assert "gh API error" not in ds["partial_reason"]


def test_log_estimate_counts_opt13_cache_proof_reads(monkeypatch):
    """OPT13 reads up to its cache-proof cap of job logs per workflow under --with-logs."""
    import request_estimate as est
    from detectors import opt13_repeated_builds as opt13

    def reads(with_logs, cap):
        monkeypatch.setattr(opt13, "_OPT13_CACHE_PROOF_LOG_CAP", cap)
        facts = est.Facts(workflows=3, job_pages=1, repo_runs=None, self_hosted=False,
                          scanner_schedules=0, with_logs=with_logs)
        return est._log_reads(facts, False), est._log_reads(facts, True)

    base_high, base_ceiling = reads(True, 8)
    high, ceiling = reads(True, 13)
    assert (high - base_high, ceiling - base_ceiling) == (5, 15)
    assert reads(False, 8) == reads(False, 13)


def test_artifact_read_caps_are_included_in_each_estimate(monkeypatch):
    import request_estimate as est
    from detectors import opt80_artifact_download_tail as artifact

    def estimate(with_logs, cap):
        monkeypatch.setattr(artifact, "ARTIFACT_LOG_READ_CAP", cap, raising=False)
        monkeypatch.setattr(artifact, "ARTIFACT_JOB_LIST_READ_CAP", cap, raising=False)
        return est.estimate(est.Facts(workflows=3, job_pages=2, repo_runs=None,
                                      self_hosted=False, scanner_schedules=0, with_logs=with_logs))

    plain, plain_with_probe_cap = estimate(False, 0), estimate(False, 4)
    drilled, drilled_with_probe_cap = estimate(True, 0), estimate(True, 4)
    assert plain_with_probe_cap.json_high - plain.json_high == 8
    assert plain_with_probe_cap.json_ceiling - plain.json_ceiling == 8
    assert plain_with_probe_cap.log_high == plain.log_high
    assert drilled_with_probe_cap.json_high - drilled.json_high == 8
    assert drilled_with_probe_cap.log_high - drilled.log_high == 4
    assert drilled_with_probe_cap.log_ceiling - drilled.log_ceiling == 4


def test_the_plan_uses_the_balance_on_real_responses_not_the_rate_limit_summary(monkeypatch):
    """/rate_limit said 4,887 left while GitHub was serving the same token from far fewer."""
    bodies = {
        "rate_limit": {"resources": {"core": {"remaining": 4887, "reset": 2_000_000_000}}},
        "repos/o/r/actions/workflows?per_page=100": {
            "total_count": 5, "workflows": [{"id": i} for i in range(1, 6)]},
        "repos/o/r/actions/runs?per_page=10": {
            "total_count": 600, "workflow_runs": [{"id": 101}]},
        "repos/o/r/actions/runs/101/jobs?per_page=100": {"total_count": 6, "jobs": [{}] * 6},
    }
    balance = iter([4887, 1560, 1559, 1558])

    def serve(cmd, **_kwargs):
        head = (f"HTTP/2.0 200 OK\nX-Ratelimit-Remaining: {next(balance)}\n"
                "X-Ratelimit-Reset: 2000000600\n\n")
        return subprocess.CompletedProcess(cmd, 0, stdout=head + json.dumps(bodies[cmd[-1]]))

    monkeypatch.setattr(run_mod.subprocess, "run", serve)
    estimate = run_mod._estimate_data_pass("o/r", with_logs=False)
    assert estimate.remaining == 1561  # 1,558 left after three charged probes
    assert estimate.reset_epoch == 2_000_000_600
    assert estimate.budget_plan is not None
    assert estimate.budget_plan.request_budget == 1561 // 2 - 3


def test_the_data_pass_is_told_to_stop_before_its_step_is_killed(monkeypatch, tmp_path):
    seen = {}

    def fake_step(cmd, *, capture_stdout):
        if any(str(part).endswith("scan.py") for part in cmd):
            return subprocess.CompletedProcess(cmd, 0, stdout='{"findings": []}')
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, stdout="")

    monkeypatch.setattr(run_mod, "_step", fake_step)

    def no_quota(*_):
        raise RuntimeError("HTTP 502: Bad Gateway")

    monkeypatch.setattr(run_mod, "_gh_json", no_quota)
    assert run_mod.main([
        "--root", str(tmp_path), "--out", str(tmp_path / "findings.json"), "--repo", "o/r",
        "--skill-commit-sha", "deadbee", "--commit-sha", "cafef00"]) == 0
    limit = int(seen["cmd"][seen["cmd"].index("--time-limit-s") + 1])
    # One 90s log download may still be in flight when the limit passes.
    assert 0 < limit < run_mod._STEP_TIMEOUT_S - 90


def test_a_failed_probe_still_lowers_the_plan_to_the_real_balance(monkeypatch):
    def serve(cmd, **_kwargs):
        if cmd[-1] == "rate_limit":
            body = json.dumps({"resources": {"core": {"remaining": 4887, "reset": 1}}})
            return subprocess.CompletedProcess(cmd, 0, stdout=f"HTTP/2.0 200 OK\n\n{body}")
        head = "HTTP/2.0 502 Bad Gateway\nX-Ratelimit-Remaining: 777\n\n"
        return subprocess.CompletedProcess(cmd, 1, stdout=head, stderr="HTTP 502")

    monkeypatch.setattr(run_mod.subprocess, "run", serve)
    probe = run_mod._RequestProbe()
    with pytest.raises(RuntimeError):
        run_mod._estimate_data_pass("o/r", with_logs=False, probe=probe)
    assert probe.allocation == 778 // 2


@pytest.mark.parametrize("calls,partial", [(30, False), (60, True), (100, True)])
def test_a_time_limit_keeps_what_was_measured_and_the_report_says_so(
        tmp_path, monkeypatch, calls, partial):
    """Stop the recorded collection part-way: the report still renders and verifies."""
    import collect_runs as cr
    bump, replay = cr.GhClient._bump, cr.GhClient._replay_json

    def limited(self, query=False, error=False):
        bump(self, query=query, error=error)
        if self.queries >= calls:
            self._gave_up = self.time_limit_reached = True

    monkeypatch.setattr(cr.GhClient, "_bump", limited)
    monkeypatch.setattr(cr.GhClient, "_replay_json",
                        lambda self, *a: None if self._gave_up else replay(self, *a))
    _, doc = _replay_collect(tmp_path, monkeypatch)
    found, report = tmp_path / "stopped.json", tmp_path / "stopped.md"
    found.write_text(json.dumps(doc), encoding="utf-8")
    skill = Path(run_mod.__file__).resolve().parents[1]
    subprocess.run([sys.executable, str(skill / "scripts/blocking_path.py"),
                    "--in", str(found), "--out", str(report)], check=True, capture_output=True)
    text = report.read_text(encoding="utf-8")
    assert ("Partial data: this run reached its time limit" in text) is partial
    assert bool((doc.get("pr_critical_path") or {}).get("poles")) is partial
    assert ("A re-run can reach the same time limit" in text) is not partial
    checked = subprocess.run(
        [sys.executable, str(skill / "tests/verify_report.py"),
         "--report", str(report), "--findings", str(found)], capture_output=True, text=True)
    assert checked.returncode == 0, checked.stdout[-2000:]


def test_collect_gives_its_client_the_time_limit(tmp_path, monkeypatch):
    import collect_runs as cr
    seen = []
    replay = cr.GhClient._replay_json

    def watch(self, *args):
        seen.append(self.stop_at - cr.time.monotonic())
        return replay(self, *args)

    monkeypatch.setattr(cr.GhClient, "_replay_json", watch)
    _replay_collect(tmp_path, monkeypatch, time_limit_s=500)
    assert seen and 0 < min(seen) <= max(seen) <= 500


def test_a_run_with_over_100_jobs_is_read_whole_before_older_runs(tmp_path, monkeypatch):
    """A time limit must not lose the biggest runs: their page 2 comes before older runs."""
    import collect_runs as cr
    from concurrent.futures import ThreadPoolExecutor
    asked = []
    replay = cr.GhClient._replay_json

    def big_newest_run(self, endpoint, *args):
        body = replay(self, endpoint.replace("&page=2", ""), *args)
        if "/jobs?per_page=100" in endpoint:
            asked.append(endpoint)
            if endpoint.split("&page")[0] == asked[0]:
                job = body["jobs"][0]
                return {"total_count": 101, "jobs": [job] if "&page=2" in endpoint else
                        [{**job, "id": 10_000 + i} for i in range(100)]}
        return body

    monkeypatch.setattr(cr.GhClient, "_replay_json", big_newest_run)
    with ThreadPoolExecutor(1) as one:
        monkeypatch.setattr(cr, "_fetch_pool", lambda: one)
        _replay_collect(tmp_path, monkeypatch)
    assert asked[1] == asked[0] + "&page=2"
