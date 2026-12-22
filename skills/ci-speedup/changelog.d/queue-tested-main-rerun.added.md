- **2026-12-22** — The audit now reports when the default branch re-runs what the
  merge queue already passed (OPT125). It credits runner minutes only when every
  recent run of the workflow as it is now repeated a commit the queue had passed, the queue cannot be bypassed,
  and the repeated jobs fill no cache. When one of those cannot be confirmed, the
  finding says what to check and claims no saving (#640).
