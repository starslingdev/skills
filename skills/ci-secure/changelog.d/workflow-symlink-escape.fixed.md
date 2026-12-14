- **2026-12-14** — A workflow file that is a symlink pointing outside
  `.github/workflows/`, a dangling symlink, a symlink loop, or a symlinked
  `.github/workflows/` directory is skipped and listed as a coverage gap
  instead of being followed or crashing the scan. Ported from #74 by NWelde
  (#589).
