"""OPT13 repeated and cold read-only builds: near-miss shapes and sizing."""

from datetime import datetime, timedelta, timezone

import yaml

import collect_runs  # noqa: F401  (registers the collector module the detector imports)
from detectors import CollectedRuns
from detectors.opt13_repeated_builds import detect

T0 = datetime(2026, 11, 2, 9, 0, tzinfo=timezone.utc)
_TURBO_ALL_CACHED = "Cached:    3 cached, 3 total\n"
_TURBO_MISSES = "Cached:    0 cached, 3 total\n"


def _iso(offset: float) -> str:
    return (T0 + timedelta(seconds=offset)).isoformat().replace("+00:00", "Z")


def _job(name, run_id, start, build_s, end, label, *, job_id):
    return {
        "id": job_id, "name": name, "conclusion": "success", "status": "completed",
        "started_at": _iso(start), "completed_at": _iso(end),
        "html_url": f"https://example.invalid/job/{job_id}",
        "_run_id": str(run_id), "_run_head_sha": f"sha{run_id}", "_run_event": "pull_request",
        "_run_created_at": _iso(start),
        "_run_pr_number": 7,
        "steps": [{"name": label, "number": 1, "status": "completed", "conclusion": "success",
                   "started_at": _iso(start), "completed_at": _iso(start + build_s)}],
    }


def _graph(doc):
    nodes = {}
    for key, job in doc["jobs"].items():
        needs = job.get("needs") or []
        nodes[key] = {"name": job.get("name") or key,
                      "needs": [needs] if isinstance(needs, str) else list(needs),
                      "matrix": bool((job.get("strategy") or {}).get("matrix"))}
    return nodes


# Every fixture workflow last changed well before its sampled runs.
_CURRENT_ERA = ("2026-01-01T00:00:00Z", None)


def _detect(workflows, runs, logs=None, volumes=None, eras=None):
    withheld = []
    log_map = logs or {}
    context = CollectedRuns(
        root=None, workflows=workflows, runs={}, jobs=runs,
        volumes=volumes or {wf: 100 for wf in workflows}, poles=(), pole_logs=(),
        graph={wf: _graph(doc) for wf, doc in workflows.items()},
        job_log=lambda job: log_map.get(job["id"]),
        withhold=lambda wf, patterns, reason: withheld.append((wf, tuple(patterns), reason)),
        config_eras=eras if eras is not None else {wf: _CURRENT_ERA for wf in workflows},
    )
    return list(detect(context)), withheld


def _log(command, counts):
    return f"##[group]Run {command}\n{command}\n##[endgroup]\n{counts}"


_REPEAT = """
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: pnpm turbo build
  e2e:
    runs-on: ubuntu-latest
    needs: build
{env}    steps:
      - run: pnpm turbo build
      - run: pnpm playwright test
"""


def _repeat_runs(e2e_end=200, other_end=None):
    label = "Run pnpm turbo build"
    rows = []
    for run_id in (1, 2):
        base = run_id * 10_000
        run = [_job("build", run_id, base, 60, base + 70, label, job_id=run_id * 10 + 1),
               _job("e2e", run_id, base + 80, 40, base + e2e_end, label, job_id=run_id * 10 + 2)]
        if other_end is not None:
            run.append(_job("lint", run_id, base, 5, base + other_end, "Run pnpm lint",
                            job_id=run_id * 10 + 3))
        rows.append(run)
    return rows


def test_repeat_with_a_build_affecting_env_is_withheld_without_cache_proof():
    """An e2e job that rebuilds with its own API URL is a different bundle."""
    doc = yaml.safe_load(_REPEAT.format(
        env="    env:\n      VITE_API_URL: http://localhost:4000\n"))
    logs = {12: _log("pnpm turbo build", _TURBO_MISSES),
            22: _log("pnpm turbo build", _TURBO_MISSES)}
    findings, withheld = _detect({"ci.yml": doc}, {"ci.yml": _repeat_runs()}, logs)
    assert findings == []
    assert [(wf, reason) for wf, _p, reason in withheld] == [
        ("ci.yml", "the repeated build sets different environment variables than its "
                   "dependency's build and its log does not show every task cached")]


def test_repeat_with_a_different_env_fires_when_every_task_restored_from_cache():
    doc = yaml.safe_load(_REPEAT.format(
        env="    env:\n      VITE_API_URL: http://localhost:4000\n"))
    logs = {12: _log("pnpm turbo build", _TURBO_ALL_CACHED),
            22: _log("pnpm turbo build", _TURBO_ALL_CACHED)}
    findings, withheld = _detect({"ci.yml": doc}, {"ci.yml": _repeat_runs()}, logs)
    assert [f["opt13_workflow_build"]["cache_state"] for f in findings] == ["cache-restore only"]
    assert withheld == []


def test_repeat_off_the_gating_path_claims_no_wall_clock():
    doc = yaml.safe_load(_REPEAT.format(env=""))
    findings, _ = _detect({"ci.yml": doc}, {"ci.yml": _repeat_runs(e2e_end=200, other_end=900)})
    [finding] = findings
    assert finding["opt13_wall_clock_ceiling_s"] is None
    assert "no wall-clock saving is claimed" in finding["evidence"]


def test_repeat_on_the_gating_path_states_its_wall_clock_ceiling():
    doc = yaml.safe_load(_REPEAT.format(env=""))
    findings, _ = _detect({"ci.yml": doc}, {"ci.yml": _repeat_runs(e2e_end=200, other_end=100)})
    [finding] = findings
    assert finding["opt13_wall_clock_ceiling_s"] == 40
    assert "finished last in all 2 sampled runs" in finding["evidence"]


def test_matrix_repeat_counts_every_leg_in_the_runner_minute_ceiling():
    doc = yaml.safe_load("""
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: pnpm turbo build
  unit:
    runs-on: ubuntu-latest
    needs: build
    strategy:
      matrix:
        shard: [1, 2, 3, 4]
    steps:
      - run: pnpm turbo build
      - run: pnpm vitest run --shard ${{ matrix.shard }}/4
""")
    label = "Run pnpm turbo build"
    runs = []
    for run_id in (1, 2):
        base = run_id * 10_000
        run = [_job("build", run_id, base, 60, base + 70, label, job_id=run_id * 10)]
        run += [_job(f"unit ({shard})", run_id, base + 80, 30, base + 300, label,
                     job_id=run_id * 10 + shard) for shard in (1, 2, 3, 4)]
        runs.append(run)
    findings, _ = _detect({"ci.yml": doc}, {"ci.yml": runs}, volumes={"ci.yml": 100})
    [finding] = findings
    fact = finding["opt13_workflow_build"]
    assert fact["sampled_steps"] == 8
    assert fact["sampled_run_step_seconds"] == [120.0, 120.0]
    # Four 30-second legs in each of 100 monthly runs: 200 runner-minutes.
    assert finding["opt13_runner_min_ceiling"] == 200
    assert "at most 200 min/mo" in finding["evidence"]


_WRITER = """
{on}jobs:
  prep:
    runs-on: ubuntu-latest
    env:
      TURBO_CACHE: remote:rw
    steps:
      - run: pnpm turbo build
"""
_READER = """
{on}jobs:
  bundle:
    runs-on: ubuntu-latest
    env:
      TURBO_CACHE: remote:r
{extra}    steps:
      - run: pnpm turbo build
      - run: pnpm test:bundle
"""


def _sibling(on="on: pull_request\n", extra=""):
    workflows = {"a.yml": yaml.safe_load(_WRITER.format(on=on)),
                 "b.yml": yaml.safe_load(_READER.format(on=on, extra=extra))}
    label = "Run pnpm turbo build"
    runs = {"a.yml": [[_job("prep", 1, 0, 100, 110, label, job_id=1)]],
            "b.yml": [[_job("bundle", 1, 5, 50, 70, label, job_id=2)]]}
    logs = {2: _log("pnpm turbo build", _TURBO_MISSES)}
    return _detect(workflows, runs, logs)


def test_cold_reader_claims_runner_time_only():
    findings, _ = _sibling()
    [finding] = findings
    assert finding["opt13_workflow_build"]["kind"] == "cold_read_only_sibling"
    assert finding["opt13_wall_clock_ceiling_s"] is None
    assert "no wall-clock saving is claimed" in finding["evidence"]


def test_cold_reader_is_withheld_when_triggers_cannot_be_read():
    findings, withheld = _sibling(on="")
    assert findings == []
    assert ("b.yml", ("OPT13",), "the workflow trigger declarations could not be read") in withheld


def test_cold_reader_with_a_different_build_env_is_withheld():
    """A reader that hashes different env vars misses for that reason alone."""
    findings, withheld = _sibling(extra="      NODE_ENV: test\n")
    assert findings == []
    assert any("different environment variables" in reason for _wf, _p, reason in withheld)


def test_tsc_type_check_is_not_a_build():
    from detectors.opt13_repeated_builds import _command
    assert _command("tsc --noEmit") is None
    assert _command("tsc -b --noEmit") is None
    assert _command("pnpm exec tsc -b")[0] == ("tsc", "-b")


def _verifier():
    import importlib.util
    import sys
    from pathlib import Path
    path = Path(__file__).with_name("verify_report.py")
    spec = importlib.util.spec_from_file_location("ci_speedup_verify_report_opt13", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_verifier_rejects_off_path_ceilings_and_one_leg_sizing(tmp_path):
    import copy
    import json

    doc = yaml.safe_load(_REPEAT.format(env=""))
    findings, _ = _detect({"ci.yml": doc}, {"ci.yml": _repeat_runs(other_end=900)})
    [finding] = findings
    finding["id"] = "f1"
    base = {"findings": [finding], "workflow_job_graph": {"ci.yml": _graph(doc)}}
    verify = _verifier().check_opt13_build_in_script_provenance

    def outcome(mutate):
        data = copy.deepcopy(base)
        mutate(data["findings"][0])
        path = tmp_path / "findings.json"
        path.write_text(json.dumps(data))
        return verify(path)

    assert outcome(lambda f: None).ok, outcome(lambda f: None).detail
    off_path = outcome(lambda f: f.update(opt13_wall_clock_ceiling_s=40.0))
    assert not off_path.ok and "off the gating path" in off_path.detail
    one_leg = outcome(lambda f: f.update(opt13_runner_min_ceiling=round(40 * 100 / 60.0, 1)
                                         / 2))
    assert not one_leg.ok and "runner-minute ceiling" in one_leg.detail
    lost_run = outcome(lambda f: f["opt13_workflow_build"].update(
        sampled_run_step_seconds=[40.0]))
    assert not lost_run.ok and "per-run build totals" in lost_run.detail


def test_a_different_package_or_a_conditional_rebuild_stays_quiet():
    other_package = yaml.safe_load("""
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: npm run build
        working-directory: packages/app
  e2e:
    runs-on: ubuntu-latest
    needs: build
    steps:
      - run: npm run build
        working-directory: packages/docs
""")
    conditional = yaml.safe_load("""
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: npm run build
  e2e:
    runs-on: ubuntu-latest
    needs: build
    steps:
      - run: npm run build
        if: github.event_name == 'push'
""")
    for doc in (other_package, conditional):
        label = "Run npm run build"
        runs = [[_job("build", 1, 0, 60, 70, label, job_id=1),
                 _job("e2e", 1, 80, 40, 200, label, job_id=2)]]
        findings, _ = _detect({"ci.yml": doc}, {"ci.yml": runs})
        assert findings == []


_PLATFORM = """
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-node@v4
        with:
          node-version: 22
      - run: npm run build
  e2e:
    runs-on: {runner}
    needs: build
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-node@v4
        with:
          node-version: {node}
      - uses: actions/cache@v4
        with:
          path: ~/.cache
      - run: npm run build
"""


def _platform_findings(runner, node):
    doc = yaml.safe_load(_PLATFORM.format(runner=runner, node=node))
    label = "Run npm run build"
    runs = [[_job("build", 1, 0, 60, 70, label, job_id=1),
             _job("e2e", 1, 80, 40, 200, label, job_id=2)]]
    return _detect({"ci.yml": doc}, {"ci.yml": runs})


def test_a_rebuild_on_another_platform_or_toolchain_is_withheld():
    """A Windows or other-Node rebuild produces different output; reuse would drop it."""
    same, _ = _platform_findings("ubuntu-latest", 22)
    assert len(same) == 1  # an unrelated extra action does not change the build
    for runner, node in (("windows-latest", 22), ("ubuntu-latest", 20),
                         ("${{ matrix.os }}", 22)):
        findings, withheld = _platform_findings(runner, node)
        assert findings == [], (runner, node)
        assert any("runner, container, checkout or setup" in reason
                   for _wf, _p, reason in withheld), (runner, node)


def test_a_reader_on_another_cache_team_is_withheld():
    """A different Turbo team or API server is a different cache; waiting cannot warm it."""
    findings, withheld = _sibling(extra="      TURBO_TEAM: other-team\n")
    assert findings == []
    assert any("different environment variables" in reason for _wf, _p, reason in withheld)


def test_env_difference_needs_cache_proof_from_every_counted_execution():
    """One warm run must not admit a cold run whose output may differ."""
    doc = yaml.safe_load(_REPEAT.format(
        env="    env:\n      VITE_API_URL: http://localhost:4000\n"))
    label = "Run pnpm turbo build"
    runs = []
    for run_id, seconds in ((1, 40), (2, 50)):
        base = run_id * 10_000
        runs.append([_job("build", run_id, base, 60, base + 70, label, job_id=run_id * 10 + 1),
                     _job("e2e", run_id, base + 80, seconds, base + 200, label,
                          job_id=run_id * 10 + 2)])
    logs = {12: _log("pnpm turbo build", _TURBO_ALL_CACHED),
            22: _log("pnpm turbo build", _TURBO_MISSES)}
    findings, _ = _detect({"ci.yml": doc}, {"ci.yml": runs}, logs)
    [finding] = findings
    fact = finding["opt13_workflow_build"]
    assert fact["sampled_steps"] == 1
    assert fact["sampled_step_seconds"] == [40.0]
    assert fact["cache_state"] == "cache-restore only"


def test_cache_proof_downloads_at_most_the_cap_and_counts_only_checked_runs():
    """A sharded job with a different env must not fetch a log per execution."""
    from detectors.opt13_repeated_builds import _OPT13_CACHE_PROOF_LOG_CAP as cap

    shards = cap + 4
    doc = yaml.safe_load(f"""
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: pnpm turbo build
  unit:
    runs-on: ubuntu-latest
    needs: build
    env:
      VITE_API_URL: http://localhost:4000
    strategy:
      matrix:
        shard: {list(range(1, shards + 1))}
    steps:
      - run: pnpm turbo build
      - run: pnpm vitest run
""")
    label = "Run pnpm turbo build"
    run = [_job("build", "1", 0, 60, 70, label, job_id=1)]
    run += [_job(f"unit ({shard})", "1", 80, 30, 300, label, job_id=100 + shard)
            for shard in range(1, shards + 1)]
    downloads = []

    def job_log(job):
        downloads.append(job["id"])
        return _log("pnpm turbo build", _TURBO_ALL_CACHED)

    context = CollectedRuns(
        root=None, workflows={"ci.yml": doc}, runs={}, jobs={"ci.yml": [run]},
        volumes={"ci.yml": 100}, poles=(), pole_logs=(),
        graph={"ci.yml": _graph(doc)}, job_log=job_log, withhold=lambda *a: None,
        config_eras={"ci.yml": _CURRENT_ERA})
    [finding] = list(detect(context))
    fact = finding["opt13_workflow_build"]
    assert len(downloads) <= cap
    assert len(set(downloads)) == len(downloads)
    assert fact["sampled_steps"] == cap
    assert fact["cache_proof_unchecked"] == shards - cap
    assert f"{shards - cap} further executions" in finding["evidence"]



def test_runs_from_an_older_workflow_config_are_not_counted():
    """The current YAML says nothing about what a pre-change run executed."""
    doc = yaml.safe_load(_REPEAT.format(env=""))
    runs = {"ci.yml": _repeat_runs()}
    # The workflow changed after every sampled run, so all of them are pre-change.
    later = {"ci.yml": (_iso(10 ** 6), None)}
    findings, withheld = _detect({"ci.yml": doc}, runs, eras=later)
    assert findings == []
    assert ("ci.yml", ("OPT13",), "no sampled build ran on the current workflow configuration"
            ) in withheld
    # Content eras win over timestamps: a run whose head SHA carries the current
    # file counts even when it predates the timestamp boundary.
    by_content = {"ci.yml": (_iso(10 ** 6), {"sha1": "post", "sha2": "post"})}
    findings, _ = _detect({"ci.yml": doc}, runs, eras=by_content)
    assert len(findings) == 1


def test_an_unknown_config_boundary_withholds_the_check():
    doc = yaml.safe_load(_REPEAT.format(env=""))
    findings, withheld = _detect({"ci.yml": doc}, {"ci.yml": _repeat_runs()},
                                 eras={"ci.yml": (None, None)})
    assert findings == []
    assert any("current workflow configuration" in reason for _wf, _p, reason in withheld)
