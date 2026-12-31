- **2026-12-05** — A stale or dirty checkout is no longer audited as current (#566).
  `run.py` fetches the default branch of the audited repository's remote (`origin`,
  or the remote whose URL names `--repo` when `origin` is a fork); when the checkout
  is behind, ahead or has uncommitted changes, it scans a clean detached copy of the
  tip in a temporary directory and leaves the checkout untouched (no hooks run, no
  other worktree entry is pruned, and a copy a killed run left behind is removed
  only when the marker file the run wrote proves it is one), and when the fetch fails or no remote matches it
  says so in a new **Checkout** report row. The static-only path gets the same check
  from `scan.py --audit-default-tip`. Its output also lists uncommitted paths already
  on the default branch, and `references/checkout-freshness.md` covers disclosing a
  merge inside the measurement window and comparing local edits before a fix.
