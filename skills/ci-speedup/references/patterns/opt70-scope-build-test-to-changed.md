---
pattern: OPT70
impact: HIGH
class: structural
detector: critical-path
risk: HIGH
affected_files: '.github/workflows/*.yml,.github/workflows/*.yaml'
fix_strategy: scope-build-test-to-changed
title_template: 'Scope the long-pole build/test to changed targets'
category: 14
aliases:
  - opt70--scope-the-build-test-to-only-what-changed
alias_note: 'Alias anchor: findings files stamped before the GFM anchor fix link this older slug; keep it so those deep links still land.'
---

# OPT70 — Scope the Build/Test to Only What Changed

**TL;DR**: Your slowest job rebuilds and re-tests the whole project on every PR, even when the change touched only a small part — it could run just the parts that changed instead.

**Anti-pattern**: A build or test job that always processes every package / module / test file regardless of the PR diff, in a repo whose tooling supports change-scoped execution (a Turborepo/Nx/Bazel/Gradle workspace, or a test runner with a `--changed`/`--onlyChanged`/affected mode). The redundant-work ratio (build+install time ÷ the work actually exercised by the diff) is high — see OPT72.

**Detection heuristic** (routed, not YAML-matched):

1. The job is on the measured critical path (top of the PR check-runs list).
2. Its dominant step is a `build` or `test` category step (from the step-duration decomposition), and the redundant-work ratio is not high enough to route to OPT72.

The deterministic router stops there — it routes on **dominant category alone**, it does **not** inspect the repo's build config. Confirming a scoping mechanism exists is a per-candidate **reasoning step**, not part of detection:

3. *(reasoning step, not auto-detected)* Before recommending the scope, verify the repo's tooling supports change-scoped execution (`turbo.json` / `nx.json` / `WORKSPACE` / `settings.gradle` present, or a `--changed`/`--onlyChanged`-capable test runner). If no such mechanism exists, this candidate is not actionable as written.
4. *(reasoning step for import-graph selectors)* Measure the selection over recent merged PRs in the local checkout. For each merged PR in the sample, run the repo's own selector against that PR's merge base and record the test files it picks. State the denominator, the number of PRs where it picked fewer test files than the full suite, and the most-often-selected test files with their selection counts. That count is an upper bound on the selectable share in the safety bar below, which also requires the smaller run to keep the full-run result. If few PRs got a smaller selection, check whether the most-often-selected tests import a broad entry point such as the root router or app bootstrap. When the selector cannot be run on the checkout (dependencies not installed, a merge base missing from the clone's history, no merged PRs in the sample), write `selectable share: unmeasured (<reason>)`, do not estimate it from file counts, import structure or the cited public posts, and name no wide importers.

**Why this is the most dangerous lever in the catalog.** Scoping trades correctness headroom for speed. Concretely it can:

- **Miss an undeclared / transitive dependency.** If the dependency graph the scoper reads (`turbo` task graph, `nx` project graph, `package.json` deps) is incomplete — a runtime `import`, a generated file, a path alias the graph doesn't know about — a change can affect a target the scoper marks "unaffected", and the gate passes without testing it.
- **Silently drop coverage.** A "speedup" that runs fewer tests is indistinguishable, in green-CI terms, from a real speedup — until a bug ships. The coverage regression is invisible in the metric you're optimizing.
- **Turn a build/import error into a false pass.** In any exit-code-driven gate, if the scoper resolves "nothing affected" it exits 0 — so a broken import or a build error in an "unaffected" area reads as a green check.
- **Diverge from the shipped artifact.** Testing unbuilt source while production ships `dist/` (subpath exports, build-time defines, custom transforms, `tsconfig` path remapping) means the gate validates something the user never runs.

**Fix recipe**: Adopt change-scoped execution for the dominant step, with the mandatory guardrail below. Keep the existing checkout for tests, including GitHub's synthetic merge commit if that is what the job already checks out. Never switch the tested ref to get comparison history.

1. **First option when only listing changed files: two commits.** Use `fetch-depth: 2` and `git diff --no-renames --name-only HEAD^1 HEAD` only on a `pull_request` event that tests the default merge commit (no explicit `head.sha` checkout). Verify `git rev-list --parents -n 1 HEAD` lists exactly two parents. Keep both paths of a rename by treating it as a deletion and an addition. The selector must accept an explicit pair of commits, and the PR must target the branch the selector is meant to compare against. A stacked PR that needs comparison against the default branch still needs the merge base. Check that no later step reads older history, such as blame, tags, or a changelog. Before switching, compare the changed-file lists from both methods on several recent PRs, including a rename, a lockfile change, and a PR whose base branch has moved. If a condition fails or the lists disagree, use the merge-base path.
2. **Merge base: blobless history.** Use `git fetch --filter=blob:none` to fetch the PR head and its target branch into comparison refs without changing `HEAD`. The blob filter defers file contents until Git needs them and does not deepen a shallow checkout. With a shallow checkout, use a targeted `git fetch --unshallow --filter=blob:none` of both refs to get their commit history without fetching every historical blob.
3. **Alternative: deepen a shallow fetch.** If blobless history is unavailable or insufficient, fetch both refs shallowly, then deepen both with `git fetch --deepen=<n>` in steps until `git merge-base` returns a commit. A plain `fetch-depth: 1` checkout alone cannot resolve an ordinary diverged PR's merge base and can break changed-only selectors.
4. **Fallback: full history.** Use `fetch-depth: 0` without the filter only if the targeted routes cannot establish a merge base. If the fetch or merge-base resolution ultimately fails, fail the job or run the full suite; never select nothing.

For the merge-base options, run `git merge-base <fetched-pr-head> <fetched-target-ref>`. Use the resulting commit as `base`, rather than the target branch tip. Use that same base for `turbo run build test --filter="...[$base]"`, `nx affected -t build test --base="$base"`, `vitest --changed "$base"`, or `bun test --changed="$base"`. Check that the merge-base command succeeds and returns a commit before launching any selector. If fetch or resolution fails, fail the job or run the full suite; never select nothing because the base could not be resolved.

**Fail closed:** when scoping is done by a detector job whose output gates other jobs via `needs:`, an always-running verdict job must check the detector and every intermediate job whose failure can suppress a required suite. Listing them in `needs:` is not an assertion. Accept a skipped suite only after successful detection with a valid explicit unchanged output; reject failures and cancellations, including an unchanged output written before failure. A strict suite-success assertion is right only when a suite is never skipped on purpose; with intentional skips it turns every unchanged PR red. In-job affected-only runners (`turbo --filter`, `nx affected`, `vitest --changed`, `bun test --changed`) need no verdict job, but a failed changed-set computation must fail the job or run everything, never count as "nothing changed".

**Run everything when the ground shifts:** bypass scoping and run the full set on changes to any of these inputs:

- Dependency lockfiles, including package-level lockfiles.
- Scoping tool configuration such as `nx.json`, `turbo.json`, `pnpm-workspace.yaml`, or the root `package.json`.
- Test-runner config and setup files, including indirect config files the runner loads.
- TypeScript project files (`tsconfig*.json`).
- Workflow files under `.github/workflows/**`.
- Generated code or the inputs that regenerate it, such as an API schema.
- Runtime-read inputs no test imports, such as environment files, filesystem fixtures, or data loaded from disk.

For Vitest, include these repository-specific paths and globs in [`forceRerunTriggers`](https://vitest.dev/config/forcereruntriggers). Setting the option replaces Vitest's defaults (the `package.json` and Vitest/Vite config triggers), so keep them by spreading `configDefaults.forceRerunTriggers` from `vitest/config`, along with any triggers already configured. For other runners, use a path check before the selected run to decide whether to run everything. Treat an unreadable diff or an unclassifiable shared input as requiring the full run.

**A full run after merge:** A full merge-queue run that every change must pass counts as this safety net, because it tests the exact commit that lands. Otherwise (no queue, a queue some people can bypass, or a queue run that is itself scoped), run the unscoped full suite on every push to the default branch, or at least on a schedule. Follow [OPT90's post-merge guardrail](#opt90--every-pull-request-pays-for-coverage-that-could-run-after-merge): every merged commit must be covered, failures must reach an owner, and a release must not ship a commit the full suite has not passed.

**Test the skip logic once:**

1. Make a throwaway branch with a change the scoper should catch, such as a change in a shared package.
2. Confirm that the affected jobs run.
3. Then make a change that is deliberately hidden from the scoper's dependency graph, and confirm the run fails or runs everything rather than going green with nothing tested.

**Runtime map for wide importers:** Consider a second selector only if reasoning step 4 measured
a handful of tests selected on most PRs because they import a wide entry point. For those tests only,
use a map of the source files each actually executed, recorded with coverage on a
full run. Every other test keeps the import-graph selector. Refresh the map on
every full run on the default branch and record the code revision it describes.
Run the mapped tests whenever the map is missing, older than the code it describes,
or cannot account for a changed file or a newly added test.

Apply the full-run bypasses and parallel rollout below. Run the full suite in the
merge queue or on every default-branch push. Deliberately hide a real change from
the scoped selector and confirm the scoped gate goes red before relying on it.
Compare pass/fail and coverage with the full run. Keep the existing selector or
full suite if the coverage map cannot preserve that result.

The [public sources in issue #510](https://github.com/starslingdev/skills/issues/510)
describe a wide-importer case and a runtime map, without stating how the map was
built or giving it a separate saving. The reported aggregate CI result covers
five changes. Measure any saving for this recipe on the audited repository.

**Mandatory guardrail (this pattern is invalid without it)**:

1. **Full fallback on resolution error.** If the scoper errors, can't resolve the graph, or returns an empty set on a non-trivial diff, run the **full** build/suite. Never let "couldn't figure out what changed" become "ran nothing → green".
2. **Distinguish a build error from a test failure.** A non-zero exit from graph resolution / compilation must fail the gate, separately from "the scoped tests ran and failed". Don't collapse both into one exit code the scoper can zero out.
3. **Output-diff before adoption.** Before cutting over, run scoped and full in parallel and diff the artifact/coverage set; adopt only when they match on the dimensions that matter (built outputs, covered files).
4. **Bypass scoping for shared inputs.** Every trigger in "Run everything when the ground shifts" must run the full set, even when the scoper reports no affected targets.
5. **Keep an unscoped safety net.** The full suite must run in a merge queue every change must pass, or otherwise on every push to the default branch or at least on a schedule, with OPT90's post-merge guardrail enforced. Test the skip logic above before relying on it.

**Qualify the selector before relying on it.** Follow the [test selection safety checklist](https://github.com/starslingdev/skills/blob/main/skills/ci-speedup/references/test-selection-safety.md) for renames, deletions, empty plans and shadow-run evidence. Keep a full-run switch after cutover. Apply its reuse and shadow-mode rules before extending the selector.

**Conservative rollout (REQUIRED)**: Run the scoped job **in parallel with** the existing full job for **N runs** (≥1–2 weeks of PR traffic), comparing pass/fail and coverage on every PR. Cut over only after the scoped job has matched the full job across the diff distribution — including at least one PR that touches a shared/base package. Even after cutover, keep the unscoped full job in a merge queue every change must pass, or otherwise on every push to the default branch or at least on a schedule, under the guardrail above.

**Measurable safety bar (REQUIRED)**: Evaluate at least the last N merged PRs and report the selectable share: how often the scoped set was smaller while still matching the full run. Deliberately plant a defect in a supposedly unaffected dependency and replay known red commits; the scoped gate must still turn red. Audit changed tests, data-file edges and test neighbours that may sit outside the declared dependency graph. If the scoped run cannot preserve these failures and the full result set, it is not a speedup.

**Sizing**: population-weighted Δ wall-clock = (dominant-step p50 − the scoped-run floor) × the share of PRs whose diff is narrow enough to scope, capped at the cross-workflow critical-path floor (the next-slowest check still gates the PR). Never size this off the single best-case PR.

**Evidence**: Two public posts linked in [issue #510's evidence](https://github.com/starslingdev/skills/issues/510) describe these selectors. The Vitest post describes using the merge base with full runs for non-imported inputs, in the merge queue, and on the default branch. The Bun post reports passing the PR's Git merge base to `bun test --changed=<base>`. Neither post measures a separate saving from that selector.

**Risk**: **HIGH** — correctness exposure. NEVER list as a quick win.

---
