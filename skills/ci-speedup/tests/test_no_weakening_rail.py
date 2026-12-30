"""The hand-off must never let an agent buy speed by checking less.

ci-speedup hands a downstream coding agent an RCA plus a prompt instead of an
applied fix, so the prompt IS the whole contract. The cheapest way to make CI
faster is to make it verify less — deleted matrix legs, `continue-on-error`,
a required check that stops reporting, tests skipped behind a path filter — and
every one of those reads as a win in the numbers ci-speedup measures. So every
prompt-emitting surface carries the same rail, and this pins it:

  - the catalog prompt (a matched `_FIX_META` cause);
  - the generic prompt (no catalog match) and its no-job-timing variant;
  - the LLM gap-fill prompt, whose body the agent authors;
  - the per-pattern hygiene / Tier-2 / queue-wait prompt.

It also pins the eval case that fails a hand-off accepting such an edit.

Run from the repo root:

    pytest -v skills/ci-speedup/tests/test_no_weakening_rail.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

_SKILL_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_SKILL_DIR / "scripts"))

import blocking_path as bp  # noqa: E402  (uniquely-named module; no cross-skill clash)

# The forbidden edits, as substrings that must appear in every prompt's rail.
# Kept here verbatim (not imported from the renderer) so a rail that is quietly
# weakened in blocking_path.py fails here instead of moving with it.
_FORBIDDEN_MARKERS = (
    "matrix leg",            # deleting / narrowing matrix legs
    "continue-on-error",     # exit-code suppression
    "|| true",
    "required status check",  # narrowing / silencing a required check
    "path/branch filter",    # skipping tests by filter
    "retries",               # weakening the signal rather than the cost
)

# The catalog's own fix for six skip-family patterns (OPT32/33/34/39/40/47) and
# for the structural levers IS a conditional skip. Without an explicit carve-out
# the rail forbids, in the same fenced block, the recipe the prompt then orders
# the agent to apply — so the carve-out is pinned as hard as the prohibition.
_CARVE_OUT_MARKERS = (
    "cannot fail on",        # the principle: skipping what cannot catch anything
    "paths-ignore",          # the catalog's OPT32 recipe
    "job-level `if:`",       # the catalog's OPT33 recipe, the documented-safe shape
    "could fail",            # the line the carve-out must not cross
)

_RAIL_HEADING = "NEVER BUY SPEED BY CHECKING LESS"


def _assert_rail(prompt: str, where: str) -> None:
    assert _RAIL_HEADING in prompt, f"{where}: no no-weakening rail in the prompt"
    for marker in _FORBIDDEN_MARKERS:
        assert marker in prompt, f"{where}: rail does not forbid `{marker}`"
    for marker in _CARVE_OUT_MARKERS:
        assert marker in prompt, (
            f"{where}: rail lacks the legitimate-skip carve-out (`{marker}`), so it "
            f"forbids the catalog fix recipe this same prompt hands over")
    # Polarity, not just vocabulary. A rail keeping every marker above while
    # inverting `do not:` into `you may:` names all the same edits and permits
    # them; that mutant passed a keyword-presence guard.
    assert "do not: delete or" in prompt, (
        f"{where}: rail does not state its list as a PROHIBITION")
    assert "regression, not a win" in prompt, (
        f"{where}: rail does not call a pipeline that verifies less a regression")
    # The rail is an exception rule, not a blanket ban: an RCA that NAMED the
    # reduction as the finding must still be fixable.
    assert "unless" in prompt.lower(), (
        f"{where}: rail states no exception for an RCA that named the reduction")


_POLE = {
    "workflow_file": ".github/workflows/ci.yml",
    "check": "test",
    "p50_s": 900.0,
    "dominant_step": "Build",
    "dominant_p50_s": 600.0,
    "dominant_share": 0.66,
}


def test_catalog_prompt_carries_the_rail() -> None:
    leaf = {"fix_key": "turbo-remote-cache", "unit_label": "turbo rebuilds everything",
            "evidence": ["cache miss, executing 1a2b3c"]}
    out = bp._build_agent_prompt(leaf, dict(_POLE), [], None, "acme/app", "deadbeef1234",
                                 3, 20)
    _assert_rail(out, "catalog prompt")


def test_generic_prompt_carries_the_rail() -> None:
    out = bp._build_generic_agent_prompt(
        dict(_POLE), [], None, "acme/app", "deadbeef1234", 3, 20, None)
    _assert_rail(out, "generic prompt")


def test_no_job_timing_prompt_carries_the_rail() -> None:
    pole = dict(_POLE)
    pole["job_timing_unavailable"] = "no developer-facing run sampled"
    out = bp._build_generic_agent_prompt(
        pole, [], None, "acme/app", "deadbeef1234", 3, 20, None)
    _assert_rail(out, "no-job-timing prompt")


def test_llm_gap_fill_prompt_carries_the_rail() -> None:
    out = bp._llm_agent_prompt("The install step re-resolves the lockfile every run.")
    _assert_rail(out, "LLM gap-fill prompt")


def test_llm_gap_fill_rail_is_not_doubled() -> None:
    """The renderer owns the rail; a body that already carries it isn't doubled."""
    once = bp._llm_agent_prompt("body")
    twice = bp._llm_agent_prompt(once.split("```text\n", 1)[1].rsplit("\n```", 1)[0])
    assert twice.count(_RAIL_HEADING) == 1


def test_llm_gap_fill_partial_rail_does_not_suppress_the_canonical_block() -> None:
    """A model-authored body that merely ECHOES the rail's heading must not
    suppress the renderer-owned block. `gap-fill.md` names the rail to the model
    writing that body, so an echoed heading is a realistic body; if the heading
    alone counted as "already carries it", the hand-off would ship a rail
    naming none of the forbidden edits."""
    out = bp._llm_agent_prompt(
        "The install step re-resolves the lockfile every run.\n\n"
        + _RAIL_HEADING + "\n- keep an eye on coverage.")
    _assert_rail(out, "gap-fill prompt with a partial model-authored rail")


def test_hygiene_prompt_carries_the_rail() -> None:
    members = [{"pattern": "OPT24", "title": "Long test job without sharding",
                "workflow_file": ".github/workflows/ci.yml", "job": "test",
                "runner_minutes_per_month": 400.0}]
    out = "\n".join(bp._hygiene_prompt(
        "OPT24", "Long test job without sharding", members,
        "https://example.invalid/catalog#opt24"))
    _assert_rail(out, "hygiene prompt")


def test_repeated_merge_validation_prompt_carries_the_rail_and_disclaimer() -> None:
    """It has its own body, so it once shipped with neither: every repository with a
    merge queue then failed the report's own check."""
    for case in ("strict", "reproof"):
        out = "\n".join(bp._hygiene_prompt(
            "OPT98", "The merge queue re-proves the full suite",
            [{"workflow_file": ".github/workflows/ci.yml", "affected_jobs": ["test"],
              "evidence": "same jobs```\nin the queue", "merge_queue": {"case": case}}],
            "https://example.invalid/catalog#opt98"))
        _assert_rail(out, "repeated merge validation prompt")
        assert out.count("does NOT prescribe the fix") == 1
        assert out.count("```") == 2, "repository text closed the prompt's fence"


def test_rail_does_not_disturb_the_one_disclaimer_per_prompt_invariant() -> None:
    """verify_report counts `does NOT prescribe the fix` once per prompt — the
    rail must not add a second copy of that load-bearing substring."""
    out = bp._build_generic_agent_prompt(
        dict(_POLE), [], None, "acme/app", "deadbeef1234", 3, 20, None)
    assert out.count("does NOT prescribe the fix") == 1


def test_eval_case_pins_the_rail() -> None:
    """An eval case must fail a hand-off that would accept a coverage-reducing edit."""
    cases = json.loads((_SKILL_DIR / "evals" / "evals.json").read_text())["evals"]
    hits = [c for c in cases
            if "checking less" in json.dumps(c).lower()
            or "continue-on-error" in json.dumps(c).lower()]
    assert hits, "evals.json has no case for the no-weakening rail"
    blob = json.dumps(hits).lower()
    for marker in ("matrix leg", "continue-on-error", "required status check",
                   "path/branch filter", "cannot fail on"):
        assert marker.lower() in blob, f"eval case does not cover `{marker}`"
    for case in hits:
        assert case.get("expectations"), "eval case has no expectations list"


def test_llm_gap_fill_emits_exactly_one_rail_heading() -> None:
    """`verify_report` counts rail headings against prompt count at the ARTIFACT
    level, so a gap-fill body that carries rail-shaped text of its own must not
    leave a second heading behind when the renderer appends the canonical block.
    Three realistic model-authored bodies, all of which used to render two
    headings and fail the audit with a misleading "renderer bug" message: an
    echoed heading over a paraphrased list, the complete rail with CRLF line
    endings, and the complete rail with trailing whitespace."""
    rail = "\n".join(bp._NO_WEAKENING_LINES)
    bodies = {
        "echoed heading, paraphrased list":
            "The install step re-resolves the lockfile every run.\n\n"
            + _RAIL_HEADING + "\n- keep an eye on coverage.",
        "complete rail, CRLF line endings":
            "The install step re-resolves the lockfile every run.\n\n"
            + rail.replace("\n", "\r\n"),
        "complete rail, trailing whitespace":
            "The install step re-resolves the lockfile every run.\n\n"
            + "\n".join(line + " " for line in bp._NO_WEAKENING_LINES),
    }
    for where, body in bodies.items():
        out = bp._llm_agent_prompt(body)
        assert out.count(_RAIL_HEADING) == 1, (
            f"{where}: {out.count(_RAIL_HEADING)} rail headings in one prompt - "
            "verify_report's one-rail-per-prompt count would fail the report")
        _assert_rail(out, f"gap-fill prompt ({where})")
        # The RCA the model actually authored survives the de-duplication.
        assert "re-resolves the lockfile" in out, f"{where}: RCA body was lost"


def test_llm_gap_fill_rail_de_duplication_keeps_the_rca() -> None:
    """De-duplicating the rail must never cost the hand-off its analysis.

    A model that echoes the rail's heading mid-body and then carries on with
    its root-cause bullets still owns everything after the echo: dropping those
    lines would leave a prompt that passes every rail count while silently
    missing the cause, the evidence and the remediation the agent needs. Only
    the rail's OWN lines travel with the heading."""
    body = ("The install step re-resolves the lockfile every run.\n\n"
            + _RAIL_HEADING + "\n- keep an eye on coverage.\n\n"
            "- Evidence: `npm ci` re-resolves for 42s in every matrix leg.\n"
            "- Look at `.github/workflows/ci.yml`, the `install` step.\n"
            "  The lockfile is present, so the resolve is redundant.")
    out = bp._llm_agent_prompt(body)
    assert out.count(_RAIL_HEADING) == 1, "rail heading doubled"
    for kept in ("re-resolves the lockfile every run",
                 "Evidence: `npm ci` re-resolves for 42s",
                 "Look at `.github/workflows/ci.yml`",
                 "The lockfile is present"):
        assert kept in out, f"RCA line dropped by rail de-duplication: {kept!r}"
    _assert_rail(out, "gap-fill prompt with a mid-body rail echo")
