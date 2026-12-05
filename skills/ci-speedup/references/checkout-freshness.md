# Checkout freshness: audit what CI runs

The audit measures CI runs of the remote default branch, and a fix lands on that
branch. A local checkout that was not pulled, or that carries uncommitted edits, is
neither. This page covers the three places that matters (issue #561).

## 1. Before the scan: `run.py` fetches the default branch

With `--repo`, `run.py` asks `origin` for its default branch, fetches it into
`origin/<default>`, and compares the checkout with that tip:

| Verdict | When | What is scanned | What `run.py` prints |
|---|---|---|---|
| `current` | `HEAD` is the tip and nothing is uncommitted | the checkout, in place | `Checkout: the local checkout matches origin/<default>.` |
| `tip` | behind, ahead, or uncommitted changes (untracked files count) | a clean detached copy of the tip, beside `--out`, removed when the run ends | `Checkout: audited a clean copy of the tip ...`, plus any uncommitted paths that are already on the default branch |
| `unverified` | not a git checkout with `origin`, or the fetch failed (offline, no access) | the checkout as it stands | `Checkout: WARNING ...` |

If the clean copy cannot be created, `run.py` stops before the scan. The user's
checkout is never reset, stashed or switched; the only writes to their repository are
the updated `origin/<default>` tracking ref and a temporary worktree entry.

The verdict is stamped as `checkout_freshness` in the findings JSON, and the report's
header table gets a **Checkout** row for `tip` and `unverified`.

**What to tell the user.** On `tip`, say in one line that the audit used the latest
default branch, not their local copy, and that their files were not touched. On
`unverified`, say before any number that the audit could not confirm it matches what
CI runs and why; never present those numbers as current.

## 2. Before quoting numbers: a merge inside the measurement window

The timings come from past runs. When a merge during the sampled window changed files
a gating check runs, most of the window measures the code from before that merge. The
config-era disclosure only watches the workflow YAML, so also check the files the
check's steps run (scripts, package manifests, test config):

```bash
git -C <ROOT> log --oneline --since=<window start> origin/<default> -- <files the check runs>
```

The window start is the report's **Runs window** / **PR gate sample** span. If a
commit touched them, say so with the check's numbers: "the test check's script changed
on <date>; most of this window measures the code before that change, so re-audit once
runs accumulate". Name the change; do not size it.

## 3. Before a fix: compare local edits with the default branch

When a picked fix touches a file with uncommitted local changes, compare them with the
default branch before treating them as anyone's unfinished work:

```bash
git -C <ROOT> diff origin/<default> -- <path>
```

No output means the local edit is already on the default branch: it shipped. Say so,
and build the fix on the tip of `origin/<default>` (a new branch from it), not on a
stale local branch. `run.py`'s `Checkout:` line already lists uncommitted paths that
match the tip.
