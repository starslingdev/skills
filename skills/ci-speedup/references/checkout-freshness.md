# Checkout freshness: audit what CI runs

The audit measures CI runs of the remote default branch, and a fix lands on that
branch. A local checkout that was not pulled, or that carries uncommitted edits, is
neither. This page covers the three places that matters (issue #561).

## 1. Before the scan: `run.py` fetches the default branch

With `--repo`, `run.py` picks the remote that is the audited repository: `origin` when
its URL names `--repo`, else the remote that does (a fork's `origin` is not what CI
runs). It asks that remote for its default branch, fetches it into
`<remote>/<default>`, and compares the checkout with that tip. The static-only path
(no `gh`) gets the same check from `scan.py --root <ROOT> --audit-default-tip`, which
uses `origin` and prints its `Checkout:` line on stderr.

| Verdict | When | What is scanned | What is printed |
|---|---|---|---|
| `current` | `HEAD` is the tip and nothing is uncommitted | the checkout, in place | `Checkout: the local checkout matches <remote>/<default>.` |
| `tip` | behind, ahead, or uncommitted changes (untracked files count) | a clean detached copy of the tip in a temporary directory outside the checkout, removed when the run ends | `Checkout: audited a clean copy of the tip ...`, plus any uncommitted paths that are already on the default branch |
| `unverified` | not a git checkout, no remote is the audited repository, or the fetch failed (offline, no access) | the checkout as it stands | `Checkout: WARNING ...` |

If the clean copy cannot be created, the run stops before the scan. The user's
checkout is never reset, stashed or switched, none of their git hooks run, the fetch
does not trigger git's automatic gc or maintenance, and no other worktree entry is
pruned; the only writes to their repository are the updated
`<remote>/<default>` tracking ref and the temporary worktree entry. A copy left by a
hard-killed run is removed by the next run on that checkout. Only a copy that
carries the marker file the run wrote, in a directory it created in the system
temporary directory, is ever removed; any other worktree is left alone, whatever its
name.

The verdict is stamped as `checkout_freshness` in the findings JSON, and the report's
header table gets a **Checkout** row for `tip` and `unverified`.

**What to tell the user.** On `tip`, say in one line that the audit used the latest
default branch, not their local copy, and that their files were not touched. On
`unverified`, say before any number that the audit could not confirm it matches what
CI runs and why; never present those numbers as current.

**Reading repository files afterwards.** The clean copy is gone once the run ends.
On `tip`, read a file a finding or a gap-fill needs at the tip, not from the stale
working tree: `git -C <ROOT> show <remote>/<default>:<path>`.

## 2. Before quoting numbers: a merge inside the measurement window

The timings come from past runs. When a merge during the sampled window changed files
a gating check runs, part of the window measures the code from before that merge. The
config-era disclosure only watches the workflow YAML, so also check the files the
check's steps run (scripts, package manifests, test config):

```bash
git -C <ROOT> log --format='%h %cI %s' --since=<window start> <remote>/<default> -- <files the check runs>
```

The window start is the report's **Runs window** / **PR gate sample** span. If a
commit touched them, place its date against the sampled runs before saying anything
about which code the numbers describe:

- Most sampled runs of that check started before the commit: "the test check's script
  changed on <date>; most of this window ran the code before that change, so re-audit
  once runs accumulate".
- Otherwise, or when you cannot tell: "the test check's script changed on <date>,
  inside this window".

Name the change; do not size it, and do not say the change made the check faster or
slower: a file changing is not a measured effect.

## 3. Before a fix: compare local edits with the default branch

When a picked fix touches a file with uncommitted local changes, compare them with the
default branch before treating them as anyone's unfinished work:

```bash
git -C <ROOT> diff <remote>/<default> -- <path>
```

No output means the local edit is already on the default branch: it shipped. Say so,
and build the fix on the tip of `<remote>/<default>` (a new branch from it), not on a
stale local branch. `run.py`'s `Checkout:` line already lists uncommitted paths that
match the tip.
