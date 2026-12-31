"""Artifact tails and oversized uploads through collection and verification."""

from datetime import datetime, timedelta
import copy
import json
import shutil

import pytest

from test_e2e_fixture_set import FIXTURE_ROOT, run_fixture


def _replay(tmp_path, monkeypatch, *, durations=(10,) * 6 + (90, 95, 100),
            proof=True, guarded=False, upload="", split_runner=False, sibling=False):
    fixture = tmp_path / "artifact-tail"
    shutil.copytree(FIXTURE_ROOT / "serial-chain", fixture)
    workflow = fixture / "workflows/ci.yml"
    declaration = (
        "      - uses: actions/download-artifact@v4\n"
        "        with: {name: snapshot}\n")
    if guarded:
        declaration = (
            "      - uses: actions/download-artifact@v4\n"
            "        id: transfer\n"
            "        continue-on-error: true\n"
            "        timeout-minutes: 1\n"
            "        with: {name: snapshot}\n"
            "      - uses: actions/download-artifact@v4\n"
            "        if: steps.transfer.outcome == 'failure'\n"
            "        timeout-minutes: 1\n"
            "        with: {name: snapshot}\n")
    document = workflow.read_text()
    if upload:
        document = document.replace("      - run: go run ./cmd/server", upload)
    document = document.replace("      - run: make test-32",
                                declaration + "      - run: make test-32")
    if sibling:
        document += ("  artifact-sibling:\n    runs-on: ubuntu-latest\n    steps:\n"
                     + declaration)
    workflow.write_text(document)
    response = fixture / "responses.json"
    recording = json.loads(response.read_text())
    workflow_runs = recording["workflows"][0]["runs"]
    template = workflow_runs[0]
    template_jobs = recording["jobs"][str(template["id"])]
    template_checks = recording["checks"].get(template["head_sha"], [])
    workflow_runs[:] = []
    for index, duration in enumerate(durations):
        run = dict(template, id=3001 + index, head_sha=f"artifact-{index}")
        run["head_branch"] = f"feature-{index}"
        jobs = copy.deepcopy(template_jobs)
        for number, job in enumerate(jobs):
            job["id"] = 4001 + index * 10 + number
            job["html_url"] = (f"https://github.com/{recording['repo']}/actions/runs/"
                               f"{run['id']}/job/{job['id']}")
        job = jobs[-1]
        start = datetime.fromisoformat(job["started_at"].replace("Z", "+00:00"))
        finish = (start + timedelta(seconds=duration)).isoformat()
        conclusion = {95: "cancelled", 100: "timed_out"}.get(duration, "success")
        download = {
            "number": 1, "name": "Run actions/download-artifact@v4",
            "conclusion": conclusion, "status": "completed",
            "started_at": job["started_at"], "completed_at": finish,
        }
        if split_runner and index == 0:
            job["labels"] = ["ubuntu-24.04"]
        job["steps"][0].update(number=2, started_at=finish)
        job["steps"].insert(0, download)
        if conclusion != "success":
            job.update(conclusion=conclusion, completed_at=finish, steps=[download])
            run["conclusion"] = conclusion
        workflow_runs.append(run)
        recording["jobs"][str(run["id"])] = jobs
        recording["checks"][run["head_sha"]] = template_checks
        lines = [f"{download['started_at']} Starting download of artifact to: /work"]
        if proof and duration >= 90:
            proof_offset = duration + 1 if proof == "outside" else 35
            stamp = (start + timedelta(seconds=proof_offset)).isoformat()
            lines.insert(1, f"{stamp} ##[debug]response.message: Artifact download failed: "
                            "Blob storage chunk did not respond in 30000ms")
        if conclusion == "success":
            lines.extend([f"{finish} Artifact download completed successfully.",
                          recording["logs"]["1103"]])
        recording["logs"][str(job["id"])] = "\n".join(lines)
        if sibling:
            other = copy.deepcopy(job)
            other.update(id=job["id"] + 1, name="artifact-sibling",
                         html_url=job["html_url"].rsplit("/", 1)[0] + f"/{job['id'] + 1}")
            jobs.append(other)
            recording["logs"][str(other["id"])] = "\n".join(lines)
    if not durations:
        recording["workflows"] = []
    response.write_text(json.dumps(recording))
    (fixture / "analyses.json").write_text(json.dumps({"ci": {
        "cause": "The gate runs a series of test scripts.",
        "breakdown": [["test execution", "sequential test scripts"]],
        "evidence": ["+ ./run-test.sh tests/unit_0.sh", "done tests/unit_0.sh"],
        "prompt": "Check which test scripts share state before proposing changes.",
    }}))
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, scratch)
    assert [check for check in checks if not check.skipped and not check.ok] == []
    return doc["findings"], report


def _tail(findings):
    return [finding for finding in findings if finding.get("artifact_download_tail")]


def test_artifact_tail_counts_interrupted_runs_and_reports_observed_excess(tmp_path, monkeypatch):
    findings, report = _replay(tmp_path, monkeypatch)
    tails = _tail(findings)
    assert len(tails) == 1, "a slow download tail must include cancelled and timed-out transfers"
    [finding] = tails
    tail = finding["artifact_download_tail"]
    assert tail["slow_runs"] == 3
    assert tail["timed_out_runs"] == 1
    assert tail["cancelled_runs"] == 1
    assert tail["p50_s"] == 10
    assert tail["observed_excess_s"] == 255
    assert tail["log_confirmed_stalls"] == 3
    assert finding["wall_clock_p50_s"] is None
    assert finding["runner_min_saving"] is None
    assert "download stall" in report
    assert "timeout-minutes" in report
    assert "retry only if the first attempt failed" in report


@pytest.mark.parametrize("proof", [False, "outside"])
def test_slow_tail_without_timeout_log_only_reports_durations(tmp_path, monkeypatch, proof):
    findings, report = _replay(tmp_path, monkeypatch, proof=proof)
    tails = _tail(findings)
    assert len(tails) == 1, "step timings alone should report a slow tail without naming a stall"
    assert tails[0]["artifact_download_tail"]["log_confirmed_stalls"] == 0
    assert "slow tail" in report
    assert "download stall" not in report


@pytest.mark.parametrize("options", [
    {"durations": (90,) * 9},
    {"guarded": True},
    {"split_runner": True},
])
def test_large_steady_or_guarded_download_stays_quiet(tmp_path, monkeypatch, options):
    findings, _ = _replay(tmp_path, monkeypatch, **options)
    assert _tail(findings) == []


_UPLOAD = (
    "      - run: tar -cf out/snapshot.tar -C out data\n"
    "      - uses: actions/upload-artifact@v4\n"
    "        with: {name: snapshot, path: out/}")


@pytest.mark.parametrize("upload,expected", [
    (_UPLOAD, True),
    (_UPLOAD.replace("path: out/", "path: out/snapshot.tar"), False),
    (_UPLOAD.replace("-C out data", "-C another data"), False),
    (_UPLOAD.replace("tar -cf", "echo tar -cf"), False),
    (_UPLOAD.replace("out/snapshot.tar -C", "tmp/snapshot.tar -C"), False),
    (_UPLOAD.replace("        with:", "        if: always()\n        with:"), False),
    (_UPLOAD.replace("path: out/", "path: 'out/*.tar'"), False),
])
def test_duplicate_artifact_content_does_not_depend_on_download_tail(
        tmp_path, monkeypatch, upload, expected):
    findings, report = _replay(tmp_path, monkeypatch, durations=(10,) * 9, upload=upload)
    duplicates = [finding for finding in findings if finding.get("artifact_duplicate_content")]
    assert bool(duplicates) is expected, "the archive and its source are both inside the upload"
    assert _tail(findings) == []
    if expected:
        assert "only the form consumers read" in report
        assert duplicates[0]["runner_min_saving"] is None


def test_verifier_rejects_credit_for_the_unbenchmarked_retry(tmp_path, monkeypatch):
    import verify_report

    _replay(tmp_path, monkeypatch)
    out = tmp_path / "scratch/artifact-tail"
    findings_path = out / "findings.json"
    findings_doc = json.loads(findings_path.read_text())
    [tail] = _tail(findings_doc["findings"])
    tail["runner_min_saving"] = 10
    findings_path.write_text(json.dumps(findings_doc))
    check = verify_report.check_pole_not_reframed_as_hygiene(
        (out / "report.md").read_text(), findings_path)
    assert not check.ok
    assert "credits an unbenchmarked artifact change" in check.detail


def test_artifact_tail_retains_each_attempt_and_log_check(tmp_path, monkeypatch):
    findings, _ = _replay(tmp_path, monkeypatch)
    [finding] = _tail(findings)
    attempts = finding["artifact_download_tail"].get("attempts", [])
    assert len(attempts) == 9, "each timed download attempt needs traceable evidence"
    slow = {row["seconds"]: row for row in attempts if row["seconds"] >= 90}
    assert slow[90]["conclusion"] == "success"
    assert slow[95]["conclusion"] == "cancelled"
    assert slow[100]["conclusion"] == "timed_out"
    assert all(row["log_check"] == "confirmed_stall" for row in slow.values())
    assert all(row["job_url"].endswith(f"/job/{row['job_id']}") for row in attempts)
    assert all(row["log_check"] == "not_probed" for row in attempts if row["seconds"] == 10)


@pytest.mark.parametrize("field", [
    "p50_s", "p95_s", "slow_runs", "timed_out_runs", "cancelled_runs",
    "log_confirmed_stalls", "observed_excess_s", "sampled_runs",
])
def test_verifier_rederives_the_artifact_tail_totals(tmp_path, monkeypatch, field):
    import verify_report

    _replay(tmp_path, monkeypatch)
    out = tmp_path / "scratch/artifact-tail"
    path = out / "findings.json"
    doc = json.loads(path.read_text())
    [finding] = _tail(doc["findings"])
    finding["artifact_download_tail"][field] += 1
    path.write_text(json.dumps(doc))
    check = verify_report.check_pole_not_reframed_as_hygiene(
        (out / "report.md").read_text(), path)
    assert not check.ok, f"wrong {field} must fail even when the appendix still renders"
    assert field in check.detail


@pytest.mark.parametrize("no_poles", [False, True])
def test_verifier_requires_artifact_observations_even_without_the_appendix(
        tmp_path, monkeypatch, no_poles):
    import verify_report

    if no_poles:
        _, report = _replay(tmp_path, monkeypatch, durations=(), upload=_UPLOAD)
    else:
        _, report = _replay(tmp_path, monkeypatch)
    assert bool(verify_report._pole_header_sections(report)) is not no_poles
    assert "## 🧹 Also noticed - residual hygiene" in report
    omitted = report.replace("## 🧹 Also noticed - residual hygiene", "## Other", 1)
    path = tmp_path / "scratch/artifact-tail/findings.json"
    check = verify_report.check_pole_not_reframed_as_hygiene(omitted, path)
    assert not check.ok, "artifact observations must survive a missing appendix"
    assert "hides its artifact finding" in check.detail


def test_verifier_checks_artifact_credit_in_a_report_with_no_poles(tmp_path, monkeypatch):
    import verify_report

    _, report = _replay(tmp_path, monkeypatch, durations=(), upload=_UPLOAD)
    assert not verify_report._pole_header_sections(report)
    path = tmp_path / "scratch/artifact-tail/findings.json"
    doc = json.loads(path.read_text())
    duplicate = next(row for row in doc["findings"] if row.get("artifact_duplicate_content"))
    duplicate["runner_min_saving"] = 10
    path.write_text(json.dumps(doc))
    check = verify_report.check_pole_not_reframed_as_hygiene(report, path)
    assert not check.ok, "no-pole reports also forbid unbenchmarked artifact credit"
    assert "credits an unbenchmarked artifact change" in check.detail


def test_artifact_tail_log_budget_is_shared_across_candidate_jobs(tmp_path, monkeypatch):
    import verify_report

    findings, report = _replay(tmp_path, monkeypatch, sibling=True)
    tails = _tail(findings)
    assert len(tails) == 2, "the second candidate retains a timing-only tail"
    probed = [attempt for finding in tails for attempt in finding["artifact_download_tail"]["attempts"]
              if attempt["log_check"] != "not_probed"]
    assert len(probed) == 4, "the repo spends only four extra artifact log reads"

    path = tmp_path / "scratch/artifact-tail/findings.json"
    doc = json.loads(path.read_text())
    additional = next(row for finding in _tail(doc["findings"])
                      for row in finding["artifact_download_tail"]["attempts"]
                      if row["seconds"] >= 90 and row["log_check"] == "not_probed")
    additional["log_check"] = "no_stall_evidence"
    path.write_text(json.dumps(doc))
    check = verify_report.check_pole_not_reframed_as_hygiene(report, path)
    assert not check.ok and "repository probe budget" in check.detail


def test_extra_interrupted_run_job_lists_share_a_repository_budget():
    from detectors import CollectedRuns
    from detectors.opt80_artifact_download_tail import detect

    paths = ("first.yml", "second.yml")
    success = "2026-12-01T00:00:00Z"
    jobs = {"test": {"steps": [{"uses": "actions/download-artifact@v4"}]}}
    requests = []

    def fetch_runs(runs):
        requests.extend(run["id"] for run in runs)
        return []

    context = CollectedRuns(
        root=None, workflows={path: {"jobs": jobs} for path in paths},
        runs={path: [{"id": 100 + index, "event": "pull_request", "created_at": success}]
              for index, path in enumerate(paths)},
        jobs={}, volumes={}, poles=(), pole_logs=(),
        all_status_runs={
            path: [{"id": 10 * index + row + 1, "event": "pull_request",
                    "status": "completed", "conclusion": "timed_out", "created_at": success}
                   for row in range(5)] for index, path in enumerate(paths)},
        cached_jobs=lambda run_id: None, sample_jobs=fetch_runs,
    )
    assert list(detect(context)) == []
    assert len(requests) == 4, "another workflow cannot spend another four job-list reads"
