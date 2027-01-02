# Qualify a test selector before trusting it

Start with OPT70's full-run fallback for shared inputs and unresolved diffs.
Keep the full merge-queue or post-merge run required by that recipe.

1. **Track paths on both sides of the diff.** Keep the old path for a deletion and
   both paths for a rename. Look up ownership on the base side for a path that
   moved or went away. An unresolved path or dependency sends the change through
   the full suite.
2. **An empty plan still publishes the required check result.** For an in-job
   selector, post the job's normal required result for a proven no-work plan.
   For an aggregate check, require successful detection with an explicit no-work
   result before accepting intentional skips. A missing plan, error, or
   cancellation must fail the gate or run the full suite.
3. **Measure missed failures in shadow runs.** Run the selector alongside the
   full suite and freeze the scoped plan before the full run finishes. The miss
   rate denominator is independent changes whose full run failed for a reason
   the scoped run could have caught. A miss is a change in that denominator for
   which the scoped run passed. Count repeats of the same incident once and
   track flaky failures separately. Compare coverage and build outputs too.
   A run of green PRs says little about misses. With zero misses over N
   independent changes with real, catchable failures, a rough 95% upper bound
   on the miss rate is 3 ÷ N. Thirty caught bugs bound it near 10%.
4. **Keep a full-run switch after cutover.** Sample full runs on PRs so you can
   still spot misses in the gate that developers use. When a miss turns up,
   widen the selection and qualify it again or revert to the full suite.
5. **Bind reused results to the actual inputs.** A saved result must cover the
   inputs the test actually read, the runtime and toolchain, and the selection
   rules' version. Run the test if the record is missing, stale or mismatched.
6. **Keep learned selection in shadow mode.** A model's ranking can advise but
   must never drop tests from a live PR while the model is in shadow mode. Keep
   the deterministic selector in charge until the learned policy has a measured
   miss rate against it. Apply the same full-run safety net to any later rollout.
