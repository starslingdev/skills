"""OPT130 through collect, render, and the complete report verifier."""
from __future__ import annotations

import json

import pytest

from test_app_rebuild_per_test import _replay
from test_e2e_fixture_set import FIXTURE_ROOT

_CONFIG = """
import { defineConfig } from '@playwright/test';
export default defineConfig({testDir: './tests'});
"""
_SOURCE = """
import { test } from '@playwright/test';

test.beforeEach(async ({ page }) => {
  await test.step('UI login', async () => {
    await page.goto('/login');
    await page.getByLabel('Email').fill(accountEmail);
    await page.getByLabel('Password').fill(accountPassword);
    await page.getByRole('button', { name: 'Sign in' }).click();
  });
});

test('dashboard', async ({ page }) => { await page.goto('/dashboard'); });
test('settings', async ({ page }) => { await page.goto('/settings'); });
"""


def _run(tmp_path, monkeypatch, *, source=_SOURCE, config=_CONFIG, reporter=None,
         required_job="t32", additional_sources=None):
    command = "npx playwright test"
    if reporter is None:
        output = ["Running 2 tests using 2 workers", "  2 passed (24.0s)"]
    else:
        command += " --reporter=json"
        output = json.dumps(reporter, indent=2).splitlines()
    layout = {"playwright.config.ts": config, "tests/account.spec.ts": source,
              **(additional_sources or {})}
    if required_job != "t32":
        response = json.loads((FIXTURE_ROOT / "serial-chain/responses.json").read_text())
        response["required_checks"] = [required_job]
        for checks in response["checks"].values():
            for check in checks:
                check["name"] = required_job
        layout["responses.json"] = json.dumps(response)
    _, report, doc = _replay(tmp_path, monkeypatch, steps=[(command, output)], layout=layout)
    findings = [row for row in doc["findings"] if row["pattern"] == "OPT130"]
    return findings, report


def _reporter():
    return {
        "config": {"rootDir": "/checkout/tests", "projects": [{"id": "", "name": ""}],
                   "reporter": [["json"]]},
        "suites": [{
            "title": "account.spec.ts", "file": "account.spec.ts", "line": 0, "column": 0,
            "specs": [{
                "title": title, "ok": True, "file": "account.spec.ts", "line": 13 + index,
                "tests": [{
                    "projectId": "", "projectName": "", "expectedStatus": "passed",
                    "results": [{"status": "passed", "retry": 0, "duration": 12000,
                                 "workerIndex": index, "parallelIndex": index,
                                 "steps": [{"title": "UI login", "duration": 1000 + 500 * index}]}],
                }],
            } for index, title in enumerate(("dashboard", "settings"))],
        }],
        "errors": [],
        "stats": {"duration": 24000, "expected": 2, "unexpected": 0, "flaky": 0, "skipped": 0},
    }


def test_repeated_ui_login_without_timings_is_an_uncredited_observation(tmp_path, monkeypatch):
    findings, report = _run(tmp_path, monkeypatch)
    assert len(findings) == 1, "a gated Playwright per-test login should produce OPT130"
    [finding] = findings
    assert finding["runner_min_saving"] is None and finding["wall_clock_p50_s"] is None
    assert "no captured login-step timings" in finding["runner_min_unsized_reason"]
    assert "OPT130" in report
    assert "real login" in report
    assert "separate account and state" in report
    assert "out of artifacts" in report


def test_playwright_json_reports_only_the_observed_login_time(tmp_path, monkeypatch):
    findings, report = _run(tmp_path, monkeypatch, reporter=_reporter())
    assert len(findings) == 1, "a source-confirmed timed login should produce OPT130"
    [finding] = findings
    assert finding["runner_min_saving"] is None and finding["wall_clock_p50_s"] is None
    assert "1.25s" in report and "2 timed logins" in report and "uncredited" in report


@pytest.mark.parametrize("source,config", [
    (_SOURCE, _CONFIG.replace("testDir: './tests'",
                              "projects: [{use: {storageState: 'playwright/.auth/user.json'}}]")),
    (_SOURCE, _CONFIG.replace("testDir: './tests'", "testDir: './tests', use: inheritedAuth")),
    (_SOURCE.replace("beforeEach", "beforeAll"), _CONFIG),
    (_SOURCE.replace("await page.goto('/login');", "// await page.goto('/login');"), _CONFIG),
    (_SOURCE.replace("await page.getByLabel('Password').fill(accountPassword);",
                     "await page.getByLabel('Search').fill(searchText);"), _CONFIG),
])
def test_absent_per_test_login_or_existing_storage_state_stays_quiet(
        tmp_path, monkeypatch, source, config):
    findings, _ = _run(tmp_path, monkeypatch, source=source, config=config)
    assert findings == []


def test_a_native_report_for_other_tests_does_not_borrow_source(tmp_path, monkeypatch):
    reporter = _reporter()
    for spec in reporter["suites"][0]["specs"]:
        spec["file"] = "other.spec.ts"
    findings, _ = _run(tmp_path, monkeypatch, reporter=reporter)
    assert findings == []


def test_a_reporter_step_with_another_name_is_untimed(tmp_path, monkeypatch):
    reporter = _reporter()
    for spec in reporter["suites"][0]["specs"]:
        spec["tests"][0]["results"][0]["steps"][0]["title"] = "Load test data"
    findings, report = _run(tmp_path, monkeypatch, reporter=reporter)
    assert len(findings) == 1
    assert "no captured login-step timings" in findings[0]["runner_min_unsized_reason"]
    assert "timed logins at a median" not in report


def test_login_in_most_test_bodies_counts_without_a_hook(tmp_path, monkeypatch):
    callback = _SOURCE.split("test.beforeEach(", 1)[1].split("\n});", 1)[0] + "\n});"
    source = "import { test } from '@playwright/test';\n"
    source += "".join(f"test('{title}', {callback}\n" for title in ("dashboard", "settings"))
    source += "test('anonymous', async ({ page }) => { await page.goto('/'); });"
    findings, _ = _run(tmp_path, monkeypatch, source=source)
    assert len(findings) == 1 and "most tests" in findings[0]["evidence"]


def test_ui_login_on_a_job_outside_the_required_path_stays_quiet(tmp_path, monkeypatch):
    findings, _ = _run(tmp_path, monkeypatch, required_job="test")
    assert findings == []


@pytest.mark.parametrize("projects", ["[preset]", "[{name: 'chromium'}].concat(preset)"])
def test_imported_project_auth_state_is_held_back(tmp_path, monkeypatch, projects):
    config = ("import { preset } from './project';\n"
              f"export default defineConfig({{testDir: 'tests', projects: {projects}}});")
    findings, _ = _run(tmp_path, monkeypatch, config=config, additional_sources={
        "project.ts": "export const preset = {name: 'chromium', use: {storageState: '.auth/user.json'}};",
    })
    assert findings == [], "an imported project can carry storageState"


def test_literal_projects_without_saved_state_still_qualify(tmp_path, monkeypatch):
    config = _CONFIG.replace("testDir: './tests'", """testDir: './tests', projects: [
      {name: 'chromium', use: {trace: 'retain-on-failure'}},
      {name: 'firefox', use: {}},
    ]""")
    findings, _ = _run(tmp_path, monkeypatch, config=config)
    assert len(findings) == 1


@pytest.mark.parametrize("title_filter", ["grep: /smoke/", "grepInvert: /account/"])
def test_user_title_filters_hold_back_unmatched_source(tmp_path, monkeypatch, title_filter):
    config = _CONFIG.replace("testDir: './tests'", f"testDir: './tests', {title_filter}")
    findings, _ = _run(tmp_path, monkeypatch, config=config)
    assert findings == [], "the Playwright run may have excluded tests with login"


@pytest.mark.parametrize("tests_in_group", [1, 2])
def test_before_each_counts_only_tests_in_the_group_it_reaches(
        tmp_path, monkeypatch, tests_in_group):
    imports, body = _SOURCE.split("test.beforeEach", 1)
    hook, tests = ("test.beforeEach" + body).rsplit("test('settings'", 1)
    second = "test('settings'" + tests
    inside = hook + second if tests_in_group == 2 else hook
    outside = "" if tests_in_group == 2 else second
    source = imports + f"test.describe('signed-in tests', () => {{\n{inside}\n}});\n" + outside
    findings, _ = _run(tmp_path, monkeypatch, source=source)
    assert len(findings) == int(tests_in_group == 2)
