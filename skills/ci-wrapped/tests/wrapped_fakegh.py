"""An in-memory GitHub that answers the REST paths ci-wrapped calls.

Runs are generated deterministically per repo. `total_count` is capped at
COUNT_CAP exactly as GitHub caps it under `created=`, so the split logic is
exercised against the real failure mode (a 3,818-run range reading 2,500).
"""
from __future__ import annotations

import random
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, unquote, urlparse

from wrapped_counts import COUNT_CAP
from wrapped_gh import Response

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _dt(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def make_runs(n, seed, *, start=T0, days=340, labels=("ubuntu-latest",), job_seconds=(30, 900),
              schedule_share=0.1, bot_share=0.05, fail_share=0.08, cancel_share=0.04, workflows=("CI",)):
    rng = random.Random(seed)
    runs = []
    for i in range(n):
        created = start + timedelta(seconds=rng.randrange(days * 86400))
        r = rng.random()
        event = "schedule" if r < schedule_share else ("pull_request" if r < 0.6 else "push")
        actor = "dependabot[bot]" if rng.random() < bot_share else "dev"
        c = rng.random()
        concl = "failure" if c < fail_share else ("cancelled" if c < fail_share + cancel_share else "success")
        jobs = [{"name": f"job{k}", "labels": [rng.choice(labels)],
                 "seconds": rng.randint(*job_seconds)} for k in range(rng.randint(1, 3))]
        wi = rng.randrange(len(workflows))
        runs.append({"id": seed * 10_000_000 + i, "created": created, "event": event, "actor": actor,
                     "conclusion": concl, "name": workflows[wi], "workflow_id": seed * 100 + wi + 1, "jobs": jobs})
    runs.sort(key=lambda r: r["created"], reverse=True)
    return runs


def _suites(pr, query):
    """A merged PR's head-commit check suites as GraphQL pages them: `suites` of them (1 by
    default), its finished check runs in the last, the first N the query asks for."""
    n = pr.get("suites", 1)
    first = int((re.search(r"checkSuites\(first:\s*(\d+)", query) or [0, 100])[1])
    nodes = [{"checkRuns": {"nodes": []}} for _ in range(n - 1)]
    nodes.append({"checkRuns": {"nodes": [{"completedAt": _z(t)} for t in pr.get("checks") or []]}})
    return {"pageInfo": {"hasNextPage": n > first}, "nodes": nodes[:first]}


def _z(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeGitHub:
    def __init__(self, account="acme", kind="org", repos=None, bill=None, remaining=5000, plan="team",
                 login="someone", avatar_url=None, history_start=None):
        self.account, self.kind, self.plan, self.login = account, kind, plan, login
        self.avatar_url = avatar_url  # None: the account answers without one
        self.repos = repos or {}  # name -> {"private": bool, "runs": [...], "archived": bool, "pushed_at": str}
        self.bill = bill          # None -> 404; else {month_int: [usageItems]}
        self.remaining = remaining
        self.calls = []
        # GitHub lists no run created before about nine months ago: runs older
        # than this are invisible to every listing and count.
        self.history_start = history_start
        self.graphql_calls = 0
        self.graphql_fail = False  # True: every GraphQL request answers with errors
        self.graphql_refuse = False  # True: every GraphQL request is refused (403), as in some hosted sessions
        self.graphql_page_fail = False  # True: a request for a later page of a suite's check runs errors
        self.graphql_latest_only = False  # True: a suite holds only its latest attempt's check runs
        self.graphql_points = 5000  # points left this hour
        self.graphql_kinds = []  # "search", "suites", "page", "probe" per request

    REFUSED = {"message": "GitHub GraphQL is not available from Claude Code sessions; use the REST API "
                          "(gh api repos/{owner}/{repo}/...). ...",
               "documentation_url": "https://docs.anthropic.com/en/docs/claude-code/github-actions"}

    def _run_numbers(self, name):
        """{run id: its workflow's run number}: each workflow numbers its runs from 1, oldest first."""
        got = self.__dict__.setdefault("_numbers", {}).get(name)
        if got is None:
            got, seen = {}, {}
            for r in sorted(self.repos[name]["runs"], key=lambda r: (r["created"], r["id"])):
                seen[r["workflow_id"]] = seen.get(r["workflow_id"], 0) + 1
                got[r["id"]] = seen[r["workflow_id"]]
            self._numbers[name] = got
        return got

    def _run_by_id(self, run_id):
        for name, r in self.repos.items():
            for run in r.get("runs", []):
                if run["id"] == run_id:
                    return name, run
        return None, None

    def _job_records(self, run, all_attempts=True):
        """A run's jobs as REST would list them (filter=all): earlier attempts' jobs too."""
        st0 = run["created"] + timedelta(seconds=5)
        fmt = lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ")
        jobs = []
        src = (run.get("earlier_jobs", []) if all_attempts else []) + run["jobs"]
        for j in src:
            st = st0
            if j.get("skipped"):
                rec = {"conclusion": "skipped", "status": "completed",
                       "started_at": fmt(st), "completed_at": fmt(st - timedelta(seconds=1))}
            elif j.get("in_progress"):
                rec = {"conclusion": None, "status": "in_progress", "started_at": fmt(st), "completed_at": None}
            elif j.get("backwards"):
                rec = {"conclusion": "success", "status": "completed",
                       "started_at": fmt(st), "completed_at": fmt(st - timedelta(seconds=1))}
            else:
                rec = {"conclusion": "success", "status": "completed", "started_at": fmt(st),
                       "completed_at": fmt(st + timedelta(seconds=j["seconds"]))}
            jobs.append(dict(rec, name=j["name"], labels=j["labels"]))
        return jobs

    def _check_runs(self, run, after=0):
        jobs = self._job_records(run, all_attempts=not self.graphql_latest_only)
        page = jobs[after:after + 100]
        nodes = [{"name": j["name"], "status": (j["status"] or "").upper(),
                  "conclusion": (j["conclusion"] or "").upper() or None,
                  "startedAt": j["started_at"], "completedAt": j["completed_at"]} for j in page]
        more = after + 100 < len(jobs)
        return {"totalCount": len(jobs), "nodes": nodes,
                "pageInfo": {"hasNextPage": more, "endCursor": str(after + 100) if more else None}}

    def _rate(self, cost=1):
        self.graphql_points -= cost
        return {"cost": cost, "remaining": self.graphql_points}

    def graphql(self, query, variables):
        """POST /graphql. Aliased `search(query: $qN, type: ISSUE)` fields answer
        {issueCount} from the REST search over the same query; `nodes(ids: $ids)`
        answers check suites (`CS_<run id>`) with their check runs, 100 a page;
        `node(id: $id)` with `$after` answers a later page; `rateLimit` answers
        the points left."""
        self.graphql_calls += 1
        if self.graphql_refuse:
            self.graphql_kinds.append("refused")
            return Response(status=403, headers={}, body=dict(self.REFUSED))
        if self.graphql_fail:
            self.graphql_kinds.append("failed")
            return Response(status=200, headers={}, body={"errors": [{"message": "Something went wrong"}]})
        if re.search(r"\bnodes\(ids:", query):
            self.graphql_kinds.append("suites")
            out = []
            for nid in variables["ids"]:
                _n, run = self._run_by_id(int(nid[3:])) if str(nid).startswith("CS_") else (None, None)
                out.append(None if run is None else {"id": nid, "checkRuns": self._check_runs(run)})
            return Response(status=200, headers={}, body={"data": {"rateLimit": self._rate(), "nodes": out}})
        if re.search(r"\bnode\(id:", query):
            self.graphql_kinds.append("page")
            if self.graphql_page_fail:
                return Response(status=200, headers={}, body={"data": {"rateLimit": self._rate(), "node": None},
                                                              "errors": [{"message": "Something went wrong"}]})
            _n, run = self._run_by_id(int(variables["id"][3:]))
            return Response(status=200, headers={}, body={"data": {
                "rateLimit": self._rate(), "node": {"id": variables["id"],
                                                    "checkRuns": self._check_runs(run, int(variables["after"]))}}})
        if "search(" not in query:
            self.graphql_kinds.append("probe")
            return Response(status=200, headers={}, body={"data": {"rateLimit": self._rate(0)}})
        self.graphql_kinds.append("prs" if "nodes" in query else "search")  # PR stats pages, or counts
        rate = self._rate()  # every request costs points; the answer shows them only when asked
        rate = rate if "rateLimit" in query else None
        data, errors = {}, []
        for alias, var in re.findall(r"(\w+):\s*search\(query:\s*\$(\w+)", query):
            res = self._search(variables[var], items="nodes" in query)
            # like GitHub: a search over a repo the login cannot see answers 0, no error
            data[alias] = {"issueCount": res.body["total_count"] if res.status == 200 else 0}
            if "nodes" in query:  # merged PRs' times and sizes, newest merged first, 100 at most
                hits = sorted(res.body.get("items") or [], key=lambda x: x[1]["merged"], reverse=True)[:100]
                data[alias]["nodes"] = [
                    {"number": i + 1, "createdAt": pr.get("created", pr["merged"]).strftime("%Y-%m-%dT%H:%M:%SZ"),
                     "mergedAt": pr["merged"].strftime("%Y-%m-%dT%H:%M:%SZ"), "additions": pr.get("additions", 10),
                     "deletions": pr.get("deletions", 2), "repository": {"nameWithOwner": full},
                     # the last approval and the head commit's finished check runs, when the PR has them
                     "reviews": {"nodes": [{"submittedAt": _z(t)} for t in
                                           (pr.get("approvals") or ([pr["approved"]] if pr.get("approved") else []))
                                           [-int((re.search(r"reviews\([^)]*last:\s*(\d+)", query) or [0, 100])[1]):]]},
                     "commits": {"nodes": [{"commit": {"checkSuites": _suites(pr, query)}}]}}
                    for i, (full, pr) in enumerate(hits)]
        for alias, ov, nv in re.findall(r"(\w+):\s*repository\(owner:\s*\$(\w+),\s*name:\s*\$(\w+)\)", query):
            ok = variables[ov] == self.account and variables[nv] in self.repos
            data[alias] = {"id": "R_" + variables[nv]} if ok else None
            if not ok:
                errors.append({"type": "NOT_FOUND", "path": [alias]})
        for alias, kind, lv in re.findall(r"(\w+):\s*(organization|user)\(login:\s*\$(\w+)\)", query):
            ok = variables[lv] == self.account
            data[alias] = {"id": "O_" + variables[lv]} if ok else None
            if not ok:
                errors.append({"type": "NOT_FOUND", "path": [alias]})
        if rate is not None:
            data["rateLimit"] = rate
        body = {"data": data}
        if errors:
            body["errors"] = errors
        return Response(status=200, headers={}, body=body)

    def _search(self, q, items=False):
        """is:pr is:merged search over each repo's `prs`: [{"merged", "author", "body"}].
        repo:/org:/user: scope it (several repo: OR together), author:app/x
        qualifiers OR together, -author: excludes, head:prefix/ keeps PRs whose
        branch starts with it, -head: excludes, in:body "phrase" filters."""
        repos = re.findall(r"\brepo:(\S+)", q)
        if not repos and re.search(rf"\b(?:org|user):{self.account}\b", q):
            repos = [f"{self.account}/{n}" for n in self.repos]
        for full in repos:
            if full.split("/", 1)[1] not in self.repos:
                return Response(status=422, headers={}, body={"message": "Validation Failed"})
        m = re.search(r"\bmerged:(\S+)\.\.(\S+)", q)
        lo, hi = (_dt(m.group(1)), _dt(m.group(2))) if m else (None, None)
        m = re.search(r"\bcreated:(\S+)\.\.(\S+)", q)
        clo, chi = (_dt(m.group(1)), _dt(m.group(2))) if m else (None, None)
        merged_only = "is:merged" in q
        yes = set(re.findall(r"(?<![-\w])author:(\S+)", q))
        no = set(re.findall(r"-author:(\S+)", q))
        heads = re.findall(r"(?<![-\w])head:(\S+)", q)
        not_heads = re.findall(r"-head:(\S+)", q)
        phrase = re.search(r'in:body "([^"]+)"', q)
        n, hits = 0, []
        for full in repos:
            for pr in self.repos[full.split("/", 1)[1]].get("prs", []):
                if (merged_only or lo) and pr.get("merged") is None:
                    continue
                if lo and not lo <= pr["merged"] <= hi:
                    continue
                if clo and not clo <= pr.get("created", pr.get("merged")) <= chi:
                    continue
                if yes and pr["author"] not in yes or pr["author"] in no:
                    continue
                branch = pr.get("head", "")
                if heads and not any(branch.startswith(h) for h in heads) or any(branch.startswith(h) for h in not_heads):
                    continue
                if phrase and phrase.group(1) not in pr.get("body", ""):
                    continue
                n += 1
                hits.append((full, pr))
        return Response(status=200, headers={}, body={"total_count": n, "incomplete_results": False,
                                                      "items": hits if items else []})

    def __call__(self, path):
        self.calls.append(path)
        u = urlparse(path)
        q = {k: unquote(v[0]) for k, v in parse_qs(u.query).items()}
        p = u.path
        if p == "search/issues":
            return self._search(q.get("q", ""))
        if p == "rate_limit":
            return Response(status=200, headers={}, body={"resources": {"core": {"remaining": self.remaining}}})
        if p == f"orgs/{self.account}":
            if self.kind != "org":
                return Response(status=404, headers={}, body={"message": "Not Found"})
            return Response(status=200, headers={}, body={"login": self.account, "plan": {"name": self.plan},
                                                          "avatar_url": self.avatar_url})
        if p == f"users/{self.account}":
            return Response(status=200, headers={}, body={"login": self.account})
        if p == "user":
            return Response(status=200, headers={}, body={"login": self.login})
        if p.endswith("/repos") or p == "user/repos":
            page = int(q.get("page", 1))
            items = [{"name": n, "full_name": f"{self.account}/{n}", "private": r.get("private", True),
                      "archived": r.get("archived", False), "pushed_at": r.get("pushed_at", "2026-12-01T00:00:00Z"),
                      "default_branch": "main"} for n, r in self.repos.items()]
            items.sort(key=lambda x: x["pushed_at"], reverse=True)
            return Response(status=200, headers={}, body=items[(page - 1) * 100: page * 100])
        m = re.match(rf"repos/{self.account}/([^/]+)$", p, re.I)
        if m and m.group(1).lower() in {n.lower() for n in self.repos}:
            name = next(n for n in self.repos if n.lower() == m.group(1).lower())
            return Response(status=200, headers={}, body={"name": name, "full_name": f"{self.account}/{name}",
                                                          "owner": {"avatar_url": self.avatar_url,
                                                                    "type": "User" if self.kind == "user"
                                                                    else "Organization"},
                                                          "private": self.repos[name].get("private", True),
                                                          "default_branch": "main"})
        if "/settings/billing/usage" in p:
            if self.bill is None:
                return Response(status=404, headers={}, body={"message": "Not Found"})
            return Response(status=200, headers={}, body={"usageItems": self.bill.get(int(q["month"]), [])})
        m = re.match(rf"repos/{self.account}/([^/]+)/actions/runs/(\d+)/jobs$", p)
        if m:
            run = next(r for r in self.repos[m.group(1)]["runs"] if r["id"] == int(m.group(2)))
            jobs = self._job_records(run)
            per, page = int(q.get("per_page", 30)), int(q.get("page", 1))
            return Response(status=200, headers={}, body={"total_count": len(jobs),
                                                          "jobs": jobs[(page - 1) * per: page * per]})
        m = re.match(rf"repos/{self.account}/([^/]+)/actions(?:/workflows/(\d+))?/runs$", p)
        if m:
            runs = self.repos[m.group(1)]["runs"]
            nums = self._run_numbers(m.group(1))
            if m.group(2):
                runs = [r for r in runs if r["workflow_id"] == int(m.group(2))]
            lo, hi = (_dt(x) for x in q["created"].split(".."))
            sel = [r for r in runs if lo <= r["created"] <= hi
                   and (self.history_start is None or r["created"] >= self.history_start)]
            if "status" in q:
                sel = [r for r in sel if r["conclusion"] == q["status"]]
            if "event" in q:
                sel = [r for r in sel if r["event"] == q["event"]]
            if "actor" in q:
                sel = [r for r in sel if r["actor"] == q["actor"]]
            per = int(q.get("per_page", 30))
            page = int(q.get("page", 1))
            if page * per > 1000:  # GitHub serves at most 1,000 results of a filtered listing
                return Response(status=422, headers={}, body={"message": "Only the first 1000 results"})
            body = {"total_count": min(len(sel), COUNT_CAP), "workflow_runs": [
                {"id": r["id"], "name": r["name"], "workflow_id": r["workflow_id"], "event": r["event"],
                 "run_number": nums[r["id"]],
                 "path": r.get("path") or ".github/workflows/wf%d.yml" % r["workflow_id"],
                 "status": r.get("status", "completed"),
                 "conclusion": r["conclusion"], "run_attempt": r.get("attempt", 1),
                 "check_suite_node_id": "CS_%d" % r["id"],
                 "created_at": r["created"].strftime("%Y-%m-%dT%H:%M:%SZ"),
                 "run_started_at": r["created"].strftime("%Y-%m-%dT%H:%M:%SZ"),
                 "actor": {"login": r["actor"], "type": "Bot" if r["actor"].endswith("[bot]") else "User"},
                 "updated_at": (r["created"] + timedelta(seconds=r.get("wall", 300))).strftime("%Y-%m-%dT%H:%M:%SZ"),
                 "head_sha": r.get("head_sha", "sha%d" % r["id"])} for r in sel[(page - 1) * per: page * per]]}
            return Response(status=200, headers={}, body=body)
        return Response(status=404, headers={}, body={"message": "Not Found"})



def merge_repos(fake):
    """Fold a fake's repos into its first one: ci-wrapped counts one repo at a time,
    so a fixture built with several stands for one repo holding all of their runs."""
    names = list(fake.repos)
    if len(names) > 1:
        first = fake.repos[names[0]]
        for n in names[1:]:
            r = fake.repos.pop(n)
            first["runs"] = list(first.get("runs") or []) + list(r.get("runs") or [])
            if r.get("prs"):
                first["prs"] = list(first.get("prs") or []) + list(r["prs"])
        first["runs"].sort(key=lambda r: r["created"], reverse=True)
        fake.__dict__.pop("_numbers", None)
    return fake


def one_repo(C):
    """The collector's one repo, read as the CLI reads it (`owner/repo`)."""
    fake = merge_repos(C.c.runner)
    return C.named_repo(f"{fake.account}/{list(fake.repos)[0]}")
