"""The scored security config facts and the security score.

ci-secure owns the security component of the CI Score. The ten attack vectors
stay findings-only and never enter this number (several detectors are lexical,
and a public penalty would grade strangers down on unconfirmed matches).
What IS scored are deterministic, self-verifiable configuration facts — the
same "config facts, pass/fail, no judgment calls" shape ci-score uses.

DISJOINTNESS IS A CONSTRAINT TO ENFORCE, NOT ASSUME. Every fact here
must be disjoint from ci-score's shipped registry: one YAML edit must never
move a ci-score check and a fact here at the same time. The census lives in
`references/security-facts.md` and is pinned by test against a frozen manifest
of ci-score's check ids. The one near-collision the review found is handled by
construction: ci-score's `ci.security.scoped-id-token` owns `id-token:` scoping,
so the per-job-scoping fact here covers permissions OTHER than `id-token` only.

THE FACTS

  F1 sec.permissions.workflow-declares    every workflow declares `permissions:`
                                          (top level, or on every job)
  F2 sec.permissions.write-scoped         no workflow-level WRITE permission
                                          other than `id-token` (writes belong
                                          on jobs; `write-all` fails)
  F3 sec.codeowners.workflows             a CODEOWNERS entry covers
                                          `.github/workflows/` and the default
                                          branch requires review from Code
                                          Owners (API-gated once covered)
  F4 sec.trigger.fork-code-uncleared      no untrusted-trigger workflow checks
                                          out the attacker's head ref
  F5 sec.secrets.no-blanket-inherit       no reusable-workflow call passes
                                          `secrets: inherit`
  F6 sec.checkout.credentials-scoped      on untrusted-trigger workflows, every
                                          checkout sets persist-credentials:
                                          false
  F7 sec.required-checks.skippable        every required status check is
                                          produced by an always-running job with
                                          a proved verdict when aggregating (API-gated)
  F8 sec.fork-approval.effective          fork-PR CI approval gates more than
                                          accounts new to GitHub (API-gated)
  F9 sec.gate.test-failure-fatal          no job that runs the test/lint suite
                                          swallows its own exit code (n/a when
                                          no workflow runs one)
  F10 sec.deps.update-cooldown            Dependabot / Renovate wait >= 3 days
                                          before proposing a fresh release
                                          (n/a when neither is configured)
  F11 sec.environments.branch-restricted  every deployment environment accepts
                                          only refs a non-admin push
                                          credential can neither create nor
                                          move, or requires a reviewer
                                          (API-gated)
  F12 sec.environments.approval-holds     every environment with reviewers
                                          blocks self-review (API-gated)
  F13 sec.secrets.environment-scoped      no repository or organisation
                                          secret is readable from any branch
                                          (API-gated)
  F14 sec.default-branch.review-required  the default branch needs a pull
                                          request with >= 1 approval that a
                                          new push dismisses or re-asks
                                          (API-gated)

F7, F8, F11, F12, F13 and F14 read the GitHub API, not workflow YAML, so they are
TOKEN-GATED: no
repo or no token means UNMEASURED with the reason stated — the same contract
the impostor-SHA vector keeps. They are never a pass for being unreadable and
never a fail for it either. F3 joins them once a CODEOWNERS rule covers
workflows: CODEOWNERS only REQUESTS an owner's review, and whether the default
branch REQUIRES it (a ruleset or classic branch protection) is an API fact
under the same contract. A missing or non-covering CODEOWNERS still fails from
the files alone, with no API call.

F4 replaces "has a dangerous trigger", which is true of 84% of the repos
measured during development and so discriminates nobody. The tiering is deliberate and keeps the
findings-only rule intact: a bare untrusted trigger is ignored (too common to
mean anything); a trigger plus a checkout of the attacker's head FAILS THIS FACT
(the fork-code detector cannot clear the trigger as inert); the full chain —
trigger + head checkout + execution — is the P14.9 FINDING, which stays out of
this number. P14.9's own docstring reserves the middle tier for exactly this
fact ("the bare trigger without the head checkout ... belongs to the scored
config checks").

WHAT IS NEVER A SILENT PASS. Facts F1/F2/F4/F5/F6/F7/F9 are universal claims
over
every workflow file, so ANY unscannable workflow (`scan_incomplete`) forces
them to UNMEASURED — no pass, no fail, a stated reason, and they stay in the
applicable count as a visible coverage gap (the same shape ci-speedup's
speed_score uses). F3 and F10 read repo files and F8 a repository setting,
not workflow YAML, and none of them is affected. F10 has its own unmeasured
state: an update config this scan cannot parse (a Renovate config with
comments, say) is never a pass and never a fail.

THE REGISTERED SCORE — MACHINE-ONLY. This aggregate is NEVER rendered in the
report (report.py prohibits it and tests/verify_report.py fails a report that
shows one); it exists so ci-advisor can blend the three engines. Readers get
the pass/fail fact rows instead. `security_score = 100 x passed / scored`, no
weights, no partial credit — registered before any calibration run (never-tune), with the
constants emitted alongside the number so a disputed score is checkable
without reading this source.
"""
from __future__ import annotations

import importlib.util
import itertools
import json
import logging
import re
import shlex
import sys
from functools import lru_cache
from pathlib import Path
from types import ModuleType
from typing import Any, Iterator
from urllib.parse import quote

REGISTERED = "2026-08-03"

_log = logging.getLogger(__name__)


def _load_sibling(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _scan() -> ModuleType:
    """Load THIS skill's scan module by file location.

    A bare `import scan` resolves against whichever `scan.py` won the
    interpreter's path race — under the repo-wide pytest several skills ship
    colliding module names (the failure `tests/_scan_import.py` documents).
    Loading by location is deterministic everywhere: script, subprocess, test.
    """
    if "ci_secure_scan" in sys.modules:
        return sys.modules["ci_secure_scan"]
    here = Path(__file__).resolve().parent
    saved = {n: sys.modules.get(n) for n in ("config", "gh_utils")}
    try:
        _load_sibling("config", here / "config.py")
        _load_sibling("gh_utils", here / "gh_utils.py")
        return _load_sibling("ci_secure_scan", here / "scan.py")
    finally:
        for n, mod in saved.items():
            if mod is not None:
                sys.modules[n] = mod
            else:
                sys.modules.pop(n, None)


@lru_cache(maxsize=1)
def _gh_utils() -> ModuleType:
    """This skill's `gh_utils`, loaded by location for the same reason `_scan`
    is: the module name collides across the skills in this repository.

    Cached because re-executing the module also resets `check_prereqs`'s own
    cache, so each API-gated fact was spawning its own `gh auth status` and, on
    an unauthenticated run, logging its own ERROR line for a state the caller
    has already handled.
    """
    here = Path(__file__).resolve().parent
    return _load_sibling("gh_utils", here / "gh_utils.py")


_CODEOWNERS_CANDIDATES = (
    Path(".github/CODEOWNERS"),
    Path("CODEOWNERS"),
    Path("docs/CODEOWNERS"),
)
_WORKFLOWS_CODEOWNER_PATTERNS = (
    r"^\s*/?\.github/workflows"
    r"(?:/(?:\*{1,2}(?:/\*{1,2})?(?:\.[A-Za-z0-9_-]+)?)?)?(?:\s|$)",
    r"^\s*/?\.github/\*\*(?:\s|$)",
    r"^\s*/?\.github/?(?:\s|$)",
    r"^\s*\*(?:\s|$)",
)

_CODEOWNERS_OWNER = re.compile(
    r"(?:^|\s)(?:@[A-Za-z0-9][A-Za-z0-9._/-]*"
    r"|[^@\s]+@[^@\s]+\.[A-Za-z]{2,})(?=\s|$)"
)

_WORKFLOWS_NARROW = re.compile(r"^\s*/?\.github/workflows/(\S+)")


def _names_existing_workflow(root: Path, subpath: str) -> bool:
    """True only if a narrow rule fragment under `.github/workflows/` matches a
    workflow file that ACTUALLY EXISTS — a literal filename or a restricted
    glob (`*release*.yml`).

    An ownerless narrow rule removes coverage only from a workflow that is
    really there. A STALE entry for a since-deleted file (a common CODEOWNERS
    residue) matches nothing, so it strips ownership from nothing and must not
    be read as "a workflow merges with no reviewer" — that would fail a repo
    whose every actual workflow is covered.
    """
    wf_dir = root / ".github" / "workflows"
    try:
        if any(ch in subpath for ch in "*?["):
            return any(wf_dir.glob(subpath))
        return (wf_dir / subpath).is_file()
    except (OSError, ValueError):
        return False


def _codeowners_covers_workflows(root: Path) -> tuple[str, str]:
    """(outcome, evidence) where outcome is pass / fail / unmeasured.

    THREE states, not two. "I could not read the file" is not the same claim as
    "this repo has no rule covering workflows", and returning a bare False for
    it scored a repo down for an unreadable directory or a mis-encoded file.
    Anything that stops the check from resolving comes back UNMEASURED — the
    same semantics the workflow-scoped facts use for a scan gap.
    """
    found: Path | None = None
    try:
        for candidate in _CODEOWNERS_CANDIDATES:
            if (root / candidate).is_file():
                found = root / candidate
                break
    except OSError as exc:
        return "unmeasured", ("unmeasured: could not look for a CODEOWNERS "
                              f"file ({exc})")
    if found is None:
        return "fail", ("no CODEOWNERS file at .github/CODEOWNERS, CODEOWNERS, "
                        "or docs/CODEOWNERS, so workflow changes merge with "
                        "the same approvals as any other change")
    rel = str(found.relative_to(root))
    try:
        text = found.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        return "unmeasured", (f"unmeasured: `{rel}` could not be read as "
                              f"UTF-8 text ({exc}), so whether it covers "
                              "`.github/workflows/` is unknown")
    covered_by_dir: bool | None = None
    exempted: set[str] = set()
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0]
        dir_match = None
        for pat in _WORKFLOWS_CODEOWNER_PATTERNS:
            dir_match = re.match(pat, line)
            if dir_match is not None:
                break
        if dir_match is not None:
            covered_by_dir = bool(_CODEOWNERS_OWNER.search(line[dir_match.end():]))
            exempted.clear()
            continue
        narrow = _WORKFLOWS_NARROW.match(line)
        if narrow is not None:
            path = narrow.group(1)
            if _CODEOWNERS_OWNER.search(line[narrow.end():]):
                exempted.discard(path)
            elif _names_existing_workflow(root, path):
                exempted.add(path)
    if covered_by_dir and exempted:
        sample = sorted(exempted)[0]
        return "fail", (
            f"`{rel}` names a default owner for `.github/workflows/`, but a "
            f"later ownerless rule strips the owner from "
            f"`.github/workflows/{sample}`, so that workflow merges with no "
            "assigned reviewer")
    if covered_by_dir:
        return "pass", f"`{rel}` covers `.github/workflows/`"
    if covered_by_dir is False:
        return "fail", (f"`{rel}` matches `.github/workflows/` but names no "
                        "owner, so the rule assigns no reviewer")
    return "fail", (f"`{rel}` has no entry covering `.github/workflows/`")



def _write_scopes_at_workflow_level(doc: dict) -> list[str]:
    """Permission scopes granted WRITE at workflow level, excluding id-token.

    `id-token` is excluded BY CONSTRUCTION: ci-score's
    `ci.security.scoped-id-token` owns that scope, and including it here would
    let one YAML edit move both numbers — the disjointness this module forbids.
    `write-all` fails on its own (it grants every scope, id-token included,
    but the edit that fixes it is not the edit scoped-id-token asks for).
    """
    perms = doc.get("permissions")
    if isinstance(perms, str):
        return ["write-all"] if perms.strip() == "write-all" else []
    if not isinstance(perms, dict):
        return []
    return sorted(
        str(scope) for scope, level in perms.items()
        if str(scope) != "id-token" and str(level).strip() == "write"
    )


def _jobs(doc: dict) -> Iterator[tuple[str, dict]]:
    jobs = doc.get("jobs")
    if not isinstance(jobs, dict):
        return
    for name, job in jobs.items():
        if isinstance(job, dict):
            yield str(name), job


def _write_grant_phrase(scopes: list[str]) -> str:
    """How to say a workflow-level write grant in evidence.

    `permissions: write-all` is a shorthand scalar covering every scope, not a
    scope named "write-all" — running it through the per-scope formatter
    printed the nonsense "write-all: write".
    """
    if scopes == ["write-all"]:
        return "`write-all` (every scope)"
    return ", ".join(f"{s}: write" for s in scopes)


def _safe_path(rel: str) -> str:
    """Neutralize an attacker-controlled scanned FILENAME before it is embedded
    in an evidence string.

    Workflow files live at repo-controlled paths, and a filename may legally
    carry backticks or (pathologically) whitespace. These evidence strings land
    in a markdown table cell whose renderer (`report.py:_cell`) collapses
    whitespace and escapes pipes but — by design — leaves backticks alone, since
    the fact-description column uses them for inline code. A raw backtick from a
    filename would unbalance that cell's inline-code spans. Collapsing whitespace
    and swapping the backtick keeps a hostile filename from disturbing the cell,
    the same neutralization the finding bullets apply via `report.py`'s
    `_flatten_scanned`. Structural forgery is already blocked by `_cell`; this
    closes the cosmetic residual so the invariant holds end to end.
    """
    return " ".join(rel.split()).replace("`", "'")


def _capped(items: list[str], cap: int, sep: str = "; ") -> str:
    """Join at most ``cap`` items and say how many were left out.

    A bare "…" told the reader there were more offenders without telling them
    how many — 6 and 60 rendered identically, and a reader cannot size the work
    from an ellipsis.
    """
    shown = sep.join(items[:cap])
    extra = len(items) - cap
    return shown + (f" — and {extra} more" if extra > 0 else "")


def _is_permissions_grant(value: object) -> bool:
    """True only for a value GitHub actually reads as a permissions grant.

    A mapping (empty included — `permissions: {}` explicitly grants nothing,
    which IS a declaration) or one of the two shorthand strings. Everything
    else — most importantly a NULL value, which GitHub treats as omitted so the
    broad default token survives, but equally a typo'd scalar the workflow
    schema rejects outright — is not a declaration and must not earn the fact.
    """
    if isinstance(value, dict):
        return True
    return isinstance(value, str) and value.strip() in ("read-all", "write-all")


def _declares_permissions(doc: dict) -> bool:
    return _permissions_gap(doc) is None


def _permissions_gap(doc: dict) -> str | None:
    """Why this workflow does not declare permissions, or None if it does.

    `permissions:` with a NULL value is treated by GitHub as omitted —
    the workflow keeps the broad default token. Key-presence alone is the naive
    check the skill's own p14_3_null_perms fixture warns about. The rule is the
    same at BOTH levels: a job whose `permissions:` key carries no real grant is
    as undeclared as a workflow's, so presence never suffices.

    The reason is returned rather than a bare False because "no `permissions:`
    block" was printed for files that plainly HAVE one — a reader who opens the
    file sees the key and stops believing the report.
    """
    top = doc.get("permissions")
    if _is_permissions_grant(top):
        return None
    jobs = list(_jobs(doc))
    ungranted = [n for n, job in jobs
                 if not _is_permissions_grant(job.get("permissions"))]
    if jobs and not ungranted:
        return None
    if "permissions" in doc:
        if top is None:
            return "`permissions:` has no value, which GitHub reads as omitted"
        return f"`permissions:` value `{top}` is not a valid grant"
    if not jobs:
        return "no `permissions:` block, and no jobs to carry one"
    if len(ungranted) < len(jobs):
        return ("no workflow-level `permissions:`, and not on every job "
                "(missing on " + _capped(ungranted, 3, ", ") + ")")
    return "no `permissions:` block"


def _blanket_inherit_jobs(doc: dict) -> list[str]:
    return [name for name, job in _jobs(doc)
            if isinstance(job.get("uses"), str)
            and str(job.get("secrets")).strip() == "inherit"]


def _untrusted_triggers_of(scan: ModuleType, doc: dict) -> set[str]:
    on_node = scan._get_on_node(doc)
    names = set(scan._on_trigger_names(on_node)) if on_node is not None else set()
    return names & scan._UNTRUSTED_TRIGGERS


def _jobs_checking_out_attacker_head(scan: ModuleType, doc: dict) -> list[str]:
    """Jobs that check out the attacker's head ref — WITHOUT requiring the
    execution leg. Execution is P14.9's finding; the checkout alone is what
    makes the trigger impossible to clear as inert, which is this fact's tier."""
    out = []
    for name, job in _jobs(doc):
        for step in _scan()._job_steps(job):
            uses = step.get("uses")
            if not (isinstance(uses, str) and uses.startswith("actions/checkout")):
                continue
            with_block = step.get("with")
            if isinstance(with_block, dict) and any(
                scan._attacker_head_ref(with_block.get(k))
                for k in ("ref", "repository")
            ):
                out.append(name)
                break
    return out


_CREDS_SCOPED_INERT_TRIGGERS = frozenset({"fork", "watch"})


def _unpersisted_checkout_violations(doc: dict) -> list[str]:
    """On an untrusted-trigger workflow, every checkout must set
    persist-credentials: false — GitHub's DEFAULT is to persist the token into
    .git/config, where attacker-influenced later steps can read it."""
    out = []
    for name, job in _jobs(doc):
        for step in _scan()._job_steps(job):
            uses = step.get("uses")
            if not (isinstance(uses, str) and uses.startswith("actions/checkout")):
                continue
            with_block = step.get("with")
            persist = (with_block or {}).get("persist-credentials") \
                if isinstance(with_block, dict) else None
            if str(persist).strip().lower() != "false":
                out.append(name)
                break
    return out


_VERIFICATION_CMDS = (
    r"pytest\b", r"py\.test\b", r"\btox\b", r"\bnox\b", r"pre-commit\s+run\b",
    r"\b(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?(?:test|lint|typecheck|check)\b",
    r"\bnpx\s+(?:jest|vitest|eslint|playwright|tsc)\b",
    r"\b(?:jest|vitest|mocha|karma)\b",
    r"\bplaywright\s+test\b", r"\bcypress\s+run\b",
    r"\bgo\s+(?:test|vet)\b", r"\bgolangci-lint\s+run\b",
    r"\bcargo\s+(?:test|clippy)\b",
    r"\bmvnw?\b[^|&;]*\s(?:test|verify)\b",
    r"\bgradlew?\b[^|&;]*\s(?:test|check)\b",
    r"\bdotnet\s+test\b", r"\bswift\s+test\b", r"\bctest\b",
    r"\bbazel\s+test\b",
    r"\b(?:bundle\s+exec\s+)?(?:rspec|rubocop)\b",
    r"\brake\s+(?:test|spec)\b",
    r"\bphpunit\b", r"\bcomposer\s+(?:test|lint)\b",
    r"\bmake\s+[^|&;]*\b(?:test|tests|lint|check|checks|verify)\b",
    r"\b(?:ruff|flake8|pylint|mypy|pyright|eslint|stylelint|shellcheck|"
    r"hadolint|actionlint|tflint)\b",
    r"\bblack\b[^|&;]*--check\b",
)
_VERIFICATION_RE = re.compile("|".join(_VERIFICATION_CMDS))

_MENTIONS_BUT_DOES_NOT_RUN = re.compile(
    r"\b(?:pip3?|uv|pipx|npm|pnpm|yarn|bun|apt|apt-get|brew|gem|go|cargo|"
    r"dotnet|conda|poetry|asdf)\s+(?:pip\s+)?(?:install|add|get|i)\b"
    r"|\bnpx\s+\S+\s+install\b"
    r"|\b(?:playwright|puppeteer|cypress)\s+install\b"
    r"|\b(?:cat|echo|ls|rm|cp|mv|head|tail|touch|grep|sed|awk|which|"
    r"printf)\b")

_SHELL_KEYWORDS = (r"if", r"then", r"else", r"elif", r"do", r"while",
                   r"until", r"!")
_COMMAND_PREFIXES = _SHELL_KEYWORDS + (
    r"[A-Za-z_][A-Za-z0-9_]*=\S*",
    r"sudo(?:\s+-\S+)*", r"command", r"exec", r"nice(?:\s+-n\s*-?\d+)?",
    r"env(?:\s+[A-Za-z_][A-Za-z0-9_]*=\S*)*",
    r"time", r"timeout\s+\S+", r"xvfb-run(?:\s+-a)?", r"retry(?:\s+-\S+)*",
    r"(?:python3?|py)\s+-m", r"poetry\s+run", r"pipenv\s+run",
    r"(?:uv|pdm|hatch|rye)\s+run", r"conda\s+run(?:\s+-n\s+\S+)?",
    r"(?:pnpm|npm)\s+exec", r"yarn\s+dlx", r"bun\s+x",
)
_SEGMENT_LEAD = re.compile(r"^\s*(?:(?:%s)\s+)*" % "|".join(_COMMAND_PREFIXES))
_PATH_PREFIX = re.compile(r"^(?:\.{0,2}/)?(?:[\w.-]+/)*")


def _command_head(segment: str) -> str:
    """The segment reduced to the command it actually runs."""
    head = segment[_SEGMENT_LEAD.match(segment).end():]
    return head[_PATH_PREFIX.match(head).end():]

_SWALLOW_OR_TRUE = re.compile(
    r"\|\|\s*(?:(?:/(?:usr/)?bin/)?true\b|exit\s+0\b"
    r"|:(?=\s*(?:$|[;&|)}#])))")
_SWALLOW_OR_ECHO = re.compile(r"\|\|\s*echo\b")
_EXIT_ZERO = re.compile(r"(?:^|;)\s*exit\s+0\s*(?:#.*)?$")
_RELAX_ERREXIT = re.compile(r"^set\s+\+[a-z]*e[a-z]*\b")
_RERAISES_STATUS = re.compile(
    r"""\$\?|\bexit\s+(?:[1-9]|\$|["']\$)""")
_RESTORES_ERREXIT = re.compile(r"^set\s+-[a-z]*e[a-z]*\b")


_SEGMENT_SPLIT = re.compile(r"\|\||&&|[;|]")


_REPORTS_ONLY = re.compile(r"^(?:echo|printf)\b")


def _reraises_status(text: str) -> bool:
    """Whether any COMMAND in this text re-raises a failure."""
    return any(_RERAISES_STATUS.search(seg)
               for seg in _SEGMENT_SPLIT.split(text)
               if not _REPORTS_ONLY.match(_command_head(seg)))


def _runs_verification_suite(line: str) -> bool:
    """True when one COMMAND on this line runs a suite.

    Segment by segment, because a line is usually several commands: the
    `echo` in `go test ./... || echo failed` must not clear the `go test`
    beside it, and the `tox.ini` in `cat tox.ini` must not be read as a run
    just because the line also ends in `|| true`.
    """
    return any(_VERIFICATION_RE.match(_command_head(part))
               and not _MENTIONS_BUT_DOES_NOT_RUN.search(part)
               for part in _SEGMENT_SPLIT.split(line))


def _block_runs_verification_suite(run: str) -> bool:
    """Whether ANY executable line of a `run:` block runs a suite.

    Line by line, never over the joined text: the exclusions above are
    line-scoped, so an `echo` on one line would otherwise clear the `pytest`
    on the next.
    """
    return any(_runs_verification_suite(ln) for ln in _code_lines(run))


def _code_lines(run: str) -> list[str]:
    """Executable lines of a `run:` block — comments, blanks and here-doc
    bodies dropped.

    A here-doc body is TEXT ON ITS WAY TO A FILE, not shell the step runs:
    `cat > run.sh <<'EOF' … pytest -q || true … EOF` writes a wrapper script,
    and reading its body as executable failed the fact on a job whose own
    suite is perfectly fatal — the false accusation this fact's scope rules
    out. The opener line itself stays (it is a real command); the body and its
    closing delimiter go. Delimiter recognition is the scan module's, quote
    aware and `<<<`-safe, rather than a second regex here that could drift
    from it.
    """
    delimiter = _scan()._heredoc_delimiter
    lines: list[str] = []
    ends: str | None = None
    for raw in run.splitlines():
        line = raw.strip()
        if ends is not None:
            if line == ends:
                ends = None
            continue
        if not line or line.startswith("#"):
            continue
        lines.append(line)
        ends = delimiter(line)
    return lines


_NO_ERREXIT_SHELLS = frozenset({"pwsh", "powershell", "cmd"})


def _defaults_shell(node: dict) -> str | None:
    """The `defaults.run.shell` of a job or workflow mapping, if declared."""
    defaults = node.get("defaults")
    if isinstance(defaults, dict) and isinstance(defaults.get("run"), dict):
        shell = defaults["run"].get("shell")
        if isinstance(shell, str) and shell.strip():
            return shell
    return None


def _exit_zero_can_swallow(step: dict, job: dict, doc: dict) -> bool:
    """Whether this step's effective shell lets a trailing `exit 0` run.

    Resolution order is GitHub's: the step's `shell:`, then the job's
    `defaults.run.shell`, then the workflow's, then the runner default —
    `pwsh` on a `windows-*` runner, `bash -e` everywhere else. An
    expression or an unrecognised value resolves to errexit-bearing
    (see `_NO_ERREXIT_SHELLS` above).
    """
    raw = step.get("shell")
    shell = (raw if isinstance(raw, str) and raw.strip()
             else _defaults_shell(job) or _defaults_shell(doc))
    if shell:
        return shell.strip().split()[0].lower() in _NO_ERREXIT_SHELLS
    runs_on = job.get("runs-on")
    text = " ".join(str(r) for r in runs_on)         if isinstance(runs_on, list) else str(runs_on)
    return "${{" not in text and "windows" in text.lower()


def _restored_before_the_suite_on_one_line(line: str) -> bool:
    """`set -e` sits between the `set +e` and the suite, all on one line."""
    segments = _SEGMENT_SPLIT.split(line)
    suite_at = next(
        (k for k, seg in enumerate(segments)
         if _VERIFICATION_RE.match(_command_head(seg))
         and not _MENTIONS_BUT_DOES_NOT_RUN.search(seg)), None)
    if suite_at is None:
        return False
    return any(_RESTORES_ERREXIT.match(seg.strip())
               for seg in segments[:suite_at])


def _swallow_reason(run: str, exit_zero_live: bool = True) -> str | None:
    """How this block swallows its suite's exit code, or None if it does not.

    Scoped to the SUITE line: `grep … || true` sitting beside `pytest` swallows
    the grep, not the tests, and failing the fact on it would be a false
    accusation about a shape that is usually correct.

    ``exit_zero_live`` is `_exit_zero_can_swallow`'s verdict for the step
    this block came from: the trailing-`exit 0` arm may only fire where the
    shell would actually reach that `exit 0` after a failure.
    """
    code = _code_lines(run)
    suite_at = [i for i, ln in enumerate(code) if _runs_verification_suite(ln)]
    if not suite_at:
        return None

    def rescued_from(index: int) -> bool:
        return any(_reraises_status(ln) for ln in code[index:])

    for i in suite_at:
        line = code[i]
        for pattern, shown in ((_SWALLOW_OR_TRUE, None),
                               (_SWALLOW_OR_ECHO, "|| echo")):
            match = pattern.search(line)
            if not match:
                continue
            shown = shown or re.sub(r"\s+", " ", match.group(0).strip())
            if _reraises_status(line[match.end():]):
                continue
            if rescued_from(i + 1):
                continue
            return shown

    last = code[-1]
    zero = _EXIT_ZERO.search(last) if exit_zero_live else None
    if zero and (suite_at[0] < len(code) - 1
                 or _runs_verification_suite(last[:zero.start()])):
        return "exit 0"

    for i, line in enumerate(code):
        if not _RELAX_ERREXIT.match(line):
            continue
        after = [j for j in suite_at if j >= i]
        if not after or _reraises_status(line) or rescued_from(i + 1):
            continue
        if after[0] == i and _restored_before_the_suite_on_one_line(line):
            continue
        if any(_RESTORES_ERREXIT.match(ln) for ln in code[i + 1:after[0]]):
            continue
        return "set +e"
    return None


def _continue_on_error_is_literally_true(node: dict) -> bool:
    """A literal `true` only.

    `continue-on-error: ${{ matrix.experimental }}` is true on some matrix legs
    and false on others, and the YAML cannot say which — an expression is
    therefore not judged. GitHub also accepts the quoted string, which parses
    as a str and means the same thing, so that counts.
    """
    value = node.get("continue-on-error")
    return value is True or (isinstance(value, str)
                             and value.strip().lower() == "true")


_GATE_TRIGGERS = frozenset({"pull_request", "pull_request_target", "push",
                            "merge_group", "workflow_call"})


def _can_report_on_a_pull_request(doc: dict) -> bool:
    """Whether this workflow's jobs can report a check on a pull request.

    F9's claim is about a MERGE GATE that reports green whatever the tests
    did, so it only holds where a gate exists. A workflow that runs on a
    schedule, or only when a human dispatches it, reports on no pull request:
    a deliberately tolerant nightly lint or a manual smoke job is a different
    — and usually correct — configuration, and failing it would be exactly
    the false accusation this fact's scope statement rules out.

    An `on:` block this scanner cannot read stays IN scope. Dropping it would
    turn an unreadable trigger into a silent pass, which is the one direction
    this engine never trades away.
    """
    on = _on_mapping(doc)
    if on is None:
        return True
    return bool({str(k) for k in on} & _GATE_TRIGGERS)


_DISCARDS_A_STATUS = re.compile(
    r"\|\|\s*(?:(?:/(?:usr/)?bin/)?true\b|exit\s+0\b"
    r"|:(?=\s*(?:$|[;&|)}]))|echo\b)"
    r"|(?:^|;)\s*exit\s+0\s*(?:#.*)?$|^set\s+\+[a-z]*e[a-z]*\b",
    re.MULTILINE)


def _discards_a_status(run: str) -> bool:
    """Any swallow shape at all, whatever the command is.

    Deliberately NOT scoped to the allowlist. It answers a different question
    from `_swallow_reason`: not "is a suite being swallowed here" but "is
    something being swallowed here that this scan cannot identify" — which is
    what separates a coverage gap from a repository with nothing to check.
    """
    return any(_DISCARDS_A_STATUS.search(ln) for ln in _code_lines(run))


def _suite_failure_swallowed(rel: str,
                             doc: dict) -> tuple[list[str], bool, list[str]]:
    """(offences, whether a suite ran at all, unidentifiable discards).

    The third value is the honest-uncertainty channel. A `run:` line the
    allowlist does not recognise which throws its exit code away — the
    `bash ci/test.sh || true` shape — has two opposite readings, a swallowed
    suite and a tolerated cleanup, and the YAML settles neither. What it is
    NOT is "there is nothing here to check": that verdict asserts no coverage
    gap exists, on the one shape where one demonstrably does.
    """
    offences: list[str] = []
    unidentified: list[str] = []
    saw_suite = False
    if not _can_report_on_a_pull_request(doc):
        return offences, saw_suite, unidentified
    for job_name, job in _jobs(doc):
        job_runs_suite = False
        for job_step in _scan()._iter_job_steps(job):
            step, position = job_step.step, job_step.label
            run = step.get("run")
            if not isinstance(run, str):
                continue
            group_coe = job_step.group_continue_on_error
            if not _block_runs_verification_suite(run):
                if _discards_a_status(run) or group_coe or \
                        _continue_on_error_is_literally_true(step):
                    unidentified.append(
                        f"{rel}: job `{job_name}` step {position}")
                continue
            job_runs_suite = saw_suite = True
            where = f"{rel}: job `{job_name}` step {position}"
            label = step.get("name")
            if isinstance(label, str) and label.strip():
                where += f" (`{label.strip()}`)"
            if _continue_on_error_is_literally_true(step):
                offences.append(f"{where} — `continue-on-error: true`")
                continue
            if group_coe:
                offences.append(f"{where} — group-level "
                                "`continue-on-error: true`")
                continue
            reason = _swallow_reason(
                run, exit_zero_live=_exit_zero_can_swallow(step, job, doc))
            if reason:
                offences.append(f"{where} — `{reason}`")
        if job_runs_suite and _continue_on_error_is_literally_true(job):
            offences.append(f"{rel}: job `{job_name}` — job-level "
                            "`continue-on-error: true`")
    return offences, saw_suite, unidentified



_NEVER_SKIPS = {
    "always()",
    "always()||cancelled()",
}
_NEVER_SKIPS_WITHOUT_NEEDS = {
    "success()",
    "!cancelled()",
    "true",
    "success()||failure()",
    "failure()||success()",
    "success()||failure()||cancelled()",
}
_CONSTANT_TRUE_RE = re.compile(r"^(?:true|(?P<a>'[^']*'|\"[^\"]*\"|\d+)==(?P=a))$")
_EXPRESSION_RE = re.compile(r"\$\{\{")
_EXPRESSION_WRAPPER_RE = re.compile(r"^\$\{\{(.*)\}\}$", re.S)


def _normalise_condition(condition: str) -> str:
    """`condition` with its `${{ }}` wrapper and all whitespace removed.

    `if: ${{ always() }}` is the spelling GitHub's own documentation shows, and
    `success()||failure()` is written both with and without spaces. Comparing
    the raw text made those false REDS against repositories that implemented
    the recommended fix correctly.
    """
    text = condition.strip()
    wrapped = _EXPRESSION_WRAPPER_RE.match(text)
    if wrapped:
        text = wrapped.group(1).strip()
    return "".join(text.split())


def _never_skips(condition: str, has_needs: bool = True) -> bool:
    text = _normalise_condition(condition)
    if text in _NEVER_SKIPS:
        return True
    if has_needs:
        return False
    return text in _NEVER_SKIPS_WITHOUT_NEEDS or bool(
        _CONSTANT_TRUE_RE.match(text))


def _condition_text(job: dict) -> str | None:
    cond = job.get("if")
    if cond is None or isinstance(cond, (dict, list)):
        return None
    text = ("true" if cond is True else "false" if cond is False
            else " ".join(str(cond).split()))
    return text or None


def _needs_of(job: dict) -> list[str]:
    needs = job.get("needs")
    if isinstance(needs, str):
        return [needs]
    if isinstance(needs, list):
        return [str(n) for n in needs if isinstance(n, (str, int))]
    return []


def _remember(memo: dict[str, str | None], key: str,
              answer: str | None) -> str | None:
    """Cache an answer that depends only on the job, and return it."""
    memo[key] = answer
    return answer


class _Unknown(str):
    """A skip answer the scan could not determine, carrying its reason.

    A subclass of `str` so it reads like the reason strings beside it, and a
    distinct TYPE so "I don't know" can never be mistaken for either "always
    runs" (`None`) or "can skip" (a plain reason). It used to be the former,
    which is the direction that hides a defect.
    """


def _skip_path(jobs: dict[str, dict], key: str,
               seen: frozenset[str] = frozenset(),
               memo: dict[str, str | None] | None = None) -> str | None:
    """Why this job can be skipped, `None` if it always runs, or `_Unknown`.

    Two ways a job skips: its own `if:` evaluates false, or a job it `needs:`
    skips (GitHub skips the dependents). Both report the check as skipped, and
    a skipped required check is green — so both are the same defect here.

    A never-skipping condition (`always()`) stops the walk in
    BOTH directions: such a job
    runs whatever its dependencies did, which is exactly what makes the
    verdict-job pattern work. Recursion is cycle-guarded (`seen`) because a
    malformed `needs:` cycle must not hang the scan; a cycle is unresolvable
    rather than safe, and says so.

    MEMOIZED, because a branching graph reaches the same job down every path
    and the walk is otherwise exponential in depth: a 12-level graph two jobs
    wide took 8,191 visits where 47 suffice. A cycle answer is NOT cached — it
    depends on the path taken to get there, unlike every other answer, which
    depends only on the job.
    """
    if memo is None:
        memo = {}
    if key in memo:
        return memo[key]
    if key in seen:
        return _Unknown(f"`{key}` is part of a `needs:` cycle")   # never cached
    if key not in jobs:
        return _remember(memo, key, _Unknown(
            f"`{key}` is not a job in this workflow, so whether it runs "
            f"cannot be determined here"))
    job = jobs[key]
    needs = _needs_of(job)
    condition = _condition_text(job)
    if condition and _never_skips(condition, bool(needs)):
        return _remember(memo, key, None)
    if condition:
        return _remember(memo, key, f"`{key}` carries `if: {condition}`")
    if needs:
        cycle = next(
            (walked for walked in
             (_skip_path(jobs, n, seen | {key}, memo) for n in needs)
             if isinstance(walked, _Unknown)),
            None,
        )
        if cycle is not None:
            return _Unknown(f"`{key}` needs {cycle}")
        return _remember(
            memo, key,
            f"`{key}` needs {_capped([f'`{n}`' for n in needs], 3, ', ')} "
            f"and carries no condition of its own, so it is skipped "
            f"whenever one of them fails or skips")
    return _remember(memo, key, None)


_PR_TRIGGERS = ("pull_request", "pull_request_target")
_TAG_ONLY_KEYS = ("tags", "tags-ignore")


def _on_mapping(doc: dict) -> dict | None:
    """The workflow's `on:` block as a mapping, or None when unreadable.

    `on` is a YAML 1.1 boolean, so the key parses as `True` — read it the way
    the rest of this scanner does rather than by literal name.
    """
    on = _scan()._get_on_node(doc) if isinstance(doc, dict) else None
    if on is None or on is True:
        return None
    if isinstance(on, str):
        return {on: None}
    if isinstance(on, list):
        return {str(k): None for k in on}
    return on if isinstance(on, dict) else None


_ABILITY_YES, _ABILITY_NO, _ABILITY_UNKNOWN = "yes", "no", "unknown"
_MATCH_ALL_BRANCH_PATTERNS = {"**", "'**'", '"**"'}


def _matches_every_branch(patterns: Any) -> bool:
    """Does this branch filter match every branch a pull request could use?

    A `!` pattern anywhere in the list means it does not. GitHub does not
    accept `branches` and `branches-ignore` for the same event, so a negated
    pattern INSIDE `branches:` is the documented — and only — way to write
    "everything except", which makes it the shape that actually appears in
    workflows. Reading the `'**'` beside it and ignoring the exclusion
    certified a required check that never reports on an excluded branch.
    """
    if isinstance(patterns, str):
        patterns = [patterns]
    if not isinstance(patterns, list) or not patterns:
        return False
    cleaned = [str(p).strip() for p in patterns]
    if any(p.startswith("!") for p in cleaned):
        return False
    return any(p in _MATCH_ALL_BRANCH_PATTERNS for p in cleaned)


def _pr_reporting_ability(doc: dict) -> str:
    """`yes` / `no` / `unknown` — see the comment above."""
    on = _on_mapping(doc)
    if on is None:
        return _ABILITY_YES          # unreadable `on:`: never silently dropped
    if any(t in on for t in _PR_TRIGGERS):
        return _ABILITY_YES
    if "push" not in on:
        return _ABILITY_NO
    push = on.get("push")
    if not isinstance(push, dict):
        return _ABILITY_YES          # `on: push` with no filters at all
    branches = push.get("branches")
    branches_ignore = push.get("branches-ignore")
    if branches_ignore and _matches_every_branch(branches_ignore):
        return _ABILITY_NO
    also_filtered = bool(push.get("paths") or push.get("paths-ignore")
                         or push.get("branches-ignore"))
    if branches and _matches_every_branch(branches) and not also_filtered:
        return _ABILITY_YES          # `branches: ['**']` runs on every push
    if any(push.get(k) for k in _TAG_ONLY_KEYS) and not (
            branches or push.get("branches-ignore")):
        return _ABILITY_NO           # tags only: provably cannot
    if branches or push.get("paths") or push.get("paths-ignore") \
            or push.get("branches-ignore"):
        return _ABILITY_UNKNOWN
    return _ABILITY_YES


def _display_name(key: str, job: dict) -> str:
    name = job.get("name")
    return " ".join(str(name).split()) if isinstance(name, str) and name.strip() else key


def _context_producers(
    docs: list[tuple[str, dict]], context: str,
) -> list[tuple[str, str, dict, dict[str, dict], dict, str]]:
    """(workflow, job key, job, sibling jobs, workflow doc, PR-reporting
    ability) for every job that could report `context` as a status check.

    A check context is the job's DISPLAY name — its `name:` if it has one, else
    its key — and a matrix job expands to `name (value, value)`. Both spellings
    are matched. A display name built from an expression is matched only when
    the expression is a plain `matrix.<axis>` over legs this scan can enumerate
    from the YAML, and only when nothing makes the rendering a coincidence.
    Those two refusals live in two places, and a reader chasing an unresolved
    check needs both: `_render_templated_name` refuses what the rendering
    itself cannot settle, and `_reusable_caller_claims`, applied here, refuses
    a rendering some reusable call in these files also claims. Everything else
    stays unmatched, because what it renders to is not knowable here.
    """
    out = []
    for rel, doc in docs:
        ability = _pr_reporting_ability(doc)
        if ability == _ABILITY_NO:
            continue
        jobs = {k: j for k, j in _jobs(doc)}
        for key, job in jobs.items():
            shown = _display_name(key, job)
            if _EXPRESSION_RE.search(shown):
                if context in (_templated_name_renderings(job, shown) or ()) \
                        and not _reusable_caller_claims(docs, context, job):
                    out.append((rel, key, job, jobs, doc, ability))
                continue
            if context == shown and not _job_has_matrix(job):
                out.append((rel, key, job, jobs, doc, ability))
            elif context.startswith(shown + " (") and _matrix_produces(
                    job, context[len(shown) + 2:].rstrip(")")):
                out.append((rel, key, job, jobs, doc, ability))
    return out


_MATRIX_META = {"include", "exclude"}


def _leg_text(entry) -> str | None:
    """A matrix leg as GITHUB substitutes it, or None when it is not a scalar.

    `str()` is Python's spelling, not GitHub's, and the difference is not
    cosmetic in either direction. A YAML `true` leg became `True`, so a
    boolean axis matched nothing and the repository kept losing the very fact
    this resolution exists to give it back — the safe direction, but silently
    the whole feature switched off. A `null` leg became `None`, which is worse:
    GitHub substitutes nothing at all there, so `${{ matrix.p }}deploy` really
    does render the bare `deploy` some other job owns — and the empty-leg
    refusal that exists to catch exactly that never fired, because the string
    `"None"` is not empty.
    """
    if isinstance(entry, (dict, list)):
        return None                              # nested shape: not knowable
    if entry is None:
        return ""                                # `null` substitutes nothing
    if isinstance(entry, bool):
        return "true" if entry else "false"      # never Python's `True`
    return str(entry).strip()


def _job_has_matrix(job: dict) -> bool:
    """Does this job expand into `name (combination)` check contexts?

    True whenever a matrix is present at all — including one this scan cannot
    enumerate (`include:`, a computed value). Enumerability decides which
    EXPANSIONS match; it does not change the fact that the bare name is not one
    of them.
    """
    strategy = job.get("strategy")
    matrix = strategy.get("matrix") if isinstance(strategy, dict) else None
    return bool(matrix) if not isinstance(matrix, (str, int, float)) else True


def _matrix_combinations(job: dict) -> list[dict[str, str]] | None:
    """Every axis assignment this job's matrix can actually run — `[{"shard":
    "1"}, …]` — or None when the matrix is not knowable from the YAML.

    A matrix job runs the COMBINATIONS its axes can really produce, in the
    order those axes are declared, and both readings of its check contexts are
    built from them. Only a matrix expands a job at all; it expands into its
    own values; and it expands into the combinations, not the value set. All
    three clauses matter, and each was learned from a false green in the same
    family:

      * offered to every job, an always-running verdict job named `test` stood
        in as the producer of `test (self-hosted)` — this repository's own CI
        shape, where the job added to CLOSE the bypass was what hid it;
      * offered to any matrix, a job named `test` running over `3.11`/`3.12`
        stood in for that same unrelated context;
      * matched against a FLATTENED value set, a job over
        `os: [self-hosted, ubuntu]` stood in for it again — a set says yes to
        any tokens appearing anywhere, including a single value from a
        two-axis matrix, a reordered pair, and a combination `exclude:`
        removes.

    `include:` is not enumerated: it can add combinations, rename axes, and
    extend existing ones, and guessing its rendering is how the three defects
    above happened. An unknowable matrix produces NO match, which leaves the
    context disclosed as not judged; a wrong match is a silent pass.

    Both readings of a matrix job's context come from here — the appended
    `(…)` suffix of a literal `name:`, and the rendering of a `${{ matrix.* }}`
    templated one — so the two can never disagree about the same matrix, and a
    refusal added for one is a refusal for both.
    """
    strategy = job.get("strategy")
    matrix = strategy.get("matrix") if isinstance(strategy, dict) else None
    if not isinstance(matrix, dict) or not matrix:
        return None
    if matrix.get("include"):
        return None
    axes: list[list[str]] = []
    names: list[str] = []
    for key, node in matrix.items():
        if key in _MATRIX_META:
            continue
        if not isinstance(node, list) or not node:
            return None
        values: list[str] = []
        for entry in node:
            text = _leg_text(entry)
            if text is None:
                return None                      # nested shape: not knowable
            if _EXPRESSION_RE.search(text):
                return None                      # computed: not knowable
            values.append(text)
        names.append(key)
        axes.append(values)
    if not axes:
        return None

    excluded = []
    for entry in matrix.get("exclude") or []:
        if not isinstance(entry, dict):
            return None
        rule = {}
        for k, v in entry.items():
            text = _leg_text(v)
            if text is None or str(k) not in names or _EXPRESSION_RE.search(text):
                return None
            rule[str(k)] = text
        excluded.append(rule)

    out: list[dict[str, str]] = []
    for combo in itertools.product(*axes):
        assignment = dict(zip(names, combo))
        if any(all(assignment.get(k) == v for k, v in rule.items())
               for rule in excluded):
            continue
        out.append(assignment)
    return out or None


def _matrix_expansions(job: dict) -> set[str] | None:
    """The `(…)` suffixes this job's matrix can render, or None when unknowable.

    The values appear in the order the axes are DECLARED, so joining an
    assignment's values reproduces the suffix GitHub appends. The combinations
    carry their axis NAMES rather than a bare tuple for a different reason:
    the templated-name renderer has to know which value belongs to which axis,
    and both readings have to come from one enumeration or they can disagree
    about the same matrix.
    """
    combos = _matrix_combinations(job)
    if combos is None:
        return None
    return {", ".join(a.values()) for a in combos} or None


def _matrix_produces(job: dict, suffix: str) -> bool:
    """Could this job's matrix render the `(…)` half of a check context?"""
    expansions = _matrix_expansions(job)
    if expansions is None:
        return False
    return " ".join(suffix.split()) in expansions


_PLACEHOLDER_RE = re.compile(r"\$\{\{(.*?)\}\}", re.S)
_MATRIX_REF_RE = re.compile(r"^matrix\.([A-Za-z_][A-Za-z0-9_-]*)$")


def _name_template_is_degenerate(template: str) -> bool:
    """A `name:` carrying no literal WORD to anchor it — `${{ matrix.target }}`,
    and equally `${{ matrix.a }}/${{ matrix.b }}` or `${{ matrix.s }}
    (${{ matrix.l }})`.

    Without anchoring text a rendering that equals a required context is
    indistinguishable from a coincidence: an external app's `Header rules`
    check and a matrix leg spelled the same way are the same string.
    Certifying a required check on that coincidence is a silent pass, and an
    unresolved check is merely unmeasured — so this shape is refused.

    Punctuation is NOT that anchoring text, and reading it as such is how the
    refusal was escaped: `${{ matrix.a }}/${{ matrix.b }}` over `[security]`
    and `[snyk]` renders `security/snyk`, and `${{ matrix.s }}
    (${{ matrix.l }})` renders the `Analyze (javascript)` shape a scanning app
    reports — every discriminating character supplied by a matrix value, the
    `/` and ` ()` supplying none. Nothing in these files competes for an
    EXTERNAL app's name, so the reusable-caller refusal cannot catch these
    either.

    Neither are UNDERSCORES or DIGITS, and spelling the anchor `\\w` said they
    were: `\\w` is `[A-Za-z0-9_]`, so `${{ matrix.os }}_${{ matrix.arch }}`
    over `[ubuntu]` and `[x64]` certified a required `ubuntu_x64` on the same
    coincidence the `/` beside it was refused for — and an underscore between
    two matrix values is a far more ordinary job name than either shape this
    refusal was first written against. A digit is no better: `${{ matrix.t }}
    2` renders `Header rules 2`. The anchor has to be a LETTER, which is the
    only character class a matrix value cannot supply for free.

    One letter is enough, and the rule stays about letters rather than length:
    `v${{ matrix.n }}` is an ordinary release-shard name whose `v` is real
    literal text, and refusing it would report a traceable check as fileless.
    """
    return not re.search(r"[^\W\d_]", _PLACEHOLDER_RE.sub("", template))


def _template_could_render(template: str, context: str) -> bool:
    """Could this template's LITERAL text produce `context`, whatever its
    matrix turns out to hold?

    A template's literal segments survive every substitution, so a template
    whose segments do not appear in `context`, in order, provably does not
    render it. That makes this a way to RULE A TEMPLATE OUT, and it is used
    only where ruling out is the safe direction: narrowing which reusable
    callers compete for a name, and deciding which job a hint may name.

    It is deliberately NOT a way to rule one IN, and must never become one:
    the placeholders are matched with a wildcard, and a wildcard match is the
    coincidence this whole module refuses to certify a check on. Binding stays
    exact — a rendering either is the required context or is not.
    """
    pattern = ".*".join(re.escape(part)
                        for part in _PLACEHOLDER_RE.split(template)[::2])
    return re.fullmatch(pattern, context, re.S) is not None


def _reusable_caller_claims(
    docs: list[tuple[str, dict]], context: str, candidate: dict | None = None,
) -> tuple[str, str] | None:
    """The (workflow, job key) of a reusable-workflow CALL in these files that
    claims `context` as its own check or as the `<caller> / <child>` leaf of
    its invocation, or None when none does.

    A caller's own `name:` may itself be TEMPLATED, and comparing a required
    context against unrendered template text never matches — so a matrix
    caller claimed nothing and a foreign `always()` matrix job in another file
    certified a check the real caller produces behind a condition. A templated
    caller is therefore rendered by the same enumeration as any other
    templated name.

    A caller this scan cannot render is a competitor it cannot rule out — but
    only for the names it could actually produce. Claiming EVERY context
    switched the whole matrix-templated resolution off repository-wide for any
    repository holding one `deploy ${{ matrix.env }}` over a computed matrix,
    which is the ordinary deploy-per-environment shape. Its literal text rules
    it out of `build shard 1/4` without guessing at its legs.

    Degeneracy is not an unknowability refusal — a degenerate name enumerates
    fine, and is refused for BINDING because its rendering carries no anchor.
    As a competitor it is knowable, so it is rendered here rather than treated
    as unrenderable.

    `candidate` is the job being decided about, and is skipped: a job carrying
    both `uses:` and a templated `name:` found ITSELF in this walk and claimed
    the name against itself, so it could never resolve — while the same job
    with a literal name resolves. Two readings of one job must not disagree.
    """
    for rel, doc in docs:
        for key, job in _jobs(doc):
            if job is candidate or not isinstance(job.get("uses"), str):
                continue
            shown = _display_name(key, job)
            if _EXPRESSION_RE.search(shown):
                renderings, _reason = _render_templated_name(
                    job, shown, anchored=False)
                if renderings is None:
                    if _template_could_render(shown, context) \
                            or _template_could_render(
                                shown + " / ${{ child }}", context):
                        return rel, key
                    continue
                if any(context == r or context.startswith(r + " / ")
                       for r in renderings):
                    return rel, key
                continue
            if context == shown or context.startswith(shown + " / "):
                return rel, key
    return None


def _templated_name_renderings(job: dict, shown: str) -> set[str] | None:
    """Every display name a templated `name:` can actually render, or None."""
    return _render_templated_name(job, shown)[0]


def _render_templated_name(
    job: dict, shown: str, *, anchored: bool = True,
) -> tuple[set[str] | None, str | None]:
    """(renderings, refusal) for a templated `name:` — renderings, or None and
    the REASON, which the evidence needs so the reader learns the real cause.

    None — the check stays UNTRACED and the fact UNMEASURED — whenever the
    rendering is not knowable from the YAML. An unknown must never come out as
    a known negative, and unmeasured beats a confident wrong answer:

      * `placeholder`: a placeholder that is not a plain `matrix.<axis>`
        reference (`${{ github.ref_name }}`, a function call, `matrix['x']`)
        renders from the run, not the file;
      * `matrix`: a matrix this scan cannot enumerate — `fromJSON()` or any
        other computed value, an `include:`, a nested shape, an unreadable
        `exclude:` — which is the same refusal `_matrix_expansions` already
        makes, reached through the same enumeration so the two cannot
        disagree;
      * `axis`: an axis the name references that the matrix does not declare;
      * `unclosed`: a `${{` with no closing `}}` — not a templated name at
        all, since it has no placeholder to resolve. It reached here anyway
        (the expression test is just `${{`), rendered its raw text unchanged
        for every combination, and the single rendering equalled the bare
        display name — reinstating the one thing the literal branch refuses,
        a MATRIX job standing in for a bare context GitHub never emits for it.

    Two further refusals are about the RENDERING rather than its knowability,
    and each carries its own reason:

      * `degenerate`: no literal text anchors the name, so a rendering that
        equals a required context is indistinguishable from a coincidence.
        Callers deciding COMPETITION rather than binding pass `anchored=False`,
        because a name with no anchor is still perfectly knowable;
      * `whitespace`: a `name:` or a leg whose whitespace this scan normalises
        and GitHub does not, so the compared string is one GitHub never emits.
    """
    if anchored and _name_template_is_degenerate(shown):
        return None, "degenerate"
    raw = job.get("name")
    if isinstance(raw, str) and " ".join(raw.split()) != raw.strip():
        return None, "whitespace"
    axes_used = []
    for expr in _PLACEHOLDER_RE.findall(shown):
        ref = _MATRIX_REF_RE.match(expr.strip())
        if ref is None:
            return None, "placeholder"
        axes_used.append(ref.group(1))
    if not axes_used:
        return None, "unclosed"
    combos = _matrix_combinations(job)
    if combos is None:
        return None, "matrix"
    out: set[str] = set()
    for assignment in combos:
        if any(axis not in assignment for axis in axes_used):
            missing = next(a for a in axes_used if a not in assignment)
            return None, f"axis:{missing}"
        if any(not assignment[a]
               or " ".join(assignment[a].split()) != assignment[a]
               for a in axes_used):
            return None, "whitespace"
        rendered = _PLACEHOLDER_RE.sub(
            lambda m: assignment[_MATRIX_REF_RE.match(
                m.group(1).strip()).group(1)],
            shown)
        out.add(" ".join(rendered.split()))
    return (out, None) if out else (None, "matrix")


_ADMIN_ONLY_403_RE = re.compile(
    r"(?:\bHTTP\s+403\b.*(?:must have admin|resource not accessible)"
    r"|(?:must have admin|resource not accessible).*\bHTTP\s+403\b)",
    re.I | re.S,
)


def _is_admin_only_403(message: str) -> bool:
    return bool(_ADMIN_ONLY_403_RE.search(message))


_CLASSIC_HIDDEN_404_RE = re.compile(
    r"^(?:classic branch protection:\s*)?"
    r"(?:API call failed:\s*)?(?:gh:\s*)?"
    r"(?:not found\s*\(HTTP\s+404\)|HTTP\s+404\s*:?\s*not found)\s*$",
    re.I,
)


def _is_classic_hidden_404(message: str) -> bool:
    return bool(_CLASSIC_HIDDEN_404_RE.search(message))


_NOT_PROTECTED_404_RE = re.compile(
    r"\b404\b.*branch not protected|branch not protected.*\b404\b",
    re.I | re.S)


def _is_not_protected_404(exc: Exception) -> bool:
    return bool(_NOT_PROTECTED_404_RE.search(str(exc)))


def _required_contexts_via_gh(repo: str) -> tuple[list[str] | None, str]:
    """(contexts, detail) from the GitHub API, or (None, reason).

    TWO sources, unioned, because either can be the one a repository uses and
    reading only one would report a protected branch as unprotected: the
    rulesets endpoint (readable with repo read access) and the classic branch
    protection endpoint (admin-only).

    The completeness question is therefore per-SOURCE. Each call records its own
    success flag (`rulesets_ok` / `classic_ok`) and appends its own message to
    `errors`, and the guard sits OUTSIDE both calls, on those flags — not inside
    either `except`, where it could only see one source's fate:

      * both sources read — return the union, which may legitimately be empty
        (no required checks configured, which the fact scores as a pass);
      * neither read — return `None` with "could not be read at all", listing
        both errors;
      * exactly one read — return the union ONLY when both of these hold: the
        source that failed did so the ORDINARY way (an admin-only 403, or a
        plain Not Found 404 from the classic endpoint, which GitHub also uses
        for non-admin readers), AND the source that answered actually found
        contexts. Otherwise return `None`
        with the "only part of branch protection ... could be read" reason,
        because a required check configured in the unread source would be
        invisible here.

    Both halves of that last condition are load-bearing. A non-403 failure
    (rate limit, timeout, 5xx, malformed body) is not evidence that the unread
    source is empty, so a partial set must not be returned as complete; and an
    EMPTY answer from the one source that worked establishes nothing at all
    about the other — returning it would score "no required checks" as a pass
    over a source the scan never saw. Anything returned as a pass counts toward
    `passed` and stays out of `unmeasured`, so a consumer blends it as clean AND
    fully measured. That is the "unread is not clean" failure this fact exists
    to prevent, and returning `None` is how it is avoided.
    """
    gh = _gh_utils()
    if not gh.check_prereqs():
        return None, "gh is unavailable or not authenticated (run gh auth login)"
    try:
        branch = json.loads(gh.run_gh_api(f"repos/{repo}")).get("default_branch")
    except Exception as exc:                                   # noqa: BLE001
        return None, f"the repository's default branch could not be read ({exc})"
    if not branch:
        return None, "the repository reported no default branch"

    contexts: set[str] = set()
    errors: list[str] = []
    rulesets_ok = classic_ok = False
    try:
        rules = json.loads(gh.run_gh_api(f"repos/{repo}/rules/branches/{branch}"))
        if not isinstance(rules, list):
            raise ValueError(
                f"the rulesets endpoint returned {type(rules).__name__}, not "
                f"the documented array of rules")
        for rule in rules:
            if not isinstance(rule, dict) or rule.get("type") != "required_status_checks":
                continue
            params = rule.get("parameters") or {}
            for check in params.get("required_status_checks") or []:
                if isinstance(check, dict) and check.get("context"):
                    contexts.add(str(check["context"]))
        rulesets_ok = True
    except Exception as exc:                                   # noqa: BLE001
        errors.append(f"rulesets: {exc}")
    try:
        classic = json.loads(gh.run_gh_api(
            f"repos/{repo}/branches/{branch}/protection/required_status_checks",
            quiet_not_found=True))
        for context in classic.get("contexts") or []:
            contexts.add(str(context))
        for check in classic.get("checks") or []:
            if isinstance(check, dict) and check.get("context"):
                contexts.add(str(check["context"]))
        classic_ok = True
    except Exception as exc:                                   # noqa: BLE001
        if _is_not_protected_404(exc):
            classic_ok = True
        else:
            errors.append(f"classic branch protection: {exc}")

    if rulesets_ok and classic_ok:
        return sorted(contexts), f"branch `{branch}`"

    detail = "; ".join(errors)
    if not (rulesets_ok or classic_ok):
        return None, (f"branch protection for `{branch}` could not be read "
                      f"at all ({detail})")
    ordinary_unread = _is_admin_only_403(errors[-1]) or (
        rulesets_ok and _is_classic_hidden_404(errors[-1])
    )
    if not ordinary_unread or not contexts:
        return None, (
            f"only part of branch protection for `{branch}` could be read "
            f"({detail}) — a required check configured in the unread "
            f"source would be invisible to this scan, so whether one can "
            f"be bypassed was not established")
    read, unread = ("rulesets", "classic branch protection") if rulesets_ok \
        else ("classic branch protection", "rulesets")
    return sorted(contexts), (
        f"branch `{branch}` (read from {read} only — {unread} could not be "
        f"read, so a check configured only there is not counted here)")


def _matrix_near_miss(docs: list[tuple[str, dict]], context: str) -> str | None:
    """A matrix job whose NAME is this context, or None.

    Reported instead of the generic "no job reports it" so a reader is not sent
    hunting for an external app that is not there: the job is right in front of
    them, and the mismatch is that branch protection names the bare context
    while the job only ever emits expansions of it.
    """
    for rel, doc in docs:
        for key, job in _jobs(doc):
            shown = _display_name(key, job)
            if _EXPRESSION_RE.search(shown):
                continue
            if shown == context and _job_has_matrix(job):
                return (f"{rel}: the matrix job `{key}` produces "
                        f"`{context} (…)` expansions, never the bare context, "
                        f"so nothing reports `{context}` — require one of its "
                        f"expansions, or a job without a matrix")
    return None


_TEMPLATE_REFUSALS = {
    "degenerate": ("its name is built only from matrix values, so a rendering "
                   "equal to this context would be a coincidence — this scan "
                   "will not certify a check on one"),
    "whitespace": ("its name or a matrix leg carries interior whitespace, "
                   "which this scan normalises and GitHub does not, so what "
                   "it renders is not the string compared here"),
    "placeholder": ("its name interpolates something that is not a plain "
                    "`matrix.<axis>` value, so it renders from the run, not "
                    "from this file"),
    "matrix": ("its name is templated over a matrix this scan cannot "
               "enumerate"),
    "unclosed": "its name carries a `${{` that is never closed",
}


def _templated_refusal_note(docs: list[tuple[str, dict]], context: str) -> str | None:
    """Why a TEMPLATED job that looks like this context's producer was not
    accepted as one, or None when no such job is in these files.

    Six distinct refusals shared one sentence — "templated over a matrix this
    scan cannot enumerate" — which is false for five of them: in a degenerate
    name, a whitespace rewrite, an undeclared axis and a competing reusable
    call, the matrix enumerates perfectly well. This fact's evidence is the
    surface a reader uses to win back a security grade they lost, and it was
    sending anyone whose axis name held a typo off to hunt for an external app
    that does not exist.

    Only a job whose LITERAL text could produce this context is named. A hint
    pointing at a job that could not have produced it is worse than the
    generic sentence, so ruling out comes first — and ruling out is all this
    match does; nothing here binds a producer.
    """
    for rel, doc in docs:
        for key, job in _jobs(doc):
            shown = _display_name(key, job)
            if not _EXPRESSION_RE.search(shown) \
                    or not _template_could_render(shown, context):
                continue
            renderings, reason = _render_templated_name(job, shown)
            if renderings is not None and context in renderings:
                claim = _reusable_caller_claims(docs, context, job)
                if claim is None:
                    return None
                return (f"{rel}: the job `{key}` renders `{context}`, but the "
                        f"reusable call `{claim[1]}` in {claim[0]} claims that "
                        f"name too, so which of them reports the check is not "
                        f"settled here")
            if reason is None:
                continue
            if reason.startswith("axis:"):
                return (f"{rel}: the job `{key}` interpolates "
                        f"`matrix.{reason[5:]}`, which its own matrix does not "
                        f"declare, so what its name renders to is not knowable "
                        f"here")
            return f"{rel}: the job `{key}` does not resolve — " \
                   f"{_TEMPLATE_REFUSALS[reason]}"
    return None


_SUITE_FLAGS = {
    "pytest": ({"-q", "-v", "-vv", "-x", "-s", "-l", "-ra", "-rA", "--quiet", "--verbose",
                "--exitfirst", "--strict-markers", "--showlocals"},
               {"-k", "-m", "-n"},
               ("--maxfail=", "--tb=", "--durations=", "--cov=", "--cov-report=", "-n=")),
    "go": ({"-v", "-race", "-short", "-cover", "-failfast"},
           {"-timeout", "-count", "-p", "-tags", "-coverprofile"},
           ("-timeout=", "-count=", "-p=", "-tags=", "-coverprofile=")),
    "cargo": ({"--workspace", "--all", "--all-features", "--all-targets", "--release", "--locked",
               "--frozen", "--offline", "-q", "-v", "--quiet", "--verbose", "--no-fail-fast"},
              {"-p", "--package", "--features", "-F", "-j", "--jobs", "--target"},
              ("--features=", "--package=", "--target=", "-j")),
    "node": (set(), set(), ()),
}
_SUITE_ARGUMENT = re.compile(r"(?!@)[\w.:/@*\[\]+=,-]+")


def _runs_own_suite(line: str) -> bool:
    """True when one `run:` line is a supported, fatal test-suite invocation."""
    if re.search(r"[;&|<>$`\\(){}#!\n]", line):
        return False
    try:
        words = shlex.split(line)
    except ValueError:
        return False
    if words[:3] in (["python", "-m", "pytest"], ["python3", "-m", "pytest"]):
        runner, rest = "pytest", words[3:]
    elif words[:1] == ["pytest"]:
        runner, rest = "pytest", words[1:]
    elif words[:2] == ["go", "test"]:
        runner, rest = "go", words[2:]
    elif words[:2] == ["cargo", "test"]:
        runner, rest = "cargo", words[2:]
    elif words[:1] in (["npm"], ["pnpm"], ["yarn"]) and words[1:2] == ["test"]:
        runner, rest = "node", words[2:]
    elif words[:1] in (["npm"], ["pnpm"], ["yarn"]) and words[1:3] == ["run", "test"]:
        runner, rest = "node", words[3:]
    else:
        return False
    if runner == "node":
        return not rest or (rest[0] == "--" and all(
            w in ("--coverage", "--ci") or (not w.startswith("-") and _SUITE_ARGUMENT.fullmatch(w))
            for w in rest[1:]))
    switches, valued, prefixed = _SUITE_FLAGS[runner]
    i = 0
    while i < len(rest):
        word = rest[i]
        if word in switches:
            i += 1
        elif word in ("-count=0", "-count=00") or (word == "-count" and rest[i + 1:i + 2] in (["0"], ["00"])):
            return False  # `go test -count=0` runs nothing and exits 0
        elif word in valued and i + 1 < len(rest) and rest[i + 1] and not rest[i + 1].startswith("-"):
            i += 2
        elif word.startswith("-") and any(word.startswith(p) and len(word) > len(p) for p in prefixed):
            i += 1
        elif runner != "cargo" and not word.startswith("-") and _SUITE_ARGUMENT.fullmatch(word):
            i += 1
        else:
            return False
    return True


@lru_cache(maxsize=1)
def _verdict_assertions() -> ModuleType:
    return _load_sibling("ci_secure_verdict_assertions",
                         Path(__file__).resolve().parent / "verdict_assertions.py")


def _verdict_action_via_gh(reference):
    """Resolve only the modeled verdict action's tag to an immutable commit."""
    prefix = _verdict_assertions().ALLS_GREEN.split("@")[0] + "@"
    if not isinstance(reference, str) or not reference.startswith(prefix):
        return None
    version = reference[len(prefix):]
    if not re.fullmatch(r"[A-Za-z0-9_.][A-Za-z0-9_./-]{0,127}", version):
        return None
    try:
        gh = _gh_utils()
        if not gh.check_prereqs():
            return None
        response = json.loads(gh.run_gh_api(
            "repos/" + prefix[:-1] + "/commits/" + quote(version, safe=""),
            hostname="github.com"))
        sha = response.get("sha")
        return sha if isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha) else None
    except Exception:
        return None


def _required_checks_skippable(
    docs: list[tuple[str, dict]],
    repo: str | None,
    fetcher,
    action_resolver=None,
) -> tuple[str, str]:
    """(outcome, evidence) for `sec.required-checks.skippable`."""
    resolutions = {}
    def resolve_action(reference):
        if reference not in resolutions:
            if len(resolutions) >= 16 or action_resolver is None:
                return None
            resolutions[reference] = action_resolver(reference)
        return resolutions[reference]
    if not repo:
        return "unmeasured", (
            "unmeasured: which status checks the branch requires is an API "
            "fact, and this scan had no repository to read it from — that "
            "needs `gh` authenticated (`gh auth login`) and a GitHub remote "
            "to derive `owner/name` from")
    try:
        contexts, detail = fetcher(repo)
    except Exception as exc:                                   # noqa: BLE001
        return "unmeasured", (f"unmeasured: branch protection could not be "
                              f"read ({exc})")
    if contexts is None:
        return "unmeasured", f"unmeasured: {detail}"
    if not contexts:
        return "pass", (
            f"{detail} requires no status check, so no required check can be "
            "bypassed by a skipped job (whether the branch SHOULD require one "
            "is a different question, not this fact's)")

    bypassable: list[str] = []
    unjudged: list[str] = []
    gated = 0
    traced_contexts = 0
    for context in contexts:
        producers = _context_producers(docs, context)
        if not producers:
            near = _matrix_near_miss(docs, context)
            if near:
                unjudged.append(f"`{context}` ({near})")
                continue
            note = _templated_refusal_note(docs, context)
            unjudged.append(
                f"`{context}` (no job in these workflows reports it — an "
                f"external app check, a reusable-workflow job, a templated "
                f"job name, or a stale entry"
                + (f"; {note})" if note else ")"))
            continue
        traced_contexts += 1
        skips: list[str] = []
        unknown: list[str] = []
        always_runs = False
        for rel, key, _job, jobs, doc, ability in producers:
            reason = _skip_path(jobs, key)
            if reason is None:
                if _needs_of(_job) and not any(
                    len(_code_lines(str(step.step.get("run", "")))) == 1
                    and _runs_own_suite(_code_lines(str(step.step.get("run", "")))[0])
                    and not any((doc.get("env"), _job.get("env"), step.step.get("env")))
                    and step.step.get("shell", _job.get("defaults", {}).get("run", {}).get("shell",
                        doc.get("defaults", {}).get("run", {}).get("shell"))) in (None, "bash", "sh", "pwsh", "powershell")
                    and _job.get("continue-on-error") in (None, False)
                    and step.step.get("continue-on-error") in (None, False)
                    and not step.gated and not step.background and not step.in_parallel_group
                    for step in _scan()._iter_job_steps(_job)
                ) or _needs_of(_job) and any(
                    re.search(r"GITHUB_(?:ENV|PATH)", str(step.step.get("run", "")))
                    for step in _scan()._iter_job_steps(_job)
                ):
                    assertion, evidence = _verdict_assertions().analyze(
                        jobs, key, doc, action_resolver=resolve_action)
                    if assertion == "fail":
                        skips.append(f"`{context}` ← {rel}: {evidence}")
                        continue
                    if assertion == "unmeasured":
                        unknown.append(f"`{context}` ← {rel}: verdict assertion not proved ({evidence})")
                        continue
                if ability == _ABILITY_YES:
                    always_runs = True
                    break
                unknown.append(
                    f"`{context}` ← {rel}: always runs, but its trigger "
                    f"filters may not match a pull request's head branch")
                continue
            if isinstance(reason, _Unknown):
                unknown.append(f"`{context}` ← {rel}: {reason}")
                continue
            skips.append(f"`{context}` ← {rel}: {reason}")
        if always_runs:
            gated += 1
        elif skips:
            bypassable.extend(skips[:1])
        elif unknown:
            unjudged.extend(unknown[:1])

    tail = ((" Not judged: " + _capped(unjudged, 4, "; ") + ".")
            if unjudged else "")
    if bypassable:
        return "fail", (
            f"on {detail}, a required check can go green without its tests "
            "having run (GitHub reports a SKIPPED required check as passed, and "
            "a summary job can accept a skipped suite): "
            + _capped(bypassable, 3) + "."
            + tail)
    if unjudged:
        traced = (f"{gated} of {len(contexts)} required check(s) could be "
                  f"traced to a job in these workflows, and "
                  f"{'that one is' if gated == 1 else 'those are'} gated"
                  if gated else
                  f"none of the {len(contexts)} required check(s) could be "
                  f"traced to a job in these workflows")
        if traced_contexts > gated:
            traced = (f"{traced_contexts} of {len(contexts)} required check(s) have "
                      f"a known producer, but only {gated} have proved execution "
                      "and supported verdict behavior")
        return "unmeasured", (
            f"unmeasured: {traced}, so whether every required check on {detail} "
            f"survives a skipped job was not established." + tail)
    return "pass", (
        f"all {gated} required check(s) on {detail} have a producer that runs "
        f"whatever else happens, with supported verdict assertions rejecting "
        f"upstream failure where the producer aggregates dependencies.")


_FORK_APPROVAL_FAIL = {"first_time_contributors_new_to_github"}
_FORK_APPROVAL_PASS = {"first_time_contributors", "all_external_contributors"}


def _fork_approval_via_gh(repo: str) -> tuple[str | None, str]:
    """(approval_policy, detail) from the API, or (None, reason)."""
    gh = _gh_utils()
    if not gh.check_prereqs():
        return None, "gh is unavailable or not authenticated (run gh auth login)"
    try:
        body = json.loads(gh.run_gh_api(
            f"repos/{repo}/actions/permissions/fork-pr-contributor-approval",
            quiet_not_found=True))
    except Exception as exc:                                   # noqa: BLE001
        return None, f"the fork-PR approval policy could not be read ({exc})"
    policy = body.get("approval_policy") if isinstance(body, dict) else None
    if not policy:
        return None, ("the fork-PR approval endpoint returned no "
                      "`approval_policy` value")
    return str(policy), "the repository's Actions settings"


def _fork_approval_effective(repo: str | None, fetcher) -> tuple[str, str]:
    """(outcome, evidence) for `sec.fork-approval.effective`."""
    if not repo:
        return "unmeasured", (
            "unmeasured: the fork-PR approval policy is a repository setting "
            "read over the API, and this scan had no repository to read it "
            "from — that needs `gh` authenticated (`gh auth login`) and a "
            "GitHub remote to derive `owner/name` from")
    try:
        policy, detail = fetcher(repo)
    except Exception as exc:                                   # noqa: BLE001
        return "unmeasured", (f"unmeasured: the fork-PR approval policy could "
                              f"not be read ({exc})")
    if policy is None:
        return "unmeasured", f"unmeasured: {detail}"
    if policy in _FORK_APPROVAL_FAIL:
        return "fail", (
            f"{detail} set fork-PR workflow approval to "
            f"`{policy}` — approval is required only from accounts new to "
            "GITHUB, so any outside account old enough runs this repository's "
            "workflows with no maintainer approval. Fork runs still carry no "
            "secrets and a read-only token; what an unapproved run buys an "
            "attacker is compute under your repository's name and quiet "
            "iteration against your CI surface")
    if policy in _FORK_APPROVAL_PASS:
        gated = (
            "every outside account, whether or not it has contributed here"
            if policy == "all_external_contributors"
            else "outside accounts that have not contributed here before")
        return "pass", (
            f"fork-PR workflow approval is `{policy}`, which gates {gated}")
    return "unmeasured", (
        f"unmeasured: `{policy}` is not a value this check's enum recognises "
        "(GitHub documents `first_time_contributors_new_to_github`, "
        "`first_time_contributors`, `all_external_contributors`), so whether "
        "it gates anyone is not something this scan can say")



def _branch_segment(branch: str) -> str:
    """`branch` escaped for an API path. A raw `#` or `?` would end the path
    and address another branch (or none); `/` stays, as GitHub's branch paths
    take it as is."""
    return quote(branch, safe="/")


def _branch_protected_flag(gh: Any, repo: str, branch: str) -> bool | None:
    """The public branch endpoint's `protected` flag, or None.

    None covers a failed call, an unexpected shape and a missing or non-bool
    key alike: the caller treats only `False` as an answer.
    """
    try:
        body = json.loads(gh.run_gh_api(
            f"repos/{repo}/branches/{_branch_segment(branch)}"))
    except Exception:                                          # noqa: BLE001
        return None
    flag = body.get("protected") if isinstance(body, dict) else None
    return flag if isinstance(flag, bool) else None


def _code_owner_review_via_gh(repo: str) -> tuple[bool | None, str]:
    """(required, detail) from the API, or (None, reason)."""
    gh = _gh_utils()
    if not gh.check_prereqs():
        return None, "gh is unavailable or not authenticated (run gh auth login)"
    try:
        branch = json.loads(gh.run_gh_api(f"repos/{repo}")).get("default_branch")
    except Exception as exc:                                   # noqa: BLE001
        return None, f"the repository's default branch could not be read ({exc})"
    if not branch:
        return None, "the repository reported no default branch"

    errors: list[str] = []
    rules_require: bool | None = None
    segment = _branch_segment(branch)
    try:
        rules = json.loads(gh.run_gh_api(
            f"repos/{repo}/rules/branches/{segment}"))
        if not isinstance(rules, list):
            raise ValueError(
                f"the rulesets endpoint returned {type(rules).__name__}, not "
                f"the documented array of rules")
        rules_require = any(
            isinstance(rule, dict) and rule.get("type") == "pull_request"
            and isinstance(rule.get("parameters"), dict)
            and rule["parameters"].get("require_code_owner_review") is True
            for rule in rules)
    except Exception as exc:                                   # noqa: BLE001
        errors.append(f"rulesets: {exc}")
    if rules_require:
        return True, f"a ruleset on branch `{branch}`"

    classic_require: bool | None = None
    try:
        classic = json.loads(gh.run_gh_api(
            f"repos/{repo}/branches/{segment}/protection",
            quiet_not_found=True))
        if not isinstance(classic, dict):
            raise ValueError(
                f"the branch protection endpoint returned "
                f"{type(classic).__name__}, not an object")
        reviews = classic.get("required_pull_request_reviews")
        classic_require = (isinstance(reviews, dict)
                           and reviews.get("require_code_owner_reviews") is True)
    except Exception as exc:                                   # noqa: BLE001
        if _is_not_protected_404(exc):
            classic_require = False
        else:
            classic_error = (
                f"classic branch protection: {str(exc).strip()} (only "
                "repository admins can read it; an admin's re-run, or the "
                "branch's settings page, settles it)")
            flag = (_branch_protected_flag(gh, repo, branch)
                    if rules_require is False else None)
            if flag is False:
                classic_require = False
            elif rules_require is False:
                errors.append(classic_error + (
                    "; the branch reports `protected: true`, which a ruleset "
                    "alone also sets, so that does not settle it"
                    if flag else
                    "; the branch's `protected` flag could not be read either"))
            else:
                errors.append(classic_error)
    if classic_require:
        return True, f"classic branch protection on `{branch}`"
    if rules_require is False and classic_require is False:
        return False, f"branch `{branch}`"
    said = ("its rulesets do not require it, but "
            if rules_require is False else
            "classic branch protection does not require it, but "
            if classic_require is False else "")
    return None, (f"whether branch `{branch}` requires review from Code "
                  f"Owners could not be established — {said}"
                  f"{'; '.join(errors)}")


def _codeowners_enforced(
    root: Path, repo: str | None, fetcher,
) -> tuple[str, str]:
    """(outcome, evidence) for `sec.codeowners.workflows`.

    The file decides every outcome it can: no CODEOWNERS, no covering rule, or
    an unreadable file comes back exactly as `_codeowners_covers_workflows`
    says, with no API call. Only a COVERING file goes on to ask whether the
    default branch enforces it.
    """
    outcome, evidence = _codeowners_covers_workflows(root)
    if outcome != "pass":
        return outcome, evidence
    if not repo:
        return "unmeasured", (
            f"unmeasured: {evidence}, but CODEOWNERS only requests an owner's "
            "review — whether the default branch REQUIRES it is an API fact, "
            "and this scan had no repository to read it from — that needs "
            "`gh` authenticated (`gh auth login`) and a GitHub remote to "
            "derive `owner/name` from")
    try:
        required, detail = fetcher(repo)
    except Exception as exc:                                   # noqa: BLE001
        return "unmeasured", (
            f"unmeasured: {evidence}, but whether the default branch requires "
            f"review from Code Owners could not be read ({exc})")
    if required is None:
        return "unmeasured", f"unmeasured: {evidence}, but {detail}"
    if required:
        return "pass", (
            f"{evidence}, and {detail} requires review from Code Owners, so a "
            "workflow change cannot merge without an owner's approval, except "
            "by an actor the rule lets bypass it")
    return "fail", (
        f"{evidence}, but on {detail} neither a ruleset nor classic branch "
        "protection requires review from Code Owners: CODEOWNERS requests an "
        "owner's review, and the merge rules do not require it, so any "
        "approver can merge a workflow change. Turn on \"Require review from "
        "Code Owners\" in the pull request rule of a ruleset that targets the "
        "branch, or in its branch protection — creating one that requires a "
        "pull request first if the branch has neither")



_COOLDOWN_MIN_DAYS = 3

_DEPENDABOT_PLATFORM_DEFAULT_DAYS = 3

_DEPENDABOT_FILES = (".github/dependabot.yml", ".github/dependabot.yaml")
_COOLDOWN_DAY_KEYS = ("default-days", "semver-major-days",
                      "semver-minor-days", "semver-patch-days")
_NON_SEMVER_ECOSYSTEMS = frozenset({"docker", "github-actions", "terraform"})
_RENOVATE_FILES = (
    "renovate.json", "renovate.jsonc", "renovate.json5",
    ".github/renovate.json", ".github/renovate.jsonc", ".github/renovate.json5",
    ".renovaterc", ".renovaterc.json", ".renovaterc.jsonc", ".renovaterc.json5",
)
_MATCH_ALL = frozenset({"*", "**", "/.*/", ".*", "/.+/", ".+"})


def _as_list(value: object) -> list:
    return value if isinstance(value, list) else [value]


def _matches_everything(value: object) -> bool:
    items = _as_list(value)
    return bool(items) and all(isinstance(v, str) and v.strip() in _MATCH_ALL
                               for v in items)


def _renovate_rule_filters(rule: dict) -> list[str]:
    """The narrowing filters of one `packageRules` entry: every `match*` /
    `exclude*` key (Renovate's matchers, current and deprecated), minus any
    whose value matches every package. Empty means the rule covers all."""
    return [f"{k}: {_capped([str(v) for v in _as_list(val)], 2, ', ')}"
            for k, val in rule.items()
            if (k.startswith("match") or k.startswith("exclude"))
            and not _matches_everything(val)]


_AGE_RE = re.compile(
    r"^\s*(\d+(?:\.\d+)?)\s*(m|mins?|minutes?|h|hrs?|hours?|d|days?|w|weeks?|"
    r"y|yrs?|years?)\s*$", re.I)
_AGE_UNIT_DAYS = {"m": 1 / 1440, "h": 1 / 24, "d": 1, "w": 7, "y": 365}
_AGE_MONTHS_RE = re.compile(
    r"^\s*(\d+(?:\.\d+)?)\s*(?:M|[Mm][Oo][Nn][Tt][Hh][Ss]?)\s*$")


def _renovate_age_days(value: object) -> float | None:
    """Renovate's `minimumReleaseAge` ("3 days", "1 week", "72 hours") in
    days, or None when this scan cannot read the value."""
    if not isinstance(value, str):
        return None
    months = _AGE_MONTHS_RE.match(value)
    if months:
        return float(months.group(1)) * 30
    m = _AGE_RE.match(value)
    if not m:
        return None
    return float(m.group(1)) * _AGE_UNIT_DAYS[m.group(2)[0].lower()]


def _dependabot_cooldown(root: Path) -> tuple[str, str] | None:
    """(outcome, evidence) for Dependabot version updates; None when the repo
    configures none."""
    found = next((rel for rel in _DEPENDABOT_FILES
                  if (root / rel).is_file()), None)
    if found is None:
        return None
    import yaml  # the loader the scan already parses workflows with
    try:
        doc = yaml.safe_load((root / found).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        return "unmeasured", (f"unmeasured: {found} could not be read as YAML "
                              f"({type(exc).__name__})")
    updates = doc.get("updates") if isinstance(doc, dict) else None
    if not updates:
        return None
    if not isinstance(updates, list):
        return "unmeasured", f"unmeasured: `updates` in {found} is not a list"
    short: list[str] = []
    defaulted: list[str] = []
    semver_only: list[str] = []
    unreadable: list[str] = []
    exempted: list[str] = []
    for entry in updates:
        if not isinstance(entry, dict):
            unreadable.append("an entry that is not a mapping")
            continue
        where = entry.get("directory") or entry.get("directories") or "?"
        if isinstance(where, list):
            where = ",".join(str(w) for w in where)
        label = f"{entry.get('package-ecosystem', '?')} {where}"
        cooldown = entry.get("cooldown")
        if cooldown is None or cooldown == {}:
            defaulted.append(label)
            if _DEPENDABOT_PLATFORM_DEFAULT_DAYS < _COOLDOWN_MIN_DAYS:
                short.append(f"{label} (no cooldown)")
            continue
        if not isinstance(cooldown, dict):
            unreadable.append(label)
            continue
        exclude = cooldown.get("exclude")
        if exclude:
            excluded = [str(x) for x in _as_list(exclude)]
            if any(x.strip() in _MATCH_ALL for x in excluded):
                short.append(f"{label} (cooldown.exclude: * — every package "
                             "skips the wait)")
                continue
            exempted.append(f"{label} excludes " + _capped(excluded, 3, ", "))
        keys = (("default-days",)
                if entry.get("package-ecosystem") in _NON_SEMVER_ECOSYSTEMS
                else _COOLDOWN_DAY_KEYS)
        days = {k: cooldown[k] for k in keys if k in cooldown}
        if not days:
            defaulted.append(label)
            continue
        if any(isinstance(v, bool) or not isinstance(v, int)
               for v in days.values()):
            unreadable.append(label)
            continue
        if "default-days" not in days:
            days.setdefault("default-days", _DEPENDABOT_PLATFORM_DEFAULT_DAYS)
            if len(days) > 1:
                semver_only.append(label)
        low = [f"{k}: {v}" for k, v in days.items() if v < _COOLDOWN_MIN_DAYS]
        if low:
            short.append(f"{label} ({', '.join(low)})")
    if short:
        return "fail", (
            f"{found}: {_capped(short, 4)} — wait under {_COOLDOWN_MIN_DAYS} "
            "days before proposing a fresh release; set "
            "`cooldown: { default-days: 7 }` on each entry named and raise "
            "(or remove) any `semver-*-days` key under 3 there, keeping its "
            "other `cooldown` keys")
    if unreadable:
        return "unmeasured", (f"unmeasured: {found} has a `cooldown` this scan "
                              f"cannot read ({_capped(unreadable, 3, ', ')})")
    notes = []
    if defaulted:
        notes.append("relying on Dependabot's %d-day platform default "
                     "(github.com, and GHES from 3.23; no cooldown days set): "
                     "%s" % (_DEPENDABOT_PLATFORM_DEFAULT_DAYS,
                             _capped(defaulted, 4, ", ")))
    if semver_only:
        notes.append("semver-specific keys only, unlisted classes on the "
                     "platform default: " + _capped(semver_only, 3, ", "))
    if exempted:
        notes.append("packages exempted from the wait: "
                     + _capped(exempted, 3, "; "))
    return "pass", (f"{found}: every `updates` entry waits at least "
                    f"{_COOLDOWN_MIN_DAYS} days"
                    + ("; " + "; ".join(notes) if notes else ""))


def _renovate_cooldown(root: Path) -> tuple[str, str] | None:
    """(outcome, evidence) for Renovate; None when the repo configures none."""
    config: Any = None
    found = next((rel for rel in _RENOVATE_FILES if (root / rel).is_file()),
                 None)
    if found is not None:
        try:
            config = json.loads((root / found).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            return "unmeasured", (
                f"unmeasured: {found} is not plain JSON (comments, trailing "
                "commas or unquoted keys are outside what this scan parses), "
                "so its `minimumReleaseAge` cannot be read; check by hand "
                "that it sets a top-level `minimumReleaseAge` of 3 days or "
                "more")
    elif (root / "package.json").is_file():
        try:
            pkg = json.loads((root / "package.json").read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            return None
        if not isinstance(pkg, dict) or "renovate" not in pkg:
            return None
        found, config = "package.json `renovate`", pkg["renovate"]
    else:
        return None
    if not isinstance(config, dict):
        return "unmeasured", f"unmeasured: {found} is not a JSON object"
    fix = (f"add `\"minimumReleaseAge\": \"7 days\"` at the top level of "
           f"{found}")
    if "minimumReleaseAge" not in config or config["minimumReleaseAge"] is None:
        rules = config.get("packageRules")
        in_rules = isinstance(rules, list) and any(
            isinstance(r, dict) and r.get("minimumReleaseAge") for r in rules)
        presets = config.get("extends")
        return "fail", (f"{found}: no top-level `minimumReleaseAge`"
                        + (" (set only inside `packageRules`, which covers "
                           "only the packages those rules match)"
                           if in_rules else "")
                        + (" (presets in `extends` are not followed; if one "
                           "sets it, set it here too to have it checked)"
                           if presets else "") + f" — {fix}")
    value = config["minimumReleaseAge"]
    rules = config.get("packageRules")
    bypass: list[str] = []
    exempted: list[str] = []
    for i, rule in enumerate(rules if isinstance(rules, list) else []):
        if not isinstance(rule, dict) or "minimumReleaseAge" not in rule:
            continue
        age = rule["minimumReleaseAge"]
        rule_days = 0.0 if age is None else _renovate_age_days(age)
        if rule_days is None or rule_days >= _COOLDOWN_MIN_DAYS:
            continue
        filters = _renovate_rule_filters(rule)
        if filters:
            exempted.append(f"rule {i + 1} ({'; '.join(filters)}): {age}")
        else:
            bypass.append(f"rule {i + 1}: {age}")
    if bypass:
        return "fail", (f"{found}: `packageRules` "
                        f"{_capped(bypass, 3, ', ')} lowers "
                        f"`minimumReleaseAge` below {_COOLDOWN_MIN_DAYS} days "
                        "for every package — raise it, or narrow the rule to "
                        "the packages that may skip the wait")
    days = _renovate_age_days(value)
    if days is None:
        return "unmeasured", (f"unmeasured: {found} sets `minimumReleaseAge: "
                              f"{value!r}`, a value this scan cannot convert "
                              "to days")
    if days < _COOLDOWN_MIN_DAYS:
        return "fail", (f"{found}: `minimumReleaseAge: {value}` is under "
                        f"{_COOLDOWN_MIN_DAYS} days — {fix}")
    return "pass", (f"{found}: `minimumReleaseAge: {value}`"
                    + ("; packages exempted from the wait by `packageRules`: "
                       + _capped(exempted, 3, "; ") if exempted else ""))


def _update_cooldown(root: Path) -> tuple[str, str]:
    """(outcome, evidence) for `sec.deps.update-cooldown`. Every configured
    tool must pass; any fail fails; otherwise any unreadable config leaves it
    unmeasured, never passed."""
    try:
        results = [r for r in (_dependabot_cooldown(root),
                               _renovate_cooldown(root)) if r is not None]
    except OSError as exc:
        return "unmeasured", f"unmeasured: could not read update configs ({exc})"
    if not results:
        return "not_applicable", (
            "not applicable: no Dependabot version updates and no Renovate "
            "config, so no update tool here proposes fresh releases")
    outcomes = {o for o, _ in results}
    outcome = ("fail" if "fail" in outcomes else
               "unmeasured" if "unmeasured" in outcomes else "pass")
    return outcome, "; ".join(e for _, e in results)



P1_RULESET_ONLY_BRANCH_COUNTS_AS_PROTECTED = False

P6_NOT_FOUND_ANSWERS = {
    "branch": re.compile(r"branch not found", re.I),
    "protection": re.compile(r"branch not protected \(HTTP 404\)", re.I),
}

_MANAGED_ENVIRONMENTS = frozenset({"github-pages", "copilot"})
_BRANCH_FACT = "sec.environments.branch-restricted"
_APPROVAL_FACT = "sec.environments.approval-holds"
_PER_PAGE = "per_page=100"
_GLOB_CHARS = "*?["

_HIGH_VALUE_SECRET = re.compile(
    r"PRIVATE_KEY|APP_ID|PYPI|NPM_TOKEN|PUBLISH|RELEASE|DEPLOY|"
    r"(?:^|_)PAT(?:_|$)|GH_TOKEN|GITHUB_TOKEN")

_SECRETS_FACT = "sec.secrets.environment-scoped"

_TOKEN_DOCS = (
    ("the `workflow` scope (classic tokens, OAuth apps)",
     "https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/"
     "scopes-for-oauth-apps"),
    ("the \"Workflows\" permission (GitHub Apps)",
     "https://docs.github.com/en/apps/creating-github-apps/"
     "registering-a-github-app/choosing-permissions-for-a-github-app"),
    ("the \"Workflows\" permission (fine-grained tokens)",
     "https://docs.github.com/en/rest/authentication/"
     "permissions-required-for-fine-grained-personal-access-tokens"),
)
_TOKEN_NOTE = (
    "GitHub documents, among others, these credentials that can add or "
    "change workflow files: "
    + "; ".join(f"[{label}]({url})" for label, url in _TOKEN_DOCS) + ".")

_TIER1_GAP = (
    "Not checked here: a leaked credential that can push code but cannot "
    "push workflow files can still change what this repository's own "
    "workflows run on its branches (build scripts, tests, local actions).")
_CREDENTIAL_NOTE = (
    "A workflow pushed with such a credential can also ask for its own "
    "write-scoped Actions token and an OIDC login token, so any cloud role "
    "that trusts this repository without pinning a branch or an "
    "environment that passes the branch check is exposed too; cloud trust "
    "policies cannot be read from here.")


class _Unread(Exception):
    """A source this scan asked for and could not read; the message is why.
    `raw` keeps gh's own error text, when there was one."""

    def __init__(self, message: str, raw: str = ""):
        super().__init__(message)
        self.raw = raw


class _ClassicHidden(_Unread):
    """Classic branch protection answered a plain "Not Found (HTTP 404)",
    which is how GitHub hides that admin-only endpoint from a non-admin
    reader (`_is_classic_hidden_404`). Still unread: only a caller that has
    the rules endpoint's answer may treat it as an ordinary hide."""


def _not_found_is_an_answer(kind: str, exc: Exception) -> bool:
    reason = P6_NOT_FOUND_ANSWERS.get(kind)
    text = str(exc)
    return bool(reason and re.search(r"\b404\b", text) and reason.search(text))


def _json_pages(text: str) -> list:
    """Every JSON document `gh api --paginate` printed, in order: one per page
    for an endpoint that answers an object, one merged array for an array."""
    dec = json.JSONDecoder()
    out: list = []
    i, n = 0, len(text)
    while True:
        while i < n and text[i].isspace():
            i += 1
        if i >= n:
            break
        doc, i = dec.raw_decode(text, i)
        out.append(doc)
    if not out:
        raise ValueError("the response was empty")
    return out


def _paged(text: str, key: str | None) -> list:
    items: list = []
    for page in _json_pages(text):
        got = page if key is None else (
            page.get(key) if isinstance(page, dict) else None)
        if not isinstance(got, list):
            raise ValueError(
                f"a page was {type(page).__name__}, not the documented "
                + ("array" if key is None else f"object with a `{key}` list"))
        items += got
    return items


def _env_segment(name: str) -> str:
    return quote(name, safe="")


_CLASSIC_QUERY = (
    "query($owner: String!, $name: String!) { repository(owner: $owner, "
    "name: $name) { viewerPermission branchProtectionRules(first: 100) { "
    "totalCount nodes { pattern blocksCreations restrictsPushes "
    "requiresApprovingReviews requiredApprovingReviewCount allowsDeletions "
    "dismissesStaleReviews requireLastPushApproval "
    "pushAllowances(first: 1) { "
    "totalCount } bypassPullRequestAllowances(first: 1) { totalCount } } } } }")


class _GhPushAccess:
    """The repository's environment, ruleset and secret settings, read lazily
    over `gh` and memoised, so a run asks only for what a verdict needs.

    Every reader returns the answer or raises `_Unread` with the reason; a
    failure is remembered, so a second verdict over the same source does not
    ask again (there are no retries)."""

    def __init__(self, gh: Any, repo: str):
        self.gh, self.repo = gh, repo
        self._memo: dict[str, tuple[bool, Any]] = {}

    def _once(self, key: str, fn) -> Any:
        if key not in self._memo:
            try:
                self._memo[key] = (True, fn())
            except _Unread as exc:
                self._memo[key] = (False, exc)
            except Exception as exc:                           # noqa: BLE001
                _log.debug("push access reader %s failed", key, exc_info=True)
                self._memo[key] = (False, _Unread(f"{key}: {str(exc).strip()}"))
        ok, value = self._memo[key]
        if not ok:
            raise type(value)(str(value), value.raw)
        return value

    def _get(self, path: str, *, paginate: bool = False, kind: str = "",
             key: str | None = None, what: str = "",
             forbidden_expected: bool = False) -> Any:
        try:
            kw = {"quiet_forbidden": True} if forbidden_expected else {}
            text = self.gh.run_gh_api(path, paginate=paginate,
                                      quiet_not_found=True, **kw)
        except Exception as exc:                               # noqa: BLE001
            if kind and _not_found_is_an_answer(kind, exc):
                return None
            raise _Unread(f"{what or path} could not be read "
                          f"({str(exc).strip()})", raw=str(exc).strip())
        try:
            return _paged(text, key) if paginate else json.loads(text)
        except ValueError as exc:
            raise _Unread(f"{what or path} returned an unexpected body ({exc})")

    def _repository(self) -> dict:
        def read():
            body = self._get(f"repos/{self.repo}", what="the repository")
            if not isinstance(body, dict):
                raise _Unread("the repository endpoint returned no object")
            return body
        return self._once("repository", read)

    def is_admin(self) -> bool:
        """The caller's admin right, from the repository's own
        `permissions.admin`. Only an explicit True counts."""
        perms = self._repository().get("permissions")
        return isinstance(perms, dict) and perms.get("admin") is True

    def default_branch(self) -> str:
        def read():
            body = self._repository()
            branch = body.get("default_branch")
            if not branch:
                raise _Unread("the repository reported no default branch")
            return str(branch)
        return self._once("default_branch", read)

    def environments(self) -> list[dict]:
        def read():
            envs = self._get(f"repos/{self.repo}/environments?{_PER_PAGE}",
                             paginate=True, key="environments",
                             what="the environment list")
            _log.debug("push access: %d environment(s)", len(envs))
            if any(not isinstance(e, dict) or not e.get("name")
                   for e in envs):
                raise _Unread("the environment list held an entry with no "
                              "name")
            return envs
        return self._once("environments", read)

    def branch_policies(self, env: str) -> list[dict]:
        return self._once(f"policies:{env}", lambda: self._get(
            f"repos/{self.repo}/environments/{_env_segment(env)}"
            f"/deployment-branch-policies?{_PER_PAGE}", paginate=True,
            key="branch_policies",
            what=f"the deployment branch policies of `{env}`"))

    def rulesets(self) -> list[dict]:
        def read():
            listed = self._get(
                f"repos/{self.repo}/rulesets?includes_parents=true&{_PER_PAGE}",
                paginate=True, key=None, what="the rulesets")
            details = []
            for item in listed:
                rid = item.get("id") if isinstance(item, dict) else None
                if rid is None:
                    raise _Unread("the rulesets list held an entry with no id")
                body = self._get(
                    f"repos/{self.repo}/rulesets/{rid}?includes_parents=true",
                    what=f"ruleset {rid}")
                if not isinstance(body, dict):
                    raise _Unread(f"ruleset {rid} was not an object")
                details.append(body)
            _log.debug("push access: %d ruleset(s)", len(details))
            return details
        return self._once("rulesets", read)

    def classic_rules(self) -> list[dict]:
        """Classic branch protection RULES (patterns). Only GraphQL lists
        them, and it answers a non-admin with an empty list rather than an
        error, so anything short of an admin's answer is unread, never
        "none"."""
        def read():
            if not self.is_admin():
                raise _Unread(
                    "classic branch protection rules are readable only by a "
                    "repository admin (GitHub answers anyone else with an "
                    "empty list, which is not the same as none)")
            owner, _, name = self.repo.partition("/")
            try:
                text = self.gh.run_gh_api(
                    "graphql", method="POST",
                    fields={"query": _CLASSIC_QUERY, "owner": owner,
                            "name": name})
                body = json.loads(text)
                repo = body["data"]["repository"]
                rules = repo["branchProtectionRules"]
            except Exception as exc:                           # noqa: BLE001
                raise _Unread(f"classic branch protection rules could not be "
                              f"read ({str(exc).strip()})")
            if repo.get("viewerPermission") != "ADMIN":
                raise _Unread(
                    "classic branch protection rules are readable only by a "
                    "repository admin (GitHub answers anyone else with an "
                    "empty list, which is not the same as none)")
            nodes = rules.get("nodes") if isinstance(rules, dict) else None
            total = rules.get("totalCount") if isinstance(rules, dict) else None
            if (not isinstance(nodes, list) or not isinstance(total, int)
                    or isinstance(total, bool)
                    or any(not isinstance(n, dict) for n in nodes)):
                raise _Unread("classic branch protection rules returned an "
                              "unexpected shape")
            if total > len(nodes):
                raise _Unread("more than 100 classic branch protection rules")
            return nodes
        return self._once("classic", read)

    def protected_branches(self) -> set[str]:
        return self._once("protected", lambda: {
            str(b.get("name")) for b in self._get(
                f"repos/{self.repo}/branches?protected=true&{_PER_PAGE}",
                paginate=True, key=None, what="the protected branch list")
            if isinstance(b, dict)})

    def branch(self, name: str) -> dict | None:
        """The branch, or None when it does not exist (P6: `branch`)."""
        return self._once(f"branch:{name}", lambda: self._get(
            f"repos/{self.repo}/branches/{_branch_segment(name)}",
            kind="branch", what=f"branch `{name}`"))

    def matching_refs(self, prefix: str) -> list[str]:
        def read():
            what = f"the branches starting `{prefix}`"
            refs = self._get(
                f"repos/{self.repo}/git/matching-refs/heads/"
                f"{_branch_segment(prefix)}", paginate=True, key=None,
                what=what)
            if any(not isinstance(r, dict) or not str(
                    r.get("ref") or "").startswith("refs/heads/")
                    for r in refs):
                raise _Unread(f"{what} returned an unexpected shape")
            return [str(r["ref"])[len("refs/heads/"):] for r in refs]
        return self._once(f"refs:{prefix}", read)

    def branch_rules(self, branch: str) -> list[dict]:
        """The active rules on `branch`, from every ruleset that applies,
        repository and organization alike. GitHub's docs: the endpoint
        "Returns all active rules that apply to the specified branch", and
        rules in "evaluate" or "disabled" rulesets "are not returned".
        Readable with read access, unlike classic protection."""
        def read():
            what = f"the rules on branch `{branch}`"
            rules = self._get(
                f"repos/{self.repo}/rules/branches/{_branch_segment(branch)}"
                f"?{_PER_PAGE}", paginate=True, key=None, what=what)
            if any(not isinstance(r, dict) or not r.get("type")
                   for r in rules):
                raise _Unread(f"{what} returned an unexpected shape")
            return rules
        return self._once(f"branch rules:{branch}", read)

    def ruleset(self, rid: Any) -> dict:
        def read():
            body = self._get(
                f"repos/{self.repo}/rulesets/{rid}?includes_parents=true",
                what=f"ruleset {rid}")
            if not isinstance(body, dict):
                raise _Unread(f"ruleset {rid} was not an object")
            return body
        return self._once(f"ruleset:{rid}", read)

    def classic_protection(self, branch: str) -> dict | None:
        """Classic branch protection on `branch` (REST, admin only), or None
        when GitHub answers 404 "Branch not protected" (P6: `protection`)."""
        def read():
            try:
                body = self._get(
                    f"repos/{self.repo}/branches/{_branch_segment(branch)}"
                    "/protection", kind="protection", forbidden_expected=True,
                    what=f"classic branch protection on `{branch}` (readable "
                         "only by a repository admin)")
            except _Unread as exc:
                if _is_classic_hidden_404(exc.raw):
                    raise _ClassicHidden(str(exc), exc.raw) from None
                raise
            if body is not None and not isinstance(body, dict):
                raise _Unread(f"classic branch protection on `{branch}` was "
                              "not an object")
            return body
        return self._once(f"protection:{branch}", read)

    def _secret_names(self, key: str, path: str, what: str) -> list[str]:
        def read():
            listed = self._get(path, paginate=True, key="secrets", what=what,
                               forbidden_expected=True)
            if any(not isinstance(s, dict) or not s.get("name")
                   for s in listed):
                raise _Unread(f"{what} held an entry with no name")
            names = sorted(str(s["name"]) for s in listed)
            _log.debug("push access: %d %s", len(names), key)
            return names
        return self._once(key, read)

    def repo_secrets(self) -> list[str]:
        return self._secret_names(
            "repo secrets", f"repos/{self.repo}/actions/secrets?{_PER_PAGE}",
            "the repository secret list")

    def org_secrets(self) -> list[str]:
        return self._secret_names(
            "org secrets",
            f"repos/{self.repo}/actions/organization-secrets?{_PER_PAGE}",
            "the organisation secret list")

    def environment_secrets(self, env: str) -> list[str]:
        return self._secret_names(
            f"environment secrets:{env}",
            f"repos/{self.repo}/environments/{_env_segment(env)}"
            f"/secrets?{_PER_PAGE}", f"the secrets of `{env}`")


def _push_access_via_gh(repo: str) -> tuple[Any, str]:
    """(source, detail), or (None, reason) when `gh` cannot be used."""
    gh = _gh_utils()
    if not gh.check_prereqs():
        return None, "gh is unavailable or not authenticated (run gh auth login)"
    return _GhPushAccess(gh, repo), "the repository's settings"



def _is_glob(pattern: str) -> bool:
    return any(c in pattern for c in _GLOB_CHARS)


def _glob_regex(pattern: str, pathname: bool = False) -> re.Pattern:
    """A ref pattern as a regex. `*`, `?` and `[...]` never match `/`.

    `pathname=True` is how GitHub matches branch protection and ruleset
    patterns: Ruby's File.fnmatch with File::FNM_PATHNAME, where only `**/`
    at the start of a path segment matches any number of folders and a bare
    `**` behaves like `*` (`qa/**/*` matches `qa/a/b`; `release/**` does
    not). Docs: "Because GitHub uses the File::FNM_PATHNAME flag for the
    File.fnmatch syntax, the wildcard does not match directory separators"
    (docs.github.com, "Creating rulesets for a repository" and "Managing a
    branch protection rule"). A dot-led segment, which FNM_PATHNAME treats
    apart, cannot occur: git forbids ref components starting with `.`.

    `pathname=False` lets a bare `**` cross `/`. It is used where a wider
    reading is the safe one: the refs an ENVIRONMENT pattern may accept, and
    what a ruleset EXCLUDE may take away."""
    out, i = [], 0
    while i < len(pattern):
        c = pattern[i]
        if pattern.startswith("**", i):
            at_segment = i == 0 or pattern[i - 1] == "/"
            if pathname and at_segment and pattern.startswith("**/", i):
                out.append("(?:[^/]*/)*")
                i += 3
            else:
                out.append("[^/]*" if pathname else ".*")
                i += 2
            continue
        if c == "*":
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "[":
            end = pattern.find("]", i + 1)
            if end == -1:
                out.append(re.escape(c))
            else:
                body = pattern[i + 1:end].replace("\\", "\\\\")
                if body.startswith("!"):
                    body = "^" + body[1:]
                out.append(("(?!/)" if pathname else "") + f"[{body}]")
                i = end
        else:
            out.append(re.escape(c))
        i += 1
    return re.compile("".join(out) + r"\Z")


_RULESET_ALL = "~ALL"     # a ruleset's own "every ref" condition


def _glob_matches(pattern: str, name: str, pathname: bool = False) -> bool:
    if pattern == _RULESET_ALL:
        return True
    return bool(_glob_regex(pattern, pathname).match(name))


def _glob_prefix(pattern: str) -> str:
    cut = min((pattern.index(c) for c in _GLOB_CHARS if c in pattern),
              default=len(pattern))
    return pattern[:cut]


def _covers(cover: str, pattern: str) -> bool:
    """Does the protection pattern `cover` (read with FNM_PATHNAME, see
    `_glob_regex`) match EVERY ref the accepted `pattern` can match? Exact
    for a literal `pattern`; for a wildcard only the provable shapes (equal,
    match-all, a `**/*` or a trailing `*` over a literal prefix) — anything
    else is "not shown to cover", which can over-fail and never
    under-fail."""
    if cover == _RULESET_ALL:
        return True
    if not _is_glob(pattern):
        return _glob_matches(cover, pattern, pathname=True)
    if cover == pattern:
        return True
    if cover.endswith("**/*"):
        head = cover[:-4]
        if not _is_glob(head) and (not head or head.endswith("/")):
            return pattern.startswith(head) and len(pattern) > len(head)
    head = cover.rstrip("*")
    if len(cover) - len(head) in (1, 2) and not _is_glob(head):
        rest = pattern[len(head):]
        return pattern.startswith(head) and "/" not in rest and "**" not in rest
    return False


def _may_overlap(exclude: str, pattern: str) -> bool:
    if not _is_glob(pattern):
        return _glob_matches(exclude, pattern)
    if not _is_glob(exclude):
        return _glob_matches(pattern, exclude)
    return True


def _ruleset_patterns(rs: dict, prefix: str, default_branch: str
                      ) -> tuple[list[str], list[str]]:
    cond = (rs.get("conditions") or {}).get("ref_name") or {}

    def norm(p: str) -> str | None:
        if p == "~ALL":
            return _RULESET_ALL
        if p == "~DEFAULT_BRANCH":
            return default_branch if prefix == "refs/heads/" else None
        return p[len(prefix):] if p.startswith(prefix) else None
    inc = [q for p in cond.get("include") or [] if (q := norm(str(p)))]
    exc = [q for p in cond.get("exclude") or [] if (q := norm(str(p)))]
    return inc, exc


_ADMIN_ACTORS = {("RepositoryRole", 5), ("OrganizationAdmin", None),
                 ("OrganizationAdmin", 1), ("EnterpriseOwner", None)}


def _open_bypass_actors(rs: dict, block: str) -> list[dict] | None:
    """The bypass actors short of an admin that can skip `block` of ruleset
    `rs`, or None when the list is not readable (it is not served to readers
    without the right to edit the ruleset). Shared by the environment checks
    and the default-branch review check, so both read a bypasser alike."""
    actors = rs.get("bypass_actors")
    if not isinstance(actors, list):
        return None
    out = []
    for actor in actors:
        if not isinstance(actor, dict):
            return None
        if actor.get("bypass_mode") == "pull_request" and block != "update":
            continue
        if (actor.get("actor_type"), actor.get("actor_id")) in _ADMIN_ACTORS:
            continue
        out.append(actor)
    return out


def _bypass_state(rs: dict, block: str) -> str:
    """'clean' (nobody short of an admin), 'open' or 'unknown' (the list is
    not served to readers without admin rights) for one block."""
    actors = _open_bypass_actors(rs, block)
    return "unknown" if actors is None else "open" if actors else "clean"


_BLOCKS = {"creation": {"creation"}, "update": {"update", "pull_request"},
           "deletion": {"deletion"}}


def _fresh_approval(dismiss: Any, last_push: Any) -> str | None:
    """'held', 'unknown' or None: does an approval stop counting once new
    commits land? Without that, a credential pushes a workflow onto a pull
    request someone already approved and merges it on the old approval."""
    if dismiss is True or last_push is True:
        return "held"
    if dismiss is False and last_push is False:
        return None
    return "unknown"


def _rule_holds(rule: dict) -> str | None:
    """'held', 'unknown' or None for one ruleset rule already of a wanted
    type. A pull_request rule holds updates only when it needs at least one
    approval (with none, a credential merges its own pull request) and that
    approval is dismissed or re-asked after a new push."""
    if rule.get("type") != "pull_request":
        return "held"
    params = rule.get("parameters")
    if not isinstance(params, dict):
        return "unknown"
    count = params.get("required_approving_review_count")
    if not isinstance(count, int) or isinstance(count, bool):
        return "unknown"
    if count < 1:
        return None
    return _fresh_approval(params.get("dismiss_stale_reviews_on_push"),
                           params.get("require_last_push_approval"))


def _requirements(kind: str, pattern: str, exists: bool | None) -> list:
    """Each entry is a set of blocks of which ONE must hold."""
    if kind == "branch" and not _is_glob(pattern) and exists:
        return [{"update"}, {"deletion", "creation"}]
    return [{"creation"}, {"update"}]


def _block_state(block: str, kind: str, pattern: str, rulesets: Any,
                 classic: Any, default_branch: str) -> tuple[str, str]:
    """('held' | 'unknown' | 'absent', why) for one block on one pattern."""
    prefix = "refs/heads/" if kind == "branch" else "refs/tags/"
    target = "branch" if kind == "branch" else "tag"
    unknown: list[str] = []
    if isinstance(rulesets, _Unread):
        unknown.append(f"the rulesets: {rulesets}")
    else:
        for rs in rulesets:
            if rs.get("enforcement") != "active" or rs.get("target") != target:
                continue
            inc, exc = _ruleset_patterns(rs, prefix, default_branch)
            if not any(_covers(q, pattern) for q in inc):
                continue
            if any(_may_overlap(e, pattern) for e in exc):
                continue
            wanted = _BLOCKS[block] - ({"pull_request"} if kind == "tag"
                                       else set())
            holds = {_rule_holds(r) for r in rs.get("rules") or []
                     if isinstance(r, dict) and r.get("type") in wanted}
            if "held" not in holds and "unknown" not in holds:
                continue
            state = _bypass_state(rs, block)
            if state == "open":
                continue
            if state == "unknown":
                unknown.append(
                    f"ruleset `{rs.get('name')}`'s bypass list is not "
                    "readable without the right to edit rulesets (in "
                    "practice, admin)")
            elif "held" in holds:
                return "held", f"ruleset `{rs.get('name')}`"
            else:
                unknown.append(
                    f"ruleset `{rs.get('name')}`'s pull request rule does not "
                    "say how many approvals it needs, or whether they survive "
                    "a new push")
    if kind == "branch":
        if isinstance(classic, _Unread):
            unknown.append(str(classic))
        else:
            state, why = _classic_state(block, pattern, classic)
            if state == "held":
                return "held", why
            if state == "unknown":
                unknown.append(why)
    if unknown:
        return "unknown", "; ".join(dict.fromkeys(unknown))
    return "absent", ""


def _nobody_allowed(rule: dict, key: str) -> bool | None:
    """Does the allowance list `key` name nobody? None when it is unreadable
    (a missing list is unknown, never "nobody")."""
    allowed = rule.get(key)
    count = allowed.get("totalCount") if isinstance(allowed, dict) else None
    if not isinstance(count, int) or isinstance(count, bool):
        return None
    return count == 0


def _classic_holds(rule: dict, block: str) -> str | None:
    """'held', 'unknown' or None: does this one classic rule hold `block`?"""
    if block == "deletion":
        return "held" if rule.get("allowsDeletions") is False else None
    pushes_closed = (_nobody_allowed(rule, "pushAllowances")
                     if rule.get("restrictsPushes") is True else False)
    if block == "creation":
        if rule.get("blocksCreations") is not True:
            return None
        return {True: "held", None: "unknown"}.get(pushes_closed)
    if pushes_closed:
        return "held"
    held = _classic_reviews_hold(rule)
    return "unknown" if held is None and pushes_closed is None else held


def _classic_reviews_hold(rule: dict) -> str | None:
    if rule.get("requiresApprovingReviews") is not True:
        return None
    reviews = _nobody_allowed(rule, "bypassPullRequestAllowances")
    if reviews is None:
        return "unknown"
    if not reviews:
        return None
    count = rule.get("requiredApprovingReviewCount")
    if not isinstance(count, int) or isinstance(count, bool):
        return "unknown"
    if count < 1:
        return None
    return _fresh_approval(rule.get("dismissesStaleReviews"),
                           rule.get("requireLastPushApproval"))


def _rules_may_meet(rule_pattern: str, pattern: str) -> bool:
    """Can the classic rule `rule_pattern` match a ref the accepted `pattern`
    accepts? Two wildcards meet unless their literal prefixes or (with no
    `**`) their folder depths rule it out; anything else is "may"."""
    if not _is_glob(pattern):
        return _glob_matches(rule_pattern, pattern, pathname=True)
    if not _is_glob(rule_pattern):
        return _glob_matches(pattern, rule_pattern)
    a, b = _glob_prefix(rule_pattern), _glob_prefix(pattern)
    if not (a.startswith(b) or b.startswith(a)):
        return False
    if "**" not in rule_pattern and "**" not in pattern:
        if "[" in rule_pattern + pattern:
            return True
        return rule_pattern.count("/") == pattern.count("/")
    return True


def _classic_state(block: str, pattern: str, classic: list[dict]
                   ) -> tuple[str, str]:
    """('held' | 'unknown' | 'absent', why) from classic protection alone.

    GitHub applies ONE classic rule to a branch, never a combination: a rule
    naming the branch exactly outranks every wildcard rule, and among
    wildcard rules the oldest wins (docs.github.com, "About protected
    branches"). The rules' order is not read, so where wildcard rules that
    disagree may both apply, the answer is unknown, never held."""
    meeting = [(p, r) for r in classic
               if (p := str(r.get("pattern") or ""))
               and _rules_may_meet(p, pattern)]
    if not _is_glob(pattern):
        exact = [(p, r) for p, r in meeting if not _is_glob(p)]
        applying = exact[:1] or meeting
        covering = applying
    else:
        applying = meeting
        covering = [(p, r) for p, r in meeting if _covers(p, pattern)]
    states = {p: _classic_holds(r, block) for p, r in applying}
    held = [p for p, _ in covering if states[p] == "held"]
    if not held:
        unsure = [p for p, _ in covering if states[p] == "unknown"]
        if unsure:
            return "unknown", (
                f"classic rule `{unsure[0]}` does not say how many approvals "
                "it needs, or whether they survive a new push")
        return "absent", ""
    rivals = [p for p, _ in applying if states[p] != "held"]
    if not rivals:
        return "held", f"classic rule `{held[0]}`"
    if any(not _is_glob(p) and states[p] is None for p in rivals):
        return "absent", ""
    return "unknown", (
        f"classic rules `{held[0]}` and `{rivals[0]}` both may match; GitHub "
        "applies only one rule to a branch (an exact name first, else the "
        "oldest), and their order is not read here")


_BLOCK_WORDS = {"creation": "creating it", "update": "pushing to it",
                "deletion": "deleting it"}


def _pattern_state(src: Any, kind: str, pattern: str, rulesets: Any,
                   classic: Any, default_branch: str,
                   accepts_unprotected: bool) -> tuple[str, str]:
    """('closed' | 'open' | 'unknown', why) for one accepted ref pattern.

    `accepts_unprotected` is False under "protected branches only", where an
    existing unprotected branch is not an accepted ref at all."""
    label = f"`{pattern}`" + (" (tag)" if kind == "tag" else "")
    exists: bool | None = None
    if kind == "branch" and not _is_glob(pattern):
        try:
            body = src.branch(pattern)
        except _Unread as exc:
            return "unknown", f"{label}: {exc}"
        exists = body is not None
        if exists and accepts_unprotected and \
                isinstance(body, dict) and body.get("protected") is False:
            return "open", (f"{label} exists and nothing protects it, so any "
                            "push credential can push a workflow to it")
    missing: list[str] = []
    unknown: list[str] = []
    for options in _requirements(kind, pattern, exists):
        states = [(b, *_block_state(b, kind, pattern, rulesets, classic,
                                    default_branch)) for b in sorted(options)]
        if any(s == "held" for _, s, _ in states):
            continue
        unk = [why for _, s, why in states if s == "unknown"]
        if unk:
            unknown += unk
        else:
            missing.append(" or ".join(_BLOCK_WORDS[b] for b, _, _ in states))
    if not missing and not unknown:
        return "closed", f"{label} is closed"
    if not missing and kind == "branch" and _is_glob(pattern) \
            and accepts_unprotected:
        prefix = _glob_prefix(pattern)
        if prefix:
            try:
                refs = src.matching_refs(prefix)
                protected = src.protected_branches() if refs else set()
            except _Unread as exc:
                refs, protected = [], set()
                unknown.append(str(exc))
            hit = next((r for r in refs
                        if _glob_matches(pattern, r, pathname=True)
                        and r not in protected), None)
            if hit:
                return "open", (
                    f"{label} matches `{hit}`, which exists and nothing "
                    "protects, so any credential that can push workflow "
                    "files can push one to it")
    if missing:
        what = "a branch" if kind == "branch" else "a tag"
        if exists is True:
            return "open", (f"{label} exists, and nothing blocks "
                            f"{'; nor '.join(missing)} — any push credential "
                            "can push a workflow to it")
        lead = (" does not exist yet, and" if exists is False else ":")
        return "open", (f"{label}{lead} nothing blocks "
                        f"{'; nor '.join(missing)} — any push credential "
                        f"can make {what} it accepts")
    return "unknown", (f"{label}: whether it is closed could not be "
                       f"established — {'; '.join(dict.fromkeys(unknown))}")


def _source(fn) -> Any:
    try:
        return fn()
    except _Unread as exc:
        return exc


def _environment_branch_verdict(src: Any, env: dict) -> tuple[str, str]:
    """(pass | fail | unmeasured, why) for one in-scope environment."""
    name = env["name"]
    reviewers = _reviewer_count(env)
    if reviewers:
        return "pass", f"`{name}` requires a reviewer"
    policy = env.get("deployment_branch_policy")
    if policy is None:
        return "fail", (f"`{name}` accepts any branch and needs no reviewer")
    if not isinstance(policy, dict):
        return "unmeasured", f"`{name}`'s branch policy is not readable"
    try:
        default_branch = src.default_branch()
    except _Unread as exc:
        return "unmeasured", f"`{name}`: {exc}"
    classic = _source(src.classic_rules)
    if policy.get("protected_branches") is True and \
            not P1_RULESET_ONLY_BRANCH_COUNTS_AS_PROTECTED:
        if isinstance(classic, _Unread):
            return "unmeasured", (
                f"`{name}` accepts \"protected branches\", which only classic "
                f"branch protection rules decide — {classic}")
        patterns = list(dict.fromkeys(
            str(r.get("pattern")) for r in classic if r.get("pattern")))
        if not patterns:
            return "fail", (
                f"`{name}` accepts \"protected branches\", and the repository "
                "has no classic branch protection rule, in which case GitHub "
                "lets every branch and tag deploy to it; it needs no reviewer")
        states = [_pattern_state(src, "branch", p, [], classic,
                                 default_branch, accepts_unprotected=False)
                  for p in patterns]
        opened = [why for s, why in states if s == "open"]
        if opened:
            return "fail", (f"`{name}` accepts protected branches, and "
                            f"{_capped(opened, 2)}")
        unsettled = [why for s, why in states if s == "unknown"]
        if unsettled:
            return "unmeasured", f"`{name}`: {_capped(unsettled, 2)}"
        return "pass", (f"`{name}` accepts only branches matching a classic "
                        "protection rule, and every such rule blocks "
                        "creating and pushing")
    rulesets = _source(src.rulesets)
    if policy.get("protected_branches") is True:
        patterns: list[tuple[str, str]] = []
        unread: list[str] = []
        if P1_RULESET_ONLY_BRANCH_COUNTS_AS_PROTECTED:
            if isinstance(rulesets, _Unread):
                unread.append(str(rulesets))
            else:
                for rs in rulesets:
                    if rs.get("enforcement") == "active" and \
                            rs.get("target") == "branch":
                        inc, _ = _ruleset_patterns(rs, "refs/heads/",
                                                   default_branch)
                        patterns += [("branch", "**" if p == _RULESET_ALL
                                      else p) for p in inc]
        if isinstance(classic, _Unread):
            unread.append(str(classic))
        else:
            patterns += [("branch", str(r.get("pattern")))
                         for r in classic if r.get("pattern")]
        states = [_pattern_state(src, k, p, rulesets, classic, default_branch,
                                 accepts_unprotected=False)
                  for k, p in dict.fromkeys(patterns)]
        opened = [why for s, why in states if s == "open"]
        if opened:
            return "fail", (f"`{name}` accepts protected branches, and "
                            f"{_capped(opened, 2)}")
        if unread:
            return "unmeasured", (
                f"`{name}` accepts protected branches, and which branches "
                f"those are could not be read in full — "
                f"{'; '.join(unread)}")
        unsettled = [why for s, why in states if s == "unknown"]
        if unsettled:
            return "unmeasured", f"`{name}`: {_capped(unsettled, 2)}"
        if not states:
            return "fail", (f"`{name}` accepts \"protected branches\", and "
                            "with none protected GitHub lets every branch "
                            "and tag deploy")
        return "pass", (f"`{name}` accepts only protected branches, and every "
                        "protected pattern is closed")
    if policy.get("custom_branch_policies") is True:
        try:
            entries = src.branch_policies(name)
        except _Unread as exc:
            return "unmeasured", f"`{name}`: {exc}"
        states = []
        for entry in entries:
            if not isinstance(entry, dict) or not entry.get("name"):
                return "unmeasured", (f"`{name}`: a deployment branch policy "
                                      "entry had no name")
            kind = entry.get("type") or "branch"
            if kind not in ("branch", "tag"):
                return "unmeasured", (f"`{name}`: a deployment branch policy "
                                      f"entry has the unknown type `{kind}`")
            states.append(_pattern_state(
                src, kind, str(entry["name"]), rulesets, classic,
                default_branch, accepts_unprotected=True))
        opened = [why for s, why in states if s == "open"]
        if opened:
            return "fail", f"`{name}`: {_capped(opened, 2)}"
        unsettled = [why for s, why in states if s == "unknown"]
        if unsettled:
            return "unmeasured", f"`{name}`: {_capped(unsettled, 2)}"
        return "pass", (f"`{name}` accepts only branches and tags a "
                        "non-admin push credential can neither create nor "
                        "move")
    return "unmeasured", (f"`{name}` has a branch policy this check does not "
                          "recognise")


def _reviewer_rules(env: dict) -> list[dict]:
    """The environment's required-reviewer rules. A rule list or reviewer
    list of an unexpected shape raises `_Unread`: it is not zero reviewers."""
    rules = env.get("protection_rules")
    if not isinstance(rules, list) or any(
            not isinstance(r, dict) for r in rules):
        raise _Unread(f"`{env['name']}`'s protection rules have an "
                      "unexpected shape")
    found = [r for r in rules if r.get("type") == "required_reviewers"]
    if any(not isinstance(r.get("reviewers"), list) for r in found):
        raise _Unread(f"`{env['name']}`'s required reviewer list has an "
                      "unexpected shape")
    return found


def _reviewer_count(env: dict) -> int:
    return sum(len(r["reviewers"]) for r in _reviewer_rules(env))


def _self_review_allowed(env: dict) -> bool:
    return not any(r.get("prevent_self_review") is True
                   for r in _reviewer_rules(env))


def _inventory(src: Any) -> dict[str, Any]:
    repo_s, org_s = _source(src.repo_secrets), _source(src.org_secrets)
    reasons = [str(x) for x in (repo_s, org_s) if isinstance(x, _Unread)]
    repo_names = None if isinstance(repo_s, _Unread) else repo_s
    org_names = None if isinstance(org_s, _Unread) else org_s
    status = ("measured" if not reasons else
              "unmeasured" if len(reasons) == 2 else "partial")
    names = (repo_names or []) + (org_names or [])
    return {"status": status, "repo_secrets": repo_names,
            "org_secrets": org_names,
            "high_value": sorted(n for n in set(names)
                                 if _HIGH_VALUE_SECRET.search(n.upper())),
            "reason": "; ".join(reasons)}


def _not_checked_block(reason: str) -> dict[str, Any]:
    return {"status": "not_checked", "reason": reason, "environments": [],
            "inventory": {"status": "not_checked", "repo_secrets": None,
                          "org_secrets": None, "high_value": [],
                          "reason": reason},
            "tier1_gap": _TIER1_GAP, "credential_note": _CREDENTIAL_NOTE}


def _push_access(repo: str | None, fetcher) -> tuple[
        tuple[str, str], tuple[str, str], dict[str, Any]]:
    """((F11 outcome, evidence), (F12 outcome, evidence), push_access block)."""
    if not repo:
        reason = ("environment and secret settings are read over the API, and "
                  "this scan had no repository to read them from — that needs "
                  "`gh` authenticated (`gh auth login`) and a GitHub remote "
                  "to derive `owner/name` from")
        both = ("unmeasured", f"unmeasured: {reason}")
        return both, both, _not_checked_block(reason)
    try:
        src, detail = fetcher(repo)
    except Exception as exc:                                   # noqa: BLE001
        src, detail = None, f"the settings could not be read ({exc})"
    if src is None:
        both = ("unmeasured", f"unmeasured: {detail}")
        return both, both, _not_checked_block(detail)

    inventory = _inventory(src)
    try:
        envs = src.environments()
    except _Unread as exc:
        both = ("unmeasured", f"unmeasured: {exc}")
        return both, both, {
            "status": "unmeasured", "reason": str(exc), "environments": [],
            "inventory": inventory, "tier1_gap": _TIER1_GAP,
            "credential_note": _CREDENTIAL_NOTE}

    rows: list[dict[str, Any]] = []
    could_fail: list[str] = []
    approval_could_fail: list[str] = []
    for env in envs:
        name = str(env["name"])
        try:
            _reviewer_rules(env)
        except _Unread as exc:
            rows.append({"name": name,
                         "managed": name in _MANAGED_ENVIRONMENTS,
                         "admins_can_bypass":
                             env.get("can_admins_bypass") is True,
                         "reviewers": None, "has_rules": True,
                         "branch_check": "unmeasured",
                         "branch_check_why": str(exc),
                         "approval_check": "unmeasured",
                         "approval_check_why": ""})
            continue
        row = {"name": name, "managed": name in _MANAGED_ENVIRONMENTS,
               "admins_can_bypass": env.get("can_admins_bypass") is True,
               "reviewers": _reviewer_count(env),
               "has_rules": (env.get("deployment_branch_policy") is not None
                             or _reviewer_count(env) > 0)}
        if row["managed"]:
            try:
                held = src.environment_secrets(name)
            except _Unread as exc:
                held, unread = None, str(exc)
            if held is None:
                verdict, why = _environment_branch_verdict(src, env)
                if verdict != "pass":
                    could_fail.append(
                        f"`{name}` is GitHub-managed, its secrets could not "
                        f"be read ({unread}), and {why}")
                if row["reviewers"] and _self_review_allowed(env):
                    approval_could_fail.append(
                        f"`{name}` is GitHub-managed, its secrets could not "
                        f"be read ({unread}), and it lets whoever started a "
                        "run approve it")
            if not held:
                row.update(branch_check="info", approval_check="info", branch_check_why=(
                    f"`{name}` is GitHub-managed; can't tell whether it holds "
                    f"secrets ({unread})" if held is None else
                    f"`{name}` is GitHub-managed and holds no secret"),
                    approval_check_why="")
                rows.append(row)
                continue
        verdict, why = _environment_branch_verdict(src, env)
        row.update(branch_check=verdict, branch_check_why=why)
        if row["reviewers"]:
            allowed = _self_review_allowed(env)
            row.update(approval_check="fail" if allowed else "pass", approval_check_why=(
                f"`{name}` lets whoever started a run approve it" if allowed
                else f"`{name}` blocks self-review"))
        else:
            row.update(approval_check="not_applicable", approval_check_why="")
        rows.append(row)
    block = {"status": "measured", "reason": "", "environments": rows,
             "inventory": inventory, "tier1_gap": _TIER1_GAP,
             "credential_note": _CREDENTIAL_NOTE}

    judged = [r for r in rows if r["branch_check"] != "info"]
    cant_tell = [r["branch_check_why"] for r in rows
                 if r["branch_check"] == "info"
                 and "can't tell" in r["branch_check_why"]]
    if not judged:
        branch = _zero_environments(cant_tell, bool(rows))
    else:
        failed = [r["branch_check_why"] for r in judged if r["branch_check"] == "fail"]
        unsettled = [r["branch_check_why"] for r in judged if r["branch_check"] == "unmeasured"]
        if failed:
            branch = ("fail", (
                f"{len(failed)} of {len(judged)} environment(s) can be "
                "reached from a branch any push credential can make, and "
                "need no reviewer, so a workflow pushed to such a branch "
                "gets their secrets and cloud logins with no review and no "
                "merge; an environment any branch can use protects nothing "
                "from a pushed workflow: " + _capped(failed, 6)
                + ". Restrict each "
                "to \"Selected branches and tags\" naming protected branches "
                "whose rules block creating and pushing, or to \"Protected "
                "branches only\" with a classic branch protection rule on "
                "every protected pattern that turns on \"Restrict who can "
                "push to matching branches\" (nobody listed) and \"Restrict "
                "pushes that create matching branches\" (rulesets do not "
                "count for that option) — or add a required reviewer"))
        elif unsettled or could_fail:
            branch = ("unmeasured", "unmeasured: "
                   + _capped(unsettled + could_fail, 4))
        else:
            branch = ("pass", (
                f"every one of {len(judged)} environment(s) is limited to "
                "branches and tags a non-admin push credential can neither "
                "create nor move, or requires a reviewer"))
    reviewed = [r for r in rows
                if r.get("approval_check") in ("pass", "fail")]
    approval_could_fail += [r["branch_check_why"] for r in rows
                            if r["approval_check"] == "unmeasured"]
    if approval_could_fail and not any(
            r["approval_check"] == "fail" for r in reviewed):
        approval = ("unmeasured", "unmeasured: "
                    + _capped(approval_could_fail, 4))
    elif not reviewed:
        approval = ("not_applicable", (
            "not applicable: no environment requires a reviewer (whether "
            "environments need one is the branch-restriction check's "
            "question)"))
    else:
        selfish = [r["name"] for r in reviewed if r["approval_check"] == "fail"]
        approval = ("fail", (
            f"{len(selfish)} of {len(reviewed)} environment(s) with required "
            "reviewers let whoever started a run approve it: "
            + _capped([f"`{n}`" for n in selfish], 6, ", ")
            + ". A leaked reviewer's credential approves its own run; turn "
            "on \"Prevent self-review\" for each")) if selfish else (
            "pass", (f"every one of {len(reviewed)} environment(s) with "
                     "required reviewers blocks self-review"))
    return branch, approval, block


def _zero_environments(cant_tell: list[str], any_env: bool
                       ) -> tuple[str, str]:
    """No environment to judge: NOT APPLICABLE, whatever the secrets are.

    Readable repository and organisation secrets are
    `sec.secrets.environment-scoped`'s question; failing here too would make
    one setup cost two checks. A GitHub-managed environment whose secrets cannot be read might be in
    scope, so that one case stays unmeasured."""
    if cant_tell:
        return "unmeasured", (
            "unmeasured: the only environments are GitHub-managed ones, "
            "and whether they hold secrets could not be read: "
            + _capped(cant_tell, 2))
    where = ("no environments" if not any_env else
             "no environments other than GitHub-managed ones holding nothing")
    return "not_applicable", (
        f"not applicable: {where}, so there is no environment to restrict "
        "(whether secrets sit outside one is the environment-scoped secrets "
        "check's question)")


def _secret_names_in_order(names: list[str]) -> list[str]:
    """Likely high-value names first (a sort order, not a severity)."""
    return sorted(names, key=lambda n: (
        not _HIGH_VALUE_SECRET.search(n.upper()), n))


_SCOPED_FIX = (
    "To fix each one: pick or create an environment that passes the "
    "branch-restriction check above, re-enter the secret's value there "
    "(GitHub never shows a stored value, so only you can do this step), "
    "point the jobs that use it at that environment, then delete the "
    "repository or organisation copy. What this can break: a job on a pull "
    "request or on a branch the environment does not accept can no longer "
    "read the secret; give that job an environment with a required "
    "reviewer, or stop it needing the secret")
_SECRET_NAME_CAP = 10
_SCOPED_ORG_FIX = (
    "; for an organisation secret, narrowing its repository access to the "
    "repositories that need it is the alternative")


def _secrets_scoped(inventory: dict[str, Any]) -> tuple[str, str]:
    """(outcome, evidence) for `sec.secrets.environment-scoped`.

    Pass: no repository- or organisation-level secret is readable here (no
    secrets at all included). Fail: at least one is, from any branch a push
    credential creates. Unmeasured when a list cannot be read — unless the
    list that WAS read already proves the fail, which no unread list can
    undo."""
    repo_names = inventory.get("repo_secrets")
    org_names = inventory.get("org_secrets")
    reason = inventory.get("reason") or "the secret lists were not read"
    if inventory.get("status") == "not_checked":
        return "unmeasured", f"unmeasured: {reason}"
    parts = []
    for label, names in (("repository", repo_names),
                         ("organisation", org_names)):
        if names:
            parts.append(f"{len(names)} {label} secret(s): " + _capped(
                [f"`{n}`" for n in _secret_names_in_order(names)],
                _SECRET_NAME_CAP, ", "))
    if parts:
        total = len(repo_names or []) + len(org_names or [])
        unread = ("" if inventory.get("status") == "measured" else
                  f" (the other list could not be read: {reason}, so this "
                  "may not be all of them)")
        return "fail", (
            f"any workflow pushed to any branch of this repository can read "
            f"these {total} secret(s), so one leaked push credential exposes "
            "them all, with no review and no merge — " + "; ".join(parts)
            + unread + ". The fix is to move them into an environment that "
            "only protected branches can use, one that passes "
            "`sec.environments.branch-restricted`. "
            + _SCOPED_FIX + (_SCOPED_ORG_FIX if org_names else ""))
    if inventory.get("status") == "measured":
        return "pass", ("no repository or organisation secret is readable "
                        "here; every secret this repository uses lives in an "
                        "environment, or there are none")
    return "unmeasured", (
        f"unmeasured: the secret lists could not be read in full ({reason})"
        + _secrets_hint(reason))


def _secrets_hint(reason: str) -> str:
    """What to change so the secret lists can be read, from the 403 itself:
    a token not authorised for single sign-on needs that, not more rights.
    Otherwise GitHub's own answer, quoted in the reason, says what it wants."""
    if "SAML" in reason:
        return ("; authorise the token for the organisation's SAML single "
                "sign-on")
    if "IP allow list" in reason:
        return "; run from an address the organisation's IP allow list permits"
    return ""



_REVIEW_FACT = "sec.default-branch.review-required"

_REVIEW_FIX = (
    "Turn on, in a ruleset that targets the default branch (or in its "
    "classic branch protection): \"Require a pull request before merging\" "
    "with at least 1 required approval, plus \"Dismiss stale pull request "
    "approvals when new commits are pushed\" or \"Require approval of the "
    "most recent reviewable push\"")

_ROLE_NAMES = {5: "repository admins"}


def _actor_label(actor: Any) -> str:
    """A ruleset bypass actor in plain words, from GitHub's documented
    `actor_type` / `actor_id` / `bypass_mode`."""
    if not isinstance(actor, dict):
        return "an actor of unexpected shape"
    kind, aid = actor.get("actor_type"), actor.get("actor_id")
    label = {"OrganizationAdmin": "organization admins",
             "EnterpriseOwner": "enterprise owners",
             "DeployKey": "deploy keys"}.get(str(kind))
    if label is None and kind == "RepositoryRole":
        label = _ROLE_NAMES.get(aid, f"repository role {aid}")
    if label is None:
        word = "app" if kind == "Integration" else str(kind or "actor").lower()
        label = f"{word} {aid}"
    if actor.get("bypass_mode") == "pull_request":
        label += " (when merging a pull request)"
    return label


class _Source:
    """One source of the default branch's pull request rule: its parameters
    (the rules endpoint's names), the actors short of an admin that may skip
    it as {identity: label} (None when that list could not be read), the
    admins that may, and why the list was not read."""

    def __init__(self, params: dict, bypass: dict | None, admins: list[str],
                 unread: str = "", pr_only: bool = False):
        self.params, self.bypass, self.admins = params, bypass, admins
        self.unread, self.pr_only = unread, pr_only


_CLASSIC_KINDS = {"users": ("User", "login", "user"),
                  "teams": ("Team", "slug", "team"),
                  "apps": ("Integration", "slug", "app")}


def _ruleset_source(src: Any, rule: dict) -> tuple[Any, str]:
    """(source, skip note) for one pull_request rule from the rules endpoint;
    source is None when the ruleset's own detail says it is not actively
    enforced."""
    p = rule.get("parameters")
    params = p if isinstance(p, dict) else {}
    rid = rule.get("ruleset_id")
    if rid is None:
        return _Source(params, None, [], "a pull request rule did not name "
                       "its ruleset, so who may bypass it was not read"), ""
    try:
        rs = src.ruleset(rid)
    except _Unread as exc:
        return _Source(params, None, [], f"who may bypass ruleset {rid} could "
                       f"not be read ({exc})"), ""
    name = rs.get("name") or rid
    enforcement = rs.get("enforcement")
    if enforcement is not None and enforcement != "active":
        return None, (f"ruleset `{name}` requires review but is in "
                      f"`{enforcement}` mode, which enforces nothing")
    open_ = _open_bypass_actors(rs, "update")
    if open_ is None:
        return _Source(params, None, [], f"ruleset `{name}`'s bypass list is "
                       "not readable without the right to edit it"), ""
    admins = [_actor_label(a) for a in rs["bypass_actors"]
              if isinstance(a, dict)
              and (a.get("actor_type"), a.get("actor_id")) in _ADMIN_ACTORS]
    bypass = {(a.get("actor_type"), a.get("actor_id")): _actor_label(a)
              for a in open_}
    pr_only = any(a.get("bypass_mode") == "pull_request" for a in open_)
    return _Source(params, bypass, admins, pr_only=pr_only), ""


def _classic_source(body: dict) -> Any:
    """The classic protection body as a source; None when it requires no
    pull request. Raises `_Unread` on a shape it cannot read."""
    reviews = body.get("required_pull_request_reviews")
    if reviews is None:
        return None
    if not isinstance(reviews, dict):
        raise _Unread("classic branch protection's pull request settings "
                      "have an unexpected shape")
    params = {
        "required_approving_review_count":
            reviews.get("required_approving_review_count"),
        "dismiss_stale_reviews_on_push": reviews.get("dismiss_stale_reviews"),
        "require_last_push_approval": reviews.get("require_last_push_approval"),
    }
    admins: list[str] = []
    enforce = body.get("enforce_admins")
    if not (isinstance(enforce, dict) and enforce.get("enabled") is True):
        admins.append("repository admins (classic protection does not apply "
                      "to administrators)")
    allow = reviews.get("bypass_pull_request_allowances")
    odd = _Source(params, None, admins, "classic branch protection's bypass "
                  "allowances have an unexpected shape")
    if allow is None:
        return _Source(params, {}, admins)
    if not isinstance(allow, dict):
        return odd
    bypass: dict = {}
    for key, (kind, field, word) in _CLASSIC_KINDS.items():
        items = allow.get(key) or []
        if not isinstance(items, list):
            return odd
        for item in items:
            if not (isinstance(item, dict) and item.get(field)):
                return odd
            bypass[("classic", kind, item[field])] = f"{word} `{item[field]}`"
    return _Source(params, bypass, admins)


def _same_kind_elsewhere(actor: tuple, source: Any) -> bool:
    """Could `actor` be listed in `source` under the other scheme's name?"""
    def kind(a: tuple) -> Any:
        return a[1] if a[0] == "classic" else a[0]
    for other in source.bypass or {}:
        if (kind(other) == kind(actor)
                and (other[0] == "classic") != (actor[0] == "classic")):
            return True
    return False


def _layered(params: list[dict]) -> dict:
    """One pull_request rule standing for every source that applies. GitHub
    enforces the most restrictive version of each rule, so: the highest
    approval count, and either source's stale-approval switch. A count of
    unexpected shape leaves the total unknown unless another already needs
    an approval."""
    counts = [p.get("required_approving_review_count") for p in params]
    ints = [c for c in counts
            if isinstance(c, int) and not isinstance(c, bool)]
    count = (max(ints) if ints and (max(ints) >= 1 or len(ints) == len(counts))
             else None)

    def either(key: str) -> Any:
        vals = [p.get(key) for p in params]
        if any(v is True for v in vals):
            return True
        return False if all(v is False for v in vals) else None
    return {"type": "pull_request", "parameters": {
        "required_approving_review_count": count,
        "dismiss_stale_reviews_on_push": either("dismiss_stale_reviews_on_push"),
        "require_last_push_approval": either("require_last_push_approval")}}


def _holds(group: list) -> bool:
    return bool(group) and _rule_holds(
        _layered([g.params for g in group])) == "held"


def _bypass_verdict(label: str, count: Any, found: list, sources: list[str],
                    unread: list[str], hidden: bool) -> tuple[str, str]:
    """The verdict once the layered rule holds: does it hold for everyone
    short of an admin? GitHub layers every source, so an actor escapes only
    when it may skip every source that would hold it."""
    rule = (f"{label} requires a pull request with {count} approving "
            "review(s), and an approval stops counting once new commits are "
            f"pushed ({' and '.join(sources)})")
    known = [g for g in found if g.bypass is not None]
    labels: dict = {}
    for g in known:
        labels.update(g.bypass)
    escaped = [] if (hidden or unread) else [
        actor for actor in labels
        if not _holds([g for g in found if actor not in (g.bypass or {})])]
    admins = list(dict.fromkeys(a for g in found for a in g.admins))
    if escaped:
        names = _capped([labels[a] for a in escaped], 6, ", ")
        pr_only = any(g.pr_only and set(g.bypass or {}) & set(escaped)
                      for g in found)
        return "fail", (
            f"{rule}, but {names} can skip it from a bypass list, so a leaked "
            f"credential of any of these can land code on {label} with no "
            "review"
            + (" (\"For pull requests only\" bypass still lets them merge "
               "their own pull request without the required approval)"
               if pr_only else "")
            + ". Remove them from the bypass list (the ruleset's, or classic "
            "branch protection's \"Allow specified actors to bypass required "
            "pull requests\"); \"For pull requests only\" bypass is not "
            "enough, because GitHub then lets the actor \"bypass any branch "
            "protections and merge that pull request\". Leave only admins, "
            "who can change these settings anyway")
    clean = _holds(known) and all(
        _holds([g for g in known if a not in g.bypass
                and not _same_kind_elsewhere(a, g)]) for a in labels)
    if not clean or len(known) < len(found):
        why = [g.unread for g in found if g.bypass is None and g.unread]
        if hidden:
            why.append("classic branch protection is hidden from this reader "
                       "(GitHub answers a reader without admin rights Not "
                       "Found), so whether it holds them could not be read")
        why += unread
        listed = (" " + _capped(list(labels.values()), 6, ", ")
                  + " may skip part of it;") if labels else ""
        return "unmeasured", (
            f"unmeasured: {rule}, but who may bypass it could not be fully "
            f"read:{listed} " + "; ".join(dict.fromkeys(why))
            + " — anyone short of an admin on a bypass list would let a "
            "leaked credential land code with no review; a repository admin "
            "can confirm by re-running this scan")
    tail = ""
    if labels:
        tail += (" " + _capped(list(labels.values()), 6, ", ") + " may skip "
                 "one source, but another still holds them.")
    if admins:
        who = _capped(admins, 4, ", ")
        tail += (" " + who[:1].upper() + who[1:] + " can also skip it; an "
                 "admin can change these settings anyway, so an admin's "
                 "token is a separate risk.")
    elif not labels and not unread:
        tail += " Nobody short of an admin is listed as able to bypass it."
    if unread:
        tail += (" Not read: " + "; ".join(unread) + " — a source that was "
                 "not read can only add rules, so the pass stands.")
    return "pass", (f"{rule}, so one leaked push credential cannot land code "
                    "on it alone." + tail)


def _review_verdict(src: Any) -> tuple[str, str]:
    """(outcome, evidence) for `sec.default-branch.review-required`.

    Pass needs, from what was READ: a pull request, at least one approval,
    and stale approvals dismissed or the last push re-approved, binding
    everyone short of an admin. A source that was not read can only add
    rules, so it never undoes a pass; it does keep a fail from being reported
    (unmeasured instead). Owner decision: a bypass actor short of an admin
    (an app, a deploy key, a team, a user, a role other than admin, or a
    classic bypass allowance) that can skip every source holding it FAILS,
    because a leaked credential of theirs lands code with no review; an
    unread bypass list is unmeasured, never a pass. Admins qualify a pass:
    an admin can change these settings anyway."""
    try:
        branch = src.default_branch()
    except _Unread as exc:
        return "unmeasured", f"unmeasured: {exc}"
    label = f"`{branch}`"
    found: list = []
    skipped: list[str] = []
    unread: list[str] = []
    sources: list[str] = []
    hidden = False
    rules_read = True
    try:
        rules = src.branch_rules(branch)
    except _Unread as exc:
        rules, rules_read = [], False
        unread.append(str(exc))
    for rule in rules:
        if rule.get("type") != "pull_request":
            continue
        source, note = _ruleset_source(src, rule)
        if source is None:
            skipped.append(note)
            continue
        found.append(source)
        if "a ruleset" not in sources:
            sources.append("a ruleset")

    def judged() -> str | None:
        return (_rule_holds(_layered([g.params for g in found]))
                if found else None)
    state = judged()
    if state != "held" or not _holds([g for g in found if g.bypass == {}]):
        body: Any = _source(lambda: src.classic_protection(branch))
        if isinstance(body, _Unread):
            flag = _source(lambda: src.branch(branch))
            if isinstance(flag, dict) and flag.get("protected") is False:
                body = None
            elif isinstance(body, _ClassicHidden) and rules_read:
                hidden = True
            else:
                unread.append(str(body))
        if isinstance(body, dict):
            try:
                cs = _classic_source(body)
            except _Unread as exc:
                unread.append(str(exc))
            else:
                if cs is not None:
                    found.append(cs)
                    sources.append("classic branch protection")
        state = judged()
    params = [g.params for g in found]

    count = (_layered(params)["parameters"]["required_approving_review_count"]
             if params else None)
    if state == "held":
        return _bypass_verdict(label, count, found, sources, unread, hidden)
    if unread:
        said = ("what was read does not require it on its own; "
                if params else "")
        return "unmeasured", (
            f"unmeasured: whether {label} requires a reviewed pull request "
            f"could not be established — {said}{'; '.join(unread)}")
    if state == "unknown":
        return "unmeasured", (
            f"unmeasured: a pull request rule on {label} does not say how many "
            "approvals it needs, or whether they survive a new push")
    extra = (" (" + "; ".join(skipped) + ")") if skipped else ""
    if hidden:
        short = ("no ruleset requires a pull request" if not params else
                 "they require a pull request but no approving review"
                 if count == 0 else
                 f"they require {count} approving review(s) but neither "
                 "stale-approval setting is on")
        return "unmeasured", (
            f"unmeasured: the rulesets on {label} do not require a reviewed "
            f"pull request whose approval resets on a new push ({short}"
            f"{'; ' + '; '.join(skipped) if skipped else ''}), and classic "
            "branch protection is hidden from this reader (GitHub answers a "
            "reader without admin rights Not Found), so it could add that "
            "rule; a repository admin can confirm by re-running this scan")
    if not params:
        why = (f"nothing requires a pull request before code lands on "
               f"{label}{extra}, so any push credential can push straight "
               "to it")
    elif count == 0:
        why = (f"{label} requires a pull request but no approving review, so "
               "a push credential opens a pull request and merges it itself")
    else:
        why = (f"{label} requires a pull request with {count} approving "
               "review(s), but neither \"Dismiss stale pull request approvals "
               "when new commits are pushed\" nor \"Require approval of the "
               "most recent reviewable push\" is on, so a push credential "
               "pushes new code onto an approved pull request and merges it "
               "on the old approval")
    labels: dict = {}
    not_read: list[str] = []
    for g in found:
        if g.bypass is None:
            if g.unread:
                not_read.append(g.unread)
        else:
            labels.update(g.bypass)
    also = ""
    if labels:
        one = len(labels) == 1
        them = "it" if one else "them"
        also += (". Also, " + _capped(list(labels.values()), 6, ", ")
                 + " can skip this rule from a bypass list, so if the rule is "
                 f"fixed in a source that lists {them}, a leaked credential "
                 f"of {'this actor' if one else 'any of these'} could still "
                 f"land code with no review; then remove {them} from that "
                 "bypass list too (the ruleset's, or classic branch "
                 "protection's \"Allow specified actors to bypass required "
                 "pull requests\"; \"For pull requests only\" bypass is not "
                 "enough), leaving only admins")
    if not_read:
        also += (". Who may skip it could not be fully read: "
                 + "; ".join(dict.fromkeys(not_read))
                 + " — a repository admin should check that list as well")
    return "fail", f"{why}. {_REVIEW_FIX}{also}"


def _default_branch_review(repo: str | None, fetcher) -> tuple[str, str]:
    if not repo:
        return "unmeasured", (
            "unmeasured: the default branch's merge rules are read over the "
            "API, and this scan had no repository to read them from — that "
            "needs `gh` authenticated (`gh auth login`) and a GitHub remote "
            "to derive `owner/name` from")
    try:
        src, detail = fetcher(repo)
    except Exception as exc:                                   # noqa: BLE001
        src, detail = None, f"the settings could not be read ({exc})"
    if src is None:
        return "unmeasured", f"unmeasured: {detail}"
    try:
        return _review_verdict(src)
    except Exception as exc:                                   # noqa: BLE001
        _log.debug("default-branch review verdict failed", exc_info=True)
        return "unmeasured", (f"unmeasured: the default branch's merge rules "
                              f"could not be judged ({exc!r})")



_TAG_RELEASE = "sec.release.tags-without-gate"
_BRANCH_RELEASE = "sec.release.default-without-review"
_PUBLISH_ACTIONS = frozenset({
    "pypa/gh-action-pypi-publish", "softprops/action-gh-release",
    "ncipollo/release-action", "actions/create-release",
})
_RELEASE_COMMANDS = frozenset({
    ("npm", "publish"), ("pnpm", "publish"), ("yarn", "publish"),
    ("bun", "publish"), ("cargo", "publish"), ("twine", "upload"),
    ("docker", "push"), ("oras", "push"),
    ("gh", "release", "create"), ("gh", "release", "upload"),
    ("python", "-m", "twine", "upload"),
    ("python3", "-m", "twine", "upload"),
})
_RELEASE_SHELL_CONTROL = re.compile(
    r"\s*(?:(?:if|elif|else|for|while|until|case|function)\b"
    r"|[A-Za-z_]\w*[ \t]*\([ \t]*\))")


def _release_commands(scan: ModuleType, step: dict) -> list[list[str]]:
    run = step.get("run")
    if not isinstance(run, str) or step.get("shell") not in (None, "bash", "sh"):
        return []
    args = []
    for _, _, line in scan._shell_commands(run.splitlines()):
        if (scan._heredoc_delimiter(line)
                or len(scan._install_command_segments(line)) != 1
                or _RELEASE_SHELL_CONTROL.match(line)):
            return []
        tokens = scan._strip_command_prefix(scan._shell_tokens(line))
        if tokens:
            args.append(tokens)
    return args


def _release_job(scan: ModuleType, job: dict) -> tuple[bool, bool, bool]:
    """Whether the job visibly signs/publishes and runs the checked-out tree."""
    if job.get("if") not in (None, True):
        return False, False, False
    publishes = signs = runs_tree = checked_out = False
    steps = job.get("steps")
    for step in steps if isinstance(steps, list) else []:
        if (not isinstance(step, dict) or step.get("if") not in (None, True)
                or "parallel" in step or "background" in step):
            continue
        uses = step.get("uses")
        action = uses.split("@", 1)[0].lower() if isinstance(uses, str) else ""
        if isinstance(uses, str) and "@" not in uses and not uses.startswith("./"):
            action = ""
        with_ = step.get("with", {})
        if action == "actions/checkout":
            checked_out = (isinstance(with_, dict) and not with_.get("path")
                           and with_.get("repository") in (None, "${{ github.repository }}")
                           and with_.get("ref") in (None, "${{ github.ref }}"))
        if action in _PUBLISH_ACTIONS and isinstance(with_, dict):
            publishes |= all(with_.get(key) in (None, False, "false")
                             for key in ("dry-run", "draft"))
        if action == "docker/build-push-action" and isinstance(with_, dict):
            publishes |= with_.get("push") in (True, "true")
        if checked_out and action.startswith("./"):
            runs_tree = True
        for args in _release_commands(scan, step):
            if any(a.startswith(("--dry-run", "--dryrun")) for a in args[1:]):
                continue
            if "--draft" not in args[1:] and "-d" not in args[1:]:
                publishes |= any(tuple(args[:len(cmd)]) == cmd for cmd in _RELEASE_COMMANDS)
            signs |= args[:2] == ["cosign", "sign"]
            if checked_out and "working-directory" not in step and not job.get("defaults"):
                program = args[0]
                runs_tree |= (program.startswith("./")
                              or program == "make" and all(
                                  not a.startswith("-") and "=" not in a
                                  for a in args[1:]))
                runs_tree |= (program in {"bash", "sh", "python", "python3", "node"}
                              and len(args) > 1 and args[1].startswith("./"))
    return publishes, signs, runs_tree


def _release_patterns(raw: Any) -> list[str]:
    if (not isinstance(raw, list) or not raw or any(
            not isinstance(p, str) or not re.fullmatch(r"[A-Za-z0-9_./*-]+", p)
            for p in raw)):
        raise _Unread("the ref filters could not be classified")
    return raw


def _tag_rule_overlaps(pattern: str, rulesets: list[dict]) -> bool:
    """True for a fully covered pattern. Partial/unknown overlap is unread."""
    possible_overlap = False
    for ruleset in rulesets:
        target, enforcement = ruleset.get("target"), ruleset.get("enforcement")
        if target in ("branch", "push") or enforcement in ("disabled", "evaluate"):
            continue
        if target != "tag" or enforcement != "active":
            raise _Unread("a ruleset's target or enforcement is unknown")
        conditions = ruleset.get("conditions")
        ref = conditions.get("ref_name") if isinstance(conditions, dict) else None
        if not isinstance(ref, dict):
            raise _Unread("a tag ruleset's ref conditions could not be read")
        includes, excludes = ref.get("include"), ref.get("exclude")
        if any(not isinstance(seq, list) or any(
                not isinstance(p, str) or (p != _RULESET_ALL and not p.startswith("refs/tags/"))
                for p in seq) for seq in (includes, excludes)):
            raise _Unread("a tag ruleset's ref conditions could not be read")
        rules = ruleset.get("rules")
        if not isinstance(rules, list) or any(
                not isinstance(r, dict) or not r.get("type") for r in rules):
            raise _Unread("a tag ruleset's rules could not be read")
        if not includes:
            raise _Unread("a tag ruleset's include patterns could not be read")
        if not any(r["type"] == "creation" for r in rules):
            continue
        inc, exc = _ruleset_patterns(ruleset, "refs/tags/", "")
        literal_patterns = [p for p in inc + exc if p != _RULESET_ALL]
        if literal_patterns:
            _release_patterns(literal_patterns)

        def may_match(rule: str) -> bool:
            if rule == _RULESET_ALL:
                return True
            rule_prefix, prefix = _glob_prefix(rule), _glob_prefix(pattern)
            return rule_prefix.startswith(prefix) or prefix.startswith(rule_prefix)

        if not any(may_match(p) for p in inc):
            continue
        bypass = _bypass_state(ruleset, "creation")
        if bypass == "unknown":
            raise _Unread("a tag ruleset's bypass list could not be read")
        if bypass == "open":
            possible_overlap = True
            continue
        if any(e == _RULESET_ALL or (not _is_glob(pattern) and e == pattern) for e in exc):
            continue
        if any((p == _RULESET_ALL or ("**" not in p and _covers(p, pattern))) for p in inc) \
                and not any(may_match(e) for e in exc):
            return True
        possible_overlap = True
    if possible_overlap:
        raise _Unread("a tag ruleset overlaps part of this trigger or its coverage is unclear")
    return False


def _default_release_trigger(push: Any, branch: str) -> bool:
    if push is None:
        return True
    if not isinstance(push, dict):
        raise _Unread("the push event filters could not be read")
    if "branches" in push and "branches-ignore" in push:
        raise _Unread("the push event has conflicting branch filters")
    if "paths" in push and "paths-ignore" in push:
        raise _Unread("the push event has conflicting path filters")
    if "paths-ignore" in push and "**" in _release_patterns(push["paths-ignore"]):
        return False
    if "paths" in push:
        _release_patterns(push["paths"])
    for key in ("branches", "branches-ignore"):
        if key in push:
            match = any(_glob_matches(p, branch) for p in _release_patterns(push[key]))
            return match if key == "branches" else not match
    return not ("tags" in push or "tags-ignore" in push)


def _zero_release_approvals(src: Any, branch: str) -> bool:
    rules = src.branch_rules(branch)
    if any(r["type"] == "update" for r in rules):
        return False  # the scope does not reason about actors who bypass this
    known = {"creation", "deletion", "required_linear_history", "merge_queue",
             "required_signatures", "pull_request", "required_status_checks",
             "non_fast_forward", "commit_message_pattern", "commit_author_email_pattern",
             "committer_email_pattern", "branch_name_pattern", "code_scanning",
             "code_quality", "copilot_code_review"}
    if any(not isinstance(r["type"], str) or r["type"] not in known for r in rules):
        raise _Unread("the branch has an active rule this check could not classify")
    params = [(r.get("parameters"), "require_code_owner_review")
              for r in rules if r["type"] == "pull_request"]
    classic = src.classic_protection(branch)
    if classic is not None and classic.get("required_pull_request_reviews") is not None:
        params.append((classic["required_pull_request_reviews"], "require_code_owner_reviews"))
    for p, codeowners_key in params:
        count = p.get("required_approving_review_count") if isinstance(p, dict) else None
        if type(count) is not int or count < 0:
            raise _Unread("a pull request rule's required approval count could not be read")
        if count:
            return False
        review_options = (p.get(codeowners_key), p.get("require_last_push_approval"))
        if any(not isinstance(v, bool) for v in review_options):
            raise _Unread("a pull request rule's review settings could not be read")
        if any(review_options):
            return False
    return bool(params)


def _environment_accepts_release_branch(src: Any, env: dict, branch: str) -> bool:
    policy = env.get("deployment_branch_policy")
    if policy is None:
        return True
    if not isinstance(policy, dict):
        raise _Unread("the deployment branch policy could not be read")
    protected = policy.get("protected_branches")
    custom = policy.get("custom_branch_policies")
    if not (isinstance(protected, bool) and isinstance(custom, bool)) or protected == custom:
        raise _Unread("the deployment branch policy could not be read")
    if protected:
        if src.classic_protection(branch) is not None:
            return True
        return not src.classic_rules()
    patterns = []
    for entry in src.branch_policies(env["name"]):
        if not isinstance(entry, dict) or entry.get("type") not in ("branch", "tag"):
            raise _Unread("a deployment ref policy could not be read")
        if entry["type"] == "branch":
            patterns.extend(_release_patterns([entry.get("name")]))
    return any(_glob_matches(p, branch, pathname=True) for p in patterns)


def _environment_accepts_tags(src: Any, env: dict) -> bool:
    policy = env.get("deployment_branch_policy")
    if policy is None:
        return True
    if (isinstance(policy, dict) and policy.get("custom_branch_policies") is True
            and policy.get("protected_branches") is False):
        entries = src.branch_policies(env["name"])
        if any(not isinstance(e, dict) or e.get("type") not in ("branch", "tag")
               for e in entries):
            raise _Unread("a deployment ref policy could not be read")
        if not any(e["type"] == "tag" for e in entries):
            return False  # no tag may deploy to it, so a tag run stops here
    raise _Unread("the deployment environment's tag policy could not be judged")


def _environment_gate(src: Any, job: dict, accepts) -> tuple[bool, str]:
    """(gated, what the release has). Gated: the job's environment requires
    a reviewer or does not accept the release ref. Unread raises."""
    if "environment" not in job:
        return False, "no deployment environment"
    env = job["environment"]
    name = env.get("name") if isinstance(env, dict) else env
    if not isinstance(name, str) or not name or "${{" in name:
        raise _Unread("the job's deployment environment is not a literal name")
    envs = src.environments()
    if any(not isinstance(e.get("name"), str) for e in envs):
        raise _Unread("the deployment environment list could not be read")
    matches = [e for e in envs if e["name"].casefold() == name.casefold()]
    if len(matches) != 1:
        raise _Unread("the job's deployment environment could not be read")
    protection = matches[0].get("protection_rules")
    if not isinstance(protection, list) or any(
            not isinstance(r, dict) or r.get("type") not in (
                "required_reviewers", "wait_timer", "branch_policy") for r in protection):
        raise _Unread("the job's deployment environment protection could not be read")
    if _reviewer_count(matches[0]) or not accepts(matches[0]):
        return True, ""
    return False, "a deployment environment with no required reviewers"


def _any_gate(*checks) -> bool:
    """True when one check establishes a gate. Otherwise an unread check
    withholds the verdict, and only all-open answers return False."""
    unread = None
    for check in checks:
        try:
            if check():
                return True
        except _Unread as exc:
            unread = unread or exc
    if unread is not None:
        raise unread
    return False


def _release_path_facts(scan: ModuleType, docs: list[tuple[str, dict]],
                        repo: str | None, fetcher: Any) -> list[dict]:
    labels = {_TAG_RELEASE: "Tag-triggered publishing without a gate",
              _BRANCH_RELEASE: "Default-branch release without an approving review"}
    results: dict[str, dict[str, list[str]]] = {}

    def add(fid: str, outcome: str, detail: str) -> None:
        results.setdefault(fid, {}).setdefault(outcome, []).append(detail)

    def source() -> Any:
        if not repo:
            raise _Unread("repository settings were not available to this scan")
        try:
            src, _ = fetcher(repo)
        except Exception:                                     # noqa: BLE001
            _log.debug("release path settings could not be read", exc_info=True)
            raise _Unread("repository settings were not available to this scan") from None
        if src is None:
            raise _Unread("repository settings were not available to this scan")
        return src

    for path, doc in docs:
        triggers = _on_mapping(doc)
        if not triggers or "push" not in triggers:
            continue
        push = triggers["push"]
        for name, job in _jobs(doc):
            publishes, signs, runs_tree = _release_job(scan, job)
            if not (publishes or signs):
                continue
            site = f"`{path}` (job `{_safe_path(name)}`)"
            if publishes and isinstance(push, dict) and "tags" in push and runs_tree and (
                        job.get("permissions", doc.get("permissions")) == "write-all"
                        or set(scan._job_effective_write_scopes(doc, job)) & {"id-token", "contents"}):
                try:
                    patterns = _release_patterns(push["tags"])
                    if "tags-ignore" in push:
                        raise _Unread("the push event has conflicting tag filters")
                    src = source()
                except _Unread as exc:
                    add(_TAG_RELEASE, "unmeasured", f"{site}: `{_safe_path(str(exc))}`")
                else:
                    gate = []

                    def env_gated(src=src, job=job, gate=gate) -> bool:
                        if not gate:
                            gate.append(_environment_gate(
                                src, job, lambda e: _environment_accepts_tags(src, e)))
                        return gate[0][0]

                    for pattern in patterns:
                        try:
                            if _any_gate(env_gated, lambda p=pattern, src=src:
                                         _tag_rule_overlaps(p, src.rulesets())):
                                continue
                        except _Unread as exc:
                            add(_TAG_RELEASE, "unmeasured", f"{site}: `{_safe_path(str(exc))}`")
                        else:
                            add(_TAG_RELEASE, "fail", f"{site}: no active tag ruleset restricts "
                                f"creating tags matching `{pattern}`, and the job runs "
                                "repository code with write permissions and has "
                                f"{gate[0][1]}")
            if isinstance(push, dict) and any(k in push for k in ("tags", "tags-ignore")) \
                    and not any(k in push for k in ("branches", "branches-ignore")):
                continue  # a tag-only workflow cannot run on the default branch
            gate = []
            try:
                src = source()
                branch = src.default_branch()
                if not _default_release_trigger(push, branch):
                    continue

                def env_gated(src=src, job=job, branch=branch, gate=gate) -> bool:
                    gate.append(_environment_gate(
                        src, job, lambda e: _environment_accepts_release_branch(src, e, branch)))
                    return gate[0][0]

                if _any_gate(lambda src=src, branch=branch:
                             not _zero_release_approvals(src, branch), env_gated):
                    continue
            except _Unread as exc:
                add(_BRANCH_RELEASE, "unmeasured", f"{site}: `{_safe_path(str(exc))}`")
            else:
                add(_BRANCH_RELEASE, "fail", f"{site}: the default-branch pull request "
                    f"rule requires zero approvals, and this release has {gate[0][1]}")
    return [{"fact_id": fid, "fact": labels[fid], "outcome": outcome,
             "evidence": _capped(list(dict.fromkeys(details)), 4)}
            for fid, outcomes in results.items() for outcome, details in outcomes.items()]



def compute_config_facts(
    root: Path,
    workflow_files: list[Path],
    scan_incomplete: list[dict[str, str]],
    repo: str | None = None,
    required_contexts_fetcher: Any = None,
    fork_approval_fetcher: Any = None,
    codeowner_review_fetcher: Any = None,
    push_access_fetcher: Any = None,
    verdict_action_resolver: Any = None,
) -> dict[str, Any]:
    """Every fact, every time — pass/fail/unmeasured, never silently absent.

    ``repo`` (``owner/name``) enables the SEVEN facts that need the API —
    ``sec.required-checks.skippable`` (branch protection),
    ``sec.fork-approval.effective`` (the repository's fork-PR approval
    setting), once a CODEOWNERS rule covers workflows
    ``sec.codeowners.workflows`` (whether the default branch requires review
    from Code Owners), the two environment facts
    ``sec.environments.branch-restricted`` and
    ``sec.environments.approval-holds``, and
    ``sec.secrets.environment-scoped`` (with the per-environment verdicts and
    the secret-name list in the block's ``push_access`` key), and
    ``sec.default-branch.review-required`` (read from the same source as the
    environment facts). It is optional, and
    its absence is disclosed as UNMEASURED rather than skipped — a fact that
    quietly vanishes from the table is a silent pass.

    ``required_contexts_fetcher``, ``fork_approval_fetcher``,
    ``codeowner_review_fetcher`` and ``push_access_fetcher`` are the seams the
    tests inject a recorded response through, defaulting to
    ``_required_contexts_via_gh``, ``_fork_approval_via_gh``,
    ``_code_owner_review_via_gh`` and ``_push_access_via_gh``; nothing in the
    suite touches the network.
    """
    scan = _scan()

    docs: list[tuple[str, dict]] = []
    for wf in workflow_files:
        text = scan._read_text_safe(wf)
        doc = scan._parse_yaml_text(text, wf, quiet=True) if text else None
        if isinstance(doc, dict):
            docs.append((_safe_path(str(wf.relative_to(root))), doc))

    gap = bool(scan_incomplete)
    gap_reason = ("unmeasured: %d workflow file(s) could not be scanned "
                  "(%s), and this fact is a claim about every workflow"
                  % (len(scan_incomplete),
                     _capped([_safe_path(g["workflow_file"])
                              for g in scan_incomplete],
                             3, ", "))) if gap else ""

    facts: list[dict[str, Any]] = []

    def add(fact_id: str, fact: str, workflow_scoped: bool,
            passed: bool, evidence: str, outcome: str | None = None) -> None:
        if workflow_scoped and gap:
            facts.append({"fact_id": fact_id, "fact": fact,
                          "outcome": "unmeasured", "evidence": gap_reason})
            return
        facts.append({"fact_id": fact_id, "fact": fact,
                      "outcome": outcome or ("pass" if passed else "fail"),
                      "evidence": evidence})

    undeclared = [(rel, gap_why) for rel, doc in docs
                  if (gap_why := _permissions_gap(doc)) is not None]
    add("sec.permissions.workflow-declares",
        "every workflow declares `permissions:` (top level, or on every job)",
        True, not undeclared,
        ("all %d workflow(s) declare permissions" % len(docs)) if not undeclared
        else _capped([f"{rel}: {why}" for rel, why in undeclared], 5))

    wide = [(rel, scopes) for rel, doc in docs
            if (scopes := _write_scopes_at_workflow_level(doc))]
    add("sec.permissions.write-scoped",
        "no workflow-level write permission other than id-token "
        "(writes belong on the jobs that need them)",
        True, not wide,
        "no workflow-level write grants (id-token is excluded by "
        "construction; ci-score's scoped-id-token owns that scope)" if not wide
        else _capped([f"{rel}: {_write_grant_phrase(s)}" for rel, s in wide], 4))

    co_outcome, co_evidence = _codeowners_enforced(
        root, repo, codeowner_review_fetcher or _code_owner_review_via_gh)
    add("sec.codeowners.workflows",
        "a CODEOWNERS entry covers `.github/workflows/` and the default "
        "branch enforces it (requires review from Code Owners)",
        False, co_outcome == "pass", co_evidence, outcome=co_outcome)

    uncleared = []
    for rel, doc in docs:
        trigs = _untrusted_triggers_of(scan, doc)
        if not trigs:
            continue
        jobs = _jobs_checking_out_attacker_head(scan, doc)
        if jobs:
            uncleared.append(f"{rel} (`{sorted(trigs)[0]}` + head checkout in "
                             f"job(s) {_capped(jobs, 3, ', ')})")
    add("sec.trigger.fork-code-uncleared",
        "no untrusted-trigger workflow checks out the attacker's head ref "
        "(a bare untrusted trigger passes; the full trigger, checkout and "
        "execute chain is reported separately as a fork-code-execution "
        "finding, not as a hygiene check here)",
        True, not uncleared,
        "every untrusted trigger is clear of attacker-head checkouts"
        if not uncleared else _capped(uncleared, 4))

    inherit = [(rel, jobs) for rel, doc in docs
               if (jobs := _blanket_inherit_jobs(doc))]
    add("sec.secrets.no-blanket-inherit",
        "no reusable-workflow call passes `secrets: inherit`",
        True, not inherit,
        "no blanket secret inheritance" if not inherit
        else _capped([f"{rel}: job(s) {_capped(j, 3, ', ')}"
                      for rel, j in inherit], 4))

    persist = []
    for rel, doc in docs:
        if not (_untrusted_triggers_of(scan, doc) - _CREDS_SCOPED_INERT_TRIGGERS):
            continue
        jobs = _unpersisted_checkout_violations(doc)
        if jobs:
            persist.append(f"{rel}: job(s) {_capped(jobs, 3, ', ')}")
    rc_outcome, rc_evidence = (
        ("unmeasured", gap_reason) if gap else _required_checks_skippable(
            docs, repo, required_contexts_fetcher or _required_contexts_via_gh,
            action_resolver=verdict_action_resolver or _verdict_action_via_gh))
    add("sec.required-checks.skippable",
        "every required status check has an always-running producer and a "
        "proved assertion when aggregating dependencies (a skipped check or "
        "a green verdict accepting missing verification can satisfy the gate)",
        True, rc_outcome == "pass", rc_evidence, outcome=rc_outcome)

    fa_outcome, fa_evidence = _fork_approval_effective(
        repo, fork_approval_fetcher or _fork_approval_via_gh)
    add("sec.fork-approval.effective",
        "fork-PR workflow approval gates more than accounts new to GitHub "
        "(the weakest setting lets any aged outside account start CI "
        "unapproved; requiring approval from first-time contributors to this "
        "repo passes)",
        False, fa_outcome == "pass", fa_evidence, outcome=fa_outcome)

    swallowed: list[str] = []
    any_suite = False
    unidentified: list[str] = []
    for rel, doc in docs:
        offences, saw_suite, unknown = _suite_failure_swallowed(rel, doc)
        swallowed += offences
        any_suite = any_suite or saw_suite
        unidentified += unknown
    gap_outcome = ("unmeasured: no recognised test or lint suite, but %d "
                   "step(s) discard an exit status this scan could not "
                   "identify (%s) — one of them may be a suite, and this "
                   "fact cannot tell; a COVERAGE GAP, not a clean result"
                   % (len(unidentified), _capped(unidentified, 3, "; ")))
    add("sec.gate.test-failure-fatal",
        "no job that runs the test or lint suite swallows its own exit code "
        "(a suite whose failure cannot fail its job leaves the merge gate "
        "green whatever the tests did)",
        True, not swallowed,
        (_capped(swallowed, 4) if swallowed else
         ("no test or lint step this scan recognises discards its exit "
          "status" if any_suite else
          gap_outcome if unidentified else
          "not applicable: no workflow that can report a check on a pull "
          "request runs a test, lint, or build-verification suite this scan "
          "recognises, and no step discards an exit status, so there is no "
          "merge gate here whose result could be thrown away")),
        outcome=(None if any_suite else
                 "unmeasured" if unidentified else "not_applicable"))

    add("sec.checkout.credentials-scoped",
        "on untrusted-trigger workflows, every checkout sets "
        "persist-credentials: false (GitHub's default persists the token into "
        ".git/config where later steps can read it)",
        True, not persist,
        "no untrusted-trigger checkout persists credentials"
        if not persist else _capped(persist, 4))

    cd_outcome, cd_evidence = _update_cooldown(root)
    add("sec.deps.update-cooldown",
        "dependency update tools wait at least %d days before proposing a "
        "fresh release (Dependabot `cooldown`, Renovate `minimumReleaseAge`), "
        "so a hijacked or typosquatted version is usually pulled before CI "
        "installs it; security updates are not delayed (Dependabot's "
        "cooldown and Renovate's `minimumReleaseAge` both let them through "
        "at once)" % _COOLDOWN_MIN_DAYS,
        False, cd_outcome == "pass", cd_evidence, outcome=cd_outcome)

    settings_fetcher = push_access_fetcher or _push_access_via_gh
    fetched: dict[str, tuple[Any, str]] = {}

    def settings(r: str) -> tuple[Any, str]:
        if r not in fetched:
            fetched[r] = settings_fetcher(r)
        return fetched[r]
    try:
        (env_outcome, env_evidence), (ap_outcome, ap_evidence), push_block = \
            _push_access(repo, settings)
    except Exception as exc:                                   # noqa: BLE001
        _log.warning("push access verdicts failed (%s); reported as "
                     "unmeasured", type(exc).__name__)
        _log.debug("push access verdicts failed", exc_info=True)
        reason = ("the environment and secret settings could not be judged "
                  f"({exc!r})")
        env_outcome = ap_outcome = "unmeasured"
        env_evidence = ap_evidence = f"unmeasured: {reason}"
        push_block = _not_checked_block(reason)
    add(_BRANCH_FACT,
        "every deployment environment either accepts only branches and tags "
        "a non-admin push credential can neither create nor move, or "
        "requires a reviewer (an environment's name is also what cloud "
        "logins trust, so one holding no secrets counts too)",
        False, env_outcome == "pass", env_evidence, outcome=env_outcome)
    add(_APPROVAL_FACT,
        "every deployment environment with required reviewers stops whoever "
        "started a run from approving it themselves",
        False, ap_outcome == "pass", ap_evidence, outcome=ap_outcome)
    sc_outcome, sc_evidence = _secrets_scoped(push_block["inventory"])
    add(_SECRETS_FACT,
        "no repository or organisation secret is readable from any branch: "
        "every secret this repository uses lives in an environment (a "
        "pushed branch can read any secret that is not)",
        False, sc_outcome == "pass", sc_evidence, outcome=sc_outcome)
    push_block["token_note"] = _TOKEN_NOTE
    rv_outcome, rv_evidence = _default_branch_review(repo, settings)
    add(_REVIEW_FACT,
        "the default branch takes no code without a pull request that "
        "someone else approves, and an approval stops counting once new "
        "commits are pushed (so one leaked push credential cannot land code "
        "there alone; a payload run from another branch is the "
        "environment-scoped secrets check's question)",
        False, rv_outcome == "pass", rv_evidence, outcome=rv_outcome)

    out = facts_to_score(facts)
    out["push_access"] = push_block
    out["release_path"] = _release_path_facts(scan, docs, repo, settings)
    return out


def facts_to_score(facts: list[dict[str, Any]]) -> dict[str, Any]:
    """The REGISTERED rule: 100 x passed / scored, no weights.

    Mirrors ci-speedup's speed_score semantics exactly: an unmeasured fact
    scores nothing and STAYS in the applicable count as a visible coverage
    gap; the ratio is over facts that actually resolved. Nothing here is ever
    a silent pass — `scored < applicable` is a gap the profile pipeline can
    gate on, with the gap named.
    """
    scored = [f for f in facts if f["outcome"] in ("pass", "fail")]
    unmeasured = [f["fact_id"] for f in facts if f["outcome"] == "unmeasured"]
    not_applicable = [f["fact_id"] for f in facts
                      if f["outcome"] == "not_applicable"]
    applicable = [f for f in facts if f["outcome"] != "not_applicable"]
    passed = sum(1 for f in scored if f["outcome"] == "pass")
    out: dict[str, Any] = {
        "facts": facts,
        "score": round(100.0 * passed / len(scored), 1) if scored else None,
        "passed": passed,
        "scored_count": len(scored),
        "applicable_count": len(applicable),
        "unmeasured": unmeasured,
        "not_applicable": not_applicable,
        "constants": {"rule": "100 * passed / scored; pass/fail only, "
                              "no weights, no partial credit"},
        "registered": REGISTERED,
    }
    if not scored:
        out["reason"] = ("no config fact could be checked — a coverage gap, "
                         "not a clean result")
    elif unmeasured:
        out["caveat"] = (
            "scored over %d of %d applicable facts: %s could not be "
            "measured; this is a COVERAGE GAP, not a clean result"
            % (len(scored), len(applicable), ", ".join(unmeasured)))
    return out
