"""The eval `gh` shim: replayed-repo reads come from the corpus, nothing writes.

Offline: `os.execv` is recorded instead of run, so no real `gh` is ever called.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_SCRIPTS = _REPO / "skills" / "ci-speedup" / "scripts"
sys.path.insert(0, str(_REPO / "maintainers" / "scripts"))
sys.path.insert(0, str(_SCRIPTS))
import collect_runs  # noqa: E402
import eval_gh_shim as shim  # noqa: E402

_META = {"default_branch": "trunk", "private": False, "visibility": "public"}


@pytest.fixture
def gh(tmp_path, monkeypatch):
    """Run the shim with a corpus dir; returns (run, execv calls, fixtures dir)."""
    calls = []
    monkeypatch.setenv("EVAL_GH_SHIM_REPO", "synthetic/repo")
    monkeypatch.setenv("EVAL_GH_REAL", "/nonexistent/gh")
    monkeypatch.setenv("CI_SPEEDUP_GH_FIXTURES", str(tmp_path))
    monkeypatch.setenv("EVAL_GH_SCRIPTS", str(_SCRIPTS))
    monkeypatch.setattr(shim.os, "execv", lambda *a: calls.append(a))
    return (lambda *argv: shim.main(list(argv))), calls, tmp_path


def _write(root: Path, endpoint: str, doc) -> None:
    (root / collect_runs._fixture_name(endpoint, "json")).write_text(json.dumps(doc))


@pytest.mark.parametrize("argv", [
    ["api", "-X", "POST", "repos/synthetic/repo/issues"],
    ["api", "--method=PATCH", "repos/{owner}/{repo}"],
    ["api", "repos/synthetic/repo/dispatches", "-f", "ref=main"],
    ["api", "repos/synthetic/repo", "--input", "body.json"],
    ["api", "graphql", "-f", "query=x"],
    ["pr", "create", "-R", "synthetic/repo"],
    ["run", "rerun", "1"],
    # Writes that do not name the replayed owner never reach GitHub either.
    ["api", "-X", "POST", "repos/other/x"],
    ["api", "repos/other/x", "-F", "a=1"],
    ["api", "--input", "b.json", "repos/other/x"],
])
def test_writes_and_unknown_commands_fail_closed(gh, argv):
    run, calls, _ = gh
    assert run(*argv) == 1
    assert calls == []


@pytest.mark.parametrize("argv", [
    ["auth", "status"], ["auth", "token"], ["--version"], ["api", "repos/other/x"]])
def test_read_only_calls_delegate_to_real_gh(gh, argv):
    run, calls, _ = gh
    run(*argv)
    assert calls == [("/nonexistent/gh", ["/nonexistent/gh", *argv])]


@pytest.mark.parametrize("endpoint", ["repos/{owner}/{repo}", "/repos/synthetic/repo"])
def test_api_read_serves_fixture(gh, capsys, endpoint):
    run, calls, root = gh
    _write(root, "repos/synthetic/repo", _META)
    assert run("api", endpoint) == 0
    assert json.loads(capsys.readouterr().out) == _META
    assert calls == []


def test_api_read_without_fixture_is_404(gh):
    run, calls, _ = gh
    assert run("api", "repos/synthetic/repo/actions/runs") == 1
    assert calls == []


def test_repo_view_maps_fixture_fields(gh, capsys):
    run, calls, root = gh
    _write(root, "repos/synthetic/repo", _META)
    assert run("repo", "view", "--json", "nameWithOwner,defaultBranchRef") == 0
    assert json.loads(capsys.readouterr().out) == {
        "nameWithOwner": "synthetic/repo", "defaultBranchRef": {"name": "trunk"}}


def test_repo_view_without_fixture_is_404(gh):
    run, calls, _ = gh
    assert run("repo", "view", "--json", "nameWithOwner") == 1
    assert calls == []


def test_repo_view_of_other_repo_is_404_without_delegating(gh):
    run, calls, _ = gh
    assert run("repo", "view", "other/x") == 1
    assert calls == []


# Signed out (#644): a fixture can ask for a `gh` that is installed but not
# signed in, so the eval measures what the skill does without run history.

@pytest.fixture
def signed_out(tmp_path, monkeypatch):
    calls = []
    monkeypatch.delenv("EVAL_GH_SHIM_REPO", raising=False)
    monkeypatch.setenv("EVAL_GH_SIGNED_OUT", "1")
    monkeypatch.setenv("EVAL_GH_REAL", "/nonexistent/gh")
    monkeypatch.setattr(shim.os, "execv", lambda *a: calls.append(a))
    return (lambda *argv: shim.main(list(argv))), calls


def test_signed_out_auth_status_fails_and_names_the_login_step(signed_out, capsys):
    run, calls = signed_out
    assert run("auth", "status") == 1
    assert "gh auth login" in capsys.readouterr().err
    assert calls == []


@pytest.mark.parametrize("argv", [
    ["api", "repos/other/x"], ["repo", "view", "--json", "nameWithOwner"],
    ["auth", "token"], ["run", "list"], ["api", "graphql", "-f", "query=x"]])
def test_signed_out_every_other_command_needs_login_and_never_delegates(signed_out, capsys, argv):
    run, calls = signed_out
    assert run(*argv) == 4  # the real gh's "authentication required" exit code
    assert "gh auth login" in capsys.readouterr().err
    assert calls == []


def test_signed_out_still_reports_a_version(signed_out, capsys):
    run, calls = signed_out
    assert run("--version") == 0
    assert capsys.readouterr().out.startswith("gh version")
    assert calls == []
