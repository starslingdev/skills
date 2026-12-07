"""OPT118's computed-style coverage: jsdom selector matching in the TESTS phase.

Testing Library role queries, `toBeVisible` and positioning code call
`getComputedStyle`, and jsdom answers each call by matching stylesheet rules
(`matchesDontThrow` / `nwsapi`). That cost lands in Vitest's `tests` phase, not
its `environment` phase, so the environment-phase finding never sees it.

Two paths, each with a firing fixture and a quiet fixture per withhold condition:

* profiled: a `.cpuprofile` of a jsdom test process in the checkout attributes a
  large share of its sampled CPU to computed-style selector matching; the share
  sizes an uncredited ceiling;
* lead: no usable profile, but the tests phase dominates, the suite calls
  `*ByRole` heavily with Testing Library installed, and a setup file imports a
  global stylesheet; the finding is an unsized lead that starts with profiling.
"""

from __future__ import annotations

import json

import pytest

from test_dom_environment import _replay

_CONFIG = "'jsdom', setupFiles: ['./src/setup.ts']"
_ROLE_TEST = "\n".join(
    ["import { render, screen } from '@testing-library/react';", "test('form', () => {"]
    + ["  screen.getByRole('button', { name: 'Save' });"] * 150
    + ["});", ""])


def _profile(style_s: float, other_s: float, *, jsdom: bool = True) -> str:
    """A minimal Chrome DevTools `.cpuprofile` with 10 ms samples."""
    window = ("file:///w/node_modules/jsdom/lib/jsdom/browser/Window.js" if jsdom
              else "file:///w/node_modules/happy-dom/lib/window/Window.js")
    nodes = [
        {"id": 1, "callFrame": {"functionName": "(root)", "url": ""}, "children": [2]},
        {"id": 2, "callFrame": {"functionName": "runTest",
                                "url": "file:///w/node_modules/@vitest/runner/dist/index.js"},
         "children": [3, 5]},
        {"id": 3, "callFrame": {"functionName": "getComputedStyle", "url": window},
         "children": [4] if jsdom else []},
        {"id": 5, "callFrame": {"functionName": "render",
                                "url": "file:///w/node_modules/react-dom/cjs/react-dom.js"}},
    ]
    if jsdom:
        nodes.append({"id": 4, "callFrame": {
            "functionName": "match", "url": "file:///w/node_modules/nwsapi/src/nwsapi.js"}})
    style = int(style_s * 100)
    other = int(other_s * 100)
    inner = 4 if jsdom else 3
    samples = [3] * (style // 2) + [inner] * (style - style // 2) + [5] * other + [2]
    return json.dumps({"nodes": nodes, "startTime": 0, "endTime": len(samples) * 10_000,
                       "samples": samples, "timeDeltas": [10_000] * len(samples)})


def _setup(fixture, *, profile=None, role_test=True, stylesheet=True, testing_library=True,
           profile_name="CPU.20261207.vitest.cpuprofile"):
    src = fixture / "src"
    src.mkdir(exist_ok=True)
    (src / "setup.ts").write_text(
        ("import '../styles/global.css';\n" if stylesheet else "")
        + "import '@testing-library/jest-dom/vitest';\n")
    if role_test:
        (src / "widget.test.ts").write_text(_ROLE_TEST)
    deps = {"vitest": "3.2.4", "jsdom": "26.1.0"}
    if testing_library:
        deps["@testing-library/react"] = "16.3.0"
    (fixture / "package.json").write_text(json.dumps({"devDependencies": deps}))
    if profile is not None:
        (fixture / "profiles").mkdir(exist_ok=True)
        (fixture / "profiles" / profile_name).write_text(profile)


def _run(tmp_path, monkeypatch, *, config=_CONFIG, tests_s=120, env_s=10, runner="vitest",
         **setup):
    return _replay(tmp_path, monkeypatch, runner=runner, config=config, tests_s=tests_s,
                   env_s=env_s, prepare=lambda fixture: _setup(fixture, **setup))


# ---- profiled path ---------------------------------------------------------------

def test_a_profile_dominated_by_selector_matching_sizes_a_ceiling(tmp_path, monkeypatch):
    findings, report, _ = _run(tmp_path, monkeypatch, profile=_profile(30, 30),
                               role_test=False, stylesheet=False)
    assert len(findings) == 1, "a jsdom profile with half its CPU in computed style must fire"
    finding = findings[0]
    assert finding["severity"] == "MEDIUM"
    assert finding["runner_min_saving"] is None and finding["wall_clock_p50_s"] is None
    evidence = finding["evidence"]
    assert "CPU.20261207.vitest.cpuprofile" in evidence
    assert "getComputedStyle" in evidence and "50%" in evidence
    assert "uncredited" in evidence
    assert "profile" in finding["runner_min_unsized_reason"]
    assert "CPU.20261207.vitest.cpuprofile" in report


@pytest.mark.parametrize("profile", [
    _profile(3, 57),           # 5% share: below the share floor
    _profile(4, 2),            # 67% share but 4 s: below the profiled-seconds floor
])
def test_a_profile_with_a_small_computed_style_share_overrides_the_lead(tmp_path, monkeypatch,
                                                                         profile):
    findings, _, _ = _run(tmp_path, monkeypatch, profile=profile)
    assert not findings, "a measured small share contradicts the lead; nothing is reported"


@pytest.mark.parametrize("profile", [
    _profile(30, 30, jsdom=False),   # not a jsdom process
    "{not json",                     # unreadable
    json.dumps({"nodes": []}),       # no samples
])
def test_a_profile_that_is_not_a_readable_jsdom_profile_is_ignored(tmp_path, monkeypatch, profile):
    findings, _, _ = _run(tmp_path, monkeypatch, profile=profile, role_test=False)
    assert not findings, "an unusable profile never sizes a finding"


def test_an_ignored_profile_falls_back_to_the_lead(tmp_path, monkeypatch):
    findings, _, _ = _run(tmp_path, monkeypatch, profile="{not json")
    assert len(findings) == 1 and "unsized lead" in findings[0]["evidence"]


def test_a_profiled_jest_step_replaces_the_plain_jest_observation(tmp_path, monkeypatch):
    findings, report, _ = _run(tmp_path, monkeypatch, runner="jest", config="'jsdom'",
                               profile=_profile(30, 30), role_test=False)
    assert len(findings) == 1, "one OPT118 finding per step"
    assert "getComputedStyle" in findings[0]["evidence"]
    assert "Jest does not report test-environment phase time" not in findings[0]["evidence"]


def test_a_jest_step_without_a_profile_stays_the_plain_observation(tmp_path, monkeypatch):
    findings, _, _ = _run(tmp_path, monkeypatch, runner="jest", config="'jsdom'")
    assert len(findings) == 1
    assert "getComputedStyle" not in findings[0]["evidence"]


# ---- unsized lead ----------------------------------------------------------------

def test_role_queries_and_a_global_stylesheet_in_setup_raise_an_unsized_lead(tmp_path, monkeypatch):
    findings, report, _ = _run(tmp_path, monkeypatch)
    assert len(findings) == 1, "tests-dominated jsdom run + heavy ByRole + global CSS in setup"
    finding = findings[0]
    assert finding["severity"] == "LOW"
    assert finding["runner_min_saving"] is None and finding["wall_clock_p50_s"] is None
    evidence = finding["evidence"]
    assert "unsized lead" in evidence and "150" in evidence
    assert "src/setup.ts" in evidence and "global.css" in evidence
    assert "--cpu-prof" in evidence
    assert "no CPU profile" in finding["runner_min_unsized_reason"]
    assert "OPT118" in report


@pytest.mark.parametrize("variant", [
    {"tests_s": 25},                                   # tests phase below the floor
    {"tests_s": 40, "env_s": 39},                      # tests not half of the summed phases
    {"role_test": False},                              # no ByRole queries
    {"stylesheet": False},                             # setup imports no stylesheet
    {"testing_library": False},                        # Testing Library not installed
    {"config": "'happy-dom', setupFiles: ['./src/setup.ts']"},  # not jsdom
    {"config": "'jsdom', setupFiles: process.env.SETUP"},       # computed setupFiles
    {"config": "'jsdom'"},                             # no setup files at all
])
def test_the_lead_stays_quiet_without_every_condition(tmp_path, monkeypatch, variant):
    findings, _, _ = _run(tmp_path, monkeypatch, **variant)
    assert not findings, f"{variant} must not raise the computed-style lead"


def test_a_jsdom_environment_dominated_run_keeps_the_environment_finding(tmp_path, monkeypatch):
    findings, _, _ = _run(tmp_path, monkeypatch, tests_s=9, env_s=28)
    assert len(findings) == 1
    assert "jsdom environment work" in findings[0]["evidence"]
