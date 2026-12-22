#!/usr/bin/env bash
# Writes `tests=<pytest ids>` when a pull request changes README.md and nothing else, and an
# empty `tests=` (run everything) in every other case. HEAD is the PR test merge, so HEAD^1 is
# the tree the PR lands on and the diff is exactly what the PR changes. Renames are listed as
# a delete plus an add, so moving another file over the README is not a README-only change.
#
# Only README.md qualifies. Other Markdown here is the product: SKILL.md and references/ are
# what the skills execute. The merge queue is never narrowed, so the full suite still runs on
# every change before it reaches main. tests/test_readme_fast_path.py pins all of this.
set -euo pipefail

tests=""
if [ "${EVENT_NAME:-}" = "pull_request" ]; then
  changed="$(git diff --name-only --no-renames HEAD^1 HEAD)"
  if [ "$changed" = "README.md" ]; then
    tests="$(tr '\n' ' ' < tests/readme_tests.txt)"
    echo "Only README.md changed: running the README's own tests."
  fi
fi
[ -n "$tests" ] || echo "Running the full suite."
echo "tests=${tests}" >> "$GITHUB_OUTPUT"
