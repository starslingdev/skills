"""ci-wrapped: sampled runs' jobs read through GraphQL in batches, REST as the fallback."""
from __future__ import annotations

import math
from datetime import datetime, timezone

import pytest

import wrapped_collect as col
import wrapped_estimate as we
import wrapped_fakegh as F
import wrapped_gh as wg

wg.SEARCH_GAP_S = 0.0
wg.SEARCH_RETRY_S = 0

NOW = datetime(2026, 12, 15, tzinfo=timezone.utc)
WINDOW = col.window_for(2026, False, NOW)


def _run(fake, budget=500, seed=2026, graphql=True):
    c = wg.Client(budget=budget, runner=fake, graphql=fake.graphql if graphql else None, progress=lambda s: None)
    C = col.Collector(c, fake.account, WINDOW, seed=seed)
    return C.run(F.one_repo(C), col.plan_card_share(c.remaining())), c


def _jobs_calls(fake):
    return [u for u in fake.calls if u.endswith("/jobs") or "/jobs?" in u]


def _busy_fake(n=60_000, workflows=10):
    """A mastra-sized repo: 60,000 runs over the year across ten workflows, each
    workflow on its own runner label (its jobs' labels do not vary)."""
    runs = []
    for k in range(workflows):
        label = ("ubuntu-latest", "ubuntu-24.04-arm", "windows-latest")[k % 3]
        runs += F.make_runs(n // workflows, 70 + k, workflows=(f"wf{k}",), labels=(label,),
                            job_seconds=(30, 600 + 300 * k))
    runs.sort(key=lambda r: r["created"], reverse=True)
    return F.FakeGitHub(repos={"core": {"private": True, "runs": runs}})


@pytest.fixture(scope="module")
def busy():
    fake_g, fake_r = _busy_fake(), _busy_fake()
    led_g, c_g = _run(fake_g)
    led_r, c_r = _run(fake_r, graphql=False)
    return fake_g, led_g, c_g, fake_r, led_r, c_r


def test_batched_reads_spend_no_rest_call_per_run_and_one_graphql_request_per_100(busy):
    fake, led, c, _fr, _lr, _cr = busy
    read = led["jobs_read"]
    assert read["path"] == "graphql"
    gql_runs = [s for s in led["samples"] if s["read"] == "graphql"]
    assert len(gql_runs) >= 500
    # REST reads jobs only for the runner labels: one run per workflow, never one per sampled run
    assert len(_jobs_calls(fake)) == read["label_reads"] <= 10
    batches = fake.graphql_kinds.count("suites")
    # a batch per round (the pilot, then the minute-weighted rest), 100 runs each
    assert batches <= math.ceil(len(gql_runs) / 100) + 2, (batches, len(gql_runs))
    assert read["graphql_requests"] == fake.graphql_calls
    assert read["graphql_points"] > 0 and read["graphql_remaining"] == fake.graphql_points


def test_graphql_buys_a_bigger_sample_inside_the_rest_cap(busy):
    fake_g, led_g, c_g, fake_r, led_r, c_r = busy
    assert c_g.spent <= 500 and c_r.spent <= 500
    assert len([u for u in fake_g.calls if u != "rate_limit"]) == c_g.spent  # GraphQL spends no REST call
    assert len(led_g["samples"]) >= 3 * len(led_r["samples"]), (len(led_g["samples"]), len(led_r["samples"]))
    assert led_r["jobs_read"]["path"] == "rest"
    print("\nmastra-sized fake: REST calls %d (rest-only run %d); GraphQL requests %d, points %d; "
          "sampled runs %d (rest-only %d); jobs %d" % (
              c_g.spent, c_r.spent, led_g["jobs_read"]["graphql_requests"], led_g["jobs_read"]["graphql_points"],
              len(led_g["samples"]), len(led_r["samples"]), sum(len(s["jobs"]) for s in led_g["samples"])))


def test_graphql_and_rest_read_the_same_jobs_for_the_same_picks(monkeypatch):
    monkeypatch.setattr(col, "GQL_SAMPLE_TARGET", col.SAMPLE_TARGET)
    monkeypatch.setattr(col, "GQL_SAMPLE_STRETCHES", col.SAMPLE_STRETCHES)
    # the exact workflow counts take picks on the REST path and none on GraphQL's: off here
    monkeypatch.setattr(col, "WORKFLOW_COUNTS", 0)
    fg, fr = _busy_fake(12_000, 4), _busy_fake(12_000, 4)
    led_g, _ = _run(fg, budget=3000)
    led_r, _ = _run(fr, budget=3000, graphql=False)
    strip = lambda s: {k: v for k, v in s.items() if k != "read"}
    assert [strip(s) for s in led_g["samples"]] == [strip(s) for s in led_r["samples"]]
    assert {s["read"] for s in led_g["samples"]} == {"graphql", "rest"}
    eg, er = we.estimate(led_g, 12, replicates=0), we.estimate(led_r, 12, replicates=0)
    assert eg["minutes_all"] == er["minutes_all"]


def test_same_seed_same_answers_reads_the_same_samples():
    a, _ = _run(_busy_fake(12_000, 4), seed=7)
    b, _ = _run(_busy_fake(12_000, 4), seed=7)
    assert a["samples"] == b["samples"]


def _odd_jobs_fake():
    runs = F.make_runs(300, 81, workflows=("CI",))
    for i, r in enumerate(runs):
        r["jobs"] = r["jobs"] + [{"name": "skip-me", "labels": ["ubuntu-latest"], "seconds": 0, "skipped": True},
                                 {"name": "clock-skew", "labels": ["ubuntu-latest"], "seconds": 0, "backwards": True}]
        if i % 10 == 0:
            r["status"] = "in_progress"
            r["jobs"].append({"name": "still-going", "labels": ["ubuntu-latest"], "seconds": 0, "in_progress": True})
    return F.FakeGitHub(repos={"web": {"private": True, "runs": runs}})


def test_skipped_jobs_count_nothing_and_in_progress_runs_are_never_samples():
    fake = _odd_jobs_fake()
    led, _ = _run(fake)
    assert led["jobs_read"]["path"] == "graphql"
    live = {r["id"] for r in fake.repos["web"]["runs"] if r.get("status") == "in_progress"}
    gql = [s for s in led["samples"] if s["read"] == "graphql"]
    assert gql and not any(s["run_id"] in live for s in led["samples"])
    for s in gql:
        names = [j["name"] for j in s["jobs"]]
        assert "skip-me" not in names  # skipped, as the REST read drops it
        skew = [j for j in s["jobs"] if j["name"] == "clock-skew"]
        assert [j["seconds"] for j in skew] == [0.0]  # completed a second before it started: 0s, never negative
        assert all(j["seconds"] >= 0 for j in s["jobs"])


def _wide_fake(n_jobs=150):
    runs = F.make_runs(120, 91, workflows=("Matrix",))
    for r in runs:
        r["jobs"] = [{"name": f"shard-{k}", "labels": ["ubuntu-latest"], "seconds": 60 + k} for k in range(n_jobs)]
    return F.FakeGitHub(repos={"web": {"private": True, "runs": runs}})


def test_a_suite_with_more_than_100_check_runs_is_read_page_by_page():
    fake = _wide_fake()
    led, _ = _run(fake)
    gql = [s for s in led["samples"] if s["read"] == "graphql"]
    assert gql and all(len(s["jobs"]) == 150 for s in led["samples"])
    assert fake.graphql_kinds.count("page") >= len(gql)
    assert len(_jobs_calls(fake)) <= 2 * led["jobs_read"]["label_reads"]  # 150 jobs: two REST pages a label read


def test_a_suite_whose_later_page_fails_is_read_through_rest():
    fake = _wide_fake()
    fake.graphql_page_fail = True
    led, _ = _run(fake)
    assert led["samples"] and all(len(s["jobs"]) == 150 for s in led["samples"])  # never a partial run
    assert all(s["read"] == "rest" for s in led["samples"])
    # a failing later page turns GraphQL off: it is not asked again for every other suite
    assert fake.graphql_kinds.count("page") == 1
    assert led["jobs_read"]["why"]


def _labels_fake():
    """Two workflows whose jobs run 8 hours: one on GitHub-hosted runners, one self-hosted.
    Job names vary from run to run (job0..job2), so some GraphQL-read jobs have a name
    the label read never saw."""
    hosted = F.make_runs(200, 95, workflows=("Hosted",), labels=("ubuntu-latest",), job_seconds=(8 * 3600, 8 * 3600))
    selfh = F.make_runs(200, 96, workflows=("Own",), job_seconds=(8 * 3600, 8 * 3600))
    for r in selfh:
        for j in r["jobs"]:
            j["labels"] = ["self-hosted", "linux"]
    runs = sorted(hosted + selfh, key=lambda r: r["created"], reverse=True)
    return F.FakeGitHub(repos={"web": {"private": True, "runs": runs}})


def test_runner_labels_from_the_rest_read_set_the_six_hour_clamp():
    fake = _labels_fake()
    led, _ = _run(fake)
    gql = [s for s in led["samples"] if s["read"] == "graphql"]
    assert {s["workflow"] for s in gql} == {"Hosted", "Own"}
    for s in gql:
        for j in s["jobs"]:
            if s["workflow"] == "Hosted":
                assert j["labels"] == ["ubuntu-latest"] and j["seconds"] == 6 * 3600
            else:
                assert j["labels"] == ["self-hosted", "linux"] and j["seconds"] == 8 * 3600


def test_a_graphql_error_falls_back_to_rest_with_the_same_result():
    fake = _busy_fake(12_000, 4)
    fake.graphql_fail = True
    led, c = _run(fake)
    ref, cr = _run(_busy_fake(12_000, 4), graphql=False)
    assert led["jobs_read"]["path"] == "rest"
    assert led["samples"] == ref["samples"] and c.spent == cr.spent


def test_a_session_that_refuses_graphql_runs_on_rest_and_asks_graphql_once():
    # the exact refusal a hosted Claude Code session gives `gh api graphql`
    fake = _busy_fake(12_000, 4)
    fake.graphql_refuse = True
    led, c = _run(fake)
    ref, cr = _run(_busy_fake(12_000, 4), graphql=False)
    assert fake.graphql_calls == 1  # PR counts and job reads together
    assert led["jobs_read"]["path"] == "rest" and led["jobs_read"]["why"]
    assert led["samples"] == ref["samples"] and c.spent == cr.spent
    assert led["prs"]["months"] == ref["prs"]["months"]


def test_graphql_reads_stop_when_its_points_run_low():
    fake = _busy_fake(12_000, 4)
    fake.graphql_points = col.GQL_MIN_POINTS - 1
    led, _ = _run(fake)
    assert fake.graphql_kinds.count("suites") == 0
    assert led["jobs_read"]["path"] == "rest"


def test_a_suite_missing_earlier_attempts_turns_graphql_off_for_the_run():
    # a rerun's REST jobs (filter=all) hold every attempt; if GraphQL's suite held only the
    # latest, minutes would read low: the label read doubles as the check
    fake = _busy_fake(12_000, 4)
    for r in fake.repos["core"]["runs"][::5]:
        r["attempt"] = 2
        r["earlier_jobs"] = [dict(j, name=j["name"]) for j in r["jobs"]]
    fake.graphql_latest_only = True
    led, _ = _run(fake)
    assert led["jobs_read"]["path"] == "rest" and "disagree" in led["jobs_read"]["why"]
    assert all(s["read"] == "rest" for s in led["samples"])


def test_gh_graphql_sends_a_list_variable_as_repeated_array_fields(monkeypatch):
    seen = {}

    class P:
        stdout = "HTTP/2.0 200 OK\n\n{\"data\": {}}"
        stderr = ""

    def fake_run(args, **kw):
        seen["args"] = args
        return P()
    monkeypatch.setattr(wg.subprocess, "run", fake_run)
    wg.gh_graphql("query($ids:[ID!]!){ nodes(ids:$ids){ id } }", {"ids": ["A", "B"], "x": "y"})
    a = seen["args"]
    assert [a[i + 1] for i, v in enumerate(a) if v == "-f"][1:] == ["ids[]=A", "ids[]=B", "x=y"]


def test_the_method_list_says_how_the_jobs_were_read(busy):
    import wrapped_render as rend
    _fg, led_g, _cg, _fr, led_r, _cr = busy
    assert "read through GitHub's GraphQL API" in rend._method(led_g)
    assert "one REST call a run" in rend._method(led_r) and "not available" not in rend._method(led_r)
    refused = dict(led_r, jobs_read=dict(led_r["jobs_read"], why="GitHub answered 403"))
    assert "was not available to this run" in rend._method(refused)


def test_a_run_is_never_priced_with_another_workflows_labels():
    # no label read for workflow B (the budget is gone): its GraphQL-read jobs are not
    # samples, rather than take A's labels (or none, which drops the 6-hour hosted limit)
    fake = _labels_fake()
    c = wg.Client(budget=0, runner=fake, graphql=fake.graphql, progress=lambda s: None)
    C = col.Collector(c, fake.account, WINDOW)
    runs = {}
    for r in fake.repos["web"]["runs"]:
        runs.setdefault(r["name"], r)
    listed = lambda r: {"id": r["id"], "check_suite_node_id": "CS_%d" % r["id"], "run_attempt": 1}
    labels = {"id:%d" % runs["Own"]["workflow_id"]: col._label_map(
        [{"name": "job0", "labels": ["self-hosted", "linux"]}])}
    batch = [("id:%d" % runs[w]["workflow_id"], "2026-05", listed(runs[w])) for w in ("Own", "Hosted")]
    out = C._read_batch("acme/web", batch, labels)
    assert out[0][1] == "graphql" and all(j["labels"] == ["self-hosted", "linux"] for j in out[0][0])
    assert out[1][0] is None


@pytest.mark.parametrize("budget", [60, 90, 120, 160])
def test_every_graphql_sample_has_its_own_workflows_label_read(budget):
    # however tight the budget, the listings leave the label reads their calls
    fake = _busy_fake(12_000, 4)
    led, c = _run(fake, budget=budget)
    assert c.spent <= budget
    rest = {(s["repo"], s["workflow_key"]) for s in led["samples"] if s["read"] == "rest"}
    for s in led["samples"]:
        if s["read"] == "graphql":
            assert (s["repo"], s["workflow_key"]) in rest, s["workflow_key"]


def test_pr_count_requests_report_their_points():
    fake = _busy_fake(1_200, 2)
    led, c = _run(fake)
    assert fake.graphql_kinds.count("search") == 2  # the repo's counts, then its owner's every repo
    assert c.gql_points == 5000 - fake.graphql_points  # every request's points, the PR counts' included
    assert led["usage"]["graphql"]["points"] == c.gql_points
