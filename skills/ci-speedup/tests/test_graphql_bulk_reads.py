"""GraphQL records preserve the facts that downstream REST readers use."""
from __future__ import annotations

import re

import collect_runs as cr


_REPO = "synthetic/repo"


def _connection(nodes, *, more=False):
    return {"nodes": nodes, "pageInfo": {"hasNextPage": more}}


class BulkClient:
    use_bulk_graphql = True

    def __init__(self, *, denied=False, truncated=False):
        self.rest = []
        self.denied = denied
        self.truncated = truncated

    def graphql(self, query, variables=None):
        assert query.count("{") == query.count("}")
        if "branchProtectionRule" in query:
            if self.denied:
                return {"errors": [{"type": "FORBIDDEN"}], "data": {"repository": {
                    "viewerCanAdminister": True,
                    "ref": {"name": "main", "branchProtectionRule": None},
                }}}
            return {"data": {"repository": {
                "viewerCanAdminister": True,
                "ref": {
                    "name": "main",
                    "branchProtectionRule": {
                        "requiresStatusChecks": True, "requiresStrictStatusChecks": False,
                        "requiredStatusCheckContexts": ["lint"],
                    },
                    "rules": _connection([{
                        "type": "REQUIRED_STATUS_CHECKS",
                        "parameters": {
                            "strictRequiredStatusChecksPolicy": True,
                            "requiredStatusChecks": [{"context": "tests"}],
                        },
                    }, {"type": "MERGE_QUEUE"}]),
                },
            }}}
        if "timelineItems" in query:
            return {"data": {"repository": {
                "timeline0": {"number": 21, "timelineItems": _connection([
                    {"__typename": "PullRequestCommit",
                     "commit": {"parents": {"totalCount": 2}}},
                    {"__typename": "HeadRefForcePushedEvent"},
                ])},
                "timeline1": {"number": 22, "timelineItems": _connection([])},
            }}}
        if "files(first:" in query:
            return {"data": {"repository": {
                "files0": {"number": 21, "files": _connection(
                    [{"path": "docs/guide.md"}], more=self.truncated)},
                "files1": {"number": 22, "files": _connection([{"path": "src/main.py"}])},
            }}}
        raise AssertionError(query)

    def json(self, route, allow_missing=False):
        self.rest.append(route)
        if "/files?" in route:
            return [{"filename": "docs/guide.md"}] if "/21/" in route else [
                {"filename": "src/main.py"}]
        if "/timeline?" in route:
            return ([{"event": "committed", "parents": [{}, {}]},
                     {"event": "head_ref_force_pushed"}] if "/21/" in route else [])
        if "/rulesets?" in route:
            return [{"id": 17}]
        if route.endswith("/rulesets/17"):
            return {"rules": [{"type": "required_status_checks", "parameters": {
                "strict_required_status_checks_policy": True,
                "required_status_checks": [{"context": "tests"}],
            }}, {"type": "merge_queue"}]}
        if route.endswith("/required_status_checks"):
            return {"strict": False, "contexts": ["lint"]}
        raise AssertionError(route)


def test_fetched_pr_files_replace_only_complete_rest_pages():
    runs = {"ci.yml": [{"pull_requests": [{"number": 21}]},
                       {"pull_requests": [{"number": 22}]}]}
    client = BulkClient(truncated=True)
    changed = {}
    cr._cache_guard_changed_files(client, _REPO, [{"workflow_file": "ci.yml"}], runs, changed)
    assert changed == {21: ["docs/guide.md"], 22: ["src/main.py"]}
    assert client.rest == [f"repos/{_REPO}/pulls/21/files?per_page=100"]


def test_timeline_batch_preserves_merge_and_force_push_counts():
    client = BulkClient()
    baseline = BulkClient()
    baseline.use_bulk_graphql = False
    expected = cr._opt98_rebase_churn(baseline, _REPO, [21, 22])
    assert cr._opt98_rebase_churn(client, _REPO, [21, 22]) == expected
    assert expected["updated"] == 1
    assert client.rest == []


def test_effective_branch_query_respects_permissions_and_applied_rules():
    client = BulkClient()
    observed_rules = {}
    observed = cr._fetch_required_checks(client, _REPO, "main", branch_rules=observed_rules)
    assert client.rest == []
    denied = BulkClient(denied=True)
    baseline_rules = {}
    baseline = cr._fetch_required_checks(denied, _REPO, "main", branch_rules=baseline_rules)
    assert denied.rest
    assert observed == baseline
    assert observed.names == frozenset({"lint", "tests"})
    assert observed_rules == baseline_rules == {
        "strict": True, "merge_queue": True, "complete": True,
    }


class RecordingClient:
    """Records each bulk query and its variables; answers nothing."""

    use_bulk_graphql = True

    def __init__(self):
        self.sent = []

    def graphql(self, query, variables=None):
        self.sent.append((query, variables))
        return None


def _requested_connection_nodes(query):
    """GitHub's cost basis: each connection costs the product of its parents' `first`."""
    total, stack, pending, i = 0, [1], None, 0
    while i < len(query):
        char = query[i]
        if char == "(":
            end = query.index(")", i)
            first = re.search(r"\bfirst:\s*(\d+)", query[i:end])
            pending = int(first.group(1)) if first else None
            i = end
        elif char == "{":
            if pending is not None:
                total += stack[-1]
            stack.append(stack[-1] * (pending or 1))
            pending = None
        elif char == "}":
            stack.pop()
        i += 1
    return total


def test_a_full_commit_check_batch_costs_one_rate_limit_point():
    import github_bulk_reads as bulk

    client = RecordingClient()
    bulk.check_runs(client, _REPO, [f"{i:040x}" for i in range(bulk.BULK_BATCH_SIZE)])
    (query, _), = client.sent
    # GitHub divides the requested nodes by 100. Unused nested connections
    # multiply the cost of every batch.
    assert _requested_connection_nodes(query) <= 100


def test_bulk_queries_are_fixed_text_with_every_value_in_variables():
    import github_bulk_reads as bulk

    hostile = 'main") { x } evil: repository(owner: "a'
    sent = {}
    for repo, branch, sha, number in (("one/repo", "main", "a" * 40, 7),
                                      ("two/other", hostile, "b" * 40, 9)):
        client = RecordingClient()
        bulk.check_runs(client, repo, [sha])
        bulk.changed_files(client, repo, [number])
        bulk.timelines(client, repo, [number])
        bulk.protected_ref(client, repo, branch)
        sent[repo] = client.sent
    for (left, _), (right, variables) in zip(sent["one/repo"], sent["two/other"]):
        assert left == right
        for value in ("two", "other", hostile, "b" * 40):
            assert value not in right
        assert variables["owner"] == "two" and variables["name"] == "other"
    assert any(v.get("ref") == "refs/heads/" + hostile for _, v in sent["two/other"])
    assert any(9 in v.values() for _, v in sent["two/other"])


def test_graphql_sends_string_variables_raw_and_integers_typed(monkeypatch):
    import json

    calls = []

    class Response:
        returncode = 0
        stdout = json.dumps({"data": {"repository": None}})

    monkeypatch.setattr(cr.subprocess, "run", lambda argv, **kw: calls.append(argv) or Response())
    client = cr.GhClient()
    client._fixtures_dir = None
    client._record_dir = None
    query = "query($owner: String!, $n: Int!) { viewer { login } }"
    assert client.graphql(query, {"owner": "@/etc/passwd", "n": 5}) == {
        "data": {"repository": None}}
    argv, = calls
    # The transport may append fields to the query; the variables follow it.
    sent = next(i for i, arg in enumerate(argv) if arg.startswith("query=query($owner"))
    assert argv[sent + 1:] == ["-f", "owner=@/etc/passwd", "-F", "n=5"]


def test_check_suites_of_another_repository_are_not_this_commits_checks():
    import github_bulk_reads as bulk

    sha = "c" * 40

    def suite(repository_id, name):
        return {"repository": {"id": repository_id}, "checkRuns": _connection([{
            "databaseId": 1 if name == "fork" else 2, "name": name, "status": "COMPLETED",
            "conclusion": "SUCCESS", "startedAt": "2026-01-01T00:00:00Z",
            "completedAt": "2026-01-01T00:01:00Z", "detailsUrl": None}])}

    class Client(RecordingClient):
        def graphql(self, query, variables=None):
            super().graphql(query, variables)
            return {"data": {"repository": {"id": "R_base", "commit0": {
                "oid": sha, "checkSuites": _connection([suite("R_fork", "fork"),
                                                       suite("R_base", "base")])}}}}

    rows = bulk.check_runs(Client(), _REPO, [sha])
    assert [row["name"] for row in rows[sha]] == ["base"]


def test_graphql_estimate_covers_both_pr_file_consumers_at_their_caps():
    import math

    import collect_runs
    import github_bulk_reads as bulk
    import request_estimate as est

    facts = est.Facts(workflows=10, job_pages=1, repo_runs=None, self_hosted=False,
                      scanner_schedules=0, with_logs=False)
    # 200 distinct sampled PRs: OPT32 can batch 100 and the cache guard the
    # other 100, each up to its own batch cap.
    per_consumer = bulk.MAX_BATCHES_PER_SURFACE
    possible = (est.LIFECYCLE_GRAPHQL_PAGES + 1
                + min(per_consumer, math.ceil(est.PR_SAMPLE_TARGET / bulk.BULK_BATCH_SIZE))
                + 2 * per_consumer
                + math.ceil(collect_runs._OPT98_CHURN_SAMPLE / bulk.BULK_BATCH_SIZE))
    assert est.estimate(facts).graphql_high >= possible
