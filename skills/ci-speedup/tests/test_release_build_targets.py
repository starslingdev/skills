"""Batch only adjacent build commands that share the same invocation options."""
import importlib.util
import inspect
import json
from pathlib import Path
import sys

import pytest

import collect_runs
import scan
import yaml


@pytest.mark.parametrize("commands, tool", [
    (["cargo build --release --bin api", "cargo build --release --bin worker"], "cargo"),
    (["cargo build --release -p api && cargo build --release -p worker"], "cargo"),
    (["go build -trimpath -o dist/api ./cmd/api", "go build -trimpath -o dist/worker ./cmd/worker"], "go"),
    (["dotnet build -c Release Api/Api.csproj", "dotnet build -c Release Worker/Worker.csproj"], "dotnet"),
])
def test_adjacent_build_targets_offer_one_invocation(commands, tool):
    hits = _hits(commands)
    assert len(hits) == 1, "detect one group of adjacent release builds"
    assert hits[0].affected_jobs == ["release"]
    assert hits[0].facts["release_build_targets"]["tool"] == tool
    assert hits[0].facts["runner_min_unsized_reason"]
    finding = {"pattern": "OPT124", **hits[0].facts}
    collect_runs._size_finding(finding, {"long_pole_p50": 600}, 100)
    assert finding["wall_clock_p50_s"] is None
    assert finding["runner_min_saving"] is None
    assert finding["runner_min_unsized_reason"] == hits[0].facts["runner_min_unsized_reason"]


@pytest.mark.parametrize("commands", [
    ["cargo build --release --bin api --features postgres", "cargo build --release --bin worker --features sqlite"],
    ["cargo build --release --bin api", "echo done", "cargo build --release --bin worker"],
    ["cargo build --release --bin api || cargo build --release --bin worker"],
    ["GOOS=linux go build -o dist/api ./cmd/api", "GOOS=windows go build -o dist/worker ./cmd/worker"],
    ["go build -o other/api ./cmd/api", "go build -o dist/worker ./cmd/worker"],
    ["go build -o dist/custom-output ./cmd/api", "go build -o dist/worker ./cmd/worker"],
    ["dotnet build -c Release Api/Api.csproj", "dotnet build -c Debug Worker/Worker.csproj"],
    # The same target twice is a duplicate build, not a batching candidate.
    ["cargo build --release --bin api", "cargo build --release --bin api"],
    # A command that already selects several targets is left alone.
    ["cargo build --release --bin api --bin worker", "cargo build --release --bin cli"],
    # Flags whose batching effect is unknown keep the group unclassified.
    ["cargo build --release --bin api --message-format json",
     "cargo build --release --bin worker --message-format json"],
    # A bare output name is not a directory layout `-o dir/` reproduces.
    ["go build -o api ./cmd/api", "go build -o worker ./cmd/worker"],
])
def test_different_build_contracts_stay_quiet(commands):
    assert _hits(commands) == []


def test_explicit_directory_differs_from_inherited_job_default():
    steps = [{"run": "cargo build --release --bin api"},
             {"run": "cargo build --release --bin worker", "working-directory": "."}]
    assert _hits_doc(_doc(steps, defaults={"run": {"working-directory": "crates/a"}})) == []
    assert _hits_doc(_doc(steps, workflow_defaults={"run": {"working-directory": "crates/a"}})) == []


def test_inherited_directory_still_groups_matching_steps():
    steps = [{"run": "cargo build --release --bin api"},
             {"run": "cargo build --release --bin worker", "working-directory": "crates/a"}]
    assert len(_hits_doc(_doc(steps, defaults={"run": {"working-directory": "crates/a"}}))) == 1


def test_equivalent_directory_spellings_group():
    steps = [{"run": "cargo build --release --bin api"},
             {"run": "cargo build --release --bin worker", "working-directory": "crates/a"}]
    assert len(_hits_doc(_doc(steps, defaults={"run": {"working-directory": "crates/a/"}}))) == 1


@pytest.mark.parametrize("extra", [
    {"if": "github.ref_type == 'tag'"}, {"env": {"CARGO_PROFILE_RELEASE_LTO": "true"}},
    {"shell": "python"}, {"shell": "pwsh"},
])
def test_step_conditions_env_and_other_shells_break_the_group(extra):
    steps = [{"run": "cargo build --release --bin api", **extra},
             {"run": "cargo build --release --bin worker", **extra}]
    assert _hits_doc(_doc(steps)) == []


def test_go_packages_with_the_same_default_name_stay_quiet():
    assert _hits(["go build -o dist/api ./cmd/api", "go build -o dist/api ./tools/api"]) == []


@pytest.mark.parametrize("runs_on, env", [
    ("windows-latest", None),
    (["self-hosted", "Windows"], None),
    ("${{ matrix.os }}", None),
    ({"group": "builders"}, None),
    ("ubuntu-latest", {"GOOS": "windows"}),
    ("ubuntu-latest", {"GOOS": "${{ matrix.goos }}"}),
])
def test_go_directory_output_needs_a_known_non_windows_target(runs_on, env):
    # A directory `-o` writes default names, which gain `.exe` for Windows.
    steps = [{"run": "go build -o dist/api ./cmd/api"},
             {"run": "go build -o dist/worker ./cmd/worker"}]
    assert _hits_doc(_doc(steps, runs_on=runs_on, env=env)) == []
    assert _hits_doc(_doc(steps, runs_on=runs_on, workflow_env=env)) == []


def test_go_on_a_linux_target_still_groups():
    steps = [{"run": "go build -o dist/api ./cmd/api"},
             {"run": "go build -o dist/worker ./cmd/worker"}]
    assert len(_hits_doc(_doc(steps, runs_on=["self-hosted", "linux"],
                              env={"GOOS": "linux"}))) == 1


def test_windows_runner_does_not_silence_cargo():
    steps = [{"run": "cargo build --release --bin api"},
             {"run": "cargo build --release --bin worker"}]
    assert len(_hits_doc(_doc(steps, runs_on="windows-latest"))) == 1


def test_size_note_states_the_missing_measurement():
    hit = _hits(["cargo build --release --bin api", "cargo build --release --bin worker"])[0]
    finding = {"pattern": "OPT124", **hit.facts}
    collect_runs._size_finding(finding, {"long_pole_p50": 600}, 100)
    assert finding["tier"] == 2 and finding["realization"] == "none"
    assert finding["wall_clock_p50_s"] is None and finding["runner_min_saving"] is None
    assert hit.facts["runner_min_unsized_reason"] in finding["size_note"]
    assert "no sizing model" not in finding["size_note"]


def _verify(tmp_path, finding):
    name = "_vr_for_opt124"
    module = sys.modules.get(name)
    if module is None:
        spec = importlib.util.spec_from_file_location(
            name, Path(__file__).resolve().parent / "verify_report.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    path = tmp_path / "findings.json"
    path.write_text(json.dumps({"findings": [finding]}), encoding="utf-8")
    return module.check_opt124_release_build_targets_uncredited("", path)


def test_report_verifier_requires_opt124_to_stay_uncredited(tmp_path):
    hit = _hits(["cargo build --release --bin api", "cargo build --release --bin worker"])[0]
    finding = {"id": "f1", "pattern": "OPT124", **hit.facts}
    collect_runs._size_finding(finding, {"long_pole_p50": 600}, 100)
    assert _verify(tmp_path, finding).ok
    for key, value in [("wall_clock_p50_s", 12.0), ("runner_min_saving", 3.5),
                       ("sizing_basis", "measured"), ("runner_min_unsized_reason", "")]:
        check = _verify(tmp_path, {**finding, key: value})
        assert not check.ok, key


def test_report_verifier_runs_the_opt124_check(tmp_path):
    _verify(tmp_path, {"id": "f1", "pattern": "OPT124"})
    module = sys.modules["_vr_for_opt124"]
    assert "check_opt124_release_build_targets_uncredited(" in inspect.getsource(module.run_checks)


def _doc(steps, runs_on="ubuntu-latest", env=None, defaults=None,
         workflow_env=None, workflow_defaults=None):
    job = {"runs-on": runs_on, "steps": steps}
    if env:
        job["env"] = env
    if defaults:
        job["defaults"] = defaults
    doc = {"on": "push", "jobs": {"release": job}}
    if workflow_env:
        doc["env"] = workflow_env
    if workflow_defaults:
        doc["defaults"] = workflow_defaults
    return doc


def _hits(commands):
    return _hits_doc(_doc([{"run": command} for command in commands]))


def _hits_doc(doc):
    raw = yaml.safe_dump(doc)
    detector = scan._DETECTORS.get("OPT124")
    return list(detector(doc, raw)) if detector else []
