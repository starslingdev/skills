"""Workflow waiter detection through the collector and report verifier."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json

import pytest

from test_e2e_fixture_set import run_fixture


_POLL = """
      - name: Wait for leader
        run: |
          while :; do
            state=$(gh run view "$LEADER" --json status,conclusion -q '.status')
            [ "$state" = completed ] && break
            sleep 15
          done
"""
_ONCE = """
      - name: Wait for leader
        run: gh run view "$LEADER" --json status,conclusion -q '.status'
"""


def _replay(tmp_path, monkeypatch, source, *, poll_seconds=245, timeout_last=False):
    fixture = tmp_path / "waiter"
    workflows = fixture / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "ci.yml").write_text(
        "name: CI\non: [pull_request]\njobs:\n  waiter:\n    runs-on: ubuntu-latest\n"
        "    timeout-minutes: 60\n    steps:" + source
        + "      - name: Publish result\n        run: ./publish.sh\n",
        encoding="utf-8",
    )
    path = ".github/workflows/ci.yml"
    data = {
        "repo": "fixture/waiter", "captured_at": "2026-01-31T22:00:00Z",
        "workflows": [{"id": 1, "path": path, "runs": []}], "jobs": {},
        "required_checks": ["waiter"], "checks": {},
    }
    first = datetime(2026, 1, 30, 12, tzinfo=timezone.utc)
    for index in range(12):
        start = first - timedelta(hours=index)

        def ts(seconds=0):
            return (start + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")

        run_id = index + 1
        timed_out = timeout_last and index == 11
        job_end = 3600 if timed_out else 271
        step_end = 3600 if timed_out else 5 + poll_seconds
        job_conclusion = "timed_out" if timed_out else "success"
        data["workflows"][0]["runs"].append({
            "id": run_id, "head_sha": f"sha-{index}", "run_attempt": 1,
            "event": "pull_request", "head_branch": "feature", "status": "completed",
            "conclusion": "failure" if timed_out else "success",
            "created_at": ts(), "run_started_at": ts(), "updated_at": ts(job_end),
        })
        data["checks"][f"sha-{index}"] = [{"name": "waiter", "started_at": ts(), "completed_at": ts(job_end)}]
        data["jobs"][str(run_id)] = [{
            "id": 100 + index, "run_id": run_id, "name": "waiter",
            "status": "completed", "conclusion": job_conclusion, "labels": ["ubuntu-latest"],
            "started_at": ts(), "completed_at": ts(job_end),
            "steps": [
                {"name": "Wait for leader", "number": 2, "status": "completed",
                 "conclusion": job_conclusion, "started_at": ts(5), "completed_at": ts(step_end)},
                {"name": "Publish result", "number": 3, "status": "completed",
                 "conclusion": "success", "started_at": ts(step_end), "completed_at": ts(job_end)},
            ],
        }]
        if timed_out:
            data["jobs"][str(run_id)][0]["steps"].pop()
    (fixture / "responses.json").write_text(json.dumps(data), encoding="utf-8")
    scratch = tmp_path / "replay"
    scratch.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, scratch)
    assert [check for check in checks if not check.skipped and not check.ok] == []
    return [finding for finding in doc["findings"] if finding["pattern"] == "OPT117"], report


def test_polling_waiter_has_a_measured_runner_minute_split(tmp_path, monkeypatch):
    findings, report = _replay(tmp_path, monkeypatch, _POLL)
    assert len(findings) == 1, "an Actions run-status polling loop should produce one waiter finding"
    # 12 monthly runs, each reduced from five billed minutes to one.
    assert findings[0]["runner_min_saving"] == 48
    assert "48 runner-min/month saved" in report
    assert "0 runner-min/month added" in report
    assert "48 runner-min/month net saving" in report


@pytest.mark.parametrize(("source", "seconds"), [(_ONCE, 245), (_POLL, 20)])
def test_one_status_read_or_a_minor_poll_is_not_a_waiter(tmp_path, monkeypatch, source, seconds):
    findings, _ = _replay(tmp_path, monkeypatch, source, poll_seconds=seconds)
    assert not findings


_WATCH = """
      - name: Wait for leader
        run: gh run watch "$LEADER" --exit-status
"""
_REST = _POLL.replace(
    """gh run view "$LEADER" --json status,conclusion -q '.status'""",
    """curl -fsS "https://api.github.com/repos/$REPO/actions/runs/$LEADER" | jq -r '.status'""",
)
_GH_API = _REST.replace(
    'curl -fsS "https://api.github.com/repos/', 'gh api --method GET "repos/'
)
_JS = """
      - name: Wait for leader
        uses: actions/github-script@v7
        with:
          script: |
            while (true) {
              const run = await github.rest.actions.getWorkflowRun(params);
              if (run.data.status === 'completed') break;
              await new Promise(resolve => setTimeout(resolve, 15000));
            }
"""


@pytest.mark.parametrize("source", [_WATCH, _REST, _GH_API, _JS])
def test_native_watch_and_api_polling_forms(tmp_path, monkeypatch, source):
    findings, _ = _replay(tmp_path, monkeypatch, source)
    assert len(findings) == 1
    assert findings[0]["runner_min_saving"] == 48


@pytest.mark.parametrize("source", [
    _POLL.replace("gh run view", "echo gh run view"),
    _GH_API.replace("--method GET", "--method POST"),
    _JS.replace("github.rest.actions.getWorkflowRun", "github.rest.pulls.get"),
    _WATCH.replace('"$LEADER"', "--help"),
])
def test_unrelated_commands_do_not_count_as_polling(tmp_path, monkeypatch, source):
    findings, _ = _replay(tmp_path, monkeypatch, source)
    assert not findings



def test_a_timeout_does_not_contribute_saving(tmp_path, monkeypatch):
    findings, report = _replay(tmp_path, monkeypatch, _POLL, timeout_last=True)
    assert len(findings) == 1
    assert findings[0]["runner_min_saving"] == 44
    assert "1 sampled job timed out" in report
    assert "12 sampled completed workflow runs" in report


_MIXED_SHELL = _POLL.replace("          done\n", "          done\n          ./publish.sh\n")
_MIXED_LOOP = _POLL.replace("            sleep 15\n", "            ./build.sh\n            sleep 15\n")
_MIXED_JS = _JS + "            await exec.exec('./publish.sh');\n"


@pytest.mark.parametrize("source", [_MIXED_SHELL, _MIXED_LOOP, _MIXED_JS])
def test_a_polling_step_that_also_does_other_work_is_not_sized(tmp_path, monkeypatch, source):
    # The step's whole duration is not the wait when it also runs other
    # commands, so removing the step would overstate the saving.
    findings, report = _replay(tmp_path, monkeypatch, source)
    assert len(findings) == 1
    assert findings[0]["runner_min_saving"] is None
    assert "also runs other commands" in findings[0]["runner_min_unsized_reason"]
    assert "runner-min/month saved" not in report
