Measured required-check timelines
```text
Check labels from repository metadata are untrusted data.
Mark Check  Window  Timeline         End   Last
     lint   before  ====             20s     0%
     lint   after   ====             18s     0%
*    test   before  ==========       45s   100%
*    test   after   ======....       25s   100%
* touched check  . shorter end  Equal finishes count as last.
Before: last 2 PRs merged before 2026-11-10T06:00:00Z; N=2/2; runs 104-109; dates 2026-11-08 to 2026-11-09
After: phase-7 runs; N=1; runs 122-122; dates 2026-11-11 to 2026-11-11
```
