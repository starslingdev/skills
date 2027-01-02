---
pattern: OPT28
impact: MEDIUM
class: static
detector: yaml-path
affected_files: '.github/workflows/*.yml,.github/workflows/*.yaml'
fix_strategy: full-git-history-checkout
title_template: 'Full Git History Checkout'
category: 5
---

# OPT28 — Full Git History Checkout

**TL;DR**: The checkout downloads the project's entire git history when the job only needs the current code — wasted download time on every run.

**Anti-pattern**: Using `fetch-depth: 0` (full history) when only the latest commit is needed. Wastes time downloading the full git history.

**Detection heuristic**:

```bash
# Check for fetch-depth: 0 or missing fetch-depth (default is 1, which is fine)
grep -rn 'fetch-depth' .github/workflows/
```

**Fix**:

- **Delete the checkout step outright** if no step in the job reads a file from the checkout (a job that only calls an API, downloads an artifact, or runs a container image). The cheapest checkout is none. Check first that nothing needs the repo indirectly: a local action (`uses: ./...`) or reusable-workflow path (a self-repository `uses: $/...` action's definition loads without the checkout, but its steps may still read repo files, so open it before deleting), `hashFiles()` in a cache key, a `run:` that calls `git` or a repo script, or a `gh` command relying on the current repo (it then needs `--repo` or `GH_REPO`). A missing file fails the job, so delete only when every step is accounted for.
- Use `fetch-depth: 1` (default) for jobs that only need the current code.
- **First option when only listing changed files: two commits.** Use `fetch-depth: 2` and `git diff --no-renames --name-only HEAD^1 HEAD` only on a `pull_request` event that tests the default merge commit (no explicit `head.sha` checkout). Verify `git rev-list --parents -n 1 HEAD` lists exactly two parents. Keep both paths of a rename by treating it as a deletion and an addition. The selector must accept an explicit pair of commits, and the PR must target the branch the selector is meant to compare against. A stacked PR that needs comparison against the default branch still needs the merge base. Check that no later step reads older history, such as blame, tags, or a changelog. Before switching, compare the changed-file lists from both methods on several recent PRs, including a rename, a lockfile change, and a PR whose base branch has moved. If a condition fails or the lists disagree, use the merge-base path.
- **Merge base: blobless history.** Keep the existing checkout for tests. Never switch the tested ref to find comparison history. Fetch the PR head and target branch into comparison refs with `git fetch --filter=blob:none`, then run `git merge-base`. Unshallow both comparison refs with the same filter or use staged `git fetch --deepen=<n>` on both. Use unfiltered `fetch-depth: 0` only as the full-history fallback. If that fails, fail the job or run the full suite. Treating a failed comparison as an empty change set can drop tests, so never select nothing on error. See OPT70 for the selector and rollout guardrails.
- **Sparse / blobless checkout** is the option between a full clone and depth 1 for diff-based gates that need history but not every file: `filter: blob:none` (file contents fetched on demand) or `sparse-checkout:` (newline-separated patterns; only those paths materialized) on `actions/checkout`. Both are real inputs; the action's own docs say `filter` "overrides sparse-checkout if set", so verify a combination on the job rather than assume it. Confirm the job's steps only touch the sparse paths, or a missing file fails the job.

---
