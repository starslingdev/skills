- **2026-12-01** — A matrix job named only `${{ matrix.<key> }}`, whose matrix comes
  from `fromJSON(needs.<planner>.outputs.<out>)`, now keeps its legs and its
  `needs: <planner>` edge. A leg binds only when it is the workflow's one such job,
  the planner finished earlier in the same run, no other job's name can render the
  leg, and the run's head ran the same workflow file the report parsed. Before, an
  earlier job named only by a literal matrix value took those legs, so the planner
  fell off the critical path and was never a long pole; the legs also counted as
  unmatched jobs (#514).
