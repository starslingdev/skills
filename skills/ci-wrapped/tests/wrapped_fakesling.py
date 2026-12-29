"""An in-memory `sling` CLI over a FakeGitHub's runs, behaving as the real one
did against a live organization (2026-12-15):

* it counts StarSling-runner work only: a run counts when it had a job on a
  `starsling-*` runner, and only those jobs' minutes are kept;
* `usage --group-by label` returns `starsling-*` labels only;
* `usage --group-by repo` returns each repo's StarSling minutes;
* `top` takes `-n` from 1 to 100 and exits 2 on anything else;
* `top` rows name a repo by its bare name (`"key": "web", "repo": "web"`);
* `top --by workflow` gives `"repo": "(multiple)"` for a workflow name
  several repos share;
* its figures need not agree with each other (`top_minutes_factor`);
* `runs list`, `top` and `usage` take `--org` or `--repo` (never both), and
  `--repo` narrows the rows to that repo;
* replies carry the documented envelope fields (`window`, `local`) beside
  their rows.
"""
from __future__ import annotations

import json
from collections import defaultdict

STARSLING = ("starsling-",)


def _month(dt) -> str:
    return dt.strftime("%Y-%m")


class FakeSling:
    def __init__(self, gh, *, since="2000-01", overrides=None, run_url_repo=None, exit_code=0,
                 since_by_repo=None, drop_fields=(), top_minutes_factor=1.0):
        self.gh = gh
        self.exit_code = exit_code      # 6: partial telemetry, the result still emitted
        self.since = since              # first month the control plane has data for
        self.since_by_repo = since_by_repo or {}  # repo name -> its own first month (added to the app later)
        self.drop_fields = drop_fields  # fields left off every `top --by repo` row
        self.overrides = overrides or {}  # first argv word(s) -> (exit, stdout, stderr)
        self.run_url_repo = run_url_repo  # answer the probe for this repo instead
        self.top_minutes_factor = top_minutes_factor  # `top` minutes against `usage` minutes
        self.calls = []

    def _cells(self):
        """{(repo name, month): {"runs", "jobs", "runner_minutes"}}, {(repo, wf, month): runs},
        {(label, month): minutes}, counting StarSling-runner jobs only."""
        repo_m = defaultdict(lambda: {"runs": 0, "jobs": 0, "runner_minutes": 0.0})
        wf_m, lab_m = defaultdict(int), defaultdict(float)
        for name, r in self.gh.repos.items():
            for run in r.get("runs", []):
                m = _month(run["created"])
                if m < max(self.since, self.since_by_repo.get(name, "")):
                    continue
                jobs = [j for j in run["jobs"] if j["labels"][0].startswith(STARSLING)]
                if not jobs:
                    continue
                cell = repo_m[(name, m)]
                cell["runs"] += 1
                cell["jobs"] += len(jobs)
                cell["runner_minutes"] += sum(j["seconds"] for j in jobs) / 60
                wf_m[(name, run["name"], m)] += 1
                for j in jobs:
                    lab_m[(j["labels"][0], m)] += j["seconds"] / 60
        return repo_m, wf_m, lab_m

    def _label_cells(self):
        """{(repo name, month): {label: StarSling minutes}}, for `usage --group-by label --repo`."""
        out = defaultdict(lambda: defaultdict(float))
        for name, r in self.gh.repos.items():
            for run in r.get("runs", []):
                m = _month(run["created"])
                if m < max(self.since, self.since_by_repo.get(name, "")):
                    continue
                for j in run["jobs"]:
                    if j["labels"][0].startswith(STARSLING):
                        out[(name, m)][j["labels"][0]] += j["seconds"] / 60
        return out

    def __call__(self, argv, timeout):
        self.calls.append(list(argv))
        args = [a for a in argv[1:] if a != "--agent"]
        for key, ans in self.overrides.items():
            if " ".join(args).startswith(key):
                if isinstance(ans, Exception):
                    raise ans
                return ans
        opt = {args[i]: args[i + 1] for i in range(len(args) - 1) if args[i].startswith("-")}
        if "--org" in opt and "--repo" in opt:
            return 2, "", "Use --org or --repo, not both."
        if args[0] == "whoami":
            return 0, json.dumps({"identity": {"userId": "u1", "githubLogin": "someone"},
                                  "credential": {"type": "session", "expiresAt": "2027-01-01T00:00:00.000Z"},
                                  "local": {"org": {"kind": "set", "slug": self.gh.account, "plan": "paid"}}}), ""
        repo_m, wf_m, lab_m = self._cells()
        only = opt["--repo"].split("/", 1)[1] if "--repo" in opt else None  # --repo narrows the rows
        if only is not None:
            repo_m = {k: v for k, v in repo_m.items() if k[0] == only}
            wf_m = {k: v for k, v in wf_m.items() if k[0] == only}
            lab_m = defaultdict(float)
            for (name, m), cell in self._label_cells().items():
                if name == only:
                    for lab, v in cell.items():
                        lab_m[(lab, m)] += v
        if args[:2] == ["runs", "list"]:
            names = sorted({k[0] for k in repo_m})
            pick = only if only in names else (names[0] if names and only is None else None)
            repo = self.run_url_repo or f"{self.gh.account}/{pick}"
            runs = [{"run_id": "1", "run_url": f"https://github.com/{repo}/actions/runs/1",
                     "workflow_path": ".github/workflows/ci.yml", "branch": "main", "trigger": "push",
                     "status": "completed", "conclusion": "success", "created_at": "2026-11-02T10:00:00.000Z",
                     "duration_ms": 60000, "jobs_total": 1, "jobs_failed": 0}] if pick else []
            return 0, json.dumps({"runs": runs, "has_more": False, "next_cursor": None,
                                  "local": {"org": self.gh.account}}), ""
        month = opt.get("--month")
        window = {"from": f"{month}-01T00:00:00.000Z", "to": f"{month}-28T00:00:00.000Z"} if month else {}
        if args[0] == "top":
            n = opt.get("-n", "10")
            if not n.isdigit() or not 1 <= int(n) <= 100:
                return 2, "", "-n must be a whole number between 1 and 100"
            n = int(n)
            if opt.get("--by") == "repo":
                rows = [{"key": name, "repo": name, "cost_usd": 0,
                         **{k: (v * self.top_minutes_factor if k == "runner_minutes" else v)
                            for k, v in cell.items() if k not in self.drop_fields}}
                        for (name, m), cell in repo_m.items() if m == month]
                rows.sort(key=lambda r: -r.get("jobs", 0))
                return self.exit_code, json.dumps({"by": "repo", "metric": "jobs", "window": window,
                                                   "rows": rows[:n]}), ""
            if opt.get("--by") == "workflow":
                by_wf = defaultdict(list)
                for (name, wf, m), k in wf_m.items():
                    if m == month:
                        by_wf[wf].append((name, k))
                rows = [{"key": wf, "repo": v[0][0] if len(v) == 1 else "(multiple)",
                         "runs": sum(k for _n, k in v), "jobs": 1, "runner_minutes": 1.0}
                        for wf, v in by_wf.items()]
                return self.exit_code, json.dumps({"by": "workflow", "rows": rows[:n]}), ""
        if args[0] == "usage" and opt.get("--group-by") == "label":
            rows = [{"key": lab, "runner_minutes": v, "jobs": 1, "cost_usd": 0}
                    for (lab, m), v in lab_m.items() if m == month]
            return self.exit_code, json.dumps({"group_by": "label", "window": window,
                                               "plan": {"status": "paid", "period_source": "install_cycle"},
                                               "rows": rows}), ""
        if args[0] == "usage" and opt.get("--group-by") == "repo":
            rows = [{"key": f"{self.gh.account}/{name}", "runner_minutes": cell["runner_minutes"],
                     "jobs": cell["jobs"], "cost_usd": 0}
                    for (name, m), cell in repo_m.items() if m == month]
            return self.exit_code, json.dumps({"group_by": "repo", "window": window,
                                               "plan": {"status": "paid", "period_source": "install_cycle"},
                                               "rows": rows}), ""
        return 2, "", "unknown command"
