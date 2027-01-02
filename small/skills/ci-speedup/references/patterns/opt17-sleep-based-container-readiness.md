---
pattern: OPT17
impact: MEDIUM
class: static
detector: bespoke
affected_files: '.github/workflows/*.yml,.github/workflows/*.yaml'
fix_strategy: sleep-based-container-readiness
title_template: 'Sleep-Based Container Readiness'
category: 3
---

# OPT17 — Sleep-Based Container Readiness

**Anti-pattern**: Waiting with `sleep N`, or checking service readiness much less often than the service needs to start.

**Detection heuristic**:

```bash
# Search for sleep in workflow files and docker compose files
grep -rn 'sleep [0-9]' .github/workflows/
grep -rn 'sleep [0-9]' docker-compose*.yml
```

For PR-facing jobs, the static scan also flags an explicit service
`--health-interval` of at least 5 seconds and the same interval in a local
Compose file used by `docker compose up --wait`. It reads the selected
services and withholds for a disabled probe or an unresolved Compose input.
The interval must sit beside a probe command the file declares
(`--health-cmd`, or a Compose `healthcheck.test`), since an image's own
HEALTHCHECK is not visible in the repository. A step that changes directory
before the startup is also withheld. A detached startup without a readiness
wait is outside this check.

For an Actions job with one service, compare the Jobs API's
`Initialize containers` step with its own timestamped service-wait lines.
The pending-to-healthy time must be within one second of a positive multiple
of the configured interval. The wait may end up to one second after the step's
`completed_at`, which the Jobs API reports in whole seconds. Image pulls and network creation fall outside
that wait. The Actions runner also polls Docker's health status with its
own backoff, so the observation cannot establish when an earlier probe
would have passed.

**Sizing**: Leave both savings axes uncredited until a paired benchmark
times the original and changed interval on equivalent jobs (#603). On a
required check with matching logs, show a conditional ceiling for one polling
window. The example subtracts a 1s interval from the current interval,
capped by the observed wait. Savings totals exclude that example.

**Fix**: Add healthchecks to `docker-compose.yml` services and use `--wait` flag with `docker compose up`. Starting the service as a `background: true` step and stopping it with a `cancel:` step is a native pattern for a service the job runs itself (the `cancel:` is needed because the job waits for every background step before cleanup, so a service that never exits would hold the job open) (self-hosted runners: 2.336.0 or later; OPT77's fix covers the runner requirement), but it does not make the service ready: the steps that use it still need a readiness probe, not a fixed `sleep`.

**Real-world example (better-auth)**: PR #8010 replaced `sleep 10` with Docker healthchecks across all adapter integration jobs.

**Review the poll interval.** Docker CLI 29.10.2 documents
[`--health-interval`, `--health-start-interval`, `--health-start-period` and
`--health-retries`](https://docs.docker.com/reference/cli/docker/container/run/).
Compose 5.8.1 documents the [service healthcheck settings](https://docs.docker.com/reference/compose-file/services/#healthcheck)
and [the `up --wait` readiness boundary](https://docs.docker.com/reference/cli/docker/compose/up/).
Keep the same health probe. Check how start-period failures are ignored,
which interval applies during the start period, and how many failed checks
are allowed afterward. If shortening the interval also shortens the time
until an unhealthy verdict, adjust the startup grace period or retries to
preserve that budget and test a slow start and a genuinely unhealthy service.
Benchmark the whole job on the same runner class because the runner's polling
schedule and other required checks can limit the improvement.

```json report-defaults-contract
{
  "health-poll-interval": {
    "decision": "per-pattern-minimums",
    "sources": {
      "scan.py:_OPT17_MIN_HEALTH_INTERVAL_S": 5,
      "collect_runs.py:_OPT17_HEALTH_INTERVAL_TOLERANCE_S": 1,
      "collect_runs.py:_OPT17_EXAMPLE_HEALTH_INTERVAL_S": 1,
      "collect_runs.py:_OPT17_STEP_TIMESTAMP_PRECISION_S": 1
    }
  }
}
```

---
