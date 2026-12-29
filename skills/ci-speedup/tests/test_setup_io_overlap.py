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
    assert row["sizing_basis"] == "uncredited" and row["realization"] == "none"
    assert row["size_note"] == ("runner-minute effect: unsized (overlap and contention "
                                "have not been measured on the same runner)")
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
    # A Rustup or APT lead is not a cache-family miss: no log line measures it.
    assert "measured_evidence" not in row and "cache_log_confirmation" not in row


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


@pytest.mark.parametrize(("setup_name", "install_name"), [
    ("Pull postgres image", "Install dependencies"),
    ("Prefetch Docker images", "Node modules"),
])
def test_custom_step_names_are_classified_by_their_matched_command(
        tmp_path, monkeypatch, setup_name, install_name):
    hits, _ = _replay(tmp_path, monkeypatch, "docker pull postgres:16.4-alpine",
                      setup_name=setup_name, install_name=install_name)
    assert len(hits) == 1, "the literal command, not the step name, classifies the work"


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


def test_a_step_at_the_floor_counts(tmp_path, monkeypatch):
    hits, _ = _replay(tmp_path, monkeypatch, "docker pull postgres:16.4-alpine", setup_s=5)
    assert len(hits) == 1, "a five-second step meets the five-second floor"
    assert hits[0]["setup_io_overlap"]["ceiling_s"] == 5


@pytest.mark.parametrize("variant", [
    {"setup_extra": ("if: github.event_name == 'pull_request'",)},
    {"setup_extra": ("shell: bash",)},
    {"job_extra": ("env:", "  DOCKER_HOST: tcp://docker:2375")},
    {"job_extra": ("defaults:", "  run:", "    shell: sh")},
    {"job_extra": ("services:", "  db:", "    image: postgres:16.4-alpine")},
    {"job_extra": ("container: node:22",)},
    {"conclusion": "failure"},
    {"log_groups": False},
    {"install": "npm ci --ignore-scripts && npm rebuild"},
    {"setup_name": "Install dependencies"},
], ids=["step-if", "step-shell", "job-env", "job-defaults", "job-services", "job-container",
        "failed-setup", "no-log-group", "install-with-more-work", "duplicate-step-name"])
def test_overlap_withholds_when_the_step_cannot_be_matched_as_plain_serial_io(
        tmp_path, monkeypatch, variant):
    hits, _ = _replay(tmp_path, monkeypatch, "docker pull postgres:16.4-alpine", **variant)
    assert hits == []


def test_a_multi_line_script_is_not_a_literal_setup_download():
    from detectors.opt122_overlap_setup_io import setup_download

    assert setup_download("docker pull postgres:16.4-alpine") == "image pull"
    assert setup_download("docker pull postgres:16.4-alpine\ndocker run postgres:16.4-alpine") is None
    # A newline ends the shell command, so these are two commands, not one download.
    assert setup_download("rustup target add\nwasm32-unknown-unknown") is None


@pytest.mark.parametrize("command", [
    "docker pull postgres:16.4-alpine",
    "rustup target add wasm32-unknown-unknown",
])
def test_opt2_static_leads_skip_image_pulls_and_conditional_steps(command):
    raw = ("jobs:\n  test:\n    steps:\n      - if: github.event_name == 'push'\n"
           f"        run: {command}\n")
    assert scan._detect_opt2(yaml.safe_load(raw), raw) == []
    assert _scan("docker pull postgres:16.4-alpine") == []


def test_opt2_reports_one_lead_per_job_and_keeps_playwright_first():
    raw = ("jobs:\n  test:\n    steps:\n"
           "      - run: rustup target add wasm32-unknown-unknown\n"
           "      - run: sudo apt-get update && sudo apt-get install -y jq\n"
           "      - run: npx playwright install --with-deps\n")
    hits = scan._detect_opt2(yaml.safe_load(raw), raw)
    assert len(hits) == 1
    assert "playwright install" in hits[0].evidence
    assert not hits[0].facts.get("opt2_setup_io_static")


def _replay(tmp_path, monkeypatch, command, *, install="npm ci --ignore-scripts",
            setup_s=8, already_parallel=False, named=True, pattern="OPT122",
            setup_name=None, install_name="Install dependencies", setup_extra=(),
            job_extra=(), conclusion="success", log_groups=True, keep_needs=True):
    fixture = tmp_path / "setup-io"
    shutil.copytree(FIXTURE_ROOT / "serial-chain", fixture)
    workflow = fixture / "workflows" / "ci.yml"
    source = workflow.read_text()
    old = "      - run: make test-32"
    assert old in source
    commands = (command,) if isinstance(command, str) else command
    setup_commands = [
        (setup_name or ("Setup dependencies" if len(commands) == 1
                        else f"Setup dependency {index}"), run)
        for index, run in enumerate(commands, start=1)
    ]
    steps = [*setup_commands, (install_name, install)]
    lines = []
    for label, run in steps:
        if named:
            lines.extend([f"      - name: {label}", f"        run: {run}"])
            if (label, run) in setup_commands:
                lines.extend(f"        {extra}" for extra in setup_extra)
        else:
            lines.append(f"      - run: {run}")
    source = source.replace(old, "\n".join([*lines, old]))
    job_head = "  t32:\n    needs: test\n"
    assert job_head in source
    source = source.replace(job_head, ("  t32:\n" if not keep_needs else job_head)
                            + "".join(f"    {extra}\n" for extra in job_extra))
    workflow.write_text(source)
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
            setup_and_install.append((install_name if named else f"Run {install}",
                                      install_start, install_end, install))
            job["steps"] = [
                {"name": name, "number": number, "status": "completed",
                 "conclusion": conclusion if number == 1 else "success",
                 "started_at": stamp(begin), "completed_at": stamp(end)}
                for number, (name, begin, end, _) in enumerate(setup_and_install, start=1)
            ] + [dict(existing, number=len(setup_and_install) + 1, started_at=stamp(install_end))]
            prefix = [
                f"{stamp(begin)} {line}"
                for _, begin, _, run in setup_and_install
                for line in ((f"##[group]Run {run}", run, "##[endgroup]") if log_groups
                             else (run,))
            ]
            data["logs"][str(job["id"])] = "\n".join(
                [*prefix, data["logs"].get(str(job["id"]), "")])
    responses.write_text(json.dumps(data))
    scratch = tmp_path / "replay"
    scratch.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, scratch)
    assert [check for check in checks if not check.skipped and not check.ok] == []
    return [row for row in doc["findings"] if row.get("pattern") == pattern], report


def test_setup_io_observation_leaves_the_pole_a_coverage_gap():
    """The overlap note sits beside the drilled job; it does not name the cause of
    the pole's dominant work, so the pole stays a gap the log analysis can fill."""
    import blocking_path as bp
    import test_generic_structural_gap_fill as gap

    doc = gap._doc()
    doc["findings"] = [{
        "id": "f-OPT122", "pattern": "OPT122", "pattern_class": "structural",
        "severity": "MEDIUM", "risk": "MEDIUM", "title": "Setup I/O runs before an independent install",
        "workflow_file": gap._WF, "line": 0, "affected_jobs": [gap._CHECK],
        "evidence": "Setup I/O (image pull) took 8s before a separate 6s dependency install "
                    "in the drilled job. Possible overlap is at most 6s in this capture, "
                    "before contention.",
        "wall_clock_p50_s": None, "runner_min_saving": None, "sizing_basis": "uncredited",
        "realization": "none", "setup_io_overlap": {"setup_s": 8, "install_s": 6, "ceiling_s": 6},
    }]
    doc["data_bundle"] = {"logs": [{
        "check": gap._CHECK, "workflow_file": gap._WF, "job": gap._CHECK,
        "detector_setup_io_observation": True,
    }]}
    md = gap._render(doc)
    assert "Setup overlap observation" in md
    assert "no known root-cause pattern matched" in md
    assert "is not read from this log" not in md
    assert [pole.get("check") for pole, *_ in bp._gap_poles(doc, {gap._KEY: gap._LOG})] == [gap._CHECK]


def _direct_context(tmp_path, *, tree_dirty=False, symlink=False, installs=1):
    from detectors import CollectedRuns

    t0 = datetime(2026, 1, 5, 10, 0, 0)

    def at(seconds):
        return (t0 + timedelta(seconds=seconds)).isoformat() + "Z"

    pull_s = 30 if installs == 2 else 8
    steps = [("Pull image", "docker pull postgres:16.4-alpine", 0, pull_s),
             ("Install app", "npm ci --ignore-scripts", pull_s, pull_s + 6)]
    if installs == 2:
        # The longer setup sits before the shorter install: the best overlap is
        # the larger ceiling, not the larger setup.
        steps += [("Fetch target", "rustup target add wasm32-unknown-unknown", 36, 46),
                  ("Install tools", "npm ci --ignore-scripts", 46, 53)]
    workflow = {"jobs": {"t": {"runs-on": "ubuntu-latest",
                               "steps": [{"name": n, "run": r} for n, r, _, _ in steps]}}}
    job = {"id": 7, "name": "t", "started_at": at(0), "completed_at": at(60),
           "steps": [{"name": n, "number": i, "conclusion": "success",
                      "started_at": at(a), "completed_at": at(b)}
                     for i, (n, _, a, b) in enumerate(steps, start=1)]}
    log = "\n".join(f"{at(a)[:-1]}.5000000Z ##[group]Run {r}" for _, r, a, _ in steps)
    target = tmp_path / "real.log"
    target.write_text(log)
    name = "t.log"
    if symlink:
        (tmp_path / name).symlink_to(target)
    else:
        (tmp_path / name).write_text(log)
    entry = {"file": name, "workflow_file": "ci.yml", "job": "t", "job_id": 7}
    return CollectedRuns(root=None, workflows={"ci.yml": workflow}, runs={},
                         jobs={"ci.yml": [[job]]}, volumes={}, poles=(),
                         pole_logs=(entry,), tree_dirty=tree_dirty, log_dir=tmp_path)


def test_direct_detection_reads_the_captured_log(tmp_path):
    from detectors.opt122_overlap_setup_io import detect

    rows = list(detect(_direct_context(tmp_path)))
    assert [row["setup_io_overlap"] for row in rows] == [
        {"setup_s": 8.0, "install_s": 6.0, "ceiling_s": 6.0}]


@pytest.mark.parametrize("variant", [{"tree_dirty": True}, {"symlink": True}],
                         ids=["tree-differs-from-runs", "symlinked-log"])
def test_direct_detection_withholds_on_untrusted_inputs(tmp_path, variant):
    from detectors.opt122_overlap_setup_io import detect

    assert list(detect(_direct_context(tmp_path, **variant))) == []


def test_the_larger_ceiling_is_reported_when_a_job_has_two_installs(tmp_path):
    from detectors.opt122_overlap_setup_io import detect

    row, = detect(_direct_context(tmp_path, installs=2))
    assert row["setup_io_overlap"] == {"setup_s": 10.0, "install_s": 7.0, "ceiling_s": 7.0}
