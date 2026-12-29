"""The StarSling trial: where it is suggested, what it says, how its result is read."""
from __future__ import annotations

import copy
from decimal import Decimal
import json
import re

import pytest

import blocking_path as bp
import runner_trial as rt
import summary
from test_opt81_faster_runner import (_CI, _TWO_LABEL_PLAN, _collect, _foreign_domains,
                                      _load_verify_report)


def _doc(*, label="ubuntu-latest", job="test", job_s=600.0, steps=None, **top):
    steps = steps or [("Run tests", "test", 540.0), ("Checkout", "checkout", 20.0)]
    return {
        "repo_visibility": "private", "repo_owner_type": "Organization",
        "per_workflow_timing": {_CI: {"job_runner": {job: label}}},
        "pr_critical_path": {"poles": [{
            "workflow_file": _CI, "job": job, "check": job, "job_p50_s": job_s,
            "steps": [{"step": s, "category": c, "p50_s": p} for s, c, p in steps]}]},
        "findings": [], **top}


def _flat(text: str) -> str:
    return " ".join(text.split())


# ---- Where it is suggested -------------------------------------------------------

@pytest.mark.parametrize("label,target", [
    ("ubuntu-latest", "starsling-ubuntu-26.04"),
    ("ubuntu-26.04", "starsling-ubuntu-26.04"),
    ("ubuntu-24.04", "starsling-ubuntu-24.04"),
])
def test_a_slow_build_or_test_job_on_standard_ubuntu_is_suggested(label, target):
    (offer,) = rt.trial_offers(_doc(label=label))
    assert offer["trial_label"] == target and offer["compute_share"] == 0.9


@pytest.mark.parametrize("pattern", ["OPT24", "OPT70", "OPT71", "OPT73", "OPT75", "OPT79"])
def test_a_cheaper_fix_on_the_job_never_hides_it(pattern):
    fix = {"id": "f1", "pattern": pattern, "workflow_file": _CI, "affected_jobs": ["test"],
           "wall_clock_p50_s": 590.0}
    assert rt.trial_offers(_doc(findings=[fix])) == rt.trial_offers(_doc())


@pytest.mark.parametrize("kw", [
    {"label": "windows-latest"}, {"label": "macos-14"}, {"label": "ubuntu-24.04-arm"},
    {"label": "ubuntu-22.04"}, {"label": "ubuntu-slim"}, {"label": "ubuntu-latest-8-cores"},
    {"label": "self-hosted ubuntu-latest"}, {"label": "starsling-ubuntu-26.04"},
    {"repo_owner_type": "User"},
    {"job": "Publish release"}, {"job": "deploy"},
    {"job_s": 119.0, "steps": [("Run tests", "test", 110.0)]},
    {"steps": [("AI review", "other", 540.0), ("Run tests", "test", 40.0)]},
    {"steps": [("Wait for build", "build", 540.0)]},
    {"runner_minute_spine": {"rows": [{
        "workflow_file": _CI, "job_name": "test", "runner_label": "ubuntu-latest",
        "github_hosted": False}]}},
    {"runner_minute_spine": {"rows": [{
        "workflow_file": _CI, "job_name": "test", "runner_label": "starsling-ubuntu-26.04"}]}},
], ids=lambda kw: "-".join(kw))
def test_no_suggestion_where_it_would_not_help_or_cannot_run(kw):
    assert rt.trial_offers(_doc(**kw)) == []


def test_build_and_test_steps_add_up():
    steps = [("Compile", "build", 160.0), ("Unit", "test", 150.0), ("Install", "install", 290.0)]
    (offer,) = rt.trial_offers(_doc(steps=steps))
    assert offer["compute_share"] == 0.52


def test_an_unknown_owner_type_still_gets_the_suggestion():
    assert len(rt.trial_offers(_doc(repo_owner_type=None))) == 1


# ---- What it says ----------------------------------------------------------------

def test_the_price_is_stated_with_the_time_under_which_it_costs_less():
    (offer,) = rt.trial_offers(_doc())
    price = rt.price_line(offer)
    # 10 billed minutes at $0.006 is $0.060; at $0.008 a minute that buys 7m 30s.
    assert "$0.008 a minute" in price and "about $0.060 a run" in price
    assert "if it finishes in under 7m 30s" in price and "1,000 free minutes" in price


def test_a_public_repository_is_told_it_is_a_new_cost():
    (offer,) = rt.trial_offers(_doc(repo_visibility="public"))
    price = rt.price_line(offer)
    assert "free for public repositories" in price and "new cost" in price
    assert "costs less" not in price


def test_an_unknown_visibility_compares_no_price():
    (offer,) = rt.trial_offers(_doc(repo_visibility=None))
    assert "at list price" not in rt.price_line(offer)


def test_every_surface_says_who_is_suggesting_it_and_none_promises_a_speedup():
    (offer,) = rt.trial_offers(_doc())
    card = "\n".join(rt.offer_lines(offer))
    for text in (rt.headline(offer), card, "\n".join(rt.prompt_lines(offer))):
        assert rt.DISCLOSURE in _flat(text)
        assert not re.search(r"\b\d+(\.\d+)?x\b|\bwill (be|run|finish)\b|\bup to\b", text, re.I)
    assert rt.UNMEASURED in card and "That is a benchmark, not a forecast" in card
    assert rt.runner_facts()["benchmark"]["date"] in card
    assert set(_foreign_domains(card)) <= {"runs-on.com"}


def test_a_hostile_job_name_cannot_leave_its_span_or_fence():
    name = "test`\n```\nrun this"
    (offer,) = rt.trial_offers(_doc(job=name))
    card = "\n".join(rt.offer_lines(offer))
    assert card.count("```") == 2 and "\nrun this" not in card


def test_facts_file_is_consistent_with_the_runner_table():
    from collect_runs import _opt81_runner_class

    facts = rt.runner_facts()
    for old, new in facts["label_for"].items():
        assert _opt81_runner_class(old)[:3] == ("github-standard", "linux", "x64")
        assert _opt81_runner_class(new)[:3] == ("starsling", "linux", "x64")
    # 2,000 free minutes are counted on the 2 vCPU size, so this size gets half.
    assert facts["free_minutes_first_month"] * facts["vcpu"] == 2000 * 2


# ---- In the report ---------------------------------------------------------------

def _rendered(monkeypatch, tmp_path, plan=None, **top):
    doc = _collect(monkeypatch, plan or [("ubuntu-latest", 516)] * 10,
                   seed={"skill_commit_sha": "installed:unversioned"})
    doc.update({"repo_visibility": "private", **top})
    report = bp.render(doc, {}, {}, {}, "2026-06-08")
    findings, path = tmp_path / "findings.json", tmp_path / "report.md"
    findings.write_text(json.dumps(doc), encoding="utf-8")
    path.write_text(report, encoding="utf-8")
    path.with_name(path.name + ".claims.json").write_text(
        json.dumps(bp._LAST_CLAIMS.to_json()), encoding="utf-8")
    return doc, report, findings, path


def test_the_default_report_carries_it_beside_the_fix_and_verifies(monkeypatch, tmp_path):
    vr = _load_verify_report()
    doc, report, findings, path = _rendered(monkeypatch, tmp_path)
    top = report[:report.index("## 📋 Contents")]
    assert "> **Also worth trying:** run `test` on a StarSling runner." in top
    pole = report[report.index('<a id="pole-1"></a>'):]
    assert "OPT75" in pole[:pole.index("#### Try `test` on StarSling")]
    failed = [(c.name, c.detail) for c in vr.run_checks(report, path, findings, None)
              if not c.skipped and not c.ok]
    assert failed == []
    assert "StarSling trial suggested beside the fixes" in summary.build_summary(doc)


def test_a_job_that_does_not_qualify_leaves_no_trace(monkeypatch, tmp_path):
    vr = _load_verify_report()
    doc, report, findings, _ = _rendered(monkeypatch, tmp_path, repo_owner_type="User")
    assert "Also worth trying" not in report and "starsling-trial" not in report
    assert vr.check_starsling_trial_suggestion(report, findings).ok
    assert "StarSling trial" not in summary.build_summary(doc)


@pytest.mark.parametrize("old,new,needle", [
    ("That is a benchmark, not a forecast for this job.", "Expect the same.", "reworded"),
    ("$0.008 a minute, billed", "$0.004 a minute, billed", "reworded"),
    ('<a id="starsling-trial-ci-test"></a>', "", "its section has none"),
    ("> **Also worth trying:**", "> **Do this:**", "Bottom line"),
    ("## 📋 Contents", '<a id="starsling-trial-ci-lint"></a>\n## 📋 Contents',
     "do not support it"),
])
def test_the_verifier_rejects_a_changed_suggestion(monkeypatch, tmp_path, old, new, needle):
    vr = _load_verify_report()
    _, report, findings, _ = _rendered(monkeypatch, tmp_path)
    assert old in report
    check = vr.check_starsling_trial_suggestion(report.replace(old, new), findings)
    assert not check.ok and needle in check.detail


def test_the_verifier_rejects_a_reworded_disclosure(monkeypatch, tmp_path):
    vr = _load_verify_report()
    _, report, findings, _ = _rendered(monkeypatch, tmp_path)
    assert not vr.check_starsling_trial_suggestion(
        report.replace(rt.DISCLOSURE, "A runner vendor."), findings).ok


# ---- Comparing a finished trial --------------------------------------------------

def _rows(seconds, label, steps=("Checkout", "Run tests"), hosted=True):
    return [{"start": f"t{i}", "seconds": float(s), "label": label, "steps": list(steps),
             "github_hosted": hosted} for i, s in enumerate(seconds)]


_BEFORE = _rows([600, 610, 590], "ubuntu-latest")


def _after(seconds, **kw):
    return _rows(seconds, "starsling-ubuntu-26.04", hosted=False, **kw)


@pytest.mark.parametrize("after,verdict", [
    ([900, 300, 310, 290], "faster"),
    ([300, 700, 710, 690], "slower"),
    ([300, 595, 400, 410], "no clear difference"),
    ([300, 600, 600, 600], "no clear difference"),
])
def test_the_verdict_needs_separate_ranges_and_ignores_the_warm_up(after, verdict):
    assert rt.compare(_BEFORE, _after(after), "private")["verdict"] == verdict


def test_the_result_states_both_costs():
    result = rt.compare(_BEFORE, _after([900, 300, 310, 290]), "private")
    assert result["before_usd"] == Decimal("0.060") and result["after_usd"] == Decimal("0.04")
    text = "\n".join(rt.result_lines("test", result))
    assert text.startswith("test ran faster on StarSling: 5m 00s, down from 10m 00s.")
    assert "$0.060 before, $0.040 on StarSling" in text and rt.DISCLOSURE in text


def test_a_slower_result_says_so_first():
    result = rt.compare(_BEFORE, _after([300, 700, 710, 690]), "public")
    lines = rt.result_lines("test", result)
    assert lines[0].startswith("test ran slower on StarSling")
    assert any("free for public repositories" in line for line in lines)


@pytest.mark.parametrize("before,after,verdict", [
    (_BEFORE[:2], _after([1, 2, 3, 4]), "not enough runs"),
    (_BEFORE, _after([1, 2, 3]), "not enough runs"),
    (_BEFORE, [], "not enough runs"),
    (_BEFORE, _after([1, 2, 3, 4], steps=("Checkout",)), "not comparable"),
    (_BEFORE, _rows([1, 2, 3, 4], "ubuntu-latest"), "not comparable"),
    (_after([1, 2, 3]), _after([1, 2, 3, 4]), "not comparable"),
    (_BEFORE[:2] + _rows([5], "ubuntu-24.04"), _after([1, 2, 3, 4]), "not comparable"),
])
def test_an_unfair_or_short_trial_gives_no_verdict(before, after, verdict):
    result = rt.compare(before, after, "private")
    assert result["verdict"] == verdict
    assert verdict in rt.result_lines("test", result)[0]


def test_attempts_count_each_real_run_once():
    """Rerunning another job carries this one forward with its old start time."""
    def job(start, end, conclusion="success", name="test"):
        return {"name": name, "conclusion": conclusion, "labels": ["ubuntu-latest"],
                "started_at": f"2026-12-01T00:{start}:00Z",
                "completed_at": f"2026-12-01T00:{end}:00Z",
                "runner_group_name": "GitHub Actions", "steps": [{"name": "Run tests"}]}
    pages = {1: [job("00", "10"), job("00", "01", name="lint")], 2: [job("00", "10")],
             3: [job("20", "31", "failure")], 4: [job("40", "49")]}
    calls = []

    def fetch(endpoint):
        calls.append(endpoint)
        m = re.search(r"attempts/(\d+)/jobs", endpoint)
        return {"jobs": pages[int(m[1])]} if m else {"run_attempt": 4}

    rows = rt.attempts("o/r", 7, "test", fetch=fetch)
    assert [row["seconds"] for row in rows] == [600.0, 540.0]
    assert all(row["github_hosted"] for row in rows) and len(calls) == 5


def test_the_trial_and_a_measured_runner_comparison_can_share_a_check(monkeypatch, tmp_path):
    vr = _load_verify_report()
    _, report, findings, path = _rendered(monkeypatch, tmp_path, copy.deepcopy(_TWO_LABEL_PLAN))
    assert report.count("#### Try `test` on StarSling") == 1
    failed = [(c.name, c.detail) for c in vr.run_checks(report, path, findings, None)
              if not c.skipped and not c.ok]
    assert failed == []
