"""OPT119: a pytest fixture that rebuilds the web app for every test."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import shutil
import textwrap

import pytest

from test_e2e_fixture_set import FIXTURE_ROOT, run_fixture


def _leads(tmp_path, source, name="conftest.py"):
    from detectors.opt119_app_rebuild_per_test import fixture_leads

    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source))
    leads, _files = fixture_leads(tmp_path)
    return leads


@pytest.mark.parametrize("source,call", [
    ("""
     import pytest
     from app import create_app

     @pytest.fixture
     def client():
         return create_app()
     """, "create_app"),
    ("""
     import pytest
     from fastapi import FastAPI

     @pytest.fixture(scope="function")
     def app():
         return FastAPI()
     """, "FastAPI"),
    ("""
     from pytest import fixture
     from flask import Flask

     @fixture(autouse=True)
     def app():
         yield Flask(__name__)
     """, "Flask"),
    ("""
     import pytest_asyncio
     import starlette.applications

     @pytest_asyncio.fixture()
     async def app():
         return starlette.applications.Starlette(routes=[])
     """, "Starlette"),
    ("""
     import pytest

     @pytest.fixture
     def app(base_app, routers):
         for router in routers:
             base_app.include_router(router)
         return base_app
     """, "include_router"),
    ("""
     import pytest

     @pytest.fixture
     def app(flask_app, blueprints):
         [flask_app.register_blueprint(bp) for bp in blueprints]
         return flask_app
     """, "register_blueprint"),
])
def test_a_function_scoped_fixture_that_builds_the_app_is_a_lead(tmp_path, source, call):
    leads = _leads(tmp_path, source)
    assert [lead.call for lead in leads] == [call], (
        f"a function-scoped fixture calling {call} rebuilds the app for every test")


@pytest.mark.parametrize("source", [
    # Built once per worker: the fix, not the anti-pattern.
    """
    import pytest

    @pytest.fixture(scope="session")
    def app():
        return create_app()
    """,
    """
    import pytest

    @pytest.fixture(scope="module", autouse=True)
    def app():
        return FastAPI()
    """,
    """
    import pytest

    @pytest.fixture("session")
    def app():
        return create_app()
    """,
    # A computed scope cannot be read; never guess.
    """
    import pytest

    @pytest.fixture(scope=pick_scope)
    def app():
        return create_app()
    """,
    # Not a fixture at all.
    """
    def build():
        return create_app()
    """,
    # A per-test fixture that reuses the session app builds nothing.
    """
    import pytest

    @pytest.fixture
    def client(app):
        app.dependency_overrides.clear()
        return TestClient(app)
    """,
    # One include_router outside a loop is not a per-route rebuild.
    """
    import pytest

    @pytest.fixture
    def client(app, extra):
        app.include_router(extra)
        return app
    """,
])
def test_a_fixture_that_does_not_rebuild_per_test_is_not_a_lead(tmp_path, source):
    assert _leads(tmp_path, source) == [], "only a per-test app build is a lead"


def test_leads_are_read_from_test_modules_and_nested_conftests(tmp_path):
    source = """
    import pytest

    @pytest.fixture
    def app():
        return create_app()
    """
    _leads(tmp_path, source, "services/api/tests/test_routes.py")
    leads = _leads(tmp_path, source, "services/api/conftest.py")
    assert sorted(lead.path for lead in leads) == [
        "services/api/conftest.py", "services/api/tests/test_routes.py"]
    (tmp_path / "node_modules" / "pkg").mkdir(parents=True)
    (tmp_path / "node_modules" / "pkg" / "conftest.py").write_text(textwrap.dedent(source))
    from detectors.opt119_app_rebuild_per_test import fixture_leads
    assert len(fixture_leads(tmp_path)[0]) == 2, "vendored trees are not the audited suite"


def _durations(setup_s, call_s, count, extra=()):
    rows = []
    for index in range(count):
        rows.append(f"{setup_s:.2f}s setup    tests/test_api.py::test_{index}")
        rows.append(f"{call_s:.2f}s call     tests/test_api.py::test_{index}")
    return ["=" * 20 + " slowest durations " + "=" * 20, *rows, *extra]


@pytest.mark.parametrize("setup_s,call_s,count,passed,expected", [
    (4.0, 0.1, 6, 6, "sized"),
    # Setup longer than call, but for a minority of the executed tests.
    (4.0, 0.1, 6, 40, "unsized"),
    # Setup dominates but sums under the floor.
    (0.5, 0.1, 6, 6, "unsized"),
    # Call dominates: the run's own data contradicts the lead.
    (0.1, 4.0, 6, 6, "contradicted"),
])
def test_setup_must_dominate_call_time_across_most_tests(setup_s, call_s, count, passed, expected):
    from detectors.opt119_app_rebuild_per_test import setup_share

    body = [*_durations(setup_s, call_s, count), f"===== {passed} passed in 30.00s ====="]
    share = setup_share(body)
    assert share is not None
    assert share.verdict == expected


def test_no_durations_table_means_no_share():
    from detectors.opt119_app_rebuild_per_test import setup_share

    assert setup_share(["===== 6 passed in 3.00s ====="]) is None


_LEAD = """
import pytest
from app import create_app


@pytest.fixture
def client():
    return create_app()
"""


def _session(passed, durations=None, banner=True):
    """One pytest run's output. Quiet mode (`-q`) prints no banner and an unframed summary."""
    if banner:
        return [
            "=" * 29 + " test session starts " + "=" * 30,
            f"collected {passed} items",
            "tests/test_api.py " + "." * passed + " [100%]",
            *(durations or []),
            "=" * 30 + f" {passed} passed in 30.00s " + "=" * 30,
        ]
    return ["." * passed + " " * 10 + "[100%]", *(durations or []), f"{passed} passed in 30.00s"]


def _replay(tmp_path, monkeypatch, *, conftest=_LEAD, durations=None, passed=6,
            command="pytest -q", banner=True, steps=None, workdir=None, layout=None):
    fixture = tmp_path / "app-rebuild"
    shutil.copytree(FIXTURE_ROOT / "serial-chain", fixture)
    steps = steps or [(command, _session(passed, durations, banner))]
    declared = "\n".join(
        f"      - run: {cmd}" + (f"\n        working-directory: {workdir}" if workdir else "")
        for cmd, _ in steps)
    workflow = fixture / "workflows" / "ci.yml"
    workflow.write_text(workflow.read_text().replace("      - run: make test-32", declared))
    for rel, text in (layout or {"conftest.py": conftest,
                                 "tests/test_api.py": "def test_0(client):\n    pass\n"}).items():
        if text is not None:
            (fixture / rel).parent.mkdir(parents=True, exist_ok=True)
            (fixture / rel).write_text(text)

    response_path = fixture / "responses.json"
    data = json.loads(response_path.read_text())
    for jobs in data["jobs"].values():
        for job in jobs:
            if job["name"] != "t32":
                continue
            start = datetime.fromisoformat(job["started_at"].replace("Z", "+00:00"))
            end = (start + timedelta(seconds=510)).isoformat().replace("+00:00", "Z")
            job["completed_at"] = end
            job["steps"][0].update(name=f"Run {steps[0][0]}", completed_at=end)
            log = []
            for cmd, output in steps:
                log += [f"{job['started_at']} ##[group]Run {cmd}",
                        f"{job['started_at']} {cmd}",
                        f"{job['started_at']} ##[endgroup]",
                        *(f"{end} {line}" for line in output)]
            data["logs"][str(job["id"])] = "\n".join(log)
    response_path.write_text(json.dumps(data))
    scratch = tmp_path / "replay"
    scratch.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, scratch)
    assert [check for check in checks if not check.skipped and not check.ok] == []
    hits = [row for row in doc["findings"] if row.get("pattern") == "OPT119"]
    return hits, report, doc


def test_a_per_test_app_build_on_the_drilled_pytest_step_is_an_unsized_lead(tmp_path, monkeypatch):
    findings, report, _ = _replay(tmp_path, monkeypatch)
    assert len(findings) == 1, "a per-test app build on the drilled pytest step must produce OPT119"
    assert findings[0]["runner_min_saving"] is None
    assert findings[0]["wall_clock_p50_s"] is None
    assert "OPT119" in report
    assert "`conftest.py:7` fixture `client`" in report
    assert "no `--durations` table" in report


def test_a_durations_table_where_setup_dominates_sizes_an_uncredited_ceiling(tmp_path, monkeypatch):
    findings, report, _ = _replay(tmp_path, monkeypatch, command="pytest -q --durations=0",
                                  durations=_durations(4.0, 0.1, 6))
    assert len(findings) == 1
    assert findings[0]["runner_min_saving"] is None
    assert findings[0]["wall_clock_p50_s"] is None
    assert "6 of 6 tests" in report and "24s" in report and "uncredited" in report


def test_a_durations_table_where_call_dominates_withholds_the_lead(tmp_path, monkeypatch):
    findings, _, _ = _replay(tmp_path, monkeypatch, command="pytest -q --durations=0",
                             durations=_durations(0.1, 4.0, 6))
    assert not findings, "the run's own timings show setup is not where the time goes"


@pytest.mark.parametrize("conftest", [
    _LEAD.replace("@pytest.fixture", '@pytest.fixture(scope="session")'),
    None,
])
def test_no_per_test_app_build_means_no_finding(tmp_path, monkeypatch, conftest):
    findings, _, _ = _replay(tmp_path, monkeypatch, conftest=conftest)
    assert not findings, "a session-scoped app (or none) is already built once per worker"


def test_the_lead_renders_inside_its_own_pole_section(tmp_path, monkeypatch):
    findings, report, _ = _replay(tmp_path, monkeypatch)
    assert len(findings) == 1
    note = report.index("OPT119: Test suite rebuilds the web app")
    heading = report.rindex("\n## ", 0, note)
    section = report[heading:report.index("\n", heading + 1)]
    assert "Long pole" in section and "t32" in section, (
        f"OPT119 note sits under {section!r}, not under the t32 pole it describes")


# --- Review fixes (#582) ---------------------------------------------------------

def test_a_quiet_run_without_the_session_banner_is_still_read(tmp_path, monkeypatch):
    findings, report, _ = _replay(tmp_path, monkeypatch, banner=False)
    assert len(findings) == 1, "`pytest -q` prints no session banner; the step is still pytest"
    sized, report, _ = _replay(tmp_path / "sized", monkeypatch, command="pytest -q --durations=0",
                               banner=False, durations=_durations(4.0, 0.1, 6))
    assert len(sized) == 1 and "6 of 6 tests" in report and "24s" in report


@pytest.mark.parametrize("source", [
    # A default argument is evaluated once, when the module loads.
    """
    import pytest

    @pytest.fixture
    def app(value=create_app()):
        return value
    """,
    # A call inside the decorator runs at definition time.
    """
    import pytest

    @pytest.fixture(params=[create_app()])
    def app(request):
        return request.param
    """,
    # A nested function is deferred; the fixture body itself builds nothing.
    """
    import pytest

    @pytest.fixture
    def factory():
        def build():
            return create_app()
        return build
    """,
])
def test_a_build_outside_the_fixture_body_is_not_a_per_test_lead(tmp_path, source):
    assert _leads(tmp_path, source) == [], "only work the fixture body runs per test is a lead"


def test_separate_pytest_runs_in_one_step_are_not_mixed():
    from detectors.opt119_app_rebuild_per_test import setup_share

    first = [*_durations(4.0, 0.1, 6), "===== 100 passed in 40.00s ====="]
    second = ["===== 1 passed in 0.50s ====="]
    share = setup_share(first + second)
    assert share is not None
    assert share.verdict != "sized", "six dominated tests out of 100 is not most of the run"


def test_a_contradicted_step_does_not_hide_a_later_step(tmp_path, monkeypatch):
    findings, _, _ = _replay(tmp_path, monkeypatch, steps=[
        ("pytest -q --durations=0 tests/unit", _session(6, _durations(0.1, 4.0, 6))),
        ("pytest -q tests/integration", _session(6)),
    ])
    assert len(findings) == 1, "call-heavy unit timings say nothing about a later pytest step"


_SESSION_APP = _LEAD.replace("@pytest.fixture", '@pytest.fixture(scope="session")')
_TEST = "def test_0(client):\n    pass\n"


def test_a_fixture_in_another_service_is_not_blamed(tmp_path, monkeypatch):
    layout = {"services/a/conftest.py": _LEAD, "services/a/tests/test_api.py": _TEST,
              "services/b/conftest.py": _SESSION_APP, "services/b/tests/test_api.py": _TEST}
    unsized, _, _ = _replay(tmp_path, monkeypatch, layout=layout, workdir="services/b")
    assert not unsized, "services/b builds its app once; services/a's fixture is not its lead"
    sized, _, _ = _replay(tmp_path / "sized", monkeypatch, layout=layout, workdir="services/b",
                          command="pytest -q --durations=0", durations=_durations(4.0, 0.1, 6))
    assert not sized, "a setup ceiling in services/b must not be pinned on services/a"
    own, report, _ = _replay(tmp_path / "own", monkeypatch, layout=layout, workdir="services/a")
    assert len(own) == 1 and "services/a/conftest.py" in report


def test_a_test_source_too_deep_to_parse_is_skipped_not_fatal(tmp_path):
    """CPython raises MemoryError (or RecursionError), not SyntaxError, on a source
    nested past its parser stack; one such file must not abort the whole audit."""
    deep = tmp_path / "tests" / "test_generated.py"
    deep.parent.mkdir(parents=True)
    deep.write_text("x = " + "-" * 50_000 + "1\n")
    leads = _leads(tmp_path, _LEAD)
    assert [lead.fixture for lead in leads] == ["client"]


def test_a_truncated_call_heavy_table_does_not_contradict_the_lead():
    """`--durations=N` lists only the N slowest rows; a few slow calls on top of a
    long suite say nothing about the per-test setup the table cut off."""
    from detectors.opt119_app_rebuild_per_test import setup_share

    rows = [f"5.00s call     tests/test_slow.py::test_{index}" for index in range(10)]
    body = ["=" * 20 + " slowest 10 durations " + "=" * 20, *rows,
            "===== 500 passed in 300.00s ====="]
    share = setup_share(body)
    assert share is not None
    assert share.verdict == "unsized"
