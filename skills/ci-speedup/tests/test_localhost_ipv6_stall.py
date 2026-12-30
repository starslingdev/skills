"""OPT127 reads IPv6 loopback refusals that fall back to IPv4 in a drilled test step."""

from datetime import datetime, timedelta
import json
import shutil

import pytest

from test_e2e_fixture_set import FIXTURE_ROOT, run_fixture

_IPV4_OK = {
    5432: "database ready: connected to 127.0.0.1:5432",
    6379: "redis client connected to 127.0.0.1:6379",
    8080: "GET http://127.0.0.1:8080/health 200",
}
# Never quoted into the report: only the parsed port and counts are.
_MARKER = "ZZ-UNQUOTED-LOG-TEXT"


@pytest.mark.parametrize("refusal,port", [
    (f"Error: connect ECONNREFUSED ::1:5432 {_MARKER}", 5432),
    (f"Error: connect ETIMEDOUT ::1:6379 {_MARKER}", 6379),
    (f"dial tcp [::1]:8080: connect: connection refused {_MARKER}", 8080),
    ('connection to server at "localhost" (::1), port 5432 failed: Connection refused '
     + _MARKER, 5432),
])
def test_ipv6_refusal_followed_by_ipv4_success_is_reported(tmp_path, monkeypatch, refusal, port):
    findings, report = _replay(tmp_path, monkeypatch, [refusal, refusal, _IPV4_OK[port]])
    assert len(findings) == 1, "expected an OPT127 finding from IPv6 loopback refusals"
    finding, = findings
    proof = finding["localhost_ipv6_fallback"]
    assert proof["ports"] == [port]
    assert proof["ipv6_failures"] == 2
    assert proof["first_failure_at"] < proof["ipv4_success_at"]
    assert finding["wall_clock_p50_s"] is None and finding["runner_min_saving"] is None
    assert finding["sizing_basis"] == "uncredited" and finding["realization"] == "none"
    assert finding["runner_min_unsized_reason"]
    assert _MARKER not in finding["evidence"] and _MARKER not in report
    assert "IPv6 loopback observation - OPT127" in report
    # The hand-off asks for a timed comparison and leaves the fix to the agent.
    assert "`localhost`" in report and "`127.0.0.1`" in report
    assert "same commit" in report
    assert "client and the server agree" in report


@pytest.mark.parametrize("case,lines", [
    ("no IPv6 refusal", ["connected to 127.0.0.1:5432", "18 passed in 30.00s"]),
    ("IPv6 parsing assertions", [
        "✓ parses [::1]:8080 as an IPv6 address",
        "expected '::1' to equal '127.0.0.1'",
        "AssertionError: '::1:5432' != '127.0.0.1:5432'",
        "listening on ::1:5432 and 127.0.0.1:5432",
        "connected to 127.0.0.1:5432",
    ]),
    ("no IPv4 success on the same port", [
        "Error: connect ECONNREFUSED ::1:5432", "connected to 127.0.0.1:6379"]),
    ("IPv4 attempt also refused", [
        "Error: connect ECONNREFUSED ::1:5432", "Error: connect ECONNREFUSED 127.0.0.1:5432"]),
    ("IPv4 success only before the refusal", [
        "connected to 127.0.0.1:5432", "Error: connect ECONNREFUSED ::1:5432"]),
    # A server announcing its IPv4 address is not a client reaching it.
    ("IPv4 listen announcement", [
        "Error: connect ECONNREFUSED ::1:5432", "listening on 127.0.0.1:5432"]),
    ("IPv4 server start banner", [
        "dial tcp [::1]:8080: connect: connection refused",
        "Server running at http://127.0.0.1:8080/"]),
    # One replayed cached task is enough to make the log's connections unsafe to date.
    ("mixed cached and live Turbo tasks", [
        "web:unit-test: cache hit, replaying logs",
        "Error: connect ECONNREFUSED ::1:5432",
        _IPV4_OK[5432],
        "api:unit-test: cache miss, executing",
    ]),
])
def test_without_a_refusal_then_ipv4_success_nothing_fires(tmp_path, monkeypatch, case, lines):
    findings, _ = _replay(tmp_path, monkeypatch, lines)
    assert findings == [], case


def test_a_failed_test_step_is_quiet(tmp_path, monkeypatch):
    findings, _ = _replay(tmp_path, monkeypatch, [
        "Error: connect ECONNREFUSED ::1:5432", _IPV4_OK[5432]], conclusion="failure")
    assert findings == []


def test_untimestamped_refusals_are_not_attributed_to_the_step(tmp_path, monkeypatch):
    findings, _ = _replay(tmp_path, monkeypatch, [
        "Error: connect ECONNREFUSED ::1:5432", _IPV4_OK[5432]], stamped=False)
    assert findings == []


def test_localhost_config_alone_never_fires(tmp_path, monkeypatch):
    findings, _ = _replay(tmp_path, monkeypatch, ["connected to 127.0.0.1:5432"],
                          env="DATABASE_URL: postgres://localhost:5432/test")
    assert findings == []


def test_localhost_config_strengthens_the_log_evidence(tmp_path, monkeypatch):
    findings, report = _replay(
        tmp_path, monkeypatch, ["Error: connect ECONNREFUSED ::1:5432", _IPV4_OK[5432]],
        env="DATABASE_URL: postgres://localhost:5432/test")
    finding, = findings
    assert finding["localhost_ipv6_fallback"]["config_localhost"] == ["DATABASE_URL"]
    assert "DATABASE_URL" in finding["evidence"]
    assert "localhost" in finding["evidence"]


def _env_context(jobs):
    from types import SimpleNamespace
    return SimpleNamespace(workflows={"ci.yml": {"jobs": jobs}})


def test_localhost_config_is_read_from_a_matrix_leg():
    from detectors.opt127_localhost_ipv6_fallback import _localhost_env
    context = _env_context({"test": {
        "strategy": {"matrix": {"node": [18, 20]}},
        "env": {"DATABASE_URL": "postgres://localhost:5432/test"},
        "steps": [{"run": "npm test"}],
    }})
    entry = {"workflow_file": "ci.yml", "job": "test (18)"}
    assert _localhost_env(context, entry, {"Run npm test"}) == ["DATABASE_URL"]


def test_localhost_config_is_read_from_an_unnamed_multiline_step():
    from detectors.opt127_localhost_ipv6_fallback import _localhost_env
    context = _env_context({"test": {
        "steps": [{"run": "npm ci\nnpm test", "env": {"REDIS_URL": "redis://localhost:6379"}}],
    }})
    entry = {"workflow_file": "ci.yml", "job": "test"}
    assert _localhost_env(context, entry, {"Run npm ci"}) == ["REDIS_URL"]


def _replay(tmp_path, monkeypatch, lines, *, conclusion=None, stamped=True, env=None):
    command = "npm test"
    fixture = tmp_path / "localhost-ipv6"
    shutil.copytree(FIXTURE_ROOT / "serial-chain", fixture)
    workflow = fixture / "workflows" / "ci.yml"
    text = workflow.read_text().replace("make test-32", command)
    if env is not None:
        text = text.replace("  t32:\n    needs: test\n", f"  t32:\n    needs: test\n    env:\n      {env}\n")
        assert env in text
    workflow.write_text(text)
    response_path = fixture / "responses.json"
    data = json.loads(response_path.read_text())

    def stamp(moment):
        return moment.isoformat().replace("+00:00", "Z")

    for jobs in data["jobs"].values():
        for job in jobs:
            if job["name"] != "t32":
                continue
            start = datetime.fromisoformat(job["started_at"].replace("Z", "+00:00"))
            end = start + timedelta(seconds=40)
            job["completed_at"] = stamp(end)
            job["steps"][0].update(name=f"Run {command}", completed_at=stamp(end))
            if conclusion is not None:
                job["steps"][0]["conclusion"] = conclusion
            job["started_at"] = stamp(start - timedelta(seconds=500))
            body = [line if not stamped else f"{stamp(start + timedelta(seconds=2 + i))} {line}"
                    for i, line in enumerate(lines)]
            data["logs"][str(job["id"])] = "\n".join([
                f"{stamp(start)} ##[group]Run {command}",
                f"{stamp(start)} {command}",
                f"{stamp(start)} ##[endgroup]",
                *body,
            ])
    response_path.write_text(json.dumps(data))
    scratch = tmp_path / "replay"
    scratch.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, scratch)
    assert [check for check in checks if not check.skipped and not check.ok] == []
    return [row for row in doc["findings"] if row.get("pattern") == "OPT127"], report
