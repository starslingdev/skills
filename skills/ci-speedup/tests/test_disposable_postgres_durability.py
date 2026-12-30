"""OPT128 admits only disposable Postgres on a measured database-test gate."""
from __future__ import annotations

from datetime import datetime, timedelta
import json
import shutil

import pytest

from test_e2e_fixture_set import FIXTURE_ROOT, run_fixture, vr


_DEFAULT_SERVICE = """    services:
      db:
        image: postgres:17
        env:
          POSTGRES_DB: test
        options: --health-cmd pg_isready
"""
_DEFAULT_DOCKER = "docker run --rm -d --name test-db -e POSTGRES_DB=test postgres:17"


def _audit(tmp_path, monkeypatch, *, service=_DEFAULT_SERVICE, docker=None,
           test_name="Run Postgres database tests", test_command="pytest tests/database",
           log_output=(), other_requirement=False, test_env=(),
           runner_group="GitHub Actions", boundary=None, block_command=False, job_env=(),
           before_docker=()):
    root = tmp_path / "postgres"
    shutil.copytree(FIXTURE_ROOT / "serial-chain", root)
    workflow = root / "workflows/ci.yml"
    test_steps = [
        f"      - name: {test_name}",
        ("        run: |\n" + "\n".join(f"          {line}" for line in test_command.splitlines())
         if block_command else f"        run: {test_command}"),
    ]
    if test_env:
        test_steps.extend(["        env:", *(f"          {line}" for line in test_env)])
    if docker:
        test_steps[:0] = [f"      - run: {run}" for run in (*before_docker, docker)]
    source = workflow.read_text(encoding="utf-8")
    job_env_block = "    env:\n" + "".join(f"      {line}\n" for line in job_env) if job_env else ""
    source = source.replace("  t32:\n", "  t32:\n" + job_env_block + (service or ""))
    source = source.replace("      - run: make test-32", "\n".join(test_steps))
    workflow.write_text(source, encoding="utf-8")
    responses = root / "responses.json"
    data = json.loads(responses.read_text(encoding="utf-8"))
    if boundary:
        data["commits_by_path"] = [{"sha": "new-config",
                                    "commit": {"committer": {"date": boundary}}}]
    if other_requirement:
        data["required_checks"] = ["checked-test"]
    for jobs in data["jobs"].values():
        for job in jobs:
            if job["name"] != "t32":
                continue
            job["runner_group_name"] = runner_group
            step, = job["steps"]
            step["name"] = test_name
            stamp = step["started_at"]

            def at(offset):
                return (datetime.fromisoformat(stamp) + timedelta(seconds=offset)).strftime(
                    "%Y-%m-%dT%H:%M:%SZ")

            data["logs"][str(job["id"])] = "\n".join([
                f"{stamp} ##[group]Run {test_command.splitlines()[0]}",
                *(f"{stamp} {line}" for line in test_command.splitlines()),
                f"{stamp} ##[endgroup]",
                *(f"{at(offset)} {line}" for offset, line in log_output),
            ])
    responses.write_text(json.dumps(data), encoding="utf-8")
    scratch = tmp_path / "replay"
    scratch.mkdir()
    doc, report, checks = run_fixture(root, monkeypatch, scratch)
    bad = [(check.name, check.detail) for check in checks if not check.skipped and not check.ok]
    assert bad == []
    return [f for f in doc["findings"] if f["pattern"] == "OPT128"], report


@pytest.mark.parametrize("service,docker", [(_DEFAULT_SERVICE, None), (None, _DEFAULT_DOCKER)])
def test_defaults_on_the_database_test_gate_are_reported_without_credit(
        tmp_path, monkeypatch, service, docker):
    findings, report = _audit(tmp_path, monkeypatch, service=service, docker=docker)
    assert len(findings) == 1
    [finding] = findings
    assert finding["wall_clock_p50_s"] is None
    assert finding["runner_min_saving"] is None
    assert finding["affected_jobs"] == ["t32"]
    prompt = next(block for block in report.split("```") if "Pattern: OPT128" in block)
    assert "disposable CI database" in prompt
    assert "real data" in prompt and "migration" in prompt
    assert "same commit" in prompt
    assert "cloud-bill cut" not in prompt
    findings_path = tmp_path / "replay/postgres/findings.json"
    tampered = json.loads(findings_path.read_text(encoding="utf-8"))
    next(f for f in tampered["findings"] if f["pattern"] == "OPT128")["runner_min_saving"] = 1
    findings_path.write_text(json.dumps(tampered), encoding="utf-8")
    check = vr.check_pole_not_reframed_as_hygiene(report, findings_path)
    assert not check.ok and "credits an unbenchmarked durability change" in check.detail


@pytest.mark.parametrize("kw", [
    {"service": _DEFAULT_SERVICE.replace("options:", "options: --tmpfs /var/lib/postgresql/data")},
    {"service": _DEFAULT_SERVICE.replace("options:", "options: --mount type=tmpfs,destination=/var/lib/postgresql/data")},
    {"service": _DEFAULT_SERVICE.replace("POSTGRES_DB: test", "POSTGRES_DB: test\n          PGOPTIONS: -c synchronous_commit=off")},
    {"service": _DEFAULT_SERVICE.replace("        options:", "        volumes: [pg-store:/var/lib/postgresql/data]\n        options:")},
    {"service": _DEFAULT_SERVICE.replace("postgres:17", "postgres-exporter:17")},
    {"service": None, "docker": _DEFAULT_DOCKER + " -c fsync=off -c full_page_writes=off"},
    {"service": None, "docker": _DEFAULT_DOCKER.replace("--rm ", "")},
    {"service": None, "docker": _DEFAULT_DOCKER, "runner_group": "Self hosted"},
    {"service": None, "docker": _DEFAULT_DOCKER,
     "job_env": ("DOCKER_HOST: tcp://runner.example.invalid:2375",)},
    {"test_name": "Run unit tests", "test_command": "pytest tests/unit"},
    {"test_name": "Run unit tests", "test_command": "pytest -k 'not postgres' tests"},
    {"boundary": "2026-01-29T00:00:00Z"},
    {"test_command": "DATABASE_URL=postgres://external.example/test pytest tests/postgres"},
    {"other_requirement": True},
    {"test_env": ("DATABASE_URL: postgres://db.example.invalid/test",)},
], ids=["service-tmpfs", "service-mount-tmpfs", "session-override", "persisted-data",
        "not-official-postgres", "docker-settings", "docker-not-disposable",
        "docker-self-hosted", "docker-remote-daemon", "not-database-bound", "negated-database-selector",
        "past-config", "shell-external-db", "non-gating", "external-db"])
def test_nonqualifying_or_already_tuned_tests_are_quiet(tmp_path, monkeypatch, kw):
    findings, report = _audit(tmp_path, monkeypatch, **kw)
    assert findings == [] and "OPT128" not in report


def test_selecting_an_unknown_docker_context_withholds_the_finding(tmp_path, monkeypatch):
    findings, _ = _audit(tmp_path, monkeypatch, service=None, docker=_DEFAULT_DOCKER,
                         before_docker=("docker context use remote-build",))
    assert findings == []


def test_listing_docker_contexts_keeps_the_finding(tmp_path, monkeypatch):
    findings, _ = _audit(tmp_path, monkeypatch, service=None, docker=_DEFAULT_DOCKER,
                         before_docker=("docker context ls",))
    assert len(findings) == 1


@pytest.mark.parametrize("selector", ["--ignore=tests/postgres", "--ignore tests/postgres",
                                     "--ignore-glob='*/postgres/*'", "--deselect tests/postgres"])
def test_excluded_database_tests_do_not_count_as_evidence(tmp_path, monkeypatch, selector):
    findings, _ = _audit(tmp_path, monkeypatch, test_name="Run tests",
                         test_command=f"pytest tests {selector}")
    assert findings == []


@pytest.mark.parametrize("setup_seconds,expected", [(220, True), (5, False)])
def test_captured_setup_only_qualifies_when_it_dominates_the_generic_test(
        tmp_path, monkeypatch, setup_seconds, expected):
    logs = [
        (0, "Creating test database for alias 'default'..."),
        (setup_seconds, "Applying tests.0001_initial... OK"),
    ]
    findings, _ = _audit(tmp_path, monkeypatch, test_name="Run integration tests",
                         test_command="pytest tests/integration", log_output=logs,
                         test_env=("DATABASE_URL: postgres://localhost/test",))
    assert bool(findings) is expected
    if expected:
        assert "220s of 400s in database setup" in findings[0]["evidence"]


def test_current_workflow_with_literal_local_shell_endpoint_still_qualifies(tmp_path, monkeypatch):
    findings, _ = _audit(tmp_path, monkeypatch, boundary="2026-01-24T00:00:00Z",
                         test_name="Run database tests",
                         test_command="DATABASE_URL='postgres://localhost/test' pytest tests/database")
    assert len(findings) == 1


def test_setup_in_block_scalar_matches_the_first_log_command(tmp_path, monkeypatch):
    logs = [
        (0, "Creating test database for alias 'default'..."),
        (220, "Applying tests.0001_initial... OK"),
    ]
    findings, _ = _audit(tmp_path, monkeypatch, test_name="Run integration tests",
                         test_command="echo starting tests\npytest tests/integration",
                         log_output=logs, block_command=True,
                         test_env=("DATABASE_URL: postgres://localhost/test",))
    assert len(findings) == 1


def test_verifier_rejects_a_report_with_the_entire_appendix_omitted(tmp_path, monkeypatch):
    [finding], report = _audit(tmp_path, monkeypatch)
    appendix = vr._section(report, "Also noticed")
    assert appendix and "OPT128" in appendix
    heading = next(line for line in report.splitlines() if line.startswith("## ") and "Also noticed" in line)
    tampered = report.replace(heading + appendix, "", 1)
    assert not vr._section(tampered, "Also noticed")
    findings_path = tmp_path / "replay/postgres/findings.json"
    findings_path.write_text(json.dumps({"findings": [finding]}), encoding="utf-8")
    check = vr.check_pole_not_reframed_as_hygiene(tampered, findings_path)
    assert not check.ok and "OPT128 hides the unbenchmarked Postgres observation" in check.detail
