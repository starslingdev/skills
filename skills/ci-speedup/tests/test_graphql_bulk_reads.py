"""GraphQL records preserve the facts that downstream REST readers use."""
from __future__ import annotations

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

    def graphql(self, query):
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
