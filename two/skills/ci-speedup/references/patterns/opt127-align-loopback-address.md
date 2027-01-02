---
pattern: OPT127
impact: MEDIUM
class: data-driven
detector: localhost-ipv6-fallback
risk: LOW
affected_files: '.github/workflows/*.yml,.github/workflows/*.yaml,**/*.env*,**/*.config.*'
fix_strategy: align-loopback-address
title_template: 'Tests reach localhost over IPv6 before an IPv4-only service'
category: 10
detector_module: opt127_localhost_ipv6_fallback
---

# OPT127 — Tests reach localhost over IPv6 before an IPv4-only service

**TL;DR:** On Node 17 and later, and on some other runtimes, `localhost` can
resolve to the IPv6 address `::1` first. A service listening only on
`127.0.0.1` then refuses or times out that first attempt before the client
falls back to IPv4. Repeated across many connections, or waiting out a
timeout each time, this adds time to the test step and can look like flaky
connection errors.

**Detection:** Read the captured log of a drilled test step that passed.
Report it when the step logs a refused or timed-out connection to `::1` on a
port, in the shapes Node (`connect ECONNREFUSED ::1:<port>`,
`connect ETIMEDOUT ::1:<port>`), Go (`dial tcp [::1]:<port>: connect:
connection refused`) and libpq (`(::1), port <port> failed: Connection
refused`) print, and a later line in the same step reaches `127.0.0.1` on the
same port without an error. Each shape needs an error code and a port next to
the address, so test output that only names `::1`, such as an IPv6 parsing
assertion, never matches. Hold back when the step failed, when the IPv4
attempt on that port also failed, when the only IPv4 line comes before the
refusal or is a server announcing the address it listens on, when a line has
no readable timestamp to place it in the step, or when any test task's output
in the log was replayed from cache. A workflow, job or step environment
value that names `localhost` is quoted beside the log evidence. It never
produces the finding on its own.

**Sizing:** Quote the number of IPv6 failures, the ports, and the timestamps
of the first failure and the first IPv4 connection. Credit no merge-wait or
runner-minute saving: the log shows the fallback, not how long each attempt
cost against an IPv4-only run.

**Options, from lowest to higher risk:**

1. Confirm the stall first. On the same commit and runner, time the affected
   tests with the client pointed at `localhost` and again at `127.0.0.1`,
   with identical collected and passed test counts. If the timing does not
   differ, stop.
2. Make the client and the server agree on the loopback address. The service
   can listen on both `127.0.0.1` and `::1`, or the client can use an
   explicit address in its test configuration. Pick the one that fits how the
   service is started in CI and on developer machines.
3. Keep the tests' connection retries and timeouts as they are. Shortening
   them hides the mismatch rather than removing it.
