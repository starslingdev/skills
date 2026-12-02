"""Bounded GraphQL reads with explicit fallback for unproved coverage."""

from __future__ import annotations

from collections.abc import Callable, Iterable
import re
from typing import Any


# Limit nested child connections as well as root aliases. A missing or
# truncated connection sends only its affected record through the REST path.
BULK_BATCH_SIZE = 4  # report-defaults: internal
MAX_BATCHES_PER_SURFACE = 25  # report-defaults: internal
_MAX_CHECK_SUITE_PAGE = 24  # report-defaults: internal
_MAX_CHECK_RUN_PAGE = 40  # report-defaults: internal


def _object(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _complete_nodes(value: Any) -> list[dict] | None:
    connection = _object(value)
    nodes = connection.get("nodes")
    if (_object(connection.get("pageInfo")).get("hasNextPage") is not False
            or not isinstance(nodes, list) or any(not isinstance(node, dict) for node in nodes)):
        return None
    return nodes


def _repository(client: Any, repo: str, fields: Iterable[str],
                variables: dict[str, tuple[str, Any]] | None = None) -> dict:
    """One repository query. Values travel only as GraphQL variables, so the
    query text depends on nothing but the batch shape."""
    owner, slash, name = repo.partition("/")
    if (not slash or not owner or not name or "/" in name
            or getattr(client, "_bulk_graphql_quota_low", False)):
        return {}
    declared = {"owner": ("String!", owner), "name": ("String!", name), **(variables or {})}
    query = ("query(" + ", ".join(f"${key}: {kind}" for key, (kind, _) in declared.items())
             + ") { repository(owner: $owner, name: $name) { id " + " ".join(fields)
             + " } rateLimit { cost remaining } }")
    response = _object(client.graphql(
        query, {key: value for key, (_, value) in declared.items()}))
    data = _object(response.get("data"))
    rate = _object(data.get("rateLimit"))
    remaining, cost = rate.get("remaining"), rate.get("cost")
    if type(remaining) is int and type(cost) is int and remaining <= max(cost, 1):
        client._bulk_graphql_quota_low = True
    if response.get("errors"):
        return {}
    return _object(data.get("repository"))


def _batches(client: Any, repo: str, keys: Iterable[Any], prefix: str,
             field: Callable[[str], str], kind: str):
    """Yield (key, aliased record, repository id). Each key is the variable
    `$<alias>` of type `kind`; `field(alias)` names it only by that variable."""
    if not getattr(client, "use_bulk_graphql", False):
        return
    keys = list(dict.fromkeys(keys))
    for start in range(0, min(len(keys), BULK_BATCH_SIZE * MAX_BATCHES_PER_SURFACE), BULK_BATCH_SIZE):
        batch = [(f"{prefix}{i}", key) for i, key in enumerate(keys[start:start + BULK_BATCH_SIZE])]
        payload = _repository(client, repo, [field(alias) for alias, _ in batch],
                              {alias: (kind, key) for alias, key in batch})
        if not payload:
            # A rejected query (e.g. missing schema/scopes) is often a run-wide
            # issue. Leave the rest to REST rather than spending more points.
            return
        for alias, key in batch:
            yield key, payload.get(alias), payload.get("id")


def _check_field(alias: str) -> str:
    # Consumers read only check names and times. Every nested connection
    # multiplies the batch's rate-limit cost, so the query stops at check runs.
    return (
        f'{alias}: object(oid: ${alias}) {{ ... on Commit {{ oid '
        f'checkSuites(first: {_MAX_CHECK_SUITE_PAGE}) {{ pageInfo {{ hasNextPage }} nodes {{ '
        'repository { id } '
        f'checkRuns(first: {_MAX_CHECK_RUN_PAGE}, filterBy: {{ checkType: LATEST }}) {{ '
        'pageInfo { hasNextPage } nodes { databaseId name status conclusion startedAt '
        'completedAt detailsUrl } } } } } }'
    )


def _timing(node: dict) -> dict:
    return {
        "name": node["name"], "status": node["status"].lower(),
        "conclusion": node["conclusion"].lower() if isinstance(node.get("conclusion"), str) else None,
        "started_at": node.get("startedAt"), "completed_at": node.get("completedAt"),
    }


def _timed_node(node: dict) -> bool:
    return isinstance(node.get("name"), str) and isinstance(node.get("status"), str)


def _checks_from_commit(sha: str, value: Any, repository_id: Any) -> list[dict] | None:
    commit = _object(value)
    suites = _complete_nodes(commit.get("checkSuites"))
    if commit.get("oid") != sha or suites is None or not isinstance(repository_id, str):
        return None
    rows = []
    for suite in suites:
        suite_repository = _object(suite.get("repository")).get("id")
        if not isinstance(suite_repository, str):
            return None
        if suite_repository != repository_id:
            # A fork's own suites on a shared commit are not this repository's
            # checks; the REST commit check-run list is repository-scoped.
            continue
        checks = _complete_nodes(suite.get("checkRuns"))
        if checks is None or any(not _timed_node(node) for node in checks):
            return None
        for check in checks:
            rows.append({**_timing(check), "id": check.get("databaseId"),
                         "details_url": check.get("detailsUrl")})
    if rows and all(type(row["id"]) is int for row in rows):
        # The REST list is newest-first. Keep check name insertion order
        # stable because existing consumers preserve it in tied times.
        rows.sort(key=lambda row: row["id"], reverse=True)
    return rows


def check_runs(client: Any, repo: str, shas: Iterable[str]) -> dict[str, list[dict]]:
    valid = (sha for sha in shas if isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{7,40}", sha))
    return {sha: rows for sha, data, repository_id in _batches(
                client, repo, valid, "commit", _check_field, "GitObjectID!")
            if (rows := _checks_from_commit(sha, data, repository_id)) is not None}


def _pr_files_field(alias: str) -> str:
    return (f"{alias}: pullRequest(number: ${alias}) {{ number "
            "files(first: 100) { pageInfo { hasNextPage } nodes { path } } }")


def changed_files(client: Any, repo: str, numbers: Iterable[int]) -> dict[int, list[str]]:
    out = {}
    valid = (number for number in numbers if type(number) is int and number > 0)
    for number, data, _ in _batches(client, repo, valid, "files", _pr_files_field, "Int!"):
        pr = _object(data)
        files = _complete_nodes(pr.get("files"))
        if (pr.get("number") == number and files is not None
                and all(isinstance(node.get("path"), str) and node["path"] for node in files)):
            out[number] = [node["path"] for node in files]
    return out


def _timeline_field(alias: str) -> str:
    return (f"{alias}: pullRequest(number: ${alias}) {{ number timelineItems(first: 100) {{ "
            "pageInfo { hasNextPage } nodes { __typename "
            "... on PullRequestCommit { commit { parents(first: 2) { totalCount } } } } } }")


def timelines(client: Any, repo: str, numbers: Iterable[int]) -> dict[int, list[dict]]:
    out = {}
    valid = (number for number in numbers if type(number) is int and number > 0)
    for number, data, _ in _batches(client, repo, valid, "timeline", _timeline_field, "Int!"):
        pr = _object(data)
        events = _complete_nodes(pr.get("timelineItems"))
        if pr.get("number") != number or events is None:
            continue
        rows = []
        for event in events:
            kind = event.get("__typename")
            if kind == "PullRequestCommit":
                parents = _object(_object(event.get("commit")).get("parents")).get("totalCount")
                if type(parents) is not int or parents < 0:
                    break
                # The consumer needs only the multi-parent predicate.
                rows.append({"event": "committed", "parents": [None] * min(parents, 2)})
            elif kind == "HeadRefForcePushedEvent":
                rows.append({"event": "head_ref_force_pushed"})
            elif isinstance(kind, str):
                rows.append({})
            else:
                break
        else:
            out[number] = rows
    return out

def protected_ref(client: Any, repo: str, branch: str) -> dict | None:
    """Expose only a complete applied-rule answer, including classic protection."""
    if not getattr(client, "use_bulk_graphql", False):
        return None
    payload = _repository(client, repo, (
        "viewerCanAdminister",
        "ref(qualifiedName: $ref) { name branchProtectionRule { "
        "requiresStatusChecks requiresStrictStatusChecks requiredStatusCheckContexts } "
        "rules(first: 100) { pageInfo { hasNextPage } nodes { type parameters { "
        "... on RequiredStatusChecksParameters { strictRequiredStatusChecksPolicy "
        "requiredStatusChecks { context } } } } } }",
    ), {"ref": ("String!", "refs/heads/" + branch)})
    node = _object(payload.get("ref"))
    if (payload.get("viewerCanAdminister") is not True or node.get("name") != branch
            or "branchProtectionRule" not in node):
        return None
    rules = _complete_nodes(node.get("rules"))
    classic = node["branchProtectionRule"]
    if rules is None or (classic is not None and not isinstance(classic, dict)):
        return None
    names: set[str] = set()
    strict = None
    if classic is not None:
        required = classic.get("requiresStatusChecks")
        if type(required) is not bool:
            return None
        if required:
            contexts = classic.get("requiredStatusCheckContexts")
            classic_strict = classic.get("requiresStrictStatusChecks")
            if (not isinstance(contexts, list) or any(not isinstance(item, str) for item in contexts)
                    or type(classic_strict) is not bool):
                return None
            names.update(contexts)
            strict = classic_strict
    queue = False
    for rule in rules:
        kind = rule.get("type")
        if not isinstance(kind, str):
            return None
        if kind == "MERGE_QUEUE":
            queue = True
        if kind == "REQUIRED_STATUS_CHECKS":
            params = _object(rule.get("parameters"))
            checks = params.get("requiredStatusChecks")
            policy = params.get("strictRequiredStatusChecksPolicy")
            if (not isinstance(checks, list)
                    or any(not isinstance(_object(check).get("context"), str) for check in checks)
                    or type(policy) is not bool):
                return None
            names.update(check["context"] for check in checks)
            if policy:
                strict = True
    return {"names": frozenset(names), "strict": strict, "merge_queue": queue}
