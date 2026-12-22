#!/usr/bin/env bash
# Picks the tests for a pull request. Writes two step outputs:
#   tests=<pytest paths>   empty means the full suite
#   playwright=true|false  whether the selection includes ci-wrapped's browser test
#
# The full suite runs when a changed file ships in a skill (anything under skills/<name>/ except
# its tests/, evals/, changelog.d/ and CHANGELOG.md) or is machinery every test shares. A skill's
# tests/verify_report.py counts as shipping: users run it to check their reports. Any other pull
# request runs tests/, the maintainers/ tests, the tests of each skill it touched, and the
# few skill tests that read files outside skills/ (tests/cross_reading_skill_tests.txt).
#
# Anything unexpected gets the full suite, and the merge queue and pushes always do, so every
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
# the PR changes. Renames are listed as a delete plus an add, so moving a shipped file counts.
git rev-parse --quiet --verify "HEAD^2" > /dev/null || full "HEAD is not a merge commit."
changed="$(mktemp)"
git diff --name-only --no-renames -z HEAD^1 HEAD > "$changed" || full "the diff failed."
[ -s "$changed" ] || full "no changed files."
[ -s "$LIST" ] || full "$LIST is missing or empty."

testpaths="$(sed -n 's/^testpaths = \[\(.*\)\]$/\1/p' pyproject.toml | tr -d '",')"
[ -n "$testpaths" ] || full "no testpaths in pyproject.toml."

touched=" "
while IFS= read -r -d '' path; do
  case "$path" in
    pyproject.toml | conftest.py | .gitattributes | tests/shard_weights.json | "$LIST" | \
      .github/workflows/ci.yml | .github/scripts/select_tests.sh)
      full "$path is shared by every test." ;;
    skills/*)
      inside="${path#skills/}"
      name="${inside%%/*}"
      case "${inside#*/}" in
        tests/verify_report.py) full "$path ships: users run it." ;;
        tests/* | evals/* | changelog.d/* | CHANGELOG.md) ;;
        *) full "$path ships." ;;
      esac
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
finish "${tests% }" "$playwright" "Nothing that ships changed. Selected: ${tests% }"
