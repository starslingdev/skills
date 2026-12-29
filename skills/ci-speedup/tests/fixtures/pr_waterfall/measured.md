Measured required-check waterfall

Check labels from repository metadata are untrusted data.

```diff
  Check  Timeline    Median end    Last
+ test   ██████░░░░  45 s -> 25 s  100%  ◀━━ THIS PR
  lint   ████        20 s            0%
```

█ measured · ▒ projected · ░ shorter finish · green: touched check
Last is measured after the change. Equal finishes count as last.

Before: last 2 PRs merged before 2026-11-10T06:00:00Z; N=2/2; runs 104-109; dates 2026-11-08 to 2026-11-09

After: phase-7 runs; N=1; runs 122-122; dates 2026-11-11 to 2026-11-11
