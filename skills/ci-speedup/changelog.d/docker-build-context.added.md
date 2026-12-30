- **2026-12-30** — Report Docker builds whose context sends `.git` or `node_modules`
  under a broad `COPY .`, with the measured BuildKit context transfer when a
  required check's captured log shows it (#665).
