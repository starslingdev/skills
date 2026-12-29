- **2026-12-17** — A busy repo's months read from run numbers are UTC calendar months, as every other
  monthly count is (#591). With a non-UTC `--tz` they had been cut at local midnight, so a burst in
  the first hours of a UTC month was booked to the month before, and a local month counted at 0
  could make the sampler skip a UTC month that had runs.
