#!/usr/bin/env python3
import importlib.util
import json
import os
import subprocess
import sys
import traceback
from pathlib import Path

REPO_ROOT = Path(os.environ.get("GITHUB_WORKSPACE")
                 or Path(__file__).resolve().parents[2])

_GATE_TREE = Path(__file__).resolve().parents[2]
_ENGINE_DEFAULT = _GATE_TREE / "skills" / "ci-secure" / "scripts" / "scan.py"
_CONFIG_FALLBACK = _ENGINE_DEFAULT.parent / "config.py"

ENGINE = Path(os.environ.get("CI_SECURE_ENGINE") or _ENGINE_DEFAULT)


def load_config():
    for candidate in (ENGINE.resolve().parent / "config.py", _CONFIG_FALLBACK):
        if not candidate.is_file():
            continue
        spec = importlib.util.spec_from_file_location(
            "ci_secure_gate_config", candidate)
        if spec is None or spec.loader is None:      # pragma: no cover - defensive
            continue
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module, candidate
    return None, None


try:
    CONFIG, CONFIG_PATH = load_config()
    CONFIG_ERROR = None
except BaseException as _exc:                                 # noqa: BLE001
    CONFIG, CONFIG_PATH, CONFIG_ERROR = None, None, _exc

_TIMEOUT_CEILING = 420
try:
    ENGINE_TIMEOUT_S = int(os.environ.get("CI_SECURE_ENGINE_TIMEOUT_S", "")
                           or _TIMEOUT_CEILING)
except ValueError:
    ENGINE_TIMEOUT_S = _TIMEOUT_CEILING
if not 0 < ENGINE_TIMEOUT_S <= _TIMEOUT_CEILING:
    ENGINE_TIMEOUT_S = _TIMEOUT_CEILING

IMPOSTOR = os.environ.get("CI_SECURE_GH_IMPOSTOR", "").strip().lower()
ENGINE_ARGS = ["--gh-impostor", IMPOSTOR]

STRICT_RAW = os.environ.get("CI_SECURE_GH_STRICT", "0").strip()
STRICT_GH = STRICT_RAW == "1"

GH_CHECK_COMPLETE_PREFIX = "ran:"

GH_LOOKUPS_THAT_ONLY_SUPPRESS = frozenset({"P14.24"})


SUMMARY_LIMIT_BYTES = 900_000


def esc(value: object, *, prop: bool = False) -> str:
    text = str(value).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    if prop:
        text = text.replace(":", "%3A").replace(",", "%2C")
    return text


def flat(value: object) -> str:
    return CONFIG.flatten_scanned(value)


def budget(body: str) -> str:
    if len(body.encode("utf-8")) <= SUMMARY_LIMIT_BYTES:
        return body
    clipped = body.encode("utf-8")[:SUMMARY_LIMIT_BYTES].decode("utf-8", "ignore")
    head, sep, _ = clipped.rpartition("\n")
    return (head if sep else clipped) + "\n\n_(summary truncated; see the step log)_"


def quote(text: str) -> None:
    for line in text.splitlines():
        print(f"engine| {line}", file=sys.stderr)


def fail(message: str) -> int:
    print(f"::error::{esc(message)}")
    return 1


def advisory_requested(argv: list[str]) -> bool:
    return "--advisory" in argv


ADVISORY = advisory_requested(sys.argv[1:])


def main() -> int:
    unknown_args = [a for a in sys.argv[1:] if a != "--advisory"]
    if unknown_args:
        return fail(f"ci-secure gate: unrecognised argument(s) {unknown_args} - "
                    "the gate takes only --advisory")

    if not ENGINE.is_file():
        return fail(
            f"ci-secure engine not found at {ENGINE} - point CI_SECURE_ENGINE at a "
            "checkout's skills/ci-secure/scripts/scan.py. The gate cannot pass "
            "without a verdict (a scan that did not run is not a scan that passed)")

    if CONFIG_ERROR is not None:
        quote("".join(traceback.format_exception(
            type(CONFIG_ERROR), CONFIG_ERROR, CONFIG_ERROR.__traceback__)))
        return fail(
            f"ci-secure rule (config.py) could not be loaded ({CONFIG_ERROR!r}) "
            "- the gate cannot decide what blocks without one")
    if CONFIG is None:
        return fail(
            f"ci-secure rule (config.py) not found beside the engine at "
            f"{ENGINE.parent} nor at {_CONFIG_FALLBACK} - the gate cannot decide "
            "what blocks without one")
    missing = [name for name in
               ("BLOCKING_OUTCOMES", "KNOWN_OUTCOMES", "OUTCOME_MARKS",
                "flatten_scanned", "coverage_is_complete")
               if not hasattr(CONFIG, name)]
    if missing:
        return fail(f"ci-secure rule at {CONFIG_PATH} defines no {', '.join(missing)} "
                    "- engine and gate disagree about what an outcome means")
    if not CONFIG.coverage_is_complete():
        return fail(f"ci-secure rule at {CONFIG_PATH} is incoherent: an outcome that "
                    "blocks or is recognised has no display mark")

    if IMPOSTOR not in ("on", "off"):
        return fail(
            f"CI_SECURE_GH_IMPOSTOR must be 'on' or 'off', not {IMPOSTOR!r} - "
            "'auto' is refused on purpose, because it makes whether the "
            "network-gated check runs depend on the runner image rather than "
            "on this job. An UNSET value is refused for the same reason and "
            "reaches you as this same error: deleting the `env:` block must "
            "not be a way to turn the check off. Set it to 'off' explicitly "
            "if you want it off - that is a DISCLOSED off, reported under "
            "'Network-gated detectors' as a check that did not run, never as "
            "one that passed")

    if STRICT_RAW not in ("0", "1"):
        return fail(
            f"CI_SECURE_GH_STRICT must be '0' or '1', not {STRICT_RAW!r} - a "
            "value like 'true' reads as strict and meant lax, which would mute "
            "the run whose purpose is catching a pin that rots after merge")

    try:
        result = subprocess.run(
            [sys.executable, str(ENGINE), "--root", str(REPO_ROOT), *ENGINE_ARGS],
            capture_output=True, text=True, errors="replace",
            timeout=ENGINE_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return fail(f"ci-secure engine did not finish within {ENGINE_TIMEOUT_S}s - "
                    "the gate cannot pass without a verdict")

    if result.returncode != 0:
        quote(result.stderr[:4000])
        return fail("ci-secure engine failed to run - the gate cannot pass without "
                    "a verdict (a scan that did not run is not a scan that passed)")

    try:
        scan = json.loads(result.stdout)
        score = scan["security_score"]
        facts = score["facts"]
        findings = scan["findings"]
        incomplete = scan["scan_incomplete"]
        dropped = scan["dropped_matches"]
        gh_checks = scan["gh_checks"]
        if not isinstance(facts, list) or not all(isinstance(f, dict) for f in facts):
            raise TypeError(f"facts is not a list of objects: {type(facts).__name__}")
        for f in facts:
            f["outcome"], f["fact_id"], f["evidence"]
    except (ValueError, KeyError, TypeError) as exc:
        quote(result.stdout[:2000])
        return fail(f"ci-secure engine produced no readable verdict ({exc!r}) - "
                    "the gate cannot pass without one")

    degraded = []
    if not scan.get("scanned_workflows"):
        degraded.append("no workflow files were scanned")
    if not facts or not score.get("scored_count"):
        degraded.append("the config-facts layer evaluated nothing")
    if score.get("score") is None:
        degraded.append("the engine returned no score")
    if score.get("reason"):
        degraded.append(str(score["reason"]))
    if not gh_checks:
        degraded.append("the engine reported no network-gated detector status")
    unknown = sorted(str(o) for o in
                     {f["outcome"] for f in facts} - set(CONFIG.KNOWN_OUTCOMES))
    if unknown:
        degraded.append(f"unrecognised fact outcome(s) {unknown} - this gate cannot "
                        "tell whether they are failures")

    failed = [f for f in facts if f["outcome"] in CONFIG.BLOCKING_OUTCOMES]
    unmeasured = [f for f in facts if f["outcome"] == "unmeasured"]

    na = score.get("not_applicable")
    na_note = (f" ({len(na)} not applicable)"
               if isinstance(na, list) and na else "")
    lines = ["## ci-secure", "",
             f"{flat(score.get('passed'))}/{flat(score.get('scored_count'))} facts pass"
             f" of {flat(score.get('applicable_count'))} applicable{na_note}, "
             f"{flat(scan.get('scanned_workflows'))} workflow file(s) scanned", ""]
    if ADVISORY:
        lines += ["> **Advisory mode:** failed facts are reported but do not "
                  "block this build. Every other failure - a crashed engine, "
                  "nothing scanned, an unrecognised outcome, an incomplete scan "
                  "- still does.", ""]
    if score.get("caveat"):
        lines += [f"> {flat(score['caveat'])}", ""]

    unfinished_gh = {k: v for k, v in gh_checks.items()
                     if not str(v).startswith(GH_CHECK_COMPLETE_PREFIX)}
    incomplete_gh = {k: v for k, v in unfinished_gh.items()
                     if k not in GH_LOOKUPS_THAT_ONLY_SUPPRESS}
    lookup_notes = {k: v for k, v in unfinished_gh.items()
                    if k in GH_LOOKUPS_THAT_ONLY_SUPPRESS}
    if incomplete_gh:
        lines += [f"> **Network-gated check(s) did NOT run to completion:** "
                  f"{', '.join(flat(k) for k in sorted(incomplete_gh))}. "
                  "This scan does not cover what they would have checked.", ""]

    for f in facts:
        mark = CONFIG.OUTCOME_MARKS.get(
            f["outcome"], f"**{flat(f['outcome']).upper()}**")
        lines.append(f"- {mark} `{flat(f['fact_id'])}` - {flat(f['evidence'])}")
    if findings:
        lines += ["", "### Findings (surfaced, non-blocking)", ""]
        for f in findings:
            loc = f"{flat(f.get('workflow_file', '?'))}:{flat(f.get('line', '?'))}"
            lines.append(f"- {flat(f.get('severity', '?'))} `{flat(f.get('pattern', '?'))}` "
                         f"{flat(f.get('title', ''))} ({loc})")
            props = [f"file={esc(f.get('workflow_file', ''), prop=True)}"]
            if f.get("line") is not None:
                props.append(f"line={esc(f['line'], prop=True)}")
            print(f"::warning {','.join(props)}::"
                  f"ci-secure {esc(f.get('severity', '?'))} {esc(f.get('pattern', '?'))}: "
                  f"{esc(f.get('title', ''))}")
    lines += ["", "### Network-gated detectors", ""]
    lines += [f"- `{flat(k)}`: {flat(v)}" for k, v in sorted(gh_checks.items())]
    for f in unmeasured:
        print(f"::warning::ci-secure fact unmeasured: {esc(f['fact_id'])} - {esc(f['evidence'])}")
    if not STRICT_GH:
        for name, status in sorted(incomplete_gh.items()):
            print(f"::warning::ci-secure network-gated check {esc(name)} did not "
                  f"complete: {esc(status)} - this scan does not cover it")
    for name, status in sorted(lookup_notes.items()):
        print(f"::notice::ci-secure {esc(name)} release-immutability lookup did "
              f"not fully run: {esc(status)} - every finding it would have "
              f"judged is still reported")
    if incomplete:
        lines += ["", f"### Coverage gaps: {flat(incomplete)}"]

    body = "\n".join(lines)
    print(body)

    red = False
    for reason in degraded:
        fail(f"ci-secure produced no usable verdict: {reason}")
        red = True
    if incomplete:
        fail(f"ci-secure scan incomplete: {incomplete} - a skipped workflow shown "
             "as clean is a false negative")
        red = True
    if dropped:
        fail(f"ci-secure dropped {len(dropped)} match(es) it could not anchor to a "
             f"line: {dropped} - a finding the detector produced and discarded is a "
             "false negative")
        red = True
    for f in failed:
        if ADVISORY:
            print(f"::warning::ci-secure fact failed (advisory, not blocking): "
                  f"{esc(f['fact_id'])} - {esc(f['evidence'])}")
            continue
        fail(f"ci-secure fact failed: {f['fact_id']} - {f['evidence']}")
        red = True
    if STRICT_GH:
        for name, status in sorted(incomplete_gh.items()):
            fail(f"ci-secure network-gated check {name} did not complete: {status} "
                 "- this run requires complete coverage, and a check that could "
                 "not finish is not a check that passed")
            red = True

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        try:
            with open(summary, "a", encoding="utf-8") as fh:
                fh.write(budget(body) + "\n")
        except OSError as exc:
            print(f"::warning::could not write the job summary ({exc!r}); the "
                  "findings above are in the step log")
    return 1 if red else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except BaseException as exc:                              # noqa: BLE001
        traceback.print_exc()
        sys.exit(fail(f"ci-secure gate crashed ({exc!r}) - the gate cannot pass "
                      "without a verdict"))
