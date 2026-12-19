"""Local runtime mismatches must stop timing before the first measurement."""
from pathlib import Path
import subprocess
import sys

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "local_runtime_preflight.py"


@pytest.mark.parametrize("runtime, filename, pin", [
    ("node", ".nvmrc", "v24.1.0\n"),
    ("bun", ".bun-version", "1.2.3\n"),
    ("pnpm", "package.json", '{"packageManager":"pnpm@10.1.2+sha512.hash"}'),
    ("python", ".tool-versions", "python 3.13.2\n"),
    ("rustc", "rust-toolchain.toml", '[toolchain]\nchannel = "1.85.0"\n'),
])
def test_preflight_stops_on_a_different_runtime(tmp_path, monkeypatch, runtime, filename, pin):
    (tmp_path / filename).write_text(pin)
    _binary(tmp_path, monkeypatch, runtime, "0.1.0")
    result = _invoke(tmp_path, runtime)
    assert result.returncode == 1, result.stderr
    assert "Local timing stopped" in result.stderr
    assert filename in result.stderr and "0.1.0" in result.stderr


def test_matching_setup_action_version_passes(tmp_path, monkeypatch):
    workflow = tmp_path / "ci.yml"
    workflow.write_text("jobs:\n  test:\n    steps:\n      - uses: actions/setup-node@v6\n"
                        "        with:\n          node-version: '24.1.0'\n")
    _binary(tmp_path, monkeypatch, "node", "24.1.0")
    result = _invoke(tmp_path, "node", "--workflow", "ci.yml")
    assert result.returncode == 0, result.stderr
    assert "24.1.0" in result.stdout


def test_conflicting_and_computed_pins_withhold(tmp_path, monkeypatch):
    (tmp_path / ".nvmrc").write_text("24.1.0\n")
    (tmp_path / ".tool-versions").write_text("nodejs 22.2.0\n")
    _binary(tmp_path, monkeypatch, "node", "24.1.0")
    result = _invoke(tmp_path, "node")
    assert result.returncode == 1
    assert "conflicting" in result.stderr
    (tmp_path / ".tool-versions").unlink()
    (tmp_path / "ci.yml").write_text(
        "jobs:\n  test:\n    steps:\n      - uses: actions/setup-node@v6\n"
        "        with:\n          node-version: ${{ matrix.node }}\n")
    result = _invoke(tmp_path, "node", "--workflow", "ci.yml")
    assert result.returncode == 1
    assert "computed" in result.stderr


def _binary(tmp_path, monkeypatch, runtime, version):
    directory = tmp_path / "bin"
    directory.mkdir()
    executable = directory / ("python3" if runtime == "python" else runtime)
    executable.write_text(f"#!/bin/sh\nprintf '%s\\n' '{runtime} {version}'\n")
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(directory))


def _invoke(tmp_path, runtime, *options):
    return subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "--root", str(tmp_path), runtime, *options],
        text=True, capture_output=True, check=False,
    )
