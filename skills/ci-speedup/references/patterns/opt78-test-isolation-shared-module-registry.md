---
pattern: OPT78
impact: HIGH
class: structural
detector: critical-path-log-leaf
risk: HIGH
affected_files: 'vitest*.config.*,vitest.*.ts,vite.*config*.*,vitest.workspace.*,package.json'
fix_strategy: test-isolation-shared-module-registry
title_template: 'Per-file test isolation rebuilds the shared module graph for every test file'
category: 14
---

# OPT78 — Per-File Test Isolation Rebuilding Shared Module State

**TL;DR**: Your slowest test job spends more time re-importing the app for each test file than running the tests — because the runner isolates every file and each one rebuilds the same expensive module graph from scratch.

**Scope: Vitest and pytest.** Vitest's default per-file isolation gives each file
a fresh module registry. Pytest startup and collection use different semantics and
are described separately below. Jest runs each file in its own module registry
regardless of worker count. Per-case or per-binary process startup is [OPT85](#opt85--tests-run-in-many-processes-instead-of-one). Vitest VM pools
cannot turn isolation off and never receive that lever.

**Anti-pattern**: A vitest suite on the measured critical path whose `import` phase exceeds its `tests` phase. Every test file re-resolves, re-transforms and re-executes the same shared graph — an ORM entity registry, a GraphQL schema build, decorator registration, a DI container — and with hundreds of files in a shard that setup is paid hundreds of times. The tests themselves are not the cost; re-reaching the starting line is.

**Detection heuristic** (routed from the measured long pole, not a flat grep — ARCHITECTURE §12.3): this pattern is emitted by the `vitest-isolate-pool` leaf detector in `blocking_path.py`, which runs over the drilled long pole's captured log — not by the static scan and not by the structural router in `collect_runs.py`. It fires only when all of the following are read, never inferred:

1. The drilled long-pole job's captured log shows a vitest run whose `Duration … (transform …, setup …, import …, tests …)` line has `import + transform` above `tests`, with `import` above 30s. The detector reads the summary *shape*, not a version: the `import` label is what vitest 4.0.14 and later print (4.0.0–4.0.13 and 3.x print `collect` there), and vitest 5 prints the breakdown as percentages. Runs in those other shapes do not match, so on them the pattern stays silent rather than guessing. Those version boundaries are a dated observation (checked against vitest 4.1.x in 2026-09), not something the code checks: the contract is the summary-line regex, so a future vitest that keeps the same line keeps matching and one that changes it stops — no version gate is read anywhere. vitest may already count part of the transform wait inside `import`, so the gate is looser than it reads; it only decides whether to name the split, never a credited saving.
2. `scan.py`'s `test_runner_isolation` block — read from the repo's own vitest config files (every `vitest*` config-extension file, setup and `.d.ts` files excepted, plus any `vite.*config*` file; the local modules those configs import; and the `package.json` scripts beside them) — reports a verdict of `isolation_on` — every config file read completely, none opting out — and the log carries neither documented spelling of the CLI opt-out (`--no-isolate`, `--isolate=false`). That verdict is computed once by the scan, so a second reader of the fact cannot reassemble it wrongly from the individual fields.
3. The pole's measured dominant step category is `test`. If it is not, the leaf is not dropped: the off-category demotion (ARCHITECTURE §12.4b) keeps it as a labelled secondary observation that still names it as a HIGH-risk change, never crowned as the pole's cause and never framed as a quick cleanup.

**Withheld, not silent**: if gate 2 cannot be established — no vitest config was found, a config could not be read (including one whose bytes are not UTF-8 text, such as a UTF-16 file), a config takes its settings from a package the read cannot follow, a config sets `isolate` to a value the read cannot resolve, the config walk could not cover the repo, the config reader itself failed, the suite runs on a vm pool, or the repo already opts out — the lever is **withheld** and the pole gets the guarded `vitest-import-bound` leaf instead. That leaf still names the measured import-bound split, states that OPT78 was withheld and why, and tells the agent not to turn isolation off from this finding; it points at cutting the import cost itself. The pole therefore stays a catalog match: it never dead-ends, and it is never sent to the log-grounded gap-fill or to the maintainer loop as a pattern the catalog lacks.

The finding's evidence carries both halves of its claim, and labels each for what it is. The measured half is a verbatim line from the captured log — the `Duration` line of the slowest run, the one the finding sizes, and that run's own `Test Files` line. The config half is **not** a quoted line and says so inline — it is a statement about the *absence* of an opt-out (or, when withheld, the reason), which by construction has no line to quote — and it names the config file(s) it was read from.

Three deliberate limits follow from reading a config as text rather than executing it:

- **Any mention of `isolate` that is not the literal `true` withholds the lever — but only a literal `false` is reported as an opt-out.** A vitest config is executable TS/JS, so the value can be computed, shorthand (`{ isolate }`), spread across lines, or behind a flag. A literal `isolate: true` reads as isolation on; a literal `isolate: false` (or vitest 3.x's `singleThread` / `singleFork: true`, which vitest 4 maps to `isolate: false`) is a **resolved opt-out** the report can quote; anything else — a computed value, a shorthand, the word in a comment — is reported as **unresolved**, which withholds the lever just the same but is never stated as the fact that the repo already opts out. The distinction matters because the withheld message names a file and a line: calling an unresolvable line an opt-out told the reader their repo opts out at a line that says no such thing.
- **A package the config takes its settings FROM withholds the lever; a package it merely uses does not.** Settings pulled in through `mergeConfig` / `extends` are followed into the local module they come from. A base that is a bare package specifier cannot be followed, so if the config uses that binding as a config base — merged, spread, read as `.test`, named by `extends`, or re-exported whole — the lever is withheld, whatever the package is called (`@acme/tooling` is as likely as `@acme/vitest-config`). A bare specifier used as anything else — a plugin, a test environment, a mock helper, a side-effect import such as `dotenv/config` — cannot carry the opt-out and is ignored. Deciding by package NAME instead was wrong in both directions at once: it missed bases with neutral names, and it permanently withheld the lever from every repo importing an ordinary plugin whose name happens to contain "vitest" or "test" (`@cloudflare/vitest-pool-workers`, `vitest-environment-nuxt`, `@storybook/test-runner`).
- **Config discovery is a bounded walk, and an incomplete walk withholds the lever.** Root configs plus a capped walk beneath them (build output, `node_modules`, a known-inert set of dot-directories such as `.git`, `.github` and local worktree copies under `.claude`, and Bazel's `bazel-*` links are skipped — any other dot-directory IS walked, because `.config/vitest.config.ts` is a real place to keep one), so a monorepo's `packages/*/vitest.config.ts` is seen. If the walk leaves ground unvisited that could hold a config — it hit its file cap, or it pruned a directory that is a package root or holds one a single grouping level down, for depth, for being a symlink, for carrying a build-output name (`build`, `out`, `vendor`, `target`), or for being unreadable — it reports itself **truncated** and the lever is withheld: "no opt-out was found" is not "no opt-out exists", and a repo that has already adopted this lever must never be told to adopt it. The package-root test is what keeps that guard from swallowing the pattern whole: a vitest config sits at a package root beside its `package.json`, while ordinary source trees nest well past the depth bound and hold no config at all, so counting every deep directory would mark nearly every repo truncated and retire the pattern in silence.
- **One opt-out anywhere withholds the lever for the repo.** A repo that has already stood up a shared-registry project is mid-rollout by this entry's own recipe, and telling it to adopt the lever again would be noise. The consequence is accepted: once the first file opts in, ci-speedup stops raising this lever (the withheld leaf still names the import-bound split), and extending the rollout to more files is the maintainer's call, informed by their own benchmark rather than by a repeat finding.

**Fix recipe**: Let a reviewed subset of test files share one module registry per worker, as an **opt-in project** — never a global flip.

1. Read the vitest config's history first: if isolation is set the way it is on purpose, a change that contradicts that is a policy change for the owner, not a quick win.
2. Add a SECOND vitest project (in `projects`) with `isolate: false`, and keep the existing isolated project as the default. vitest selects a project's files by `include` globs, so files join the shared project only through an explicit per-file list or a dedicated filename suffix — joining is a reviewed act.
3. Write explicit **teardown** for every piece of shared state the joining files touch — module-level caches, registries, singletons, DB/HTTP clients, global config. A shared registry means one file's leftovers are the next file's starting state.
4. Files that use fake timers, or that hold shared state you cannot untangle safely, **stay in the isolated project**. Leaving files behind is the expected outcome, not a failure.
5. Attack the underlying setup cost too where you can (lazier imports, a cheaper schema build) — that fix carries none of this risk.

**Mandatory guardrail (this pattern is invalid without it)**:

1. **Opt-in per file, never a global `isolate: false`.** A repo-wide flip silently changes the execution model of every test that already passes.
2. **Teardown before a file joins.** No file joins the shared project until the state it mutates is explicitly reset between files.
3. **Randomize file order in the shared project** (`sequence.shuffle`). Order dependence that a fixed order hides is exactly what this change can introduce.
4. **No-weakening rail**: speed is never bought by verifying less. Sharing a module registry must not skip setup a test depends on, and a file that only passes because an earlier file did its setup is not a passing test.

**Failure mode, plainly**: a test that passes only because a previous file left state behind — or fails only because of it. That is an **order-dependent green**, which is worse than a red: CI stays green while the suite has quietly stopped checking what it claims to check.

**Conservative rollout (REQUIRED)**: Start in **shadow mode** — the candidate files run in BOTH projects, with the shared project non-required — and compare results over real PR traffic. Only once they agree does a file leave the isolated project (exclude it from that project's `include`, or it runs twice). Move files in small batches, each with its teardown, and revert a file to the isolated project at the first unexplained failure. Keep the full isolated run on the merge queue / default branch until the shared project has been stable across a representative stretch of PR traffic.

**Sizing — deliberately uncredited**: the realizable saving **cannot** be derived from config, and this skill does not credit one. The only number it reports is the measured `import` share of the drilled run, which is an upper bound on what removing repeated imports could touch — not a saving, because part of that import cost is paid once per worker whatever you do. Turning the lever into a number requires a **benchmark**: run the candidate files in a shared-registry project and compare the suite's wall time against the isolated project. OPT78 therefore carries no `_SIZING` model and never contributes a credited wall-clock or runner-minute saving. A structural lever the router places on the same pole (typically OPT75 on a test-dominant pole) keeps its own sizing, which is that lever's estimate, not OPT78's.

**Real-world example (Linear, 2026)** — someone else's published result, not a projection for your repo. Source: ["AI coding has made CI a bottleneck, so we reworked ours to keep up"](https://linear.app/now/ci-bottleneck-reworked). Linear called this their largest single performance improvement, worth roughly 17% in monthly savings at their volume. They introduced an opt-in vitest project with `isolate: false` so reviewed files could share a module registry within each worker, rather than rebuilding their entity, GraphQL and decorator graph in each test shard. Their slowest shard fell from roughly 300–379s to about 195s and total API-shard runner time dropped from about 32.8 to 22 minutes per run. They also called it the optimization with the highest correctness risk: eligibility was explicit per file, teardown was added for the shared state, and files using fake timers or otherwise-untangleable state were left in the isolated project.

**Risk**: **HIGH** — correctness exposure. NEVER list as a quick win.

---

## Pytest startup and collection

Read the per-line timestamps from the slowest session in the captured log.
Startup runs from the session banner to `collected N items` or xdist's
`N workers [M items]`. Tests run from there to the session summary. Startup
must exceed 30 seconds and exceed the test segment. The observed startup
time is a saving ceiling until a benchmark validates the actual change.
Missing boundaries, quiet output or a truncated session withhold sizing.
When the dominant measured step is outside test work, the result is a
secondary observation with no pole credit.

Read source-attributed xdist and plugin options from `pyproject.toml`,
`pytest.ini`, `setup.cfg` and `tox.ini`. Report module-level app-factory or
`create_all` calls in root `conftest.py` as leads to inspect. pytest imports
the root `conftest.py` and installed plugins while configuring, before the
session banner, so that work is outside the measured startup segment. These
facts do not control the log timing gate.

1. Profile imports first with [`python -X importtime`](https://docs.python.org/3/using/cmdline.html#cmdoption-X).
2. Defer expensive initialization until a test actually uses it.
3. Disable unneeded plugins with [`-p no:<name>`](https://docs.pytest.org/en/stable/how-to/plugins.html#deactivating-unregistering-a-plugin-by-name)
   and turn off unused telemetry or tracing exporters.
4. Consider a warm parent and [`gc.freeze()`](https://docs.python.org/3/library/gc.html#gc.freeze)
   only after measuring. Forking after threads start can deadlock. Re-create
   DB and HTTP clients and verify thread, handle and random-state isolation.
   Run tests in random order over representative PR traffic before rollout.
5. Narrow discovery through `testpaths` and `norecursedirs`, or use
   `--import-mode=importlib` when the package layout supports it.

[xdist workers collect independently](https://pytest-xdist.readthedocs.io/en/latest/how-it-works.html).
Keep setup that tests depend on and compare the collected and executed test
counts before and after every change.

```json report-defaults-contract
{
  "test-startup-floor": {
    "decision": "per-pattern-minimums",
    "sources": {
      "pytest_startup.py:OPT78_STARTUP_FLOOR_S": 30.0
    }
  }
}
```
