- **2026-12-22** — A job is no longer read as a release or deploy job only because
  an action it uses is pinned to a version such as `@release/v1`. The batching
  advice for default-branch runs (OPT107) had been leaving those jobs' minutes out
  (#640).
