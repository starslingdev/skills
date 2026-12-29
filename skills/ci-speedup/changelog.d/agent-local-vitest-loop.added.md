- **2026-12-02** — When a package declares Vitest 5.1 or newer (directly or
  through a pnpm catalog) and its agent instructions (`AGENTS.md`,
  `CLAUDE.md`, `GEMINI.md`, `.github/copilot-instructions.md`,
  `.cursorrules`) do not mention `--since-last-run`, the report adds a
  "Local test loop for coding agents" section: run
  `vitest run --since-last-run` after each change and the full `vitest run`
  before finishing, with CI selection left diff-based against the merge base.
  The suggestion is unsized and sits outside the CI findings and every
  savings total (#558).
