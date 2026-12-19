"""Batch only adjacent build commands that share the same invocation options."""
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
])
def test_different_build_contracts_stay_quiet(commands):
    assert _hits(commands) == []


def _hits(commands):
    doc = {"on": "push", "jobs": {"release": {"runs-on": "ubuntu-latest", "steps": [
        {"run": command} for command in commands
    ]}}}
    raw = yaml.safe_dump(doc)
    detector = scan._DETECTORS.get("OPT124")
    return list(detector(doc, raw)) if detector else []
