---
pattern: OPT130
impact: MEDIUM
class: data-driven
detector: playwright-per-test-ui-login
risk: MEDIUM
affected_files: 'playwright.config.*,**/*.spec.ts,**/*.test.ts,**/*.spec.js,**/*.test.js'
fix_strategy: reuse-playwright-authenticated-state
title_template: 'Playwright logs in through the UI for each test'
category: 11
detector_module: opt130_playwright_ui_login
---

# OPT130 — Playwright logs in through the UI for each test

**Anti-pattern:** Tests that need a signed-in browser start every test from a
signed-out context and repeat the same UI login. Login tests themselves still
need the real sign-in flow.

**Detection:** A captured direct Playwright test step must belong to a job
confirmed to gate PR merges. Look within its resolved test directory for
literal login navigation followed by direct username and password fills in a
`test.beforeEach` hook that reaches at least two tests or at the start of
most literal tests in one file. Only tests in the hook's own group or its
subgroups count. Playwright's test run banner or native JSON report confirms the
step ran tests. The check does not run test code. A configured `storageState`,
unresolved working directory or title/project/file filter, nonliteral project
entries, other unsupported computed config, or a replayed result holds the
observation back. A one-time authentication setup
belongs outside the per-test hook and stays quiet.

**Sizing:** If the captured step prints native Playwright JSON with named login
`test.step` timings that match the test source, display the median of matching
successful, non-retried login steps. This is observed login time per test.
It is uncredited because a worker still needs authentication, and test
concurrency affects the wall clock. If no repeated login timings were captured,
show the source-backed observation without a number. Measure the same suite
before and after before crediting wall-clock or runner-minute savings.

**Fix recipe (safest first):**

1. Keep a test that exercises the real login from a signed-out context.
2. For read-only tests on the same role, authenticate once in a setup project
   and load its `storageState` into each test's fresh context. Make the testing
   project depend on setup.
3. Use a separate account and state per worker when tests mutate server-side
   user data. Isolate state by role as well. Reuse the session's authentication
   while preserving each test's browser context and server-side reset policy.
4. Keep saved authentication out of the repository and all uploaded artifacts.
   Use a gitignored session directory, exclude it from artifact globs, and
   refresh state when it expires.
5. Run the same tests and worker count before and after. Verify signed-out
   login coverage, per-role checks, and unexpected failures before sizing a win.

**Evidence:** Playwright 1.66.1's [authentication guide](https://playwright.dev/docs/auth)
documents project dependencies and `storageState`, per-worker accounts for
tests that modify server-side state, and separate saved states for multiple
roles. These mechanisms supply no default time saving for another test suite.

**Risk:** MEDIUM. State can carry a live session, and shared mutable accounts
can make suites order-dependent. Keep the real login test and isolate accounts
and contexts as required by the workload.
