"""Local fixture scan and collected timing for serial setup I/O."""

from datetime import datetime, timedelta
import json
import shutil

import pytest
import yaml

import scan
from test_e2e_fixture_set import FIXTURE_ROOT, run_fixture


@pytest.mark.parametrize("command", [
    "rustup target add wasm32-unknown-unknown",
    "rustup toolchain install 1.89.0",
    "sudo apt-get update && sudo apt-get install -y jq",
])
def test_opt2_reads_unconditional_setup_download(command):
    row = _scan(command)
    assert len(row) == 1, "expected OPT2 to identify the unguarded setup download"
    assert row[0].affected_jobs == ["test"]
    assert command in row[0].evidence


@pytest.mark.parametrize(("command", "earlier"), [
    ("rustup target list --installed | grep -Fxq wasm32-unknown-unknown || rustup target add wasm32-unknown-unknown", ""),
    ("rustup toolchain install 1.89.0", "      - uses: actions/cache@v4\n"),
    ("command -v jq || (sudo apt-get update && sudo apt-get install -y jq)", ""),
    ("sudo apt-get update && sudo apt-get install -y jq openssl", ""),
    ("sudo apt-get update && sudo apt-get install -y $PACKAGE", ""),
])
def test_opt2_keeps_guarded_or_unclassified_commands_quiet(command, earlier):
    assert _scan(command, earlier) == []


def _scan(command, earlier=""):
    raw = "jobs:\n  test:\n    steps:\n" + earlier + f"      - run: {command}\n"
    return scan._detect_opt2(yaml.safe_load(raw), raw)


@pytest.mark.parametrize("command", [
    "docker pull postgres:16.4-alpine",
    "rustup target add wasm32-unknown-unknown",
    "sudo apt-get update && sudo apt-get install -y jq",
])
def test_measured_setup_io_is_a_ceiling_with_fail_fast_recipe(tmp_path, monkeypatch, command):
    hits, report = _replay(tmp_path, monkeypatch, command)
    assert len(hits) == 1, "expected measured serial setup I/O on the drilled gate"
    row, = hits
    proof = row["setup_io_overlap"]
    assert proof["setup_s"] == 8 and proof["install_s"] == 6
    assert proof["ceiling_s"] == 6
    assert row["wall_clock_p50_s"] is None
    assert row["runner_min_saving"] is None
    assert "exit status" in report and "validity check" in report
    assert "fail the job" in report


@pytest.mark.parametrize("command", [
    "rustup target add wasm32-unknown-unknown",
    "sudo apt-get update && sudo apt-get install -y jq",
])
def test_new_opt2_leads_do_not_use_the_playwright_cost_default(tmp_path, monkeypatch, command):
    rows, _ = _replay(tmp_path, monkeypatch, command, pattern="OPT2")
    row, = rows
    assert row["wall_clock_p50_s"] is None
    assert row["runner_min_saving"] is None
    assert row["sizing_basis"] == "uncredited"
    assert row["runner_min_unsized_reason"] == "the proposed setup change has not been measured"


def test_captures_the_whole_serial_setup_sequence(tmp_path, monkeypatch):
    commands = ("docker pull postgres:16.4-alpine", "rustup target add wasm32-unknown-unknown",
                "sudo apt-get update && sudo apt-get install -y jq")
    hits, report = _replay(tmp_path, monkeypatch, commands)
    row, = hits
    assert row["setup_io_overlap"]["setup_s"] == 24
    assert row["setup_io_overlap"]["ceiling_s"] == 6
    assert "image pull" in report and "Rust toolchain download" in report


def test_default_github_step_names_still_match_their_run_commands(tmp_path, monkeypatch):
    hits, _ = _replay(tmp_path, monkeypatch, "docker pull postgres:16.4-alpine", named=False)
    assert len(hits) == 1, "GitHub's Run-prefixed setup step is still setup I/O"


@pytest.mark.parametrize(("command", "install", "setup_s", "already_parallel"), [
    ("docker pull postgres:16.4-alpine", "npm ci --ignore-scripts", 4, False),
    ("docker compose up -d db", "npm ci --ignore-scripts", 8, False),
    ("sudo apt-get update && sudo apt-get install -y ca-certificates", "npm ci --ignore-scripts", 8, False),
    ("docker pull postgres:16.4-alpine", "npm ci", 8, False),
    ("docker pull postgres:16.4-alpine", "npm ci --ignore-scripts", 8, True),
    ("rustup target add $TARGET", "npm ci --ignore-scripts", 8, False),
])
def test_overlap_requires_known_disjoint_work_and_serial_timing(
        tmp_path, monkeypatch, command, install, setup_s, already_parallel):
    hits, _ = _replay(tmp_path, monkeypatch, command, install=install,
                      setup_s=setup_s, already_parallel=already_parallel)
    assert hits == []


def _replay(tmp_path, monkeypatch, command, *, install="npm ci --ignore-scripts",
            setup_s=8, already_parallel=False, named=True, pattern="OPT122"):
    fixture = tmp_path / "setup-io"
    shutil.copytree(FIXTURE_ROOT / "serial-chain", fixture)
    workflow = fixture / "workflows" / "ci.yml"
    source = workflow.read_text()
    old = "      - run: make test-32"
    assert old in source
    commands = (command,) if isinstance(command, str) else command
    setup_commands = [
        ("Setup dependencies" if len(commands) == 1 else f"Setup dependency {index}", run)
        for index, run in enumerate(commands, start=1)
    ]
    steps = [*setup_commands, ("Install dependencies", install)]
    lines = []
    for label, run in steps:
        if named:
            lines.extend([f"      - name: {label}", f"        run: {run}"])
        else:
            lines.append(f"      - run: {run}")
    workflow.write_text(source.replace(old, "\n".join([*lines, old])))
    responses = fixture / "responses.json"
    data = json.loads(responses.read_text())

    def stamp(moment):
        return moment.isoformat().replace("+00:00", "Z")

    for jobs in data["jobs"].values():
        for job in jobs:
            if job["name"] != "t32":
                continue
            existing, = job["steps"]
            start = datetime.fromisoformat(existing["started_at"])
            setup_and_install = []
            for label, run in setup_commands:
                setup_end = start + timedelta(seconds=setup_s)
                setup_and_install.append((label if named else f"Run {run}", start, setup_end, run))
                start = setup_end
            install_start = start - timedelta(seconds=int(already_parallel))
            install_end = install_start + timedelta(seconds=6)
            setup_and_install.append(("Install dependencies" if named else f"Run {install}",
                                      install_start, install_end, install))
            job["steps"] = [
                {"name": name, "number": number, "status": "completed", "conclusion": "success",
                 "started_at": stamp(begin), "completed_at": stamp(end)}
                for number, (name, begin, end, _) in enumerate(setup_and_install, start=1)
            ] + [dict(existing, number=len(setup_and_install) + 1, started_at=stamp(install_end))]
            prefix = [
                f"{stamp(begin)} {line}"
                for _, begin, _, run in setup_and_install
                for line in (f"##[group]Run {run}", run, "##[endgroup]")
            ]
            data["logs"][str(job["id"])] = "\n".join(
                [*prefix, data["logs"].get(str(job["id"]), "")])
    responses.write_text(json.dumps(data))
    scratch = tmp_path / "replay"
    scratch.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, scratch)
    assert [check for check in checks if not check.skipped and not check.ok] == []
    return [row for row in doc["findings"] if row.get("pattern") == pattern], report
