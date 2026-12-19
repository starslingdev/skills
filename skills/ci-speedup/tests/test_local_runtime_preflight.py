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


def _binary(tmp_path, monkeypatch, runtime, version, output=None):
    directory = tmp_path / "bin"
    directory.mkdir()
    _write_binary(directory, runtime, output or f"{runtime} {version}")
    monkeypatch.setenv("PATH", str(directory))


def _write_binary(directory, runtime, output):
    executable = directory / ("python3" if runtime == "python" else runtime)
    executable.write_text(f"#!/bin/sh\nprintf '%s\\n' '{output}'\n")
    executable.chmod(0o755)


def _invoke(tmp_path, runtime, *options):
    return subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "--root", str(tmp_path), runtime, *options],
        text=True, capture_output=True, check=False,
    )


_NAMED_STEP = (
    "jobs:\n  test:\n    steps:\n      - name: Set up Node\n"
    "        uses: actions/setup-node@v6  # pinned\n"
    "        with:\n          node-version: 22.2.0\n")
_PARALLEL_STEP = (
    "jobs:\n  test:\n    steps:\n      - parallel:\n"
    "          - uses: actions/setup-node@v6\n"
    "            with:\n              node-version: '22.2.0'\n")


@pytest.mark.parametrize("workflow", [_NAMED_STEP, _PARALLEL_STEP])
def test_a_setup_step_in_any_valid_shape_is_read(tmp_path, monkeypatch, workflow):
    """`- name:` before `uses:`, a trailing comment, or a `parallel:` group is
    still the setup step: its pin must be compared, not silently skipped."""
    (tmp_path / ".nvmrc").write_text("24.1.0\n")
    (tmp_path / "ci.yml").write_text(workflow)
    _binary(tmp_path, monkeypatch, "node", "24.1.0")
    result = _invoke(tmp_path, "node", "--workflow", "ci.yml")
    assert result.returncode == 1, result.stdout
    assert "conflicting" in result.stderr


def test_a_version_file_input_reads_the_named_file(tmp_path, monkeypatch):
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / ".node-version").write_text("22.2.0\n")
    (tmp_path / "ci.yml").write_text(
        "jobs:\n  test:\n    steps:\n      - uses: actions/setup-node@v6\n"
        "        with:\n          node-version-file: web/.node-version\n")
    _binary(tmp_path, monkeypatch, "node", "22.2.0")
    result = _invoke(tmp_path, "node", "--workflow", "ci.yml")
    assert result.returncode == 0, result.stderr
    (tmp_path / "web" / ".node-version").write_text("24.1.0\n")
    result = _invoke(tmp_path, "node", "--workflow", "ci.yml")
    assert result.returncode == 1
    assert "web/.node-version" in result.stderr and "22.2.0" in result.stderr


def test_a_version_file_outside_the_checkout_withholds(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    (tmp_path / ".nvmrc").write_text("22.2.0\n")
    (root / "ci.yml").write_text(
        "jobs:\n  test:\n    steps:\n      - uses: actions/setup-node@v6\n"
        "        with:\n          node-version-file: ../.nvmrc\n")
    _binary(tmp_path, monkeypatch, "node", "22.2.0")
    result = _invoke(root, "node", "--workflow", "ci.yml")
    assert result.returncode == 1
    assert "outside the checkout" in result.stderr


@pytest.mark.parametrize("runtime, filename, pin, output", [
    ("go", ".tool-versions", "golang 1.22.3\n", "go version go1.22.3 linux/amd64"),
    ("go", ".go-version", "1.22.3\n", "go version go1.22.3 linux/amd64"),
    ("node", ".node-version", "22.2.0\n", "v22.2.0"),
    ("python", ".python-version", "3.12\n", "Python 3.12.7"),
    ("rustc", "rust-toolchain", "1.85.0\n", "rustc 1.85.0 (4d91de4e4 2025-02-17)"),
])
def test_each_documented_version_file_is_read(tmp_path, monkeypatch, runtime, filename, pin,
                                              output):
    (tmp_path / filename).write_text(pin)
    _binary(tmp_path, monkeypatch, runtime, "", output=output)
    result = _invoke(tmp_path, runtime)
    assert result.returncode == 0, result.stderr
    _write_binary(tmp_path / "bin", runtime, output.replace(pin.split()[-1].split(".")[1], "9"))
    result = _invoke(tmp_path, runtime)
    assert result.returncode == 1, result.stdout
    assert filename in result.stderr


def test_the_legacy_rust_toolchain_file_wins_over_the_toml(tmp_path, monkeypatch):
    """rustup: when both exist in one directory, `rust-toolchain` is used."""
    (tmp_path / "rust-toolchain").write_text("1.85.0\n")
    (tmp_path / "rust-toolchain.toml").write_text('[toolchain]\nchannel = "1.80.0"\n')
    _binary(tmp_path, monkeypatch, "rustc", "", output="rustc 1.85.0 (4d91de4e4 2025-02-17)")
    result = _invoke(tmp_path, "rustc")
    assert result.returncode == 0, result.stderr


def _module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("local_runtime_preflight", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("actual, expected, compatible", [
    ("24.1.0", "24", True),
    ("24.1.0", "24.1", True),
    ("240.1.0", "24", False),          # a prefix is a whole version part
    ("24.10.0", "24.1", False),
    ("24.1.0-rc.1", "24", False),      # a prerelease satisfies only itself
    ("24.1.0-rc.1", "24.1.0-rc.1", True),
])
def test_version_compatibility(actual, expected, compatible):
    assert _module()._compatible(actual, expected) is compatible


def test_a_shorter_pin_listed_first_is_not_a_conflict(tmp_path, monkeypatch):
    (tmp_path / ".nvmrc").write_text("24\n")
    (tmp_path / ".tool-versions").write_text("nodejs 24.1.0\n")
    _binary(tmp_path, monkeypatch, "node", "24.1.0")
    assert _invoke(tmp_path, "node").returncode == 0


@pytest.mark.parametrize("files, reason", [
    ({}, "no provable"),
    ({".tool-versions": "python 3.12.1 3.11.0\n"}, "unsupported"),
    ({"rust-toolchain.toml": '[toolchain]\nchannel = "1.85.0"\nchannel = "1.80.0"\n'},
     "unsupported"),
    ({".python-version": "3" * (600 * 1024)}, "too large"),
])
def test_unprovable_sources_withhold(tmp_path, monkeypatch, files, reason):
    runtime = "rustc" if "rust-toolchain.toml" in files else "python"
    for name, text in files.items():
        (tmp_path / name).write_text(text)
    _binary(tmp_path, monkeypatch, runtime, "3.12.1")
    result = _invoke(tmp_path, runtime)
    assert result.returncode == 1
    assert reason in result.stderr


def test_another_package_managers_pin_is_not_read(tmp_path, monkeypatch):
    (tmp_path / "package.json").write_text('{"packageManager": "yarn@4.0.0"}')
    (tmp_path / ".tool-versions").write_text("pnpm 9.0.0\n")
    _binary(tmp_path, monkeypatch, "pnpm", "9.0.0")
    assert _invoke(tmp_path, "pnpm").returncode == 0


def test_a_failing_binary_withholds_even_when_it_prints_a_version(tmp_path, monkeypatch):
    (tmp_path / ".nvmrc").write_text("24.1.0\n")
    _binary(tmp_path, monkeypatch, "node", "24.1.0")
    executable = tmp_path / "bin" / "node"
    executable.write_text(executable.read_text() + "exit 3\n")
    result = _invoke(tmp_path, "node")
    assert result.returncode == 1
    assert "could not report" in result.stderr


_STEP = "jobs:\n  test:\n    steps:\n      - uses: {uses}\n{rest}"


@pytest.mark.parametrize("uses, rest, reason", [
    ("actions/setup-node@v6", "        with:\n          node-version: true\n", "unsupported"),
    ("actions/setup-node@v6", "        with: ${{ matrix.setup }}\n", "unsupported"),
    ("actions/setup-node@v6", "        with:\n          node-version-file: .missing\n",
     "missing"),
    ("actions/setup-node@v6", "      - parallel: not-a-list\n", "could not be read"),
])
def test_unreadable_setup_steps_withhold(tmp_path, monkeypatch, uses, rest, reason):
    (tmp_path / ".nvmrc").write_text("24.1.0\n")
    (tmp_path / "ci.yml").write_text(_STEP.format(uses=uses, rest=rest))
    _binary(tmp_path, monkeypatch, "node", "24.1.0")
    result = _invoke(tmp_path, "node", "--workflow", "ci.yml")
    assert result.returncode == 1, result.stdout
    assert reason in result.stderr


def test_a_numeric_rust_toolchain_action_ref_is_a_pin(tmp_path, monkeypatch):
    (tmp_path / "rust-toolchain.toml").write_text('[toolchain]\nchannel = "1.85.0"\n')
    (tmp_path / "ci.yml").write_text(_STEP.format(uses="dtolnay/rust-toolchain@1.80.0", rest=""))
    _binary(tmp_path, monkeypatch, "rustc", "1.85.0")
    result = _invoke(tmp_path, "rustc", "--workflow", "ci.yml")
    assert result.returncode == 1
    assert "conflicting" in result.stderr
