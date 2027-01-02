---
pattern: OPT84
impact: MEDIUM
class: structural
detector: critical-path
risk: MEDIUM
affected_files: '.github/workflows/*.yml,.github/workflows/*.yaml,package.json,pyproject.toml,setup.cfg,.flake8,tox.ini,mypy.ini,requirements*.txt,requirements/*.in'
fix_strategy: slow-tool-on-pole-has-native-drop-in
title_template: 'A slow step on the long pole runs a tool that has a native drop-in'
category: 14
---

# OPT84 — A Slow Step on the Long Pole Runs a Tool That Has a Native Drop-in

**TL;DR**: OPT84 identifies long-pole steps where a native tool is worth
benchmarking. The JavaScript and Python rows cover lint, formatting, type checks, dependency
installation, and Vitest or Jest steps that could be compared with `bun test`.
The card names the existing tool, the candidate, and the compatibility checks.
The step's measured time is a ceiling. Credit requires a benchmark.

**Anti-pattern**: A drilled long-pole job spends at least 20 seconds in a lint,
format or type-check step eligible for the swap table, or at least 20 seconds
and 15% of the pole in a dependency install or test runner in the table.

**Detection heuristic** (routed from the measured critical path, once per drilled pole; no gh call of its own). A step is a candidate when:

1. it measures at least 20s (OPT83's absolute floor);
2. its measured category is `scan` or `build`, or it is an `install` or
   `test` step that is also at least 15% of the pole's measured time. Read an
   install or test step for its own row only;
3. it is a `run:` step.

An install inside a `scan` or `build` step (`pnpm install && pnpm build`) reports the row only when that step clears the same 15%, and when the step runs anything besides the install the card says that the ceiling and the floor are the whole step's time. On an `install` step, an exit the read cannot follow (a setup script, `make`, an action) is the `tool_not_in_table` verdict, not a held-back listing, unless the step's own `run:` names an npm, pnpm or Yarn install. A package-manager read that cannot be used drops only the install row: a lint row on the same step still reports.

Its command is split on `&&`, `||`, `;`, `|` and newlines. A package-manager script call (`pnpm lint`, `npm run format:check`, `yarn typecheck`, `bun run ...`) is followed through the `package.json` scripts of the step's working directory, up to five levels deep, and runner calls (`npx`, `pnpm exec`, `bunx`, `yarn dlx`) are unwrapped. A `pnpm <name>`, `yarn <name>` or `bun <name>` that no script defines in the nearest `package.json` at or above the step's directory runs the binary of that name, as those package managers do, and is read as that command: `pnpm eslint .` is ESLint, and `pnpm vite build` is a CLI the table has no row for. A path or script file in that place (`bun build.ts`, `pnpm ./x.js`), a colon name (`yarn lint:ci`, which Yarn Berry runs from whichever workspace defines it) and pnpm's workspace-wide `recursive` are held back. The resulting commands are matched against the v1 rows of the swap table:

| Command | Row | Fit |
|---|---|---|
| `prettier --check`, `-c`, `--list-different` or `-l`; `pretty-quick --check` | Prettier → oxfmt | drop-in, or run both when a `package.json` from the step's directory up to the root declares a Prettier plugin (`prettier-plugin-*`) or a Prettier config this audit reads lists `plugins` (oxfmt may not carry them), or when a Prettier config file this audit does not open (`.prettierrc.js`, `prettier.config.*`) applies, since its plugins and options are unknown. A `package.json` or Prettier config on that walk that cannot be read holds the step back (see below) |
| `eslint` | ESLint → oxlint | run both (the dual-run recipe) when any applicable config has: custom local rules; the `tailwindcss` plugin; a framework plugin; any other plugin oxlint does not carry natively (`convex`, for example); a `react-hooks/exhaustive-deps` rule; type-aware parsing that is on or cannot be resolved; plugins and local rules the read could not see; or a shareable config or config import the read did not follow. Command-line flags that bring in rules or parsers the config does not show (`--rulesdir`, `--plugin`, `--rule`, `--parser`, `--ext`) also mean run both. Drop-in only when the config was read in full and none of these is present. Either way the risk is HIGH whenever the card reports this row. Deferred to OPT82 when OPT82 already reports that step: the ESLint row's fit reads "see OPT82 first" and it adds no high risk; a step whose only table tool is that ESLint run gets no card (a verdict, below) |
| `tsc` with `--noEmit`, bare `tsc` / `tsc -p ...` with `compilerOptions.noEmit: true`, or `tsc -b` / `tsc --build` with all resolved projects set to `noEmit` | type-check-only `tsc` → TypeScript 7 | drop-in for a type-check-only step. The config read follows `extends`: relative files, and packages installed under `node_modules` in the checkout. Build mode must resolve every requested and referenced project; emitting or unreadable builds stay outside the recommendation |
| `vue-tsc --noEmit` | TypeScript 7 benchmark with Vue-compatible tooling | run both. The native compiler alone does not check `.vue` files. Retain `vue-tsc` until the candidate toolchain can run the same Vue check with equivalent diagnostics |
| `npm ci`, `npm install` / `npm i`, `pnpm install` / `pnpm i`, `yarn`, `yarn install`, with flags only (a bare `yarn` is read only when the step's own `run:` writes it; one a script runs is not seen) | npm / pnpm / Yarn install → `bun install` | always run both (the side-by-side recipe below), with the caveats the repo root shows as the reasons: its lockfile's migration, dependency install scripts, the runtime staying Node, a `pnpm-workspace.yaml`'s packages and catalogs, a Windows runner. A global install (`-g`) or one naming packages (`npm install foo`) is not the repo's dependency install |
| `vitest run` / `vitest --run`, or `jest`, on a `test` step: not watch mode (`--watch`, `--watchAll`, Vitest's `-w`, unless set `=false`), not `vitest bench` / `dev` / `list` / `related` / `watch`, and not a print, cache or setup command (`--listTests`, `--showConfig`, `--clearCache`, `--init`, `--version`, `--help`). A bare `vitest` is not read | Vitest / Jest → `bun test` | always run both: Bun changes the runtime under test, and the file and test counts must match before the old runner goes |
| `oxlint`, on a `scan` or `build` step. A `bun lint` on the same step is the target already in use, and so is one inside the package's own `lint` script or run with `--no-script` (Bun's docs: both are Bun's linter); any other `bun lint` runs the `lint` script and is read through to it | oxlint → `bun lint` | always run both: strip the inline suppressions, run both linters on the same commit and diff the two problem sets (file, line, rule), not only their counts, with `--deny-warnings` / `--max-warnings` kept the same on both sides |

The install row reads the package-manager files of the install's own directory and of every directory above it up to the repo root (the scan's `package_manager` read of the root and `package_manager_dirs` for each other directory with a `package.json`: lockfiles, `packageManager` field, `pnpm-workspace.yaml`, `.npmrc`, pnpm hook files and Yarn's `.yarnrc.yml` / Plug'n'Play loader). The nearest directory with a lockfile names the lockfile, and the nearest `.yarnrc.yml` that sets `nodeLinker` decides it, as Yarn's own nearer-wins config does. It is already done (`target_already_in_use`) when a `bun.lock` or `bun.lockb` is the nearest lockfile, the nearest `packageManager` names `bun@`, or the step itself runs `bun install`. It is blocked (`install_swap_blocked`, a verdict) when Yarn Plug'n'Play is on (a committed `.pnp.cjs`; or `nodeLinker` set to `pnp`, or unset, Yarn's `pnp` default, where Yarn 2+ is in use: a `.yarnrc.yml` or a `packageManager` of `yarn@2` or later): bun's documented linkers are hoisted and isolated, both into `node_modules`, and its Yarn migration does not carry `nodeLinker`. It is also blocked by a pnpm install hook (`.pnpmfile.cjs` / `.pnpmfile.mjs`, or a `pnpmfile` setting in `.npmrc` or `pnpm-workspace.yaml`), which rewrites packages at install time and is not among the settings bun's pnpm migration carries.

The test-runner row reads `vitest run`, `vitest --run` and Jest invocations
that execute tests. The same step already running `bun test` is
`target_already_in_use`. The fit is always to run both.

The oxlint row reads `oxlint` leaves. An oxlint run beside ESLint on the same step still makes the ESLint
row's target already in use, so that step reports the oxlint row alone, and
its fit reasons name the step's other commands: ESLint, which keeps such a
step on the pole, still runs after the swap, so the ceiling is the whole
step's time and oxlint's share of it is unknown until measured. The
benchmark pair times the step's oxlint command against `bun lint --no-script`
with the same flags and arguments, which Bun's oxlint guide keeps unchanged.

The Babel, Webpack, `bun check` and `bun fmt` rows are recipe only in v1: listed in the swap table, never detected. Several leaves of the same tool in one step (the same `eslint` run reached in several workspace packages, for example) are one tool row on the card, not one row per leaf.

The Data sources row **tool swap: held back** names up to five dropped candidate steps with their reasons, then "and K more". The findings JSON retains every verdict. Verdicts include: none of the step's tools is in the table; the target is already in use (the same step already runs `oxfmt` or `oxlint`, or `bun lint` for the oxlint row, `eslint-plugin-oxlint` or a declared `oxlint` / `oxfmt` sits on the step's manifest walk, or `typescript` 7 or later is declared; for the install row, bun is already the repo's package manager, above); the install swap is blocked by Yarn Plug'n'Play or a pnpm install hook; a `tsc` that emits or uses an unsupported command; a step whose only table tool is an ESLint run OPT82 already reports (other tools on that step still qualify, and the card shows the ESLint row as "see OPT82 first"). A verdict reached before a step is selected, such as a pole not tied to a workflow file or a pole with no candidate step, is counted without a named step.

Type-check scripts reached through a readable Turbo or Nx task resolve projects from
the script's own package directory. A literal `nx run project:target` can resolve
through a unique project configuration with an explicit `nx:run-script` target.
Under `nx run-many`, a package's script counts only when Nx would run that script:
no `nx.json` plugins, no `targetDefaults` command or options for the task, and no
`project.json` or package.json `nx` target of that name other than a plain
`nx:run-script` for it.
Opaque tasks and unreadable project configs stay held back.

What "not in the table" covers depends on the repo. In a repo with no JavaScript manifest at all, a generic runner (`make`, `just`, `pre-commit`, `concurrently`, `ng`, `gulp`, `docker` and the like) and any `uses:` action are this verdict, while a direct leaf such as `npx prettier --check .` still fires. In a repo with a JavaScript manifest, a generic runner may run any of the table's tools behind its own configuration, so it is held back (below), and so is an action this audit does not know; only an action on the known allow-list (checkout, `setup-*`, cache, CodeQL, Docker and similar, none of which lints, formats or type-checks) is the verdict. A manifest that exists but cannot be read is held back, never this verdict. A nameless step GitHub names `Run <command>` whose command runs only non-JavaScript tools (`cargo clippy`, `go test`, `uv sync`; a wrapper such as `sudo`, `uv run` or `bundle exec` is read through to what it runs) is this verdict in any repo, even when the step itself cannot be matched in its job (an expression in the command, or two steps sharing that name), but never when the workflow file or the job cannot be matched; when the step is not matched only the first line of its `run:` is visible, so a later line that runs a table tool goes unseen.

**Held back (fails closed)**: counted, and listed in the Data sources row "tool swap: held back" with a plain-English reason; never reported.

| Held back when | Why |
|---|---|
| step timings or step records unreadable; workflow file unreadable, or the check produced by more than one workflow when the pole has a candidate step (or steps that cannot be read); pole job (a job produced through a reusable workflow call, or a matrix job whose name is an expression, for example) or candidate step not matched to exactly one YAML step | the timings cannot be tied to the YAML (as in OPT83) |
| a `${{ }}` in the candidate's command, `working-directory`, `env:` or `shell:`, or in a `defaults.run.working-directory`; or the command changes directory | the command is only known when the step runs |
| a script the resolver cannot follow (a missing or unfollowable `npm run` target, a script defined in an ancestor's `package.json` when the step's own directory has none, or no `package.json` read at or above the directory, or a nearer one the scan's manifest walk did not reach); more than five levels deep; `package.json` unreadable, or a delegator (`turbo run`, `nx`, `lerna run`, `node ./script/x.js`) whose targets are not resolved (a task-runner expansion is only trusted when the manifest walk was complete); in a repo with a JavaScript manifest, a generic runner (`make`, `just`, `pre-commit`, `concurrently`, `ng`, `gulp`, `docker`, …) whose own configuration this audit does not read; a shell script or interpreter (`bash`, `sh`, `./x`, `*.sh`), `xargs`, or `npm test` / `npm start` whose script is missing (wrappers such as `time`, `env`, `timeout`, `nice` are stripped and what they run is read) | what runs is unknown |
| a subshell (`(cd dir && ...)`) inside a script, or a package manager pointed at another directory (`-C`, `--dir`, `--prefix`) | which project's tools run is unknown |
| the candidate is a `uses:` step whose `uses:` or `name:` says it may lint, format or type-check (it contains `eslint`, `prettier`, `oxlint`, `oxfmt`, `lint`, `format`, `tsc`, `typecheck` or `type-check`, or it is a local action whose label says `check`); in a repo with a JavaScript manifest, any action not on the known allow-list (checkout, `setup-*`, cache, CodeQL, Docker and similar, which are the tool-not-in-table verdict) | what it runs is inside the action |
| ESLint found, but the applicable config is unreadable, truncated, missing, or ambiguous between nested flat configs (read the way OPT82 reads it, including `ESLINT_USE_FLAT_CONFIG=false`) | the fit (plain, dual-run or deferred) cannot be decided |
| ESLint found, but the repository scan behind the report carries no ESLint config read (`type_aware_lint_scan_missing`), or the scan's ESLint config reader failed (`type_aware_config_reader_failed`) | whether type-aware rules are on, and so the fit, is unknown |
| Prettier found, but a `package.json` or a Prettier config on the step's walk cannot be read | whether a plugin makes the fit "run both" is unknown |
| bare `tsc` or `tsc -p ...` whose project or inherited config cannot be resolved from the local checkout | whether the step only checks types is unknown |
| type-check-only `tsc` found, but no `package.json` declares `typescript`, the declared version is unreadable, a `>=` range (which TypeScript 7 already satisfies), or not a plain semver range, or the manifest walk was truncated, never reached the step's directory, or hit an unreadable manifest | whether the repo is already on 7 is unknown |
| the step's working directory is outside the checkout | the manifest to read is unknown |
| an install row found, but the scan carries no package-manager read of the install's directory or one above it (one whose `package.json` the walk found, or ground it never looked at), or a `package.json`, `.yarnrc.yml`, `.npmrc` or `pnpm-workspace.yaml` there could not be read (or `nodeLinker` is set through `${...}` interpolation) | whether bun is already in use, or a caveat blocks the swap, is unknown |

**Ordering**: OPT82 runs first, and on a step it reports OPT84's ESLint row defers to it ("see OPT82 first"). OPT83 and OPT84 can both fire on one pole (one runs steps side by side, the other makes a step faster); each renders its own card, OPT83 first.

**Swap table** (published ranges from real benchmarks, not this repo's numbers):

| Source | Target | Realistic speedup | Drop-in? | Docs | Notes |
| --- | --- | --- | --- | --- | --- |
| **Prettier** | **oxfmt** | **~4–30×** (depends on tree size + tailwind sort) | Mostly | [Migrate from Prettier](https://oxc.rs/docs/guide/usage/formatter/migrate-from-prettier.html); [oxfmt overview](https://oxc.rs/docs/guide/usage/formatter.html) | Drop-in for JS/TS/CSS/MD. Respects `.prettierignore` globally: a file listed there is not formatted even when passed explicitly (oxfmt's ignore-files docs). `npx oxfmt --migrate prettier` produces a config from `.prettierrc`. Tailwind class sort uses oxfmt's own algorithm — order differs from `prettier-plugin-tailwindcss`. Embedded formatting (CSS-in-JS and GraphQL in template literals) is on by default (`embeddedLanguageFormatting: "auto"`), so expect diffs there too. |
| **ESLint** | **oxlint** | **~8–20×** realistic (NOT the 50–100× advertised when type-aware rules and custom plugins exist) | Partial fit only | [Migrate from ESLint](https://oxc.rs/docs/guide/usage/linter/migrate-from-eslint.html); [oxlint overview](https://oxc.rs/docs/guide/usage/linter.html) | Recommend a **dual-run scoped ESLint pattern** when ANY of the following are present: custom local rules, `tailwindcss` plugin, type-aware rules requiring `tsgolint`, framework plugins or any other plugin oxlint does not carry natively (`convex/*`, `next/*`), `@typescript-eslint/*` type-aware rules, or a `react-hooks/exhaustive-deps` configuration the team relies on. In dual-run, oxlint runs first across the tree; ESLint runs second with a config restricted to the rules oxlint can't replicate. Do NOT recommend a wholesale oxlint-only swap when these gates are present. When type-aware rules are on (or cannot be resolved), the card says run both; when OPT82 already reports that step, OPT82's ledger is the prerequisite this row assumes: run it first ([OPT82](#opt82--lint-builds-the-whole-type-graph)). |
| **Babel** (recipe only, not detected in v1) | **SWC** | **~10×** compile | Yes for most | [Migrating from Babel](https://swc.rs/docs/migrating-from-babel) | Drop-in via `next/babel`, framework integration, or `@swc/jest`. Verify any custom Babel plugins have SWC equivalents before recommending. |
| **Webpack** (recipe only, not detected in v1) | **Turbopack** | **~2–5×** build | Yes (Next.js 16+) | [Turbopack](https://nextjs.org/docs/app/api-reference/turbopack) | Default in Next.js 16+. Check for `webpack:` overrides in `next.config.js` that force fallback to webpack — those often need to be ported or removed before Turbopack is actually active. |
| **`tsc --noEmit`** (TypeScript 5.x/6.x) | **TypeScript 7** (`typescript@^7`, the native port; the command is still `tsc`) | Vendor-stated "typically 8x to 12x on full builds" (TypeScript 7.0 announcement); measure per repo | Yes for type-check-only steps | [Announcing TypeScript 7.0](https://devblogs.microsoft.com/typescript/announcing-typescript-7-0/) | Same checker, native and multithreaded: an upgrade of the real type-check, not a swap to a tool that skips it, and NOT the esbuild/swc anti-row below, which strips types. TypeScript 7.0 is stable (7.0.2 is `latest` on npm); the older `tsgo` / `@typescript/native-preview` preview is superseded, so do not recommend it. Caveats: 7.0 ships without a programmatic compiler API (expected in 7.1), so tools that call it (typescript-eslint type-aware rules, webpack/ts-loader style loaders) need the side-by-side `@typescript/typescript6` alias (`tsc6`); 7.0 changes defaults (`strict: true`, `types: []`, no `baseUrl`), so expect new errors on upgrade. On small CI runners, `--checkers` / `--singleThreaded` bound memory. Keep the old compiler for anything needing the API. |
| **npm / pnpm / Yarn install** | **`bun install`** | Vendor-stated **5–19×** in CI without a cache and **8–21×** with a warm one, on one Next.js app with about 220 packages ([bun install benchmarks](https://bun.com/package-manager)); measure per repo | Installer swap, run side by side | [bun install](https://bun.com/docs/pm/cli/install); [Lockfile](https://bun.com/docs/pm/lockfile) (migration) | Works in an existing Node.js project; the runtime stays Node. The first `bun install` migrates one lockfile (the first it can of `npm-shrinkwrap.json`, `package-lock.json`, `yarn.lock`, `pnpm-lock.yaml`; never an npm 6 `lockfileVersion` 1 one) to the text `bun.lock` and keeps the original. Dependency lifecycle scripts run only for packages on bun's default trusted list or in `trustedDependencies` (setting the field replaces the default list), so a native addon built in `postinstall` (node-gyp) can be skipped; `bun pm untrusted` lists the blocked ones. Workspaces (`workspaces` globs, `workspace:`) and catalogs (`catalog:`) are supported; a `pnpm-workspace.yaml`'s packages and catalogs move to the root `package.json`. Windows 10 version 1809 or later. bun's documented linkers (hoisted, isolated) both install into `node_modules`, and its Yarn migration does not carry `nodeLinker`. Set up with `oven-sh/setup-bun` and pin its `bun-version` (1.2 or later writes the text `bun.lock`). |
| **Vitest / Jest** | **`bun test`** | No suite-wide range established | Always run both (HIGH risk) | [Bun test runner](https://bun.com/docs/test); [Jest migration](https://bun.com/docs/guides/test/migrate-from-jest) | Bun changes the runtime under test. Compare both runners on the same commits and match file counts, test counts, skips and failures before removing the old runner. Keep incompatible files on the old runner in their own step until they match. |
| **oxlint** | **`bun lint`** | No published range established | Run both (problem-set diff) | [Bun linter](https://bun.com/docs/lint); [Migrate from oxlint](https://bun.com/guides/lint/migrate-from-oxlint) | Reads `.oxlintrc.json`, its `jsPlugins` and `oxlint-disable` / `eslint-disable` comments; flags and arguments stay the same. Bun's guide lists its intentional differences: the rules are those of one oxlint release whatever version was installed, there are no `jsdoc/*` or `vue/*` rules (naming one exits 2), an unknown rule no longer stops the run, output is sorted, and control-flow rules follow ESLint. `bun lint` runs a `lint` script when `package.json` has one; `bun lint --no-script` is always the linter. `bun lint --no-script --doctor` lists the configured rules Bun does not run. Keep oxlint where an editor's oxc language server uses it. |
| **oxfmt** (recipe only, not detected) | **`bun fmt`** | No published range established | Recipe only | [Bun formatter](https://bun.com/docs/format); [Migrate from oxfmt](https://bun.com/guides/format/migrate-from-oxfmt) | Reads `.oxfmtrc.json` and prints what one oxfmt release prints, so a repo on an older oxfmt sees a few files change once. `bun fmt` runs a `fmt` script when `package.json` has one. Without an `.oxfmtrc.json`, add `{}` before uninstalling oxfmt, or Bun formats like Prettier. Ship the bulk reformat as its own commit. |
| **`tsc --noEmit`** | **`bun check`** (recipe only, not detected in v1) | Vendor-stated 1.4–7.8× faster than v1.4.3, and up to 15× for `bun check -b` versus the previous Bun; both compare against older Bun, not `tsc`; measure per repo | Alternative, not a drop-in | [Bun v1.4.4 release notes](https://bun.com/blog/bun-v1.4.4#new-in-bun-check) | alternative, not a drop-in: requires Bun in the job; type-check behavior must be verified against `tsc` on the repo before switching. |
| **`tsc --noEmit`** | esbuild/swc typecheck | **DO NOT recommend** | **Anti-pattern** | none (never a target) | esbuild and swc do not typecheck. They strip types. A real type-check needs the TypeScript compiler itself (`tsc`, or its TypeScript 7 native port above). Recommending this swap is a coverage regression masquerading as a speedup — the "speed without coverage is a regression" principle explicitly forbids it. Skip it. |

**TypeScript 7 stays the default recommendation** for `tsc --noEmit`, because it is the true drop-in. `bun check` is an alternative to evaluate with the same output comparison and benchmark guardrail.

**Fix recipe**: read the target's docs (linked in the table; the TypeScript 7 row links the release announcement, as there is no separate migration guide) and migrate the config. The card's tool row reads "<target> is the native replacement" and states the fit in its own words: "drop-in", "run both: …" with the reasons, or "see OPT82 first". Its benchmark line pairs the step's own command with the target's; the target run uses the tool's defaults until the repo's config is migrated to it, so migrate the config first and only then time both. Every rule, plugin, file set and check stays; when the target lacks one the repo relies on, run both tools (the target across the tree, the old tool scoped to what the target cannot do) rather than dropping it. Benchmark both tools on the same commit and the same runner class before claiming a number, and if the swap reformats files, ship the recipe and the bulk reformat as separate commits.

**Install row recipe (side by side)**: the card adds one line for it. On the same commit and runner class, install once with the current package manager and once with `bun install` (set up with `oven-sh/setup-bun` at a pinned `bun-version`, 1.2 or later), each into a fresh `node_modules` (every workspace package's too), and run the test suite against each install, in whichever job runs it. The benchmark pair carries the install's dependency-set flags to bun (`--omit=dev` / `--production`, omitted optional dependencies, `--ignore-scripts`). Keep the old lockfile until both pass. Before the old installer goes, list what else still uses it (`actions/setup-node` `cache:` fails when its lockfile is gone, `pnpm/action-setup`, other workflows, the `packageManager` field Corepack enforces, Dockerfiles and deploy settings, the dependency-update bot) and move each one. Then commit `bun.lock` together with the `package.json` changes the migration made (a pnpm workspace's packages and catalogs), switch CI to `bun ci` (bun's `--frozen-lockfile` install, which fails when `package.json` and the lockfile disagree), and delete the old lockfile in its own commit. Check, from bun's docs:

- **Lockfile**: the first `bun install` writes the text `bun.lock` (the binary `bun.lockb` is pre-1.2) and keeps the old lockfile; bun does not enable `--frozen-lockfile` in CI on its own.
- **Lifecycle scripts**: bun runs a dependency's `preinstall` / `postinstall` only for packages on its default trusted list or in `trustedDependencies`; listing any package there replaces the default list, and `file:` / `git:` / `github:` sources must be listed by name. A skipped native build (node-gyp) may fail only at runtime, not in the tests, so compare the scripts `bun pm untrusted` lists as blocked with those the current installer runs: npm and Yarn run every dependency's scripts, while pnpm 10 runs none by default, so against pnpm 10 bun's default trusted list can run more install-time code, not less.
- **Workspaces and catalogs**: `workspaces` globs, `workspace:` ranges and `catalog:` / `catalog:<name>` are supported; a `pnpm-workspace.yaml`'s package list and catalogs move into the root `package.json` `workspaces` field, and `pnpm.overrides` / `pnpm.patchedDependencies` are copied to the root-level fields.
- **Runtime**: this row swaps the installer only. Scripts and tests keep running on Node; moving the runtime to bun is a separate decision this pattern does not make.
- **Windows**: bun needs Windows 10 version 1809 or later; confirm the install and the tests on the Windows leg.
- **Blocked (never reported)**: Yarn Plug'n'Play, and a pnpm install hook, above.

**Test-runner recipe (side by side)**: Keep Vitest or Jest imports where Bun
supports them. Check module mocks and hoisting, fake timers, snapshots,
environment and DOM setup, `setupFiles`, workspace projects, and coverage
output. Keep unsupported files on the existing runner. If files share module
state, reset it after every file and randomize file order (OPT78). Report the
step's measured p50 as a ceiling and keep the saving uncredited. The examples
below give one combined result for eight changes and a one-file example;
neither is a suite-wide speedup for swapping runners.

**oxlint → `bun lint` recipe (side by side)**: the card adds one line for it.
Validate on a scratch copy of the tree: strip every inline suppression
(`oxlint-disable`, `eslint-disable`), run oxlint and `bun lint --no-script`
with the same flags, and diff the two problem sets by file, line and rule.
Matching counts are not enough, because a lost problem and a new one cancel
out. Settle every problem only one linter reports before oxlint goes: a rule
`bun lint` does not run stays on oxlint in its own step, and a problem only
`bun lint` finds is fixed or turned off by name, in review. Keep the warning
gate the same on both sides (`--deny-warnings`, or `--max-warnings N`), so a
warning fails both runs alike. `bun lint --no-script --doctor` lists which configured
rules run natively, which run in JavaScript and which do not run. Risk is
MEDIUM: the problem-set diff shows any lost rule before oxlint is removed.

**`bun fmt` (recipe only)**: `bun fmt` reads an existing `.prettierrc` or
`.oxfmtrc.json`. Expect a small bulk reformat on the switch, a handful of
files in a large tree, and ship it as its own commit, separate from the
command change, as the fix recipe above asks of every formatter swap. Check it
with `bun fmt --no-script --check` on a clean tree before and after.

**Pre-release Bun pin rail**: the oxlint and test rows' cards carry it. If the
Bun feature a swap needs exists only in a pre-release build:

- pin that exact pre-release version (in `oven-sh/setup-bun`'s `bun-version`
  or the lockfile), never a moving canary tag;
- use it only for the steps that need it (tests, lint); installs and builds
  stay on the stable release;
- record, in the same pull request, the files to delete or revert when a
  stable release carries the feature (the pin and the setup it added), so
  removing the pin is a known, small change.

**Side-by-side failure classes (test-runner swaps)**: the test row's card
carries them. A faster runner, or a random file order, can fail tests that
passed only because the old runner was slow: a test that asserted a state
before an earlier test's request had arrived, or that relied on module state
another file left behind. Classify each failure that differs between the two
runners:

- **(a) runner incompatibility**: an API, mock, environment or setup the new
  runner handles differently. Keep that file on the old runner, in its own
  step, until it matches.
- **(b) a real leak or order dependency** that speed or random order exposes.
  Fix it in the test: await the request, reset the state after every file,
  remove the shared state. Never fix it with retries, longer timeouts or
  skips, and never move a (b) failure back to the old runner to hide it.

**Real-world example** (its numbers, not a forecast for any other repo):

- Three posts by @pontusab on X, linked from [starslingdev/skills#508](https://github.com/starslingdev/skills/issues/508): "Our full CI pipeline is now sub 1 min." lists "Vitest -> bun test" as the first of eight changes, with one combined result for all eight and no per-change number. The author's published prompt for the change keeps the `vitest` imports, resets state after every file, runs in random order, and runs old and new side by side first. A follow-up post shows "12× faster test runs with Bun canary" for `vitest run → bun test` on a single one-file example test, not a real suite.

- Glass, ["How we made our CI 3x faster"](https://glass.ramp.com/news/how-we-made-our-ci-3x-faster) (2026-12-07), linked from [starslingdev/skills#574](https://github.com/starslingdev/skills/issues/574): one repository moved its format, lint, type-check and test jobs onto Bun (oxfmt → `bun fmt`, oxlint → `bun lint`, `tsc` → `bun check`, Vitest → `bun test`). Its reported times are evidence only, never a default saving: format 1.75 s → 0.17 s, lint 1.25 s → 0.45 s and type check 4.8 s → 1.1 s on the whole repository on one machine, and one CI test job 1:50 → 0:42. The lint swap was validated by stripping the suppressions and running both linters (the same 83 problems, and 4 more from Bun); the format swap changed 13 of 1,716 files; tests and lint ran on an exact pre-release Bun with installs and builds on stable; and the few tests that passed only on the slower runner were fixed where they tested something and deleted otherwise.
- Linear, ["AI coding has made CI a bottleneck, so we reworked ours to keep up"](https://linear.app/now/ci-bottleneck-reworked) (2026-09-21): tsgo cut the weekly median type-check 73%; AST-only lint rules cut API lint 68% and full-repo lint 55%, and Oxlint came after.

**Mandatory guardrail (this pattern is invalid without it)**: a benchmark of both tools on the same commit and runner class, and a diff of their output, before the old tool is removed; the dual-run shape whenever an ESLint gate in the detection table fires.

**No-weakening rail**: never drop, narrow or disable a rule, a plugin, a file set or a check to make the swap fit; the esbuild/swc "type-check" is never a target (it strips types, it does not check them); when a target lacks a rule the repo relies on, the recipe is dual-run, not removal.

**Conservative rollout (REQUIRED)**: one tool per PR; keep the old tool beside the new one until a sampled run shows matching results; compare the step's time over the next sampled runs.

The install row's range is bun's own published benchmark of one app, rendered as vendor-stated, never this repo's number.

**Sizing: deliberately uncredited**. The candidate step's measured p50 is a ceiling on time removed. With measured 30-day workflow volume, the card also gives the monthly runner-minute saving ceiling: that step median times the workflow run count, assuming the step runs once on every run. No benchmarked saving is claimed. With unavailable or zero monthly volume, the card gives the reason the saving is unsized. The table's ranges are the catalog's published numbers, never this repo's. Nothing is summed into any total, the headline, Tier 2 or Also noticed. When several table tools share one step, there is one card and one ceiling, and how the time splits between them is unknown until measured. **Benchmark first.**

**Risk**: **MEDIUM** for the Prettier and TypeScript 7 rows (a formatter diff or a stricter type-check default is visible and reversible) and for the install row (the side-by-side test run and the blocked-scripts list show a skipped install script or a resolution change before the old lockfile goes); **HIGH** whenever the card reports an ESLint row outright, drop-in or run-both alike, because a rule the target silently lacks is a coverage loss nobody sees. An ESLint run deferred to OPT82 does not raise it.

## Python tool recipes

Read the measured YAML command through literal `python -m` or
`python3 -m`, or through `uv run`, `poetry run`, `pipx run`,
`pdm run` and `hatch run`. A step already using uv's installer, Ruff or
ty has no swap for that target. The Python recipes do not follow tox,
nox, pre-commit, Invoke, make or shell-script configuration. An unreadable
config or requirements file withholds the affected row.

| Current check | Candidate | Fit to validate |
| --- | --- | --- |
| `pip install`, including requirements files | `uv pip install` | Drop-in only for exact pins or hash-locked requirements. With open ranges run both and compare the frozen environments with `pip freeze`. |
| Poetry, Pipenv or PDM install | `uv sync` | Lockfile migration recipe only. Compare the locked environments and treat the migration as its own project change. |
| Flake8, pycodestyle, Pyflakes, check-only isort, pyupgrade or check-only autoflake | `ruff check` | Verify checked files and rule coverage. Run both when Flake8 plugins have gaps or their inventory is unknown. |
| `black --check` | `ruff format --check` | Compare output and file selection. Review [Black compatibility deviations](https://docs.astral.sh/ruff/formatter/black/), including comment layout, and run both when Black options lack a confirmed mapping. |
| pylint | `ruff check` alongside pylint | Always run both. Keep configured pylint rules absent from Ruff and compare diagnostics. |
| mypy, pyright or basedpyright | `ty check` alongside the current checker | Always run both. ty is in preview and its diagnostics differ. |

Read the relevant Python config and requirements from the step's checkout.
The existing 20-second and install-share thresholds still apply. The observed
step p50 remains an uncredited ceiling.

The Flake8 plugin inventory comes from requirements files, `pyproject.toml`
(project, Poetry, PDM, uv and Hatch dependencies), `Pipfile`, `setup.cfg`,
`tox.ini`, the Flake8 pre-commit hook's `additional_dependencies`, and literal
`pip install` or `uv pip install` commands in the same job, read past
environment assignments and `sudo`, `env` or runner prefixes. Any other
install in the job leaves the inventory unknown, so the row runs both. Black
options, short or long, that lack a confirmed mapping run both. Each card
times the measured command against its candidate: `uvx ruff`, `uv sync`, or
`uv pip install` and `uvx ty` pointed at the interpreter the measured command
used.

See [uv pip compatibility](https://docs.astral.sh/uv/pip/compatibility/),
[Ruff's Flake8 plugin coverage](https://docs.astral.sh/ruff/faq/#how-does-ruffs-linter-compare-to-flake8),
[Ruff's comparison with pylint](https://docs.astral.sh/ruff/faq/#how-does-ruff-compare-to-pylint),
and [ty](https://docs.astral.sh/ty/).
