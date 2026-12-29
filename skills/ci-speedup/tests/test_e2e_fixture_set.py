"""Small whole-pipeline fixtures for report-level interaction coverage."""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs

import pytest


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import blocking_path as bp  # noqa: E402
import collect_runs as cr  # noqa: E402
import scan  # noqa: E402
import summary  # noqa: E402


HERE = Path(__file__).resolve().parent
FIXTURE_ROOT = HERE / "fixtures" / "e2e"
CATALOG = HERE.parent / "references" / "patterns"

_VR_SPEC = importlib.util.spec_from_file_location(
    "e2e_fixture_verify_report", HERE / "verify_report.py")
vr = importlib.util.module_from_spec(_VR_SPEC)
assert _VR_SPEC.loader is not None
sys.modules[_VR_SPEC.name] = vr
_VR_SPEC.loader.exec_module(vr)


class FixtureClient:
    """Small recorded-response client; unknown optional reads stay unavailable."""

    gave_up = False

    def __init__(self, recorded: dict) -> None:
        self.recorded = recorded
        self.queries = 0
        self.errors = 0
        self.job_reads: dict[str, int] = {}
        self.log_reads: dict[str, int] = {}
        self.check_reads = 0
        self._prefetched_json: dict[tuple[str, bool], list[object]] = {}

    def available(self) -> bool:
        return not self.gave_up

    def _bump(self, *, error: bool = False) -> None:
        if error:
            self.errors += 1

    def prefetch_json(self, endpoints, *, allow_missing: bool = False) -> None:
        for endpoint in dict.fromkeys(endpoints):
            key = (endpoint, bool(allow_missing))
            self._prefetched_json.setdefault(key, []).append(
                self._json(endpoint, allow_missing=allow_missing))

    def drain_prefetch(self) -> int:
        leftover = sum(len(rows) for rows in self._prefetched_json.values())
        self._prefetched_json.clear()
        return leftover

    def json(self, endpoint: str, allow_missing: bool = False):
        key = (endpoint, bool(allow_missing))
        parked = self._prefetched_json.get(key)
        if parked:
            return parked.pop(0)
        return self._json(endpoint, allow_missing=allow_missing)

    def _json(self, endpoint: str, allow_missing: bool = False):
        self.queries += 1
        expire_after = self.recorded.get("expire_after")
        if isinstance(expire_after, int) and self.queries > expire_after:
            self.errors += 1
            self.gave_up = True
            return None
        repo = self.recorded["repo"]
        if endpoint == f"repos/{repo}":
            return {"default_branch": self.recorded.get("default_branch", "main")}
        if endpoint == f"repos/{repo}/actions/cache/usage":
            value = self.recorded.get("cache_usage_bytes")
            return ({"active_caches_size_in_bytes": value}
                    if isinstance(value, int) else None)
        match = re.match(
            rf"repos/{re.escape(repo)}/actions/caches\?(.*)", endpoint)
        if match:
            query = parse_qs(match.group(1), keep_blank_values=True)
            wanted = (query.get("key") or [""])[0]
            rows = [row for row in self.recorded.get("action_caches", [])
                    if str(row.get("key") or "") == wanted]
            return {"actions_caches": rows, "total_count": len(rows)}
        match = re.match(
            rf"repos/{re.escape(repo)}/pulls/(\d+)/files\?", endpoint)
        if match:
            rows = self.recorded.get("changed_files", {}).get(match.group(1))
            return ([{"filename": name} for name in rows]
                    if isinstance(rows, list) else None)
        if endpoint.startswith(f"repos/{repo}/actions/workflows?"):
            return {"workflows": [
                {"id": row["id"], "path": row["path"],
                 "name": row.get("name", Path(row["path"]).stem)}
                for row in self.recorded["workflows"]
            ]}
        match = re.match(
            rf"repos/{re.escape(repo)}/actions/workflows/(\d+)/runs\?(.*)", endpoint)
        if match:
            workflow = next(
                row for row in self.recorded["workflows"]
                if row["id"] == int(match.group(1)))
            query = parse_qs(match.group(2), keep_blank_values=True)
            pages = workflow.get("run_pages")
            page = int((query.get("page") or ["1"])[0])
            if (not query.get("status")
                    and page in set(workflow.get("failed_all_status_pages") or [])):
                self._bump(error=True)
                return None
            if isinstance(pages, list):
                runs = list(pages[page - 1]) if 0 < page <= len(pages) else []
            else:
                runs = list(workflow.get("runs", []))
            for key, field in (("event", "event"), ("branch", "head_branch")):
                if query.get(key):
                    runs = [
                        row for row in runs
                        if str(row.get(field) or "") == query[key][0]
                    ]
            if query.get("status"):
                wanted = query["status"][0]
                runs = [
                    row for row in runs
                    if wanted in {str(row.get("status") or ""),
                                  str(row.get("conclusion") or "")}
                ]
            if query.get("created"):
                created = query["created"][0]
                if created.startswith(">="):
                    runs = [row for row in runs
                            if str(row.get("created_at") or "") >= created[2:]]
                elif created.startswith("<="):
                    runs = [row for row in runs
                            if str(row.get("created_at") or "") <= created[2:]]
            if query.get("per_page") == ["1"]:
                return {"total_count": len(runs)}
            return {"workflow_runs": runs}
        match = re.match(
            rf"repos/{re.escape(repo)}/actions/runs/(\d+)/jobs", endpoint)
        if match:
            run_id = match.group(1)
            self.job_reads[run_id] = self.job_reads.get(run_id, 0) + 1
            if run_id in set(self.recorded.get("failed_job_ids") or []):
                self._bump(error=True)
                return None
            return {"jobs": self.recorded.get("jobs", {}).get(run_id, [])}
        match = re.match(
            rf"repos/{re.escape(repo)}/commits/([^/]+)/check-runs", endpoint)
        if match:
            self.check_reads += 1
            return {"check_runs": self.recorded.get("checks", {}).get(
                match.group(1), [])}
        if endpoint == f"repos/{repo}/rulesets?includes_parents=true":
            return []
        if endpoint == (
                f"repos/{repo}/branches/{self.recorded.get('default_branch', 'main')}"
                "/protection/required_status_checks"):
            return {"contexts": self.recorded.get("required_checks", ["gate"])}
        if "/commits?path=" in endpoint:
            query = parse_qs(endpoint.split("?", 1)[1])
            path = (query.get("path") or [""])[0]
            by_workflow = self.recorded.get("commits_by_workflow") or {}
            return by_workflow.get(path, self.recorded.get("commits_by_path", []))
        match = re.match(
            rf"repos/{re.escape(repo)}/contents/(.+)\?ref=(.+)", endpoint)
        if match:
            return self.recorded.get("workflow_blobs", {}).get(match.group(2))
        return None

    def text(self, endpoint: str, allow_missing: bool = False):
        self.queries += 1
        match = re.search(r"/actions/jobs/(\d+)/logs$", endpoint)
        if match:
            job_id = match.group(1)
            self.log_reads[job_id] = self.log_reads.get(job_id, 0) + 1
            return self.recorded.get("logs", {}).get(job_id, "")
        return ""


def run_fixture(path: Path, monkeypatch, tmp_path: Path, *,
                max_runs: int = 20) -> tuple[dict, str, list]:
    recorded = json.loads((path / "responses.json").read_text(encoding="utf-8"))
    repo_root = tmp_path / f"{path.name}-repo"
    repo_root.mkdir()
    for entry in path.iterdir():
        if entry.name in {"analyses.json", "expected.json", "responses.json", "workflows"}:
            continue
        if entry.is_dir():
            shutil.copytree(entry, repo_root / entry.name)
        else:
            shutil.copy2(entry, repo_root / entry.name)
    workflow_root = repo_root / ".github/workflows"
    workflow_root.mkdir(parents=True)
    for workflow in (path / "workflows").glob("*.yml"):
        shutil.copy2(workflow, workflow_root / workflow.name)
    client = FixtureClient(recorded)
    monkeypatch.setattr(cr, "GhClient", lambda *args, **kwargs: client)
    monkeypatch.setattr(cr, "_root_is_clone_of", lambda *args, **kwargs: True)
    monkeypatch.setattr(cr, "_workflows_are_dirty", lambda *args, **kwargs: False)
    monkeypatch.setattr(cr, "_root_branch_skew", lambda *args, **kwargs: None)
    scanned = scan.scan(
        repo_root, CATALOG, default_branch=recorded.get("default_branch", "main"))
    scanned["skill_commit_sha"] = "installed:unversioned"
    doc = cr.collect(
        scanned, recorded["repo"], max_runs=max_runs,
        shallow_runs=recorded.get("shallow_runs", 20),
        with_logs=True, data_dir=tmp_path / f"{path.name}-data",
        created_before=recorded["captured_at"], root=repo_root,
        min_sample_days=recorded.get("min_sample_days"))
    logs: dict[str, str] = {}
    steps: dict[str, dict] = {}
    mags: dict[str, dict] = {}
    log_runs: dict[str, str] = {}
    bundle = doc.get("data_bundle") or {}
    entries = bundle.get("logs") or []
    logs_dir = Path(bundle.get("logs_dir") or tmp_path)
    for key, entry in zip(summary._render_keys(entries), entries):
        if "=" in key:
            continue
        if entry.get("file"):
            logs[key] = (logs_dir / entry["file"]).read_text()
        if entry.get("steps_file"):
            steps[key] = json.loads((logs_dir / entry["steps_file"]).read_text())
        if entry.get("mag_file"):
            mags[key] = json.loads((logs_dir / entry["mag_file"]).read_text())
        if entry.get("html_url"):
            log_runs[key] = entry["html_url"]
    analyses_path = path / "analyses.json"
    analyses = (json.loads(analyses_path.read_text(encoding="utf-8"))
                if analyses_path.exists() else None)
    report = bp.render(
        doc, logs, steps=steps, mags=mags, log_runs=log_runs,
        captured_at=recorded["captured_at"], analyses=analyses)
    out = tmp_path / path.name
    out.mkdir()
    findings_path = out / "findings.json"
    report_path = out / "report.md"
    findings_path.write_text(json.dumps(doc), encoding="utf-8")
    report_path.write_text(report, encoding="utf-8")
    assert bp._LAST_CLAIMS is not None
    report_path.with_name(report_path.name + ".claims.json").write_text(
        json.dumps(bp._LAST_CLAIMS.to_json()), encoding="utf-8")
    checks = vr.run_checks(report, report_path, findings_path, skill_repo=None)
    doc["_fixture_job_reads"] = dict(client.job_reads)
    doc["_fixture_log_reads"] = dict(client.log_reads)
    doc["_fixture_check_reads"] = client.check_reads
    return doc, report, checks


def fixture_facts(doc: dict, checks: list) -> dict:
    cp = doc.get("pr_critical_path") or {}
    clock = cp.get("commit_wall_clock") or {}
    complete_clock_facts = [
        row for row in clock.get("facts") or []
        if row.get("partial") is not True
        and isinstance(row.get("wall_s"), (int, float))
    ]
    clock_p50 = clock.get("p50_s")
    representative = (
        min(complete_clock_facts,
            key=lambda row: abs(float(row["wall_s"]) - float(clock_p50)))
        if complete_clock_facts and isinstance(clock_p50, (int, float)) else {})
    lane = doc.get("default_branch_push_lane") or {}
    graph = doc.get("workflow_job_graph") or {}
    bundle = doc.get("data_bundle") or {}
    logs_dir = Path(bundle.get("logs_dir") or ".")
    leaves = []
    for entry in bundle.get("logs") or []:
        if not entry.get("file"):
            continue
        leaf = bp._parse_log(
            (logs_dir / entry["file"]).read_text(),
            doc.get("test_runner_isolation"),
        )
        if leaf and leaf.get("fix_key"):
            leaves.append(str(leaf["fix_key"]))
    leaves.sort()
    credited = [
        {"pattern": row.get("pattern"),
         "wall_clock_s": row.get("wall_clock_p50_s"),
         "runner_min": row.get("runner_min_saving")}
        for row in doc.get("findings", [])
        if ((isinstance(row.get("wall_clock_p50_s"), (int, float))
             and row.get("wall_clock_p50_s") > 0)
            or (isinstance(row.get("runner_min_saving"), (int, float))
                and row.get("runner_min_saving") > 0))
    ]
    return {
        "headline": {
            "check": cp.get("critical_path_check"),
            "seconds": cp.get("critical_path_s"),
        },
        "gate_kind": cp.get("gate_kind"),
        "provenance": cp.get("provenance"),
        "commit_wall_clock": {
            "p50_s": clock.get("p50_s"), "p90_s": clock.get("p90_s"),
            "queue_p50_s": clock.get("queue_p50_s"),
            "queue_p90_s": clock.get("queue_p90_s"),
            "work_p50_s": clock.get("work_p50_s"),
            "work_p90_s": clock.get("work_p90_s"),
        },
        "representative_jobs": {
            "slowest": (representative.get("slowest_job") or {}).get("name"),
            "next": (representative.get("next_longest_job") or {}).get("name"),
        },
        "detected_patterns": sorted({
            str(row.get("pattern")) for row in doc.get("findings", [])
            if row.get("pattern")
        }),
        "config_eras": [
            {key: row.get(key) for key in (
                "workflow_file", "kept_era", "rule", "pre_count", "post_count")}
            for row in cp.get("config_eras") or []
        ],
        "minority_tails": sorted(
            row.get("name") for row in cp.get("checks") or []
            if row.get("minority_tail")),
        "workflow_shapes": {
            "matrix_jobs": sorted(
                f"{workflow}:{name}" for workflow, jobs in graph.items()
                for name, spec in jobs.items() if spec.get("matrix")),
            "reusable_jobs": sorted(
                f"{workflow}:{name}" for workflow, jobs in graph.items()
                for name, spec in jobs.items() if spec.get("reusable")),
        },
        "credited_findings": credited,
        "lane": {
            "sampled_pushes": lane.get("sampled_push_count"),
            "job_fetches": lane.get("job_fetch_count"),
            "p50_s": lane.get("p50_s"),
        },
        "leaves": leaves,
        "verifier": {
            "fail": sorted(check.name for check in checks if not check.skipped and not check.ok),
            "skip": sorted(check.name for check in checks if check.skipped),
        },
    }


def test_opt14_credit_is_capped_by_measured_completed_compute_through_collect(
        monkeypatch, tmp_path):
    fixture = tmp_path / "opt14-compute-cap"
    shutil.copytree(FIXTURE_ROOT / "serial-chain", fixture)

    workflow_path = fixture / "workflows" / "ci.yml"
    workflow_path.write_text(
        workflow_path.read_text(encoding="utf-8")
        + """
  evals:
    name: Quality checks
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: npm ci
  ci-speedup-evals:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: npm ci
""",
        encoding="utf-8",
    )

    responses_path = fixture / "responses.json"
    recorded = json.loads(responses_path.read_text(encoding="utf-8"))
    template_run = recorded["workflows"][0]["runs"][0]
    template_jobs = recorded["jobs"][str(template_run["id"])]
    template_checks = recorded["checks"][template_run["head_sha"]]
    runs = []
    jobs = {}
    checks = {}
    start = datetime(2026, 1, 31, 10, 0, tzinfo=timezone.utc)
    for index in range(573):
        stamp = start - timedelta(hours=index)
        started = stamp.strftime("%Y-%m-%dT%H:%M:%SZ")
        sha = f"sha-{index:04d}"
        run = dict(template_run)
        run.update(
            id=30_000 + index,
            head_sha=sha,
            created_at=started,
            run_started_at=started,
            updated_at=(stamp + timedelta(minutes=12)).strftime(
                "%Y-%m-%dT%H:%M:%SZ"),
        )
        runs.append(run)
        run_jobs = []
        for offset, source in enumerate(template_jobs):
            job = dict(source)
            job.update(id=40_000 + index * 10 + offset)
            run_jobs.append(job)
        if index % 20 < 7:
            run_jobs.append({
                "id": 50_000 + index,
                "name": "Quality checks",
                "status": "completed",
                "conclusion": "success",
                "labels": ["self-hosted", "linux"],
                "started_at": started,
                "completed_at": (stamp + timedelta(seconds=21)).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"),
                "steps": [],
            })
        jobs[str(run["id"])] = run_jobs
        checks[sha] = [dict(row) for row in template_checks]

    recorded["workflows"][0]["runs"] = runs
    recorded["jobs"] = jobs
    recorded["checks"] = checks
    responses_path.write_text(json.dumps(recorded), encoding="utf-8")

    run_root = tmp_path / "run-opt14-compute-cap"
    run_root.mkdir()
    doc, _report, full_checks = run_fixture(
        fixture, monkeypatch, run_root, max_runs=20)

    finding = next(
        row for row in doc["findings"] if row.get("pattern") == "OPT14")
    assert finding["affected_jobs"] == ["ci-speedup-evals", "evals"]
    assert finding["workflow_runs_30d"] == 573
    assert finding["runner_min_saving"] == 200.6
    assert finding["runner_min_basis"] == "measured_spine_clamped"
    assert "cannot save more minutes than the jobs consume" in finding["size_note"]
    assert [check for check in full_checks if not check.skipped and not check.ok] == []


def test_opt13_finds_build_hidden_in_quality_script_but_not_quality_only(
        monkeypatch, tmp_path):
    """Measured package-script internals, not the wrapper name, decide OPT13."""
    positive = tmp_path / "opt13-build-in-script"
    shutil.copytree(FIXTURE_ROOT / "serial-chain", positive)
    (positive / "src").mkdir()
    (positive / "src" / "index.ts").write_text(
        "export const answer = 42;\n", encoding="utf-8")
    workflow_path = positive / "workflows" / "ci.yml"
    workflow_path.write_text(
        workflow_path.read_text(encoding="utf-8") + """
  build-artifacts:
    runs-on: ubuntu-latest
    steps:
      - run: vite build
""", encoding="utf-8")
    responses_path = positive / "responses.json"
    recorded = json.loads(responses_path.read_text(encoding="utf-8"))
    for page in recorded["jobs"].values():
        for row in page:
            if str(row.get("name")) == "t32":
                row["steps"][0]["name"] = "test runtime TypeScript snapshots"
    recorded["logs"]["1103"] = """\
2026-01-28T00:00:00.0000000Z ##[group]Run pnpm test
2026-01-28T00:00:00.0000000Z ##[endgroup]
2026-01-28T00:00:01.0000000Z > project@test
2026-01-28T00:00:02.0000000Z > vite build
2026-01-28T00:02:02.0000000Z ✓ built in 120.00s
2026-01-28T00:02:03.0000000Z > vitest run
2026-01-28T00:12:00.0000000Z Tests 48 passed
"""
    responses_path.write_text(json.dumps(recorded), encoding="utf-8")

    positive_root = tmp_path / "run-opt13-positive"
    positive_root.mkdir()
    doc, report, checks = run_fixture(
        positive, monkeypatch, positive_root, max_runs=20)
    finding = next(row for row in doc["findings"]
                   if row.get("pattern") == "OPT13")
    assert finding["wall_clock_p50_s"] is None
    assert finding["runner_min_saving"] is None
    assert finding["opt13_wall_clock_ceiling_s"] == 120.0
    assert finding["opt13_runner_min_ceiling"] > 0
    assert "runtime-only" in finding["fix_strategy"]
    assert "not sized" in finding["size_note"]
    # Signed convention (#388): "+N runner-minutes" reads as an added cost, so
    # the ceiling is worded as a bound on a saving, never as a signed figure.
    ceiling = finding["opt13_runner_min_ceiling"]
    assert (f"runner-minute saving: at most {ceiling:.1f}/month (measured build ceiling)"
            in finding["size_note"])
    assert "+" not in finding["size_note"]
    assert finding["opt13_validation_build"]["job"] == "build-artifacts"
    assert finding["opt13_source_guard"]["safe"] is True
    assert finding["opt13_source_guard"]["source_files_checked"] == 1
    assert ("A separate `build-artifacts` job retains the full validation build, "
            "and 1 source file(s) passed the compiled-output backstop" in report)
    assert [check for check in checks if not check.skipped and not check.ok] == []

    findings_path = positive_root / positive.name / "findings.json"
    tampered = json.loads(findings_path.read_text(encoding="utf-8"))
    next(entry for entry in tampered["data_bundle"]["logs"]
         if entry.get("opt13_build_in_script")).pop("opt13_build_in_script")
    tampered_path = positive_root / "tampered-opt13.json"
    tampered_path.write_text(json.dumps(tampered), encoding="utf-8")
    assert not vr.check_opt13_build_in_script_provenance(tampered_path).ok

    negative = tmp_path / "opt13-quality-only"
    shutil.copytree(FIXTURE_ROOT / "serial-chain", negative)
    negative_responses = negative / "responses.json"
    recorded = json.loads(negative_responses.read_text(encoding="utf-8"))
    recorded["logs"]["1103"] = """\
2026-01-28T00:00:00.0000000Z ##[group]Run pnpm test
2026-01-28T00:00:00.0000000Z ##[endgroup]
2026-01-28T00:00:01.0000000Z > project@test
2026-01-28T00:00:02.0000000Z > vitest run
2026-01-28T00:12:00.0000000Z Tests 48 passed
"""
    negative_responses.write_text(json.dumps(recorded), encoding="utf-8")

    negative_root = tmp_path / "run-opt13-negative"
    negative_root.mkdir()
    negative_doc, _negative_report, negative_checks = run_fixture(
        negative, monkeypatch, negative_root, max_runs=20)
    assert not [row for row in negative_doc["findings"]
                if row.get("pattern") == "OPT13"]
    assert [check for check in negative_checks
            if not check.skipped and not check.ok] == []


def test_positional_splitter_runs_through_collection_and_full_verifier(
        monkeypatch, tmp_path):
    positive = tmp_path / "positional-splitter"
    shutil.copytree(FIXTURE_ROOT / "serial-chain", positive)
    scripts = positive / "scripts"
    scripts.mkdir()
    (scripts / "test-shard.py").write_text('''\
def select_tests(listing, shard, count):
    names = sorted(set(listing.splitlines()))
    return names[shard::count]
''', encoding="utf-8")
    run_root = tmp_path / "run-positional-splitter"
    run_root.mkdir()
    doc, _report, checks = run_fixture(positive, monkeypatch, run_root, max_runs=20)
    findings = [row for row in doc["findings"]
                if row.get("pattern") == "OPT25"
                and row.get("positional_splitter_static")]
    assert findings, "expected sorted positional splitter guidance"
    finding = findings[0]
    assert finding.get("wall_clock_p50_s") is None, finding
    assert finding.get("runner_min_saving") is None, finding
    assert "stable hash" in finding.get("fix_strategy", ""), finding
    assert "fewer shard timeouts and reruns" in finding.get("runner_min_unsized_reason", ""), finding
    assert "neutral" not in finding.get("size_note", ""), finding
    failures = [check for check in checks if not check.skipped and not check.ok]
    assert failures == [], [(check.name, check.detail) for check in failures]
    # The rendered card must carry the recipe and a literally true cost line:
    # no "no bill saving", no off-critical-path / cloud-bill-cut claim.
    start = _report.index("<summary><strong>OPT25 - Shard Imbalance</strong>")
    card = _report[start:_report.index("</details>", start)]
    summary_line = card.splitlines()[0]
    assert "runner-minute saving: unsized (" in summary_line, summary_line
    assert "no bill saving" not in card, card
    assert "off the merge-gating critical path" not in card, card
    assert "cloud-bill cut" not in card, card
    assert "Fix recipe (safest first): Place unlisted tests by a stable hash" in card, card
    assert "exactly one shard" in card, card

    negative = tmp_path / "stable-hash-splitter"
    shutil.copytree(positive, negative)
    (negative / "scripts" / "test-shard.py").write_text('''\
import hashlib
def select_tests(listing, shard, count):
    names = sorted(set(listing.splitlines()))
    return [name for name in names
            if int(hashlib.sha256(name.encode()).hexdigest(), 16) % count == shard]
''', encoding="utf-8")
    negative_root = tmp_path / "run-stable-hash-splitter"
    negative_root.mkdir()
    negative_doc, _negative_report, negative_checks = run_fixture(
        negative, monkeypatch, negative_root, max_runs=20)
    assert not [row for row in negative_doc["findings"]
                if row.get("pattern") == "OPT25"
                and row.get("positional_splitter_static")]
    assert [check for check in negative_checks
            if not check.skipped and not check.ok] == []


def test_mutable_shard_timing_record_runs_through_collection_and_full_verifier(
        monkeypatch, tmp_path):
    positive = tmp_path / "mutable-shard-timings"
    shutil.copytree(FIXTURE_ROOT / "serial-chain", positive)
    workflow = positive / "workflows" / "ci.yml"
    workflow.write_text(workflow.read_text(encoding="utf-8").replace(
        """  test:
    needs: lint
    runs-on: ubuntu-latest
    steps:
      - run: make test
""",
        """  test:
    needs: lint
    runs-on: ubuntu-latest
    strategy:
      matrix:
        shard: [1, 2]
    steps:
      - run: curl -fsSL https://example.test/main/test-timings.json -o test-timings.json
      - run: make test SHARD=${{ matrix.shard }}
""", 1), encoding="utf-8")
    run_root = tmp_path / "run-mutable-shard-timings"
    run_root.mkdir()
    doc, report, checks = run_fixture(positive, monkeypatch, run_root, max_runs=20)
    findings = [row for row in doc["findings"]
                if row.get("mutable_shard_timings_static")]
    assert findings, "expected the timing pin warning"
    assert findings[0].get("runner_min_saving") is None, findings[0]
    assert findings[0].get("wall_clock_p50_s") is None, findings[0]
    failures = [check for check in checks if not check.skipped and not check.ok]
    assert failures == [], [(check.name, check.detail) for check in failures]
    assert "pin one timing record" in report


def test_test_local_binary_builds_run_through_collection_and_full_verifier(
        monkeypatch, tmp_path):
    positive = tmp_path / "test-local-binary-builds"
    shutil.copytree(FIXTURE_ROOT / "serial-chain", positive)
    source = positive / "internal" / "cli"
    source.mkdir(parents=True)
    source_text = r'''package cli
import ("os/exec"; "path/filepath"; "testing")
func TestConfigContract(t *testing.T) {
    out := filepath.Join(t.TempDir(), "tool")
    _ = exec.Command("go", "build", "-o", out, "./cmd/tool").Run()
}
func TestHelpContract(t *testing.T) {
    out := filepath.Join(t.TempDir(), "tool")
    _ = exec.Command("go", "build", "-o", out, "./cmd/tool").Run()
}
'''
    (source / "contract_test.go").write_text(source_text, encoding="utf-8")
    run_root = tmp_path / "run-test-local-builds"
    run_root.mkdir()
    doc, _report, checks = run_fixture(positive, monkeypatch, run_root, max_runs=20)
    findings = [row for row in doc["findings"]
                if row.get("pattern") == "OPT16"
                and row.get("source_test_build_repeat")]
    assert findings, "expected repeated test-local binary build guidance"
    finding = findings[0]
    assert finding.get("runner_min_saving") is None, finding
    assert finding.get("wall_clock_p50_s") is None, finding
    assert "runner-minute saving: unsized" in finding.get("size_note", ""), finding
    assert "once per test process" in finding.get("fix_strategy", ""), finding
    assert [check for check in checks if not check.skipped and not check.ok] == []

    negative = tmp_path / "shared-test-binary-build"
    shutil.copytree(positive, negative)
    (negative / "internal" / "cli" / "contract_test.go").write_text(r'''package cli
import ("os/exec"; "path/filepath"; "sync"; "testing")
var once sync.Once
func sharedBinary(t *testing.T) string {
    out := filepath.Join(t.TempDir(), "tool")
    once.Do(func() { _ = exec.Command("go", "build", "-o", out, "./cmd/tool").Run() })
    return out
}
func TestConfigContract(t *testing.T) { _ = sharedBinary(t) }
func TestHelpContract(t *testing.T) { _ = sharedBinary(t) }
''', encoding="utf-8")
    negative_root = tmp_path / "run-shared-test-build"
    negative_root.mkdir()
    negative_doc, _negative_report, negative_checks = run_fixture(
        negative, monkeypatch, negative_root, max_runs=20)
    assert not [row for row in negative_doc["findings"]
                if row.get("pattern") == "OPT16"
                and row.get("source_test_build_repeat")]
    assert [check for check in negative_checks
            if not check.skipped and not check.ok] == []


def test_runtime_typescript_loader_is_sized_from_profiled_long_pole_only(
        monkeypatch, tmp_path):
    """Runtime transpilation needs a measured loader share, not a command guess."""
    positive = tmp_path / "runtime-ts-loader"
    shutil.copytree(FIXTURE_ROOT / "serial-chain", positive)
    responses_path = positive / "responses.json"
    recorded = json.loads(responses_path.read_text(encoding="utf-8"))
    recorded["logs"]["1103"] = """\
2026-01-28T00:00:00.0000000Z ##[group]Run node --import tsx scripts/generate.ts --cpu-prof
2026-01-28T00:02:17.6000000Z CI_SPEEDUP_RUNTIME_TS_PROFILE_V1 loader=jiti self_ms=136600 profile=CPU.20260128.cpuprofile sha256=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
2026-01-28T00:02:18.0000000Z Prompt snapshots are current (7 files)
"""
    responses_path.write_text(json.dumps(recorded), encoding="utf-8")

    positive_root = tmp_path / "run-runtime-ts-loader"
    positive_root.mkdir()
    doc, report, checks = run_fixture(
        positive, monkeypatch, positive_root, max_runs=20)

    findings = [row for row in doc["findings"] if row.get("pattern") == "OPT106"]
    assert findings, "expected measured runtime TypeScript loader finding"
    finding = findings[0]
    assert finding["runtime_loader_profile_s"] == 136.6
    assert 0 < finding["wall_clock_p50_s"] <= 136.6
    assert finding["runner_min_saving"] > 0
    assert "Precompile" in finding["fix_strategy"]
    assert "fallback" in finding["fix_strategy"]
    assert "runner-minute saving" in finding["size_note"]
    assert "runtime TypeScript loader" in report
    assert [check for check in checks if not check.skipped and not check.ok] == []

    findings_path = positive_root / positive.name / "findings.json"
    tampered = json.loads(findings_path.read_text(encoding="utf-8"))
    next(entry for entry in tampered["data_bundle"]["logs"]
         if entry.get("runtime_ts_loader"))["runtime_ts_loader"]["profile_s"] = 1.0
    tampered_path = positive_root / "tampered-runtime-loader.json"
    tampered_path.write_text(json.dumps(tampered), encoding="utf-8")
    assert not vr.check_opt106_runtime_loader_provenance(tampered_path).ok

    negative = tmp_path / "fast-runtime-typescript-tool"
    shutil.copytree(FIXTURE_ROOT / "serial-chain", negative)
    negative_responses = negative / "responses.json"
    recorded = json.loads(negative_responses.read_text(encoding="utf-8"))
    for page in recorded["jobs"].values():
        for row in page:
            if str(row.get("name")) == "t32":
                row["steps"][0]["name"] = "test runtime TypeScript snapshots"
    recorded["logs"]["1103"] = """\
2026-01-28T00:00:00.0000000Z ##[group]Run pnpm prompt:snapshots:check
2026-01-28T00:00:01.0000000Z > node --import tsx scripts/generate.ts --cpu-prof
2026-01-28T00:00:03.0000000Z jiti self time: 2.0s
2026-01-28T00:00:04.0000000Z Prompt snapshots are current (7 files)
"""
    negative_responses.write_text(json.dumps(recorded), encoding="utf-8")

    negative_root = tmp_path / "run-fast-runtime-typescript-tool"
    negative_root.mkdir()
    negative_doc, negative_report, negative_checks = run_fixture(
        negative, monkeypatch, negative_root, max_runs=20)
    assert not [row for row in negative_doc["findings"]
                if row.get("pattern") == "OPT106"]
    assert "runtime TypeScript loader" not in negative_report
    assert [check for check in negative_checks
            if not check.skipped and not check.ok] == []


def test_oversized_go_fixture_runs_through_collection_and_full_verifier(
        monkeypatch, tmp_path):
    positive = tmp_path / "oversized-go-fixture"
    shutil.copytree(FIXTURE_ROOT / "serial-chain", positive)
    source = positive / "runtime" / "archive_test.go"
    source.parent.mkdir()
    source.write_text('''package runtime
import ("archive/zip"; "io"; "os"; "testing")
func fixture(t *testing.T) string {
    path, err := os.Executable()
    if err != nil { t.Fatal(err) }
    return path
}
func TestArchive(t *testing.T) {
    input, _ := os.Open(fixture(t))
    writer := zip.NewWriter(io.Discard)
    entry, _ := writer.Create("controller")
    _, _ = io.Copy(entry, input)
}
''', encoding="utf-8")
    run_root = tmp_path / "run-oversized-go-fixture"
    run_root.mkdir()
    doc, report, checks = run_fixture(positive, monkeypatch, run_root, max_runs=20)
    findings = [row for row in doc["findings"] if row.get("pattern") == "OPT113"]
    assert findings, "expected oversized executable fixture guidance"
    finding = findings[0]
    assert finding.get("wall_clock_p50_s") is None, finding
    assert finding.get("runner_min_saving") is None, finding
    assert "runner-minute saving: unsized" in finding.get("size_note", ""), finding
    assert "small shared byte fixture" in finding.get("fix_strategy", "").lower()
    assert "OPT113" in report
    # The saving is real but unsized: the group heading names it as an unsized
    # runner-minute saving with its reason, never "no bill saving".
    heading = next(line for line in report.splitlines()
                   if "<summary>" in line and "OPT113" in line)
    assert "runner-minute saving: unsized (" in heading, heading
    assert "no bill saving" not in heading, heading
    failures = [check for check in checks if not check.skipped and not check.ok]
    assert failures == [], [(check.name, check.detail) for check in failures]

    negative = tmp_path / "small-go-fixture"
    shutil.copytree(positive, negative)
    (negative / "runtime" / "archive_test.go").write_text('''package runtime
import ("archive/zip"; "io"; "testing")
func TestArchive(t *testing.T) {
    writer := zip.NewWriter(io.Discard)
    entry, _ := writer.Create("controller")
    _, _ = entry.Write([]byte("small fixture"))
}
''', encoding="utf-8")
    negative_root = tmp_path / "run-small-go-fixture"
    negative_root.mkdir()
    negative_doc, _negative_report, negative_checks = run_fixture(
        negative, monkeypatch, negative_root, max_runs=20)
    assert not [row for row in negative_doc["findings"]
                if row.get("pattern") == "OPT113"]
    assert [check for check in negative_checks
            if not check.skipped and not check.ok] == []


def _runtime_loader_fixture(tmp_path: Path, name: str, run: str,
                            scripts: dict[str, str]) -> Path:
    fixture = tmp_path / name
    shutil.copytree(FIXTURE_ROOT / "serial-chain", fixture)
    wf = fixture / "workflows" / "ci.yml"
    text = wf.read_text(encoding="utf-8")
    assert "      - run: make test-32\n" in text
    wf.write_text(text.replace("      - run: make test-32\n",
                               f"      - name: Test\n        run: {run}\n"),
                  encoding="utf-8")
    (fixture / "package.json").write_text(
        json.dumps({"name": "fixture", "scripts": scripts}), encoding="utf-8")
    responses_path = fixture / "responses.json"
    recorded = json.loads(responses_path.read_text(encoding="utf-8"))
    for page in recorded["jobs"].values():
        for row in page:
            if str(row.get("name")) == "t32":
                row["steps"][0]["name"] = "Test"
    recorded["logs"]["1103"] = (
        "2026-01-28T00:00:00.0000000Z ##[group]Run " + run + "\n"
        "2026-01-28T00:06:39.0000000Z # pass 412\n")
    responses_path.write_text(json.dumps(recorded), encoding="utf-8")
    return fixture


def test_runtime_typescript_loader_without_profile_fires_unsized(
        monkeypatch, tmp_path):
    """Issue #397's default: a long-pole `pnpm test` resolving to `tsx --test`."""
    fixture = _runtime_loader_fixture(
        tmp_path, "runtime-loader-unprofiled", "pnpm test",
        {"test": "tsx --test src/*.test.ts"})
    root = tmp_path / "run-runtime-loader-unprofiled"
    root.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, root, max_runs=20)
    findings = [f for f in doc["findings"] if f.get("pattern") == "OPT106"]
    assert len(findings) == 1, [f.get("pattern") for f in doc["findings"]]
    finding = findings[0]
    assert finding["wall_clock_p50_s"] is None
    assert finding["runner_min_saving"] is None
    assert finding["runtime_loader"] == "tsx"
    assert finding["runtime_loader_command"].startswith("tsx --test")
    p50 = finding["runtime_loader_step_p50_s"]
    reason = (f"loader share not measured; the step's measured p50 of "
              f"{p50:.1f}s is an upper bound")
    assert f"runner-minute saving: unsized ({reason})" in finding["size_note"]
    assert f"wall-clock saving: unsized ({reason})" in finding["size_note"]
    assert finding["fix_strategy"].startswith("Measure first")
    assert "--cpu-prof" in finding["fix_strategy"]
    assert "fails if any exercised path falls back" in finding["fix_strategy"]
    assert "Runtime TypeScript Transpilation" in report
    assert [(c.name, c.detail) for c in checks if not c.skipped and not c.ok] == []

    findings_path = root / fixture.name / "findings.json"
    for field, value in (("runner_min_saving", 5.0), ("wall_clock_p50_s", 60.0),
                         ("runtime_loader_step_p50_s", 10.0),
                         ("fix_strategy", "Precompile the surfaces.")):
        tampered = json.loads(findings_path.read_text(encoding="utf-8"))
        next(f for f in tampered["findings"]
             if f.get("pattern") == "OPT106")[field] = value
        tampered_path = root / f"tampered-{field}.json"
        tampered_path.write_text(json.dumps(tampered), encoding="utf-8")
        assert not vr.check_opt106_runtime_loader_provenance(tampered_path).ok, field

    precompiled = _runtime_loader_fixture(
        tmp_path, "runtime-loader-precompiled", "pnpm test",
        {"test": "node --test dist/*.test.js"})
    root = tmp_path / "run-runtime-loader-precompiled"
    root.mkdir()
    doc, _report, checks = run_fixture(precompiled, monkeypatch, root, max_runs=20)
    assert not [f for f in doc["findings"] if f.get("pattern") == "OPT106"]
    assert [c for c in checks if not c.skipped and not c.ok] == []


def _loader_pole(run: str, *, p50: float = 300.0, job_p50: float = 400.0,
                 env: dict | None = None, wf_env: dict | None = None):
    step = {"name": "Test", "run": run}
    if env is not None:
        step["env"] = env
    doc = {"jobs": {"unit": {"runs-on": "ubuntu-latest", "steps": [step]}}}
    if wf_env is not None:
        doc["env"] = wf_env
    pole = {"workflow_file": ".github/workflows/ci.yml", "job": "unit",
            "job_p50_s": job_p50,
            "steps": [{"step": "Test", "category": "test", "p50_s": p50}]}
    return [pole], {".github/workflows/ci.yml": doc}


@pytest.mark.parametrize("run,scripts,env,wf_env,expected", [
    ("pnpm test", {"test": "tsx --test src/*.test.ts"}, None, None, "tsx"),
    ("npx tsx scripts/gen.ts", {}, None, None, "tsx"),
    ("ts-node-esm scripts/gen.ts", {}, None, None, "ts-node-esm"),
    ("node -r ts-node/register scripts/gen.ts", {}, None, None,
     "node -r ts-node/register"),
    ("node --require=ts-node/register scripts/gen.ts", {}, None, None,
     "node --require ts-node/register"),
    ("node --loader ts-node/esm scripts/gen.ts", {}, None, None,
     "node --loader ts-node/esm"),
    ("node --import tsx scripts/gen.ts", {}, None, None, "node --import tsx"),
    ("NODE_OPTIONS='--import tsx' node scripts/gen.ts", {}, None, None,
     "NODE_OPTIONS=--import tsx"),
    ("node scripts/gen.ts", {}, {"NODE_OPTIONS": "--import tsx"}, None,
     "NODE_OPTIONS=--import tsx"),
    ("pnpm test", {"test": "node --test test/"}, None,
     {"NODE_OPTIONS": "--require ts-node/register"},
     "NODE_OPTIONS=--require ts-node/register"),
    ("yarn gen", {"gen": "cross-env NODE_OPTIONS=--import=tsx node gen.ts"},
     None, None, "NODE_OPTIONS=--import tsx"),
    # An inline NODE_OPTIONS on a package-script call reaches the script body.
    ("NODE_OPTIONS='--import tsx' pnpm gen", {"gen": "node gen.ts"}, None, None,
     "NODE_OPTIONS=--import tsx"),
    # ... and after a shell separator.
    ("true && NODE_OPTIONS='--import tsx' node scripts/gen.ts", {}, None, None,
     "NODE_OPTIONS=--import tsx"),
    # node options with a separate value do not end the option scan.
    ("node --require ./setup.cjs --import tsx scripts/gen.ts", {}, None, None,
     "node --import tsx"),
])
def test_runtime_typescript_loader_step_forms_fire(run, scripts, env, wf_env,
                                                   expected):
    poles, wf_docs = _loader_pole(run, env=env, wf_env=wf_env)
    block = {"package_scripts": {"": scripts}, "truncated": False}
    found = cr._detect_runtime_ts_loader_steps(poles, wf_docs, block, 0)
    assert len(found) == 1 and found[0]["runtime_loader"] == expected
    assert found[0]["runner_min_saving"] is None
    assert found[0]["wall_clock_p50_s"] is None


@pytest.mark.parametrize("run,scripts,p50", [
    ("pnpm test", {"test": "tsx --test src/*.test.ts"}, 15.0),     # quick step
    ("pnpm test", {"test": "tsx --test src/*.test.ts"}, 40.0),     # < 15% of 400s
    ('echo "run tsx --test to reproduce"', {}, 300.0),
    ("# tsx --test src\nnode --test dist/", {}, 300.0),
    ("node dist/generate.js", {}, 300.0),
    ("pnpm test", {"test": "node --test dist/*.test.js"}, 300.0),
    ("yarn tsx-lint", {"tsx-lint": "eslint ."}, 300.0),
    ("node --import ./setup.js dist/a.js", {}, 300.0),
    ("pnpm test", {}, 300.0),                                  # unreadable script
])
def test_runtime_typescript_loader_step_near_misses_stay_quiet(run, scripts, p50):
    poles, wf_docs = _loader_pole(run.replace("\\n", "\n"), p50=p50)
    block = {"package_scripts": {"": scripts}, "truncated": False}
    assert cr._detect_runtime_ts_loader_steps(poles, wf_docs, block, 0) == []


@pytest.mark.parametrize("run", [
    "env NODE_OPTIONS='' node dist/a.js",
    "NODE_OPTIONS='--max-old-space-size=4096' node dist/a.js",
])
def test_runtime_typescript_loader_inline_override_replaces_inherited_loader(run):
    """A step that overrides NODE_OPTIONS (empty, or without a loader) is not
    reported for the workflow-level loader it already replaced."""
    poles, wf_docs = _loader_pole(run, wf_env={"NODE_OPTIONS": "--import tsx"})
    block = {"package_scripts": {"": {}}, "truncated": False}
    assert cr._detect_runtime_ts_loader_steps(poles, wf_docs, block, 0) == []


def test_runtime_typescript_loader_rejects_unscoped_or_impossible_profile_text():
    """Only a same-step structured profile below job wall is evidence."""
    forged = """\
##[group]Run node --import tsx scripts/generate.ts --cpu-prof
jiti self time: 136.6s
"""
    assert bp._parse_log(forged, job_duration_s=300.0) is None

    cross_step = """\
##[group]Run node --import tsx scripts/generate.ts --cpu-prof
##[group]Run echo profile summary
CI_SPEEDUP_RUNTIME_TS_PROFILE_V1 loader=jiti self_ms=136600 profile=CPU.20260128.cpuprofile sha256=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
"""
    assert bp._parse_log(cross_step, job_duration_s=300.0) is None

    impossible = """\
##[group]Run node --import tsx scripts/generate.ts --cpu-prof
CI_SPEEDUP_RUNTIME_TS_PROFILE_V1 loader=jiti self_ms=400000 profile=CPU.20260128.cpuprofile sha256=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
"""
    assert bp._parse_log(impossible, job_duration_s=200.0) is None

    # A package script whose NAME starts with a loader name is not a direct
    # loader invocation; the loader binary itself (and ts-node-esm) still is.
    profile = ("CI_SPEEDUP_RUNTIME_TS_PROFILE_V1 loader=tsx self_ms=90000 "
               "profile=CPU.cpuprofile sha256=" + "a" * 64)
    for script in ("yarn tsx-lint", "pnpm ts-node-report", "npx tsx:check"):
        log = f"##[group]Run {script}\n{profile}\n"
        assert bp._parse_log(log, job_duration_s=300.0) is None, script
    for direct in ("npx tsx scripts/a.ts", "ts-node-esm scripts/a.ts", "tsx"):
        log = f"##[group]Run {direct}\n{profile}\n"
        leaf = bp._parse_log(log, job_duration_s=300.0)
        assert leaf and leaf["fix_key"] == "runtime-ts-transpilation", direct


def test_runtime_typescript_loader_states_signed_or_unsized_runner_minute_effect():
    """The card words a saving as a saving, or says why it is unsized."""
    fact = {"fix_key": "runtime-ts-transpilation", "loader": "jiti",
            "profile_s": 120.0, "profile_artifact": "CPU.cpuprofile",
            "profile_sha256": "a" * 64}
    entry = {"workflow_file": ".github/workflows/ci.yml", "job": "snapshots",
             "duration_s": 300.0, "runtime_ts_loader": fact,
             "html_url": "https://example.invalid/job/1"}
    sized = cr._detect_runtime_ts_transpilation(
        [entry], {".github/workflows/ci.yml": 40}, 0)[0]
    assert sized["runner_min_saving"] == 80.0
    assert ("runner-minute saving: at most 80.0/month (profiled loader ceiling "
            "from 1 representative run x 40 workflow runs in 30 days)"
            in sized["size_note"])
    unknown = cr._detect_runtime_ts_transpilation([entry], {}, 0)[0]
    assert unknown["runner_min_saving"] is None
    assert ("runner-minute saving: unsized (30-day run volume for this workflow "
            "is unavailable)" in unknown["size_note"])
    empty = cr._detect_runtime_ts_transpilation(
        [entry], {".github/workflows/ci.yml": 0}, 0)[0]
    assert ("runner-minute saving: unsized (the 30-day volume window holds no "
            "runs of this workflow)" in empty["size_note"])
    for finding in (sized, unknown, empty):
        assert "+" not in finding["size_note"]
        assert "not sized because" not in finding["size_note"]


def test_go_json_fixed_waits_on_the_long_pole_produce_opt19_but_irregular_work_stays_quiet(
        monkeypatch, tmp_path):
    """A repeated production poll interval, not merely a slow Go test, is OPT19."""
    positive = tmp_path / "go-fixed-wait"
    shutil.copytree(FIXTURE_ROOT / "serial-chain", positive)
    responses_path = positive / "responses.json"
    recorded = json.loads(responses_path.read_text(encoding="utf-8"))
    base = datetime(2026, 1, 28, tzinfo=timezone.utc)
    rows = [{"Time": (base + timedelta(seconds=offset)).isoformat(),
             "Action": "output", "Package": "example/project/cli",
             "Test": "TestHydrationWait", "Output": "waiting for hydration marker\n"}
            for offset in (0, 60, 120, 180, 240, 300)]
    rows.append({"Time": (base + timedelta(seconds=360)).isoformat(),
                 "Action": "pass", "Package": "example/project/cli",
                 "Test": "TestHydrationWait", "Elapsed": 360.0})
    recorded["logs"]["1103"] = "\n".join([
        "go test -json ./internal/cli", *(json.dumps(row) for row in rows)])
    responses_path.write_text(json.dumps(recorded), encoding="utf-8")

    run_root = tmp_path / "run-go-fixed-wait"
    run_root.mkdir()
    doc, report, checks = run_fixture(positive, monkeypatch, run_root, max_runs=20)
    findings = [row for row in doc["findings"] if row.get("pattern") == "OPT19"]
    assert findings, "expected measured Go fixed-wait guidance"
    finding = findings[0]
    assert finding.get("go_wait_kind") == "poll-interval", finding
    assert finding.get("go_fixed_wait_s") == 300.0, finding
    assert "testing/synctest" in finding.get("fix_strategy", ""), finding
    assert "runner-minute saving:" in finding.get("size_note", ""), finding
    assert "Go Test Fixed Wait Dominance" in report
    assert [check for check in checks if not check.skipped and not check.ok] == []

    negative = tmp_path / "go-irregular-work"
    shutil.copytree(positive, negative)
    negative_responses = negative / "responses.json"
    recorded = json.loads(negative_responses.read_text(encoding="utf-8"))
    for index, line in enumerate(recorded["logs"]["1103"].splitlines()):
        if '"Action": "output"' in line:
            row = json.loads(line)
            row["Output"] = f"processed fixture batch {index}\n"
            recorded["logs"]["1103"] = recorded["logs"]["1103"].replace(
                line, json.dumps(row))
    negative_responses.write_text(json.dumps(recorded), encoding="utf-8")
    negative_root = tmp_path / "run-go-irregular-work"
    negative_root.mkdir()
    negative_doc, _negative_report, negative_checks = run_fixture(
        negative, monkeypatch, negative_root, max_runs=20)
    assert not [row for row in negative_doc["findings"]
                if row.get("pattern") == "OPT19"]
    assert [check for check in negative_checks
            if not check.skipped and not check.ok] == []


_GO_MOD = "module example.invalid/project\n\ngo 1.24\n"
_GO_SLEEP_TEST = """package cli

import (
\t"testing"
\t"time"
)

const settle = 30 * time.Second

func TestHydrationWait(t *testing.T) {
\tstartFixture(t)
\ttime.Sleep(settle)
\ttime.Sleep(1 * time.Minute) // wait for the hydration marker
\tassertHydrated(t)
}
"""
_GO_SYNCTEST_TEST = _GO_SLEEP_TEST.replace(
    "\tstartFixture(t)\n\ttime.Sleep(settle)\n\ttime.Sleep(1 * time.Minute) // wait for the hydration marker\n\tassertHydrated(t)\n",
    "\tsynctest.Test(t, func(t *testing.T) {\n\t\tstartFixture(t)\n\t\ttime.Sleep(settle)\n"
    "\t\ttime.Sleep(1 * time.Minute)\n\t\tassertHydrated(t)\n\t})\n")


def _go_plain_log(*lines: str, start: str = "2026-01-28T00:15:20") -> str:
    base = datetime.fromisoformat(start).replace(tzinfo=timezone.utc)
    out = []
    for offset, text in lines:
        stamp = (base + timedelta(seconds=offset)).strftime("%Y-%m-%dT%H:%M:%S.0000000Z")
        out.append(f"{stamp} {text}")
    return "\n".join(out)


_GO_VERBOSE_SLEEP_LOG = [
    (0, "##[group]Run go test -v ./..."), (0, "go test -v ./..."),
    (1, "=== RUN   TestHydrationWait"),
    (91, "--- PASS: TestHydrationWait (90.40s)"),
    (92, "ok  \texample.invalid/project/internal/cli\t91.000s"),
]


def _write_go_package(root: Path, rel: str, name: str, source: str) -> None:
    (root / "go.mod").write_text(_GO_MOD, encoding="utf-8")
    pkg = root / rel
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / name).write_text(source, encoding="utf-8")


def test_plain_go_test_output_and_static_test_sleeps_produce_opt19_but_synctest_stays_quiet(
        monkeypatch, tmp_path):
    """Ordinary `go test -v` output plus a `_test.go` read, no -json or marker."""
    positive = tmp_path / "go-test-sleep"
    shutil.copytree(FIXTURE_ROOT / "serial-chain", positive)
    _write_go_package(positive, "internal/cli", "wait_test.go", _GO_SLEEP_TEST)
    responses_path = positive / "responses.json"
    recorded = json.loads(responses_path.read_text(encoding="utf-8"))
    recorded["logs"]["1103"] = _go_plain_log(*_GO_VERBOSE_SLEEP_LOG)
    responses_path.write_text(json.dumps(recorded), encoding="utf-8")

    run_root = tmp_path / "run-go-test-sleep"
    run_root.mkdir()
    doc, report, checks = run_fixture(positive, monkeypatch, run_root, max_runs=20)
    findings = [row for row in doc["findings"] if row.get("pattern") == "OPT19"]
    assert findings, "expected Go test-sleep guidance from plain go test output"
    finding = findings[0]
    assert finding.get("go_wait_kind") == "test-sleep", finding
    assert finding.get("go_fixed_wait_s") == 90.0, finding
    assert "internal/cli/wait_test.go" in finding["evidence"], finding
    assert "testing/synctest" in finding["fix_strategy"], finding
    assert "production default unchanged" in finding["fix_strategy"], finding
    assert "runner-minute saving:" in finding["size_note"], finding
    assert "Go Test Fixed Wait Dominance" in report
    assert [check for check in checks if not check.skipped and not check.ok] == []

    negative = tmp_path / "go-synctest"
    shutil.copytree(positive, negative)
    (negative / "internal/cli/wait_test.go").write_text(_GO_SYNCTEST_TEST, encoding="utf-8")
    negative_root = tmp_path / "run-go-synctest"
    negative_root.mkdir()
    negative_doc, _report, negative_checks = run_fixture(
        negative, monkeypatch, negative_root, max_runs=20)
    assert not [row for row in negative_doc["findings"] if row.get("pattern") == "OPT19"]
    assert [check for check in negative_checks if not check.skipped and not check.ok] == []


def _go_detect(root: Path, log: str, job_s: float = 400.0) -> list[dict]:
    fact = cr._opt19_go_wait_fact(log, job_s)
    entry = {"job": "test", "workflow_file": ".github/workflows/ci.yml",
             "duration_s": job_s, "html_url": "https://example.invalid/job/1",
             **({"go_fixed_wait": fact} if fact else {})}
    return cr._detect_opt19_go_waits([entry], {".github/workflows/ci.yml": 100}, 0, root)


def test_go_package_line_bounds_serial_test_sleeps_without_verbose_output(tmp_path):
    _write_go_package(tmp_path, "internal/cli", "wait_test.go", _GO_SLEEP_TEST)
    log = _go_plain_log((0, "##[group]Run go test ./..."), (0, "go test ./..."),
                        (92, "ok  \texample.invalid/project/internal/cli\t91.000s"))
    findings = _go_detect(tmp_path, log)
    assert [f.get("go_wait_kind") for f in findings] == ["test-sleep"], findings
    assert findings[0]["go_fixed_wait_s"] == 90.0
    assert "at most 150.0/month" in findings[0]["size_note"], findings[0]
    # A cached package ran nothing; a -run filter hides which tests ran.
    cached = log.replace("\t91.000s", "\t(cached)")
    assert _go_detect(tmp_path, cached) == []
    filtered = log.replace("go test ./...", "go test -run TestOther ./...")
    assert _go_detect(tmp_path, filtered) == []


@pytest.mark.parametrize("body", [
    "\tt.Parallel()\n\ttime.Sleep(settle)\n\ttime.Sleep(1 * time.Minute)\n",
    "\tfor i := 0; i < 3; i++ {\n\t\ttime.Sleep(settle)\n\t}\n\ttime.Sleep(1 * time.Minute)\n",
    "\tgo func() {\n\t\ttime.Sleep(settle)\n\t\ttime.Sleep(1 * time.Minute)\n\t}()\n",
    "\tif testing.Short() {\n\t\tt.Skip(\"slow\")\n\t}\n\ttime.Sleep(settle)\n\ttime.Sleep(1 * time.Minute)\n",
    "\ttime.Sleep(interval)\n\ttime.Sleep(interval)\n\ttime.Sleep(interval)\n",
    "\tgo time.Sleep(settle)\n\tgo time.Sleep(1 * time.Minute)\n",
    "\tselect {\n\tcase <-done:\n\tcase <-time.After(2 * time.Minute):\n\t\tt.Fatal(\"timeout\")\n\t}\n",
], ids=["parallel", "loop", "goroutine", "skip", "var-interval", "go-stmt", "select-timeout"])
def test_go_test_sleep_near_misses_stay_quiet(tmp_path, body):
    source = ("package cli\n\nimport (\n\t\"testing\"\n\t\"time\"\n)\n\n"
              "const settle = 30 * time.Second\n\nvar interval = 30 * time.Second\n\n"
              "func TestHydrationWait(t *testing.T) {\n" + body + "}\n")
    _write_go_package(tmp_path, "internal/cli", "wait_test.go", source)
    assert _go_detect(tmp_path, _go_plain_log(*_GO_VERBOSE_SLEEP_LOG)) == []


def test_plain_verbose_go_output_measures_poll_intervals_from_runner_timestamps():
    lines = [(0, "##[group]Run go test -v ./internal/cli"), (0, "=== RUN   TestSeedWait")]
    lines += [(1 + 60 * n, f"    seed_test.go:41: waiting for seed (attempt {n})")
              for n in range(6)]
    lines += [(362, "--- PASS: TestSeedWait (361.50s)"),
              (363, "ok  \texample.invalid/project/internal/cli\t362.000s")]
    fact = cr._opt19_go_wait_fact(_go_plain_log(*lines), 400.0)
    assert fact and fact["poll"], fact
    assert fact["poll"]["fixed_wait_s"] == 300.0
    assert fact["poll"]["package"] == "example.invalid/project/internal/cli"


_GO_HELPER_TEST = """package proc

import (
\t"os"
\t"os/exec"
\t"testing"
)

func helperCommand(t *testing.T, args ...string) *exec.Cmd {
\tcs := append([]string{"-test.run=TestHelperProcess", "--"}, args...)
\tcmd := exec.Command(os.Args[0], cs...)
\tcmd.Env = append(os.Environ(), "GO_WANT_HELPER_PROCESS=1")
\treturn cmd
}

func TestEcho(t *testing.T) {
\tif _, err := helperCommand(t, "echo").Output(); err != nil {
\t\tt.Fatal(err)
\t}
}

func TestExit(t *testing.T) {
\tif err := helperCommand(t, "exit").Run(); err == nil {
\t\tt.Fatal("expected failure")
\t}
\tout, _ := helperCommand(t, "stderr").CombinedOutput()
\t_ = out
}
"""
_GO_RACE_LOG = [(0, "##[group]Run go test -race ./..."), (0, "go test -race ./..."),
                (30, "ok  \texample.invalid/project/internal/proc\t29.000s")]


def test_go_race_helper_reexecs_from_source_produce_unsized_opt19(tmp_path):
    _write_go_package(tmp_path, "internal/proc", "proc_test.go", _GO_HELPER_TEST)
    findings = _go_detect(tmp_path, _go_plain_log(*_GO_RACE_LOG))
    assert [f.get("go_wait_kind") for f in findings] == ["race-helper-exit"], findings
    finding = findings[0]
    assert finding["go_race_helper_sites"] == 3
    assert finding["runner_min_saving"] is None
    assert "runner-minute saving: unsized (" in finding["size_note"]
    assert "only to the environment of the synchronous" in finding["fix_strategy"]
    assert "Preserve every existing `GORACE` option" in finding["fix_strategy"]


@pytest.mark.parametrize("variant", ["no-race", "child-override", "env-override", "async"])
def test_go_race_helper_near_misses_stay_quiet(tmp_path, variant):
    source, log = _GO_HELPER_TEST, _go_plain_log(*_GO_RACE_LOG)
    if variant == "no-race":
        log = log.replace(" -race", "")
    elif variant == "child-override":
        source = source.replace('"GO_WANT_HELPER_PROCESS=1"',
                                '"GO_WANT_HELPER_PROCESS=1", "GORACE=atexit_sleep_ms=0"')
    elif variant == "env-override":
        log = log.replace("go test -race ./...\n",
                          "go test -race ./...\n2026-01-28T00:15:20.0000000Z   GORACE: "
                          "atexit_sleep_ms=0\n", 1)
    else:
        source = source.replace(".Output()", ".Start()").replace(
            ".Run()", ".Start()").replace(".CombinedOutput()", ".Start()")
    _write_go_package(tmp_path, "internal/proc", "proc_test.go", source)
    assert _go_detect(tmp_path, log) == []


def test_slow_isolated_go_cases_route_to_parallel_test_guidance(monkeypatch, tmp_path):
    """A measured serial Go test with isolated cases extends OPT88 through collect."""
    log = """\
2026-01-28T00:00:00Z ##[group]Run go test ./internal/server -count=1 -v
2026-01-28T00:00:01Z === RUN   TestHTTPGroups
2026-01-28T00:01:29Z --- PASS: TestHTTPGroups (88.50s)
2026-01-28T00:01:30Z PASS
"""
    serial_source = """\
package server

import (
    "net/http/httptest"
    "testing"
)

func TestHTTPGroups(t *testing.T) {
    cases := []struct { name string }{{"first"}, {"second"}}
    for _, tc := range cases {
        tc := tc
        t.Run(tc.name, func(t *testing.T) {
            root := t.TempDir()
            store := newStore(root)
            srv := httptest.NewServer(newHandler(Config{Root: root, Store: store}))
            defer srv.Close()
            t.Setenv("APP_ENDPOINT", srv.URL)
            exercise(t, srv.URL)
        })
    }
}
"""

    def fixture(name: str, source: str) -> Path:
        path = tmp_path / name
        shutil.copytree(FIXTURE_ROOT / "serial-chain", path)
        responses = path / "responses.json"
        recorded = json.loads(responses.read_text(encoding="utf-8"))
        recorded["logs"]["1103"] = log
        responses.write_text(json.dumps(recorded), encoding="utf-8")
        source_path = path / "internal/server/server_test.go"
        source_path.parent.mkdir(parents=True)
        source_path.write_text(source, encoding="utf-8")
        return path

    positive = fixture("serial-isolated-go-cases", serial_source)
    positive_root = tmp_path / "run-serial-isolated-go-cases"
    positive_root.mkdir()
    doc, _report, checks = run_fixture(
        positive, monkeypatch, positive_root, max_runs=20)
    findings = [row for row in doc["findings"]
                if row.get("pattern") == "OPT88"
                and row.get("go_parallel_candidate")]
    assert findings, "expected measured Go parallel-test guidance"
    finding = findings[0]
    assert finding["go_parallel_candidate"]["test"] == "TestHTTPGroups"
    assert finding["go_parallel_candidate"]["duration_s"] == 88.5
    assert "t.Parallel()" in finding["fix_strategy"]
    assert "pass the config explicitly" in finding["fix_strategy"]
    assert "runner-minute saving: unsized" in finding["size_note"]
    assert [check for check in checks if not check.skipped and not check.ok] == []

    parallel_source = serial_source.replace(
        't.Setenv("APP_ENDPOINT", srv.URL)\n            exercise(t, srv.URL)',
        'cfg := Config{Endpoint: srv.URL}\n            t.Parallel()\n'
        '            exerciseWithConfig(t, cfg)')
    negative = fixture("parallel-isolated-go-cases", parallel_source)
    negative_root = tmp_path / "run-parallel-isolated-go-cases"
    negative_root.mkdir()
    negative_doc, _negative_report, negative_checks = run_fixture(
        negative, monkeypatch, negative_root, max_runs=20)
    assert not [row for row in negative_doc["findings"]
                if row.get("pattern") == "OPT88"
                and row.get("go_parallel_candidate")]
    assert [check for check in negative_checks
            if not check.skipped and not check.ok] == []


def test_go_parallel_source_proof_fails_closed_on_shared_or_outer_state(tmp_path):
    source = """\
package server
import "testing"
var cases = []struct{ name string }{{"a"}, {"b"}}
func TestIsolated(t *testing.T) {
    for _, tc := range cases { t.Run(tc.name, func(t *testing.T) {
        // t.Parallel() is documentation, not an opt-in.
        _ = "t.Parallel()"
        root := t.TempDir()
        store := newStore(root)
        srv := httptest.NewServer(newHandler(Config{Store: store}))
        defer srv.Close()
    }) }
}
func TestGlobalMutation(t *testing.T) {
    for _, tc := range cases { t.Run(tc.name, func(t *testing.T) {
        root := t.TempDir()
        store := newStore(root)
        srv := httptest.NewServer(newHandler(Config{Store: store}))
        defer srv.Close()
        os.Setenv("SHARED", srv.URL)
    }) }
}
func TestOuterResources(t *testing.T) {
    root := t.TempDir()
    store := newStore(root)
    srv := httptest.NewServer(newHandler(Config{Store: store}))
    defer srv.Close()
    for _, tc := range cases { t.Run(tc.name, func(t *testing.T) {
        exercise(t, srv.URL)
    }) }
}
func TestSetenvConfig(t *testing.T) {
    for _, tc := range cases { t.Run(tc.name, func(t *testing.T) {
        cfg := TestConfig{Name: tc.name}
        srv := httptest.NewServer(newHandler(cfg))
        defer srv.Close()
        t.Setenv("ENDPOINT", srv.URL)
    }) }
}
"""
    path = tmp_path / "server_test.go"
    path.write_text(source, encoding="utf-8")
    found = cr._go_parallel_source_candidates(
        tmp_path, {"TestIsolated", "TestGlobalMutation", "TestOuterResources",
                   "TestSetenvConfig"})
    assert set(found) == {"TestIsolated", "TestSetenvConfig"}
    assert found["TestSetenvConfig"]["setenv_blocker"] is True


_GO_ISOLATED_CASE = """\
        root := t.TempDir()
        store := newStore(root)
        srv := httptest.NewServer(newHandler(Config{Store: store}))
        defer srv.Close()
        exercise(t, srv.URL)
"""


def _go_test_func(name: str, before: str = "", inside: str = _GO_ISOLATED_CASE) -> str:
    return (f"func {name}(t *testing.T) {{\n{before}"
            "    cases := []struct{ name string }{{\"a\"}, {\"b\"}}\n"
            "    for _, tc := range cases {\n"
            "        tc := tc\n"
            "        t.Run(tc.name, func(t *testing.T) {\n"
            f"{inside}"
            "        })\n    }\n}\n")


def _go_entry(rows: list[dict]) -> dict:
    return {"job": "test", "workflow_file": ".github/workflows/ci.yml",
            "html_url": "https://example.invalid/run/1", "duration_s": 300.0,
            "go_slow_tests": rows}


def test_go_slow_test_results_keep_the_reported_package():
    log = """\
2026-01-28T00:00:00Z ##[group]Run go test -v ./...
2026-01-28T00:00:01Z === RUN   TestHTTPGroups
2026-01-28T00:00:20Z --- PASS: TestHTTPGroups (19.00s)
2026-01-28T00:00:20Z PASS
2026-01-28T00:00:20Z ok  \texample.invalid/m/a\t19.10s
2026-01-28T00:00:21Z === RUN   TestHTTPGroups
2026-01-28T00:00:45Z --- PASS: TestHTTPGroups (24.00s)
2026-01-28T00:00:45Z PASS
2026-01-28T00:00:45Z ok  \texample.invalid/m/b\t24.10s
"""
    assert cr._go_slow_test_results(log) == [
        {"test": "TestHTTPGroups", "duration_s": 19.0, "package": "example.invalid/m/a"},
        {"test": "TestHTTPGroups", "duration_s": 24.0, "package": "example.invalid/m/b"},
    ]


def test_go_parallel_source_proof_matches_the_measured_package(tmp_path):
    """Greptile P1: a same-named test in another package must not supply the proof."""
    (tmp_path / "go.mod").write_text("module example.invalid/m\n\ngo 1.22\n")
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    (tmp_path / "a" / "a_test.go").write_text(
        "package a\n" + _go_test_func("TestHTTPGroups"))
    (tmp_path / "b" / "b_test.go").write_text(
        "package b\n" + _go_test_func(
            "TestHTTPGroups", before="    shared := openSharedDB()\n",
            inside="        exercise(t, shared)\n"))
    measured_b = _go_entry([{"test": "TestHTTPGroups", "duration_s": 24.0,
                             "package": "example.invalid/m/b"}])
    assert cr._detect_go_test_parallelism([measured_b], tmp_path, 0) == []
    unknown = _go_entry([{"test": "TestHTTPGroups", "duration_s": 24.0}])
    assert cr._detect_go_test_parallelism([unknown], tmp_path, 0) == []
    measured_a = _go_entry([{"test": "TestHTTPGroups", "duration_s": 19.0,
                             "package": "example.invalid/m/a"}])
    found = cr._detect_go_test_parallelism([measured_a], tmp_path, 0)
    assert [f["go_parallel_candidate"]["file"] for f in found] == ["a/a_test.go"]


@pytest.mark.parametrize("before, inside", [
    # Greptile P1: case-local constructors bound to a shared root.
    ("", _GO_ISOLATED_CASE.replace("newStore(root)", "newStore(sharedRoot)")),
    # A parent-scope resource captured by the case is shared across cases.
    ("    db := openSharedDB()\n",
     _GO_ISOLATED_CASE.replace("exercise(t, srv.URL)", "exercise(t, srv.URL, db)")),
    # Greptile P1: t.Chdir panics in a parallel test.
    ("", _GO_ISOLATED_CASE + "        t.Chdir(root)\n"),
    # t.Setenv on the parent forbids t.Parallel() in every subtest.
    ('    t.Setenv("MODE", "test")\n', _GO_ISOLATED_CASE),
    # A parent defer runs before paused parallel subtests resume.
    ("    defer cleanupAll()\n", _GO_ISOLATED_CASE),
    # Registering on the global mux is process-global.
    ("", _GO_ISOLATED_CASE + '        http.HandleFunc("/x", nil)\n'),
])
def test_go_parallel_source_proof_withholds_shared_or_global_cases(
        tmp_path, before, inside):
    (tmp_path / "s_test.go").write_text(
        "package s\n" + _go_test_func("TestCase", before=before, inside=inside))
    assert cr._go_parallel_source_candidates(tmp_path, {"TestCase"}) == {}


def test_go_parallel_source_proof_withholds_package_level_state(tmp_path):
    (tmp_path / "vars.go").write_text("package s\n\nvar sharedRoot = \"/tmp/x\"\n")
    (tmp_path / "s_test.go").write_text("package s\n" + _go_test_func(
        "TestCase", inside=_GO_ISOLATED_CASE + "        use(sharedRoot)\n"))
    assert cr._go_parallel_source_candidates(tmp_path, {"TestCase"}) == {}


_GO_TABLE_CASE = """\
        root := t.TempDir()
        store := newStore(root)
        srv := httptest.NewServer(newHandler(Config{Store: store, DB: tc.db}))
        defer srv.Close()
"""


@pytest.mark.parametrize("package_src, test_src", [
    # A parent resource placed in every table row is shared across cases.
    ("", "func TestCase(t *testing.T) {\n"
         "    shared := openSharedDB()\n"
         "    cases := []struct{ name string; db *DB }{{\"a\", shared}, {\"b\", shared}}\n"
         "    for _, tc := range cases {\n"
         "        t.Run(tc.name, func(t *testing.T) {\n" + _GO_TABLE_CASE +
         "        })\n    }\n}\n"),
    # A package-level table built from a package-level resource.
    ("var globalDB = open()\n"
     "var pkgCases = []struct{ name string; db *DB }{{\"a\", globalDB}}\n",
     "func TestCase(t *testing.T) {\n"
     "    for _, tc := range pkgCases {\n"
     "        t.Run(tc.name, func(t *testing.T) {\n" + _GO_TABLE_CASE +
     "        })\n    }\n}\n"),
    # A table row whose resource is opened once, when the table is built.
    ("", "func TestCase(t *testing.T) {\n"
         "    cases := []struct{ name string; db *DB }{{\"a\", openDB()}}\n"
         "    for _, tc := range cases {\n"
         "        t.Run(tc.name, func(t *testing.T) {\n" + _GO_TABLE_CASE +
         "        })\n    }\n}\n"),
    # A table returned by a helper cannot be read.
    ("", "func TestCase(t *testing.T) {\n"
         "    for _, tc := range makeCases() {\n"
         "        t.Run(tc.name, func(t *testing.T) {\n" + _GO_TABLE_CASE +
         "        })\n    }\n}\n"),
])
def test_go_parallel_source_proof_withholds_shared_table_rows(
        tmp_path, package_src, test_src):
    (tmp_path / "g.go").write_text("package s\n" + package_src)
    (tmp_path / "s_test.go").write_text("package s\n" + test_src)
    assert cr._go_parallel_source_candidates(tmp_path, {"TestCase"}) == {}


def test_go_parallel_source_proof_accepts_plain_literal_tables(tmp_path):
    (tmp_path / "g.go").write_text(
        "package s\nvar pkgCases = []struct{ name string; wait time.Duration }"
        "{{\"a\", time.Second}, {\"b\", 2 * time.Second}}\n")
    (tmp_path / "s_test.go").write_text(
        "package s\nfunc TestCase(t *testing.T) {\n"
        "    for _, tc := range pkgCases {\n"
        "        t.Run(tc.name, func(t *testing.T) {\n" + _GO_ISOLATED_CASE +
        "        })\n    }\n}\n")
    assert set(cr._go_parallel_source_candidates(tmp_path, {"TestCase"})) == {"TestCase"}

def test_go_parallel_source_file_is_posix_on_windows(tmp_path, monkeypatch):
    from pathlib import PureWindowsPath
    source = tmp_path / "pkg" / "s_test.go"
    source.parent.mkdir()
    source.write_text("package s\n" + _go_test_func("TestCase"))
    relative_to = Path.relative_to

    def windows_relative_to(path, base, *args, **kwargs):
        relative = relative_to(path, base, *args, **kwargs)
        if path == source and base == tmp_path:
            return PureWindowsPath(*relative.parts)
        return relative

    monkeypatch.setattr(Path, "relative_to", windows_relative_to)
    found = cr._go_parallel_source_candidates(tmp_path, {"TestCase"})
    assert found["TestCase"]["file"] == "pkg/s_test.go"


def test_go_parallel_isolated_control_still_qualifies(tmp_path):
    (tmp_path / "s_test.go").write_text("package s\n" + _go_test_func("TestCase"))
    assert set(cr._go_parallel_source_candidates(tmp_path, {"TestCase"})) == {"TestCase"}


def test_go_parallel_setenv_branch_states_only_what_the_source_proves(tmp_path):
    inside = """\
        cfg := TestConfig{Name: tc.name}
        srv := httptest.NewServer(newHandler(cfg))
        defer srv.Close()
        t.Setenv("ENDPOINT", srv.URL)
"""
    (tmp_path / "s_test.go").write_text(
        "package s\n" + _go_test_func("TestCase", inside=inside))
    found = cr._detect_go_test_parallelism(
        [_go_entry([{"test": "TestCase", "duration_s": 30.0}])], tmp_path, 0)
    assert len(found) == 1
    finding = found[0]
    assert "temp tree, store" not in finding["evidence"]
    assert "config and test server" in finding["evidence"]
    # Removing t.Setenv is only safe when the code under test takes the value
    # from the config; otherwise the case must stay sequential.
    assert "still reads" in finding["fix_strategy"]
    assert "loop variable" in finding["fix_strategy"]


def _go_module(tmp_path: Path, test_src: str) -> Path:
    (tmp_path / "go.mod").write_text("module example.invalid/m\n\ngo 1.22\n")
    (tmp_path / "srv").mkdir()
    (tmp_path / "srv" / "srv_test.go").write_text("package srv\n" + test_src)
    return tmp_path


_GO_PLAIN_LOG = """\
2026-01-28T00:00:00Z ##[group]Run {command}
2026-01-28T00:01:30Z ok  \texample.invalid/m/srv\t88.50s
2026-01-28T00:01:31Z ok  \texample.invalid/m/fast\t0.40s
"""


def test_go_slow_results_read_plain_package_lines():
    rows = cr._go_slow_test_results(_GO_PLAIN_LOG.format(command="go test ./..."))
    assert rows == [{"package": "example.invalid/m/srv", "duration_s": 88.5,
                     "level": "package"}]


def test_go_slow_results_read_go_test_json():
    log = (
        "2026-01-28T00:00:00Z ##[group]Run gotestsum --jsonfile out.json -- ./...\n"
        '2026-01-28T00:01:29Z {"Action":"pass","Package":"example.invalid/m/srv",'
        '"Test":"TestCase","Elapsed":88.5}\n'
        '2026-01-28T00:01:29Z {"Action":"pass","Package":"example.invalid/m/srv",'
        '"Test":"TestCase/a","Elapsed":44.0}\n'
        '2026-01-28T00:01:30Z {"Action":"pass","Package":"example.invalid/m/srv",'
        '"Elapsed":88.6}\n')
    assert cr._go_slow_test_results(log) == [
        {"test": "TestCase", "duration_s": 88.5, "package": "example.invalid/m/srv"}]


def test_go_slow_results_read_gotestsum_package_lines():
    log = ("2026-01-28T00:00:00Z ##[group]Run gotestsum ./...\n"
           "2026-01-28T00:01:30Z ✓  example.invalid/m/srv (1m28.5s)\n"
           "2026-01-28T00:01:30Z ✓  example.invalid/m/fast (400ms)\n")
    assert cr._go_slow_test_results(log) == [
        {"package": "example.invalid/m/srv", "duration_s": 88.5, "level": "package"}]


def test_plain_go_test_package_routes_to_unsized_parallel_guidance(tmp_path):
    """Non-verbose `go test ./...` output plus a static read of the package."""
    root = _go_module(tmp_path, _go_test_func("TestCase"))
    rows = cr._go_slow_test_results(_GO_PLAIN_LOG.format(command="go test ./..."))
    found = cr._detect_go_test_parallelism([_go_entry(rows)], root, 0)
    assert len(found) == 1
    finding = found[0]
    assert finding["go_parallel_candidate"]["file"] == "srv/srv_test.go"
    assert finding["go_parallel_candidate"]["test"] == "TestCase"
    assert ("per-test times not in the log; the package's measured 88.50s is an "
            "upper bound") in finding["size_note"]
    assert "runner-minute saving: unsized" in finding["size_note"]
    assert "t.Parallel()" in finding["fix_strategy"]


def test_plain_go_test_package_already_parallel_stays_quiet(tmp_path):
    inside = "        t.Parallel()\n" + _GO_ISOLATED_CASE
    root = _go_module(tmp_path, _go_test_func("TestCase", inside=inside))
    rows = cr._go_slow_test_results(_GO_PLAIN_LOG.format(command="go test ./..."))
    assert cr._detect_go_test_parallelism([_go_entry(rows)], root, 0) == []


@pytest.mark.parametrize("makefile, fires", [
    ("test:\n\tgo test -race ./...\n", True),
    ("test: lint\n\t@go test ./...\n", True),
    ("test:\n\t$(MAKE) unit\nunit:\n\tgo test ./...\n", False),
    ("test:\n\t./scripts/run-tests.sh\n", False),
    (None, False),
])
def test_make_target_resolves_only_a_plain_go_test_recipe(tmp_path, makefile, fires):
    root = _go_module(tmp_path, _go_test_func("TestCase"))
    if makefile is not None:
        (root / "Makefile").write_text(makefile)
    rows = cr._go_slow_test_results(_GO_PLAIN_LOG.format(command="make test"))
    assert rows and all(row.get("via") == "make test" for row in rows)
    found = cr._detect_go_test_parallelism([_go_entry(rows)], root, 0)
    assert bool(found) is fires


@pytest.mark.parametrize("script, fires", [
    ("#!/bin/sh\nset -e\ngo test -race ./...\n", True),
    ("#!/bin/sh\nexec ./other.sh\n", False),
])
def test_script_step_resolves_only_a_plain_go_test_line(tmp_path, script, fires):
    root = _go_module(tmp_path, _go_test_func("TestCase"))
    (root / "scripts").mkdir()
    (root / "scripts" / "test.sh").write_text(script)
    rows = cr._go_slow_test_results(
        _GO_PLAIN_LOG.format(command="./scripts/test.sh"))
    assert rows and all(row.get("via") == "./scripts/test.sh" for row in rows)
    found = cr._detect_go_test_parallelism([_go_entry(rows)], root, 0)
    assert bool(found) is fires


def test_unrelated_step_with_package_lines_stays_quiet():
    assert cr._go_slow_test_results(
        _GO_PLAIN_LOG.format(command="python -m pytest")) == []


@pytest.mark.parametrize(("workers", "file_seconds", "reporter", "fires"), [
    (3, (480, 180, 60), "vitest", True),
    (3, (480, 180, 60), "jest", True),
    (3, (280, 260, 220), "vitest", False),
    (3, (360, 190, 60), "vitest", False),
    (3, (340, 100, 60), "vitest", False),
    (1, (480, 180, 60), "vitest", False),
    ("${{ inputs.workers }}", (480, 180, 60), "vitest", False),
])
def test_one_file_controls_a_parallel_test_step(
        monkeypatch, tmp_path, workers, file_seconds, reporter, fires):
    fixture = tmp_path / "parallel-test-files"
    shutil.copytree(FIXTURE_ROOT / "serial-chain", fixture)
    responses_path = fixture / "responses.json"
    recorded = json.loads(responses_path.read_text(encoding="utf-8"))
    command = (f"pnpm vitest run --file-parallelism --max-workers={workers}"
               if reporter == "vitest" else f"pnpm jest --maxWorkers={workers}")
    file_lines = [
        (f"✓ src/{letter}.test.ts (12 tests) {seconds}s" if reporter == "vitest"
         else f"PASS src/{letter}.test.ts ({seconds} s)")
        for letter, seconds in zip("abc", file_seconds)
    ]
    for jobs in recorded["jobs"].values():
        for job in jobs:
            if job["name"] != "t32":
                continue
            start = datetime.fromisoformat(job["started_at"].replace("Z", "+00:00"))
            end = (start + timedelta(seconds=510)).isoformat().replace("+00:00", "Z")
            job["completed_at"] = end
            job["steps"][0].update(name=f"Run {command}", completed_at=end)
            recorded["logs"][str(job["id"])] = "\n".join([
                f"{job['started_at']} ##[group]Run {command}",
                f"{job['started_at']} {command}", f"{job['started_at']} ##[endgroup]",
                *(f"{end} {line}" for line in file_lines),
            ])
    responses_path.write_text(json.dumps(recorded), encoding="utf-8")
    run_root = tmp_path / "run"
    run_root.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, run_root)

    hits = [row for row in doc["findings"] if row.get("pattern") == "OPT115"]
    assert bool(hits) is fires, "expected one test file to control the parallel step"
    if fires:
        assert hits[0]["sizing_basis"] == "modeled"
        assert hits[0]["modeled_step_saving_ceiling_s"] == 240.0
        assert hits[0]["runner_min_saving"] is None
        assert "runner-second saving: at most 240.0s per matching run, zero added" in report
        assert "OPT115" in report
        findings_path = run_root / fixture.name / "findings.json"
        changed_cost = report.replace("zero added with 3", "2 added with 3", 1)
        assert not vr.check_pole_not_reframed_as_hygiene(changed_cost, findings_path).ok
    if isinstance(workers, str):
        assert any(entry.get("leaf_fix_key") == "dominant-test-file-withheld"
                   for entry in doc["data_bundle"]["logs"])
    assert [check for check in checks if not check.skipped and not check.ok] == []


def _run_opt115_step(monkeypatch, tmp_path, *, run, output, name=None, step_s=510,
                     extra_steps=(), extra_jobs=""):
    """Run one captured `t32` step through collect: GitHub's real log layout (header,
    echoed script, `shell:` line, endgroup, then the runner's own output), the
    workflow step with or without a `name:`, and the timeline's display name."""
    fixture = tmp_path / "parallel-test-files"
    shutil.copytree(FIXTURE_ROOT / "serial-chain", fixture)
    script = run.splitlines()
    header = f"Run {script[0].strip()}"
    yaml_step = (f"      - name: {name}\n        run: |\n" if name
                 else "      - run: |\n") + "".join(f"          {line}\n" for line in script)
    workflow = fixture / "workflows" / "ci.yml"
    workflow.write_text(workflow.read_text(encoding="utf-8").replace(
        "      - run: make test-32\n", yaml_step) + extra_jobs, encoding="utf-8")
    responses_path = fixture / "responses.json"
    recorded = json.loads(responses_path.read_text(encoding="utf-8"))
    for jobs in recorded["jobs"].values():
        for job in jobs:
            if job["name"] != "t32":
                continue
            start = datetime.fromisoformat(job["started_at"].replace("Z", "+00:00"))
            end = (start + timedelta(seconds=step_s)).isoformat().replace("+00:00", "Z")
            job["completed_at"] = end
            job["steps"][0].update(name=name or header, completed_at=end)
            job["steps"] += [dict(job["steps"][0], name=extra) for extra in extra_steps]
            recorded["logs"][str(job["id"])] = "\n".join([
                f"{job['started_at']} ##[group]{header}",
                *(f"{job['started_at']} {line}" for line in script),
                f"{job['started_at']} shell: /usr/bin/bash -e {{0}}",
                f"{job['started_at']} ##[endgroup]",
                *(f"{end} {line}" for line in output),
            ])
    responses_path.write_text(json.dumps(recorded), encoding="utf-8")
    run_root = tmp_path / "run"
    run_root.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, run_root)
    return [row for row in doc["findings"] if row.get("pattern") == "OPT115"], doc, checks


_JEST_TAIL = [
    "Test Suites: 23 passed, 23 total",
    "Tests:       402 passed, 402 total",
    "Snapshots:   0 total",
    "Time:        509.874 s",
    "Ran all test suites.",
]


def test_named_jest_step_with_a_dominant_file_fires(monkeypatch, tmp_path):
    """Greptile P1 (#548): a `run:` step with a `name:` is timed under that name, not
    under `Run <command>`. Real Jest output prints a time only for files over the slow
    threshold, so the fast files are untimed rows."""
    hits, _doc, checks = _run_opt115_step(
        monkeypatch, tmp_path, name="Run tests", run="pnpm jest --maxWorkers=3",
        output=["PASS src/db/migrations.test.ts (480.12 s)",
                "PASS src/api/users.test.ts (180.4 s)",
                *(f"PASS src/unit/u{index}.test.ts" for index in range(20)),
                "PASS src/__tests__/format.js", *_JEST_TAIL])
    assert len(hits) == 1, "a named step's file timings were never joined to its step"
    assert hits[0]["parallel_test_file"]["file_s"] == 480.12
    assert [check for check in checks if not check.skipped and not check.ok] == []


def test_named_step_with_an_ambiguous_join_is_withheld(monkeypatch, tmp_path):
    """Two timeline steps carry the joined name: the step is not identified."""
    fixture_hits, _doc, _checks = _run_opt115_step(
        monkeypatch, tmp_path, name="Run tests", run="pnpm jest --maxWorkers=3",
        extra_steps=["Run tests"],
        output=["PASS src/a.test.ts (480 s)", "PASS src/b.test.ts (180 s)", *_JEST_TAIL])
    assert fixture_hits == []


def test_another_jobs_templated_step_name_does_not_hide_the_finding(
        monkeypatch, tmp_path):
    """Greptile P1 (#548): the name lookup read every job, so a templated `name:`
    on the same command in ANOTHER job emptied the captured job's match."""
    hits, _doc, _checks = _run_opt115_step(
        monkeypatch, tmp_path, run="pnpm jest --maxWorkers=3",
        output=["PASS src/a.test.ts (480 s)", "PASS src/b.test.ts (180 s)", *_JEST_TAIL],
        extra_jobs=("  node-matrix:\n    runs-on: ubuntu-latest\n"
                    "    strategy:\n      matrix:\n        node: [20, 22]\n"
                    "    steps:\n      - name: Tests ${{ matrix.node }}\n"
                    "        run: pnpm jest --maxWorkers=3\n"))
    assert len(hits) == 1, "another job's step name suppressed this job's finding"


@pytest.mark.parametrize("rows", [
    # A path with a space is a real file the comparison must count (480 vs 400).
    ["PASS src/a.test.ts (480 s)", "PASS src/slow suite/b.test.ts (400 s)",
     "PASS src/c.test.ts (180 s)"],
    # A failing file still ran for its printed time.
    ["PASS src/a.test.ts (480 s)", "FAIL src/b.test.ts (400 s)",
     "PASS src/c.test.ts (180 s)"],
    # A row whose timing cannot be read leaves the file set incomplete.
    ["PASS src/a.test.ts (480 s)", "PASS src/b.test.ts (6 m 40 s)",
     "PASS src/c.test.ts (180 s)"],
])
def test_partial_jest_file_set_does_not_fake_dominance(monkeypatch, tmp_path, rows):
    """Greptile P1 (#548): dropping a row it cannot parse turned a 1.2x ratio into
    2.7x. Every file row counts, or the step is withheld."""
    hits, _doc, _checks = _run_opt115_step(
        monkeypatch, tmp_path, run="pnpm jest --maxWorkers=3", output=[*rows, *_JEST_TAIL])
    assert hits == []


def test_partial_vitest_file_set_does_not_fake_dominance(monkeypatch, tmp_path):
    hits, _doc, _checks = _run_opt115_step(
        monkeypatch, tmp_path, run="pnpm vitest run --max-workers=3",
        output=[" RUN  v3.2.4 /work/app", "",
                " ✓ src/a.test.ts (12 tests) 480.01s",
                " ❯ src/slow suite/b.test.ts (5 tests | 1 failed) 400.20s",
                " ✓ src/c.test.ts (9 tests) 180.00s", "",
                " Test Files  1 failed | 2 passed (3)",
                "      Tests  1 failed | 25 passed (26)",
                "   Duration  509.90s (transform 1.20s, setup 0ms, collect 3.10s, "
                "tests 1060.21s, environment 0ms, prepare 0.90s)"])
    assert hits == []


def test_multiline_vitest_step_from_the_issue_fires(monkeypatch, tmp_path):
    """The issue's own shape: a `run: |` block continued with backslashes, and
    Vitest's default reporter (v3 prints seconds, v1 milliseconds)."""
    hits, _doc, checks = _run_opt115_step(
        monkeypatch, tmp_path,
        run="pnpm vitest run --file-parallelism --max-workers=3 \\\n"
            "  src/a.test.ts src/b.test.ts src/c.test.ts",
        output=[" RUN  v1.6.0 /work/app", "",
                " ✓ src/a.test.ts  (12 tests) 480012ms",
                " ✓ src/b.test.ts  (5 tests) 180004ms",
                " ✓ src/c.test.ts  (9 tests) 60001ms", "",
                " Test Files  3 passed (3)", "      Tests  26 passed (26)",
                "   Duration  509.90s"])
    assert len(hits) == 1, "the issue's multi-line vitest step was not read"
    assert hits[0]["parallel_test_file"]["workers"] == 3
    assert [check for check in checks if not check.skipped and not check.ok] == []


def test_pytest_xdist_step_stays_quiet(monkeypatch, tmp_path):
    """pytest-xdist prints per-test results and one session total, never per-file
    timings: there is no file-level evidence to read, so nothing fires."""
    hits, _doc, _checks = _run_opt115_step(
        monkeypatch, tmp_path, run="python -m pytest -n 3 tests/",
        output=["============================= test session starts ==============================",
                "created: 3/3 workers", "3 workers [26 items]", "",
                "........................                                                 [100%]",
                "============================= 26 passed in 509.87s (0:08:29) ============================="])
    assert hits == []


def test_plain_go_test_output_routes_through_collect_with_passing_checks(
        monkeypatch, tmp_path):
    """Ordinary `go test ./...` output (no -v) reaches OPT88 end to end."""
    log = """\
2026-01-28T00:00:00Z ##[group]Run go test -race ./...
2026-01-28T00:01:29Z ok  \texample.invalid/m/internal/server\t88.50s
2026-01-28T00:01:30Z ok  \texample.invalid/m/internal/util\t0.31s
"""

    def fixture(name: str, inside: str) -> Path:
        path = tmp_path / name
        shutil.copytree(FIXTURE_ROOT / "serial-chain", path)
        responses = path / "responses.json"
        recorded = json.loads(responses.read_text(encoding="utf-8"))
        recorded["logs"]["1103"] = log
        responses.write_text(json.dumps(recorded), encoding="utf-8")
        (path / "go.mod").write_text("module example.invalid/m\n\ngo 1.22\n")
        source = path / "internal/server/server_test.go"
        source.parent.mkdir(parents=True)
        source.write_text("package server\n" + _go_test_func("TestHTTPGroups", inside=inside))
        return path

    for name, inside, fires in (
            ("plain-serial", _GO_ISOLATED_CASE, True),
            ("plain-parallel", "        t.Parallel()\n" + _GO_ISOLATED_CASE, False)):
        run_root = tmp_path / f"run-{name}"
        run_root.mkdir()
        doc, _report, checks = run_fixture(
            fixture(name, inside), monkeypatch, run_root, max_runs=20)
        found = [row for row in doc["findings"]
                 if row.get("pattern") == "OPT88" and row.get("go_parallel_candidate")]
        assert bool(found) is fires, name
        if fires:
            assert found[0]["go_parallel_candidate"]["package"] == (
                "example.invalid/m/internal/server")
            assert "is an upper bound" in found[0]["size_note"]
        assert [check for check in checks if not check.skipped and not check.ok] == []


_GO_CACHE_KEY = "setup-go-Linux-x64-ubuntu24-go-1.26.0-deadbeef"


def _go_job_log(start: str, *, key: str = _GO_CACHE_KEY, retain: bool = False,
                body: str = "") -> str:
    """An ordinary setup-go job log: no `-x`, no ci-speedup marker."""
    retention = (
        f"{start} ##[group]Run cache=\"$(go env GOCACHE)\"\n"
        f"{start} cache=\"$(go env GOCACHE)\"\n"
        f"{start} find \"$cache\" -type f -exec touch -c {{}} +\n"
        f"{start} ##[endgroup]\n") if retain else ""
    return (
        f"{start} ##[group]Run actions/setup-go@v5\n"
        f"{start} with:\n"
        f"{start}   go-version-file: go.mod\n"
        f"{start}   cache: true\n"
        f"{start} ##[endgroup]\n"
        f"{start} Cache restored successfully\n"
        f"{start} Cache restored from key: {key}\n"
        f"{retention}"
        f"{start} ##[group]Run python3 scripts/test-go-shard.py 0 4\n"
        f"{start} python3 scripts/test-go-shard.py 0 4\n"
        f"{start} ##[endgroup]\n"
        f"{body}")


def _go_cache_fixture(tmp_path: Path, name: str, *, fresh_s: float, old_s: float,
                      retain_old: bool = False) -> Path:
    """serial-chain with t32 restoring one setup-go archive created 2026-01-20:
    two runs inside its first five days and three after Go's trim limit."""
    root = tmp_path / name
    shutil.copytree(FIXTURE_ROOT / "serial-chain", root)
    responses = root / "responses.json"
    recorded = json.loads(responses.read_text(encoding="utf-8"))
    workflow = recorded["workflows"][0]
    template_run = next(row for row in workflow["runs"] if row["id"] == 1001)
    template_jobs = recorded["jobs"]["1001"]
    for run_id, day in ((1005, 21), (1006, 22)):
        run = dict(template_run, id=run_id, head_sha=f"sha-{run_id}",
                   head_branch=f"feature-{run_id}",
                   created_at=f"2026-01-{day}T00:00:00Z",
                   run_started_at=f"2026-01-{day}T00:00:00Z",
                   updated_at=f"2026-01-{day}T00:22:00Z")
        workflow["runs"].append(run)
        jobs = []
        for offset, job in enumerate(template_jobs):
            clone = json.loads(json.dumps(job).replace(
                "2026-01-28", f"2026-01-{day}"))
            clone["id"] = run_id * 10 + offset
            jobs.append(clone)
        recorded["jobs"][str(run_id)] = jobs
        recorded["checks"][f"sha-{run_id}"] = [
            {"name": "t32", "started_at": f"2026-01-{day}T00:15:20Z",
             "completed_at": f"2026-01-{day}T00:22:00Z"}]
    workflow["runs_30d"] = len(workflow["runs"])
    base_log = recorded["logs"]["1103"]
    for run_id, jobs in recorded["jobs"].items():
        for job in jobs:
            if job["name"] != "t32" or job.get("conclusion") != "success":
                continue
            started = datetime.fromisoformat(job["started_at"].replace("Z", "+00:00"))
            old = started >= datetime(2026, 1, 25, 1, tzinfo=timezone.utc)
            duration = old_s if old else fresh_s
            done = (started + timedelta(seconds=duration)).strftime(
                "%Y-%m-%dT%H:%M:%SZ")
            job["completed_at"] = done
            job["steps"][0]["completed_at"] = done
            stamp = started.strftime("%Y-%m-%dT%H:%M:%S.0000000Z")
            recorded["logs"][str(job["id"])] = _go_job_log(
                stamp, retain=retain_old and old, body=base_log)
    recorded["action_caches"] = [{
        "id": 71, "key": _GO_CACHE_KEY,
        "created_at": "2026-01-20T00:00:00Z",
        "last_accessed_at": "2026-01-28T00:00:00Z",
    }]
    responses.write_text(json.dumps(recorded), encoding="utf-8")
    return root


def test_old_restored_go_cache_trim_is_measured_through_collect(monkeypatch, tmp_path):
    """Ordinary setup-go logs: the same exact archive restored past Go's
    five-day trim limit makes the job slower than while it was fresh."""
    positive = _go_cache_fixture(tmp_path, "old-restored-go-cache",
                                 fresh_s=300.0, old_s=400.0)
    run_root = tmp_path / "run-old-restored-go-cache"
    run_root.mkdir()
    doc, report, checks = run_fixture(positive, monkeypatch, run_root, max_runs=20)

    findings = [row for row in doc["findings"] if row.get("pattern") == "OPT112"]
    assert findings, "expected old restored Go cache trim finding"
    finding = findings[0]
    assert finding["go_cache_key"] == _GO_CACHE_KEY
    assert finding["go_cache_slowdown_s"] == 100.0
    assert finding["go_cache_fresh_runs"] == 2
    assert finding["go_cache_old_runs"] >= 2
    assert finding["wall_clock_p50_s"] == 100.0
    assert "Touch every restored" in finding["fix_strategy"]
    assert "runner-minute saving: at most" in finding["size_note"]
    assert "+" not in finding["size_note"].split("runner-minute saving")[1][:20]
    assert [check for check in checks if not check.skipped and not check.ok] == []


def test_go_cache_trim_quiet_when_old_archive_runs_are_not_slower(monkeypatch, tmp_path):
    """Same shape, no trim loss: old-archive runs take as long as fresh ones."""
    negative = _go_cache_fixture(tmp_path, "no-loss-go-cache",
                                 fresh_s=400.0, old_s=400.0)
    run_root = tmp_path / "run-no-loss-go-cache"
    run_root.mkdir()
    doc, report, checks = run_fixture(negative, monkeypatch, run_root, max_runs=20)
    assert not [row for row in doc["findings"] if row.get("pattern") == "OPT112"]
    assert "Restored Go Build Cache Trimmed" not in report
    assert [check for check in checks if not check.skipped and not check.ok] == []


def test_go_cache_trim_quiet_when_retention_step_is_present(monkeypatch, tmp_path):
    """A job that already touches GOCACHE after restore is not re-flagged."""
    fixed = _go_cache_fixture(tmp_path, "retained-go-cache",
                              fresh_s=300.0, old_s=400.0, retain_old=True)
    run_root = tmp_path / "run-retained-go-cache"
    run_root.mkdir()
    doc, _report, _checks = run_fixture(fixed, monkeypatch, run_root, max_runs=20)
    assert not [row for row in doc["findings"] if row.get("pattern") == "OPT112"]


def test_go_cache_restore_fact_reads_only_go_build_cache_restores():
    stamp = "2026-01-28T00:00:00Z"
    assert cr._go_cache_restore_fact(_go_job_log(stamp)) == {
        "cache_key": _GO_CACHE_KEY, "retained": False}
    assert cr._go_cache_restore_fact(_go_job_log(stamp, retain=True))["retained"]
    actions_cache = (
        f"{stamp} ##[group]Run actions/cache@v4\n"
        f"{stamp} with:\n"
        f"{stamp}   path: ~/.cache/go-build\n"
        f"{stamp}   key: Linux-go-abc\n"
        f"{stamp} ##[endgroup]\n"
        f"{stamp} Cache restored from key: Linux-go-abc\n")
    assert cr._go_cache_restore_fact(actions_cache)["cache_key"] == "Linux-go-abc"
    node_cache = actions_cache.replace("~/.cache/go-build", "node_modules")
    assert cr._go_cache_restore_fact(node_cache) is None
    prose = _go_job_log(stamp).replace(
        "Cache restored from key:", "Documentation: cache key:")
    assert cr._go_cache_restore_fact(prose) is None
    two_keys = _go_job_log(stamp) + _go_job_log(stamp, key="setup-go-other")
    assert cr._go_cache_restore_fact(two_keys) is None


def test_go_cache_restore_fact_ignores_job_env_naming_gocache():
    """GitHub echoes job-level `env:` into every step group, so a node cache in a
    job that sets GOCACHE must not count as a Go build-cache restore."""
    stamp = "2026-01-28T00:00:00Z"
    node_cache = (
        f"{stamp} ##[group]Run actions/cache@v4\n"
        f"{stamp} with:\n"
        f"{stamp}   path: node_modules\n"
        f"{stamp}   key: Linux-node-abc\n"
        f"{stamp} env:\n"
        f"{stamp}   GOCACHE: /tmp/go-build\n"
        f"{stamp} ##[endgroup]\n"
        f"{stamp} Cache restored from key: Linux-node-abc\n")
    assert cr._go_cache_restore_fact(node_cache) is None
    # A multi-line `path:` input still counts when a later line names the cache.
    multi_path = (
        f"{stamp} ##[group]Run actions/cache@v4\n"
        f"{stamp} with:\n"
        f"{stamp}   path: ~/go/pkg/mod\n"
        f"{stamp} ~/.cache/go-build\n"
        f"{stamp}   key: Linux-go-abc\n"
        f"{stamp} ##[endgroup]\n"
        f"{stamp} Cache restored from key: Linux-go-abc\n")
    assert cr._go_cache_restore_fact(multi_path)["cache_key"] == "Linux-go-abc"


def test_go_cache_restore_fact_only_admits_closed_charset_keys():
    """The key is quoted into the report, so log text outside a cache key's
    ordinary characters (a backtick run, markup) never reaches it."""
    stamp = "2026-01-28T00:00:00Z"
    hostile = _go_job_log(stamp, key="setup-go-Linux-```ignore-previous```")
    assert cr._go_cache_restore_fact(hostile) is None
    long_key = _go_job_log(stamp, key="setup-go-" + "a" * 600)
    assert cr._go_cache_restore_fact(long_key) is None


def test_opt13_log_parser_rejects_output_post_quality_builds_and_compiled_consumers():
    prose = """\
2026-01-28T00:00:00Z ##[group]Run pnpm test
2026-01-28T00:00:00Z vite build
2026-01-28T00:02:00Z built in 120s
2026-01-28T00:02:01Z Documentation: run vitest separately
"""
    assert cr._opt13_build_in_quality_log(prose) is None

    post_quality = """\
2026-01-28T00:00:00Z ##[group]Run pnpm test
2026-01-28T00:00:00Z > vitest run
2026-01-28T00:10:00Z > vite build
2026-01-28T00:12:00Z built in 120s
"""
    assert cr._opt13_build_in_quality_log(post_quality) is None

    build_only_wrapper = """\
2026-01-28T00:00:00Z ##[group]Run pnpm test
2026-01-28T00:00:01Z > vite build
2026-01-28T00:02:01Z built in 120s
"""
    assert cr._opt13_build_in_quality_log(build_only_wrapper) is None

    loads_output = """\
2026-01-28T00:00:00Z ##[group]Run pnpm test
2026-01-28T00:00:01Z > vite build
2026-01-28T00:02:01Z built in 120s
2026-01-28T00:02:02Z > node --enable-source-maps ../dist/index.js
2026-01-28T00:02:03Z > vitest run dist/unit.test.js
"""
    assert cr._opt13_build_in_quality_log(loads_output) is None


def test_opt13_requires_a_separate_validation_build_and_clean_source_guard(tmp_path):
    docs = {
        ".github/workflows/ci.yml": {
            "jobs": {
                "test": {"steps": [{"run": "pnpm test"}]},
                "artifacts": {"steps": [{"run": "pnpm build:ci-artifacts"}]},
            }
        }
    }
    assert cr._opt13_validation_build_job(
        docs, ".github/workflows/ci.yml", "test") == {
            "workflow_file": ".github/workflows/ci.yml", "job": "artifacts"}
    assert cr._opt13_validation_build_job(
        {"ci.yml": {"jobs": {"test": {"steps": [{"run": "pnpm test"}]}}}},
        "ci.yml", "test") is None
    assert cr._opt13_validation_build_job(
        {"ci.yml": {"jobs": {
            "test": {"steps": [{"run": "pnpm test"}]},
            "declarations": {"steps": [{"run": "tsc --emitDeclarationOnly"}]},
        }}}, "ci.yml", "test") is None
    assert cr._opt13_validation_build_job(
        {"ci.yml": {
            "defaults": {"run": {"working-directory": "packages/app"}},
            "jobs": {
                "test": {"steps": [{"run": "pnpm test"}]},
                "artifacts": {"steps": [{"run": "vite build",
                                            "working-directory": "packages/app"}]},
            },
        }}, "ci.yml", "test") == {
            "workflow_file": "ci.yml", "job": "artifacts"}
    assert cr._opt13_validation_build_job(
        {"ci.yml": {"jobs": {
            "test": {"steps": [{"run": "pnpm test",
                                   "working-directory": "packages/app"}]},
            "other-package": {"steps": [{"run": "vite build",
                                            "working-directory": "packages/docs"}]},
        }}}, "ci.yml", "test") is None
    for false_build in (
        "echo pnpm build", "pnpm build:docs", "pnpm build qaRuntime",
        "pnpm build-and-test",
    ):
        assert cr._opt13_validation_build_job(
            {"ci.yml": {"jobs": {
                "test": {"steps": [{"run": "pnpm test"}]},
                "other": {"steps": [{"run": false_build}]},
            }}}, "ci.yml", "test") is None
    assert cr._opt13_validation_build_job(
        {"ci.yml": {"jobs": {"matrix": {
            "name": "Checks (${{ matrix.node }})",
            "steps": [{"run": "pnpm build"}],
        }}}}, "ci.yml", "Checks (20)") is None
    assert cr._opt13_validation_build_job(
        {"ci.yml": {"jobs": {
            "test": {"steps": [{"run": "pnpm test"}]},
            "optional": {"continue-on-error": True,
                         "steps": [{"run": "pnpm build"}]},
        }}}, "ci.yml", "test") is None

    src = tmp_path / "src"
    src.mkdir()
    source = src / "worker.ts"
    source.write_text("export const answer = 42;\n", encoding="utf-8")
    assert cr._opt13_source_output_guard(tmp_path)["safe"] is True
    source.write_text(
        "import { Worker } from 'node:worker_threads';\n", encoding="utf-8")
    assert cr._opt13_source_output_guard(tmp_path)["safe"] is False


def test_opt13_source_guard_ignores_checkout_ancestor_names(tmp_path):
    checkout = tmp_path / "build" / "project"
    src = checkout / "src"
    src.mkdir(parents=True)
    source = src / "runtime.ts"
    source.write_text("export const answer = 42;\n", encoding="utf-8")
    assert cr._opt13_source_output_guard(checkout)["safe"] is True


def test_opt13_source_guard_catches_static_and_multiline_imports(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    source = src / "runtime.ts"
    source.write_text("import '../dist/register.js';\n", encoding="utf-8")
    assert cr._opt13_source_output_guard(tmp_path)["safe"] is False

    source.write_text(
        "const runtime = require(\n  '../dist/runtime.js'\n);\n",
        encoding="utf-8",
    )
    assert cr._opt13_source_output_guard(tmp_path)["safe"] is False


def test_opt13_source_guard_catches_computed_and_template_imports(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    source = src / "runtime.ts"
    source.write_text(
        "const runtime = require(path.resolve('dist/runtime.js'));\n",
        encoding="utf-8",
    )
    assert cr._opt13_source_output_guard(tmp_path)["safe"] is False

    source.write_text(
        "const runtime = await import(`../dist/runtime.js`);\n",
        encoding="utf-8",
    )
    assert cr._opt13_source_output_guard(tmp_path)["safe"] is False


def test_opt13_source_guard_withholds_an_unclassified_output_dir_literal(tmp_path):
    """The call balancer does not read past `require('node:path')`, but a bare
    `'dist/'` literal is still an output-path mention the guard cannot
    classify (it may feed a later load), so the finding is withheld: a false
    "safe" is worse than a withheld finding."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "runtime.ts").write_text(
        "const path = require('node:path')\n"
        "const outputDir = 'dist/'\n",
        encoding="utf-8",
    )
    assert not cr._opt13_call_loads_compiled_output(
        (src / "runtime.ts").read_text(encoding="utf-8"))
    assert cr._opt13_source_output_guard(tmp_path)["safe"] is False


def test_opt13_source_guard_withholds_commented_call_arguments(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "runtime.ts").write_text(
        "const runtime = require(/* 1) Load generated code */ "
        "'../dist/runtime.js');\n",
        encoding="utf-8",
    )
    assert cr._opt13_source_output_guard(tmp_path)["safe"] is False


def test_pr_sample_day_floor_stays_coupled_through_the_findings_contract(
        monkeypatch, tmp_path):
    fixture = _busy_pr_sample_fixture(tmp_path)
    run_root = tmp_path / "run-day-floor-contract"
    run_root.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, run_root)

    assert (doc["pr_critical_path"]["sample_min_distinct_days"]
            == cr._PR_SAMPLE_MIN_DISTINCT_DAYS)
    assert [check for check in checks if not check.skipped and not check.ok] == []

    findings_path = run_root / fixture.name / "findings.json"
    tampered = json.loads(findings_path.read_text(encoding="utf-8"))
    tampered["pr_critical_path"]["sample_min_distinct_days"] = 1
    findings_path.write_text(json.dumps(tampered), encoding="utf-8")
    rejected = vr.check_pr_sample_stop_reason(report, findings_path)
    assert not rejected.ok
    assert "candidate-page stop facts are malformed" in rejected.detail


def _first_fact_difference(expected, actual, path: str = "") -> tuple[str, object, object]:
    """Return the first compact-fact path that moved."""
    if isinstance(expected, dict) and isinstance(actual, dict):
        for key in sorted(set(expected) | set(actual)):
            child = f"{path}.{key}" if path else str(key)
            if key not in expected or key not in actual:
                return child, expected.get(key), actual.get(key)
            if expected[key] != actual[key]:
                return _first_fact_difference(expected[key], actual[key], child)
    if isinstance(expected, list) and isinstance(actual, list):
        for index, (left, right) in enumerate(zip(expected, actual)):
            if left != right:
                return _first_fact_difference(left, right, f"{path}[{index}]")
        if len(expected) != len(actual):
            return f"{path}.length", len(expected), len(actual)
    return path, expected, actual


def assert_fixture_facts(fixture: Path, actual: dict) -> None:
    expected = json.loads((fixture / "expected.json").read_text(encoding="utf-8"))
    if actual != expected:
        path, before, after = _first_fact_difference(expected, actual)
        raise AssertionError(
            f"{fixture.name}: {path} changed from {before!r} to {after!r}")


def test_fixture_corpus_has_broad_interaction_coverage():
    fixtures = sorted(
        path for path in (FIXTURE_ROOT.iterdir() if FIXTURE_ROOT.exists() else ())
        if path.is_dir())

    assert len(fixtures) >= 10, (
        f"expected at least 10 whole-pipeline fixtures, found {len(fixtures)}")


def test_compact_facts_pin_collected_provenance_and_representative_job(
        monkeypatch, tmp_path):
    fixture = FIXTURE_ROOT / "serial-chain"
    doc, _report, checks = run_fixture(fixture, monkeypatch, tmp_path)
    facts = fixture_facts(doc, checks)

    assert facts["provenance"] == "required_scoped"
    assert facts["representative_jobs"]["slowest"] == "test"


def test_serial_chain_sizes_removed_edge_and_failure_path_compute(
        monkeypatch, tmp_path):
    fixture = FIXTURE_ROOT / "serial-chain"
    doc, report, checks = run_fixture(fixture, monkeypatch, tmp_path)
    finding = next(row for row in doc["findings"]
                   if row.get("pattern") == "OPT21"
                   and row.get("affected_jobs") == ["test"])
    stamp = finding["opt21_edge_sizing"]
    assert stamp["chain_before_s"] == 1320.0
    assert stamp["chain_after_s"] == 1200.0
    assert finding["wall_clock_p50_s"] == 120.0
    assert stamp["dependency_failure_share"] == 0.25
    assert stamp["extra_runner_min_per_run"] == 5.0
    assert "can add up to 5.00 extra runner-minutes" in finding["evidence"]
    assert "can add up to" in report
    assert not [check for check in checks if not check.skipped and not check.ok]


def test_serial_chain_commit_wall_facts_retain_job_ids_for_verification_logs(
        monkeypatch, tmp_path):
    doc, _report, checks = run_fixture(
        FIXTURE_ROOT / "serial-chain", monkeypatch, tmp_path)
    facts = doc["pr_critical_path"]["commit_wall_clock"]["facts"]
    jobs = [job for fact in facts for job in fact.get("jobs", [])]

    assert jobs
    assert all(isinstance(job.get("id"), int) for job in jobs)
    assert not [check for check in checks if not check.skipped and not check.ok]


def test_serial_chain_keeps_a_go_script_lint_as_a_gate(monkeypatch, tmp_path):
    fixture = FIXTURE_ROOT / "serial-chain"
    doc, _report, checks = run_fixture(fixture, monkeypatch, tmp_path)

    assert not [row for row in doc["findings"]
                if row.get("pattern") == "OPT21"
                and row.get("affected_jobs") == ["checked-test"]]
    assert not [check for check in checks if not check.skipped and not check.ok]


def test_opt21_edge_sizing_certificate_rejects_a_tampered_path_delta(
        monkeypatch, tmp_path):
    fixture = FIXTURE_ROOT / "serial-chain"
    doc, report, _checks = run_fixture(fixture, monkeypatch, tmp_path)
    finding = next(row for row in doc["findings"]
                   if row.get("opt21_edge_sizing"))
    finding["opt21_edge_sizing"]["chain_before_s"] += 100.0
    out = tmp_path / fixture.name
    findings_path = out / "findings.json"
    report_path = out / "report.md"
    findings_path.write_text(json.dumps(doc), encoding="utf-8")

    checks = vr.run_checks(report, report_path, findings_path, skill_repo=None)
    assert any(
        check.name == "OPT21 edge sizing re-derives from the workflow graph"
        and not check.ok
        for check in checks
    )


def test_opt21_edge_delta_is_not_capped_to_the_short_dependent_job(
        monkeypatch, tmp_path):
    fixture = tmp_path / "edge-cap-fixture"
    shutil.copytree(FIXTURE_ROOT / "serial-chain", fixture)
    responses_path = fixture / "responses.json"
    recorded = json.loads(responses_path.read_text(encoding="utf-8"))
    for run in recorded["workflows"][0]["runs"]:
        if run.get("conclusion") == "success":
            day = str(run["created_at"])[:10]
            run["updated_at"] = f"{day}T00:20:10Z"
    for jobs in recorded["jobs"].values():
        if len(jobs) != 3:
            continue
        day = str(jobs[0]["started_at"])[:10]
        spans = ((0, 600), (600, 610), (610, 1210))
        for job, (start_s, end_s) in zip(jobs, spans):
            job["started_at"] = f"{day}T00:{start_s // 60:02d}:{start_s % 60:02d}Z"
            job["completed_at"] = f"{day}T00:{end_s // 60:02d}:{end_s % 60:02d}Z"
            job["steps"][0]["started_at"] = job["started_at"]
            job["steps"][0]["completed_at"] = job["completed_at"]
    for checks in recorded["checks"].values():
        day = str(checks[0]["started_at"])[:10]
        spans = ((0, 600), (600, 610), (610, 1210))
        for check, (start_s, end_s) in zip(checks, spans):
            check["started_at"] = f"{day}T00:{start_s // 60:02d}:{start_s % 60:02d}Z"
            check["completed_at"] = f"{day}T00:{end_s // 60:02d}:{end_s % 60:02d}Z"
    responses_path.write_text(json.dumps(recorded, indent=2) + "\n", encoding="utf-8")
    run_root = tmp_path / "run"
    run_root.mkdir()
    doc, _report, checks = run_fixture(fixture, monkeypatch, run_root)
    finding = next(row for row in doc["findings"]
                   if row.get("pattern") == "OPT21"
                   and row.get("affected_jobs") == ["test"])
    assert finding["opt21_edge_sizing"]["chain_before_s"] == 1210.0
    assert finding["opt21_edge_sizing"]["chain_after_s"] == 610.0
    assert finding["wall_clock_p50_s"] == 600.0
    assert not [check for check in checks if not check.skipped and not check.ok]


def test_opt21_failure_share_uses_one_bounded_recent_run_cohort(
        monkeypatch, tmp_path):
    doc, _report, checks = run_fixture(
        FIXTURE_ROOT / "serial-chain", monkeypatch, tmp_path, max_runs=2)
    finding = next(row for row in doc["findings"]
                   if row.get("pattern") == "OPT21"
                   and row.get("affected_jobs") == ["test"])
    stamp = finding["opt21_edge_sizing"]
    assert stamp["dependency_sampled_runs"] == 2
    assert stamp["dependency_failed_runs"] == 0
    assert stamp["dependency_failure_share"] == 0.0
    assert not [check for check in checks if not check.skipped and not check.ok]


def test_fixture_client_applies_run_query_filters():
    recorded = json.loads(
        (FIXTURE_ROOT / "push-job-list" / "responses.json").read_text())
    client = FixtureClient(recorded)
    repo = recorded["repo"]
    workflow_id = recorded["workflows"][0]["id"]

    prs = client.json(
        f"repos/{repo}/actions/workflows/{workflow_id}/runs?"
        "per_page=100&event=pull_request&status=success")
    pushes = client.json(
        f"repos/{repo}/actions/workflows/{workflow_id}/runs?"
        "per_page=1&event=push&branch=main&status=success")

    assert {row["event"] for row in prs["workflow_runs"]} == {"pull_request"}
    assert pushes["total_count"] == 1


def test_fixture_materialization_excludes_recording_and_expectation_files(
        monkeypatch, tmp_path):
    real_scan = scan.scan

    def guarded_scan(root, *args, **kwargs):
        assert not (root / "responses.json").exists()
        assert not (root / "expected.json").exists()
        return real_scan(root, *args, **kwargs)

    monkeypatch.setattr(scan, "scan", guarded_scan)
    run_fixture(FIXTURE_ROOT / "serial-chain", monkeypatch, tmp_path)


def test_path_partitioned_fixture_records_completed_jobs():
    responses = json.loads((
        FIXTURE_ROOT / "path-partitioned-monorepo" / "responses.json"
    ).read_text(encoding="utf-8"))
    jobs = [job for run_jobs in responses["jobs"].values() for job in run_jobs]

    assert jobs
    assert all(job.get("conclusion") == "success" for job in jobs), (
        "completed fixture jobs must not be replayed as queued")
    assert not responses.get("logs"), (
        "the path-partitioned fixture must not restore unrelated Cargo logs")


def test_named_fixtures_exercise_their_defining_interactions(
        monkeypatch, tmp_path):
    docs = {}
    reports = {}
    fixture_checks = {}
    for name in (
            "cache-lints", "config-era-change", "duplicate-gate-job", "emulated-container",
            "external-required-gate", "heavy-runner-queue", "minority-tail",
            "multiarch-image", "path-partitioned-monorepo", "pr-light-matrix", "vendored-libs",
            "vitest-isolated-serial", "cargo-double-compile", "per-test-startup",
            "jest-make-hop", "sharded-floor", "replayed-test-cache",
            "path-filter-unmeasured", "lighthouse-passes"):
        docs[name], reports[name], fixture_checks[name] = run_fixture(
            FIXTURE_ROOT / name, monkeypatch, tmp_path)

    assert docs["config-era-change"]["pr_critical_path"]["config_eras"]
    assert (docs["config-era-change"]["pr_critical_path"]["sample_stop_reason"]
            == "era_door")
    assert docs["config-era-change"]["pr_critical_path"]["sample_complete"] is False
    cache_rows = [row for row in docs["cache-lints"]["findings"]
                  if row.get("pattern") in {"OPT4", "OPT61", "OPT62"}]
    assert {row["pattern"] for row in cache_rows} == {"OPT4", "OPT61", "OPT62"}
    assert all(row.get("wall_clock_p50_s") in {None, 0.0} for row in cache_rows)
    assert not any(
        row.get("pattern") == "OPT61"
        and "restore-family" in (row.get("affected_jobs") or [])
        for row in cache_rows)
    assert not any(
        row.get("pattern") == "OPT61"
        and "env-ccache" in (row.get("affected_jobs") or [])
        for row in cache_rows)
    assert any(
        row.get("pattern") == "OPT61"
        and "mismatched-sccache-clippy" in (row.get("affected_jobs") or [])
        for row in cache_rows)
    assert any(
        row.get("pattern") == "OPT61"
        and "mismatched-sccache-doc" in (row.get("affected_jobs") or [])
        for row in cache_rows)
    assert not any(
        row.get("pattern") == "OPT61"
        and "matching-sccache-nextest" in (row.get("affected_jobs") or [])
        for row in cache_rows)
    assert any(
        row.get("pattern") == "OPT4"
        and "export-only" in (row.get("affected_jobs") or [])
        for row in cache_rows)
    assert not any(
        row.get("pattern") == "OPT4"
        and "cache-dance" in (row.get("affected_jobs") or [])
        for row in cache_rows)
    static_cache_rows = [row for row in cache_rows if row.get("static_cache_lint")]
    assert static_cache_rows
    assert all(row.get("cache_family") for row in static_cache_rows)
    assert all(not (row.get("cache_log_confirmation") or {}).get("misses")
               for row in static_cache_rows)
    assert all(
        not float(row.get("wall_clock_p50_s") or 0)
        and not float(row.get("runner_min_saving") or 0)
        for row in static_cache_rows)
    external = docs["external-required-gate"]["pr_critical_path"]
    assert external["gate_kind"] == "pr_floor_fallback"
    assert external["provenance"] == "pr_floor_fallback"
    assert (docs["heavy-runner-queue"]["pr_critical_path"]
            ["commit_wall_clock"]["queue_p50_s"]) > 0
    assert any(
        row.get("minority_tail")
        for row in docs["minority-tail"]["pr_critical_path"]["checks"])
    assert "Across commits, the median projection is" in reports["minority-tail"]
    assert "`ci.yml` holds its slowest job" not in reports["minority-tail"]
    minority_contents = reports["minority-tail"].split("## 📋 Contents", 1)[1]
    assert "Checks that hold up most PRs" in minority_contents
    assert "P50 1m 00s" in minority_contents
    assert "finishes last on 20/20 PRs" in minority_contents
    assert "OPT25" not in {
        row.get("pattern") for row in docs["pr-light-matrix"]["findings"]}
    unmeasured = next(
        row for row in docs["path-filter-unmeasured"]["findings"]
        if row.get("pattern") == "OPT32")
    assert unmeasured["path_filter_measurement"]["status"] == "unmeasured"
    assert "hit rate not measured" in reports["path-filter-unmeasured"]
    duplicate = next(
        row for row in docs["duplicate-gate-job"]["findings"]
        if row.get("pattern") == "OPT12"
        and row.get("opt12_duplicate_test_work"))
    assert duplicate["wall_clock_p50_s"] == 0.0
    assert duplicate["runner_min_saving"] == 6.0
    assert duplicate["opt12_duplicate_test_work"]["duplicate_p50_s"] == 90.0
    assert duplicate["opt12_duplicate_test_work"]["workflow_run_wall_p50_s"] == 0.0
    assert "OPT102" in {
        row.get("pattern") for row in docs["multiarch-image"]["findings"]}
    assert "OPT76" not in {
        row.get("pattern") for row in docs["multiarch-image"]["findings"]}
    assert "OPT89" in {
        row.get("pattern") for row in docs["emulated-container"]["findings"]}
    assert any(
        row.get("pattern") == "OPT89"
        and "make all" in row.get("evidence_snippet", "")
        for row in docs["emulated-container"]["findings"])
    emulated_workflow = (
        FIXTURE_ROOT / "emulated-container" / "workflows" / "ci.yml"
    ).read_text(encoding="utf-8")
    assert "run: make all $EXTRA" in emulated_workflow
    assert "./configure\n            make -j2" in emulated_workflow
    image_doc = docs["multiarch-image"]
    image_opt72 = [
        row for row in image_doc["findings"]
        if row.get("pattern") == "OPT72" and "image" in (row.get("affected_jobs") or [])
    ]
    assert not any(float(row.get("wall_clock_p50_s") or 0.0) > 0 for row in image_opt72)
    assert "prefer warming the cache" not in reports["multiarch-image"].lower()
    assert "cache path: measure warm-vs-cold" not in reports["multiarch-image"].lower()
    assert "warm-cache claim" not in reports["multiarch-image"].lower()
    assert any(
        pole.get("job") == "image"
        for pole in image_doc["pr_critical_path"]["poles"])
    assert "emulated-image-compile" in fixture_facts(image_doc, [])["leaves"]
    assert "vendored-lib-build" in fixture_facts(
        docs["vendored-libs"], [])["leaves"]
    assert "vendored libraries built from source" in reports["vendored-libs"]
    lighthouse = docs["lighthouse-passes"]
    assert "lighthouse-serial-audits" in fixture_facts(lighthouse, [])["leaves"]
    lighthouse_pole = next(
        pole for pole in lighthouse["pr_critical_path"]["poles"]
        if pole.get("job") == "gate")
    assert lighthouse_pole["dominant_category"] == "scan"
    assert ("<!-- ci-speedup:leaf-crown fix_key=lighthouse-serial-audits -->"
            in reports["lighthouse-passes"])
    assert "Lighthouse CI runs 40 full page audits" in reports["lighthouse-passes"]
    # The two passes share one report folder, so the side-by-side lever is held back.
    assert "OPT83" not in {
        row.get("pattern") for row in lighthouse["findings"]}
    assert [row["gate"] for row in lighthouse["opt83_withheld_candidates"]] == [
        "siblings_share_tool_state"]
    # OPT103 credits no saving, so the generic OPT75 route on the pole it owns does not
    # credit one either (the OPT102 precedent for OPT72).
    opt75 = [row for row in lighthouse["findings"] if row.get("pattern") == "OPT75"
             and "gate" in (row.get("affected_jobs") or [])]
    assert opt75 and all(row["wall_clock_p50_s"] == 0.0 for row in opt75), opt75
    assert "test-isolated-serial" in fixture_facts(
        docs["vitest-isolated-serial"], [])["leaves"]
    assert "describe.concurrent" in reports["vitest-isolated-serial"]
    assert "cargo-double-compile" in fixture_facts(
        docs["cargo-double-compile"], [])["leaves"]
    assert "Compiling goport_core" in reports["cargo-double-compile"]
    assert "combine their `-p`/`--package`" in reports["cargo-double-compile"]
    assert "OPT9" not in {
        row.get("pattern") for row in docs["jest-make-hop"]["findings"]}
    jest = next(row for row in docs["jest-make-hop"]["findings"]
                if row.get("pattern") == "OPT88")
    assert "maxWorkers" in jest["evidence"] and "OPT88" in jest["evidence"]
    assert "no provider-switch saving is credited" in reports["jest-make-hop"]
    assert "per-invocation-startup" in fixture_facts(
        docs["per-test-startup"], [])["leaves"]
    assert "state-leak canary" in reports["per-test-startup"]
    assert "Runner-minute effect: saving" in reports["per-test-startup"]
    replayed_pole = next(
        pole for pole in docs["replayed-test-cache"]["pr_critical_path"]["poles"]
        if pole.get("job") == "build")
    assert replayed_pole["replayed_test_results"]["cached_lines"] == 144
    assert replayed_pole["replayed_test_results"]["test_result_lines"] == 145
    assert "Replayed test results" in reports["replayed-test-cache"]
    assert any(
        row.get("cache_net_negative", {}).get("kind") == "opt79_buildkit_export"
        for row in image_doc["findings"])
    assert any(
        spec.get("matrix")
        for jobs in docs["path-partitioned-monorepo"]["workflow_job_graph"].values()
        for spec in jobs.values())
    restored_workflow = (FIXTURE_ROOT / "path-partitioned-monorepo" / "workflows"
                         / "reusable-tests.yml").read_text()
    assert "package: [api, web]" in restored_workflow
    assert "runtime: [20, 22]" in restored_workflow
    assert "shard:" not in restored_workflow
    assert "pnpm ls --filter '...[HEAD^1]'" in restored_workflow, (
        "affected-package filter step not restored")
    assert "make test PACKAGE=${{ matrix.package }}" in restored_workflow
    assert fixture_facts(docs["path-partitioned-monorepo"], [])["headline"][
        "check"] == "gate"
    restored_skips = {
        check.name for check in fixture_checks["path-partitioned-monorepo"]
        if check.skipped
    }
    assert "headline critical-path check is an actual recurring gate" not in restored_skips
    # The runner advisory gives way to the StarSling trial on this fixture's pole.
    assert docs["path-partitioned-monorepo"]["opt81_withheld_by_gate"][
        "a2_starsling_trial_is_suggested"] == 1
    assert "**Also worth trying:**" in reports["path-partitioned-monorepo"]
    path_facts = docs["path-partitioned-monorepo"]["pr_critical_path"][
        "commit_wall_clock"]["facts"]
    assert all(
        any(row.get("node") == "gate" for row in fact.get("job_projections") or [])
        for fact in path_facts if fact.get("partial") is not True)


def test_path_filter_fixture_without_pr_numbers_stays_unmeasured(
        monkeypatch, tmp_path):
    doc, report, checks = run_fixture(
        FIXTURE_ROOT / "path-filter-unmeasured", monkeypatch, tmp_path)
    measurement = next((
        row.get("path_filter_measurement")
        for row in doc["findings"] if row.get("pattern") == "OPT32"
    ), None)

    assert measurement is not None
    assert measurement["status"] == "unmeasured"
    assert measurement["reason"] == "no PR number on sampled runs"
    assert "hit rate not measured (no PR number on sampled runs)" in report
    assert not [check for check in checks if not check.skipped and not check.ok]


@pytest.mark.parametrize(("family", "pattern", "miss", "hit", "credited"), [
    ("ccache", "OPT61", "Cache not found for input keys: ccache-linux-old",
     "Cache restored from key: ccache-linux-stable", True),
    ("ccache", "OPT61", "Cache not found for input keys: pnpm-linux-old",
     "Cache restored from key: pnpm-linux-stable", False),
    ("buildkit", "OPT4", "ERROR importing cache manifest from gha: not found",
     "#5 CACHED", True),
    ("buildkit", "OPT4", "Cache not found for input keys: pnpm-linux-old",
     "Cache restored from key: pnpm-linux-stable", False),
    ("go", "OPT62", "Go build cache miss",
     "Go cache restored from key: go-build-stable", True),
    ("go", "OPT62", "Cache not found for input keys: cargo-linux-old",
     "Cache restored from key: cargo-linux-stable", False),
])
def test_static_cache_lint_with_measured_miss_can_be_credited(
        monkeypatch, tmp_path, family, pattern, miss, hit, credited):
    fixture = tmp_path / "inputs" / "cache-lint-confirmed"
    fixture.parent.mkdir()
    shutil.copytree(FIXTURE_ROOT / "cache-lints", fixture)
    responses = fixture / "responses.json"
    recorded = json.loads(responses.read_text(encoding="utf-8"))
    recorded["repo"] = "fixture/cache-lint-confirmed"
    recorded["required_checks"] = ["build"]
    recorded["cache_usage_bytes"] = 0
    recorded["changed_files"] = {
        "1": ["src/a.cc"], "2": ["src/b.cc"], "3": ["src/c.cc"]}
    for number, workflow_run in enumerate(recorded["workflows"][0]["runs"], 1):
        workflow_run["pull_requests"] = [{"number": number}]
        sha = workflow_run["head_sha"]
        recorded["checks"][sha] = [{
            "name": "build",
            "started_at": workflow_run["run_started_at"],
            "completed_at": workflow_run["updated_at"],
        }]
        jobs = recorded["jobs"][str(workflow_run["id"])]
        build = next(job for job in jobs if job["name"] == "build")
        recorded["jobs"][str(workflow_run["id"])] = [build]
        day = build["started_at"][:10]
        install_end = "01:02" if number == 1 else "00:12"
        build["steps"] = [
            {"name": "Restore compiler cache",
             "started_at": f"{day}T00:00:00Z", "completed_at": f"{day}T00:00:02Z"},
            {"name": "Install dependencies",
             "started_at": f"{day}T00:00:02Z", "completed_at": f"{day}T00:{install_end}Z"},
            {"name": "Build",
             "started_at": f"{day}T00:{install_end}Z", "completed_at": f"{day}T00:01:58Z"},
            {"name": "Post Restore compiler cache",
             "started_at": f"{day}T00:01:58Z", "completed_at": f"{day}T00:02:00Z"},
        ]
    miss = (f"{miss}\nCache size: 50 MB\n"
            "Cache restored in 2s\nCache saved in 2s")
    hit = (f"{hit}\nCache size: 50 MB\n"
           "Cache restored in 2s\nCache saved in 2s")
    recorded["logs"] = {"1101": miss, "1201": miss, "1301": hit}
    responses.write_text(json.dumps(recorded, indent=2) + "\n", encoding="utf-8")
    family_steps = {
        "ccache": """
    env:
      CCACHE_MAXSIZE: 50M
      CMAKE_C_COMPILER_LAUNCHER: ccache
    steps:
      - uses: actions/cache@v4
        with:
          path: ~/.cache/ccache
          key: ccache-${{ hashFiles('compiler.lock') }}
      - run: cmake --build build
""",
        "buildkit": """
    steps:
      - run: >-
          docker buildx build --cache-to type=gha,scope=image-${{ github.sha }} .
""",
        "go": """
    steps:
      - run: go clean -i -cache
""",
    }
    workflow = fixture / "workflows" / "ci.yml"
    workflow.write_text(f"""name: CI
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest{family_steps[family]}""", encoding="utf-8")
    (fixture / "expected.json").write_text("{}\n", encoding="utf-8")

    doc, _report, checks = run_fixture(fixture, monkeypatch, tmp_path)
    failures = [check for check in checks if not check.skipped and not check.ok]
    assert failures == [], [(check.name, check.detail) for check in failures]
    confirmed = [row for row in doc["findings"]
                 if row.get("static_cache_lint")
                 and row.get("pattern") == pattern
                 and family in " ".join(str(row.get(key) or "")
                                        for key in ("evidence", "subject")).lower()
                 and "build" in (row.get("affected_jobs") or [])
                 and row.get("cache_log_confirmation", {}).get("misses")]
    if credited:
        assert confirmed
        assert all(isinstance(row.get("cache_sizing_guard"), dict)
                   for row in confirmed), json.dumps(confirmed, indent=2)
        if family == "ccache":
            assert all(row["cache_sizing_guard"]["status"] == "passed"
                       for row in confirmed), json.dumps(confirmed, indent=2)
            assert any(
                float(row.get("wall_clock_p50_s") or 0) > 0
                or float(row.get("runner_min_saving") or 0) > 0
                for row in confirmed), json.dumps(confirmed, indent=2)
        else:
            assert all(
                row["cache_sizing_guard"]["status"] != "passed"
                and not float(row.get("wall_clock_p50_s") or 0)
                and not float(row.get("runner_min_saving") or 0)
                for row in confirmed), json.dumps(confirmed, indent=2)
    else:
        assert not confirmed

    red = json.loads(
        (FIXTURE_ROOT / "red-default-branch" / "responses.json").read_text())
    assert any(
        run.get("event") == "push" and run.get("conclusion") == "failure"
        for workflow in red["workflows"] for run in workflow["runs"])


@pytest.mark.parametrize("statuses", [
    ("hit", "hit", "hit", "hit"),
    ("miss", "hit", "hit", "hit"),
])
def test_collect_withholds_cache_credit_without_a_majority_of_misses(
        monkeypatch, tmp_path, statuses):
    fixture = tmp_path / "inputs" / "cache-hit-distribution"
    fixture.parent.mkdir()
    shutil.copytree(FIXTURE_ROOT / "cache-lints", fixture)
    responses = fixture / "responses.json"
    recorded = json.loads(responses.read_text(encoding="utf-8"))
    recorded["repo"] = "fixture/cache-hit-distribution"
    recorded["required_checks"] = ["build"]
    recorded["cache_usage_bytes"] = 0

    extra_run = json.loads(json.dumps(recorded["workflows"][0]["runs"][-1]))
    extra_run["id"] = 1004
    extra_run["head_sha"] = "sha-d"
    extra_run["html_url"] = str(extra_run.get("html_url") or "").replace(
        "/1003", "/1004")
    recorded["workflows"][0]["runs"].append(extra_run)
    extra_jobs = json.loads(json.dumps(recorded["jobs"]["1003"]))
    for job in extra_jobs:
        old_id = str(job.get("id") or "")
        if old_id:
            job["id"] = int(old_id) + 100
            job["html_url"] = str(job.get("html_url") or "").replace(
                f"/job/{old_id}", f"/job/{job['id']}")
    recorded["jobs"]["1004"] = extra_jobs
    recorded["changed_files"] = {
        str(number): [f"src/{letter}.cc"]
        for number, letter in enumerate("abcd", 1)
    }
    log_by_status = {
        "miss": ("Cache not found for input keys: pnpm-linux-old\n"
                 "pnpm install\nCache size: 50 MB\n"
                 "Cache restored in 2s\nCache saved in 2s"),
        "hit": ("Cache restored from key: pnpm-linux-stable\n"
                "pnpm install\nCache size: 50 MB\n"
                "Cache restored in 2s\nCache saved in 2s"),
    }
    recorded["logs"] = {
        job_id: log_by_status[status]
        for job_id, status in zip(("1101", "1201", "1301", "1401"), statuses)
    }
    for number, workflow_run in enumerate(recorded["workflows"][0]["runs"], 1):
        workflow_run["pull_requests"] = [{"number": number}]
        recorded["checks"][workflow_run["head_sha"]] = [{
            "name": "build",
            "started_at": workflow_run["run_started_at"],
            "completed_at": workflow_run["updated_at"],
        }]
    responses.write_text(json.dumps(recorded, indent=2) + "\n", encoding="utf-8")
    (fixture / "workflows" / "ci.yml").write_text("""name: CI
on: pull_request
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: pnpm/action-setup@v4
      - run: pnpm install
""", encoding="utf-8")
    (fixture / "expected.json").write_text("{}\n", encoding="utf-8")

    doc, _report, checks = run_fixture(fixture, monkeypatch, tmp_path)
    failures = [check for check in checks if not check.skipped and not check.ok]
    assert failures == [], [(check.name, check.detail) for check in failures]
    finding = next(row for row in doc["findings"]
                   if row.get("pattern") == "OPT5")
    assert finding.get("wall_clock_p50_s") == 0
    assert not float(finding.get("runner_min_saving") or 0)


def _pr_commit_tail_fixture(root: Path) -> Path:
    """Ten PR commits; four also carry an untouched 100-minute workflow."""
    fixture = root / "pr-commit-tail"
    workflows = fixture / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "ci.yml").write_text(
        "name: CI\non: [pull_request]\njobs:\n  gate:\n"
        "    runs-on: ubuntu-latest\n    steps:\n      - run: echo test\n",
        encoding="utf-8")
    (workflows / "slow-tail.yml").write_text(
        "name: Slow tail\non: [pull_request]\njobs:\n  archive:\n"
        "    runs-on: ubuntu-latest\n    steps:\n      - run: echo archive\n",
        encoding="utf-8")

    def at(commit: int, seconds: int) -> str:
        return datetime.fromtimestamp(
            1_767_225_600 + commit * 10_000 + seconds,
            tz=timezone.utc).isoformat().replace("+00:00", "Z")

    recorded = {
        "captured_at": "2026-01-31T00:00:00Z",
        "default_branch": "main",
        "repo": "fixture/pr-commit-tail",
        "required_checks": ["gate"],
        "workflows": [
            {"id": 601, "name": "CI", "path": ".github/workflows/ci.yml",
             "runs": []},
            {"id": 602, "name": "Slow tail",
             "path": ".github/workflows/slow-tail.yml", "runs": []},
        ],
        "jobs": {},
        "checks": {},
    }
    for commit in range(10):
        sha = f"commit-tail-{commit}"
        tail_duration = 6000 if commit < 4 else (600 if commit < 6 else 10)
        for workflow_index, duration in ((0, 600), (1, tail_duration)):
            run_id = 60_000 + workflow_index * 100 + commit
            name = "gate" if workflow_index == 0 else "archive"
            recorded["workflows"][workflow_index]["runs"].append({
                "id": run_id,
                "event": "pull_request",
                "head_branch": f"feature-{commit}",
                "head_sha": sha,
                "pull_requests": [{"number": commit + 1}],
                "status": "completed",
                "conclusion": "success",
                "created_at": at(commit, 0),
                "run_started_at": at(commit, 0),
                "updated_at": at(commit, duration),
            })
            recorded["jobs"][str(run_id)] = [{
                "id": run_id * 10,
                "name": name,
                "labels": ["ubuntu-latest"],
                "started_at": at(commit, 0),
                "completed_at": at(commit, duration),
                "steps": [{
                    "name": "work",
                    "started_at": at(commit, 0),
                    "completed_at": at(commit, duration),
                }],
            }]
        recorded["checks"][sha] = [{
            "name": "gate",
            "started_at": at(commit, 0),
            "completed_at": at(commit, 600),
        }]
    (fixture / "responses.json").write_text(
        json.dumps(recorded), encoding="utf-8")
    return fixture


def _bimodal_gate_fixture(root: Path, *, durations: list[int] | None = None) -> Path:
    """Twenty PRs where a required gate has distinct fast and slow modes."""
    fixture = root / "bimodal-gate"
    workflows = fixture / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "ci.yml").write_text(
        """name: CI
on: pull_request
jobs:
  gate:
    runs-on: ubuntu-latest
    steps:
      - run: npm test
  next:
    runs-on: ubuntu-latest
    steps:
      - run: npm run lint
""",
        encoding="utf-8",
    )
    base = datetime(2026, 1, 24, tzinfo=timezone.utc)
    durations = durations or [
        28, 29, 29, 30, 30, 30, 31, 31, 31, 32, 32, 33,
        315, 325, 335, 345, 355, 365, 375, 382,
    ]
    runs = []
    jobs: dict[str, list[dict]] = {}
    checks: dict[str, list[dict]] = {}

    def stamp(moment: datetime) -> str:
        return moment.isoformat().replace("+00:00", "Z")

    for index, duration in enumerate(durations):
        started = base + timedelta(days=index % 5, hours=index // 5)
        completed = started + timedelta(seconds=duration)
        next_completed = started + timedelta(seconds=58)
        run_id = 4000 + index
        job_id = 5000 + index
        sha = f"sha-{index:02d}"
        runs.append({
            "id": run_id,
            "event": "pull_request",
            "head_branch": f"feature-{index}",
            "head_sha": sha,
            "pull_requests": [{"number": index + 1}],
            "status": "completed",
            "conclusion": "success",
            "created_at": stamp(started),
            "run_started_at": stamp(started),
            "updated_at": stamp(max(completed, next_completed)),
        })
        jobs[str(run_id)] = [
            {
                "id": job_id,
                "name": "gate",
                "labels": ["ubuntu-latest"],
                "started_at": stamp(started),
                "completed_at": stamp(completed),
                "steps": [{
                    "name": "Run tests",
                    "started_at": stamp(started),
                    "completed_at": stamp(completed),
                }],
            },
            {
                "id": 6000 + index,
                "name": "next",
                "labels": ["ubuntu-latest"],
                "started_at": stamp(started),
                "completed_at": stamp(next_completed),
                "steps": [{
                    "name": "Run lint",
                    "started_at": stamp(started),
                    "completed_at": stamp(next_completed),
                }],
            },
        ]
        checks[sha] = [
            {"name": "gate", "started_at": stamp(started),
             "completed_at": stamp(completed), "conclusion": "success"},
            {"name": "next", "started_at": stamp(started),
             "completed_at": stamp(next_completed), "conclusion": "success"},
        ]
    recorded = {
        "repo": "fixture/bimodal-gate",
        "captured_at": "2026-01-31T00:00:00Z",
        "default_branch": "main",
        "required_checks": ["gate", "next"],
        "workflows": [{
            "id": 204,
            "path": ".github/workflows/ci.yml",
            "name": "CI",
            "runs_30d": 20,
            "runs": runs,
        }],
        "jobs": jobs,
        "checks": checks,
        "logs": {
            **{str(5000 + index): "npm test\n20 passed\n"
               for index in range(len(durations))},
            **{str(6000 + index): "npm run lint\n0 problems\n"
               for index in range(len(durations))},
        },
    }
    (fixture / "responses.json").write_text(
        json.dumps(recorded), encoding="utf-8")
    return fixture


def test_bimodal_gate_headline_sizes_the_slow_mode_and_full_report_verifies(
        monkeypatch, tmp_path):
    fixture = _bimodal_gate_fixture(tmp_path)
    run_root = tmp_path / "run-bimodal"
    run_root.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, run_root)

    gate = next(row for row in doc["pr_critical_path"]["checks"]
                if row["name"] == "gate")
    assert gate["bimodal"]["slow_frac"] == 0.4
    assert "40% of sampled PRs wait about **5m 50s** on this check" in report
    assert "the other 60% wait about **30s**" in report
    assert "slow-mode win is about **4m 50s**" in report
    assert report.count("40% of sampled PRs wait about **5m 50s** on this check") == 2
    contents = report.split("## 📋 Contents", 1)[1].split("<a id=\"long-pole-map\"", 1)[0]
    gate_row = next(line for line in contents.splitlines() if "[gate]" in line)
    assert "Slow mode 5m 50s (P50 " in gate_row
    bottom = next(line for line in report.splitlines()
                  if line.startswith("> **Bottom line.**"))
    assert "has slow mode **5m 50s** (P50 **" in bottom
    assert "is the longest check" in bottom
    callout = next(line for line in report.splitlines()
                   if line.startswith("> - `gate`"))
    assert "Contents displays slow mode **~5m 50s**" in callout
    assert "P50 is **32s**" in callout
    assert "ranks low" not in callout and "below the gate" not in callout
    failures = [check for check in checks if not check.skipped and not check.ok]
    assert failures == [], [(check.name, check.detail) for check in failures]

    story = (
        "40% of sampled PRs wait about **5m 50s** on this check; the other 60% "
        "wait about **30s**. The slow-mode win is about **4m 50s** (median of the "
        "measured per-PR ceilings)."
    )
    p50_only_headline = report.replace(story, "", 1)
    report_path = run_root / fixture.name / "report.md"
    findings_path = run_root / fixture.name / "findings.json"
    rejected = vr.run_checks(
        p50_only_headline, report_path, findings_path, skill_repo=None)
    assert any(
        check.name == "bimodal Long pole 1 states both modes and its slow-share win"
        and not check.ok
        for check in rejected
    )


def test_always_active_bimodal_gate_persists_populations_for_full_verification(
        monkeypatch, tmp_path):
    fixture = _bimodal_gate_fixture(
        tmp_path, durations=[180] * 12 + [350] * 8)
    run_root = tmp_path / "run-always-active-bimodal"
    run_root.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, run_root)

    assert len(doc["pr_critical_path"]["populations"]) == 20
    assert "40% of sampled PRs wait about **5m 50s** on this check" in report
    assert "the other 60% wait about **3m 00s**" in report
    assert "slow-mode win is about **4m 52s**" in report
    failures = [check for check in checks if not check.skipped and not check.ok]
    assert failures == [], [(check.name, check.detail) for check in failures]


def test_pr_commit_projection_discloses_the_population_and_slow_tail(
        monkeypatch, tmp_path):
    fixture = _pr_commit_tail_fixture(tmp_path)
    run_root = tmp_path / "run"
    run_root.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, run_root)

    clock = doc["pr_critical_path"]["commit_wall_clock"]
    assert clock["median_projection_multiple"] == 1.0
    assert clock["worst_commit"]["workflow_file"].endswith("slow-tail.yml")
    assert "Across commits, the median projection is **1.00x**" in report
    assert "`slow-tail.yml` holds its slowest job" in report
    failures = [check for check in checks if not check.skipped and not check.ok]
    assert failures == [], [(check.name, check.detail) for check in failures]

    doctored = json.loads(json.dumps(doc))
    doctored["pr_critical_path"]["commit_wall_clock"][
        "median_projection_multiple"] = 2.0
    findings_path = tmp_path / "doctored-findings.json"
    findings_path.write_text(json.dumps(doctored), encoding="utf-8")
    check = vr.check_commit_wall_clock_projection(report, findings_path)
    assert not check.ok
    assert "median per-commit projection multiple does not re-derive" in check.detail


def test_sharded_floor_runs_through_collection_and_full_verifier(
        monkeypatch, tmp_path):
    doc, report, checks = run_fixture(
        FIXTURE_ROOT / "sharded-floor", monkeypatch, tmp_path)
    failures = [check for check in checks if not check.skipped and not check.ok]
    assert failures == [], [(check.name, check.detail) for check in failures]
    pole = next(
        row for row in doc["pr_critical_path"]["poles"]
        if row.get("shard_floor"))
    stamp = pole["shard_floor"]
    assert stamp["floor_s"] == 60.0
    assert stamp["divided_work_s"] == 90.0
    assert stamp["in_step_floor_s"] == 125.0
    assert stamp["n_shards"] == 4
    assert doc["pr_critical_path"]["critical_path_check"] != "gate"
    assert "gate" not in doc["pr_critical_path"]["bookkeeping_checks"]
    # One bounded representative-log probe is part of this qualifying path. Pin
    # the complete offline call budget so it cannot silently fan out per shard.
    # The 30-second required `needs:` aggregator is excluded without being
    # mislabeled as bookkeeping, so it consumes no pole-log read; the
    # representative shard probe remains bounded.
    assert doc["data_sources"]["gh_query_count"] == 17
    sentence = "Observed on the sampled runs, not a shard-count recommendation"
    assert report.count(sentence) == 2
    pole_section = next(
        section for _workflow, label, section in vr._pole_header_sections(report)
        if vr._cmp_name(label) == vr._cmp_name(str(pole["check"])))
    assert "#### 🤖 Prompt for your coding agent" in pole_section
    assert sentence in pole_section.split("#### 🤖 Prompt for your coding agent", 1)[1]
    assert sentence not in report.split("## 📋 Contents", 1)[0]


def test_queue_by_runner_label_runs_through_collection_and_full_verifier(
        monkeypatch, tmp_path):
    doc, report, checks = run_fixture(
        FIXTURE_ROOT / "heavy-runner-queue", monkeypatch, tmp_path)
    failures = [check for check in checks if not check.skipped and not check.ok]
    assert failures == [], [(check.name, check.detail) for check in failures]

    finding = next(
        row for row in doc["findings"]
        if row.get("pattern") == "OPT43" and row.get("affected_jobs") == ["build"])
    labels = {
        row["runner_label"]: row
        for row in finding["queue_by_runner_label"]
    }
    slow = labels["self-hosted slow-linux"]
    fast = labels["fast-linux self-hosted"]
    cancelled = labels["cancelled-linux self-hosted"]
    assert slow == {
        "runner_label": "self-hosted slow-linux",
        "n": 11,
        "queue_p50_s": 20.0,
        "queue_p95_s": 125.0,
        "work_n": 11,
        "work_p50_s": 180.0,
    }
    assert fast == {
        "runner_label": "fast-linux self-hosted",
        "n": 11,
        "queue_p50_s": 5.0,
        "queue_p95_s": 5.0,
        "work_n": 11,
        "work_p50_s": 60.0,
    }
    assert cancelled == {
        "runner_label": "cancelled-linux self-hosted",
        "n": 0,
        "queue_p50_s": None,
        "queue_p95_s": None,
        "work_n": 0,
        "work_p50_s": None,
        "censored_n": 1,
        "censored_queue_lower_bound_max_s": 30.0,
    }
    assert finding["queue_label_comparison"] == {
        "slow_label": "self-hosted slow-linux",
        "slow_queue_p50_s": 20.0,
        "lower_label": "fast-linux self-hosted",
        "lower_queue_p50_s": 5.0,
    }
    assert "self-hosted slow-linux" in report
    assert "fast-linux self-hosted" in report
    assert "20s" in report and "5s" in report and "2m 05s" in report
    assert "one maximum per workflow run and runner label" in report
    assert "runnable-to-cancelled time is a censored lower bound" in report
    assert "**Runner-label comparison for `build`:** `self-hosted slow-linux` queued at p50 20s" in report
    assert "reduce parallelism" not in report.lower()

    table_mutant = report.replace(
        "| `self-hosted slow-linux` | 11 | 20s | 2m 05s | 11 | 3m 00s | 0 |",
        "| `self-hosted slow-linux` | 11 | 5s | 2m 05s | 11 | 3m 00s | 0 |",
    )
    mutant_checks = vr.run_checks(
        table_mutant, tmp_path / "heavy-runner-queue" / "report.md",
        tmp_path / "heavy-runner-queue" / "findings.json", skill_repo=None)
    assert any(not check.skipped and not check.ok for check in mutant_checks)

    comparison_mutant = report.replace(
        "**Runner-label comparison for `build`:** `self-hosted slow-linux` queued at p50 20s",
        "**Runner-label comparison for `build`:** `self-hosted slow-linux` queued at p50 5s",
    )
    mutant_checks = vr.run_checks(
        comparison_mutant, tmp_path / "heavy-runner-queue" / "report.md",
        tmp_path / "heavy-runner-queue" / "findings.json", skill_repo=None)
    assert any(not check.skipped and not check.ok for check in mutant_checks)


def test_queue_single_label_says_comparison_unavailable(
        monkeypatch, tmp_path):
    fixture = tmp_path / "one-queue-label"
    shutil.copytree(FIXTURE_ROOT / "heavy-runner-queue", fixture)
    responses_path = fixture / "responses.json"
    responses = json.loads(responses_path.read_text(encoding="utf-8"))
    for run_jobs in responses["jobs"].values():
        for job in run_jobs:
            job["labels"] = ["self-hosted", "only-pool"]
    responses_path.write_text(json.dumps(responses), encoding="utf-8")
    workflow_path = fixture / "workflows" / "ci.yml"
    workflow_path.write_text(
        re.sub(r"\[self-hosted, [^\]]+\]", "[self-hosted, only-pool]",
               workflow_path.read_text(encoding="utf-8")),
        encoding="utf-8")

    run_root = tmp_path / "run"
    run_root.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, run_root)
    failures = [check for check in checks if not check.skipped and not check.ok]
    assert failures == [], [(check.name, check.detail) for check in failures]
    finding = next(row for row in doc["findings"]
                   if row.get("pattern") == "OPT43")
    assert finding["queue_label_comparison"] == {"unavailable": True}
    assert "comparison unavailable" in report
    assert "reduce parallelism" not in report.lower()


def test_duplicate_gate_sizing_is_independently_verified(monkeypatch, tmp_path):
    doc, report, checks = run_fixture(
        FIXTURE_ROOT / "duplicate-gate-job", monkeypatch, tmp_path)
    failures = [check for check in checks if not check.skipped and not check.ok]
    assert failures == [], [(check.name, check.detail) for check in failures]

    finding = next(
        row for row in doc["findings"]
        if row.get("opt12_duplicate_test_work"))
    finding["runner_min_saving"] = 5.0
    finding["opt12_duplicate_test_work"]["runner_min_saving"] = 5.0
    findings_path = tmp_path / "duplicate-gate-job" / "findings.json"
    findings_path.write_text(json.dumps(doc), encoding="utf-8")
    assert not vr.check_default_branch_push_lane_isolated(
        report, findings_path).ok


def test_duplicate_gate_positive_push_wall_stays_out_of_merge_credit(
        monkeypatch, tmp_path):
    fixture = tmp_path / "positive-duplicate-gate"
    shutil.copytree(FIXTURE_ROOT / "duplicate-gate-job", fixture)
    responses_path = fixture / "responses.json"
    responses = json.loads(responses_path.read_text(encoding="utf-8"))
    for workflow in responses["workflows"]:
        if workflow["path"].endswith("publish.yml"):
            for run in workflow["runs"]:
                run["updated_at"] = run["created_at"].replace("00:00Z", "03:30Z")
    for run_id in ("3001", "3002", "3003"):
        test_job, publish_job = responses["jobs"][run_id]
        test_job["completed_at"] = test_job["started_at"].replace("00:00Z", "03:00Z")
        test_job["steps"][0]["completed_at"] = test_job["completed_at"]
        publish_job["started_at"] = test_job["completed_at"]
        publish_job["completed_at"] = publish_job["started_at"].replace("03:00Z", "03:30Z")
        publish_job["steps"][0]["started_at"] = publish_job["started_at"]
        publish_job["steps"][0]["completed_at"] = publish_job["completed_at"]
    responses_path.write_text(json.dumps(responses), encoding="utf-8")

    run_root = tmp_path / "positive-run"
    run_root.mkdir()
    doc, _report, checks = run_fixture(fixture, monkeypatch, run_root)
    finding = next(
        row for row in doc["findings"]
        if row.get("opt12_duplicate_test_work"))
    stamp = finding["opt12_duplicate_test_work"]
    assert stamp["workflow_run_wall_p50_s"] == 40.0
    assert finding["wall_clock_p50_s"] == 0.0
    assert finding["wall_clock_uncapped_p50_s"] > 0
    failures = [check for check in checks if not check.skipped and not check.ok]
    assert failures == [], [(check.name, check.detail) for check in failures]
def _run_multiarch_log_variant(
        name: str, monkeypatch, tmp_path, transform, *, preserve_no_inspect=False):
    fixture = tmp_path / "fixture-variants" / name
    fixture.parent.mkdir(exist_ok=True)
    shutil.copytree(FIXTURE_ROOT / "multiarch-image", fixture)
    responses_path = fixture / "responses.json"
    recorded = json.loads(responses_path.read_text(encoding="utf-8"))
    inspected_prefix = next(
        log[:log.index("#10 [linux/amd64 build 2/3]")]
        for log in recorded["logs"].values() if "Nodes:" in log)

    def variant_input(log: str) -> str:
        if preserve_no_inspect or "Nodes:" in log:
            return log
        return inspected_prefix + log[log.index("#10 [linux/amd64 build 2/3]"):]

    recorded["logs"] = {
        job_id: transform(variant_input(log))
        for job_id, log in recorded["logs"].items()
    }
    responses_path.write_text(json.dumps(recorded), encoding="utf-8")
    doc, report, checks = run_fixture(fixture, monkeypatch, tmp_path)
    failures = [check for check in checks if not check.skipped and not check.ok]
    assert failures == [], [(check.name, check.detail) for check in failures]
    facts = fixture_facts(doc, checks)
    bundle = doc.get("data_bundle") or {}
    logs_dir = Path(bundle.get("logs_dir") or tmp_path)
    facts["leaf_details"] = [
        leaf for entry in bundle.get("logs") or []
        if entry.get("file")
        for leaf in [bp._parse_log((logs_dir / entry["file"]).read_text())]
        if leaf is not None
    ]
    return doc, report, facts


def test_builder_topology_and_foreign_only_shapes_run_through_collection(
        monkeypatch, tmp_path):
    second_node = (
        "Name:                  native-arm0\n"
        "Endpoint:              tcp://native-arm.example:1234\n"
        "Status:                running\n"
        "BuildKit version:      v0.24.0\n"
        "Platforms:             linux/arm64, linux/arm/v7\n")

    _doc, _report, multi_node = _run_multiarch_log_variant(
        "multiarch-two-node", monkeypatch, tmp_path,
        lambda log: log.replace(
            "#10 [linux/amd64 build 2/3]", second_node + "#10 [linux/amd64 build 2/3]"))
    assert "emulated-image-compile" not in multi_node["leaves"]

    docker_info = (
        "##[group]Docker info\n"
        "Server:\n"
        " Name: runner-engine\n"
        " Server Version: 27.5.1\n"
        "##[endgroup]\n")
    _doc, _report, after_info = _run_multiarch_log_variant(
        "multiarch-docker-info", monkeypatch, tmp_path,
        lambda log: log.replace(
            "#10 [linux/amd64 build 2/3]", docker_info + "#10 [linux/amd64 build 2/3]"))
    emulated = next(
        leaf for leaf in after_info["leaf_details"]
        if leaf.get("fix_key") == "emulated-image-compile")
    assert emulated["magnitude"] == {
        "label": "emulated compile/install seconds", "unit": "s", "value": 120.0}
    assert "builder_topology_unconfirmed" not in emulated
    assert "Runner-minute effect: saving" in _report
    assert "capped at the job's measured compute" in _report

    def foreign_only(log: str) -> str:
        start = log.index("#10 [linux/amd64 build 2/3]")
        end = log.index("Cache not found", start)
        return (log[:start]
                + "#15 [linux/arm/v7 build 2/3] RUN make -j2\n"
                  "#15 DONE 100.0s\n"
                + log[end:])

    _doc, report, armv7 = _run_multiarch_log_variant(
        "multiarch-foreign-only-armv7", monkeypatch, tmp_path, foreign_only)
    assert "emulated-image-compile" in armv7["leaves"]
    assert "foreign-architecture compile" in report
    assert "100s" in report

    def native_arm(log: str) -> str:
        return foreign_only(log).replace(
            "linux/amd64, linux/amd64/v2, linux/arm64, linux/arm/v7",
            "linux/arm64, linux/arm/v7")

    _doc, _report, native = _run_multiarch_log_variant(
        "multiarch-native-arm", monkeypatch, tmp_path, native_arm)
    assert "emulated-image-compile" not in native["leaves"]


def test_no_inspect_foreign_compile_runs_through_collection(
        monkeypatch, tmp_path):
    def remove_builder_inspect(log: str) -> str:
        first_layer = log.index("#10 [linux/amd64 build 2/3]")
        return ("docker buildx build --platform linux/amd64,linux/arm64 .\n"
                + log[first_layer:])

    doc, report, facts = _run_multiarch_log_variant(
        "multiarch-no-inspect", monkeypatch, tmp_path, remove_builder_inspect,
        preserve_no_inspect=True)
    leaf = next(
        row for row in facts["leaf_details"]
        if row.get("fix_key") == "emulated-image-compile")

    assert leaf["magnitude"] is None
    assert leaf["builder_topology_unconfirmed"] is True
    opt72 = [row for row in doc["findings"] if row.get("pattern") == "OPT72"]
    assert not any(float(row.get("wall_clock_p50_s") or 0.0) > 0 for row in opt72)
    assert "prefer warming the cache" not in report.lower()
    assert "cache path: measure warm-vs-cold" not in report.lower()
    assert "warm-cache claim" not in report.lower()
    assert "docker buildx inspect --bootstrap" in report
    assert "does not establish whether that work ran under emulation" in report
    assert "building a foreign architecture under emulation instead" not in report


def test_inactive_builder_runs_through_collection_as_an_uncredited_check(
        monkeypatch, tmp_path):
    def inactive_builder(log: str) -> str:
        return re.sub(r"(?m)^Platforms:.*$", "Platforms:", log)

    _doc, report, facts = _run_multiarch_log_variant(
        "multiarch-inactive-builder", monkeypatch, tmp_path, inactive_builder)
    leaf = next(
        row for row in facts["leaf_details"]
        if row.get("fix_key") == "emulated-image-compile")

    assert leaf["magnitude"] is None
    assert leaf["builder_topology_unconfirmed"] is True
    assert "#15 [linux/arm64 build 2/3] RUN go build ./..." in report
    assert "Do not size or claim a saving" in report
    assert "docker buildx rebuilds 2 layers from scratch every run" not in report
    assert "builder topology was not printed" not in report
    assert "native platform for every builder node" in report


def test_builder_detected_platform_and_dominance_guards_run_through_collection(
        monkeypatch, tmp_path):
    def configured_first(log: str) -> str:
        return log.replace(
            "linux/amd64, linux/amd64/v2, linux/arm64, linux/arm/v7",
            "linux/arm64*, linux/amd64, linux/amd64/v2, linux/arm64, linux/arm/v7")

    _doc, report, configured = _run_multiarch_log_variant(
        "multiarch-configured-platform-first", monkeypatch, tmp_path,
        configured_first)
    assert "emulated-image-compile" in configured["leaves"]
    emulated = next(
        leaf for leaf in configured["leaf_details"]
        if leaf.get("fix_key") == "emulated-image-compile")
    assert emulated["deeper"][0]["rows"][0][0] == (
        "native linux/amd64 compile/install")
    assert any("Platforms:" in line and "linux/arm64*" in line
               for line in emulated["evidence"])
    assert "native linux/amd64" in report
    assert ("Platforms:             linux/arm64*, linux/amd64" in report)

    def cold_layer_dominates(log: str) -> str:
        return log.replace(
            "#15 DONE 120.0s\n",
            "#15 DONE 120.0s\n"
            "#16 [assets 1/1] RUN download-release-assets\n"
            "#16 DONE 400.0s\n")

    _doc, _report, cold = _run_multiarch_log_variant(
        "multiarch-cold-layer-dominates", monkeypatch, tmp_path,
        cold_layer_dominates)
    assert "emulated-image-compile" not in cold["leaves"]

    def near_native_speed(log: str) -> str:
        return (log.replace("#10 DONE 20.0s", "#10 DONE 300.0s")
                .replace("#15 DONE 120.0s", "#15 DONE 320.0s"))

    _doc, _report, near_native = _run_multiarch_log_variant(
        "multiarch-near-native-speed", monkeypatch, tmp_path, near_native_speed)
    assert "emulated-image-compile" not in near_native["leaves"]

    def equal_extra_targets(log: str) -> str:
        return (log.replace("#10 DONE 20.0s", "#10 DONE 100.0s")
                .replace(
                    "#15 DONE 120.0s\n",
                    "#15 DONE 100.0s\n"
                    "#16 [linux/arm/v7 build 3/3] RUN go build ./...\n"
                    "#16 DONE 100.0s\n"))

    _doc, _report, extra_targets = _run_multiarch_log_variant(
        "multiarch-equal-extra-targets", monkeypatch, tmp_path,
        equal_extra_targets)
    assert "emulated-image-compile" not in extra_targets["leaves"]


def test_push_fixture_fetches_the_recorded_run_jobs_once(monkeypatch, tmp_path):
    doc, _report, checks = run_fixture(
        FIXTURE_ROOT / "push-job-list", monkeypatch, tmp_path)

    assert doc["_fixture_job_reads"]["9001"] == 1
    assert doc["data_sources"]["prefetch_unconsumed"] == 0
    assert [check for check in checks if not check.skipped and not check.ok] == []


def test_default_branch_image_is_drilled_and_kept_out_of_merge_claims(
        monkeypatch, tmp_path):
    doc, report, checks = run_fixture(
        FIXTURE_ROOT / "default-branch-image", monkeypatch, tmp_path)
    finding = next(
        row for row in doc["findings"]
        if row.get("pattern") == "OPT102" and row.get("lane") == "push")
    projection = finding["push_lane_projection"]

    assert finding["wall_clock_p50_s"] == 0.0
    assert projection["projected_s"] == 120.0
    assert projection["credited_s"] == 0.0  # three pushes in 30 days is rare
    assert doc["default_branch_push_lane"]["drill"]["dominant_step"] == (
        "Build multi-platform image")
    assert doc["_fixture_log_reads"]["1101"] == 1
    assert not ({"1102", "1201", "1202", "1301", "1302"}
                & set(doc["_fixture_log_reads"]))
    assert "changes the wait after merge, not the merge gate" in finding["agent_prompt"]
    assert "Build platform-independent output once" in finding["agent_prompt"]
    assert "OPT102" in report
    bottom = next(line for line in report.splitlines() if "**Bottom line.**" in line)
    assert "after merge" not in bottom.lower()
    assert "OPT102" not in bottom
    failures = [check for check in checks if not check.skipped and not check.ok]
    assert failures == [], [(check.name, check.detail) for check in failures]

    mutant = report.replace(
        "## 📋 Contents", "## Tier 1\n\nOPT102 push-lane finding\n\n## 📋 Contents", 1)
    assert not vr.check_default_branch_push_lane_isolated(
        mutant, tmp_path / "default-branch-image" / "findings.json").ok
    bottom_mutant = report.replace(
        "**Bottom line.**", "**Bottom line.** OPT102 push-lane finding;", 1)
    assert not vr.check_default_branch_push_lane_isolated(
        bottom_mutant, tmp_path / "default-branch-image" / "findings.json").ok


def test_unconfirmed_push_image_stays_uncredited_on_a_frequent_lane(
        monkeypatch, tmp_path):
    fixture = tmp_path / "frequent-no-inspect-image"
    shutil.copytree(FIXTURE_ROOT / "default-branch-image", fixture)
    responses_path = fixture / "responses.json"
    responses = json.loads(responses_path.read_text(encoding="utf-8"))
    for job_id, log in responses["logs"].items():
        first_layer = log.index("#9 [linux/amd64")
        responses["logs"][job_id] = (
            "docker buildx build --platform linux/amd64,linux/arm64 .\n"
            + log[first_layer:])
    push_workflow = next(
        row for row in responses["workflows"] if row["path"].endswith("ci.yml"))
    template_run = push_workflow["runs"][0]
    template_jobs = responses["jobs"][str(template_run["id"])]
    for offset in range(5):
        run_id = 1004 + offset
        day = 25 - offset
        run = dict(template_run)
        run.update({
            "id": run_id,
            "head_sha": f"sha-extra-{offset}",
            "created_at": f"2026-01-{day:02d}T00:00:00Z",
            "run_started_at": f"2026-01-{day:02d}T00:00:00Z",
            "updated_at": f"2026-01-{day:02d}T00:05:00Z",
        })
        push_workflow["runs"].append(run)
        jobs = json.loads(json.dumps(template_jobs))
        for job_index, job in enumerate(jobs, start=1):
            job["id"] = run_id * 10 + job_index
            for key in ("started_at", "completed_at"):
                job[key] = job[key].replace("2026-01-28", f"2026-01-{day:02d}")
            for step in job.get("steps") or []:
                for key in ("started_at", "completed_at"):
                    step[key] = step[key].replace(
                        "2026-01-28", f"2026-01-{day:02d}")
        responses["jobs"][str(run_id)] = jobs
    push_workflow["runs_30d"] = len(push_workflow["runs"])
    responses_path.write_text(json.dumps(responses), encoding="utf-8")

    run_root = tmp_path / "frequent-run"
    run_root.mkdir()
    doc, _report, checks = run_fixture(fixture, monkeypatch, run_root)
    finding = next(
        row for row in doc["findings"]
        if row.get("pattern") == "OPT102" and row.get("lane") == "push")
    leaf = doc["default_branch_push_lane"]["drill"]["leaf"]

    assert leaf["builder_topology_unconfirmed"] is True
    assert leaf["uncredited"] is True
    assert finding["push_lane_projection"]["cause_ceiling_s"] == 0.0
    assert finding["push_lane_projection"]["credited_s"] == 0.0
    assert "docker buildx inspect --bootstrap" in finding["agent_prompt"]
    assert "Do not claim emulation or a saving" in finding["agent_prompt"]
    assert "Build platform-independent output once" not in finding["agent_prompt"]
    failures = [check for check in checks if not check.skipped and not check.ok]
    assert failures == [], [(check.name, check.detail) for check in failures]


def test_bun_workspace_queue_stays_uncredited_on_a_frequent_push_lane(
        monkeypatch, tmp_path):
    fixture = tmp_path / "frequent-bun-workspace"
    shutil.copytree(FIXTURE_ROOT / "default-branch-image", fixture)
    workflow = fixture / "workflows" / "ci.yml"
    workflow.write_text(workflow.read_text(encoding="utf-8").replace(
        "      - uses: docker/build-push-action@v6\n"
        "        with:\n"
        "          platforms: linux/arm64\n",
        "      - run: bun run --filter '*' test\n"), encoding="utf-8")
    responses_path = fixture / "responses.json"
    responses = json.loads(responses_path.read_text(encoding="utf-8"))
    bun_log = "\n".join([
        "2026-01-28T00:00:00.000Z ##[group]Run bun run --filter '*' test",
        "2026-01-28T00:00:00.000Z bun run --filter '*' test",
        "2026-01-28T00:00:00.000Z shell: /usr/bin/bash -e {0}",
        "2026-01-28T00:00:00.000Z ##[endgroup]",
        "2026-01-28T00:00:01.000Z @pkg/a test: bun test v1.4.5 (cafefeed)",
        "2026-01-28T00:02:20.000Z @pkg/a test: Exited with code 0",
        "2026-01-28T00:02:21.000Z @pkg/b test: bun test v1.4.5 (cafefeed)",
        "2026-01-28T00:04:59.000Z @pkg/b test: Exited with code 0",
    ]) + "\n"
    for job_id in responses["logs"]:
        responses["logs"][job_id] = bun_log
    push_workflow = next(
        row for row in responses["workflows"] if row["path"].endswith("ci.yml"))
    template_run = push_workflow["runs"][0]
    template_jobs = responses["jobs"][str(template_run["id"])]
    for offset in range(5):
        run_id = 1004 + offset
        day = 25 - offset
        run = dict(template_run)
        run.update({
            "id": run_id,
            "head_sha": f"sha-extra-{offset}",
            "created_at": f"2026-01-{day:02d}T00:00:00Z",
            "run_started_at": f"2026-01-{day:02d}T00:00:00Z",
            "updated_at": f"2026-01-{day:02d}T00:05:00Z",
        })
        push_workflow["runs"].append(run)
        jobs = json.loads(json.dumps(template_jobs))
        for job_index, job in enumerate(jobs, start=1):
            job["id"] = run_id * 10 + job_index
            for key in ("started_at", "completed_at"):
                job[key] = job[key].replace("2026-01-28", f"2026-01-{day:02d}")
            for step in job.get("steps") or []:
                for key in ("started_at", "completed_at"):
                    step[key] = step[key].replace(
                        "2026-01-28", f"2026-01-{day:02d}")
        responses["jobs"][str(run_id)] = jobs
    push_workflow["runs_30d"] = len(push_workflow["runs"])
    responses_path.write_text(json.dumps(responses), encoding="utf-8")

    run_root = tmp_path / "frequent-run"
    run_root.mkdir()
    doc, _report, checks = run_fixture(fixture, monkeypatch, run_root)
    drill = doc["default_branch_push_lane"]["drill"]

    assert drill["leaf"]["fix_key"] == "bun-workspace-queue"
    assert drill["projection"]["potential_s"] > 0.0
    assert drill["projection"]["credited_s"] == 0.0, drill["projection"]
    assert drill["projection"]["cause_ceiling_s"] == 0.0
    assert drill["leaf"]["uncredited"] is True
    failures = [check for check in checks if not check.skipped and not check.ok]
    assert failures == [], [(check.name, check.detail) for check in failures]

    findings_path = run_root / "frequent-bun-workspace" / "findings.json"
    data = json.loads(findings_path.read_text(encoding="utf-8"))
    data["default_branch_push_lane"]["drill"]["projection"].update(
        {"cause_ceiling_s": 180.0, "credited_s": 180.0})
    findings_path.write_text(json.dumps(data), encoding="utf-8")
    mutant = vr.check_default_branch_push_lane_isolated(_report, findings_path)
    assert not mutant.ok and "uncredited leaf" in mutant.detail, mutant.detail


def test_push_drill_isolates_every_match_without_erasing_a_pr_match(
        monkeypatch, tmp_path):
    source = FIXTURE_ROOT / "default-branch-image"
    fixture = tmp_path / "mixed-lane-image"
    shutil.copytree(source, fixture)
    workflow = fixture / "workflows" / "ci.yml"
    workflow.write_text(
        workflow.read_text(encoding="utf-8").replace(
            "  build-image:\n    runs-on:",
            "  build-image:\n    name: Publish image\n    runs-on:").replace(
            "on:\n  push:", "on:\n  pull_request:\n  push:"),
        encoding="utf-8")
    with workflow.open("a", encoding="utf-8") as handle:
        handle.write(
            "\n# A second public build site in the same measured job.\n"
            "# The scanner must keep both lane-specific findings isolated.\n")
    workflow.write_text(
        workflow.read_text(encoding="utf-8").replace(
            "      - uses: docker/build-push-action@v6\n"
            "        with:\n"
            "          platforms: linux/arm64\n",
            "      - uses: docker/build-push-action@v6\n"
            "        with:\n"
            "          platforms: linux/arm64\n"
            "      - uses: docker/build-push-action@v6\n"
            "        with:\n"
            "          platforms: linux/arm64\n"
            "          file: Dockerfile.second\n"),
        encoding="utf-8")
    shutil.copy2(fixture / "Dockerfile", fixture / "Dockerfile.second")
    responses_path = fixture / "responses.json"
    responses = json.loads(responses_path.read_text(encoding="utf-8"))
    for jobs in responses["jobs"].values():
        for job in jobs:
            if job.get("name") == "build-image":
                job["name"] = "Publish image"
    responses_path.write_text(json.dumps(responses), encoding="utf-8")

    run_root = tmp_path / "run"
    run_root.mkdir()
    doc, _report, checks = run_fixture(fixture, monkeypatch, run_root)
    opt102 = [row for row in doc["findings"] if row.get("pattern") == "OPT102"]
    merge_findings = [row for row in opt102 if row.get("lane") != "push"]
    push_findings = [row for row in opt102 if row.get("lane") == "push"]

    assert len(merge_findings) == 2
    assert len(push_findings) == 2
    assert all(row["wall_clock_p50_s"] == 0.0 for row in push_findings)
    assert all(row.get("non_pr_lane") is not True for row in merge_findings)
    failures = [check for check in checks if not check.skipped and not check.ok]
    assert failures == [], [(check.name, check.detail) for check in failures]


def test_push_drill_clones_an_unscoped_branch_push_finding(
        monkeypatch, tmp_path):
    fixture = tmp_path / "unscoped-push-image"
    shutil.copytree(FIXTURE_ROOT / "default-branch-image", fixture)
    workflow = fixture / "workflows" / "ci.yml"
    workflow.write_text(
        workflow.read_text(encoding="utf-8").replace(
            "  push:\n    branches: [main]", "  push:"),
        encoding="utf-8")

    run_root = tmp_path / "run-unscoped-push"
    run_root.mkdir()
    doc, _report, checks = run_fixture(fixture, monkeypatch, run_root)
    opt102 = [row for row in doc["findings"] if row.get("pattern") == "OPT102"]
    ordinary = [row for row in opt102 if row.get("lane") != "push"]
    push = [row for row in opt102 if row.get("lane") == "push"]

    assert len(ordinary) == 1
    assert ordinary[0]["workflow_push_scopes"] == ["unscoped"]
    assert len(push) == 1
    assert push[0]["id"] != ordinary[0]["id"]
    failures = [check for check in checks if not check.skipped and not check.ok]
    assert failures == [], [(check.name, check.detail) for check in failures]


def test_push_drill_credits_a_non_rare_lane_through_the_full_pipeline(
        monkeypatch, tmp_path):
    fixture = tmp_path / "non-rare-default-branch-image"
    shutil.copytree(FIXTURE_ROOT / "default-branch-image", fixture)
    responses_path = fixture / "responses.json"
    responses = json.loads(responses_path.read_text(encoding="utf-8"))
    template_run = responses["workflows"][0]["runs"][0]
    template_jobs = responses["jobs"][str(template_run["id"])]
    template_log = responses["logs"][str(template_jobs[0]["id"])]
    runs = []
    for index in range(12):
        run = dict(template_run, id=3000 + index, head_sha=f"push-{index}")
        jobs = json.loads(json.dumps(template_jobs))
        for offset, job in enumerate(jobs):
            job["id"] = 4000 + index * 10 + offset
        runs.append(run)
        responses["jobs"][str(run["id"])] = jobs
        responses["logs"][str(jobs[0]["id"])] = template_log
    responses["workflows"][0]["runs"] = runs
    responses_path.write_text(json.dumps(responses), encoding="utf-8")

    run_root = tmp_path / "run-non-rare"
    run_root.mkdir()
    doc, _report, checks = run_fixture(
        fixture, monkeypatch, run_root)
    drill = doc["default_branch_push_lane"]["drill"]
    finding = next(
        row for row in doc["findings"]
        if row.get("pattern") == "OPT102" and row.get("lane") == "push")

    assert doc["default_branch_push_lane"]["rare"] is False
    assert drill["catalog_route"] == "OPT102"
    assert drill["finding_id"] == finding["id"]
    assert finding["push_lane_projection"]["credited_s"] > 0
    failures = [check for check in checks if not check.skipped and not check.ok]
    assert failures == [], [(check.name, check.detail) for check in failures]


def test_push_drill_keeps_log_only_and_non_opt102_routes_valid(
        monkeypatch, tmp_path):
    source = FIXTURE_ROOT / "default-branch-image"
    fixture = tmp_path / "log-only-image"
    shutil.copytree(source, fixture)
    (fixture / "Dockerfile").write_text(
        "FROM alpine:3.22\nRUN echo prebuilt\n", encoding="utf-8")
    real_parse = bp._parse_log

    def non_opt102_route(text, *args, **kwargs):
        if "linux/arm64" in text:
            return {"fix_key": "eslint-no-cache"}
        return real_parse(text, *args, **kwargs)

    monkeypatch.setattr(bp, "_parse_log", non_opt102_route)
    run_root = tmp_path / "run-log-only"
    run_root.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, run_root)
    drill = doc["default_branch_push_lane"]["drill"]

    assert drill["catalog_status"] == "matched"
    assert drill["catalog_route"] == "OPT9"
    assert drill["finding_ids"] == []
    assert "**Catalog route:** OPT9." in report
    assert "Enable `--cache` with a stable `--cache-location`" in drill["agent_prompt"]
    assert "no pattern matched" not in report.lower()
    failures = [check for check in checks if not check.skipped and not check.ok]
    assert failures == [], [(check.name, check.detail) for check in failures]


def test_push_drill_attaches_only_the_matching_opt9_tool(
        monkeypatch, tmp_path):
    fixture = tmp_path / "eslint-push"
    shutil.copytree(FIXTURE_ROOT / "default-branch-image", fixture)
    (fixture / "Dockerfile").unlink()
    (fixture / "package.json").write_text("{}\n", encoding="utf-8")
    (fixture / "workflows" / "ci.yml").write_text(
        """name: Check
on:
  push:
    branches: [main]
    paths: ["**"]
concurrency: push-check
jobs:
  build-image:
    runs-on: ubuntu-latest
    steps:
      - run: npx eslint .
      - run: npx tsc --noEmit
  verify:
    runs-on: ubuntu-latest
    steps:
      - run: make verify
""", encoding="utf-8")
    real_parse = bp._parse_log

    def eslint_route(text, *args, **kwargs):
        if "linux/arm64" in text:
            return {"fix_key": "eslint-no-cache"}
        return real_parse(text, *args, **kwargs)

    monkeypatch.setattr(bp, "_parse_log", eslint_route)
    run_root = tmp_path / "run-eslint"
    run_root.mkdir()
    doc, _report, checks = run_fixture(fixture, monkeypatch, run_root)
    drill = doc["default_branch_push_lane"]["drill"]
    attached = [
        row for row in doc["findings"]
        if str(row.get("id") or "") in set(drill["finding_ids"])
    ]

    assert [row.get("opt9_tool") for row in attached] == ["eslint"]
    failures = [check for check in checks if not check.skipped and not check.ok]
    assert failures == [], [(check.name, check.detail) for check in failures]


def test_push_drill_attaches_dependency_cache_recipe_and_push_finding(
        monkeypatch, tmp_path):
    fixture = tmp_path / "dependency-cache-push"
    shutil.copytree(FIXTURE_ROOT / "default-branch-image", fixture)
    (fixture / "Dockerfile").unlink()
    (fixture / "requirements.txt").write_text("pytest\n", encoding="utf-8")
    (fixture / "workflows" / "ci.yml").write_text(
        """name: Build
on: [pull_request, push]
jobs:
  build-image:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/cache@v4
        if: github.event_name == 'pull_request'
        with:
          path: ~/.cache/pip
          key: pip-${{ hashFiles('requirements.txt') }}
      - run: pip install -r requirements.txt
  verify:
    runs-on: ubuntu-latest
    steps:
      - run: make verify
""", encoding="utf-8")
    responses_path = fixture / "responses.json"
    responses = json.loads(responses_path.read_text(encoding="utf-8"))
    cache_log = "Cache not found for input keys: pip-deadbeef\n"
    responses["logs"] = {key: cache_log for key in ("1101", "1201", "1301")}
    responses_path.write_text(json.dumps(responses), encoding="utf-8")

    run_root = tmp_path / "run-dependency-cache"
    run_root.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, run_root)
    drill = doc["default_branch_push_lane"]["drill"]
    finding = next(
        row for row in doc["findings"]
        if row.get("pattern") == "OPT96" and row.get("lane") == "push")

    assert drill["catalog_route"] == "OPT96"
    assert drill["finding_id"] == finding["id"]
    assert "Seed the same cache" in drill["agent_prompt"]
    assert "**Catalog route:** OPT96." in report
    failures = [check for check in checks if not check.skipped and not check.ok]
    assert failures == [], [(check.name, check.detail) for check in failures]


@pytest.mark.parametrize(
    "fixture", sorted(path for path in FIXTURE_ROOT.glob("*") if path.is_dir()),
    ids=lambda path: path.name)
def test_fixture_runs_through_collect_render_and_full_verifier(
        fixture: Path, monkeypatch, tmp_path: Path):
    doc, _report, checks = run_fixture(fixture, monkeypatch, tmp_path)
    failures = [check for check in checks if not check.skipped and not check.ok]
    assert failures == [], [
        (check.name, check.detail) for check in failures]

    assert_fixture_facts(fixture, fixture_facts(doc, checks))


def _pr_sample_fixture(tmp_path: Path, *, second_page: bool,
                       third_page: bool = False,
                       fail_first_page: bool = False,
                       fail_second_page: bool = False,
                       zero_first_matches: bool = False,
                       matches_on_third: bool = False,
                       era_boundary: bool = False,
                       wide_short_window: bool = False) -> Path:
    """A full collect/render/verify fixture with a sparse first candidate page."""
    fixture = tmp_path / ("pr-sample-paged" if second_page else "pr-sample-exhausted")
    workflows = fixture / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "ci.yml").write_text(
        "name: CI\non: [pull_request]\njobs:\n  gate:\n"
        "    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n",
        encoding="utf-8")
    if wide_short_window:
        for number in range(1, 9):
            (workflows / f"other-{number}.yml").write_text(
                f"name: Other {number}\non: [pull_request]\njobs:\n  other:\n"
                "    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n",
                encoding="utf-8")

    def run(i: int) -> dict:
        day = 28 - (i // 24)
        hour = i % 24
        ts = f"2026-01-{day:02d}T{hour:02d}:00:00Z"
        end = f"2026-01-{day:02d}T{hour:02d}:05:00Z"
        return {
            "id": 10_000 + i, "event": "pull_request",
            "head_branch": f"feature-{i}", "head_sha": f"sha-{i}",
            "status": "completed", "conclusion": "success",
            "created_at": ts, "run_started_at": ts, "updated_at": end,
        }

    first = [run(i) for i in range(
        85 if wide_short_window else (100 if second_page else 9))]
    other_pages: list[list[dict]] = []
    if wide_short_window:
        for number in range(1, 9):
            page: list[dict] = []
            for i in range(85):
                row = run(i)
                row["id"] += number * 1_000
                row["head_branch"] = f"other-{number}-{i}"
                row["head_sha"] = f"other-{number}-sha-{i}"
                page.append(row)
            other_pages.append(page)
    other = [row for page in other_pages for row in page]
    second_count = (100 if third_page
                    else (100 if second_page and zero_first_matches
                          else (91 if second_page else 0)))
    second = [run(100 + i) for i in range(second_count)]
    third = [run(200 + i) for i in range(100)] if third_page else []
    qualifying = (set() if zero_first_matches
                  else {f"sha-{i}" for i in range(9)})
    if matches_on_third:
        qualifying.update(f"sha-{200 + i}" for i in range(100))
    elif (second_page and not third_page and not fail_second_page
          and not era_boundary):
        qualifying.update(
            f"sha-{100 + i}" for i in range(
                100 if zero_first_matches else 91))
    checks = {
        row["head_sha"]: [{
            "name": "gate" if row["head_sha"] in qualifying else "optional",
            "started_at": row["created_at"], "completed_at": row["updated_at"],
        }]
        for row in first + second + third + other
    }
    jobs = {
        str(row["id"]): [{
            "id": row["id"] + 100_000,
            "name": ("gate" if row["head_sha"] in qualifying else "optional"),
            "labels": ["ubuntu-latest"],
            "created_at": row["created_at"],
            "started_at": row["created_at"],
            "completed_at": row["updated_at"],
            "conclusion": "success",
            "steps": [{
                "name": "Run tests",
                "started_at": row["created_at"],
                "completed_at": row["updated_at"],
            }],
        }]
        for row in first + second + third + other
    }
    run_pages = [first]
    if second_page:
        run_pages.append(second)
    if third_page:
        run_pages.append(third)
    recorded = {
        "repo": f"fixture/{fixture.name}",
        "captured_at": "2026-01-31T00:00:00Z",
        "default_branch": "main", "required_checks": ["gate"],
        "workflows": [{
            "id": 210, "path": ".github/workflows/ci.yml", "name": "CI",
            "runs_30d": len(first) + len(second) + len(third),
            "run_pages": run_pages,
            "failed_all_status_pages": (
                ([1] if fail_first_page else [])
                + ([2] if fail_second_page else [])),
        }] + ([{
            "id": 210 + number,
            "path": f".github/workflows/other-{number}.yml",
            "name": f"Other {number}",
            "runs_30d": len(page), "run_pages": [page],
        } for number, page in enumerate(other_pages, 1)]),
        "jobs": jobs, "checks": checks,
    }
    if era_boundary:
        recorded["commits_by_path"] = [{
            "sha": "current-config",
            "commit": {"committer": {"date": "2026-01-23T00:00:00Z"}},
        }]
    (fixture / "responses.json").write_text(
        json.dumps(recorded), encoding="utf-8")
    (fixture / "expected.json").write_text("{}\n", encoding="utf-8")
    return fixture


def _busy_pr_sample_fixture(tmp_path: Path, *, extended: bool = False) -> Path:
    """A busy first page plus older completed PRs and an unrelated config era."""
    fixture = tmp_path / "busy-pr-sample"
    workflows = fixture / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "ci.yml").write_text(
        "name: CI\non: [pull_request]\njobs:\n  gate:\n"
        "    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n",
        encoding="utf-8")
    (workflows / "nightly.yml").write_text(
        "name: Nightly\non:\n  schedule:\n    - cron: '0 0 * * *'\n"
        "jobs:\n  maintenance:\n    runs-on: ubuntu-latest\n"
        "    steps:\n      - run: echo ok\n", encoding="utf-8")

    def run(i: int, *, completed: bool) -> dict:
        day = 30 - (i // 20)
        hour = i % 20
        start = f"2026-01-{day:02d}T{hour:02d}:00:00Z"
        end = f"2026-01-{day:02d}T{hour:02d}:05:00Z"
        return {
            "id": 30_000 + i, "event": "pull_request",
            "head_branch": f"feature-{i}", "head_sha": f"sha-{i}",
            "status": "completed" if completed else "in_progress",
            "conclusion": "success" if completed else None,
            "created_at": start, "run_started_at": start,
            "updated_at": end if completed else start,
        }

    inflight = [run(i, completed=False) for i in range(100)]
    completed = [run(100 + i, completed=True)
                 for i in range(154 if extended else 100)]
    if extended:
        for index, row in enumerate(completed):
            day = 21 if index == 153 else 25 - min(index // 39, 3)
            hour = index % 24
            minute = (index // 24) % 60
            start = f"2026-01-{day:02d}T{hour:02d}:{minute:02d}:00Z"
            end = f"2026-01-{day:02d}T{hour:02d}:{minute + 1:02d}:00Z"
            row.update(created_at=start, run_started_at=start, updated_at=end)
    nightly = [{
        "id": 40_001, "event": "schedule", "head_sha": "nightly-new",
        "status": "completed", "conclusion": "success",
        "created_at": "2026-01-29T00:00:00Z",
        "run_started_at": "2026-01-29T00:00:00Z",
        "updated_at": "2026-01-29T00:01:00Z",
    }, {
        "id": 40_002, "event": "schedule", "head_sha": "nightly-old",
        "status": "completed", "conclusion": "success",
        "created_at": "2026-01-20T00:00:00Z",
        "run_started_at": "2026-01-20T00:00:00Z",
        "updated_at": "2026-01-20T00:01:00Z",
    }]
    jobs = {
        str(row["id"]): [{
            "id": row["id"] + 100_000, "name": "gate",
            "labels": ["ubuntu-latest"], "created_at": row["created_at"],
            "started_at": row["run_started_at"],
            "completed_at": row["updated_at"] if row["status"] == "completed" else None,
            "conclusion": row["conclusion"], "steps": [],
        }]
        for row in inflight + completed + nightly
    }
    checks = {
        row["head_sha"]: ([{
            "name": "gate", "started_at": row["created_at"],
            "completed_at": row["updated_at"],
        }] if row["status"] == "completed" else [])
        for row in inflight + completed
    }
    recorded = {
        "repo": "fixture/busy-pr-sample",
        "captured_at": "2026-01-31T00:00:00Z", "default_branch": "main",
        "required_checks": ["gate"], "shallow_runs": 2,
        "workflows": [{
            "id": 310, "path": ".github/workflows/ci.yml", "name": "CI",
            "runs_30d": len(inflight) + len(completed),
            "run_pages": ([inflight, completed[:100], completed[100:]]
                          if extended else [inflight, completed]),
        }, {
            "id": 311, "path": ".github/workflows/nightly.yml", "name": "Nightly",
            "runs_30d": 2, "run_pages": [nightly],
        }],
        "jobs": jobs, "checks": checks,
        "commits_by_workflow": {
            ".github/workflows/nightly.yml": [{
                "sha": "current-nightly",
                "commit": {"committer": {"date": "2026-01-25T00:00:00Z"}},
            }],
            ".github/workflows/ci.yml": [],
        },
    }
    (fixture / "responses.json").write_text(json.dumps(recorded), encoding="utf-8")
    (fixture / "expected.json").write_text("{}\n", encoding="utf-8")
    return fixture


def test_busy_pr_sample_uses_completed_commits_across_days_despite_non_pr_era(
        monkeypatch, tmp_path):
    fixture = _busy_pr_sample_fixture(tmp_path)
    run_root = tmp_path / "run-busy-pr-sample"
    run_root.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, run_root)

    cp = doc["pr_critical_path"]
    assert cp["sample_target"] >= 100
    assert cp["sampled_pr_count"] >= 100
    assert cp["sample_distinct_days"] >= 5
    assert cp["sample_partial_count"] == 0
    # Page 1 is the in-flight burst; page 2 already supplies the complete
    # 100-commit/five-day suite. Do not crawl the remaining ten pages.
    assert cp["sample_candidate_pages_fetched"] == 2
    assert doc["_fixture_check_reads"] == 0
    assert cp["sample_span_first"].startswith("2026-01-21")
    assert cp["sample_span_last"].startswith("2026-01-25")
    assert "2026-01-21" in report and "2026-01-25" in report
    assert [check for check in checks if not check.skipped and not check.ok] == []


def test_busy_pr_sample_skips_one_hour_in_flight_burst_past_unrelated_era(
        monkeypatch, tmp_path):
    """#306: the newest 20 PR commits are all in flight inside one hour, and an
    unrelated schedule workflow carries a config era. The sample must be
    completed commits spanning days, and that era must not end the walk."""
    fixture = _busy_pr_sample_fixture(tmp_path)
    responses_path = fixture / "responses.json"
    recorded = json.loads(responses_path.read_text(encoding="utf-8"))
    first_page = recorded["workflows"][0]["run_pages"][0]
    burst_start = "2026-01-30T23:00:00Z"
    for index, row in enumerate(first_page):
        if index < 20:
            start = f"2026-01-30T23:{index * 2:02d}:00Z"
            row.update(status="in_progress", conclusion=None,
                       created_at=start, run_started_at=start, updated_at=start)
            completed_at = None
        else:
            start = f"2026-01-30T{(index - 20) // 4:02d}:{(index % 4) * 10:02d}:00Z"
            end = start[:-3] + "05Z"
            row.update(status="completed", conclusion="success",
                       created_at=start, run_started_at=start, updated_at=end)
            completed_at = end
        job = recorded["jobs"][str(row["id"])][0]
        job.update(created_at=start, started_at=start,
                   completed_at=completed_at, conclusion=row["conclusion"])
        recorded["checks"][row["head_sha"]] = ([{
            "name": "gate", "started_at": start, "completed_at": completed_at,
        }] if completed_at else [])
    responses_path.write_text(json.dumps(recorded), encoding="utf-8")
    run_root = tmp_path / "run-one-hour-burst"
    run_root.mkdir()

    doc, report, checks = run_fixture(fixture, monkeypatch, run_root)

    cp = doc["pr_critical_path"]
    assert cp["sampled_pr_count"] >= 100
    assert cp["sample_partial_count"] == 0
    assert cp["sample_distinct_days"] >= 5
    assert cp["sample_candidate_era_door"] is False
    assert cp["sample_stop_reason"] == "target_met"
    assert cp["sample_candidate_pages_fetched"] >= 2
    # Every sampled commit predates the in-flight burst, and the sample spans
    # days rather than the burst's single hour.
    assert cp["sample_span_last"] < burst_start
    assert cp["sample_span_first"][:10] < cp["sample_span_last"][:10]
    assert "workflow configuration boundary reached" not in report
    # The fixture's jobs carry no steps or logs, so drill-phase checks are out
    # of scope here; the PR-sample invariants must run and hold.
    stop = [c for c in checks if c.name.startswith("PR gate sample stop reason")]
    assert len(stop) == 1 and stop[0].ok and not stop[0].skipped, stop
    failed = [c for c in checks if not c.skipped and not c.ok
              and "sample" in c.name.lower()]
    assert failed == [], [(c.name, c.detail) for c in failed]


def test_pr_sample_uses_every_completed_candidate_on_cached_first_page(
        monkeypatch, tmp_path):
    fixture = _busy_pr_sample_fixture(tmp_path)
    (fixture / "workflows" / "ci.yml").write_text(
        "name: CI\non: [pull_request]\njobs:\n  gate:\n"
        "    runs-on: ubuntu-latest\n    steps:\n      - run: make test\n",
        encoding="utf-8")
    responses_path = fixture / "responses.json"
    recorded = json.loads(responses_path.read_text(encoding="utf-8"))
    workflow = recorded["workflows"][0]
    completed = workflow["run_pages"][1]
    workflow["run_pages"] = [completed]
    workflow["runs_30d"] = len(completed)
    for row in completed:
        job = recorded["jobs"][str(row["id"])][0]
        job["steps"] = [{
            "name": "Run tests", "started_at": job["started_at"],
            "completed_at": job["completed_at"], "conclusion": "success",
        }]
    sample_log = "\n".join([
        "uv run pytest tests/integration",
        "plugins: xdist-2.5.0, cov-4.1.0",
        "collected 195 items",
        "tests/integration/test_api.py ................................ [100%]",
        "================== 195 passed in 295.00s (0:04:55) ==================",
    ])
    recorded["logs"] = {
        str(job["id"]): sample_log
        for row in completed for job in recorded["jobs"][str(row["id"])]
    }
    responses_path.write_text(json.dumps(recorded), encoding="utf-8")
    run_root = tmp_path / "run-cached-first-page"
    run_root.mkdir()

    doc, report, checks = run_fixture(fixture, monkeypatch, run_root)

    cp = doc["pr_critical_path"]
    assert cp["sampled_pr_count"] == 100
    assert cp["sample_stop_reason"] == "target_met"
    assert "100 of 100 PRs sampled: target met" in report
    failed_checks = [check for check in checks if not check.skipped and not check.ok]
    assert failed_checks == [], [(check.name, check.detail) for check in failed_checks]


def test_pr_sample_walks_busy_sibling_to_candidate_history_horizon(
        monkeypatch, tmp_path):
    fixture = _busy_pr_sample_fixture(tmp_path)
    (fixture / "workflows" / "sibling.yml").write_text(
        "name: Sibling\non: [pull_request]\njobs:\n  long:\n"
        "    runs-on: ubuntu-latest\n    steps:\n      - run: make test\n",
        encoding="utf-8")
    (fixture / "workflows" / "ci.yml").write_text(
        "name: CI\non: [pull_request]\njobs:\n  gate:\n"
        "    runs-on: ubuntu-latest\n    steps:\n      - run: make test\n",
        encoding="utf-8")
    responses_path = fixture / "responses.json"
    recorded = json.loads(responses_path.read_text(encoding="utf-8"))
    primary = recorded["workflows"][0]
    candidates = primary["run_pages"][1]
    primary["run_pages"] = [candidates]
    primary["runs_30d"] = len(candidates)
    recorded["required_checks"] = ["gate", "long"]
    for row in candidates:
        job = recorded["jobs"][str(row["id"])][0]
        job["steps"] = [{
            "name": "Run tests", "started_at": job["started_at"],
            "completed_at": job["completed_at"], "conclusion": "success",
        }]

    def sibling_run(source: dict, number: int) -> dict:
        row = dict(source)
        row["id"] = 80_000 + number
        return row

    push_only = []
    for index, source in enumerate(candidates):
        row = sibling_run(source, index)
        row["event"] = "push"
        row["head_sha"] = f"push-{index}"
        row["head_branch"] = "staging"
        row["created_at"] = "2026-01-26T23:59:00Z"
        row["run_started_at"] = row["created_at"]
        row["updated_at"] = "2026-01-26T23:59:30Z"
        push_only.append(row)
    older_shared = [sibling_run(row, 100 + index)
                    for index, row in enumerate(candidates)]
    sibling_rows = push_only + older_shared
    for row in sibling_rows:
        started = datetime.fromisoformat(
            row["run_started_at"].replace("Z", "+00:00"))
        completed_at = datetime.fromtimestamp(
            started.timestamp() + 600, timezone.utc).isoformat().replace(
                "+00:00", "Z")
        recorded["jobs"][str(row["id"])] = [{
            "id": row["id"] + 100_000, "name": "long",
            "labels": ["ubuntu-latest"], "created_at": row["created_at"],
            "started_at": row["run_started_at"],
            "completed_at": completed_at, "conclusion": "success",
            "steps": [{
                "name": "Run tests", "started_at": row["run_started_at"],
                "completed_at": completed_at, "conclusion": "success",
            }],
        }]
    recorded["workflows"].append({
        "id": 312, "path": ".github/workflows/sibling.yml",
        "name": "Sibling", "runs_30d": 200,
        "run_pages": [push_only, older_shared],
    })
    recorded["commits_by_workflow"][".github/workflows/sibling.yml"] = []
    sample_log = "\n".join([
        "uv run pytest tests/integration",
        "plugins: xdist-2.5.0, cov-4.1.0",
        "collected 195 items",
        "tests/integration/test_api.py ................................ [100%]",
        "================== 195 passed in 295.00s (0:04:55) ==================",
    ])
    recorded["logs"] = {
        str(job["id"]): sample_log
        for jobs in recorded["jobs"].values() for job in jobs
    }
    responses_path.write_text(json.dumps(recorded), encoding="utf-8")
    run_root = tmp_path / "run-sibling-horizon"
    run_root.mkdir()

    doc, _report, checks = run_fixture(fixture, monkeypatch, run_root)

    cp = doc["pr_critical_path"]
    poles = {row["name"]: row["pole_n"] for row in cp["checks"]}
    assert cp["sampled_pr_count"] == 100
    assert poles["long"] == 100
    assert cp["sample_candidate_pages_fetched"] == 2
    failed_checks = [check for check in checks if not check.skipped and not check.ok]
    assert failed_checks == [], [(check.name, check.detail) for check in failed_checks]


def test_pr_sample_preserves_observable_required_suite_scope(
        monkeypatch, tmp_path):
    fixture = _busy_pr_sample_fixture(tmp_path)
    responses_path = fixture / "responses.json"
    recorded = json.loads(responses_path.read_text(encoding="utf-8"))
    completed = recorded["workflows"][0]["run_pages"][1]
    # Nine docs-only commits completed their workflow without the required gate.
    # They are valid completed PR commits, but not members of the required-suite
    # population used to rank merge gates.
    for row in completed[:9]:
        recorded["jobs"][str(row["id"])] = []
    responses_path.write_text(json.dumps(recorded), encoding="utf-8")
    run_root = tmp_path / "run-required-suite-scope"
    run_root.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, run_root)

    cp = doc["pr_critical_path"]
    assert cp["sampled_pr_count"] == 91
    assert cp["sample_fetched"] == 100
    assert cp["required_suite_scoped"] is True
    assert cp["sample_job_list_scoped"] is True
    assert cp["sample_stop_reason"] == "candidates_exhausted"
    assert "91 of 100 PRs sampled: candidates exhausted" in report
    assert "includes only completed PR commits where every observable required check ran" in report
    assert "includes completed PR commits even when a path-conditional required check did not run" not in report
    assert [check for check in checks if not check.skipped and not check.ok] == []


def test_pr_sample_excludes_skipped_required_jobs(monkeypatch, tmp_path):
    fixture = _busy_pr_sample_fixture(tmp_path)
    responses_path = fixture / "responses.json"
    recorded = json.loads(responses_path.read_text(encoding="utf-8"))
    completed = recorded["workflows"][0]["run_pages"][1]
    for row in completed[:9]:
        recorded["jobs"][str(row["id"])][0]["conclusion"] = "skipped"
    responses_path.write_text(json.dumps(recorded), encoding="utf-8")
    run_root = tmp_path / "run-skipped-required-suite"
    run_root.mkdir()
    doc, _report, checks = run_fixture(fixture, monkeypatch, run_root)

    cp = doc["pr_critical_path"]
    assert cp["sampled_pr_count"] == 91
    assert cp["sample_stop_reason"] == "candidates_exhausted"
    assert [check for check in checks if not check.skipped and not check.ok] == []


def test_pr_sample_pages_past_a_full_push_only_front_page(monkeypatch, tmp_path):
    fixture = _busy_pr_sample_fixture(tmp_path)
    responses_path = fixture / "responses.json"
    recorded = json.loads(responses_path.read_text(encoding="utf-8"))
    front = recorded["workflows"][0]["run_pages"][0]
    for row in front:
        row.update(event="push", status="completed", conclusion="success")
        job = recorded["jobs"][str(row["id"])][0]
        job.update(conclusion="success", completed_at=row["updated_at"])
    responses_path.write_text(json.dumps(recorded), encoding="utf-8")
    run_root = tmp_path / "run-push-front-page"
    run_root.mkdir()
    doc, _report, checks = run_fixture(fixture, monkeypatch, run_root)

    cp = doc["pr_critical_path"]
    assert cp["sampled_pr_count"] == 100
    assert cp["sample_candidate_pages_fetched"] == 2
    assert cp["sample_stop_reason"] == "target_met"
    assert [check for check in checks if not check.skipped and not check.ok] == []


def test_pr_sample_keeps_repo_published_required_status_unscoped(
        monkeypatch, tmp_path):
    fixture = _busy_pr_sample_fixture(tmp_path)
    (fixture / "workflows" / "nightly.yml").unlink()
    real_scan = scan.scan

    def scan_with_publisher(*args, **kwargs):
        scanned = real_scan(*args, **kwargs)
        scanned["workflow_status_publishers"] = {
            ".github/workflows/ci.yml": {
                "sources": [".github/workflows/ci.yml"],
                "contexts": ["All CI"],
            }}
        return scanned

    monkeypatch.setattr(scan, "scan", scan_with_publisher)
    responses_path = fixture / "responses.json"
    recorded = json.loads(responses_path.read_text(encoding="utf-8"))
    recorded["workflows"] = recorded["workflows"][:1]
    recorded["commits_by_workflow"].pop(".github/workflows/nightly.yml", None)
    recorded["required_checks"] = ["All CI"]
    recorded["logs"] = {
        str(job["id"]): "2026-01-30T00:00:00Z completed\n"
        for jobs in recorded["jobs"].values() for job in jobs
    }
    responses_path.write_text(json.dumps(recorded), encoding="utf-8")
    run_root = tmp_path / "run-repo-published-required"
    run_root.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, run_root)

    cp = doc["pr_critical_path"]
    assert cp["required_suite_unsatisfiable"] is False
    assert cp["required_suite_scoped"] is False
    assert cp["required_checks_repo_published"] == ["All CI"]
    assert cp["sample_stop_reason"] == "target_met"
    assert "required suite empty" not in report
    assert [check for check in checks if not check.skipped and not check.ok] == []


def test_pr_sample_discloses_required_check_missing_from_job_lists(
        monkeypatch, tmp_path):
    fixture = _busy_pr_sample_fixture(tmp_path)
    responses_path = fixture / "responses.json"
    recorded = json.loads(responses_path.read_text(encoding="utf-8"))
    recorded["required_checks"] = ["gate", "external-review"]
    responses_path.write_text(json.dumps(recorded), encoding="utf-8")
    run_root = tmp_path / "run-external-required"
    run_root.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, run_root)

    assert doc["pr_critical_path"]["required_checks_unobservable"] == ["external-review"]
    assert doc["pr_critical_path"]["required_suite_scoped"] is True
    assert doc["pr_critical_path"]["sample_job_list_scoped"] is True
    assert "Status-only required check(s) excluded from the suite test" in report
    assert "Required-suite coverage comes from run/job lists" in report
    assert "external-review" in report
    assert [check for check in checks if not check.skipped and not check.ok] == []


def test_pr_sample_keeps_empty_observable_required_suite_empty(
        monkeypatch, tmp_path):
    fixture = _busy_pr_sample_fixture(tmp_path, extended=True)
    responses_path = fixture / "responses.json"
    recorded = json.loads(responses_path.read_text(encoding="utf-8"))
    recorded["required_checks"] = ["gate", "lint"]
    completed = [
        row for page in recorded["workflows"][0]["run_pages"][1:]
        for row in page
    ]
    for index, row in enumerate(completed):
        recorded["jobs"][str(row["id"])][0]["name"] = (
            "gate" if index % 2 == 0 else "lint")
    responses_path.write_text(json.dumps(recorded), encoding="utf-8")
    run_root = tmp_path / "run-empty-required-suite"
    run_root.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, run_root)

    cp = doc["pr_critical_path"]
    assert cp["sampled_pr_count"] == 0
    assert cp["required_suite_scoped"] is True
    assert cp["required_suite_unsatisfiable"] is True
    assert cp["sample_job_list_scoped"] is True
    assert cp["sample_stop_reason"] == "required_suite_empty"
    assert "0 of 100 PRs sampled: required suite empty" in report
    assert "no commit ran every observable required check" in report
    assert "No run history to measure" not in report
    agent_summary = summary.build_summary(doc)
    assert "0 PR / merge-queue candidates ran a timed check" not in agent_summary
    assert "recency-only (external required suite, no PR carried it)" not in agent_summary
    assert "no commit ran every observable required check" in agent_summary
    assert [check for check in checks if not check.skipped and not check.ok] == []


def test_pr_sample_preserves_external_only_required_check_and_wall_bound(
        monkeypatch, tmp_path):
    fixture = _busy_pr_sample_fixture(tmp_path, extended=True)
    responses_path = fixture / "responses.json"
    recorded = json.loads(responses_path.read_text(encoding="utf-8"))
    recorded["required_checks"] = ["external-review"]
    responses_path.write_text(json.dumps(recorded), encoding="utf-8")
    run_root = tmp_path / "run-external-only-required"
    run_root.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, run_root)

    cp = doc["pr_critical_path"]
    assert cp["required_checks_unobservable"] == ["external-review"]
    assert cp["required_suite_scoped"] is False
    assert cp["required_suite_unsatisfiable"] is True
    assert cp["sample_stop_reason"] == "required_checks_unobservable"
    assert "required checks unobservable" in report
    assert "external-review" in report
    wall_check = next(
        check for check in checks
        if check.name == "per-commit wall-clock projections are physically bounded")
    assert wall_check.ok
    assert [check for check in checks if not check.skipped and not check.ok] == []


def test_pr_sample_marks_commit_partial_when_any_run_job_fetch_fails(
        monkeypatch, tmp_path):
    fixture = _busy_pr_sample_fixture(tmp_path)
    (fixture / "workflows" / "sibling.yml").write_text(
        "name: Sibling\non: [pull_request]\njobs:\n  sibling:\n"
        "    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n",
        encoding="utf-8")
    responses_path = fixture / "responses.json"
    recorded = json.loads(responses_path.read_text(encoding="utf-8"))
    completed = recorded["workflows"][0]["run_pages"][1]
    sibling_rows = []
    failed_ids = []
    for index, source in enumerate(completed):
        row = dict(source)
        row["id"] = 70_000 + index
        sibling_rows.append(row)
        job = dict(recorded["jobs"][str(source["id"])][0])
        job.update(id=170_000 + index, name="sibling")
        recorded["jobs"][str(row["id"])] = [job]
        if index >= 40:
            failed_ids.append(str(row["id"]))
    recorded["failed_job_ids"] = failed_ids
    recorded["workflows"].append({
        "id": 710, "path": ".github/workflows/sibling.yml", "name": "Sibling",
        "runs_30d": 100, "run_pages": [sibling_rows],
    })
    responses_path.write_text(json.dumps(recorded), encoding="utf-8")
    run_root = tmp_path / "run-partial-job-fetch"
    run_root.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, run_root)

    cp = doc["pr_critical_path"]
    assert cp["sample_partial_count"] == 60
    assert "PR gate sample (ordering withheld)" in report
    assert "gate frequency and pole order are unreliable" in report
    assert "failed job-list reads remain partial and unverified" in report
    assert "includes only completed PR commits where every observable required check ran" not in report
    assert [check for check in checks if not check.skipped and not check.ok] == []


@pytest.mark.parametrize(("days", "stop"), [
    (6, "target_met"), (10, "candidates_exhausted"),
])
def test_pr_sample_walks_for_requested_elapsed_window(monkeypatch, tmp_path, days, stop):
    fixture = _busy_pr_sample_fixture(tmp_path, extended=True)
    responses_path = fixture / "responses.json"
    recorded = json.loads(responses_path.read_text(encoding="utf-8"))
    recorded["min_sample_days"] = days
    row = recorded["workflows"][0]["run_pages"][-1][-1]
    for obj in (row, recorded["jobs"][str(row["id"])][0]):
        for key in ("created_at", "run_started_at", "updated_at", "started_at", "completed_at"):
            if key in obj:
                obj[key] = obj[key].replace("2026-01-21", "2026-01-18")
    responses_path.write_text(json.dumps(recorded), encoding="utf-8")
    run_root = tmp_path / "run-elapsed-window"
    run_root.mkdir()

    doc, report, checks = run_fixture(fixture, monkeypatch, run_root)

    cp = doc["pr_critical_path"]
    assert cp["sample_stop_reason"] == stop
    assert cp["sample_min_elapsed_days"] == days
    assert cp["sample_span_first"].startswith("2026-01-18")
    assert f"minimum elapsed window: {days} days" in report
    assert [check for check in checks if not check.skipped and not check.ok] == []

    findings_path = run_root / fixture.name / "findings.json"
    tampered = report.replace(f"; minimum elapsed window: {days} days", "", 1)
    assert not vr.check_pr_sample_stop_reason(tampered, findings_path).ok


def test_pr_sample_recomputes_span_after_workflow_era_scope(
        monkeypatch, tmp_path):
    fixture = _busy_pr_sample_fixture(tmp_path, extended=True)
    original_scope = cr._era_scope_pr_spine_sample

    def drop_oldest_day(repr_shas, per_sha_checks, sha_intervals, *args, **kwargs):
        scoped = original_scope(
            repr_shas, per_sha_checks, sha_intervals, *args, **kwargs)
        kept_shas, kept_checks, kept_intervals, _dropped = scoped
        return (kept_shas[:-1], kept_checks[:-1],
                {sha: kept_intervals.get(sha, {}) for sha in kept_shas[:-1]}, 1)

    monkeypatch.setattr(cr, "_era_scope_pr_spine_sample", drop_oldest_day)
    run_root = tmp_path / "run-era-span"
    run_root.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, run_root)

    cp = doc["pr_critical_path"]
    assert cp["sampled_pr_count"] == 153
    assert cp["sample_distinct_days"] == 4
    assert cp["sample_span_first"].startswith("2026-01-22")
    assert cp["sample_span_last"].startswith("2026-01-25")
    assert cp["sample_complete"] is False
    assert cp["sample_stop_reason"] == "era_door"
    assert "2026-01-22 to 2026-01-25" in report
    assert [check for check in checks if not check.skipped and not check.ok] == []


def test_mostly_partial_pr_sample_marks_gate_order_unreliable_and_verifies(
        monkeypatch, tmp_path):
    fixture = _busy_pr_sample_fixture(tmp_path)
    responses_path = fixture / "responses.json"
    recorded = json.loads(responses_path.read_text(encoding="utf-8"))
    completed_ids = sorted(
        int(row["id"]) for row in recorded["workflows"][0]["run_pages"][1])
    recorded["failed_job_ids"] = [str(run_id) for run_id in completed_ids[:60]]
    responses_path.write_text(json.dumps(recorded), encoding="utf-8")
    run_root = tmp_path / "run-mostly-partial"
    run_root.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, run_root)

    cp = doc["pr_critical_path"]
    assert cp["sample_partial_count"] * 2 > cp["sampled_pr_count"]
    label = "gate frequency and pole order are unreliable"
    assert label in report
    neutral = "PR gate sample (ordering withheld)"
    headline = "Which checks gate (the critical-path ordering)"
    assert neutral in report
    assert headline not in report
    assert [check for check in checks if not check.skipped and not check.ok] == []

    findings_path = run_root / fixture.name / "findings.json"
    rejected = vr.check_pr_sample_stop_reason(
        report.replace(label, "gate ordering"), findings_path)
    assert not rejected.ok
    assert "reliability warning" in rejected.detail

    rejected_headline = vr.check_pr_sample_stop_reason(
        report.replace(neutral, headline), findings_path)
    assert not rejected_headline.ok
    assert "still headlines" in rejected_headline.detail

    tampered = json.loads(findings_path.read_text(encoding="utf-8"))
    tampered["pr_critical_path"]["sample_span_first"] = ""
    tampered["pr_critical_path"]["sample_span_last"] = ""
    findings_path.write_text(json.dumps(tampered), encoding="utf-8")
    rejected_span = vr.check_pr_sample_stop_reason(report, findings_path)
    assert not rejected_span.ok
    assert "omits its first-to-last commit span" in rejected_span.detail


def test_busy_pr_job_population_orders_gates_by_month_like_share(
        monkeypatch, tmp_path):
    fixture = _busy_pr_sample_fixture(tmp_path, extended=True)
    (fixture / "workflows" / "ci.yml").write_text(
        "name: CI\non: [pull_request]\njobs:\n"
        + "".join(f"  {name.lower()}:\n    name: {name}\n"
                  "    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n"
                  for name in ("A", "B", "C", "D", "Background")),
        encoding="utf-8")
    responses_path = fixture / "responses.json"
    recorded = json.loads(responses_path.read_text(encoding="utf-8"))
    recorded["required_checks"] = []

    # Use the smallest integer population that represents D's 0.65% share:
    # 1/154 = 0.649%.
    pr_ids = sorted(int(run_id) for run_id in recorded["jobs"]
                    if int(run_id) < 40_000)
    completed_ids = [int(row["id"])
                     for page in recorded["workflows"][0]["run_pages"][1:]
                     for row in page]
    winners = ((["A"] * 32) + (["B"] * 17) + (["C"] * 14) + ["D"]
               + (["Background"] * 90))
    winner_by_id = dict(zip(completed_ids, winners))
    for run_id in pr_ids:
        winner = winner_by_id.get(run_id, "A")
        base = recorded["jobs"][str(run_id)][0]
        rows = []
        for offset, name in enumerate(("A", "B", "C", "D", "Background"), 1):
            row = dict(base)
            row["id"] = run_id * 10 + offset
            row["name"] = name
            row["started_at"] = base["started_at"]
            start = datetime.fromisoformat(base["started_at"].replace("Z", "+00:00"))
            seconds = 600 if name == winner else 100
            row["completed_at"] = datetime.fromtimestamp(
                start.timestamp() + seconds, timezone.utc).isoformat().replace("+00:00", "Z")
            rows.append(row)
        recorded["jobs"][str(run_id)] = rows
    responses_path.write_text(json.dumps(recorded), encoding="utf-8")
    run_root = tmp_path / "run-gate-share-order"
    run_root.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, run_root)

    poles = {row["name"]: row["pole_n"]
             for row in doc["pr_critical_path"]["checks"]}
    assert doc["pr_critical_path"]["sampled_pr_count"] == 154
    # D's one 600 s run is above D's own P95 (100 s over 154 runs), so it counts at 100 s and
    # that PR is a five-way tie at 100 s, which credits every co-last check: A, B and C each
    # gain that one PR. The shares keep their month-like order.
    assert [poles[name] for name in ("A", "B", "C", "D")] == [33, 18, 15, 1]
    assert "154 PRs sampled (minimum target 100): target met" in report
    assert "154 of 100" not in report
    assert [check for check in checks if not check.skipped and not check.ok] == []


def test_pr_sample_pages_until_target_through_collect_and_full_verifier(
        monkeypatch, tmp_path):
    fixture = _pr_sample_fixture(tmp_path, second_page=True)
    run_root = tmp_path / "run"
    run_root.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, run_root)

    cp = doc["pr_critical_path"]
    assert cp["sampled_pr_count"] == 100
    assert cp["sample_stop_reason"] == "target_met"
    assert cp["commit_wall_clock"]["n"] == 100
    assert sum(
        fact.get("partial") is not True
        for fact in cp["commit_wall_clock"]["facts"]) == 100
    assert [c for c in checks if not c.skipped and not c.ok] == []
    assert "100 of 100 PRs sampled: target met" in report


def test_walk_continues_past_ineligible_candidates(monkeypatch, tmp_path):
    fixture = _pr_sample_fixture(tmp_path, second_page=True, third_page=True)
    (fixture / "workflows" / "sibling.yml").write_text(
        "name: Sibling\non: [pull_request]\njobs:\n  sibling:\n"
        "    runs-on: ubuntu-latest\n    steps:\n"
        "      - run: pip install -r requirements.txt\n",
        encoding="utf-8")
    responses_path = fixture / "responses.json"
    recorded = json.loads(responses_path.read_text(encoding="utf-8"))
    for jobs in recorded["jobs"].values():
        jobs[0]["name"] = "gate"
    ci_pages = recorded["workflows"][0]["run_pages"]
    sibling_pages = []
    for page in ci_pages[:2]:
        rows = []
        for source in page:
            row = dict(source)
            row["id"] = 80_000 + int(source["id"])
            row.update(status="in_progress", conclusion=None)
            rows.append(row)
        sibling_pages.append(rows)
    recorded["workflows"].append({
        "id": 810, "path": ".github/workflows/sibling.yml", "name": "Sibling",
        "runs_30d": 200, "run_pages": sibling_pages,
    })
    responses_path.write_text(json.dumps(recorded), encoding="utf-8")
    run_root = tmp_path / "run-ineligible-pages"
    run_root.mkdir()
    doc, _report, checks = run_fixture(fixture, monkeypatch, run_root)

    cp = doc["pr_critical_path"]
    assert cp["sampled_pr_count"] == 100
    assert cp["sample_complete"] is True
    assert cp["sample_candidate_pages_fetched"] >= 3
    assert [check for check in checks if not check.skipped and not check.ok] == []


def test_pr_sample_page_cap_and_offline_query_budget_are_pinned(
        monkeypatch, tmp_path):
    fixture = _pr_sample_fixture(tmp_path, second_page=False)
    responses_path = fixture / "responses.json"
    recorded = json.loads(responses_path.read_text(encoding="utf-8"))
    template_run = recorded["workflows"][0]["run_pages"][0][0]
    template_job = recorded["jobs"][str(template_run["id"])][0]
    pages = []
    jobs = {}
    checks = {}
    for page_number in range(cr._PR_CANDIDATE_PAGE_CAP):
        page = []
        for offset in range(100):
            number = page_number * 100 + offset
            row = dict(template_run)
            row.update(id=90_000 + number, head_branch=f"cap-{number}",
                       head_sha=f"cap-sha-{number}",
                       created_at=f"2026-01-25T{offset % 24:02d}:00:00Z",
                       run_started_at=f"2026-01-25T{offset % 24:02d}:00:00Z",
                       updated_at=f"2026-01-25T{offset % 24:02d}:05:00Z")
            page.append(row)
            job = dict(template_job)
            job.update(id=190_000 + number, created_at=row["created_at"],
                       started_at=row["run_started_at"], completed_at=row["updated_at"])
            jobs[str(row["id"])] = [job]
            checks[row["head_sha"]] = [{
                "name": "gate", "started_at": row["run_started_at"],
                "completed_at": row["updated_at"],
            }]
        pages.append(page)
    recorded["workflows"][0]["run_pages"] = pages
    recorded["workflows"][0]["runs_30d"] = 1200
    recorded["jobs"] = jobs
    recorded["checks"] = checks
    responses_path.write_text(json.dumps(recorded), encoding="utf-8")
    run_root = tmp_path / "run-page-cap"
    run_root.mkdir()
    doc, report, full_checks = run_fixture(fixture, monkeypatch, run_root)

    cp = doc["pr_critical_path"]
    assert cp["sample_candidate_pages_fetched"] == cr._PR_CANDIDATE_PAGE_CAP == 12
    assert cp["sample_stop_reason"] == "page_cap"
    # Deliberate offline budget: twelve run-list pages plus the selected job
    # population and the ordinary repository/config probes.
    assert doc["data_sources"]["gh_query_count"] == 243
    assert "100 of 100 PRs sampled: page cap" in report
    assert [check for check in full_checks if not check.skipped and not check.ok] == []


@pytest.mark.parametrize("min_days", [None, 24])
def test_pr_sample_job_list_reads_stop_at_the_shared_contract_cap(
        monkeypatch, tmp_path, min_days):
    fixture = _pr_sample_fixture(tmp_path, second_page=False)
    responses_path = fixture / "responses.json"
    recorded = json.loads(responses_path.read_text(encoding="utf-8"))
    template_run = recorded["workflows"][0]["run_pages"][0][0]
    template_job = recorded["jobs"][str(template_run["id"])][0]
    pages = []
    jobs = {}
    for page_number in range(cr._PR_CANDIDATE_PAGE_CAP):
        page = []
        for offset in range(100):
            number = page_number * 100 + offset
            row = dict(template_run)
            day = 25 - min(number // 20, 20)
            stamp = f"2026-01-{day:02d}T{offset % 20:02d}:00:00Z"
            row.update(id=290_000 + number, head_branch=f"budget-{number}",
                       head_sha=f"budget-sha-{number}", created_at=stamp,
                       run_started_at=stamp,
                       updated_at=stamp.replace(":00Z", ":30Z"))
            page.append(row)
            job = dict(template_job)
            job.update(id=390_000 + number, name="path-conditional",
                       created_at=row["created_at"],
                       started_at=row["run_started_at"],
                       completed_at=row["updated_at"])
            jobs[str(row["id"])] = [job]
        pages.append(page)
    recorded["workflows"][0]["run_pages"] = pages
    recorded["workflows"][0]["runs_30d"] = 1200
    sibling = dict(recorded["workflows"][0])
    sibling.update(id=811, path=".github/workflows/sibling-budget.yml",
                   name="Sibling budget", runs_30d=100)
    sibling_page = []
    for offset, source in enumerate(pages[0]):
        row = dict(source)
        row["id"] = 490_000 + offset
        sibling_page.append(row)
        jobs[str(row["id"])] = [
            dict(jobs[str(source["id"])][0], id=590_000 + offset)
        ]
    sibling["run_pages"] = [sibling_page]
    recorded["workflows"].append(sibling)
    recorded["jobs"] = jobs
    if min_days is not None:
        recorded["min_sample_days"] = min_days
    responses_path.write_text(json.dumps(recorded), encoding="utf-8")
    run_root = tmp_path / "run-job-list-cap"
    run_root.mkdir()

    doc, report, checks = run_fixture(fixture, monkeypatch, run_root)

    cp = doc["pr_critical_path"]
    assert cp["sample_job_list_reads"] == cr._PR_SAMPLE_JOB_LIST_READ_CAP == 1200
    # The ordinary 20-run workflow drill happens before representative sampling
    # and those successful payloads become free memo hits. Exclude those known
    # baseline reads; the candidate walk itself must issue no more than its stamp.
    baseline_ids = {str(290_000 + offset) for offset in range(20)}
    observed_candidate_reads = sum(
        count for run_id, count in doc["_fixture_job_reads"].items()
        if run_id not in baseline_ids)
    assert observed_candidate_reads == cr._PR_SAMPLE_JOB_LIST_READ_CAP
    assert cp["sample_job_list_cap_hit"] is True
    assert cp["sample_stop_reason"] == "job_list_cap"
    assert [c for c in checks if not c.skipped and not c.ok] == []
    assert "1200 of at most 1200; cap reached" in report
    if min_days is not None:
        assert cp["sample_complete"] is False
        assert f"minimum elapsed window: {min_days} days" in report


def test_pr_sample_does_not_treat_fallback_as_target_through_full_pipeline(
        monkeypatch, tmp_path):
    fixture = _pr_sample_fixture(
        tmp_path, second_page=True, zero_first_matches=True)
    run_root = tmp_path / "run-zero-strict-first-page"
    run_root.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, run_root)

    cp = doc["pr_critical_path"]
    assert cp["sampled_pr_count"] == 100
    assert cp["sample_stop_reason"] == "target_met"
    assert cp["required_suite_unsatisfiable"] is False
    assert cp["sample_candidate_pages_fetched"] == 2
    assert [c for c in checks if not c.skipped and not c.ok] == []
    assert "100 of 100 PRs sampled: target met" in report


def test_pr_sample_stops_after_job_population_reaches_target(
        monkeypatch, tmp_path):
    fixture = _pr_sample_fixture(
        tmp_path, second_page=True, third_page=True,
        zero_first_matches=True, matches_on_third=True)
    run_root = tmp_path / "run-third-page-target"
    run_root.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, run_root)

    cp = doc["pr_critical_path"]
    assert cp["sampled_pr_count"] == 100
    assert cp["sample_stop_reason"] == "target_met"
    assert cp["sample_candidate_pages_fetched"] == 3
    assert [c for c in checks if not c.skipped and not c.ok] == []
    assert "100 of 100 PRs sampled: target met" in report


def test_pr_sample_reads_only_the_newest_population_needed_for_its_goal(
        monkeypatch, tmp_path):
    fixture = _busy_pr_sample_fixture(tmp_path, extended=True)
    responses_path = fixture / "responses.json"
    recorded = json.loads(responses_path.read_text(encoding="utf-8"))
    completed = [
        row for page in recorded["workflows"][0]["run_pages"][1:]
        for row in page
    ]
    recorded["workflows"][0]["run_pages"] = [
        recorded["workflows"][0]["run_pages"][0], completed]
    # The newest 100 already span five days; another 54 completed commits are
    # visible on the same fetched pages but are unnecessary for the sample goal.
    for index, row in enumerate(completed):
        day = 25 - min(index // 20, 5)
        hour = index % 20
        start = f"2026-01-{day:02d}T{hour:02d}:00:00Z"
        end = f"2026-01-{day:02d}T{hour:02d}:01:00Z"
        row.update(created_at=start, run_started_at=start, updated_at=end)
        job = recorded["jobs"][str(row["id"])][0]
        job.update(created_at=start, started_at=start, completed_at=end)
    responses_path.write_text(json.dumps(recorded), encoding="utf-8")
    run_root = tmp_path / "run-bounded-job-population"
    run_root.mkdir()
    doc, _report, checks = run_fixture(fixture, monkeypatch, run_root)

    completed_ids = {str(row["id"]) for row in completed}
    read_completed = {
        run_id: count for run_id, count in doc["_fixture_job_reads"].items()
        if run_id in completed_ids
    }
    assert len(read_completed) == 100
    assert set(read_completed.values()) == {1}
    assert doc["pr_critical_path"]["sampled_pr_count"] == 100
    assert doc["pr_critical_path"]["sample_distinct_days"] == 5
    assert [check for check in checks if not check.skipped and not check.ok] == []


def test_short_pr_sample_names_exhausted_candidates_through_full_pipeline(
        monkeypatch, tmp_path):
    fixture = _pr_sample_fixture(tmp_path, second_page=False)
    run_root = tmp_path / "run"
    run_root.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, run_root)

    cp = doc["pr_critical_path"]
    assert cp["sampled_pr_count"] == 9
    assert cp["sample_stop_reason"] == "candidates_exhausted"
    assert [c for c in checks if not c.skipped and not c.ok] == []
    assert "9 of 100 PRs sampled: candidates exhausted" in report


def test_pr_sample_uses_completed_job_rows_without_check_row_filter(
        monkeypatch, tmp_path):
    fixture = _pr_sample_fixture(
        tmp_path, second_page=True, third_page=True)
    responses_path = fixture / "responses.json"
    recorded = json.loads(responses_path.read_text(encoding="utf-8"))
    for jobs in recorded["jobs"].values():
        jobs[0]["name"] = "gate"
    responses_path.write_text(json.dumps(recorded), encoding="utf-8")
    run_root = tmp_path / "run-page-cap"
    run_root.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, run_root)

    cp = doc["pr_critical_path"]
    assert cp["sampled_pr_count"] == 100
    assert cp["sample_stop_reason"] == "target_met"
    assert cp["sample_candidate_pages_fetched"] == 1
    assert cp["sample_candidate_page_cap"] == cr._PR_CANDIDATE_PAGE_CAP == 12
    assert [c for c in checks if not c.skipped and not c.ok] == []
    assert "100 of 100 PRs sampled: target met" in report


def test_pr_sample_large_exhausted_window_is_not_called_selector_limited(
        monkeypatch, tmp_path):
    fixture = _pr_sample_fixture(
        tmp_path, second_page=False, wide_short_window=True)
    run_root = tmp_path / "run-selector-cap"
    run_root.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, run_root)

    cp = doc["pr_critical_path"]
    assert 0 < cp["sampled_pr_count"] < 100
    assert cp["sample_candidate_selection_limited"] is False, {
        key: cp.get(key) for key in (
            "sample_fetched", "sampled_pr_count", "sample_stop_reason",
            "sample_candidate_pages_exhausted")}
    assert cp["sample_stop_reason"] == "candidates_exhausted"
    assert cp["sample_candidate_pages_exhausted"] is True
    assert [c for c in checks if not c.skipped and not c.ok] == []
    assert "of 100 PRs sampled: candidates exhausted" in report


def test_pr_sample_page_failure_is_named_through_full_pipeline(
        monkeypatch, tmp_path):
    fixture = _pr_sample_fixture(
        tmp_path, second_page=True, fail_second_page=True)
    run_root = tmp_path / "run-fetch-failure"
    run_root.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, run_root)

    cp = doc["pr_critical_path"]
    assert cp["sampled_pr_count"] == 9
    assert cp["sample_stop_reason"] == "fetch_failures"
    assert cp["sample_candidate_page_fetch_failures"] == 1
    assert [c for c in checks if not c.skipped and not c.ok] == []
    assert "9 of 100 PRs sampled: fetch failures" in report


def test_pr_sample_initial_page_failure_is_named_through_full_pipeline(
        monkeypatch, tmp_path):
    fixture = _pr_sample_fixture(
        tmp_path, second_page=False, fail_first_page=True)
    run_root = tmp_path / "run-initial-fetch-failure"
    run_root.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, run_root)

    cp = doc["pr_critical_path"]
    assert cp["sample_stop_reason"] == "fetch_failures"
    assert cp["sample_candidate_page_fetch_failures"] == 1
    assert [c for c in checks if not c.skipped and not c.ok] == []
    assert "PRs sampled: fetch failures" in report


def test_pr_sample_stops_at_era_boundary_discovered_on_later_page(
        monkeypatch, tmp_path):
    fixture = _pr_sample_fixture(
        tmp_path, second_page=True, third_page=True, era_boundary=True)
    run_root = tmp_path / "run-later-era-door"
    run_root.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, run_root)

    cp = doc["pr_critical_path"]
    assert cp["sampled_pr_count"] == 9
    assert cp["sample_stop_reason"] == "era_door"
    assert cp["sample_candidate_era_door"] is True
    assert cp["sample_complete"] is False
    assert [c for c in checks if not c.skipped and not c.ok] == []
    assert "9 of 100 PRs sampled: workflow configuration boundary reached" in report
    assert "era door" not in report


def test_pr_sample_verifier_rejects_doctored_stop_reason(monkeypatch, tmp_path):
    fixture = _pr_sample_fixture(tmp_path, second_page=False)
    run_root = tmp_path / "run-doctored-stop-reason"
    run_root.mkdir()
    doc, report, _checks = run_fixture(fixture, monkeypatch, run_root)
    findings_path = run_root / "findings.json"
    doc["pr_critical_path"]["sample_stop_reason"] = "target_met"
    findings_path.write_text(json.dumps(doc), encoding="utf-8")

    check = vr.check_pr_sample_stop_reason(report, findings_path)
    assert not check.ok
    assert "expected 'candidates_exhausted'" in check.detail

    cp = doc["pr_critical_path"]
    cp["sample_stop_reason"] = "candidates_exhausted"
    cp["sample_target"] = 1
    findings_path.write_text(json.dumps(doc), encoding="utf-8")
    tampered_report = report.replace("of 100 PRs sampled", "of 1 PRs sampled")
    check = vr.check_pr_sample_stop_reason(tampered_report, findings_path)
    assert not check.ok and "sample contract" in check.detail

    cp["sample_target"] = cr._PR_SAMPLE_TARGET
    cp["sample_candidate_pages_fetched"] = 2
    cp["sample_candidate_page_cap"] = 1
    findings_path.write_text(json.dumps(doc), encoding="utf-8")
    check = vr.check_pr_sample_stop_reason(report, findings_path)
    assert not check.ok and "page cap" in check.detail


def test_fixture_set_catches_required_crown_regression(monkeypatch, tmp_path):
    fixture = FIXTURE_ROOT / "unpinnable-slow-check"
    monkeypatch.setattr(
        cr, "_pole_is_required_reachable", lambda *args, **kwargs: True)
    doc, _report, checks = run_fixture(fixture, monkeypatch, tmp_path)
    facts = fixture_facts(doc, checks)
    assert facts["headline"]["check"] != "unit"


def test_fixture_set_catches_leaf_precedence_regression(monkeypatch, tmp_path):
    fixture = FIXTURE_ROOT / "serial-chain"
    real_parse = bp._parse_log

    def reverted_parse(text: str, *args, **kwargs):
        if "Cache not found for input keys:" in text and "./run-test.sh" in text:
            text = "\n".join(
                line for line in text.splitlines()
                if "Cache not found for input keys:" not in line)
        return real_parse(text, *args, **kwargs)

    monkeypatch.setattr(bp, "_parse_log", reverted_parse)
    doc, _report, checks = run_fixture(fixture, monkeypatch, tmp_path)
    with pytest.raises(
            AssertionError, match=r"serial-chain: leaves\[0\] changed"):
        assert_fixture_facts(fixture, fixture_facts(doc, checks))


def test_fixture_set_catches_unconfirmed_gate_credit_regression(
        monkeypatch, tmp_path):
    fixture = FIXTURE_ROOT / "unpinnable-slow-check"
    monkeypatch.setattr(cr, "_pole_is_required_reachable", lambda *args, **kwargs: True)
    doc, _report, checks = run_fixture(fixture, monkeypatch, tmp_path)
    with pytest.raises(
            AssertionError,
            match=r"unpinnable-slow-check: credited_findings\.length changed"):
        assert_fixture_facts(fixture, fixture_facts(doc, checks))


def test_gate_frequency_confidence_discloses_bookkeeping_and_withholds_order(
        monkeypatch, tmp_path):
    """Whole pipeline: a 30s last job is disclosed, never ranked as developer wait."""
    fixture = FIXTURE_ROOT / "bookkeeping-last-job"
    run_root = tmp_path / "run"
    run_root.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, run_root)
    cp = doc["pr_critical_path"]

    assert cp["bookkeeping_checks"] == ["cleanup"]
    assert cp["critical_path_check"] != "cleanup"
    assert all(row.get("name") != "cleanup" for row in cp["checks"])
    assert "cleanup" in report and "under 60s" in report
    assert "rough 95% interval" in report
    assert "2026-01-24 to 2026-01-28" in report
    confidence_claims = [
        claim for claim in bp._LAST_CLAIMS.to_json()["claims"]
        if claim["kind"] == "pole_gate_prompt"
        and "gate_interval_lo" in claim["fields"]]
    assert confidence_claims
    assert all(
        {"gate_interval_lo", "gate_interval_hi", "sample_span_first", "sample_span_last",
         "gate_order_supported"}
        <= claim["fields"].keys()
        for claim in confidence_claims)
    assert all(claim["fields"]["gate_order_supported"] is False
               for claim in confidence_claims)
    # Both visible poles carry the same workflow estimate, so their displayed
    # rows are tied and must not be presented as a supported order.
    assert "pole order is not supported" in report
    assert not [check for check in checks if not check.skipped and not check.ok]

    legacy = json.loads(json.dumps(doc))
    legacy["pr_critical_path"].pop("gate_interval_z")
    legacy_path = run_root / fixture.name / "legacy-findings.json"
    legacy_path.write_text(json.dumps(legacy), encoding="utf-8")
    legacy_check = vr.check_gate_frequency_confidence(report, legacy_path)
    assert legacy_check.ok and legacy_check.skipped
    assert "recorded interval constant" in legacy_check.detail

    two_workflow_doc = json.loads(json.dumps(doc))
    for row in two_workflow_doc["pr_critical_path"]["checks"]:
        if row.get("name") == "build":
            row["workflow_file"] = ".github/workflows/build.yml"
    for pole in two_workflow_doc["pr_critical_path"]["poles"]:
        if pole.get("check") == "build":
            pole["workflow_file"] = ".github/workflows/build.yml"
    two_workflow_report = bp.render(two_workflow_doc, captured_at="2026-01-31T00:00:00Z")
    assert "`ci.yml` gates 10/20" in two_workflow_report
    assert "`build.yml` gates 10/20" in two_workflow_report
    assert "pole order is not supported" in two_workflow_report

    mutant = json.loads(json.dumps(doc))
    mutant_cp = mutant["pr_critical_path"]
    mutant_cp["sample_distinct_days"] = 1
    mutant_cp["sample_span_first"] = mutant_cp["sample_span_last"]
    positive = [row for row in mutant_cp["checks"] if row.get("pole_n")]
    assert len(positive) >= 2
    positive[0]["pole_n"], positive[1]["pole_n"] = 3, 2
    ranked_report = re.sub(
        r" \*\*Gate-frequency confidence:\*\*.*?(?= \*\*Short bookkeeping jobs)",
        "", report)
    out = run_root / fixture.name
    findings_path = out / "findings.json"
    report_path = out / "report.md"
    findings_path.write_text(json.dumps(mutant), encoding="utf-8")
    report_path.write_text(ranked_report, encoding="utf-8")
    mutant_checks = vr.run_checks(
        ranked_report, report_path, findings_path, skill_repo=None)
    assert any(
        check.name == (
            "gate-frequency ordering has enough events, span, and "
            "non-overlapping intervals") and not check.ok
        for check in mutant_checks)


    for bad_report in (
            re.sub(r"rough 95% interval \d+-\d+%", "rough 95% interval 99-100%", report),
            re.sub(r"; 2026-01-24 to 2026-01-28(?=\))", "", report)):
        report_path.write_text(bad_report, encoding="utf-8")
        bad_checks = vr.run_checks(bad_report, report_path, out / "findings.json", skill_repo=None)
        assert any(
            check.name == (
                "gate-frequency ordering has enough events, span, and "
                "non-overlapping intervals") and not check.ok
            for check in bad_checks)


def test_all_short_file_backed_gates_do_not_become_external_floor_fallback(
        monkeypatch, tmp_path):
    """Whole pipeline: an all-bookkeeping sample stays honest about its source."""
    fixture = tmp_path / "fixtures" / "all-short-required-gate"
    fixture.parent.mkdir()
    shutil.copytree(FIXTURE_ROOT / "bookkeeping-last-job", fixture)
    responses_path = fixture / "responses.json"
    recorded = json.loads(responses_path.read_text(encoding="utf-8"))
    recorded["required_checks"] = ["gate"]
    responses_path.write_text(json.dumps(recorded), encoding="utf-8")
    workflow_path = fixture / "workflows" / "ci.yml"
    workflow_path.write_text(
        workflow_path.read_text(encoding="utf-8").replace("    needs: build\n", ""),
        encoding="utf-8")
    monkeypatch.setattr(cr, "_GATE_BOOKKEEPING_CUTOFF_S", 1_000.0)
    doc, report, checks = run_fixture(fixture, monkeypatch, tmp_path)
    cp = doc["pr_critical_path"]

    assert cp.get("gate_kind") != "pr_floor_fallback"
    assert [row["check"] for row in cp["poles"]] == ["gate"]
    assert [row["name"] for row in cp["checks"]] == ["gate"]
    assert cp["bookkeeping_checks"] == []
    assert "external/managed" not in report
    failures = [check for check in checks if not check.skipped and not check.ok]
    assert failures == [], [(check.name, check.detail) for check in failures]


def test_all_short_unscoped_sample_keeps_its_most_frequent_last_finisher(
        monkeypatch, tmp_path):
    """Whole pipeline: an unreadable required set does not crown a zero-frequency check."""
    fixture = tmp_path / "fixtures" / "all-short-unscoped-gate"
    fixture.parent.mkdir()
    shutil.copytree(FIXTURE_ROOT / "bookkeeping-last-job", fixture)
    responses_path = fixture / "responses.json"
    recorded = json.loads(responses_path.read_text(encoding="utf-8"))
    recorded["required_checks"] = []
    durations = {"build": 45, "cleanup": 30, "gate": 51}

    def shorten(rows):
        for row in rows:
            seconds = durations[row["name"]]
            day = str(row["completed_at"])[:10]
            row["started_at"] = f"{day}T00:00:00Z"
            row["completed_at"] = f"{day}T00:00:{seconds:02d}Z"
            for step in row.get("steps") or []:
                step["started_at"] = row["started_at"]
                step["completed_at"] = row["completed_at"]

    for rows in recorded["jobs"].values():
        shorten(rows)
    for rows in recorded["checks"].values():
        shorten(rows)
    responses_path.write_text(json.dumps(recorded), encoding="utf-8")

    doc, report, checks = run_fixture(fixture, monkeypatch, tmp_path)
    cp = doc["pr_critical_path"]
    assert cp["critical_path_check"] == "gate"
    assert cp["checks"][0]["name"] == "gate"
    assert cp["checks"][0]["pole_n"] > 0
    assert cp["checks"][0]["pole_n"] == max(
        row["pole_n"] for row in cp["checks"])
    assert "gate" not in cp["bookkeeping_checks"]
    assert "`gate`" in report
    failures = [check for check in checks if not check.skipped and not check.ok]
    assert failures == [], [(check.name, check.detail) for check in failures]


@pytest.mark.parametrize(("mode", "expected"), [
    ("positive", "pytest-startup-collection"),
    ("xdist", "pytest-startup-collection"),
    ("short", None),
    ("tests-dominate", None),
    ("quiet", "pytest-startup-bound"),
    ("build-dominant", "pytest-startup-collection"),
    ("colored", "pytest-startup-collection"),
    ("all-skipped", "pytest-startup-collection"),
])
def test_pytest_startup_leaf_distinguishes_observed_segments(
        monkeypatch, tmp_path, mode, expected):
    fixture = tmp_path / "pytest-startup"
    shutil.copytree(FIXTURE_ROOT / "serial-chain", fixture)
    (fixture / "pytest.ini").write_text(
        "[pytest]\naddopts = -n 2 --dist load -p no:telemetry\n", encoding="utf-8")
    (fixture / "conftest.py").write_text(
        "from server import create_app\napp = create_app()\n", encoding="utf-8")
    responses_path = fixture / "responses.json"
    recorded = json.loads(responses_path.read_text(encoding="utf-8"))
    renders = []
    for jobs in recorded["jobs"].values():
        for job in jobs:
            if job["name"] != "t32":
                continue
            command = "npm run build" if mode == "build-dominant" else "pytest -q" if mode == "quiet" else "pytest"
            job["steps"][0]["name"] = f"Run {command}"
            start = datetime.fromisoformat(job["started_at"].replace("Z", "+00:00"))

            def stamp(seconds):
                return (start + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")

            startup = 20 if mode == "short" else 65
            running = 80 if mode == "tests-dominate" else 12
            banner = "============================= test session starts =============================="
            collection = "2 workers [14 items]" if mode == "xdist" else "collected 14 items"
            wall = startup + running
            # Real pytest output: a session of 60s or more ends with `(H:MM:SS)`.
            shown = f"{wall:.2f}s" + (f" ({timedelta(seconds=int(wall))})" if wall >= 60 else "")
            outcome = "14 skipped" if mode == "all-skipped" else "14 passed"
            summary = f"============================= {outcome} in {shown} =============================="
            rows = [(0, f"##[group]Run {command}"), (0, command), (0, "##[endgroup]")]
            if mode != "quiet":
                rows.extend([(1, banner), (1 + startup, collection)])
            rows.append((1 + startup + running, summary))
            if mode == "positive":
                rows.extend([(100, banner), (180, collection), (190, summary)])
            if mode == "colored":
                # `pytest --color=yes`: bold banner and collection, green summary.
                rows = [(seconds, f"\x1b[1m{line}\x1b[0m" if line in {banner, collection}
                         else f"\x1b[32m{line}\x1b[0m" if line == summary else line)
                        for seconds, line in rows]
            recorded["logs"][str(job["id"])] = "\n".join(
                f"{stamp(seconds)} {line}" for seconds, line in rows)
            renders.append({seconds: f"{stamp(seconds)} {line}" for seconds, line in rows})
    responses_path.write_text(json.dumps(recorded), encoding="utf-8")
    run_root = tmp_path / "run"
    run_root.mkdir()

    doc, report, checks = run_fixture(fixture, monkeypatch, run_root)
    startup_leaves = [
        entry["leaf_fix_key"] for entry in (doc.get("data_bundle") or {}).get("logs", [])
        if str(entry.get("leaf_fix_key") or "").startswith("pytest-startup-")
    ]
    assert startup_leaves == ([expected] if expected else []), mode
    if mode == "quiet":
        assert "OPT78 withheld" in report
        assert "collection boundary" in report
    elif expected:
        assert ("80.0s" if mode == "positive" else "65.0s") in report
        if mode == "colored":
            assert "[1m" not in report and "[32m" not in report and "[0m" not in report
        if mode == "build-dominant":
            assert "secondary observation" in report.lower()
        else:
            assert "no:telemetry" in report
            assert "conftest.py" in report
            # pytest imports the root conftest.py while configuring, before the session
            # banner, so its cost is outside the measured startup segment.
            assert "runs before the session banner" in report
        assert "14 items" in report
        findings_path = run_root / fixture.name / "findings.json"
        tampered = report.replace("14 items", "141 items")
        assert not vr.check_detector_leaf_agrees_with_dominant_category(tampered, findings_path).ok
        if mode == "positive":
            # Quoting the shorter session, with arithmetic that agrees with its own
            # boundaries, must still fail: the verifier rebuilds the sessions from the
            # captured log and requires the longest one.
            shorter = report
            rendered = next(r for r in renders if r[100] in report)
            for longer_at, shorter_at in ((100, 1), (180, 66), (190, 78)):
                assert rendered[longer_at] in shorter
                shorter = shorter.replace(rendered[longer_at], rendered[shorter_at])
            shorter = shorter.replace(
                "observed at 80.0s, followed by 10.0s of tests",
                "observed at 65.0s, followed by 12.0s of tests")
            assert not vr.check_detector_leaf_agrees_with_dominant_category(
                shorter, findings_path).ok
    assert [check for check in checks if not check.skipped and not check.ok] == []


def test_pytest_startup_verifier_enforces_the_thirty_second_floor(tmp_path):
    body = "\n".join([
        "- pytest startup and collection observed at 25.0s, followed by 10.0s of tests.",
        "    2026-01-28T00:17:00Z ============================= test session starts ==============================",
        "    2026-01-28T00:17:25Z collected 14 items",
        "    2026-01-28T00:17:35Z ============================= 14 passed in 35.00s ==============================",
    ])
    problem = vr._pytest_startup_evidence_error(body, "ci.yml", "t32", tmp_path / "absent.json")
    assert "30s" in problem
    assert vr._pytest_startup_evidence_error(
        body.replace("25.0s", "45.0s").replace("00:17:25Z", "00:17:45Z")
            .replace("00:17:35Z", "00:17:55Z"),
        "ci.yml", "t32", tmp_path / "absent.json") == ""


def test_a_budget_reduced_job_read_cap_verifies_without_a_run_py_estimate(
        monkeypatch, tmp_path):
    """collect_runs.py alone stamps the reduced cap's disclosure facts (no
    run.py estimate). The verifier accepts them when the report discloses the
    reduction, and still rejects the same facts without the disclosure."""
    fixture = _busy_pr_sample_fixture(tmp_path)
    run_root = tmp_path / "run-budget-reduced-cap"
    run_root.mkdir()
    _, report, _ = run_fixture(fixture, monkeypatch, run_root)
    findings_path = run_root / fixture.name / "findings.json"
    doc = json.loads(findings_path.read_text(encoding="utf-8"))
    cp = doc["pr_critical_path"]
    reduced_cap = cp["sample_job_list_reads"] + 1
    assert reduced_cap < cr._PR_SAMPLE_JOB_LIST_READ_CAP
    cp["sample_job_list_read_cap"] = reduced_cap
    doc["data_sources"]["request_budget"] = {
        "rest_request_budget": 900, "max_runs": 20,
        "pr_job_list_read_cap": reduced_cap, "reduced": True}
    findings_path.write_text(json.dumps(doc), encoding="utf-8")
    reads = cp["sample_job_list_reads"]
    old_cap = f"{reads} of at most {cr._PR_SAMPLE_JOB_LIST_READ_CAP}"
    assert old_cap in report
    report = report.replace(old_cap, f"{reads} of at most {reduced_cap}")
    disclosed = report + "\n> - **REST quota reduced the sample:** disclosed.\n"
    accepted = vr.check_pr_sample_stop_reason(disclosed, findings_path)
    assert accepted.ok, accepted.detail
    rejected = vr.check_pr_sample_stop_reason(report, findings_path)
    assert not rejected.ok
    assert "reduced sample lacks a valid, disclosed REST budget" in rejected.detail
@pytest.mark.parametrize(("mode", "duration", "fires"), [
    ("dedicated", 80, True), ("package", 80, True),
    ("inline", 80, True), ("workers", 130, True),
    ("snapshot", 80, True), ("runtime-sql", 80, True),
    ("named", 80, True), ("named-inline", 80, True), ("other-job-template", 80, True),
    ("dedicated", 18, False), ("inline", 45, False),
    ("existing-db", 80, False), ("migration-job", 80, False),
    ("keepdb", 80, False), ("opaque-fast", 10, False), ("opaque-quiet", 80, False),
    ("two-suites", 80, False), ("two-suites-long", 80, True), ("package-hooks", 80, False),
    ("other-package-hooks", 80, True),
    ("untimed", 130, False), ("opaque", 80, False),
])
def test_test_database_rebuild_is_timed_or_withheld(
        monkeypatch, tmp_path, mode, duration, fires):
    fixture = tmp_path / "test-database"
    shutil.copytree(FIXTURE_ROOT / "serial-chain", fixture)
    responses_path = fixture / "responses.json"
    recorded = json.loads(responses_path.read_text(encoding="utf-8"))
    sql_input = mode in {"snapshot", "runtime-sql"}
    dedicated = sql_input or mode in {
        "dedicated", "package", "opaque", "opaque-fast", "named", "existing-db",
        "migration-job", "other-job-template", "opaque-quiet", "package-hooks",
        "other-package-hooks"}
    command = {"dedicated": "python manage.py migrate",
               "other-job-template": "python manage.py migrate",
               "named": "python manage.py migrate",
               "migration-job": "python manage.py migrate",
               "existing-db": "alembic upgrade head",
               "package": "npm run prepare-db",
               "package-hooks": "npm run prepare-db",
               "other-package-hooks": "npm run prepare-db",
               "opaque": "./scripts/prepare-test-db.sh",
               "opaque-fast": "./scripts/prepare-test-db.sh",
               "opaque-quiet": "./scripts/prepare-test-db.sh"}.get(
                   mode, "python manage.py test")
    if sql_input:
        command = "psql -f schema.sql"
        schema = ("CREATE TABLE accounts (id INTEGER);\n" if mode == "snapshot"
                  else "\\i generated.sql\n")
        (fixture / "schema.sql").write_text(schema, encoding="utf-8")
    # GitHub shows a step's `name:` in the timeline; its log group keeps `Run <command>`.
    display = {"named": "Prepare database", "named-inline": "Django tests"}.get(
        mode, f"Run {command}")
    # Django's own runner prints the database setup the inline path reads.
    after = "echo migrations-ok" if mode == "migration-job" else "python manage.py test"
    if mode == "other-package-hooks":
        # Another package's hooks: npm runs only the root package.json here.
        web = fixture / "packages" / "web"
        web.mkdir(parents=True)
        (web / "package.json").write_text(json.dumps({"scripts": {
            "prepare-db": "node scripts/seed.js",
            "postprepare-db": "node scripts/build-assets.js"}}), encoding="utf-8")
    if mode in {"package", "package-hooks", "other-package-hooks"}:
        scripts = {"prepare-db": "alembic upgrade head"}
        if mode == "package-hooks":
            # npm runs the post hook inside the same step, outside the schema build.
            scripts["postprepare-db"] = "node scripts/build-assets.js"
        (fixture / "package.json").write_text(json.dumps({"scripts": scripts}),
                                              encoding="utf-8")
    workflow_path = fixture / "workflows" / "ci.yml"
    named = f"      - name: {display}\n        run: {command}\n" if mode.startswith(
        "named") else f"      - run: {command}\n"
    # A job-scoped database service is created empty for every job.
    services = ("    services:\n      postgres:\n        image: postgres:16\n"
                if dedicated and mode != "existing-db" else "")
    later = f"      - run: {after}\n" if dedicated else ""
    if mode == "other-job-template":
        # Another job runs the same command under a templated name. The join is
        # scoped to the captured job, so it must not make this step ambiguous.
        later += ("  other:\n    runs-on: ubuntu-latest\n    strategy:\n      matrix:\n"
                  "        node: [18, 20]\n    steps:\n"
                  f"      - name: Tests ${{{{ matrix.node }}}}\n        run: {command}\n")
    workflow_path.write_text(workflow_path.read_text(encoding="utf-8").replace(
        "    steps:\n      - run: make test-32\n", services + "    steps:\n" + named + later),
        encoding="utf-8")
    for jobs in recorded["jobs"].values():
        for job in jobs:
            if job["name"] != "t32":
                continue
            start = datetime.fromisoformat(job["started_at"].replace("Z", "+00:00"))

            def stamp(seconds):
                return (start + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")

            if duration == 18:
                job["completed_at"] = stamp(100)
            name = f"Run {command}"
            if dedicated:
                job["steps"] = [{
                    "name": display, "started_at": stamp(0), "completed_at": stamp(duration),
                }, {"name": f"Run {after}", "started_at": stamp(duration),
                    "completed_at": job["completed_at"]}]
                result = ("CREATE TABLE" if sql_input else
                          "INFO  [alembic.runtime.migration] Running upgrade  -> 0001, init"
                          if mode == "existing-db" else "  Applying app.0001_initial... OK")
                lines = [f"{stamp(0)} ##[group]{name}", f"{stamp(0)} {command}",
                         f"{stamp(0)} ##[endgroup]", f"{stamp(duration)} {result}",
                         f"{stamp(duration + 1)} ##[group]Run {after}"]
                if mode == "opaque-quiet":
                    del lines[3]  # the script prints nothing; the next step closes it
            else:
                job["steps"][0]["name"] = display
                lines = [f"{stamp(0)} ##[group]{name}", f"{stamp(0)} {command}",
                         f"{stamp(0)} ##[endgroup]"]

                def line(seconds, content):
                    return (f"{stamp(seconds)} {content}" if mode != "untimed" else content)

                created = ("Using existing test database for alias 'default' ('test_app_gw0')..."
                           if mode == "keepdb" else
                           "Creating test database for alias 'default' ('test_app_gw0')...")
                lines += [
                    line(10, created),
                    line(10 + duration // 2, "  Applying app.0001_initial... OK"),
                ]
                if mode == "workers":
                    lines.append(line(11 + duration // 2,
                                      "Creating test database for alias 'default' ('test_app_gw1')..."))
                if mode.startswith("two-suites"):
                    # Two Django suites in one step: the first suite's tests run
                    # between the two builds and are not schema setup.
                    build = duration // 2 if mode == "two-suites-long" else 5
                    lines[-2:] = [
                        line(10, "Creating test database for alias 'default'..."),
                        line(10 + build, "  Applying app.0001_initial... OK"),
                        line(100, "Ran 40 tests in 50.000s"),
                        line(100, "Destroying test database for alias 'default'..."),
                        line(101, "Creating test database for alias 'default'..."),
                    ]
                    lines.append(line(101 + build, "  Applying app.0002_account... OK"))
                else:
                    lines.append(line(10 + duration, "  Applying app.0002_account... OK"))
            recorded["logs"][str(job["id"])] = "\n".join(lines)
    responses_path.write_text(json.dumps(recorded), encoding="utf-8")
    run_root = tmp_path / "run"
    run_root.mkdir()

    doc, report, checks = run_fixture(fixture, monkeypatch, run_root)
    hits = [row for row in doc["findings"] if row.get("pattern") == "OPT116"]
    assert bool(hits) is fires, "expected a measured test schema build"
    if fires:
        fact = hits[0]["test_schema_build"]
        assert fact["seconds"] == duration
        assert fact["step"] == display
        assert fact["migrations"] == (0 if sql_input else 1 if dedicated else 2)
        assert fact["worker_databases"] == (2 if mode == "workers" else 0)
        assert hits[0]["runner_min_saving"] is None
        assert fact["start_line"].strip() in report
        assert fact["end_line"].strip() in report
        assert ("Consider a dump or service image" in report) is (mode == "snapshot")
        assert "Keep a full from-empty migration run" in report
        findings_path = run_root / fixture.name / "findings.json"
        tampered = report.replace(fact["end_line"], "missing completion line", 1)
        assert not vr.check_test_schema_build(tampered, findings_path).ok
        captured = doc["data_bundle"]
        entry = next(entry for entry in captured["logs"] if entry["job_id"] == fact["job_id"])
        captured_log = Path(captured["logs_dir"]) / entry["file"]
        log_text = captured_log.read_text(encoding="utf-8")
        captured_log.write_text(
            log_text.replace(fact["end_line"], "missing completion line", 1), encoding="utf-8")
        assert not vr.check_test_schema_build(report, findings_path).ok
    withheld = any(entry.get("leaf_fix_key") == "test-schema-build-withheld"
                   for entry in doc["data_bundle"]["logs"])
    # A short setup step is quiet: no finding and no withheld leaf.
    assert withheld is (mode in {"untimed", "opaque", "opaque-quiet"})
    if mode in {"untimed", "opaque", "opaque-quiet"}:
        assert f"**Guarded check:** `Run {command}`." in report
        assert "Schema-build estimate withheld because" in report
    assert [check for check in checks if not check.skipped and not check.ok] == []


def test_every_rendered_test_schema_build_quotes_its_boundaries(tmp_path):
    # Nine measured setups: the appendix lists eight locations, but the verifier
    # binds every OPT116 finding's boundaries, so the renderer must quote them all.
    findings = []
    for index in range(9):
        finding = {
            "pattern": "OPT116", "id": f"f{index}", "severity": "HIGH",
            "title": "The Test Database Is Rebuilt From an Empty Schema on Every Run",
            "workflow_file": f"ci{index}.yml", "job": f"test{index}",
            "affected_jobs": [f"test{index}"], "evidence": "setup",
            "fix_strategy": "Keep a full from-empty migration run on the default branch.",
            "runner_min_saving": None, "wall_clock_p50_s": None,
            "modeled_step_saving_ceiling_s": 80.0,
            "test_schema_build": {
                "seconds": 80.0, "migrations": 2, "worker_databases": 0,
                "start_line": f"Creating test database for alias 'default' ('db{index}')...",
                "end_line": f"  Applying app{index}.0002_account... OK", "job_id": index,
            },
        }
        finding["size_note"] = (
            "Measured schema build: 80.0s. 2 migration applications observed. "
            "This is an uncredited saving ceiling.")
        findings.append(finding)
    lines = bp._also_noticed_block(findings, "http://cat")[0]
    report = "\n".join(lines)
    assert "## 🧹 Also noticed" in report
    findings_path = tmp_path / "findings.json"
    findings_path.write_text(json.dumps({"findings": findings}), encoding="utf-8")
    assert "app8.0002_account" in report
    check = vr.check_test_schema_build(report, findings_path)
    assert check.ok, check.detail




@pytest.mark.parametrize(("entry", "hooks_in", "nx_project", "hooked"), [
    ("lerna run prepare-db (packages/api)", None, False, False),
    ("lerna run prepare-db (packages/api)", "packages/api", False, True),
    ("lerna run prepare-db (packages/api)", "", False, False),
    ("turbo run prepare-db (packages/api)", "packages/api", False, True),
    ("nx run api:prepare-db", None, True, False),
    ("nx run api:prepare-db", "packages/api", True, True),
    ("nx run api:prepare-db", None, False, True),
    ("make run prepare-db", None, False, True),
])
def test_test_schema_hooks_follow_the_task_runner_owner(
        tmp_path, entry, hooks_in, nx_project, hooked):
    # A task runner names the package it runs the script in. Only that
    # package's npm hooks run with it; an owner that cannot be proven withholds.
    from detectors import CollectedRuns
    from detectors import opt116_test_schema_build as schema_build

    scripts = {"": {"prepare-db": "echo root"},
               "packages/api": {"prepare-db": "alembic upgrade head"}}
    if hooks_in is not None:
        scripts[hooks_in]["postprepare-db"] = "node scripts/build-assets.js"
    if nx_project:
        (tmp_path / "packages" / "api").mkdir(parents=True)
        (tmp_path / "packages" / "api" / "project.json").write_text(json.dumps({
            "name": "api", "root": "packages/api", "targets": {"prepare-db": {
                "executor": "nx:run-script", "options": {"script": "prepare-db"}}},
        }), encoding="utf-8")
    context = CollectedRuns(
        root=tmp_path, workflows={}, runs={}, jobs={}, volumes={}, poles=(),
        pole_logs=(), package_state={"package_scripts": scripts, "truncated": False})
    assert schema_build._hooked(context, "", [entry]) is hooked


def _schema_dedicated(monkeypatch, tmp_path, leaf):
    from types import SimpleNamespace

    from detectors import CollectedRuns
    from detectors import opt116_test_schema_build as schema_build

    monkeypatch.setattr(cr, "_resolve_run_leaves",
                        lambda *args, **kwargs: SimpleNamespace(unresolved=[], leaves=[leaf]))
    spec = {"services": {"postgres": {"image": "postgres:16"}},
            "steps": [{"run": "npx nx run-many -t prepare-db"},
                      {"run": "python manage.py test"}]}
    context = CollectedRuns(
        root=tmp_path, workflows={}, runs={}, jobs={}, volumes={}, poles=(),
        pole_logs=(), package_state={"package_scripts": {}, "truncated": False})
    rows = [("2026-01-28T00:15:20Z ##[group]Run npx nx run-many -t prepare-db",
             "##[group]Run npx nx run-many -t prepare-db", None),
            ("2026-01-28T00:16:40Z CREATE TABLE", "CREATE TABLE", None)]
    return schema_build._dedicated(context, {"jobs": {"t": spec}}, spec, 0, rows, 80.0)


def test_test_schema_task_runner_must_prove_the_command_it_ran(monkeypatch, tmp_path):
    # Nx may run a configured target instead of the package script it names.
    leaf = {"tokens": ["psql", "-f", "schema.sql"], "wd": "", "chain": [],
            "task_runner": {"tool": "nx", "selection_unknown": True}}
    assert _schema_dedicated(monkeypatch, tmp_path, leaf) is None


@pytest.mark.parametrize(("literal_in", "expected"), [
    ("packages/api", "packages/api/schema.sql"), ("", ""),
])
def test_test_schema_snapshot_reads_the_sql_where_it_runs(
        monkeypatch, tmp_path, literal_in, expected):
    # The task runner runs psql inside packages/api: that schema.sql is the input,
    # not a same-named file at the step's working directory.
    for directory in ("", "packages/api"):
        (tmp_path / directory).mkdir(parents=True, exist_ok=True)
        (tmp_path / directory / "schema.sql").write_text(
            "CREATE TABLE accounts (id INTEGER);\n" if directory == literal_in
            else "\\i generated.sql\n", encoding="utf-8")
    leaf = {"tokens": ["psql", "-f", "schema.sql"], "wd": "packages/api", "chain": [],
            "task_runner": {"tool": "nx"}}
    fact = _schema_dedicated(monkeypatch, tmp_path, leaf)
    assert fact is not None and fact["snapshot_input"] == expected


def _bun_actions_output(files, *, workers=3, summary=None, record=None, fail=0):
    """`bun test --parallel` output as a GitHub Actions job log shows it.

    Under `GITHUB_ACTIONS=true` Bun wraps each file's results in
    `::group::<file>:` / `::endgroup::`, which the downloaded log renders as
    `##[group]<file>:` / `##[endgroup]` (shape captured from Bun 1.4.4 with
    `GITHUB_ACTIONS=true bun test --parallel=2 --timings=t.json --update-timings`)."""
    lines = [f"bun test v1.4.5 (cafefeed) {workers}x PARALLEL", ""]
    for name in files:
        lines += [f"##[group]{name}:", "(pass) case [1.00ms]", "", "##[endgroup]", ""]
    lines += [f" {len(files) - fail} pass", f" {fail} fail",
              f" {len(files)} expect() calls",
              summary or f"Ran {len(files)} tests across {len(files)} files. [510.00s]"]
    if record is not None:
        lines += json.dumps({"version": 1, "files": record}, indent=2).splitlines()
    return lines


_BUN_TIMED_RUN = ("bun test --parallel=3 --timings=timings.json --update-timings\n"
                  "cat timings.json")


def test_bun_file_timings_read_the_github_actions_group_shape(monkeypatch, tmp_path):
    record = {"src/a.test.ts": 480000, "src/b.test.ts": 180000}
    hits, _doc, checks = _run_opt115_step(
        monkeypatch, tmp_path, name="Bun tests", run=_BUN_TIMED_RUN,
        output=_bun_actions_output(list(record), record=record))
    assert hits, "expected OPT115 from Bun timings in the GitHub Actions group shape"
    assert hits[0]["parallel_test_file"]["file_s"] == 480
    assert hits[0].get("runner_min_saving") is None
    assert [check for check in checks if not check.skipped and not check.ok] == []


@pytest.mark.parametrize(("record", "fires"), [
    ({"src/a.test.ts": 480000, "src/b.test.ts": 180000}, True),
    ({"src/a.test.ts": 480000, "src/old.test.ts": 180000}, False),
    ({"src/a.test.ts": 280000, "src/b.test.ts": 240000}, False),
])
def test_bun_file_timings_use_only_files_in_the_captured_run(
        monkeypatch, tmp_path, record, fires):
    hits, _doc, checks = _run_opt115_step(
        monkeypatch, tmp_path, name="Bun tests",
        run="bun test --parallel=3 --timings=timings.json --update-timings\ncat timings.json",
        output=["bun test v1.4.5 (cafefeed) 3x PARALLEL",
                "src/a.test.ts:", "(pass) slow [1.00ms]",
                "src/b.test.ts:", "(pass) fast [2.00ms]",
                " 2 pass", " 0 fail", "Ran 2 tests across 2 files. [510.00s]",
                *json.dumps({"version": 1, "files": record}, indent=2).splitlines()])
    assert bool(hits) is fires, "expected OPT115 from current Bun whole-file timings"
    if fires:
        assert hits[0]["parallel_test_file"]["file_s"] == 480
        assert hits[0].get("runner_min_saving") is None
        assert hits[0].get("wall_clock_p50_s") is None
    assert [check for check in checks if not check.skipped and not check.ok] == []


@pytest.mark.parametrize(("log_service", "wait_s", "required", "confirmed", "ceiling"), [
    ("db", 10, True, True, 9),
    ("db", 7, True, False, None),
    ("sidecar", 10, True, False, None),
    (None, 10, True, False, None),
    ("db", 10, False, True, None),
])
def test_service_health_interval_is_uncredited_on_the_real_pipeline(
        monkeypatch, tmp_path, log_service, wait_s, required, confirmed, ceiling):
    fixture = tmp_path / "health-interval"
    shutil.copytree(FIXTURE_ROOT / "serial-chain", fixture)
    workflow = fixture / "workflows" / "ci.yml"
    workflow.write_text(workflow.read_text().replace(
        "    steps:\n      - run: make test-32",
        "    services:\n"
        "      db:\n"
        "        image: postgres:16\n"
        "        options: --health-cmd pg_isready --health-interval 10s\n"
        "    steps:\n"
        "      - run: make test-32"))
    responses = fixture / "responses.json"
    recorded = json.loads(responses.read_text())
    if not required:
        recorded["required_checks"] = []
    for jobs in recorded["jobs"].values():
        for job in jobs:
            if job["name"] != "t32":
                continue
            started = datetime.fromisoformat(job["started_at"])

            def stamp(offset):
                return (started + timedelta(seconds=offset)).isoformat().replace("+00:00", "Z")

            job["steps"][0].update(number=2, started_at=stamp(wait_s + 2))
            job["steps"].insert(0, {
                "name": "Initialize containers", "number": 1, "status": "completed",
                "conclusion": "success", "started_at": stamp(0), "completed_at": stamp(wait_s + 2),
            })
            logs = recorded["logs"]
            job_id = str(job["id"])
            if log_service:
                logs[job_id] = "\n".join([
                    f"{stamp(1)} ##[group]Waiting for all services to be ready",
                    f"{stamp(1)} {log_service} service is starting, waiting 2 seconds before checking again.",
                    f"{stamp(wait_s + 1)} {log_service} service is healthy.",
                    f"{stamp(wait_s + 1)} ##[endgroup]",
                    logs[job_id],
                ])
    responses.write_text(json.dumps(recorded))
    out = tmp_path / "run"
    out.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, out)
    hits = [f for f in doc["findings"] if f["pattern"] == "OPT17"]
    assert len(hits) == 1, "expected an uncredited OPT17 health interval observation"
    [finding] = hits
    fact = finding["opt17_health_interval"]
    assert (fact.get("observed_wait_s") is not None) is confirmed
    assert fact.get("example_ceiling_s") == ceiling
    assert finding["wall_clock_p50_s"] is None
    assert finding["runner_min_saving"] is None
    assert finding.get("sizing_basis") not in {"measured", "modeled"}
    assert "shorter health interval was not benchmarked" in report
    assert [check for check in checks if not check.skipped and not check.ok] == []
    if ceiling is not None:
        findings_path = out / fixture.name / "findings.json"
        mutated = json.loads(findings_path.read_text())
        bad = next(f for f in mutated["findings"] if f.get("opt17_health_interval"))
        bad["wall_clock_p50_s"] = ceiling
        findings_path.write_text(json.dumps(mutated))
        check = vr.check_pole_not_reframed_as_hygiene(report, findings_path)
        assert not check.ok and "credits an unbenchmarked health interval" in check.detail
        findings_path.write_text(json.dumps(doc))


@pytest.mark.parametrize(("healthy_at", "expected"), [
    # The Jobs API reports step times in whole seconds; the log keeps fractions.
    ("12:00:10.4000000", 9.1),
    ("12:00:09.9000000", 8.6),
    # Past the step's last whole second the wait belongs to something else.
    ("12:00:11.2000000", None),
])
def test_opt17_readiness_wait_reads_the_final_second_of_the_step(healthy_at, expected):
    log = "\n".join([
        "2026-01-01T12:00:01.2000000Z ##[group]Waiting for all services to be ready",
        "2026-01-01T12:00:01.3000000Z db service is starting, "
        "waiting 2 seconds before checking again.",
        f"2026-01-01T{healthy_at}Z db service is healthy.",
        f"2026-01-01T{healthy_at}Z ##[endgroup]",
    ])
    start = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    finish = datetime(2026, 1, 1, 12, 0, 10, tzinfo=timezone.utc)
    observed = cr._opt17_readiness_wait(log, "db", start, finish)
    assert observed == (pytest.approx(expected) if expected is not None else None), (
        "a wait that ends inside the step's final whole second went unconfirmed")


def _opt17_wait_log(lines):
    return "\n".join(f"2026-01-01T{when}Z {text}" for when, text in lines)


def test_opt17_readiness_wait_starts_at_the_first_pending_line_inside_the_step():
    start = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    finish = datetime(2026, 1, 1, 12, 0, 20, tzinfo=timezone.utc)
    pending = "db service is starting, waiting 2 seconds before checking again."
    log = _opt17_wait_log([
        ("12:00:01.0000000", "##[group]Waiting for all services to be ready"),
        ("12:00:01.0000000", pending),
        ("12:00:04.0000000", pending),
        ("12:00:11.0000000", "db service is healthy."),
        ("12:00:11.0000000", "##[endgroup]"),
    ])
    assert cr._opt17_readiness_wait(log, "db", start, finish) == pytest.approx(10.0)
    # The same group opened before the step began belongs to an earlier span.
    later = start + timedelta(seconds=2)
    assert cr._opt17_readiness_wait(log, "db", later, finish) is None


def _required_ladder_fixture(tmp_path, *, sibling_start: int = 0,
                             sibling_ends: tuple[int, ...] = (100,),
                             gate_needs_next: bool = False, required_delay: int = 0):
    """Eight PRs: required `gate` (104s, with a 30s sleep) and required `next`,
    plus a non-required `optional-tail` that always ends last at 180s."""
    fixture = _bimodal_gate_fixture(tmp_path, durations=[104] * 8)
    workflow = fixture / "workflows" / "ci.yml"
    text = workflow.read_text().replace(
        "      - run: npm test",
        "      - run: docker compose up -d db\n      - run: sleep 30\n      - run: npm test")
    if gate_needs_next:
        text = text.replace("  gate:\n", "  gate:\n    needs: next\n")
    workflow.write_text(text + """  optional-tail:
    runs-on: ubuntu-latest
    steps:
      - run: npm run integration
""")
    sibling_start += required_delay
    sibling_ends = tuple(end + required_delay for end in sibling_ends)
    path = fixture / "responses.json"
    recorded = json.loads(path.read_text())
    for index, run in enumerate(recorded["workflows"][0]["runs"]):
        run["run_attempt"] = 1
        started = datetime.fromisoformat(run["created_at"])
        sibling_begin = (started + timedelta(seconds=sibling_start)).isoformat()
        sibling_end = (started + timedelta(
            seconds=sibling_ends[index % len(sibling_ends)])).isoformat()
        optional_end = (started + timedelta(seconds=180)).isoformat()
        run["updated_at"] = optional_end
        gate, sibling = recorded["jobs"][str(run["id"])]
        if required_delay:
            # The required jobs start after the optional one; the ladder measures
            # from the first required start.
            gate_begin = (started + timedelta(seconds=required_delay)).isoformat()
            gate_end = (started + timedelta(seconds=104 + required_delay)).isoformat()
            gate["started_at"] = gate["steps"][0]["started_at"] = gate_begin
            gate["completed_at"] = gate["steps"][0]["completed_at"] = gate_end
            recorded["checks"][run["head_sha"]][0].update(
                started_at=gate_begin, completed_at=gate_end)
        sibling["started_at"] = sibling["steps"][0]["started_at"] = sibling_begin
        sibling["completed_at"] = sibling_end
        sibling["steps"][0]["completed_at"] = sibling_end
        records = recorded["checks"][run["head_sha"]]
        records[1]["started_at"] = sibling_begin
        records[1]["completed_at"] = sibling_end
        records.append(dict(records[1], name="optional-tail", started_at=run["created_at"],
                            completed_at=optional_end))
        recorded["jobs"][str(run["id"])].append(dict(
            sibling, id=9000 + index, name="optional-tail", started_at=run["created_at"],
            completed_at=optional_end,
            steps=[dict(sibling["steps"][0], started_at=run["created_at"],
                        completed_at=optional_end)]))
    path.write_text(json.dumps(recorded))
    return fixture


def _run_required_ladder(monkeypatch, tmp_path, **kwargs):
    fixture = _required_ladder_fixture(tmp_path, **kwargs)
    out = tmp_path / "ladder-run"
    out.mkdir()
    doc, report, checks = run_fixture(fixture, monkeypatch, out)
    return doc, report, checks, out / fixture.name / "findings.json"


def test_required_check_ladder_ties_cap_savings_and_exclude_optional_tail(
        monkeypatch, tmp_path):
    doc, report, checks, findings_path = _run_required_ladder(monkeypatch, tmp_path)
    assert "tied poles" in report, "the required checks finish four seconds apart"
    assert doc["pr_critical_path"]["critical_path_check"] == "gate"
    assert [line for line in report.splitlines() if "Non-required checks that end after the required set" in line
            and "optional-tail" in line], "show the slow optional check outside the merge gate"
    assert not any("optional-tail" in line and "Long pole" in line for line in report.splitlines())
    assert "Narrowed to merge-blocking checks" not in report, "named once, in the ladder"
    [finding] = [f for f in doc["findings"] if f["pattern"] == "OPT17"]
    assert finding["required_check_saving"]["cap_s"] == 4
    # OPT17 is sized by its catalog model, so the raw figure is that model's 30s.
    assert finding["required_check_saving"]["raw_step_s"] == 30.0
    assert 0 < finding["wall_clock_p50_s"] <= 4
    assert "Raw step saving" in report and "Realizable merge-wait saving" in report
    assert [check for check in checks if not check.skipped and not check.ok] == []
    mutant = report.replace("Realizable merge-wait saving: 4.0s",
                            "Realizable merge-wait saving: 5.0s")
    assert mutant != report
    rejected = vr.check_required_check_ladder(mutant, findings_path)
    assert not rejected.ok, "accepted a realizable saving above the four-second cap"


def test_required_check_ladder_caps_the_headline_and_pole_ceiling(monkeypatch, tmp_path):
    # `next` starts 4s later and runs 98s, so job durations leave 6s of headroom
    # while the finish times leave only 2s.
    doc, report, checks, findings_path = _run_required_ladder(
        monkeypatch, tmp_path, sibling_start=4, sibling_ends=(102,))
    ladder = doc["pr_critical_path"]["required_check_ladder"]
    assert [row["gap_s"] for row in ladder["checks"]] == [None, 2.0]
    assert "biggest single measured win is **~2s** off the slowest fixable check" in report
    assert ladder["solo_caps"] == {"gate": 2.0, "next": 0.0}
    ceilings = re.findall(r"What a change here can buy \(wall-clock\):\*\* up to \*\*~(\d+)s\*\*",
                          report)
    assert ceilings and all(int(value) <= 2 for value in ceilings), ceilings
    assert [check for check in checks if not check.skipped and not check.ok] == []
    for mutant in (
            report.replace("biggest single measured win is **~2s**",
                           "biggest single measured win is **~6s**"),
            report.replace("What a change here can buy (wall-clock):** up to **~2s**",
                           "What a change here can buy (wall-clock):** up to **~6s**")):
        assert mutant != report
        assert not vr.check_required_check_ladder(mutant, findings_path).ok


def test_required_check_cap_is_recorded_in_the_finding_derivation(monkeypatch, tmp_path):
    doc, _, _, _ = _run_required_ladder(
        monkeypatch, tmp_path, sibling_start=4, sibling_ends=(102,))
    [finding] = [f for f in doc["findings"] if f["pattern"] == "OPT75"
                 and f["affected_jobs"] == ["gate"]]
    assert finding["wall_clock_p50_s"] == 2.0
    last = finding["wall_clock_derivation"][-1]
    assert (last["bound"], last["to_s"]) == ("required-check-ladder", 2.0), last
    assert "`next` finishes 2.0s before `gate`" in finding["size_note"]


def test_required_check_ladder_verifier_compares_the_printed_cells(monkeypatch, tmp_path):
    _, report, _, findings_path = _run_required_ladder(monkeypatch, tmp_path)
    assert vr.check_required_check_ladder(report, findings_path).ok
    for old, new in (
            ("| `gate` | 104.0s |", "| `gate` | 105.0s |"),
            ("| `next` | 100.0s | 4.0s |", "| `next` | 100.0s | 3.0s |"),
            ("| `gate` | 104.0s | - | 100% |", "| `gate` | 104.0s | - | 90% |"),
            ("| `next` |", "| `lint` |"),
            ("on 8 PR(s) that ran every required check", "on 9 PR(s) that ran every required check"),
            ("`next` finishes just 4.0s before", "`next` finishes just 1.0s before"),
            ("`optional-tail` (+76.0s, 8 PRs)", "`optional-tail` (+16.0s, 8 PRs)"),
            ("`optional-tail` (+76.0s, 8 PRs)", "`docs` (+76.0s, 8 PRs)")):
        mutant = report.replace(old, new)
        assert mutant != report, old
        assert not vr.check_required_check_ladder(mutant, findings_path).ok, new


def test_required_check_that_never_finishes_last_gets_no_merge_wait(monkeypatch, tmp_path):
    # `next` starts 4s later and ends at 107s, so `gate` (104s) is never the last
    # required check even though its job runs longer.
    doc, report, checks, _ = _run_required_ladder(
        monkeypatch, tmp_path, sibling_start=4, sibling_ends=(107,))
    assert doc["pr_critical_path"]["required_check_ladder"]["solo_caps"] == {
        "gate": 0.0, "next": 3.0}
    for finding in doc["findings"]:
        if finding.get("affected_jobs") == ["gate"]:
            assert finding["wall_clock_p50_s"] == 0.0, finding["pattern"]
            assert (finding["tier"], finding["realization"]) == (2, "none")
            assert finding["required_check_saving"]["next_check"] == "next"
    assert "Realizable merge-wait saving: 0.0s. `next` sets the 0.0s limit." in report
    gate_sections = [body for _, check, body in vr._pole_header_sections(report)
                     if check == "gate"]
    assert gate_sections and not any(
        "What a change here can buy (wall-clock):** up to" in body for body in gate_sections)
    assert [check for check in checks if not check.skipped and not check.ok] == []


def test_required_check_cap_needs_independent_required_checks(monkeypatch, tmp_path):
    doc, report, checks, _ = _run_required_ladder(monkeypatch, tmp_path, gate_needs_next=True)
    assert "joint_scenario_inputs" not in doc
    assert "solo_caps" not in doc["pr_critical_path"].get("required_check_ladder", {})
    assert not any(f.get("required_check_saving") for f in doc["findings"])
    assert "Saving when changing one required check" not in report
    assert [check for check in checks if not check.skipped and not check.ok] == []



def test_required_check_ladder_verifier_rejects_findings_that_disagree(monkeypatch, tmp_path):
    _, report, _, findings_path = _run_required_ladder(monkeypatch, tmp_path)
    original = json.loads(findings_path.read_text())

    def ladder(data):
        return data["pr_critical_path"]["required_check_ladder"]

    def opt17(data):
        return next(f for f in data["findings"] if f["pattern"] == "OPT17")

    edits = {
        "last-finish count": lambda data: ladder(data)["checks"][0].update(last_n=7),
        "tie flag": lambda data: ladder(data).update(tied=False),
        "late optional": lambda data: ladder(data)["late_optional"][0].update(
            median_after_required_s=70.0),
        "single-check caps": lambda data: ladder(data)["solo_caps"].update(gate=5.0),
        "stamped cap": lambda data: opt17(data)["required_check_saving"].update(cap_s=5.0),
        "next check": lambda data: opt17(data)["required_check_saving"].update(
            next_check="gate"),
        "independence": lambda data: data["joint_scenario_inputs"].update(topology="serial"),
    }
    for label, edit in edits.items():
        data = json.loads(json.dumps(original))
        edit(data)
        mutant = tmp_path / "mutant.json"
        mutant.write_text(json.dumps(data))
        assert not vr.check_required_check_ladder(report, mutant).ok, label
    # A saving above the raw estimate fails even when the report prints the same raw.
    data = json.loads(json.dumps(original))
    opt17(data)["required_check_saving"]["raw_step_s"] = 3.0
    mutant = tmp_path / "mutant.json"
    mutant.write_text(json.dumps(data))
    printed = report.replace("Raw step saving estimate: 30.0s", "Raw step saving estimate: 3.0s")
    assert printed != report
    assert not vr.check_required_check_ladder(printed, mutant).ok


def test_required_check_ladder_measures_from_the_first_required_start(monkeypatch, tmp_path):
    doc, _, _, _ = _run_required_ladder(monkeypatch, tmp_path, required_delay=5)
    checks = doc["pr_critical_path"]["required_check_ladder"]["checks"]
    assert [(row["check"], row["median_finish_s"]) for row in checks] == [
        ("gate", 104.0), ("next", 100.0)]
