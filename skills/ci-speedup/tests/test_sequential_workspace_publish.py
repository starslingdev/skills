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
         required="t32", consumer="pnpm test", omit_stamp=False, release=False):
    fixture = tmp_path / "fixture"
    shutil.copytree(FIXTURE_ROOT / "serial-chain", fixture)
    workflow = fixture / "workflows/ci.yml"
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
    for checks in data["checks"].values():
        for check in checks:
            check["name"] = required
    for jobs in data["jobs"].values():
        for job in jobs:
            if job["name"] != "test":
                continue
            step = job["steps"][0]
            step["name"] = "Publish release" if release else "Publish test packages"
            step["conclusion"] = "success"
            start = datetime.fromisoformat(step["started_at"].replace("Z", "+00:00"))

            def stamp(offset):
                return (start + timedelta(seconds=offset)).isoformat().replace("+00:00", "Z")

            rows = [f"{stamp(0)} ##[group]Run {script.splitlines()[0]}",
                    *(f"{stamp(0)} {line}" for line in script.splitlines()),
                    f"{stamp(0)} shell: /usr/bin/bash -e {{0}}",
                    f"{stamp(0)} ##[endgroup]"]
            for seconds, kind, pkg in events:
                message = (f"{prefix} {registry} with tag latest and default access"
                           if kind == "start" else f"+ {pkg}@1.0.0")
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
