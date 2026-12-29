- **2026-12-14** — A workflow file that is a symlink pointing outside
  `.github/workflows/`, a dangling symlink, a symlink loop, or a symlinked
  `.github/workflows/` directory is no longer followed or allowed to crash the
  scan. It is listed as a file the scan could not read, so coverage shows as
  partial and every-workflow config facts are unmeasured. Ported from #74 by
  NWelde (#589).
