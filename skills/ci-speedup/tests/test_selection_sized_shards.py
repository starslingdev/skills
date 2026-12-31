"""Selected-file sharding through collection, report rendering, and verification."""
from datetime import datetime, timedelta, timezone
import json

import pytest

from test_e2e_fixture_set import FixtureClient, run_fixture, vr


_WORKFLOW = ".github/workflows/ci.yml"
_FIXED = "[1, 2, 3, 4]"
_TWO_STEP = "${{ fromJSON(needs.select.outputs.count > 20 && '[1,2,3,4]' || '[1]') }}"
_DYNAMIC = "${{ fromJSON(needs.select.outputs.shards) }}"


def _replay(tmp_path, monkeypatch, *, matrix=_FIXED, counts=(12, 14, 16, 27, 29, 100, 140),
            setup=60, same_duration=False, missing_count=False, wrong_source=False,
            distinct_runners=False, wrong_correlation=False, no_test_list=False,
            files_as_flag_value=False, unnamed_step=False, direct_output=None):
    root = tmp_path / "selected-shards"
    (root / "workflows").mkdir(parents=True)
    selector_command = "git diff --name-only origin/main...HEAD > changed.txt"
    output = "fixed" if wrong_source else "files"
    inputs = "test/" if no_test_list else "$FILES"
    if files_as_flag_value:
        inputs = "--project $FILES"
    if direct_output:
        inputs = "${{ needs.select.outputs.files }}"
    test_step = ("      - env:" if unnamed_step else "      - name: Run selected tests\n        env:")
    (root / "workflows/ci.yml").write_text(
        f"""name: CI
on: pull_request
jobs:
  select:
    runs-on: ubuntu-latest
    outputs:
      files: ${{{{ steps.paths.outputs.files }}}}
      count: ${{{{ steps.paths.outputs.count }}}}
    steps:
      - id: paths
        run: |
          {selector_command}
          node scripts/select-tests.mjs changed.txt
          echo "{output}=$selected_tests" >> "$GITHUB_OUTPUT"
          echo "count=$test_count" >> "$GITHUB_OUTPUT"
  unit:
    needs: select
    runs-on: ubuntu-latest
    strategy:
      matrix:
        shard: {matrix}
    steps:
      - uses: actions/checkout@v4
      - run: pnpm install --frozen-lockfile
{test_step}
          FILES: ${{{{ needs.select.outputs.files }}}}
        run: pnpm vitest run {inputs} --shard=${{{{ matrix.shard }}}}/${{{{ strategy.job-total }}}}
  tests:
    if: always()
    needs: unit
    runs-on: ubuntu-latest
    steps:
      - run: check test results
""", encoding="utf-8")
    (root / "analyses.json").write_text(json.dumps({"ci": {
        "cause": "The selected unit tests complete before the aggregate check.",
        "breakdown": [["test execution", "runner step timing"]],
        "evidence": ["Run selected tests"],
        "prompt": "Preserve the check and propagate dependency failures.",
    }}), encoding="utf-8")
    start = datetime(2026, 1, 31, 12, tzinfo=timezone.utc)
    runs, jobs, checks, logs = [], {}, {}, {}
    for index, count in enumerate(counts):
        created = start - timedelta(hours=6 * index)

        def ts(seconds):
            return (created + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")

        def job(offset, name, begin, end, step_times, *, runner="ubuntu-latest"):
            return {
                "id": job_id + offset, "run_id": rid, "name": name,
                "status": "completed", "conclusion": "success", "labels": [runner],
                "runner_group_name": "GitHub Actions", "started_at": ts(begin),
                "completed_at": ts(end), "html_url": f"https://github.com/fixture/shards/actions/runs/{rid}/job/{job_id+offset}",
                "steps": [{"name": step, "number": number, "status": "completed",
                           "conclusion": "success", "started_at": ts(first),
                           "completed_at": ts(last)}
                          for number, (step, first, last) in enumerate(step_times, 1)],
            }

        rid, job_id, sha = index + 100, 1000 + 20 * index, f"commit-{index}"
        legs = 1 if matrix == _TWO_STEP and count <= 20 else 4
        timing_count = counts[-index - 1] if wrong_correlation else count
        duration = 60 if same_duration else max(1, timing_count * 4 // legs)
        end = 30 + setup + duration
        runs.append({"id": rid, "head_sha": sha, "event": "pull_request",
                     "head_branch": f"topic-{index}", "status": "completed", "conclusion": "success",
                     "created_at": ts(0), "run_started_at": ts(0), "updated_at": ts(end + 5),
                     "pull_requests": [{"number": index + 1}]})
        jobs[str(rid)] = [job(0, "select", 0, 30, [(f"Run {selector_command}", 0, 30)])]
        for shard in range(1, legs + 1):
            runner = "windows-latest" if distinct_runners and index == 3 else "ubuntu-latest"
            resolved = "$FILES"
            if direct_output:
                length = count - 1 if direct_output == "wrong-count" else count
                resolved = " ".join(f"tests/example-{i}.test.ts" for i in range(length))
                if direct_output == "flag":
                    resolved = f"--project {resolved}"
            jobs[str(rid)].append(job(shard, f"unit ({shard})", 30, end, [
                ("Run actions/checkout@v4", 30, 40),
                ("Run pnpm install --frozen-lockfile", 40, 30 + setup),
                (f"Run pnpm vitest run {resolved} --shard={shard}/{legs}" if unnamed_step
                 else "Run selected tests", 30 + setup, end),
            ], runner=runner))
        jobs[str(rid)].append(job(10, "tests", end, end + 5, [
            ("Run check test results", end, end + 5),
        ]))
        logs[str(job_id)] = "\n".join([
            f"{ts(0)} ##[group]Run {selector_command}", f"{ts(0)} ##[endgroup]",
            f"{ts(22)} " + ("Selected test files" if missing_count and index == 2
                            else f"Selected {count} test files"),
        ])
        checks[sha] = [{"name": "unit (1)", "started_at": ts(30), "completed_at": ts(end)}]
    (root / "responses.json").write_text(json.dumps({
        "repo": "fixture/shards", "captured_at": "2026-02-01T22:00:00Z",
        "workflows": [{"id": 1, "path": _WORKFLOW, "runs": runs}],
        "jobs": jobs, "checks": checks, "logs": logs, "required_checks": ["unit (1)"],
        "commits_by_path": [
            {"sha": "workflow-config", "commit": {"committer": {"date": "2026-01-01T00:00:00Z"}}}
        ],
    }), encoding="utf-8")
    out = tmp_path / "out"
    out.mkdir()
    doc, report, results = run_fixture(root, monkeypatch, out)
    assert [(check.name, check.detail) for check in results if not check.skipped and not check.ok] == []
    doc_path = out / "findings.json"
    doc_path.write_text(json.dumps(doc), encoding="utf-8")
    return [f for f in doc["findings"] if f.get("selection_sized_shards")], report


@pytest.mark.parametrize("matrix,counts,saved", [
    (_FIXED, (12, 14, 16, 27, 29, 100, 140), 5),
    (_TWO_STEP, (12, 14, 16, 27, 29, 55, 73), 2),
])
def test_small_and_large_selections_share_one_signed_runner_minute_model(tmp_path, monkeypatch, matrix,
                                                                       counts, saved):
    findings, report = _replay(tmp_path, monkeypatch, matrix=matrix, counts=counts)
    assert len(findings) == 1, "OPT24 should detect a fixed shard budget on varying selections"
    [finding] = findings
    assert finding["pattern"] == "OPT24"
    assert finding["selection_sized_shards"]["sample_runner_min_saved"] == saved
    assert finding["runner_min_saving"] is None
    assert f"estimated net runner-minute saving: {saved:.1f}" in report
    assert "zero selected tests" in report
    assert "required check names" in report


@pytest.mark.parametrize("options", [
    {"matrix": _DYNAMIC},
    {"same_duration": True},
    {"missing_count": True},
    {"wrong_source": True},
    {"no_test_list": True},
    {"files_as_flag_value": True},
    {"distinct_runners": True},
    {"wrong_correlation": True},
    {"counts": (12, 14, 16, 100, 110, 130, 160)},
])
def test_withholds_dynamic_unclassified_or_minute_adding_cases(tmp_path, monkeypatch, options):
    findings, _ = _replay(tmp_path, monkeypatch, **options)
    assert findings == []


def test_githubs_default_step_name_preserves_shard_timing(tmp_path, monkeypatch):
    findings, _ = _replay(tmp_path, monkeypatch, unnamed_step=True)
    assert len(findings) == 1, "the implicit step name contains matrix-expanded shard arguments"


def test_verifier_rejects_an_inflated_sample_estimate(tmp_path, monkeypatch):
    [finding], report = _replay(tmp_path, monkeypatch)
    assert finding["selection_sized_shards"]["sample_runner_min_saved"] == 5.0
    broken = report.replace("estimated net runner-minute saving: 5.0",
                            "estimated net runner-minute saving: 50.0")
    check = vr.check_pole_not_reframed_as_hygiene(broken, tmp_path / "out/findings.json")
    assert not check.ok
    assert "misstates the net shard setup effect" in check.detail


@pytest.mark.parametrize("limit,probes,expected", [(6, 0, 0), (7, 7, 1)])
def test_selector_log_budget_bounds_the_workflow_probe(tmp_path, monkeypatch, limit, probes, expected):
    from detectors import opt24_selection_sized_shards as detector

    selector_ids = {str(1000 + 20 * index) for index in range(7)}
    requests = []
    base_text = FixtureClient.text

    def count_selector_logs(client, endpoint, allow_missing=False):
        if endpoint.endswith("/logs") and endpoint.split("/")[-2] in selector_ids:
            requests.append(endpoint)
        return base_text(client, endpoint, allow_missing=allow_missing)

    monkeypatch.setattr(FixtureClient, "text", count_selector_logs)
    monkeypatch.setattr(detector, "MAX_SELECTOR_LOG_READS", limit)
    findings, _ = _replay(tmp_path, monkeypatch)
    assert len(requests) == probes, "the selector probe must respect the remaining log budget"
    assert len(findings) == expected


def test_preflight_reserves_the_shared_selector_log_budget(monkeypatch):
    from detectors import opt24_selection_sized_shards as detector
    from request_estimate import Facts, _log_reads

    facts = Facts(workflows=2, job_pages=1, repo_runs=20, self_hosted=False,
                  scanner_schedules=0, with_logs=True)
    monkeypatch.setattr(detector, "MAX_SELECTOR_LOG_READS", 0)
    no_probe = _log_reads(facts, False)
    no_probe_ceiling = _log_reads(facts, True)
    monkeypatch.setattr(detector, "MAX_SELECTOR_LOG_READS", 24)
    assert _log_reads(facts, False) - no_probe == 24
    assert _log_reads(facts, True) - no_probe_ceiling == 24


def test_selector_budget_spans_the_retained_population(tmp_path, monkeypatch):
    from detectors import opt24_selection_sized_shards as detector

    monkeypatch.setattr(detector, "_MAX_LOGS", 6)
    heavy_burst_then_lighter_history = (61, 62, 63, 64, 65) + tuple(range(10, 25))
    findings, _ = _replay(tmp_path, monkeypatch, counts=heavy_burst_then_lighter_history)
    assert len(findings) == 1, "the log cap must not restrict the example to the newest burst"
    [finding] = findings
    observed = finding["selection_sized_shards"]["runs"]
    assert [row["selected_files"] for row in observed] == [61, 64, 12, 16, 20, 24]
    assert finding["selection_sized_shards"]["sample_runner_min_saved"] == 7.0


def test_default_step_name_expands_a_direct_selector_output(tmp_path, monkeypatch):
    findings, _ = _replay(tmp_path, monkeypatch, unnamed_step=True, direct_output="files",
                          counts=(2, 3, 4, 7, 8, 16, 19), setup=24)
    assert len(findings) == 1, "the expanded direct file list identifies the sampled test step"


@pytest.mark.parametrize("direct_output", ["wrong-count", "flag"])
def test_default_step_name_does_not_guess_a_direct_file_list(tmp_path, monkeypatch, direct_output):
    findings, _ = _replay(tmp_path, monkeypatch, unnamed_step=True, direct_output=direct_output,
                          counts=(2, 3, 4, 7, 8, 16, 19), setup=24)
    assert findings == []
