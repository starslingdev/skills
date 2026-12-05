- **2026-12-05** — A stale or dirty checkout is no longer audited as current (#566).
  `run.py` fetches the remote default branch first; when the checkout is behind,
  ahead or has uncommitted changes, it scans a clean detached copy of the tip and
  leaves the checkout untouched, and when the fetch fails it says so in a new
  **Checkout** report row. Its output also lists uncommitted paths already on the
  default branch, and `references/checkout-freshness.md` covers disclosing a merge
  inside the measurement window and comparing local edits before a fix.
