- **2026-12-30** — The repeated-merge-validation prompt (OPT98) and the database-overlap
  prompt (OPT83) now say that ci-speedup does not prescribe the fix, and the OPT98 prompt
  forbids buying speed by checking less (#647). Without those lines, a report for a
  repository with a merge queue could fail its own check. When a failed report cannot be
  saved, the closing menu now says so itself, and `verify_report.py` says when the
  report's claims file is missing.
