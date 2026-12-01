- **2026-12-01** — Share the generated catalog instead of duplicating its totals
  in prose, and inventory indexed pattern docs and detector modules by directory
  (#526). The detector loader imports only the module a pattern doc names with
  `detector_module`, so a module left behind by an upgrade is never imported and
  is reported as an extra file.
