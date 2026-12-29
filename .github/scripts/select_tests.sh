#!/usr/bin/env bash
# Picks the tests for a pull request. Writes two step outputs:
#   tests=<pytest paths>   empty means the full suite
#   playwright=true|false  whether the selection includes ci-wrapped's browser test
#
# A pull request runs tests/, the repo-wide maintainer tests, the tests of each skill it touched
# (skills/<name>/tests and maintainers/<name>/tests), and the few skill tests that read files
# outside their own skill (tests/cross_reading_skill_tests.txt). Any change under maintainers/
# runs every maintainer test. A change to machinery every test shares runs the full suite.
#
# The merge queue always runs the full suite, and so does anything unexpected here, so every
# change meets every test before it reaches main. tests/test_select_tests.py pins all of this.
set -euo pipefail

LIST=tests/cross_reading_skill_tests.txt

finish() {  # finish <tests> <playwright> <reason>
  echo "$3"
  printf 'tests=%s\nplaywright=%s\n' "$1" "$2" >> "$GITHUB_OUTPUT"
  exit 0
}
full() { finish "" true "Running the full suite: $1"; }

[ "${EVENT_NAME:-}" = "pull_request" ] || full "not a pull request."
# HEAD is the PR test merge, so HEAD^1 is the tree the PR lands on and the diff is exactly what
# the PR changes. Renames are listed as a delete plus an add, so a move between skills touches both.
git rev-parse --quiet --verify "HEAD^2" > /dev/null || full "HEAD is not a merge commit."
changed="$(mktemp)"
git diff --name-only --no-renames -z HEAD^1 HEAD > "$changed" || full "the diff failed."
[ -s "$changed" ] || full "no changed files."
[ -s "$LIST" ] || full "$LIST is missing or empty."

testpaths="$(sed -n 's/^testpaths = \[\(.*\)\]$/\1/p' pyproject.toml | tr -d '",')"
[ -n "$testpaths" ] || full "no testpaths in pyproject.toml."

touched=" "
maintainers=false
while IFS= read -r -d '' path; do
  case "$path" in
    pyproject.toml | conftest.py | .gitattributes | .gitignore | tests/shard_weights.json | "$LIST" | \
      .github/workflows/ci.yml | .github/scripts/select_tests.sh)
      full "$path is shared by every test." ;;
    # A maintainer test checks that private loop captures are never committed.
    maintainers/* | .ci-speedup-*) maintainers=true ;;
    skills/*)
      inside="${path#skills/}"
      name="${inside%%/*}"
      case " $testpaths " in
        *" skills/$name/tests "*) ;;
        *) full "skills/$name has no tests of its own." ;;
      esac
      case "$touched" in *" $name "*) ;; *) touched="$touched$name " ;; esac ;;
  esac
done < "$changed"

tests=""
playwright=false
for path in $testpaths; do
  case "$path" in
    skills/*)
      name="${path#skills/}"
      name="${name%%/*}"
      case "$touched" in *" $name "*) ;; *) continue ;; esac
      if [ "$name" = "ci-wrapped" ]; then playwright=true; fi ;;
    maintainers/*)
      # maintainers/<name>/tests belongs to skill <name>; the others are repo-wide.
      name="${path#maintainers/}"
      name="${name%%/*}"
      case " $testpaths " in *" skills/$name/tests "*)
        case "$maintainers$touched" in true* | *" $name "*) ;; *) continue ;; esac ;;
      esac ;;
  esac
  [ -d "$path" ] || full "$path is gone."
  tests="$tests$path "
done
while IFS= read -r path; do
  name="${path#skills/}"
  case "$touched" in *" ${name%%/*} "*) continue ;; esac  # its whole folder is already selected
  [ -f "$path" ] || full "$path is listed but does not exist."
  tests="$tests$path "
done < "$LIST"
finish "${tests% }" "$playwright" "Testing what changed: ${tests% }"
