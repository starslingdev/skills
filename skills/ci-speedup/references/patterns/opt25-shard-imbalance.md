---
pattern: OPT25
impact: MEDIUM
class: data-driven
detector: manual
affected_files: '.github/workflows/*.yml,.github/workflows/*.yaml'
fix_strategy: shard-imbalance
title_template: 'Shard Imbalance'
category: 4
---

# OPT25 — Shard Imbalance

**TL;DR**: One slice of a parallel test matrix takes far longer than the others, so the whole job waits on that single slow slice.

**Anti-pattern**: A matrix job where the slowest leg takes >3x longer than the fastest. The workflow's wall clock is bounded by the slowest leg, so the imbalance negates the parallelism benefit.

**Classify within the slowest leg's family before choosing a remedy:**

Strip trailing digits and separators from named variants (`slow-0` → `large`), preserving other matrix axes. Families exist only on an explicit `shard` / `partition` axis (`Shard slow-0`); unmarked numbered variants such as `postgres-14` or `Node.js 20` are distinct configurations. Rank and average only that family; a slower leg of another family in the same matrix still floors the saving. Without a named family structure, preserve the existing classification below. Recognizable platform/runtime version labels remain heterogeneous. Named shard families need no particular starting index: one-based and partially sampled families are supported. A singleton named family has no peer evidence and is not pooled with other families.

**Atomic-unit case:** when the family's slowest median is at least **1.6×** its second-slowest, use the oversized-test/file hypothesis even with an explicit shard marker. Inspect test timings to confirm an indivisible unit, then split the slow test itself (subtests, a table-driven partition, or a smaller file). Adding shards or timing data cannot spread that unit. Model `slow − max(slow/2, second)` and apply the existing workflow and cross-workflow bounds. Evidence names the family and the rule. Otherwise retain the plain-imbalance remedy, using the family mean.

**Other cases:**

1. **Homogeneous sharded suite** — the matrix axis is an explicit `shard` / `partition` index (`test (shard 1/4)`, `(partition 2)`). The legs run *interchangeable slices of one test suite*, so a slow shard is a **distribution** problem. Fix = rebalance.
2. **Heterogeneous matrix of distinct legs** — the matrix axis is a set of *different packages / configs / backends* (`@org/prisma-adapter …` vs `@org/memory-adapter …`; `(postgres)` vs `(mysql)`). The legs do **genuinely different work** and are **NOT interchangeable** — you cannot move tests between them. A slow leg here is the **long pole**, not a distribution skew. Fix = split the slow leg itself, NOT rebalance.

**Fix recipe**: First apply the family-scoped atomic-unit rule above: split the oversized test or file and inspect the planner knobs below for the next step. For findings outside that case, the remedy depends on which case the detector classified (the finding's evidence says which). For a **homogeneous sharded suite**, rebalance the distribution — enable timing-based splitting (pytest-split, nextest timing data) or raise the shard count so the hot shard drops toward the mean leg. For a **heterogeneous matrix of distinct legs**, you cannot rebalance non-interchangeable legs — split the slowest leg itself (sub-shard that package's suite, or split its backends into parallel jobs); the saving floors at the next-slowest leg.

**Next step / planner knobs:** when the atomic split floors at the second leg and at least two remaining legs lie within ±15% of their median, first use OPT88 to measure and fill idle cores inside each existing job, then raise this family's shard count. The plateau is the planner target; keep the combined ceiling separate from the first fix and cap it through `wall_clock.py`'s existing cross-workflow bounds. Without a measured cross-workflow floor, offer only qualitative guidance. For a `fromJSON(needs.<job>.outputs.<x>)` matrix, follow that output to its producing step and surface numeric `--shards`, `--split-shards`, `--*-target-seconds`, or `--shard-count` flags from its command. Otherwise name "the repo's matrix planner". Inspect which knob controls the named family before changing it.

**Runner-minute effect:** rebalancing the same existing jobs is roughly neutral. Raising the shard count adds jobs that each repeat checkout and setup and are billed separately, so it usually raises runner-minutes; on a runner that already uses all of its cores, the extra shards buy wall clock by spending those minutes.

**Detection heuristic**:

- Collect per-leg median duration of a matrix base across sampled runs; flag an atomic-unit ratio of at least 1.6×, or a plain imbalance if `max_leg_median / min_leg_median > 3` (**lower to 2x** when the slow leg is the workflow's long pole).
- **Classify the case**: without a named family, the matrix is *sharded* (case 1) only when the varying axis token is an explicit `shard`/`partition` marker. A prefix-varying / named-package / named-config axis is *heterogeneous* (case 2). Bare-number axes (node versions, etc.) are treated as heterogeneous (they are not interchangeable shards).
- **Static early warning**: inspect repository sharding scripts for a sorted test list assigned by position (`names[index::count]`, or a sorted JavaScript list filtered by `index % count`). Inserting one test reshuffles most existing assignments even before sampled legs cross the imbalance threshold. A stable name hash, or a list whose sort key/comparator demonstrably reads measured timings or weights, stays quiet: dealing a timing-sorted list is already timing-based. A custom key or comparator alone is not proof: name-derived ordering such as `key=str.lower`, `key=len`, or `a.length - b.length` still warns. The key reads timings when it names a timings, durations, or weights map or field, including as part of a compound name (`weights_map[name]`, `test_durations.get(name, 0)`, `testTimings[a]`, `b.durationMs`), or calls a helper defined in the same script that does. A key or comparator imported from another module, or a module attribute, cannot be read, so the scan cannot classify it and withholds the warning.
- A matrix using Vitest, Jest or `bun test --shard=i/n` also gets an early warning when
  it uses the default file assignment or a readable custom shard sorter without
  a measured sort key. The scanner reads Vitest
  `test.sequence.sequencer` or Jest `testSequencer`. The same measured-key rule
  applies. A computed config, an unfollowable sequencer, a Jest preset other
  than ts-jest, or a shard packer that reads recorded times elsewhere stays
  unclassified.
- Warn when each leg of a shard matrix independently fetches a timing record
  from a mutable branch, the latest workflow run, or a cache restored by key
  prefix. A pinned reference from one planner, a same-run artifact, and a
  fetch that only one leg runs (`if: matrix.shard == 1`) are outside this
  warning. The static
  finding carries no savings because it has no measured difference in shard work.

**Fix — case 1 (sharded suite), achievable by redistribution**:

- Hash-based partitioning (nextest): increase shard count to dilute hot shards.
- Explicit test lists: rebalance based on measured per-test runtimes.
- Timing-based sharding (pytest-split, nextest timing data): enable it.
- For [Vitest](https://vitest.dev/config/sequence),
  [Jest](https://jestjs.io/docs/configuration#testsequencer-string), and Bun
  (`bun test --shard=i/n`), upload per-file durations from every CI shard.
  Use Vitest's JSON reporter, Jest's `--json`, or Bun's `--update-timings`.
  Add a Vitest or Jest `shard()` sequencer that sorts longest first, breaks
  ties by path and assigns each file to the currently lightest shard. Estimate
  new files by size until CI measures them. Bun cuts shards by recorded time
  when given [`--timings`](https://bun.com/docs/test/parallel), so a Bun
  matrix that passes it is not flagged.
- Update the stored weights after every complete default-branch run. Move
  each known weight halfway toward the latest measurement, `w = (w + new) / 2`.
  Use the first valid measurement as the initial weight. PRs only read the
  record. Resolve one record at run start, for example in a planner job that
  publishes the timing commit or immutable artifact ID to every shard.
  When a record refreshes while a run is in flight, the next run can use it.
  For each shard count check that the union is the full test list and each
  test appears once. The prior [timing-sharder example](https://github.com/starslingdev/skills/issues/509)
  uses longest-first packing and refreshes its record hourly. Its author
  reported ten shards at about 150 s each on a lockfile bump.
- Set a per-file budget from the observed suite timings and target shard time.
  Flag a file above budget in the timing update, and split it before adding
  machines. For pytest, a small collection plugin can deal out the oversized
  module by test node ID with a deterministic assignment from the same pinned
  record. Keep fixtures and collect-only parity, and check that every collected
  node ID runs once. For Playwright, `fullyParallel: true` can shard individual tests.
- When two sharded suites gate the same check and use one fixed pool, transfer
  a machine from the suite whose slowest shard finishes earlier to the other
  suite. Repack each suite using measured file weights and include its measured
  setup in the projection. Compare each candidate allocation with today's
  slower finish: `Δwc ≈ max(slowest_A, slowest_B) − balanced`. Keep the total
  shard count fixed, keep a shard for each suite, and check the required gate's
  result and runtime. Fewer idle slots can lower merge wait without adding
  machines. Check actual runner-minutes before claiming a saving, since setup,
  packing inefficiency and job billing can change. Leave the projection unsized
  when these suites lack comparable timings or different runner classes make
  the fixed-pool comparison invalid.
- [How we made our CI 3x faster](https://glass.ramp.com/news/how-we-made-our-ci-3x-faster)
  reports a roughly 35-second per-file budget, with 20 seconds in its agent
  prompt, a 44-second backend test job median and a 42-second frontend median
  on four machines, down from about 1:50 on nine. These are the source's
  measurements and do not set a budget or forecast for another suite.
- Sizing: the slow shard can drop toward the mean leg duration → `Δwc ≈ slow − mean(legs)`.
- For a hand-written positional splitter, place every unlisted test by a stable hash of its test name. Keep a checked-in list of measured slow tests and pack those heaviest first onto the currently lightest shard. Take weights from the per-test timings printed by CI shards, not local runs, and exclude per-shard constants such as a one-time build paid by the first caller. Every test must land on exactly one shard: listed tests only through the packing, unlisted tests only through the hash, and a listed name that no longer exists is dropped; add a check that the union of all shards equals the full test listing with no duplicates. The same existing jobs still execute the same tests, so the runner-minute effect is roughly neutral for passing runs; any saving from fewer shard timeouts and reruns is unsized, and the wall-clock saving remains unsized until CI timings measure the imbalance. Public examples show that a net +2 tests moved 1,949 existing assignments under the stride rule and zero under the hash rule in [openclaw/crabbox#2826](https://github.com/openclaw/crabbox/pull/2826), with weights then taken from CI timings in [openclaw/crabbox#2832](https://github.com/openclaw/crabbox/pull/2832).

**Fix — case 2 (heterogeneous legs), NOT rebalanceable**:

- **Split the slowest leg itself** — sub-shard that package's own test suite (add a `shard` axis *within* the slow package), or split its work into parallel jobs (e.g. run a multi-backend leg's Postgres and MySQL as separate matrix entries).
- Do **NOT** describe this as "rebalance shard distribution" — the legs are not fungible; that advice is inapplicable and misleading.
- Sizing is bounded by the **next-slowest leg**, which becomes the new long pole: splitting the slow leg in two gives `Δwc ≈ slow − max(slow/2, second_slowest)`, not `slow − mean`. To go lower, split the next leg too (stack across the cluster).
- **Required-checks caveat**: splitting a required leg into new matrix entries / parallel jobs adds new check names. If the original leg was a required status check, add the new jobs to branch protection as required checks (or the ruleset equivalent) — otherwise the split-out work silently stops gating merges (everything stays green) until that admin-only gating step is done. If the split routes the old check's work behind a `needs:` edge and an aggregator, see OPT75's [dependency-failure skip caveat](#opt75--long-pole-optimize-or-relocate-the-dominant-step) — a dependent skipped by a failed dependency reports skipped, not failed, so the aggregator must run with `always()` (not `!cancelled()`, which a cancelled run skips) and propagate every `needs.<job>.result`, and keeping the required check name on that aggregator re-gates the merge without an admin.

This applies to any framework with sharding (pytest `--shard`, cargo-nextest `--partition`, Jest/Playwright/Bun `--shard`) for case 1, and to any package/backend matrix for case 2.
