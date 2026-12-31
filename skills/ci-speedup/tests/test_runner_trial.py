"""The StarSling trial: where it is suggested, what it says, how its result is read."""
from __future__ import annotations

import base64
import copy
from decimal import Decimal
import json
import re
import shlex
import subprocess
import sys

import pytest

import blocking_path as bp
import runner_trial as rt
import summary
from test_opt81_faster_runner import (_CI, _TWO_LABEL_PLAN, _Opt81Client, _collect,
                                      _foreign_domains, _load_verify_report)


def _doc(*, label="ubuntu-latest", job="test", job_s=600.0, steps=None, **top):
    pole = {"required_reachable": top.pop("required_reachable")} if "required_reachable" in top else {}
    steps = steps or [("Run tests", "test", 540.0), ("Checkout", "checkout", 20.0)]
    return {
        "repo_visibility": "private", "repo_owner_type": "Organization",
        "per_workflow_timing": {_CI: {"job_runner": {job: label}}},
        "pr_critical_path": {"poles": [{
            "workflow_file": _CI, "job": job, "check": job, "job_p50_s": job_s,
            "steps": [{"step": s, "category": c, "p50_s": p} for s, c, p in steps], **pole}]},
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
    {"job": "Publish release"}, {"job": "deploy"}, {"required_reachable": False},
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


def test_a_release_workflow_is_left_alone_whatever_its_job_is_called():
    doc = _doc(job="build")
    pole = doc["pr_critical_path"]["poles"][0]
    pole["workflow_file"] = ".github/workflows/release.yml"
    doc["per_workflow_timing"] = {pole["workflow_file"]: {"job_runner": {"build": "ubuntu-latest"}}}
    assert rt.trial_offers(doc) == []


def test_build_and_test_steps_add_up():
    steps = [("Compile", "build", 160.0), ("Unit", "test", 150.0), ("Install", "install", 290.0)]
    (offer,) = rt.trial_offers(_doc(steps=steps))
    assert offer["compute_share"] == 0.52


@pytest.mark.parametrize("owner", [None, "", "Enterprise", "User"])
def test_only_a_confirmed_organization_gets_the_suggestion(owner):
    assert rt.trial_offers(_doc(repo_owner_type=owner)) == []


# ---- What it says ----------------------------------------------------------------

def test_the_price_is_stated_with_the_time_under_which_it_costs_less():
    (offer,) = rt.trial_offers(_doc())
    price = rt.price_line(offer)
    # 10 billed minutes at $0.006 is $0.060; at $0.008 a minute that buys 7m 30s.
    assert "$0.008 a minute" in price and "about $0.060 a run" in price
    assert "if the job finishes in under 7m 30s" in price and "1,000 free minutes" in price


def test_a_public_repository_is_told_it_is_a_new_cost():
    (offer,) = rt.trial_offers(_doc(repo_visibility="public"))
    price = rt.price_line(offer)
    assert "free for public repositories" in price and "new cost" in price
    assert "costs less" not in price


def test_the_card_states_core_counts_and_the_benchmark_machine():
    private = "\n".join(rt.offer_lines(rt.trial_offers(_doc())[0]))
    public = "\n".join(rt.offer_lines(rt.trial_offers(_doc(repo_visibility="public"))[0]))
    assert "more cores: 4 vCPU, up from 2." in private and "4 cores is $0.012" in private
    assert "Both machines have 4 vCPU." in public and "8 cores is $0.022" in public
    assert "While your GitHub plan still has included minutes, StarSling is a new cost." in private
    assert "20m28s on GitHub's paid 4-core larger runner" in private


@pytest.mark.parametrize("visibility,cost", [
    ("public", "GitHub's standard runners are free for public repositories, so this would be "
               "a new cost"),
    ("private", "a new cost while your GitHub plan still has included minutes"),
])
def test_the_menu_and_the_bottom_line_say_when_it_is_a_new_cost(visibility, cost):
    doc = _doc(repo_visibility=visibility)
    (offer,) = rt.trial_offers(doc)
    line = rt.menu_line(offer)
    assert cost in line and "$0.008 a minute after 1,000 free minutes" in line
    assert "unknown until" in line and rt.DISCLOSURE in line and "organization owner" in line
    assert f"Menu description, word for word: {line}" in summary.build_summary(doc)
    assert ("new cost" in rt.headline(offer)) is (visibility == "public")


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


def test_a_job_name_is_masked_and_quoted_for_the_shell():
    token = "ghp_" + "a1" * 18
    (offer,) = rt.trial_offers(_doc(job=f"test {token}"))
    assert token not in "\n".join([rt.headline(offer), *rt.offer_lines(offer)])
    (offer,) = rt.trial_offers(_doc(job="it's $(touch x)"))
    line = next(ln for ln in rt.prompt_lines(offer) if "--job=" in ln)
    assert shlex.split(line.rstrip("\\ ")) == ["--job=it's $(touch x)"]


def test_anchors_stay_apart_for_names_that_differ_only_in_punctuation():
    names = ["build / web", "build-web", "build_web", "テスト", "ビルド"]
    offers = [{"workflow_file": f".github/workflows/ci.{ext}", "job": name}
              for name in names for ext in ("yml", "yaml")]
    assert len({rt.anchor(o) for o in offers}) == 10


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


_ANCHOR = rt.anchor({"workflow_file": _CI, "job": "test"})


@pytest.mark.parametrize("old,new,needle", [
    ("That is a benchmark, not a forecast for this job.", "Expect the same.", "reworded"),
    ("$0.008 a minute, billed", "$0.004 a minute, billed", "reworded"),
    (f'<a id="{_ANCHOR}"></a>', "", "its section has none"),
    ("> **Also worth trying:**", "> **Do this:**", "Bottom line"),
    ("## 📋 Contents", "> **Also worth trying:** again\n\n## 📋 Contents", "once"),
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


def _shown(doc, tmp_path):
    report = bp.render(copy.deepcopy(doc), {}, {}, {}, "2026-06-08")
    path = tmp_path / "f.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    return report, path


@pytest.mark.parametrize("check", ["@scope/test", "Build — linux"])
def test_the_verifier_reads_names_the_way_the_report_prints_them(monkeypatch, tmp_path, check):
    vr = _load_verify_report()
    doc = _collect(monkeypatch, [("ubuntu-latest", 516)] * 10)
    doc["pr_critical_path"]["poles"][0]["check"] = check
    report, path = _shown(doc, tmp_path)
    ok = vr.check_starsling_trial_suggestion(report, path)
    assert "Also worth trying" in report and ok.ok, ok.detail
    (offer,) = rt.trial_offers(doc)
    card = bp._strip_emdashes("\n".join(rt.offer_lines(offer)).strip())
    assert card in report
    head = next(ln for ln in report.splitlines() if "Also worth trying" in ln)
    assert not vr.check_starsling_trial_suggestion(report.replace(card, ""), path).ok
    assert not vr.check_starsling_trial_suggestion(
        report.replace(card, "").replace(head, ""), path).ok


def test_a_check_that_is_rarely_last_gets_a_card_and_no_headline(monkeypatch, tmp_path):
    vr = _load_verify_report()
    doc = _collect(monkeypatch, [("ubuntu-latest", 516)] * 10)
    cp = doc["pr_critical_path"]
    slow = copy.deepcopy(cp["poles"][0])
    slow.update(check="review", job="review", p50_s=900.0, job_p50_s=900.0, steps=[])
    cp["poles"].insert(0, slow)
    row = copy.deepcopy(next(c for c in cp["checks"] if c["name"] == "test"))
    cp["checks"].insert(0, {**row, "name": "review", "p50_s": 900.0, "pole_n": 10})
    for check in cp["checks"][1:]:
        check["pole_n"] = 0
    report, path = _shown(doc, tmp_path)
    assert "Rarely the merge gate" in report and "#### Try `test` on StarSling" in report
    assert "Also worth trying" not in report
    check = vr.check_starsling_trial_suggestion(report, path)
    assert check.ok, check.detail


def test_the_summary_names_only_checks_the_report_shows():
    doc = _doc()
    pole = doc["pr_critical_path"]["poles"][0]
    jobs = [f"suite-{i}" for i in range(7)]
    doc["pr_critical_path"]["poles"] = [{**pole, "job": j, "check": j} for j in jobs]
    doc["per_workflow_timing"][_CI]["job_runner"] = dict.fromkeys(jobs, "ubuntu-latest")
    line = next(ln for ln in summary.build_summary(doc).splitlines() if "StarSling trial" in ln)
    shown, _ = bp._select_render_poles(doc, doc["pr_critical_path"]["poles"])
    assert 0 < len(shown) < 7 and line.count("`suite-") == len(shown)


@pytest.mark.parametrize("group,offered", [
    ("GitHub Actions", True), (None, True), ("Default", False)])
def test_a_self_hosted_runner_with_a_github_label_is_left_alone(monkeypatch, group, offered):
    job = _Opt81Client._job
    monkeypatch.setattr(_Opt81Client, "_job", lambda self, i: {
        **job(self, i), "runner_group_name": group})
    doc = _collect(monkeypatch, [("ubuntu-latest", 516)] * 10)
    assert bool(rt.trial_offers(doc)) is offered


# ---- Comparing a finished trial --------------------------------------------------

def _rows(seconds, label, steps=("Checkout", "Run tests"), hosted=True):
    return [{"start": f"t{i}", "seconds": float(s), "label": label, "steps": list(steps),
             "github_hosted": hosted, "ok": True}
            for i, s in enumerate(seconds)]


# The first run on each side is the warm-up.
_BEFORE = _rows([950, 600, 610, 590], "ubuntu-latest")


def _after(seconds, **kw):
    return _rows(seconds, "starsling-ubuntu-26.04", hosted=False, **kw)


@pytest.mark.parametrize("after,verdict", [
    ([900, 300, 310, 290], "faster"),
    ([300, 700, 710, 690], "slower"),
    ([300, 595, 400, 410], "no clear difference"),
    ([300, 590, 580, 570], "no clear difference"),
    ([300, 610, 620, 630], "no clear difference"),
])
def test_the_verdict_needs_separate_ranges_and_ignores_the_warm_up(after, verdict):
    assert rt.compare(_BEFORE, _after(after), "private", None)["verdict"] == verdict


def test_the_result_states_both_costs():
    result = rt.compare(_BEFORE, _after([900, 300, 310, 290]), "private", None)
    assert result["before_usd"] == Decimal("0.060") and result["after_usd"] == Decimal("0.04")
    text = "\n".join(rt.result_lines("test", result))
    assert text.startswith("test ran faster on StarSling: 5m 00s, down from 10m 00s.")
    assert "$0.060 before, $0.040 on StarSling" in text and rt.DISCLOSURE in text


def test_a_slower_result_says_so_first():
    result = rt.compare(_BEFORE, _after([300, 700, 710, 690]), "public", None)
    lines = rt.result_lines("test", result)
    assert lines[0].startswith("test ran slower on StarSling")
    assert any("free for public repositories" in line for line in lines)


@pytest.mark.parametrize("before,after,verdict", [
    (_BEFORE[:3], _after([1, 2, 3, 4]), "not enough runs"),
    (_BEFORE, _after([1, 2, 3]), "not enough runs"),
    (_BEFORE, [], "not enough runs"),
    (_BEFORE, _after([1, 2, 3, 4], steps=("Checkout",)), "not comparable"),
    (_BEFORE, _rows([1, 2, 3, 4], "ubuntu-latest"), "not comparable"),
    (_after([1, 2, 3, 4]), _after([1, 2, 3, 4]), "not comparable"),
    (_BEFORE[:3] + _rows([5], "ubuntu-24.04"), _after([1, 2, 3, 4]), "not comparable"),
])
def test_an_unfair_or_short_trial_gives_no_verdict(before, after, verdict):
    result = rt.compare(before, after, "private", None)
    assert result["verdict"] == verdict
    assert verdict in rt.result_lines("test", result)[0]


@pytest.mark.parametrize("first,second,fair", [
    ("1234", "5678", False), ("5678", "1234", False), ("1235", "4678", False),
    ("1357", "2468", True), ("1237", "4568", True), ("4568", "1237", True)])
def test_the_two_sides_must_take_turns(first, second, fair):
    def at(rows, starts):
        return [{**row, "start": start} for row, start in zip(rows, starts)]
    result = rt.compare(at(_BEFORE, first), at(_after([900, 300, 310, 290]), second),
                        "private", None)
    # The first run of each side is the warm-up, so only the last three count.
    assert (result["verdict"] == "faster") is fair
    assert fair or "finished before the other started" in result["reason"]


@pytest.mark.parametrize("change", [{"label": "ubuntu-24.04"}, {"github_hosted": False}])
def test_a_side_that_changed_machines_is_named(change):
    result = rt.compare([*_BEFORE[:3], {**_BEFORE[3], **change}], _after([1, 2, 3, 4]),
                        "private", None)
    assert result["reason"] == "a side ran on more than one runner"


def test_a_trial_that_cannot_count_says_so_before_more_runs_are_paid_for():
    result = rt.compare(_BEFORE[:1], _after([300]), "private", "the base branch changed")
    assert result["verdict"] == "not comparable"


def test_a_missing_yaml_package_is_named(monkeypatch):
    monkeypatch.setitem(sys.modules, "yaml", None)
    with pytest.raises(RuntimeError, match="pip install pyyaml"):
        _change()


def test_failed_runs_are_counted_out_loud_and_never_timed():
    after = _after([900, 300, 1, 310, 290])
    after[2]["ok"] = False
    result = rt.compare(_BEFORE, after, "private", None)
    assert result["verdict"] == "faster" and result["after"] == [300.0, 310.0, 290.0]
    assert "Failed runs, not timed: 0 before, 1 on StarSling." in rt.result_lines("test", result)


_YAML = """on: pull_request
jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - run: make lint
  test:
    # StarSling trial
    runs-on: ubuntu-latest
    env:
      CI: true
    steps:
      - run: |
          cat > config.yml <<EOF
          runs-on: small
          EOF
          .github/scripts/run-tests.sh
"""
_LABEL = "starsling-ubuntu-26.04"
_OLD_LINE, _NEW_LINE = "    # StarSling trial\n    runs-on: ubuntu-latest\n", f"    runs-on: {_LABEL}\n"
_MOVED = _YAML.replace(_OLD_LINE, _NEW_LINE)
_REUSED = ".github/workflows/reused.yml"
_RUN = {"origin": (_CI, "o/r", "trial", 7, "pull_request"), "base": "main", "called": set(), "pinned": set(),
        "sha": "aaa", "created": "2026-12-30T10:00:00Z", "label": "ubuntu-latest"}
_NEXT = {**_RUN, "sha": "bbb", "created": "2026-12-30T10:02:00Z", "label": _LABEL}


def _change(before=_RUN, after=_NEXT, old=_YAML, new=_MOVED, status="ahead", job="test",
            files=((_CI, "modified"),), pushes=("2026-12-30T09:00:00Z",), caller=""):
    def fetch(endpoint):
        if "/compare/aaa...bbb" in endpoint:
            return {"status": status,
                    "files": [{"filename": name, "status": kind} for name, kind in files]}
        if "/compare/aaa...aaa" in endpoint:
            return {"status": "identical", "files": []}
        if "/contents/" in endpoint:
            text = old if endpoint.endswith("ref=aaa") else new
            if caller and _CI in endpoint:
                text = caller
            return {"content": base64.b64encode(text.encode()).decode()}
        assert endpoint == "repos/o/r/activity?ref=refs/heads/main&per_page=100"
        return [{"timestamp": when} for when in pushes]
    return rt.workload_change("o/r", job, before, after, fetch=fetch)


def _both(**fields):
    return {"before": {**_RUN, **fields}, "after": {**_NEXT, **fields}}


def _swap(old, new, text=_YAML):
    """The two files when `old` becomes `new` in an otherwise unchanged workflow."""
    assert text.count(old) == 1
    return {"old": text, "new": text.replace(old, new)}


def _named(name, strategy=""):
    head = f"  test:\n    name: {name}\n{strategy}"
    return {"old": _YAML.replace("  test:\n", head), "new": _MOVED.replace("  test:\n", head)}


_STRATEGY = "    strategy:\n      matrix:\n        os: [ubuntu-latest]\n"


@pytest.mark.parametrize("kw", [
    {},
    {**_named("Unit tests"), "job": "Unit tests"},
    {**_named("Unit (${{ matrix.os }})", _STRATEGY), "job": "Unit (ubuntu-latest)"},
    {"old": _YAML.replace("  test:\n", "  test:\n" + _STRATEGY),
     "new": _MOVED.replace("  test:\n", "  test:\n" + _STRATEGY), "job": "test (ubuntu-latest)"},
    {**_swap("    # StarSling trial\n    runs-on: ubuntu-latest", "    runs-on: ${{ matrix.os == "
             f"'ubuntu-latest' && '{_LABEL}' || matrix.os }}}}")},
    {**_both(called={_REUSED}), "files": ((_REUSED, "modified"),), "job": "ci / test"},
    # An unrelated job whose name could be anything, on a runner that did not change.
    {side: text.replace("  lint:\n", "  lint:\n    name: ${{ matrix.task }}\n")
     for side, text in (("old", _YAML), ("new", _MOVED))},
    {**_named("Unit${{ matrix.suffix }}", _STRATEGY), "job": "Unit"},
    {side: "# reads github.event.before\n" + text for side, text in (("old", _YAML), ("new", _MOVED))},
    {side: text.replace("CI: true", "SINCE: 2026-01-01")
     for side, text in (("old", _YAML), ("new", _MOVED))},
    _both(pinned={("x/y/.github/workflows/b.yml", "main", "111")}),
    # A push run tests its own commit, whatever happens to another branch.
    {**_both(origin=(_CI, "o/r", "trial", None, "push"), base=None),
     "pushes": ("2026-12-30T10:01:00Z",)},
])
def test_a_trial_that_moves_only_the_runner_is_compared(kw):
    assert _change(**kw) is None


_INLINE = """jobs:
  test: &job
    {runs-on: ubuntu-latest, env: {CI: true}}
"""


@pytest.mark.parametrize("kw,reason", [
    # Not the job's own `runs-on`, though the line reads like one.
    (_swap("          runs-on: small", "          runs-on: large"), "one job's `runs-on`"),
    (_swap("      runs-on: a", "      runs-on: b", _YAML.replace("CI: true", "runs-on: a")),
     "one job's `runs-on`"),
    # The job's `runs-on`, reused elsewhere through an anchor.
    ({"old": _YAML.replace(_OLD_LINE, "    runs-on: &os ubuntu-latest\n").replace("true", "*os"),
      "new": _YAML.replace(_OLD_LINE, f"    runs-on: &os {_LABEL}\n").replace("true", "*os")},
     "one job's `runs-on`"),
    ({"old": "jobs:\n  a: &a\n    runs-on: ubuntu-latest\n  test: *a\n",
      "new": f"jobs:\n  a: &a\n    runs-on: {_LABEL}\n  test: *a\n"}, "one job's `runs-on`"),
    # GitHub reads `true` and `'true'` differently.
    (_swap("runs-on: ubuntu-latest, env: {CI: true}", f"runs-on: {_LABEL}, env: {{CI: 'true'}}",
           _INLINE), "not a `runs-on` line"),
    (_swap("CI: true", "CI: 'true'"), "not a `runs-on` line"),
    # Another job, or a job that cannot be told apart from another.
    ({"new": _YAML.replace("    runs-on: ubuntu-latest\n    steps:\n      - run: make lint",
                           f"    runs-on: {_LABEL}\n    steps:\n      - run: make lint")},
     "changed for `lint`"),
    ({"job": "unit"}, "may not be the job compared"),
    *(({side: text.replace("  lint:\n    runs-on: ubuntu-latest\n",
                           f"  lint:\n    name: ${{{{ matrix.task }}}}\n    runs-on: {where}\n")
        for side, text in (("old", _YAML), ("new", _MOVED))}, "may not be the job compared")
      for where in ("${{ vars.RUNNER }}", _LABEL)),
    # Another workflow, or a job of the caller mistaken for the called one.
    ({"files": ((_REUSED, "modified"),)}, "not the workflow that ran"),
    *(({side: {**row, "called": {_REUSED}}, "files": ((_REUSED, "modified"),),
        "job": "ci / test"}, "not the workflow that ran")
      for side, row in (("before", _RUN), ("after", _NEXT))),
    ({**_both(called={_REUSED}), "files": ((_REUSED, "modified"),)}, "may not be the job compared"),
    # The runner came from somewhere else, such as a repository variable.
    ({"new": _MOVED.replace(_LABEL, "${{ vars.RUNNER }}")}, "does not name the runner"),
    ({"old": _YAML.replace(_OLD_LINE, f"    runs-on: ${{{{ vars.R || '{_LABEL}' }}}}\n")},
     "does not name the runner"),
    ({"after": {**_NEXT, "sha": "aaa"}}, "one workflow file"),
    # Work chosen by something the two commits do not show.
    ({"before": {**_RUN, "pinned": {("x/y/.github/workflows/b.yml", "main", "111")}},
      "after": {**_NEXT, "pinned": {("x/y/.github/workflows/b.yml", "main", "222")}}},
     "outside this branch changed"),
    *(({side: text.replace("CI: true", f"BASE: ${{{{ github.{field} }}}}")
        for side, text in (("old", _YAML), ("new", _MOVED))}, "event details")
      for field in ("event.before", "event.after", "event.action == 'opened'",
                    "event['before']", "event.head_commit.message")),
    ({**_both(called={_REUSED}), "files": ((_REUSED, "modified"),), "job": "ci / test",
      "caller": "with: {since: '${{ github.event.before }}'}"}, "event details"),
    (_swap("    # StarSling trial\n    runs-on: ubuntu-latest",
           "    runs-on: ubuntu-latest # x"), "one job's `runs-on`"),
    # A file that cannot be read.
    ({"old": _YAML + "x: [\n", "new": _MOVED + "x: [\n"}, "could not be read"),
    ({"old": "runs-on: a\n", "new": "runs-on: b\n"}, "could not be read"),
    ({"old": "", "new": ""}, "more than one line"),
    ({"old": _YAML.replace("  lint:\n", "  ? test\n  : text\n  lint:\n"),
      "new": _MOVED.replace("  lint:\n", "  ? test\n  : text\n  lint:\n"), "job": "unit"},
     "may not be the job compared"),
    ({"old": _YAML + "  unit: text\n", "new": _MOVED + "  unit: text\n", "job": "unit"},
     "may not be the job compared"),
    # Other files, other lines.
    ({"files": ((_CI, "modified"), (".github/scripts/run-tests.sh", "modified"))}, "run-tests.sh"),
    ({"files": ((".github/scripts/run-tests.sh", "modified"),)}, "run-tests.sh"),
    ({"files": ((_CI, "modified"), ("src/a.py", "modified"))}, "src/a.py"),
    ({"files": ((_CI, "renamed"),)}, "one workflow file"),
    ({"files": ()}, "one workflow file"),
    ({"status": "diverged"}, "one workflow file"),
    ({"new": _MOVED.replace("run-tests.sh", "run-tests.sh --fast")}, "more than one line"),
    ({"new": _MOVED + "    timeout-minutes: 5\n"}, "more than one line"),
    # Another branch, pull request, event or base.
    *(({"after": {**_NEXT, "origin": origin}}, "same workflow") for origin in (
        (_REUSED, "o/r", "trial", 7, "pull_request"), (_CI, "fork/r", "trial", 7, "pull_request"),
        (_CI, "o/r", "other", 7, "pull_request"), (_CI, "o/r", "trial", 8, "pull_request"),
        (_CI, "o/r", "trial", 7, "push"))),
    (_both(origin=(_CI, "o/r", "trial", None, "workflow_dispatch")), "can carry inputs"),
    (_both(base=None), "base branch changed"),
    ({"after": {**_NEXT, "base": "release"}}, "base branch changed"),
    ({"pushes": ("2026-12-30T10:01:00Z", "2026-12-30T09:00:00Z")}, "base branch changed"),
    ({"pushes": ("2026-12-30T09:59:00Z",)}, "base branch changed"),
    ({"pushes": ("2026-12-30T11:00:00Z",) * 100}, "base branch changed"),
])
def test_any_other_difference_rules_out_a_verdict(kw, reason):
    changed = _change(**kw)
    assert changed and reason in changed
    result = rt.compare(_BEFORE, _after([900, 300, 310, 290]), "private", changed)
    assert result["verdict"] == "not comparable" and reason in rt.result_lines("test", result)[0]


def test_different_steps_are_named():
    result = rt.compare(_BEFORE, _after([1, 2, 3, 4], steps=("Checkout", "Run tests", "Install")),
                        "private", None)
    assert "(Install)" in result["reason"]


_JOB_STEPS = ("Set up job", "Checkout", "Run tests", "Complete job")
_HOOKED_STEPS = ("Set up job", "Set up runner", "Checkout", "Run tests", "Complete runner",
                 "Complete job")


@pytest.mark.parametrize("group,names,kept", [
    # A self-hosted runner's own start and end hooks, as GitHub lists them.
    ("Default", _HOOKED_STEPS, _JOB_STEPS),
    ("Default", _JOB_STEPS, _JOB_STEPS),
    # A step of the job that shares a hook's name stays, and so does any other new step.
    ("GitHub Actions", _HOOKED_STEPS, _HOOKED_STEPS),
    ("Default", ("Set up job", "Checkout", "Set up runner", "Complete runner", "Run tests",
                 "Complete job"),
     ("Set up job", "Checkout", "Set up runner", "Complete runner", "Run tests", "Complete job")),
    ("Default", ("Set up job", "Set up runner", "Set up runner", "Run tests", "Complete job"),
     ("Set up job", "Set up runner", "Run tests", "Complete job")),
    ("Default", ("Set up job", "Set up runner", "Install", "Complete job"),
     ("Set up job", "Install", "Complete job")),
])
def test_only_the_steps_the_runner_adds_itself_are_left_out(group, names, kept):
    label = "ubuntu-latest" if group == "GitHub Actions" else _LABEL

    def fetch(endpoint):
        return {"jobs": [{"name": "test", "conclusion": "success", "labels": [label],
                          "runner_group_name": group,
                          "started_at": "2026-12-01T00:00:00Z",
                          "completed_at": "2026-12-01T00:01:00Z",
                          "steps": [{"name": n, "conclusion": "success"} for n in names]}]
                } if "/jobs" in endpoint else {"run_attempt": 1}
    (row,) = rt.attempts("o/r", 7, "test", fetch=fetch)
    assert tuple(row["steps"]) == kept


def test_different_steps_stop_the_trial_at_the_first_measured_run_of_each_side():
    result = rt.compare(_BEFORE[:2], _after([300, 310], steps=("Checkout", "Install")),
                        "private", None)
    assert result["verdict"] == "not comparable" and "Install" in result["reason"]


def test_different_warm_up_steps_are_a_warning_not_a_verdict():
    """A cold cache can add a step to a warm-up only, so one run a side cannot rule it out."""
    other = _after([300], steps=("Checkout", "Run tests", "Install"))
    result = rt.compare(_BEFORE[:1], other, "private", None)
    assert result["verdict"] == "not enough runs" and "(Install)" in result["reason"]
    same = rt.compare(_BEFORE[:1], _after([300]), "private", None)
    assert "different steps" not in same["reason"]
    # The measured runs agree, so the warm-up's extra step no longer matters.
    result = rt.compare(_BEFORE, other + _after([300, 310, 290, 305])[1:], "private", None)
    assert result["verdict"] == "faster"


def test_a_trial_on_the_wrong_runner_stops_after_one_run_each():
    result = rt.compare(_BEFORE[:1], _rows([300], "ubuntu-latest"), "private", None)
    assert result["verdict"] == "not comparable"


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
        return {"jobs": pages[int(m[1])]} if m else {
            "run_attempt": 4, "event": "pull_request", "head_branch": "trial", "head_sha": "abc",
            "path": f"{_CI}@refs/heads/trial", "created_at": "2026-12-01T00:00:00Z",
            "head_repository": {"full_name": "o/r"},
            "pull_requests": [{"number": 7, "base": {"ref": "main"}}],
            "referenced_workflows": [{"path": f"o/r/{_REUSED}@refs/heads/trial"},
                                     {"path": "other/r/.github/workflows/a.yml@v1", "sha": "111"},
                                     {"path": "o/r/.github/workflows/b.yml@main", "sha": "222"},
                                     {"path": "o/r/.github/workflows/c.yml@abc", "sha": "abc"}]}

    rows = rt.attempts("o/r", 7, "test", fetch=fetch)
    assert [row["seconds"] for row in rows] == [600.0, 660.0, 540.0]
    assert [row["ok"] for row in rows] == [True, False, True]
    for row in rows:
        assert row["origin"] == (_CI, "o/r", "trial", 7, "pull_request")
        assert row["base"] == "main" and row["called"] == {
            _REUSED, ".github/workflows/c.yml"}
        assert row["pinned"] == {("other/r/.github/workflows/a.yml", "v1", "111"),
                                 ("o/r/.github/workflows/b.yml", "main", "222")}
        assert (row["sha"], row["created"]) == ("abc", "2026-12-01T00:00:00Z")
    assert all(row["github_hosted"] for row in rows)
    assert len(calls) == 8  # the run, its three earlier attempts, and four job lists


@pytest.mark.parametrize("row,own", [
    ({"path": f"o/r/{_REUSED}@refs/pull/7/merge", "sha": "m", "ref": "refs/pull/7/merge"}, True),
    ({"path": f"o/r/{_REUSED}@trial", "sha": "m", "ref": "refs/heads/trial"}, True),
    ({"path": f"o/r/{_REUSED}@abc", "sha": "abc"}, True),
    ({"path": f"o/r/{_REUSED}@main", "sha": "m", "ref": "refs/heads/main"}, False),
    ({"path": f"x/y/{_REUSED}@abc", "sha": "abc"}, False),
])
def test_only_a_workflow_from_the_same_commit_counts_as_part_of_it(row, own):
    run = {"head_sha": "abc", "head_branch": "trial", "referenced_workflows": [row],
           "head_repository": {"full_name": "o/r"}}
    called, pinned = rt._called_workflows("o/r", run)
    assert (called == {_REUSED} and not pinned) is own and (len(pinned) == 1) is not own
    # A fork's branch may share its name with one of this repository's.
    fork = {**run, "head_repository": {"full_name": "fork/r"}}
    if row.get("ref") == "refs/heads/trial":
        assert rt._called_workflows("o/r", fork)[1]


def test_a_shared_workflow_that_moved_between_reruns_is_seen():
    def fetch(endpoint):
        if "/jobs" in endpoint:
            return {"jobs": [{"name": "test", "conclusion": "success",
                              "started_at": "2026-12-01T00:00:00Z",
                              "completed_at": "2026-12-01T00:01:00Z"}]}
        sha = "old" if endpoint.endswith("/attempts/1") else "new"
        return {"run_attempt": 2, "referenced_workflows": [{"path": "x/y/b.yml@v1", "sha": sha}]}
    (row,) = rt.attempts("o/r", 7, "test", fetch=fetch)
    assert row["pinned"] == {("x/y/b.yml", "v1", "old"), ("x/y/b.yml", "v1", "new")}


@pytest.mark.parametrize("extra,first", [
    ((), "test ran faster on StarSling: 5m 00s, down from 10m 00s."),
    (("src/a.py",), "Trial result for test: not comparable."),
])
def test_the_command_reads_both_runs_and_prints_the_result(monkeypatch, capsys, extra, first):
    sides = {1: ("aaa", "ubuntu-latest", "GitHub Actions", 10, 0),
             2: ("bbb", _LABEL, "Default", 5, 15)}

    def fetch(endpoint):
        run = re.search(r"/actions/runs/(\d)", endpoint)
        if run:
            sha, label, group, minutes, offset = sides[int(run[1])]
            attempt = re.search(r"/attempts/(\d)/jobs", endpoint)
            if attempt:
                start = f"2026-12-30T1{attempt[1]}:{offset:02}:00Z"
                return {"jobs": [{
                    "name": "test", "conclusion": "success", "labels": [label],
                    "runner_group_name": group, "steps": [{"name": "Run", "conclusion": "success"}],
                    "started_at": start,
                    "completed_at": start.replace(f":{offset:02}:", f":{offset + minutes:02}:")}]}
            return {"path": _CI, "event": "push", "head_branch": "trial", "head_sha": sha,
                    "head_repository": {"full_name": "o/r"}, "run_attempt": 4,
                    "created_at": "2026-12-30T11:00:00Z"}
        if "/compare/aaa...bbb" in endpoint:
            return {"status": "ahead", "files": [
                {"filename": name, "status": "modified"} for name in (_CI, *extra)]}
        if "/contents/" in endpoint:
            text = _YAML if endpoint.endswith("ref=aaa") else _MOVED
            return {"content": base64.b64encode(text.encode()).decode()}
        assert endpoint == "repos/o/r"
        return {"private": True, "visibility": "private"}

    # `fetch=_gh` is bound when each function is defined, so replace the command it runs.
    def run(args, **_):
        endpoint = next(arg for arg in args if arg.startswith("repos/"))
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps(fetch(endpoint)), stderr="")

    monkeypatch.setattr(rt.subprocess, "run", run)
    assert rt.main(["--repo", "o/r", "--job", "test", "--before-run", "1", "--after-run", "2"]) == 0
    assert capsys.readouterr().out.startswith(first)


def test_two_jobs_with_one_name_are_not_mixed():
    row = {"name": "test", "conclusion": "success", "started_at": "2026-12-01T00:00:00Z",
           "completed_at": "2026-12-01T00:01:00Z"}
    skipped = {"name": "test", "conclusion": "skipped"}
    with pytest.raises(ValueError, match="more than one job"):
        rt.attempts("o/r", 7, "test",
                    fetch=lambda e: {"jobs": [row, skipped]} if "/jobs" in e else {})


def test_a_run_shared_by_two_pull_requests_has_no_known_base():
    pulls = [{"number": n, "base": {"ref": "main"}} for n in (7, 8)]
    row = {"name": "test", "conclusion": "success", "started_at": "2026-12-01T00:00:00Z",
           "completed_at": "2026-12-01T00:01:00Z"}
    (got,) = rt.attempts("o/r", 7, "test", fetch=lambda e: (
        {"jobs": [row]} if "/jobs" in e else {"pull_requests": pulls}))
    assert got["base"] is None


def test_attempts_read_every_page_of_jobs():
    filler = [{"name": "lint", "conclusion": "success"}] * 100
    row = {"name": "test", "conclusion": "success", "started_at": "2026-12-01T00:00:00Z",
           "completed_at": "2026-12-01T00:01:00Z"}

    def fetch(endpoint):
        if "/jobs" not in endpoint:
            return {}
        return {"jobs": [row] if endpoint.endswith("&page=2") else filler}

    assert len(rt.attempts("o/r", 7, "test", fetch=fetch)) == 1


def test_the_trial_and_a_measured_runner_comparison_can_share_a_check(monkeypatch, tmp_path):
    vr = _load_verify_report()
    _, report, findings, path = _rendered(monkeypatch, tmp_path, copy.deepcopy(_TWO_LABEL_PLAN))
    assert report.count("#### Try `test` on StarSling") == 1
    failed = [(c.name, c.detail) for c in vr.run_checks(report, path, findings, None)
              if not c.skipped and not c.ok]
    assert failed == []


def test_runner_trial_never_calls_generic_yaml_load() -> None:
    """`yaml.load(..., Loader=...)` reads, to a reviewer or a scanner (Bandit B506),
    like the unsafe loader whatever the Loader is; ci-score and ci-secure construct
    the loader directly instead (#165). Same rule here."""
    import ast
    from pathlib import Path
    tree = ast.parse(Path(rt.__file__).read_text(encoding="utf-8"))
    calls = [node.lineno for node in ast.walk(tree)
             if isinstance(node, ast.Call)
             and isinstance(node.func, ast.Attribute)
             and isinstance(node.func.value, ast.Name)
             and node.func.value.id == "yaml" and node.func.attr == "load"]
    assert calls == []


@pytest.mark.parametrize("tag", ["python/tuple", "python/object:builtins.object"])
def test_runner_trial_yaml_reader_keeps_tags_inert(tag: str) -> None:
    # Inert tags only; never an executable payload in a fixture. BaseLoader keeps
    # every node as plain text, so a python/* tag builds a string, never an object.
    assert rt._load_workflow_text("a: !!" + tag + " x\n") == {"a": "x"}
