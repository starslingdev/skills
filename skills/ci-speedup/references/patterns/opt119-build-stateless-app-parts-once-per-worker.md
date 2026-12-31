---
pattern: OPT119
impact: MEDIUM
class: data-driven
detector: pytest-fixture-app-build
risk: MEDIUM
affected_files: '**/conftest.py,**/test_*.py,**/*_test.py'
fix_strategy: build-stateless-app-parts-once-per-worker
title_template: 'Test suite rebuilds the web app for every test'
category: 12
detector_module: opt119_app_rebuild_per_test
---

# OPT119 — Test suite rebuilds the web app for every test

**Anti-pattern:** A function-scoped pytest fixture (the default scope) builds
a fresh web app for each test: it calls an app factory (`create_app()`,
`build_app()`, `make_app()`, `create_application()`, `app_factory()`),
constructs `FastAPI(`, `Flask(` or `Starlette(`, or calls `include_router` /
`register_blueprint` in a loop. The framework then rebuilds every route, its
request and response models and any registered schemas once per test. The
work is CPU-bound and runs inside the test phase, after collection, so the
pytest startup split (OPT78) does not see it.

**Detection:** Static lead, reported on a drilled pytest step. The repository's
`conftest.py` and `test_*.py` / `*_test.py` files are parsed (never imported or
run). A fixture fires only when its scope is the literal `function` default
and the call runs in the fixture body itself; an autouse fixture is named as
applying to every test. Only fixtures the pytest step can load count: files
inside the step's resolved working directory, or a `conftest.py` in one of its
ancestors. A step whose working directory cannot be resolved is withheld. A
pytest step is recognized by its command or its session banner, so a quiet
(`-q`) run counts. A default argument or decorator call (run once, when the
module loads) and a nested function (deferred) are not per-test work. A `session`, `package`,
`module` or `class` scope, a computed scope, a function that is not a fixture,
a per-test fixture that reuses an app built elsewhere, and a single
`include_router` call outside a loop stay quiet. A factory cached inside the
application (for example with `functools.lru_cache`) cannot be seen from the
fixture, so the finding is a lead to confirm, not a measurement.

**Sizing:** Withheld unless the drilled step's own output supports it. A
pytest `--durations` table sizes the lead only when setup is longer than the
call for more than half of the tests the session ran, for at least five tests,
the dominated setup rows sum to at least 20 seconds, and a reported fixture
reaches one of those tests (it is in the test module or an ancestor
`conftest.py`). The summed setup is shown as an **uncredited ceiling**: setup
times every fixture, not only the app build, and sums across parallel workers.
Each pytest run in a step is read against its own summary, never pooled.
When a step's complete table (`--durations=0`) shows call time at or above
setup time, the run's own data contradicts the lead and that step reports
nothing; later steps are still read. A top-N table (`--durations=10`) lists only
the slowest rows, so a call-heavy one leaves the lead unsized. With no table, the lead is
reported with its saving unsized.

**Fix recipe (safest first):**

1. Profile one shard (`py-spy record -- pytest ...` or
   `python -m cProfile -m pytest ...`) and confirm app construction is a large
   share of CPU.
2. Build the expensive, stateless parts (the route table, OpenAPI / Pydantic
   models, tool or plugin registries) once per worker process: a
   session-scoped fixture or a module-level memoized builder. Pass them into
   each per-test app so per-test state (database session, dependency
   overrides, settings) stays fresh.
3. Keep test isolation. Per-test dependency overrides and mutable app state
   must still be reset. Run the suite in random order (`pytest-randomly`)
   before and after the change and compare collected and passed counts.
4. Report the measured CPU share and the before/after job time. Leave the
   saving uncredited until it is measured on CI.

**Evidence:** A public writeup,
[How we made our CI 3x faster](https://glass.ramp.com/news/how-we-made-our-ci-3x-faster)
(December 2026), measured one CPU-bound pytest job: rebuilding 266 routes and
their models per app instance cost about a third of a second and 18% of the
suite's CPU, and registering about 100 tool schemas per app cost another 10%.
Building both once per process, together with clearing the test database in
one statement (OPT120) and switching off the telemetry writer in tests
(OPT121), took a backend test job from 150 seconds to about 100. The writeup
gives no separate saving for this change. Those numbers describe that suite
only; they are never used as a default saving here.

**Risk:** MEDIUM. Sharing app parts between tests can leak state from one test
into the next (a dependency override, a mutated registry, cached settings).
Share only parts that are immutable after construction, and keep the
random-order comparison as the guardrail.

```json report-defaults-contract
{
  "app-rebuild-minimum-setup-time": {
    "decision": "per-pattern-minimums",
    "sources": {
      "detectors/opt119_app_rebuild_per_test.py:MIN_SETUP_S": 20.0,
      "detectors/opt119_app_rebuild_per_test.py:MIN_DOMINATED_TESTS": 5
    }
  }
}
```
