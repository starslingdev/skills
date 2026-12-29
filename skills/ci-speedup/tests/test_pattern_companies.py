"""Findings name the teams that made the same fix, copied from the shipped map.

`references/pattern-companies.json` maps catalog patterns to the CI Playbooks
teams that shipped them. `pattern_companies.add_team_lines` adds one
"Teams that made this fix" line after each finding's catalog link.
"""
from __future__ import annotations

import json
import re

import pattern_companies as pc
from scan import load_catalog

_ROWS = {"OPT24": [
    {"slug": "acme", "company": "Acme", "title": "Shard [tests]",
     "playbook": "https://starsling.dev/ci-playbooks/acme",
     "technique": "https://starsling.dev/ci-playbooks/techniques/shard",
     "evidenceTier": "Source PR/commit evidence", "result": "22m to 7m per run.",
     "source": "https://github.com/acme/app/pull/1"},
    {"slug": "beta", "company": "Beta", "title": "Split the suite",
     "playbook": "https://starsling.dev/ci-playbooks/beta",
     "technique": "https://starsling.dev/ci-playbooks/techniques/shard",
     "evidenceTier": "Documented practice"},
]}
_URL = "https://github.com/starslingdev/skills/blob/main/skills/ci-speedup/references/optimization-patterns.md"


def test_shipped_map_names_only_catalog_patterns():
    data = json.loads(pc.DATA.read_text(encoding="utf-8"))
    ids = {e.pattern for e in load_catalog(pc.DATA.parent / "patterns")}
    assert data["schema"] == 1 and data["patterns"]
    assert set(data["patterns"]) <= ids
    for rows in data["patterns"].values():
        for r in rows:
            assert r["playbook"].startswith("https://starsling.dev/ci-playbooks/")
            assert r["technique"].startswith("https://starsling.dev/ci-playbooks/techniques/")


def test_lead_team_carries_its_result_and_source_word_for_word():
    line = pc.teams_line("OPT24", _ROWS)
    assert line == ("**Teams that made this fix:** **Acme**, [Shard \\[tests\\]]"
                    "(https://starsling.dev/ci-playbooks/techniques/shard) "
                    "([source](https://github.com/acme/app/pull/1)): 22m to 7m per run. "
                    "Also: [Beta](https://starsling.dev/ci-playbooks/beta).")


def test_a_team_without_a_result_is_named_with_no_number():
    rows = {"OPT24": [_ROWS["OPT24"][1]]}
    assert pc.teams_line("OPT24", rows) == (
        "**Teams that made this fix:** [Beta](https://starsling.dev/ci-playbooks/beta).")


def test_a_result_without_closing_punctuation_gets_a_full_stop():
    rows = {"OPT24": [dict(_ROWS["OPT24"][0], result="22m to 7m")]}
    assert ": 22m to 7m. Also:" in pc.teams_line("OPT24", {"OPT24": rows["OPT24"] + [_ROWS["OPT24"][1]]})


def test_no_line_for_a_pattern_no_team_maps_to():
    assert pc.teams_line("OPT1", _ROWS) is None


def test_line_follows_each_catalog_line_in_both_forms():
    report = "\n".join([
        f"- **Catalog (background + fix recipe):** {_URL}#opt24--long-test-job-without-sharding",
        "",
        f"**Catalog (background + fix recipe):** {_URL}#opt24--long-test-job-without-sharding",
        f"- **Catalog (background + fix recipe):** {_URL}#opt1--unnecessary-tool-install",
    ])
    out = pc.add_team_lines(report, _ROWS).split("\n")
    assert out[1].startswith("- **Teams that made this fix:** **Acme**,")
    assert out[4] == "" and out[5].startswith("**Teams that made this fix:** **Acme**,")
    assert out[6].endswith("#opt1--unnecessary-tool-install") and len(out) == 7


def test_missing_map_adds_nothing(monkeypatch, tmp_path):
    monkeypatch.setattr(pc, "DATA", tmp_path / "absent.json")
    pc.load.cache_clear()
    try:
        line = f"- **Catalog (background + fix recipe):** {_URL}#opt24--x"
        assert pc.add_team_lines(line) == line
    finally:
        pc.load.cache_clear()


def test_shipped_results_are_measured_outcomes():
    """The site only labels a measured outcome as a result; dates, versions and
    architecture names never arrive here as one."""
    data = json.loads(pc.DATA.read_text(encoding="utf-8"))
    unit = re.compile(r"\d[\d.,]*\s*(?:%|x\b|×|ms\b|s\b|secs?\b|seconds?\b|m\b|mins?\b|minutes?\b"
                      r"|h\b|hrs?\b|hours?\b)|\d+m\s?\d+s\b", re.I)
    for rows in data["patterns"].values():
        for r in rows:
            if "result" in r:
                assert unit.search(r["result"]), r["result"]


# --- the verifier judges the whole teams line ---------------------------------

def _catalog(pid: str) -> str:
    return f"- **Catalog (background + fix recipe):** {_URL}#{pid.lower()}--x"


def _shipped_pattern_with_result() -> str:
    data = json.loads(pc.DATA.read_text(encoding="utf-8"))
    return next(pid for pid, rows in data["patterns"].items() if any(r.get("result") for r in rows))


def test_verifier_passes_the_rendered_line():
    import verify_report as vr
    report = pc.add_team_lines(_catalog(_shipped_pattern_with_result()))
    assert vr.check_team_lines(report).ok


def test_verifier_refuses_a_teams_line_with_no_team_in_it():
    import verify_report as vr
    report = "\n".join([_catalog(_shipped_pattern_with_result()),
                        "- **Teams that made this fix:** most large companies already did this."])
    assert not vr.check_team_lines(report).ok


def test_verifier_refuses_a_claim_appended_to_a_real_result():
    import verify_report as vr
    line = pc.add_team_lines(_catalog(_shipped_pattern_with_result())).split("\n")[1]
    report = "\n".join([_catalog(_shipped_pattern_with_result()), line + " It halved their bill."])
    assert not vr.check_team_lines(report).ok


def test_verifier_refuses_a_relinked_team():
    import verify_report as vr
    line = pc.add_team_lines(_catalog(_shipped_pattern_with_result())).split("\n")[1]
    relinked = re.sub(r"\(https://starsling\.dev/ci-playbooks/techniques/[^)]+\)", "(https://example.invalid/x)", line, count=1)
    assert relinked != line
    report = "\n".join([_catalog(_shipped_pattern_with_result()), relinked])
    assert not vr.check_team_lines(report).ok
