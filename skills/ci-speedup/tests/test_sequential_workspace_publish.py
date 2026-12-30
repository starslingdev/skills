"""Workspace publish observations from real-shaped npm output and Actions timings."""

from datetime import datetime, timedelta
import json
import shutil
import textwrap

import pytest

from test_e2e_fixture_set import FIXTURE_ROOT, run_fixture

_PNPM = 'pnpm publish -r --no-git-checks --registry "$TEST_REGISTRY"'
_NPM_LOOP = """for pkg in packages/*; do
  npm publish "$pkg" --registry "$TEST_REGISTRY"
done"""
_REGISTRY = "http://127.0.0.1:4873/"
_SERIAL = [(5, "start", ""), (15, "done", "@example/a"),
           (19, "start", ""), (29, "done", "@example/b")]


def _run(tmp_path, monkeypatch, *, script=_PNPM, events=_SERIAL, registry=_REGISTRY,
         required="t32", consumer="pnpm test", omit_stamp=False, release=False,
         completed_offset=None, stale=False, named_matrix=False, runner=None, batch=False,
         consumer_overlaps=False, known_era=True):
    fixture = tmp_path / "fixture"
    shutil.copytree(FIXTURE_ROOT / "serial-chain", fixture)
    workflow = fixture / "workflows/ci.yml"
    if batch:
        script += " --batch"
    if named_matrix:
        required = "runtime tests (22)"
        workflow.write_text(workflow.read_text().replace(
            "  t32:\n", '  t32:\n    name: runtime tests (${{ matrix.node }})\n'
            "    strategy:\n      matrix:\n        node: [22]\n"))
        (fixture / "analyses.json").write_text(json.dumps({"ci": {
            "cause": "The runtime test waits for the package prerequisite.",
            "breakdown": [["test execution", "measured test step"]],
            "evidence": ["Tests: 12 passed"],
            "prompt": "Keep each runtime test and its required check."
        }}), encoding="utf-8")
    workflow.write_text(workflow.read_text()
                        .replace("      - run: make test\n  t32:",
                                 "      - name: Publish test packages\n"
                                 "        run: |\n" + textwrap.indent(script, "          ") +
                                 "\n  t32:")
                        .replace("      - run: make test-32", f"      - run: {consumer}")
                        .replace("Publish test packages", "Publish release" if release else "Publish test packages"))
    prefix = "npm notice Publishing to"
    responses = fixture / "responses.json"
    data = json.loads(responses.read_text())
    data["required_checks"] = [required]
    if known_era:
        boundary = "2026-02-01T00:00:00Z" if stale else "2026-01-01T00:00:00Z"
        data["commits_by_path"] = [{"sha": "publish-workflow-config",
                                    "commit": {"committer": {"date": boundary}}}]
    for checks in data["checks"].values():
        for check in checks:
            check["name"] = required
    for jobs in data["jobs"].values():
        if named_matrix:
            for job in jobs:
                if job["name"] == "t32":
                    job["name"] = required
                    data["logs"][str(job["id"])] = (
                        f'{job["started_at"]} ##[group]Run pnpm test\n'
                        f'{job["started_at"]} ##[endgroup]\n'
                        f'{job["completed_at"]} Tests: 12 passed\n')
        if consumer_overlaps:
            test = next((job for job in jobs if job["name"] == "test"), None)
            gate = next((job for job in jobs if job["name"] == required), None)
            if test and gate:
                gate["started_at"] = test["started_at"]
        for job in jobs:
            if job["name"] != "test":
                continue
            job["runner_group_name"] = runner or "GitHub Actions"
            if runner:
                job["labels"] = ["self-hosted", "linux"]
            step = job["steps"][0]
            step["name"] = "Publish release" if release else "Publish test packages"
            step["conclusion"] = "success"
            start = datetime.fromisoformat(step["started_at"].replace("Z", "+00:00"))

            def stamp(offset):
                return (start + timedelta(seconds=offset)).isoformat().replace("+00:00", "Z")

            if completed_offset is not None:
                step["completed_at"] = stamp(completed_offset)
            rows = [f"{stamp(0)} ##[group]Run {script.splitlines()[0]}",
                    *(f"{stamp(0)} {line}" for line in script.splitlines()),
                    f"{stamp(0)} shell: /usr/bin/bash -e {{0}}",
                    f"{stamp(0)} ##[endgroup]"]
            for seconds, kind, pkg in events:
                message = (f"{prefix} {registry} with tag latest and default access"
                           if kind == "start" else
                           f"✅ Published package {pkg}@1.0.0" if kind == "native"
                           else f"+ {pkg}@1.0.0")
                rows.append(f"{stamp(seconds)} {message}" if not omit_stamp else message)
            data["logs"][str(job["id"])] = "\n".join(rows)
    responses.write_text(json.dumps(data))
    output = tmp_path / "output"
    output.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, output)
    assert [check for check in checks if not check.skipped and not check.ok] == []
    return [finding for finding in doc["findings"] if finding["pattern"] == "OPT132"], report


@pytest.mark.parametrize("script", [_PNPM, _NPM_LOOP])
def test_serial_publishes_in_an_upstream_test_job_have_measured_evidence(
        tmp_path, monkeypatch, script):
    findings, report = _run(tmp_path, monkeypatch, script=script)
    assert len(findings) == 1, "measured serial publishing to a temporary test registry must produce OPT132"
    [finding] = findings
    assert finding["runner_min_saving"] is None and finding["wall_clock_p50_s"] is None
    assert "2 packages" in finding["evidence"] and "800s" in finding["evidence"]
    assert "OPT132" in report
    assert "fail the step if any publish failed" in report
    assert "published package names and versions" in report


@pytest.mark.parametrize("overrides", [
    {"events": [(5, "start", ""), (6, "start", ""), (15, "done", "@example/a"),
                (20, "done", "@example/b")]},
    {"registry": "https://registry.npmjs.org/"},
    {"omit_stamp": True},
    {"consumer": "pnpm publish --access public"},
    {"release": True},
    {"required": "lint"},
    {"events": [(5, "start", ""), (15, "done", "@example/a")]},
    {"events": [(5, "start", ""), (5, "done", "@example/a"),
                (19, "start", ""), (29, "done", "@example/b")]},
])
def test_unverified_or_parallel_publishes_stay_quiet(tmp_path, monkeypatch, overrides):
    findings, _ = _run(tmp_path, monkeypatch, **overrides)
    assert findings == []


def test_fractional_log_timestamps_inside_completion_second_are_valid(tmp_path, monkeypatch):
    events = [(5, "start", ""), (15, "done", "@example/a"),
              (19, "start", ""), (30.250, "done", "@example/b")]
    findings, _ = _run(tmp_path, monkeypatch, completed_offset=30, events=events)
    assert len(findings) == 1, "the last publish completed in GitHub's recorded step second"


def test_current_workflow_graph_resolves_named_matrix_test_consumers(tmp_path, monkeypatch):
    findings, _ = _run(tmp_path, monkeypatch, named_matrix=True)
    assert len(findings) == 1, "the expanded required matrix job has a serial publisher"


@pytest.mark.parametrize("overrides", [
    {"stale": True}, {"known_era": False}, {"consumer_overlaps": True},
    {"runner": "Customer pool"}, {"batch": True},
    {"completed_offset": 30, "events": [(5, "start", ""), (15, "done", "@example/a"),
                                       (19, "start", ""), (31, "done", "@example/b")]},
    {"events": [(15, "native", "@example/a"), (29, "native", "@example/b")]},
])
def test_unconfirmed_dependency_or_temporary_scope_is_withheld(tmp_path, monkeypatch, overrides):
    findings, _ = _run(tmp_path, monkeypatch, **overrides)
    assert findings == []
